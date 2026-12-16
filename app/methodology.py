"""The Resurrección KDP research methodology — deterministic, explicit, enforced.

This module is the LAW of the research process. The AI model provides
intelligence *inside* each phase; it never invents its own methodology. The
orchestrator (`app.research_runner`) executes the phases defined here in
order, enforces exit gates before advancing, tracks timing, and rejects
model output that violates phase contracts.

The 9 phases (per the owner's specification):

1.  opportunity_discovery   — broad pool of market signals, no premature filtering
2.  aggressive_niching      — narrow every promising market until further
                              narrowing would destroy demand
3.  competitive_landscape   — many competitors per candidate, not one
4.  consumer_intelligence   — reviews as primary evidence → design opportunities
5.  demand_validation       — distinguish real demand from curiosity/noise
6.  opportunity_gap         — concrete reason for the book to exist
7.  cross_market_validation — spot-check signal across marketplaces (where useful)
8.  adversarial_verification— deliberately try to KILL the strongest candidates
9.  opportunity_synthesis   — only now produce final opportunities (5–10 target,
                              never manufactured)

Depth priority (enforced in prompts and budget policy):
    research integrity > evidence quality > depth > opportunity quality >
    breadth > efficiency > speed
"""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any

from app.record_edits import RECORD_ACTIONS
from app.research_memory import MEMORY_ACTIONS
from app.research_skills import SKILL_ACTIONS

# --------------------------------------------------------------------------- #
# Phases
# --------------------------------------------------------------------------- #

P1_DISCOVERY = "opportunity_discovery"
P2_NICHING = "aggressive_niching"
P3_COMPETITION = "competitive_landscape"
P4_CONSUMER = "consumer_intelligence"
P5_DEMAND = "demand_validation"
P6_GAP = "opportunity_gap"
P7_CROSS_MARKET = "cross_market_validation"
P8_ADVERSARIAL = "adversarial_verification"
P9_SYNTHESIS = "opportunity_synthesis"

PHASE_ORDER: tuple[str, ...] = (
    P1_DISCOVERY,
    P2_NICHING,
    P3_COMPETITION,
    P4_CONSUMER,
    P5_DEMAND,
    P6_GAP,
    P7_CROSS_MARKET,
    P8_ADVERSARIAL,
    P9_SYNTHESIS,
)

PHASE_TITLES: dict[str, str] = {
    P1_DISCOVERY: "Phase 1 — Opportunity Discovery",
    P2_NICHING: "Phase 2 — Aggressive Niching",
    P3_COMPETITION: "Phase 3 — Competitive Landscape",
    P4_CONSUMER: "Phase 4 — Consumer Intelligence",
    P5_DEMAND: "Phase 5 — Demand Validation",
    P6_GAP: "Phase 6 — Opportunity-Gap Analysis",
    P7_CROSS_MARKET: "Phase 7 — Cross-Market Validation",
    P8_ADVERSARIAL: "Phase 8 — Adversarial Verification",
    P9_SYNTHESIS: "Phase 9 — Opportunity Synthesis",
}

# Map methodology phases onto the session-level PHASES for the dashboard.
SESSION_PHASE_BY_METHOD_PHASE: dict[str, str] = {
    P1_DISCOVERY: "discovery",
    P2_NICHING: "exploration",
    P3_COMPETITION: "exploration",
    P4_CONSUMER: "exploration",
    P5_DEMAND: "verification",
    P6_GAP: "verification",
    P7_CROSS_MARKET: "verification",
    P8_ADVERSARIAL: "verification",
    P9_SYNTHESIS: "synthesis",
}


# --------------------------------------------------------------------------- #
# Iteration policy (deterministic budgets per phase)
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class PhaseSpec:
    """Deterministic contract for one methodology phase."""

    key: str
    # Session agent-states this phase may legitimately use.
    agent_states: tuple[str, ...]
    # The phase's intended depth in model iterations. NOT a cap: a phase runs
    # until its output contract is met (0 in MODE_ITERATIONS_<mode> means no
    # cap either). Shown by /api/methodology and used as the mode profile's
    # shape, never enforced against a live phase.
    max_iterations: int
    # Minimum evidence pieces the phase should have gathered before exit
    # (0 = no minimum; quality gates still apply).
    min_evidence: int
    # Which candidate statuses this phase reads/writes.
    consumes: tuple[str, ...]
    produces: tuple[str, ...]
    # The actions the model may request during this phase (whitelist).
    allowed_actions: tuple[str, ...]
    # What the phase's final answer must contain (JSON contract).
    output_contract: tuple[str, ...]
    guidance: str
    # Minimum items the phase's PRIMARY output contract field (the first
    # entry of output_contract) must hold before the phase may COMMIT.
    # 0 = the phase may legitimately conclude with an empty list (the
    # deterministic pipeline downstream decides instead of the model).
    # The runner additionally gates the floor on the phase's upstream input
    # (see ResearchRunner._output_floor): an analysis phase with no
    # candidates yet is not forced to invent any.
    min_output_items: int = 0


@dataclass(frozen=True)
class ModeBudgetProfile:
    """Deterministic, env-tunable budget profile for one research mode.

    The three starting modes do not need the same shape of research:
    - 'prompt'   (detailed brief): scope is already known, so discovery can be
                 short and the budget moves into competition, consumer
                 intelligence and adversarial verification.
    - 'keywords' (rough concepts): balanced.
    - 'auto'     (NO topic given — the owner pressed Start Research): the run
                 must find markets the owner did not know existed, so Phase 1
                 and Phase 2 get the largest share and early competitive work
                 is lighter.

    DESCRIPTIVE ONLY since the owner removed every repetition limit: these
    profiles describe how each mode's depth is distributed across the
    phases, and they are what `MODE_ITERATIONS_<mode>` overrides when the
    owner explicitly asks for a per-phase cap. By default no phase is capped
    and there is no model-call ceiling at all (see
    ResearchRunner._phase_iterations / _model_call_ceiling).
    """

    mode: str
    extra_calls: int
    iterations: dict[str, int]

    def iterations_for(self, phase: str, default: int) -> int:
        return max(1, int(self.iterations.get(phase, default)))


# Intended depth per mode, keyed by phase (PHASE_ORDER order). Values are a
# deliberate rebalancing of the SAME total budget — no phase gets starved,
# the shape of the research changes with what the owner actually supplied.
#
# Nothing here caps a live phase: a phase closes when its deterministic exit
# gate is satisfied, and otherwise keeps researching until the session's
# wall-clock budget, an owner pause/cancel, or the anti-stall pivot. The
# numbers describe the shape and back the optional MODE_ITERATIONS_<mode>
# override.
MODE_PROFILES: dict[str, ModeBudgetProfile] = {
    "prompt": ModeBudgetProfile(
        mode="prompt",
        extra_calls=0,
        iterations={
            P1_DISCOVERY: 12,         # the brief already scopes discovery
            P2_NICHING: 16,
            P3_COMPETITION: 28,       # …so depth moves downstream
            P4_CONSUMER: 30,          # reviews cost page loads; they carry the
                                      # most decisive signal in the report
            P5_DEMAND: 16,
            P6_GAP: 14,
            P7_CROSS_MARKET: 14,
            P8_ADVERSARIAL: 24,
            P9_SYNTHESIS: 12,
        },
    ),
    "keywords": ModeBudgetProfile(
        mode="keywords",
        extra_calls=20,
        iterations={
            P1_DISCOVERY: 18,
            P2_NICHING: 16,
            P3_COMPETITION: 26,
            P4_CONSUMER: 28,
            P5_DEMAND: 16,
            P6_GAP: 14,
            P7_CROSS_MARKET: 14,
            P8_ADVERSARIAL: 22,
            P9_SYNTHESIS: 12,
        },
    ),
    "ads": ModeBudgetProfile(
        mode="ads",
        extra_calls=40,
        # Keyword-led: discovery/competition/demand carry the depth, because
        # every keyword must be measured and judged on its own page.
        iterations={
            P1_DISCOVERY: 22,
            P2_NICHING: 16,
            P3_COMPETITION: 30,
            P4_CONSUMER: 24,
            P5_DEMAND: 26,
            P6_GAP: 16,
            P7_CROSS_MARKET: 16,
            P8_ADVERSARIAL: 24,
            P9_SYNTHESIS: 12,
        },
    ),
    "auto": ModeBudgetProfile(
        mode="auto",
        extra_calls=40,
        iterations={
            P1_DISCOVERY: 22,         # no topic: discovery must search wider
            P2_NICHING: 20,           # …and niching is where candidates born
            P3_COMPETITION: 24,       # lighter early competitive work
            P4_CONSUMER: 26,
            P5_DEMAND: 16,
            P6_GAP: 14,
            P7_CROSS_MARKET: 14,
            P8_ADVERSARIAL: 22,
            P9_SYNTHESIS: 12,
        },
    ),
}


def mode_profile(mode: str) -> ModeBudgetProfile:
    """Budget profile for a session mode (unknown mode → the balanced one).

    Env overrides (read per call, deterministic):
    - MODE_ITERATIONS_<mode>=16:14:12:12:10:8:8:12:8 — nine integers in
      PHASE_ORDER order.
    An unparsable value is ignored (the profile default stands): a typo must
    never stop research.
    """
    import os

    profile = MODE_PROFILES.get(mode) or MODE_PROFILES["keywords"]
    raw = (os.environ.get(f"MODE_ITERATIONS_{profile.mode}") or "").strip()
    if not raw:
        return profile
    try:
        values = [int(v) for v in raw.replace(",", ":").split(":")]
    except ValueError:
        return profile
    if len(values) != len(PHASE_ORDER) or any(v <= 0 for v in values):
        return profile
    return ModeBudgetProfile(
        mode=profile.mode,
        extra_calls=profile.extra_calls,
        iterations=dict(zip(PHASE_ORDER, values)),
    )


# External (non-Amazon) research actions. Deliberately NOT a new phase: they
# land in the existing evidence table with stable ids and flow through the
# normal evidence -> claims -> filters -> gates pipeline untouched. The
# runner gates WHERE they may fire (see ResearchRunner._external_action_ok).
EXTERNAL_ACTIONS: tuple[str, ...] = (
    "forum_search",      # community complaint / unmet-need language
    "google_suggest",    # un-Amazon-anchored demand phrasing
    "goodreads_check",   # independent want-to-read / rating evidence
)

# On-demand retrieval for the complete stored data of one evidence record
# whose repeated prompt view was compacted to keep token spend bounded.
EVIDENCE_ACTIONS: tuple[str, ...] = ("read_evidence",)

# The model's own browser surface — available in EVERY phase (a researcher
# that can only look where the orchestrator predicted cannot chase what it
# finds). These are real Playwright operations on a real page. Inside an
# Amazon marketplace the model moves only by clicking, typing and scrolling:
# 'navigate' is limited to entering a market home once, switching to a
# different marketplace domain, or opening a non-Amazon external page.
# 'browser' is the generic escape hatch for the same operations by name.
BROWSER_ACTIONS: tuple[str, ...] = (
    "navigate", "click", "type", "press", "scroll", "hover",
    "select_option", "evaluate", "wait_for", "go_back", "go_forward",
    "reload", "screenshot", "browser",
)

# The model's write access to its own records (see app.record_edits):
# correct/remove a candidate, an opportunity, a capture or a claim. Also
# available in every phase — the evidence that contradicts a row can surface
# at any point in the methodology.
# One home for "what a record edit is" (app.record_edits), so the runner's
# dispatch and the phase whitelists can never drift apart.
RECORD_EDIT_ACTIONS: tuple[str, ...] = RECORD_ACTIONS

# Which phases may request them (the model-facing whitelist). P1's use is
# additionally gated at runtime to autonomous (auto) runs AFTER Amazon-side
# anchors exist — unanchored forum noise may never set a run's direction.
PHASES_ALLOWING_EXTERNAL: tuple[str, ...] = (
    P1_DISCOVERY, P4_CONSUMER, P5_DEMAND, P6_GAP,
)


SPECS: dict[str, PhaseSpec] = {
    P1_DISCOVERY: PhaseSpec(
        key=P1_DISCOVERY,
        agent_states=("planning", "exploring", "observing"),
        max_iterations=12,
        min_evidence=8,
        consumes=(),
        produces=("signal",),
        allowed_actions=(
            "search_marketplace", "book_scout_scan", "open_category", "autocomplete",
            "bestsellers", "new_releases", "related_products",
            "kdspy_data", "capture_evidence", "record_observation", "wait",
            *BROWSER_ACTIONS,
            *RECORD_EDIT_ACTIONS,
            *MEMORY_ACTIONS,
            *EXTERNAL_ACTIONS,
        ),
        output_contract=(
            "signals",       # list of {topic, audience, hint, marketplace, source}
            "observations",  # what was actually seen on pages
        ),
        min_output_items=1,  # discovery with no signal is not discovery
        guidance=(
            "Generate a BROAD pool of market signals. The keywords and "
            "phrases are YOURS to find — mine Amazon's own search box (type a "
            "partial phrase, read the suggestions, then extend the ones that "
            "complete to something real; the `autocomplete` action types the "
            "phrase into the real search box and can queue several phrases "
            "with `queries`), read KDSpy's keyword panel on "
            "a search page, and search each promising phrase to read Amazon's "
            "printed total. Seed autocomplete with TARGETED phrases only — a "
            "reader plus a situation — never a broad topic or a format word; "
            "generic seeds return store roots and are refused. Draw on: search results, categories, "
            "subcategories, bestseller and new-release pages, the measured "
            "category CENSUS already gathered for this run, competitor books, "
            "related products, review patterns, marketplace differences, "
            "observed consumer language, recurring reader problems, "
            "underserved audiences, and emerging topics. Prefer regions with "
            "strong demand signals and light competition — the whole point is "
            "finding markets nobody is serving. Be creative. Do NOT "
            "prematurely filter — weak-looking signals may hide gems — but "
            "the HARD RULES are absolute: no generic markets (\"self help\", "
            "\"books for women\", \"grief\") and no journal/logbook products "
            "of any kind. Every signal must name a concrete topic and "
            "audience. When no topic was given, let the measured census (not "
            "familiarity) decide where to look, and expand outward from "
            "surprising high-headroom regions. NEW RELEASES IS YOUR OWN "
            "INVESTIGATION: the backend does not walk the New Releases chart "
            "for you. Open it yourself with the `new_releases` action (optionally "
            "a `path`), read the page, and follow where it leads — into "
            "subcategories, promising books, their reviews, searches and "
            "adjacent categories. Go as deep as the leads pay and stop when "
            "they stop: no fixed order, depth or count. Use browser actions "
            "(click, type, scroll, evaluate — never direct Amazon URLs) and open_category, open_product, "
            "read_reviews and search_marketplace whenever the evidence points "
            "somewhere. External sources (forums, "
            "Google suggestions, Goodreads) are a SECOND wave only: use them "
            "once Amazon-side anchors exist, never as the opening move."
        ),
    ),
    P2_NICHING: PhaseSpec(
        key=P2_NICHING,
        agent_states=("analyzing", "exploring"),
        max_iterations=10,
        min_evidence=6,
        consumes=("signal", "discovered"),
        produces=("discovered",),
        allowed_actions=(
            "search_marketplace", "book_scout_scan", "autocomplete", "open_category",
            "related_products", "capture_evidence", "record_observation", "wait",
            *BROWSER_ACTIONS,
            *RECORD_EDIT_ACTIONS,
            *MEMORY_ACTIONS,
        ),
        output_contract=(
            "niches",  # list of {niche, parent_market, chain, evidence_ids, demand_hints}
        ),
        # THE candidate-starvation guard: niching is the ONE place candidates
        # are born, so it may never commit an empty list while Phase 1 handed
        # it signals. An empty commit here means the whole pass ends with
        # zero candidates no matter how much evidence was gathered.
        min_output_items=1,
        guidance=(
            "Narrow EVERY promising broad market aggressively along the chain: "
            "broad market → category → subcategory → audience → specific "
            "problem/desire → specific use case → specific reader segment → "
            "book opportunity. Keep niching while demand evidence persists; "
            "stop narrowing when further narrowing would materially reduce "
            "commercial viability. BAN generic markets like 'productivity' — "
            "a niche must name WHO has WHAT problem in WHICH context. Verify "
            "search demand exists for the narrow form before keeping it."
        ),
    ),
    P3_COMPETITION: PhaseSpec(
        key=P3_COMPETITION,
        agent_states=("observing", "analyzing"),
        max_iterations=14,
        min_evidence=10,
        consumes=("discovered",),
        produces=("discovered", "rejected"),
        allowed_actions=(
            "search_marketplace", "book_scout_scan", "open_product", "related_products",
            "capture_evidence", "record_observation", "wait",
            *BROWSER_ACTIONS,
            *RECORD_EDIT_ACTIONS,
            *MEMORY_ACTIONS,
        ),
        output_contract=(
            "competitive_maps",  # list of {niche, competitors[], saturation, pricing, patterns}
        ),
        min_output_items=1,
        guidance=(
            "For every serious candidate, identify the relevant competitors "
            "and inspect MULTIPLE competing books (never judge from one). "
            "Record: titles, subtitles, covers, descriptions, positioning, "
            "pricing, rankings where observable, publication dates, review "
            "counts, review patterns, recurring complaints, recurring praise, "
            "apparent weaknesses, and saturation signals. Note whether the "
            "top sellers are saturated rehashes or strong incumbents. Open "
            "each incumbent's product page (open_product) so its category "
            "path and best-seller rank are captured — the report derives "
            "recommended KDP categories and entry barriers from exactly "
            "these pages."
        ),
    ),
    P4_CONSUMER: PhaseSpec(
        key=P4_CONSUMER,
        agent_states=("observing", "analyzing"),
        # Reviews are the deepest consumer signal there is and reading them
        # costs page loads (scroll to the section, expand, screenshot), so
        # this phase gets the most room of any phase.
        max_iterations=24,
        min_evidence=14,
        consumes=("discovered",),
        produces=("discovered", "rejected"),
        allowed_actions=(
            "open_product", "read_reviews", "capture_evidence",
            "record_observation", "wait", "forum_search", "goodreads_check",
            *BROWSER_ACTIONS,
            *RECORD_EDIT_ACTIONS,
            *MEMORY_ACTIONS,
        ),
        output_contract=(
            "consumer_maps",  # list of {niche, praises[], complaints[], unmet[], design_opportunities[]}
        ),
        min_output_items=1,
        guidance=(
            "Treat reviews as PRIMARY consumer evidence. `read_reviews` scrolls "
            "to the review section itself, expands the truncated bodies, "
            "reads the rating distribution and screenshots what it read, so "
            "it returns actual review text — use it on every serious "
            "candidate and on the leading competitor in each variant of the "
            "niche, not just one. Read at least two books per serious "
            "candidate: the market leader and the best-rated small one, "
            "because their complaints differ and the gap usually sits between "
            "them. Collect representative positive AND negative patterns. "
            "Identify what readers actually wanted, what disappointed them, "
            "what they praised, missing content, confusing explanations, poor "
            "organization, insufficient depth, outdated information, audience "
            "mismatch, and unfulfilled promises. Where Amazon reviews are "
            "thin or absent (often true in the hidden niches), community "
            "threads and Goodreads carry the same signal — request "
            "forum_search / goodreads_check for the candidate's audience and "
            "language; whether a source is worth mining is YOUR judgment, not "
            "the backend's. Do NOT merely summarize: convert each recurring "
            "complaint into a concrete book-design opportunity, and note in "
            "your memory which complaints recur across books, since those are "
            "the ones a new book can own."
        ),
    ),
    P5_DEMAND: PhaseSpec(
        key=P5_DEMAND,
        agent_states=("analyzing",),
        max_iterations=8,
        min_evidence=6,
        consumes=("discovered",),
        produces=("discovered", "rejected"),
        allowed_actions=(
            "search_marketplace", "book_scout_scan", "autocomplete", "kdspy_data",
            "open_product", "capture_evidence", "record_observation", "wait",
            *BROWSER_ACTIONS,
            *RECORD_EDIT_ACTIONS,
            *MEMORY_ACTIONS,
            *EXTERNAL_ACTIONS,
        ),
        output_contract=(
            "demand_assessments",  # list of {niche, verdict, signals[], risks[]}
        ),
        min_output_items=1,
        guidance=(
            "Determine whether evidence suggests GENUINE buyer demand. "
            "Distinguish actual demand from curiosity, casual browsing, "
            "temporary trends, one-book anomalies, and raw search activity. "
            "Use ranking stability, review velocity, breadth of competing "
            "titles, and KDSpy data where available — KDSpy numbers are "
            "third-party ESTIMATES: they may support a judgment you reached "
            "from page evidence, never create one. NEVER declare demand "
            "merely because a keyword exists. Downgrade or reject candidates "
            "whose demand rests on a single anomaly. Validate KEYWORDS "
            "concretely: for every serious candidate run search_marketplace "
            "with the EXACT keyword phrases you intend to recommend "
            "(prioritize the strongest candidates; one action per phrase; "
            "pass department='books' or department='kindle' to measure the "
            "store the reader actually buys in) — the report ranks keywords "
            "by Amazon's own printed result total (the competition figure) "
            "and the top-10 review barriers captured from these searches, "
            "and marks unsearched keywords as unmeasured."
        ),
    ),
    P6_GAP: PhaseSpec(
        key=P6_GAP,
        agent_states=("analyzing",),
        max_iterations=8,
        min_evidence=4,
        consumes=("discovered",),
        produces=("discovered", "rejected"),
        allowed_actions=(
            "search_marketplace", "book_scout_scan", "open_product", "read_reviews",
            "capture_evidence", "record_observation", "wait", "forum_search",
            *BROWSER_ACTIONS,
            *RECORD_EDIT_ACTIONS,
            *MEMORY_ACTIONS,
        ),
        output_contract=(
            "gap_analyses",  # list of {niche, exists, sells, readers_want, competitors_fail, better, why_choose}
        ),
        min_output_items=1,
        guidance=(
            "For every serious candidate answer precisely: What exists? What "
            "sells? What do readers want? What do competitors fail to "
            "provide? What could be materially better? Why would a reader "
            "choose the NEW book over every incumbent? A candidate without a "
            "concrete, evidence-backed reason to exist must be rejected."
        ),
    ),
    P7_CROSS_MARKET: PhaseSpec(
        key=P7_CROSS_MARKET,
        agent_states=("exploring", "observing"),
        max_iterations=10,
        min_evidence=4,
        consumes=("discovered",),
        produces=("discovered",),
        allowed_actions=(
            "search_marketplace", "book_scout_scan", "open_product", "autocomplete",
            "capture_evidence", "record_observation", "wait",
            *BROWSER_ACTIONS,
            *RECORD_EDIT_ACTIONS,
            *MEMORY_ACTIONS,
        ),
        output_contract=(
            "cross_market_checks",  # list of {niche, marketplace, verdict, notes}
        ),
        min_output_items=1,
        guidance=(
            "Where useful, spot-check the strongest candidates on additional "
            "marketplaces to determine whether the signal is local, "
            "language-specific, marketplace-specific, broadly recurring, or "
            "emerging elsewhere. Do NOT mechanically visit every marketplace "
            "and do NOT require identical performance across markets — "
            "absence in one market is data, not disqualification. While "
            "there, spot-check the strongest keywords of leading candidates "
            "on the additional marketplaces so cross-market keyword demand "
            "is measured, not assumed."
        ),
    ),
    P8_ADVERSARIAL: PhaseSpec(
        key=P8_ADVERSARIAL,
        agent_states=("analyzing", "verifying"),
        max_iterations=12,
        min_evidence=8,
        consumes=("discovered",),
        produces=("verified", "rejected"),
        allowed_actions=(
            "search_marketplace", "book_scout_scan", "open_product", "read_reviews",
            "kdspy_data", "capture_evidence", "record_observation", "wait",
            *BROWSER_ACTIONS,
            *RECORD_EDIT_ACTIONS,
            *MEMORY_ACTIONS,
        ),
        output_contract=(
            "verdicts",  # list of {niche, verdict: pass|downgrade|reject, contradictions[], reasons}
        ),
        # 0 on purpose: the deterministic integrity pipeline that runs right
        # after this phase is the authoritative verdict, whatever the model
        # asserts (or omits) here.
        min_output_items=0,
        guidance=(
            "Deliberately try to KILL your own strongest candidates. For each: "
            "What evidence contradicts it? Is demand actually weak? Is "
            "competition stronger than believed? Are rankings misleading? "
            "Are the top competitors unusual outliers? Is the niche too "
            "narrow or already saturated? Is the apparent gap commercially "
            "irrelevant? Could demand vanish quickly? Is this a risky KDP "
            "category (content-policy, quality-claim, or account-health "
            "risks)? A candidate that fails must be REJECTED or DOWNGRADED — "
            "never protected."
        ),
    ),
    P9_SYNTHESIS: PhaseSpec(
        key=P9_SYNTHESIS,
        agent_states=("synthesizing", "reporting"),
        max_iterations=8,
        min_evidence=0,
        consumes=("verified",),
        produces=("verified",),
        allowed_actions=(
            "record_observation", "wait",
            *BROWSER_ACTIONS,
            *RECORD_EDIT_ACTIONS,
            *MEMORY_ACTIONS,
        ),
        output_contract=(
            "opportunities",  # full opportunity objects (see OPPORTUNITY_FIELDS)
        ),
        # 0 on purpose: a session whose candidates all died must be able to
        # conclude honestly with no opportunity rather than manufacture one.
        min_output_items=0,
        guidance=(
            "ONLY now synthesize final opportunities from verified candidates. "
            "Target 5-10 opportunities for an autonomous session — but NEVER "
            "manufacture opportunities to hit a quota; quality precedes "
            "quantity. Each opportunity must already have survived "
            "adversarial verification: the owner must not need to redo basic "
            "validation. Order recommended keywords by the measured search "
            "evidence already captured (fewer results and lighter top-10 "
            "review barriers first); never present an unmeasured keyword as "
            "validated."
        ),
    ),
}


# Amazon Ads Manager verbs (the fourth mode). They are part of every phase's
# baseline: a book profile or a verified keyword is useful wherever it is
# found, and the nine-stage pipeline is shared by all four modes. The lists
# stay a baseline — the model may still invent an action with a `purpose`.
ADS_ACTIONS: tuple[str, ...] = (
    "ads_profile_book",   # open the submitted ASIN and record its profile
    "ads_verify_keyword", # search ONE keyword and measure it on its own
    "ads_keywords",       # record keyword verifications made from captures
    "ads_target",         # competitor ASIN / category / negative keyword
    "ads_exhausted",      # honestly report that the sources are exhausted
)

# Widen every phase's baseline with the ads verbs and the skill verb (no
# phase loses an action). `save_skill` is available everywhere: the proof that
# a method is better can appear in any phase.
for _ads_phase, _ads_spec in list(SPECS.items()):
    SPECS[_ads_phase] = replace(
        _ads_spec,
        allowed_actions=(
            tuple(_ads_spec.allowed_actions)
            + ADS_ACTIONS + SKILL_ACTIONS + EVIDENCE_ACTIONS
        ),
    )


# --------------------------------------------------------------------------- #
# Model-invented phases
# ---------------------------------------------------------------------------

# Prefix of a phase key the model invents at runtime. Invented phases run ON
# TOP of the nine prescribed phases and never replace one: the methodology
# still completes P1..P9, all output contracts and gates still apply, and the
# invented phase's output travels with the record into later phases and the
# report.
INVENTED_PHASE_PREFIX = "invented:"

# Every action any prescribed phase allows — an invented phase is not
# restricted to one phase's baseline, because the model invented it precisely
# because the work did not fit one.
ALL_BASELINE_ACTIONS: tuple[str, ...] = tuple(
    dict.fromkeys(
        action
        for key in PHASE_ORDER
        for action in SPECS[key].allowed_actions
    )
)

# The maximum nesting of invented phases (an invented phase may itself
# invent one, within reason) — protects against an unbounded spiral.
MAX_INVENTED_PHASE_DEPTH = 3


def invented_phase_key(name: str) -> str:
    """Stable, readable key for a model-invented phase name."""
    slug = re.sub(r"[^a-z0-9]+", "_", str(name or "").lower()).strip("_")
    slug = slug[:48] or "custom"
    return f"{INVENTED_PHASE_PREFIX}{slug}"


def invented_phase_spec(
    *,
    name: str,
    purpose: str = "",
    guidance: str = "",
    output_fields: list[str] | None = None,
    parent_phase: str = "",
) -> PhaseSpec:
    """A PhaseSpec for a phase the model invented for this run.

    It carries the same audit rails as every prescribed phase (an output
    contract, a commit step, evidence-linked findings) but no fixed iteration
    cap and no minimum output floor: the model may legitimately conclude the
    invented phase found nothing.
    """
    fields = [
        str(f).strip() for f in (output_fields or [])
        if str(f).strip()
    ][:12]
    if not fields:
        fields = ["findings"]
    primary = fields[0]
    if primary in {"actions", "activity_note", "goto_phase", "notes", "memory"}:
        primary = "findings"
        if primary not in fields:
            fields = [primary] + fields
    body = str(purpose or "").strip()
    tail = str(guidance or "").strip()
    text = (
        f"This is a phase YOU invented at runtime: '{name}'. "
        f"It exists because your own reasoning judged that this research "
        f"needed a step the prescribed phases do not cover. "
        f"Purpose: {body or '(not stated)'}. "
        "It must add evidence-backed value; it never replaces or shortens any "
        "of the nine prescribed phases, which still run in full. "
        + (f"Your instructions for this phase: {tail}" if tail else "")
    ).strip()
    return PhaseSpec(
        key=invented_phase_key(name),
        agent_states=("exploring", "analyzing", "observing"),
        max_iterations=0,
        min_evidence=0,
        consumes=(),
        produces=(),
        allowed_actions=ALL_BASELINE_ACTIONS,
        output_contract=tuple(fields),
        min_output_items=0,
        guidance=text,
    )


def normalize_invented_phase(raw: Any) -> dict[str, Any]:
    """Validate the model's `invent_phase` request; raise ValueError if unusable."""
    if isinstance(raw, str):
        raw = {"name": raw}
    if not isinstance(raw, dict):
        raise ValueError(
            "invent_phase must be an object with 'name' and optional "
            "'purpose', 'guidance', 'output_fields'"
        )
    name = " ".join(str(raw.get("name") or raw.get("phase") or "").split())
    if not name:
        raise ValueError("invent_phase needs a non-empty 'name'")
    if len(name) > 120:
        raise ValueError("invent_phase name must be 120 characters or fewer")
    purpose = str(
        raw.get("purpose") or raw.get("why") or raw.get("contributes") or ""
    ).strip()
    guidance = str(
        raw.get("guidance") or raw.get("instructions") or raw.get("task") or ""
    ).strip()
    fields_raw = raw.get("output_fields") or raw.get("fields") or []
    if isinstance(fields_raw, str):
        fields_raw = [p.strip() for p in re.split(r"[,\n]", fields_raw)]
    if not isinstance(fields_raw, list):
        fields_raw = []
    fields: list[str] = []
    for f in fields_raw:
        clean = re.sub(r"[^a-zA-Z0-9_]+", "_", str(f).strip()).strip("_")[:40]
        if clean and clean not in fields:
            fields.append(clean)
    if not fields:
        fields = ["findings"]
    return {
        "name": name,
        "purpose": purpose,
        "guidance": guidance,
        "output_fields": fields[:12],
        "key": invented_phase_key(name),
        "title": f"Invented phase — {name}",
    }


# --------------------------------------------------------------------------- #
# Better approaches (an executable override for ONE part of the research)
# --------------------------------------------------------------------------- #

# A better approach is not a note: it is an override the runner APPLIES.
# It carries the method (steps) for one named part, optional actions the
# runner executes right away, and optional extra output fields the targeted
# phase must then produce. It never removes a phase, a required field or an
# evidence gate — it only changes HOW that one part is done. To keep it to
# genuinely necessary cases, a run accepts only a few and only one per part.
MAX_BETTER_APPROACHES_PER_RUN = 3

_BETTER_APPROACH_FORBIDDEN_KEYS: tuple[str, ...] = (
    "drop_phases", "skip_phases", "drop_fields", "remove_fields",
    "skip_fields", "ignore_gates", "bypass_gates",
)


def _approach_slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", str(text or "").lower()).strip("_")
    return slug[:48] or "part"


def normalize_better_approach(
    raw: Any, *, current_phase: str = ""
) -> dict[str, Any]:
    """Validate the model's `better_approach` request.

    Required: 'approach' (the better method), 'why' (why it is necessary),
    and a concrete 'steps' list or 'actions' list that carries it out. Optional:
    'part' (which part of the research), 'phase' (which phase it targets;
    defaults to the phase where it is declared), 'output_fields' (extra
    fields the targeted phase must now emit). Raises ValueError when unusable.
    """
    if isinstance(raw, str):
        raw = {"approach": raw}
    if not isinstance(raw, dict):
        raise ValueError(
            "better_approach must be an object with 'part', 'approach', 'why' "
            "and 'steps' or 'actions'"
        )
    forbidden = [
        k for k in _BETTER_APPROACH_FORBIDDEN_KEYS if raw.get(k)
    ]
    if forbidden:
        raise ValueError(
            "a better approach may not drop a phase, a required field or an "
            f"evidence gate ({', '.join(forbidden)}) — it may only improve HOW "
            "a part is done"
        )
    approach = " ".join(
        str(raw.get("approach") or raw.get("method") or raw.get("text") or "").split()
    )
    if not approach:
        raise ValueError("better_approach needs a non-empty 'approach'")
    why = " ".join(
        str(
            raw.get("why") or raw.get("reason") or raw.get("necessary_because")
            or raw.get("necessity") or ""
        ).split()
    )
    if not why:
        raise ValueError(
            "better_approach needs 'why': state why the default method is not "
            "enough for this part and the change is necessary"
        )
    steps_raw = raw.get("steps")
    if steps_raw is None:
        steps_raw = raw.get("procedure") or raw.get("instructions") or []
    if isinstance(steps_raw, str):
        steps_raw = [
            ln.strip(" -*•\t") for ln in steps_raw.splitlines()
            if ln.strip(" -*•\t")
        ]
    if not isinstance(steps_raw, list):
        steps_raw = []
    steps = [
        " ".join(str(s).split()) for s in steps_raw if str(s).strip()
    ][:12]
    actions_raw = raw.get("actions")
    if not isinstance(actions_raw, list):
        actions_raw = []
    actions = [
        dict(a) for a in actions_raw
        if isinstance(a, dict) and str(a.get("action") or "").strip()
    ][:12]
    if not steps and not actions:
        raise ValueError(
            "better_approach needs a concrete way to carry it out: 'steps' "
            "(the procedure for that part) or 'actions' (actions to run now)"
        )
    fields_raw = raw.get("output_fields") or raw.get("fields") or []
    if isinstance(fields_raw, str):
        fields_raw = re.split(r"[,\n]", fields_raw)
    if not isinstance(fields_raw, list):
        fields_raw = []
    output_fields: list[str] = []
    for f in fields_raw:
        clean = re.sub(r"[^a-zA-Z0-9_]+", "_", str(f).strip()).strip("_")[:40]
        if clean and clean not in output_fields:
            output_fields.append(clean)
    target = str(
        raw.get("phase") or raw.get("for_phase") or raw.get("applies_to") or ""
    ).strip()
    if target not in PHASE_ORDER:
        target = current_phase if current_phase else ""
    part = " ".join(
        str(
            raw.get("part") or raw.get("area") or raw.get("part_of_research")
            or PHASE_TITLES.get(target, target or "research")
        ).split()
    )[:160]
    key = f"{target or 'run'}:{_approach_slug(part)}"
    return {
        "key": key,
        "part": part,
        "phase": target,
        "approach": approach[:1200],
        "why": why[:800],
        "steps": steps,
        "actions": actions,
        "output_fields": output_fields[:8],
    }


def apply_better_approach_spec(
    spec: PhaseSpec, overrides: list[dict[str, Any]] | None
) -> PhaseSpec:
    """Apply declared better approaches to a phase's spec (additive only).

    For each override targeting this phase the default guidance is replaced
    by the declared method (its approach and steps), and the override's
    output_fields are ADDED to the phase's required contract so the runner's
    gate enforces that the method was really carried out. Nothing is removed:
    allowed actions, primary floor, min evidence and every original required
    field stay exactly as they were.
    """
    items = [o for o in (overrides or []) if isinstance(o, dict)]
    if not items:
        return spec
    blocks: list[str] = []
    extra: list[str] = []
    for o in items:
        lines = [
            "BETTER APPROACH IN FORCE for this part — you declared this method "
            "necessary here, and the runner is applying it IN PLACE OF the "
            "default method for this part ONLY.",
            f"Part: {o.get('part') or spec.key}",
            f"Method: {o.get('approach')}",
            f"Why it is necessary: {o.get('why')}",
        ]
        steps = [s for s in (o.get("steps") or []) if str(s).strip()]
        if steps:
            lines.append("Carry out these steps:")
            lines.extend(f"  {i}. {s}" for i, s in enumerate(steps, 1))
        for f in o.get("output_fields") or []:
            if f not in spec.output_contract and f not in extra:
                extra.append(f)
        blocks.append("\n".join(lines))
    tail = (
        "This changes HOW this part is done and nothing else: every "
        "prescribed phase still runs, every required output field is still "
        "owed"
        + (f" — including {', '.join(extra)}" if extra else "")
        + ", and every claim still needs captured evidence ids. Never invent "
        "a figure."
    )
    guidance = (
        "\n\n".join(blocks)
        + "\n\n"
        + tail
        + "\n\nDefault guidance for the rest of this phase (the better "
        "approach above replaces it for the part it names): "
        + spec.guidance
    )
    return replace(
        spec,
        guidance=guidance,
        output_contract=tuple(spec.output_contract) + tuple(extra),
    )


# --------------------------------------------------------------------------- #
# Opportunity contract
# --------------------------------------------------------------------------- #

OPPORTUNITY_FIELDS: tuple[str, ...] = (
    "niche",                  # precise niche
    "parent_market",          # parent market
    "target_reader",          # target reader
    "reader_problem",         # reader problem/desire
    "marketplaces",           # marketplaces (codes)
    "evidence_ids",           # supporting evidence
    "competitive_landscape",  # competitor landscape summary
    "consumer_needs",         # consumer needs
    "market_gap",             # market gap
    "differentiation",        # differentiation opportunity
    "risks",                  # risks
    "keywords",               # relevant keywords
    "title_concepts",         # title concepts
    "positioning",            # possible positioning
    "confidence",             # 0.0-1.0
    "verification_status",    # adversarial verdict that produced it
)


def validate_opportunity(obj: dict) -> tuple[bool, list[str]]:
    """Structural validation of a synthesized opportunity. Deterministic."""
    problems: list[str] = []
    for f in OPPORTUNITY_FIELDS:
        if f not in obj:
            problems.append(f"missing field: {f}")
    if problems:
        return False, problems
    if not str(obj.get("niche", "")).strip():
        problems.append("niche must be non-empty")
    if not str(obj.get("target_reader", "")).strip():
        problems.append("target_reader must name a specific reader")
    if not str(obj.get("market_gap", "")).strip():
        problems.append("market_gap must be concrete")
    conf = obj.get("confidence")
    if not isinstance(conf, (int, float)) or not (0.0 <= float(conf) <= 1.0):
        problems.append("confidence must be between 0.0 and 1.0")
    mkt = obj.get("marketplaces")
    if not isinstance(mkt, list) or not mkt:
        problems.append("marketplaces must be a non-empty list")
    return len(problems) == 0, problems


# --------------------------------------------------------------------------- #
# Timing / depth policy
# --------------------------------------------------------------------------- #

def depth_priority_text() -> str:
    return (
        "Priority order (never invert): 1. research integrity, "
        "2. evidence quality, 3. depth, 4. opportunity quality, "
        "5. breadth, 6. efficiency, 7. speed. A six-hour session is "
        "acceptable if the research genuinely requires it. Never stop early "
        "just because some data was collected; stop when the phase's exit "
        "gate is genuinely met."
    )


@dataclass
class PhaseTiming:
    """Deterministic timing exposure for the model."""

    phase: str
    started_at: str
    elapsed_seconds: float = 0.0
    session_elapsed_seconds: float = 0.0
    iterations: int = 0
    attempts_since_progress: int = 0

    def digest(self) -> dict:
        return {
            "phase": self.phase,
            "phase_elapsed_seconds": round(self.elapsed_seconds, 1),
            "session_elapsed_seconds": round(self.session_elapsed_seconds, 1),
            "iterations_this_phase": self.iterations,
            "iterations_without_progress": self.attempts_since_progress,
        }


# Stall policy: after this many model iterations without new evidence,
# candidates, or state change, the runner forces a pivot.
STALL_LIMIT = 3


# --------------------------------------------------------------------------- #
# Strategic focus pivot (autonomous re-discovery)
# --------------------------------------------------------------------------- #

def focus_pivot_directive(
    *,
    round_no: int,
    dead_niches: list[str],
    unresolved_niches: list[str],
    has_brief: bool,
) -> str:
    """Deterministic framing injected into every prompt of the next pass.

    Triggered when a full pass (deep research, aggressive niching,
    adversarial verification, integrity pipeline) leaves ZERO verified
    candidates: even niche-down could not rescue the focus. The directive
    restarts discovery on a new focus while keeping the methodology, the
    owner's brief, and every integrity verdict final. Deterministic text —
    the model reasons INSIDE it, never around it.
    """
    dead = "; ".join(n[:80] for n in dead_niches[:6]) or "the earlier candidates"
    lines = [
        (
            f"Research round {round_no} concluded with ZERO verified "
            "opportunities: deep research, aggressive niching, adversarial "
            "verification and the deterministic integrity pipeline killed "
            f"every candidate from that focus ({dead}). Niche-down was already "
            "attempted and did not rescue it."
        ),
        (
            "The earlier phase decisions of this session belong to the "
            "abandoned focus; their rejections are final. Do NOT re-propose "
            "those niches or their niching chains — this pass starts from a "
            "genuinely different place."
        ),
    ]
    if unresolved_niches:
        lines.append(
            "Still-unresolved candidates from the dead focus (status is in "
            "CANDIDATES) may be re-niched or dropped, but never carry the "
            "pass on their own: " + "; ".join(n[:80] for n in unresolved_niches[:4])
        )
    if has_brief:
        lines.append(
            "SCOPE: the owner's brief remains authoritative — pivot INSIDE "
            "it: explore different parent markets, audiences and needs the "
            "brief permits; never substitute an unrelated market."
        )
    else:
        lines.append(
            "SCOPE: no topic was specified — explore genuinely different "
            "parent markets and audiences than the abandoned focus."
        )
    lines.append(
        "How to pivot: restart from broad market signals with different "
        "parent markets and reader groups, and gather FRESH evidence for "
        "every new claim even where similar evidence exists from the dead "
        "focus. If the new focus also fails adversarial verification, say so "
        "plainly in the report — never manufacture an opportunity."
    )
    return "\n".join(lines)


class Methodology:
    """Runtime facade over the deterministic methodology.

    The runner uses SPECS directly; this class exists so the API and future
    consumers can describe/enforce the methodology without reaching into
    module internals, and so the methodology stays a single source of truth.
    """

    def __init__(self, config: Any = None) -> None:
        self.config = config

    @property
    def phases(self) -> tuple[str, ...]:
        return PHASE_ORDER

    def spec(self, phase: str) -> PhaseSpec:
        try:
            return SPECS[phase]
        except KeyError:
            raise KeyError(f"unknown methodology phase {phase!r}") from None

    def session_phase(self, method_phase: str) -> str:
        """Map a methodology phase onto the session-level PHASES value."""
        return SESSION_PHASE_BY_METHOD_PHASE.get(method_phase, "exploration")

    def describe(self) -> dict[str, Any]:
        """Full owner-facing description (used by /api/methodology)."""
        return {
            "priority_order": [
                "research integrity", "evidence quality", "depth",
                "opportunity quality", "breadth", "efficiency", "speed",
            ],
            "depth_priority_law": depth_priority_text(),
            "stall_limit": STALL_LIMIT,
            "phases": [
                {
                    "key": p.key,
                    "title": PHASE_TITLES.get(p.key, p.key),
                    "order": i + 1,
                    "max_iterations": p.max_iterations,
                    "min_evidence": p.min_evidence,
                    "min_output_items": p.min_output_items,
                    "allowed_actions": list(p.allowed_actions),
                    "output_contract": list(p.output_contract),
                    "consumes": list(p.consumes),
                    "produces": list(p.produces),
                    "agent_states": list(p.agent_states),
                    "guidance": p.guidance,
                }
                for i, p in enumerate(PHASE_ORDER)
                for p in (SPECS[p],)
            ],
            "opportunity_contract": list(OPPORTUNITY_FIELDS),
            "external_actions": list(EXTERNAL_ACTIONS),
            "memory_actions": list(MEMORY_ACTIONS),
            "skill_actions": list(SKILL_ACTIONS),
            "invented_phases": {
                "key_prefix": INVENTED_PHASE_PREFIX,
                "max_depth": MAX_INVENTED_PHASE_DEPTH,
                "note": (
                    "The model may invent extra phases at runtime with "
                    "'invent_phase'. They add work on top of the nine "
                    "prescribed phases and never replace one."
                ),
            },
            "better_approaches": {
                "max_per_run": MAX_BETTER_APPROACHES_PER_RUN,
                "note": (
                    "The model may declare a better method for ONE part with "
                    "'better_approach'. The runner executes its actions at "
                    "once and applies its steps as the method for that part "
                    "(replacing the default guidance there and adding its "
                    "output fields to that phase's contract). No phase, field "
                    "or evidence gate is removed."
                ),
            },
            "phases_allowing_external": list(PHASES_ALLOWING_EXTERNAL),
            "mode_budget_profiles": {
                mode: {
                    "extra_model_calls": p.extra_calls,
                    "phase_iterations": dict(p.iterations),
                }
                for mode, p in MODE_PROFILES.items()
            },
        }
