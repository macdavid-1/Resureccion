"""Env-driven configuration for Resurrección.

All configuration comes from environment variables so the app can be
configured entirely through the Hugging Face Space settings UI. Nothing is
hardcoded and no secrets live in the repo.
"""
from __future__ import annotations

import os
import unicodedata
from functools import lru_cache
from pathlib import Path


def _env_text(name: str, default: str = "") -> str:
    """Env text with invisible format/control marks removed.

    Keys and titles pasted from a phone or web page can carry a left-to-right
    mark (U+200E), a zero-width space or a BOM. Those characters are not part
    of the value, and HTTP headers cannot encode them (they must be ASCII).
    """
    raw = os.environ.get(name, default)
    cleaned = "".join(
        ch for ch in str(raw) if unicodedata.category(ch) not in ("Cf", "Cc")
    )
    return cleaned.strip()


def _flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise RuntimeError(f"Environment variable {name} must be an integer, got {raw!r}") from exc


# Research-model defaults. Defined HERE (not in model_client) so there is one
# source of truth: model_client imports these, and config uses them. Keeping
# them duplicated is how a model switch ends up half-applied.
DEFAULT_BASE_URL = "https://api.deepinfra.com/v1/openai"
# MiMo-V2.6-Flash (Xiaomi): natively multimodal (text/image/video/audio), 1M
# context, and a thinking/reasoning model — which is why reasoning_effort is
# sent below. Supersedes GLM-5.3-Flash.
DEFAULT_MODEL = "XiaomiMiMo/MiMo-V2.6-Flash"

# DeepInfra documents these reasoning strengths for reasoning-capable models.
_REASONING_EFFORTS = ("none", "low", "medium", "high")


def _effort_env(name: str, default: str) -> str:
    """One reasoning-effort knob, validated loudly at boot."""
    effort = os.environ.get(name, default).strip().lower()
    if effort not in _REASONING_EFFORTS:
        raise RuntimeError(
            f"{name} must be one of {', '.join(_REASONING_EFFORTS)}, got {effort!r}"
        )
    return effort


class Config:
    """Central runtime configuration. Instantiated once per process."""

    def __init__(self) -> None:
        self.data_dir = Path(os.environ.get("DATA_DIR", "./data")).resolve()
        self.db_path = self.data_dir / "resurreccion.db"
        self.artifacts_dir = self.data_dir / "artifacts"
        self.uploads_dir = self.data_dir / "uploads"
        self.exports_dir = self.data_dir / "exports"
        self.reports_dir = self.data_dir / "reports"

        # --- single-user auth -------------------------------------------------
        self.owner_username = os.environ.get("OWNER_USERNAME", "owner").strip()
        # OWNER_PASSWORD is the human-facing knob: set it to the literal
        # password typed at the sign-in screen and the scrypt hash is derived
        # below at boot (the users row is re-synced from env on every start,
        # so .env wins after a restart). It takes precedence over
        # OWNER_PASSWORD_HASH when both are set — a stale hash silently
        # locking the owner out of their own single-user app is exactly the
        # failure this prevents: the owner edits a password line, not a hash.
        self.owner_password = os.environ.get("OWNER_PASSWORD", "").strip()
        self.owner_password_hash = os.environ.get("OWNER_PASSWORD_HASH", "").strip()
        if self.owner_password:
            self.owner_password_hash = self._hash_owner_password(self.owner_password)
        self.auth_secret = os.environ.get("AUTH_SECRET", "").strip()
        self.auth_session_ttl_hours = _int_env("SESSION_TTL_HOURS", 24 * 7)
        self.auth_cookie_name = "resurreccion_session"
        # --- second user ("User 1") ------------------------------------------
        # The app is a two-user instrument: row 1 is the owner, row 2 is
        # "User 1". User 1 has NO password until their first sign-in with this
        # exact username — that typed password becomes their account password
        # (see app.security.AuthService.login). The owner never sets it.
        self.second_user_enabled = _flag("SECOND_USER_ENABLED", True)
        self.second_user_username = (
            os.environ.get("SECOND_USER_USERNAME", "User 1").strip() or "User 1"
        )
        # Set the auth cookie's Secure flag when the app is served over HTTPS
        # (custom domain behind a TLS reverse proxy). Browsers will then only
        # send the cookie over https://, so it cannot be sniffed in transit.
        # Off by default so plain-http LAN previews keep working.
        self.cookie_secure = os.environ.get("COOKIE_SECURE", "").strip().lower() in (
            "1", "true", "yes", "on"
        )

        # --- research ----------------------------------------------------------
        self.max_sessions = _int_env("MAX_SESSIONS", 5)
        self.max_concurrent_sessions = _int_env("MAX_CONCURRENT_SESSIONS", 1)
        self.session_soft_timeout_hours = _int_env("SESSION_SOFT_TIMEOUT_HOURS", 8)
        self.session_hard_timeout_hours = _int_env("SESSION_HARD_TIMEOUT_HOURS", 12)
        # Strategic focus pivots: after a full research pass in which ZERO
        # candidates survive adversarial verification + the integrity
        # pipeline (deep research and niche-down both failed), an autonomous
        # session may spend another pass re-entering discovery on a fresh
        # focus. 0 disables the behavior entirely.
        self.max_focus_pivots = max(0, min(3, _int_env("MAX_FOCUS_PIVOTS", 1)))
        # Niche TARGET: the number of verified niches the owner asked for.
        # The brief itself wins when it states a target ("I need 10 niches",
        # "niche target of 12", or an owner message saying the same); this
        # env var is the default for briefs that don't state one. 0 = no
        # target (the old behavior: whatever survives verification stands).
        # When verified candidates fall short of the target after Phase 8,
        # the runner re-opens the earlier phases to rediscover more niches —
        # bounded by MAX_TARGET_REFILLS and the session's time budget.
        self.target_niches = max(0, _int_env("TARGET_NICHES", 0))
        self.max_target_refills = max(0, _int_env("MAX_TARGET_REFILLS", 2))
        self.heartbeat_timeout_seconds = _int_env("HEARTBEAT_TIMEOUT_SECONDS", 180)
        self.checkpoint_interval_seconds = _int_env("CHECKPOINT_INTERVAL_SECONDS", 120)
        # Per-mode budget profiles (deterministic; see app.methodology
        # MODE_PROFILES). Each mode shifts iteration caps between phases and
        # the per-session model-call ceiling: a detailed brief (mode
        # 'prompt') spends on competition/verification, an empty brief (mode
        # 'auto') spends on discovery/niching. 0/empty = use the profile.
        self.mode_model_calls = {
            mode: max(0, _int_env(f"MODEL_CALLS_{mode}", 0))
            for mode in ("prompt", "keywords", "auto")
        }
        # Compact per-phase override: MODE_ITERATIONS_auto=16:14:12:12:10:8:8:12:8
        # (nine colon-separated integers in PHASE_ORDER). Empty = profile.
        self.mode_iterations = {
            mode: os.environ.get(f"MODE_ITERATIONS_{mode}", "").strip()
            for mode in ("prompt", "keywords", "auto")
        }
        # --- research depth (how much of the time budget research may spend) --
        # A run used to finish in 1-2 hours on an 8-hour budget: every phase
        # satisfied its floors on the first pass and the session simply ran
        # out of things to do while hours remained. One deterministic knob
        # stops that (0 disables it):
        #   - research_min_hours: while the session is under this wall-clock
        #     mark, a phase owes DEPTH_EVIDENCE_MULTIPLIER times its normal
        #     new-evidence floor before it may close (the model sees the
        #     raised number in its exit gate and keeps researching).
        # There is no model-call ceiling and no per-phase iteration cap: the
        # model is never told it has run out of moves. Wall-clock time, an
        # owner pause/cancel and the phase's own completion are the stops.
        self.research_min_hours = max(
            0.0, float(os.environ.get("RESEARCH_MIN_HOURS", "3").strip() or "3")
        )
        self.depth_evidence_multiplier = max(
            1, _int_env("DEPTH_EVIDENCE_MULTIPLIER", 2)
        )

        # --- deep-discovery layers (deterministic, model-free) ----------------
        # Keyword and phrase discovery is NOT one of these layers: it belongs
        # to the model (Amazon's search box, its completion API through the
        # `autocomplete` action, and KDSpy's panel). What the backend measures
        # on its own is the store map.
        # Category census: a deterministic walk of the browse-node tree and
        # the bestseller/new-release charts BEFORE the model opines, so
        # discovery reasons over a measured census instead of guessing where
        # to look. Cannot discover a category that was never visited.
        self.census_enabled = _flag("CENSUS_ENABLED", True)
        self.census_max_categories = max(0, _int_env("CENSUS_MAX_CATEGORIES", 12))
        self.census_items_per_category = max(0, _int_env("CENSUS_ITEMS_PER_CATEGORY", 20))
        self.census_max_marketplaces = max(1, _int_env("CENSUS_MAX_MARKETPLACES", 1))
        self.census_time_budget_seconds = max(
            60, _int_env("CENSUS_TIME_BUDGET_SECONDS", 600)
        )
        # Adjacency expansion: walk outward from every strong candidate
        # (related carousels, category siblings, autocomplete of its keyword)
        # and promote high-headroom neighbors to candidates mid-run.
        self.adjacency_enabled = _flag("ADJACENCY_ENABLED", True)
        self.adjacency_max_new = max(0, _int_env("ADJACENCY_MAX_NEW", 6))
        # Neighbors below this headroom score are recorded but not promoted.
        self.adjacency_min_whitespace = float(
            os.environ.get("ADJACENCY_MIN_WHITESPACE", "0.55").strip() or "0.55"
        )
        # Final-candidate deep dive (deterministic, runs once the report's
        # candidates are chosen, before the report is written): measured
        # backend keywords per surviving niche plus SEPARATE category maps
        # for the Kindle Store and the Books store (different category
        # systems). Every figure lands in browser_evidence as evidence.
        self.dive_enabled = _flag("DIVE_ENABLED", True)
        # Default covers synthesis' max_opportunities (12): every niche the
        # report SHOWS must carry its measured keywords and category maps.
        self.dive_max_candidates = max(1, _int_env("DIVE_MAX_CANDIDATES", 12))
        self.dive_max_keywords = max(0, _int_env("DIVE_MAX_KEYWORDS", 20))
        # A measured phrase printing more Amazon results than this is REJECTED,
        # not merely ranked last: it is a term no new book can rank for. The
        # owner's bar is 1,000 competing results; 0 disables the ceiling.
        self.dive_max_competition = max(0, _int_env("DIVE_MAX_COMPETITION", 1_000))
        self.dive_max_categories = max(0, _int_env("DIVE_MAX_CATEGORIES", 10))
        self.dive_products_per_store = max(1, _int_env("DIVE_PRODUCTS_PER_STORE", 6))
        self.dive_autocomplete_queries = max(
            0, _int_env("DIVE_AUTOCOMPLETE_QUERIES", 24)
        )
        self.dive_time_budget_seconds = max(
            60, _int_env("DIVE_TIME_BUDGET_SECONDS", 300)
        )
        # Cross-session market memory: verified niches, measured keyword
        # result counts, competitors and near-misses, reused by later runs.
        # Evidence fresher than memory_fresh_days is reused as fact; older is
        # carried as a stale hint the model must cheaply re-verify.
        self.memory_enabled = _flag("MEMORY_ENABLED", True)
        self.memory_fresh_days = max(1, _int_env("MEMORY_FRESH_DAYS", 7))
        self.memory_max_digest = max(0, _int_env("MEMORY_MAX_DIGEST", 40))

        # --- intelligence upgrade -------------------------------------------
        # AI-directed discovery (app.ai_discovery): the model chooses which
        # Amazon node to open next from the frontier it actually found, deeper
        # than one level. The minimum is a floor; there is NO maximum by
        # default (0) — the walk ends when the frontier or the time budget does.
        self.discovery_ai_enabled = _flag("DISCOVERY_AI_ENABLED", True)
        self.discovery_min_categories = max(
            1, _int_env("DISCOVERY_MIN_CATEGORIES", 20)
        )
        self.discovery_max_categories = max(0, _int_env("DISCOVERY_MAX_CATEGORIES", 0))
        self.discovery_max_depth = max(1, _int_env("DISCOVERY_MAX_DEPTH", 4))
        self.discovery_items_per_category = max(
            1, _int_env("DISCOVERY_ITEMS_PER_CATEGORY", 20)
        )
        self.discovery_max_marketplaces = max(
            1, _int_env("DISCOVERY_MAX_MARKETPLACES", 1)
        )
        self.discovery_time_budget_seconds = max(
            60, _int_env("DISCOVERY_TIME_BUDGET_SECONDS", 1800)
        )
        # Model chooser calls per walk: direction, not a gate (0 = deterministic
        # breadth-first only).
        self.discovery_max_ai_prompts = max(0, _int_env("DISCOVERY_MAX_AI_PROMPTS", 10))
        # Character budget for the repeated EVIDENCE SO FAR prompt section.
        # Newest captures stay full while they fit; older or bulky records keep
        # their id and measured summary (read_evidence returns the full record).
        # 0 = uncapped (the old behaviour).
        self.evidence_prompt_budget_chars = max(
            0, _int_env("EVIDENCE_PROMPT_BUDGET_CHARS", 60_000)
        )
        # Historical intelligence: dated competitor/keyword/category series.
        self.history_enabled = _flag("HISTORY_ENABLED", True)
        self.history_compare_days = max(1, _int_env("HISTORY_COMPARE_DAYS", 120))
        # Persistent watchlist for promising-but-unproven niches.
        self.watchlist_enabled = _flag("WATCHLIST_ENABLED", True)
        self.watchlist_revisit_days = max(1, _int_env("WATCHLIST_REVISIT_DAYS", 14))
        self.watchlist_max_digest = max(0, _int_env("WATCHLIST_MAX_DIGEST", 12))
        # Evidence integrity: every claim's cited evidence is checked for
        # relevance, marketplace and claim accuracy before verification.
        self.evidence_audit_enabled = _flag("EVIDENCE_AUDIT_ENABLED", True)
        # Independent critic on a DIFFERENT model family. It never browses: it
        # returns assignments the researcher executes.
        self.critic_enabled = _flag("CRITIC_ENABLED", True)
        self.critic_model_name = os.environ.get(
            "CRITIC_MODEL_NAME", "deepseek-ai/DeepSeek-V4-Flash"
        ).strip()
        self.critic_reasoning_effort = _effort_env("CRITIC_REASONING_EFFORT", "medium")
        self.critic_max_tokens = max(800, _int_env("CRITIC_MAX_TOKENS", 3000))
        # 0 = no ceiling: the critic decides how many checks it needs.
        self.critic_assignment_limit = max(0, _int_env("CRITIC_ASSIGNMENT_LIMIT", 0))
        # Open-ended research (app.open_research): the documented verbs and
        # phase lists are a BASELINE. The model may read any public page or
        # run an open-web search it invents, as long as it says why; the URL
        # policy and the evidence pipeline are what stay fixed.
        self.open_research_enabled = _flag("OPEN_RESEARCH_ENABLED", True)
        self.open_research_max_chars = max(
            500, _int_env("OPEN_RESEARCH_MAX_CHARS", 12000)
        )
        # 0 = no per-reply action ceiling (the researcher decides how many
        # moves one iteration needs).
        self.max_actions_per_reply = max(0, _int_env("MAX_ACTIONS_PER_REPLY", 0))
        # Eight-dimension opportunity scoring (app.scoring).
        self.scoring_enabled = _flag("SCORING_ENABLED", True)
        # Adaptive allocation: extra research slots spent on the strongest
        # candidates that still have unresolved questions.
        self.investigation_capacity = max(0, _int_env("INVESTIGATION_CAPACITY", 6))
        self.investigation_max_targets = max(1, _int_env("INVESTIGATION_MAX_TARGETS", 8))

        # --- Amazon Ads Manager (the fourth mode) ----------------------------
        # The minimum keyword target is the OWNER's input; this default applies
        # only when the dashboard sends none.
        self.ads_default_min_keywords = max(1, _int_env("ADS_DEFAULT_MIN_KEYWORDS", 25))
        # Safest-by-default browser budget: how many search pages one keyword
        # verification may open before the executor asks the model to use a
        # different source. 0 = no limit (the owner's explicit choice).
        self.ads_max_searches_per_keyword = max(
            0, _int_env("ADS_MAX_SEARCHES_PER_KEYWORD", 3)
        )
        # 0 = no per-reply keyword-record ceiling. A reply may carry the whole
        # verified batch it just produced.
        self.ads_max_keywords_per_reply = max(
            0, _int_env("ADS_MAX_KEYWORDS_PER_REPLY", 0)
        )

        # --- research model (OpenAI-compatible; DeepInfra MiMo-V2.6-Flash default)
        # MiMo-V2.6-Flash: a thinking model with native vision and 1M context.
        # It reasons, orchestrates, reads screenshots, and emits JSON actions.
        self.model_api_key = _env_text("MODEL_API_KEY")
        self.model_base_url = _env_text("MODEL_BASE_URL", DEFAULT_BASE_URL)
        self.model_name = _env_text("MODEL_NAME", DEFAULT_MODEL)
        # Thinking: MiMo-V2.6-Flash is a reasoning model. DeepInfra's
        # OpenAI-compatible API takes `reasoning_effort` for reasoning models
        # and silently ignores it on models that don't support it, so sending
        # it is safe either way. Turn off with MODEL_THINKING=false.
        self.model_thinking_enabled = os.environ.get("MODEL_THINKING", "true").strip().lower() in (
            "1", "true", "yes", "on"
        )
        self.model_reasoning_effort = _effort_env("MODEL_REASONING_EFFORT", "high")
        # Completion budget. On an OpenAI-compatible API a reasoning model's
        # thinking tokens are billed against max_tokens, so at high effort it
        # can spend the whole allowance thinking and leave nothing for the
        # answer, hence a generous default. Providers clamp above a model's own
        # ceiling rather than erroring.
        # --- hard visual challenge escalation --------------------------------
        # A simple "I'm not a robot" checkbox is clicked by the research model
        # itself. A HARD visual challenge (image grid, distorted text, slider)
        # is handed to a fast, low-reasoning vision specialist that solves it
        # in one short call; the very next iteration is the default model's
        # again (MiMo), because every iteration calls the primary model.
        self.captcha_escalation_enabled = _flag("CAPTCHA_ESCALATION_ENABLED", True)
        self.captcha_escalation_model = os.environ.get(
            "CAPTCHA_ESCALATION_MODEL", "deepseek-ai/DeepSeek-V4.1-Flash-1017"
        ).strip()
        solver_effort = (
            os.environ.get("CAPTCHA_ESCALATION_REASONING_EFFORT", "low").strip().lower()
        )
        if solver_effort not in _REASONING_EFFORTS:
            raise RuntimeError(
                "CAPTCHA_ESCALATION_REASONING_EFFORT must be one of "
                f"{', '.join(_REASONING_EFFORTS)}, got {solver_effort!r}"
            )
        self.captcha_escalation_reasoning_effort = solver_effort
        self.captcha_escalation_max_tokens = max(
            128, _int_env("CAPTCHA_ESCALATION_MAX_TOKENS", 700)
        )
        self.captcha_escalation_timeout_seconds = max(
            10, _int_env("CAPTCHA_ESCALATION_TIMEOUT_SECONDS", 75)
        )
        self.model_max_tokens = _int_env("MODEL_MAX_TOKENS", 16384)
        self.model_temperature = float(os.environ.get("MODEL_TEMPERATURE", "0.4").strip() or "0.4")
        self.model_timeout_seconds = _int_env("MODEL_TIMEOUT_SECONDS", 180)
        # Vision: when enabled, the runner attaches the latest browser
        # screenshot to each iteration so the model sees what the browser sees.
        self.model_vision_enabled = os.environ.get("MODEL_VISION_ENABLED", "true").strip().lower() in (
            "1", "true", "yes", "on"
        )
        self.model_vision_max_bytes = _int_env("MODEL_VISION_MAX_BYTES", 400_000)
        # Live chain of thought: stream the model response so the owner can
        # watch the reasoning as it is produced. The stream is an enhancement
        # only — any endpoint that will not stream falls back to the plain
        # request automatically, so research never depends on it. Set
        # MODEL_STREAM=false to force the plain request.
        self.model_stream_enabled = _flag("MODEL_STREAM", True)
        # The final report is written BY THE MODEL, every time, from the
        # complete research record (app.report_writer) — there is no backend
        # report and so no switch to turn one on. Reports are markdown, not
        # JSON, so the report call runs in raw-text mode with a large budget.
        self.report_max_tokens = max(2_000, _int_env("REPORT_MAX_TOKENS", 16_000))
        # Talking to the analyst about a delivered report: how long one answer
        # may take before it is stopped and reported (the question is saved),
        # and how much room the answer gets.
        self.chat_timeout_seconds = max(30, _int_env("CHAT_TIMEOUT_SECONDS", 240))
        self.chat_max_tokens = max(500, _int_env("CHAT_MAX_TOKENS", 4_000))
        # Mini sessions: focused live work approved from a report conversation.
        # Not bound by the methodology. How many may run in one conversation is
        # unlimited; the only stop is this wall-clock budget per session.
        self.mini_session_timeout_seconds = max(
            60, _int_env("MINI_SESSION_TIMEOUT_SECONDS", 3_600)
        )
        self.mini_session_max_tokens = max(
            500, _int_env("MINI_SESSION_MAX_TOKENS", 4_000)
        )
        # Talking about a finished report is shallow work (low effort); a mini
        # session is live, tool-using work (medium). Both are per-call overrides
        # of MODEL_REASONING_EFFORT, which stays the research agent's setting.
        self.chat_reasoning_effort = _effort_env("CHAT_REASONING_EFFORT", "low")
        self.mini_session_reasoning_effort = _effort_env(
            "MINI_SESSION_REASONING_EFFORT", "medium"
        )
        # Prompt budget for the research dossier. 0 means "the model's context
        # window, minus a safe margin" (see report_writer._fit_context).
        # The dossier now also carries the FULL record of every earlier run in
        # a follow-up chain, so the default is large enough for a chain to
        # arrive whole. 0 still means "the model's context window, minus a safe
        # margin" (see report_writer._fit_context).
        self.report_context_chars = max(0, _int_env("REPORT_CONTEXT_CHARS", 1_200_000))
        # Optional headers for OpenRouter attribution.
        self.app_title = _env_text("APP_TITLE", "Resurreccion")

        # --- browser infrastructure -------------------------------------------
        # Persistent browser profiles live under DATA_DIR so they survive
        # restarts. There is exactly ONE engine: Camoufox (anti-detect
        # Firefox). BROWSER_ENGINE exists for deployment clarity; asking for
        # anything else is a hard boot error, never a silent fallback.
        self.browser_profiles_dir = self.data_dir / "browser_profiles"
        engine_env = os.environ.get("BROWSER_ENGINE", "camoufox").strip().lower()
        if engine_env and engine_env != "camoufox":
            raise RuntimeError(
                f"BROWSER_ENGINE={engine_env!r} is not supported. Resurrección "
                "runs Camoufox only — remove BROWSER_ENGINE or set it to camoufox"
            )
        self.browser_engine = "camoufox"
        # Camoufox extras (see app/camoufox_engine.py):
        self.camoufox_humanize = os.environ.get("CAMOUFOX_HUMANIZE", "").strip().lower() in (
            "1", "true", "yes", "on"
        )
        # Derive timezone/locale/geo from the egress IP (requires the geoip
        # extra: pip install "camoufox[geoip]"; download at first launch).
        self.camoufox_geoip = os.environ.get("CAMOUFOX_GEOIP", "").strip().lower() in (
            "1", "true", "yes", "on"
        )
        self.browser_headless = os.environ.get("BROWSER_HEADLESS", "true").strip().lower() in (
            "1", "true", "yes", "on"
        )
        # --- where Amazon thinks the visitor is ---------------------------------
        # Amazon takes BOTH currency and delivery location from the IP: a
        # Nigerian egress shows NGN prices and "Deliver to Nigeria" on
        # amazon.com, which makes every price in the report wrong-market. The
        # browser presents New York (locale/timezone) and, the first time an
        # Amazon page opens, the delivery location is pinned through Amazon's
        # own "Deliver to" dialog (app/amazon_location.py). No new service.
        self.browser_locale = os.environ.get("BROWSER_LOCALE", "en-US").strip() or "en-US"
        self.browser_timezone = (
            os.environ.get("BROWSER_TIMEZONE", "America/New_York").strip()
            or "America/New_York"
        )
        self.amazon_location_pin = _flag("AMAZON_LOCATION_PIN", True)
        self.amazon_delivery_zip = (
            os.environ.get("AMAZON_DELIVERY_ZIP", "10001").strip() or "10001"
        )
        # The zip belongs to ONE marketplace (a US zip is meaningless on
        # amazon.co.uk). Multi-marketplace runs must not spend the once-per-
        # launch pin on the first store they happen to open, or the US pages
        # reached later would keep their IP-implied currency.
        self.amazon_delivery_market = (
            os.environ.get("AMAZON_DELIVERY_MARKET", "us").strip().lower() or "us"
        )
        # User 1's OWN persistent browser profile (KDSpy Pro sign-in). It is
        # a separate profile directory on purpose: the owner's session, its
        # cookies and its KDSpy license are never shared with User 1's.
        self.user1_browser_profile = (
            os.environ.get("USER1_BROWSER_PROFILE", "user1").strip() or "user1"
        )
        self.browser_idle_shutdown_seconds = _int_env("BROWSER_IDLE_SHUTDOWN_SECONDS", 300)
        # Keepalive cadence while the model is thinking. A research iteration
        # is dominated by the LLM call (often 30-180s) and nothing loads in the
        # browser during it, so the connection to the current host goes idle.
        # Firefox reaps idle connections after ~115s; Cloudflare fronts after
        # ~400s. One invisible same-origin request per period keeps the proxy
        # path warm well inside the tightest of those. 0 disables.
        self.browser_keepalive_seconds = max(0, min(_int_env("BROWSER_KEEPALIVE_SECONDS", 45), 600))
        self.browser_default_timeout_seconds = _int_env("BROWSER_DEFAULT_TIMEOUT_SECONDS", 45)
        # Autocomplete queue: how many phrases one action may type into the
        # search box, and how long to wait for the expander + suggestions.
        self.autocomplete_max_queries = max(1, _int_env("AUTOCOMPLETE_MAX_QUERIES", 24))
        self.autocomplete_suggestion_timeout_seconds = max(
            3, _int_env("AUTOCOMPLETE_SUGGESTION_TIMEOUT_SECONDS", 25)
        )
        # Human-like typing delay range for search queries (ms).
        self.browser_type_delay_min_ms = max(0, _int_env("BROWSER_TYPE_DELAY_MIN_MS", 55))
        self.browser_type_delay_max_ms = max(
            self.browser_type_delay_min_ms,
            _int_env("BROWSER_TYPE_DELAY_MAX_MS", 140),
        )
        self.browser_navigation_timeout_seconds = _int_env("BROWSER_NAV_TIMEOUT_SECONDS", 60)
        self.browser_max_open_pages = _int_env("BROWSER_MAX_OPEN_PAGES", 4)
        # Firefox content processes (dom.ipc.processCount). Each one is a few
        # hundred MB, so this is the main lever for fitting the engine to the
        # host: 2 on a 2-core/4 GB box, 3-4 when the VPS has room. Clamped to
        # a sane band so a typo can never starve or overcommit the browser.
        self.browser_content_processors = max(1, min(_int_env("BROWSER_CONTENT_PROCESSORS", 2), 8))
        self.browser_user_agent = os.environ.get("BROWSER_USER_AGENT", "").strip()
        self.browser_locale = os.environ.get("BROWSER_LOCALE", "en-US").strip()
        self.browser_timezone = os.environ.get("BROWSER_TIMEZONE", "America/New_York").strip()
        # Outbound proxy for the research browser. Cloud hosts (HF Spaces) run
        # on datacenter IPs that anti-bot systems (reCAPTCHA, Amazon) silently
        # distrust; the supported shape is the owner's own Cloudflare WARP
        # bridge on a VPS (scripts/vps_proxy_setup.sh) exposed as SOCKS5 or a
        # plain CONNECT proxy. Optional.
        # Accepts host:port, or user:pass@host:port (preferred via env so the
        # secret lives outside the codebase).
        self.browser_proxy = os.environ.get("BROWSER_PROXY", "").strip()
        # --- owner-device egress relay ("phone IP" mode) ---------------------
        # Every browser request exits through the owner's own device (mobile
        # carrier / home IP) instead of the server's datacenter IP. See
        # app/relay.py. Optional: without a paired device the browser falls
        # back to BROWSER_PROXY, then direct egress (if allowed).
        self.relay_enabled = os.environ.get("RELAY_ENABLED", "").strip().lower() in (
            "1", "true", "yes", "on"
        )
        # Egress preference when the device is offline:
        #   phone_first  — device → BROWSER_PROXY → direct
        #   phone_only   — device only; requests fail while it is away
        #   direct_only  — never use the device (relay parked)
        self.relay_mode = os.environ.get("RELAY_MODE", "phone_first").strip().lower()
        # Offline fallback: allow direct server egress when neither the
        # device nor BROWSER_PROXY is available. Disabling makes the browser
        # strictly device-or-proxy-only (no datacenter-IP requests at all).
        self.relay_allow_direct = os.environ.get("RELAY_ALLOW_DIRECT", "true").strip().lower() in (
            "1", "true", "yes", "on"
        )
        # Explicit relay bearer token; when unset, one is generated once and
        # stored atomically under DATA_DIR (never committed anywhere).
        self.relay_token = os.environ.get("RELAY_TOKEN", "").strip()
        # Research pages (and desktop-class Amazon sign-in pages) render at
        # an explicit full-PC viewport: every screenshot shows the whole
        # desktop layout — no fold cutoffs for the AI's scraping or the
        # owner's live view — instead of whatever size the spoofed window
        # happened to get at launch.
        self.browser_viewport_w = _int_env("BROWSER_VIEWPORT_W", 1920)
        self.browser_viewport_h = _int_env("BROWSER_VIEWPORT_H", 1080)
        # Interactive (owner-driven) sessions open pages at a phone-class
        # viewport: the owner taps the live stream from a phone, so a 1:1
        # page scale keeps every control full-size and taps land exactly.
        # Research pages keep the wide desktop viewport for KDSpy panels.
        self.browser_interactive_viewport_w = _int_env("BROWSER_INTERACTIVE_VIEWPORT_W", 390)
        self.browser_interactive_viewport_h = _int_env("BROWSER_INTERACTIVE_VIEWPORT_H", 844)
        # Mobile UA for owner-driven pages — Firefox-shaped by construction:
        # a Chrome UA would contradict the Camoufox engine itself. An explicit
        # Firefox UA passes through unchanged; anything else is ignored in
        # favor of the coherent Firefox-mobile default.
        self.browser_interactive_user_agent = os.environ.get(
            "BROWSER_INTERACTIVE_USER_AGENT",
            "Mozilla/5.0 (Android 13; Mobile; rv:130.0) Gecko/130.0 Firefox/130.0",
        ).strip()
        self.browser_downloads_dir = self.data_dir / "browser_downloads"

        # KDSpy Pro: the Firefox add-on (the ONLY KDSpy package — loaded
        # natively by the Camoufox engine).
        self.kdspy_expected_min_version = os.environ.get("KDSPY_MIN_VERSION", "").strip()
        self.kdspy_firefox_path = Path(
            os.environ.get("KDSPY_FIREFOX_PATH", str(self.data_dir / "extensions" / "kdspy-firefox"))
        ).expanduser().resolve()
        # One-tap Firefox add-on install: the owner-verified AMO download URL
        # (addons.mozilla.org only). A version bump is just a new URL here.
        # Scrivy Book Scout (addons.mozilla.org): the add-on that shows each
        # Amazon search result's BSR, so a search capture can carry ranks
        # without opening a page per book. Same install/validate/launch path as
        # KDSpy; loads in the same browser, so both add-ons are available.
        self.book_scout_firefox_path = Path(
            os.environ.get(
                "BOOK_SCOUT_FIREFOX_PATH",
                str(self.data_dir / "extensions" / "scrivy-book-scout"),
            )
        )
        self.book_scout_amo_url = os.environ.get(
            "BOOK_SCOUT_AMO_URL",
            (
                "https://addons.mozilla.org/firefox/downloads/latest/"
                "scrivy-book-scout/addon-3038371-latest.xpi"
            ),
        ).strip()
        self.book_scout_expected_min_version = os.environ.get(
            "BOOK_SCOUT_EXPECTED_MIN_VERSION", "0.1.0"
        ).strip()
        # The vendor package ships WITH the repo (it needs no account), so the
        # add-on installs offline and deterministically — the AMO URL above is
        # only the update path when someone asks for a newer build.
        self.book_scout_bundled_xpi = Path(
            os.environ.get(
                "BOOK_SCOUT_BUNDLED_XPI",
                str(Path(__file__).resolve().parent.parent / "vendor" / "scrivy-book-scout.xpi"),
            )
        ).expanduser()
        # Shopperwords: the Firefox Amazon/eBay suggestion expander. It needs
        # no login and is hardcoded (bundled XPI + pinned AMO URL), so it is
        # always present in the research browser. The autocomplete action
        # waits for its shadow-root panel before every screenshot.
        self.suggestion_expander_firefox_path = Path(
            os.environ.get(
                "SUGGESTION_EXPANDER_FIREFOX_PATH",
                str(self.data_dir / "extensions" / "sw-amazon-suggestion-expander"),
            )
        ).expanduser()
        self.suggestion_expander_amo_url = os.environ.get(
            "SUGGESTION_EXPANDER_AMO_URL",
            (
                "https://addons.mozilla.org/firefox/downloads/file/5263551/"
                "sw_amazon_suggestion_expander-0.3.0.xpi"
            ),
        ).strip()
        self.suggestion_expander_expected_min_version = os.environ.get(
            "SUGGESTION_EXPANDER_EXPECTED_MIN_VERSION", "0.3.0"
        ).strip()
        self.suggestion_expander_bundled_xpi = Path(
            os.environ.get(
                "SUGGESTION_EXPANDER_BUNDLED_XPI",
                str(Path(__file__).resolve().parent.parent / "vendor" / "sw-amazon-suggestion-expander.xpi"),
            )
        ).expanduser()
        self.kdspy_amo_url = os.environ.get(
            "KDSPY_AMO_URL",
            "https://addons.mozilla.org/firefox/downloads/file/4802008/kdspy_v5-5.13.56.xpi",
        ).strip()

        # Login window security: owner must be authenticated to Resurrección and
        # a shared secret must be presented to open the one-shot login window.
        self.browser_login_window_seconds = _int_env("BROWSER_LOGIN_WINDOW_SECONDS", 900)
        self.browser_login_window_secret = os.environ.get("BROWSER_LOGIN_SECRET", "").strip()

        # --- automatic backups --------------------------------------------------
        # Crash-safe (WAL+FULL in db.py) is not disk-safe: snapshots via
        # VACUUM INTO into backups_dir on an interval, verified + pruned.
        # See app/backup.py and the Backups section of VPS.md.
        self.backups_dir = Path(
            os.environ.get("BACKUP_DIR", str(self.data_dir / "backups"))
        ).expanduser().resolve()
        self.backup_enabled = os.environ.get("BACKUP_ENABLED", "true").strip().lower() in (
            "1", "true", "yes", "on"
        )
        self.backup_interval_hours = max(1, _int_env("BACKUP_INTERVAL_HOURS", 24))
        self.backup_keep = max(1, _int_env("BACKUP_KEEP", 14))

        # --- serving -----------------------------------------------------------
        # AI crawlers get a hard error instead of the app. Human browsers
        # never send these user agents, so interaction is untouched.
        self.block_ai_crawlers = _flag("BLOCK_AI_CRAWLERS", True)
        self.host = os.environ.get("HOST", "0.0.0.0")
        self.port = _int_env("PORT", 7860)
        self.log_level = os.environ.get("LOG_LEVEL", "info").lower()

    # ------------------------------------------------------------------ paths
    def ensure_dirs(self) -> None:
        """Create all persistent storage directories if missing."""
        for d in (
            self.data_dir,
            self.artifacts_dir,
            self.uploads_dir,
            self.browser_profiles_dir,
            self.browser_downloads_dir,
            self.browser_profiles_dir / "kdspy",  # shared research profile
            self.browser_profiles_dir / self.user1_browser_profile,  # User 1, isolated
            self.exports_dir,
            self.reports_dir,
            self.backups_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _hash_owner_password(password: str) -> str:
        # Deferred import: app.security imports app.config at module level, so
        # a top-level import here would be circular.
        from app.security import hash_password

        return hash_password(password)

    @staticmethod
    def _looks_like_scrypt_hash(value: str) -> bool:
        parts = value.split("$")
        return len(parts) == 3 and parts[0] == "scrypt" and all(parts[1:])

    def validate_auth(self) -> None:
        """Fail loudly at boot if single-user auth isn't configured."""
        problems: list[str] = []
        if not self.owner_username:
            problems.append(
                "OWNER_USERNAME is empty. Set it, or remove the line to use 'owner'."
            )
        if not self.owner_password_hash:
            problems.append(
                "OWNER_PASSWORD (the login password) is not set. Set it to the password "
                "you want to sign in with, or generate OWNER_PASSWORD_HASH with: "
                "python -m app.scripts.set_password"
            )
        elif not self._looks_like_scrypt_hash(self.owner_password_hash):
            problems.append(
                "OWNER_PASSWORD_HASH is not a scrypt hash — did you paste the password "
                "itself into that line? Set OWNER_PASSWORD instead, or regenerate with: "
                "python -m app.scripts.set_password"
            )
        if not self.auth_secret:
            problems.append("AUTH_SECRET is not set. Set a long random string.")
        if problems:
            raise RuntimeError("; ".join(problems))


@lru_cache(maxsize=1)
def get_config() -> Config:
    return Config()
