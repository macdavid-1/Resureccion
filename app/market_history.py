"""Historical intelligence: dated observations of the market, kept forever.

A single snapshot cannot tell a trend from an outlier. Every metric the agent
measures — a competitor's BSR, its review count, its price, a keyword's printed
total, a category's review barrier — is written here with the DAY it was
observed, and later runs compare against earlier days instead of re-discovering
the market from zero.

Design rules:

- **Observations are dated, not timestamped-away.** `observed_on` is the UTC
  calendar day of the capture; a metric is recorded once per subject per day
  (`UNIQUE(subject_kind, subject, marketplace, metric, observed_on, source)`),
  so re-reading the same page in one run updates that day's value instead of
  stacking duplicate rows.
- **Facts and estimates are separate series.** `source` is `measured` for a
  page capture and `estimate` for a vendor figure (KDSpy). They never share a
  row, so a comparison can never mix them.
- **Comparisons are explicit.** `compare()` returns the previous and latest
  value plus the delta, so a report can say "BSR improved 38% since 12 Nov"
  rather than "the BSR is 4,120".
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Iterable

from app.db import Database
from app.timeutil import iso_now, parse_iso, utcnow

SOURCE_MEASURED = "measured"
SOURCE_ESTIMATE = "estimate"
SOURCES: tuple[str, ...] = (SOURCE_MEASURED, SOURCE_ESTIMATE)

SUBJECT_NICHE = "niche"
SUBJECT_ASIN = "asin"
SUBJECT_KEYWORD = "keyword"
SUBJECT_CATEGORY = "category"
SUBJECT_KINDS: tuple[str, ...] = (
    SUBJECT_NICHE, SUBJECT_ASIN, SUBJECT_KEYWORD, SUBJECT_CATEGORY,
)

METRIC_BSR = "bsr"
METRIC_REVIEWS = "reviews"
METRIC_PRICE = "price"
METRIC_RATING = "rating"
METRIC_KEYWORD_TOTAL = "keyword_total"
METRIC_KEYWORD_TOP10 = "keyword_top10_reviews"
METRIC_CATEGORY_MEDIAN = "category_top10_reviews"
METRIC_CATEGORY_ITEMS = "category_items"

METRICS: tuple[str, ...] = (
    METRIC_BSR, METRIC_REVIEWS, METRIC_PRICE, METRIC_RATING,
    METRIC_KEYWORD_TOTAL, METRIC_KEYWORD_TOP10,
    METRIC_CATEGORY_MEDIAN, METRIC_CATEGORY_ITEMS,
)

# Metrics where a FALLING number is an improvement.
_LOWER_IS_BETTER = frozenset({METRIC_BSR, METRIC_KEYWORD_TOTAL, METRIC_CATEGORY_MEDIAN})


def normalize_subject(value: Any) -> str:
    return " ".join(str(value or "").lower().split())[:240]


def observed_day(stamp: str | None = None) -> str:
    """UTC day (YYYY-MM-DD) of a capture; today when the stamp is unusable."""
    if stamp:
        try:
            return parse_iso(stamp).date().isoformat()
        except (ValueError, TypeError):
            pass
    return utcnow().date().isoformat()


def parse_rank(value: Any) -> float | None:
    """Read an Amazon rank from int/float/text ('#1,234 in Books')."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if value >= 0 else None
    match = re.search(r"\d[\d,]*(?:\.\d+)?", str(value))
    if not match:
        return None
    try:
        return float(match.group(0).replace(",", ""))
    except ValueError:
        return None


def parse_money(value: Any) -> float | None:
    """Read a price from a capture ('$12.99', '£8.50', 12.99)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if value > 0 else None
    match = re.search(r"\d+(?:[.,]\d{1,2})?", str(value))
    if not match:
        return None
    try:
        return float(match.group(0).replace(",", "."))
    except ValueError:
        return None


@dataclass
class TrendPoint:
    id: int
    subject_kind: str
    subject: str
    marketplace: str
    metric: str
    value: float
    observed_on: str
    captured_at: str
    session_id: str
    evidence_id: str
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "subject_kind": self.subject_kind,
            "subject": self.subject,
            "marketplace": self.marketplace,
            "metric": self.metric,
            "value": self.value,
            "observed_on": self.observed_on,
            "captured_at": self.captured_at,
            "session_id": self.session_id,
            "evidence_id": self.evidence_id,
            "source": self.source,
        }


@dataclass
class Movement:
    subject_kind: str
    subject: str
    marketplace: str
    metric: str
    previous: float
    latest: float
    previous_on: str
    latest_on: str
    source: str

    @property
    def delta(self) -> float:
        return round(self.latest - self.previous, 4)

    @property
    def pct(self) -> float | None:
        if not self.previous:
            return None
        return round((self.latest - self.previous) / abs(self.previous) * 100.0, 1)

    @property
    def direction(self) -> str:
        if abs(self.delta) < 1e-9:
            return "flat"
        improving = (self.delta < 0) if self.metric in _LOWER_IS_BETTER else (self.delta > 0)
        return "improving" if improving else "weakening"

    def to_dict(self) -> dict[str, Any]:
        return {
            "subject_kind": self.subject_kind,
            "subject": self.subject,
            "marketplace": self.marketplace,
            "metric": self.metric,
            "previous": self.previous,
            "latest": self.latest,
            "previous_on": self.previous_on,
            "latest_on": self.latest_on,
            "delta": self.delta,
            "pct": self.pct,
            "direction": self.direction,
            "source": self.source,
        }


class HistoryStore:
    """Durable, de-duplicated time series of measured market metrics."""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ----------------------------------------------------------------- writes
    def record(
        self,
        subject_kind: str,
        subject: Any,
        metric: str,
        value: Any,
        *,
        marketplace: str = "",
        observed_on: str | None = None,
        session_id: str = "",
        evidence_id: str = "",
        source: str = SOURCE_MEASURED,
        captured_at: str | None = None,
    ) -> TrendPoint | None:
        """Record one dated observation; a repeat updates that day's value.

        Returns None for a value that cannot be measured (an unparsed price, a
        missing rank): a series must never fill itself with zeros.
        """
        if subject_kind not in SUBJECT_KINDS or metric not in METRICS:
            raise ValueError(f"invalid history subject/metric {subject_kind!r}/{metric!r}")
        if source not in SOURCES:
            raise ValueError(f"invalid history source {source!r}")
        key = normalize_subject(subject)
        if not key:
            return None
        number = _coerce(metric, value)
        if number is None:
            return None
        day = observed_on or observed_day(captured_at)
        stamp = captured_at or iso_now()
        with self.db.tx() as conn:
            conn.execute(
                """
                INSERT INTO market_history
                    (subject_kind, subject, marketplace, metric, value,
                     observed_on, captured_at, session_id, evidence_id, source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (subject_kind, subject, marketplace, metric,
                             observed_on, source)
                DO UPDATE SET
                    value = excluded.value,
                    captured_at = excluded.captured_at,
                    session_id = excluded.session_id,
                    evidence_id = excluded.evidence_id
                """,
                (
                    subject_kind, key, str(marketplace or ""), metric, number,
                    day, stamp, str(session_id or ""), str(evidence_id or ""),
                    source,
                ),
            )
        return self.get(subject_kind, key, metric, marketplace=marketplace,
                        observed_on=day, source=source)

    # ------------------------------------------------------------------ reads
    def get(
        self,
        subject_kind: str,
        subject: str,
        metric: str,
        *,
        marketplace: str = "",
        observed_on: str | None = None,
        source: str | None = None,
    ) -> TrendPoint | None:
        q = (
            "SELECT * FROM market_history WHERE subject_kind = ? AND subject = ? "
            "AND metric = ? AND marketplace = ?"
        )
        params: list[Any] = [
            subject_kind, normalize_subject(subject), metric, str(marketplace or "")
        ]
        if observed_on:
            q += " AND observed_on = ?"
            params.append(observed_on)
        if source:
            q += " AND source = ?"
            params.append(source)
        q += " ORDER BY observed_on DESC, id DESC LIMIT 1"
        with self.db.read() as conn:
            row = conn.execute(q, params).fetchone()
        return self._row(row) if row else None

    def series(
        self,
        subject: str,
        *,
        subject_kind: str | None = None,
        metric: str | None = None,
        marketplace: str = "",
        source: str | None = None,
        limit: int = 500,
    ) -> list[TrendPoint]:
        q = "SELECT * FROM market_history WHERE subject = ?"
        params: list[Any] = [normalize_subject(subject)]
        if subject_kind:
            q += " AND subject_kind = ?"
            params.append(subject_kind)
        if metric:
            q += " AND metric = ?"
            params.append(metric)
        if marketplace:
            q += " AND marketplace = ?"
            params.append(marketplace)
        if source:
            q += " AND source = ?"
            params.append(source)
        q += " ORDER BY observed_on ASC, id ASC LIMIT ?"
        params.append(max(1, int(limit)))
        with self.db.read() as conn:
            rows = conn.execute(q, params).fetchall()
        return [self._row(r) for r in rows]

    def compare(
        self,
        subject: str,
        *,
        subject_kind: str | None = None,
        marketplace: str = "",
        source: str | None = None,
        days: int = 120,
    ) -> list[Movement]:
        """Latest vs previous observation for every metric of a subject."""
        out: list[Movement] = []
        seen: set[tuple[str, str, str]] = set()
        for point in self.series(
            subject, subject_kind=subject_kind, marketplace=marketplace,
            source=source, limit=5000,
        ):
            key = (point.subject_kind, point.metric, point.marketplace)
            if key in seen:
                continue
            seen.add(key)
            window = [
                p for p in self.series(
                    subject, subject_kind=point.subject_kind, metric=point.metric,
                    marketplace=point.marketplace, source=point.source, limit=5000,
                )
                if _within_days(p.observed_on, days)
            ]
            if len(window) < 2:
                continue
            previous, latest = window[-2], window[-1]
            if previous.value == latest.value and previous.observed_on == latest.observed_on:
                continue
            out.append(
                Movement(
                    subject_kind=point.subject_kind,
                    subject=point.subject,
                    marketplace=point.marketplace,
                    metric=point.metric,
                    previous=previous.value,
                    latest=latest.value,
                    previous_on=previous.observed_on,
                    latest_on=latest.observed_on,
                    source=point.source,
                )
            )
        return out

    def subjects(self, *, limit: int = 200) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT subject_kind, subject, marketplace, COUNT(*) AS points, "
                "MIN(observed_on) AS first_day, MAX(observed_on) AS last_day "
                "FROM market_history GROUP BY subject_kind, subject, marketplace "
                "ORDER BY last_day DESC, subject ASC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(r) for r in rows]

    def count(self) -> int:
        with self.db.read() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM market_history").fetchone()
        return int(row["n"]) if row else 0

    def digest(self, subject: str, *, marketplace: str = "", limit: int = 12) -> dict[str, Any]:
        """Model/owner-facing trend digest for one niche or ASIN."""
        movements = self.compare(subject, marketplace=marketplace)
        movements.sort(key=lambda m: abs(m.pct or 0), reverse=True)
        return {
            "subject": normalize_subject(subject),
            "observations": len(self.series(subject, marketplace=marketplace, limit=5000)),
            "movements": [m.to_dict() for m in movements[:limit]],
        }

    # ------------------------------------------------------------------ internals
    def _row(self, row: sqlite3.Row) -> TrendPoint:
        return TrendPoint(
            id=int(row["id"]),
            subject_kind=str(row["subject_kind"]),
            subject=str(row["subject"]),
            marketplace=str(row["marketplace"]),
            metric=str(row["metric"]),
            value=float(row["value"]),
            observed_on=str(row["observed_on"]),
            captured_at=str(row["captured_at"]),
            session_id=str(row["session_id"]),
            evidence_id=str(row["evidence_id"]),
            source=str(row["source"]),
        )


def _coerce(metric: str, value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if metric in (METRIC_BSR,):
        return parse_rank(value)
    if metric == METRIC_PRICE:
        return parse_money(value)
    if isinstance(value, (int, float)):
        return float(value) if value >= 0 else None
    if metric == METRIC_RATING:
        return parse_money(value)
    return parse_rank(value)


def _within_days(day: str, days: int) -> bool:
    try:
        when = datetime.fromisoformat(day).date()
    except ValueError:
        return False
    return when >= (utcnow() - timedelta(days=max(1, int(days)))).date()


# --------------------------------------------------------------------------- #
# Harvesting: turn a session's captures into dated observations
# --------------------------------------------------------------------------- #
def _median(values: Iterable[float]) -> float | None:
    vals = sorted(v for v in values if isinstance(v, (int, float)))
    if not vals:
        return None
    mid = len(vals) // 2
    if len(vals) % 2:
        return float(vals[mid])
    return (vals[mid - 1] + vals[mid]) / 2.0


def harvest_history(
    store: HistoryStore,
    session_id: str,
    *,
    browser_evidence: Any,
    niche_by_asin: dict[str, str] | None = None,
) -> dict[str, int]:
    """Write every measurable figure from this session's captures.

    Best-effort and idempotent: the unique key means a resumed run or a
    re-harvested session updates the same day's rows instead of duplicating
    them. `niche_by_asin` lets a competitor observation also feed its niche's
    series when the caller knows the link.
    """
    written = {
        "asin": 0, "keyword": 0, "category": 0, "niche": 0,
    }
    try:
        rows = browser_evidence.list(session_id, limit=5000)
    except Exception:
        return written
    links = niche_by_asin or {}
    for ev in rows:
        data = getattr(ev, "data", None)
        if not isinstance(data, dict):
            continue
        kind = str(getattr(ev, "kind", "") or "")
        marketplace = str(getattr(ev, "marketplace", "") or "")
        stamp = str(getattr(ev, "captured_at", "") or "")
        eid = str(getattr(ev, "id", "") or "")
        day = observed_day(stamp)
        try:
            if kind == "product_page":
                asin = str(data.get("asin") or "").strip()
                if not asin:
                    continue
                if store.record(
                    SUBJECT_ASIN, asin, METRIC_BSR, data.get("best_seller_rank"),
                    marketplace=marketplace, session_id=session_id,
                    evidence_id=eid, observed_on=day, captured_at=stamp,
                ):
                    written["asin"] += 1
                if store.record(
                    SUBJECT_ASIN, asin, METRIC_REVIEWS, data.get("review_count"),
                    marketplace=marketplace, session_id=session_id,
                    evidence_id=eid, observed_on=day, captured_at=stamp,
                ):
                    written["asin"] += 1
                if store.record(
                    SUBJECT_ASIN, asin, METRIC_PRICE, data.get("price"),
                    marketplace=marketplace, session_id=session_id,
                    evidence_id=eid, observed_on=day, captured_at=stamp,
                ):
                    written["asin"] += 1
                if store.record(
                    SUBJECT_ASIN, asin, METRIC_RATING, data.get("rating"),
                    marketplace=marketplace, session_id=session_id,
                    evidence_id=eid, observed_on=day, captured_at=stamp,
                ):
                    written["asin"] += 1
                niche = links.get(asin.lower())
                if niche:
                    for metric, value in (
                        (METRIC_BSR, data.get("best_seller_rank")),
                        (METRIC_REVIEWS, data.get("review_count")),
                        (METRIC_PRICE, data.get("price")),
                    ):
                        if store.record(
                            SUBJECT_NICHE, niche, metric, value,
                            marketplace=marketplace, session_id=session_id,
                            evidence_id=eid, observed_on=day, captured_at=stamp,
                        ):
                            written["niche"] += 1
            elif kind in ("search_results", "keyword_research"):
                queries: list[tuple[str, Any, Any]] = []
                query = str(data.get("query") or "").strip()
                if query:
                    queries.append(
                        (
                            query,
                            data.get("total_results", data.get("result_count")),
                            _median([
                                float(r["review_count"])
                                for r in (data.get("results") or [])
                                if isinstance(r, dict)
                                and isinstance(r.get("review_count"), (int, float))
                            ][:10]),
                        )
                    )
                for kw in data.get("keywords") or []:
                    if isinstance(kw, dict) and kw.get("measured") and kw.get("keyword"):
                        queries.append(
                            (str(kw["keyword"]), kw.get("total_results"),
                             kw.get("top10_review_median"))
                        )
                for term, total, median in queries:
                    if store.record(
                        SUBJECT_KEYWORD, term, METRIC_KEYWORD_TOTAL, total,
                        marketplace=marketplace, session_id=session_id,
                        evidence_id=eid, observed_on=day, captured_at=stamp,
                    ):
                        written["keyword"] += 1
                    if store.record(
                        SUBJECT_KEYWORD, term, METRIC_KEYWORD_TOP10, median,
                        marketplace=marketplace, session_id=session_id,
                        evidence_id=eid, observed_on=day, captured_at=stamp,
                    ):
                        written["keyword"] += 1
            elif kind == "census":
                category = str(data.get("category") or "").strip()
                if not category:
                    continue
                if store.record(
                    SUBJECT_CATEGORY, f"{category} @ {marketplace}",
                    METRIC_CATEGORY_MEDIAN, data.get("top10_review_median"),
                    marketplace=marketplace, session_id=session_id,
                    evidence_id=eid, observed_on=day, captured_at=stamp,
                ):
                    written["category"] += 1
                if store.record(
                    SUBJECT_CATEGORY, f"{category} @ {marketplace}",
                    METRIC_CATEGORY_ITEMS, data.get("item_count"),
                    marketplace=marketplace, session_id=session_id,
                    evidence_id=eid, observed_on=day, captured_at=stamp,
                ):
                    written["category"] += 1
        except Exception:
            continue
    return written


def movement_lines(movements: Iterable[Movement], limit: int = 10) -> list[str]:
    """Owner-facing sentences about real changes, never about single readings."""
    out: list[str] = []
    for m in movements:
        if m.pct is None:
            continue
        pct = f"{m.pct:+.0f}%"
        out.append(
            f"{m.subject} · {m.metric.replace('_', ' ')}: {m.previous:g} → "
            f"{m.latest:g} ({pct}, {m.direction}) {m.previous_on}→{m.latest_on}"
            + (" [estimate]" if m.source == SOURCE_ESTIMATE else "")
        )
        if len(out) >= limit:
            break
    return out
