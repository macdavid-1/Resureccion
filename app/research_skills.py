"""Saved research skills: a method that proved clearly better, kept for later runs.

The model is allowed to depart from a prescribed step when its own reasoning
finds a genuinely better way to do ONE part of the research (see the
``better_approach`` key and the ``invent_phase`` key in app.prompts). When the
result was clearly better than the default method, it may keep that method as
a SKILL with the ``save_skill`` action:

    {"action": "save_skill",
     "args": {"name": "review-gap mining",
              "when_to_use": "consumer_intelligence, when Amazon reviews are thin",
              "description": "what the method is and why it beat the default",
              "steps": ["…", "…"],
              "evidence": "the measured result that proved it better"}}

Skills are durable across sessions (a table in the shared database) and are
shown to the model on every step of every later research run. A skill is a
suggested method, never a rule: it never removes a phase, never replaces a
required output field and never bypasses an evidence gate. Saving an existing
skill name updates that skill in place with the new, better version.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from app.db import Database
from app.timeutil import iso_now

SAVE_SKILL = "save_skill"
SKILL_ACTIONS: tuple[str, ...] = (SAVE_SKILL,)


class SkillError(ValueError):
    """A skill could not be saved (missing name or empty method)."""


@dataclass
class Skill:
    id: int
    name: str
    name_key: str
    description: str
    when_to_use: str
    steps: list[str]
    evidence: str
    phase: str
    origin_session_id: str
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "when_to_use": self.when_to_use,
            "steps": list(self.steps),
            "evidence": self.evidence,
            "phase": self.phase,
            "origin_session_id": self.origin_session_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def name_key(name: str) -> str:
    return " ".join(str(name or "").lower().split())[:200]


def _normalize_steps(raw: Any) -> list[str]:
    """Accept a list of steps, a newline list or one instruction text."""
    if isinstance(raw, list):
        return [str(s).strip() for s in raw if str(s).strip()]
    if isinstance(raw, str):
        lines = [ln.strip(" -*•\t") for ln in raw.splitlines()]
        return [ln for ln in lines if ln]
    return []


def normalize_skill(args: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize the arguments of a save_skill action."""
    args = dict(args or {})
    name = " ".join(str(args.get("name") or args.get("title") or "").split())
    if not name:
        raise SkillError("save_skill needs a non-empty 'name'")
    description = str(
        args.get("description") or args.get("method") or ""
    ).strip()
    instructions = str(
        args.get("instructions") or args.get("procedure") or ""
    ).strip()
    steps = _normalize_steps(
        args.get("steps") if args.get("steps") is not None else instructions
    )
    if not description and not steps:
        raise SkillError(
            "save_skill needs the method: 'description', 'steps' or 'instructions'"
        )
    when_to_use = str(
        args.get("when_to_use") or args.get("when") or args.get("trigger") or ""
    ).strip()
    evidence = str(args.get("evidence") or args.get("proof") or "").strip()
    phase = str(args.get("phase") or "").strip()[:80]
    return {
        "name": name[:200],
        "description": description,
        "when_to_use": when_to_use,
        "steps": steps,
        "evidence": evidence,
        "phase": phase,
    }


class ResearchSkillStore:
    """Durable, cross-session library of proven research methods."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def save(
        self,
        *,
        name: str,
        description: str = "",
        when_to_use: str = "",
        steps: list[str] | None = None,
        evidence: str = "",
        phase: str = "",
        origin_session_id: str = "",
    ) -> Skill:
        name = " ".join(str(name or "").split())
        key = name_key(name)
        if not key:
            raise SkillError("skill name must not be empty")
        norm_steps = _normalize_steps(steps or [])
        now = iso_now()
        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT id, created_at FROM research_skills WHERE name_key = ?",
                (key,),
            ).fetchone()
            if row is not None:
                conn.execute(
                    "UPDATE research_skills SET name = ?, description = ?, "
                    "when_to_use = ?, steps = ?, evidence = ?, phase = ?, "
                    "origin_session_id = ?, updated_at = ? WHERE id = ?",
                    (
                        name, description, when_to_use,
                        __import__("json").dumps(norm_steps, ensure_ascii=False),
                        evidence, phase, origin_session_id, now, int(row["id"]),
                    ),
                )
                skill_id = int(row["id"])
                created_at = str(row["created_at"])
            else:
                cur = conn.execute(
                    "INSERT INTO research_skills "
                    "(name, name_key, description, when_to_use, steps, evidence, "
                    "phase, origin_session_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        name, key, description, when_to_use,
                        __import__("json").dumps(norm_steps, ensure_ascii=False),
                        evidence, phase, origin_session_id, now, now,
                    ),
                )
                skill_id = int(cur.lastrowid or 0)
                created_at = now
        return Skill(
            id=skill_id, name=name, name_key=key, description=description,
            when_to_use=when_to_use, steps=norm_steps, evidence=evidence,
            phase=phase, origin_session_id=origin_session_id,
            created_at=created_at, updated_at=now,
        )

    def list(self, limit: int = 100) -> list[Skill]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM research_skills ORDER BY updated_at DESC, id DESC "
                "LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [self._row(r) for r in rows]

    def get(self, name: str) -> Skill | None:
        key = name_key(name)
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM research_skills WHERE name_key = ?", (key,)
            ).fetchone()
        return self._row(row) if row is not None else None

    def count(self) -> int:
        with self.db.read() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM research_skills").fetchone()
        return int(row["n"]) if row else 0

    def delete(self, name: str) -> bool:
        key = name_key(name)
        with self.db.tx() as conn:
            cur = conn.execute(
                "DELETE FROM research_skills WHERE name_key = ?", (key,)
            )
            return int(cur.rowcount or 0) > 0

    @staticmethod
    def _row(row: sqlite3.Row) -> Skill:
        import json

        try:
            steps = json.loads(row["steps"] or "[]")
        except (TypeError, ValueError):
            steps = []
        if not isinstance(steps, list):
            steps = []
        return Skill(
            id=int(row["id"]),
            name=str(row["name"]),
            name_key=str(row["name_key"]),
            description=str(row["description"] or ""),
            when_to_use=str(row["when_to_use"] or ""),
            steps=[str(s) for s in steps],
            evidence=str(row["evidence"] or ""),
            phase=str(row["phase"] or ""),
            origin_session_id=str(row["origin_session_id"] or ""),
            created_at=str(row["created_at"] or ""),
            updated_at=str(row["updated_at"] or ""),
        )


def render_skills(skills: list[Any] | None) -> str:
    """Prompt section: every saved skill, in full, newest first."""
    rows = [s for s in (skills or []) if s is not None]
    if not rows:
        return ""
    lines: list[str] = []
    for s in rows:
        if isinstance(s, dict):
            name = s.get("name") or ""
            when = s.get("when_to_use") or ""
            desc = s.get("description") or ""
            steps = s.get("steps") or []
            evidence = s.get("evidence") or ""
            phase = s.get("phase") or ""
        else:
            name = getattr(s, "name", "")
            when = getattr(s, "when_to_use", "")
            desc = getattr(s, "description", "")
            steps = getattr(s, "steps", []) or []
            evidence = getattr(s, "evidence", "")
            phase = getattr(s, "phase", "")
        head = f"### Skill: {name}"
        if phase:
            head += f" (used in {phase})"
        block = [head]
        if when:
            block.append(f"When to use: {when}")
        if desc:
            block.append(f"Method: {desc}")
        if steps:
            block.append("Steps:")
            block.extend(f"  {i}. {step}" for i, step in enumerate(steps, 1))
        if evidence:
            block.append(f"Proven by: {evidence}")
        lines.append("\n".join(block))
    return "\n\n".join(lines)

