"""Tests for FifiResponder grounded clock answers, two-tier approval, and personalization."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from fifi.core.memory import UserMemoryStore
from fifi.core.responder import FifiResponder, ResponderResult, iter_sentences_from_deltas
from fifi.providers.base import ChatMessage, LLMResponse, ToolCall, ToolDefinition


class FakeLLM:
    def __init__(self, responses: list[LLMResponse] | None = None, fail: bool = False) -> None:
        self._responses = list(responses or [])
        self._fail = fail
        self.calls: list[list[ChatMessage]] = []

    def healthcheck(self) -> bool:
        return not self._fail

    def chat(
        self,
        messages: list[ChatMessage],
        tools: list[ToolDefinition] | None = None,
    ) -> LLMResponse:
        del tools
        self.calls.append(messages)
        if self._fail:
            raise RuntimeError("Ollama offline")
        if not self._responses:
            return LLMResponse(content="Sounds good.", model="qwen2.5:3b")
        return self._responses.pop(0)


def test_grounded_time_and_date_fast_paths() -> None:
    fixed_now = datetime(2026, 12, 5, 15, 45)
    llm = FakeLLM()
    responder = FifiResponder(llm=llm, now_fn=lambda: fixed_now)

    time_res = responder.answer("Hey, what is the time right now?")
    assert time_res.reply == "It's 3:45 PM."
    assert time_res.model == "local-clock"

    date_res = responder.answer("What is today's date?")
    assert date_res.reply == "Today is Saturday, December 5, 2026."
    assert len(llm.calls) == 0


def test_general_question_uses_llm_and_handles_tool_calls() -> None:
    fixed_now = datetime(2026, 12, 5, 15, 45)
    llm = FakeLLM(
        responses=[
            LLMResponse(
                content="",
                tool_calls=[ToolCall(id="c1", name="get_current_datetime", arguments={})],
                model="qwen2.5:3b",
            ),
            LLMResponse(
                content="It is Saturday afternoon at 3:45 PM, a great time to focus.",
                model="qwen2.5:3b",
            ),
        ]
    )
    responder = FifiResponder(llm=llm, now_fn=lambda: fixed_now)
    res = responder.answer("How is my afternoon looking?")

    assert "3:45 PM" in res.reply
    assert res.model == "qwen2.5:3b"
    assert len(llm.calls) == 2


def test_offline_llm_returns_graceful_fallback() -> None:
    responder = FifiResponder(llm=FakeLLM(fail=True))
    res = responder.answer("Explain quantum tunneling simply.")
    assert "Ollama" in res.reply
    assert res.model == "offline"


def test_memory_fast_paths_and_sentence_streaming(tmp_path: Path) -> None:
    memory = UserMemoryStore(path=tmp_path / "mem.json")
    responder = FifiResponder(llm=FakeLLM(), memory=memory)

    rem = responder.answer("Remember that I like quick bullet-free answers")
    assert rem.model == "local-memory"
    assert "bullet-free answers" in rem.reply

    who = responder.answer("What do you remember about me?")
    assert "bullet-free answers" in who.reply

    deltas = iter(["First ", "sentence. ", "Second ", "one!"])
    assert list(iter_sentences_from_deltas(deltas)) == ["First sentence.", "Second one!"]

    # First long clause splits at comma (>= 5 words) so TTS speaks without waiting for full reply.
    long_deltas = iter(
        ["I can help you open Calculator right away, ", "or browse YouTube for music."]
    )
    assert list(iter_sentences_from_deltas(long_deltas)) == [
        "I can help you open Calculator right away,",
        "or browse YouTube for music.",
    ]

    # Tool-call follow-up streams sentence chunks via chat_stream instead of blocking.
    class _StreamingToolLLM:
        model_name = "qwen2.5:3b"

        def chat(
            self,
            messages: list[ChatMessage],
            tools: list[ToolDefinition] | None = None,
        ) -> LLMResponse:
            del messages, tools
            return LLMResponse(
                content="",
                model=self.model_name,
                tool_calls=[ToolCall(id="c1", name="get_current_datetime", arguments={})],
            )

        def chat_stream(self, messages: list[ChatMessage]) -> object:
            del messages
            return iter(["It is noon now. ", "Have a great day!"])

    tool_resp = FifiResponder(llm=_StreamingToolLLM())  # type: ignore[arg-type]
    streamed = list(tool_resp.answer_stream("check the clock and open something"))
    assert streamed == ["It is noon now.", "Have a great day!"]

    done: list[ResponderResult] = []
    chunks = list(responder.answer_stream("What is the time?", on_done=done.append))
    assert len(chunks) == 1
    assert len(done) == 1
    assert done[0].model == "local-clock"


def test_two_tier_spoken_approval_and_first_go_rule_injection(tmp_path: Path) -> None:
    memory = UserMemoryStore(path=tmp_path / "mem.json")
    llm = FakeLLM()
    responder = FifiResponder(llm=llm, memory=memory)

    # Implicit critical preference ("I prefer Chrome") triggers approval question
    res1 = responder.answer("Actually, I prefer Chrome for browsing.")
    assert "Should I save Chrome" in res1.reply
    assert memory.snapshot().preferences == {}

    # User says "Yes" -> commits immediately in <1 ms
    res_yes = responder.answer("Yes, please do.")
    assert res_yes.model == "local-memory"
    assert memory.snapshot().preferences["browser"] == "Chrome"

    # Non-critical behavioral rule saves automatically and appears in next LLM prompt
    responder.answer("From now on, never repeat my question back.")
    assert "never repeat my question back" in memory.snapshot().rules[-1].lower()

    responder.answer("Explain SSD speed.")
    system_msg = llm.calls[-1][0].content
    assert "HARD USER RULES:" in system_msg
    assert "browser=Chrome" in system_msg
