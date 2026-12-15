"""Tests for the complete intelligence upgrade.

Covers, one block per upgrade:

1. evidence integrity — relevance, marketplace, claim accuracy, estimates,
   and the repair that removes an incorrect association;
2. AI-directed discovery — at least twenty categories, deeper levels, chart
   kinds, category strength (not rank), and lead validation;
3. historical intelligence — dated series, same-day de-duplication, movement;
4. eight-dimension scoring — all dimensions, honest basis labels;
5. adaptive investigation — unresolved questions and allocation;
6. independent agents — role separation, DeepSeek critic, assignments, and
   the rule that the critic never browses;
7. the runner integration — the audit runs before verification and the
   intelligence layer persists history/scores/watchlist;
8. the API/UX surface the owner reads.
"""
from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest

from app.agents import (
    DEFAULT_CRITIC_MODEL,
    ROLE_CRITIC,
    ROLE_RESEARCHER,
    ResearchTeam,
    parse_critic_reply,
    sanitize_assignments,
)
from app.ai_discovery import (
    AIDirectedCensus,
    category_strength,
    validate_discovery,
)
from app.claims import CLAIM_UNSUPPORTED, ClaimStore
from app.db import Database
from app.evidence_integrity import EvidenceAuditor
from app.integrity import IntegrityAssessmentStore
from app.investigation import allocate, assess
from app.market_history import (
    METRIC_BSR,
    METRIC_REVIEWS,
    SOURCE_ESTIMATE,
    SUBJECT_ASIN,
    SUBJECT_KEYWORD,
    HistoryStore,
    harvest_history,
    parse_rank,
)
from app.marketplace import AMAZON_MARKETPLACES
from app.research_data import CandidateStore
from app.scoring import DIMENSIONS, score_candidate
from app.sessions import SessionStore
from app.watchlist import STATUS_PROMOTED, STATUS_WATCHING, WatchlistStore
from tests.test_research_runner import make_runner


# ----------------------------------------------------------------- helpers
class FakeEvidenceStore:
    """Minimal evidence capture store returning stable ids."""

    def __init__(self) -> None:
        self.rows: list[SimpleNamespace] = []

    def create(self, **kwargs) -> SimpleNamespace:
        row = SimpleNamespace(id=uuid.uuid4().hex, **kwargs)
        self.rows.append(row)
        return row


def _evidence(eid: str, kind: str, *, marketplace: str = "us", title: str = "", data=None):
    return {
        "id": eid,
        "kind": kind,
        "marketplace": marketplace,
        "title": title,
        "url": f"https://www.amazon.com/dp/{eid}",
        "data": data or {},
    }


def _candidate(niche: str = "grief workbooks for widowers", marketplace: str = "us"):
    return SimpleNamespace(
        id="c1", niche=niche, marketplace=marketplace, status="discovered", meta={}
    )


@pytest.fixture()
def sid(db: Database, config) -> str:
    """A real research session (claims and scores carry a session FK)."""
    return SessionStore(db, config).create(
        mode="prompt", prompt="research grief workbooks", objective=""
    ).id


def _claim(store: ClaimStore, session: str, statement: str, kind: str, ids: list[str]):
    return store.create(
        session,
        kind=kind,
        statement=statement,
        evidence_ids=ids,
        candidate_id="c1",
    )


# ============================================================= 1. evidence
def test_evidence_audit_rejects_an_irrelevant_association(db: Database, sid: str):
    claims = ClaimStore(db)
    session = sid
    claim = _claim(
        claims, session,
        "Demand is strong for widowers' grief workbooks in the first year",
        "demand", ["e1"],
    )
    evidence = {
        "e1": _evidence(
            "e1", "search_results", title="sourdough starters",
            data={"query": "sourdough starter for beginners", "total_results": 900},
        )
    }
    auditor = EvidenceAuditor(None)
    report = auditor.audit_claim(claim, evidence=evidence, niche="grief workbooks")
    assert report.supported is False
    assert "e1" in report.dropped_ids
    assert any("not about this claim's subject" in r for r in report.reasons)


def test_evidence_audit_rejects_wrong_marketplace(db: Database, sid: str):
    claim = _claim(
        ClaimStore(db), sid,
        "Grief workbooks for widowers show 400 competing results",
        "competition", ["e1"],
    )
    evidence = {
        "e1": _evidence(
            "e1", "search_results", marketplace="uk",
            title="grief workbook for widowers",
            data={"query": "grief workbook for widowers", "total_results": 400},
        )
    }
    report = EvidenceAuditor(None).audit_claim(
        claim, evidence=evidence, niche="grief workbooks for widowers", marketplace="us"
    )
    assert report.supported is False
    assert any("uk evidence" in r for r in report.reasons)


def test_evidence_audit_checks_claim_accuracy_against_the_capture(db: Database, sid: str):
    claims = ClaimStore(db)
    good = _claim(
        claims, sid,
        "Grief workbooks for widowers print 420 results",
        "competition", ["e1"],
    )
    bad = _claim(
        claims, sid,
        "Grief workbooks for widowers print over 30,000 results",
        "competition", ["e1"],
    )
    evidence = {
        "e1": _evidence(
            "e1", "search_results", title="grief workbook for widowers",
            data={"query": "grief workbook for widowers", "total_results": 420},
        )
    }
    auditor = EvidenceAuditor(None)
    ok = auditor.audit_claim(
        good, evidence=evidence, niche="grief workbooks for widowers"
    )
    wrong = auditor.audit_claim(
        bad, evidence=evidence, niche="grief workbooks for widowers"
    )
    assert ok.supported is True, ok.reasons
    assert wrong.supported is False
    assert wrong.accuracy_ok is False
    assert any("30000" in r for r in wrong.reasons)


def test_evidence_audit_never_accepts_an_estimate_as_support(db: Database, sid: str):
    claim = _claim(
        ClaimStore(db), sid,
        "Grief workbooks for widowers sell 900 copies a month",
        "demand", ["e1"],
    )
    evidence = {
        "e1": _evidence(
            "e1", "kdspy_panel", title="KDSpy: grief workbooks for widowers",
            data={"query": "grief workbooks for widowers", "sales_estimate": 900},
        )
    }
    report = EvidenceAuditor(None).audit_claim(
        claim, evidence=evidence, niche="grief workbooks for widowers"
    )
    assert report.supported is False
    assert report.estimate_only is True
    assert any("estimates cannot carry" in r for r in report.reasons)


def test_evidence_audit_repairs_the_claim_and_records_the_rejection(db: Database, sid: str):
    claims = ClaimStore(db)
    assessments = IntegrityAssessmentStore(db)
    claim = _claim(
        claims, sid,
        "Widowers buy grief workbooks heavily in year one",
        "demand", ["e1"],
    )
    evidence = {
        "e1": _evidence(
            "e1", "search_results", title="sourdough starters",
            data={"query": "sourdough starter", "total_results": 5000},
        )
    }
    report = EvidenceAuditor(assessments).audit_candidate(
        sid,
        _candidate(),
        claims=claims.list(sid),
        evidence=evidence,
        claims_store=claims,
        min_ratio=0.75,
    )
    assert report.verdict == "fail"
    stored = claims.get(sid, claim.id)
    assert stored is not None
    assert stored.evidence_ids == []
    assert stored.status == CLAIM_UNSUPPORTED
    audits = assessments.list(sid, kind="evidence_audit")
    assert audits and audits[0].outcome == "fail"


# ============================================================ 2. discovery
class _DiscoveryPage:
    def __init__(self, path: str, links: list[dict[str, str]]) -> None:
        self.path = path
        self.links = links

    async def evaluate(self, js: str):
        if "gridItemRoot" in js:
            return [
                {
                    "position": i,
                    "asin": f"B{i:09d}",
                    "title": f"Book {i}",
                    "price": "$9.99",
                    "rating": 4.4,
                    "review_count": 60 * i,
                    "url": "",
                }
                for i in range(1, 7)
            ]
        return self.links


class _DiscoveryBrowser:
    """Fake Amazon: every node exposes two children until the depth cap."""

    def __init__(self) -> None:
        self.opened: list[str] = []

    async def open_marketplace(self, mkt, path: str):
        self.opened.append(path)
        links: list[dict[str, str]] = []
        depth = path.count("/")
        if len(self.opened) < 400:
            links = [
                {"text": f"Child {len(self.opened)}-{i}", "href": f"/b/{len(self.opened)}-{i}"}
                for i in range(2)
            ]
        return _DiscoveryPage(path, links)

    async def close_page(self, page) -> None:
        return None


@pytest.mark.asyncio
async def test_ai_discovery_measures_at_least_twenty_categories_deeper_than_one_level():
    store = FakeEvidenceStore()
    browser = _DiscoveryBrowser()
    census = AIDirectedCensus(
        browser, store,
        min_categories=20, max_categories=0, max_depth=4,
        items_per_category=6, time_budget_seconds=30,
    )
    res = await census.run(
        session_id="s1", marketplaces=[AMAZON_MARKETPLACES["us"]]
    )
    assert res.visited_nodes >= 20
    assert res.depth_reached >= 2          # subcategories, not one flat hop
    assert res.charts_captured >= 1        # the Best Sellers chart
    # New Releases is the model's live Phase 1 investigation, not a backend walk.
    assert "/gp/new-releases/books" not in browser.opened
    assert res.categories
    strength = res.categories[0]["strength"]
    assert strength["basis"] == "measured"
    assert "not from category rank" in strength["note"]
    assert all(c["depth"] is not None for c in res.categories)


@pytest.mark.asyncio
async def test_ai_discovery_lets_the_model_direct_the_walk():
    store = FakeEvidenceStore()
    browser = _DiscoveryBrowser()
    calls = {"n": 0}

    async def chooser(frontier, summary):
        calls["n"] += 1
        return {"paths": [frontier[-1]["path"]] if frontier else []}

    census = AIDirectedCensus(
        browser, store,
        min_categories=4, max_depth=3, items_per_category=5,
        time_budget_seconds=30, chooser=chooser,
    )
    res = await census.run(
        session_id="s1", marketplaces=[AMAZON_MARKETPLACES["us"]]
    )
    assert calls["n"] >= 1
    assert res.ai_directed_prompts >= 1
    assert res.visited_nodes >= 4


def test_new_releases_is_not_a_backend_seed():
    from app.ai_discovery import SEED_PATHS

    paths = [path for _label, path in SEED_PATHS]
    assert "/gp/bestsellers/books" in paths
    assert "/gp/new-releases/books" not in paths


def test_category_strength_is_buyer_activity_not_rank():
    weak = category_strength([{"review_count": None, "price": None} for _ in range(5)])
    strong = category_strength(
        [{"review_count": 900, "price": "$9.99", "rating": 4.6} for _ in range(5)]
    )
    assert weak["score"] is None and weak["basis"] == "inferred"
    assert "rank alone does not prove demand" in weak["note"]
    assert strong["basis"] == "measured"
    assert strong["score"] > 0.5


def test_validate_discovery_requires_amazon_side_confirmation():
    full = validate_discovery(
        "grief workbooks for widowers",
        autocomplete=["grief workbook for widowers", "grief workbook for widowers 2025"],
        search_total=420,
        top10_reviews=[40, 120, 300],
        top10_bsr=[1200, 4000],
    )
    assert full.verdict == "validated"
    missing = validate_discovery(
        "grief workbooks for widowers",
        autocomplete=[],
        search_total=None,
        top10_reviews=[],
        top10_bsr=[],
    )
    assert missing.verdict == "unvalidated"
    assert any("autocomplete" in n for n in missing.notes)
    assert any("printed search total" in n for n in missing.notes)


# ============================================================= 3. history
def test_history_dedupes_the_same_day_and_compares_dated_series(db: Database):
    store = HistoryStore(db)
    store.record(
        SUBJECT_ASIN, "B00TEST001", METRIC_BSR, 8000,
        marketplace="us", observed_on="2026-01-01",
    )
    store.record(
        SUBJECT_ASIN, "B00TEST001", METRIC_BSR, 12000,
        marketplace="us", observed_on="2026-01-01",
    )  # same day + source: updates, never duplicates
    store.record(
        SUBJECT_ASIN, "B00TEST001", METRIC_BSR, 4000,
        marketplace="us", observed_on="2026-01-20",
    )
    points = store.series("B00TEST001", subject_kind=SUBJECT_ASIN, metric=METRIC_BSR)
    assert len(points) == 2
    assert points[0].value == 12000  # last reading of that day wins

    movements = store.compare("B00TEST001", subject_kind=SUBJECT_ASIN, days=3650)
    bsr = [m for m in movements if m.metric == METRIC_BSR][0]
    assert bsr.previous == 12000 and bsr.latest == 4000
    assert bsr.direction == "improving"
    assert bsr.pct == pytest.approx(-66.7, abs=0.2)


def test_history_keeps_estimates_in_a_separate_series(db: Database):
    store = HistoryStore(db)
    store.record(SUBJECT_ASIN, "B00TEST002", METRIC_BSR, 5000, observed_on="2026-02-01")
    store.record(
        SUBJECT_ASIN, "B00TEST002", METRIC_BSR, 9000,
        observed_on="2026-02-01", source=SOURCE_ESTIMATE,
    )
    measured = store.series("B00TEST002", metric=METRIC_BSR, source="measured")
    estimate = store.series("B00TEST002", metric=METRIC_BSR, source="estimate")
    assert [p.value for p in measured] == [5000]
    assert [p.value for p in estimate] == [9000]


def test_parse_rank_reads_amazon_rank_text():
    assert parse_rank("#1,234 in Books") == 1234
    assert parse_rank(4200) == 4200
    assert parse_rank(None) is None
    assert parse_rank("no rank") is None


def test_harvest_history_turns_captures_into_dated_observations(db: Database):
    class Store:
        def list(self, session_id, limit=5000):
            return [
                SimpleNamespace(
                    id="ev1", kind="product_page", marketplace="us",
                    captured_at="2026-03-01T10:00:00Z",
                    data={
                        "asin": "B00HARVEST1",
                        "best_seller_rank": "#2,400 in Books",
                        "review_count": 310,
                        "price": "$11.99",
                    },
                ),
                SimpleNamespace(
                    id="ev2", kind="search_results", marketplace="us",
                    captured_at="2026-03-01T10:05:00Z",
                    data={
                        "query": "grief workbook for widowers",
                        "total_results": 420,
                        "results": [{"review_count": 50}, {"review_count": 90}],
                    },
                ),
            ]

    history = HistoryStore(db)
    written = harvest_history(history, "s1", browser_evidence=Store())
    assert written["asin"] >= 3 and written["keyword"] >= 2
    asin_rows = history.series("B00HARVEST1", subject_kind=SUBJECT_ASIN)
    assert {p.metric for p in asin_rows} >= {METRIC_BSR, METRIC_REVIEWS}
    kw = history.series("grief workbook for widowers", subject_kind=SUBJECT_KEYWORD)
    assert kw and any(p.value == 420 for p in kw)


# ============================================================= 4. scoring
def _rich_evidence():
    return [
        _evidence(
            "e1", "search_results", title="grief workbook for widowers",
            data={
                "query": "grief workbook for widowers",
                "total_results": 420,
                "results": [{"review_count": 40}, {"review_count": 120}],
            },
        ),
        _evidence(
            "e2", "product_page", title="A grief workbook",
            data={
                "asin": "B01", "review_count": 120, "price": "$9.99",
                "rating": 4.4, "best_seller_rank": 4000,
            },
        ),
        _evidence("e3", "reviews", title="reviews", data={"reviews": [{"rating": 2}]}),
    ]


def test_scoring_covers_all_eight_dimensions_with_honest_bases(db: Database, sid: str):
    claims = ClaimStore(db)
    _claim(claims, sid, "Readers complain the workbooks skip the first year", "consumer_need", ["e3"])
    card = score_candidate(
        _candidate(),
        claims=claims.list(sid),
        evidence=_rich_evidence(),
        whitespace=SimpleNamespace(score=0.7, demand=0.7, competition=0.4),
        verification=SimpleNamespace(confidence=0.6),
    )
    assert set(card.dimensions) == set(DIMENSIONS)
    assert card.composite is not None and 0.0 <= card.composite <= 1.0
    assert card.dimensions["demand"].basis == "measured"
    assert card.dimensions["reader_dissatisfaction"].basis == "measured"
    # Nothing measured for price? It IS measured here; risk is inferred.
    assert card.dimensions["market_risks"].basis in ("measured", "inferred")
    assert 0.0 <= card.measured_share <= 1.0


def test_scoring_marks_an_estimate_only_profile_as_estimate():
    card = score_candidate(
        _candidate(),
        claims=[],
        evidence=[
            _evidence(
                "k1", "kdspy_panel", title="KDSpy: grief workbooks",
                data={"query": "grief workbook", "sales_estimate": 400},
            )
        ],
    )
    assert card.dimensions["demand"].basis == "estimate"
    assert card.composite is not None
    assert card.measured_share == 0.0
    assert "measured" in card.summary


def test_scoring_without_evidence_is_unscored_not_invented():
    card = score_candidate(_candidate(), claims=[], evidence=[])
    assert card.composite is None
    assert card.verdict == "unscored"
    for d in card.dimensions.values():
        assert d.score is None or d.basis == "inferred"


# ======================================================= 5. investigation
def test_investigation_finds_gaps_and_allocates_to_open_questions():
    candidates = [
        SimpleNamespace(id="c1", niche="grief workbooks for widowers", status="discovered"),
        SimpleNamespace(id="c2", niche="grief workbooks for nurses", status="verified"),
    ]
    claims = {
        "c1": [
            SimpleNamespace(kind="demand", status="unsupported", statement="demand", evidence_ids=[])
        ],
        "c2": [],
    }
    kinds = {"c1": set(), "c2": {"search_results", "product_page", "reviews", "autocomplete"}}
    targets = assess(
        candidates,
        claims_by_candidate=claims,
        evidence_kinds_by_candidate=kinds,
        whitespace_by_candidate={"c1": SimpleNamespace(score=0.6), "c2": SimpleNamespace(score=0.8)},
        verification_by_candidate={"c2": SimpleNamespace(confidence=0.8)},
    )
    by_id = {t.candidate_id: t for t in targets}
    assert by_id["c1"].gaps                      # missing measurements are named
    assert any("demand" in g for g in by_id["c1"].gaps)
    allocation = allocate(targets, capacity=3)
    # Every target with an open question gets a slot first; capacity is a cap.
    assert allocation["c1"] >= 1
    assert sum(allocation.values()) <= 3


# ========================================================== 6. agents
def test_roles_separate_the_critic_onto_another_model_family(config):
    team = ResearchTeam(config)
    roles = team.describe()
    assert roles[ROLE_RESEARCHER]["model"] == config.model_name
    assert roles[ROLE_CRITIC]["model"] == DEFAULT_CRITIC_MODEL
    assert roles[ROLE_CRITIC]["model"] != roles[ROLE_RESEARCHER]["model"]
    assert roles[ROLE_CRITIC]["uses_browser"] is False
    assert roles["evidence_auditor"]["uses_browser"] is False


def test_critic_reply_parses_assignments_and_fatal_verdicts():
    review = parse_critic_reply(
        {
            "summary": "the demand case is one outlier",
            "challenges": ["the 4,000 BSR belongs to one book"],
            "alternative_explanations": ["a seasonal spike"],
            "weaknesses": ["no reviews read"],
            "disprove_attempts": ["check whether the top seller is a reissue"],
            "assignments": [
                {"action": "read_reviews", "args": {"asin": "B01"}, "why": "complaints"},
                {"action": "delete_everything", "args": {}, "why": "not an allowed verb"},
            ],
            "verdicts": [
                {"niche": "grief workbooks", "verdict": "disprove", "fatal": True,
                 "reason": "one book carries the signal"},
            ],
        },
        model="deepseek-ai/DeepSeek-V4-Flash",
    )
    assert [a.action for a in review.assignments] == ["read_reviews"]
    assert review.fatal_niches == ["grief workbooks"]
    assert review.verdict_for("grief workbooks").fatal is True
    # 0 = no ceiling (the capability filter still applies): the critic decides
    # how many checks it needs, while a positive limit is a caller's budget.
    uncapped = sanitize_assignments(review.assignments, limit=0)
    assert [a.action for a in uncapped] == ["read_reviews"]
    assert sanitize_assignments(review.assignments, limit=1) == uncapped


@pytest.mark.asyncio
async def test_critic_review_uses_its_own_model_and_never_touches_a_browser(config):
    seen: dict = {}

    class Model:
        is_configured = True

        async def call(self, session_id, **kwargs):
            seen.update(kwargs)
            return SimpleNamespace(
                content={
                    "summary": "challenged",
                    "challenges": ["c"],
                    "verdicts": [],
                    "assignments": [],
                },
                raw="{}",
            )

    team = ResearchTeam(config, Model())
    review = await team.critic_review("s1", dossier={"candidates": []})
    assert review is not None
    assert seen["model"] == DEFAULT_CRITIC_MODEL
    assert not hasattr(team, "browser")
    assert seen["system"].find("NO browser") != -1


# ===================================================== 7. runner wiring
def test_evidence_audit_runs_before_verification_and_rejects_unsupported(db, config):
    session = SessionStore(db, config).create(
        mode="prompt", prompt="research grief workbooks", objective=""
    )
    runner = make_runner(db, config, model=None)
    cand = runner.candidates.create(
        session.id, niche="grief workbooks for widowers", marketplace="us"
    )
    runner.claims.create(
        session.id, kind="demand",
        statement="Widowers buy grief workbooks in huge numbers",
        evidence_ids=[], candidate_id=cand.id,
    )
    runner._evidence_audit_candidate(
        session.id, cand, evidence_by_id={}
    )
    stored = runner.candidates.get(session.id, cand.id)
    assert stored.status == "rejected"
    reports = runner._audit_reports[session.id]
    assert reports[cand.id].verdict == "fail"


def test_intelligence_layer_persists_history_scores_and_watchlist(db, config):
    sessions = SessionStore(db, config)
    session = sessions.create(mode="prompt", prompt="research grief workbooks", objective="")
    runner = make_runner(db, config, model=None)
    cand = runner.candidates.create(
        session.id, niche="grief workbooks for widowers", marketplace="us"
    )
    runner.browser_evidence.create(
        session_id=session.id, marketplace="us", kind="product_page",
        url="https://www.amazon.com/dp/B0INTEL1",
        title="grief workbook",
        data={
            "asin": "B0INTEL1", "best_seller_rank": 4200,
            "review_count": 220, "price": "$10.99",
        },
    )
    runner.claims.create(
        session.id, kind="demand",
        statement="Grief workbooks for widowers print 420 results",
        evidence_ids=[], candidate_id=cand.id,
    )

    import asyncio

    asyncio.get_event_loop_policy().new_event_loop()
    asyncio.run(
        runner._intelligence_upgrade(session.id, sessions.require(session.id), {})
    )

    assert runner.history.count() >= 2
    assert runner.watchlist.count(status=STATUS_WATCHING) == 1
    with db.read() as conn:
        scores = conn.execute(
            "SELECT * FROM opportunity_scores WHERE session_id = ?", (session.id,)
        ).fetchall()
    assert scores and scores[0]["composite"] is not None


# ============================================================= 8. API/UX
def _login(client) -> dict:
    res = client.post("/api/auth/login", json={"username": "owner", "password": "hunter2"})
    return {"X-Auth-Token": res.json()["token"]}


def test_session_intelligence_endpoint_returns_every_section(client):
    h = _login(client)
    created = client.post(
        "/api/sessions", headers=h,
        json={"mode": "prompt", "prompt": "research grief workbooks"},
    )
    sid = created.json()["session"]["id"]
    res = client.get(f"/api/sessions/{sid}/intelligence", headers=h)
    assert res.status_code == 200
    body = res.json()
    for key in (
        "evidence_audit", "critic", "scores", "movements", "historical",
        "watchlist", "investigation", "confidence",
    ):
        assert key in body
    assert client.get("/api/sessions/nope/intelligence", headers=h).status_code == 404


def test_watchlist_api_is_owner_only_and_never_duplicates(client):
    assert client.get("/api/watchlist").status_code in (401, 403)
    h = _login(client)
    first = client.post(
        "/api/watchlist", headers=h,
        json={"niche": "Grief workbooks for widowers", "marketplace": "us",
              "reason": "promising but thin evidence"},
    )
    assert first.status_code == 200
    entry = first.json()["entry"]
    again = client.post(
        "/api/watchlist", headers=h,
        json={"niche": "grief workbooks for widowers", "marketplace": "us"},
    )
    assert again.json()["entry"]["id"] == entry["id"]
    listed = client.get("/api/watchlist", headers=h).json()
    assert listed["count"] == 1
    status = client.post(
        f"/api/watchlist/{entry['id']}/status", headers=h, json={"status": "promoted"}
    )
    assert status.status_code == 200
    assert status.json()["entry"]["status"] == "promoted"


def test_schema_has_the_new_durable_tables(db: Database):
    with db.read() as conn:
        names = {
            r["name"]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        version = conn.execute("SELECT version FROM schema_version").fetchone()
    for table in (
        "market_history", "watchlist", "watchlist_reviews",
        "critic_reviews", "opportunity_scores",
    ):
        assert table in names
    assert int(version["version"]) >= 12
