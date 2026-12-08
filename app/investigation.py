"""Adaptive investigation: spend the research where the doubt is.

Not every candidate deserves the same amount of work. A candidate whose
evidence is complete, corroborated and uncontested needs no further passes; a
candidate with a missing measurement, a contradicted claim or an unresolved
critic challenge needs more — and a strong candidate with one open question is
worth more than a weak one with none.

This module allocates research deterministically:

- **priority** is computed per candidate from strength (headroom, verification
  confidence, verified status) plus unresolved weight (missing demand,
  competition or review evidence, contradicted claims, critic challenges,
  unresolved gap claims),
- **allocation** splits a bounded capacity across candidates by priority,
  giving every candidate with an unresolved question at least one slot,
- **unresolved questions** are concrete strings the researcher can act on
  ("demand total never measured for this niche", "critic doubts X").
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

_GAP_KINDS = frozenset({"demand", "competition", "consumer_need", "market_gap"})


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


@dataclass
class InvestigationTarget:
    candidate_id: str
    niche: str
    priority: float
    strength: float
    unresolved: float
    gaps: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "niche": self.niche,
            "priority": round(self.priority, 3),
            "strength": round(self.strength, 3),
            "unresolved": round(self.unresolved, 3),
            "gaps": self.gaps[:12],
            "reasons": self.reasons[:12],
        }


def unresolved_questions(
    candidate: Any,
    *,
    claims: Iterable[Any] = (),
    evidence_kinds: set[str] | None = None,
    critic_verdict: Any = None,
    critic_reasons: Iterable[str] = (),
) -> list[str]:
    """The concrete open questions for one candidate, most actionable first."""
    kinds = set(evidence_kinds or ())
    out: list[str] = []
    if "search_results" not in kinds and "keyword_research" not in kinds:
        out.append("demand/competition total never measured on a live search page")
    if not kinds & {"product_page", "reviews", "review_research"}:
        out.append("competitor product pages and reviews not read")
    if "autocomplete" not in kinds and "autocomplete_frontier" not in kinds:
        out.append("no autocomplete completions captured for keyword validation")

    by_kind: dict[str, list[Any]] = {}
    for claim in claims:
        by_kind.setdefault(str(_get(claim, "kind", "")), []).append(claim)
    for kind in _GAP_KINDS:
        rows = by_kind.get(kind) or []
        supported = [
            c for c in rows
            if str(_get(c, "status", "")) == "supported" and _get(c, "evidence_ids")
        ]
        if rows and not supported:
            out.append(f"{kind.replace('_', ' ')} claim(s) exist but none is evidence-supported")
    contradicted = [
        c for c in claims if str(_get(c, "status", "")) == "contradicted"
    ]
    for claim in contradicted[:2]:
        out.append(f"contradicted claim to resolve: {str(_get(claim, 'statement', ''))[:120]}")

    verdict = str(
        critic_verdict if isinstance(critic_verdict, str)
        else _get(critic_verdict, "verdict", "") or ""
    ).lower()
    if verdict in ("doubt", "disprove"):
        out.append(f"independent critic returned '{verdict}' — settle its challenge")
    for reason in list(critic_reasons)[:2]:
        if reason:
            out.append(f"critic concern: {reason[:160]}")
    return out


def assess(
    candidates: Iterable[Any],
    *,
    claims_by_candidate: dict[str, list[Any]],
    evidence_kinds_by_candidate: dict[str, set[str]],
    whitespace_by_candidate: dict[str, Any] | None = None,
    verification_by_candidate: dict[str, Any] | None = None,
    critic_verdicts: dict[str, Any] | None = None,
    critic_reasons: dict[str, list[str]] | None = None,
) -> list[InvestigationTarget]:
    """Rank candidates by how much further work would actually pay."""
    ws = whitespace_by_candidate or {}
    ver = verification_by_candidate or {}
    crit = critic_verdicts or {}
    reasons_map = critic_reasons or {}
    targets: list[InvestigationTarget] = []
    for cand in candidates:
        cid = str(_get(cand, "id", "") or "")
        status = str(_get(cand, "status", "") or "")
        headroom = _get(ws.get(cid), "score")
        confidence = _get(ver.get(cid), "confidence") or 0.0
        strength = 0.45 * float(headroom or 0.0) + 0.45 * float(confidence or 0.0)
        if status == "verified":
            strength += 0.10
        strength = max(0.0, min(1.0, strength))

        gaps = unresolved_questions(
            cand,
            claims=claims_by_candidate.get(cid) or [],
            evidence_kinds=evidence_kinds_by_candidate.get(cid) or set(),
            critic_verdict=crit.get(cid),
            critic_reasons=reasons_map.get(cid) or [],
        )
        unresolved = min(1.0, len(gaps) / 5.0)
        priority = round(0.6 * strength + 0.4 * unresolved, 4)
        reasons: list[str] = []
        if status != "verified":
            reasons.append(f"status {status or 'unknown'}")
        if headroom is None:
            reasons.append("headroom unmeasured")
        if gaps:
            reasons.append(f"{len(gaps)} unresolved question(s)")
        targets.append(
            InvestigationTarget(
                candidate_id=cid,
                niche=str(_get(cand, "niche", "") or ""),
                priority=priority,
                strength=strength,
                unresolved=unresolved,
                gaps=gaps,
                reasons=reasons,
            )
        )
    targets.sort(key=lambda t: t.priority, reverse=True)
    return targets


def allocate(
    targets: Iterable[InvestigationTarget], *, capacity: int
) -> dict[str, int]:
    """Split a bounded number of extra iterations across the targets.

    Every target with an unresolved question gets one slot before any target
    gets a second, so breadth of doubt is covered first; remaining slots then
    follow priority (strong candidates with open questions).
    """
    capacity = max(0, int(capacity))
    ordered = sorted(targets, key=lambda t: t.priority, reverse=True)
    allocation: dict[str, int] = {t.candidate_id: 0 for t in ordered}
    if capacity == 0 or not ordered:
        return allocation
    for t in ordered:
        if capacity <= 0:
            break
        if t.gaps:
            allocation[t.candidate_id] = 1
            capacity -= 1
    while capacity > 0:
        progressed = False
        for t in ordered:
            if capacity <= 0:
                break
            if allocation[t.candidate_id] and t.priority >= 0.45:
                allocation[t.candidate_id] += 1
                capacity -= 1
                progressed = True
        if not progressed:
            break
    return allocation


def directive_lines(targets: Iterable[InvestigationTarget], *, limit: int = 6) -> list[str]:
    """Model-facing allocation note: where the next passes should go and why."""
    out: list[str] = []
    for t in list(targets)[:limit]:
        if not t.gaps:
            continue
        out.append(
            f"{t.niche} (priority {t.priority:.2f}): " + "; ".join(t.gaps[:3])
        )
    return out
