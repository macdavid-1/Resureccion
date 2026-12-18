"""Research session routes — the primary owner-facing API."""
from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.research_data import ResearchNoteStore
from app.routes.deps import require_user_sync
from app.security import AuthError, AuthIdentity

router = APIRouter(prefix="/api/sessions", tags=["sessions"])


def _auth(request: Request) -> AuthIdentity:
    """Any signed-in account. Cross-account access is refused in main.py's
    tenant-scope middleware (a session id from another account reads as 404).
    """
    try:
        return require_user_sync(request)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


class SendMessageRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000, description="Guidance the model must see")


class CreateSessionRequest(BaseModel):
    mode: str = Field(description="prompt | keywords | auto | ads")
    prompt: str = ""
    objective: str = ""
    marketplaces: list[str] = Field(default_factory=list)
    # Image-only sessions: the dashboard uploads reference images right after
    # creation, so it must declare intent up front or the store rejects a
    # blank 'keywords' brief before the uploads land.
    has_images: bool = False
    # Directed briefs also accept a voice note (base64 WAV/MP3). The server
    # transcribes it into the brief text before the session is created, so a
    # voice-only Directed brief is valid.
    audio_base64: str = ""
    audio_format: str = "wav"
    audio_duration_ms: int = 0
    waveform: list[float] = Field(default_factory=list)
    # Amazon Ads Manager (mode 'ads'): the book under study and the minimum
    # number of independently verified keywords.
    asin: str = Field(default="", description="Amazon book ASIN (mode 'ads')")
    min_keywords: int = Field(default=0, ge=0, description="Verified keyword minimum")


class UpdateSessionRequest(BaseModel):
    name: str | None = None
    objective: str | None = None
    progress: float | None = None


@router.get("")
async def list_sessions(request: Request, include_terminal: bool = True) -> dict:
    identity = _auth(request)
    st = request.app.state
    rows = st.sessions.list(include_terminal=include_terminal, user_id=identity.user_id)
    # Batched counters: one grouped query for the whole archive (mobile).
    counts = st.sessions.counts_many([s.id for s in rows])
    out = []
    for s in rows:
        d = s.to_dict()
        d["counts"] = counts.get(s.id)
        out.append(d)
    return {"sessions": out}


BRIEF_TRANSCRIBE_SYSTEM = (
    "You transcribe the owner's spoken research brief for an Amazon KDP market "
    "research run. Return only the transcribed words, as clear plain text. Keep "
    "every concrete detail: niche, audience, marketplaces, price points, goals "
    "and constraints. Do not answer the brief, do not add ideas and do not "
    "translate unless the owner asked. If a word is unclear, write your best "
    "accurate reading."
)


async def _transcribe_brief(st: Any, audio: bytes, fmt: str) -> str:
    """Hear a Directed-mode voice note and return its words as the brief text."""
    model = getattr(st, "chat_model", None)
    owned = None
    if model is None:
        from app.model_client import ModelClient

        # No events/thoughts store: there is no session yet, and the caller
        # must not write rows for a session id that does not exist.
        owned = ModelClient(st.config, None)
        model = owned
    try:
        reply = await model.call(
            "",
            system=BRIEF_TRANSCRIBE_SYSTEM,
            user="Transcribe this voice note into a research brief.",
            max_tokens=1200,
            temperature=0.0,
            text_mode=True,
            audio_data=audio,
            audio_format=fmt,
            reasoning_effort="low",
            label="Transcribing the directed research voice note",
        )
        return str(getattr(reply, "raw", "") or "").strip()
    finally:
        if owned is not None:
            try:
                await owned.aclose()
            except Exception:
                pass


@router.post("")
async def create_session(body: CreateSessionRequest, request: Request) -> dict:
    identity = _auth(request)
    st = request.app.state
    prompt = body.prompt
    audio: bytes | None = None
    fmt = "wav"
    transcript = ""
    if (body.audio_base64 or "").strip():
        if body.mode != "prompt":
            raise HTTPException(
                status_code=400,
                detail="a voice note is only supported for a Directed research brief",
            )
        from app.routes.misc import decode_voice_note

        audio, fmt = decode_voice_note(body.audio_base64, body.audio_format)
    if audio is not None:
        try:
            transcript = await _transcribe_brief(st, audio, fmt)
        except Exception as exc:
            raise HTTPException(
                status_code=502,
                detail=(
                    "the voice note could not be transcribed: "
                    f"{type(exc).__name__}: {exc}"
                ),
            ) from exc
        if not transcript:
            raise HTTPException(
                status_code=422,
                detail="the voice note was not understood — try again or type the brief",
            )
        typed = prompt.strip()
        prompt = f"{typed}\n\nVoice note transcript:\n{transcript}" if typed else transcript
    try:
        s = st.sessions.create(
            mode=body.mode,
            prompt=prompt,
            objective=body.objective,
            marketplaces=body.marketplaces,
            has_images=body.has_images,
            user_id=identity.user_id,
            book_asin=body.asin,
            min_keywords=body.min_keywords,
        )
        st.agent.initialize(s.id)
        st.browser.ensure(s.id)
        if audio is not None:
            # Keep the original clip with the run, and note the transcript in
            # the run's own event log.
            ext = "mp3" if fmt == "mp3" else "wav"
            artifact_id = ""
            try:
                art = st.artifacts.save_bytes(
                    s.id,
                    kind="recording",
                    filename=f"brief-voice-{uuid.uuid4().hex}.{ext}",
                    data=audio,
                    meta={"source": "directed_brief_voice_note"},
                )
                artifact_id = art.id
            except Exception:
                artifact_id = ""
            try:
                st.events.append(
                    s.id,
                    level="info",
                    actor="owner",
                    action="directed_brief_voice_note",
                    detail={
                        "transcript_chars": len(transcript),
                        "duration_ms": max(0, int(body.audio_duration_ms or 0)),
                        "artifact_id": artifact_id,
                    },
                )
            except Exception:
                pass  # the run exists; bookkeeping must not fail the request
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    data = s.to_dict()
    agent = st.agent.get(s.id)
    data["agent"] = agent.to_dict() if agent else None
    browser = st.browser.get(s.id)
    data["browser"] = browser.to_dict() if browser else None
    return {"session": data}


@router.get("/{session_id}")
async def get_session(session_id: str, request: Request) -> dict:
    _auth(request)
    st = request.app.state
    s = st.sessions.get(session_id)
    if s is None:
        raise HTTPException(status_code=404, detail="session not found")
    data = s.to_dict()
    data["counts"] = st.sessions.counts(session_id)
    agent = st.agent.get(session_id)
    data["agent"] = agent.to_dict() if agent else None
    browser = st.browser.get(session_id)
    data["browser"] = browser.to_dict() if browser else None
    # Per-run model spend — durable checkpoint written by the runner after
    # every model call; null until the first call of a run lands.
    try:
        cp = st.checkpoints.get(session_id, "model_usage")
        data["usage"] = dict(cp.payload) if cp else None
    except Exception:
        data["usage"] = None
    return {"session": data}


@router.patch("/{session_id}")
async def update_session(session_id: str, body: UpdateSessionRequest, request: Request) -> dict:
    _auth(request)
    st = request.app.state
    try:
        s = st.sessions.update(
            session_id,
            name=body.name,
            objective=body.objective,
            progress=body.progress,
        )
    except Exception as exc:
        raise HTTPException(status_code=404 if "not found" in str(exc) else 400, detail=str(exc)) from exc
    return {"session": s.to_dict()}


@router.post("/{session_id}/start")
async def start_session(session_id: str, request: Request) -> dict:
    _auth(request)
    st = request.app.state
    try:
        s = st.sessions.require(session_id)
        if s.status in ("completed", "failed", "cancelled"):
            raise ValueError(f"cannot start session in status {s.status!r}")
        s = st.sessions.update(session_id, status="queued", error=None)
        st.jobs.create_job(session_id, kind="research_run", payload={})
        st.runners.start(session_id)
    except Exception as exc:
        raise HTTPException(
            status_code=404 if "not found" in str(exc) else 400, detail=str(exc)
        ) from exc
    return {"session": s.to_dict()}


@router.post("/{session_id}/pause")
async def pause_session(session_id: str, request: Request) -> dict:
    _auth(request)
    st = request.app.state
    try:
        s = st.sessions.require(session_id)
        if s.status != "running":
            raise ValueError("only running sessions can be paused")
        # Cooperative pause: the live runner checkpoints and stops at the next
        # safe boundary (never mid-page, never mid-write).
        runner = st.runners._runners.get(session_id)
        if runner is not None:
            runner.request_pause()
        st.autonomy.mark(session_id, "paused", detail={"note": "owner requested pause"})
        s = st.sessions.update(session_id, status="paused")
    except Exception as exc:
        raise HTTPException(
            status_code=404 if "not found" in str(exc) else 400, detail=str(exc)
        ) from exc
    return {"session": s.to_dict()}


@router.post("/{session_id}/resume")
async def resume_session(session_id: str, request: Request) -> dict:
    _auth(request)
    st = request.app.state
    try:
        s = st.sessions.require(session_id)
        # Failed sessions are resumable too: the runner replays from the
        # durable checkpoint cursor, so a promising research that died
        # mid-run continues where it stopped instead of being lost.
        if s.status not in ("interrupted", "paused", "failed"):
            raise ValueError(f"cannot resume session in status {s.status!r}")
        st.sessions.bump_resume(session_id)
        s = st.sessions.update(session_id, status="queued", error=None)
        st.jobs.create_job(session_id, kind="research_resume", payload={})
        st.autonomy.mark(session_id, "queued", detail={"note": "owner resumed"})
        st.runners.start(session_id)
    except Exception as exc:
        raise HTTPException(
            status_code=404 if "not found" in str(exc) else 400, detail=str(exc)
        ) from exc
    return {"session": s.to_dict()}


@router.post("/{session_id}/cancel")
async def cancel_session(session_id: str, request: Request) -> dict:
    _auth(request)
    st = request.app.state
    try:
        s = st.sessions.require(session_id)
        if s.status in ("completed", "cancelled"):
            raise ValueError(f"cannot cancel session in status {s.status!r}")
        for job in st.jobs.active_jobs(session_id):
            st.jobs.cancel_job(session_id, job.id)
        st.runners.cancel(session_id)  # asks live runner to stop; durable state already committed
        st.autonomy.mark(session_id, "cancelled", detail={"note": "owner cancelled"})
        s = st.sessions.update(session_id, status="cancelled")
        st.live_view.clear(session_id)
    except Exception as exc:
        raise HTTPException(
            status_code=404 if "not found" in str(exc) else 400, detail=str(exc)
        ) from exc
    return {"session": s.to_dict()}


@router.post("/{session_id}/messages")
async def send_message(session_id: str, body: SendMessageRequest, request: Request) -> dict:
    """Owner→agent mid-research message.

    Durable and non-interrupting: the note is persisted immediately and the
    live runner (if any) sees it on its next iteration via the prompt;
    research never pauses or restarts. Once consumed it stays in the
    session's guidance journal for every later model call — no context loss.
    """
    _auth(request)
    st = request.app.state
    if st.sessions.get(session_id) is None:
        raise HTTPException(status_code=404, detail="session not found")
    text = body.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="message text must not be empty")
    try:
        m = st.owner_messages.post(session_id, text)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    st.events.append(
        session_id, level="info", actor="owner", action="owner_message_sent",
        detail={"id": m.id, "text": m.text[:300]},
    )
    return {"message": m.to_dict()}


@router.get("/{session_id}/messages")
async def list_messages(session_id: str, request: Request) -> dict:
    """The durable owner-guidance journal (delivered + pending)."""
    _auth(request)
    st = request.app.state
    if st.sessions.get(session_id) is None:
        raise HTTPException(status_code=404, detail="session not found")
    msgs = st.owner_messages.journal(session_id)
    return {"messages": [m.to_dict() for m in msgs]}


@router.get("/{session_id}/jobs")
async def list_jobs(session_id: str, request: Request, status: str | None = None) -> dict:
    _auth(request)
    st = request.app.state
    try:
        st.sessions.require(session_id)
        jobs = st.jobs.list_jobs(session_id, status=status)
    except Exception as exc:
        raise HTTPException(
            status_code=404 if "not found" in str(exc) else 400, detail=str(exc)
        ) from exc
    return {"jobs": [j.to_dict() for j in jobs]}


@router.get("/{session_id}/observations")
async def list_observations(session_id: str, request: Request, limit: int = 100, offset: int = 0) -> dict:
    _auth(request)
    st = request.app.state
    if st.sessions.get(session_id) is None:
        raise HTTPException(status_code=404, detail="session not found")
    obs = st.observations.list(session_id, limit=min(limit, 500), offset=max(0, offset))
    return {"observations": [o.to_dict() for o in obs]}


@router.get("/{session_id}/candidates")
async def list_candidates(session_id: str, request: Request, status: str | None = None) -> dict:
    _auth(request)
    st = request.app.state
    if st.sessions.get(session_id) is None:
        raise HTTPException(status_code=404, detail="session not found")
    try:
        cands = st.candidates.list(session_id, status=status)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"candidates": [c.to_dict() for c in cands]}


@router.get("/{session_id}/opportunities")
async def list_opportunities(session_id: str, request: Request) -> dict:
    _auth(request)
    st = request.app.state
    if st.sessions.get(session_id) is None:
        raise HTTPException(status_code=404, detail="session not found")
    opps = st.opportunities.list(session_id)
    return {"opportunities": [o.to_dict() for o in opps]}


class FollowUpRequest(BaseModel):
    """Everything the owner may (but need not) add to a continuation run.

    All three inputs are optional on purpose: "continue where it left off" is a
    valid request with no new instructions at all. Images are uploaded through
    the ordinary uploads endpoint right after creation (as a new session does).
    """

    prompt: str = Field(default="", max_length=8000, description="New instructions (optional)")
    objective: str = Field(default="", max_length=2000)
    marketplaces: list[str] = Field(default_factory=list)
    has_images: bool = False


def _adjacent_rows(st: Any, session_id: str) -> list[dict]:
    for rep in st.reports.list(session_id):
        try:
            model = st.reports.read_model_json(rep)
        except Exception:
            model = None
        if isinstance(model, dict) and model.get("adjacent_ledger"):
            return [r for r in model["adjacent_ledger"] if isinstance(r, dict)][:60]
    return []


@router.get("/{session_id}/continuation")
async def continuation_preview(session_id: str, request: Request) -> dict:
    """What the follow-up dialog will carry over (so the owner sees the scope)."""
    _auth(request)
    st = request.app.state
    if st.sessions.get(session_id) is None:
        raise HTTPException(status_code=404, detail="session not found")
    from app.continuation_build import (
        brief_digest,
        build_continuation_brief,
        load_adjacent_rows,
    )

    try:
        brief = build_continuation_brief(
            session_id,
            sessions=st.sessions,
            candidates=st.candidates,
            opportunities=st.opportunities,
            verifications=st.verifications,
            notes=ResearchNoteStore(st.db),
            browser_evidence=st.browser_evidence,
            reports=st.reports,
            trace=st.trace,
            thoughts=st.thoughts,
            owner_messages=st.owner_messages,
            memory=getattr(st, "research_memory", None),
            adjacent_rows=load_adjacent_rows(st.reports, session_id),
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"digest": brief_digest(brief), "counts": brief.to_dict()["counts"],
            "open_threads": brief.open_threads[:20],
            "memory_entries": len(brief.memory),
            "marketplaces": brief.marketplaces}


@router.post("/{session_id}/follow-up")
async def start_follow_up(
    session_id: str, body: FollowUpRequest, request: Request
) -> dict:
    """Create the next run FROM this one: full context, optional new input.

    The new session's brief is the parent's whole record (report, verified and
    rejected candidates, measured keywords/categories/competitors, its notes,
    reasoning excerpts and operational trace, plus the unfunded adjacency),
    followed by the owner's new instructions when they gave any. No
    instructions is a valid request: the run continues from the open threads.
    """
    _auth(request)
    st = request.app.state
    parent = st.sessions.get(session_id)
    if parent is None:
        raise HTTPException(status_code=404, detail="session not found")
    from app.continuation_build import (
        brief_digest,
        build_continuation_brief,
        load_adjacent_rows,
        seed_candidate_ledger,
        seed_memory,
    )

    try:
        brief = build_continuation_brief(
            session_id,
            sessions=st.sessions,
            candidates=st.candidates,
            opportunities=st.opportunities,
            verifications=st.verifications,
            notes=ResearchNoteStore(st.db),
            browser_evidence=st.browser_evidence,
            reports=st.reports,
            trace=st.trace,
            thoughts=st.thoughts,
            owner_messages=st.owner_messages,
            memory=getattr(st, "research_memory", None),
            adjacent_rows=load_adjacent_rows(st.reports, session_id),
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    instructions = (body.prompt or "").strip()
    prompt = brief.render(instructions)
    objective = (body.objective or "").strip() or (
        f"Continuation of {parent.name}"
        + (f": {parent.objective}" if parent.objective else "")
    )
    marketplaces = list(body.marketplaces or parent.marketplaces or [])
    # A continuation is always a `prompt` run: the record IS its brief, and
    # `auto` forbids prompt text while `keywords` would misdescribe it.
    try:
        session = st.sessions.create(
            mode="prompt",
            prompt=prompt,
            objective=objective,
            marketplaces=marketplaces,
            has_images=bool(body.has_images),
            name=f"Follow-up — {parent.name}"[:120],
            parent_session_id=session_id,
            # A follow-up belongs to the account that owns the parent run.
            user_id=parent.user_id,
        )
        st.agent.initialize(session.id)
        st.browser.ensure(session.id)
        # The previous run's live candidates become this run's own ledger, so
        # the rest of the machinery (digests, headroom, adjacency, synthesis
        # links) continues the investigation instead of seeing an empty one.
        try:
            seeded = seed_candidate_ledger(
                session_id, session.id, candidates=st.candidates
            )
        except Exception as exc:
            seeded = []
            st.errors.record(
                session.id, scope="continuation", severity="warning",
                message=f"candidate ledger not seeded: {type(exc).__name__}: {exc}"[:300],
                recoverable=True,
            )
        if seeded:
            st.trace.record(
                session.id, "candidate",
                f"Inherited {len(seeded)} candidate(s) from the earlier run: "
                + "; ".join(s["niche"][:60] for s in seeded[:6]),
            )
        # The previous run's own memory becomes this run's first entries —
        # uncapped, verbatim, oldest first (app.research_memory).
        try:
            inherited = seed_memory(
                session_id, session.id,
                memory=getattr(st, "research_memory", None),
            )
        except Exception as exc:
            inherited = []
            st.errors.record(
                session.id, scope="continuation", severity="warning",
                message=f"memory not inherited: {type(exc).__name__}: {exc}"[:300],
                recoverable=True,
            )
        if inherited:
            st.trace.record(
                session.id, "discovery",
                f"Inherited {len(inherited)} memory entr(ies) from the earlier "
                f"run ({sum(i['chars'] for i in inherited):,} chars) — re-read "
                "in full on every step",
            )
        st.checkpoints.save(
            session.id, "continuation:parent",
            {
                "parent_session_id": session_id,
                "instructions": instructions,
                "record": brief.to_dict(),
                "seeded_candidates": seeded,
                "seeded_memory": inherited,
            },
        )
        st.trace.record(
            session.id, "owner",
            f"Continuing the research from “{parent.name}” with its full record "
            f"({brief_digest(brief)})",
        )
        st.events.append(
            session.id, level="info", actor="owner", action="follow_up_started",
            detail={
                "parent_session_id": session_id,
                "with_instructions": bool(instructions),
                "with_images": bool(body.has_images),
                "carried": brief_digest(brief),
            },
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    data = session.to_dict()
    agent = st.agent.get(session.id)
    data["agent"] = agent.to_dict() if agent else None
    browser = st.browser.get(session.id)
    data["browser"] = browser.to_dict() if browser else None
    return {"session": data, "digest": brief_digest(brief)}


@router.get("/{session_id}/adjacent")
async def adjacent_ledger(session_id: str, request: Request) -> dict:
    """The report's "adjacent opportunities not yet researched" ledger.

    Surviving-but-unfunded candidates, measured adjacency neighbours and the
    capacity backlog, read from the persisted structured report model. The
    dashboard uses it for the one-click follow-up: each row seeds the next
    run through the existing `keywords` mode (no new session plumbing).
    """
    _auth(request)
    st = request.app.state
    if st.sessions.get(session_id) is None:
        raise HTTPException(status_code=404, detail="session not found")
    rows = _adjacent_rows(st, session_id)
    latest = st.reports.latest(session_id)
    return {"ledger": rows, "report_id": latest.id if latest else None}


@router.get("/{session_id}/verifications")
async def list_verifications(session_id: str, request: Request) -> dict:
    _auth(request)
    st = request.app.state
    if st.sessions.get(session_id) is None:
        raise HTTPException(status_code=404, detail="session not found")
    vers = st.verifications.list(session_id)
    return {"verifications": [v.to_dict() for v in vers]}


@router.get("/{session_id}/checkpoints")
async def list_checkpoints(session_id: str, request: Request) -> dict:
    _auth(request)
    st = request.app.state
    if st.sessions.get(session_id) is None:
        raise HTTPException(status_code=404, detail="session not found")
    cps = st.checkpoints.list(session_id)
    return {"checkpoints": [c.to_dict() for c in cps]}


@router.get("/{session_id}/errors")
async def list_errors(session_id: str, request: Request) -> dict:
    _auth(request)
    st = request.app.state
    if st.sessions.get(session_id) is None:
        raise HTTPException(status_code=404, detail="session not found")
    return {"errors": st.errors.unresolved(session_id)}
