"""Advanced opportunity scoring across eight independent dimensions.

A niche is not one number. It is a profile: is there demand, how hard is the
competition, are readers dissatisfied, is there room to be better, are the
keywords winnable, is the commercial case real, what could go wrong, and how
much of this is actually measured rather than assumed.

Every dimension carries:

- a score in 0..1 (or None when nothing measurable exists),
- a **basis** — `measured` (a page capture), `estimate` (a vendor figure only)
  or `inferred` (a judgment with no measurement behind it),
- the concrete note and evidence ids behind it.

Estimates are never presented as verified facts: a dimension whose only input
is an estimate is scored but labelled `estimate`, and the card's
`measured_share` says how much of the profile is real observation. The
composite is weighted toward demand/competition and is deliberately penalised
when most of the profile is inferred — a confident-sounding dossier built on
nothing does not score well.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

BASIS_MEASURED = "measured"
BASIS_ESTIMATE = "estimate"
BASIS_INFERRED = "inferred"
BASES: tuple[str, ...] = (BASIS_MEASURED, BASIS_ESTIMATE, BASIS_INFERRED)

DIM_DEMAND = "demand"
DIM_COMPETITION = "competition"
DIM_DISSATISFACTION = "reader_dissatisfaction"
DIM_IMPROVEMENT = "improvement_opportunities"
DIM_KEYWORDS = "keyword_potential"
DIM_COMMERCIAL = "commercial_potential"
DIM_RISK = "market_risks"
DIM_CONFIDENCE = "research_confidence"

DIMENSIONS: tuple[str, ...] = (
    DIM_DEMAND, DIM_COMPETITION, DIM_DISSATISFACTION, DIM_IMPROVEMENT,
    DIM_KEYWORDS, DIM_COMMERCIAL, DIM_RISK, DIM_CONFIDENCE,
)

# Composite weights: demand and competition dominate; risk is inverted at use.
_WEIGHTS: dict[str, float] = {
    DIM_DEMAND: 0.22,
    DIM_COMPETITION: 0.18,
    DIM_DISSATISFACTION: 0.12,
    DIM_IMPROVEMENT: 0.12,
    DIM_KEYWORDS: 0.10,
    DIM_COMMERCIAL: 0.12,
    DIM_RISK: 0.06,
    DIM_CONFIDENCE: 0.08,
}

_ESTIMATE_KINDS = frozenset({"kdspy_panel", "book_scout_scan"})


def _clamp(value: float | None) -> float | None:
    if value is None:
        return None
    return round(max(0.0, min(1.0, float(value))), 3)


def _basis_of(kinds: Iterable[str]) -> str:
    kinds = [k for k in kinds if k]
    if not kinds:
        return BASIS_INFERRED
    if any(k not in _ESTIMATE_KINDS for k in kinds):
        return BASIS_MEASURED
    return BASIS_ESTIMATE


@dataclass
class DimensionScore:
    name: str
    score: float | None
    basis: str
    note: str
    evidence_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.name.replace("_", " "),
            "score": self.score,
            "basis": self.basis,
            "note": self.note,
            "evidence_ids": self.evidence_ids[:8],
        }


@dataclass
class ScoreCard:
    candidate_id: str
    niche: str
    dimensions: dict[str, DimensionScore]
    composite: float | None
    measured_share: float
    verdict: str
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "niche": self.niche,
            "dimensions": {
                name: d.to_dict() for name, d in self.dimensions.items()
            },
            "composite": self.composite,
            "measured_share": round(self.measured_share, 3),
            "verdict": self.verdict,
            "summary": self.summary,
        }


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _median(values: list[float]) -> float | None:
    vals = sorted(v for v in values if isinstance(v, (int, float)))
    if not vals:
        return None
    mid = len(vals) // 2
    if len(vals) % 2:
        return float(vals[mid])
    return (vals[mid - 1] + vals[mid]) / 2.0


def score_candidate(
    candidate: Any,
    *,
    claims: Iterable[Any] = (),
    evidence: Iterable[dict[str, Any]] = (),
    whitespace: Any = None,
    verification: Any = None,
    risk_flags: Iterable[str] = (),
    movements: Iterable[Any] = (),
) -> ScoreCard:
    """Build the eight-dimension profile for one candidate. Never raises."""
    ev = [e for e in evidence if isinstance(e, dict)]
    claim_list = list(claims)
    niche = str(_get(candidate, "niche", "") or "")
    cand_id = str(_get(candidate, "id", "") or "")

    kinds = {str(e.get("id") or ""): str(e.get("kind") or "") for e in ev}
    ev_ids = [i for i in kinds if i]

    # ---- measured inputs ------------------------------------------------
    search_totals: list[float] = []
    review_counts: list[float] = []
    prices: list[float] = []
    review_records = 0
    autocomplete_hits = 0
    low_ratings = 0
    estimate_demand: list[float] = []
    for e in ev:
        kind = str(e.get("kind") or "")
        data = e.get("data") if isinstance(e.get("data"), dict) else {}
        if kind == "search_results":
            total = data.get("total_results", data.get("result_count"))
            if isinstance(total, (int, float)) and total >= 0:
                search_totals.append(float(total))
            for r in data.get("results") or []:
                if isinstance(r, dict) and isinstance(r.get("review_count"), (int, float)):
                    review_counts.append(float(r["review_count"]))
        elif kind in ("keyword_research", "autocomplete", "autocomplete_frontier"):
            for kw in data.get("keywords") or []:
                if isinstance(kw, dict) and isinstance(kw.get("total_results"), (int, float)):
                    search_totals.append(float(kw["total_results"]))
            autocomplete_hits += len([
                s for s in (data.get("suggestions") or []) if str(s).strip()
            ])
        elif kind == "product_page":
            if isinstance(data.get("review_count"), (int, float)):
                review_counts.append(float(data["review_count"]))
            price = data.get("price")
            if isinstance(price, (int, float)) and price > 0:
                prices.append(float(price))
            elif isinstance(price, str):
                digits = "".join(ch for ch in price if ch.isdigit() or ch == ".")
                try:
                    if digits:
                        prices.append(float(digits))
                except ValueError:
                    pass
        elif kind in ("kdspy_panel", "book_scout_scan"):
            for key in ("sales_estimate", "monthly_sales", "search_volume"):
                value = data.get(key)
                if isinstance(value, (int, float)):
                    estimate_demand.append(float(value))
        elif kind in ("reviews", "review_research"):
            review_records += 1
            for r in data.get("reviews") or []:
                rating = r.get("rating") if isinstance(r, dict) else None
                if isinstance(rating, (int, float)) and float(rating) <= 2:
                    low_ratings += 1

    ws_score = _clamp(
        _get(whitespace, "score", None)
        if not isinstance(whitespace, dict)
        else whitespace.get("score")
    )
    ws_demand = _get(whitespace, "demand") if not isinstance(whitespace, dict) else whitespace.get("demand")
    ws_competition = _get(whitespace, "competition") if not isinstance(whitespace, dict) else whitespace.get("competition")
    ver_conf = _get(verification, "confidence")
    if ver_conf is None and isinstance(verification, dict):
        ver_conf = verification.get("confidence")

    claim_kinds = [str(_get(c, "kind", "")) for c in claim_list]
    supported = [
        c for c in claim_list
        if str(_get(c, "status", "")) == "supported" and _get(c, "evidence_ids")
    ]
    support_ratio = len(supported) / len(claim_list) if claim_list else 0.0

    dims: dict[str, DimensionScore] = {}

    # ---- demand ---------------------------------------------------------
    demand_basis = _basis_of(kinds[i] for i in kinds)
    if ws_demand is not None:
        dims[DIM_DEMAND] = DimensionScore(
            DIM_DEMAND, _clamp(float(ws_demand)), demand_basis,
            "measured buyer activity and ranking depth" if demand_basis != BASIS_INFERRED
            else "no capture behind the demand reading",
            ev_ids[:8],
        )
    elif review_counts:
        median = _median(review_counts) or 0.0
        dims[DIM_DEMAND] = DimensionScore(
            DIM_DEMAND, _clamp(median / 500.0), demand_basis,
            f"review depth across competitors (median {median:.0f})", ev_ids[:8],
        )
    elif estimate_demand:
        # A vendor figure only: useful orientation, explicitly an estimate.
        peak = max(estimate_demand)
        dims[DIM_DEMAND] = DimensionScore(
            DIM_DEMAND, _clamp(min(1.0, peak / 1500.0)), BASIS_ESTIMATE,
            f"KDSpy sales estimate only ({peak:.0f}/month) — not an observation",
            ev_ids[:8],
        )
    else:
        dims[DIM_DEMAND] = DimensionScore(
            DIM_DEMAND, None, BASIS_INFERRED,
            "no measured demand signal yet", [],
        )

    # ---- competition ----------------------------------------------------
    if ws_competition is not None:
        dims[DIM_COMPETITION] = DimensionScore(
            DIM_COMPETITION, _clamp(float(ws_competition)), demand_basis,
            "review barrier and crowding, from captures", ev_ids[:8],
        )
    elif search_totals:
        median_total = _median(search_totals) or 0.0
        # Fewer competing results is easier: 1k results ≈ 0.8, 100k ≈ 0.12.
        dims[DIM_COMPETITION] = DimensionScore(
            DIM_COMPETITION,
            _clamp(1.0 - (median_total ** 0.4) / 40.0),
            BASIS_MEASURED,
            f"Amazon's printed totals (median {median_total:.0f} results)",
            ev_ids[:8],
        )
    else:
        dims[DIM_COMPETITION] = DimensionScore(
            DIM_COMPETITION, None, BASIS_INFERRED,
            "competition not measured (no printed search total)", [],
        )

    # ---- reader dissatisfaction ----------------------------------------
    complaints = sum(1 for k in claim_kinds if k == "consumer_need")
    if review_records or complaints:
        severity = (low_ratings / max(1, review_records * 5)) if review_records else 0.0
        dims[DIM_DISSATISFACTION] = DimensionScore(
            DIM_DISSATISFACTION,
            _clamp(0.35 + 0.4 * min(1.0, complaints / 5.0) + 0.25 * min(1.0, severity)),
            BASIS_MEASURED if review_records else BASIS_INFERRED,
            f"{complaints} reader-complaint claim(s), {low_ratings} low-star review(s) read",
            ev_ids[:8],
        )
    else:
        dims[DIM_DISSATISFACTION] = DimensionScore(
            DIM_DISSATISFACTION, None, BASIS_INFERRED,
            "reviews not read: dissatisfaction unknown, not assumed", [],
        )

    # ---- improvement opportunities -------------------------------------
    gaps = sum(1 for k in claim_kinds if k == "market_gap")
    dims[DIM_IMPROVEMENT] = DimensionScore(
        DIM_IMPROVEMENT,
        _clamp(0.2 + 0.15 * gaps) if (gaps or claims) else None,
        BASIS_MEASURED if gaps else BASIS_INFERRED,
        f"{gaps} concrete gap claim(s) with evidence" if gaps
        else "no evidence-backed improvement identified",
        ev_ids[:8],
    )

    # ---- keyword potential ---------------------------------------------
    if search_totals or autocomplete_hits:
        winnable = sum(1 for t in search_totals if t <= 1000)
        dims[DIM_KEYWORDS] = DimensionScore(
            DIM_KEYWORDS,
            _clamp(0.2 + 0.5 * (winnable / max(1, len(search_totals)))
                   + min(0.3, autocomplete_hits / 30.0)),
            BASIS_MEASURED,
            f"{len(search_totals)} keyword total(s) measured, {winnable} under 1,000; "
            f"{autocomplete_hits} completion(s)",
            ev_ids[:8],
        )
    else:
        dims[DIM_KEYWORDS] = DimensionScore(
            DIM_KEYWORDS, None, BASIS_INFERRED, "no keyword measured", [],
        )

    # ---- commercial potential ------------------------------------------
    if prices:
        median_price = _median(prices) or 0.0
        dims[DIM_COMMERCIAL] = DimensionScore(
            DIM_COMMERCIAL,
            _clamp(min(1.0, median_price / 15.0) * 0.8 + 0.1),
            BASIS_MEASURED,
            f"price ladder measured (median ${median_price:.2f})", ev_ids[:8],
        )
    else:
        dims[DIM_COMMERCIAL] = DimensionScore(
            DIM_COMMERCIAL, None, BASIS_INFERRED,
            "no price observed: commercial case unmeasured", [],
        )

    # ---- market risks ---------------------------------------------------
    flags = [str(f) for f in risk_flags if str(f).strip()]
    dims[DIM_RISK] = DimensionScore(
        DIM_RISK,
        _clamp(1.0 - 0.25 * len(flags)) if flags or kinds else None,
        BASIS_MEASURED if flags else BASIS_INFERRED,
        ("known risk flags: " + "; ".join(flags[:4])) if flags
        else "no blocking risk screening recorded",
        [],
    )

    # ---- research confidence -------------------------------------------
    if claim_list:
        dims[DIM_CONFIDENCE] = DimensionScore(
            DIM_CONFIDENCE,
            _clamp(0.5 * support_ratio + 0.5 * float(ver_conf or 0.0)),
            BASIS_MEASURED if support_ratio > 0 else BASIS_INFERRED,
            f"{len(supported)}/{len(claim_list)} claims carry evidence; "
            f"verification confidence {float(ver_conf or 0.0):.2f}",
            [],
        )
    else:
        dims[DIM_CONFIDENCE] = DimensionScore(
            DIM_CONFIDENCE, None, BASIS_INFERRED, "no claims registered", [],
        )

    # ---- composite ------------------------------------------------------
    total_weight = 0.0
    weighted = 0.0
    measured_weight = 0.0
    for name, d in dims.items():
        if d.score is None:
            continue
        w = _WEIGHTS[name]
        total_weight += w
        weighted += w * d.score
        if d.basis == BASIS_MEASURED:
            measured_weight += w
    composite = _clamp(weighted / total_weight) if total_weight else None
    measured_share = (measured_weight / total_weight) if total_weight else 0.0
    if composite is not None and measured_share < 0.5:
        # A profile mostly built on inference is not a confident one.
        composite = _clamp(composite * (0.6 + 0.4 * measured_share))

    if composite is None:
        verdict = "unscored"
    elif composite >= 0.62:
        verdict = "strong"
    elif composite >= 0.45:
        verdict = "promising"
    elif composite >= 0.3:
        verdict = "marginal"
    else:
        verdict = "weak"
    summary = (
        f"{verdict} ({composite:.2f})" if composite is not None else "unscored"
    ) + f" · {measured_share:.0%} measured"
    return ScoreCard(
        candidate_id=cand_id,
        niche=niche,
        dimensions=dims,
        composite=composite,
        measured_share=measured_share,
        verdict=verdict,
        summary=summary,
    )


def compare_cards(cards: Iterable[ScoreCard]) -> list[dict[str, Any]]:
    """Ranking rows for the comparison view (strongest first)."""
    rows = [
        {
            "candidate_id": c.candidate_id,
            "niche": c.niche,
            "composite": c.composite,
            "measured_share": round(c.measured_share, 3),
            "verdict": c.verdict,
            "weakest": _weakest(c),
            "strongest": _strongest(c),
        }
        for c in cards
    ]
    rows.sort(key=lambda r: (r["composite"] is None, -(r["composite"] or 0.0)))
    return rows


def _weakest(card: ScoreCard) -> str | None:
    scored = [
        (name, d.score) for name, d in card.dimensions.items() if d.score is not None
    ]
    if not scored:
        return None
    name = min(scored, key=lambda p: p[1])[0]
    return name.replace("_", " ")


def _strongest(card: ScoreCard) -> str | None:
    scored = [
        (name, d.score) for name, d in card.dimensions.items() if d.score is not None
    ]
    if not scored:
        return None
    name = max(scored, key=lambda p: p[1])[0]
    return name.replace("_", " ")
