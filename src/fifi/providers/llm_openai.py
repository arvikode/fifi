"""Model-independent LLM adapter for Ollama native /api/chat and any OpenAI /v1 endpoint."""

from __future__ import annotations

import ast
import json
import re
import time
from collections.abc import Iterator, Sequence
from typing import Any
from urllib.parse import urlparse

import httpx

from fifi.config import LLMConfig
from fifi.providers.base import ChatMessage, LLMResponse, ToolCall, ToolDefinition

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def _is_ollama_url(base_url: str) -> bool:
    parsed = urlparse(base_url)
    return parsed.port == 11434 or ":11434" in base_url


def _ollama_root(base_url: str) -> str:
    trimmed = base_url.rstrip("/")
    for suffix in ("/v1", "/api"):
        if trimmed.endswith(suffix):
            trimmed = trimmed[: -len(suffix)]
            break
    # Avoid Windows IPv6 [::1] lookup delays (5-60s) when Ollama binds IPv4 127.0.0.1.
    return trimmed.replace("://localhost:", "://127.0.0.1:")


def _to_openai_message(message: ChatMessage) -> dict[str, Any]:
    payload: dict[str, Any] = {"role": message.role, "content": message.content}
    if message.name:
        payload["name"] = message.name
    if message.tool_call_id:
        payload["tool_call_id"] = message.tool_call_id
    if message.tool_calls:
        payload["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": json.dumps(call.arguments),
                },
            }
            for call in message.tool_calls
        ]
    return payload


def _to_ollama_message(message: ChatMessage) -> dict[str, Any]:
    payload: dict[str, Any] = {"role": message.role, "content": message.content}
    if message.role == "tool" and message.name:
        payload["tool_name"] = message.name
    if message.tool_calls:
        payload["tool_calls"] = [
            {
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": call.arguments,
                },
            }
            for call in message.tool_calls
        ]
    return payload


def _to_tool_schema(tool: ToolDefinition) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.parameters,
        },
    }


def _parse_arguments(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        text = raw_args.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return {"_raw": text}
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    return {}


_PY_CALL_RE = re.compile(r"\b([a-z][a-z0-9_]{2,})\s*\(([^()\n]{0,240})\)")
_BARE_CALL_RE = re.compile(r"^([a-z][a-z0-9_]{2,})(?:\s*[:=]\s*|\s+)([^\n]{1,120})$")


def extract_fallback_tool_calls(
    content: str, tools: Sequence[ToolDefinition] | None = None
) -> list[ToolCall]:
    """Extract JSON or inline `tool(...)` / `tool arg` calls when models emit text."""
    if not content:
        return []
    candidates: list[str] = _JSON_BLOCK_RE.findall(content)
    stripped = content.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        candidates.append(stripped)

    calls: list[ToolCall] = []
    for idx, raw in enumerate(candidates, start=1):
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        name = obj.get("name") or obj.get("tool")
        if not isinstance(name, str) or not name.strip():
            continue
        args = obj.get("arguments") or obj.get("args") or obj.get("parameters") or {}
        calls.append(
            ToolCall(
                id=f"fallback_{idx}",
                name=name.strip(),
                arguments=_parse_arguments(args),
            )
        )
    if calls or not tools:
        return calls

    tool_map = {t.name: t for t in tools}
    for match in _PY_CALL_RE.finditer(content):
        fn_name = match.group(1)
        tool_def = tool_map.get(fn_name)
        if tool_def is None:
            continue
        try:
            tree = ast.parse(match.group(0), mode="eval")
        except SyntaxError:
            continue
        if not isinstance(tree.body, ast.Call) or not isinstance(tree.body.func, ast.Name):
            continue
        parsed_args: dict[str, Any] = {}
        try:
            for kw in tree.body.keywords:
                if kw.arg:
                    parsed_args[kw.arg] = ast.literal_eval(kw.value)
            if tree.body.args and not parsed_args:
                props = list((tool_def.parameters.get("properties") or {}).keys())
                if len(tree.body.args) == 1 and props:
                    parsed_args[str(props[0])] = ast.literal_eval(tree.body.args[0])
        except Exception:
            continue
        calls.append(
            ToolCall(
                id=f"fallback_{len(calls) + 1}",
                name=fn_name,
                arguments=parsed_args,
            )
        )
    if calls:
        return calls

    bare = _BARE_CALL_RE.match(stripped)
    if bare is not None:
        fn_name = bare.group(1)
        tool_def = tool_map.get(fn_name)
        if tool_def is not None:
            req = list(tool_def.parameters.get("required") or [])
            props = list((tool_def.parameters.get("properties") or {}).keys())
            key = str(req[0]) if len(req) == 1 else (str(props[0]) if props else "")
            if key:
                val = bare.group(2).strip().strip("\"'`")
                return [ToolCall(id="fallback_1", name=fn_name, arguments={key: val})]
    return calls


class OpenAICompatibleLLMProvider:
    """Model-independent adapter for Ollama (/api/chat) and any OpenAI-compatible server."""

    def __init__(self, config: LLMConfig, client: httpx.Client | None = None) -> None:
        self._config = config
        self._owns_client = client is None
        self._use_ollama_native = _is_ollama_url(config.base_url)
        resolved_base = (
            _ollama_root(config.base_url)
            if self._use_ollama_native
            else config.base_url.rstrip("/")
        )
        self._client = client or httpx.Client(
            base_url=resolved_base,
            timeout=config.timeout_seconds,
            headers={
                "Authorization": f"Bearer {config.api_key}",
                "Content-Type": "application/json",
            },
        )

    @property
    def model_name(self) -> str:
        return self._config.model

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def healthcheck(self) -> bool:
        """Check whether the configured inference endpoint responds cleanly."""
        path = "/api/tags" if self._use_ollama_native else "/models"
        try:
            resp = self._client.get(path)
        except httpx.HTTPError:
            return False
        return resp.status_code == 200

    def chat(
        self,
        messages: list[ChatMessage],
        tools: list[ToolDefinition] | None = None,
    ) -> LLMResponse:
        """Send a chat completion request and normalize native or JSON-fallback tool calls."""
        if self._use_ollama_native:
            return self._chat_ollama_native(messages, tools)
        return self._chat_openai_v1(messages, tools)

    def chat_stream(self, messages: list[ChatMessage]) -> Iterator[str]:
        """Yield incremental text deltas for low-latency streaming voice replies."""
        if self._use_ollama_native:
            payload: dict[str, Any] = {
                "model": self._config.model,
                "messages": [_to_ollama_message(m) for m in messages],
                "stream": True,
                "keep_alive": self._config.keep_alive,
                "options": {
                    "num_ctx": self._config.num_ctx,
                    "temperature": self._config.temperature,
                    "num_predict": self._config.max_tokens,
                },
            }
            if self._config.think is not None:
                payload["think"] = self._config.think
            with self._client.stream("POST", "/api/chat", json=payload) as resp:
                resp.raise_for_status()
                for line in resp.iter_lines():
                    if not line:
                        continue
                    data = json.loads(line)
                    delta = str((data.get("message") or {}).get("content") or "")
                    if delta:
                        yield delta
            return

        v1_payload: dict[str, Any] = {
            "model": self._config.model,
            "messages": [_to_openai_message(m) for m in messages],
            "temperature": self._config.temperature,
            "max_tokens": self._config.max_tokens,
            "stream": True,
        }
        with self._client.stream("POST", "/chat/completions", json=v1_payload) as resp:
            resp.raise_for_status()
            for line in resp.iter_lines():
                if not line or not line.startswith("data:"):
                    continue
                body = line[5:].strip()
                if body == "[DONE]":
                    break
                data = json.loads(body)
                choices = data.get("choices") or []
                if choices:
                    delta = str((choices[0].get("delta") or {}).get("content") or "")
                    if delta:
                        yield delta

    def _chat_ollama_native(
        self,
        messages: list[ChatMessage],
        tools: list[ToolDefinition] | None,
    ) -> LLMResponse:
        # Ollama's /api/chat honors options.num_ctx & think strictly (unlike /v1/chat/completions).
        payload: dict[str, Any] = {
            "model": self._config.model,
            "messages": [_to_ollama_message(m) for m in messages],
            "stream": False,
            "keep_alive": self._config.keep_alive,
            "options": {
                "num_ctx": self._config.num_ctx,
                "temperature": self._config.temperature,
                "num_predict": self._config.max_tokens,
            },
        }
        if self._config.think is not None:
            payload["think"] = self._config.think
        if tools:
            payload["tools"] = [_to_tool_schema(t) for t in tools]

        started = time.perf_counter()
        response = self._client.post("/api/chat", json=payload)
        if response.status_code == 500 and tools and any(
            k in response.text.lower() for k in ("call to tool", "tool call", "invalid arguments")
        ):
            # Recover cleanly when Ollama's Gemma4 parser chokes on malformed tool argument quotes.
            retry_msgs = [
                *payload["messages"],
                {
                    "role": "system",
                    "content": (
                        "Format every tool call argument as strict JSON with double-quoted "
                        'keys and double-quoted string values (no single quotes or "=").'
                    ),
                },
            ]
            response = self._client.post("/api/chat", json={**payload, "messages": retry_msgs})
        response.raise_for_status()
        latency_ms = (time.perf_counter() - started) * 1000.0
        data = response.json()

        message_data = data.get("message") or {}
        content = str(message_data.get("content") or "")
        thinking = str(message_data.get("thinking") or "")

        native_calls: list[ToolCall] = []
        for idx, raw_call in enumerate(message_data.get("tool_calls") or [], start=1):
            fn = raw_call.get("function") or {}
            name = str(fn.get("name") or "").strip()
            if not name:
                continue
            native_calls.append(
                ToolCall(
                    id=str(raw_call.get("id") or f"call_{idx}"),
                    name=name,
                    arguments=_parse_arguments(fn.get("arguments")),
                )
            )

        tool_calls = native_calls if native_calls else (
            extract_fallback_tool_calls(content, tools) if tools else []
        )
        raw_usage: dict[str, int] = {}
        if isinstance(data.get("prompt_eval_count"), (int, float)):
            raw_usage["prompt_tokens"] = int(data["prompt_eval_count"])
        if isinstance(data.get("eval_count"), (int, float)):
            raw_usage["completion_tokens"] = int(data["eval_count"])

        return LLMResponse(
            content=content,
            tool_calls=tool_calls,
            thinking=thinking,
            model=str(data.get("model") or self._config.model),
            latency_ms=latency_ms,
            raw_usage=raw_usage,
        )

    def _chat_openai_v1(
        self,
        messages: list[ChatMessage],
        tools: list[ToolDefinition] | None,
    ) -> LLMResponse:
        payload: dict[str, Any] = {
            "model": self._config.model,
            "messages": [_to_openai_message(m) for m in messages],
            "temperature": self._config.temperature,
            "max_tokens": self._config.max_tokens,
        }
        if tools:
            payload["tools"] = [_to_tool_schema(t) for t in tools]
            payload["tool_choice"] = "auto"

        started = time.perf_counter()
        response = self._client.post("/chat/completions", json=payload)
        response.raise_for_status()
        latency_ms = (time.perf_counter() - started) * 1000.0
        data = response.json()

        choices = data.get("choices") or []
        message_data = choices[0].get("message", {}) if choices else {}
        content = str(message_data.get("content") or "")
        thinking = str(message_data.get("reasoning") or message_data.get("thinking") or "")

        native_calls: list[ToolCall] = []
        for idx, raw_call in enumerate(message_data.get("tool_calls") or [], start=1):
            fn = raw_call.get("function") or {}
            name = str(fn.get("name") or "").strip()
            if not name:
                continue
            native_calls.append(
                ToolCall(
                    id=str(raw_call.get("id") or f"call_{idx}"),
                    name=name,
                    arguments=_parse_arguments(fn.get("arguments")),
                )
            )

        tool_calls = native_calls if native_calls else (
            extract_fallback_tool_calls(content, tools) if tools else []
        )
        usage = data.get("usage") or {}
        raw_usage = {
            k: int(v)
            for k, v in usage.items()
            if isinstance(v, (int, float))
        }
        return LLMResponse(
            content=content,
            tool_calls=tool_calls,
            thinking=thinking,
            model=str(data.get("model") or self._config.model),
            latency_ms=latency_ms,
            raw_usage=raw_usage,
        )
