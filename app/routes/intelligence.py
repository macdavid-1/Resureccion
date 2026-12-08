"""Intelligence endpoints: evidence audit, watchlist, history, scores, critic.

The owner needs to SEE what the upgrade layer concluded, in one place:

- `GET  /api/sessions/{id}/intelligence` — the session's whole intelligence
  record: evidence-audit verdicts, the eight-dimension score comparison, the
  independent critic's challenges, dated market movements, watchlist activity,
  investigation allocation and a confidence summary.
- `GET  /api/watchlist` — the persistent watchlist across all research runs.
- `POST /api/watchlist` — put a niche on the watchlist by hand.
- `POST /api/watchlist/{id}/status` — promote, discard or resume watching.

Everything is owner-gated: the watchlist is a cross-session knowledge base, so
it belongs to the owner, not to a single run or the second account.
"""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.routes.deps import require_owner_sync, require_user_sync
from app.security import AuthError
from app.watchlist import STATUSES

router = APIRouter(prefix="/api", tags=["intelligence"])


class WatchRequest(BaseModel):
    niche: str
    marketplace: str = ""
    reason: str = ""


class WatchStatusRequest(BaseModel):
    status: str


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


def _st(request: Request) -> Any:
    return request.app.state


@router.get("/sessions/{session_id}/intelligence")
def session_intelligence(session_id: str, request: Request) -> dict[str, Any]:
    """One session's intelligence record (tenant-scoped by middleware)."""
    _auth(request)
    st = _st(request)
    if st.sessions.get(session_id) is None:
        raise HTTPException(status_code=404, detail="session not found")
    db = st.db

    evidence_audit: list[dict[str, Any]] = []
    critic: dict[str, Any] | None = None
    watch_entries: list[dict[str, Any]] = []
    watch_activity: list[dict[str, Any]] = []
    scores: list[dict[str, Any]] = []
    movements: list[dict[str, Any]] = []
    historical: list[dict[str, Any]] = []
    investigation: dict[str, Any] = {}

    # --- evidence audits (integrity assessments of kind evidence_audit) ------
    try:
        for a in st.integrity.list(session_id, kind="evidence_audit", limit=60):
            written_out = a.outcome == "pass"
            evidence_audit.append(
                {
                    "id": a.id,
                    "subject_id": a.subject_id,
                    "outcome": a.outcome,
                    "created_at": a.created_at,
                    "reason": a.reason,
                    "metrics": a.metrics,
                    "claims": (a.meta or {}).get("claims") or [],
                    "passed": written_out,
                }
            )
    except Exception:
        evidence_audit = []

    # --- the independent critic's latest review ------------------------------
    try:
        with db.read() as conn:
            row = conn.execute(
                "SELECT * FROM critic_reviews WHERE session_id = ? "
                "ORDER BY id DESC LIMIT 1",
                (session_id,),
            ).fetchone()
        if row is not None:
            critic = {
                "created_at": row["created_at"],
                "model": row["model"],
                "summary": row["summary"],
                "executed_assignments": int(row["executed"] or 0),
                "assignments": json.loads(row["assignments"] or "[]"),
                **json.loads(row["review"] or "{}"),
            }
    except Exception:
        critic = None

    # --- eight-dimension scores --------------------------------------------
    niche_by_id: dict[str, str] = {}
    try:
        for cand in st.candidates.list(session_id, limit=500):
            niche_by_id[str(cand.id)] = str(cand.niche)
    except Exception:
        niche_by_id = {}
    try:
        with db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM opportunity_scores WHERE session_id = ? "
                "ORDER BY composite DESC LIMIT 60",
                (session_id,),
            ).fetchall()
        for r in rows:
            scores.append(
                {
                    "candidate_id": r["candidate_id"],
                    "niche": niche_by_id.get(str(r["candidate_id"]), ""),
                    "composite": r["composite"],
                    "measured_share": r["measured_share"],
                    "verdict": r["verdict"],
                    "dimensions": json.loads(r["dimensions"] or "{}"),
                    "created_at": r["created_at"],
                }
            )
    except Exception:
        scores = []

    # --- watchlist: entries this session touched, plus dated activity -------
    try:
        for entry in st.watchlist.list(limit=200):
            if entry.origin_session_id != session_id:
                continue
            watch_entries.append(entry.to_dict())
        with db.read() as conn:
            rows = conn.execute(
                "SELECT r.*, w.niche FROM watchlist_reviews r "
                "JOIN watchlist w ON w.id = r.watchlist_id "
                "WHERE r.session_id = ? ORDER BY r.id DESC LIMIT 60",
                (session_id,),
            ).fetchall()
        watch_activity = [
            {
                "id": int(r["id"]),
                "watchlist_id": r["watchlist_id"],
                "niche": r["niche"],
                "reviewed_at": r["reviewed_at"],
                "verdict": r["verdict"],
                "signals": json.loads(r["signals"] or "[]"),
                "metrics": json.loads(r["metrics"] or "{}"),
            }
            for r in rows
        ]
    except Exception:
        watch_entries, watch_activity = [], []

    # --- dated market movements for this session's candidates --------------
    try:
        for cand in st.candidates.list(session_id, limit=40):
            rows = st.history.compare(
                cand.niche, marketplace=cand.marketplace,
                days=int(getattr(st.config, "history_compare_days", 120)),
            )
            for m in rows:
                item = m.to_dict()
                item["niche"] = cand.niche
                movements.append(item)
    except Exception:
        movements = []
    try:
        historical = st.history.subjects(limit=40)
    except Exception:
        historical = []

    # --- investigation allocation (latest plan) ----------------------------
    try:
        with db.read() as conn:
            row = conn.execute(
                "SELECT payload FROM checkpoints WHERE session_id = ? "
                "AND key LIKE 'investigation_plan:%' "
                "ORDER BY created_at DESC LIMIT 1",
                (session_id,),
            ).fetchone()
        if row is not None:
            payload = json.loads(row["payload"] or "{}")
            investigation = {
                "targets": payload.get("targets") or [],
                "allocation": payload.get("allocation") or {},
                "directives": payload.get("directives") or [],
                "at": payload.get("at"),
            }
    except Exception:
        investigation = {}

    # --- confidence summary -------------------------------------------------
    audits_total = len(evidence_audit)
    audits_pass = sum(1 for a in evidence_audit if a["passed"])
    avg_composite = (
        round(sum(float(s["composite"] or 0) for s in scores) / len(scores), 3)
        if scores else None
    )
    measured = (
        round(sum(float(s["measured_share"] or 0) for s in scores) / len(scores), 3)
        if scores else None
    )
    confidence = {
        "evidence_audits": audits_total,
        "evidence_audits_passed": audits_pass,
        "average_composite": avg_composite,
        "average_measured_share": measured,
        "critic_challenges": len((critic or {}).get("challenges") or []),
        "critic_verdicts": len((critic or {}).get("verdicts") or []),
        "dated_movements": len(movements),
        "watchlist_reviews": len(watch_activity),
        "scored_candidates": len(scores),
        "note": (
            "measured_share is how much of each profile rests on page captures; "
            "the rest is explicitly labelled estimate or inference"
        ),
    }
    return {
        "session_id": session_id,
        "evidence_audit": evidence_audit,
        "critic": critic,
        "scores": scores,
        "movements": movements,
        "historical": historical,
        "watchlist": {"entries": watch_entries, "activity": watch_activity},
        "investigation": investigation,
        "confidence": confidence,
    }


@router.get("/watchlist")
def list_watchlist(request: Request) -> dict[str, Any]:
    """The persistent watchlist (owner only: it spans every research run)."""
    _owner(request)
    st = _st(request)
    entries = []
    try:
        for entry in st.watchlist.list(limit=500):
            data = entry.to_dict()
            data["reviews"] = st.watchlist.reviews(entry.id, limit=20)
            entries.append(data)
    except Exception:
        entries = []
    return {"entries": entries, "count": len(entries)}


@router.post("/watchlist")
def add_watchlist(req: WatchRequest, request: Request) -> dict[str, Any]:
    _owner(request)
    niche = (req.niche or "").strip()
    if not niche:
        raise HTTPException(status_code=422, detail="niche must be non-empty")
    st = _st(request)
    entry = st.watchlist.add(
        niche,
        marketplace=req.marketplace.strip().lower(),
        reason=req.reason.strip() or "added by the owner",
        session_id="",
        revisit_days=int(getattr(st.config, "watchlist_revisit_days", 14)),
    )
    if entry is None:
        raise HTTPException(status_code=422, detail="niche could not be added")
    return {"entry": entry.to_dict()}


@router.post("/watchlist/{watchlist_id}/status")
def set_watchlist_status(
    watchlist_id: str, req: WatchStatusRequest, request: Request
) -> dict[str, Any]:
    _owner(request)
    status = (req.status or "").strip().lower()
    if status not in STATUSES:
        raise HTTPException(
            status_code=422, detail=f"status must be one of {', '.join(STATUSES)}"
        )
    st = _st(request)
    entry = st.watchlist.get_by_id(watchlist_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="watchlist entry not found")
    out = st.watchlist.record_review(
        watchlist_id,
        verdict="neutral",
        signals=[f"owner set status to {status}"],
        session_id="",
        status=status,
        revisit_days=int(getattr(st.config, "watchlist_revisit_days", 14)),
    )
    if out is None:
        raise HTTPException(status_code=404, detail="watchlist entry not found")
    return {"entry": out.entry.to_dict()}
