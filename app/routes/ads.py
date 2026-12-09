"""Amazon Ads Manager API — the fourth mode's results surface.

- `GET /api/sessions/{id}/ads`          the whole ads record: book profile,
  ranked keywords by opportunity class, exact/phrase/broad match lists, copy
  blocks, competitor ASINs, categories, negative keywords, the honest
  shortfall statement and the verification measurements behind every row.
- `GET /api/sessions/{id}/ads/plan.md`   the same plan as a plain-text file.
- `POST /api/sessions/{id}/ads/targets`  owner-added advertising target.
- `POST /api/sessions/{id}/ads/exhausted` the owner can mark discovery
  exhausted (the model can do the same in its own reply).

Reads are tenant-scoped by the session id (the same middleware as every other
session route); writes are owner-gated.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from app.ads_manager import TARGET_KINDS, AdsStore
from app.routes.deps import require_owner_sync, require_user_sync
from app.security import AuthError

router = APIRouter(prefix="/api/sessions/{session_id}/ads", tags=["ads"])


def _auth(request: Request) -> None:
    try:
        require_user_sync(request)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


def _owner(request: Request) -> None:
    try:
        require_owner_sync(request)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


def _store(request: Request) -> AdsStore:
    st = request.app.state
    store = getattr(st, "ads", None)
    if store is None:  # a store is always wired at boot; never 500 the page
        store = AdsStore(st.db)
    return store


def _session_or_404(request: Request, session_id: str) -> Any:
    session = request.app.state.sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="session not found")
    return session


class TargetRequest(BaseModel):
    kind: str = Field(description="competitor_asin | category | negative_keyword")
    value: str = Field(min_length=1, max_length=400)
    rationale: str = ""
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)


class ExhaustedRequest(BaseModel):
    note: str = ""
    exhausted: bool = True


@router.get("")
def ads_report(session_id: str, request: Request) -> dict[str, Any]:
    _auth(request)
    session = _session_or_404(request, session_id)
    store = _store(request)
    data = store.report(
        session_id, asin=getattr(session, "book_asin", "") or "",
        minimum=int(getattr(session, "min_keywords", 0) or 0),
    )
    data["session"] = {
        "id": session.id,
        "mode": session.mode,
        "status": session.status,
        "asin": getattr(session, "book_asin", "") or "",
        "min_keywords": int(getattr(session, "min_keywords", 0) or 0),
    }
    return data


@router.get("/plan.md", response_class=PlainTextResponse)
def ads_plan(session_id: str, request: Request) -> PlainTextResponse:
    _auth(request)
    session = _session_or_404(request, session_id)
    text = _store(request).markdown(
        session_id, asin=getattr(session, "book_asin", "") or "",
        minimum=int(getattr(session, "min_keywords", 0) or 0),
    )
    filename = f"amazon-ads-{getattr(session, 'book_asin', '') or session_id}.md"
    return PlainTextResponse(
        text,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/targets")
def add_target(session_id: str, body: TargetRequest, request: Request) -> dict[str, Any]:
    _owner(request)
    _session_or_404(request, session_id)
    kind = (body.kind or "").strip().lower()
    if kind not in TARGET_KINDS:
        raise HTTPException(
            status_code=422, detail=f"kind must be one of {', '.join(TARGET_KINDS)}"
        )
    target = _store(request).record_target(
        session_id, kind=kind, value=body.value,
        rationale=body.rationale, confidence=body.confidence,
        # The owner states it, so an un-cited target is allowed — it is
        # labelled by its empty evidence list rather than silently trusted.
        verify_evidence=False,
    )
    if target is None:
        raise HTTPException(status_code=422, detail="target could not be recorded")
    return {"target": target.to_dict()}


@router.post("/exhausted")
def set_exhausted(session_id: str, body: ExhaustedRequest, request: Request) -> dict[str, Any]:
    _owner(request)
    _session_or_404(request, session_id)
    state = _store(request).set_exhausted(
        session_id, body.note.strip(), exhausted=bool(body.exhausted)
    )
    return {"state": state}
