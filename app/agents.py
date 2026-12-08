"""Independent agents: researcher, analyst, critic, evidence auditor, writer.

The upgrade separates responsibilities that one model doing everything tends
to blur. Each role has its own mandate, and the independent critic runs on a
DIFFERENT model family (DeepSeek by default) from the rest of the team (MiMo),
so a single model's blind spot cannot pass its own review.

Roles:

- **researcher** (MiMo) — drives the browser, captures pages, records findings.
- **analyst** (MiMo) — turns captures into structured phase analyses.
- **evidence auditor** (MiMo + deterministic `app.evidence_integrity`) — checks
  that every claim's evidence actually supports it.
- **critic** (DeepSeek) — independently challenges the evidence, proposes
  alternative explanations, names weaknesses and tries to disprove promising
  opportunities before they are approved.
- **report writer** (MiMo) — writes the final report from the verified record.

The critic **never uses the browser**. It has no browser, no page access and no
actions of its own; it reasons over the dossier it is given and returns
*assignments* — concrete checks the researcher must carry out — which the
orchestrator executes through the normal action executor. That keeps the
critic independent (it cannot quietly "verify" its own guess) and keeps every
page read on the researcher's audited path.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Iterable

# Role names (stable: they are persisted in critic reviews and shown to the owner).
ROLE_RESEARCHER = "researcher"
ROLE_ANALYST = "analyst"
ROLE_CRITIC = "critic"
ROLE_AUDITOR = "evidence_auditor"
ROLE_WRITER = "report_writer"
ROLES: tuple[str, ...] = (
    ROLE_RESEARCHER, ROLE_ANALYST, ROLE_CRITIC, ROLE_AUDITOR, ROLE_WRITER,
)

DEFAULT_CRITIC_MODEL = "deepseek-ai/DeepSeek-V4-Flash"

# Assignments the critic may hand the researcher. Browser-only verbs: the
# critic can ask for them, it can never run them.
ASSIGNABLE_ACTIONS: tuple[str, ...] = (
    "search_marketplace",
    "open_product",
    "read_reviews",
    "autocomplete",
    "book_scout_scan",
    "open_category",
    "bestsellers",
    "new_releases",
    "related_products",
    "capture_evidence",
    "navigate",
)

CRITIC_VERDICTS: tuple[str, ...] = ("pass", "doubt", "disprove")


@dataclass(frozen=True)
class RoleSpec:
    role: str
    model: str
    reasoning_effort: str
    mandate: str
    uses_browser: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "mandate": self.mandate,
            "uses_browser": self.uses_browser,
        }


@dataclass
class CriticAssignment:
    action: str
    args: dict[str, Any]
    why: str

    def to_dict(self) -> dict[str, Any]:
        return {"action": self.action, "args": self.args, "why": self.why}


@dataclass
class CriticVerdictRow:
    niche: str
    verdict: str
    fatal: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "niche": self.niche,
            "verdict": self.verdict,
            "fatal": self.fatal,
            "reason": self.reason,
        }


@dataclass
class CriticReview:
    summary: str
    challenges: list[str] = field(default_factory=list)
    alternative_explanations: list[str] = field(default_factory=list)
    weaknesses: list[str] = field(default_factory=list)
    disprove_attempts: list[str] = field(default_factory=list)
    assignments: list[CriticAssignment] = field(default_factory=list)
    verdicts: list[CriticVerdictRow] = field(default_factory=list)
    model: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def verdict_for(self, niche: str) -> CriticVerdictRow | None:
        key = " ".join(str(niche or "").lower().split())
        for row in self.verdicts:
            if " ".join(row.niche.lower().split()) == key:
                return row
        return None

    @property
    def fatal_niches(self) -> list[str]:
        return [v.niche for v in self.verdicts if v.fatal or v.verdict == "disprove"]

    def to_dict(self) -> dict[str, Any]:
        return {
            "summary": self.summary,
            "challenges": self.challenges,
            "alternative_explanations": self.alternative_explanations,
            "weaknesses": self.weaknesses,
            "disprove_attempts": self.disprove_attempts,
            "assignments": [a.to_dict() for a in self.assignments],
            "verdicts": [v.to_dict() for v in self.verdicts],
            "model": self.model,
        }


CRITIC_SYSTEM = (
    "You are the INDEPENDENT CRITIC of a KDP market-research system. You are a "
    "different model from the research team and your job is to disbelieve it.\n"
    "You have NO browser and you must never claim to have visited a page. You "
    "reason only over the dossier you are given.\n"
    "Do all of the following, concretely and specifically:\n"
    "1. CHALLENGE the underlying evidence, not just the final wording: is each "
    "cited record actually about this claim, from this marketplace, and does "
    "its own number match what the claim says?\n"
    "2. Offer ALTERNATIVE EXPLANATIONS for every promising signal (a single "
    "best-seller outlier, a seasonal spike, a paid promotion, a keyword that "
    "is a store root in disguise, reviews that come from an older edition).\n"
    "3. Name the WEAKNESSES that would make an opportunity fail commercially.\n"
    "4. ATTEMPT TO DISPROVE each candidate: state what evidence, if true, "
    "would kill it, and whether that evidence is missing from the dossier.\n"
    "5. Assign the MISSING WORK you cannot do yourself: each assignment names "
    "an action the researcher can run in the browser, with concrete args, and "
    "why it would settle the doubt. Only these actions exist: "
    + ", ".join(ASSIGNABLE_ACTIONS)
    + ".\n"
    "Reply with strict JSON only, no prose outside it:\n"
    '{"summary": "...", '
    '"challenges": ["..."], '
    '"alternative_explanations": ["..."], '
    '"weaknesses": ["..."], '
    '"disprove_attempts": ["..."], '
    '"assignments": [{"action": "search_marketplace", "args": {"query": "..."}, "why": "..."}], '
    '"verdicts": [{"niche": "...", "verdict": "pass|doubt|disprove", '
    '"fatal": false, "reason": "..."}]}\n'
    "Be adversarial but fair: 'pass' means the evidence withstood your "
    "challenge, 'doubt' means it needs the assigned work, 'disprove' means the "
    "evidence genuinely contradicts the opportunity and it must not be sold to "
    "the owner."
)


# Marks an auxiliary (non-research-iteration) model call, so a watcher can
# tell the critic's review apart from the researcher's own browser iterations.
CRITIC_PROMPT_PREFIX = "CRITIC DOSSIER:"


def critic_user_prompt(dossier: dict[str, Any]) -> str:
    return (
        CRITIC_PROMPT_PREFIX
        + " CRITIQUE THIS RECORD. It is the system's own; nothing in it is to "
        "be taken on trust.\n\nDOSSIER:\n"
        + json.dumps(dossier, default=str)[:120_000]
    )


def parse_critic_reply(content: dict[str, Any], *, model: str = "") -> CriticReview:
    """Normalise a critic reply. Never raises: a malformed reply is data."""
    content = content if isinstance(content, dict) else {}

    def strings(key: str, limit: int = 20) -> list[str]:
        out: list[str] = []
        for item in content.get(key) or []:
            text = str(item if not isinstance(item, dict) else item.get("text") or "").strip()
            if text:
                out.append(text[:800])
            if len(out) >= limit:
                break
        return out

    assignments: list[CriticAssignment] = []
    for raw in content.get("assignments") or []:
        if not isinstance(raw, dict):
            continue
        action = str(raw.get("action") or "").strip()
        if action not in ASSIGNABLE_ACTIONS:
            continue
        args = raw.get("args") if isinstance(raw.get("args"), dict) else {}
        assignments.append(
            CriticAssignment(action=action, args=dict(args),
                             why=str(raw.get("why") or "")[:600])
        )

    verdicts: list[CriticVerdictRow] = []
    for raw in content.get("verdicts") or []:
        if not isinstance(raw, dict):
            continue
        niche = str(raw.get("niche") or "").strip()
        verdict = str(raw.get("verdict") or "").strip().lower()
        if not niche or verdict not in CRITIC_VERDICTS:
            continue
        verdicts.append(
            CriticVerdictRow(
                niche=niche,
                verdict=verdict,
                fatal=bool(raw.get("fatal")) or verdict == "disprove",
                reason=str(raw.get("reason") or "")[:800],
            )
        )
    return CriticReview(
        summary=str(content.get("summary") or "").strip()[:1200],
        challenges=strings("challenges"),
        alternative_explanations=strings("alternative_explanations"),
        weaknesses=strings("weaknesses"),
        disprove_attempts=strings("disprove_attempts"),
        assignments=assignments,
        verdicts=verdicts,
        model=model,
        raw=content,
    )


class ResearchTeam:
    """Role separation: who does what, on which model, with what mandate."""

    def __init__(self, config: Any, model: Any = None) -> None:
        self.config = config
        self.model = model

    def role(self, role: str) -> RoleSpec:
        base = str(getattr(self.config, "model_name", "") or "MiMo-V2.6-Flash")
        effort = str(getattr(self.config, "model_reasoning_effort", "high") or "high")
        critic_model = (
            str(getattr(self.config, "critic_model_name", "") or DEFAULT_CRITIC_MODEL)
        )
        critic_effort = str(
            getattr(self.config, "critic_reasoning_effort", "") or "medium"
        )
        if role == ROLE_CRITIC:
            return RoleSpec(
                role, critic_model, critic_effort,
                "independently challenge the evidence, propose alternative "
                "explanations, and try to disprove every promising opportunity",
                uses_browser=False,
            )
        if role == ROLE_AUDITOR:
            return RoleSpec(
                role, base, "medium",
                "verify that every claim's evidence is relevant, in-marketplace "
                "and numerically accurate",
                uses_browser=False,
            )
        if role == ROLE_WRITER:
            return RoleSpec(
                role, base, effort,
                "write the final report from the verified record, separating "
                "facts, estimates and opinions",
                uses_browser=False,
            )
        if role == ROLE_ANALYST:
            return RoleSpec(
                role, base, effort,
                "turn captured pages into structured, evidence-linked analysis",
                uses_browser=True,
            )
        return RoleSpec(
            role, base, effort,
            "drive the browser, capture pages and record what was actually seen",
            uses_browser=True,
        )

    def describe(self) -> dict[str, Any]:
        return {role: self.role(role).to_dict() for role in ROLES}

    @property
    def critic_enabled(self) -> bool:
        return bool(getattr(self.config, "critic_enabled", True))

    async def critic_review(
        self,
        session_id: str,
        *,
        dossier: dict[str, Any],
        model: Any = None,
    ) -> CriticReview | None:
        """Ask the independent critic to attack the dossier. None on failure.

        Never raises: a critic outage must not stop research. The model
        override guarantees the critic runs on its OWN model family even when
        no separate endpoint is configured.
        """
        if not self.critic_enabled:
            return None
        client = model or self.model
        if client is None:
            return None
        spec = self.role(ROLE_CRITIC)
        try:
            reply = await client.call(
                session_id,
                system=CRITIC_SYSTEM,
                user=critic_user_prompt(dossier),
                model=spec.model,
                reasoning_effort=spec.reasoning_effort,
                max_tokens=max(800, int(getattr(self.config, "critic_max_tokens", 3000))),
                label="Independent critic review",
                expect_fields=("challenges", "verdicts"),
            )
        except Exception:
            return None
        content = getattr(reply, "content", None)
        if not isinstance(content, dict):
            try:
                content = json.loads(getattr(reply, "raw", "") or "{}")
            except (TypeError, ValueError):
                return None
        return parse_critic_reply(content, model=spec.model)


def sanitize_assignments(
    assignments: Iterable[CriticAssignment], *, limit: int
) -> list[CriticAssignment]:
    """Keep the critic's assignments executable — with an optional ceiling.

    `limit <= 0` means NO ceiling: the critic decides how many checks it needs
    (the capability filter below still applies — it can only ask for verbs the
    researcher may run). A positive limit is a caller's budget, not a
    statement about what the critic is allowed to think of.
    """
    cap = int(limit)
    out: list[CriticAssignment] = []
    for a in assignments:
        if a.action not in ASSIGNABLE_ACTIONS:
            continue
        if not a.args:
            continue
        out.append(a)
        if cap > 0 and len(out) >= cap:
            break
    return out
