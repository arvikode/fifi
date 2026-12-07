"""Tests for the model-independent Ollama and OpenAI-compatible LLM adapter."""

from __future__ import annotations

import json

import httpx

from fifi.config import LLMConfig
from fifi.providers.base import ChatMessage, ToolDefinition
from fifi.providers.llm_openai import OpenAICompatibleLLMProvider, extract_fallback_tool_calls


def test_ollama_native_enforces_num_ctx_and_parses_tool_calls() -> None:
    seen_payloads: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/api/tags"):
            return httpx.Response(200, json={"models": [{"name": "qwen3:4b"}]})
        assert request.url.path.endswith("/api/chat")
        payload = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(payload)
        return httpx.Response(
            200,
            json={
                "model": "qwen3:4b",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "function": {
                                "name": "open_app",
                                "arguments": {"name": "chrome"},
                            }
                        }
                    ],
                },
                "prompt_eval_count": 120,
                "eval_count": 18,
            },
        )

    client = httpx.Client(
        base_url="http://localhost:11434",
        transport=httpx.MockTransport(handler),
    )
    provider = OpenAICompatibleLLMProvider(LLMConfig(model="qwen3:4b", think=False), client=client)
    assert provider.healthcheck() is True

    resp = provider.chat(
        messages=[ChatMessage(role="user", content="Open Chrome")],
        tools=[
            ToolDefinition(
                name="open_app",
                description="Launch an application",
                parameters={"type": "object", "properties": {"name": {"type": "string"}}},
            )
        ],
    )

    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].name == "open_app"
    assert resp.tool_calls[0].arguments == {"name": "chrome"}
    assert seen_payloads[0]["options"] == {"num_ctx": 4096, "temperature": 0.2, "num_predict": 256}
    assert seen_payloads[0]["think"] is False
    assert seen_payloads[0]["stream"] is False


def test_openai_v1_fallback_json_tool_extraction_for_compact_models() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/chat/completions")
        return httpx.Response(
            200,
            json={
                "model": "custom-3b",
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": (
                                '```json\n'
                                '{"name": "scroll", "arguments": {"direction": "down"}}\n'
                                '```'
                            ),
                        }
                    }
                ],
            },
        )

    client = httpx.Client(
        base_url="http://localhost:8080/v1",
        transport=httpx.MockTransport(handler),
    )
    provider = OpenAICompatibleLLMProvider(
        LLMConfig(base_url="http://localhost:8080/v1", model="custom-3b"),
        client=client,
    )
    resp = provider.chat(
        messages=[ChatMessage(role="user", content="Scroll down")],
        tools=[ToolDefinition(name="scroll", description="Scroll screen")],
    )

    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].name == "scroll"
    assert resp.tool_calls[0].arguments == {"direction": "down"}


def test_ollama_streaming_deltas() -> None:
    ndjson = "\n".join(
        [
            json.dumps({"message": {"content": "Hello "}}),
            json.dumps({"message": {"content": "world!"}}),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/api/chat")
        body = json.loads(request.content.decode("utf-8"))
        assert body["stream"] is True
        return httpx.Response(200, text=ndjson)

    client = httpx.Client(
        base_url="http://localhost:11434",
        transport=httpx.MockTransport(handler),
    )
    provider = OpenAICompatibleLLMProvider(LLMConfig(model="qwen2.5:3b"), client=client)
    deltas = list(provider.chat_stream([ChatMessage(role="user", content="Say hi")]))
    assert "".join(deltas) == "Hello world!"


def test_gemma_audio_stt_screen_context_non_ascii_filter_and_fallback() -> None:
    import numpy as np

    from fifi.config import STTConfig
    from fifi.providers.base import STTResult
    from fifi.providers.stt_ollama import GemmaAudioSTTProvider, sanitize_gemma_transcript

    assert (
        sanitize_gemma_transcript('Transcription: "Hey Fifi\u2019s calculator"')
        == "Hey Fifi's calculator"
    )
    assert sanitize_gemma_transcript("EMPTY") == ""
    assert sanitize_gemma_transcript("சரி இப்ப நான்") == ""

    seen_bodies: list[dict[str, object]] = []
    responses = iter(
        [
            "Open the calculator and five times five",
            "சரி இப்ப நான்",
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/api/tags"):
            return httpx.Response(200, json={"models": [{"name": "gemma4:e2b"}]})
        body = json.loads(request.content.decode("utf-8"))
        seen_bodies.append(body)
        return httpx.Response(200, json={"message": {"content": next(responses)}})

    client = httpx.Client(base_url="http://127.0.0.1:11434", transport=httpx.MockTransport(handler))
    speech = (np.sin(np.arange(4800, dtype=np.float32) * 0.15) * 0.2).astype(np.float32)

    stt = GemmaAudioSTTProvider(
        STTConfig(),
        context_fn=lambda: "Window=YouTube - Chrome | Visible=[FA FA FA]",
        client=client,
    )
    res_ok = stt.transcribe(speech)
    assert res_ok.text == "Open the calculator and five times five"
    assert res_ok.confidence >= 0.8
    msg = seen_bodies[0]["messages"][0]  # type: ignore[index]
    assert "FA FA FA" in msg["content"]  # type: ignore[operator]
    assert seen_bodies[0]["options"]["num_ctx"] == 4096  # type: ignore[index]
    assert seen_bodies[0]["think"] is False
    assert isinstance(msg["images"][0], str) and len(msg["images"][0]) > 20  # type: ignore[index]

    # Tamil/non-English background speech is suppressed safely.
    res_tv = stt.transcribe(speech)
    assert res_tv.text == ""
    assert res_tv.confidence == 0.0

    # Offline fallback kicks in seamlessly if Ollama HTTP is unreachable.
    class _StubFallback:
        def transcribe(self, audio: object, sample_rate: int = 16000) -> STTResult:
            del audio, sample_rate
            return STTResult(text="fallback whisper output", confidence=0.85)

    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    stt_fb = GemmaAudioSTTProvider(
        STTConfig(),
        fallback_stt=_StubFallback(),  # type: ignore[arg-type]
        client=httpx.Client(
            base_url="http://127.0.0.1:11434",
            transport=httpx.MockTransport(failing_handler),
        ),
    )
    res_fb = stt_fb.transcribe(speech)
    assert res_fb.text == "fallback whisper output"


def test_fallback_py_call_bare_call_and_ollama_500_tool_parse_retry() -> None:
    tools = [
        ToolDefinition(
            name="desktop_calc",
            description="Calculate",
            parameters={
                "type": "object",
                "properties": {"expression": {"type": "string"}},
                "required": ["expression"],
            },
        )
    ]
    c1 = extract_fallback_tool_calls("desktop_calc(expression='+12')", tools)
    assert len(c1) == 1
    assert c1[0].name == "desktop_calc" and c1[0].arguments == {"expression": "+12"}

    c2 = extract_fallback_tool_calls("desktop_calc +12", tools)
    assert len(c2) == 1
    assert c2[0].name == "desktop_calc" and c2[0].arguments == {"expression": "+12"}

    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        assert request.url.path.endswith("/api/chat")
        if attempts == 1:
            return httpx.Response(
                500,
                json={"error": 'invalid arguments in call to tool "desktop_calc": invalid char'},
            )
        return httpx.Response(
            200,
            json={
                "model": "gemma4:e2b",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"function": {"name": "desktop_calc", "arguments": {"expression": "+12"}}}
                    ],
                },
            },
        )

    client = httpx.Client(
        base_url="http://127.0.0.1:11434",
        transport=httpx.MockTransport(handler),
    )
    provider = OpenAICompatibleLLMProvider(
        LLMConfig(model="gemma4:e2b", think=False),
        client=client,
    )
    resp = provider.chat([ChatMessage(role="user", content="add 12")], tools=tools)
    assert attempts == 2
    assert len(resp.tool_calls) == 1 and resp.tool_calls[0].arguments == {"expression": "+12"}
