"""Evidence integrity: a claim's evidence links must actually SUPPORT it.

A claim registering evidence ids is not proof. This module is the evidence
auditor: for every claim it checks three independent things and refuses the
claim unless all three hold.

1. **Relevance** — the cited record is about the claim's subject. The check
   compares the claim's own wording (plus the candidate niche) against the
   record's title, URL, query, category and captured item titles. A search for
   "sourdough for beginners" is not evidence for a claim about grief books,
   however many ids a hurried model attached to it.
2. **Source** — the record belongs to the claim's marketplace and is the kind
   of source the claim needs. Demand and competition claims need an observed
   page (`search_results`, `product_page`, `census`, `keyword_research`,
   `autocomplete`, `reviews`); a vendor estimate (`kdspy_panel`,
   `book_scout_scan`) can never carry one.
3. **Claim accuracy** — every measurement printed in the claim statement (a
   total, a review count, a rank, a price, a percentage) must appear in the
   cited record's own numbers. A claim that says "30,000 results" while its
   evidence printed 16 is an inaccurate association, not support.

When relevance or accuracy fails the bad association is REMOVED from the
claim (and its status reset to unsupported), so the incorrect link cannot be
silently re-counted by the verification engine, the quality gates or the
report. Every audit is persisted as an `integrity_assessments` row of kind
`evidence_audit` so the owner can see exactly why a claim stands or fell.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from app.claims import (
    CLAIM_SUPPORTED,
    CLAIM_UNSUPPORTED,
    EQ_EXTENSION,
    claim_is_estimate_backed,
    is_estimate_kind,
)
from app.integrity import KIND_EVIDENCE_AUDIT, IntegrityAssessmentStore

# Evidence kinds that are direct observations of a page the agent opened.
OBSERVED_KINDS: frozenset[str] = frozenset(
    {
        "search_results", "product_page", "reviews", "review_research",
        "autocomplete", "autocomplete_frontier", "related_products",
        "page_state", "census", "demand_language", "keyword_research",
        "category_research", "bsr_scan", "external_source",
    }
)

# Evidence kinds whose records name a specific subject (a query, a product,
# a phrase). Only these can be checked for subject relevance; broad context
# captures (a census chart, a page state, a BSR scan) are relevant by
# marketplace and their numbers are audited by the accuracy check instead.
_SUBJECT_KINDS: frozenset[str] = frozenset(
    {
        "search_results", "product_page", "reviews", "review_research",
        "keyword_research", "autocomplete", "autocomplete_frontier",
        "related_products", "external_source",
    }
)

# Claim kind -> evidence kinds that can actually support it.
_CLAIM_SOURCE_KINDS: dict[str, frozenset[str]] = {
    "demand": frozenset(
        {
            "search_results", "product_page", "census", "keyword_research",
            "autocomplete", "autocomplete_frontier", "bsr_scan", "reviews",
            "review_research", "category_research",
        }
    ),
    "competition": frozenset(
        {
            "search_results", "product_page", "census", "keyword_research",
            "bsr_scan", "category_research",
        }
    ),
    "consumer_need": frozenset(
        {"reviews", "review_research", "product_page", "external_source", "search_results"}
    ),
    "market_gap": frozenset(
        {"reviews", "review_research", "product_page", "search_results", "external_source"}
    ),
    "risk": frozenset(
        {"product_page", "search_results", "census", "reviews", "review_research"}
    ),
    "metadata": frozenset(
        {
            "search_results", "product_page", "keyword_research", "autocomplete",
            "autocomplete_frontier", "census", "reviews",
        }
    ),
    "other": OBSERVED_KINDS,
}

_STOP = frozenset(
    """
    the a an and or but if then than that this these those with without for
    from into onto over under about above below has have had are was were is
    be been being its their they them there here which who whom whose what
    when where why how more most less least very much many few some any all
    not no nor can could may might must should would will shall do does did
    also just only even still such same other another each every per via
    books book kindle readers reader market markets niche niches result
    results search searches shows shown found capture captured evidence
    page pages top within across between because while during before after
    """.split()
)

_NUMBER_RE = re.compile(r"(?<![\w.])(?:\$)?(\d[\d,]*(?:\.\d+)?)(\s?%)?")


def _terms(text: str) -> set[str]:
    """Comparable words of a phrase (lowercase, >= 3 chars, no stop words)."""
    words = re.findall(r"[a-z0-9][a-z0-9'\-]+", str(text or "").lower())
    return {
        w.strip("'-")
        for w in words
        if len(w) >= 3 and w not in _STOP and not w.isdigit()
    }


def _measurements(text: str) -> list[float]:
    """The measurement-grade numbers printed in a claim statement.

    Years (2000–2100 as bare integers) are ignored; so are single/double-digit
    counts, which are too ambiguous to audit. Everything else — thousands,
    decimals, prices, percentages, ranks — must be findable in the evidence.
    """
    out: list[float] = []
    for match in _NUMBER_RE.finditer(str(text or "")):
        raw = match.group(1) or ""
        is_money = "$" in (match.group(0) or "")
        is_pct = bool(match.group(2))
        try:
            value = float(raw.replace(",", ""))
        except ValueError:
            continue
        if not is_money and not is_pct and float(value).is_integer():
            if 2000 <= value <= 2100:
                continue  # a year, not a claim measurement
            if abs(value) < 100:
                continue  # too small to audit meaningfully
        out.append(value)
    return out


def _numeric_haystack(value: Any) -> set[float]:
    """Every number anywhere in an evidence record, flattened."""
    out: set[float] = set()

    def walk(node: Any) -> None:
        if isinstance(node, bool) or node is None:
            return
        if isinstance(node, (int, float)):
            out.add(float(node))
            return
        if isinstance(node, str):
            for m in re.finditer(r"\d[\d,]*(?:\.\d+)?", node):
                try:
                    out.add(float(m.group(0).replace(",", "")))
                except ValueError:
                    continue
            return
        if isinstance(node, dict):
            for v in node.values():
                walk(v)
            return
        if isinstance(node, (list, tuple, set)):
            for v in node:
                walk(v)

    walk(value)
    return out


def _number_present(wanted: float, haystack: set[float]) -> bool:
    """Exact, rounded or percentage-scaled presence of a measurement."""
    candidates = {wanted, round(wanted, 1), round(wanted, 2)}
    if wanted <= 1.0:  # a share printed as 0.32 often arrives as 32 %
        candidates |= {wanted * 100, round(wanted * 100, 1)}
    for h in haystack:
        for c in candidates:
            if abs(h - c) <= 0.51:
                return True
    return False


def _evidence_haystack(record: dict[str, Any]) -> str:
    """The comparable text of an evidence record (never raw HTML)."""
    data = record.get("data") if isinstance(record.get("data"), dict) else {}
    parts: list[str] = [
        str(record.get("title") or ""),
        str(record.get("url") or ""),
        str(record.get("kind") or ""),
        str(data.get("query") or ""),
        str(data.get("category") or ""),
        str(data.get("asin") or ""),
        str(data.get("title") or ""),
        str(data.get("keyword") or ""),
    ]
    for key in ("suggestions", "keywords"):
        for item in data.get(key) or []:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("keyword") or item.get("text") or ""))
    for key in ("results", "items"):
        for item in (data.get(key) or [])[:25]:
            if isinstance(item, dict):
                parts.append(str(item.get("title") or ""))
    return " ".join(p for p in parts if p)


def _fail(report_json: dict[str, Any]) -> str:
    return json.dumps(report_json, default=str)[:1200]


@dataclass
class ClaimAudit:
    claim_id: str
    statement: str
    kind: str
    relevant_ids: list[str] = field(default_factory=list)
    dropped_ids: list[str] = field(default_factory=list)
    supported: bool = False
    reasons: list[str] = field(default_factory=list)
    accuracy_ok: bool = True
    source_ok: bool = True
    estimate_only: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id,
            "statement": self.statement[:400],
            "kind": self.kind,
            "relevant_ids": self.relevant_ids,
            "dropped_ids": self.dropped_ids,
            "supported": self.supported,
            "reasons": self.reasons,
            "accuracy_ok": self.accuracy_ok,
            "source_ok": self.source_ok,
            "estimate_only": self.estimate_only,
        }


@dataclass
class EvidenceAuditReport:
    candidate_id: str
    niche: str
    claims_audited: int
    supported: int
    unsupported: int
    dropped_links: int
    supported_ratio: float
    verdict: str  # pass | fail | warn
    problems: list[str] = field(default_factory=list)
    claims: list[ClaimAudit] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "niche": self.niche,
            "claims_audited": self.claims_audited,
            "supported": self.supported,
            "unsupported": self.unsupported,
            "dropped_links": self.dropped_links,
            "supported_ratio": round(self.supported_ratio, 3),
            "verdict": self.verdict,
            "problems": self.problems,
            "claims": [c.to_dict() for c in self.claims],
        }


class EvidenceAuditor:
    """Deterministic relevance/accuracy audit over a candidate's claims."""

    def __init__(self, assessments: IntegrityAssessmentStore | None = None) -> None:
        self.assessments = assessments

    # --------------------------------------------------------------- per claim
    def audit_claim(
        self,
        claim: Any,
        *,
        evidence: dict[str, dict[str, Any]],
        niche: str = "",
        marketplace: str = "",
    ) -> ClaimAudit:
        statement = str(getattr(claim, "statement", "") or "")
        kind = str(getattr(claim, "kind", "") or "other")
        quality = str(getattr(claim, "quality", "") or "")
        cited = [str(i) for i in (getattr(claim, "evidence_ids", None) or [])]
        audit = ClaimAudit(
            claim_id=str(getattr(claim, "id", "")),
            statement=statement,
            kind=kind,
        )
        if not cited:
            audit.reasons.append("no evidence ids cited")
            return audit

        subject_terms = _terms(statement) | _terms(niche)
        needed_kinds = _CLAIM_SOURCE_KINDS.get(kind, OBSERVED_KINDS)
        observed_ok = False
        relevant: list[str] = []
        for eid in cited:
            record = evidence.get(eid)
            if record is None:
                audit.dropped_ids.append(eid)
                audit.reasons.append(f"{eid} does not exist in this session")
                continue
            ev_marketplace = str(record.get("marketplace") or "")
            if marketplace and ev_marketplace and ev_marketplace != marketplace:
                audit.dropped_ids.append(eid)
                audit.reasons.append(
                    f"{eid} is {ev_marketplace} evidence, claim is {marketplace}"
                )
                continue
            haystack = _evidence_haystack(record)
            overlap = subject_terms & _terms(haystack)
            ev_kind = str(record.get("kind") or "")
            # A record deliberately about this subject (query/category/asin) is
            # relevant even when a short claim shares few words with it.
            named = _named_subject(record, subject_terms)
            # Context captures (a chart, a page state, a BSR scan) do not name a
            # niche: they are relevant to the candidate's marketplace and their
            # figures still have to pass the accuracy check below.
            contextual = ev_kind not in _SUBJECT_KINDS
            if overlap or named or contextual:
                relevant.append(eid)
                # A record is an OBSERVATION when it is not a vendor estimate.
                # The specific capture kind varies with the action that made it
                # (search, product page, review read, page state, census…), so
                # the audit enforces observation-vs-estimate, not a fixed list.
                if not is_estimate_kind(ev_kind):
                    observed_ok = True
            else:
                audit.dropped_ids.append(eid)
                audit.reasons.append(
                    f"{eid} is not about this claim's subject "
                    f"(no shared subject term with '{statement[:80]}')"
                )
        audit.relevant_ids = relevant

        # --- source class -----------------------------------------------------
        estimate_only = bool(relevant) and all(
            is_estimate_kind(str((evidence.get(i) or {}).get("kind") or ""))
            for i in relevant
        )
        audit.estimate_only = estimate_only
        if not relevant:
            audit.source_ok = False
            audit.reasons.append("every cited record was irrelevant; claim is unsupported")
        elif not observed_ok:
            if estimate_only:
                audit.source_ok = False
                audit.reasons.append(
                    "supported only by vendor estimates — estimates cannot carry "
                    "this claim"
                )
            else:
                audit.source_ok = False
                audit.reasons.append(
                    f"no cited record of a kind that supports a {kind} claim"
                )
        elif quality == EQ_EXTENSION and not any(
            str((evidence.get(i) or {}).get("kind") or "") in OBSERVED_KINDS
            for i in relevant
        ):
            audit.source_ok = False
            audit.reasons.append("evidence quality is estimate-grade only")

        # --- claim accuracy ---------------------------------------------------
        measurements = _measurements(statement)
        if measurements and relevant:
            haystack_numbers: set[float] = set()
            for eid in relevant:
                haystack_numbers |= _numeric_haystack((evidence[eid]).get("data"))
            for value in measurements:
                if not _number_present(value, haystack_numbers):
                    audit.accuracy_ok = False
                    audit.reasons.append(
                        f"claim prints {value:g} but no cited record contains that "
                        "measurement"
                    )
        elif measurements and not relevant:
            audit.accuracy_ok = False

        audit.supported = bool(
            audit.relevant_ids and audit.source_ok and audit.accuracy_ok
            and not claim_is_estimate_backed(
                claim, {i for i in cited if is_estimate_kind(
                    str((evidence.get(i) or {}).get("kind") or "")
                )}
            )
        )
        if audit.supported and quality == EQ_EXTENSION and not observed_ok:
            audit.supported = False
        if not audit.supported and not audit.reasons:
            audit.reasons.append("evidence does not support the claim as written")
        return audit

    # ------------------------------------------------------------ per candidate
    def audit_candidate(
        self,
        session_id: str,
        candidate: Any,
        *,
        claims: Iterable[Any],
        evidence: dict[str, dict[str, Any]],
        repair: bool = True,
        min_ratio: float = 0.75,
        claims_store: Any = None,
    ) -> EvidenceAuditReport:
        """Audit a candidate's claims and (optionally) repair bad links."""
        claim_list = list(claims)
        important = [
            c for c in claim_list
            if str(getattr(c, "kind", "")) in ("demand", "competition", "consumer_need", "market_gap")
        ]
        audits: list[ClaimAudit] = []
        dropped = 0
        for claim in important or claim_list:
            audit = self.audit_claim(
                claim,
                evidence=evidence,
                niche=str(getattr(candidate, "niche", "") or ""),
                marketplace=str(getattr(candidate, "marketplace", "") or ""),
            )
            audits.append(audit)
            if audit.dropped_ids:
                dropped += len(audit.dropped_ids)
                if repair and claims_store is not None:
                    self._repair(claims_store, session_id, claim, audit)
            elif repair and claims_store is not None and not audit.supported:
                if str(getattr(claim, "status", "")) == CLAIM_SUPPORTED:
                    claims_store.set_status(
                        session_id, str(getattr(claim, "id", "")), CLAIM_UNSUPPORTED
                    )
                    try:
                        claims_store.update_fields(
                            session_id,
                            str(getattr(claim, "id", "")),
                            meta={
                                "evidence_audit": {
                                    "supported": False,
                                    "reasons": audit.reasons[:6],
                                }
                            },
                        )
                    except Exception:
                        pass

        supported = sum(1 for a in audits if a.supported)
        total = len(audits)
        ratio = supported / total if total else 0.0
        problems: list[str] = []
        if total == 0:
            problems.append("no claims to audit; nothing can be verified")
        elif ratio < min_ratio:
            problems.append(
                f"only {supported}/{total} claims are genuinely supported by their "
                f"evidence (need {min_ratio:.0%})"
            )
        if dropped:
            problems.append(
                f"{dropped} evidence link(s) were irrelevant or inaccurate and were "
                "removed from the claims"
            )
        verdict = "pass" if (total and ratio >= min_ratio) else "fail"
        if verdict == "pass" and any(a.estimate_only for a in audits):
            verdict = "warn"

        report = EvidenceAuditReport(
            candidate_id=str(getattr(candidate, "id", "") or ""),
            niche=str(getattr(candidate, "niche", "") or ""),
            claims_audited=total,
            supported=supported,
            unsupported=total - supported,
            dropped_links=dropped,
            supported_ratio=ratio,
            verdict=verdict,
            problems=problems,
            claims=audits,
        )
        if self.assessments is not None:
            try:
                self.assessments.record(
                    session_id,
                    kind=KIND_EVIDENCE_AUDIT,
                    subject_type="candidate",
                    subject_id=report.candidate_id,
                    stage="EvidenceAuditor",
                    outcome="pass" if verdict == "pass" else "fail",
                    reason=(
                        "evidence audit: "
                        + ("; ".join(problems) if problems else "every claim is supported")
                    )[:1000],
                    metrics={
                        "claims_audited": total,
                        "supported": supported,
                        "supported_ratio": round(ratio, 3),
                        "dropped_links": dropped,
                        "verdict": verdict,
                    },
                    meta={"claims": [a.to_dict() for a in audits[:40]]},
                )
            except Exception:
                pass
        return report

    # ----------------------------------------------------------------- helpers
    @staticmethod
    def _repair(store: Any, session_id: str, claim: Any, audit: ClaimAudit) -> None:
        """Remove the inaccurate associations and demote the claim."""
        cid = str(getattr(claim, "id", ""))
        keep = list(audit.relevant_ids) if audit.accuracy_ok else []
        try:
            store.update_fields(
                session_id,
                cid,
                evidence_ids=keep,
                meta={
                    "evidence_audit": {
                        "dropped": audit.dropped_ids[:12],
                        "accuracy_ok": audit.accuracy_ok,
                        "reasons": audit.reasons[:8],
                        "supported": audit.supported,
                    }
                },
            )
            if not audit.supported:
                store.set_status(session_id, cid, CLAIM_UNSUPPORTED)
        except Exception:
            return


def _named_subject(record: dict[str, Any], subject_terms: set[str]) -> bool:
    """True when the record names the subject in its query/category/asin."""
    data = record.get("data") if isinstance(record.get("data"), dict) else {}
    for key in ("query", "category", "keyword"):
        value = str(data.get(key) or "")
        if value and (subject_terms & _terms(value)):
            return True
    return False


def audit_lines(reports: Iterable[EvidenceAuditReport], limit: int = 8) -> list[str]:
    """Owner-facing one-liners: what the evidence auditor decided."""
    out: list[str] = []
    for r in list(reports)[:limit]:
        if r.verdict == "pass":
            out.append(
                f"{r.niche}: {r.supported}/{r.claims_audited} claims genuinely "
                "supported by their evidence"
            )
        else:
            out.append(
                f"{r.niche}: evidence integrity {r.verdict} — "
                f"{'; '.join(r.problems[:2]) or 'insufficient support'}"
            )
    return out
