"""Invented phases, declared better approaches and saved research skills.

The model may:
- invent a phase of its own when the prescribed phases do not cover a step
  that positively adds to the research ("invent_phase"),
- take a genuinely better way to do ONE part of the research when necessary
  ("better_approach") without dropping any phase or required field,
- save a proven better method as a skill for later research sessions
  ("save_skill") — shown to the model on every step of later runs.
"""
from __future__ import annotations

import pytest

from app.events import EventLog
from app.methodology import (
    P1_DISCOVERY,
    PHASE_ORDER,
    SKILL_ACTIONS,
    SPECS,
    Methodology,
    invented_phase_spec,
    normalize_invented_phase,
)
from app.prompts import build_system_prompt
from app.recovery import CheckpointStore
from app.reports import ReportStore
from app.research_data import OpportunityStore
from app.research_skills import (
    SAVE_SKILL,
    ResearchSkillStore,
    SkillError,
    normalize_skill,
    render_skills,
)
from app.sessions import SessionStore
from tests.test_research_runner import (
    PHASE_OUTPUTS,
    FakeModelReply,
    ScriptedModel,
    make_runner,
)


# --------------------------------------------------------------- skills store
def test_skill_store_saves_lists_and_updates_by_name(db) -> None:
    store = ResearchSkillStore(db)
    first = store.save(
        name="Review-gap mining",
        description="Read the leader and the best-rated small book together.",
        when_to_use="consumer_intelligence when reviews are thin",
        steps=["open the leader", "open the best-rated small one", "diff complaints"],
        evidence="3 complaints repeated only across the two books",
        phase="consumer_intelligence",
        origin_session_id="s1",
    )
    assert first.id > 0
    assert store.count() == 1
    listed = store.list()
    assert listed[0].name == "Review-gap mining"
    assert len(listed[0].steps) == 3

    # Re-saving the same name (case-insensitive, spaced) updates in place.
    updated = store.save(
        name="  review-gap   MINING ",
        description="Refined method.",
        when_to_use="consumer_intelligence",
        steps="1. leader\n2. small book\n3. diff",
        evidence="second run confirmed",
        phase="consumer_intelligence",
        origin_session_id="s2",
    )
    assert updated.id == first.id
    assert store.count() == 1
    assert store.get("Review-Gap Mining").description == "Refined method."
    assert store.get("Review-Gap Mining").steps == ["1. leader", "2. small book", "3. diff"]

    rendered = render_skills(store.list())
    assert "review-gap mining" in rendered.lower()
    assert "second run confirmed" in rendered
    assert "When to use:" in rendered


def test_skill_validation_refuses_an_empty_method() -> None:
    with pytest.raises(SkillError):
        normalize_skill({"name": "", "description": "x"})
    with pytest.raises(SkillError):
        normalize_skill({"name": "only a name"})
    ok = normalize_skill({"name": "M", "instructions": "step one\nstep two"})
    assert ok["steps"] == ["step one", "step two"]


def test_save_skill_is_available_in_every_phase() -> None:
    assert SAVE_SKILL in SKILL_ACTIONS
    for phase in PHASE_ORDER:
        assert SAVE_SKILL in SPECS[phase].allowed_actions, phase
    described = Methodology(None).describe()
    assert described["skill_actions"] == [SAVE_SKILL]
    assert described["invented_phases"]["key_prefix"] == "invented:"


# ---------------------------------------------------------- invented phases
def test_invented_phase_normalization_and_spec() -> None:
    meta = normalize_invented_phase({
        "name": "Used Price Sweep!",
        "purpose": "Measure used-copy prices on the leader.",
        "guidance": "Open each top result and record used prices.",
        "output_fields": ["price checks", "price_checks", "notes!"],
    })
    assert meta["key"] == "invented:used_price_sweep"
    assert meta["title"] == "Invented phase — Used Price Sweep!"
    assert meta["output_fields"] == ["price_checks", "notes"]

    spec = invented_phase_spec(
        name=meta["name"], purpose=meta["purpose"], guidance=meta["guidance"],
        output_fields=meta["output_fields"], parent_phase=P1_DISCOVERY,
    )
    assert spec.key == meta["key"]
    assert spec.output_contract == ("price_checks", "notes")
    assert spec.max_iterations == 0  # no cap
    assert spec.min_output_items == 0  # may honestly find nothing
    assert SAVE_SKILL in spec.allowed_actions
    assert "navigate" in spec.allowed_actions  # full action surface
    assert meta["name"] in spec.guidance

    with pytest.raises(ValueError):
        normalize_invented_phase({"purpose": "no name"})
    with pytest.raises(ValueError):
        normalize_invented_phase(42)
    # A plain string name still works (defaults the rest).
    plain = normalize_invented_phase("Cross-check Goodreads")
    assert plain["output_fields"] == ["findings"]


def test_system_prompt_documents_invention_approach_and_skills() -> None:
    skill = {
        "name": "Review-gap mining",
        "when_to_use": "consumer_intelligence",
        "description": "Read two books per niche.",
        "steps": ["leader", "small book"],
        "evidence": "worked in run 1",
    }
    text = build_system_prompt(P1_DISCOVERY, skills=[skill])
    assert "INVENTED PHASES" in text
    assert "invent_phase" in text
    assert "BETTER APPROACH" in text
    assert "better_approach" in text
    assert "save_skill" in text
    assert "SAVED SKILLS" in text
    assert "Review-gap mining" in text
    assert "worked in run 1" in text


# --------------------------------------------------------------- full runner
class _InventingModel(ScriptedModel):
    """Declares an invented phase, a better approach and saves a skill."""

    def __init__(self, script):
        super().__init__(script)
        self.invented = False
        self.approach_sent = False
        self.skill_sent = False
        self.systems: dict[str, list[str]] = {}
        self.custom_user: list[str] = []
        self.custom_calls = 0

    async def call(self, session_id, *, system: str, user: str, **k):
        if "This is a phase YOU invented" in system:
            self.custom_calls += 1
            self.custom_user.append(user)
            self.systems.setdefault("invented", []).append(system)
            return FakeModelReply({
                "price_checks": [
                    {"note": "used copies cost 40% less than new", "evidence_ids": []}
                ]
            })
        reply = await super().call(session_id, system=system, user=user, **k)
        for phase in PHASE_ORDER:
            if SPECS[phase].guidance[:40] in system:
                self.systems.setdefault(phase, []).append(system)
                break
        content = reply.content
        # 1. Invent a phase out of Phase 1 (control reply, no contract fields).
        if (
            "opportunity_discovery" in system
            and "Invented phase — Used Book Price Check" not in user
            and not self.invented
        ):
            self.invented = True
            return FakeModelReply({
                "invent_phase": {
                    "name": "Used Book Price Check",
                    "purpose": "Check whether used copies undercut the leaders",
                    "guidance": "Open two top results and compare used prices.",
                    "output_fields": ["price_checks"],
                },
                "activity_note": "Inventing a used-price check because no phase covers it",
            })
        # 2. Declare a better way to do one part of niching (keeps contract).
        if "aggressive_niching" in system and not self.approach_sent:
            self.approach_sent = True
            content["better_approach"] = {
                "part": "niche validation",
                "approach": "validate each niche with Amazon autocomplete before any search",
                "why": "autocomplete shows buyer language faster than a full search page",
            }
        # 3. Save the proven method as a skill (an action, then continue).
        if "consumer_intelligence" in system and not self.skill_sent:
            self.skill_sent = True
            content["actions"] = [{
                "action": "save_skill",
                "args": {
                    "name": "Used-price undercut check",
                    "when_to_use": "competitive_landscape when top sellers are expensive",
                    "description": "Compare used prices on the top two results first.",
                    "steps": ["open leader", "open second result", "compare used prices"],
                    "evidence": "used copies were 40% cheaper in this run",
                },
            }]
        return reply


@pytest.mark.asyncio
async def test_runner_runs_invented_phase_and_keeps_all_nine_phases(db, config) -> None:
    sessions = SessionStore(db, config)
    session = sessions.create(
        mode="prompt", prompt="research grief memoirs for adults", objective=""
    ).id
    model = _InventingModel(PHASE_OUTPUTS)
    runner = make_runner(db, config, model)
    await runner.run(session)

    assert sessions.require(session).status == "completed", (
        sessions.require(session).error
    )
    # The invented phase actually ran, with the custom contract.
    assert model.custom_calls >= 1
    cps = CheckpointStore(db)
    cp = cps.get(session, "phase_output:invented:used_book_price_check")
    assert cp is not None
    assert cp.payload["output"]["price_checks"][0]["note"].startswith("used copies")
    assert cp.payload["output"]["_phase"]["title"] == (
        "Invented phase — Used Book Price Check"
    )
    # All nine prescribed phases still ran in order (nothing dropped).
    normal = [p for p in model.calls if p in PHASE_ORDER]
    assert set(normal) == set(PHASE_ORDER)
    assert [PHASE_ORDER.index(p) for p in normal] == sorted(
        PHASE_ORDER.index(p) for p in normal
    )
    # The invented phase's output travels into later prompts.
    later = [
        u for p in ("aggressive_niching", "demand_validation")
        for u in model.user_prompts.get(p, [])
    ]
    assert any(
        "Invented phase — Used Book Price Check" in u
        and "used copies cost 40% less" in u
        for u in later
    )

    events = EventLog(db).tail(session)
    actions = [e.action for e in events]
    assert "invented_phase_started" in actions
    assert "invented_phase_completed" in actions
    meta = cps.get(session, "invented_phases")
    assert meta.payload["phases"][0]["name"] == "Used Book Price Check"

    # The better approach is recorded and shown in later system prompts.
    assert "better_approach_recorded" in actions
    assert "autocomplete before any search" in model.systems["consumer_intelligence"][0]
    # The method was saved as a cross-session skill.
    assert "skill_saved" in actions
    skill = ResearchSkillStore(db).get("Used-price undercut check")
    assert skill is not None and skill.origin_session_id == session
    assert len(skill.steps) == 3

    # The report still lands with its opportunity and trace.
    assert any(r.kind == "final" for r in ReportStore(db, config).list(session))
    assert OpportunityStore(db).count(session) == 1


@pytest.mark.asyncio
async def test_a_saved_skill_reaches_later_research_sessions(db, config) -> None:
    sessions = SessionStore(db, config)
    first = sessions.create(mode="prompt", prompt="research grief memoirs").id
    await make_runner(db, config, _InventingModel(PHASE_OUTPUTS)).run(first)
    assert sessions.require(first).status == "completed"

    # A brand-new session gets the saved skill in its system prompt.
    class _RecordingModel(ScriptedModel):
        def __init__(self, script):
            super().__init__(script)
            self.systems: list[str] = []

        async def call(self, session_id, *, system: str, user: str, **k):
            self.systems.append(system)
            return await super().call(session_id, system=system, user=user, **k)

    model = _RecordingModel(PHASE_OUTPUTS)
    second = sessions.create(mode="prompt", prompt="research estate planning").id
    await make_runner(db, config, model).run(second)
    assert sessions.require(second).status == "completed"
    assert any(
        "Used-price undercut check" in s
        and "SAVED SKILLS" in s
        and "compare used prices" in s
        for s in model.systems
    )


def test_report_trace_includes_invented_phase_rows() -> None:
    from app.report_model import _trace

    rows = _trace({
        "opportunity_discovery": {"signals": [{"topic": "x"}]},
        "invented:used_price_sweep": {
            "price_checks": [{"note": "ok"}],
            "_phase": {"title": "Invented phase — Used Price Sweep"},
        },
    })
    titles = [r["title"] for r in rows]
    assert "Invented phase — Used Price Sweep" in titles
    # Prescribed phases are still all present.
    assert len([r for r in rows if r["phase"] in PHASE_ORDER]) == len(PHASE_ORDER)


def test_invented_prompt_marks_the_invented_phase() -> None:
    meta = normalize_invented_phase({
        "name": "Used Book Price Check",
        "purpose": "Check used prices",
        "guidance": "Compare two books.",
        "output_fields": ["price_checks"],
    })
    spec = invented_phase_spec(
        name=meta["name"], purpose=meta["purpose"], guidance=meta["guidance"],
        output_fields=meta["output_fields"], parent_phase=P1_DISCOVERY,
    )
    text = build_system_prompt(
        meta["key"], spec=spec, title=meta["title"], invented=True,
    )
    assert "Invented phase — Used Book Price Check" in text
    assert "price_checks" in text
    assert "you are IN a phase you invented" in text
