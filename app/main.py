"""FastAPI application factory and wiring."""
from __future__ import annotations

import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from app.ads_manager import AdsStore
from app.agent import AgentStateStore
from app.amazon_auth import AmazonAuthManager
from app.artifacts import ArtifactStore
from app.autonomy import AutonomySupervisor, resume_auth_paused_sessions
from app.backup import BackupManager
from app.book_scout import BookScoutManager
from app.browser import BrowserRegistry
from app.browser_manager import BrowserManager
from app.browser_store import (
    BrowserAuthStore,
    BrowserEvidenceStore,
    ExtensionStore,
    LoginWindowStore,
)
from app.claims import ClaimStore
from app.config import get_config
from app.db import init_db
from app.events import EventLog
from app.exports import ExportManager
from app.integrity import IntegrityAssessmentStore
from app.interactive import InteractiveSessionManager
from app.market_history import HistoryStore
from app.jobs import JobOrchestrator
from app.kdspy import KDSpyManager
from app.live_view import LiveViewStore
from app.methodology import Methodology
from app.owner_messages import OwnerMessageStore
from app.recording import SessionRecorder
from app.recovery import CheckpointStore, ErrorStateStore, RecoveryManager
from app.relay import RelayHub
from app.suggestion_expander import SuggestionExpanderManager
from app.reports import ReportStore
from app.research_data import (
    CandidateStore,
    EvidenceStore,
    ObservationStore,
    OpportunityStore,
    ResearchNoteStore,
    VerificationStore,
)
from app.research_memory import ResearchMemoryStore
from app.routes import ads as ads_routes
from app.routes import auth as auth_routes
from app.routes import browser as browser_routes
from app.routes import intelligence as intelligence_routes
from app.routes import misc as misc_routes
from app.routes import monitoring as monitoring_routes
from app.routes import owner as owner_routes
from app.routes import relay as relay_routes
from app.routes import sessions as session_routes
from app.runner_registry import RunnerRegistry
from app.security import AuthError, AuthService
from app.sessions import SessionStore
from app.static_cache import index_response
from app.thoughts import ThoughtStore
from app.trace import ActivityTrace
from app.uploads import UploadStore
from app.watchlist import WatchlistStore

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

# User agents that are unambiguously AI crawlers / automation. The wall below
# answers them with a hard error; a human browser never sends any of these, so
# interactive use is untouched. Deliberately NOT a generic "bot" match: search
# engine crawlers, link previews and uptime monitors keep working.
_AI_CRAWLER_TOKENS = (
    "gptbot",
    "oai-searchbot",
    "chatgpt-user",
    "claudebot",
    "claude-web",
    "anthropic-ai",
    "claude-searchbot",
    "perplexitybot",
    "perplexity-user",
    "ccbot",
    "google-extended",
    "bytespider",
    "applebot-extended",
    "meta-externalagent",
    "meta-externalfetcher",
    "facebookbot",
    "amazonbot",
    "cohere-ai",
    "diffbot",
    "youbot",
    "timpibot",
    "omgili",
    "imagesiftbot",
    "scrapy",
    "headlesschrome",
    "puppeteer",
    "playwright",
    "selenium",
)


def _is_ai_crawler(request: Request) -> bool:
    ua = (request.headers.get("user-agent") or "").strip().lower()
    if not ua:
        return False
    return any(token in ua for token in _AI_CRAWLER_TOKENS)


# A research session id is a uuid4 hex (`SessionStore.create`). Only paths
# that name a specific session are tenant-scoped; the collection routes are
# already filtered by account in their handlers.
_SESSION_ID_PATH = re.compile(r"^/api/sessions/([0-9a-fA-F]{16,64})(?:/|$)")


def create_app() -> FastAPI:
    config = get_config()
    config.ensure_dirs()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Boot: DB, stores, single-user, crash recovery.
        db = init_db(config)
        app.state.db = db
        app.state.config = config
        app.state.events = EventLog(db)
        app.state.sessions = SessionStore(db, config)
        app.state.agent = AgentStateStore(db, app.state.events)
        app.state.jobs = JobOrchestrator(db, config, app.state.sessions, app.state.events, _errors := ErrorStateStore(db))
        app.state.errors = _errors
        app.state.checkpoints = CheckpointStore(db)
        app.state.owner_messages = OwnerMessageStore(db)
        app.state.research_memory = ResearchMemoryStore(db)
        app.state.browser = BrowserRegistry(db, app.state.sessions)
        app.state.observations = ObservationStore(db)
        # The model's own run notes: read by the report chat, so a question can
        # be answered from what the analyst actually recorded mid-run.
        app.state.notes = ResearchNoteStore(db)
        app.state.evidence = EvidenceStore(db)
        app.state.candidates = CandidateStore(db)
        app.state.verifications = VerificationStore(db)
        app.state.opportunities = OpportunityStore(db)
        app.state.claims = ClaimStore(db)
        app.state.integrity = IntegrityAssessmentStore(db)
        # Intelligence upgrade: dated market history and the persistent
        # watchlist, shared across every research run of this owner.
        app.state.history = HistoryStore(db)
        app.state.watchlist = WatchlistStore(db)
        # Amazon Ads Manager (the fourth mode): the book profile, keyword
        # ledger, advertising targets and minimum enforcement state.
        app.state.ads = AdsStore(db)
        app.state.artifacts = ArtifactStore(db, config)
        app.state.uploads = UploadStore(db, config)
        app.state.reports = ReportStore(db, config)
        app.state.exports = ExportManager(
            db,
            config,
            app.state.reports,
            app.state.candidates,
            app.state.opportunities,
            observations=app.state.observations,
            evidence=app.state.evidence,
            events=app.state.events,
            checkpoints=app.state.checkpoints,
        )

        # --- browser infrastructure (Camoufox + Playwright) ------------------
        app.state.browser_auth = BrowserAuthStore(db)
        app.state.extension_states = ExtensionStore(db)
        app.state.login_windows = LoginWindowStore(db)
        app.state.browser_evidence = BrowserEvidenceStore(db)
        app.state.kdspy = KDSpyManager(config, app.state.extension_states)
        # Scrivy Book Scout: the add-on that puts each search result's BSR on
        # the page, so a search capture carries ranks without one page per book.
        app.state.book_scout = BookScoutManager(config, app.state.extension_states)
        # AMZ Suggestion Expander: the official Chrome extension sideloaded
        # into Firefox, hardcoded (no login) and bundled, installed on boot so
        # Amazon autocomplete captures include its expanded columns.
        app.state.suggestion_expander = SuggestionExpanderManager(
            config, app.state.extension_states
        )
        app.state.suggestion_expander.ensure_installed()
        app.state.browser_manager = BrowserManager(
            config,
            app.state.kdspy,
            app.state.browser_evidence,
            book_scout=app.state.book_scout,
            suggestion_expander=app.state.suggestion_expander,
        )
        # User 1's OWN browser: a second persistent Camoufox profile that
        # shares no cookies, sessions or KDSpy license with the owner's. It
        # launches lazily, only when the owner opens the KDSpy Pro sign-in,
        # so the second browser costs nothing while it is unused.
        app.state.user1_browser = BrowserManager(
            config,
            None,
            app.state.browser_evidence,
            profile=config.user1_browser_profile,
        )
        app.state.user1_interactive = InteractiveSessionManager(
            config,
            app.state.user1_browser,
            app.state.login_windows,
            profile=config.user1_browser_profile,
        )
        app.state.amazon_auth = AmazonAuthManager(
            config, app.state.browser_manager, app.state.browser_auth, app.state.login_windows
        )
        app.state.interactive = InteractiveSessionManager(
            config, app.state.browser_manager, app.state.login_windows
        )
        # The interactive session itself flips the durable Amazon auth state
        # the moment a sign-in visibly succeeds (attention chip → ready).
        app.state.interactive.amazon_auth = app.state.amazon_auth
        app.state.kdspy.validate_installation()  # record pre-launch state
        app.state.kdspy.firefox_addon_state()  # record Firefox add-on pre-launch state
        # Book Scout ships with the app (vendor/scrivy-book-scout.xpi): install
        # it from the bundled, AMO-signed package on first boot so the add-on
        # needs no account, no download and no owner step. A no-op once present.
        app.state.book_scout.ensure_installed()
        app.state.book_scout.firefox_addon_state()  # record Book Scout state
        app.state.login_windows.expire_stale()

        # --- owner-device egress relay ("phone IP" mode) ---------------------
        app.state.relay = RelayHub(config)
        if config.relay_enabled:
            try:
                relay_status = await app.state.relay.start()
                print(f"[relay] active — shim at {relay_status.get('shim')}", flush=True)
            except Exception as exc:
                print(f"[relay] start failed: {exc}", flush=True)

        # --- incognito research browser --------------------------------------
        # Every research action (except read_reviews review mining) runs here:
        # a disposable Camoufox profile, fresh per launch and deleted on close.
        # The persistent manager above stays for sign-in/auth and review mining.
        app.state.research_browser = BrowserManager(
            config,
            app.state.kdspy,
            app.state.browser_evidence,
            relay=app.state.relay,
            book_scout=app.state.book_scout,
            suggestion_expander=app.state.suggestion_expander,
            incognito=True,
        )

        # --- research executor (methodology + model + browser actions) ------
        app.state.methodology = Methodology(config)
        app.state.trace = ActivityTrace(db)
        # Owner-only live chain of thought. A process that died mid-call
        # leaves rows still marked streaming: keep their flushed detail, but
        # stop claiming the call is live.
        app.state.thoughts = ThoughtStore(db)
        app.state.thoughts.recover_stale()
        app.state.live_view = LiveViewStore(db)
        app.state.autonomy = AutonomySupervisor(
            db,
            config,
            sessions=app.state.sessions,
            events=app.state.events,
            errors=app.state.errors,
            checkpoints=app.state.checkpoints,
        )
        app.state.runners = RunnerRegistry(
            db,
            config,
            sessions=app.state.sessions,
            events=app.state.events,
            errors=app.state.errors,
            state=app.state,
        )
        # A completed sign-in resumes research that paused waiting for it:
        # the owner signed in precisely because the session stopped.
        app.state.browser_auth.on_confirmed = (
            lambda: resume_auth_paused_sessions(app.state)
        )
        # Mini sessions: focused live work started from a report conversation.
        # Not bound by the methodology; they share the browser and the record.
        from app.mini_session import MiniSessionService

        app.state.mini_sessions = MiniSessionService(app.state)
        try:
            interrupted_minis = app.state.mini_sessions.store.reconcile_on_boot()
            if interrupted_minis:
                print(f"[mini] {interrupted_minis} mini session(s) marked interrupted", flush=True)
        except Exception as exc:
            print(f"[mini] boot reconcile failed: {exc}", flush=True)

        app.state.recorder = SessionRecorder(
            db,
            config,
            live_view=app.state.live_view,
            artifacts=app.state.artifacts,
            trace=app.state.trace,
            browser_manager=getattr(app.state, "research_browser", None)
            or app.state.browser_manager,
        )

        app.state.auth = AuthService(db, config)
        # Seed BOTH accounts only when owner credentials are configured. In
        # dev/preview without OWNER_PASSWORD_HASH the app still boots (login is
        # impossible, so nothing is exposed); production must set the env or
        # login fails. User 1 is installed with no password: their first
        # sign-in claims it.
        if config.owner_password_hash:
            app.state.auth.ensure_user()
        app.state.jobs.reconcile_on_boot()
        app.state.exports.requeue_interrupted()
        recovered = RecoveryManager(db, app.state.sessions, app.state.checkpoints, app.state.errors).recover_all()
        if recovered:
            for sid in recovered:
                app.state.events.append(
                    sid, level="warn", actor="system", action="session_recovered_after_restart", detail={}
                )
        # Autonomy: recover durable jobs after restart and auto-resume the
        # sessions that have a safe checkpoint — the owner need not be online.
        try:
            autonomy_counts = app.state.autonomy.recover_on_boot()
            resumed = app.state.autonomy.auto_resume_recovered(app.state.runners)
            if autonomy_counts.get("resumed") or resumed:
                print(
                    f"[autonomy] boot recovery {autonomy_counts}; auto-resumed {resumed}",
                    flush=True,
                )
        except Exception as exc:
            print(f"[autonomy] boot recovery error: {exc}", flush=True)
        # Recordings interrupted by a restart are finalized from the frames
        # already on disk — hours of footage are never silently lost.
        try:
            rec_recovered = app.state.recorder.recover_on_boot()
            if rec_recovered:
                print(f"[recording] recovered {len(rec_recovered)} interrupted recording(s)", flush=True)
        except Exception as exc:
            print(f"[recording] boot recovery error: {exc}", flush=True)
        # Automatic DB snapshots (VACUUM INTO, verified + pruned). Started
        # after boot recovery so startup IO stays focused on recovery; fails
        # loud in logs but never blocks boot or research.
        app.state.backups = BackupManager(db, config)
        app.state.backups.start()
        yield
        try:
            await app.state.backups.stop()
        except Exception:
            pass
        try:
            if getattr(app.state, "relay", None):
                await app.state.relay.stop()
        except Exception:
            pass
        try:
            await app.state.research_browser.shutdown()
        except Exception:
            pass
        await app.state.browser_manager.shutdown()
        try:
            await app.state.user1_browser.shutdown()
        except Exception:
            pass
        db.close()

    app = FastAPI(title="Resurrección", version="0.3.0", lifespan=lifespan)

    app.include_router(auth_routes.router)
    app.include_router(session_routes.router)
    app.include_router(misc_routes.router)
    app.include_router(browser_routes.router)
    app.include_router(monitoring_routes.router)
    app.include_router(relay_routes.router)
    app.include_router(owner_routes.router)
    app.include_router(intelligence_routes.router)
    app.include_router(ads_routes.router)

    @app.exception_handler(AuthError)
    async def auth_error_handler(_: Request, exc: AuthError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content={"detail": str(exc)})

    @app.get("/api/health")
    async def health() -> dict:
        return {"ok": True}

    if STATIC_DIR.is_dir():
        app.mount(
            "/static",
            StaticFiles(directory=str(STATIC_DIR)),
            name="static",
        )

        @app.middleware("http")
        async def _static_cache_policy(request: Request, call_next):
            """Attach cache policy to /static responses (StaticFiles bypasses routes)."""
            response = await call_next(request)
            if request.url.path.startswith("/static/"):
                response.headers.setdefault(
                    "Cache-Control",
                    "public, max-age=31536000, immutable"
                    if request.url.query.startswith("v=")
                    else "no-cache",
                )
            return response

        @app.get("/")
        async def index() -> FileResponse:
            return index_response(STATIC_DIR)

        @app.get("/manifest.webmanifest", include_in_schema=False)
        async def web_manifest() -> FileResponse:
            """PWA manifest: without it Chrome opens the installed app inside a
            browser tab with its URL bar on top."""
            return FileResponse(
                STATIC_DIR / "manifest.webmanifest",
                media_type="application/manifest+json",
                headers={"Cache-Control": "no-cache"},
            )

        @app.get("/sw.js", include_in_schema=False)
        async def service_worker() -> FileResponse:
            return FileResponse(
                STATIC_DIR / "sw.js",
                media_type="application/javascript",
                headers={"Cache-Control": "no-cache"},
            )

    @app.get("/robots.txt", include_in_schema=False)
    async def robots() -> PlainTextResponse:
        """Crawlers are not welcome: every path is off limits."""
        return PlainTextResponse(
            "User-agent: *\nDisallow: /\n",
            headers={"X-Robots-Tag": "noai, noindex, nofollow"},
        )

    @app.middleware("http")
    async def _tenant_scope(request: Request, call_next):
        """A session id from another account reads as 404, not as data.

        Anyone may read anything they own; the owner may read every run (that
        is the monitoring surface). User 1 may never reach the owner's runs.
        """
        match = _SESSION_ID_PATH.match(request.url.path)
        if match and hasattr(request.app.state, "sessions"):
            from app.routes.deps import current_identity

            identity = current_identity(request)
            if identity is not None and not identity.is_owner:
                session = request.app.state.sessions.get(match.group(1))
                if session is None or int(session.user_id) != int(identity.user_id):
                    return JSONResponse(
                        status_code=404, content={"detail": "session not found"}
                    )
        return await call_next(request)

    @app.middleware("http")
    async def _ai_crawler_wall(request: Request, call_next):
        """AI crawlers always get an error; human interaction is untouched.

        Matching is by known crawler user agent only. A normal browser, a
        phone, a link preview or an uptime monitor sends none of these, so
        nothing a person does can ever meet this wall.
        """
        if config.block_ai_crawlers and _is_ai_crawler(request):
            return JSONResponse(
                status_code=403,
                content={
                    "detail": "Automated crawling is not permitted for this site."
                },
                headers={
                    "X-Robots-Tag": "noai, noindex, nofollow",
                    "Cache-Control": "no-store",
                },
            )
        return await call_next(request)

    return app


app = create_app()
