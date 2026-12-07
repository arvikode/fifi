"""Tests for persistent self-correction / RSI queue and Antigravity escalation."""

from __future__ import annotations

import json
from pathlib import Path

from fifi.cli import main as cli_main
from fifi.core.improvement import ImprovementEntry, ImprovementStore
from fifi.core.memory import UserMemoryStore
from fifi.core.notes import NoteManager
from fifi.core.responder import FifiResponder
from fifi.core.skills import SkillKnowledgeStore
from fifi.providers.base import ChatMessage, LLMResponse, ToolCall, ToolDefinition


class _ScriptedBrain:
    def __init__(self, replies: list[LLMResponse]) -> None:
        self._replies = list(replies)
        self.calls: list[list[ChatMessage]] = []
        self.model_name = "gemma4:e2b"

    def healthcheck(self) -> bool:
        return True

    def chat(
        self,
        messages: list[ChatMessage],
        tools: list[ToolDefinition] | None = None,
    ) -> LLMResponse:
        del tools
        self.calls.append(list(messages))
        return self._replies.pop(0) if self._replies else LLMResponse(content="Done.", model="deep")


def test_improvement_store_dedupes_and_resolves(tmp_path: Path) -> None:
    store = ImprovementStore(path=tmp_path / "improvement_queue.jsonl")
    assert "clear" in store.summarize_open_for_speech()

    e1 = store.record(
        ImprovementEntry(
            kind="failure",
            prompt="Maximize calculator",
            diagnosis="ShowWindow ignored UWP frame",
            suggested_fix="Add WindowPattern fallback",
            target_layer="code",
        )
    )
    e2 = store.record(
        ImprovementEntry(
            kind="failure",
            prompt="  maximize   calculator ",
            diagnosis="Verified rect stayed 418x675",
            suggested_fix="Use control_desktop_window",
            target_layer="code",
        )
    )
    assert e1.id == e2.id
    open_list = store.list_entries(status="open")
    assert len(open_list) == 1
    assert "Verified rect" in open_list[0].diagnosis
    assert "open improvement" in store.summarize_open_for_speech()

    assert store.resolve(e1.id, note="Patched control_desktop_window") is True
    assert store.list_entries(status="open") == []
    resolved = store.list_entries(status="resolved")
    assert len(resolved) == 1
    assert resolved[0].resolution_note == "Patched control_desktop_window"


def test_responder_self_improvement_fast_paths_and_deep_escalation(tmp_path: Path) -> None:
    store = ImprovementStore(path=tmp_path / "improvement_queue.jsonl")
    fast_llm = _ScriptedBrain([LLMResponse(content="I couldn't find that.", model="fast")])
    deep_llm = _ScriptedBrain(
        [
            LLMResponse(
                tool_calls=[
                    ToolCall(
                        id="rsi1",
                        name="report_self_improvement",
                        arguments={
                            "diagnosis": "Window was not maximized to full screen.",
                            "suggested_fix": "Verify monitor bounds after fullscreen toggle.",
                            "target_layer": "code",
                        },
                    )
                ],
                model="deep",
            ),
            LLMResponse(
                content="I logged that full-screen bug so Antigravity can patch it.",
                model="deep",
            ),
        ]
    )
    responder = FifiResponder(
        llm=fast_llm,
        deep_llm=deep_llm,
        memory=UserMemoryStore(path=tmp_path / "memory.json"),
        skills=SkillKnowledgeStore(user_dir=tmp_path / "skills"),
        notes=NoteManager(notes_dir=tmp_path / "notes"),
        improvements=store,
    )

    r_log = responder.answer("log this as an issue: Safari bookmark import missing")
    assert r_log.model == "local-rsi"
    assert "Antigravity" in r_log.reply

    r_q = responder.answer("what needs fixing")
    assert r_q.model == "local-rsi"
    assert "Safari bookmark import missing" in r_q.reply

    r_corr = responder.answer("No Fifi, Chrome is still not in full screen mode!")
    assert "logged that full-screen bug" in r_corr.reply.lower()
    open_entries = store.list_entries(status="open")
    assert len(open_entries) >= 2
    assert any("Window was not maximized" in e.diagnosis for e in open_entries)


def test_cli_feedback_list_and_resolve(tmp_path: Path, capsys: object) -> None:
    cfg_path = tmp_path / "config.yaml"
    mem_path = tmp_path / "memory.json"
    cfg_path.write_text(
        f"memory_path: {json.dumps(str(mem_path))}\n",
        encoding="utf-8",
    )
    store = ImprovementStore(path=tmp_path / "improvement_queue.jsonl")
    item = store.record(
        ImprovementEntry(
            kind="capability_gap",
            prompt="Open Slack",
            diagnosis="Not indexed",
            suggested_fix="Add StartApps hint",
        )
    )

    assert cli_main(["--config", str(cfg_path), "feedback"]) == 0
    assert cli_main(
        ["--config", str(cfg_path), "feedback", "--resolve", item.id, "--note", "Added"]
    ) == 0
    assert store.list_entries(status="open") == []
    del capsys
