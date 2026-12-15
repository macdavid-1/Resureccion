"""Tests for the model client (using an injected mock transport)."""
from __future__ import annotations

import json

import httpx
import pytest

from app.config import Config
from app.model_client import (
    ModelClient,
    ModelConfigError,
    ModelContractError,
    ModelError,
)


def _config(**overrides) -> Config:
    cfg = Config()
    cfg.model_api_key = "test-key"
    cfg.model_base_url = "https://fake.invalid/api/v1"
    cfg.model_name = "test-model"
    cfg.model_timeout_seconds = 5
    cfg.model_vision_enabled = False  # opt in per-test
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


def _transport(handler) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


def _response(content: dict) -> httpx.Response:
    return httpx.Response(200, json={
        "choices": [{"message": {"content": json.dumps(content)}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.001},
    })


@pytest.mark.asyncio
async def test_unconfigured_client_raises_model_config_error():
    cfg = _config()
    cfg.model_api_key = ""
    client = ModelClient(cfg)
    with pytest.raises(ModelConfigError):
        await client.call("s1", system="sys", user="usr")


@pytest.mark.asyncio
async def test_successful_call_returns_parsed_json():
    cfg = _config()
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("Authorization")
        seen["body"] = json.loads(request.content)
        return _response({"signals": [], "observations": []})

    client = ModelClient(cfg, transport=_transport(handler))
    reply = await client.call(
        "s1", system="sys", user="usr", expect_fields=("signals", "observations"),
    )
    assert reply.content == {"signals": [], "observations": []}
    assert seen["url"].startswith("https://fake.invalid/api/v1/chat/completions")
    assert seen["auth"] == "Bearer test-key"
    assert seen["body"]["model"] == "test-model"
    assert reply.usage.calls == 1
    assert reply.usage.prompt_tokens == 10
    await client.aclose()


@pytest.mark.asyncio
async def test_invisible_marks_in_key_and_title_do_not_break_headers():
    """A key pasted with U+200E (or a non-ASCII title) must not crash httpx."""
    cfg = _config(
        model_api_key="\u200esk-test\u200f",
        app_title="Resurrección\u200e",
    )
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("Authorization")
        seen["title"] = request.headers.get("X-Title")
        return _response({"signals": [], "observations": []})

    client = ModelClient(cfg, transport=_transport(handler))
    reply = await client.call(
        "s1", system="sys", user="usr", expect_fields=("signals", "observations"),
    )
    assert reply.content == {"signals": [], "observations": []}
    assert seen["auth"] == "Bearer sk-test"
    assert seen["title"] == "Resurreccion"
    await client.aclose()


@pytest.mark.asyncio
async def test_text_mode_returns_markdown_verbatim_and_asks_for_no_json():
    """The report is prose: no response_format, no JSON parsing, raw text back."""
    cfg = _config()
    seen: dict = {}
    markdown = "# A finding\n\nThe niche is thin — 1,204 results."

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "choices": [{"message": {"content": markdown}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 900},
        })

    client = ModelClient(cfg, transport=_transport(handler))
    reply = await client.call(
        "s1", system="sys", user="usr", text_mode=True, max_tokens=4000,
        expect_fields=("never", "checked"),
    )
    assert "response_format" not in seen["body"]
    assert seen["body"]["max_tokens"] == 4000
    assert reply.raw == markdown
    assert reply.content == {}
    await client.aclose()


@pytest.mark.asyncio
async def test_text_mode_empty_reply_is_an_error_not_an_empty_report():
    cfg = _config()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "   "}}],
            "usage": {},
        })

    client = ModelClient(cfg, transport=_transport(handler))
    with pytest.raises(ModelError):
        await client.call("s1", system="sys", user="usr", text_mode=True)
    await client.aclose()


@pytest.mark.asyncio
async def test_missing_expected_fields_raises_contract_error_no_retry():
    cfg = _config()
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return _response({"wrong": 1})

    client = ModelClient(cfg, transport=_transport(handler))
    with pytest.raises(ModelContractError) as exc_info:
        await client.call("s1", system="s", user="u", expect_fields=("signals",))
    assert exc_info.value.missing == ["signals"]
    assert calls["n"] == 1  # contract errors must NOT be retried
    await client.aclose()


@pytest.mark.asyncio
async def test_4xx_surfaces_immediately_without_retry():
    cfg = _config()
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(401, text="unauthorized")

    client = ModelClient(cfg, transport=_transport(handler))
    with pytest.raises(ModelError) as exc_info:
        await client.call("s1", system="s", user="u")
    assert "401" in str(exc_info.value)
    assert calls["n"] == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_json_in_code_fence_is_extracted():
    cfg = _config()

    def handler(request: httpx.Request) -> httpx.Response:
        fenced = "```json\n" + json.dumps({"signals": [1]}) + "\n```"
        return httpx.Response(200, json={"choices": [{"message": {"content": fenced}}]})

    client = ModelClient(cfg, transport=_transport(handler))
    reply = await client.call("s1", system="s", user="u")
    assert reply.content == {"signals": [1]}
    await client.aclose()


@pytest.mark.asyncio
async def test_vision_screenshot_attached_as_image_part():
    cfg = _config(model_vision_enabled=True)
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return _response({"ok": True})

    client = ModelClient(cfg, transport=_transport(handler))
    png = b"\x89PNG-fake-bytes"
    await client.call("s1", system="s", user="analyze", screenshot_png=png)
    content = seen["body"]["messages"][1]["content"]
    assert isinstance(content, list)
    assert content[0]["type"] == "text"
    assert content[0]["text"] == "analyze"
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    # base64 payload must decode back to the original bytes
    import base64

    b64 = content[1]["image_url"]["url"].split(",", 1)[1]
    assert base64.b64decode(b64) == png
    await client.aclose()


@pytest.mark.asyncio
async def test_vision_disabled_sends_plain_text():
    cfg = _config(model_vision_enabled=False)
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return _response({"ok": True})

    client = ModelClient(cfg, transport=_transport(handler))
    await client.call("s1", system="s", user="analyze", screenshot_png=b"png")
    content = seen["body"]["messages"][1]["content"]
    assert content == "analyze"
    await client.aclose()


@pytest.mark.asyncio
async def test_no_screenshot_sends_plain_text_even_with_vision_on():
    cfg = _config(model_vision_enabled=True)
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return _response({"ok": True})

    client = ModelClient(cfg, transport=_transport(handler))
    await client.call("s1", system="s", user="analyze")
    assert seen["body"]["messages"][1]["content"] == "analyze"
    await client.aclose()


def test_deepinfra_defaults():
    """Defaults must target MiMo-V2.6-Flash on DeepInfra (a thinking model)."""
    from app.model_client import DEFAULT_BASE_URL, DEFAULT_MODEL
    assert DEFAULT_BASE_URL == "https://api.deepinfra.com/v1/openai"
    assert DEFAULT_MODEL == "XiaomiMiMo/MiMo-V2.6-Flash"
    cfg = Config()
    assert cfg.model_base_url == DEFAULT_BASE_URL
    assert cfg.model_name == DEFAULT_MODEL
    assert cfg.model_vision_enabled is True


@pytest.mark.asyncio
async def test_thinking_is_on_by_default_and_sends_reasoning_effort():
    """Thinking is the default: reasoning_effort must ride the payload."""
    cfg = _config()
    assert cfg.model_thinking_enabled is True
    assert cfg.model_reasoning_effort == "high"
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return _response({"ok": True})

    client = ModelClient(cfg, transport=_transport(handler))
    await client.call("s1", system="s", user="u")
    assert seen["body"]["reasoning_effort"] == "high"
    await client.aclose()


@pytest.mark.asyncio
async def test_reasoning_effort_can_be_lowered():
    """MODEL_REASONING_EFFORT=low must be what actually ships."""
    cfg = _config(model_reasoning_effort="low")
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return _response({"ok": True})

    client = ModelClient(cfg, transport=_transport(handler))
    await client.call("s1", system="s", user="u")
    assert seen["body"]["reasoning_effort"] == "low"
    await client.aclose()


@pytest.mark.asyncio
async def test_a_call_can_override_the_reasoning_effort():
    """Chat answers think at low, mini sessions at medium, research keeps the
    configured default — per call, not per process."""
    cfg = _config(model_reasoning_effort="high")
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return _response({"ok": True})

    client = ModelClient(cfg, transport=_transport(handler))
    await client.call("s1", system="s", user="u", reasoning_effort="low")
    await client.call("s1", system="s", user="u", reasoning_effort="medium")
    await client.call("s1", system="s", user="u")
    assert [b["reasoning_effort"] for b in seen] == ["low", "medium", "high"]
    await client.aclose()


@pytest.mark.asyncio
async def test_thinking_disabled_omits_reasoning_effort():
    """MODEL_THINKING=false must not send the parameter at all."""
    cfg = _config(model_thinking_enabled=False)
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return _response({"ok": True})

    client = ModelClient(cfg, transport=_transport(handler))
    await client.call("s1", system="s", user="u")
    assert "reasoning_effort" not in seen["body"]
    await client.aclose()


def test_reasoning_effort_is_validated(monkeypatch) -> None:
    """A typo in the effort must be a loud boot error, never a silent default."""
    monkeypatch.setenv("MODEL_REASONING_EFFORT", "ultra")
    with pytest.raises(RuntimeError, match="MODEL_REASONING_EFFORT"):
        Config()
    monkeypatch.delenv("MODEL_REASONING_EFFORT")
    monkeypatch.setenv("CHAT_REASONING_EFFORT", "ultra")
    with pytest.raises(RuntimeError, match="CHAT_REASONING_EFFORT"):
        Config()
    monkeypatch.delenv("CHAT_REASONING_EFFORT")
    monkeypatch.setenv("MINI_SESSION_REASONING_EFFORT", "ultra")
    with pytest.raises(RuntimeError, match="MINI_SESSION_REASONING_EFFORT"):
        Config()


def test_conversation_and_mini_session_reasoning_defaults(monkeypatch) -> None:
    """Chat talks at low effort; live mini-session work at medium."""
    monkeypatch.delenv("CHAT_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("MINI_SESSION_REASONING_EFFORT", raising=False)
    cfg = Config()
    assert cfg.chat_reasoning_effort == "low"
    assert cfg.mini_session_reasoning_effort == "medium"
    assert cfg.model_reasoning_effort == "high", "research keeps its own setting"


def test_single_source_of_truth_for_model_default() -> None:
    """config and model_client must agree — a half-applied model switch is
    exactly the failure this guards."""
    from app import config as config_mod
    from app import model_client as mc

    assert mc.DEFAULT_MODEL == config_mod.DEFAULT_MODEL
    assert mc.DEFAULT_BASE_URL == config_mod.DEFAULT_BASE_URL


@pytest.mark.asyncio
async def test_usage_accounting_accumulates():
    cfg = _config()

    def handler(request: httpx.Request) -> httpx.Response:
        return _response({"ok": True})

    client = ModelClient(cfg, transport=_transport(handler))
    await client.call("s1", system="s", user="u")
    await client.call("s1", system="s", user="u")
    d = client.usage_dict()
    assert d["calls"] == 2
    assert d["prompt_tokens"] == 20
    assert d["configured"] is True
    assert d["model"] == "test-model"
    await client.aclose()


@pytest.mark.asyncio
async def test_reference_images_are_attached_as_vision_parts():
    """Image-only / image-steered sessions: the owner's uploads must reach
    the model's eyes — screenshot first, then every reference image."""
    from app.model_client import MAX_REFERENCE_IMAGES_PARTS

    cfg = _config(model_vision_enabled=True)
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return _response({"ok": True})

    client = ModelClient(cfg, transport=_transport(handler))
    await client.call(
        "s1", system="s", user="u",
        screenshot_png=b"png-bytes",
        reference_images=[b"ref-one", b"ref-two"],
    )
    parts = seen["body"]["messages"][1]["content"]
    assert [p["type"] for p in parts] == ["text", "image_url", "image_url", "image_url"]
    urls = [p["image_url"]["url"] for p in parts[1:]]
    assert urls[0].startswith("data:image/png;base64,")  # live screenshot first
    assert all(u.startswith("data:image/jpeg;base64,") for u in urls[1:])
    # Defense in depth: a pathological upload set is capped per request.
    await client.call(
        "s1", system="s", user="u",
        reference_images=[b"x" for _ in range(MAX_REFERENCE_IMAGES_PARTS + 5)],
    )
    parts2 = seen["body"]["messages"][1]["content"]
    assert len(parts2) == 1 + MAX_REFERENCE_IMAGES_PARTS
    await client.aclose()


# ---------- streamed reasoning → the owner's chain of thought ----------
def _sse(*chunks) -> httpx.Response:
    """A real SSE body: reasoning deltas, then content, then [DONE]."""
    body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=body.encode(),
    )


@pytest.mark.asyncio
async def test_streaming_answer_feeds_the_live_thought(db, config):
    """The stream IS the owner's live chain of thought: reasoning deltas are
    appended as they arrive, and the row closes as done with the text kept."""
    from app.sessions import SessionStore
    from app.thoughts import STATUS_DONE, ThoughtStore

    sid = SessionStore(db, config).create(mode="prompt", prompt="x").id
    store = ThoughtStore(db)
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return _sse(
            {"choices": [{"delta": {"reasoning_content": "weighing demand "}}]},
            {"choices": [{"delta": {"reasoning_content": "vs saturation"}}]},
            {"choices": [{"delta": {"content": '{"signals": []}'}}],
             "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
        )

    cfg = _config()
    client = ModelClient(cfg, thoughts=store, transport=_transport(handler))
    reply = await client.call(sid, system="sys", user="usr", label="Phase 1 · step 1")

    assert seen["body"]["stream"] is True
    assert reply.content == {"signals": []}
    assert reply.usage.prompt_tokens == 10  # usage rides the final chunk
    assert reply.thought_id is not None
    thought = store.get(reply.thought_id)
    assert thought.status == STATUS_DONE
    assert thought.detail == "weighing demand vs saturation"
    assert thought.label == "Phase 1 · step 1"
    await client.aclose()


@pytest.mark.asyncio
async def test_stream_rejected_falls_back_to_the_plain_request():
    """The plain POST is the contract: an endpoint that will not take
    `stream` costs one extra request, never a failed call."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if json.loads(request.content).get("stream"):
            return httpx.Response(400, text="stream is not supported here")
        return _response({"ok": True})

    client = ModelClient(_config(), transport=_transport(handler))
    reply = await client.call("s1", system="s", user="u")
    assert reply.content == {"ok": True}
    assert calls["n"] == 2
    await client.aclose()


@pytest.mark.asyncio
async def test_stream_rejected_by_url_is_one_plain_request():
    """A wrong URL 404s identically either way — no pointless double call."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(404, text="not found")

    client = ModelClient(_config(), transport=_transport(handler))
    with pytest.raises(ModelError) as exc_info:
        await client.call("s1", system="s", user="u")
    assert "404" in str(exc_info.value)
    assert calls["n"] == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_endpoint_that_answers_json_instead_of_streaming_costs_one_request():
    """Providers that ignore `stream` and answer with a plain JSON body are
    consumed as-is — the body is not paid for twice."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return _response({"ok": True})

    client = ModelClient(_config(), transport=_transport(handler))
    reply = await client.call("s1", system="s", user="u")
    assert reply.content == {"ok": True}
    assert calls["n"] == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_plain_response_reasoning_captured_when_not_streaming(db, config):
    """A non-streamed answer still has its reasoning on the message — the
    thought exists either way, it just is not live."""
    from app.sessions import SessionStore
    from app.thoughts import STATUS_DONE, ThoughtStore

    sid = SessionStore(db, config).create(mode="prompt", prompt="x").id
    store = ThoughtStore(db)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={
            "choices": [{"message": {
                "content": json.dumps({"ok": True}),
                "reasoning_content": "thought this through",
            }}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2},
        })

    client = ModelClient(_config(), thoughts=store, transport=_transport(handler))
    reply = await client.call(sid, system="s", user="u")
    thought = store.get(reply.thought_id)
    assert thought.status == STATUS_DONE
    assert thought.detail == "thought this through"
    await client.aclose()


@pytest.mark.asyncio
async def test_model_stream_false_forces_the_plain_request():
    """MODEL_STREAM=false is the kill switch: no `stream` key ever ships."""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return _response({"ok": True})

    client = ModelClient(_config(model_stream_enabled=False), transport=_transport(handler))
    await client.call("s1", system="s", user="u")
    assert "stream" not in seen["body"]
    await client.aclose()


@pytest.mark.asyncio
async def test_failed_call_closes_the_thought_as_failed(db, config):
    """A 4xx must never leave a row claiming to be streaming forever."""
    from app.sessions import SessionStore
    from app.thoughts import STATUS_FAILED, STATUS_STREAMING, ThoughtStore

    sid = SessionStore(db, config).create(mode="prompt", prompt="x").id
    store = ThoughtStore(db)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="unauthorized")

    client = ModelClient(_config(), thoughts=store, transport=_transport(handler))
    with pytest.raises(ModelError):
        await client.call(sid, system="s", user="u")
    rows = store.recent(sid)
    assert rows and rows[0]["status"] == STATUS_FAILED
    assert store.live(sid) is None
    assert STATUS_STREAMING not in {r["status"] for r in rows}
    await client.aclose()


@pytest.mark.asyncio
async def test_reference_images_ignored_when_vision_disabled():
    """Vision off means the user content stays a plain string — no image
    parts, no payload bloat."""
    cfg = _config(model_vision_enabled=False)
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return _response({"ok": True})

    client = ModelClient(cfg, transport=_transport(handler))
    await client.call(
        "s1", system="s", user="u",
        screenshot_png=b"png", reference_images=[b"ref"],
    )
    assert isinstance(seen["body"]["messages"][1]["content"], str)
    await client.aclose()
