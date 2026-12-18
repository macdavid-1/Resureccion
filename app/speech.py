"""Spoken analyst replies: DeepInfra MiMo-V2.5-TTS-VoiceDesign.

Long-pressing an analyst reply in a chat offers **Listen** and **Download
transcript**. Both call this module: the reply's markdown is turned into
speakable text, split into chunks the model accepts (its `text` field is
capped at 1,000 characters), synthesized through DeepInfra's native inference
endpoint, joined and encoded as an MP3.

The voice is always described by the same fixed `VOICE_DESCRIPTION`, verbatim.
DeepInfra bills this model at $0.00 per character, so listening is free.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import html
import os
import re
import shutil
import subprocess
import tempfile

import httpx

# DeepInfra native inference endpoint for the voice-design model.
SPEECH_MODEL = "XiaomiMiMo/MiMo-V2.5-tts-voicedesign"
SPEECH_ENDPOINT = f"https://api.deepinfra.com/v1/inference/{SPEECH_MODEL}"

# The voice description is fixed and sent verbatim on every request.
VOICE_DESCRIPTION = (
    "A calm, articulate British female narrator in her early thirties with a warm, "
    "medium-low chest voice and crisp diction. Smooth, unhurried pace with natural "
    "pauses between clauses, confident yet approachable tone, zero vocal fry or "
    "theatricality, studio-close clarity like a knowledgeable mentor explaining "
    "complex ideas effortlessly. Should sound very natural full of vibe warmth and "
    "emotion. Numbers should be pronounced in whole, rather than digit by digit, no "
    "matter how long or not straightforward the number appears to be. Very "
    "professional stress patterns and emphatic stress."
)

# The model accepts at most 1,000 characters of text per request.
MAX_CHUNK_CHARS = 1000
# MP3 lacks a 155 kbps frame step, so libmp3lame snaps this CBR target to the
# nearest valid step (160 kbps); the request still asks for 155k on purpose.
MP3_BITRATE_KBPS = 155
# Sample rate the MiMo TTS voice is generated at (PCM16LE mono, 24 kHz).
SPEECH_SAMPLE_RATE = 24000


class SpeechError(Exception):
    """Speech could not be generated, encoded or read."""


def speakable_text(markdown: str) -> str:
    """Turn a markdown reply into plain text that sounds right when spoken.

    Keeps every word of the reply; only markdown syntax, links, evidence
    citations, code fences, bullets and table pipes are reshaped into natural
    sentences. `[ev:ID](...)` citations are dropped (reading an evidence id
    aloud is noise), links keep their label, list items become their own
    sentences and table cells are read with commas between them.
    """
    raw = str(markdown or "").replace("\r\n", "\n").replace("\r", "\n")
    # Fence lines (```lang) carry no spoken content.
    raw = re.sub(r"(?m)^\s*```[^\n]*$", "", raw)
    lines: list[str] = []
    for line in raw.split("\n"):
        s = line.strip()
        if not s:
            lines.append("")
            continue
        # Table separator row: |---|---|
        if "|" in s and "-" in s and re.fullmatch(r"[\s:|-]+", s):
            continue
        if s.startswith("|") and s.endswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            s = ", ".join(c for c in cells if c)
        # Horizontal rule.
        if re.fullmatch(r"([-*_])(\s*\1){2,}", s):
            continue
        s = re.sub(r"^#{1,6}\s+", "", s)
        s = re.sub(r"^>\s?", "", s)
        s = re.sub(r"^[-*+•]\s+", "", s)
        s = re.sub(r"^\d+[.)]\s+", "", s)
        lines.append(s)
    text = "\n".join(lines)
    # Images keep their alt text; citations disappear; links keep their label.
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[ev:[^\]]*\]\([^)]*\)", "", text, flags=re.IGNORECASE)
    # Saved report citations are links labelled "evidence": never read aloud.
    text = re.sub(r"\[evidence\]\([^)]*\)", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    # Inline markdown.
    text = text.replace("`", "").replace("**", "")
    text = re.sub(r"__([^_]+)__", r"\1", text)
    text = re.sub(r"(?<![\w*])\*([^*\n]+)\*(?![\w*])", r"\1", text)
    # Comments and HTML tags are not read aloud.
    text = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _split_long(piece: str, max_chars: int) -> list[str]:
    """Split one over-long sentence on clause/space boundaries."""
    out: list[str] = []
    rest = piece.strip()
    while len(rest) > max_chars:
        cut = rest.rfind(" ", 0, max_chars + 1)
        if cut < max_chars // 2:
            cut = max_chars
        head = rest[:cut].strip()
        if head:
            out.append(head)
        rest = rest[cut:].strip()
    if rest:
        out.append(rest)
    return out


def split_for_tts(text: str, limit: int = MAX_CHUNK_CHARS) -> list[str]:
    """Split plain text into sentence-aligned chunks within the model limit."""
    flat = re.sub(r"\s+", " ", str(text or "")).strip()
    if not flat:
        return []
    max_chars = max(80, min(MAX_CHUNK_CHARS, int(limit or MAX_CHUNK_CHARS)))
    sentences = re.split(r"(?<=[.!?…])\s+", flat)
    chunks: list[str] = []
    buf = ""
    for sent in sentences:
        sent = sent.strip()
        if not sent:
            continue
        if len(sent) > max_chars:
            if buf:
                chunks.append(buf)
                buf = ""
            chunks.extend(_split_long(sent, max_chars))
            continue
        if not buf:
            buf = sent
        elif len(buf) + 1 + len(sent) <= max_chars:
            buf += " " + sent
        else:
            chunks.append(buf)
            buf = sent
    if buf:
        chunks.append(buf)
    return [c.strip() for c in chunks if c.strip()]


def _audio_from_response(resp: httpx.Response) -> bytes:
    """Pull the WAV bytes out of a DeepInfra inference response."""
    ctype = (resp.headers.get("content-type") or "").lower()
    if ctype.startswith("audio/"):
        data = resp.content
        if data[:4] != b"RIFF":
            raise SpeechError("text-to-speech returned audio that is not WAV")
        return data
    try:
        body = resp.json()
    except Exception as exc:  # noqa: BLE001 - surfaced as a SpeechError
        raise SpeechError("text-to-speech returned an unreadable response") from exc
    audio = body.get("audio") if isinstance(body, dict) else None
    status = ""
    if isinstance(body, dict) and isinstance(body.get("inference_status"), dict):
        status = str(body["inference_status"].get("status") or "")
    if not isinstance(audio, str) or not audio.strip():
        raise SpeechError(
            "text-to-speech returned no audio" + (f" ({status})" if status else "")
        )
    raw = audio.strip()
    if raw.startswith("data:"):
        raw = raw.split(",", 1)[1] if "," in raw else ""
    try:
        data = base64.b64decode(raw)
    except (binascii.Error, ValueError) as exc:
        raise SpeechError("text-to-speech returned invalid audio data") from exc
    if data[:4] != b"RIFF":
        raise SpeechError("text-to-speech returned audio that is not WAV")
    return data


async def _tts_chunk(
    client: httpx.AsyncClient, api_key: str, chunk: str, timeout: float
) -> bytes:
    """One model call: one chunk of text to one WAV clip."""
    payload = {
        "text": chunk,
        "voice": VOICE_DESCRIPTION,
        "output_format": "wav",
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    last = ""
    for attempt in range(1, 4):
        try:
            resp = await client.post(
                SPEECH_ENDPOINT, headers=headers, json=payload, timeout=timeout
            )
        except httpx.HTTPError as exc:
            last = f"text-to-speech transport error: {exc}"
            if attempt < 3:
                await asyncio.sleep(min(2 ** attempt, 10))
                continue
            raise SpeechError(last) from exc
        if resp.status_code == 429 or resp.status_code >= 500:
            last = (
                f"text-to-speech endpoint returned {resp.status_code}: "
                f"{resp.text[:200]}"
            )
            if attempt < 3:
                await asyncio.sleep(min(2 ** attempt, 10))
                continue
            raise SpeechError(last)
        if resp.status_code != 200:
            raise SpeechError(
                f"text-to-speech request rejected ({resp.status_code}): "
                f"{resp.text[:300]}"
            )
        return _audio_from_response(resp)
    raise SpeechError(last or "text-to-speech failed")


def _ffmpeg_exe() -> str:
    """The ffmpeg binary: imageio-ffmpeg's bundled copy, else PATH."""
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.isfile(exe):
            return exe
    except Exception:  # noqa: BLE001 - fall back to a system ffmpeg
        pass
    found = shutil.which("ffmpeg")
    if found:
        return found
    raise SpeechError("MP3 encoder (ffmpeg) is not available on the server")


def encode_mp3_155k(wav_parts: list[bytes]) -> bytes:
    """Join WAV clips and encode them as one MP3 (155 kbps CBR target)."""
    if not wav_parts:
        raise SpeechError("no audio to encode")
    exe = _ffmpeg_exe()
    with tempfile.TemporaryDirectory(prefix="resurreccion-tts-") as tmp:
        inputs: list[str] = []
        for i, data in enumerate(wav_parts):
            path = os.path.join(tmp, f"part-{i}.wav")
            with open(path, "wb") as fh:
                fh.write(data)
            inputs.append(path)
        out_path = os.path.join(tmp, "speech.mp3")
        cmd = [exe, "-hide_banner", "-loglevel", "error", "-y"]
        if len(inputs) == 1:
            cmd += ["-i", inputs[0]]
            mapping: list[str] = []
        else:
            for path in inputs:
                cmd += ["-i", path]
            chains = ";".join(
                f"[{i}:a]aformat=sample_rates={SPEECH_SAMPLE_RATE}:"
                f"channel_layouts=mono[a{i}]"
                for i in range(len(inputs))
            )
            labels = "".join(f"[a{i}]" for i in range(len(inputs)))
            filt = f"{chains};{labels}concat=n={len(inputs)}:v=0:a=1[out]"
            mapping = ["-filter_complex", filt, "-map", "[out]"]
        cmd += mapping + [
            "-vn",
            "-codec:a", "libmp3lame",
            "-b:a", f"{MP3_BITRATE_KBPS}k",
            "-f", "mp3",
            out_path,
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SpeechError(f"could not run the MP3 encoder: {exc}") from exc
        if proc.returncode != 0 or not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
            tail = " | ".join((proc.stderr or "").strip().splitlines()[-3:])
            raise SpeechError(
                "MP3 encoding failed" + (f": {tail[:240]}" if tail else "")
            )
        with open(out_path, "rb") as fh:
            return fh.read()


async def synthesize_reply_speech(
    markdown: str,
    *,
    api_key: str,
    timeout: float = 180.0,
) -> bytes:
    """Speak one analyst reply: markdown in, MP3 bytes out.

    Long replies are split into chunks within the model's 1,000-character
    limit, synthesized one after another with the fixed voice description,
    then joined and encoded to MP3.
    """
    key = str(api_key or "").strip()
    if not key:
        raise SpeechError(
            "MODEL_API_KEY is not set — voice playback needs the DeepInfra key."
        )
    text = speakable_text(markdown)
    chunks = split_for_tts(text)
    if not chunks:
        raise SpeechError("this reply has no text to read aloud")
    parts: list[bytes] = []
    async with httpx.AsyncClient(timeout=httpx.Timeout(timeout)) as client:
        for chunk in chunks:
            parts.append(await _tts_chunk(client, key, chunk, timeout))
    return await asyncio.to_thread(encode_mp3_155k, parts)
