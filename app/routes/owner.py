"""Owner-only monitoring of the second account ("User 1").

The owner can audit every run User 1 has made, invisibly to User 1: the
initial prompt (or the mode for an autonomous run), the run's status and
timing, its token spend, its reports, and how many runs happened between any
two dates. Nothing here is exposed to the User 1 account — every endpoint is
behind `require_owner_sync` (owner role only).
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from app.routes.deps import require_owner_sync
from app.security import AuthError

router = APIRouter(prefix="/api/owner", tags=["owner"])


def _auth(request: Request) -> Any:
    try:
        return require_owner_sync(request)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


def _date(value: str | None, field: str) -> str | None:
    """Validate a YYYY-MM-DD bound. Empty means unbounded."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(
            status_code=400, detail=f"{field} must be a date (YYYY-MM-DD)"
        ) from None
    return text


@router.get("/users")
async def list_users(request: Request) -> dict:
    """Both accounts, with their run counts (owner only)."""
    _auth(request)
    st = request.app.state
    with st.db.read() as conn:
        rows = conn.execute(
            "SELECT id, username, role, created_at, claimed_at FROM users ORDER BY id"
        ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        data = dict(row)
        data["run_count"] = len(st.sessions.list(user_id=int(row["id"])))
        out.append(data)
    return {"users": out}


def _run_row(request: Request, session: Any) -> dict[str, Any]:
    """One run's audit row: prompt/mode, spend, counts, reports."""
    st = request.app.state
    data = session.to_dict()
    usage: dict[str, Any] | None = None
    try:
        cp = st.checkpoints.get(session.id, "model_usage")
        usage = dict(cp.payload) if cp else None
    except Exception:
        usage = None
    data["usage"] = usage
    data["counts"] = st.sessions.counts(session.id)
    try:
        reports = [
            {
                "id": r.id,
                "title": r.title,
                "kind": r.kind,
                "created_at": r.created_at,
            }
            for r in st.reports.list(session.id)
        ]
    except Exception:
        reports = []
    data["reports"] = reports
    # The initial prompt (or mode) is exactly what the owner needs to see.
    data["initial_prompt"] = (session.prompt or "").strip()
    return data


@router.get("/runs")
async def list_runs(
    request: Request,
    user_id: int = Query(2, ge=1),
    date_from: str | None = Query(None, alias="from"),
    date_to: str | None = Query(None, alias="to"),
) -> dict:
    """User 1's runs between two dates (inclusive), newest first.

    `from`/`to` are calendar dates in UTC; either may be omitted. The summary
    is computed over the SAME filtered set, so the numbers can never disagree
    with the list.
    """
    _auth(request)
    st = request.app.state
    start = _date(date_from, "from")
    end = _date(date_to, "to")
    if start and end and start > end:
        raise HTTPException(status_code=400, detail="'from' must not be after 'to'")
    rows = st.sessions.list(include_terminal=True, user_id=int(user_id))
    if start or end:
        rows = [
            s
            for s in rows
            if (not start or s.created_at[:10] >= start)
            and (not end or s.created_at[:10] <= end)
        ]
    runs = [_run_row(request, s) for s in rows]
    prompt_tokens = sum(int((r.get("usage") or {}).get("prompt_tokens") or 0) for r in runs)
    completion_tokens = sum(
        int((r.get("usage") or {}).get("completion_tokens") or 0) for r in runs
    )
    cost = sum(float((r.get("usage") or {}).get("cost_usd") or 0.0) for r in runs)
    calls = sum(int((r.get("usage") or {}).get("calls") or 0) for r in runs)
    return {
        "user_id": int(user_id),
        "from": start,
        "to": end,
        "summary": {
            "runs": len(runs),
            "model_calls": calls,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "tokens": prompt_tokens + completion_tokens,
            "cost_usd": round(cost, 6),
            "reports": sum(len(r.get("reports") or []) for r in runs),
        },
        "runs": runs,
    }
