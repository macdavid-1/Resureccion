"""SQLite persistence layer.

Design rules:
- WAL journal mode so readers never block the writer and the DB survives
  abrupt process death.
- `synchronous=FULL` so a commit is durable before the caller proceeds.
- A single shared connection guarded by an RLock. Research runs on one
  process; contention is negligible and correctness matters more.
- `atomic_write` for file artifacts: temp file + fsync + os.replace.
"""
from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from app.config import Config, get_config

_SCHEMA_VERSION = 14

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

-- Two users, installed together: id 1 is the owner, id 2 is "User 1".
-- User 1's password_hash starts EMPTY on purpose: their first sign-in with
-- the exact username claims the account by saving the typed password.
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT 'owner',
    created_at TEXT NOT NULL,
    claimed_at TEXT
);

CREATE TABLE IF NOT EXISTS auth_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS research_sessions (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    status TEXT NOT NULL,
    mode TEXT NOT NULL,
    prompt TEXT NOT NULL DEFAULT '',
    objective TEXT NOT NULL DEFAULT '',
    marketplaces TEXT NOT NULL DEFAULT '[]',
    phase TEXT NOT NULL DEFAULT 'initializing',
    progress REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_activity_at TEXT NOT NULL,
    elapsed_seconds REAL NOT NULL DEFAULT 0.0,
    error TEXT,
    resume_count INTEGER NOT NULL DEFAULT 0,
    parent_session_id TEXT,
    user_id INTEGER NOT NULL DEFAULT 1,
    -- Amazon Ads Manager runs: the one book and the owner's keyword target.
    book_asin TEXT NOT NULL DEFAULT '',
    min_keywords INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON research_sessions(user_id, created_at);

CREATE TABLE IF NOT EXISTS research_jobs (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    error TEXT,
    payload TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_jobs_session ON research_jobs(session_id, status);

CREATE TABLE IF NOT EXISTS agent_states (
    session_id TEXT PRIMARY KEY REFERENCES research_sessions(id),
    state TEXT NOT NULL,
    substate TEXT NOT NULL DEFAULT '',
    current_goal TEXT NOT NULL DEFAULT '',
    current_task TEXT NOT NULL DEFAULT '',
    iteration INTEGER NOT NULL DEFAULT 0,
    budget_used_seconds REAL NOT NULL DEFAULT 0.0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS observations (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    created_at TEXT NOT NULL,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_obs_session ON observations(session_id, created_at);

-- Free-form notes the research model writes during the run: what it learned
-- that the phase contracts have no field for. Kept apart from observations on
-- purpose — notes are the model's own annotations, never evidence, so they
-- must not satisfy any evidence or observation floor.
CREATE TABLE IF NOT EXISTS research_notes (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    created_at TEXT NOT NULL,
    phase TEXT NOT NULL DEFAULT '',
    niche TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'note',
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notes_session ON research_notes(session_id, created_at);

-- The model's own long-running memory for a run: an append-only journal it
-- writes as it researches and reads back IN FULL on every step. Unlike notes
-- and the phase fields it is neither parsed, distilled nor capped: it exists
-- so the model keeps its whole train of thought across phases, resumes and
-- follow-up runs instead of relying on summaries. `origin` marks entries
-- inherited from an earlier run (its session id); '' means this run wrote it.
CREATE TABLE IF NOT EXISTS research_memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    phase TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'memory',
    origin TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_session ON research_memory(session_id, id);

-- Proven research methods the model saved for later sessions ('save_skill').
-- Cross-session on purpose: a method that beat the default in one run is
-- offered to the model on every step of every later run. It is a suggestion,
-- never a rule: no phase, output field or evidence gate is ever removed.
CREATE TABLE IF NOT EXISTS research_skills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    when_to_use TEXT NOT NULL DEFAULT '',
    steps TEXT NOT NULL DEFAULT '[]',
    evidence TEXT NOT NULL DEFAULT '',
    phase TEXT NOT NULL DEFAULT '',
    origin_session_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_skills_updated ON research_skills(updated_at);

CREATE TABLE IF NOT EXISTS evidence (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    observation_id TEXT REFERENCES observations(id),
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    uri TEXT NOT NULL,
    summary TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.0,
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_ev_session ON evidence(session_id, created_at);

CREATE TABLE IF NOT EXISTS candidates (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    status TEXT NOT NULL,
    niche TEXT NOT NULL,
    marketplace TEXT NOT NULL DEFAULT '',
    rationale TEXT NOT NULL DEFAULT '',
    score REAL NOT NULL DEFAULT 0.0,
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_cand_session ON candidates(session_id, status);

CREATE TABLE IF NOT EXISTS verifications (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    candidate_id TEXT NOT NULL REFERENCES candidates(id),
    created_at TEXT NOT NULL,
    status TEXT NOT NULL,
    verdict TEXT NOT NULL DEFAULT '',
    checks TEXT NOT NULL DEFAULT '{}',
    confidence REAL NOT NULL DEFAULT 0.0,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_ver_session ON verifications(session_id, created_at);

CREATE TABLE IF NOT EXISTS opportunities (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    candidate_id TEXT NOT NULL REFERENCES candidates(id),
    created_at TEXT NOT NULL,
    title TEXT NOT NULL,
    niche TEXT NOT NULL,
    marketplace TEXT NOT NULL DEFAULT '',
    angle TEXT NOT NULL DEFAULT '',
    keywords TEXT NOT NULL DEFAULT '[]',
    projected_demand REAL NOT NULL DEFAULT 0.0,
    projected_competition REAL NOT NULL DEFAULT 0.0,
    confidence REAL NOT NULL DEFAULT 0.0,
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_opp_session ON opportunities(session_id, created_at);

CREATE TABLE IF NOT EXISTS reports (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    body_path TEXT NOT NULL,
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_rep_session ON reports(session_id, created_at);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    created_at TEXT NOT NULL,
    level TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_evt_session ON events(session_id, id);

CREATE TABLE IF NOT EXISTS uploads (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    created_at TEXT NOT NULL,
    filename TEXT NOT NULL,
    stored_path TEXT NOT NULL,
    content_type TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_upl_session ON uploads(session_id);

CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    path TEXT NOT NULL,
    content_type TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_art_session ON artifacts(session_id, created_at);

CREATE TABLE IF NOT EXISTS export_jobs (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    status TEXT NOT NULL,
    format TEXT NOT NULL,
    error TEXT,
    result_path TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_exp_session ON export_jobs(session_id, status);

CREATE TABLE IF NOT EXISTS error_states (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    created_at TEXT NOT NULL,
    scope TEXT NOT NULL,
    severity TEXT NOT NULL,
    message TEXT NOT NULL,
    recoverable INTEGER NOT NULL DEFAULT 1,
    resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_err_session ON error_states(session_id, created_at);

CREATE TABLE IF NOT EXISTS checkpoints (
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    key TEXT NOT NULL,
    created_at TEXT NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (session_id, key)
);

CREATE TABLE IF NOT EXISTS activity_trace (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_activity_session ON activity_trace(session_id, id);

-- The owner-visible chain of thought: one row per model call. `label` is the
-- one-line summary (phase/step, upgraded to the model's activity_note when
-- the reply lands); `detail` is the reasoning text itself, written
-- incrementally while the call streams so a watcher sees it grow, then
-- finalized on completion. Research state must never live in memory only.
CREATE TABLE IF NOT EXISTS thoughts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'streaming',
    chars INTEGER NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_thoughts_session ON thoughts(session_id, id);

CREATE TABLE IF NOT EXISTS task_timings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    task_key TEXT NOT NULL,
    task_type TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    duration_seconds REAL,
    outcome TEXT NOT NULL DEFAULT 'running',
    attempts INTEGER NOT NULL DEFAULT 1,
    wait_seconds REAL NOT NULL DEFAULT 0.0
);
CREATE INDEX IF NOT EXISTS idx_timing_session ON task_timings(session_id, id);

CREATE TABLE IF NOT EXISTS live_view_frames (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    data BLOB NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_liveview_session ON live_view_frames(session_id, id);

CREATE TABLE IF NOT EXISTS recordings (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    started_at TEXT NOT NULL,
    stop_requested_at TEXT,
    artifact_id TEXT,
    status TEXT NOT NULL DEFAULT 'recording',
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_recordings_session ON recordings(session_id, id);

CREATE TABLE IF NOT EXISTS browser_sessions (
    session_id TEXT PRIMARY KEY REFERENCES research_sessions(id),
    status TEXT NOT NULL DEFAULT 'none',
    profile TEXT NOT NULL DEFAULT 'default',
    user_agent TEXT NOT NULL DEFAULT '',
    viewport_width INTEGER NOT NULL DEFAULT 1440,
    viewport_height INTEGER NOT NULL DEFAULT 900,
    launch_config TEXT NOT NULL DEFAULT '{}',
    last_health_at TEXT,
    crash_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

-- Owner-controlled browser authentication state (Amazon, KDSpy, etc.).
-- Stores ONLY metadata: status, timestamps, diagnostics. Never credentials,
-- cookies, or tokens — those live exclusively in the browser profile on disk.
CREATE TABLE IF NOT EXISTS browser_auth_states (
    id TEXT PRIMARY KEY,
    account TEXT NOT NULL,
    profile TEXT NOT NULL,
    status TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (account, profile)
);

-- KDSpy extension installation/validation metadata.
CREATE TABLE IF NOT EXISTS extension_states (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    profile TEXT NOT NULL,
    status TEXT NOT NULL,
    version TEXT NOT NULL DEFAULT '',
    extension_id TEXT NOT NULL DEFAULT '',
    path TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (name, profile)
);

-- One-shot manual login windows: owner opens a live browser window to
-- authenticate Amazon/KDSpy; the window auto-closes and the profile persists.
CREATE TABLE IF NOT EXISTS login_windows (
    id TEXT PRIMARY KEY,
    account TEXT NOT NULL,
    profile TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    closed_at TEXT,
    result TEXT NOT NULL DEFAULT '{}'
);

-- Browser evidence records: structured, redacted research observations.
CREATE TABLE IF NOT EXISTS browser_evidence (
    id TEXT PRIMARY KEY,
    session_id TEXT REFERENCES research_sessions(id),
    marketplace TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    data TEXT NOT NULL DEFAULT '{}',
    screenshot_artifact_id TEXT,
    captured_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_be_session ON browser_evidence(session_id, captured_at);

-- Claim layer: observation -> evidence -> claim -> interpretation ->
-- verification -> conclusion. Important factual claims that reach a final
-- report must be registered here pointing at the evidence ids they rest on.
CREATE TABLE IF NOT EXISTS claims (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    candidate_id TEXT,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    statement TEXT NOT NULL,
    evidence_ids TEXT NOT NULL DEFAULT '[]',
    quality TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL,
    verdict TEXT,
    interpretation TEXT NOT NULL DEFAULT '',
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_claims_session ON claims(session_id, created_at);

-- Durable integrity assessments: every filter outcome, verification result,
-- quality-gate outcome, KDP risk screening, and report-validation pass is
-- recorded here so the owner can audit WHY any candidate survived or died.
CREATE TABLE IF NOT EXISTS integrity_assessments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    subject_type TEXT NOT NULL,
    subject_id TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL,
    outcome TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    metrics TEXT NOT NULL DEFAULT '{}',
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_ia_session ON integrity_assessments(session_id, kind, created_at);

-- Owner→agent mid-research messages. Durable delivery: the runner consumes
-- pending rows exactly once (delivery marker committed with the read) and
-- the text then stays permanently in the session's owner-guidance journal,
-- re-included in every later model prompt — no line of context is lost.
CREATE TABLE IF NOT EXISTS owner_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    created_at TEXT NOT NULL,
    text TEXT NOT NULL,
    delivered_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_ownermsg_session ON owner_messages(session_id, id);

-- Cross-session market memory: one owner-scoped knowledge base of facts a
-- research run measured, so later runs stop paying twice for the same
-- numbers. Rows are METADATA about markets (niches, keyword result counts,
-- competitors, census stats) — never raw pages, never credentials. Freshness
-- is enforced by the reader via captured_at (reuse < MEMORY_FRESH_DAYS, else
-- treat as a stale hint that must be cheaply re-verified).
CREATE TABLE IF NOT EXISTS market_memory (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL DEFAULT 'owner',
    kind TEXT NOT NULL,
    subject TEXT NOT NULL,
    marketplace TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}',
    captured_at TEXT NOT NULL,
    source_session_id TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    UNIQUE (owner, kind, subject, marketplace)
);
CREATE INDEX IF NOT EXISTS idx_memory_kind ON market_memory(kind, captured_at);

-- Owner↔analyst conversation about a delivered report. Durable and ordered:
-- every question and answer is kept verbatim and re-sent on each turn, so the
-- thread ("that one", "the second option") keeps its meaning across restarts.
-- A conversation with the analyst. Chats belong to a research RUN (session)
-- and may point at the report the conversation started from; a run can have
-- as many as the owner wants, each with its own thread.
CREATE TABLE IF NOT EXISTS chats (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    report_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chats_session ON chats(session_id, updated_at);

CREATE TABLE IF NOT EXISTS report_chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    report_id TEXT NOT NULL,
    chat_id TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_chat_report ON report_chat_messages(session_id, report_id, id);
CREATE INDEX IF NOT EXISTS idx_chat_thread ON report_chat_messages(chat_id, id);

-- Mini sessions: focused, self-directed work started from a report
-- conversation (a live price check, a niche nobody measured). Not bound by
-- the nine-phase methodology: the model chooses what to do, with the browser,
-- from the same complete record a chat answer gets. Its steps are the durable
-- audit trail and its answer lands back in the conversation.
CREATE TABLE IF NOT EXISTS mini_sessions (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    report_id TEXT NOT NULL,
    goal TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    result TEXT NOT NULL DEFAULT '',
    error TEXT,
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_mini_report ON mini_sessions(session_id, report_id, created_at);

CREATE TABLE IF NOT EXISTS mini_session_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mini_id TEXT NOT NULL REFERENCES mini_sessions(id),
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_mini_steps ON mini_session_steps(mini_id, id);

-- Historical intelligence: dated observations of competitor BSR, reviews,
-- prices, keyword totals and category barriers. One row per subject/metric/
-- day/source, so re-reading a page updates that day instead of duplicating it,
-- and a vendor estimate never shares a series with a measured capture.
CREATE TABLE IF NOT EXISTS market_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_kind TEXT NOT NULL,
    subject TEXT NOT NULL,
    marketplace TEXT NOT NULL DEFAULT '',
    metric TEXT NOT NULL,
    value REAL NOT NULL,
    observed_on TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    evidence_id TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'measured',
    UNIQUE (subject_kind, subject, marketplace, metric, observed_on, source)
);
CREATE INDEX IF NOT EXISTS idx_history_subject
    ON market_history(subject_kind, subject, observed_on);

-- The persistent watchlist: promising-but-unproven niches revisited across
-- research sessions until dated evidence promotes or discards them.
CREATE TABLE IF NOT EXISTS watchlist (
    id TEXT PRIMARY KEY,
    niche TEXT NOT NULL,
    marketplace TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'watching',
    origin_session_id TEXT NOT NULL DEFAULT '',
    added_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_reviewed_at TEXT,
    next_review_at TEXT,
    review_count INTEGER NOT NULL DEFAULT 0,
    strength REAL NOT NULL DEFAULT 0.0,
    meta TEXT NOT NULL DEFAULT '{}',
    UNIQUE (niche, marketplace)
);
CREATE INDEX IF NOT EXISTS idx_watchlist_status ON watchlist(status, updated_at);

CREATE TABLE IF NOT EXISTS watchlist_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    watchlist_id TEXT NOT NULL REFERENCES watchlist(id),
    session_id TEXT NOT NULL DEFAULT '',
    reviewed_at TEXT NOT NULL,
    verdict TEXT NOT NULL,
    signals TEXT NOT NULL DEFAULT '[]',
    metrics TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_watchlist_reviews ON watchlist_reviews(watchlist_id, id);

-- The independent critic's reviews: what it challenged, what it tried to
-- disprove, and the assignments it issued for the researcher to carry out.
CREATE TABLE IF NOT EXISTS critic_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    review TEXT NOT NULL DEFAULT '{}',
    assignments TEXT NOT NULL DEFAULT '[]',
    executed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_critic_session ON critic_reviews(session_id, id);

-- Eight-dimension scores, one row per candidate per session (re-scoring a
-- candidate updates its row instead of stacking duplicates).
CREATE TABLE IF NOT EXISTS opportunity_scores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    candidate_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    composite REAL,
    measured_share REAL NOT NULL DEFAULT 0.0,
    verdict TEXT NOT NULL DEFAULT 'unscored',
    dimensions TEXT NOT NULL DEFAULT '{}',
    UNIQUE (session_id, candidate_id)
);
CREATE INDEX IF NOT EXISTS idx_scores_session ON opportunity_scores(session_id, composite);

-- ------------------------------------------------------------------ v13
-- Amazon Ads Manager (the fourth research mode). One book profile per run,
-- one row per distinct keyword (deduplicated by normalised keyword +
-- marketplace), the advertising targets, and the run's enforcement state.
CREATE TABLE IF NOT EXISTS ads_book_profiles (
    session_id TEXT PRIMARY KEY REFERENCES research_sessions(id),
    asin TEXT NOT NULL DEFAULT '',
    marketplace TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    subtitle TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    price TEXT NOT NULL DEFAULT '',
    formats TEXT NOT NULL DEFAULT '[]',
    categories TEXT NOT NULL DEFAULT '[]',
    bsr TEXT NOT NULL DEFAULT '[]',
    reviews TEXT NOT NULL DEFAULT '[]',
    description TEXT NOT NULL DEFAULT '',
    positioning TEXT NOT NULL DEFAULT '',
    cover_url TEXT NOT NULL DEFAULT '',
    profile TEXT NOT NULL DEFAULT '{}',
    evidence_ids TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ads_keywords (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    keyword TEXT NOT NULL,
    keyword_key TEXT NOT NULL,
    marketplace TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'discovered',
    classification TEXT NOT NULL DEFAULT 'avoid',
    score REAL NOT NULL DEFAULT 0.0,
    relevance REAL,
    intent REAL,
    competition REAL,
    review_competition REAL,
    bsr_strength REAL,
    opportunity REAL,
    match_types TEXT NOT NULL DEFAULT '[]',
    rejection_reason TEXT NOT NULL DEFAULT '',
    origin TEXT NOT NULL DEFAULT '',
    evidence_ids TEXT NOT NULL DEFAULT '[]',
    observations TEXT NOT NULL DEFAULT '{}',
    notes TEXT NOT NULL DEFAULT '[]',
    first_seen TEXT NOT NULL,
    last_verified TEXT NOT NULL,
    raw TEXT NOT NULL DEFAULT '{}',
    phase TEXT NOT NULL DEFAULT '',
    UNIQUE (session_id, keyword_key, marketplace)
);
CREATE INDEX IF NOT EXISTS idx_ads_kw_session ON ads_keywords(session_id, status, score);

CREATE TABLE IF NOT EXISTS ads_targets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES research_sessions(id),
    kind TEXT NOT NULL,
    value TEXT NOT NULL,
    rationale TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0.0,
    evidence_ids TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    UNIQUE (session_id, kind, value)
);
CREATE INDEX IF NOT EXISTS idx_ads_targets_session ON ads_targets(session_id, kind);

CREATE TABLE IF NOT EXISTS ads_state (
    session_id TEXT PRIMARY KEY REFERENCES research_sessions(id),
    exhausted INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
"""


class Database:
    """Shared SQLite connection with WAL + durability, guarded by a lock."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    def connect(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # isolation_level=None -> autocommit mode; we manage transactions
            # explicitly in tx() so DDL and DML both participate in rollback.
            conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=10000")
            self._conn = conn
            self._migrate()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """Atomic transaction: commits on success, rolls back on error.

        sqlite3 in autocommit mode (isolation_level=None) deactivates a
        transaction on DDL/implicit commit; use in_transaction to detect.
        """
        with self._lock:
            assert self._conn is not None, "database not connected"
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                if self._conn.in_transaction:
                    self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            assert self._conn is not None, "database not connected"
            yield self._conn

    # ------------------------------------------------------------- migration
    @staticmethod
    def _rebuild_users_if_single_row(conn: sqlite3.Connection) -> None:
        """Drop the old `CHECK (id = 1)` so the second user can exist.

        SQLite cannot drop a CHECK constraint, so the table is rebuilt. The
        single existing row (the owner) is copied verbatim; `role` and
        `claimed_at` are added. Foreign keys are disabled by the caller around
        this migration, because dropping the parent table of auth_sessions
        would otherwise violate the constraint for existing sessions.
        """
        found = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'users'"
        ).fetchone()
        if found is None:
            return  # fresh database — the schema below creates it correctly
        ddl = (found["sql"] or "").replace("\n", " ")
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
        single_row_check = "CHECK (id = 1)" in ddl or "CHECK(id=1)" in ddl
        if not single_row_check and "role" in cols and "claimed_at" in cols:
            return  # already migrated
        conn.execute(
            """
            CREATE TABLE users_new (
                id INTEGER PRIMARY KEY,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT 'owner',
                created_at TEXT NOT NULL,
                claimed_at TEXT
            )
            """
        )
        role_expr = "role" if "role" in cols else "'owner'"
        claimed_expr = "claimed_at" if "claimed_at" in cols else "NULL"
        conn.execute(
            f"INSERT INTO users_new (id, username, password_hash, role, created_at, claimed_at) "
            f"SELECT id, username, password_hash, {role_expr}, created_at, {claimed_expr} FROM users"
        )
        conn.execute("DROP TABLE users")
        conn.execute("ALTER TABLE users_new RENAME TO users")

    def _migrate(self) -> None:
        # Foreign keys must be OFF while the users table is rebuilt (see
        # _rebuild_users_if_single_row). A PRAGMA inside a transaction is a
        # no-op, so it is toggled around the transaction, not inside it.
        if self._conn is not None:
            self._conn.execute("PRAGMA foreign_keys=OFF")
        try:
            with self.tx() as conn:
                # v8->v9: two users, installed together. The old single-row
                # table carried a CHECK (id = 1) that made a second account
                # impossible, so it is rebuilt before anything reads it.
                self._rebuild_users_if_single_row(conn)
                # v2->v3: add export executor columns to existing databases.
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(export_jobs)").fetchall()}
                if cols and "attempts" not in cols:
                    conn.execute("ALTER TABLE export_jobs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
                if cols and "started_at" not in cols:
                    conn.execute("ALTER TABLE export_jobs ADD COLUMN started_at TEXT")
                if cols and "finished_at" not in cols:
                    conn.execute("ALTER TABLE export_jobs ADD COLUMN finished_at TEXT")
                # v7->v8: follow-up runs record the session they continue, so the
                # dashboard can show the lineage and the brief stays auditable.
                scols = {r["name"] for r in conn.execute("PRAGMA table_info(research_sessions)").fetchall()}
                if scols and "parent_session_id" not in scols:
                    conn.execute("ALTER TABLE research_sessions ADD COLUMN parent_session_id TEXT")
                # v8->v9: every research run belongs to a user. Runs that
                # predate the second account are the owner's (id 1).
                if scols and "user_id" not in scols:
                    conn.execute(
                        "ALTER TABLE research_sessions ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1"
                    )
                # v12->v13: Amazon Ads Manager runs carry the book and the
                # owner's minimum keyword target on the session itself.
                if scols and "book_asin" not in scols:
                    conn.execute(
                        "ALTER TABLE research_sessions ADD COLUMN book_asin TEXT NOT NULL DEFAULT ''"
                    )
                if scols and "min_keywords" not in scols:
                    conn.execute(
                        "ALTER TABLE research_sessions ADD COLUMN min_keywords INTEGER NOT NULL DEFAULT 0"
                    )
                # v10->v11: conversations became first-class (a run can have many),
                # so messages carry the thread they belong to. Existing report
                # threads become one chat each, keyed by their report id.
                mcols = {r["name"] for r in conn.execute("PRAGMA table_info(report_chat_messages)").fetchall()}
                if mcols and "chat_id" not in mcols:
                    conn.execute(
                        "ALTER TABLE report_chat_messages ADD COLUMN chat_id TEXT NOT NULL DEFAULT ''"
                    )
                conn.executescript(_SCHEMA)
                if mcols:
                    conn.execute(
                        "UPDATE report_chat_messages SET chat_id = report_id WHERE chat_id = ''"
                    )
                    conn.execute(
                        "INSERT OR IGNORE INTO chats (id, session_id, report_id, title, created_at, updated_at)"
                        " SELECT report_id, session_id, report_id, '', MIN(created_at), MAX(created_at)"
                        " FROM report_chat_messages GROUP BY session_id, report_id"
                    )
                # v4->v5: prune old live-view frames for databases created earlier.
                # (New databases get the table fresh; nothing to migrate.)
                row = conn.execute("SELECT version FROM schema_version").fetchone()
                if row is None:
                    conn.execute("INSERT INTO schema_version (version) VALUES (?)", (_SCHEMA_VERSION,))
                elif row["version"] < _SCHEMA_VERSION:
                    conn.execute("UPDATE schema_version SET version = ?", (_SCHEMA_VERSION,))
                elif row["version"] > _SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Database schema version {row['version']} is newer than supported {_SCHEMA_VERSION}"
                    )
        finally:
            if self._conn is not None:
                self._conn.execute("PRAGMA foreign_keys=ON")


_db: Database | None = None


def init_db(config: Config | None = None) -> Database:
    """Create/connect the process-wide database instance."""
    global _db
    cfg = config or get_config()
    cfg.ensure_dirs()
    if _db is None:
        _db = Database(cfg.db_path)
    _db.connect()
    return _db


def get_db() -> Database:
    assert _db is not None, "database not initialized; call init_db() first"
    return _db


def atomic_write_text(path: Path, text: str) -> None:
    """Durably write text: temp file in same dir, fsync, atomic replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
