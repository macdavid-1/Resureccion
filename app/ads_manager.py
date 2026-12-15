"""Amazon Ads Manager — the fourth research mode.

A research run in `ads` mode starts from ONE book (its ASIN) and one target:
a minimum number of independently VERIFIED keywords. Everything here is the
deterministic record of that work:

- `ads_book_profiles`  the book's own profile (title, subtitle, cover URL,
  description, positioning, price, formats, categories, BSR, reviews), built
  from real page captures and merged as the run learns more.
- `ads_keywords`       one row per distinct keyword, with its verification
  measurements, evidence ids, score, opportunity class, match types and the
  reason it was rejected (when it was).
- `ads_targets`        competitor ASINs, eligible categories and negative
  keywords.
- `ads_state`          the owner's minimum, whether discovery was reported
  exhausted, and the model's note about it.

Rules that are NOT negotiable, and are enforced here rather than trusted to
the model:

1. A keyword is never qualified without at least one captured evidence record
   from THIS session, plus a relevance judgement and a buyer-intent
   judgement.
2. Search volume is never stored or invented. Autocomplete is an intent
   signal, never volume data. A `search_volume` / `volume` claim in a model
   record is dropped and the keyword keeps a note saying so.
3. The minimum is enforced: discovery continues until it is met, or the run
   reports that its sources are exhausted. The standard is never weakened to
   hit the number — a shortfall is reported honestly.
4. Everything is deduplicated by normalised keyword + marketplace, and every
   row is resumable from the database.

The module also carries the model-facing contract (`ADS_INSTRUCTION`) and the
reply ingester (`ingest_reply`), so an ads run can hand over findings from
ANY phase and ANY action — the nine-stage pipeline stays exactly as it is.
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Iterable

from app.timeutil import iso_now

ADS_MODE = "ads"

KEYWORD_STATUSES = ("discovered", "qualified", "rejected")
CLASSIFICATIONS = ("high", "medium", "low", "avoid")
MATCH_TYPES = ("exact", "phrase", "broad")
TARGET_KINDS = ("competitor_asin", "category", "negative_keyword")

# A keyword needs a relevance judgement and a buyer-intent judgement to pass.
MIN_RELEVANCE = 0.40
MIN_INTENT = 0.35
# Composite score floors for the opportunity classes. These are BASELINES for
# reading the run's own measurements — the model may also name its own class
# in `classification`, which is kept and shown next to the computed one.
CLASS_FLOORS = (("high", 0.62), ("medium", 0.50), ("low", 0.38))
REJECT_FLOOR = 0.30

_ASIN_RE = re.compile(r"^[A-Za-z0-9]{10}$")
_ASIN_IN_TEXT = re.compile(r"(?:/dp/|/gp/product/|/product/|asin[=/])([A-Za-z0-9]{10})", re.I)
_MULTI_SPACE = re.compile(r"\s+")
_NON_WORD = re.compile(r"[^a-z0-9 ]+")

# Words that carry no buyer intent on their own. A keyword made ONLY of these
# is not a keyword; it is a store root (the same rule the autocomplete action
# applies to seeds).
_STOP = frozenset(
    {
        "a", "an", "the", "and", "or", "of", "for", "to", "in", "on", "with",
        "book", "books", "kindle", "paperback", "hardcover", "ebook", "e-book",
        "journal", "logbook", "notebook", "diary", "gift", "gifts", "new",
        "best", "best seller", "bestseller", "novel",
    }
)


# --------------------------------------------------------------------------- #
# Normalisation and identity
# --------------------------------------------------------------------------- #
def parse_asin(value: str) -> str:
    """Return a 10-character ASIN from an ASIN, a product URL, or ''.

    Accepts `B0ABC12345`, `/dp/B0ABC12345`, a full amazon.* URL with a `dp`
    path, and a URL carrying `?asin=`. Anything else returns '' — the caller
    refuses the input instead of guessing.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    if _ASIN_RE.match(text):
        return text.upper()
    m = _ASIN_IN_TEXT.search(text)
    if m:
        return m.group(1).upper()
    m = re.search(r"[?&]asin=([A-Za-z0-9]{10})", text, re.I)
    return m.group(1).upper() if m else ""


def normalize_keyword(text: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace. Never truncates."""
    low = _NON_WORD.sub(" ", str(text or "").lower())
    return _MULTI_SPACE.sub(" ", low).strip()


def keyword_key(keyword: str, marketplace: str = "") -> str:
    return f"{normalize_keyword(keyword)}|{str(marketplace or '').strip().lower()}"


def is_store_root(keyword: str) -> bool:
    """True when a keyword names only a format/market word (no subject)."""
    words = [w for w in normalize_keyword(keyword).split() if w]
    if not words:
        return True
    return all(w in _STOP for w in words)


def _clamp01(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if num != num:  # NaN
        return None
    return max(0.0, min(1.0, num))


def parse_confidence(value: Any) -> float:
    """Read a model- or owner-supplied confidence as 0..1 without raising.

    A non-numeric value (for example the word "high") becomes 0.0 so one bad
    field never drops a whole reply of findings.
    """
    if value in (None, "") or isinstance(value, bool):
        return 0.0
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    if num != num:  # NaN
        return 0.0
    return max(0.0, min(1.0, num))


def _int_or_none(value: Any) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        num = int(float(value))
    except (TypeError, ValueError):
        return None
    return num if num >= 0 else None


def _json_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, (tuple, set)):
        return list(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                loaded = json.loads(text)
                return loaded if isinstance(loaded, list) else [text]
            except ValueError:
                pass
        return [text]
    return [value]


def _loads(value: Any, default: Any) -> Any:
    try:
        loaded = json.loads(value or "")
    except (TypeError, ValueError):
        return default
    return loaded if isinstance(loaded, type(default)) else default


# --------------------------------------------------------------------------- #
# Records
# --------------------------------------------------------------------------- #
@dataclass
class AdsKeyword:
    id: int
    session_id: str
    keyword: str
    marketplace: str
    status: str
    classification: str
    score: float
    relevance: float | None
    intent: float | None
    competition: float | None
    review_competition: float | None
    bsr_strength: float | None
    opportunity: float | None
    match_types: list[str]
    rejection_reason: str
    origin: str
    evidence_ids: list[str]
    observations: dict[str, Any]
    notes: list[str]
    first_seen: str
    last_verified: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "keyword": self.keyword,
            "marketplace": self.marketplace,
            "status": self.status,
            "classification": self.classification,
            "score": round(self.score, 4),
            "relevance": self.relevance,
            "intent": self.intent,
            "competition": self.competition,
            "review_competition": self.review_competition,
            "bsr_strength": self.bsr_strength,
            "opportunity": self.opportunity,
            "match_types": list(self.match_types),
            "rejection_reason": self.rejection_reason,
            "origin": self.origin,
            "evidence_ids": list(self.evidence_ids),
            "observations": dict(self.observations),
            "notes": list(self.notes),
            "first_seen": self.first_seen,
            "last_verified": self.last_verified,
        }


@dataclass
class AdsTarget:
    id: int
    kind: str
    value: str
    rationale: str
    confidence: float
    evidence_ids: list[str]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "value": self.value,
            "rationale": self.rationale,
            "confidence": self.confidence,
            "evidence_ids": list(self.evidence_ids),
            "created_at": self.created_at,
        }


@dataclass
class Assessment:
    """Outcome of the deterministic verification of one keyword record."""

    status: str
    classification: str
    score: float
    relevance: float | None
    intent: float | None
    competition: float | None
    review_competition: float | None
    bsr_strength: float | None
    opportunity: float | None
    match_types: list[str]
    rejection_reason: str
    notes: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Deterministic assessment
# --------------------------------------------------------------------------- #
def _competition_score(observations: dict[str, Any]) -> float | None:
    """Convert a MEASURED competition figure into 0..1 (1 = light).

    Only Amazon's own printed result total is used. Row counts are not market
    size and are never read here.
    """
    total = _int_or_none(observations.get("result_count"))
    if total is None:
        total = _int_or_none(observations.get("total_results"))
    if total is None:
        return None
    for ceiling, score in ((1_000, 1.0), (5_000, 0.85), (20_000, 0.65),
                           (100_000, 0.40), (500_000, 0.20)):
        if total <= ceiling:
            return score
    return 0.08


def _review_score(observations: dict[str, Any]) -> float | None:
    avg = observations.get("average_reviews")
    if avg is None:
        avg = observations.get("avg_reviews")
    try:
        value = float(avg) if avg not in (None, "") else None
    except (TypeError, ValueError):
        value = None
    if value is None:
        return None
    if value >= 5_000:
        return 0.05
    if value >= 1_000:
        return 0.20
    if value >= 300:
        return 0.45
    if value >= 100:
        return 0.65
    return 0.90


def _bsr_score(observations: dict[str, Any]) -> float | None:
    best = observations.get("best_bsr")
    if best is None:
        best = observations.get("median_bsr")
    value = _int_or_none(best)
    if value is None:
        return None
    for ceiling, score in ((1_000, 1.0), (10_000, 0.85), (50_000, 0.65),
                           (200_000, 0.45), (1_000_000, 0.25)):
        if value <= ceiling:
            return score
    return 0.10


def assess(record: dict[str, Any], *, evidence_valid: bool) -> Assessment:
    """Judge one keyword. Pure: no database, no model call.

    `record` carries the model's judgements (`relevance`, `intent`,
    `opportunity`, `observations`) and the run's own captured measurements.
    A missing measurement lowers confidence — it is never filled in.
    """
    notes: list[str] = []
    keyword = str(record.get("keyword") or "").strip()
    relevance = _clamp01(record.get("relevance"))
    intent = _clamp01(record.get("intent"))
    opportunity = _clamp01(record.get("opportunity"))
    observations = dict(record.get("observations") or {})
    match_types = [m for m in _json_list(record.get("match_types")) if m in MATCH_TYPES]
    if not match_types:
        match_types = default_match_types(keyword, relevance=intent)
    evidence_ids = [str(x) for x in _json_list(record.get("evidence_ids")) if str(x).strip()]

    if record.get("search_volume") not in (None, ""):
        notes.append(
            "search volume claim dropped: this run never invents volume, and "
            "autocomplete is intent data, not volume data"
        )

    def reject(reason: str, cls: str = "avoid") -> Assessment:
        return Assessment(
            status="rejected", classification=cls, score=0.0,
            relevance=relevance, intent=intent,
            competition=_competition_score(observations),
            review_competition=_review_score(observations),
            bsr_strength=_bsr_score(observations), opportunity=opportunity,
            match_types=[], rejection_reason=reason, notes=notes,
        )

    if not keyword:
        return reject("empty keyword")
    if is_store_root(keyword):
        return reject("store root, not a keyword: it names only a format or a market")
    if not evidence_ids:
        return reject("no captured evidence cited")
    if not evidence_valid:
        return reject("cited evidence record does not exist in this session")
    if relevance is None:
        return reject("relevance to the book was not assessed")
    if relevance < MIN_RELEVANCE:
        return reject(f"not relevant to this book (relevance {relevance:.2f})")
    if intent is None:
        return reject("no buyer-intent judgement")
    if intent < MIN_INTENT:
        return reject(f"no buyer intent (intent {intent:.2f})")

    competition = _competition_score(observations)
    reviews = _review_score(observations)
    bsr = _bsr_score(observations)
    if competition is None:
        notes.append("no printed result total captured: competition is unmeasured")
    if reviews is None:
        notes.append("no review counts captured: review competition is unmeasured")
    if bsr is None:
        notes.append("no BSR captured: sales-rank signal is unmeasured")

    # Weighted score. A missing measurement contributes a neutral 0.4 and is
    # labelled unmeasured — it never becomes a made-up number.
    parts = [
        (0.30, relevance),
        (0.20, intent),
        (0.20, competition if competition is not None else 0.40),
        (0.10, reviews if reviews is not None else 0.40),
        (0.10, bsr if bsr is not None else 0.40),
        (0.10, opportunity if opportunity is not None else 0.40),
    ]
    score = round(sum(w * v for w, v in parts), 4)
    classification = "avoid"
    for name, floor in CLASS_FLOORS:
        if score >= floor:
            classification = name
            break
    if score < REJECT_FLOOR:
        return reject(
            "weak advertising opportunity (score "
            f"{score:.2f}: relevance {relevance:.2f}, intent {intent:.2f}"
            + (
                f", Amazon printed {_int_or_none(observations.get('result_count')) or 0:,} results"
                if _int_or_none(observations.get("result_count")) is not None
                else ""
            )
            + ")",
            cls="avoid",
        )
    return Assessment(
        status="qualified", classification=classification, score=score,
        relevance=relevance, intent=intent, competition=competition,
        review_competition=reviews, bsr_strength=bsr, opportunity=opportunity,
        match_types=match_types, rejection_reason="", notes=notes,
    )


def default_match_types(keyword: str, *, relevance: float | None = None) -> list[str]:
    """Exact and phrase always; broad only for a specific, relevant keyword.

    A broad match spends budget on close variants, so it is offered only when
    the keyword has two or more words and a real intent score.
    """
    words = normalize_keyword(keyword).split()
    out = ["exact"]
    if len(words) >= 2:
        out.append("phrase")
    if len(words) >= 2 and (relevance or 0) >= 0.60:
        out.append("broad")
    return out


def render_match(keyword: str, match_type: str) -> str:
    kw = " ".join(str(keyword or "").split())
    if match_type == "exact":
        return f"[{kw}]"
    if match_type == "phrase":
        return f'"{kw}"'
    return kw


# --------------------------------------------------------------------------- #
# Store
# --------------------------------------------------------------------------- #
class AdsStore:
    """Durable ads record for every session (schema v13)."""

    def __init__(self, db: Any) -> None:
        self.db = db

    # ------------------------------------------------------------- evidence
    def _evidence_ids_exist(self, session_id: str, ids: Iterable[str]) -> bool:
        wanted = [str(i) for i in ids if str(i).strip()]
        if not wanted:
            return False
        placeholders = ",".join("?" for _ in wanted)
        with self.db.read() as conn:
            for table in ("browser_evidence", "evidence"):
                try:
                    row = conn.execute(
                        f"SELECT COUNT(DISTINCT id) AS n FROM {table} "
                        f"WHERE session_id = ? AND id IN ({placeholders})",
                        (session_id, *wanted),
                    ).fetchone()
                except sqlite3.Error:
                    continue
                if row is not None and int(row["n"] or 0) > 0:
                    return True
        return False

    def missing_evidence(self, session_id: str, ids: Iterable[str]) -> list[str]:
        wanted = [str(i) for i in ids if str(i).strip()]
        if not wanted:
            return []
        placeholders = ",".join("?" for _ in wanted)
        found: set[str] = set()
        with self.db.read() as conn:
            for table in ("browser_evidence", "evidence"):
                try:
                    rows = conn.execute(
                        f"SELECT id FROM {table} WHERE session_id = ? "
                        f"AND id IN ({placeholders})",
                        (session_id, *wanted),
                    ).fetchall()
                except sqlite3.Error:
                    continue
                found.update(str(r["id"]) for r in rows)
        return [i for i in wanted if i not in found]

    # --------------------------------------------------------------- profile
    def upsert_profile(
        self,
        session_id: str,
        *,
        asin: str = "",
        marketplace: str = "",
        fields: dict[str, Any] | None = None,
        evidence_ids: Iterable[str] = (),
        note: str = "",
    ) -> dict[str, Any]:
        """Merge book intelligence. Later, richer captures extend earlier ones.

        A field is only overwritten by a non-empty value, so a re-open of the
        page cannot blank what an earlier page carried.
        """
        incoming = dict(fields or {})
        now = iso_now()
        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT * FROM ads_book_profiles WHERE session_id = ?", (session_id,)
            ).fetchone()
            current: dict[str, Any] = {}
            old_evidence: list[str] = []
            if row is not None:
                current = _loads(row["profile"], {})
                old_evidence = _loads(row["evidence_ids"], [])
            merged = dict(current)
            for key, value in incoming.items():
                if value in (None, "", [], {}):
                    continue
                if isinstance(value, dict) and isinstance(merged.get(key), dict):
                    merged[key] = {**merged[key], **value}
                elif isinstance(value, list) and isinstance(merged.get(key), list):
                    seen = {json.dumps(x, sort_keys=True, default=str) for x in merged[key]}
                    for item in value:
                        marker = json.dumps(item, sort_keys=True, default=str)
                        if marker not in seen:
                            merged[key].append(item)
                            seen.add(marker)
                else:
                    merged[key] = value
            evidence = list(dict.fromkeys([*old_evidence, *[str(i) for i in evidence_ids if str(i).strip()]]))
            if asin:
                merged["asin"] = parse_asin(asin) or asin
            if marketplace:
                merged["marketplace"] = marketplace
            if note:
                merged.setdefault("notes", [])
                if isinstance(merged["notes"], list) and note not in merged["notes"]:
                    merged["notes"].append(note)
            columns = {**merged, "notes": merged.get("notes") or []}
            conn.execute(
                """
                INSERT INTO ads_book_profiles
                    (session_id, asin, marketplace, title, subtitle, author,
                     price, formats, categories, bsr, reviews, description,
                     positioning, cover_url, profile, evidence_ids,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    asin=excluded.asin, marketplace=excluded.marketplace,
                    title=excluded.title, subtitle=excluded.subtitle,
                    author=excluded.author, price=excluded.price,
                    formats=excluded.formats, categories=excluded.categories,
                    bsr=excluded.bsr, reviews=excluded.reviews,
                    description=excluded.description,
                    positioning=excluded.positioning,
                    cover_url=excluded.cover_url, profile=excluded.profile,
                    evidence_ids=excluded.evidence_ids, updated_at=excluded.updated_at
                """,
                (
                    session_id,
                    str(merged.get("asin") or "")[:20],
                    str(merged.get("marketplace") or "")[:12],
                    str(merged.get("title") or "")[:600],
                    str(merged.get("subtitle") or "")[:600],
                    str(merged.get("author") or "")[:300],
                    str(merged.get("price") or "")[:60],
                    json.dumps(_json_list(merged.get("formats"))),
                    json.dumps(_json_list(merged.get("categories"))),
                    json.dumps(merged.get("bsr") if isinstance(merged.get("bsr"), (dict, list)) else (merged.get("bsr") or "")),
                    json.dumps(merged.get("reviews") if isinstance(merged.get("reviews"), (dict, list)) else (merged.get("reviews") or "")),
                    str(merged.get("description") or ""),
                    str(merged.get("positioning") or ""),
                    str(merged.get("cover_url") or "")[:1000],
                    json.dumps(columns, default=str),
                    json.dumps(evidence),
                    str((row["created_at"] if row is not None else now)),
                    now,
                ),
            )
        return self.profile(session_id) or {}

    def profile(self, session_id: str) -> dict[str, Any] | None:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM ads_book_profiles WHERE session_id = ?", (session_id,)
            ).fetchone()
        if row is None:
            return None
        return {
            "asin": row["asin"] or "",
            "marketplace": row["marketplace"] or "",
            "title": row["title"] or "",
            "subtitle": row["subtitle"] or "",
            "author": row["author"] or "",
            "price": row["price"] or "",
            "formats": _loads(row["formats"], []),
            "categories": _loads(row["categories"], []),
            "bsr": _loads(row["bsr"], []),
            "reviews": _loads(row["reviews"], []),
            "description": row["description"] or "",
            "positioning": row["positioning"] or "",
            "cover_url": row["cover_url"] or "",
            "profile": _loads(row["profile"], {}),
            "evidence_ids": _loads(row["evidence_ids"], []),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    # -------------------------------------------------------------- keywords
    def merge_keywords(
        self,
        session_id: str,
        items: Iterable[Any],
        *,
        phase: str = "",
        default_marketplace: str = "",
        verify_evidence: bool = True,
    ) -> dict[str, Any]:
        """Insert or update keyword records, deduplicated and assessed.

        Returns counts: added, updated, qualified, rejected, skipped.
        """
        out = {"added": 0, "updated": 0, "qualified": 0, "rejected": 0,
               "skipped": 0, "keywords": []}
        for raw in items:
            record = _keyword_record(raw, default_marketplace=default_marketplace)
            if not record:
                out["skipped"] += 1
                continue
            keyword = record["keyword"]
            mkt = record["marketplace"]
            key = normalize_keyword(keyword)
            ids = record["evidence_ids"]
            valid = (
                self._evidence_ids_exist(session_id, ids)
                if verify_evidence and ids else (not verify_evidence and bool(ids))
            )
            assessment = assess(record, evidence_valid=bool(valid))
            now = iso_now()
            with self.db.tx() as conn:
                row = conn.execute(
                    "SELECT * FROM ads_keywords WHERE session_id = ? "
                    "AND keyword_key = ? AND marketplace = ?",
                    (session_id, key, mkt),
                ).fetchone()
                notes = list(assessment.notes)
                if row is not None:
                    old_notes = _loads(row["notes"], [])
                    notes = list(dict.fromkeys([*old_notes, *notes]))
                    old_ids = _loads(row["evidence_ids"], [])
                    evidence = list(dict.fromkeys([*old_ids, *ids]))
                    # A verified (qualified) row is only re-judged by a new
                    # verification with evidence; a bare restatement cannot
                    # downgrade it.
                    if row["status"] == "qualified" and not ids:
                        out["updated"] += 1
                        continue
                    origin = str(record.get("origin") or row["origin"] or "")
                    observations = _loads(row["observations"], {})
                    observations.update(record["observations"])
                    conn.execute(
                        """
                        UPDATE ads_keywords SET
                            keyword=?, status=?, classification=?, score=?,
                            relevance=?, intent=?, competition=?,
                            review_competition=?, bsr_strength=?,
                            opportunity=?, match_types=?, rejection_reason=?,
                            origin=?, evidence_ids=?, observations=?,
                            notes=?, last_verified=?, raw=?
                        WHERE id=?
                        """,
                        (
                            keyword, assessment.status, assessment.classification,
                            assessment.score, assessment.relevance,
                            assessment.intent, assessment.competition,
                            assessment.review_competition, assessment.bsr_strength,
                            assessment.opportunity, json.dumps(assessment.match_types),
                            assessment.rejection_reason, origin, json.dumps(evidence),
                            json.dumps(observations), json.dumps(notes), now,
                            json.dumps(record.get("raw") or {}, default=str),
                            int(row["id"]),
                        ),
                    )
                    out["updated"] += 1
                else:
                    conn.execute(
                        """
                        INSERT INTO ads_keywords
                            (session_id, keyword, keyword_key, marketplace,
                             status, classification, score, relevance, intent,
                             competition, review_competition, bsr_strength,
                             opportunity, match_types, rejection_reason, origin,
                             evidence_ids, observations, notes, first_seen,
                             last_verified, raw, phase)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                                ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            session_id, keyword, key, mkt, assessment.status,
                            assessment.classification, assessment.score,
                            assessment.relevance, assessment.intent,
                            assessment.competition, assessment.review_competition,
                            assessment.bsr_strength, assessment.opportunity,
                            json.dumps(assessment.match_types),
                            assessment.rejection_reason,
                            str(record.get("origin") or ""), json.dumps(ids),
                            json.dumps(record["observations"]), json.dumps(notes),
                            now, now,
                            json.dumps(record.get("raw") or {}, default=str),
                            str(phase or ""),
                        ),
                    )
                    out["added"] += 1
            if assessment.status == "qualified":
                out["qualified"] += 1
            else:
                out["rejected"] += 1
            out["keywords"].append(
                {
                    "keyword": keyword,
                    "marketplace": mkt,
                    "status": assessment.status,
                    "classification": assessment.classification,
                    "score": assessment.score,
                    "reason": assessment.rejection_reason,
                }
            )
        return out

    def keywords(
        self, session_id: str, *, status: str | None = None, limit: int = 2000
    ) -> list[AdsKeyword]:
        q = "SELECT * FROM ads_keywords WHERE session_id = ?"
        params: list[Any] = [session_id]
        if status:
            q += " AND status = ?"
            params.append(status)
        q += " ORDER BY score DESC, keyword ASC LIMIT ?"
        params.append(int(limit))
        with self.db.read() as conn:
            rows = conn.execute(q, params).fetchall()
        return [self._keyword_row(r) for r in rows]

    def count(self, session_id: str, status: str | None = None) -> int:
        q = "SELECT COUNT(*) AS n FROM ads_keywords WHERE session_id = ?"
        params: list[Any] = [session_id]
        if status:
            q += " AND status = ?"
            params.append(status)
        with self.db.read() as conn:
            row = conn.execute(q, params).fetchone()
        return int(row["n"] or 0) if row else 0

    def _keyword_row(self, row: sqlite3.Row) -> AdsKeyword:
        return AdsKeyword(
            id=int(row["id"]),
            session_id=row["session_id"],
            keyword=row["keyword"],
            marketplace=row["marketplace"],
            status=row["status"],
            classification=row["classification"],
            score=float(row["score"] or 0.0),
            relevance=row["relevance"],
            intent=row["intent"],
            competition=row["competition"],
            review_competition=row["review_competition"],
            bsr_strength=row["bsr_strength"],
            opportunity=row["opportunity"],
            match_types=_loads(row["match_types"], []),
            rejection_reason=row["rejection_reason"] or "",
            origin=row["origin"] or "",
            evidence_ids=_loads(row["evidence_ids"], []),
            observations=_loads(row["observations"], {}),
            notes=_loads(row["notes"], []),
            first_seen=row["first_seen"],
            last_verified=row["last_verified"],
        )

    # --------------------------------------------------------------- targets
    def record_target(
        self,
        session_id: str,
        *,
        kind: str,
        value: str,
        rationale: str = "",
        confidence: float = 0.0,
        evidence_ids: Iterable[str] = (),
        verify_evidence: bool = True,
    ) -> AdsTarget | None:
        kind_n = str(kind or "").strip().lower()
        if kind_n not in TARGET_KINDS:
            return None
        raw = " ".join(str(value or "").split())
        if kind_n == "competitor_asin":
            raw = parse_asin(raw)
        if not raw:
            return None
        ids = [str(i) for i in evidence_ids if str(i).strip()]
        if verify_evidence and ids:
            ids = [i for i in ids if not self.missing_evidence(session_id, [i])]
        now = iso_now()
        with self.db.tx() as conn:
            conn.execute(
                """
                INSERT INTO ads_targets
                    (session_id, kind, value, rationale, confidence,
                     evidence_ids, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, kind, value) DO UPDATE SET
                    rationale = CASE WHEN excluded.rationale != ''
                                     THEN excluded.rationale ELSE ads_targets.rationale END,
                    confidence = MAX(ads_targets.confidence, excluded.confidence),
                    evidence_ids = excluded.evidence_ids
                """,
                (session_id, kind_n, raw[:400], str(rationale or "")[:2000],
                 parse_confidence(confidence), json.dumps(ids), now),
            )
            row = conn.execute(
                "SELECT * FROM ads_targets WHERE session_id = ? AND kind = ? AND value = ?",
                (session_id, kind_n, raw[:400]),
            ).fetchone()
        return self._target_row(row) if row else None

    def targets(self, session_id: str, kind: str | None = None) -> list[AdsTarget]:
        q = "SELECT * FROM ads_targets WHERE session_id = ?"
        params: list[Any] = [session_id]
        if kind:
            q += " AND kind = ?"
            params.append(kind)
        q += " ORDER BY confidence DESC, id ASC"
        with self.db.read() as conn:
            rows = conn.execute(q, params).fetchall()
        return [self._target_row(r) for r in rows]

    def _target_row(self, row: sqlite3.Row) -> AdsTarget:
        return AdsTarget(
            id=int(row["id"]), kind=row["kind"], value=row["value"],
            rationale=row["rationale"] or "",
            confidence=float(row["confidence"] or 0.0),
            evidence_ids=_loads(row["evidence_ids"], []),
            created_at=row["created_at"],
        )

    # ----------------------------------------------------------------- state
    def state(self, session_id: str) -> dict[str, Any]:
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM ads_state WHERE session_id = ?", (session_id,)
            ).fetchone()
        if row is None:
            return {"exhausted": False, "note": "", "updated_at": ""}
        return {
            "exhausted": bool(int(row["exhausted"] or 0)),
            "note": row["note"] or "",
            "updated_at": row["updated_at"],
        }

    def set_exhausted(self, session_id: str, note: str = "", *, exhausted: bool = True) -> dict[str, Any]:
        now = iso_now()
        with self.db.tx() as conn:
            conn.execute(
                """
                INSERT INTO ads_state (session_id, exhausted, note, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    exhausted=excluded.exhausted, note=excluded.note,
                    updated_at=excluded.updated_at
                """,
                (session_id, 1 if exhausted else 0, str(note or "")[:2000], now),
            )
        return self.state(session_id)

    # ------------------------------------------------------------ enforcement
    def qualification(self, session_id: str, minimum: int) -> dict[str, Any]:
        """The honest state of the owner's minimum."""
        minimum = max(0, int(minimum or 0))
        qualified = self.count(session_id, "qualified")
        state = self.state(session_id)
        met = minimum == 0 or qualified >= minimum
        return {
            "minimum": minimum,
            "qualified": qualified,
            "discovered": self.count(session_id),
            "rejected": self.count(session_id, "rejected"),
            "met": met,
            "shortfall": max(0, minimum - qualified) if not met else 0,
            "exhausted": bool(state["exhausted"]),
            "exhaustion_note": state["note"],
        }

    def minimum_satisfied(self, session_id: str, minimum: int) -> bool:
        """True when the phase may stop hunting: target met or sources exhausted."""
        info = self.qualification(session_id, minimum)
        return info["met"] or info["exhausted"]

    # ---------------------------------------------------------------- output
    def groups(self, session_id: str) -> dict[str, Any]:
        """Ranked, classified keywords with one-tap copy blocks."""
        keywords = self.keywords(session_id)
        qualified = [k for k in keywords if k.status == "qualified"]
        rejected = [k for k in keywords if k.status == "rejected"]
        by_class: dict[str, list[dict[str, Any]]] = {c: [] for c in CLASSIFICATIONS}
        for k in qualified:
            by_class.setdefault(k.classification, []).append(k.to_dict())

        by_match: dict[str, list[str]] = {m: [] for m in MATCH_TYPES}
        for k in qualified:
            for m in k.match_types or ["exact"]:
                by_match.setdefault(m, []).append(k.keyword)

        copy: dict[str, str] = {}
        for m in MATCH_TYPES:
            copy[m] = "\n".join(render_match(k, m) for k in by_match.get(m, []))
        for name in CLASSIFICATIONS:
            copy[f"group_{name}"] = "\n".join(
                k["keyword"] for k in by_class.get(name, [])
            )
        copy["combined"] = "\n".join(k.keyword for k in qualified)

        targets = self.targets(session_id)
        return {
            "qualified": [k.to_dict() for k in qualified],
            "rejected": [k.to_dict() for k in rejected],
            "discovered": [k.to_dict() for k in keywords if k.status == "discovered"],
            "by_classification": by_class,
            "by_match_type": by_match,
            "copy": copy,
            "competitor_asins": [
                t.to_dict() for t in targets if t.kind == "competitor_asin"
            ],
            "categories": [t.to_dict() for t in targets if t.kind == "category"],
            "negative_keywords": [
                t.to_dict() for t in targets if t.kind == "negative_keyword"
            ],
        }

    def report(
        self, session_id: str, asin: str = "", minimum: int = 0
    ) -> dict[str, Any]:
        """The whole ads record, exactly as the dashboard and endpoints read it."""
        profile = self.profile(session_id)
        qualification = self.qualification(session_id, minimum)
        groups = self.groups(session_id)
        return {
            "session_id": session_id,
            "mode": ADS_MODE,
            "asin": asin or (profile.get("asin") if profile else "") or "",
            "minimum_keywords": int(minimum or 0),
            "qualification": qualification,
            "profile": profile,
            "targets": [t.to_dict() for t in self.targets(session_id)],
            **groups,
            "honesty": {
                "search_volume": "never measured or invented in this run",
                "autocomplete": "read as buyer-intent language, never as volume",
                "shortfall": (
                    f"{qualification['shortfall']} verified keyword(s) short of the "
                    f"requested {qualification['minimum']}"
                    + (
                        "; discovery was reported exhausted — "
                        + (qualification["exhaustion_note"] or "no note given")
                        if qualification["exhausted"] else
                        "; discovery was NOT reported exhausted, so more sources remain"
                    )
                    if qualification["shortfall"] else ""
                ),
            },
        }

    def markdown(self, session_id: str, *, asin: str = "", minimum: int = 0) -> str:
        """A plain-text plan the owner can read or export."""
        data = self.report(session_id, asin=asin, minimum=minimum)
        lines: list[str] = ["# Amazon Ads keyword plan", ""]
        if data["asin"]:
            lines.append(f"- Book ASIN: {data['asin']}")
        q = data["qualification"]
        lines.append(
            f"- Verified keywords: {q['qualified']} of {q['minimum']} requested"
            + (f" — SHORTFALL of {q['shortfall']}" if q["shortfall"] else "")
        )
        if q["exhausted"]:
            lines.append(f"- Discovery exhausted: {q['exhaustion_note'] or 'no note given'}")
        if data["profile"] and data["profile"].get("title"):
            lines.append(f"- Book: {data['profile']['title']}")
        lines.append("")
        for name in CLASSIFICATIONS:
            rows = data["by_classification"].get(name) or []
            if not rows:
                continue
            lines.append(f"## {name.title()} opportunity ({len(rows)})")
            for k in rows:
                lines.append(
                    f"- {k['keyword']} — score {k['score']:.2f}; "
                    f"exact/phrase/broad: {', '.join(k['match_types']) or '—'}"
                )
                if k["observations"]:
                    lines.append(
                        "  - measured: "
                        + ", ".join(f"{key}={value}" for key, value in k["observations"].items())
                    )
            lines.append("")
        if data["copy"]["combined"]:
            lines += ["## Combined keyword list (copy all)", "", "```",
                      data["copy"]["combined"], "```", ""]
        for m in MATCH_TYPES:
            if data["copy"][m]:
                lines += [f"## {m.title()} match (copy all)", "", "```",
                          data["copy"][m], "```", ""]
        if data["negative_keywords"]:
            lines += ["## Negative keywords", ""]
            lines += [f"- {t['value']} — {t['rationale']}" for t in data["negative_keywords"]]
            lines.append("")
        if data["competitor_asins"]:
            lines += ["## Competitor ASINs (product targeting)", ""]
            lines += [f"- {t['value']} — {t['rationale']}" for t in data["competitor_asins"]]
            lines.append("")
        if data["categories"]:
            lines += ["## Categories (category targeting)", ""]
            lines += [f"- {t['value']} — {t['rationale']}" for t in data["categories"]]
            lines.append("")
        rejected = data["rejected"]
        if rejected:
            lines += [f"## Rejected keywords ({len(rejected)})", ""]
            lines += [f"- {k['keyword']} — {k['rejection_reason']}" for k in rejected[:200]]
            lines.append("")
        return "\n".join(lines).strip() + "\n"


def _keyword_record(raw: Any, *, default_marketplace: str = "") -> dict[str, Any] | None:
    """Normalise one model- or owner-supplied keyword record."""
    if isinstance(raw, str):
        record: dict[str, Any] = {"keyword": raw}
    elif isinstance(raw, dict):
        record = dict(raw)
    else:
        return None
    keyword = " ".join(str(record.get("keyword") or record.get("term") or "").split())
    if not keyword:
        return None
    # Amazon keywords are case-insensitive: store one canonical spelling so
    # "Grief Journal" and "grief journal" can never become two rows or two
    # lines in a copy block.
    record["keyword"] = (normalize_keyword(keyword) or keyword)[:300]
    record["marketplace"] = str(
        record.get("marketplace") or default_marketplace or ""
    ).strip().lower()[:12]
    observations = record.get("observations")
    # The prompt contract names the field 'observed'; accept both spellings so
    # the measurements are never dropped over one word.
    if not observations:
        observations = record.get("observed")
    if isinstance(observations, str):
        try:
            observations = json.loads(observations)
        except ValueError:
            observations = {}
    record["observations"] = observations if isinstance(observations, dict) else {}
    # Also accept flat measurement keys on the record itself.
    for key in ("result_count", "total_results", "average_reviews",
                "avg_reviews", "best_bsr", "median_bsr"):
        if key in record and key not in record["observations"]:
            record["observations"][key] = record[key]
    record["evidence_ids"] = [
        str(x) for x in _json_list(record.get("evidence_ids") or record.get("evidence") or [])
        if str(x).strip()
    ]
    record["raw"] = record.get("raw") if isinstance(record.get("raw"), dict) else {
        k: v for k, v in record.items() if k not in ("raw",)
    }
    return record


# --------------------------------------------------------------------------- #
# Reply ingestion — the AI may report findings from ANY phase
# --------------------------------------------------------------------------- #
_ADS_PROFILE_KEYS = (
    "ads_book_profile", "ads_profile", "book_profile",
)
_ADS_KEYWORD_KEYS = (
    "ads_keywords", "ads_verified_keywords", "keywords_verified",
    "verified_keywords", "keyword_verifications", "ads_keyword_records",
)
_ADS_TARGET_KEYS = ("ads_targets", "ads_advertising_targets", "advertising_targets")
_ADS_EXHAUSTED_KEYS = ("ads_exhausted", "ads_discovery_exhausted", "discovery_exhausted")


def ingest_reply(
    store: AdsStore,
    session_id: str,
    content: dict[str, Any],
    *,
    phase: str = "",
    default_marketplace: str = "",
) -> dict[str, Any]:
    """Take whatever ads findings a reply carries and record them.

    Deliberately forgiving about WHICH key the model used, and about whether
    the reply was an explore step or a commit: ads findings are useful from
    any phase, and stopping the model from reporting them because it named the
    field differently would be a hardcoded limit on the research.
    """
    content = content if isinstance(content, dict) else {}
    out: dict[str, Any] = {
        "profile": False, "keywords": None, "targets": 0,
        "exhausted": False, "minimum_note": "",
    }

    profile_payload = None
    for key in _ADS_PROFILE_KEYS:
        if content.get(key):
            profile_payload = content[key]
            break
    if isinstance(profile_payload, list) and profile_payload and isinstance(profile_payload[0], dict):
        profile_payload = profile_payload[0]
    if isinstance(profile_payload, dict):
        fields = dict(profile_payload)
        evidence = _json_list(fields.pop("evidence_ids", [])) + _json_list(fields.pop("evidence", []))
        asin = str(fields.pop("asin", "") or "")
        marketplace = str(fields.pop("marketplace", "") or default_marketplace)
        note = fields.pop("note", "")
        notes = fields.pop("notes", "")
        if not note:
            if isinstance(notes, list):
                note = "; ".join(str(x) for x in notes if str(x).strip())
            else:
                note = str(notes or "")
        store.upsert_profile(
            session_id, asin=asin, marketplace=marketplace,
            fields=fields, evidence_ids=[str(e) for e in evidence if str(e).strip()],
            note=note if isinstance(note, str) else "",
        )
        out["profile"] = True

    keyword_items: list[Any] = []
    for key in _ADS_KEYWORD_KEYS:
        value = content.get(key)
        if not value:
            continue
        if isinstance(value, (list, tuple)):
            keyword_items.extend(value)
        elif isinstance(value, dict):
            # {"kw one": {...}, "kw two": "note"} is also accepted.
            for name, payload in value.items():
                if isinstance(payload, dict):
                    keyword_items.append({"keyword": name, **payload})
                else:
                    keyword_items.append({"keyword": name})
        else:
            keyword_items.append(str(value))
    if keyword_items:
        out["keywords"] = store.merge_keywords(
            session_id, keyword_items, phase=phase,
            default_marketplace=default_marketplace,
        )

    target_items: list[Any] = []
    for key in _ADS_TARGET_KEYS:
        value = content.get(key)
        if isinstance(value, list):
            target_items.extend(value)
        elif isinstance(value, dict):
            target_items.append(value)
    for item in target_items:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or item.get("type") or "").strip().lower()
        if kind in ("asin", "competitor"):
            kind = "competitor_asin"
        if kind in ("negative", "negative_keyword_suggestion", "negative_keywords"):
            kind = "negative_keyword"
        if store.record_target(
            session_id, kind=kind, value=str(item.get("value") or item.get("asin") or item.get("keyword") or ""),
            rationale=str(item.get("rationale") or item.get("why") or ""),
            confidence=parse_confidence(item.get("confidence")),
            evidence_ids=[str(e) for e in _json_list(item.get("evidence_ids") or item.get("evidence") or [])],
        ):
            out["targets"] += 1

    for key in _ADS_EXHAUSTED_KEYS:
        value = content.get(key)
        if value:
            note = str(value.get("note") if isinstance(value, dict) else (value if isinstance(value, str) else ""))
            store.set_exhausted(session_id, note, exhausted=True)
            out["exhausted"] = True
            break
    note_value = content.get("ads_minimum_note")
    if isinstance(note_value, str) and note_value.strip():
        out["minimum_note"] = note_value.strip()[:500]
    return out


# --------------------------------------------------------------------------- #
# Prompt contract
# --------------------------------------------------------------------------- #
ADS_INSTRUCTION = (
    "AMAZON ADS MANAGER MODE — this run has ONE book and ONE countable goal:\n"
    "- The book is identified by its ASIN in the session brief. Open it, read "
    "it thoroughly (title, subtitle, cover, description, positioning, "
    "content, author, price, formats, categories, BSR, customer reviews) and "
    "record that profile with the key 'ads_book_profile'.\n"
    "- The goal is the requested MINIMUM of independently VERIFIED keywords. "
    "Keep discovering and verifying until it is met. Never weaken verification "
    "to reach the number: if your sources are exhausted, say so with "
    "{\"ads_exhausted\": true, \"note\": \"where you looked and what "
    "stopped you\"} and report the shortfall honestly.\n"
    "- Discover keywords from Amazon autocomplete, competitor books, titles, "
    "subtitles, descriptions, related searches and search-result pages. Read "
    "first-page AND second-page results, and go deeper when the results are "
    "valuable.\n"
    "- Verify EVERY keyword on its own: relevance to this book, buyer intent, "
    "search-result relevance, competitor quality, BSR signals, review "
    "competition and advertising opportunity. Cite the captured evidence ids.\n"
    "- NEVER invent search volume. Autocomplete is intent language, not volume "
    "data. A result count is only Amazon's printed total; the number of rows "
    "you captured is not market size.\n"
    "- Report keywords with the key 'ads_keywords': a list of objects with "
    "keyword, marketplace, relevance (0-1), intent (0-1), opportunity (0-1), "
    "match_types (any of exact/phrase/broad), evidence_ids, observed (or "
    "observations) with result_count / average_reviews / best_bsr when you "
    "measured them, and why when you reject one. Duplicates are merged by the "
    "backend.\n"
    "- Report advertising targets with 'ads_targets': objects of kind "
    "competitor_asin / category / negative_keyword, plus value, rationale and "
    "evidence_ids.\n"
    "- Anything else you invent that contributes to the research is allowed: "
    "extra pages, extra sources, extra actions with a 'purpose'. The actions "
    "listed for a phase are a baseline, not a ceiling.\n"
    "- Addressing tools: 'ads_profile_book' {asin}, 'ads_keywords' {keywords}, "
    "'ads_verify_keyword' {keyword}, 'ads_target' {kind, value, rationale}, "
    "'ads_exhausted' {note}. Use the normal browser and open-research actions "
    "for everything they do not cover.\n"
)



def ads_brief(*, asin: str, minimum: int, marketplace: str = "") -> str:
    """The per-run brief block (given to the model every iteration)."""
    return (
        ADS_INSTRUCTION
        + f"\nTHIS RUN: ASIN {asin or '(unknown)'}"
        + (f" on marketplace {marketplace}" if marketplace else "")
        + f"; required verified keywords: {max(0, int(minimum or 0))}. "
        "The minimum is the owner's target. It never replaces the standard."
    )
