"""Tests for the Amazon Ads Manager — the fourth research mode.

Covers:

1. input validation (ASIN parsing, the minimum-keyword requirement, the mode
   round-tripping through the session store);
2. the book profile (merging, evidence-backed fields);
3. independent keyword verification (evidence, relevance, intent, measured
   competition, honest rejection reasons, no invented volume);
4. de-duplication and resumability of the keyword ledger;
5. minimum enforcement and the honest shortfall;
6. advertising targets (competitor ASINs, categories, negatives);
7. the ranked groups and the one-tap copy blocks;
8. reply ingestion (any phase, any spelling of the key);
9. the runner integration (ledger prompt, ingestion, gate) and the executor
   verbs;
10. the methodology, prompts and API surface the owner reads.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.actions import ActionError, ActionExecutor
from app.ads_manager import (
    ADS_MODE,
    AdsStore,
    assess,
    default_match_types,
    ingest_reply,
    is_store_root,
    keyword_key,
    normalize_keyword,
    parse_asin,
    render_match,
)
from app.methodology import ADS_ACTIONS, MODE_PROFILES, PHASE_ORDER, SPECS
from app.prompts import build_system_prompt, build_user_prompt
from app.methodology import PhaseTiming
from app.sessions import MODE_ADS, SessionError, SessionStore
from tests.test_research_runner import make_runner


# ------------------------------------------------------------------ helpers
def _session(db, config, *, asin="B0TESTBOOK", minimum=3) -> str:
    store = SessionStore(db, config)
    return store.create(mode=MODE_ADS, book_asin=asin, min_keywords=minimum).id


def _evidence(db, session_id: str, ev_id: str, *, kind="search_results", data=None) -> str:
    from app.timeutil import iso_now

    with db.tx() as conn:
        conn.execute(
            "INSERT INTO browser_evidence (id, session_id, marketplace, kind, url,"
            " title, data, screenshot_artifact_id, captured_at)"
            " VALUES (?, ?, 'us', ?, '', '', ?, NULL, ?)",
            (ev_id, session_id, kind, json.dumps(data or {}), iso_now()),
        )
    return ev_id


def _kw(keyword: str, ev_id: str, **over) -> dict:
    record = {
        "keyword": keyword,
        "marketplace": "us",
        "relevance": 0.9,
        "intent": 0.8,
        "opportunity": 0.7,
        "evidence_ids": [ev_id],
        "observations": {"result_count": 1200, "average_reviews": 120, "best_bsr": 4000},
    }
    record.update(over)
    return record


# ============================================================ 1. input/mode
@pytest.mark.parametrize(
    "raw, expected",
    [
        ("B0ABC12345", "B0ABC12345"),
        ("b0abc12345", "B0ABC12345"),
        ("https://www.amazon.com/dp/B0ABC12345", "B0ABC12345"),
        ("https://www.amazon.co.uk/gp/product/B0ABC12345?ref=x", "B0ABC12345"),
        ("https://www.amazon.com/?asin=B0ABC12345", "B0ABC12345"),
        ("not an asin", ""),
        ("", ""),
    ],
)
def test_parse_asin_accepts_real_inputs(raw, expected) -> None:
    assert parse_asin(raw) == expected


def test_ads_mode_requires_a_valid_book_and_minimum(db, config) -> None:
    store = SessionStore(db, config)
    with pytest.raises(SessionError):
        store.create(mode=MODE_ADS, book_asin="", min_keywords=5)
    with pytest.raises(SessionError):
        store.create(mode=MODE_ADS, book_asin="B0ABC12345", min_keywords=0)


def test_ads_mode_round_trips_and_names_itself(db, config) -> None:
    store = SessionStore(db, config)
    s = store.create(
        mode=MODE_ADS,
        book_asin="https://www.amazon.com/dp/b0abc12345",
        min_keywords=12,
        prompt="focus on the UK marketplace",
    )
    assert s.mode == MODE_ADS
    assert s.book_asin == "B0ABC12345"
    assert s.min_keywords == 12
    assert "Amazon Ads" in s.name
    again = store.require(s.id)
    assert (again.book_asin, again.min_keywords) == ("B0ABC12345", 12)
    assert s.to_dict()["book_asin"] == "B0ABC12345"


def test_other_modes_leave_the_ads_fields_empty(db, config) -> None:
    store = SessionStore(db, config)
    s = store.create(mode="auto")
    assert s.book_asin == "" and s.min_keywords == 0


def test_ads_mode_profile_and_actions_exist() -> None:
    assert "ads" in MODE_PROFILES
    assert set(MODE_PROFILES["ads"].iterations) == set(PHASE_ORDER)
    for phase in PHASE_ORDER:
        for verb in ADS_ACTIONS:
            assert verb in SPECS[phase].allowed_actions, (phase, verb)


# ========================================================== 2. book profile
def test_book_profile_merges_captures_without_blanking(db, config) -> None:
    sid = _session(db, config)
    ev = _evidence(db, sid, "ev-profile", kind="product_page")
    store = AdsStore(db)
    store.upsert_profile(
        sid, asin="B0TESTBOOK", marketplace="us",
        fields={"title": "The Widow's Year", "price": "$9.99",
                "categories": ["Grief", "Memoirs"]},
        evidence_ids=[ev],
    )
    store.upsert_profile(
        sid, marketplace="us",
        fields={"title": "", "subtitle": "A guided first year",
                "categories": ["Memoirs", "Self-Help"]},
        evidence_ids=[ev],
    )
    profile = store.profile(sid)
    assert profile["title"] == "The Widow's Year"  # not blanked by ""
    assert profile["subtitle"] == "A guided first year"
    assert profile["categories"] == ["Grief", "Memoirs", "Self-Help"]
    assert profile["evidence_ids"] == [ev]
    assert profile["asin"] == "B0TESTBOOK"


def test_profile_note_is_kept_once(db, config) -> None:
    sid = _session(db, config)
    store = AdsStore(db)
    store.upsert_profile(sid, asin="B0TESTBOOK", note="read on us")
    store.upsert_profile(sid, asin="B0TESTBOOK", note="read on us")
    notes = store.profile(sid)["profile"]["notes"]
    assert notes == ["read on us"]


# ================================================= 3. keyword verification
def test_normalisation_and_identity() -> None:
    assert normalize_keyword("  Grief   JOURNAL for Widows!! ") == "grief journal for widows"
    assert keyword_key("Grief Journal", "US") == keyword_key("grief  journal", "us")
    assert is_store_root("journal")  # a format word only
    assert is_store_root("kindle books")  # a format + a store root
    assert not is_store_root("grief journal for widows in year one")


def test_a_keyword_without_evidence_is_rejected() -> None:
    a = assess({"keyword": "grief journal for widows", "relevance": 0.9,
                "intent": 0.8, "evidence_ids": []}, evidence_valid=False)
    assert a.status == "rejected"
    assert "no captured evidence" in a.rejection_reason


def test_a_keyword_citing_missing_evidence_is_rejected() -> None:
    a = assess({"keyword": "grief journal for widows", "relevance": 0.9,
                "intent": 0.8, "evidence_ids": ["ev"]}, evidence_valid=False)
    assert a.status == "rejected"
    assert "does not exist" in a.rejection_reason


def test_relevance_and_intent_are_required_judgements() -> None:
    no_rel = assess({"keyword": "grief journal for widows", "intent": 0.9,
                     "evidence_ids": ["ev"]}, evidence_valid=True)
    assert no_rel.status == "rejected" and "relevance" in no_rel.rejection_reason
    no_intent = assess({"keyword": "grief journal for widows", "relevance": 0.9,
                        "evidence_ids": ["ev"]}, evidence_valid=True)
    assert no_intent.status == "rejected" and "intent" in no_intent.rejection_reason
    low = assess({"keyword": "grief journal for widows", "relevance": 0.1,
                  "intent": 0.9, "evidence_ids": ["ev"]}, evidence_valid=True)
    assert low.status == "rejected" and "not relevant" in low.rejection_reason


def test_a_store_root_is_never_qualified() -> None:
    a = assess({"keyword": "books", "relevance": 0.9, "intent": 0.9,
                "evidence_ids": ["ev"]}, evidence_valid=True)
    assert a.status == "rejected" and "store root" in a.rejection_reason


def test_score_uses_measured_competition_and_ranks_opportunity() -> None:
    light = assess(_kw("grief journal for widows in year one", "ev",
                       observations={"result_count": 800, "average_reviews": 80,
                                     "best_bsr": 900}), evidence_valid=True)
    heavy = assess(_kw("grief journal for widows in year one", "ev",
                       observations={"result_count": 900000, "average_reviews": 9000,
                                     "best_bsr": 900000}), evidence_valid=True)
    assert light.status == heavy.status == "qualified"
    assert light.score > heavy.score
    assert light.classification in ("high", "medium")
    assert heavy.classification in ("low", "medium")


def test_unmeasured_competition_is_labelled_not_invented() -> None:
    a = assess(_kw("grief journal for widows in year one", "ev", observations={}),
               evidence_valid=True)
    assert a.status == "qualified"
    assert a.competition is None
    assert any("unmeasured" in n for n in a.notes)


def test_search_volume_claims_are_dropped() -> None:
    record = _kw("grief journal for widows in year one", "ev", search_volume=12000)
    a = assess(record, evidence_valid=True)
    assert any("search volume claim dropped" in n for n in a.notes)


def test_match_types_are_recommended_safely() -> None:
    assert default_match_types("grief") == ["exact"]
    assert default_match_types("grief journal", relevance=0.4) == ["exact", "phrase"]
    assert default_match_types("grief journal", relevance=0.9) == ["exact", "phrase", "broad"]
    assert render_match("grief journal", "exact") == "[grief journal]"
    assert render_match("grief journal", "phrase") == '"grief journal"'
    assert render_match("grief journal", "broad") == "grief journal"


def test_merge_keywords_dedupes_and_is_resumable(db, config) -> None:
    sid = _session(db, config)
    ev = _evidence(db, sid, "ev-1")
    store = AdsStore(db)
    first = store.merge_keywords(sid, [_kw("Grief Journal for Widows", ev)])
    second = store.merge_keywords(sid, [_kw("grief   journal for widows", ev)])
    assert first["added"] == 1 and second["added"] == 0
    assert second["updated"] == 1
    assert store.count(sid) == 1
    # Resume: a fresh store object over the same database sees the same rows.
    # One canonical (lowercase) spelling is stored, so a copy block is clean.
    assert AdsStore(db).keywords(sid)[0].keyword == "grief journal for widows"


def test_qualified_row_is_not_downgraded_by_a_bare_restatement(db, config) -> None:
    sid = _session(db, config)
    ev = _evidence(db, sid, "ev-1")
    store = AdsStore(db)
    store.merge_keywords(sid, [_kw("grief journal for widows in year one", ev)])
    assert store.count(sid, "qualified") == 1
    store.merge_keywords(
        sid, [{"keyword": "grief journal for widows in year one",
               "relevance": 0.0, "intent": 0.0, "evidence_ids": []}]
    )
    assert store.count(sid, "qualified") == 1


def test_invalid_evidence_id_never_qualifies(db, config) -> None:
    sid = _session(db, config)
    store = AdsStore(db)
    result = store.merge_keywords(sid, [_kw("grief journal for widows", "made-up-id")])
    assert result["qualified"] == 0
    row = store.keywords(sid)[0]
    assert row.status == "rejected"
    assert "does not exist" in row.rejection_reason


# ============================================== 5. minimum + honest shortfall
def test_minimum_is_enforced_and_shortfall_is_honest(db, config) -> None:
    sid = _session(db, config, minimum=3)
    ev = _evidence(db, sid, "ev-1")
    store = AdsStore(db)
    assert store.minimum_satisfied(sid, 3) is False
    store.merge_keywords(sid, [
        _kw("grief journal for widows in year one", ev),
        _kw("grief workbook for adult children", ev),
        "just a phrase with no verification",
    ])
    assert store.qualification(sid, 3)["qualified"] == 2
    assert store.qualification(sid, 3)["shortfall"] == 1
    assert store.minimum_satisfied(sid, 3) is False
    # The minimum never weakens the standard: the bare phrase is rejected.
    assert any(k.status == "rejected" for k in store.keywords(sid))
    store.set_exhausted(sid, "autocomplete and two result pages produced nothing new")
    assert store.minimum_satisfied(sid, 3) is True
    report = store.report(sid, asin="B0TESTBOOK", minimum=3)
    assert report["qualification"]["shortfall"] == 1
    assert "exhausted" in report["honesty"]["shortfall"]


def test_exhaustion_can_be_cleared(db, config) -> None:
    sid = _session(db, config)
    store = AdsStore(db)
    store.set_exhausted(sid, "done")
    assert store.state(sid)["exhausted"] is True
    store.set_exhausted(sid, "", exhausted=False)
    assert store.state(sid)["exhausted"] is False


# ===================================================== 6. advertising targets
def test_targets_are_deduped_and_validated(db, config) -> None:
    sid = _session(db, config)
    store = AdsStore(db)
    ev = _evidence(db, sid, "ev-t")
    store.record_target(sid, kind="competitor_asin", value="B0COMPET01",
                        rationale="same promise", confidence=0.8, evidence_ids=[ev])
    store.record_target(sid, kind="competitor_asin", value="B0COMPET01",
                        rationale="better rationale", confidence=0.9,
                        evidence_ids=[ev])
    store.record_target(sid, kind="category", value="Grief & Loss",
                        rationale="the book ranks here", evidence_ids=[ev])
    store.record_target(sid, kind="negative_keyword", value="free",
                        rationale="no purchase intent", evidence_ids=[ev])
    assert store.record_target(sid, kind="bogus", value="x") is None
    assert store.record_target(sid, kind="competitor_asin", value="nope") is None
    targets = store.targets(sid)
    asins = [t for t in targets if t.kind == "competitor_asin"]
    assert len(asins) == 1 and asins[0].rationale == "better rationale"
    assert {t.kind for t in targets} == {"competitor_asin", "category", "negative_keyword"}


# ======================================================= 7. groups and copy
def test_groups_rank_classify_and_build_copy_blocks(db, config) -> None:
    sid = _session(db, config)
    ev = _evidence(db, sid, "ev-l")
    store = AdsStore(db)
    store.merge_keywords(sid, [
        _kw("grief journal for widows in year one", ev,
            observations={"result_count": 600, "average_reviews": 40, "best_bsr": 600}),
        _kw("grief workbook for adult children", ev,
            observations={"result_count": 250000, "average_reviews": 4000,
                          "best_bsr": 300000}),
        _kw("free grief ebook", ev, relevance=0.8, intent=0.05),
    ])
    groups = store.groups(sid)
    assert groups["qualified"]
    scores = [k["score"] for k in groups["qualified"]]
    assert scores == sorted(scores, reverse=True)
    assert "grief journal for widows in year one" in groups["copy"]["combined"]
    assert "[grief journal for widows in year one]" in groups["copy"]["exact"]
    assert '"grief journal for widows in year one"' in groups["copy"]["phrase"]
    # Broad copy is the clean list: no brackets, one keyword per line.
    for line in groups["copy"]["broad"].splitlines():
        assert not line.startswith("[") and not line.startswith('"')
    # Every rejected keyword carries a reason.
    assert groups["rejected"] and all(k["rejection_reason"] for k in groups["rejected"])


def test_markdown_plan_is_exportable(db, config) -> None:
    sid = _session(db, config, minimum=5)
    ev = _evidence(db, sid, "ev-m")
    store = AdsStore(db)
    store.merge_keywords(sid, [
        _kw("grief journal for widows in year one", ev),
        _kw("generic grief book", ev, relevance=0.2),
    ])
    store.record_target(sid, kind="negative_keyword", value="free",
                        rationale="no intent", evidence_ids=[ev])
    text = store.markdown(sid, asin="B0TESTBOOK", minimum=5)
    assert text.startswith("# Amazon Ads keyword plan")
    assert "B0TESTBOOK" in text
    assert "SHORTFALL" in text and "1 of 5" in text
    assert "## Combined keyword list" in text
    assert "## Negative keywords" in text
    assert "Rejected keywords" in text


# ======================================================== 8. reply ingestion
def test_ingest_reply_records_every_ads_field(db, config) -> None:
    sid = _session(db, config)
    ev = _evidence(db, sid, "ev-i")
    store = AdsStore(db)
    out = ingest_reply(
        store, sid,
        {
            "signals": ["unrelated phase field is ignored"],
            "ads_book_profile": {"title": "The Widow's Year", "author": "A. Writer",
                                 "evidence_ids": [ev]},
            "ads_verified_keywords": [
                _kw("grief journal for widows in year one", ev),
            ],
            "ads_targets": [
                {"kind": "asin", "value": "B0COMPET01", "rationale": "same promise",
                 "evidence_ids": [ev]},
                {"type": "negative_keyword", "keyword": "free", "rationale": "no intent"},
            ],
            "ads_exhausted": {"note": "autocomplete dry"},
        },
        phase="demand_validation",
    )
    assert out["profile"] is True
    assert out["keywords"]["added"] == 1
    assert out["targets"] == 2
    assert out["exhausted"] is True
    assert store.profile(sid)["title"] == "The Widow's Year"
    assert store.count(sid, "qualified") == 1
    assert {t.kind for t in store.targets(sid)} == {"competitor_asin", "negative_keyword"}
    assert store.state(sid)["note"] == "autocomplete dry"


def test_ingest_reply_accepts_dict_keywords_and_foreign_keys(db, config) -> None:
    """An unexpected key spelling must not throw useful findings away."""
    sid = _session(db, config)
    ev = _evidence(db, sid, "ev-i2")
    store = AdsStore(db)
    out = ingest_reply(
        store, sid,
        {
            "keyword_verifications": {
                "grief journal for widows in year one": {
                    "relevance": 0.9, "intent": 0.8, "evidence_ids": [ev],
                }
            },
            "something_the_model_invented": {"irrelevant": True},
        },
    )
    assert out["keywords"]["added"] == 1
    assert store.count(sid, "qualified") == 1


def test_ingest_reply_tolerates_garbage(db, config) -> None:
    sid = _session(db, config)
    store = AdsStore(db)
    out = ingest_reply(store, sid, {"ads_keywords": "not a list"})
    assert out["keywords"]["added"] == 1 or out["keywords"]["rejected"] == 1
    ingest_reply(store, sid, {})  # nothing to do, no exception


# ================================================ 9. runner + executor verbs
def test_runner_ingests_ads_replies_and_prompts_with_the_ledger(db, config) -> None:
    sid = _session(db, config, minimum=2)
    ev = _evidence(db, sid, "ev-r", data={"query": "grief journal"})
    runner = make_runner(db, config, SimpleNamespace())
    session = SessionStore(db, config).require(sid)
    runner._ingest_ads(
        sid, "consumer_intelligence",
        {"ads_keywords": [_kw("grief journal for widows in year one", ev)],
         "ads_book_profile": {"title": "The Widow's Year", "evidence_ids": [ev]}},
    )
    assert runner.ads.count(sid, "qualified") == 1
    note = runner._ads_note(sid, session)
    assert "B0TESTBOOK" in note
    assert "verified keywords 1 of 2" in note
    assert "still owed" in note
    assert "The Widow's Year" in note
    assert "already verified" in note
    # The gate stays closed until the minimum is met or discovery is exhausted.
    assert runner.ads.minimum_satisfied(sid, 2) is False
    runner.ads.set_exhausted(sid, "no more sources")
    assert runner.ads.minimum_satisfied(sid, 2) is True
    assert "exhaustion recorded" in runner._ads_note(sid, session)
    # The ads findings were journaled for the owner.
    from app.events import EventLog

    actions = [e.action for e in EventLog(db).tail(sid, limit=50)]
    assert "ads_findings_recorded" in actions


def _executor(db, config) -> ActionExecutor:
    stub = ActionExecutor.__new__(ActionExecutor)
    stub.config = config
    stub.ads = AdsStore(db)
    return stub


def test_executor_ads_keywords_target_and_exhausted(db, config) -> None:
    sid = _session(db, config, minimum=2)
    ev = _evidence(db, sid, "ev-x")
    ex = _executor(db, config)
    res = asyncio.run(ex._do_ads_keywords(
        sid, {"keywords": [_kw("grief journal for widows in year one", ev)]}
    ))
    assert res.ok and "1 qualified" in res.summary
    res = asyncio.run(ex._do_ads_target(
        sid, {"kind": "competitor_asin", "value": "B0COMPET01",
              "rationale": "same promise", "evidence_ids": [ev]}
    ))
    assert res.ok and "B0COMPET01" in res.summary
    res = asyncio.run(ex._do_ads_exhausted(sid, {"note": "autocomplete dry"}))
    assert res.ok and "exhausted" in res.summary
    with pytest.raises(ActionError):
        asyncio.run(ex._do_ads_keywords(sid, {}))
    with pytest.raises(ActionError):
        asyncio.run(ex._do_ads_target(sid, {"kind": "bogus", "value": "x"}))


# ============================================================ 10. prompts/API
def test_prompts_carry_the_ads_contract_and_ledger() -> None:
    system = build_system_prompt("demand_validation", ads="AMAZON ADS MANAGER MODE")
    assert "AMAZON ADS MANAGER MODE" in system
    plain = build_system_prompt("demand_validation")
    assert "AMAZON ADS MANAGER MODE" not in plain
    timing = PhaseTiming(phase="demand_validation", started_at="now")
    user = build_user_prompt(
        "demand_validation",
        mode="ads",
        objective="Amazon Ads keyword plan",
        prompt_text="",
        marketplaces=["us"],
        marketplace_mode="single",
        evidence_digest=[],
        candidates_digest=[],
        prior_phase_outputs={},
        timing=timing,
        ads_note="verified keywords 1 of 3 requested — 2 still owed",
    )
    assert "AMAZON ADS LEDGER" in user
    assert "2 still owed" in user


def test_ads_api_requires_auth_and_serves_the_record(client) -> None:
    url = "/api/sessions/none/ads"
    assert client.get(url).status_code in (401, 403)
    token = client.post(
        "/api/auth/login", json={"username": "owner", "password": "hunter2"}
    ).json()["token"]
    headers = {"X-Auth-Token": token}
    created = client.post(
        "/api/sessions", headers=headers,
        json={"mode": "ads", "asin": "B0TESTBOOK", "min_keywords": 4},
    )
    assert created.status_code == 200, created.text
    sid = created.json()["session"]["id"]
    data = client.get(f"/api/sessions/{sid}/ads", headers=headers).json()
    assert data["mode"] == "ads"
    assert data["asin"] == "B0TESTBOOK"
    assert data["minimum_keywords"] == 4
    assert data["qualification"]["qualified"] == 0
    assert data["copy"]["combined"] == ""

    # The owner can state a target and record exhaustion; the plan downloads.
    res = client.post(
        f"/api/sessions/{sid}/ads/targets", headers=headers,
        json={"kind": "negative_keyword", "value": "free", "rationale": "no intent"},
    )
    assert res.status_code == 200, res.text
    res = client.post(
        f"/api/sessions/{sid}/ads/exhausted", headers=headers,
        json={"note": "autocomplete dry"},
    )
    assert res.status_code == 200
    plan = client.get(f"/api/sessions/{sid}/ads/plan.md", headers=headers)
    assert plan.status_code == 200
    assert "Amazon Ads keyword plan" in plan.text


def test_ads_api_rejects_an_invalid_book(client) -> None:
    token = client.post(
        "/api/auth/login", json={"username": "owner", "password": "hunter2"}
    ).json()["token"]
    res = client.post(
        "/api/sessions", headers={"X-Auth-Token": token},
        json={"mode": "ads", "asin": "nope", "min_keywords": 5},
    )
    assert res.status_code == 400
