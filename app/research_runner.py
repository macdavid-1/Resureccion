"""The research orchestrator.

Executes the deterministic methodology (app/methodology.py) phase by phase:

- model reasons inside the phase contract (prompts from app/prompts.py),
- requested browser actions are executed through the whitelisted executor
  (app/actions.py) and fresh evidence is re-fed to the model,
- exit gates (min evidence, required output fields) must pass before the
  runner advances — the model cannot skip the methodology,
- every model iteration is checkpointed, journaled, and budgeted
  (no iteration cap + STALL_LIMIT anti-stall pivot),
- auth walls / browser crashes / model failures pause or downgrade the run
  safely and durably; nothing is lost to a restart,
- final opportunities are validated against the opportunity contract and
  persisted only after surviving the methodology.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import re
import time
import traceback
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

from app.actions import ActionError, ActionExecutor, AuthPauseRequired
from app.adjacency import gather_neighbors
from app.agents import ROLE_CRITIC, ResearchTeam, sanitize_assignments
from app.ai_discovery import AIDirectedCensus, CHOOSER_PROMPT_PREFIX
from app.agent import AgentStateStore
from app.artifacts import ArtifactStore
from app.browser_manager import BrowserManager, BrowserManagerError
from app.browser_store import BrowserAuthStore, BrowserEvidenceStore, LoginWindowStore
from app.census import CategoryCensus
from app.claims import ClaimStore, estimate_evidence_ids
from app.config import Config
from app.db import Database
from app.events import EventLog
from app.evidence_capture import EvidenceCollector
from app.evidence_integrity import EvidenceAuditor
from app.filters import CandidateFilterEngine
from app.final_dive import (
    DEFAULT_MAX_COMPETITION,
    FinalCandidateDive,
    order_for_marketplace,
)
from app.integrity import KIND_CRITIC, KIND_SYNTHESIS, IntegrityAssessmentStore
from app.investigation import allocate as allocate_investigation
from app.investigation import assess as assess_investigation
from app.investigation import directive_lines as investigation_lines
from app.kdp_risk import record_keyword_screening, screen_keywords
from app.market_history import HistoryStore, harvest_history, movement_lines
from app.market_memory import MarketMemoryStore, harvest_session
from app.marketplace import (
    Marketplace,
    normalize_marketplace_codes,
    resolve_plan,
    select_auto,
)
from app.ads_manager import (
    ADS_MODE,
    AdsStore,
    ads_brief,
    ingest_reply as ingest_ads_reply,
)
from app.methodology import (
    EVIDENCE_ACTIONS,
    EXTERNAL_ACTIONS,
    MAX_BETTER_APPROACHES_PER_RUN,
    MAX_INVENTED_PHASE_DEPTH,
    P1_DISCOVERY,
    P2_NICHING,
    P3_COMPETITION,
    P4_CONSUMER,
    P5_DEMAND,
    P6_GAP,
    P8_ADVERSARIAL,
    P9_SYNTHESIS,
    PHASE_ORDER,
    PHASE_TITLES,
    SESSION_PHASE_BY_METHOD_PHASE,
    SPECS,
    STALL_LIMIT,
    PhaseTiming,
    focus_pivot_directive,
    apply_better_approach_spec,
    invented_phase_spec,
    normalize_better_approach,
    normalize_invented_phase,
    validate_opportunity,
)
from app.model_client import (
    ModelClient,
    ModelConfigError,
    ModelContractError,
    ModelError,
    ModelReply,
    ModelRequestError,
    ModelUsage,
    _extract_json,
)
from app.owner_messages import OwnerMessageStore
from app.product_rules import screen_niche
from app.prompts import bound_evidence_digest, build_system_prompt, build_user_prompt
from app.quality_gates import QualityGateRunner
from app.record_edits import RECORD_ACTIONS, RecordEditError, RecordEditor
from app.recovery import CheckpointStore, ErrorStateStore
from app.redact import redact
from app.reports import ReportStore
from app.research_data import (
    CAND_DISCOVERED,
    CAND_REJECTED,
    CAND_VERIFIED,
    CandidateStore,
    EvidenceStore,
    ObservationStore,
    OpportunityStore,
    ResearchNoteStore,
    VerificationStore,
)
from app.research_memory import REMEMBER, ResearchMemoryStore
from app.research_skills import (
    SAVE_SKILL,
    ResearchSkillStore,
    SkillError,
    normalize_skill,
)
from app.scoring import ScoreCard, compare_cards, score_candidate
from app.search_totals import competition_text, results_captured, search_total
from app.sessions import SessionStore
from app.thresholds import get_thresholds
from app.timeutil import iso_now
from app.timing import TaskType, TimingTracker
from app.trace import (
    KIND_BROWSER,
    KIND_CANDIDATE,
    KIND_DISCOVERY,
    KIND_OWNER,
    KIND_PHASE,
    KIND_PIVOT,
    KIND_RECOVERY,
    KIND_REPORT,
    KIND_VERIFICATION,
    ActivityTrace,
    browser_text,
    candidate_created_text,
    candidate_rejected_text,
    candidate_verified_text,
    focus_pivot_text,
    marketplace_text,
    phase_text,
    pivot_text,
    recovery_text,
    verification_text,
)
from app.verification import VerificationEngine, evidence_for_candidate
from app.watchlist import STATUS_PROMOTED, WatchlistStore
from app.whitespace import WhitespaceScore, compute_whitespace, priority_lines

# Extra corrective retries per model iteration when the reply violates the
# phase's output contract (missing required top-level fields). The retry
# restates the contract explicitly; whatever JSON the model still produced
# after the retries is salvaged and flows through the normal gate machinery.
# A missing field is a degraded iteration — research NEVER pauses for it.
_CONTRACT_REPAIR_ATTEMPTS = 1

# Notes accepted from a single model reply (there is no session-wide cap:
# app.research_data.MAX_NOTES_PER_SESSION is 0 by default). Bounded so one
# malformed runaway reply cannot flood the session or the report.
_MAX_NOTES_PER_REPLY = 12

# Unexpected errors inside a run are RECOVERED this many times before the
# session is marked failed. The retry re-enters the methodology at its
# durable checkpoint cursor (completed phases reused, the interrupted
# phase resumed from its own iteration checkpoint), so a heal costs one
# extra attempt — never research quality. See ResearchRunner._self_heal.
_SELF_HEAL_ATTEMPTS = 3

# Consecutive FAILED model iterations (transport, 429/5xx, truncated or
# unparseable JSON) a phase absorbs before the session pauses. One bad reply
# must never pause a multi-hour run — the iteration is simply retried — but a
# genuinely dead endpoint must not silently burn the whole iteration budget
# and produce an empty report either. Three failures is roughly two minutes
# of real backoff: the blip is gone, or the owner needs to act.
_MODEL_FAILURE_LIMIT = 3

# Keys a model may add on top of the phase contract that are control or
# annotation data, never analysis: they are stripped before a phase's output
# is committed, so they never come back to the model as "prior decisions" and
# never bloat a checkpoint.
_CONTROL_KEYS = frozenset(
    {
        "goto_phase", "actions", "activity_note", "notes", "memory",
        "invent_phase", "better_approach",
    }
)


def _better_approach_actions(content: Any) -> list[dict[str, Any]]:
    """The actions a reply's better_approach wants run right away."""
    raw = content.get("better_approach") if isinstance(content, dict) else None
    if not isinstance(raw, dict):
        return []
    acts = raw.get("actions")
    if not isinstance(acts, list):
        return []
    return [
        dict(a) for a in acts
        if isinstance(a, dict) and str(a.get("action") or "").strip()
    ]


@asynccontextmanager
async def _noop_keepalive():
    """Stand-in keepalive for browser objects that do not implement one.

    ResearchRunner is constructed with duck-typed browser objects in tests and
    in the live smoke scripts, so the keepalive hook is looked up rather than
    assumed. Production always passes a real BrowserManager.
    """
    yield


@dataclass
class RunnerConfig:
    """Runner-level tunables (deterministic; not model-visible)."""

    # 0 = no ceiling. The owner's rule: the model is never told it has run out
    # of moves. Time (the session's hard budget), an owner pause/cancel, or the
    # phase's own completion are the only things that end work.
    max_model_calls_per_session: int = 0
    # 0 = every evidence record this session captured, not a page of them.
    max_evidence_digest_items: int = 0
    max_candidates: int = 24                    # candidates tracked at once
    max_reference_images: int = 4               # owner images attached per model call
    min_opportunities_target: int = 5           # target for auto sessions
    max_opportunities: int = 12                 # synthesis output cap
    # A strategic focus pivot spends a whole new P1→P9 pass, so it only
    # fires while this fraction of the session's hard time budget remains.
    min_remaining_session_fraction_for_pivot: float = 0.5
    # Model-directed phase switches ("goto_phase") allowed per session.
    # 0 = no limit: the model decides when a phase switch is the right move.
    max_phase_jumps: int = 0


# Signature keys that count as REAL progress for the anti-stall guard.
# Deliberately excludes the raw evidence totals: a duplicate capture bumps
# those, and a phase re-running the same search forever would then never
# stall. Distinct sources + candidates only.
_PROGRESS_KEYS: tuple[str, ...] = ("distinct_evidence", "candidates")


# Keys that never make an analysis row substantive on their own: an item
# holding nothing but evidence ids (or an activity note) is a placeholder,
# not a finding — counting it let a phase commit a column of blank rows.
_NON_SUBSTANTIVE_KEYS = frozenset(
    {"evidence_ids", "observed_at_evidence_ids", "actions", "activity_note"}
)


def _substantive(value: Any) -> bool:
    """True when a value carries real analysis content (not blanks/ids only)."""
    if isinstance(value, str):
        return bool(value.strip())
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return True
    if isinstance(value, dict):
        return any(
            _substantive(v)
            for k, v in value.items()
            if str(k) not in _NON_SUBSTANTIVE_KEYS
        )
    if isinstance(value, (list, tuple, set)):
        return any(_substantive(v) for v in value)
    return bool(value)


def _primary_items(output: dict[str, Any], primary: str) -> int:
    """How many SUBSTANTIVE analysis items a reply holds in its primary field.

    Only real content counts toward the exit gate: a list of eight rows whose
    verdicts are all empty strings is not eight findings, and treating it as
    such is exactly how a report ended up with a demand-verdict column of
    blanks and a consumer table full of dashes.
    """
    value = output.get(primary) if isinstance(output, dict) else None
    if not isinstance(value, list):
        return 0
    return sum(1 for item in value if _substantive(item))


# Cap on a merged list field: a phase that re-runs many times must never
# grow an unbounded analysis list (prompts and report stay bounded).
_MERGED_LIST_CAP = 500

# Phrases in a brief / owner message that state the owner's Niche TARGET
# ("I need 10 niches", "niche target of 12", "target: 8 niches"). Deliberately
# narrow: "target" alone never counts — "target 20 keywords" must not become
# a niche target. The number must sit next to a niche word.
_TARGET_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(\d{1,3})\s+(?:top\s+|verified\s+|final\s+|strong\s+)?(?:niches|opportunities)\b", re.IGNORECASE),
    re.compile(r"\bniche\s+target\s*(?:of|is|[:=]|to)?\s*(\d{1,3})\b", re.IGNORECASE),
    re.compile(r"\btarget\s*(?:of|is|[:=]|to)?\s*(\d{1,3})\s+(?:verified\s+)?niches\b", re.IGNORECASE),
)


# Format words name a product shape, not a market: two labels that share only
# "journal" or "book" are not the same niche. Dropped before comparing labels
# so a rephrased synthesis niche is matched on its subject, not its format.
_NICHE_FORMAT_TOKENS = frozenset({
    "book", "journal", "notebook", "planner", "guide", "workbook", "logbook",
    "diary", "tracker", "edition", "series", "volume",
})
_NICHE_STOP_TOKENS = frozenset({
    "for", "with", "and", "the", "that", "your", "from", "into", "about",
    "this", "these", "those", "all", "new",
})


def _niche_tokens(text: str) -> set[str]:
    """Subject words of a niche label (plurals folded, format/stop words out)."""
    out: set[str] = set()
    for word in re.findall(r"[a-z0-9]+", str(text or "").lower()):
        if len(word) > 3 and word.endswith("s"):
            word = word[:-1]
        if len(word) < 3 or word in _NICHE_FORMAT_TOKENS or word in _NICHE_STOP_TOKENS:
            continue
        out.add(word)
    return out


def _phase_content(output: dict[str, Any]) -> dict[str, Any]:
    """The phase's analysis, without orchestrator control/annotation keys the
    model may add on top of the contract.

    'actions', 'activity_note' and 'notes' describe ONE reply, not the phase's
    findings: keeping them in the committed output replayed stale action lists
    into later prompts as prior decisions and duplicated notes into every
    checkpoint. They have their own durable homes.
    """
    if not isinstance(output, dict):
        return {}
    return {k: v for k, v in output.items() if k not in _CONTROL_KEYS}


def _dedup_rows(rows: list[Any]) -> list[Any]:
    seen: set[str] = set()
    out: list[Any] = []
    for row in rows:
        try:
            key = json.dumps(row, sort_keys=True, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            key = str(row)
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
        if len(out) >= _MERGED_LIST_CAP:
            break
    return out


def _merge_phase_output(prior: Any, new: Any) -> dict[str, Any]:
    """Combine a RE-RUN phase's output with what that phase already produced.

    When the model switches back to a phase (or a target refill re-opens the
    earlier phases), the re-run must never go back empty: the new analysis is
    merged ON TOP of the old one — list fields accumulate (deduplicated), a
    blank new value never erases prior content, and scalars/objects take the
    new value when present. Deterministic; no model involved.
    """
    if not isinstance(prior, dict) or not prior:
        return new if isinstance(new, dict) else {}
    if not isinstance(new, dict) or not new:
        return prior
    out = dict(prior)
    for key, value in new.items():
        old = out.get(key)
        if value is None or value == "" or value == [] or value == {}:
            continue  # blank must not erase prior work
        if isinstance(old, list) and isinstance(value, list):
            out[key] = _dedup_rows(list(old) + list(value))
        elif isinstance(old, dict) and isinstance(value, dict):
            merged = dict(old)
            merged.update(value)
            out[key] = merged
        else:
            out[key] = value
    return out


class ResearchRunner:
    """One research session's lifecycle. Run via `run()` in a worker task."""

    def __init__(
        self,
        db: Database,
        config: Config,
        *,
        sessions: SessionStore,
        agent: AgentStateStore,
        events: EventLog,
        errors: ErrorStateStore,
        checkpoints: CheckpointStore,
        owner_messages: OwnerMessageStore | None = None,
        candidates: CandidateStore,
        evidence: EvidenceStore,
        observations: ObservationStore,
        opportunities: OpportunityStore,
        artifacts: ArtifactStore,
        browser: BrowserManager,
        browser_evidence: BrowserEvidenceStore,
        browser_auth: BrowserAuthStore,
        model: ModelClient,
        runner_config: RunnerConfig | None = None,
        executor: ActionExecutor | None = None,
        claims: ClaimStore | None = None,
        assessments: IntegrityAssessmentStore | None = None,
        trace: ActivityTrace | None = None,
        supervisor: Any = None,
        live_view: Any = None,
        thoughts: Any = None,
        memory: ResearchMemoryStore | None = None,
        live_session_id: str | None = None,
        ads: AdsStore | None = None,
        skills: ResearchSkillStore | None = None,
        persistent_browser: BrowserManager | None = None,
    ) -> None:
        self.db = db
        self.config = config
        self.sessions = sessions
        self.agent = agent
        self.events = events
        self.errors = errors
        self.checkpoints = checkpoints
        # Owner→agent mid-research messages (durable, exactly-once delivery).
        self.owner_messages = owner_messages or OwnerMessageStore(db)
        self.candidates = candidates
        self.evidence = evidence
        self.observations = observations
        # Free-form notes the model writes during research (the escape hatch
        # for what no phase field holds). They reach the final report.
        self.notes = ResearchNoteStore(db)
        # The model's own long-running memory: append-only, uncapped, re-read
        # in full every step and inherited by follow-up runs (see
        # app.research_memory).
        self.research_memory = memory or ResearchMemoryStore(db)
        # Proven research methods saved by earlier runs ('save_skill'):
        # cross-session, injected into every prompt as working suggestions.
        self.skills = skills or ResearchSkillStore(db)
        self.opportunities = opportunities
        self.artifacts = artifacts
        self.browser = browser
        # The normal persistent profile, used ONLY when the model asks to mine
        # reviews (read_reviews). When the caller passes no separate browser
        # (tests), both roles share the same object.
        self.persistent_browser = persistent_browser or browser
        self.browser_evidence = browser_evidence
        self.browser_auth = browser_auth
        self.model = model
        self.rc = runner_config or RunnerConfig()
        # --- integrity layer (research integrity > everything) ---------------
        self.thresholds = get_thresholds()
        self.claims = claims or ClaimStore(db)
        self.assessments = assessments or IntegrityAssessmentStore(db)
        self.filter_engine = CandidateFilterEngine(self.thresholds, self.assessments)
        # The verification ROWS live here, not only inside the engine: the
        # integrity pipeline must know which candidates the engine actually
        # judged (a status alone is not a verdict).
        self.verifications = VerificationStore(db)
        self.verification_engine = VerificationEngine(
            self.thresholds, self.claims,
            self.verifications, self.assessments,
        )
        # --- autonomy layer -----------------------------------------------------
        self.trace = trace or ActivityTrace(db)
        # Owner-visible chain of thought (one row per model call; the only
        # place raw reasoning is ever written, and only for the owner).
        self.thoughts = thoughts
        self.supervisor = supervisor
        self._pause_requested = False
        self._owner_note_lines: list[str] = []
        self._owner_notes_loaded_for: str | None = None
        self._timings: dict[str, TimingTracker] = {}
        # Live elapsed tick per session (see _tick_elapsed): the sessions list
        # renders elapsed_seconds directly, so it must be folded in while the
        # run is actually running.
        self._elapsed_last: dict[str, float] = {}
        # Amazon Ads Manager ledger (mode 'ads'): book profile, keywords,
        # targets and the minimum-keyword enforcement state.
        self.ads = ads or AdsStore(db)
        self.executor = executor or ActionExecutor(
            config,
            browser,
            EvidenceCollector(
                browser,
                browser_evidence,
                artifacts,
                # Live view: every research screenshot also refreshes the
                # bounded live-view ring so the owner can watch the browser
                # (and this session's navigation) from their phone.
                live_view=live_view,
                live_view_session_provider=(
                    (lambda: live_session_id) if live_view else None
                ),
            ),
            _RunnerAuth(config, browser, browser_auth, LoginWindowStore(db)),
            events,
            ads=self.ads,
            persistent_browser=self.persistent_browser,
        )
        # An executor supplied by a caller still shares this run's ledger.
        if getattr(self.executor, "ads", None) is None:
            try:
                self.executor.ads = self.ads
            except Exception:
                pass
        self._cancelled = False
        # Per-session all-time usage (prior runs merged on resume) — see
        # _record_model_usage.
        self._usage_prior: dict[str, dict] = {}
        # Last cumulative `usage` seen per session, for legacy reply shapes
        # that carry no per-call counts (see _record_model_usage).
        self._usage_prior_seen: dict[str, tuple[int, int, int, float]] = {}
        # Deep-discovery layers (deterministic, durable, session-scoped):
        # whitespace scores, cross-session market memory, the adjacency log.
        self._ws_scores: dict[str, dict[str, WhitespaceScore]] = {}
        self._ws_evidence_count: dict[str, int] = {}
        self.memory = MarketMemoryStore(db)
        # Owner reference images, prepared once per run (see _reference_images).
        self._ref_images: dict[str, list[bytes]] = {}
        # Consecutive failed model iterations (see _MODEL_FAILURE_LIMIT).
        self._consecutive_model_failures = 0
        # The model's write access to its own records (candidates,
        # opportunities, evidence corrections, claims) — see app.record_edits.
        self.records = RecordEditor(
            candidates=self.candidates,
            opportunities=self.opportunities,
            claims=self.claims,
            browser_evidence=self.browser_evidence,
        )
        # Compact results of the actions/re-edits this iteration, replayed into
        # the next prompt: the model must know whether its click, scroll or
        # ledger edit actually worked before it decides what to do next.
        self._recent_action_results: dict[str, list[dict[str, Any]]] = {}
        # --- intelligence upgrade layer (app.evidence_integrity, history,
        # critic, scoring, watchlist) -----------------------------------------
        # The evidence auditor checks that every claim's cited record actually
        # supports it before the verification engine reads those claims.
        self.evidence_auditor = EvidenceAuditor(self.assessments)
        # Dated observations across sessions (competitor BSR/reviews/prices,
        # keyword totals, category barriers).
        self.history = HistoryStore(db)
        # Promising-but-unproven niches revisited by later runs.
        self.watchlist = WatchlistStore(db)
        # Role separation: the critic runs on its OWN model family and never
        # touches the browser — it issues assignments the researcher executes.
        self.team = ResearchTeam(config, model)
        self._audit_reports: dict[str, dict[str, Any]] = {}
        self._scorecards: dict[str, dict[str, ScoreCard]] = {}
        self._critic_reviews: dict[str, Any] = {}

    # ------------------------------------------------- owner message channel
    def _take_owner_messages(self, session_id: str) -> None:
        """Absorb any owner messages sent while research runs.

        Non-interrupting by design: the runner never pauses or waits; it
        simply picks up whatever the owner typed whenever it next builds a
        prompt (each iteration, and once at session start). Messages are
        consumed exactly-once (delivery marker committed with the read) and
        then live permanently in `self._owner_note_lines`, which is re-sent
        in EVERY subsequent prompt — zero context loss, even across a
        crash/resume (the journal is durable in the DB).
        """
        try:
            pending = self.owner_messages.consume_pending(session_id)
        except Exception:
            return  # messaging must never break research
        for m in pending:
            line = f"(owner, {m.created_at}) {m.text}"
            if line not in self._owner_note_lines:
                self._owner_note_lines.append(line)
            self.events.append(
                session_id, level="info", actor="owner", action="owner_message_received",
                detail={"id": m.id, "text": m.text[:300]},
            )
            self.trace.record(
                session_id, KIND_OWNER,
                f"Owner message received: {m.text[:160]}",
            )

    def _owner_note_lines_for(self, session_id: str) -> list[str]:
        """Full durable owner-guidance journal for the prompt. Rehydrated
        from the DB on (re)start so a resumed session keeps every note."""
        if self._owner_notes_loaded_for != session_id:
            self._owner_notes_loaded_for = session_id
            try:
                self._owner_note_lines = [
                    f"(owner, {m.created_at}) {m.text}"
                    for m in self.owner_messages.journal(session_id)
                ]
            except Exception:
                self._owner_note_lines = []
        return list(self._owner_note_lines)

    # ------------------------------------------------------------------ cancel
    def cancel(self) -> None:
        self._cancelled = True

    def request_pause(self) -> None:
        """Owner pause: the runner checks this at safe boundaries (between
        iterations and before/after browser actions) — never mid-page."""
        self._pause_requested = True

    def _timings_for(self, session_id: str) -> TimingTracker:
        t = self._timings.get(session_id)
        if t is None:
            t = TimingTracker(self.db, session_id)
            self._timings[session_id] = t
        return t

    def _tick_elapsed(self, session_id: str) -> None:
        """Fold live running time into the durable elapsed_seconds counter.

        The sessions list reads elapsed_seconds directly, so without this
        tick the card read 0:00 for a whole run while only the detail view
        faked a timer from updated_at. The baseline is set when the run
        starts and run()'s finally flushes the final slice on every exit
        path; nothing accumulates while the session is paused.
        """
        now = time.monotonic()
        last = self._elapsed_last.get(session_id)
        self._elapsed_last[session_id] = now
        if last is not None:
            self.sessions.accumulate_elapsed(session_id, now - last)

    def _bump_progress(self, session_id: str, value: float) -> None:
        """Advance the durable, owner-visible progress estimate.

        The dashboard binds its progress bar to `session.progress`, which
        used to sit at 0% until the final `1.0` — a six-hour run looked
        frozen. Phases feed it (1/9 each, fractionally within a phase).
        Monotonic by design: a resume or a focus pivot re-runs phases, but
        the bar never jumps backwards — progress is the session's journey
        toward a completed report, not the current pass's cursor.
        Accounting only: any failure is swallowed; research never waits on it.
        """
        try:
            target = round(min(0.99, max(0.0, value)), 4)
            current = self.sessions.get(session_id)
            if current is None or target <= (current.progress or 0.0):
                return
            self.sessions.update(session_id, progress=target)
        except Exception:
            pass

    # ---------------------------------------------------------- usage/cost
    # ------------------------------------------------------------------ notes
    def _capture_notes(self, session_id: str, phase: str, content: Any) -> int:
        """Persist the model's free-form notes from one reply.

        The phase output contracts name only what the backend can store
        structurally (signals, niches, maps, verdicts). Everything else the
        model learned — a dead end, a category quirk, a promising tangent, an
        owner instruction it had to override — would vanish between phases and
        never reach the report. `notes` is that escape hatch.

        Additive by construction: a malformed note is skipped, an identical
        note is stored once, the session total is bounded, and nothing here
        can fail a run.
        """
        raw = content.get("notes") if isinstance(content, dict) else None
        if not raw:
            return 0
        if isinstance(raw, (str, dict)):
            raw = [raw]
        if not isinstance(raw, list):
            return 0
        stored = 0
        for item in raw[:_MAX_NOTES_PER_REPLY]:
            text = niche = ""
            kind = "note"
            if isinstance(item, str):
                text = item
            elif isinstance(item, dict):
                text = str(item.get("text") or item.get("note") or "")
                niche = str(item.get("niche") or "")
                kind = str(item.get("kind") or "note")
            if not text.strip():
                continue
            try:
                _note, outcome = self.notes.add(
                    session_id, text=text, phase=phase, niche=niche, kind=kind,
                )
            except Exception as exc:
                self.events.append(
                    session_id, level="warn", actor="model",
                    action="notes_write_failed",
                    detail={"phase": phase,
                            "error": f"{type(exc).__name__}: {exc}"[:200]},
                )
                break
            if outcome == "stored":
                stored += 1
            elif outcome == "full":
                # Say it once, instead of silently swallowing every later note.
                if not getattr(self, "_notes_cap_reported", False):
                    self._notes_cap_reported = True
                    self.events.append(
                        session_id, level="warn", actor="model",
                        action="notes_budget_spent",
                        detail={"phase": phase,
                                "note": "this session's note budget is spent; "
                                        "later notes are not stored"},
                    )
                break
        if stored:
            self.events.append(
                session_id, level="info", actor="model", action="notes_written",
                detail={"phase": phase, "notes": stored},
            )
        return stored

    def _capture_memory(self, session_id: str, phase: str, content: Any) -> int:
        """Persist long-form memory the model wrote as part of a reply.

        The `remember` action covers mid-phase writes; this covers the other
        natural moment — when the model stops to consolidate: an optional
        top-level `memory` key (a string, or a list of strings / {text, kind})
        on any reply. Entries are stored verbatim and re-read in full on every
        later step, so consolidating at the end of a phase is worth doing.

        Additive by construction: a malformed entry is skipped and nothing
        here can fail a run.
        """
        raw = content.get("memory") if isinstance(content, dict) else None
        if not raw:
            return 0
        if isinstance(raw, (str, dict)):
            raw = [raw]
        if not isinstance(raw, list):
            return 0
        stored = 0
        for item in raw:
            text = ""
            kind = "memory"
            if isinstance(item, str):
                text = item
            elif isinstance(item, dict):
                text = str(item.get("text") or item.get("memory") or "")
                kind = str(item.get("kind") or "memory")
            if not text.strip():
                continue
            try:
                self.research_memory.append(
                    session_id, text=text, phase=phase, kind=kind
                )
            except Exception as exc:
                self.events.append(
                    session_id, level="warn", actor="model",
                    action="memory_write_failed",
                    detail={"phase": phase,
                            "error": f"{type(exc).__name__}: {exc}"[:200]},
                )
                break
            stored += 1
        if stored:
            self.events.append(
                session_id, level="info", actor="model", action="memory_written",
                detail={"phase": phase, "entries": stored},
            )
        return stored
    async def _escalate_visual_challenge(
        self, session_id: str, phase: str, args: dict[str, Any]
    ) -> None:
        """Hand a HARD visual challenge to the fast specialist, then hand back.

        A simple "I'm not a robot" checkbox never reaches here: the research
        model is instructed to click that itself. This path is for image
        grids, distorted text and sliders — the cases where repeated guessing
        wastes iterations and looks robotic. The specialist gets ONE call at
        low reasoning effort with the live screenshot; its normalized click
        plan is executed against the real page; and because every iteration
        starts with the primary model, control returns to MiMo immediately.
        """
        note = str(args.get("note") or args.get("context") or "")
        solver = getattr(self.model, "solve_visual_challenge", None)
        if solver is None:
            self.events.append(
                session_id, level="warn", actor="agent",
                action="visual_challenge_unavailable",
                detail={"phase": phase, "note": note[:200]},
            )
            return
        shot = self._latest_screenshot()
        if not shot:
            self.events.append(
                session_id, level="warn", actor="agent",
                action="visual_challenge_no_screenshot",
                detail={"phase": phase},
            )
            return
        page = getattr(self.executor, "_working", {}).get(session_id)
        url = str(getattr(page, "url", "") or "") if page is not None else ""
        solver_model = getattr(self.config, "captcha_escalation_model", "") or "solver"
        timeout = float(getattr(self.config, "captcha_escalation_timeout_seconds", 75))
        try:
            plan = await asyncio.wait_for(
                solver(session_id, shot, note=note, url=url), timeout=timeout
            )
        except (TimeoutError, asyncio.TimeoutError):
            self.events.append(
                session_id, level="warn", actor="agent",
                action="visual_challenge_timeout",
                detail={"phase": phase, "solver": solver_model, "seconds": timeout},
            )
            self.trace.record(
                session_id, KIND_BROWSER,
                browser_text(f"visual challenge timed out on {solver_model}", ""),
            )
            return
        except Exception as exc:
            self.errors.record(
                session_id, scope="visual_challenge", severity="warning",
                message=f"{type(exc).__name__}: {exc}"[:300], recoverable=True,
            )
            self.events.append(
                session_id, level="warn", actor="agent",
                action="visual_challenge_failed",
                detail={"phase": phase, "error": f"{type(exc).__name__}: {exc}"[:300]},
            )
            return
        if not isinstance(plan, dict):
            plan = {}
        width = int(getattr(self.config, "browser_viewport_w", 1920))
        height = int(getattr(self.config, "browser_viewport_h", 1080))
        executed = 0
        for click in (plan.get("clicks") or [])[:8]:
            if not isinstance(click, dict):
                continue
            try:
                nx = max(0.0, min(1.0, float(click.get("x", 0))))
                ny = max(0.0, min(1.0, float(click.get("y", 0))))
            except (TypeError, ValueError):
                continue
            try:
                await self.executor.execute(
                    session_id=session_id,
                    action="click_point",
                    args={"x": round(nx * width), "y": round(ny * height)},
                )
                executed += 1
            except Exception as exc:
                self.errors.record(
                    session_id, scope="visual_challenge_click", severity="warning",
                    message=str(exc)[:300], recoverable=True,
                )
            await asyncio.sleep(0.35)
        text = plan.get("text")
        if isinstance(text, str) and text.strip():
            try:
                await self.executor.execute(
                    session_id=session_id, action="type_here",
                    args={"text": text.strip()[:120]},
                )
            except Exception as exc:
                self.errors.record(
                    session_id, scope="visual_challenge_type", severity="warning",
                    message=str(exc)[:300], recoverable=True,
                )
        press = plan.get("press")
        if isinstance(press, str) and press.strip():
            try:
                await self.executor.execute(
                    session_id=session_id, action="press",
                    args={"key": press.strip()[:40]},
                )
            except Exception:
                pass
        primary = str(getattr(self.model, "_model", "") or self.config.model_name)
        # Closed-loop feedback for the next prompt: a delegated challenge must
        # be as visible to the model as any action it ran itself.
        bucket = self._recent_action_results.setdefault(session_id, [])
        bucket.append({
            "action": "escalate_visual_challenge",
            "ok": bool(plan.get("solved")),
            "summary": (
                f"{solver_model} planned {executed} click(s); control is back "
                f"with {primary}"
            ),
            "error": None if plan.get("solved") else "solver did not confirm the challenge",
        })
        del bucket[:-8]
        self.events.append(
            session_id, level="info", actor="agent",
            action="visual_challenge_escalated",
            detail={
                "phase": phase,
                "solver": solver_model,
                "effort": getattr(self.config, "captcha_escalation_reasoning_effort", "low"),
                "solved": bool(plan.get("solved")),
                "clicks": executed,
                "returned_to": primary,
            },
        )
        self.trace.record(
            session_id, KIND_BROWSER,
            browser_text(
                f"hard visual challenge solved by {solver_model}"
                f" ({executed} click{'s' if executed != 1 else ''}) and handed back to {primary}",
                "",
            ),
            detail={"source": "challenge_escalation"},
        )

    def _record_model_usage(self, session_id: str, reply: Any) -> None:
        """Add ONE call's usage to this session's durable totals.

        The unit of accounting is the call, not the client. `reply.call_usage`
        is this call's own counts and is added exactly once to a running total
        that starts from the checkpoint; that is what the session detail shows
        the owner. (The previous version added the client's CUMULATIVE total to
        a stored snapshot on every call — correct only while both sides agree
        on the starting point, and silently multiplied the moment a resumed
        run, a re-prompt or a rebuilt client disagreed. Output counts in
        particular ran away.)

        Accounting never breaks research — any failure here is swallowed.
        """
        u = getattr(reply, "call_usage", None)
        delta = None
        if u is not None:
            delta = {
                "calls": int(getattr(u, "calls", 0)),
                "failed_calls": int(getattr(u, "failed_calls", 0)),
                "prompt_tokens": int(getattr(u, "prompt_tokens", 0)),
                "completion_tokens": int(getattr(u, "completion_tokens", 0)),
                "cost_usd": float(getattr(u, "cost_usd", 0.0)),
            }
        else:
            # Legacy reply shapes (test doubles, older callers): treat the
            # cumulative usage as a delta ONLY once per object identity.
            cumulative = getattr(reply, "usage", None)
            if cumulative is None:
                return
            last = self._usage_prior_seen.get(session_id)
            current = (
                int(getattr(cumulative, "calls", 0)),
                int(getattr(cumulative, "prompt_tokens", 0)),
                int(getattr(cumulative, "completion_tokens", 0)),
                float(getattr(cumulative, "cost_usd", 0.0)),
            )
            prev = last or (0, 0, 0, 0.0)
            self._usage_prior_seen[session_id] = current
            delta = {
                "calls": max(0, current[0] - prev[0]),
                "failed_calls": 0,
                "prompt_tokens": max(0, current[1] - prev[1]),
                "completion_tokens": max(0, current[2] - prev[2]),
                "cost_usd": max(0.0, current[3] - prev[3]),
            }
        if session_id not in self._usage_prior:
            prior: dict = {}
            try:
                cp = self.checkpoints.get(session_id, "model_usage")
                prior = dict(cp.payload) if cp else {}
            except Exception:
                prior = {}
            self._usage_prior[session_id] = prior
        prior = self._usage_prior[session_id]
        total = {
            "calls": int(prior.get("calls", 0)) + delta["calls"],
            "failed_calls": int(prior.get("failed_calls", 0)) + delta["failed_calls"],
            "prompt_tokens": int(prior.get("prompt_tokens", 0)) + delta["prompt_tokens"],
            "completion_tokens": int(prior.get("completion_tokens", 0)) + delta["completion_tokens"],
            "cost_usd": round(float(prior.get("cost_usd", 0.0)) + delta["cost_usd"], 6),
        }
        # The cache becomes the new baseline immediately, so a failed save can
        # under-report but never double-report.
        self._usage_prior[session_id] = total
        try:
            self.checkpoints.save(session_id, "model_usage", total)
        except Exception:
            pass  # usage accounting is additive; never impede research

    # ------------------------------------------------------------------- run
    async def run(self, session_id: str) -> None:
        """Execute the full methodology for a session. Never raises outward —
        every failure path ends in a durable session status.

        Self-healing wrapper: an unexpected error inside the run is
        RECOVERED (up to _SELF_HEAL_ATTEMPTS times) by re-entering the
        methodology at its durable checkpoint cursor — completed phases are
        reused and the interrupted phase resumes mid-flight, so a heal
        costs one extra attempt, never research quality. The session is
        marked failed only when the heal budget is spent (and even then it
        stays owner-resumable). Dedicated outcomes — cancel, auth/model/
        browser pause — are handled first and never loop.
        """
        session = self.sessions.require(session_id)
        session_started = time.monotonic()
        self._elapsed_last[session_id] = session_started
        heals_left = _SELF_HEAL_ATTEMPTS
        try:
            while True:
                try:
                    await self._run_once(session_id, session, session_started)
                    return
                except _Cancelled:
                    try:
                        self.sessions.update(session_id, status="cancelled", error="cancelled by owner")
                        self.agent.transition(session_id, "stopped", substate="cancelled")
                    except Exception:
                        pass  # never mask a durable cancel behind a DB hiccup
                    return
                except AuthPauseRequired as exc:
                    self._pause_for_auth(session_id, exc)
                    return
                except (ModelConfigError, ModelError) as exc:
                    self._pause_for_model(session_id, exc)
                    return
                except BrowserManagerError as exc:
                    self._pause_for_browser(session_id, exc)
                    return
                except asyncio.CancelledError:
                    self.sessions.update(session_id, status="interrupted", error="runner task cancelled")
                    self.agent.transition(session_id, "waiting_recovery", substate="task_cancelled")
                    self._mark_job(session_id, "recovering", {"note": "runner task cancelled"})
                    raise
                except Exception as exc:
                    if heals_left > 0:
                        heals_left -= 1
                        self._self_heal(session_id, exc, heals_left)
                        continue  # re-enter at the last durable checkpoint
                    self._fail(session_id, exc)
                    return
        finally:
            self._tick_elapsed(session_id)  # flush the final slice on every exit path
            self._elapsed_last.pop(session_id, None)
            try:
                await self.model.aclose()
            except Exception:
                pass  # closing the HTTP client never decides a session's outcome

    async def _run_once(
        self, session_id: str, session: Any, session_started: float
    ) -> None:
            """One attempt at the full methodology; run() self-heals an
            unexpected error by re-entering this from the checkpoints.

            NOTE: the body keeps its original 12-space indent from when it
            lived inside run()'s try block — consistent, so valid Python.
            """
            self.sessions.update(session_id, status="running", error=None)
            self._mark_job(session_id, "initializing", {"note": "session start"})
            # Idempotent: after a crash/resume the agent state row already
            # exists; a fresh session needs it created before transitioning.
            self.agent.initialize(session_id)
            self.agent.transition(session_id, "planning", substate="methodology_start")
            # Rehydrate any owner guidance sent before/between runs so the
            # model's very first prompt already carries it.
            self._take_owner_messages(session_id)
            self.events.append(
                session_id, level="info", actor="agent", action="research_started",
                detail={"mode": session.mode, "methodology_phases": list(PHASE_ORDER)},
            )

            # Meaningful session names: the model names the session from the
            # brief (background, best-effort, never blocks research).
            if not session.name or "Research Session" in session.name or "Market Sweep" in session.name:
                try:
                    from app.naming import generate_session_name

                    await generate_session_name(
                        session_id, sessions=self.sessions, model=self.model,
                        events=self.events,
                    )
                except Exception:
                    pass  # naming is cosmetic; research proceeds regardless

            # 0. Marketplace plan (deterministic).
            marketplaces, marketplace_mode = self._resolve_marketplaces(session)
            self.executor.set_marketplaces(marketplaces)
            self.checkpoints.save(session_id, "marketplace_plan", {
                "mode": marketplace_mode,
                "marketplaces": [m.code for m in marketplaces],
            })
            self.events.append(
                session_id, level="info", actor="agent", action="marketplace_plan_set",
                detail={"mode": marketplace_mode, "marketplaces": [m.code for m in marketplaces]},
            )
            self.trace.record(
                session_id, KIND_DISCOVERY,
                marketplace_text([m.code for m in marketplaces], marketplace_mode),
            )

            # 0.5 Deterministic discovery preflight — the census of what the
            # market actually looks like (charts, browse-node categories),
            # gathered BEFORE the model opines so Phase 1 reasons over
            # measurements instead of its imagination. It generates no
            # keywords: phrases come from the model's own searches,
            # autocomplete calls and KDSpy reads. Durable: a resumed session
            # reuses it and never re-walks.
            await self._discovery_preflight(session_id, session, marketplaces)
            # Initialization is done (plan + preflight): research is now
            # doing model-visible work — the durable job row follows.
            self._mark_job(session_id, "researching", {"note": "methodology start"})

            # 1-9. The methodology. The phase order is strict; the only
            # repetition is the STRATEGIC FOCUS PIVOT: when a full pass
            # (deep research + niche-down + adversarial verification + the
            # integrity pipeline) leaves ZERO verified candidates, discovery
            # re-enters on a fresh focus, bounded by config.max_focus_pivots.
            timings = self._timings_for(session_id)
            # Durable resume cursor. The PASS number (focus pivots + target
            # refills) is restored from checkpoints so budgets survive
            # restarts, and every phase committed in the CURRENT pass is
            # reused from its 'phase_output' checkpoint: a resumed session
            # continues at the first incomplete phase — it never re-runs
            # the methodology from Phase 1.
            pass_round = self._pass_round(session_id)
            phase_outputs: dict[str, Any] = {}
            completed_phases: set[str] = set()
            for phase in PHASE_ORDER:
                prior_out = self._load_phase_output(session_id, phase, pass_round)
                if prior_out is not None:
                    phase_outputs[phase] = prior_out
                    completed_phases.add(phase)
            # Model-invented phases of this pass are reused too: their output
            # is part of the record every later phase reasons from.
            for inv_meta in self._invented_phase_history(session_id):
                if int(inv_meta.get("pass") or 0) != pass_round:
                    continue
                inv_key = str(inv_meta.get("key") or "")
                if not inv_key or inv_key in phase_outputs:
                    continue
                inv_out = self._load_phase_output(session_id, inv_key, pass_round)
                if inv_out is not None:
                    phase_outputs[inv_key] = inv_out
            # A committed synthesis is re-applied idempotently (existing
            # opportunity rows are skipped) so a run paused before this fix —
            # or interrupted between applying its effects and saving the
            # marker — still gets its dossiers into the report on resume.
            if phase_outputs.get(P9_SYNTHESIS):
                try:
                    self._apply_phase_effects(
                        session_id, P9_SYNTHESIS, phase_outputs[P9_SYNTHESIS]
                    )
                except Exception as exc:
                    self.errors.record(
                        session_id, scope="opportunity_synthesis",
                        severity="warning",
                        message=f"re-apply on resume: {type(exc).__name__}: {exc}"[:300],
                        recoverable=True,
                    )
            # A model-directed phase switch that was in flight when the
            # session died is re-applied, so the jump is never silently lost.
            if self._reapply_pending_goto(session_id, pass_round, completed_phases):
                self.events.append(
                    session_id, level="info", actor="agent",
                    action="phase_switch_resumed",
                    detail={"completed_phases": sorted(completed_phases)},
                )
            if completed_phases:
                self.events.append(
                    session_id, level="info", actor="agent",
                    action="research_resumed_from_checkpoints",
                    detail={"completed_phases": sorted(completed_phases),
                            "pass": pass_round},
                )
                self.trace.record(
                    session_id, KIND_PHASE,
                    f"Resuming research: reusing {len(completed_phases)} completed "
                    f"phase(s) from durable checkpoints and continuing at the first "
                    f"incomplete phase — nothing researched is lost",
                )
            # The for-loop can start mid-methodology after a goto; a sweep
            # that did not start at Phase 1 may not declare the pass done.
            loop_start = 0
            while True:
                completed_all_phases = True
                goto_start: int | None = None
                for phase in PHASE_ORDER[loop_start:]:
                    if self._cancelled:
                        raise _Cancelled()
                    if self._pause_requested:
                        self.checkpoints.save(session_id, "paused:owner", {"at": iso_now(), "phase": phase})
                        self.sessions.update(session_id, status="paused", error=None)
                        self.agent.transition(session_id, "waiting_recovery", substate="owner_pause")
                        self.events.append(session_id, level="info", actor="system", action="paused_by_owner", detail={"phase": phase})
                        self.trace.record(session_id, KIND_PHASE, f"Paused by owner before {PHASE_TITLES.get(phase, phase)}")
                        return
                    if phase in completed_phases:
                        # Completed before the interrupt: REUSED, never
                        # re-run. Exception: Phase 8's deterministic
                        # post-phase work has its own durable marker — if
                        # the interrupt hit between the phase commit and
                        # that work, run it now before skipping onward.
                        if phase == P8_ADVERSARIAL and not self._post_p8_done(session_id):
                            restart = await self._post_adversarial(
                                session_id, session, phase_outputs,
                                session_started,
                            )
                            if restart:
                                completed_all_phases = False
                                pass_round += 1
                                if restart == "pivot":
                                    # The dead focus's decisions must not
                                    # masquerade as the new pass's. Its full
                                    # record survives in the candidate ledger,
                                    # events, trace, and 'focus_pivots'.
                                    phase_outputs = {}
                                # restart == "refill": phase_outputs are KEPT
                                # — rediscovery continues from everything
                                # already analyzed, never from empty.
                                completed_phases = set()
                                break
                        else:
                            self._bump_progress(
                                session_id,
                                (PHASE_ORDER.index(phase) + 1) / len(PHASE_ORDER),
                            )
                        continue
                    # Show the phase that is RUNNING now: the row starts at
                    # 'initializing' and previously only advanced AFTER a
                    # phase finished, so the whole first phase displayed as
                    # "Initializing" on the list and detail views while the
                    # event feed already said "Entering Phase 1".
                    self.sessions.update(
                        session_id,
                        phase=SESSION_PHASE_BY_METHOD_PHASE.get(phase, "exploration"),
                    )
                    output = await self._run_phase(
                        session_id, session, phase, phase_outputs, session_started
                    )
                    if output.get("_goto"):
                        # Model-directed phase switch: this phase stays OPEN
                        # (its mid-phase cursor is checkpointed each
                        # iteration) and every completed phase at or after
                        # the target re-opens — nothing after the jump point
                        # may stand on work the model is about to redo.
                        target = str(output["_goto"])
                        goto_start = PHASE_ORDER.index(target)
                        self._reopen_from_goto(session_id, target, completed_phases, pass_round)
                        completed_all_phases = False
                        break
                    phase_outputs[phase] = output
                    # Owner pause hit INSIDE the phase: stop here. Falling
                    # through would record the phase as complete, finish its
                    # timing as "ok", and (when the phase is P8) run the
                    # integrity pipeline and a possible focus pivot on a
                    # session that is already paused.
                    if output.get("_paused"):
                        return
                    # Deterministic post-phase layers. Both only ORDER and
                    # ALLOCATE: recompute headroom, then let success (not
                    # failure) trigger the next round of discovery.
                    if not output.get("_paused"):
                        self._refresh_whitespace(session_id)
                        if phase in (P3_COMPETITION, P5_DEMAND):
                            await self._adjacency_expand(
                                session_id, session, marketplaces, phase
                            )
                    self.checkpoints.save(
                        session_id, f"phase_complete:{phase}",
                        {"completed_at": iso_now(), "output_keys": sorted(output.keys()),
                         "pass": pass_round},
                    )
                    # Completed for the rest of this pass: later sweeps
                    # (including one started mid-methodology by a goto) skip
                    # it instead of re-running committed work.
                    completed_phases.add(phase)
                    timings.finish(f"phase:{phase}", outcome="ok")
                    if self.supervisor is not None:
                        self.supervisor.heartbeat(session_id, phase=phase, note="phase_complete")
                    self.sessions.update(
                        session_id, phase=SESSION_PHASE_BY_METHOD_PHASE.get(phase, "exploration")
                    )
                    self._bump_progress(
                        session_id,
                        (PHASE_ORDER.index(phase) + 1) / len(PHASE_ORDER),
                    )
                    # After adversarial verification (P8), the deterministic
                    # integrity pipeline filters and verifies every synthesis-bound
                    # candidate BEFORE synthesis may run.
                    if phase == P8_ADVERSARIAL:
                        # Post-phase deterministic work (integrity pipeline,
                        # market memory harvest, strategic pivot gate). It
                        # has its own durable completion marker so a resume
                        # can run it exactly once — or catch it up when the
                        # interrupt hit between phase commit and this work.
                        restart = await self._post_adversarial(
                            session_id, session, phase_outputs,
                            session_started,
                        )
                        if restart:
                            completed_all_phases = False
                            pass_round += 1
                            if restart == "pivot":
                                # The new pass analyzes from scratch: the
                                # dead focus's decisions must not masquerade
                                # as the new pass's. Its full record survives
                                # in the candidate ledger, events, trace, and
                                # the 'focus_pivots' checkpoint.
                                phase_outputs = {}
                            # restart == "refill": phase_outputs are KEPT —
                            # the re-opened phases continue from everything
                            # already analyzed and verified.
                            completed_phases = set()
                            break
                if completed_all_phases and loop_start == 0:
                    break
                # A goto re-enters AT the target phase; every other sweep
                # starts at the top to pick up whatever is still open.
                loop_start = goto_start if goto_start is not None else 0

            self.agent.transition(session_id, "reporting", substate="synthesis_done")
            self.trace.record(session_id, KIND_REPORT, "Generating the final research report")
            await self._write_final_report(session_id, phase_outputs)

            self.sessions.update(session_id, status="completed", progress=1.0)
            self.agent.transition(session_id, "done")
            self._mark_job(session_id, "completed", {"note": "final report written"})
            self.events.append(
                session_id, level="info", actor="agent", action="research_completed",
                detail={"elapsed_seconds": round(time.monotonic() - session_started, 1)},
            )


    # ------------------------------------------------------------------ phases
    # ------------------------------------------------------- Amazon Ads mode
    def _ingest_ads(self, session_id: str, phase: str, content: dict[str, Any]) -> None:
        """Record the ads findings a reply carries (never trust, always store)."""
        try:
            result = ingest_ads_reply(
                self.ads, session_id, content or {}, phase=phase
            )
        except Exception as exc:
            # A malformed ads field must never kill a research iteration.
            self.errors.record(
                session_id, scope="ads_ingest", severity="warning",
                message=f"ads findings not recorded: {type(exc).__name__}: {exc}"[:300],
                recoverable=True,
            )
            return
        kw = result.get("keywords") or {}
        if result.get("profile") or kw or result.get("targets") or result.get("exhausted"):
            self.events.append(
                session_id, level="info", actor="agent",
                action="ads_findings_recorded",
                detail={
                    "phase": phase,
                    "profile": bool(result.get("profile")),
                    "keywords_added": kw.get("added", 0),
                    "keywords_updated": kw.get("updated", 0),
                    "keywords_qualified": kw.get("qualified", 0),
                    "keywords_rejected": kw.get("rejected", 0),
                    "targets": result.get("targets", 0),
                    "exhausted": bool(result.get("exhausted")),
                },
            )

    def _ads_note(self, session_id: str, session: Any) -> str:
        """The run's own ads ledger, shown every iteration."""
        minimum = int(getattr(session, "min_keywords", 0) or 0)
        info = self.ads.qualification(session_id, minimum)
        profile = self.ads.profile(session_id) or {}
        qualified = self.ads.keywords(session_id, status="qualified")
        rejected = self.ads.keywords(session_id, status="rejected")[:20]
        parts: list[str] = [
            f"book ASIN {getattr(session, 'book_asin', '') or '(unknown)'}; "
            f"verified keywords {info['qualified']} of {info['minimum']} requested"
            + (f" — {info['shortfall']} still owed" if info["shortfall"] else " — target met"),
        ]
        if profile.get("title"):
            parts.append(
                "book profile: "
                + "; ".join(
                    x for x in (
                        profile.get("title"),
                        profile.get("author") or "",
                        profile.get("price") or "",
                        ", ".join(str(c) for c in (profile.get("categories") or [])[:6]),
                        (f"reviews {profile['reviews']}" if profile.get("reviews") else ""),
                    ) if x
                )
            )
        else:
            parts.append(
                "book profile: not recorded yet — open the ASIN and record it "
                "with 'ads_book_profile'"
            )
        if qualified:
            parts.append(
                "already verified (do not re-verify): "
                + "; ".join(
                    f"{k.keyword} ({k.classification}, {k.score:.2f})"
                    for k in qualified
                )
            )
        if rejected:
            parts.append(
                "rejected (do not re-submit without new evidence): "
                + "; ".join(f"{k.keyword} — {k.rejection_reason}" for k in rejected)
            )
        if info["exhausted"]:
            parts.append(
                "discovery exhaustion recorded: "
                + (info["exhaustion_note"] or "no note given")
                + " — the minimum will be reported as an honest shortfall"
            )
        else:
            parts.append(
                "To keep going: discover more keywords (autocomplete, competitor "
                "books, titles/subtitles/descriptions, related searches, result "
                "pages), verify each one on its own, and record it with "
                "'ads_keywords' or 'ads_verify_keyword'. If you have genuinely "
                "exhausted the sources, say so with 'ads_exhausted' and a note"
            )
        return " | ".join(parts)

    async def _run_phase(
        self,
        session_id: str,
        session: Any,
        phase: str,
        prior_outputs: dict[str, Any],
        session_started: float,
        *,
        custom_spec: Any = None,
        custom_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        base_spec = custom_spec or SPECS[phase]
        spec = self._approach_applied_spec(session_id, base_spec)
        custom_meta = dict(custom_meta or {})
        phase_title = str(
            custom_meta.get("title") or PHASE_TITLES.get(phase, phase)
        )
        # A follow-up continues an investigation instead of beginning one.
        # That changes the framing and the floors below — never the law.
        continuation = bool(getattr(session, "parent_session_id", None))
        # Per-mode budget profile: the SAME methodology, shaped differently
        # for a detailed brief vs keywords vs a run with no topic at all.
        # An invented phase has no schedule slot and no cap: it closes when
        # its own commit lands (or the anti-stall gate forces its best output).
        max_iter = 0 if custom_spec else self._phase_iterations(phase, session.mode)
        try:
            phase_idx = PHASE_ORDER.index(phase)
        except ValueError:
            parent = str(custom_meta.get("parent_phase") or "")
            phase_idx = PHASE_ORDER.index(parent) if parent in PHASE_ORDER else 0
        phase_start = time.monotonic()
        timing = PhaseTiming(phase=phase, started_at=iso_now())
        timings = self._timings_for(session_id)
        # Strategic pivot framing (durable; None on a normal pass).
        pivot_directive = self._current_pivot_directive(session_id)
        timings.start(f"phase:{phase}", TaskType.PHASE)
        self.agent.transition(session_id, spec.agent_states[0], substate=phase)
        self.events.append(
            session_id, level="info", actor="agent", action="phase_started",
            detail={"phase": phase, "max_iterations": max_iter},
        )
        self.trace.record(
            session_id, KIND_PHASE,
            phase_text(phase_title, entering=True),
        )

        stall = 0
        model_calls = 0
        # A new phase starts with a clean failure streak: the previous phase's
        # absorbed blip must not count against this one.
        self._consecutive_model_failures = 0
        # Phase-start baseline. The min_evidence floor is measured against
        # what THIS phase captures (counts - baseline), never against the
        # session total: Phase 1 alone can hand over 100+ evidence records,
        # which used to satisfy every later floor instantly and let a phase
        # commit on its first iteration with nothing researched.
        baseline = self._progress_signature(session_id)
        last_counts = baseline
        # Last reply that filled the phase contract — applied on a forced or
        # budget exit so the model's work is never thrown away.
        best_output: dict[str, Any] | None = None
        iteration = 0
        # Durable mid-phase resume. Every completed iteration checkpoints
        # (iteration, stall, best output) for the CURRENT pass, so a paused,
        # crashed or restarted session continues this phase exactly where it
        # stopped — never from iteration 1 and never losing the analysis it
        # had already produced.
        current_pass = self._pass_round(session_id)
        progress = self._load_phase_progress(session_id, phase, current_pass)
        start_iteration = int(progress.get("iteration") or 0)
        if progress:
            stall = int(progress.get("stall") or 0)
            saved_best = progress.get("best_output")
            if isinstance(saved_best, dict) and saved_best:
                best_output = saved_best
        else:
            # Bootstrap for a session paused by a build that pre-dates the
            # per-iteration checkpoint: the owner-pause record carries the
            # phase + iteration where the run stopped.
            try:
                paused = self.checkpoints.get_safe(session_id, "paused:owner")
                if paused is not None and (paused.payload or {}).get("phase") == phase:
                    start_iteration = int((paused.payload or {}).get("iteration") or 0)
            except Exception:
                pass
        iteration = start_iteration
        # Deterministic deep-discovery inputs for this phase's prompts
        # (census map, market memory, headroom ordering, adjacency).
        discovery = self._discovery_digest(session_id, prior_outputs)
        # Owner reference images: prepared once per run, attached to every
        # model call so an image-only or image-steered brief stays visible
        # to the model for the WHOLE phase (a text note alone cannot steer).
        ref_images = self._reference_images(session_id)
        has_images = bool(ref_images) or self._has_images(session_id)
        # max_iter == 0 means "no iteration cap": the loop runs until the model
        # completes the phase, the owner stops it, or the session's wall-clock
        # budget runs out.
        for iteration in itertools.count(start_iteration + 1):
            if max_iter and iteration > max_iter:
                break
            # A better approach declared for this phase (now or earlier in the
            # run) is IN FORCE: its steps replace the default guidance for that
            # part and its output fields join the required contract.
            spec = self._approach_applied_spec(session_id, base_spec)
            if self._cancelled:
                raise _Cancelled()
            if self._pause_requested:
                timings.abandon(f"phase:{phase}", outcome="paused")
                self.checkpoints.save(session_id, "paused:owner", {"at": iso_now(), "phase": phase, "iteration": iteration})
                self.sessions.update(session_id, status="paused", error=None)
                self.trace.record(
                    session_id, KIND_PHASE,
                    f"Paused by owner during {PHASE_TITLES.get(phase, phase)}",
                )
                return {"_paused": True}
            # Session-wide model budget: normally there is NO ceiling (0) —
            # the model is never told it has run out of moves. A ceiling exists
            # only when the owner sets one explicitly (MODEL_CALLS_<mode> or
            # RunnerConfig.max_model_calls_per_session).
            ceiling = self._model_call_ceiling(session.mode)
            if ceiling > 0 and self._model_calls_used(session_id) >= ceiling:
                self.events.append(
                    session_id, level="warn", actor="agent",
                    action="session_model_budget_reached",
                    detail={"phase": phase, "ceiling": ceiling},
                )
                break
            # Hard wall-clock ceiling per session (deterministic safety).
            elapsed_total = time.monotonic() - session_started
            if elapsed_total > self.config.session_hard_timeout_hours * 3600:
                self.events.append(
                    session_id, level="warn", actor="agent",
                    action="session_hard_timeout", detail={"elapsed_seconds": round(elapsed_total, 1)},
                )
                break
            timing.iterations = iteration
            timing.elapsed_seconds = time.monotonic() - phase_start
            timing.session_elapsed_seconds = time.monotonic() - session_started
            timing.attempts_since_progress = stall
            self._tick_elapsed(session_id)
            # Known progress: this phase's slice of the 9-phase methodology.
            self._bump_progress(
                session_id,
                (
                    phase_idx
                    + (
                        iteration / max_iter if max_iter
                        # No cap: creep toward the end of the phase instead of
                        # sitting at a fixed fraction for the whole phase.
                        else iteration / (iteration + 20)
                    )
                ) / len(PHASE_ORDER),
            )

            # --- owner message pickup (non-interrupting) -----------------
            # Checked on EVERY iteration, before the prompt is built: whatever
            # the owner typed lands in this iteration's context. Never pauses,
            # never stops, never reorders the methodology.
            self._take_owner_messages(session_id)
            # --- one model iteration -------------------------------------
            # Vision ground truth: a queued action batch (autocomplete with
            # several typed phrases) sends EVERY screenshot in order; otherwise
            # fetch the newest browser screenshot before building the prompt.
            batch_shots = self._take_action_screenshots()
            if batch_shots:
                screenshot_png = batch_shots[0]["png"]
                extra_screenshots = [b["png"] for b in batch_shots[1:]]
                action_screenshots_note = "; ".join(
                    f"{i}) {b['label']}" for i, b in enumerate(batch_shots, start=1)
                )
            else:
                screenshot_png = self._latest_screenshot()
                extra_screenshots = []
                action_screenshots_note = ""
            ads_run = getattr(session, "mode", "") == ADS_MODE
            system = build_system_prompt(
                phase,
                continuation=continuation,
                ads=(
                    ads_brief(
                        asin=getattr(session, "book_asin", "") or "",
                        minimum=int(getattr(session, "min_keywords", 0) or 0),
                        marketplace="",
                    )
                    if ads_run else ""
                ),
                spec=spec,
                title=phase_title,
                invented=bool(custom_spec),
                approach_note=self._approach_note(session_id, phase),
                skills=self.skills.list(limit=100),
            )
            user = build_user_prompt(
                phase,
                spec=spec,
                title=phase_title,
                mode=session.mode,
                objective=session.objective,
                prompt_text=session.prompt,
                # A continuation's prompt IS the previous run's record: it is
                # handed over whole (the generic digest cap would cut it).
                continuation=continuation,
                # A continuation's record is handed over whole; so is a fresh
                # run's brief. 0 = no cap.
                brief_limit=0,
                marketplaces=[m.code for m in self.executor._marketplace_cycle],
                marketplace_mode=self._marketplace_mode(session_id),
                evidence_digest=self._evidence_digest(session_id),
                candidates_digest=self._candidates_digest(session_id),
                prior_phase_outputs=dict(prior_outputs),
                timing=timing,
                images_note=(
                    (
                        f"{len(ref_images)} reference image(s) are attached to this "
                        "message — treat their subject matter as part of the brief"
                        if ref_images else
                        "reference images were uploaded; treat their subject matter "
                        "as part of the brief"
                    ) if has_images else ""
                ),
                screenshot_attached=(
                    screenshot_png is not None or bool(extra_screenshots)
                ),
                action_screenshots_note=action_screenshots_note,
                # What the model's LAST requested actions actually did (ok,
                # summary or refusal) — closed-loop feedback, bounded.
                recent_actions=list(self._recent_action_results.get(session_id) or []),
                # The model's own memory, in full: uncapped, unsummarized.
                memory_entries=self.research_memory.list(session_id),
                depth_note=self._depth_note(session_started),
                owner_messages=self._owner_note_lines_for(session_id),
                pivot_directive=pivot_directive,
                census_digest=discovery.get("census") or None,
                market_memory=discovery.get("memory") or None,
                headroom_priority=discovery.get("priority") or None,
                adjacency_note=discovery.get("adjacency") or "",
                intelligence_note={
                    k: discovery[k]
                    for k in ("watchlist", "critic", "scores", "investigation")
                    if discovery.get(k)
                },
                # Owner's niche target (deterministic; "" when unstated).
                target_note=self._target_note(session_id, session),
                # Deterministic exit gate, shown so the model knows exactly
                # what still separates an explore step from a commit.
                phase_gate=self._phase_gate(
                    phase,
                    spec=spec,
                    baseline=baseline,
                    latest=last_counts,
                    prior_outputs=prior_outputs,
                    session_started=session_started,
                    continuation=continuation,
                ),
                ads_note=(self._ads_note(session_id, session) if ads_run else ""),
            )
            model_calls += 1
            self._bump_model_calls(session_id)
            self.agent.advance_iteration(session_id)
            self.agent.add_budget(session_id, time.monotonic() - phase_start if iteration == 1 else 0.0)
            # Per-call stuck detection: a hung model call is aborted at the
            # type-specific hard timeout and treated as a failed iteration
            # (retry budget), never a hung session.
            # One model iteration, with contract repair. A reply that
            # violates the output contract (missing required top-level
            # fields, e.g. 'niches') gets ONE corrective retry that restates
            # the contract explicitly; if it still violates, whatever JSON
            # the model did produce is salvaged and fed through the normal
            # gate machinery below (missing fields keep the phase open; the
            # stall limiter forces it with its best output). A missing field
            # is a degraded iteration — research NEVER pauses for it.
            reply: ModelReply | None = None
            call_user = user
            for contract_attempt in range(1, _CONTRACT_REPAIR_ATTEMPTS + 2):
                call_key = f"model:{phase}:{iteration}:{contract_attempt}"
                timings.start(call_key, TaskType.MODEL_CALL)
                try:
                    # Hold the browser's egress path open for the whole call.
                    # Nothing loads while the model thinks, so the connection to
                    # the current host idles; a middlebox (CONNECT/WARP bridge)
                    # can reap it mid-call and the next navigation then hangs
                    # instead of failing fast. Duck-typed for test doubles.
                    keepalive = getattr(self.browser, "keepalive_during", None) or _noop_keepalive
                    async with keepalive():
                        reply = await self.model.call(
                            session_id, system=system, user=call_user,
                            # The contract is checked BELOW, not by the client:
                            # an explore step dispatches actions and owes no
                            # analysis at all, so requiring the full contract
                            # on every step made the model rewrite the phase's
                            # whole findings document dozens of times.
                            expect_fields=(),
                            screenshot_png=screenshot_png,
                            extra_screenshots_png=extra_screenshots,
                            reference_images=ref_images,
                            # The thought's summary until the reply lands:
                            # where the model is and how far into the phase.
                            label=(
                                f"{phase_title} · step {iteration}"
                                + (f" · retry {contract_attempt}" if contract_attempt else "")
                            ),
                        )
                    # Explore (actions requested) → the fresh evidence comes
                    # back and the phase stays open. Commit (no actions) → the
                    # analysis is due NOW, and only now. Control-only replies
                    # (goto / invent a phase) are not commits: they owe no
                    # analysis of this phase's contract.
                    is_explore = (
                        isinstance(reply.content.get("actions"), list)
                        and bool(reply.content.get("actions"))
                    ) or bool(_better_approach_actions(reply.content))
                    is_control = bool(
                        str(reply.content.get("goto_phase") or "").strip()
                        or reply.content.get("invent_phase")
                    )
                    if not is_explore and not is_control:
                        missing_fields = [
                            f for f in spec.output_contract if f not in reply.content
                        ]
                        if missing_fields:
                            raise ModelContractError(
                                f"model output missing fields: {missing_fields}",
                                missing=missing_fields,
                                raw=str(getattr(reply, "raw", "") or ""),
                            )
                    timings.finish(call_key, outcome="ok")
                    break
                except asyncio.CancelledError:
                    timings.abandon(call_key, outcome="cancelled")
                    raise
                except ModelContractError as exc:
                    timings.finish(call_key, outcome="contract")
                    missing = [str(f) for f in getattr(exc, "missing", []) or []]
                    self.events.append(
                        session_id, level="warn", actor="model",
                        action="model_contract_violation",
                        detail={"phase": phase, "missing": missing,
                                "attempt": contract_attempt},
                    )
                    self.errors.record(
                        session_id, scope=f"model_contract:{phase}",
                        severity="warning",
                        message=f"model output missing fields: {missing}",
                        recoverable=True,
                    )
                    if contract_attempt > _CONTRACT_REPAIR_ATTEMPTS:
                        reply = self._salvage_contract_reply(session_id, exc)
                        break
                    # Corrective retry: restate the violated contract so the
                    # model sees exactly which fields it must emit this time.
                    call_user = (
                        f"{user}\n\nCRITICAL — OUTPUT CONTRACT: your previous reply "
                        f"was rejected because its JSON was missing required "
                        f"top-level field(s): {', '.join(missing) or '(unparseable)'}. "
                        f"Emit ONE JSON object containing EVERY required field of "
                        f"this phase's contract: {', '.join(spec.output_contract)}."
                    )
                    self._bump_model_calls(session_id)  # the retry is a real call
                    continue
                except ModelError as exc:
                    # A config/auth rejection needs the owner NOW: pause.
                    if isinstance(exc, ModelRequestError):
                        timings.finish(call_key, outcome="failed")
                        raise
                    # Otherwise the call failed transiently (network blip,
                    # 429/5xx after backoff, truncated or unparseable JSON).
                    # That is a failed ITERATION, not a failed research: the
                    # loop retries with the next iteration, which re-reads
                    # fresh evidence and a fresh prompt. Only a sustained
                    # streak means the endpoint is really down.
                    timings.finish(call_key, outcome="failed")
                    self._consecutive_model_failures += 1
                    detail = {
                        "phase": phase, "iteration": iteration,
                        "attempt": contract_attempt,
                        "consecutive": self._consecutive_model_failures,
                        "error": f"{type(exc).__name__}: {exc}"[:300],
                    }
                    self.errors.record(
                        session_id, scope=f"model:{phase}", severity="warning",
                        message=f"{type(exc).__name__}: {exc}"[:300],
                        recoverable=True,
                    )
                    self.events.append(
                        session_id, level="warn", actor="model",
                        action="model_iteration_failed", detail=detail,
                    )
                    if self._consecutive_model_failures >= _MODEL_FAILURE_LIMIT:
                        # Sustained failure: hand the session to the owner
                        # instead of silently degrading every later phase.
                        self.events.append(
                            session_id, level="error", actor="model",
                            action="model_unreachable_pausing", detail=detail,
                        )
                        raise
                    reply = None
                    break
                except BaseException:
                    timings.finish(call_key, outcome="failed")
                    raise
                finally:
                    verdict = timings.check(call_key)
                    if verdict.hard_stuck:
                        self.events.append(
                            session_id, level="warn", actor="agent",
                            action="model_call_hard_timeout", detail=verdict.to_dict(),
                        )
            if reply is None:
                # Not even salvageable JSON: a failed iteration. The stall
                # limiter forces the phase open with whatever best output it
                # has; the session keeps running — it never pauses here.
                continue
            self._consecutive_model_failures = 0
            # Anything the model noted that no contract field can hold is
            # stored durably here and replayed into the final report.
            self._capture_notes(session_id, phase, reply.content)
            # Long-form memory the model consolidated at any point (the
            # `remember` action is the mid-phase channel; this is the reply's
            # own optional `memory` key).
            self._capture_memory(session_id, phase, reply.content)
            # A model-declared better way to do ONE part of the research: it
            # is validated, stored durably as an executable override, and its
            # own actions (if any) are injected into this reply so they run
            # RIGHT NOW through the normal action pipeline.
            override = self._capture_better_approach(session_id, phase, reply.content)
            if override and override.get("actions"):
                injected: list[dict[str, Any]] = []
                for a in override["actions"]:
                    item = dict(a)
                    item.setdefault(
                        "purpose",
                        f"better approach for {override.get('part') or phase}",
                    )
                    injected.append(item)
                existing_actions = reply.content.get("actions")
                merged = (
                    list(existing_actions)
                    if isinstance(existing_actions, list) else []
                )
                merged.extend(injected)
                reply.content["actions"] = merged
            # Durable per-run token/cost accounting (exposed on the session).
            self._record_model_usage(session_id, reply)
            # Amazon Ads Manager: store whatever ads findings this reply
            # carries, from ANY phase, before its actions run. The model is a
            # researcher, not a form: an unexpected but useful key is still
            # recorded rather than thrown away.
            if getattr(session, "mode", "") == ADS_MODE:
                self._ingest_ads(session_id, phase, reply.content)
            if reply.elapsed_seconds and reply.elapsed_seconds >= 150:
                self.events.append(
                    session_id, level="info", actor="agent",
                    action="model_call_slow", detail={"phase": phase, "seconds": round(reply.elapsed_seconds, 1)},
                )
            # Operator-facing rationale line for this iteration (the model is
            # asked for a one-line activity_note; absent is fine).
            iter_note = str(reply.content.get("activity_note") or "").strip()
            if iter_note:
                # Tagged so the UI can lift it into the "agent now" reasoning
                # strip, apart from structural trace lines. Still an
                # operational summary — chain-of-thought is never recorded
                # in the trace: the one exception is the owner-only thought
                # row, whose SUMMARY becomes this note (a one-line summary of
                # the very call that produced it).
                self.trace.record(
                    session_id, KIND_DISCOVERY, iter_note,
                    detail={"source": "activity_note"},
                )
                if self.thoughts is not None:
                    # getattr: test doubles (and any ModelReply-shaped object)
                    # need not carry the field at all.
                    thought_id = getattr(reply, "thought_id", None)
                    if thought_id is not None:
                        self.thoughts.summarize(thought_id, iter_note)

            # --- execute requested browser actions ------------------------
            actions = reply.content.get("actions") or []
            if isinstance(actions, list) and actions:
                self._recent_action_results[session_id] = []
                # A reply may carry as many actions as it needs: the per-reply
                # ceiling is a baseline (0 = none), not a hardcoded ten.
                reply_ceiling = int(
                    getattr(self.config, "max_actions_per_reply", 0) or 0
                )
                for a in (actions[:reply_ceiling] if reply_ceiling else actions):
                    if not isinstance(a, dict):
                        continue
                    if self._pause_requested:
                        timings.abandon(f"phase:{phase}", outcome="paused")
                        self.checkpoints.save(session_id, "paused:owner", {"at": iso_now(), "phase": phase})
                        self.sessions.update(session_id, status="paused", error=None)
                        self.trace.record(
                            session_id, KIND_PHASE,
                            f"Paused by owner during {PHASE_TITLES.get(phase, phase)}",
                        )
                        return {"_paused": True}
                    action_name = str(a.get("action") or "").strip()
                    # Hard visual challenge: delegated to the fast low-effort
                    # specialist, solved, and handed straight back — the next
                    # iteration is the default model's again. This is the one
                    # action allowed in every phase (a challenge blocks every
                    # phase equally).
                    if action_name in ("escalate_visual_challenge", "solve_captcha"):
                        await self._escalate_visual_challenge(
                            session_id, phase, dict(a.get("args") or {})
                        )
                        continue
                    if action_name not in spec.allowed_actions:
                        # The phase list is a BASELINE of what the orchestrator
                        # runs well, not a ceiling on the researcher. An action
                        # it needs but the list does not name is accepted when
                        # it says what it contributes; an unexplained one is
                        # refused (so a run cannot wander without a reason).
                        purpose = str(
                            a.get("purpose") or a.get("contributes_to")
                            or (a.get("args") or {}).get("purpose") or ""
                        ).strip()
                        if not purpose:
                            self.events.append(
                                session_id, level="warn", actor="agent",
                                action="action_rejected_not_allowed",
                                detail={
                                    "phase": phase, "action": action_name,
                                    "hint": "add 'purpose' to use it anyway",
                                },
                            )
                            continue
                        self.events.append(
                            session_id, level="info", actor="agent",
                            action="action_outside_baseline",
                            detail={
                                "phase": phase, "action": action_name,
                                "purpose": purpose[:300],
                            },
                        )
                        self.trace.record(
                            session_id, KIND_DISCOVERY,
                            f"{action_name} beyond the phase baseline — "
                            f"{purpose[:200]}",
                        )
                    # External (non-Amazon) sources are gated ON TOP of the
                    # phase whitelist: in Phase 1 they are a second wave for
                    # autonomous runs only, never the opening move.
                    if action_name in EXTERNAL_ACTIONS and not self._external_action_ok(
                        session_id, session, phase, iteration, prior_outputs
                    ):
                        self.events.append(
                            session_id, level="warn", actor="agent",
                            action="action_rejected_external_gated",
                            detail={"phase": phase, "action": action_name,
                                    "mode": session.mode, "iteration": iteration},
                        )
                        continue
                    # Save a proven better method as a reusable skill for
                    # later research sessions (cross-session store write).
                    if action_name == SAVE_SKILL:
                        self._save_skill_action(
                            session_id, phase, dict(a.get("args") or {})
                        )
                        continue
                    # The model's own memory: written by it, read back in
                    # full on every step. A store write, never a page action.
                    if action_name == REMEMBER:
                        self._remember(
                            session_id, phase, dict(a.get("args") or {})
                        )
                        continue
                    # Complete stored data for one evidence record whose
                    # repeated prompt view was compacted to bound token spend.
                    if action_name in EVIDENCE_ACTIONS:
                        self._read_evidence_action(
                            session_id, dict(a.get("args") or {})
                        )
                        continue
                    # Record edits (candidate/opportunity/evidence/claim
                    # corrections) are applied through the stores, not the
                    # browser: same journaling, no page involved.
                    if action_name in RECORD_ACTIONS:
                        self._apply_record_edit(
                            session_id, action_name, dict(a.get("args") or {}), phase
                        )
                        continue
                    task_key = f"action:{action_name}:{iteration}"
                    timings.start(task_key, TaskType.PAGE_NAVIGATION)
                    try:
                        result = await self.executor.execute(
                            session_id=session_id,
                            action=action_name,
                            args=dict(a.get("args") or {}),
                        )
                        timings.finish(task_key, outcome="ok")
                        self._note_action_result(session_id, action_name, result)
                    except AuthPauseRequired:
                        timings.abandon(task_key, outcome="auth_pause")
                        raise
                    except (ActionError, BrowserManagerError) as exc:
                        timings.finish(task_key, outcome="failed")
                        self._note_action_result(
                            session_id, action_name, None, error=str(exc)
                        )
                        self.errors.record(
                            session_id, scope=f"action:{action_name}", severity="warning",
                            message=str(exc), recoverable=True,
                        )
                        # Stuck detection: a repeatedly failing/hanging action
                        # type is skipped after its hard timeout so research
                        # continues around the broken piece.
                        v = timings.check(task_key)
                        if v.hard_stuck:
                            self.trace.record(
                                session_id, KIND_BROWSER,
                                browser_text(f"skipped {action_name} after repeated failure", ""),
                            )
                # Actions produced fresh evidence: loop again with it.

            # --- model-invented phase --------------------------------------
            # The model may invent a phase of its own when the prescribed
            # phases do not cover a step that positively contributes to the
            # research. The invented phase runs RIGHT NOW with its own contract
            # and the full action surface; its output joins the record; the
            # current phase then resumes (it stays open). No prescribed phase
            # is ever skipped or replaced (see app.methodology).
            invent_request = reply.content.get("invent_phase")
            if (
                invent_request
                and not (isinstance(actions, list) and actions)
                and not str(reply.content.get("goto_phase") or "").strip()
            ):
                depth = int(custom_meta.get("depth") or 0)
                try:
                    if depth >= MAX_INVENTED_PHASE_DEPTH:
                        raise ValueError(
                            "invented phase nesting limit reached "
                            f"({MAX_INVENTED_PHASE_DEPTH}); return to the "
                            "prescribed work"
                        )
                    meta = normalize_invented_phase(invent_request)
                    meta["parent_phase"] = phase
                    meta["depth"] = depth + 1
                    if self._invented_phase_already_ran(
                        session_id, meta["key"], current_pass
                    ):
                        raise ValueError(
                            f"invented phase {meta['name']!r} already ran in this "
                            "pass; its output is in PRIOR PHASE DECISIONS — "
                            "continue with the current phase"
                        )
                    key = self._unique_invented_key(session_id, meta["key"])
                    meta["key"] = key
                    meta["pass"] = current_pass
                    meta["at"] = iso_now()
                except ValueError as exc:
                    self.events.append(
                        session_id, level="warn", actor="model",
                        action="invented_phase_rejected",
                        detail={"phase": phase,
                                "error": f"{type(exc).__name__}: {exc}"[:300]},
                    )
                    self._note_action_result(
                        session_id, "invent_phase", None, error=str(exc)
                    )
                    self._save_phase_progress(
                        session_id, phase, iteration=iteration, stall=stall,
                        best_output=best_output, current_pass=current_pass,
                    )
                    continue
                self._record_invented_phase_meta(session_id, meta)
                cspec = invented_phase_spec(
                    name=meta["name"],
                    purpose=meta["purpose"],
                    guidance=meta["guidance"],
                    output_fields=meta["output_fields"],
                    parent_phase=phase,
                )
                self.events.append(
                    session_id, level="info", actor="agent",
                    action="invented_phase_started",
                    detail={
                        "phase": phase, "key": key, "name": meta["name"],
                        "purpose": meta["purpose"][:300],
                        "output_fields": meta["output_fields"],
                    },
                )
                self.trace.record(
                    session_id, KIND_PHASE,
                    f"Invented phase '{meta['name']}' at the model's request: "
                    f"{meta['purpose'][:200] or 'adds a step the prescribed phases do not cover'}",
                )
                try:
                    invented_out = await self._run_phase(
                        session_id, session, key, prior_outputs, session_started,
                        custom_spec=cspec, custom_meta=meta,
                    )
                except asyncio.CancelledError:
                    raise
                if invented_out.get("_paused") or invented_out.get("_goto"):
                    return invented_out
                if invented_out:
                    wrapped = dict(invented_out)
                    wrapped["_phase"] = {
                        "key": key, "name": meta["name"],
                        "title": meta["title"], "purpose": meta["purpose"],
                    }
                    prior_outputs[key] = wrapped
                    try:
                        self.checkpoints.save(
                            session_id, f"phase_output:{key}",
                            {"output": wrapped, "commit": "invented",
                             "at": iso_now(), "pass": current_pass},
                        )
                    except Exception:
                        pass
                    self._note_action_result(
                        session_id, "invent_phase", type(
                            "R", (), {"ok": True,
                                     "summary": f"invented phase '{meta['name']}' completed and its output is in PRIOR PHASE DECISIONS"}
                        )()
                    )
                    self.events.append(
                        session_id, level="info", actor="agent",
                        action="invented_phase_completed",
                        detail={"key": key, "name": meta["name"],
                                "parent_phase": phase,
                                "output_keys": sorted(invented_out.keys())[:20]},
                    )
                else:
                    self._note_action_result(
                        session_id, "invent_phase", None,
                        error=(
                            f"invented phase '{meta['name']}' produced no output "
                            "— return to the current phase"
                        ),
                    )
                    self.events.append(
                        session_id, level="warn", actor="agent",
                        action="invented_phase_produced_nothing",
                        detail={"key": key, "name": meta["name"],
                                "parent_phase": phase},
                    )
                self._save_phase_progress(
                    session_id, phase, iteration=iteration, stall=stall,
                    best_output=best_output, current_pass=current_pass,
                )
                continue

            # --- gate checks ----------------------------------------------
            missing = [f for f in spec.output_contract if f not in reply.content]
            counts = self._progress_signature(session_id)
            phase_new_evidence = max(0, counts["evidence_total"] - baseline["evidence_total"])
            primary = spec.output_contract[0]
            items = _primary_items(reply.content, primary)
            floor = self._item_floor(
                spec,
                self._output_floor(
                    phase, prior_outputs, counts["candidates"],
                    continuation=continuation, spec=spec,
                ),
                continuation=continuation,
            )
            required_evidence = self._evidence_floor(spec.min_evidence, session_started)
            if continuation and phase in (P1_DISCOVERY, P2_NICHING):
                # Same reason as the declared floor above: a continuation's
                # entry phase may close on the record it already has.
                required_evidence = 0

            # The model's most complete analysis so far survives a forced or
            # budget exit: whichever reply filled the primary contract with
            # the most items (ties → latest) becomes the phase's contribution.
            if best_output is None or items >= _primary_items(best_output, primary):
                best_output = reply.content

            # Progress = NEW sources, not new rows: a re-run of an identical
            # search writes another evidence row with the same identity, and
            # that used to reset the stall counter forever (busy, not deep).
            progressed = any(
                counts[k] != last_counts.get(k) for k in _PROGRESS_KEYS
            )
            last_counts = counts
            stall = 0 if progressed else stall + 1
            timing.attempts_since_progress = stall
            # Durable mid-phase cursor, written every iteration BEFORE the
            # gate decides: any pause, crash or restart from this point on
            # resumes the phase exactly here, with the best analysis so far.
            self._save_phase_progress(
                session_id, phase, iteration=iteration, stall=stall,
                best_output=best_output, current_pass=current_pass,
            )

            # EXPLORE vs COMMIT. A reply that requested actions is an explore
            # step: the actions run first and the phase continues with fresh
            # evidence — it can never also close the phase. Only a reply that
            # asks for no further browsing and satisfies the floors commits.
            actions_now = reply.content.get("actions")
            exploring = isinstance(actions_now, list) and len(actions_now) > 0

            # --- model-directed phase switch (goto) -------------------------
            # The model may leave this phase at will (the usual case:
            # verification left the owner's niche target unmet and discovery
            # must run again). Only a COMMIT reply can switch — a reply
            # carrying actions is an explore step and runs them first. The
            # phase stays open: its mid-phase cursor was checkpointed above.
            goto = str(reply.content.get("goto_phase") or "").strip()
            if goto and not exploring:
                if goto == phase:
                    goto = ""  # already here — not a switch
                elif goto not in PHASE_ORDER:
                    self.events.append(
                        session_id, level="warn", actor="agent",
                        action="phase_switch_ignored_unknown",
                        detail={"phase": phase, "requested": goto[:60]},
                    )
                    goto = ""
                elif (
                    self.rc.max_phase_jumps > 0
                    and self._phase_jump_count(session_id) >= self.rc.max_phase_jumps
                ):
                    self.events.append(
                        session_id, level="warn", actor="agent",
                        action="phase_switch_ignored_budget",
                        detail={"phase": phase, "requested": goto,
                                "ceiling": self.rc.max_phase_jumps},
                    )
                    goto = ""
                if goto:
                    # This phase's timing row closes as "switched": the
                    # phase is left OPEN, not finished.
                    timings.abandon(f"phase:{phase}", outcome="switched")
                    self._record_phase_jump(session_id, phase, goto, current_pass)
                    self.events.append(
                        session_id, level="info", actor="agent",
                        action="phase_switched",
                        detail={"from": phase, "to": goto, "pass": current_pass},
                    )
                    self.trace.record(
                        session_id, KIND_PHASE,
                        f"Switching from {PHASE_TITLES.get(phase, phase)} to "
                        f"{PHASE_TITLES.get(goto, goto)} at the model's request — "
                        "nothing researched is lost; verified results stay "
                        "verified and rejected niches stay rejected",
                    )
                    return {"_goto": goto}

            # A continuation's discovery/niching entry phase owes no fresh
            # browsing: the previous run's captures ARE its evidence, and this
            # phase exists only to let the model decide where to go next.
            # Without this, a model that already knows its next move would be
            # forced to gather eight new captures (a new sweep) to satisfy a
            # floor written for a run that starts empty.
            evidence_owed = not (continuation and phase in (P1_DISCOVERY, P2_NICHING))

            # The DECLARED floors (what the phase always owes) …
            declared_floors_met = (
                not missing
                and items >= floor
                and (
                    not evidence_owed
                    or spec.min_evidence == 0
                    or phase_new_evidence >= spec.min_evidence
                )
            )
            # … versus the depth-raised floor, which only applies while the
            # session is still under RESEARCH_MIN_HOURS.
            depth_satisfied = (
                required_evidence == 0 or phase_new_evidence >= required_evidence
            )
            # Depth must never become a spin loop: when the declared research
            # is in hand but STALL_LIMIT rounds have produced no NEW distinct
            # source, committing beats re-capturing duplicates forever. The
            # ceiling is recorded durably so the report can show the session
            # stopped on its own rather than on a fabricated number.
            depth_ceiling = stall >= STALL_LIMIT and declared_floors_met
            # Amazon Ads Manager: the phase may not close while the owner's
            # minimum is unmet and discovery has not been reported exhausted.
            # The anti-stall ceiling still applies, so a genuinely exhausted
            # market is not a deadlock — it is an honest shortfall.
            ads_gate_ok = True
            if getattr(session, "mode", "") == ADS_MODE:
                minimum = int(getattr(session, "min_keywords", 0) or 0)
                ads_gate_ok = self.ads.minimum_satisfied(session_id, minimum)
                if not ads_gate_ok:
                    info = self.ads.qualification(session_id, minimum)
                    self.events.append(
                        session_id, level="info", actor="agent",
                        action="ads_minimum_pending",
                        detail={
                            "phase": phase, "minimum": minimum,
                            "qualified": info["qualified"],
                            "shortfall": info["shortfall"],
                        },
                    )
            gates_ok = (
                declared_floors_met
                and not exploring
                and depth_satisfied
                and ads_gate_ok
            )
            if gates_ok or depth_ceiling:
                if depth_ceiling and not gates_ok:
                    self.events.append(
                        session_id, level="warn", actor="agent",
                        action="phase_committed_at_depth_ceiling",
                        detail={"phase": phase, "iterations": iteration,
                                "evidence_new": phase_new_evidence,
                                "evidence_required": required_evidence,
                                "stall": stall},
                    )
                    self.trace.record(
                        session_id, KIND_PHASE,
                        pivot_text(
                            PHASE_TITLES.get(phase, phase),
                            f"{STALL_LIMIT} rounds without a new distinct source — "
                            "committing the declared research instead of "
                            "re-capturing the same pages",
                        ),
                    )
                committed = _merge_phase_output(
                    prior_outputs.get(phase),
                    _phase_content(
                        self._commit_content(reply.content, best_output, primary)
                    ),
                )
                # The durable 'phase_output' marker means the phase is
                # finished FOR GOOD — a resume skips it — so the rows this
                # phase must produce (candidates, verdicts, opportunities)
                # are applied BEFORE the marker. Applied after it, any error
                # or restart in that window lost them forever: the resumed
                # run skipped the phase, never re-applied the effects, and
                # the quality gates then failed a perfectly healthy research
                # session for data its own phases had produced.
                self._apply_phase_effects(session_id, phase, committed)
                self.checkpoints.save(
                    session_id, f"phase_output:{phase}",
                    {"output": committed, "model": reply.model,
                     "iterations": iteration, "commit": "clean",
                     "evidence_new": phase_new_evidence, "at": iso_now(),
                     "pass": current_pass},
                )
                # The phase is committed: the mid-phase cursor retires.
                try:
                    self.checkpoints.delete(session_id, f"phase_progress:{phase}")
                except Exception:
                    pass
                self.events.append(
                    session_id, level="info", actor="agent", action="phase_completed",
                    detail={"phase": phase, "iterations": iteration,
                            "evidence_new": phase_new_evidence,
                            "primary_items": items,
                            "elapsed_seconds": round(time.monotonic() - phase_start, 1)},
                )
                return committed

            if stall >= STALL_LIMIT:
                self.events.append(
                    session_id, level="warn", actor="agent", action="phase_stalled",
                    detail={"phase": phase, "iterations": iteration,
                            "missing_fields": missing,
                            "evidence_new": phase_new_evidence,
                            "evidence_total": counts["evidence_total"],
                            "primary_items": items,
                            "exploring": exploring},
                )
                self.trace.record(
                    session_id, KIND_PIVOT,
                    pivot_text(PHASE_TITLES.get(phase, phase), f"no new distinct evidence after {iteration} iterations; forcing the phase to contribute what it has and moving on"),
                )
                break  # the phase's best output is applied below, not dropped

        # Budget exhausted or stalled: record it AND apply whatever the model
        # actually produced. Returning {} here used to throw away every niche
        # the model had mentioned in intermediate replies.
        self.errors.record(
            session_id, scope=f"methodology:{phase}", severity="warning",
            message=f"phase {phase} ended at budget/stall without full gate pass",
            recoverable=True,
        )
        if best_output is None:
            # Durable accounting: a phase that handed over NOTHING is recorded
            # as such (the report renders it as "produced no output") instead
            # of silently looking like a completed phase with an empty list.
            self.events.append(
                session_id, level="warn", actor="agent",
                action="phase_contributed_nothing",
                detail={"phase": phase, "iterations": iteration,
                        "evidence_new": max(
                            0,
                            self._progress_signature(session_id)["evidence_total"]
                            - baseline["evidence_total"],
                        )},
            )
            return {}
        committed = _merge_phase_output(
            prior_outputs.get(phase), _phase_content(best_output)
        )
        # Effects before the durable marker — same rule as the clean commit:
        # a resume must never skip a phase whose rows were not yet written.
        self._apply_phase_effects(session_id, phase, committed)
        self.checkpoints.save(
            session_id, f"phase_output:{phase}",
            {"output": committed, "iterations": iteration,
             "commit": "forced", "at": iso_now(), "pass": current_pass},
        )
        try:
            self.checkpoints.delete(session_id, f"phase_progress:{phase}")
        except Exception:
            pass
        self.events.append(
            session_id, level="warn", actor="agent", action="phase_completed_from_budget",
            detail={"phase": phase, "iterations": iteration,
                    "primary_items": _primary_items(best_output, spec.output_contract[0]),
                    "elapsed_seconds": round(time.monotonic() - phase_start, 1)},
        )
        return committed

    @staticmethod
    def _commit_content(
        latest: dict[str, Any], best: dict[str, Any] | None, primary: str
    ) -> dict[str, Any]:
        """The analysis a phase commits: never its thinnest reply.

        `best_output` holds the most complete reply of the phase so far. A
        later commit-shaped reply may carry FEWER primary items — an empty
        list is a legitimate commit for phases 8 and 9 — and committing it
        alone silently discarded analysis an earlier (explore) reply had
        already produced: verdicts that never landed, opportunities that
        never reached the report. Merge the two, richer reply first.
        """
        if not isinstance(best, dict) or best is latest:
            return latest
        if _primary_items(best, primary) > _primary_items(latest, primary):
            return _merge_phase_output(best, latest)
        return latest

    def _salvage_contract_reply(
        self, session_id: str, exc: Exception
    ) -> ModelReply | None:
        """Recover the JSON a contract-violating reply DID contain.

        A partial analysis is memory: it flows through the phase gates like
        any other reply (the missing fields simply keep the phase open) and
        can become the phase's forced contribution. Only unparseable
        garbage is discarded — and even then research continues; it never
        pauses for a model output defect.
        """
        raw = str(getattr(exc, "raw", "") or "")
        try:
            content = _extract_json(raw)
        except Exception:
            content = {}
        if not isinstance(content, dict) or not content:
            self.events.append(
                session_id, level="warn", actor="model",
                action="model_contract_unsalvageable", detail={},
            )
            return None
        self.events.append(
            session_id, level="info", actor="model",
            action="model_contract_salvaged",
            detail={"fields": sorted(str(k) for k in content)[:20]},
        )
        usage = getattr(self.model, "usage", None)
        return ModelReply(
            content=content, raw=raw,
            usage=usage if isinstance(usage, ModelUsage) else ModelUsage(),
            # Nothing new was generated: the call that produced this text was
            # already counted when it returned its (contract-violating) answer.
            call_usage=ModelUsage(),
            model=str(getattr(self.model, "_model", "") or ""),
            elapsed_seconds=0.0,
        )

    # ------------------------------------------------------------ phase effects
    def _marketplace_code(self, session_id: str, value: Any) -> str:
        """A real marketplace code for a model-written label, never blank.

        Prefers the value the model gave, falls back to the session's own
        marketplace plan. Candidate rows with an unparsable marketplace used
        to poison the report's attribution check for every opportunity built
        on them.
        """
        codes = normalize_marketplace_codes(value)
        if codes:
            return codes[0][:20]
        return self._default_marketplace(session_id)[:20]

    def _default_marketplace(self, session_id: str) -> str:
        """The session's primary marketplace, for niches the model listed
        without naming their market (plain-string niches are common under
        pressure). A candidate with NO marketplace made the report's
        attribution check fail every opportunity — "candidate has no
        recorded marketplace" — on perfectly healthy runs, so the session's
        own market plan fills the gap instead of leaving it blank."""
        try:
            cp = self.checkpoints.get_safe(session_id, "marketplace_plan")
            codes = (cp.payload or {}).get("marketplaces") if cp else None
            if isinstance(codes, list) and codes:
                return str(codes[0])[:20]
        except Exception:
            pass
        return ""

    def _apply_phase_effects(self, session_id: str, phase: str, output: dict[str, Any]) -> None:
        """Persist the durable effects of a phase's analysis."""
        # Niching produces/updates candidate rows.
        niches = output.get("niches")
        if isinstance(niches, list):
            # The contract says niches are objects, but a model under pressure
            # emits plain strings — a string is a REAL discovered niche, and
            # silently dropping it is exactly how a session ends up with
            # "0 candidates" despite productive research. Normalize first.
            norm: list[dict[str, Any]] = []
            for n in niches:
                if isinstance(n, str) and n.strip():
                    norm.append({"niche": n.strip()[:200]})
                elif isinstance(n, dict) and str(n.get("niche") or "").strip():
                    norm.append(n)
            # Everything past the live cap is RECORDED as backlog — the tail
            # past 24 is where odd gems live, and silently dropping it was
            # throwing away discovered demand.
            overflow = [
                n for n in norm[self.rc.max_candidates:]
            ]
            if overflow:
                self._record_backlog(
                    session_id,
                    [
                        {
                            "niche": str(n.get("niche"))[:200],
                            "parent_market": str(n.get("parent_market") or ""),
                            "marketplace": str(n.get("marketplace") or ""),
                        }
                        for n in overflow
                    ],
                    reason="candidate_capacity",
                )
            # A re-run phase (model goto / target refill) re-lists niches
            # that are already on the ledger: link them to the EXISTING row
            # instead of creating a duplicate candidate for one niche.
            existing_niche_ids = {
                str(c.niche).strip().lower(): c.id
                for c in self.candidates.list(session_id, limit=500)
            }
            for n in norm[: self.rc.max_candidates]:
                if not n.get("candidate_id"):
                    key = str(n["niche"]).strip().lower()
                    if key in existing_niche_ids:
                        n["candidate_id"] = existing_niche_ids[key]
                        continue
                    # Same market under a slightly different label (a re-run's
                    # phrasing after a goto or target refill): link it to the
                    # existing row instead of double-counting the ledger.
                    sibling = self._find_candidate_by_niche(session_id, key)
                    if sibling is not None:
                        n["candidate_id"] = sibling.id
                        existing_niche_ids[key] = sibling.id
                        continue
                    if self._hard_rule_block(
                        session_id, str(n["niche"]), "niching"
                    ):
                        # Refused before it can be researched: it is not a
                        # candidate and it does not count as output.
                        n["candidate_id"] = ""
                        continue
                    c = self.candidates.create(
                        session_id,
                        niche=str(n["niche"])[:200],
                        marketplace=self._marketplace_code(
                            session_id, n.get("marketplace")
                        ),
                        rationale=str(n.get("demand_hints") or "")[:500],
                        meta={
                            "chain": n.get("chain") or [],
                            "parent_market": n.get("parent_market") or "",
                        },
                    )
                    n["candidate_id"] = c.id
                    existing_niche_ids[key] = c.id
                    self.trace.record(
                        session_id, KIND_CANDIDATE,
                        candidate_created_text(
                            str(n["niche"]), str(n.get("marketplace") or ""),
                            str(n.get("demand_hints") or ""),
                        ),
                    )
        # Account for EVERY niche the analysis actually worked on. Phases 3-7
        # name niches in their own outputs (competitive maps, consumer maps,
        # demand verdicts, gap analyses, cross-market checks). When no
        # candidate row exists for one, the session researched it but the
        # ledger counted nothing — the report then read "0 candidates
        # considered" next to four researched niches, the integrity pipeline
        # had no row to judge (so zero claims, zero rejections, zero
        # verifications and every quality gate failed). Backfilling makes the
        # accounting match the work and hands the pipeline real rows, each
        # seeded with the evidence ids the analysis cited.
        self._backfill_candidates(session_id, phase, output)
        # Adversarial verdicts move candidate statuses.
        verdicts = output.get("verdicts")
        if isinstance(verdicts, list):
            for v in verdicts:
                if not isinstance(v, dict):
                    continue
                cid = str(v.get("candidate_id") or "").strip()
                niche_hint = str(v.get("niche") or "").strip()
                if cid and self.candidates.get(session_id, cid) is None:
                    # The model referenced a candidate id that does not
                    # exist — a hallucinated slug, not a real row. Before
                    # dropping the verdict, fall back to the niche text when
                    # it names ONE real candidate: a verdict about a real
                    # candidate must land even when its id was invented
                    # (dropping it silently left real candidates stuck in
                    # "discovered" and the dashboard count at zero).
                    match = (
                        self._find_candidate_by_niche(session_id, niche_hint)
                        if niche_hint else None
                    )
                    if match is None:
                        self.events.append(
                            session_id, level="warn", actor="agent",
                            action="verdict_skipped_unknown_candidate",
                            detail={
                                "candidate_id": cid[:80],
                                "niche": niche_hint[:120],
                                "verdict": str(v.get("verdict") or "")[:40],
                                "phase": phase,
                            },
                        )
                        continue
                    self.events.append(
                        session_id, level="warn", actor="agent",
                        action="verdict_id_corrected_by_niche",
                        detail={"candidate_id": cid[:80], "matched": match.id,
                                "niche": niche_hint[:120], "phase": phase},
                    )
                    cid = match.id
                if not cid:
                    match = (
                        self._find_candidate_by_niche(session_id, niche_hint)
                        if niche_hint else None
                    )
                    if match is None:
                        self.events.append(
                            session_id, level="warn", actor="agent",
                            action="verdict_skipped_unknown_candidate",
                            detail={
                                "candidate_id": "",
                                "niche": niche_hint[:120],
                                "verdict": str(v.get("verdict") or "")[:40],
                                "phase": phase,
                            },
                        )
                        continue
                    cid = match.id
                verdict = str(v.get("verdict") or "").lower().strip()
                if verdict in ("pass", "verified"):
                    self.candidates.set_status(session_id, str(cid), "verified")
                elif verdict in ("reject", "rejected"):
                    self.candidates.set_status(session_id, str(cid), "rejected")
                elif verdict == "downgrade":
                    # A downgrade is a serious finding, not a death sentence:
                    # the candidate returns to the pool for re-niching rather
                    # than being silently destroyed.
                    self.candidates.set_status(session_id, str(cid), "discovered")
                    self.candidates.update_score(session_id, str(cid), -1.0)
        # Opportunities: only synthesis output creates them, fully validated.
        # Chain-of-custody: a synthesis-stage opportunity must map onto an
        # EXISTING verified candidate — the integrity pipeline's verdict is
        # the gate. Orphan "opportunities" with no verified candidate are
        # rejected with a durable reason; they never silently materialize.
        opps = output.get("opportunities")
        if isinstance(opps, list):
            created = 0
            # A re-run synthesis (goto / target refill) re-lists
            # opportunities from an earlier pass: the existing dossier
            # stands — never a second row for one verified candidate.
            known_opp_candidates = {
                o.candidate_id
                for o in self.opportunities.list(session_id, limit=500)
            }
            for o in opps:
                if created >= self.rc.max_opportunities:
                    break
                if not isinstance(o, dict):
                    continue
                # Resolve the candidate FIRST: its own marketplace is the
                # truthful attribution when the model omitted one, and a
                # marketplace the registry does not recognise is a spelling,
                # not a reason to throw away a verified dossier.
                cid = str(o.get("candidate_id") or "").strip()
                cand = self.candidates.get(session_id, cid) if cid else None
                if cand is None:
                    # The opportunity contract never asks the model for a
                    # candidate id, so one it writes is a HINT — often invented,
                    # sometimes omitted. Resolve the row the niche names instead
                    # of discarding a complete dossier as an orphan (that is
                    # how every synthesis died with "no matching candidate"
                    # while the report's final candidates were full).
                    niche_text = str(o.get("niche", ""))
                    match = self._find_candidate_by_niche(
                        session_id, niche_text, verified_only=True
                    ) or self._find_candidate_by_niche(session_id, niche_text)
                    if match is not None:
                        if cid:
                            self.events.append(
                                session_id, level="warn", actor="agent",
                                action="opportunity_candidate_id_corrected",
                                detail={"candidate_id": cid[:80],
                                        "matched": match.id,
                                        "niche": niche_text[:120]},
                            )
                        cid = match.id
                        cand = match
                opp_markets = normalize_marketplace_codes(o.get("marketplaces"))
                cand_markets = (
                    normalize_marketplace_codes(cand.marketplace) if cand else []
                )
                if not opp_markets:
                    opp_markets = list(cand_markets)
                elif cand_markets and not (set(cand_markets) & set(opp_markets)):
                    # The candidate's evidence was captured on its own
                    # marketplace; an opportunity that omits it mis-attributes
                    # the research. Both markets are real, so list both and
                    # record the correction.
                    self.events.append(
                        session_id, level="warn", actor="agent",
                        action="opportunity_marketplace_corrected",
                        detail={"candidate_id": cid,
                                "candidate_marketplace": cand.marketplace,
                                "model_marketplaces": list(opp_markets)},
                    )
                    opp_markets = cand_markets + opp_markets
                if not opp_markets:
                    opp_markets = normalize_marketplace_codes(
                        self._default_marketplace(session_id)
                    )
                normalized = dict(o)
                if opp_markets:
                    normalized["marketplaces"] = opp_markets
                # The BACKEND owns these values: the verdict is the engine's,
                # the parent market is the candidate's, and the list fields are
                # optional metadata the report already falls back on. Requiring
                # the model to restate them rejected complete dossiers for
                # fields it could not know — the opportunity field stayed empty
                # while the accounting blamed the research.
                if not str(normalized.get("verification_status") or "").strip():
                    normalized["verification_status"] = (
                        self._authoritative_verification_status(session_id, cid)
                        if cid else "unverified"
                    )
                if not str(normalized.get("parent_market") or "").strip():
                    # Present (even when unknown) because the report owns the
                    # "—" rendering; a missing KEY is a contract failure.
                    normalized["parent_market"] = str(
                        ((getattr(cand, "meta", None) or {}).get("parent_market")
                         if cand is not None else "") or ""
                    )
                for key in ("evidence_ids", "keywords", "title_concepts", "risks"):
                    value = normalized.get(key)
                    if isinstance(value, list):
                        continue
                    # A model sometimes writes ONE value where a list is
                    # required; keep it instead of dropping real content.
                    normalized[key] = (
                        [str(value)] if isinstance(value, str) and value.strip() else []
                    )
                for key in (
                    "reader_problem", "competitive_landscape", "consumer_needs",
                    "differentiation", "positioning",
                ):
                    if not isinstance(normalized.get(key), str):
                        normalized[key] = ""
                ok, problems = validate_opportunity(normalized)
                if not ok:
                    self.events.append(
                        session_id, level="warn", actor="agent",
                        action="opportunity_rejected_invalid",
                        detail={"problems": problems, "niche": str(o.get("niche", ""))[:120]},
                    )
                    self._record_synthesis_rejection(
                        session_id, str(o.get("niche", "")),
                        "synthesized dossier rejected: " + "; ".join(problems[:4]),
                        problems=problems[:8],
                    )
                    continue
                if cand is None or cand.status != "verified":
                    self.events.append(
                        session_id, level="warn", actor="agent",
                        action="opportunity_rejected_not_verified",
                        detail={
                            "niche": str(o.get("niche", ""))[:120],
                            "candidate_status": cand.status if cand else "missing",
                            "reason": (
                                "synthesis output has no matching candidate; the integrity "
                                "pipeline never verified it"
                                if cand is None else
                                f"candidate did not pass deterministic verification "
                                f"(status {cand.status!r})"
                            ),
                        },
                    )
                    self.trace.record(
                        session_id, KIND_VERIFICATION,
                        candidate_rejected_text(
                            str(o.get("niche", ""))[:120],
                            ["the integrity pipeline did not verify this candidate"],
                        ),
                    )
                    self._record_synthesis_rejection(
                        session_id, str(o.get("niche", "")),
                        "synthesized dossier dropped: "
                        + (
                            "no candidate matches its niche; the integrity "
                            "pipeline never verified one"
                            if cand is None else
                            f"its candidate did not pass deterministic "
                            f"verification (status {cand.status!r})"
                        ),
                        candidate_status=(cand.status if cand else "missing"),
                    )
                    continue
                if cid in known_opp_candidates:
                    # Already synthesized in an earlier pass — the existing
                    # opportunity row is the record for this candidate.
                    continue
                keywords = normalized.get("keywords") or []
                title_concepts = normalized.get("title_concepts")
                title = (
                    str(title_concepts[0])
                    if isinstance(title_concepts, list) and title_concepts
                    else str(o.get("niche", "Opportunity"))
                )
                # Metadata/keyword integrity: keywords that are trademark-
                # risky, deceptive, or unrelated are stripped BEFORE the
                # opportunity is persisted — discoverability must never come
                # from manipulation. The screen is recorded durably so the
                # owner sees exactly what was dropped and why.
                kw_screen = screen_keywords([str(k) for k in keywords], niche=o.get("niche", ""))
                record_keyword_screening(session_id, cid, kw_screen, self.assessments)
                blocked_kws = {
                    str(flag).split(":", 1)[1]
                    for flag in kw_screen.blocking
                    if str(flag).startswith(("keyword_trademark:", "keyword_deceptive:"))
                }
                clean_keywords = [k for k in (str(kw) for kw in keywords) if k.lower() not in blocked_kws]
                if blocked_kws:
                    self.events.append(
                        session_id, level="warn", actor="agent",
                        action="keywords_removed_integrity",
                        detail={"candidate_id": cid, "removed": sorted(blocked_kws)},
                    )
                # The authoritative verification status comes from the
                # deterministic engine, never from the model's claim.
                verification_status = self._authoritative_verification_status(session_id, cid)
                # Chain-of-custody applies to the dossier too: evidence ids
                # on the opportunity itself are filtered to ids that EXIST in
                # this session — fabricated ids never reach the report.
                meta = {k: normalized.get(k) for k in (
                    "parent_market", "target_reader", "reader_problem",
                    "competitive_landscape", "consumer_needs", "market_gap",
                    "differentiation", "risks", "title_concepts",
                ) if normalized.get(k) is not None}
                meta["evidence_ids"] = self._valid_evidence_ids(
                    session_id, [str(e) for e in (normalized.get("evidence_ids") or [])]
                )
                meta["verification_status"] = verification_status
                meta["keyword_integrity"] = kw_screen.to_dict()
                self.opportunities.create(
                    session_id,
                    candidate_id=cid,
                    title=title[:200],
                    niche=str(o.get("niche", ""))[:200],
                    marketplace=",".join(opp_markets)[:60],
                    angle=str(normalized.get("positioning") or "")[:500],
                    keywords=[k[:80] for k in clean_keywords][:20],
                    confidence=float(o.get("confidence") or 0.0),
                    meta=meta,
                )
                created += 1
            if created:
                self.events.append(
                    session_id, level="info", actor="agent", action="opportunities_created",
                    detail={"count": created},
                )

    def _record_synthesis_rejection(
        self, session_id: str, niche: str, reason: str, **metrics: Any
    ) -> None:
        """Durable accounting for a dossier synthesis produced but we dropped.

        Events alone left the report saying "0 opportunities" with no reason
        beside it; this row is what the quality statement quotes back.
        """
        # Synthesis effects can be re-applied (resume, re-run phase): one
        # accounting row per decision, never one per attempt.
        existing = {
            (str((a.metrics or {}).get("niche") or ""), str(a.reason or ""))
            for a in self.assessments.list(
                session_id, kind=KIND_SYNTHESIS, outcome="fail", limit=200
            )
        }
        if (str(niche)[:200], str(reason)[:300]) in existing:
            return
        self.assessments.record(
            session_id,
            kind=KIND_SYNTHESIS,
            subject_type="opportunity",
            subject_id="",
            stage="opportunity_synthesis",
            outcome="fail",
            reason=str(reason)[:300],
            metrics={"niche": str(niche)[:200], **metrics},
        )

    # ------------------------------------------------ deep-discovery layers
    def _phase_iterations(self, phase: str, mode: str) -> int:
        """Iterations this phase may run. 0 means AS MANY AS IT NEEDS.

        The owner's rule is that the model is never capped on how many times it
        may act: a phase ends when the model completes its output contract, when
        the owner pauses or cancels, or when the session's wall-clock budget is
        spent. The old per-phase caps ended phases mid-investigation, which is
        how runs finished with work still obviously open.
        """
        # An explicit MODE_ITERATIONS_<mode> override (nine colon-separated
        # per-phase numbers) is the owner's own instruction, so it still
        # applies. No override means no cap at all.
        overrides = getattr(self.config, "mode_iterations", None) or {}
        raw = overrides.get(mode, "") if isinstance(overrides, dict) else ""
        parts = [p.strip() for p in str(raw).split(":")]
        if any(parts):
            try:
                idx = PHASE_ORDER.index(phase)
            except ValueError:
                return 0
            if idx < len(parts) and parts[idx]:
                try:
                    return max(0, int(parts[idx]))
                except ValueError:
                    return 0
        return 0

    def _model_calls_used(self, session_id: str) -> int:
        """Durable, session-wide model-call spend (survives restarts)."""
        try:
            cp = self.checkpoints.get_safe(session_id, "model_budget")
            return int((cp.payload or {}).get("used", 0)) if cp else 0
        except Exception:
            return 0

    def _bump_model_calls(self, session_id: str) -> None:
        try:
            used = self._model_calls_used(session_id) + 1
            self.checkpoints.save(
                session_id, "model_budget", {"used": used, "at": iso_now()}
            )
        except Exception:
            pass  # budget accounting must never break the call itself

    def _model_call_ceiling(self, mode: str) -> int:
        """Per-session model-call ceiling. 0 means no ceiling.

        The owner's rule is that the model is never capped on how many times it
        may think or act; the session's wall-clock budget is the only stop. A
        ceiling still exists for an owner who sets one explicitly —
        MODEL_CALLS_<mode> (an absolute number) or RunnerConfig.
        max_model_calls_per_session — and either is honoured.
        """
        base = int(getattr(self.rc, "max_model_calls_per_session", 0) or 0)
        try:
            env = int(getattr(self.config, "mode_model_calls", {}).get(mode, 0) or 0)
        except (TypeError, ValueError):
            env = 0
        return max(base, env)

    def _evidence_floor(self, min_evidence: int, session_started: float) -> int:
        """New-evidence floor for a phase, depth-raised while the session is
        still under its minimum research duration.

        Floors a single capture batch satisfies let a phase close on its
        first pass; raising them while hours remain is what converts spare
        time into deeper research instead of an early finish. Once the
        minimum is met (or RESEARCH_MIN_HOURS=0), the declared floor stands.
        """
        if min_evidence <= 0:
            return 0
        try:
            min_seconds = float(getattr(self.config, "research_min_hours", 0) or 0) * 3600
        except (TypeError, ValueError):
            min_seconds = 0.0
        if min_seconds <= 0 or (time.monotonic() - session_started) >= min_seconds:
            return min_evidence
        mult = max(1, int(getattr(self.config, "depth_evidence_multiplier", 1) or 1))
        return int(min_evidence) * mult

    # --------------------------------------------------------- census
    async def _discovery_preflight(
        self, session_id: str, session: Any, marketplaces: list[Marketplace]
    ) -> None:
        """Deterministic preflight: walk Best Sellers and its browse nodes.

        New Releases is deliberately NOT walked here — exploring it is the
        model's own live investigation in Phase 1. Runs BEFORE Phase 1 so the
        model reasons over a measured map, and runs
        ONCE per session — the durable checkpoint makes a resumed session
        reuse it instead of re-walking.

        It measures CATEGORIES ONLY. It deliberately does not generate
        keywords, niches or demand phrases: keyword and phrase discovery is
        the model's work, done live through Amazon's search box (autocomplete),
        KDSpy's panel and its own searches. Nothing in this preflight decides
        what the run will research.

        A CONTINUATION skips it. Its census and keyword totals are already in
        the record this session inherited, and unrolling a fresh broad-market
        walk before the model has decided anything is precisely the "start a
        new research from scratch" behaviour a follow-up must not have.
        """
        if getattr(session, "parent_session_id", None):
            self.checkpoints.save(
                session_id, "discovery_preflight",
                {"done": True, "skipped": "continuation"},
            )
            self.trace.record(
                session_id, KIND_DISCOVERY,
                "Skipped the fresh-market census: this run continues an earlier "
                "research, so the measured map and demand language it already "
                "has come from that record instead of a new broad walk",
            )
            self.events.append(
                session_id, level="info", actor="system",
                action="discovery_preflight_skipped",
                detail={"reason": "continuation",
                        "parent_session_id": str(session.parent_session_id)},
            )
            return
        try:
            cp = self.checkpoints.get_safe(session_id, "discovery_preflight")
            payload = dict(cp.payload) if cp else {}
        except Exception:
            payload = {}
        if payload.get("done"):
            return
        cfg = self.config
        census_out: dict[str, Any] = {}
        # A pause or cancel stops the walk via `should_stop` — a PARTIALLY
        # measured map must never be recorded as `done`, or a resumed session
        # would treat it as the full map and never re-walk.
        try:
            ccp = self.checkpoints.get_safe(session_id, "discovery_preflight_census")
            if ccp is not None and not (ccp.payload or {}).get("error"):
                census_out = dict(ccp.payload or {})
        except Exception:
            census_out = {}

        interrupted = self._cancelled or self._pause_requested
        will_census = bool(cfg.census_enabled) and not census_out and not interrupted
        if will_census:
            # Owner visibility: this can take a few minutes on a 2-core box,
            # so it must never look like a hung session.
            self.agent.transition(session_id, "exploring", substate="discovery_preflight")
            self.events.append(
                session_id, level="info", actor="system",
                action="discovery_preflight_started",
                detail={"census": bool(cfg.census_enabled)},
            )
            self.trace.record(
                session_id, KIND_DISCOVERY,
                "Measuring the store map first: Best Sellers and its BSR category "
                "charts (deterministic backend work, no model) — keyword research "
                "and the New Releases investigation are the model's, done live",
            )

        if will_census:
            try:
                if getattr(cfg, "discovery_ai_enabled", False):
                    # AI-directed exploration: the model chooses the next node
                    # from the frontier it actually found, into subcategories
                    # and deeper levels, with no arbitrary maximum.
                    census = AIDirectedCensus(
                        self.browser,
                        self.executor.collector.evidence_store,
                        self.events,
                        min_categories=cfg.discovery_min_categories,
                        max_categories=cfg.discovery_max_categories,
                        items_per_category=cfg.discovery_items_per_category,
                        max_depth=cfg.discovery_max_depth,
                        max_marketplaces=cfg.discovery_max_marketplaces,
                        time_budget_seconds=cfg.discovery_time_budget_seconds,
                        chooser=self._discovery_chooser(session_id),
                        max_chooser_prompts=cfg.discovery_max_ai_prompts,
                        should_stop=lambda: self._cancelled or self._pause_requested,
                    )
                else:
                    census = CategoryCensus(
                        self.browser,
                        self.executor.collector.evidence_store,
                        self.events,
                        max_categories=cfg.census_max_categories,
                        items_per_category=cfg.census_items_per_category,
                        max_marketplaces=cfg.census_max_marketplaces,
                        time_budget_seconds=cfg.census_time_budget_seconds,
                        should_stop=lambda: self._cancelled or self._pause_requested,
                    )
                res = await census.run(
                    session_id=session_id, marketplaces=marketplaces
                )
                census_out = res.to_dict()
                self.trace.record(
                    session_id, KIND_DISCOVERY,
                    f"Market census: {res.charts_captured} chart(s) and "
                    f"{res.visited_nodes} browse node(s) measured "
                    f"(depth {getattr(res, 'depth_reached', 1)}, "
                    f"{getattr(res, 'ai_directed_prompts', 0)} AI-directed choice(s)) "
                    "— discovery now has a measured map instead of the model's "
                    "imagination",
                )
                if not (self._cancelled or self._pause_requested) and "error" not in census_out:
                    self.checkpoints.save(
                        session_id, "discovery_preflight_census", census_out
                    )
            except Exception as exc:
                census_out = {"error": str(exc)[:200]}
                self.errors.record(
                    session_id, scope="census", severity="warning",
                    message=str(exc)[:300], recoverable=True,
                )

        # Durable, atomic: on resume the preflight is REUSED, never repeated.
        # `done` is set only when the walk was NOT interrupted — a paused or
        # cancelled run leaves it False so the resumed session re-walks the
        # parts that never finished.
        stopped = self._cancelled or self._pause_requested
        self.checkpoints.save(
            session_id,
            "discovery_preflight",
            {
                "done": not stopped,
                "census": census_out,
                "at": iso_now(),
            },
        )

    def _discovery_chooser(self, session_id: str):
        """The AI-directed step: pick the next chart/category nodes to open.

        The model sees the REAL frontier (the links Amazon's own pages exposed)
        plus what has been measured so far, and chooses what to explore next —
        including nodes it wants added. A reply is optional: any failure or an
        unusable answer falls back to the deterministic breadth-first walk, so
        discovery never depends on the model being available.
        """
        configured = bool(getattr(self.model, "is_configured", False))

        async def choose(
            frontier: list[dict[str, Any]], summary: dict[str, Any]
        ) -> dict[str, Any]:
            if not configured or self._cancelled or self._pause_requested:
                return {}
            system = (
                "You direct a measured map of Amazon's Best Sellers chart and "
                "its BSR category charts. You are given the frontier of chart/"
                "category nodes actually found on the pages just read, and what "
                "has been measured so far. Choose which nodes to open next — the "
                "most promising regions, subcategories under strong parents, and "
                "deeper levels — and optionally add nodes you want visited."
                "\nRules: category RANK does not prove demand — prefer nodes "
                "whose top items show real buyer activity. New Releases is not "
                "walked here; it is the research phase's own live investigation. "
                "There is no maximum; keep exploring while promising nodes "
                "remain. Reply "
                'with strict JSON only: {"paths": ["/gp/bestsellers/..."], '
                '"add": [{"path": "/b/...", "label": "...", "depth": 2}], '
                '"why": "one line"}'
            )
            # Compact direction payload: path + label + depth is everything
            # the choice needs. Sending full node dicts and 20 full measured
            # rows repeated a ~60k-character prompt on every chooser call.
            frontier_rows = [
                {
                    "path": n.get("path"),
                    "label": str(n.get("label") or "")[:80],
                    "depth": n.get("depth", 0),
                }
                for n in frontier[:32]
            ]
            measured_rows = [
                {
                    "category": str(row.get("category") or "")[:80],
                    "strength": row.get("strength"),
                }
                for row in (summary.get("measured_so_far") or [])[-8:]
                if isinstance(row, dict)
            ]
            payload = {
                "frontier": frontier_rows,
                "frontier_total": len(frontier),
                "categories_measured": summary.get("categories_measured"),
                "minimum_required": summary.get("minimum_required"),
                "depth_reached": summary.get("depth_reached"),
                "measured_so_far": measured_rows,
                "marketplaces": [],
            }
            user = (CHOOSER_PROMPT_PREFIX + json.dumps(
                payload, default=str, separators=(",", ":")
            ))[:8000]
            try:
                reply = await self.model.call(
                    session_id,
                    system=system,
                    user=user,
                    max_tokens=900,
                    reasoning_effort="low",
                    label="Discovery: choosing the next categories",
                )
            except Exception:
                return {}
            try:
                self._record_model_usage(session_id, reply)
            except Exception:
                pass
            content = getattr(reply, "content", None)
            return content if isinstance(content, dict) else {}

        return choose

    def _census_categories(self, session_id: str) -> list[dict[str, Any]]:
        try:
            cp = self.checkpoints.get_safe(session_id, "discovery_preflight")
            census = (cp.payload or {}).get("census") or {} if cp else {}
        except Exception:
            return []
        return [
            c for c in (census.get("categories") or []) if isinstance(c, dict)
        ][:30]

    def _discovery_digest(self, session_id: str, prior_outputs: dict[str, Any]) -> dict[str, Any]:
        """Everything deterministic the model should see this phase: the
        census map, cross-session memory, the headroom ordering and the latest
        adjacency round. Empty sections are omitted so a lean run's prompts
        stay lean. No keywords are generated here: they come from the model's
        own live searches, autocomplete and KDSpy reads."""
        out: dict[str, Any] = {}
        census = self._census_categories(session_id)
        if census:
            out["census"] = census
        memory = self._memory_digest(session_id)
        if memory:
            out["memory"] = memory
        try:
            scores = self._whitespace_scores(session_id)
            cands = self.candidates.list(session_id, limit=self.rc.max_candidates)
            lines = priority_lines(cands, scores, limit=8)
            if lines:
                out["priority"] = lines
        except Exception:
            pass
        note = self._adjacency_note(session_id)
        if note:
            out["adjacency"] = note
        # The intelligence layer's own state: the persistent watchlist, the
        # independent critic's outstanding challenges, the score comparison and
        # where the next passes should go.
        out.update(self._intelligence_digest(session_id))
        return out

    def _memory_digest(self, session_id: str) -> list[dict[str, Any]]:
        if not getattr(self.config, "memory_enabled", True):
            return []
        try:
            return self.memory.digest(
                fresh_days=self.config.memory_fresh_days,
                limit=self.config.memory_max_digest,
                exclude_session=session_id,
            )
        except Exception:
            return []  # memory is an accelerator, never a dependency

    def _harvest_memory(self, session_id: str) -> None:
        """Distill this session's measured facts into cross-session memory."""
        if not getattr(self.config, "memory_enabled", True):
            return
        try:
            scores = self._whitespace_scores(session_id)
            written = harvest_session(
                self.memory,
                session_id,
                candidates=self.candidates,
                browser_evidence=self.browser_evidence,
                whitespace_by_candidate={
                    k: v.to_dict() for k, v in scores.items()
                },
            )
            self.events.append(
                session_id, level="info", actor="system",
                action="market_memory_harvested", detail=written,
            )
        except Exception as exc:
            self.errors.record(
                session_id, scope="market_memory", severity="warning",
                message=str(exc)[:300], recoverable=True,
            )

    def _adjacency_rows(self, session_id: str) -> list[dict[str, Any]]:
        """Flat neighbour rows for the report's adjacency appendix."""
        try:
            cp = self.checkpoints.get_safe(session_id, "adjacency_log")
            rounds = list((cp.payload or {}).get("rounds") or []) if cp else []
        except Exception:
            return []
        rows: list[dict[str, Any]] = []
        for r in rounds:
            if not isinstance(r, dict):
                continue
            for n in r.get("neighbors") or []:
                if isinstance(n, dict):
                    rows.append({**n, "phase": r.get("phase")})
        return rows[:60]

    def _adjacency_note(self, session_id: str) -> str:
        try:
            cp = self.checkpoints.get_safe(session_id, "adjacency_log")
            rounds = list((cp.payload or {}).get("rounds") or []) if cp else []
        except Exception:
            return ""
        if not rounds:
            return ""
        last = rounds[-1]
        promoted = [
            str(n.get("term")) for n in (last.get("neighbors") or [])
            if isinstance(n, dict) and n.get("promoted")
        ]
        measured = int(last.get("measured") or 0)
        lines = [
            f"{last.get('promoted', 0)} adjacent candidate(s) were promoted "
            f"mid-run after {measured} measured search(es): "
            + "; ".join(p[:60] for p in promoted[:6])
            if promoted else
            f"{measured} adjacent neighbour(s) were measured this round; none "
            "cleared the headroom bar for promotion."
        ]
        lines.append(
            "These are markets BESIDE a winner: research them alongside the "
            "existing candidates (they carry seed evidence ids)."
        )
        return " ".join(lines)

    # -------------------------------------------------- whitespace (headroom)
    def _whitespace_scores(self, session_id: str) -> dict[str, WhitespaceScore]:
        """Recompute and persist every candidate's headroom score.

        Deterministic, evidence-only: scores are stored on the candidate's
        meta so the dashboard, report and next run all read the same number.
        The score never enters any verdict — it orders work, nothing else.
        """
        try:
            rows = self._all_browser_evidence(session_id)
            cand_rows = self.candidates.list(session_id, limit=500)
        except Exception:
            # Ordering only: keep whatever was already computed rather than
            # letting a read hiccup abort the phase loop that called this.
            return self._ws_scores.get(session_id, {})
        scores: dict[str, WhitespaceScore] = {}
        for cand in cand_rows:
            try:
                claims = self.claims.list(
                    session_id, candidate_id=cand.id, limit=200
                )
                ev = evidence_for_candidate(cand, rows, claims=claims)
                score = compute_whitespace(cand, ev)
                scores[cand.id] = score
                prior = (cand.meta or {}).get("whitespace") or {}
                if prior.get("score") != score.to_dict()["score"]:
                    self.candidates.update_meta(
                        session_id, cand.id, {"whitespace": score.to_dict()}
                    )
            except Exception:
                continue  # one odd candidate never blocks the rest
        self._ws_scores[session_id] = scores
        return scores

    def _refresh_whitespace(self, session_id: str) -> dict[str, WhitespaceScore]:
        return self._whitespace_scores(session_id)

    # ---------------------------------------------------- adjacency expansion
    async def _adjacency_expand(
        self,
        session_id: str,
        session: Any,
        marketplaces: list[Marketplace],
        phase: str,
    ) -> None:
        """Walk outward from every strong candidate after competition/demand
        work: measure neighbouring demand language with REAL searches, then
        promote only what clears the headroom bar. Failures are recorded and
        researched around; adjacency can slow a run down, never break it."""
        cfg = self.config
        if not getattr(cfg, "adjacency_enabled", True):
            return
        if self._cancelled or self._pause_requested:
            return
        log_entry: dict[str, Any] = {
            "phase": phase, "at": iso_now(), "measured": 0, "promoted": 0,
            "neighbors": [],
        }
        try:
            rows = self._all_browser_evidence(session_id)
            cands = self.candidates.list(session_id, limit=500)
            known = [c.niche for c in cands]
            count = len(cands)
            neighbors = gather_neighbors(
                candidates=[c for c in cands if c.status != "rejected"],
                evidence_records=rows,
                exclude_niches=known,
                limit=24,
            )
            if not neighbors:
                return
            capacity = self.rc.max_candidates
            budget = min(len(neighbors), max(4, int(cfg.adjacency_max_new) * 2))
            for nb in neighbors:
                if log_entry["promoted"] >= cfg.adjacency_max_new:
                    break
                if log_entry["measured"] >= budget:
                    break
                if self._cancelled or self._pause_requested:
                    break
                if count >= capacity:
                    self._record_backlog(
                        session_id,
                        [{"niche": nb.term, "parent": nb.parent_niche,
                          "source": nb.source}],
                        reason="candidate_capacity",
                    )
                    continue
                log_entry["measured"] += 1
                try:
                    await self.executor.execute(
                        session_id=session_id,
                        action="search_marketplace",
                        args={
                            "query": nb.term,
                            "marketplace": nb.marketplace or "",
                            "screenshot": False,
                            "max_items": 12,
                        },
                    )
                except (ActionError, BrowserManagerError) as exc:
                    self.errors.record(
                        session_id, scope=f"adjacency:{nb.term[:40]}",
                        severity="warning", message=str(exc)[:200],
                        recoverable=True,
                    )
                    continue
                now_rows = self._all_browser_evidence(session_id)
                mine = [
                    r for r in now_rows
                    if str((r.get("data") or {}).get("query") or "").strip().lower()
                    == nb.term.lower()
                ] + [
                    r for r in now_rows if r.get("id") in (nb.evidence_ids or [])
                ]
                score = compute_whitespace(_NicheProbe(nb.term), mine)
                neighbor_row = {**nb.to_dict(), "whitespace": score.to_dict(),
                                 "promoted": False}
                if score.measured and (score.score or 0.0) >= float(
                    cfg.adjacency_min_whitespace
                ):
                    meta = redact({
                        "via": "adjacency",
                        "parent_candidate": nb.parent_candidate_id,
                        "parent_market": nb.parent_niche,
                        "source": nb.source,
                        "whitespace": score.to_dict(),
                        "seed_evidence_ids": [
                            r.get("id") for r in mine if r.get("id")
                        ][:8],
                        "chain": [nb.parent_niche, nb.term],
                    })
                    if self._hard_rule_block(session_id, nb.term, "adjacency"):
                        continue
                    self.candidates.create(
                        session_id,
                        niche=nb.term[:200],
                        marketplace=nb.marketplace or self._default_marketplace(session_id),
                        rationale=(
                            f"adjacent to '{nb.parent_niche[:70]}' ({nb.source}) — "
                            f"{score.note()}"
                        ),
                        meta=meta,
                    )
                    count += 1
                    log_entry["promoted"] += 1
                    neighbor_row["promoted"] = True
                    self.trace.record(
                        session_id, KIND_CANDIDATE,
                        candidate_created_text(nb.term, nb.marketplace or "", score.note()),
                    )
                    self.events.append(
                        session_id, level="info", actor="agent",
                        action="adjacency_candidate_promoted",
                        detail={"niche": nb.term[:120], "parent": nb.parent_niche[:120],
                                "source": nb.source, "whitespace": score.to_dict()},
                    )
                log_entry["neighbors"].append(neighbor_row)
        except Exception as exc:
            self.errors.record(
                session_id, scope="adjacency", severity="warning",
                message=f"{type(exc).__name__}: {exc}"[:300], recoverable=True,
            )
            return
        # Durable log: prompts and the report read it back.
        try:
            prior = self.checkpoints.get_safe(session_id, "adjacency_log")
            rounds = list((prior.payload or {}).get("rounds") or []) if prior else []
            rounds.append(log_entry)
            self.checkpoints.save(session_id, "adjacency_log", {"rounds": rounds[-12:]})
            if log_entry["measured"]:
                self.events.append(
                    session_id, level="info", actor="agent",
                    action="adjacency_round_completed",
                    detail={"phase": phase, "measured": log_entry["measured"],
                            "promoted": log_entry["promoted"]},
                )
        except Exception:
            pass

    # ------------------------------------------------------------- backlog
    def _record_backlog(
        self, session_id: str, items: list[dict[str, Any]], *, reason: str
    ) -> None:
        """Candidates beyond the live cap are RECORDED, never silently lost —
        the tail past 24 is exactly where odd gems live."""
        if not items:
            return
        try:
            prior = self.checkpoints.get_safe(session_id, "candidate_backlog")
            rows = list((prior.payload or {}).get("items") or []) if prior else []
            for it in items:
                row = {k: v for k, v in it.items() if v not in (None, "")}
                if not str(row.get("niche") or "").strip():
                    continue
                row["reason"] = reason
                row["at"] = iso_now()
                rows.append(row)
            seen: set[str] = set()
            deduped: list[dict[str, Any]] = []
            for row in rows:
                key = str(row.get("niche") or "").strip().lower()
                if key in seen:
                    continue
                seen.add(key)
                deduped.append(row)
            self.checkpoints.save(
                session_id, "candidate_backlog",
                {"items": deduped[:200], "count": len(deduped)},
            )
        except Exception:
            pass  # backlog bookkeeping must never break phase handling

    def _backlog_items(self, session_id: str) -> list[dict[str, Any]]:
        try:
            cp = self.checkpoints.get_safe(session_id, "candidate_backlog")
            return [
                r for r in ((cp.payload or {}).get("items") or [])
                if isinstance(r, dict)
            ] if cp else []
        except Exception:
            return []

    # -------------------------------------------- external-source gate
    def _external_action_ok(
        self,
        session_id: str,
        session: Any,
        phase: str,
        iteration: int,
        prior_outputs: dict[str, Any],
    ) -> bool:
        """Where outside-Amazon research may fire.

        P4/P5/P6 (consumer, demand, gap): always — Amazon-side candidates
        already exist there, so external signals corroborate or kill rather
        than mislead. P1: autonomous runs ONLY, never on the opening move,
        and only once Amazon-side anchors exist — unanchored forum noise may
        not set the direction of a six-hour run.
        """
        if phase in (P4_CONSUMER, P5_DEMAND, P6_GAP):
            return True
        if phase != P1_DISCOVERY:
            return False
        if session.mode != "auto":
            return False
        if iteration < 2:
            return False
        try:
            rows = self._all_browser_evidence(session_id)
        except Exception:
            return False
        anchor_kinds = {
            "search_results", "census", "autocomplete", "autocomplete_frontier",
            "page_state", "product_page", "demand_language",
        }
        return any(r.get("kind") in anchor_kinds for r in rows)

    # ------------------------------------------------------- integrity layer
    # Niches analysed by phases 3-7 that must exist as candidate rows:
    # (output field, field holding the analysis text used as the rationale)
    _ANALYSIS_FIELDS: tuple[tuple[str, str], ...] = (
        ("competitive_maps", "saturation"),
        ("consumer_maps", "praises"),
        ("demand_assessments", "verdict"),
        ("gap_analyses", "competitors_fail"),
        ("cross_market_checks", "notes"),
    )

    def _backfill_candidates(
        self, session_id: str, phase: str, output: dict[str, Any]
    ) -> None:
        """Create candidate rows for niches the analysis researched but the
        niche phase never registered.

        Deterministic and additive: a niche already on the ledger is never
        touched, and everything past the live capacity cap is recorded as
        backlog (never silently dropped), exactly like Phase 2's output.
        """
        if not isinstance(output, dict):
            return
        known = {
            str(c.niche).strip().lower()
            for c in self.candidates.list(session_id, limit=500)
        }

        def _already_covered(key: str) -> bool:
            """Same niche under a slightly different label.

            Analysis phases phrase a niche shorter than niching did ("sudden-
            loss grief journals" vs "…for adult children"); registering it
            again would double-count the candidate and make the ledger read
            four candidates where three were researched. Only substantial
            labels participate in the containment test, so a short generic
            word can never swallow a distinct niche.
            """
            if key in known:
                return True
            if len(key) < 8:
                return False
            return any(key in k or (len(k) >= 8 and k in key) for k in known)

        fresh: list[dict[str, Any]] = []
        for field, text_key in self._ANALYSIS_FIELDS:
            rows = output.get(field)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                niche = str(row.get("niche") or "").strip()
                key = niche.lower()
                # A niche is a market description, not a word: anything under
                # 8 characters is a fragment and never becomes a ledger row.
                if not niche or len(niche) < 8 or _already_covered(key):
                    continue
                known.add(key)
                evidence_ids = [
                    str(e) for e in (row.get("evidence_ids") or []) if str(e)
                ][:12]
                fresh.append({
                    "niche": niche[:200],
                    # A model-written label ('amazon.com', 'United Kingdom') is
                    # resolved to a registry code here: an unparsable
                    # marketplace on the candidate failed the report's
                    # attribution check for every opportunity built on it.
                    "marketplace": self._marketplace_code(
                        session_id, row.get("marketplace")
                    ),
                    "rationale": str(row.get(text_key) or row.get("niche") or "")[:500],
                    "evidence_ids": self._valid_evidence_ids(session_id, evidence_ids),
                    "field": field,
                })
        if not fresh:
            return
        overflow = fresh[self.rc.max_candidates:]
        if overflow:
            self._record_backlog(
                session_id,
                [
                    {
                        "niche": f["niche"],
                        "parent_market": "",
                        "marketplace": f["marketplace"],
                    }
                    for f in overflow
                ],
                reason="candidate_capacity",
            )
        for f in fresh[: self.rc.max_candidates]:
            if self._hard_rule_block(session_id, f["niche"], phase):
                continue
            meta: dict[str, Any] = {
                "via": phase,
                "analysis_field": f["field"],
            }
            if f["evidence_ids"]:
                meta["seed_evidence_ids"] = f["evidence_ids"]
            c = self.candidates.create(
                session_id,
                niche=f["niche"],
                marketplace=f["marketplace"],
                rationale=f["rationale"],
                meta=meta,
            )
            self.events.append(
                session_id, level="info", actor="agent",
                action="candidate_backfilled_from_analysis",
                detail={"candidate_id": c.id, "niche": f["niche"][:120],
                        "field": f["field"], "phase": phase},
            )
            self.trace.record(
                session_id, KIND_CANDIDATE,
                candidate_created_text(
                    f["niche"], f["marketplace"], f["rationale"]
                ),
            )

    def _run_integrity_pipeline(self, session_id: str, phase_outputs: dict[str, Any]) -> None:
        """Deterministic integrity pipeline, run after Phase 8 and before Phase 9.

        For every candidate that is neither rejected nor already verified:
          1. register the candidate's claims from the phase analyses,
          2. run the 13 named deterministic filters,
          3. run the verification engine (evidence chain, claim integrity,
             corroboration, KDP risk).

        Verified candidates are REUSED as-is (never re-verified), so a later
        pass that rediscovers niches cannot overturn a settled verdict.

        Only candidates the pipeline accepts or downgrades may feed synthesis;
        rejects carry durable, auditable reasons. This is the system's own
        check — it runs regardless of what the model asserted in Phase 8.
        """
        self.events.append(
            session_id, level="info", actor="agent", action="integrity_pipeline_started", detail={},
        )
        all_evidence = self._all_browser_evidence(session_id)
        evidence_kinds = {
            str(e.get("id") or ""): str(e.get("kind") or "")
            for e in all_evidence if e.get("id")
        }
        # Extension-derived records are VENDOR ESTIMATES: they are excluded
        # from coverage/corroboration and cannot support a claim on their
        # own until deeper research corroborates them (app.claims).
        estimate_ids = estimate_evidence_ids(all_evidence)
        # Every claim's cited record is checked by the evidence auditor before
        # the verification engine reads those claims (app.evidence_integrity).
        evidence_by_id = {
            str(e.get("id") or ""): e for e in all_evidence if e.get("id")
        }
        self._audit_reports[session_id] = {}
        # A verified candidate is FINISHED — a later pass (target refill)
        # must never re-verify it; its verdict, filters and evidence chain
        # stand as recorded. Rejected candidates stay dead for the same
        # reason. Only new or still-unresolved candidates are judged.
        # EVERY candidate on the ledger is judged, not just the first page: a
        # target refill adds candidates precisely because the earlier ones
        # failed, and a page-limited read left the newest (most promising)
        # rows permanently unverified and stuck in 'discovered'.
        live = self.candidates.list(session_id, limit=500)
        # A candidate is FINISHED only when THIS ENGINE judged it. Phase 8's
        # adversarial "pass" sets status='verified', but a status with no
        # verification row is the model's opinion, not a verdict — and the
        # synthesis/report path rejects an opportunity whose candidate has no
        # record ("no verification record — opportunity is unverified").
        # Skipping those rows by status alone is how a run ended with zero
        # reportable opportunities while its own ledger said "verified".
        judged = {
            str(v.candidate_id)
            for v in self.verifications.list(session_id, limit=500)
            if str(getattr(v, "verdict", "") or "").strip()
        }
        candidates = [
            c for c in live
            if not (
                c.status == "rejected"
                or (c.status == "verified" and str(c.id) in judged)
            )
        ]
        reused_verified = sum(
            1 for c in live if c.status == "verified" and str(c.id) in judged
        )
        existing_niches = [c.niche for c in self.candidates.list(session_id, limit=500)]
        accepted = 0
        downgraded = 0
        rejected = 0
        for cand in candidates:
            self._register_candidate_claims(
                session_id, cand, phase_outputs, evidence_kinds=evidence_kinds
            )
            if getattr(self.config, "evidence_audit_enabled", True):
                self._evidence_audit_candidate(
                    session_id, cand, evidence_by_id=evidence_by_id
                )
            claims = self.claims.list(session_id, candidate_id=cand.id, limit=500)
            ev = evidence_for_candidate(cand, all_evidence, claims=claims)

            # 1. deterministic filters
            fr = self.filter_engine.evaluate(
                session_id, cand,
                evidence_records=ev,
                claims=claims,
                existing_niches=existing_niches,
            )
            if fr.verdict == "reject":
                self.candidates.set_status(session_id, cand.id, "rejected")
                self.events.append(
                    session_id, level="warn", actor="agent", action="candidate_rejected_by_filters",
                    detail={"candidate_id": cand.id, "niche": cand.niche[:120],
                            "reasons": fr.reasons[:5]},
                )
                self.trace.record(
                    session_id, KIND_CANDIDATE,
                    candidate_rejected_text(cand.niche, fr.reasons),
                )
                rejected += 1
                continue
            if fr.verdict == "downgrade":
                self.candidates.update_score(session_id, cand.id, -1.0)
                downgraded += 1

            # 2. deterministic verification
            model_verdict = self._model_verdict_for(phase_outputs, cand.niche)
            vr = self.verification_engine.verify(
                session_id, cand, evidence_records=ev, model_verdict=model_verdict,
                estimate_ids=estimate_ids,
            )
            new_status = self.verification_engine.apply(
                session_id, vr, candidates=self.candidates,
            )
            if new_status == "verified":
                accepted += 1
            elif new_status == "rejected":
                rejected += 1
            self.events.append(
                session_id, level="info", actor="agent",
                action="candidate_verification_completed",
                detail={"candidate_id": cand.id, "niche": cand.niche[:120],
                        "verdict": vr.verdict, "filters": fr.verdict,
                        "confidence": vr.confidence},
            )
            self.trace.record(
                session_id, KIND_VERIFICATION,
                verification_text(cand.niche, vr.verdict, vr.problems),
            )
            if new_status == "verified":
                self.trace.record(
                    session_id, KIND_CANDIDATE,
                    candidate_verified_text(cand.niche, vr.confidence),
                )
        self.checkpoints.save(session_id, "integrity_pipeline", {
            "accepted": accepted, "downgraded": downgraded, "rejected": rejected,
            "reused_verified": reused_verified, "at": iso_now(),
        })
        self.events.append(
            session_id, level="info", actor="agent", action="integrity_pipeline_completed",
            detail={"accepted": accepted, "downgraded": downgraded,
                    "rejected": rejected, "reused_verified": reused_verified},
        )

    # ------------------------------------- durable resume cursor helpers
    def _pivot_rounds(self, session_id: str) -> int:
        """Strategic focus pivots already taken (durable — restored across
        restarts so the pivot budget never resets)."""
        try:
            cp = self.checkpoints.get_safe(session_id, "focus_pivots")
            pivots = (cp.payload or {}).get("pivots") if cp else None
            return len(pivots) if isinstance(pivots, list) else 0
        except Exception:
            return 0

    # ---------------------------------------------------------- pass counter
    def _target_refill_rounds(self, session_id: str) -> int:
        """Target refills already taken (durable — restored across restarts
        so the refill budget never resets)."""
        try:
            cp = self.checkpoints.get_safe(session_id, "target_refills")
            refills = (cp.payload or {}).get("refills") if cp else None
            return len(refills) if isinstance(refills, list) else 0
        except Exception:
            return 0

    def _pass_round(self, session_id: str) -> int:
        """The pass a checkpoint belongs to: focus pivots + target refills.

        Both re-open phases, so both bump the pass a phase output is keyed
        to (while the PIVOT budget keeps its own, separate count).
        """
        return self._pivot_rounds(session_id) + self._target_refill_rounds(session_id)

    # ------------------------------------------------------------ niche target
    def _niche_target(self, session_id: str, session: Any) -> int:
        """How many verified niches the owner asked for (0 = no target).

        The brief and any owner message win when they state a target —
        "I need 10 niches", "niche target of 12". TARGET_NICHES is the
        default for briefs that state none. Nothing is invented: a run
        without a target behaves exactly as it did before.
        """
        texts: list[str] = []
        for attr in ("prompt", "objective"):
            value = getattr(session, attr, None)
            if isinstance(value, str) and value.strip():
                texts.append(value)
        try:
            texts.extend(str(line) for line in self._owner_note_lines_for(session_id))
        except Exception:
            pass  # owner messages are additive context, never a hard dependency
        target = 0
        blob = " ".join(texts)
        for rx in _TARGET_RES:
            for m in rx.finditer(blob):
                try:
                    target = max(target, int(m.group(1)))
                except (IndexError, ValueError):
                    continue
        if target <= 0:
            target = max(0, int(getattr(self.config, "target_niches", 0) or 0))
        return min(target, 50)

    def _target_note(self, session_id: str, session: Any) -> str:
        """Deterministic NICHE TARGET line for every prompt ("" = no target)."""
        target = self._niche_target(session_id, session)
        if target <= 0:
            return ""
        try:
            verified = len(
                self.candidates.list(session_id, status="verified", limit=500)
            )
            rejected = [
                c.niche
                for c in self.candidates.list(session_id, status="rejected", limit=20)
            ]
        except Exception:
            verified, rejected = 0, []
        note = (
            f"the owner's target is {target} verified niches; {verified} verified so far. "
            "If verification leaves the count below target, reply with "
            '"goto_phase": "opportunity_discovery" to switch back to earlier '
            "phases and discover more niches — verified candidates are never "
            "re-verified, rejected niches stay rejected, and everything already "
            "analyzed is kept."
        )
        rounds = self._target_refill_rounds(session_id)
        if rounds:
            note = f"REDISCOVERY ROUND {rounds} in progress — find NEW niches. " + note
        if rejected:
            note += " Do not rediscover these rejected niches: " + "; ".join(
                n[:60] for n in rejected[:8]
            ) + "."
        return note

    # -------------------------------------------------------- model phase jumps
    def _phase_jump_count(self, session_id: str) -> int:
        try:
            cp = self.checkpoints.get_safe(session_id, "phase_gotos")
            jumps = (cp.payload or {}).get("jumps") if cp else None
            return len(jumps) if isinstance(jumps, list) else 0
        except Exception:
            return 0

    def _record_phase_jump(
        self, session_id: str, phase: str, target: str, pass_round: int
    ) -> None:
        """Append a durable record of a model-directed phase switch.
        Accounting only: a failure never blocks the jump itself."""
        try:
            cp = self.checkpoints.get_safe(session_id, "phase_gotos")
            jumps = list((cp.payload or {}).get("jumps") or []) if cp else []
            jumps.append({
                "from": phase, "to": target, "pass": pass_round, "at": iso_now(),
            })
            self.checkpoints.save(session_id, "phase_gotos", {"jumps": jumps})
        except Exception:
            pass  # the jump is honored even if its record hiccups

    @staticmethod
    def _keep_completed_after_goto(completed_phases: set[str], target: str) -> set[str]:
        """Completed phases that may STAY completed after a goto to `target`:
        everything strictly before the target. The target itself and every
        phase after it re-open, so later work always re-runs on top of the
        jump instead of standing on work the model is about to redo.
        """
        idx = PHASE_ORDER.index(target)
        return {p for p in completed_phases if PHASE_ORDER.index(p) < idx}

    def _reopen_from_goto(
        self,
        session_id: str,
        target: str,
        completed_phases: set[str],
        pass_round: int,
    ) -> None:
        """Apply a model-directed goto in memory AND durably, so a crash
        right after the jump still resumes at the target phase."""
        keep = self._keep_completed_after_goto(completed_phases, target)
        completed_phases.clear()
        completed_phases.update(keep)
        try:
            self.checkpoints.save(
                session_id, "phase_goto",
                {"to": target, "pass": pass_round, "at": iso_now()},
            )
        except Exception:
            pass  # the in-memory jump already happened; record is additive

    def _reapply_pending_goto(
        self, session_id: str, pass_round: int, completed_phases: set[str]
    ) -> bool:
        """Re-apply a goto that was in flight when the session died (same
        pass only) — the jump is never silently lost across a restart."""
        try:
            cp = self.checkpoints.get_safe(session_id, "phase_goto")
        except Exception:
            return False
        if cp is None:
            return False
        payload = cp.payload or {}
        target = str(payload.get("to") or "")
        if int(payload.get("pass") or -1) != pass_round or target not in PHASE_ORDER:
            return False
        keep = self._keep_completed_after_goto(completed_phases, target)
        if keep == completed_phases:
            return False  # nothing completed at/after the target — no-op
        completed_phases.clear()
        completed_phases.update(keep)
        return True

    def _load_phase_output(
        self, session_id: str, phase: str, current_pass: int
    ) -> dict[str, Any] | None:
        """The phase's committed output from an earlier run of the SAME pass.

        This is the durable resume cursor between phases: an interrupted
        session reuses every phase it already committed and continues at the
        first incomplete phase instead of re-running the methodology from
        Phase 1. Checkpoints from a previous pass (before a focus pivot) are
        ignored — the new pass must not inherit the dead focus's decisions.
        """
        try:
            cp = self.checkpoints.get_safe(session_id, f"phase_output:{phase}")
        except Exception:
            return None
        if cp is None:
            return None
        payload = cp.payload or {}
        if int(payload.get("pass") or 0) != current_pass:
            return None
        out = payload.get("output")
        return out if isinstance(out, dict) and out else None

    def _load_phase_progress(
        self, session_id: str, phase: str, current_pass: int
    ) -> dict[str, Any]:
        """The phase's mid-phase cursor (last completed iteration, stall
        count, best output so far) for the CURRENT pass."""
        try:
            cp = self.checkpoints.get_safe(session_id, f"phase_progress:{phase}")
        except Exception:
            return {}
        payload = dict(cp.payload) if cp else {}
        if int(payload.get("pass") or 0) != current_pass:
            return {}
        return payload

    def _save_phase_progress(
        self, session_id: str, phase: str, *, iteration: int,
        stall: int, best_output: dict[str, Any] | None, current_pass: int,
    ) -> None:
        """Checkpoint the mid-phase resume cursor. Accounting-only: any
        failure is swallowed; research never waits on it."""
        try:
            self.checkpoints.save(
                session_id, f"phase_progress:{phase}",
                {"pass": current_pass, "iteration": iteration, "stall": stall,
                 "best_output": best_output, "at": iso_now()},
            )
        except Exception:
            pass

    def _post_p8_done(self, session_id: str) -> bool:
        """Whether Phase 8's deterministic post-phase work (integrity
        pipeline + market-memory harvest + pivot/refill gate) finished for
        the CURRENT pass — durable, so an interrupt between the phase commit
        and that work is caught up on resume instead of skipped. Pass-aware:
        a marker from an earlier pass never masks this pass's work."""
        try:
            cp = self.checkpoints.get_safe(session_id, "post_p8")
            if not cp:
                return False
            payload = cp.payload or {}
            return bool(payload.get("done")) and int(
                payload.get("pass") or -1
            ) == self._pass_round(session_id)
        except Exception:
            return False

    async def _post_adversarial(
        self, session_id: str, session: Any,
        phase_outputs: dict[str, Any], session_started: float,
    ) -> str | None:
        """Deterministic post-Phase-8 work. Returns \"pivot\" when a strategic
        focus pivot should restart the pass, \"refill\" when the owner's niche
        target is unmet and rediscovery must re-open the earlier phases, or
        None on a normal pass (its own durable record)."""
        self.trace.record(
            session_id, KIND_VERIFICATION,
            "Running the deterministic integrity pipeline: filters and "
            "verification decide which candidates may reach synthesis",
        )
        self._run_integrity_pipeline(session_id, phase_outputs)
        # Cross-session market memory: everything this pass measured
        # (verified niches, near-misses, keyword numbers, competitors,
        # census stats) is distilled into the owner-scoped knowledge base
        # so later runs reuse it. Best-effort: memory never breaks research.
        self._harvest_memory(session_id)
        # Intelligence upgrade: dated history, the independent critic (its
        # assignments are executed here by the researcher), eight-dimension
        # scoring and the persistent watchlist. Best-effort: none of it may
        # stop a run, but all of it is persisted for later sessions.
        await self._intelligence_upgrade(session_id, session, phase_outputs)
        # Strategic focus pivot gate: when a full deep pass leaves ZERO
        # verified candidates and the session can still afford a full pass,
        # restart discovery on a new focus with the failure on record.
        if self._maybe_strategic_pivot(
            session_id, session, self._pivot_rounds(session_id), session_started
        ):
            return "pivot"
        # Target gate: verification left the owner's niche target unmet —
        # re-open the earlier phases to rediscover more (bounded; see below).
        if self._maybe_target_refill(session_id, session, session_started):
            return "refill"
        try:
            self.checkpoints.save(
                session_id, "post_p8",
                {"done": True, "pass": self._pass_round(session_id), "at": iso_now()},
            )
        except Exception:
            pass  # marker is best-effort; the pipeline result itself is durable
        return None

    # ------------------------------------------------------------------
    # Intelligence upgrade: evidence audit -> history -> critic -> scoring
    # -> watchlist -> investigation allocation. Every step is best-effort and
    # durable: none may stop a run, all are persisted for later sessions.
    # ------------------------------------------------------------------
    def _evidence_audit_candidate(
        self,
        session_id: str,
        cand: Any,
        *,
        evidence_by_id: dict[str, dict[str, Any]],
    ) -> Any:
        """Check that this candidate's claims are genuinely supported.

        Runs BEFORE the verification engine reads the claims: an evidence id
        that is irrelevant, from another marketplace, or numerically wrong is
        removed here, so a bad association can never be counted as support.
        """
        try:
            claims = self.claims.list(session_id, candidate_id=cand.id, limit=500)
            report = self.evidence_auditor.audit_candidate(
                session_id,
                cand,
                claims=claims,
                evidence=evidence_by_id,
                claims_store=self.claims,
                min_ratio=float(
                    getattr(self.thresholds, "min_supported_claim_ratio", 0.75)
                ),
            )
        except Exception as exc:
            try:
                self.errors.record(
                    session_id, scope="evidence_audit", severity="warning",
                    message=f"{type(exc).__name__}: {exc}"[:300], recoverable=True,
                )
            except Exception:
                pass
            return None
        self._audit_reports.setdefault(session_id, {})[cand.id] = report
        self.events.append(
            session_id, level="info" if report.verdict == "pass" else "warn",
            actor="agent", action="evidence_audit_completed",
            detail=report.to_dict(),
        )
        # A candidate whose every claim lost its evidence is not supported by
        # anything: reject it now, with the audit as the durable reason.
        if report.claims_audited and report.supported == 0:
            self.candidates.set_status(session_id, cand.id, CAND_REJECTED)
            self.trace.record(
                session_id, KIND_VERIFICATION,
                f"Evidence audit rejected {cand.niche}: none of its "
                f"{report.claims_audited} claim(s) is supported by the evidence "
                "it cited",
            )
        return report

    def _harvest_history(self, session_id: str) -> dict[str, int]:
        """Write this pass's dated observations (BSR, reviews, prices, …)."""
        if not getattr(self.config, "history_enabled", True):
            return {}
        try:
            written = harvest_history(
                self.history, session_id, browser_evidence=self.browser_evidence
            )
        except Exception as exc:
            try:
                self.errors.record(
                    session_id, scope="history", severity="warning",
                    message=f"{type(exc).__name__}: {exc}"[:300], recoverable=True,
                )
            except Exception:
                pass
            return {}
        if any(written.values()):
            self.trace.record(
                session_id, KIND_VERIFICATION,
                "Recorded dated market observations: "
                + ", ".join(
                    f"{k} {v}" for k, v in written.items() if v
                ),
            )
        return written

    def _critic_dossier(
        self,
        session_id: str,
        session: Any,
        candidates: list[Any],
    ) -> dict[str, Any]:
        """The compact record the independent critic attacks (no raw pages)."""
        all_evidence = self._all_browser_evidence(session_id)
        by_candidate = self._audit_reports.get(session_id) or {}
        rows: list[dict[str, Any]] = []
        for cand in candidates[:20]:
            claims = self.claims.list(session_id, candidate_id=cand.id, limit=120)
            cited: set[str] = set()
            for c in claims:
                cited.update(c.evidence_ids)
            evidence = [e for e in all_evidence if str(e.get("id") or "") in cited][:24]
            if not evidence:
                evidence = evidence_for_candidate(cand, all_evidence, claims=claims)[:12]
            audit = by_candidate.get(cand.id)
            rows.append(
                {
                    "id": cand.id,
                    "niche": cand.niche,
                    "status": cand.status,
                    "marketplace": cand.marketplace,
                    "rationale": (cand.rationale or "")[:600],
                    "claims": [
                        {
                            "kind": c.kind,
                            "statement": c.statement[:400],
                            "status": c.status,
                            "quality": c.quality,
                            "confidence": c.confidence,
                            "evidence_ids": c.evidence_ids[:10],
                        }
                        for c in claims[:24]
                    ],
                    "evidence": [
                        {
                            "id": e.get("id"),
                            "kind": e.get("kind"),
                            "title": str(e.get("title") or "")[:200],
                            "url": str(e.get("url") or "")[:300],
                            "data": e.get("data"),
                        }
                        for e in evidence
                    ],
                    "evidence_audit": audit.to_dict() if audit is not None else None,
                    "history": self.history.digest(
                        cand.niche, marketplace=cand.marketplace, limit=8
                    ),
                }
            )
        return {
            "session": {
                "mode": getattr(session, "mode", ""),
                "brief": (getattr(session, "prompt", "") or "")[:2000],
            },
            "candidates": rows,
            "instructions": (
                "Evidence ids are real capture records; their `data` is what the "
                "page actually showed. Challenge relevance, marketplace and the "
                "numbers, then assign the missing browser work."
            ),
        }

    async def _critic_pass(
        self, session_id: str, session: Any, phase_outputs: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Independent critique of the evidence and the opportunities.

        The critic never browses. Its assignments are executed HERE, by the
        researcher's audited action executor, so every extra page read enters
        the same evidence table as all other research.
        """
        team = getattr(self, "team", None)
        if team is None or not getattr(self.config, "critic_enabled", True):
            return None
        candidates = [
            c for c in self.candidates.list(session_id, limit=500)
            if c.status not in (CAND_REJECTED,)
        ]
        if not candidates:
            return None
        dossier = self._critic_dossier(session_id, session, candidates)
        try:
            review = await team.critic_review(
                session_id, dossier=dossier, model=self.model
            )
        except Exception as exc:
            review = None
            try:
                self.errors.record(
                    session_id, scope="critic", severity="warning",
                    message=f"{type(exc).__name__}: {exc}"[:300], recoverable=True,
                )
            except Exception:
                pass
        if review is None:
            self.events.append(
                session_id, level="info", actor="agent",
                action="critic_unavailable", detail={},
            )
            return None
        self._critic_reviews[session_id] = review
        critic_id = 0
        try:
            with self.db.tx() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO critic_reviews
                        (session_id, created_at, model, summary, review, assignments, executed)
                    VALUES (?, ?, ?, ?, ?, ?, 0)
                    """,
                    (
                        session_id, iso_now(), review.model, review.summary[:4000],
                        json.dumps(review.to_dict(), default=str),
                        json.dumps([a.to_dict() for a in review.assignments]),
                    ),
                )
                critic_id = int(cur.lastrowid or 0)
        except Exception:
            pass
        fatal = self._apply_critic_verdicts(session_id, review)
        executed = await self._run_critic_assignments(session_id, review)
        if critic_id:
            try:
                with self.db.tx() as conn:
                    conn.execute(
                        "UPDATE critic_reviews SET executed = ? WHERE id = ?",
                        (executed, critic_id),
                    )
            except Exception:
                pass
        self.events.append(
            session_id, level="info", actor="agent", action="critic_review_completed",
            detail={
                "model": review.model,
                "challenges": len(review.challenges),
                "verdicts": len(review.verdicts),
                "fatal": fatal,
                "assignments": len(review.assignments),
                "assignments_executed": executed,
            },
        )
        self.trace.record(
            session_id, KIND_VERIFICATION,
            f"Independent critic ({review.model}) challenged the record: "
            f"{len(review.challenges)} challenge(s), {len(review.weaknesses)} "
            f"weakness(es), {len(review.assignments)} assignment(s) handed to the "
            f"researcher, {fatal} candidate(s) sent back for more evidence",
        )
        return {
            "model": review.model,
            "challenges": len(review.challenges),
            "assignments_executed": executed,
            "fatal": fatal,
        }

    def _apply_critic_verdicts(self, session_id: str, review: Any) -> int:
        """A disproved opportunity goes back to research, never into the report."""
        sent_back = 0
        for row in getattr(review, "verdicts", []) or []:
            cand = self._find_candidate_by_niche(session_id, row.niche)
            self.assessments.record(
                session_id,
                kind=KIND_CRITIC,
                subject_type="candidate",
                subject_id=str(getattr(cand, "id", "") or ""),
                stage="IndependentCritic",
                outcome="pass" if row.verdict == "pass" else "fail",
                reason=f"critic verdict={row.verdict}: {row.reason}"[:1000],
                metrics={"fatal": bool(row.fatal), "verdict": row.verdict},
                meta={"model": getattr(review, "model", "")},
            )
            if cand is None:
                continue
            if row.fatal:
                self.candidates.set_status(session_id, cand.id, "under_verification")
                sent_back += 1
                self.trace.record(
                    session_id, KIND_VERIFICATION,
                    f"Critic disproved {cand.niche}: {row.reason[:300]} — sent back "
                    "for more evidence instead of being published",
                )
        return sent_back

    async def _run_critic_assignments(self, session_id: str, review: Any) -> int:
        """Execute the critic's assignments through the researcher's executor."""
        limit = int(getattr(self.config, "critic_assignment_limit", 6) or 0)
        executed = 0
        for assignment in sanitize_assignments(review.assignments, limit=limit):
            if self._cancelled or self._pause_requested:
                break
            try:
                result = await self.executor.execute(
                    session_id=session_id,
                    action=assignment.action,
                    args=dict(assignment.args),
                )
            except Exception as exc:
                try:
                    self.errors.record(
                        session_id, scope="critic_assignment", severity="warning",
                        message=f"{assignment.action}: {type(exc).__name__}: {exc}"[:300],
                        recoverable=True,
                    )
                except Exception:
                    pass
                continue
            executed += 1
            self._note_action_result(
                session_id, assignment.action, result,
                error=None if getattr(result, "ok", False) else assignment.why[:200],
            )
        return executed

    def _score_candidates(self, session_id: str) -> list[dict[str, Any]]:
        """Eight-dimension score for every live candidate (persisted)."""
        if not getattr(self.config, "scoring_enabled", True):
            return []
        all_evidence = self._all_browser_evidence(session_id)
        ws = self._whitespace_scores(session_id)
        cards: dict[str, ScoreCard] = {}
        for cand in self.candidates.list(session_id, limit=500):
            if cand.status == CAND_REJECTED:
                continue
            claims = self.claims.list(session_id, candidate_id=cand.id, limit=300)
            ev = evidence_for_candidate(cand, all_evidence, claims=claims)
            try:
                verification = (self.verifications.for_candidate(session_id, cand.id) or [None])[-1]
            except Exception:
                verification = None
            risks = [
                str(a.reason)
                for a in (self.assessments.list(
                    session_id, kind="kdp_risk", subject_id=str(cand.id), limit=20
                ) or [])
                if str(getattr(a, "outcome", "")) == "fail"
            ]
            try:
                card = score_candidate(
                    cand,
                    claims=claims,
                    evidence=ev,
                    whitespace=ws.get(cand.id),
                    verification=verification,
                    risk_flags=risks,
                    movements=self.history.compare(
                        cand.niche, marketplace=cand.marketplace,
                        days=int(getattr(self.config, "history_compare_days", 120)),
                    ),
                )
            except Exception:
                continue
            cards[cand.id] = card
            try:
                with self.db.tx() as conn:
                    conn.execute(
                        """
                        INSERT INTO opportunity_scores
                            (session_id, candidate_id, created_at, composite,
                             measured_share, verdict, dimensions)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT (session_id, candidate_id) DO UPDATE SET
                            created_at = excluded.created_at,
                            composite = excluded.composite,
                            measured_share = excluded.measured_share,
                            verdict = excluded.verdict,
                            dimensions = excluded.dimensions
                        """,
                        (
                            session_id, cand.id, iso_now(), card.composite,
                            card.measured_share, card.verdict,
                            json.dumps(
                                {k: d.to_dict() for k, d in card.dimensions.items()},
                                default=str,
                            ),
                        ),
                    )
            except Exception:
                pass
        self._scorecards[session_id] = cards
        return compare_cards(cards.values())

    def _update_watchlist(self, session_id: str) -> dict[str, int]:
        """Add/review promising-but-unproven niches; promote or discard them."""
        written = {"watched": 0, "promoted": 0, "discarded": 0, "reviewed": 0}
        if not getattr(self.config, "watchlist_enabled", True):
            return written
        revisit_days = int(getattr(self.config, "watchlist_revisit_days", 14))
        compare_days = int(getattr(self.config, "history_compare_days", 120))
        ws = self._whitespace_scores(session_id)

        # 1. Current candidates that are not settled: watch them.
        for cand in self.candidates.list(session_id, limit=500):
            if cand.status in ("verified", CAND_REJECTED):
                continue
            score = ws.get(cand.id)
            entry = self.watchlist.add(
                cand.niche,
                marketplace=cand.marketplace,
                reason=(cand.rationale or "promising but unproven at the end of a pass")[:600],
                session_id=session_id,
                strength=float(getattr(score, "score", None) or 0.0),
                meta={"candidate_id": cand.id, "status": cand.status},
                revisit_days=revisit_days,
            )
            if entry is None:
                continue
            written["watched"] += 1

        # 2. Every watching entry that is due is reviewed against dated moves,
        #    including entries created by EARLIER sessions (the point of it).
        for entry in self.watchlist.due(limit=40):
            score = None
            cand = self._find_candidate_by_niche(session_id, entry.niche)
            if cand is not None:
                score = getattr(ws.get(cand.id), "score", None)
            if score is None and entry.strength:
                score = entry.strength
            movements = self.history.compare(
                entry.niche, marketplace=entry.marketplace, days=compare_days
            )
            if not movements and score is None:
                continue  # nothing new to judge: leave it for the next revisit
            outcome = self.watchlist.evaluate(
                entry.id,
                movements=movements,
                score=score,
                session_id=session_id,
                revisit_days=revisit_days,
            )
            if outcome is None:
                continue
            written["reviewed"] += 1
            if outcome.status == STATUS_PROMOTED:
                written["promoted"] += 1
                if cand is None:
                    self.candidates.create(
                        session_id,
                        niche=entry.niche,
                        marketplace=entry.marketplace,
                        rationale=(
                            "Promoted from the persistent watchlist: dated evidence "
                            "strengthened across runs (" + "; ".join(outcome.signals[:3]) + ")"
                        ),
                        meta={"from_watchlist": entry.id, "promoted_by": "history"},
                    )
                self.trace.record(
                    session_id, KIND_CANDIDATE,
                    f"Watchlist promotion: {entry.niche} strengthened across runs "
                    f"({'; '.join(outcome.signals[:3]) or 'measured movement'})",
                )
            elif outcome.status == "discarded":
                written["discarded"] += 1
                self.trace.record(
                    session_id, KIND_CANDIDATE,
                    f"Watchlist discard: {entry.niche} weakened two reviews in a row "
                    f"({'; '.join(outcome.signals[:3]) or 'negative movement'})",
                )
        return written

    def _plan_investigation(self, session_id: str) -> dict[str, Any]:
        """Allocate more research to stronger candidates with open questions."""
        candidates = [
            c for c in self.candidates.list(session_id, limit=500)
            if c.status != CAND_REJECTED
        ]
        if not candidates:
            return {}
        ws = self._whitespace_scores(session_id)
        all_evidence = self._all_browser_evidence(session_id)
        evidence_kinds: dict[str, set[str]] = {}
        claims_by_candidate: dict[str, list[Any]] = {}
        for cand in candidates:
            claims = self.claims.list(session_id, candidate_id=cand.id, limit=300)
            claims_by_candidate[cand.id] = claims
            cited = {i for c in claims for i in c.evidence_ids}
            ev = [e for e in all_evidence if str(e.get("id") or "") in cited]
            evidence_kinds[cand.id] = {str(e.get("kind") or "") for e in ev}
        review = self._critic_reviews.get(session_id)
        critic_verdicts: dict[str, Any] = {}
        critic_reasons: dict[str, list[str]] = {}
        if review is not None:
            for cand in candidates:
                row = review.verdict_for(cand.niche)
                if row is not None:
                    critic_verdicts[cand.id] = row
                    critic_reasons[cand.id] = [row.reason] if row.reason else []
        verification = {
            cand.id: (self.verifications.for_candidate(session_id, cand.id) or [None])[-1]
            for cand in candidates
        }
        targets = assess_investigation(
            candidates,
            claims_by_candidate=claims_by_candidate,
            evidence_kinds_by_candidate=evidence_kinds,
            whitespace_by_candidate=ws,
            verification_by_candidate=verification,
            critic_verdicts=critic_verdicts,
            critic_reasons=critic_reasons,
        )[: int(getattr(self.config, "investigation_max_targets", 8))]
        allocation = allocate_investigation(
            targets, capacity=int(getattr(self.config, "investigation_capacity", 6))
        )
        plan = {
            "targets": [t.to_dict() for t in targets],
            "allocation": allocation,
            "directives": investigation_lines(targets, limit=6),
            "at": iso_now(),
        }
        try:
            self.checkpoints.save(
                session_id, f"investigation_plan:{self._pass_round(session_id)}", plan
            )
        except Exception:
            pass
        return plan

    async def _intelligence_upgrade(
        self, session_id: str, session: Any, phase_outputs: dict[str, Any]
    ) -> None:
        """Run the whole upgrade layer once per pass (durable marker)."""
        key = f"intelligence_upgrade:{self._pass_round(session_id)}"
        try:
            prior = self.checkpoints.get_safe(session_id, key)
        except Exception:
            prior = None
        if prior is not None and (prior.payload or {}).get("done"):
            return
        summary: dict[str, Any] = {}
        summary["history"] = self._harvest_history(session_id)
        summary["critic"] = await self._critic_pass(session_id, session, phase_outputs)
        summary["scores"] = self._score_candidates(session_id)[:8]
        summary["watchlist"] = self._update_watchlist(session_id)
        summary["investigation"] = self._plan_investigation(session_id)
        try:
            self.checkpoints.save(
                session_id, key, {"done": True, "at": iso_now(), "summary": summary}
            )
        except Exception:
            pass
        self.trace.record(
            session_id, KIND_VERIFICATION,
            "Intelligence layer: historical observations recorded, independent "
            "critic consulted, candidates scored on eight dimensions, watchlist "
            "reviewed",
            detail={
                "history": summary["history"],
                "watchlist": summary["watchlist"],
                "scores": len(summary["scores"]),
            },
        )

    def _intelligence_digest(self, session_id: str) -> dict[str, Any]:
        """What the model should see from this layer in its prompts."""
        out: dict[str, Any] = {}
        try:
            if getattr(self.config, "watchlist_enabled", True):
                digest = self.watchlist.digest(
                    limit=int(getattr(self.config, "watchlist_max_digest", 12))
                )
                if digest:
                    out["watchlist"] = digest
        except Exception:
            pass
        try:
            review = self._critic_reviews.get(session_id)
            if review is not None:
                out["critic"] = {
                    "model": review.model,
                    "summary": review.summary[:800],
                    "challenges": review.challenges[:6],
                    "weaknesses": review.weaknesses[:6],
                    "disprove_attempts": review.disprove_attempts[:4],
                }
        except Exception:
            pass
        try:
            cards = self._scorecards.get(session_id) or {}
            rows = compare_cards(cards.values())[:6]
            if rows:
                out["scores"] = rows
        except Exception:
            pass
        try:
            plan_cp = self.checkpoints.get_safe(
                session_id, f"investigation_plan:{self._pass_round(session_id)}"
            )
            directives = (plan_cp.payload or {}).get("directives") if plan_cp else None
            if directives:
                out["investigation"] = directives
        except Exception:
            pass
        return out

    # ---------------------------------------------------- strategic pivot
    def _maybe_strategic_pivot(
        self, session_id: str, session: Any, pivot_round: int, session_started: float
    ) -> bool:
        """Strategic focus pivot gate (runs after Phase 8's integrity pipeline).

        The methodology is allowed to conclude that the whole focus is
        unviable — deep research and niche-down included. When that happens
        (zero candidates verified) and the session can still afford another
        full pass, discovery re-enters on a NEW focus. The pivot is durable
        (event + trace + 'focus_pivots' checkpoint) and its directive is
        re-injected into every prompt of the next pass. Returns True when a
        pivot pass should run.
        """
        if pivot_round >= self.config.max_focus_pivots:
            return False
        survivors = self.candidates.list(
            session_id, status="verified", limit=500
        )
        if survivors:
            return False
        # A pivot spends a whole new P1→P9 pass: only while most of the
        # session's hard time budget is still available.
        budget = self.config.session_hard_timeout_hours * 3600
        elapsed = time.monotonic() - session_started
        remaining = budget - elapsed
        if remaining < budget * self.rc.min_remaining_session_fraction_for_pivot:
            self.events.append(
                session_id, level="info", actor="agent",
                action="focus_pivot_skipped_no_time_budget",
                detail={"round": pivot_round + 1,
                        "remaining_seconds": round(remaining, 1)},
            )
            return False

        all_cands = self.candidates.list(session_id, limit=500)
        dead = [c for c in all_cands if c.status == "rejected"]
        unresolved = [c for c in all_cands if c.status not in ("rejected", "verified")]
        directive = focus_pivot_directive(
            round_no=pivot_round + 1,
            dead_niches=[c.niche for c in dead],
            unresolved_niches=[c.niche for c in unresolved],
            has_brief=bool((session.prompt or "").strip()),
        )
        record: dict[str, Any] = {
            "round": pivot_round + 1,
            "at": iso_now(),
            "verified": 0,
            "rejected": len(dead),
            "dead_niches": [c.niche[:120] for c in dead[:8]],
            "unresolved_niches": [c.niche[:120] for c in unresolved[:8]],
            "directive": directive,
        }
        prior = self.checkpoints.get_safe(session_id, "focus_pivots")
        pivots = list((prior.payload or {}).get("pivots") or []) if prior else []
        pivots.append(record)
        self.checkpoints.save(session_id, "focus_pivots", {"pivots": pivots})
        self.events.append(
            session_id, level="warn", actor="agent", action="focus_pivot",
            detail={
                "round": record["round"],
                "rejected": record["rejected"],
                "dead_niches": record["dead_niches"],
                "pivot_budget_remaining": self.config.max_focus_pivots - pivot_round - 1,
            },
        )
        self.trace.record(
            session_id, KIND_PIVOT,
            focus_pivot_text(record["round"], record["rejected"]),
            detail={"round": record["round"], "rejected": record["rejected"]},
        )
        return True

    # ---------------------------------------------------------- target refill
    def _maybe_target_refill(
        self, session_id: str, session: Any, session_started: float
    ) -> bool:
        """Target gate: the owner asked for N verified niches and verification
        left fewer. Re-open the earlier phases to rediscover MORE — a TARGET
        REFILL, distinct from the zero-survivor focus pivot:

        - the focus stays (no fresh-focus directive),
        - ALL phase analyses are kept: the re-run continues from what the
          session already knows instead of going back empty,
        - verified candidates are never re-verified and rejected niches
          stay rejected (see _run_integrity_pipeline + the refill directive),
        - bounded by MAX_TARGET_REFILLS and the session's time budget, both
          durable (event + trace + 'target_refills' checkpoint).

        Returns True when a refill pass should run.
        """
        target = self._niche_target(session_id, session)
        if target <= 0:
            return False
        verified = len(
            self.candidates.list(session_id, status="verified", limit=500)
        )
        if verified >= target:
            return False
        rounds = self._target_refill_rounds(session_id)
        if rounds >= self.config.max_target_refills:
            self.events.append(
                session_id, level="info", actor="agent",
                action="target_refill_budget_exhausted",
                detail={"target": target, "verified": verified, "rounds": rounds},
            )
            return False
        # A refill re-opens the earlier phases, so it needs real time left.
        budget = self.config.session_hard_timeout_hours * 3600
        elapsed = time.monotonic() - session_started
        remaining = budget - elapsed
        if remaining < budget * self.rc.min_remaining_session_fraction_for_pivot:
            self.events.append(
                session_id, level="info", actor="agent",
                action="target_refill_skipped_no_time_budget",
                detail={"round": rounds + 1, "target": target,
                        "verified": verified, "remaining_seconds": round(remaining, 1)},
            )
            return False
        dead = [
            c for c in self.candidates.list(session_id, limit=500)
            if c.status == "rejected"
        ]
        record: dict[str, Any] = {
            "round": rounds + 1,
            "at": iso_now(),
            "target": target,
            "verified": verified,
            "rejected": len(dead),
            "rejected_niches": [c.niche[:120] for c in dead[:12]],
        }
        try:
            prior = self.checkpoints.get_safe(session_id, "target_refills")
            refills = list((prior.payload or {}).get("refills") or []) if prior else []
            refills.append(record)
            self.checkpoints.save(session_id, "target_refills", {"refills": refills})
        except Exception:
            pass  # the refill proceeds even if its record hiccups
        self.events.append(
            session_id, level="warn", actor="agent", action="target_refill",
            detail={"round": record["round"], "target": target,
                    "verified": verified, "rejected": len(dead),
                    "remaining_seconds": round(remaining, 1)},
        )
        self.trace.record(
            session_id, KIND_PIVOT,
            f"Target refill (round {record['round']}): {verified} of {target} "
            "verified niches — re-opening the earlier phases to discover more; "
            "everything already analyzed is kept, verified results stay "
            "verified and rejected niches stay rejected",
            detail={"round": record["round"], "target": target,
                    "verified": verified},
        )
        return True

    def _current_pivot_directive(self, session_id: str) -> str | None:
        """The latest strategic pivot directive, or None for a normal pass.

        Read from the durable checkpoint (never run-local state) so a paused
        or restarted session keeps the pivot framing on every prompt.
        """
        cp = self.checkpoints.get_safe(session_id, "focus_pivots")
        pivots = list((cp.payload or {}).get("pivots") or []) if cp else []
        if not pivots:
            return None
        text = str(pivots[-1].get("directive") or "").strip()
        return text or None

    def _focus_pivot_history(self, session_id: str) -> list[dict[str, Any]]:
        """Durable pivot history for the final report (without directives)."""
        cp = self.checkpoints.get_safe(session_id, "focus_pivots")
        pivots = list((cp.payload or {}).get("pivots") or []) if cp else []
        out: list[dict[str, Any]] = []
        for p in pivots:
            if not isinstance(p, dict):
                continue
            out.append({
                "round": p.get("round"),
                "at": p.get("at") or "",
                "rejected": p.get("rejected", 0),
                "dead_niches": list(p.get("dead_niches") or []),
                "unresolved_niches": list(p.get("unresolved_niches") or []),
            })
        return out

    def _register_candidate_claims(
        self,
        session_id: str,
        cand: Any,
        phase_outputs: dict[str, Any],
        evidence_kinds: dict[str, str] | None = None,
    ) -> None:
        """Register the candidate's important factual claims from the durable
        phase analyses. Claims the model asserted WITHOUT evidence ids are
        registered as unsupported (quality: model_inference) — they count
        against the candidate's claim-integrity ratios rather than silently
        becoming report facts."""
        niche = cand.niche.strip().lower()
        if not niche:
            return
        existing = {
            c.statement.strip().lower()
            for c in self.claims.list(session_id, candidate_id=cand.id, limit=500)
        }

        def _claim(kind: str, statement: str, evidence_ids: list[str], interpretation: str) -> None:
            statement = (statement or "").strip()
            if not statement or statement.lower() in existing:
                return
            if len(statement) < 8:
                return
            # Chain-of-custody enforcement: cited evidence must EXIST in this
            # session. Fabricated or foreign ids are dropped deterministically.
            valid_ids = self._valid_evidence_ids(session_id, evidence_ids)
            self.claims.create(
                session_id,
                kind=kind,
                statement=statement,
                evidence_ids=valid_ids,
                candidate_id=cand.id,
                interpretation=interpretation,
                meta={"source": "phase_analysis"},
                evidence_kinds=evidence_kinds,
            )
            existing.add(statement.lower())

        def _mentions(text: str) -> bool:
            # Analysis phases routinely phrase a niche SHORTER or slightly
            # differently than niching did ("facts encyclopedias" vs
            # "children's illustrated facts encyclopedias for ages 8-12").
            # The old prefix test (first 24 chars of the candidate niche
            # inside the analysis label) missed those, the analyses
            # registered NO claims, and the claim/evidence quality gates
            # failed a perfectly healthy run. Same containment rule the
            # ledger backfill already uses for exactly this mismatch.
            a = niche
            b = (text or "").strip().lower()
            if not a or not b:
                return False
            if len(a) < 8 or len(b) < 8:
                return a == b
            return a in b or b in a

        # Seed evidence (adjacency promotions, and any candidate created with
        # its own evidence ids): register ONE chain-of-custody claim pointing
        # at records that really exist, so a candidate born mid-run is judged
        # on captured evidence instead of on silence.
        seed_ids = [str(e) for e in ((cand.meta or {}).get("seed_evidence_ids") or [])]
        if seed_ids:
            _claim(
                "demand",
                f"Measured market signal observed for candidate: {cand.niche}",
                seed_ids,
                "seed evidence captured when this candidate was created",
            )

        for m in (phase_outputs.get("competitive_landscape") or {}).get("competitive_maps") or []:
            if isinstance(m, dict) and _mentions(str(m.get("niche", ""))):
                _claim("competition", str(m.get("saturation") or ""),
                       [str(e) for e in (m.get("evidence_ids") or [])],
                       "competitive landscape map")
        for cm in (phase_outputs.get("consumer_intelligence") or {}).get("consumer_maps") or []:
            if isinstance(cm, dict) and _mentions(str(cm.get("niche", ""))):
                for c in (cm.get("complaints") or [])[:6]:
                    _claim("consumer_need", str(c),
                           [str(e) for e in (cm.get("evidence_ids") or [])],
                           "recurring reader complaint")
        for d in (phase_outputs.get("demand_validation") or {}).get("demand_assessments") or []:
            if isinstance(d, dict) and _mentions(str(d.get("niche", ""))):
                _claim("demand", str(d.get("verdict") or ""),
                       [str(e) for e in (d.get("evidence_ids") or [])],
                       "demand validation assessment")
        for g in (phase_outputs.get("opportunity_gap") or {}).get("gap_analyses") or []:
            if isinstance(g, dict) and _mentions(str(g.get("niche", ""))):
                _claim("market_gap", str(g.get("competitors_fail") or ""),
                       [str(e) for e in (g.get("evidence_ids") or [])],
                       "opportunity-gap analysis")

    @staticmethod
    def _model_verdict_for(phase_outputs: dict[str, Any], niche: str) -> str | None:
        """The model's Phase-8 verdict for this niche, if it gave one."""
        n = niche.strip().lower()
        for v in (phase_outputs.get("adversarial_verification") or {}).get("verdicts") or []:
            if isinstance(v, dict) and str(v.get("niche", "")).strip().lower() == n:
                return str(v.get("verdict") or "").strip().lower() or None
        return None

    def _authoritative_verification_status(self, session_id: str, candidate_id: str) -> str:
        """Best deterministic verification verdict for a candidate, mapped
        onto the opportunity's verification_status field."""
        vers = VerificationStore(self.db).for_candidate(session_id, candidate_id)
        verdicts = [v.verdict for v in vers if v.verdict]
        if "verified" in verdicts:
            return "verified"
        if "verified_with_limitations" in verdicts:
            return "verified_with_limitations"
        if "rejected" in verdicts:
            return "rejected"
        if "inconclusive" in verdicts:
            return "inconclusive"
        return "adversarially verified"  # Phase-8-only fallback (pre-pipeline)

    def _valid_evidence_ids(self, session_id: str, evidence_ids: list[str]) -> list[str]:
        """Filter a model-supplied evidence-id list down to ids that actually
        exist in this session (browser evidence + research evidence)."""
        if not evidence_ids:
            return []
        known = {
            e.id for e in self.browser_evidence.list(session_id, limit=5000)
        } | {
            e.id for e in self.evidence.list(session_id, limit=5000)
        }
        return [str(e) for e in evidence_ids if str(e) in known]

    def _all_browser_evidence(self, session_id: str) -> list[dict[str, Any]]:
        return [
            {
                "id": e.id,
                "kind": e.kind,
                "marketplace": e.marketplace,
                "title": e.title,
                "url": e.url,
                "data": e.data,
                "captured_at": e.captured_at,
            }
            for e in self.browser_evidence.list(session_id, limit=2000)
        ]

    # ------------------------------------------------------------------ digests
    def _depth_note(self, session_started: float) -> str:
        """One deterministic line telling the model how much research time is
        left to spend.

        Depth is a backend decision (raised floors do the enforcing), but the
        model must know that committing while budget remains wastes hours the
        session still has — so it opens pages it has not opened instead of
        re-running searches and stalling.
        """
        try:
            min_hours = float(getattr(self.config, "research_min_hours", 0) or 0)
        except (TypeError, ValueError):
            return ""
        if min_hours <= 0:
            return ""
        elapsed = max(0.0, time.monotonic() - session_started)
        remaining = min_hours * 3600 - elapsed
        if remaining <= 0:
            return ""
        hard = max(1, int(getattr(self.config, "session_hard_timeout_hours", 12)))
        mins = max(1, int(-(-remaining // 60)))
        return (
            f"The session is {max(1, int(elapsed // 60))} min into its research "
            f"and still owes depth: {mins} min of the {min_hours:g}-hour minimum "
            f"remain, inside a {hard}-hour budget. Until that minimum is met the "
            "exit gate demands DEEPER evidence — new sources, competitor product "
            "pages, reader reviews, category pages you have not opened — never "
            "the same searches again. Widen and read before considering a commit."
        )

    def _latest_screenshot(self) -> bytes | None:
        """Newest browser screenshot bytes for vision input (may be None)."""
        getter = getattr(self.executor.collector, "last_screenshot", None)
        return getter if isinstance(getter, (bytes, type(None))) else None

    def _take_action_screenshots(self) -> list[dict[str, Any]]:
        """Drain queued action screenshots (e.g. an autocomplete batch)."""
        taker = getattr(self.executor.collector, "take_action_screenshots", None)
        if not callable(taker):
            return []
        try:
            items = taker()
        except Exception:
            return []
        out: list[dict[str, Any]] = []
        for item in items or []:
            if isinstance(item, dict) and isinstance(item.get("png"), (bytes, bytearray)):
                out.append({
                    "label": str(item.get("label") or ""),
                    "png": bytes(item["png"]),
                })
        return out

    def _read_evidence_action(
        self, session_id: str, args: dict[str, Any]
    ) -> None:
        """Return one stored evidence record's complete data to the model.

        The repeated EVIDENCE SO FAR section is bounded, so older records are
        shown as compact summaries. This action keeps their full data one
        step away without re-sending every record on every iteration.
        """
        eid = str(
            args.get("evidence_id") or args.get("id") or args.get("evidence") or ""
        ).strip()
        entry: dict[str, Any] = {"action": "read_evidence", "ok": False}
        try:
            rec = self.browser_evidence.get(eid) if eid else None
            if rec is None or rec.session_id != session_id:
                entry["error"] = "evidence record not found for this session"
            else:
                payload = rec.to_dict()
                payload.pop("session_id", None)
                text = json.dumps(
                    payload, ensure_ascii=False, separators=(",", ":"), default=str
                )
                if len(text) > 60_000:
                    text = text[:60_000] + "… [record truncated at 60000 chars]"
                entry.update(ok=True, summary=text)
        except Exception as exc:
            entry["error"] = f"read_evidence failed: {type(exc).__name__}: {exc}"[:300]
        bucket = self._recent_action_results.setdefault(session_id, [])
        bucket.append(entry)
        del bucket[:-200]
        try:
            self.events.append(
                session_id, level="info", actor="agent",
                action="evidence_read",
                detail={"evidence_id": eid[:80], "ok": bool(entry.get("ok"))},
            )
        except Exception:
            pass

    # ------------------------------------------------------- action feedback
    def _note_action_result(
        self, session_id: str, action: str, result: Any, *, error: str | None = None
    ) -> None:
        """Keep a compact, bounded record of what the model's actions DID.

        The next prompt replays it, so the model can see that a click matched
        nothing, that a scroll moved the page, or that a search measured
        30,000 results — instead of re-requesting blind actions. Bounded to the
        last few results: it is feedback, not a transcript.
        """
        entry: dict[str, Any] = {
            "action": action,
            "ok": bool(getattr(result, "ok", False)) if result is not None else False,
        }
        if result is not None:
            entry["summary"] = str(getattr(result, "summary", "") or "")
            if getattr(result, "error", None):
                entry["error"] = str(result.error)
        elif error:
            entry["error"] = str(error)
        bucket = self._recent_action_results.setdefault(session_id, [])
        bucket.append(entry)
        # Every action of this phase: a window of eight made the model repeat
        # work whose result had already scrolled out of its own feedback.
        del bucket[:-200]

    # ------------------------------------------- better approach + skills
    def _approach_items(self, session_id: str) -> list[dict[str, Any]]:
        """Every better approach recorded for this run (durable checkpoint)."""
        try:
            cp = self.checkpoints.get_safe(session_id, "better_approaches")
            items = list((cp.payload or {}).get("items") or []) if cp else []
        except Exception:
            items = []
        return [i for i in items if isinstance(i, dict)]

    def _approach_applied_spec(self, session_id: str, base_spec: Any) -> Any:
        """Apply the better approaches that target `base_spec`'s phase.

        The returned spec carries the declared method as the phase guidance
        and the declared extra output fields in its required contract. The
        override changes HOW that part is done only: no phase, original
        field, floor or evidence gate is removed (see app.methodology).
        """
        key = str(getattr(base_spec, "key", "") or "")
        active = [
            i for i in self._approach_items(session_id)
            if str(i.get("target") or "") == key
            and i.get("approach") and (i.get("steps") or i.get("actions"))
        ]
        if not active:
            return base_spec
        return apply_better_approach_spec(base_spec, active)

    def _capture_better_approach(
        self, session_id: str, phase: str, content: Any
    ) -> dict[str, Any] | None:
        """Validate and record a better method for ONE part of the research.

        Returns the stored override so the caller can run its actions right
        away; None when absent or rejected. Accepted only with a concrete
        'why' (necessity) and a concrete procedure ('steps' or 'actions'),
        at most MAX_BETTER_APPROACHES_PER_RUN per run and once per part.
        It never removes a phase, a required field or an evidence gate.
        """
        if not isinstance(content, dict):
            return None
        raw = content.get("better_approach")
        if not raw:
            return None

        def _reject(reason: str) -> None:
            self.events.append(
                session_id, level="warn", actor="model",
                action="better_approach_rejected",
                detail={"phase": phase, "reason": reason[:400]},
            )
            self._note_action_result(
                session_id, "better_approach", None, error=reason
            )

        try:
            norm = normalize_better_approach(raw, current_phase=phase)
        except ValueError as exc:
            _reject(str(exc))
            return None
        items = self._approach_items(session_id)
        if len(items) >= MAX_BETTER_APPROACHES_PER_RUN:
            _reject(
                f"better approach refused: this run already applies "
                f"{len(items)} (limit {MAX_BETTER_APPROACHES_PER_RUN}) — keep "
                "a better approach for a part where the default method is "
                "genuinely not enough"
            )
            return None
        if any(str(i.get("key") or "") == norm["key"] for i in items):
            _reject(
                f"better approach refused: one is already in force for "
                f"{norm['part']!r} — continue with it"
            )
            return None
        entry = {
            "key": norm["key"],
            "phase": phase,            # the phase where it was declared
            "target": norm["phase"],   # the phase whose method it changes
            "part": norm["part"],
            "approach": norm["approach"],
            "why": norm["why"],
            "steps": norm["steps"],
            "actions": norm["actions"],
            "output_fields": norm["output_fields"],
            "pass": self._pass_round(session_id),
            "at": iso_now(),
        }
        items.append(entry)
        try:
            self.checkpoints.save(
                session_id, "better_approaches", {"items": items}
            )
        except Exception:
            pass
        self.events.append(
            session_id, level="info", actor="model",
            action="better_approach_recorded",
            detail={
                "phase": phase, "target": entry["target"],
                "part": entry["part"][:160],
                "approach": entry["approach"][:300],
                "why": entry["why"][:300],
                "steps": len(entry["steps"]),
                "actions": len(entry["actions"]),
                "output_fields": entry["output_fields"],
            },
        )
        try:
            self.trace.record(
                session_id, KIND_DISCOVERY,
                f"Better approach APPLIED for {entry['part']}: "
                f"{entry['approach'][:160]}"
                + (f" — because {entry['why'][:120]}" if entry["why"] else "")
                + (
                    f" · +{len(entry['actions'])} action(s) run now"
                    if entry["actions"] else ""
                ),
            )
        except Exception:
            pass
        self._note_action_result(
            session_id, "better_approach",
            type("R", (), {
                "ok": True,
                "summary": (
                    f"better approach APPLIED to {entry['target'] or phase} — "
                    f"{entry['part']}: its steps replace the default guidance "
                    "for that part"
                    + (
                        f"; extra required field(s): "
                        f"{', '.join(entry['output_fields'])}"
                        if entry["output_fields"] else ""
                    )
                    + (
                        f"; {len(entry['actions'])} action(s) run now"
                        if entry["actions"] else ""
                    )
                ),
            })(),
        )
        return entry

    def _approach_note(self, session_id: str, phase: str = "") -> str:
        """Prompt block: every better approach in force in this run."""
        items = [i for i in self._approach_items(session_id) if i.get("approach")]
        if not items:
            return ""
        lines = [
            "BETTER APPROACHES IN FORCE IN THIS RUN (declared by you because "
            "the default method was not enough for that part. For its target "
            "phase the runner replaces the default guidance with its steps "
            "and adds its output fields to the required contract; no phase, "
            "field or evidence gate is removed):"
        ]
        for item in items:
            target = str(item.get("target") or item.get("phase") or "")
            tag = "IN FORCE HERE" if phase and target == phase else f"for {target or 'research'}"
            head = f"- [{tag}] "
            if item.get("part"):
                head += f"{item['part']}: "
            head += str(item.get("approach") or "")
            if item.get("why"):
                head += f" (because {item['why']})"
            steps = [s for s in (item.get("steps") or []) if str(s).strip()]
            if steps:
                head += " Steps: " + "; ".join(
                    f"{i}. {s}" for i, s in enumerate(steps, 1)
                )
            lines.append(head)
        return "\n".join(lines)

    def _save_skill_action(
        self, session_id: str, phase: str, args: dict[str, Any]
    ) -> None:
        """Store a proven research method as a cross-session skill."""
        try:
            norm = normalize_skill(args)
            skill = self.skills.save(
                name=norm["name"],
                description=norm["description"],
                when_to_use=norm["when_to_use"],
                steps=norm["steps"],
                evidence=norm["evidence"],
                phase=norm["phase"] or phase,
                origin_session_id=session_id,
            )
        except (SkillError, Exception) as exc:
            reason = f"skill not saved: {exc}"
            self.events.append(
                session_id, level="warn", actor="agent",
                action="skill_save_rejected",
                detail={"phase": phase, "reason": reason[:400]},
            )
            self._note_action_result(session_id, SAVE_SKILL, None, error=reason)
            return
        self.events.append(
            session_id, level="info", actor="agent", action="skill_saved",
            detail={"phase": phase, "skill_id": skill.id,
                    "name": skill.name,
                    "steps": len(skill.steps)},
        )
        try:
            self.trace.record(
                session_id, KIND_DISCOVERY,
                f"Saved a reusable research skill: {skill.name}"
                + (f" — {skill.description[:140]}" if skill.description else ""),
            )
        except Exception:
            pass
        bucket = self._recent_action_results.setdefault(session_id, [])
        bucket.append({
            "action": SAVE_SKILL,
            "ok": True,
            "summary": (
                f"saved skill #{skill.id} '{skill.name}'; it will be shown to "
                "future research sessions"
            ),
        })
        del bucket[:-200]

    # ------------------------------------------------ invented-phase records
    def _invented_phase_history(self, session_id: str) -> list[dict[str, Any]]:
        try:
            cp = self.checkpoints.get_safe(session_id, "invented_phases")
            rows = list((cp.payload or {}).get("phases") or []) if cp else []
        except Exception:
            return []
        return [r for r in rows if isinstance(r, dict)]

    def _record_invented_phase_meta(
        self, session_id: str, meta: dict[str, Any]
    ) -> None:
        rows = self._invented_phase_history(session_id)
        rows.append(dict(meta))
        try:
            self.checkpoints.save(
                session_id, "invented_phases", {"phases": rows}
            )
        except Exception:
            pass

    def _invented_phase_already_ran(
        self, session_id: str, key: str, pass_round: int
    ) -> bool:
        return any(
            str(r.get("key") or "") == key
            and int(r.get("pass") or 0) == int(pass_round)
            for r in self._invented_phase_history(session_id)
        )

    def _unique_invented_key(self, session_id: str, base: str) -> str:
        used = {
            str(r.get("key") or "")
            for r in self._invented_phase_history(session_id)
        }
        if base not in used:
            return base
        n = 2
        while f"{base}_{n}" in used:
            n += 1
        return f"{base}_{n}"

    def _remember(
        self, session_id: str, phase: str, args: dict[str, Any]
    ) -> None:
        """Append one entry to the model's own long-running memory.

        The text is stored exactly as written (no trimming, no cap): the
        model is writing notes to itself, and those words are the whole point.
        A refusal is reported back through the action feedback so the model
        knows its memory entry did not land.
        """
        text = str(args.get("text") or "")
        kind = str(args.get("kind") or "memory").strip() or "memory"
        try:
            if not text.strip():
                raise ValueError("remember needs non-empty 'text'")
            entry = self.research_memory.append(
                session_id, text=text, phase=phase, kind=kind
            )
        except Exception as exc:
            reason = f"memory entry not stored: {exc}"
            self.events.append(
                session_id, level="warn", actor="agent",
                action="memory_write_rejected",
                detail={"phase": phase, "reason": reason[:400]},
            )
            self._note_action_result(session_id, REMEMBER, None, error=reason)
            return
        self.events.append(
            session_id, level="info", actor="agent", action="memory_written",
            detail={"phase": phase, "kind": entry.kind, "chars": len(entry.text)},
        )
        try:
            self.trace.record(
                session_id, KIND_DISCOVERY,
                f"Recorded to its own memory ({entry.kind}): {entry.text[:160]}",
            )
        except Exception:
            pass  # the entry is durable; the feed line is additive
        bucket = self._recent_action_results.setdefault(session_id, [])
        bucket.append({
            "action": REMEMBER,
            "ok": True,
            "summary": (
                f"stored {len(entry.text)} chars as entry #{entry.id}; every "
                "entry is re-read in full on every step"
            ),
        })
        del bucket[:-200]

    def _apply_record_edit(
        self, session_id: str, action: str, args: dict[str, Any], phase: str
    ) -> None:
        """Apply one of the model's record edits, journaling success or refusal."""
        try:
            summary = self.records.apply(session_id, action, args)
        except RecordEditError as exc:
            reason = str(exc)
            self.events.append(
                session_id, level="warn", actor="agent",
                action="record_edit_rejected",
                detail={"edit": action, "phase": phase, "reason": reason[:600]},
            )
            self._note_action_result(session_id, action, None, error=reason)
            return
        self.events.append(
            session_id, level="info", actor="agent",
            action="record_edited",
            detail={"edit": action, "phase": phase, "summary": summary.get("summary", "")[:400]},
        )
        try:
            self.trace.record(
                session_id, KIND_CANDIDATE,
                str(summary.get("summary") or f"{action} applied"),
            )
        except Exception:
            pass  # the edit itself is durable; the feed line is additive
        entry = {
            "action": action,
            "ok": True,
            "summary": str(summary.get("summary") or ""),
        }
        bucket = self._recent_action_results.setdefault(session_id, [])
        bucket.append(entry)
        del bucket[:-200]

    def _evidence_digest(self, session_id: str) -> list[dict[str, Any]]:
        """Bounded, model-safe digest of recent browser evidence.

        Search rows carry a derived ``competition`` sentence: when the model
        regains context here (rather than from the screenshot) it must read
        Amazon's OVERALL total, never the handful of rows the snapshot
        captured. ``result_count`` is normalised to that total too, because
        older rows published the row count under that name.
        """
        items: list[dict[str, Any]] = []
        # EVERY capture this session made (0 = no cap): a page of records made
        # the model reason from a sample of its own research.
        for e in self.browser_evidence.list(
            session_id, limit=self.rc.max_evidence_digest_items or 10_000_000
        ):
            data = e.data
            if e.kind == "search_results" and isinstance(data, dict):
                total = search_total(data)
                data = {
                    **data,
                    "result_count": total,
                    "total_results": total,
                    "results_captured": results_captured(e.data),
                    "competition": competition_text(e.data),
                }
            items.append({
                "id": e.id,
                "kind": e.kind,
                "marketplace": e.marketplace,
                "title": e.title[:120],
                "url": e.url[:160],
                "data": data,
                "captured_at": e.captured_at,
            })
        budget = int(
            getattr(self.config, "evidence_prompt_budget_chars", 60_000) or 0
        )
        return bound_evidence_digest(items, budget_chars=budget)

    def _candidates_digest(self, session_id: str) -> list[dict[str, Any]]:
        """Candidates for the prompt, ordered by headroom (demand ÷
        competition) so the model spends its iterations on the highest-
        headroom candidates first. Ordering only — every candidate stays in
        the list and no verdict changes."""
        rows = self.candidates.list(session_id, limit=10_000_000)
        ws = self._ws_scores.get(session_id) or {}
        items: list[dict[str, Any]] = []
        for c in rows:
            score = ws.get(c.id)
            value = (
                score.to_dict().get("score") if score is not None
                else (c.meta or {}).get("whitespace", {}).get("score")
            )
            item = {
                "candidate_id": c.id,
                "niche": c.niche,
                "status": c.status,
                "marketplace": c.marketplace,
                "score": c.score,
                "whitespace": value,
                "rationale": c.rationale[:200],
            }
            # A follow-up's ledger starts with the previous run's candidates:
            # the verdict they earned there travels with them so the model
            # continues them instead of treating them as unknown.
            inherited = (c.meta or {}).get("continued_from")
            if inherited:
                item["continued_from"] = inherited
            items.append(item)
        items.sort(key=lambda d: (
            -(d["whitespace"] if isinstance(d["whitespace"], (int, float)) else -1.0),
            d["niche"],
        ))
        return items

    def _progress_signature(self, session_id: str) -> dict[str, int]:
        be_count = self.browser_evidence.count(session_id)
        ev_count = len(self.evidence.list(session_id, limit=1))
        cand_count = len(self.candidates.list(session_id, limit=500))
        return {
            "browser_evidence": be_count,
            "evidence_total": be_count + ev_count,
            # Distinct captured sources — the anti-stall signal (duplicates
            # of a query already researched do not raise it).
            "distinct_evidence": self.browser_evidence.distinct_sources(session_id),
            "candidates": cand_count,
        }

    def _output_floor(
        self,
        phase: str,
        prior_outputs: dict[str, Any],
        candidates_seen: int,
        *,
        continuation: bool = False,
        spec: Any = None,
    ) -> int:
        """How many primary-output items this phase needs before it may commit.

        The floor is declared per phase in the methodology (min_output_items)
        and gated on the phase's UPSTREAM INPUT, so a phase is never forced to
        manufacture content it has nothing to work with:
        - discovery has no upstream input → always needs a signal,
        - niching needs Phase 1's signals (or candidates already on record),
        - analysis phases need at least one candidate,
        - adversarial verification and synthesis declare 0 (the deterministic
          pipeline and the opportunity contract decide instead of the model).
        """
        spec = spec or SPECS[phase]
        want = spec.min_output_items
        if want <= 0:
            return 0
        if continuation and phase in (P1_DISCOVERY, P2_NICHING):
            # A continuation may legitimately owe discovery NOTHING: the
            # previous run already produced the signals and the candidates.
            # Forcing a fresh pool here is what restarted the research.
            return 0
        needs = set(spec.consumes)
        if not needs:
            return want
        if "signal" in needs:
            signals = (prior_outputs.get(P1_DISCOVERY) or {}).get("signals")
            return want if (signals or candidates_seen) else 0
        if "discovered" in needs:
            return want if candidates_seen else 0
        return want

    @staticmethod
    def _item_floor(spec: Any, floor: int, *, continuation: bool = False) -> int:
        """Items a phase owes before it may commit.

        A phase that DECLARES content (`min_output_items > 0`) may never
        commit an empty primary list, even when its upstream input is missing
        — an empty hand-over is what left the report's niche, demand and
        consumer lists blank. The floor can only ever be at least 1 there;
        phases 8 and 9 (min 0) stay free, because the deterministic pipeline
        and the opportunity contract decide those instead of the model.
        """
        if continuation and not floor:
            # The continuation already has upstream content in its record; a
            # zero floor there is a decision, not an empty hand-over.
            return 0
        if getattr(spec, "min_output_items", 0) > 0:
            return max(int(floor), 1)
        return int(floor)

    def _phase_gate(
        self,
        phase: str,
        *,
        baseline: dict[str, int],
        latest: dict[str, int],
        prior_outputs: dict[str, Any],
        session_started: float = 0.0,
        continuation: bool = False,
        spec: Any = None,
    ) -> dict[str, Any]:
        """Deterministic exit-gate snapshot for the model's prompt.

        The floors shown here are the LIVE floors: while the session is still
        under its minimum research duration the evidence requirement is the
        depth-raised one, so the model sees exactly how much more research
        the phase owes before it may close.
        """
        spec = spec or SPECS[phase]
        primary = spec.output_contract[0]
        evidence_new = max(0, latest["evidence_total"] - baseline["evidence_total"])
        required = max(
            0, self._evidence_floor(spec.min_evidence, session_started) - evidence_new
        )
        if continuation and phase in (P1_DISCOVERY, P2_NICHING):
            # The record already holds the evidence; nothing is owed here.
            required = 0
        return {
            "primary_output": primary,
            "min_output_items": self._item_floor(
                spec,
                self._output_floor(
                    phase, prior_outputs, latest["candidates"],
                    continuation=continuation, spec=spec,
                ),
                continuation=continuation,
            ),
            "evidence_new": evidence_new,
            "evidence_required": required,
            "duplicate_sources_do_not_count": True,
        }

    def _has_images(self, session_id: str) -> bool:
        from app.uploads import UploadStore

        return bool(UploadStore(self.db, self.config).list(session_id))

    def _reference_images(self, session_id: str) -> list[bytes]:
        """Owner reference images, prepared for the model — cached per run.

        Image-only and image-steered sessions only work if the model can
        actually SEE the uploads: a text note saying "images were uploaded"
        cannot steer a six-hour run. Each image is downscaled to a bounded
        JPEG once (a 20 MB phone photo must never bloat every request) and
        then attached to each model call of this run. Loading is best-effort:
        a corrupt or missing upload simply drops out of the prompt — images
        may only ever improve research, never break it.
        """
        cached = self._ref_images.get(session_id)
        if cached is not None:
            return cached
        images: list[bytes] = []
        try:
            if self.config.model_vision_enabled:
                from app.uploads import UploadStore

                store = UploadStore(self.db, self.config)
                for up in store.list(session_id)[: self.rc.max_reference_images]:
                    try:
                        prepared = self._prepare_reference_image(store.read_bytes(up))
                    except Exception:
                        continue
                    if prepared:
                        images.append(prepared)
        except Exception:
            images = []
        self._ref_images[session_id] = images
        return images

    @staticmethod
    def _prepare_reference_image(data: bytes) -> bytes | None:
        """Downscale/re-encode an uploaded image to a bounded JPEG.

        Returns None for anything unprocessable — transparency is flattened
        onto white, animated formats contribute their first frame only.
        """
        try:
            from io import BytesIO

            from PIL import Image

            img = Image.open(BytesIO(data))
            try:
                img.seek(0)  # animated formats: first frame only
            except (EOFError, AttributeError):
                pass
            if img.mode in ("RGBA", "LA", "P", "PA"):
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.getchannel("A"))
                img = bg
            elif img.mode != "RGB":
                img = img.convert("RGB")
            img.thumbnail((768, 768))
            out = BytesIO()
            img.save(out, format="JPEG", quality=85)
            return out.getvalue()
        except Exception:
            return None

    # ------------------------------------------------------------------ helpers
    def _resolve_marketplaces(self, session: Any) -> tuple[list[Marketplace], str]:
        """Explicit lists are obeyed exactly; otherwise auto-select by
        relevance to the brief (~4-5 marketplaces)."""
        if session.marketplaces:
            mode, marketplaces = resolve_plan(session.marketplaces)
            return marketplaces, mode
        return select_auto(session.prompt or "", session.objective or ""), "auto"

    def _marketplace_mode(self, session_id: str) -> str:
        cp = self.checkpoints.get(session_id, "marketplace_plan")
        return str(cp.payload.get("mode")) if cp else "auto"

    def _hard_rule_block(self, session_id: str, niche: str, where: str) -> str:
        """Refuse a niche that breaks a project hard rule. Returns "" if fine.

        Journals/logbooks and generic markets never become candidates: the
        check runs at every creation site (phase niches, adjacency promotions,
        backfill from analyses) so no research time is spent on a book the
        owner may not write. The refusal is recorded where the owner can see
        it, and the model meets the reason in its next prompt.
        """
        reason = screen_niche(niche)
        if not reason:
            return ""
        self.events.append(
            session_id, level="warn", actor="system",
            action="niche_refused_by_hard_rule",
            detail={"niche": niche[:200], "where": where, "reason": reason[:300]},
        )
        self.trace.record(
            session_id, KIND_CANDIDATE,
            f"Refused {niche[:110]!r}: {reason[:160]}",
        )
        return reason

    def _find_candidate_by_niche(
        self, session_id: str, niche: str, *, verified_only: bool = False
    ):
        """Resolve a model-written niche label to a real candidate row.

        Exact match first. Otherwise the SAME containment rule the claims and
        the ledger backfill already use — analysis phases routinely phrase a
        niche shorter than niching did ("sudden-loss grief journals" vs
        "… for adult children"), and an exact-only lookup silently discarded
        the synthesis dossier built on that candidate. Containment is only
        trusted when exactly ONE candidate matches: an ambiguous label must
        never be attached to the wrong row.

        Synthesis also REPHRASES instead of shortening — "guided grief
        journals for adult children after a sudden loss" is a substring of
        neither label — so a last tier compares the subject words and accepts
        only an unambiguous winner. Without it every dossier whose niche the
        model wrote in its own words was dropped as an orphan, leaving the
        opportunities field empty on otherwise healthy runs.
        """
        wanted = (niche or "").strip().lower()
        if not wanted:
            return None
        cands = self.candidates.list(session_id, limit=500)
        if verified_only:
            cands = [c for c in cands if str(getattr(c, "status", "")) == "verified"]
        for c in cands:
            if c.niche.strip().lower() == wanted:
                return c
        if len(wanted) >= 8:
            matches = [
                c for c in cands
                if len(c.niche.strip().lower()) >= 8
                and (
                    wanted in c.niche.strip().lower()
                    or c.niche.strip().lower() in wanted
                )
            ]
            if len(matches) == 1:
                return matches[0]
        return self._best_token_match(cands, wanted)

    def _best_token_match(self, cands: list[Any], wanted_text: str):
        """The single candidate whose subject words the label covers.

        Coverage = share of the CANDIDATE's content words present in the
        label. Two rows that fit equally well mean the label is ambiguous:
        attach nothing rather than guess.
        """
        wanted = _niche_tokens(wanted_text)
        if not wanted:
            return None
        scored: list[tuple[float, int, Any]] = []
        for c in cands:
            toks = _niche_tokens(c.niche)
            shared = toks & wanted
            if not shared or len(shared) < min(2, len(toks)):
                continue
            coverage = len(shared) / len(toks)
            if coverage < 0.6:
                continue
            scored.append((coverage, len(shared), c))
        if not scored:
            return None
        scored.sort(key=lambda row: (-row[0], -row[1]))
        best = scored[0]
        if len(scored) > 1 and scored[1][:2] == best[:2]:
            return None
        return best[2]

    # ------------------------------------------------------------- report context
    def _report_intelligence(self, session_id: str) -> dict[str, Any]:
        """The upgrade layer's record, shaped for the report writer."""
        out: dict[str, Any] = {}
        try:
            audits = self._audit_reports.get(session_id) or {}
            rows = [
                {
                    "niche": r.niche,
                    "verdict": r.verdict,
                    "claims_audited": r.claims_audited,
                    "supported": r.supported,
                    "dropped_links": r.dropped_links,
                    "problems": r.problems[:4],
                }
                for r in audits.values()
            ]
            if rows:
                out["evidence_audit"] = rows
        except Exception:
            pass
        try:
            review = self._critic_reviews.get(session_id)
            if review is not None:
                out["independent_critic"] = {
                    "model": review.model,
                    "summary": review.summary,
                    "challenges": review.challenges,
                    "alternative_explanations": review.alternative_explanations,
                    "weaknesses": review.weaknesses,
                    "disprove_attempts": review.disprove_attempts,
                    "verdicts": [v.to_dict() for v in review.verdicts],
                }
        except Exception:
            pass
        try:
            cards = self._scorecards.get(session_id) or {}
            if cards:
                out["scores"] = [card.to_dict() for card in cards.values()]
                out["score_comparison"] = compare_cards(cards.values())
        except Exception:
            pass
        try:
            if getattr(self.config, "watchlist_enabled", True):
                watched = self.watchlist.digest(
                    limit=int(getattr(self.config, "watchlist_max_digest", 12))
                )
                if watched:
                    out["watchlist"] = watched
        except Exception:
            pass
        try:
            subjects = self.history.subjects(limit=20)
            if subjects:
                out["historical_coverage"] = subjects
        except Exception:
            pass
        return out

    # ------------------------------------------------------------- failure paths
    def _mark_job(self, session_id: str, status: str, detail: dict[str, Any] | None = None) -> None:
        """Advance the durable research-job row through its autonomy states.

        Jobs are created by the start/resume routes and boot recovery; the
        supervisor owns the vocabulary (queued → initializing → researching →
        completed / failed / waiting_authentication / …). Without these marks
        the durable job row — and the `job_*` events on the owner's feed —
        froze at its creation state forever: a finished session still showed
        a `pending` job. Best-effort: job bookkeeping never blocks research.
        """
        mark = getattr(self.supervisor, "mark", None)
        if mark is None:
            return
        try:
            mark(session_id, status, detail=detail or None)
        except Exception:
            pass  # autonomy bookkeeping is additive; research proceeds

    def _pause_for_auth(self, session_id: str, exc: AuthPauseRequired) -> None:
        self.sessions.update(session_id, status="paused", error=f"authentication required: {exc}")
        self.agent.transition(session_id, "waiting_recovery", substate="auth_required")
        self._mark_job(session_id, "waiting_authentication", {"note": str(exc)[:200]})
        self.errors.record(
            session_id, scope="browser_auth", severity="warning",
            message=str(exc), recoverable=True,
        )
        self.events.append(
            session_id, level="warn", actor="browser", action="paused_for_auth",
            detail=exc.detail,
        )
        self.checkpoints.save(
            session_id, "paused:auth", {"reason": str(exc), "detail": exc.detail, "at": iso_now()},
        )

    def _pause_for_model(self, session_id: str, exc: Exception) -> None:
        self.sessions.update(session_id, status="paused", error=f"model failure: {exc}")
        self.agent.transition(session_id, "waiting_recovery", substate="model_failure")
        self._mark_job(session_id, "paused", {"note": f"model failure: {str(exc)[:160]}"})
        self.errors.record(
            session_id, scope="model", severity="error",
            message=str(exc), recoverable=True,
        )
        self.events.append(
            session_id, level="error", actor="model",
            action="paused_for_model_failure", detail={"error": str(exc)[:300]},
        )
        self.checkpoints.save(session_id, "paused:model", {"reason": str(exc)[:500], "at": iso_now()})

    def _pause_for_browser(self, session_id: str, exc: BrowserManagerError) -> None:
        self.sessions.update(session_id, status="paused", error=f"browser failure: {exc}")
        self.agent.transition(session_id, "waiting_recovery", substate="browser_failure")
        self._mark_job(session_id, "paused", {"note": f"browser failure: {str(exc)[:160]}"})
        self.errors.record(
            session_id, scope="browser", severity="error", message=str(exc), recoverable=True,
        )
        self.events.append(
            session_id, level="error", actor="browser",
            action="paused_for_browser_failure", detail={"error": str(exc)[:300]},
        )

    def _self_heal(self, session_id: str, exc: Exception, remaining: int) -> None:
        """Recover an unexpected research error WITHOUT failing the session.

        The retry re-enters the methodology at its durable checkpoint
        cursor: completed phases are reused from 'phase_output', the
        interrupted phase resumes from its own iteration checkpoint, and
        discovery preflight is never re-walked — so a heal costs one extra
        attempt, never research quality. Every heal is recorded durably
        (recoverable error state, event, recovery trace, checkpoint) so the
        owner can audit exactly what was recovered; the session fails only
        when the heal budget is spent (and stays owner-resumable even then).
        """
        try:
            # Park the agent in waiting_recovery so the retry's
            # methodology_start transition is legal from ANY mid-phase state.
            self.agent.transition(session_id, "waiting_recovery", substate="self_heal")
        except Exception:
            pass  # already there (or a DB hiccup) — the heal proceeds anyway
        try:
            self.errors.record(
                session_id, scope="runner", severity="warning",
                message=f"{type(exc).__name__}: {exc}", recoverable=True,
            )
            self.events.append(
                session_id, level="warn", actor="system",
                action="research_self_heal",
                detail={
                    "error": str(exc)[:300],
                    "type": type(exc).__name__,
                    "attempts_remaining": remaining,
                    "trace": traceback.format_exc()[-800:],
                },
            )
            self.trace.record(
                session_id, KIND_RECOVERY,
                recovery_text(
                    f"{type(exc).__name__}: {str(exc)[:100]}",
                    f"resuming from the last checkpoint "
                    f"({remaining} recovery attempt(s) left)",
                ),
            )
            self.checkpoints.save(
                session_id, "self_heal",
                {"at": iso_now(), "error": str(exc)[:500],
                 "type": type(exc).__name__, "remaining": remaining},
            )
            self._mark_job(
                session_id, "recovering",
                {"note": f"self-heal: {str(exc)[:160]}"},
            )
        except Exception:
            pass  # audit bookkeeping never blocks the recovery itself

    def _fail(self, session_id: str, exc: Exception) -> None:
        self.sessions.update(session_id, status="failed", error=str(exc)[:500])
        self.agent.transition(session_id, "failed", substate="runner_error")
        self._mark_job(session_id, "failed", {"note": f"{type(exc).__name__}: {str(exc)[:200]}"})
        self.errors.record(
            session_id, scope="runner", severity="critical",
            message=f"{type(exc).__name__}: {exc}", recoverable=False,
        )
        self.events.append(
            session_id, level="error", actor="system", action="research_failed",
            detail={"error": str(exc)[:300], "trace": traceback.format_exc()[-800:]},
        )

    async def _analyst_narrative(self, session_id: str, model: Any) -> dict[str, Any]:
        """Model-written, deterministically grounded analyst prose.

        The backend owns every accounting figure; the model only
        interprets the verified digest (app.report_narrative). Unknown
        numbers cause one corrective retry and are then stripped — an
        invented figure never reaches the report. ANY failure degrades to
        the deterministic report: the narrative is additive, never a
        dependency, and a session must complete without it.
        """
        from app.report_narrative import (
            NARRATIVE_FIELDS,
            NARRATIVE_SYSTEM,
            allowed_numbers,
            build_digest,
            correction_prompt,
            digest_json,
            normalize_narrative,
            user_prompt,
        )

        try:
            digest = build_digest(model.to_dict())
            data = digest_json(digest)
        except Exception:
            return {}
        # Notes are annotations, never measurements: a figure that appears
        # ONLY in a note must not become an allowed figure for the prose.
        allowed = allowed_numbers(digest_json({**digest, "research_notes": []}))
        prompt = user_prompt(data)
        narrative: dict[str, Any] = {}
        unresolved: list[str] = []
        for attempt in (1, 2):
            try:
                reply = await self.model.call(
                    session_id,
                    system=NARRATIVE_SYSTEM,
                    user=prompt,
                    expect_fields=NARRATIVE_FIELDS,
                    label="Writing the analyst report",
                )
            except Exception as exc:  # CancelledError is BaseException — passes
                self.events.append(
                    session_id, level="warn", actor="agent",
                    action=(
                        "report_narrative_unavailable" if attempt == 1
                        else "report_narrative_retry_failed"
                    ),
                    detail={"error": f"{type(exc).__name__}: {exc}"[:300]},
                )
                break  # keep a previously grounded narrative, else deterministic
            try:
                self._record_model_usage(session_id, reply)
            except Exception:
                pass
            try:
                narrative, unresolved = normalize_narrative(
                    getattr(reply, "content", None), allowed=allowed
                )
            except Exception as exc:
                # The narrative is additive. A bug in normalisation must
                # never cost the owner the deterministic report it decorates.
                self.errors.record(
                    session_id, scope="report_narrative", severity="warning",
                    message=f"{type(exc).__name__}: {exc}"[:300], recoverable=True,
                )
                narrative, unresolved = {}, [f"normalisation failed: {exc}"[:200]]
                break
            if narrative and not unresolved:
                break
            if attempt == 1:
                try:
                    prompt = correction_prompt(
                        data, unresolved or ["an unusable section structure"]
                    )
                except Exception:
                    break
        if not narrative:
            self.events.append(
                session_id, level="info", actor="agent",
                action="report_narrative_skipped",
                detail={"unresolved_figures": len(unresolved)},
            )
            return {}
        self.events.append(
            session_id, level="info", actor="agent",
            action="report_narrative_written",
            detail={
                "sections": sorted(narrative.keys()),
                "opportunities_analyzed": len(
                    narrative.get("opportunity_analyses") or {}
                ),
                "figures_removed": len(unresolved),
            },
        )
        return narrative

    # -------------------------------------- final-candidate deep dive
    def _final_candidates(self, session_id: str) -> list[Any]:
        """The candidates that actually reach this report, in report order.

        Opportunity dossiers lead (they ARE the report's portfolio), then
        every other verified survivor — the candidate ledger prints those
        too, so they get the same measured keywords and category maps.
        Rejected and still-unverified candidates never do: they are not
        final. Capped by `dive_max_candidates` so the walk stays bounded.
        """
        cands = {c.id: c for c in self.candidates.list(session_id, limit=500)}
        ordered: list[Any] = []
        seen: set[str] = set()
        for o in self.opportunities.list(session_id, limit=50):
            c = cands.get(o.candidate_id)
            if c is not None and c.id not in seen:
                seen.add(c.id)
                ordered.append(c)
        for c in cands.values():
            if c.id in seen or c.status != CAND_VERIFIED:
                continue
            seen.add(c.id)
            ordered.append(c)
        cap = int(getattr(self.config, "dive_max_candidates", 8))
        return ordered[:max(1, cap)]

    async def _final_deep_dive(self, session_id: str) -> None:
        """Measure backend keywords + both store category maps for every
        candidate that will appear in the report.

        Deterministic (no model) and durable: each finalist's dive is
        checkpointed under `final_dive:<candidate_id>`, so a resumed report
        reuses finished dives and never re-walks. A failure — budget, pause,
        a page that will not open — degrades to fewer measured rows and is
        journaled; it never blocks the report itself.
        """
        cfg = self.config
        if not getattr(cfg, "dive_enabled", True):
            return
        targets = self._final_candidates(session_id)
        if not targets:
            return
        pending: list[Any] = []
        for cand in targets:
            try:
                cp = self.checkpoints.get_safe(session_id, f"final_dive:{cand.id}")
                payload = (cp.payload or {}) if cp else {}
            except Exception:
                payload = {}
            if payload.get("done"):
                continue
            pending.append(cand)
        if not pending:
            return
        try:
            session = self.sessions.require(session_id)
            marketplaces, _mode = self._resolve_marketplaces(session)
        except Exception as exc:
            self.events.append(
                session_id, level="warn", actor="system",
                action="final_dive_skipped",
                detail={"error": f"{type(exc).__name__}: {exc}"[:200]},
            )
            return
        max_kw = int(getattr(cfg, "dive_max_keywords", 20))
        max_cat = int(getattr(cfg, "dive_max_categories", 10))
        self.events.append(
            session_id, level="info", actor="system", action="final_dive_started",
            detail={
                "candidates": [c.id for c in pending],
                "max_keywords_per_candidate": max_kw,
                "max_categories_per_store": max_cat,
                "stores": ["kindle_store", "books"],
            },
        )
        self.trace.record(
            session_id, KIND_DISCOVERY,
            f"Finalist deep dive: measuring up to {max_kw} backend keywords and "
            f"up to {max_cat} categories each for the Kindle Store and the Books "
            f"store on {len(pending)} report candidate(s) — measured, not guessed",
        )
        dive = FinalCandidateDive(
            self.browser,
            self.browser_evidence,
            self.events,
            max_keywords=max_kw,
            max_categories=max_cat,
            autocomplete_queries=int(getattr(cfg, "dive_autocomplete_queries", 24)),
            products_per_store=int(getattr(cfg, "dive_products_per_store", 6)),
            time_budget_seconds=float(getattr(cfg, "dive_time_budget_seconds", 300)),
            max_competition=int(
                getattr(cfg, "dive_max_competition", DEFAULT_MAX_COMPETITION)
            ),
            should_stop=lambda: self._cancelled or self._pause_requested,
        )
        wrote_evidence = False
        for cand in pending:
            if self._cancelled or self._pause_requested:
                break
            # Measure on the candidate's OWN marketplace first: result
            # totals, review barriers and category trees are marketplace
            # specific, and every section reports where its numbers came from.
            res = await dive.run(
                session_id=session_id,
                marketplaces=order_for_marketplace(
                    marketplaces, getattr(cand, "marketplace", "")
                ),
                niche=cand.niche,
                candidate_id=cand.id,
            )
            if res.evidence_ids:
                wrote_evidence = True
            try:
                self.checkpoints.save(
                    session_id, f"final_dive:{cand.id}",
                    {"done": bool(res.done), **res.to_dict()},
                )
            except Exception:
                pass  # the measured evidence is already durable
            self.events.append(
                session_id,
                level="warn" if res.error else "info",
                actor="system",
                action=(
                    "final_dive_candidate_failed" if res.error
                    else "final_dive_candidate_completed"
                ),
                detail={
                    "candidate_id": cand.id,
                    "niche": cand.niche[:120],
                    "keywords_measured": res.keywords_measured,
                    "keywords_rejected": len(res.rejected),
                    "competition_ceiling": res.competition_ceiling,
                    "phrases_mined": res.phrases_mined,
                    "phrases_derived_from_niche": res.phrases_derived,
                    "books_categories": len(res.books_categories),
                    "kindle_categories": len(res.kindle_categories),
                    "reviews_read": len(res.reviews),
                    "stopped_reason": res.stopped_reason,
                    **({"error": res.error} if res.error else {}),
                },
            )
            if res.error:
                self.errors.record(
                    session_id, scope="final_dive", severity="warning",
                    message=res.error[:300], recoverable=True,
                )
        if wrote_evidence:
            # The normal memory harvest ran BEFORE this dive (it is part of
            # the post-Phase-8 work). Distill the new measurements too, so
            # the next session never has to pay for them again.
            self._harvest_memory(session_id)

    async def _finalist_playbooks(
        self, session_id: str, model: Any
    ) -> dict[str, Any]:
        """Write each FINAL candidate's report section from its measured data.

        One model call per candidate, isolated: a candidate whose reply breaks
        grounding gets one corrective retry and then degrades to "no prose"
        for that candidate only — never for the others, and never for the
        report. The measured tables stand on their own either way.
        """
        from app.finalist_playbook import (
            PLAYBOOK_FIELDS,
            PLAYBOOK_SYSTEM,
            build_playbook_digest,
            correction_prompt,
            digest_json,
            normalize_playbook,
            user_prompt,
        )
        from app.report_narrative import allowed_numbers

        sections = [
            s for s in (getattr(model, "finalist_sections", None) or [])
            if isinstance(s, dict) and s.get("candidate_id")
        ]
        if not sections:
            return {}
        out: dict[str, Any] = {}
        for sec in sections:
            # No measured (or at least Amazon-suggested) phrase means there is
            # nothing a title could honestly be built from — skip instead of
            # inviting ungrounded titles.
            if not [
                k for k in (sec.get("keywords") or [])
                if isinstance(k, dict) and str(k.get("keyword") or "").strip()
            ]:
                self.events.append(
                    session_id, level="info", actor="agent",
                    action="finalist_playbook_skipped",
                    detail={
                        "candidate_id": sec.get("candidate_id"),
                        "reason": "no keyword was measured for this candidate",
                    },
                )
                continue
            try:
                digest_sections = build_playbook_digest(sec)
                digest = digest_json(digest_sections)
            except Exception:
                continue
            # Same rule as the analyst prose: a figure that exists only in a
            # note may never be presented as a measured number.
            allowed = allowed_numbers(digest_json({**digest_sections, "notes": []}))
            prompt = user_prompt(digest)
            playbook: dict[str, Any] = {}
            violations: list[str] = []
            for attempt in (1, 2):
                try:
                    reply = await self.model.call(
                        session_id,
                        system=PLAYBOOK_SYSTEM,
                        user=prompt,
                        expect_fields=PLAYBOOK_FIELDS,
                        label=(
                            "Writing the production playbook for "
                            f"{str(sec.get('niche') or '')[:60]}"
                        ),
                    )
                except Exception as exc:  # CancelledError is BaseException
                    self.events.append(
                        session_id, level="warn", actor="agent",
                        action="finalist_playbook_unavailable",
                        detail={
                            "candidate_id": sec.get("candidate_id"),
                            "error": f"{type(exc).__name__}: {exc}"[:300],
                        },
                    )
                    break  # this candidate keeps its measured tables only
                try:
                    self._record_model_usage(session_id, reply)
                except Exception:
                    pass
                playbook, violations = normalize_playbook(
                    getattr(reply, "content", None), allowed=allowed, section=sec
                )
                if playbook and not violations:
                    break
                if attempt == 1:
                    prompt = correction_prompt(digest, violations, sec)
            if not playbook:
                self.events.append(
                    session_id, level="info", actor="agent",
                    action="finalist_playbook_skipped",
                    detail={
                        "candidate_id": sec.get("candidate_id"),
                        "niche": str(sec.get("niche") or "")[:120],
                        "violations": len(violations),
                    },
                )
                continue
            out[str(sec["candidate_id"])] = playbook
            self.events.append(
                session_id, level="info", actor="agent",
                action="finalist_playbook_written",
                detail={
                    "candidate_id": sec.get("candidate_id"),
                    "niche": str(sec.get("niche") or "")[:120],
                    "titles": len(playbook.get("titles") or []),
                    "sections": sorted(playbook.keys()),
                    "figures_removed": len(violations),
                },
            )
        return out

    def _prior_run_records(self, session_id: str) -> list[dict[str, Any]]:
        """The FULL record of every earlier run in this investigation.

        A follow-up's report must read like one analyst who has followed the
        market from the first discovery: not a summary of the previous report,
        but the earlier runs themselves — their briefs, owner instructions,
        reports, measurements, rejected candidates, notes, reasoning, memory and
        trace. Oldest first. Guarded against cycles and bounded only by the
        number of runs in the chain.
        """
        from app.continuation_build import prior_run_records
        from app.reports import ReportStore

        # No depth limit: every ancestor run is part of the record. The
        # dossier's own safety ceiling (REPORT_CONTEXT_CHARS) is what protects
        # a pathologically long chain, not a silent cut-off.
        try:
            return prior_run_records(
                session_id,
                sessions=self.sessions,
                candidates=self.candidates,
                opportunities=self.opportunities,
                verifications=VerificationStore(self.db),
                notes=self.notes,
                browser_evidence=self.browser_evidence,
                reports=ReportStore(self.db, self.config),
                trace=self.trace,
                thoughts=self.thoughts,
                owner_messages=self.owner_messages,
                memory=self.research_memory,
            )
        except Exception as exc:
            self.errors.record(
                session_id, scope="prior_runs", severity="warning",
                message=f"could not read the earlier runs: "
                        f"{type(exc).__name__}: {exc}"[:240],
                recoverable=True,
            )
            return []

    async def _write_ai_report(
        self, session_id: str, model: Any, phase_outputs: dict[str, Any]
    ) -> dict[str, Any] | None:
        """The report, written BY THE MODEL from the whole research record.

        One raw-text call over the complete dossier (app.report_writer), plus
        corrective retries when the draft quotes figures that were never
        measured, selects screenshots that were never captured, comes back
        empty, or the call itself fails. The backend never authors a report,
        so exhausting every attempt returns None and the caller reports the
        failure instead of fabricating one.
        """
        from app.report_writer import (
            REPORT_SYSTEM,
            allowed_for,
            build_report_context,
            correction_prompt,
            normalize_report,
            screenshot_map,
            user_prompt,
        )
        from app.research_data import VerificationStore

        try:
            ctx = build_report_context(
                session_id,
                sessions=self.sessions,
                candidates=self.candidates,
                opportunities=self.opportunities,
                verifications=VerificationStore(self.db),
                claims=self.claims,
                browser_evidence=self.browser_evidence,
                observations=self.observations,
                notes=self.notes,
                thoughts=self.thoughts,
                trace=self.trace,
                owner_messages=self.owner_messages,
                memory=self.research_memory,
                artifacts=self.artifacts,
                model=model.to_dict() if hasattr(model, "to_dict") else {},
                phase_outputs=phase_outputs,
                backlog=self._backlog_items(session_id),
                # Earlier runs of this investigation, with their FULL records.
                prior_runs=self._prior_run_records(session_id),
                # 0 = hand the dossier over whole; a positive value is the
                # owner's own ceiling on the writing prompt.
                context_chars=int(
                    getattr(self.config, "report_context_chars", 1_200_000)
                ),
            )
        except Exception as exc:
            self.errors.record(
                session_id, scope="report_context", severity="warning",
                message=f"{type(exc).__name__}: {exc}"[:300], recoverable=True,
            )
            return None

        # The upgrade layer travels with the report: the independent critic's
        # challenges, the eight-dimension profile with its measured/inferred
        # labels, the evidence audit and the persistent watchlist. The writer
        # must explain weaknesses and failure points from this, not invent them.
        try:
            ctx["intelligence"] = self._report_intelligence(session_id)
        except Exception:
            ctx["intelligence"] = {}
        allowed = allowed_for(ctx)
        shots = screenshot_map(ctx)
        evidence_index = ctx.get("evidence_index") or {}
        prompt = user_prompt(ctx)
        prompt_chars = len(prompt)
        report = None
        attempts = 3
        for attempt in range(1, attempts + 1):
            try:
                reply = await self.model.call(
                    session_id,
                    system=REPORT_SYSTEM,
                    user=prompt,
                    label="Writing the final market report",
                    max_tokens=int(getattr(self.config, "report_max_tokens", 16_000)),
                    text_mode=True,
                )
            except _Cancelled:
                raise
            except Exception as exc:
                self.errors.record(
                    session_id, scope="report_writer", severity="warning",
                    message=f"{type(exc).__name__}: {exc}"[:300], recoverable=True,
                )
                self.events.append(
                    session_id, level="warn", actor="agent",
                    action="report_writer_failed",
                    detail={"attempt": attempt, "of": attempts,
                            "error": f"{type(exc).__name__}: {exc}"[:300]},
                )
                prompt = correction_prompt(ctx, [], [])
                continue
            self._record_model_usage(session_id, reply)
            draft = normalize_report(
                str(getattr(reply, "raw", "") or ""),
                session_id=session_id,
                allowed=allowed,
                screenshots=shots,
                evidence_index=evidence_index,
            )
            report = draft
            too_long = draft is not None and draft.words > 400
            if (
                draft is not None
                and not (draft.removed_numbers or draft.removed_figures)
                and not too_long
            ):
                break
            if attempt < attempts:
                prompt = correction_prompt(
                    ctx,
                    draft.removed_numbers if draft else [],
                    draft.removed_figures if draft else [],
                    length_note=(
                        f"the report was {draft.words} words long and must be "
                        "300–400 words"
                        if too_long and draft is not None else ""
                    ),
                )
        if report is None:
            self.events.append(
                session_id, level="error", actor="agent", action="report_writer_unusable",
                detail={"note": "the model produced no usable report after "
                                 f"{attempts} attempt(s); nothing was invented "
                                 "to replace it",
                        "attempts": attempts},
            )
            return None

        payload = report.to_dict()
        payload.update({
            "authored_by": "model",
            "prior_runs": len(ctx.get("prior_runs") or []),
            "generator": "report_writer.v2",
            "model": str(getattr(self.model, "model_name", "") or ""),
            "context_chars": prompt_chars,
            "evidence_records": len(ctx.get("evidence") or []),
            "screenshots_available": len(shots),
            "context_notes": list(ctx.get("context_notes") or []),
        })
        self.events.append(
            session_id, level="info", actor="agent", action="report_written_by_model",
            detail={
                "words": report.words,
                "screenshots": len(report.figures),
                "citations": len(report.evidence_ids),
                "unknown_figures_removed": len(report.removed_numbers),
                "unknown_screenshots_dropped": len(report.removed_figures),
                "unknown_citations_dropped": len(report.removed_evidence),
                "evidence_records": len(ctx.get("evidence") or []),
                "context_chars": prompt_chars,
            },
        )
        self.trace.record(
            session_id, KIND_REPORT,
            f"Wrote the final report from the full research record "
            f"({report.words} words, {len(report.figures)} screenshots, "
            f"{len(report.evidence_ids)} evidence citations)",
        )
        return payload

    async def _write_final_report(self, session_id: str, phase_outputs: dict[str, Any]) -> None:
        """The report: written by the model, from the whole record, always.

        The backend's entire contribution is the dossier (measured records,
        evidence, screenshots, the chain of earlier runs) and the plumbing
        that resolves citations and enforces grounding. It authors no section,
        no summary, no stamp and no fallback: if the model cannot deliver, the
        session reports that plainly rather than shipping prose nobody wrote.
        """
        from app.report_model import build_report_model
        from app.report_validation import ReportValidator
        from app.research_data import VerificationStore

        # Finalist deep dive FIRST: every candidate that reaches this report
        # gets its backend keywords measured and BOTH store category maps
        # (Kindle Store and Books are different category systems). The
        # results are ordinary evidence, so the model below interprets them
        # instead of inventing them. It degrades — never blocks — the report.
        try:
            await self._final_deep_dive(session_id)
        except Exception as exc:
            self.errors.record(
                session_id, scope="final_dive", severity="warning",
                message=f"{type(exc).__name__}: {exc}"[:300], recoverable=True,
            )

        # The dossier: durable research state assembled for the writer.
        # Headroom scores + backlog feed the report's ranking and its
        # "adjacent opportunities not yet researched" ledger.
        try:
            ws = self._whitespace_scores(session_id)
        except Exception:
            ws = {}
        run_notes = self.notes.list(session_id, limit=10_000_000)
        try:
            model = build_report_model(
                session_id,
                sessions=self.sessions,
                candidates=self.candidates,
                opportunities=self.opportunities,
                verifications=VerificationStore(self.db),
                claims=self.claims,
                browser_evidence=self.browser_evidence,
                observations=self.observations,
                assessments=self.assessments,
                phase_outputs=phase_outputs,
                focus_pivots=self._focus_pivot_history(session_id),
                whitespace_by_candidate={
                    k: v.to_dict() for k, v in ws.items()
                },
                backlog=self._backlog_items(session_id),
                adjacency=self._adjacency_rows(session_id),
                evidence=self.evidence,
                finalist_cap=int(getattr(self.config, "dive_max_candidates", 12)),
                finalist_keyword_target=int(
                    getattr(self.config, "dive_max_keywords", 20)
                ),
                finalist_category_target=int(
                    getattr(self.config, "dive_max_categories", 10)
                ),
                # Everything the model noted during research, for the report
                # and the writing stages that follow.
                notes=run_notes,
            )
        except Exception as exc:
            # The dossier comes from durable records. If THAT fails there is
            # nothing to write from, and inventing a report to cover for it
            # would be worse than saying so.
            self.errors.record(
                session_id, scope="report_model", severity="error",
                message=f"{type(exc).__name__}: {exc}"[:300], recoverable=True,
            )
            self.events.append(
                session_id, level="error", actor="agent",
                action="report_model_failed",
                detail={"error": f"{type(exc).__name__}: {exc}"[:300]},
            )
            raise ReportWriteError(
                "the report dossier could not be assembled from the research "
                f"record ({type(exc).__name__}: {exc}); no report was written"
            ) from exc
        # THE MODEL WRITES THE REPORT. There is no template, no generated
        # layout and no fallback: a report the backend wrote is not the
        # analyst's account the owner was promised.
        ai_report = await self._write_ai_report(session_id, model, phase_outputs)
        if not ai_report:
            raise ReportWriteError(
                "the model did not produce a usable report after repeated "
                "attempts; nothing was generated by the backend to stand in "
                "for it. All research data is saved, so the report can be "
                "written once the model is available again."
            )
        model.ai_report = ai_report
        body = str(ai_report.get("markdown") or "").strip()

        # Adversarial validation of the deliverable: gates + per-opportunity
        # chain-of-custody checks. A failing report is delivered as
        # 'provisional' with the failures IN the report — never silent.
        gate_runner = QualityGateRunner(
            self.thresholds,
            self.claims,
            self.candidates,
            VerificationStore(self.db),
            self.opportunities,
            self.assessments,
            browser_evidence_count=self.browser_evidence.count(session_id),
            observation_count=self.observations.count(session_id),
            evidence_stores=(self.browser_evidence, self.evidence),
        )
        validation = ReportValidator(
            self.claims, self.opportunities, VerificationStore(self.db),
            gate_runner, self.assessments,
            candidates=self.candidates,
            browser_evidence=self.browser_evidence,
            evidence=self.evidence,
        ).validate(session_id, report_body=body)

        # The validation verdict travels with the report as METADATA (status,
        # failing gates) — the UI reads it. It is never written INTO the body:
        # the model's document is the deliverable, whole.
        model.validation = validation.to_dict()
        store = ReportStore(self.db, self.config)
        rep = store.save(
            session_id,
            kind="final",
            title=str(ai_report.get("title") or "Resurrección Market Intelligence Report")[:160],
            body_markdown=body,
            meta={
                "generated_by": "research_runner",
                "generator": "report_writer.v2",
                "authored_by": "model",
                "prior_runs": int(ai_report.get("prior_runs") or 0),
                "validation": validation.to_dict(),
                "mode": validation.mode,
                "figures": list(ai_report.get("figures") or []),
                "evidence_ids": list(ai_report.get("evidence_ids") or []),
                "words": int(ai_report.get("words") or 0),
                "dropped_unknown_figures": list(
                    ai_report.get("removed_numbers") or []
                ),
            },
        )
        # Persist the structured model: PDF export and re-rendering both read
        # it, so a failure here must be visible even though the markdown body
        # is already durable.
        try:
            store.save_model_json(session_id, report=rep, model_json=model.to_json())
        except Exception as exc:
            self.errors.record(
                session_id, scope="report_model_json", severity="warning",
                message=f"{type(exc).__name__}: {exc}"[:300], recoverable=True,
            )
            self.events.append(
                session_id, level="warn", actor="agent",
                action="report_model_json_failed",
                detail={"error": f"{type(exc).__name__}: {exc}"[:300],
                        "note": "markdown is saved; PDF export and re-render "
                                "need this structured model"},
            )
        self.events.append(
            session_id, level="info", actor="agent", action="final_report_written",
            detail={"mode": validation.mode, "failures": len(validation.failures)},
        )


class _Cancelled(Exception):
    pass


class ReportWriteError(Exception):
    """The model did not deliver a report, and the backend does not invent one."""


class _NicheProbe:
    """Minimal candidate-shaped object for scoring a measured neighbour
    before (or without) it becoming a real candidate row."""

    def __init__(self, niche: str, marketplace: str = "") -> None:
        self.id = ""
        self.niche = niche
        self.marketplace = marketplace
        self.status = "discovered"
        self.meta = {}
        self.rationale = ""
        self.score = 0.0


class _RunnerAuth:
    """AmazonAuthManager handle bound to this runner's stores (lazy-wired)."""

    def __init__(
        self,
        config: Config,
        browser: BrowserManager,
        auth_store: BrowserAuthStore,
        windows: LoginWindowStore,
    ) -> None:
        from app.amazon_auth import AmazonAuthManager

        self._mgr = AmazonAuthManager(config, browser, auth_store, windows)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._mgr, name)
