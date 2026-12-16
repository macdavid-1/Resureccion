"""Output-token burn: what a step costs, and how it is counted.

A run went from ~1.4M output tokens over nearly five hours to ~22M over three,
while input stayed the same. Two independent reasons, both fixed here:

1. EVERY step owed the phase's whole analysis. An explore step only dispatches
   browser actions, yet the output contract was required on it too, so the
   model rewrote its entire findings document (and re-reasoned about it) on
   every single step of every phase. Now an explore step owes actions + a
   one-line note, and the analysis is written once on the committing step.

2. Usage was accounted by adding the CLIENT's cumulative total to a stored
   snapshot on every call. That is only correct while both sides start at the
   same zero; a resumed run, a re-prompt or a rebuilt client makes the stored
   total get added again and again. Accounting is now per call: each reply
   carries its own counts and they are added exactly once.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.config import Config
from app.methodology import P1_DISCOVERY, PhaseTiming
from app.model_client import ModelClient, ModelUsage
from app.prompts import build_user_prompt
from app.recovery import CheckpointStore
from app.research_runner import ResearchRunner


def _config(**overrides: Any) -> Config:
    cfg = Config()
    cfg.model_api_key = "test-key"
    cfg.model_base_url = "https://fake.invalid/api/v1"
    cfg.model_name = "test-model"
    cfg.model_timeout_seconds = 5
    cfg.model_vision_enabled = False
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


def _reply(usage: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={
        "choices": [{"message": {"content": json.dumps({"signals": []})}}],
        "usage": usage,
    })


# ------------------------------------------------------------------- prompt
def _prompt() -> str:
    return build_user_prompt(
        P1_DISCOVERY,
        mode="auto",
        objective="find niches",
        prompt_text="",
        marketplaces=["us"],
        marketplace_mode="auto",
        evidence_digest=[],
        candidates_digest=[],
        prior_phase_outputs={},
        timing=PhaseTiming(phase=P1_DISCOVERY, started_at="now"),
    )


def test_an_explore_step_is_asked_for_actions_only() -> None:
    """The cheap shape is spelled out, and re-emitting the analysis is
    explicitly forbidden — that rewrite is the output-token sink."""
    p = _prompt()
    assert "(a) EXPLORE" in p
    assert "(b) COMMIT" in p
    assert "do NOT repeat the analysis here" in p
    # The analysis contract is presented as the COMMIT shape, not every step.
    commit_at = p.index("(b) COMMIT")
    assert "signals" in p[commit_at:]


# -------------------------------------------------------------------- client
@pytest.mark.asyncio
async def test_each_reply_carries_its_own_usage_not_the_running_total() -> None:
    cfg = _config()
    bodies = [
        {"prompt_tokens": 100, "completion_tokens": 10, "cost": 0.001},
        {"prompt_tokens": 120, "completion_tokens": 20, "cost": 0.002},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return _reply(bodies.pop(0))

    client = ModelClient(cfg, transport=httpx.MockTransport(handler))
    first = await client.call("s1", system="s", user="u")
    second = await client.call("s1", system="s", user="u")
    assert first.call_usage.completion_tokens == 10
    assert second.call_usage.completion_tokens == 20
    # The cumulative view is still cumulative (other callers rely on it).
    assert second.usage.completion_tokens == 30


@pytest.mark.asyncio
async def test_a_reported_count_above_the_cap_is_surfaced_in_the_log() -> None:
    """A provider that claims more tokens than the request allowed is a
    finding, not something to quietly sum into the owner's totals."""
    cfg = _config(model_max_tokens=100)

    def handler(request: httpx.Request) -> httpx.Response:
        return _reply({"prompt_tokens": 50, "completion_tokens": 7_000, "cost": 0.0})

    events: list[tuple[str, dict[str, Any]]] = []

    class Events:
        def append(self, session_id: str, *, level: str = "info", actor: str = "",
                   action: str = "", detail: dict | None = None) -> None:
            events.append((action, detail or {}))

    client = ModelClient(cfg, events=Events(), transport=httpx.MockTransport(handler))  # type: ignore[arg-type]
    reply = await client.call("s1", system="s", user="u")
    assert reply.call_usage.completion_tokens == 7_000
    assert reply.usage.implausible_calls == 1
    assert [a for a, _ in events if a == "model_usage_over_limit"]
    detail = next(d for a, d in events if a == "model_usage_over_limit")
    assert detail["completion_tokens"] == 7_000 and detail["max_tokens"] == 100


def test_truncated_answers_no_longer_get_an_unbounded_retry_budget() -> None:
    """The ceiling for a retried cut-off answer is a sane 32k, not 64k, and the
    retry asks for a shorter answer instead of only more room."""
    from app import model_client

    assert model_client.MAX_TOKENS_CEILING == 32_768


# ------------------------------------------------------------ input budget
def test_evidence_prompt_compacts_census_rows_and_older_records() -> None:
    """The repeated EVIDENCE SO FAR section must not re-send every census
    item row on every call. Newest records stay full while they fit; older or
    bulky records keep their id and scalar measurements, and every id stays
    visible for citation."""
    from app.prompts import bound_evidence_digest

    newest = {
        "id": "a" * 32, "kind": "search_results", "marketplace": "us",
        "title": "search: dinosaur books", "url": "https://example.test/search",
        "captured_at": "now",
        "data": {"query": "dinosaur books", "result_count": 420, "results": [
            {"position": i, "asin": f"B0{i:08d}", "title": "A book title " * 3}
            for i in range(20)
        ]},
    }
    older = {
        "id": "b" * 32, "kind": "census", "marketplace": "us",
        "title": "discovery: Dinosaurs", "url": "https://example.test/census",
        "captured_at": "before",
        "data": {"category": "Dinosaurs", "items": [
            {"asin": f"B0{i:08d}", "title": "A book title " * 5, "review_count": i}
            for i in range(20)
        ], "strength": {"score": 0.4, "basis": "measured"}}
    }
    out = bound_evidence_digest([newest, older], budget_chars=5_000)
    by_id = {r["id"]: r for r in out}
    assert set(by_id) == {"a" * 32, "b" * 32}
    # The newest record fits, so its rows stay complete for this call.
    assert len(by_id["a" * 32]["data"]["results"]) == 20
    # Census item rows are replicated in MARKET CENSUS; never send them twice.
    census = by_id["b" * 32]
    assert "items" not in census["data"]
    assert census["data"]["_omitted"]["items"] == 20
    assert census["data"]["strength"]["score"] == 0.4


def test_older_evidence_keeps_scalars_and_omits_bulky_rows() -> None:
    from app.prompts import bound_evidence_digest

    rows = []
    for n in range(12):
        rows.append({
            "id": f"{n:032x}", "kind": "review_research", "marketplace": "us",
            "title": f"reviews {n}", "url": "https://example.test/x", "captured_at": "now",
            "data": {"asin": f"B0{n:08d}", "total_reviews": 900 + n,
                     "reviews": ["long review body " * 40 for _ in range(10)]},
        })
    out = bound_evidence_digest(rows, budget_chars=30_000)
    assert len(out) == 12  # no record is dropped from the citation surface
    assert out[0].get("compact") is not True  # newest fits in full
    assert any(r.get("compact") for r in out[1:])
    compact = next(r for r in out if r.get("compact"))
    assert compact["data"]["total_reviews"] >= 900
    assert compact["data"]["_omitted"]["reviews"] == 10


def test_read_evidence_returns_full_record_only_for_this_session() -> None:
    from types import SimpleNamespace

    rec = SimpleNamespace(
        session_id="s1",
        to_dict=lambda: {"id": "e" * 32, "data": {"items": [1, 2, 3]}},
    )
    store = SimpleNamespace(get=lambda eid: rec if eid == "e" * 32 else None)
    events = SimpleNamespace(append=lambda *a, **k: None)
    runner = SimpleNamespace(
        browser_evidence=store, events=events, _recent_action_results={},
    )
    ResearchRunner._read_evidence_action(runner, "s1", {"evidence_id": "e" * 32})
    entry = runner._recent_action_results["s1"][-1]
    assert entry["ok"] is True and '"items":[1,2,3]' in entry["summary"]
    ResearchRunner._read_evidence_action(runner, "other", {"evidence_id": "e" * 32})
    assert runner._recent_action_results["other"][-1]["ok"] is False


@pytest.mark.asyncio
async def test_discovery_chooser_prompt_stays_compact() -> None:
    from types import SimpleNamespace

    captured: dict[str, str] = {}

    class Model:
        is_configured = True

        async def call(self, session_id, *, system, user, **k):
            captured["user"] = user
            return SimpleNamespace(content={"paths": []})

    runner = SimpleNamespace(model=Model(), _cancelled=False, _pause_requested=False)
    choose = ResearchRunner._discovery_chooser(runner, "s1")
    frontier = [
        {"path": f"/gp/bestsellers/books/{i}", "label": "Category " * 12,
         "parent": "x", "depth": i % 4, "kind": "bsr_category"}
        for i in range(60)
    ]
    summary = {
        "categories_measured": 20, "minimum_required": 20, "depth_reached": 2,
        "measured_so_far": [
            {"category": f"Cat {i}", "strength": 0.5, "basis": "measured",
             "extra": "x" * 200}
            for i in range(20)
        ],
    }
    await choose(frontier, summary)
    user = captured["user"]
    assert len(user) <= 8_000
    assert user.startswith("DISCOVERY FRONTIER: ")
    assert '"frontier_total":60' in user
    assert '"basis"' not in user  # measured rows are reduced to category + score


# ------------------------------------------------------------------ accounting
def _runner(db, **attrs: Any) -> Any:
    runner = SimpleNamespace(
        checkpoints=CheckpointStore(db),
        _usage_prior={},
        _usage_prior_seen={},
    )
    for k, v in attrs.items():
        setattr(runner, k, v)
    return runner


def _session(db) -> str:
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO research_sessions (id, name, status, mode, created_at, updated_at,"
            " last_activity_at) VALUES ('s1', 'n', 'running', 'auto', '2025-01-01',"
            " '2025-01-01', '2025-01-01')"
        )
    return "s1"


def _call(prompt: int, completion: int) -> Any:
    return SimpleNamespace(
        call_usage=ModelUsage(calls=1, prompt_tokens=prompt, completion_tokens=completion),
        usage=ModelUsage(calls=1, prompt_tokens=prompt, completion_tokens=completion),
    )


def _total(runner: Any, session_id: str) -> dict[str, Any]:
    cp = runner.checkpoints.get(session_id, "model_usage")
    return dict(cp.payload) if cp else {}


def test_usage_is_added_once_per_call(db) -> None:
    sid = _session(db)
    runner = _runner(db)
    ResearchRunner._record_model_usage(runner, sid, _call(100, 200))
    ResearchRunner._record_model_usage(runner, sid, _call(150, 300))
    total = _total(runner, sid)
    assert total["calls"] == 2
    assert total["prompt_tokens"] == 250
    assert total["completion_tokens"] == 500


def test_a_resumed_run_does_not_re_add_the_stored_totals(db) -> None:
    """The old code added the client's cumulative total to the snapshot on
    every call; a resume (fresh runner, fresh client) then re-added everything
    already stored. Output counts ran away in exactly this shape."""
    sid = _session(db)
    first = _runner(db)
    ResearchRunner._record_model_usage(first, sid, _call(100, 200))
    ResearchRunner._record_model_usage(first, sid, _call(100, 200))
    assert _total(first, sid)["completion_tokens"] == 400

    resumed = _runner(db)  # new process, loads the checkpoint as the baseline
    ResearchRunner._record_model_usage(resumed, sid, _call(100, 200))
    assert _total(resumed, sid)["completion_tokens"] == 600
    assert _total(resumed, sid)["prompt_tokens"] == 300


def test_legacy_cumulative_replies_are_turned_into_deltas(db) -> None:
    """Test doubles and older callers only carry the cumulative usage; it must
    be counted as a delta, and asking twice with the same total adds nothing."""
    sid = _session(db)
    runner = _runner(db)

    def cumulative(calls: int, prompt: int, completion: int) -> Any:
        u = ModelUsage(calls=calls, prompt_tokens=prompt, completion_tokens=completion)
        return SimpleNamespace(usage=u)

    ResearchRunner._record_model_usage(runner, sid, cumulative(1, 100, 200))
    assert _total(runner, sid)["completion_tokens"] == 200
    ResearchRunner._record_model_usage(runner, sid, cumulative(2, 200, 400))
    assert _total(runner, sid)["completion_tokens"] == 400
    # Same cumulative total seen again (a salvage re-report): nothing added.
    ResearchRunner._record_model_usage(runner, sid, cumulative(2, 200, 400))
    assert _total(runner, sid)["completion_tokens"] == 400
    assert _total(runner, sid)["calls"] == 2
