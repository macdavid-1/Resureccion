"""Owner-only Tests tab API: send a voice note to the model.

This is the experiment surface behind the Tests tab. It records nothing in a
research session: the owner sends one audio clip, the model hears it, and the
reply comes straight back so audio understanding can be judged before voice is
wired into the chats.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from app.routes.deps import require_owner_sync
from app.security import AuthError

router = APIRouter(prefix="/api/tests", tags=["tests"])

# A voice note, not a podcast: 20 MB of WAV is about 10 minutes of 16 kHz mono.
MAX_AUDIO_BYTES = 20 * 1024 * 1024
AUDIO_FORMATS = ("wav", "mp3")

VOICE_TEST_SYSTEM = """VOICE NOTE TEST — report only what you can actually hear.

You receive ONE voice note as audio input. The owner is testing your audio
understanding, so accuracy matters more than sounding confident.

Answer in markdown with these parts:
1. **Transcript** — word for word, in the language spoken. Mark anything you
   cannot make out as [unclear]. If you cannot understand the speech at all,
   say that plainly instead of guessing.
2. **What else I hear** — only clearly audible things: background noise, music,
   other speakers, tone or emotion. Say "nothing else clear" if that is true.
3. **Reply** — a short direct answer to what the speaker said or asked.

If the owner gave an instruction below, follow it too. Never invent words you
did not hear."""

DEFAULT_INSTRUCTION = (
    "Transcribe this voice note word for word, then reply to what I said."
)


class AudioTestRequest(BaseModel):
    audio_base64: str
    format: str = "wav"
    prompt: str = ""


def _auth(request: Request) -> Any:
    """Owner-only: the Tests tab spends model credits and is not for User 1."""
    try:
        return require_owner_sync(request)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.post("/audio")
async def test_audio(body: AudioTestRequest, request: Request) -> dict[str, Any]:
    """Send one audio clip to the primary model and return its answer."""
    _auth(request)
    st = request.app.state

    raw = (body.audio_base64 or "").strip()
    if raw.startswith("data:") and "," in raw:
        raw = raw.split(",", 1)[1]
    if not raw:
        raise HTTPException(status_code=400, detail="audio is required")
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=400, detail="audio is not valid base64") from exc
    if not data:
        raise HTTPException(status_code=400, detail="audio is empty")
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(
            status_code=413,
            detail="audio is too large (20 MB max) — send a shorter note",
        )
    fmt = (body.format or "wav").strip().lower()
    if fmt not in AUDIO_FORMATS:
        raise HTTPException(status_code=400, detail="format must be wav or mp3")
    if fmt == "wav" and data[:4] != b"RIFF":
        raise HTTPException(status_code=400, detail="audio is not a WAV file")
    instruction = (body.prompt or "").strip()
    if len(instruction) > 4_000:
        raise HTTPException(
            status_code=400, detail="instruction is too long (4000 characters max)"
        )
    instruction = instruction or DEFAULT_INSTRUCTION

    from app.model_client import ModelClient, ModelConfigError, ModelError

    client = ModelClient(st.config)
    timeout = float(getattr(st.config, "chat_timeout_seconds", 240) or 240)
    started = time.monotonic()
    try:
        try:
            reply = await asyncio.wait_for(
                client.call(
                    "tests",
                    system=VOICE_TEST_SYSTEM,
                    user=instruction,
                    label="Tests · voice note",
                    max_tokens=3_000,
                    temperature=0.2,
                    text_mode=True,
                    reasoning_effort=getattr(st.config, "chat_reasoning_effort", "low"),
                    audio_data=data,
                    audio_format=fmt,
                ),
                timeout=timeout,
            )
        except asyncio.TimeoutError as exc:
            raise HTTPException(
                status_code=504,
                detail=f"the model took longer than {int(timeout)}s and was stopped",
            ) from exc
        except ModelConfigError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ModelError as exc:
            raise HTTPException(
                status_code=502, detail=f"the model could not answer: {exc}"
            ) from exc
    finally:
        try:
            await client.aclose()
        except Exception:
            pass

    text = str(getattr(reply, "raw", "") or "").strip()
    usage = getattr(reply, "call_usage", None)
    return {
        "text": text,
        "model": getattr(reply, "model", ""),
        "elapsed_seconds": round(time.monotonic() - started, 2),
        "audio_bytes": len(data),
        "prompt_tokens": int(getattr(usage, "prompt_tokens", 0) or 0),
        "completion_tokens": int(getattr(usage, "completion_tokens", 0) or 0),
        "cost_usd": float(getattr(usage, "cost_usd", 0.0) or 0.0),
        "instruction": instruction,
    }
