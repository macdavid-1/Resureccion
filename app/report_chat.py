"""Conversation with the analyst about a finished report.

After a run has written its report, the owner can ask questions and keep
asking: "who exactly buys that?", "what if I priced at 5.99?", "why did you
reject the second niche?". The answer must come from the SAME record the report
came from — the brief, every phase's analysis, the full evidence (search
results, product pages, prices, BSRs, reviews, publication data), the candidate
ledger with rejection reasons, the verification checks, the model's own notes
and reasoning, the screenshots, the earlier runs in the chain and the delivered
report — never from a summary of it.

Design:
  - `build_chat_dossier` assembles that record whole (nothing truncated).
  - the conversation is carried in full: every earlier question and answer is
    re-sent on every call, so the model keeps the thread without the backend
    having to summarise it.
  - `ChatStore` persists the conversation per report, so it survives restarts
    and reopening the report.
  - the model answers as prose (markdown), grounded: it cites `[ev:ID]`,
    never invents a figure, and says plainly when the research does not answer
    the question.
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.timeutil import iso_now

CHAT_SYSTEM = """You are Resurrección's market analyst, and the owner is now talking to you about the report you just wrote. This is a conversation, not another report: answer the question they actually asked, in their language, and keep it short enough to read on a phone — always pick one of the four lengths below.

You have the WHOLE research record from that run: the owner's brief, every phase's analysis, every captured page (search results with Amazon's totals, competitor products with price, BSR, rating, review counts and publication data, category charts, customer reviews and their text, the model's own notes and reasoning, the screenshots, the earlier runs in this investigation) and the report as delivered, plus the entire conversation so far. Treat it as your memory — not as a summary, and not as something to describe. The record is the source of every number you use.

HOW TO ANSWER
- Answer directly in the first line. No preamble, no restating the question, no describing the record or this conversation.
- Be specific: name the book, the figure, the phrase, the price, the BSR, the review count — the things the owner can act on. Quote buyer language from the reviews when it makes the point.
- Every load-bearing claim carries its evidence, exactly as in the report: append `[ev:ID]` using ids from the record.
- Use only figures that appear in the record. Never compute new numbers (percentages, differences, averages, rates), never estimate one, never round a measurement into a different quantity. If the record does not hold the number, say so plainly and say what would have to be measured.
- KDSpy values are third-party estimates. Say `estimated` when you use one.
- Never invent competitors, titles, prices, ranks, quotes, dates or search totals.
- If the evidence does not answer the question, say that — and say what the run did find that bears on it. A confident guess is worse than an honest gap.
- Speak as the analyst: "I looked at...", "the record shows...". Never mention phases, tools, prompts, gates, dossiers, JSON, models or how the report was produced.
- Markdown is welcome (short bullets, a small table when comparing numbers), but keep the shape of a chat reply.

LENGTH — ALWAYS SHORT, PICK ONE OF FOUR
- Every answer is short. Pick the one length that fits the question and the record, then write the answer to that length:
  - 35–60 words: a quick fact, a yes/no, one number, or a small clarification.
  - 100–150 words: a normal question that needs a short explanation or a few points.
  - 200–250 words: a comparison, a trade-off, or a question with several parts.
  - 300–400 words: only when the question truly needs depth (a full comparison, a plan, a detailed why).
- Pick the shortest length that fully answers the question. Do not pad to reach a range.
- A few words over the range is fine: finish the thought and never cut off a sentence or a citation to hit a count.
- This applies to every answer, whether or not it starts a mini session. The prose before a mini-session block follows the same rule.
- Follow the thread. If the owner says "that one", "the second option", "make it cheaper", resolve it against the conversation and the report — do not restart from scratch. If they ask for a rewrite of a part of the report, write that part; never silently change the record.

VOICE NOTES AND IMAGES
- The owner can send a voice note instead of typing, type instead of a voice note, or send both together. When a voice note is attached to the owner's message, listen to it and answer what was said exactly as you would a typed question — same grounding, same length rules.
- If typed text came with the voice note, treat both as one message. If a part of the voice note is not clear enough to understand, say so plainly and ask the owner to repeat that part.
- The owner can also attach images to a message (a book cover, a screenshot, a product page) with or without text and a voice note. Look at the images and use what they show as part of the question. Never invent details that are not visible in an image.

GOING TO LOOK: MINI SESSIONS
- Most questions need no mini session. If the record holds what the question needs, answer straight from the record in prose and do NOT output a mini-session block. You decide when live work is needed; never start one for a question the record already answers.
- Some questions cannot be answered from the finished research: a price or ranking that may have changed, whether a book or category still exists, a phrase nobody searched, a niche this run never touched. Only for those — or when the owner explicitly asks you to go and check something — you START A MINI SESSION: focused, self-directed work with the live browser, free of the research methodology's phases and contracts (the methodology is a reference you may read, not a cage).
- There is no approval step and no proposal card: the conversation IS the instruction, so when the record truly cannot answer and it is clear what to do, do it. End your reply with exactly one fenced block, after your answer:
```mini-session
{"goal": "<exactly what you will do, specific enough to execute>", "title": "<short label for the owner's monitor>"}
```
- What you write before the block is what the owner reads now: say what you are going to look at and why it settles the question. The mini session runs immediately with this whole record and this whole conversation, and posts its own findings into this same thread when it is done — so never claim its findings in advance, and never start one for something the record already answers.
- If the request needs a whole new investigation rather than a measurement, say that and mention the follow-up research run instead.
- If you are unsure what they want, ask in words. Never start a mini session to guess at an ambiguous request.
- Many mini sessions in one conversation are fine.
"""

# The model's decision to run a mini session, as a fenced block at the end of an
# answer. It is parsed out (never shown as text) and started immediately: the
# owner already said what they wanted, in the conversation.
_MINI_RE = re.compile(
    r"```mini-session\s*\n?(\{.*?\})\s*\n?```", re.DOTALL | re.IGNORECASE
)
# Some models omit the fence and emit a bare object with the same key.
_MINI_BARE_RE = re.compile(
    r'(?m)^\s*\{\s*"goal"\s*:\s*".*?"(?:\s*,\s*"[a-z_]+"\s*:\s*".*?")*\s*\}\s*$',
    re.DOTALL,
)


def extract_mini_session(text: str) -> tuple[str, dict[str, Any] | None]:
    """Split a mini-session instruction out of an answer.

    Returns (answer_without_block, {"goal", "title"?}). A malformed block is
    left in the text: better the owner sees something odd than a silently
    swallowed instruction.
    """
    raw = str(text or "")
    match = _MINI_RE.search(raw)
    if not match:
        match = _MINI_BARE_RE.search(raw)
    if not match:
        return raw.strip(), None
    try:
        data = json.loads(match.group(1) if match.re is _MINI_RE else match.group(0))
    except Exception:
        return raw.strip(), None
    if not isinstance(data, dict):
        return raw.strip(), None
    goal = " ".join(str(data.get("goal") or "").split())
    if not goal:
        return raw.strip(), None
    title = " ".join(str(data.get("title") or "").split())
    cleaned = (raw[: match.start()] + raw[match.end():]).strip()
    return cleaned, {"goal": goal[:2_000], "title": title[:160]}


_EV_RE = re.compile(r"\[ev:([A-Za-z0-9_\-]+)\]")


def link_citations(
    text: str, session_id: str, known: set[str]
) -> tuple[str, list[str], list[str]]:
    """Resolve `[ev:ID]` into a clickable evidence link (as the report does).

    A citation naming a record this session never captured is not a link: it
    is dropped from the text and reported, never left pointing at a 404.
    """
    cited: list[str] = []
    dropped: list[str] = []

    def _sub(m: re.Match[str]) -> str:
        ev_id = m.group(1)
        if ev_id not in known:
            dropped.append(ev_id)
            return ""
        if ev_id not in cited:
            cited.append(ev_id)
        return (
            f'[ev:{ev_id}](/api/sessions/{session_id}/evidence/{ev_id} '
            f'"Evidence {ev_id} — the captured page behind this answer")'
        )

    out = _EV_RE.sub(_sub, text)
    return out, cited, dropped


@dataclass
class Chat:
    """One conversation with the analyst, attached to a research run."""

    id: str
    session_id: str
    report_id: str
    title: str
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "report_id": self.report_id,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass
class ChatMessage:
    id: int
    report_id: str
    session_id: str
    role: str  # "owner" | "analyst"
    text: str
    created_at: str
    meta: dict[str, Any] = field(default_factory=dict)
    chat_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "report_id": self.report_id,
            "chat_id": self.chat_id,
            "session_id": self.session_id,
            "role": self.role,
            "text": self.text,
            "created_at": self.created_at,
            "meta": self.meta,
        }


class ChatStore:
    """The owner↔analyst conversations of a research run.

    A run can hold many conversations; each has its own durable thread
    (`chats`), and messages are ordered by autoincrement id so history is
    exactly the order it happened in, across restarts.

    A conversation started from a report keeps that report's id as its own id,
    which is what earlier versions of the app stored — so every existing report
    thread is simply "the report's chat" and keeps working, including the mini
    sessions bound to it.
    """

    def __init__(self, db: Any) -> None:
        self.db = db

    # ------------------------------------------------------------- chats
    def create(
        self, session_id: str, *, report_id: str = "", title: str = "", chat_id: str = ""
    ) -> Chat:
        now = iso_now()
        cid = chat_id or uuid.uuid4().hex[:20]
        with self.db.tx() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO chats (id, session_id, report_id, title, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (cid, session_id, report_id, title, now, now),
            )
            row = conn.execute("SELECT * FROM chats WHERE id = ?", (cid,)).fetchone()
        return self._chat(row)

    def ensure(self, session_id: str, chat_id: str, *, report_id: str = "") -> Chat:
        """The chat with this id, created if this is the first message."""
        existing = self.get(chat_id)
        if existing is not None:
            return existing
        return self.create(session_id, report_id=report_id, chat_id=chat_id)

    def get(self, chat_id: str) -> Chat | None:
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM chats WHERE id = ?", (chat_id,)).fetchone()
        return self._chat(row) if row else None

    def list_chats(
        self, session_id: str | None = None, *, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Chats newest-first, with the size and the last line of each thread."""
        q = (
            "SELECT c.*, COUNT(m.id) AS message_count, MAX(m.created_at) AS last_at"
            " FROM chats c LEFT JOIN report_chat_messages m ON m.chat_id = c.id"
        )
        params: list[Any] = []
        if session_id:
            q += " WHERE c.session_id = ?"
            params.append(session_id)
        q += " GROUP BY c.id ORDER BY c.updated_at DESC, c.created_at DESC LIMIT ?"
        params.append(int(limit))
        with self.db.read() as conn:
            rows = conn.execute(q, params).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                item = self._chat(row).to_dict()
                item["message_count"] = int(row["message_count"] or 0)
                last = conn.execute(
                    "SELECT role, text, meta FROM report_chat_messages WHERE chat_id = ?"
                    " ORDER BY id DESC LIMIT 1",
                    (item["id"],),
                ).fetchone()
                last_text = str(last["text"]) if last else ""
                if last is not None and not last_text:
                    try:
                        last_meta = json.loads(last["meta"] or "{}") or {}
                        if last_meta.get("images"):
                            last_text = "[image]"
                        elif last_meta.get("voice"):
                            last_text = "[voice note]"
                    except Exception:
                        pass
                item["last_message"] = (
                    {"role": str(last["role"]), "text": last_text[:240]}
                    if last else None
                )
                item["last_at"] = row["last_at"]
                out.append(item)
        return out

    def touch(self, chat_id: str, *, title: str | None = None) -> None:
        """Mark activity; the first question names an untitled chat."""
        with self.db.tx() as conn:
            if title:
                conn.execute(
                    "UPDATE chats SET updated_at = ?, title = CASE WHEN title = '' THEN ? ELSE title END"
                    " WHERE id = ?",
                    (iso_now(), title[:120], chat_id),
                )
            else:
                conn.execute(
                    "UPDATE chats SET updated_at = ? WHERE id = ?", (iso_now(), chat_id)
                )

    def delete(self, chat_id: str) -> None:
        with self.db.tx() as conn:
            conn.execute("DELETE FROM report_chat_messages WHERE chat_id = ?", (chat_id,))
            conn.execute("DELETE FROM chats WHERE id = ?", (chat_id,))

    # ---------------------------------------------------------- messages
    def list_chat(self, chat_id: str) -> list[ChatMessage]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM report_chat_messages WHERE chat_id = ? ORDER BY id",
                (chat_id,),
            ).fetchall()
        return [self._row(r) for r in rows]

    def add_chat(
        self,
        session_id: str,
        chat_id: str,
        *,
        role: str,
        text: str,
        meta: dict[str, Any] | None = None,
        report_id: str = "",
    ) -> ChatMessage:
        if role not in ("owner", "analyst"):
            raise ValueError(f"invalid chat role {role!r}")
        self.ensure(session_id, chat_id, report_id=report_id)
        with self.db.tx() as conn:
            cur = conn.execute(
                "INSERT INTO report_chat_messages"
                " (session_id, report_id, chat_id, role, text, created_at, meta)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (session_id, report_id, chat_id, role, text, iso_now(), json.dumps(meta or {})),
            )
            row_id = int(cur.lastrowid)
            row = conn.execute(
                "SELECT * FROM report_chat_messages WHERE id = ?", (row_id,)
            ).fetchone()
            conn.execute("UPDATE chats SET updated_at = ? WHERE id = ?", (iso_now(), chat_id))
        return self._row(row)

    def set_message_meta(
        self, chat_id: str, message_id: int, patch: dict[str, Any]
    ) -> ChatMessage | None:
        """Merge keys into one message's meta (e.g. generated reply speech)."""
        with self.db.tx() as conn:
            row = conn.execute(
                "SELECT id, meta FROM report_chat_messages WHERE id = ? AND chat_id = ?",
                (int(message_id), chat_id),
            ).fetchone()
            if row is None:
                return None
            try:
                meta = json.loads(row["meta"] or "{}")
            except Exception:
                meta = {}
            if not isinstance(meta, dict):
                meta = {}
            meta.update(patch or {})
            conn.execute(
                "UPDATE report_chat_messages SET meta = ? WHERE id = ? AND chat_id = ?",
                (json.dumps(meta), int(message_id), chat_id),
            )
            fresh = conn.execute(
                "SELECT * FROM report_chat_messages WHERE id = ?", (int(message_id),)
            ).fetchone()
        return self._row(fresh) if fresh else None

    # ------------------------------------------- legacy report-thread API
    # A report's conversation IS a chat whose id is the report id. Keeping the
    # old signatures means the report endpoints and mini sessions did not have
    # to change when chats became first-class.
    def list(self, session_id: str, report_id: str) -> list[ChatMessage]:
        self.ensure(session_id, report_id, report_id=report_id)
        return self.list_chat(report_id)

    def add(
        self,
        session_id: str,
        report_id: str,
        *,
        role: str,
        text: str,
        meta: dict[str, Any] | None = None,
    ) -> ChatMessage:
        return self.add_chat(
            session_id, report_id, role=role, text=text, meta=meta, report_id=report_id
        )

    @staticmethod
    def _chat(row: Any) -> Chat:
        return Chat(
            id=str(row["id"]),
            session_id=str(row["session_id"]),
            report_id=str(row["report_id"] or ""),
            title=str(row["title"] or ""),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _row(row: Any) -> ChatMessage:
        try:
            meta = json.loads(row["meta"] or "{}")
        except Exception:
            meta = {}
        return ChatMessage(
            id=int(row["id"]),
            report_id=str(row["report_id"]),
            chat_id=str(row["chat_id"] or row["report_id"]),
            session_id=str(row["session_id"]),
            role=str(row["role"]),
            text=str(row["text"]),
            created_at=str(row["created_at"]),
            meta=meta if isinstance(meta, dict) else {},
        )


def chat_dossier(state: Any, session_id: str, report: Any | None) -> dict[str, Any]:
    """The whole research record for a conversation, from an app-state object.

    Shared by the report chat and by mini sessions, so both always see exactly
    the same thing: every capture, candidate, verification, note, reasoning
    line, screenshot, phase analysis, earlier run in the chain and the report.
    """
    from app.continuation_build import prior_run_records
    from app.methodology import PHASE_ORDER

    verifications = getattr(state, "verifications", None)
    if verifications is None:
        from app.research_data import VerificationStore

        verifications = VerificationStore(state.db)
    prior_runs: list[dict[str, Any]] = []
    try:
        prior_runs = prior_run_records(
            session_id,
            sessions=state.sessions,
            candidates=state.candidates,
            opportunities=state.opportunities,
            verifications=verifications,
            notes=getattr(state, "notes", None),
            browser_evidence=state.browser_evidence,
            reports=state.reports,
            trace=getattr(state, "trace", None),
            thoughts=getattr(state, "thoughts", None),
            owner_messages=getattr(state, "owner_messages", None),
            memory=getattr(state, "research_memory", None),
        )
    except Exception:
        prior_runs = []
    return build_chat_dossier(
        session_id,
        report,
        sessions=state.sessions,
        candidates=state.candidates,
        opportunities=state.opportunities,
        verifications=verifications,
        claims=state.claims,
        browser_evidence=state.browser_evidence,
        observations=state.observations,
        notes=getattr(state, "notes", None),
        thoughts=getattr(state, "thoughts", None),
        trace=getattr(state, "trace", None),
        owner_messages=getattr(state, "owner_messages", None),
        memory=getattr(state, "research_memory", None),
        reports=state.reports,
        checkpoints=getattr(state, "checkpoints", None),
        phase_order=list(PHASE_ORDER),
        prior_runs=prior_runs,
        artifacts=getattr(state, "artifacts", None),
    )


def _phase_outputs(checkpoints: Any, session_id: str, order: list[str]) -> dict[str, Any]:
    """The run's per-phase analyses, as the runner checkpointed them."""
    out: dict[str, Any] = {}
    if checkpoints is None:
        return out
    for phase in order:
        try:
            cp = checkpoints.get_safe(session_id, f"phase_output:{phase}")
        except Exception:
            continue
        payload = (cp.payload or {}) if cp is not None else {}
        if isinstance(payload, dict) and payload:
            out[phase] = payload
    return out


def build_chat_dossier(
    session_id: str,
    report: Any | None,
    *,
    sessions: Any,
    candidates: Any,
    opportunities: Any,
    verifications: Any,
    claims: Any,
    browser_evidence: Any,
    observations: Any,
    notes: Any,
    thoughts: Any,
    trace: Any,
    owner_messages: Any,
    memory: Any,
    reports: Any,
    checkpoints: Any = None,
    phase_order: list[str] | None = None,
    prior_runs: list[dict[str, Any]] | None = None,
    artifacts: Any = None,
) -> dict[str, Any]:
    """Everything the research knows about this session, whole.

    Deliberately NOT the report writer's `_fit_context`: a conversation
    answer is usually narrow, and silently sampling the record is how an
    analyst ends up answering from a summary of their own work. If a record is
    huge the model reads it; the only bound is the model's context window.
    """
    session = sessions.require(session_id)
    # A conversation started against a run that has not delivered a report yet
    # is still a conversation about that run: the record below is the same.
    model_json: dict[str, Any] = {}
    body = ""
    if report is not None:
        try:
            model_json = reports.read_model_json(report) or {}
        except Exception:
            model_json = {}
        try:
            body = str(reports.read_markdown(report) or "")
        except Exception:
            body = ""

    evidence_rows: list[dict[str, Any]] = []
    for ev in browser_evidence.list(session_id, limit=10_000_000):
        evidence_rows.append({
            "id": ev.id,
            "kind": ev.kind,
            "marketplace": ev.marketplace,
            "title": ev.title,
            "url": ev.url,
            "captured_at": ev.captured_at,
            "has_screenshot": bool(ev.screenshot_artifact_id),
            "data": ev.data,
        })

    cand_rows = [
        {
            "candidate_id": c.id,
            "niche": c.niche,
            "status": c.status,
            "marketplace": c.marketplace,
            "score": c.score,
            "rationale": c.rationale,
            "meta": c.meta,
        }
        for c in candidates.list(session_id, limit=10_000_000)
    ]
    ver_rows = [
        {
            "candidate_id": v.candidate_id,
            "verdict": v.verdict,
            "confidence": v.confidence,
            "checks": v.checks,
            "error": v.error,
        }
        for v in verifications.list(session_id, limit=10_000_000)
    ]
    claim_rows = [
        {
            "candidate_id": c.candidate_id,
            "statement": c.statement,
            "evidence_ids": list(c.evidence_ids or []),
            "status": c.status,
        }
        for c in claims.list(session_id, limit=10_000_000)
    ]
    obs_rows = [
        {"source": o.source, "kind": o.kind, "content": o.content, "at": o.created_at}
        for o in observations.list(session_id, limit=10_000_000)
    ]
    note_rows = [
        {"phase": n.phase, "niche": n.niche, "text": n.text}
        for n in notes.list(session_id, limit=10_000_000)
    ]
    reasoning_rows: list[dict[str, Any]] = []
    if thoughts is not None:
        try:
            rows = thoughts.every(session_id) if hasattr(thoughts, "every") else []
            for t in rows:
                detail = str(getattr(t, "detail", "") or "").strip()
                if detail:
                    reasoning_rows.append({
                        "label": str(getattr(t, "label", "") or "thinking"),
                        "at": str(getattr(t, "created_at", "") or ""),
                        "excerpt": detail,
                    })
        except Exception:
            reasoning_rows = []
    action_rows: list[dict[str, Any]] = []
    if trace is not None:
        try:
            for entry in trace.tail(session_id, limit=10_000_000):
                action_rows.append({
                    "at": getattr(entry, "created_at", ""),
                    "kind": getattr(entry, "kind", ""),
                    "text": str(getattr(entry, "text", "") or ""),
                })
        except Exception:
            action_rows = []
    owner_rows: list[dict[str, Any]] = []
    if owner_messages is not None:
        try:
            for m in owner_messages.journal(session_id, limit=10_000_000):
                owner_rows.append({
                    "at": getattr(m, "created_at", ""),
                    "text": str(getattr(m, "text", "") or ""),
                })
        except Exception:
            owner_rows = []
    memory_rows: list[dict[str, Any]] = []
    if memory is not None:
        try:
            for e in memory.list(session_id):
                text = str(getattr(e, "text", "") or "")
                if text.strip():
                    memory_rows.append({
                        "kind": getattr(e, "kind", "") or "memory",
                        "phase": getattr(e, "phase", "") or "",
                        "at": getattr(e, "created_at", "") or "",
                        "text": text,
                    })
        except Exception:
            memory_rows = []
    screenshot_rows: list[dict[str, Any]] = []
    for ev in evidence_rows:
        if not ev.get("has_screenshot"):
            continue
        screenshot_rows.append({
            "evidence_id": ev["id"],
            "kind": ev["kind"],
            "title": ev["title"],
            "marketplace": ev["marketplace"],
        })

    return {
        "session": {
            "id": session.id,
            "name": session.name,
            "mode": session.mode,
            "status": session.status,
            "objective": session.objective,
            "owner_brief": session.prompt,
            "marketplaces": list(session.marketplaces or []),
            "parent_session_id": getattr(session, "parent_session_id", None),
            "created_at": session.created_at,
        },
        "report": (
            {
                "id": report.id,
                "title": report.title,
                "kind": report.kind,
                "created_at": report.created_at,
                "markdown": body,
                "meta": report.meta or {},
            }
            if report is not None
            else None
        ),
        # The structured record the report was built from: opportunities,
        # competitors, consumer intelligence, the candidate ledger, the
        # evidence appendix, finalist dossiers, the adjacent ledger.
        "structured_report": model_json,
        "phases": _phase_outputs(checkpoints, session_id, phase_order or []),
        "candidates": cand_rows,
        "verifications": ver_rows,
        "claims": claim_rows,
        "observations": obs_rows,
        "notes": note_rows,
        "reasoning": reasoning_rows,
        "actions": action_rows,
        "owner_guidance": owner_rows,
        "memory": memory_rows,
        "screenshots": screenshot_rows,
        "evidence": evidence_rows,
        "prior_runs": list(prior_runs or []),
    }


def render_chat_prompt(
    dossier: dict[str, Any],
    history: list[ChatMessage],
    question: str,
) -> str:
    """The full record + the entire conversation + the new question.

    The transcript is passed verbatim: summarising the thread is how a chat
    assistant forgets what "that one" referred to three turns ago.
    """
    parts = [
        (
            "THE RESEARCH RECORD FOR THIS CONVERSATION (complete — the same "
            "record the report was written from, nothing summarised):"
        ),
        json.dumps(dossier, ensure_ascii=False, default=str),
    ]
    if history:
        lines = []
        for m in history:
            who = "OWNER" if m.role == "owner" else "ANALYST"
            meta = getattr(m, "meta", None) or {}
            text = m.text or ""
            if meta.get("images"):
                text = ("[image attached] " + text).strip()
            if meta.get("voice"):
                text = ("[voice note] " + text).strip()
            lines.append(f"{who}: {text}")
        parts.append(
            "\nCONVERSATION SO FAR (oldest first — this thread is the context "
            "the owner is speaking in):\n" + "\n\n".join(lines)
        )
    parts.append(
        "\nOWNER'S QUESTION (answer it now, as the analyst who did this "
        "research; markdown, no preamble):\n" + question.strip()
    )
    return "\n".join(parts)


async def answer(
    *,
    model: Any,
    session_id: str,
    dossier: dict[str, Any],
    history: list[ChatMessage],
    question: str,
    max_tokens: int = 4_000,
    reasoning_effort: str | None = None,
    audio_data: bytes | None = None,
    audio_format: str = "wav",
    images: list[bytes] | None = None,
) -> tuple[str, int | None]:
    """One analyst turn. Returns (reply text, thought id) in markdown.

    The thought id is the owner-visible chain of thought this call opened, so
    the answer in the conversation can offer its reasoning on tap. When the
    owner sent a voice note, the audio is attached to this same model call so
    the analyst hears it and answers like a typed message. Attached images
    (already JPEG bytes) go with it too, even if vision is off elsewhere.
    """
    prompt = render_chat_prompt(dossier, history, question)
    extra: dict[str, Any] = {}
    if audio_data is not None:
        extra["audio_data"] = audio_data
        extra["audio_format"] = audio_format
    if images:
        extra["reference_images"] = list(images)
        extra["force_vision"] = True
    reply = await model.call(
        session_id,
        system=CHAT_SYSTEM,
        user=prompt,
        label="Answering the owner's question about the report",
        max_tokens=max_tokens,
        text_mode=True,
        reasoning_effort=reasoning_effort,
        **extra,
    )
    text = str(getattr(reply, "raw", "") or "").strip()
    return text, getattr(reply, "thought_id", None)
