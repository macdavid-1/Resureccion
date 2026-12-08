"""The watchlist: promising-but-unproven books, revisited until they are not.

Some niches cannot be settled inside one run. They look promising but the
evidence is thin, contradictory or new — and a run that ends has nowhere to
keep them unless they become candidates, which is a lie (they are not proven).
The watchlist is that place, and it is PERSISTENT: a niche added by one
research session is reviewed by later ones, so a signal that strengthens over
weeks is promoted to a candidate while a signal that decays is discarded.

Promotion/discard is deterministic, from dated observations only (`app.
market_history`), never from the model's optimism:

- **promotion** needs a real strengthening signal — a BSR improvement of at
  least 20 %, or review growth of at least 10 % — AND a headroom score of at
  least 0.55. Nothing is promoted on one good reading.
- **discard** needs a genuine weakening signal — BSR worse by 25 % or more with
  no review growth — AND a headroom score below 0.45. It takes two consecutive
  weakening reviews to discard, so one bad day is not a verdict.
- everything else stays `watching`, with the reason recorded.

Every review is a durable row (`watchlist_reviews`), so the owner can see the
whole history of a watched niche, not just its current state.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Iterable

from app.db import Database
from app.timeutil import iso_now, parse_iso, utcnow

STATUS_WATCHING = "watching"
STATUS_PROMOTED = "promoted"
STATUS_DISCARDED = "discarded"
STATUSES: tuple[str, ...] = (STATUS_WATCHING, STATUS_PROMOTED, STATUS_DISCARDED)

VERDICT_PROMISING = "promising"
VERDICT_NEUTRAL = "neutral"
VERDICT_WEAKENING = "weakening"
VERDICT_PROMOTE = "promote"
VERDICT_DISCARD = "discard"

_PROMOTE_SCORE = 0.55
_DISCARD_SCORE = 0.45
_PROMOTE_MIN_SIGNALS = 2
_DISCARD_STREAK = 2


def normalize_niche(value: Any) -> str:
    return " ".join(str(value or "").lower().split())[:240]


@dataclass
class WatchEntry:
    id: str
    niche: str
    marketplace: str
    reason: str
    status: str
    origin_session_id: str
    added_at: str
    updated_at: str
    last_reviewed_at: str | None
    next_review_at: str | None
    review_count: int
    strength: float
    meta: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "niche": self.niche,
            "marketplace": self.marketplace,
            "reason": self.reason,
            "status": self.status,
            "origin_session_id": self.origin_session_id,
            "added_at": self.added_at,
            "updated_at": self.updated_at,
            "last_reviewed_at": self.last_reviewed_at,
            "next_review_at": self.next_review_at,
            "review_count": self.review_count,
            "strength": round(self.strength, 3),
            "meta": self.meta,
        }


@dataclass
class ReviewOutcome:
    entry: WatchEntry
    verdict: str
    status: str
    signals: list[str]
    metrics: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "watchlist_id": self.entry.id,
            "niche": self.entry.niche,
            "verdict": self.verdict,
            "status": self.status,
            "signals": self.signals,
            "metrics": self.metrics,
        }


class WatchlistStore:
    """Owner-scoped, de-duplicated, durable watchlist."""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------------ writes
    def add(
        self,
        niche: str,
        *,
        marketplace: str = "",
        reason: str = "",
        session_id: str = "",
        strength: float = 0.0,
        meta: dict[str, Any] | None = None,
        revisit_days: int = 14,
    ) -> WatchEntry | None:
        """Add a niche once. An existing row is returned, never duplicated."""
        key = normalize_niche(niche)
        if not key:
            return None
        existing = self.get(key, marketplace=marketplace)
        if existing is not None:
            return existing
        now = iso_now()
        entry_id = uuid.uuid4().hex
        next_review = (utcnow() + timedelta(days=max(1, int(revisit_days)))).isoformat()
        with self.db.tx() as conn:
            conn.execute(
                """
                INSERT INTO watchlist
                    (id, niche, marketplace, reason, status, origin_session_id,
                     added_at, updated_at, last_reviewed_at, next_review_at,
                     review_count, strength, meta)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, 0, ?, ?)
                """,
                (
                    entry_id, key, str(marketplace or ""), str(reason or "")[:600],
                    STATUS_WATCHING, str(session_id or ""), now, now,
                    next_review, max(0.0, float(strength or 0.0)),
                    json.dumps(meta or {}),
                ),
            )
        return self.get(key, marketplace=marketplace)

    def record_review(
        self,
        watchlist_id: str,
        *,
        verdict: str,
        signals: list[str] | None = None,
        metrics: dict[str, Any] | None = None,
        session_id: str = "",
        status: str | None = None,
        strength: float | None = None,
        revisit_days: int = 14,
    ) -> ReviewOutcome | None:
        entry = self.get_by_id(watchlist_id)
        if entry is None:
            return None
        if verdict not in (
            VERDICT_PROMISING, VERDICT_NEUTRAL, VERDICT_WEAKENING,
            VERDICT_PROMOTE, VERDICT_DISCARD,
        ):
            raise ValueError(f"invalid watchlist verdict {verdict!r}")
        now = iso_now()
        new_status = status or entry.status
        if new_status not in STATUSES:
            raise ValueError(f"invalid watchlist status {new_status!r}")
        next_review = (utcnow() + timedelta(days=max(1, int(revisit_days)))).isoformat()
        with self.db.tx() as conn:
            conn.execute(
                """
                INSERT INTO watchlist_reviews
                    (watchlist_id, session_id, reviewed_at, verdict, signals, metrics)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    watchlist_id, str(session_id or ""), now, verdict,
                    json.dumps(signals or []), json.dumps(metrics or {}),
                ),
            )
            conn.execute(
                """
                UPDATE watchlist SET status = ?, last_reviewed_at = ?,
                    updated_at = ?, next_review_at = ?, review_count = review_count + 1,
                    strength = COALESCE(?, strength)
                WHERE id = ?
                """,
                (
                    new_status, now, now, next_review,
                    None if strength is None else max(0.0, float(strength)),
                    watchlist_id,
                ),
            )
        updated = self.get_by_id(watchlist_id)
        assert updated is not None
        return ReviewOutcome(
            entry=updated,
            verdict=verdict,
            status=updated.status,
            signals=list(signals or []),
            metrics=dict(metrics or {}),
        )

    def evaluate(
        self,
        watchlist_id: str,
        *,
        movements: Iterable[Any] = (),
        score: float | None = None,
        session_id: str = "",
        revisit_days: int = 14,
    ) -> ReviewOutcome | None:
        """Decide watch / promote / discard from dated movements and headroom.

        `movements` are `app.market_history.Movement` objects (or dicts with
        the same keys) for this niche. A metric printed as an estimate can
        never promote or discard: only measured movement counts.
        """
        entry = self.get_by_id(watchlist_id)
        if entry is None:
            return None
        signals: list[str] = []
        positives = 0
        negatives = 0
        measured: dict[str, Any] = {}
        for m in movements or []:
            data = m.to_dict() if hasattr(m, "to_dict") else dict(m or {})
            if str(data.get("source") or "measured") != "measured":
                continue
            metric = str(data.get("metric") or "")
            pct = data.get("pct")
            direction = str(data.get("direction") or "")
            if pct is None:
                continue
            measured[metric] = {"pct": pct, "direction": direction}
            if metric == "bsr":
                if pct <= -20:
                    positives += 1
                    signals.append(f"BSR improved {abs(pct):.0f}%")
                elif pct >= 25:
                    negatives += 1
                    signals.append(f"BSR worsened {pct:.0f}%")
            elif metric in ("reviews", "rating"):
                if pct >= 10:
                    positives += 1
                    signals.append(f"{metric} grew {pct:.0f}%")
            elif metric in ("keyword_total", "category_top10_reviews"):
                if pct <= -20:
                    positives += 1
                    signals.append(f"{metric.replace('_', ' ')} fell {abs(pct):.0f}% (lighter)")
        prior_weakening = self.recent_verdicts(watchlist_id, limit=_DISCARD_STREAK)
        weakening_streak = len(prior_weakening) == _DISCARD_STREAK and all(
            v == VERDICT_WEAKENING for v in prior_weakening
        )

        score_value = None if score is None else float(score)
        if score_value is not None:
            measured["headroom"] = round(score_value, 3)

        if negatives and not positives and weakening_streak and (
            score_value is None or score_value < _DISCARD_SCORE
        ):
            return self.record_review(
                watchlist_id, verdict=VERDICT_DISCARD, signals=signals,
                metrics=measured, session_id=session_id,
                status=STATUS_DISCARDED, strength=score_value,
                revisit_days=revisit_days,
            )
        if (
            positives >= _PROMOTE_MIN_SIGNALS
            and score_value is not None
            and score_value >= _PROMOTE_SCORE
        ):
            return self.record_review(
                watchlist_id, verdict=VERDICT_PROMOTE, signals=signals,
                metrics=measured, session_id=session_id,
                status=STATUS_PROMOTED, strength=score_value,
                revisit_days=revisit_days,
            )
        verdict = (
            VERDICT_WEAKENING if negatives and not positives
            else VERDICT_PROMISING if positives
            else VERDICT_NEUTRAL
        )
        return self.record_review(
            watchlist_id, verdict=verdict, signals=signals,
            metrics=measured, session_id=session_id,
            strength=score_value, revisit_days=revisit_days,
        )

    # ------------------------------------------------------------------- reads
    def get(self, niche: str, *, marketplace: str = "") -> WatchEntry | None:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM watchlist WHERE niche = ? AND marketplace = ?",
                (normalize_niche(niche), str(marketplace or "")),
            ).fetchone()
        return self._row(row) if row else None

    def get_by_id(self, watchlist_id: str) -> WatchEntry | None:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM watchlist WHERE id = ?", (str(watchlist_id),)
            ).fetchone()
        return self._row(row) if row else None

    def list(
        self,
        *,
        status: str | None = None,
        limit: int = 200,
    ) -> list[WatchEntry]:
        q = "SELECT * FROM watchlist"
        params: list[Any] = []
        if status:
            q += " WHERE status = ?"
            params.append(status)
        q += " ORDER BY updated_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self.db.read() as conn:
            rows = conn.execute(q, params).fetchall()
        return [self._row(r) for r in rows]

    def due(self, *, days: int = 0, limit: int = 50) -> list[WatchEntry]:
        """Watching entries whose next review date has arrived."""
        cutoff = utcnow() + timedelta(days=max(0, int(days)))
        out: list[WatchEntry] = []
        for entry in self.list(status=STATUS_WATCHING, limit=2000):
            when = entry.next_review_at
            if not when:
                out.append(entry)
            else:
                try:
                    if parse_iso(when) <= cutoff:
                        out.append(entry)
                except (ValueError, TypeError):
                    out.append(entry)
            if len(out) >= limit:
                break
        return out

    def recent_verdicts(self, watchlist_id: str, *, limit: int = 2) -> list[str]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT verdict FROM watchlist_reviews WHERE watchlist_id = ? "
                "ORDER BY id DESC LIMIT ?",
                (str(watchlist_id), max(1, int(limit))),
            ).fetchall()
        return [str(r["verdict"]) for r in rows]

    def reviews(self, watchlist_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM watchlist_reviews WHERE watchlist_id = ? "
                "ORDER BY id ASC LIMIT ?",
                (str(watchlist_id), max(1, int(limit))),
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "session_id": str(r["session_id"]),
                "reviewed_at": str(r["reviewed_at"]),
                "verdict": str(r["verdict"]),
                "signals": json.loads(r["signals"] or "[]"),
                "metrics": json.loads(r["metrics"] or "{}"),
            }
            for r in rows
        ]

    def count(self, *, status: str | None = None) -> int:
        q = "SELECT COUNT(*) AS n FROM watchlist"
        params: list[Any] = []
        if status:
            q += " WHERE status = ?"
            params.append(status)
        with self.db.read() as conn:
            row = conn.execute(q, params).fetchone()
        return int(row["n"]) if row else 0

    def digest(self, *, limit: int = 12) -> list[dict[str, Any]]:
        """Model-facing digest: what is watched, why, and what changed."""
        out: list[dict[str, Any]] = []
        for entry in self.list(limit=limit):
            if entry.status == STATUS_DISCARDED:
                continue
            out.append(
                {
                    "id": entry.id,
                    "niche": entry.niche,
                    "marketplace": entry.marketplace,
                    "status": entry.status,
                    "reason": entry.reason[:300],
                    "strength": round(entry.strength, 3),
                    "reviews": entry.review_count,
                    "last_reviewed_at": entry.last_reviewed_at,
                    "next_review_at": entry.next_review_at,
                    "recent_verdicts": self.recent_verdicts(entry.id, limit=2),
                }
            )
        return out

    def _row(self, row: sqlite3.Row) -> WatchEntry:
        try:
            meta = json.loads(row["meta"] or "{}")
        except (TypeError, ValueError):
            meta = {}
        return WatchEntry(
            id=str(row["id"]),
            niche=str(row["niche"]),
            marketplace=str(row["marketplace"]),
            reason=str(row["reason"]),
            status=str(row["status"]),
            origin_session_id=str(row["origin_session_id"]),
            added_at=str(row["added_at"]),
            updated_at=str(row["updated_at"]),
            last_reviewed_at=row["last_reviewed_at"],
            next_review_at=row["next_review_at"],
            review_count=int(row["review_count"]),
            strength=float(row["strength"]),
            meta=meta,
        )


def watch_lines(entries: Iterable[WatchEntry], limit: int = 8) -> list[str]:
    """Owner-facing one-liners for the watchlist panel."""
    out: list[str] = []
    for entry in list(entries)[:limit]:
        out.append(
            f"{entry.niche} — {entry.status} (strength {entry.strength:.2f}, "
            f"{entry.review_count} review(s))"
        )
    return out
