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
    P5_DEMAND,
    PHASE_ORDER,
    SKILL_ACTIONS,
    SPECS,
    Methodology,
    apply_better_approach_spec,
    invented_phase_spec,
    normalize_better_approach,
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
    assert "executable override" in text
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
        # 2. Declare a better way to do one part of demand validation (keeps
        #    contract). It carries steps, an extra output field and an action
        #    that the runner must run right away.
        if "aggressive_niching" in system and not self.approach_sent:
            self.approach_sent = True
            content["better_approach"] = {
                "part": "niche validation",
                "phase": "demand_validation",
                "approach": "validate each niche with Amazon autocomplete before any search",
                "why": "autocomplete shows buyer language faster than a full search page",
                "steps": [
                    "open Amazon autocomplete for the niche head term",
                    "record the suggested variants",
                ],
                "output_fields": ["autocomplete_checks"],
                "actions": [{
                    "action": "record_observation",
                    "args": {"note": "autocomplete check via better approach"},
                }],
            }
        # The better approach is applied to demand_validation: its steps are
        # the operative method there and its extra field is now required, so
        # the model emits it.
        if "demand_validation" in system and "BETTER APPROACH IN FORCE" in system:
            content.setdefault("autocomplete_checks", [{
                "niche": "sudden-loss grief memoirs",
                "term": "grief memoir for adult children",
                "variants": ["grief journal", "grief workbook"],
                "evidence_ids": self._cited_ids(user),
            }])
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

    # The better approach was APPLIED, not only noted:
    assert "better_approach_recorded" in actions
    assert "better_approach_rejected" not in actions
    # 1. Its own action ran right away through the normal action pipeline.
    assert any(
        e.action == "agent_observation"
        and "autocomplete check via better approach" in str(e.detail)
        for e in events
    )
    # 2. Its steps are the operative method for the targeted phase.
    dv_system = model.systems[P5_DEMAND][0]
    assert "BETTER APPROACH IN FORCE" in dv_system
    assert "open Amazon autocomplete for the niche head term" in dv_system
    assert "Default guidance for the rest of this phase" in dv_system
    # 3. Its extra output field was added to the phase contract and enforced:
    assert "autocomplete_checks" in dv_system.split("Required output JSON fields:")[1].split("Optional keys")[0]
    dv_out = cps.get(session, f"phase_output:{P5_DEMAND}")
    assert dv_out is not None
    assert dv_out.payload["output"]["autocomplete_checks"][0]["term"] == (
        "grief memoir for adult children"
    )
    # The stored override is executable data (steps, fields, target phase).
    saved_approach = cps.get(session, "better_approaches")
    item = saved_approach.payload["items"][0]
    assert item["target"] == P5_DEMAND
    assert len(item["steps"]) == 2
    assert item["output_fields"] == ["autocomplete_checks"]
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


# ---------------------------------------------------- better approach (real)
def test_better_approach_normalization_and_application() -> None:
    norm = normalize_better_approach(
        {
            "part": "niche validation",
            "approach": "validate with Amazon autocomplete first",
            "why": "search pages are noisy for this check",
            "steps": ["open autocomplete", "record variants"],
            "output_fields": ["autocomplete_checks"],
        },
        current_phase=P5_DEMAND,
    )
    assert norm["phase"] == P5_DEMAND
    assert norm["steps"] == ["open autocomplete", "record variants"]
    assert norm["output_fields"] == ["autocomplete_checks"]

    base = SPECS[P5_DEMAND]
    applied = apply_better_approach_spec(base, [norm])
    assert "BETTER APPROACH IN FORCE" in applied.guidance
    assert "open autocomplete" in applied.guidance
    assert "niche validation" in applied.guidance
    # The default guidance stays available for the rest of the phase.
    assert base.guidance[:60] in applied.guidance
    # The extra field is now part of the required contract; nothing is lost.
    assert applied.output_contract == base.output_contract + (
        "autocomplete_checks",
    )
    assert applied.allowed_actions == base.allowed_actions
    assert applied.min_evidence == base.min_evidence
    assert applied.output_contract[0] == base.output_contract[0]
    assert base.output_contract == SPECS[P5_DEMAND].output_contract

    # It must be necessary and concrete, and it may never drop a part.
    with pytest.raises(ValueError):
        normalize_better_approach(
            {"approach": "x", "steps": ["y"]}, current_phase=P5_DEMAND
        )
    with pytest.raises(ValueError):
        normalize_better_approach(
            {"approach": "x", "why": "needed"}, current_phase=P5_DEMAND
        )
    with pytest.raises(ValueError):
        normalize_better_approach(
            {
                "approach": "x",
                "why": "needed",
                "steps": ["y"],
                "skip_phases": ["opportunity_gap"],
            },
            current_phase=P5_DEMAND,
        )
    with pytest.raises(ValueError):
        normalize_better_approach("just a note", current_phase=P5_DEMAND)


def test_better_approach_is_only_accepted_when_necessary_and_limited(
    db, config
) -> None:
    sessions = SessionStore(db, config)
    session = sessions.create(
        mode="prompt", prompt="research grief memoirs"
    ).id
    runner = make_runner(db, config, ScriptedModel(PHASE_OUTPUTS))
    # No 'why' -> rejected (a better approach must be necessary).
    assert runner._capture_better_approach(
        session, P5_DEMAND,
        {"better_approach": {"approach": "x", "steps": ["y"]}},
    ) is None
    # No concrete procedure -> rejected (it must be a way to carry it out).
    assert runner._capture_better_approach(
        session, P5_DEMAND,
        {"better_approach": {"approach": "x", "why": "needed"}},
    ) is None
    # Dropping a phase or gate -> rejected.
    assert runner._capture_better_approach(
        session, P5_DEMAND,
        {"better_approach": {
            "approach": "x", "why": "needed", "steps": ["y"],
            "skip_phases": ["opportunity_gap"],
        }},
    ) is None
    good = {
        "better_approach": {
            "part": "demand check",
            "approach": "use autocomplete first",
            "why": "search pages are noisy here",
            "steps": ["open autocomplete"],
            "output_fields": ["autocomplete_checks"],
        }
    }
    first = runner._capture_better_approach(session, P5_DEMAND, good)
    assert first is not None and first["target"] == P5_DEMAND
    # One override per part; no duplicate.
    assert runner._capture_better_approach(session, P5_DEMAND, good) is None
    # The targeted phase's spec actually carries the override.
    applied = runner._approach_applied_spec(session, SPECS[P5_DEMAND])
    assert "use autocomplete first" in applied.guidance
    assert "autocomplete_checks" in applied.output_contract
    # The limit (3 per run) keeps it to genuinely necessary cases.
    for i in range(2):
        assert runner._capture_better_approach(
            session, P5_DEMAND,
            {"better_approach": {
                "part": f"part {i}",
                "approach": f"method {i}",
                "why": "needed",
                "steps": ["do it"],
            }},
        ) is not None
    assert runner._capture_better_approach(
        session, P5_DEMAND,
        {"better_approach": {
            "part": "fourth", "approach": "m", "why": "needed",
            "steps": ["do"],
        }},
    ) is None
    rejected = [
        e for e in EventLog(db).tail(session)
        if e.action == "better_approach_rejected"
    ]
    assert len(rejected) == 5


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
