"""Tests for unified planner capabilities and simple `.env` model switching."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from fifi.config import FifiConfig
from fifi.core.app import _build_task_manager, _init_computer_use
from fifi.core.cu_planner import (
    ChatCompletionsPlanner,
    ComputerUsePlanner,
    PlannerProvider,
    build_complete_fn,
    normalize_chat_completions_url,
    parse_model_variant,
    parse_planner_reply,
)
from fifi.core.episodic_memory import EpisodicMemoryStore
from fifi.core.memory import UserMemoryStore
from fifi.core.session_log import SessionLogger
from fifi.core.skills import SkillKnowledgeStore
from fifi.core.task_loop import ActionStep, StepEvidence
from fifi.core.world_state import WorldStateTracker
from fifi.providers import computer_use_gemini as cu_gemini
from fifi.providers.computer_use_gemini import GeminiComputerUseProvider
from fifi.tools.fifi_harness import FifiHarness, ViewportCapture


def _make_capture(w: int = 320, h: int = 180) -> ViewportCapture:
    return ViewportCapture(b"\xff\xd8\xff\xe0TEST", 0, 0, w, h)


def test_env_voice_and_planner_model_selection_and_key_isolation(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.chdir(tmp_path)
    for var in (
        "VOICE_API_KEY",
        "GEMINI_API_KEY",
        "VOICE_MODEL",
        "VOICE_VISION_MODEL",
        "VOICE_NAME",
        "PLANNER_PROVIDER",
        "PLANNER_MODEL",
        "PLANNER_BASE_URL",
        "PLANNER_API_KEY",
        "COMPUTER_USE_API_KEY",
        "COMPUTER_USE_MODEL",
        "COMPUTER_USE_PROVIDER",
        "GEMINI_COMPUTER_USE_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                'export VOICE_MODEL="gemini-4-voice-custom" # inline comment',
                "VOICE_VISION_MODEL='gemini-3.6-flash-lite'",
                "VOICE_NAME=Kore",
                "GEMINI_API_KEY=secret-gemini-key",
                "PLANNER_MODEL=opencode/muse-ember-1.1-free#max",
            ]
        ),
        encoding="utf-8",
    )

    cfg = FifiConfig.load(tmp_path / "missing.yaml")
    assert cfg.live.model == "gemini-4-voice-custom"
    assert cfg.live.vision_model == "gemini-3.6-flash-lite"
    assert cfg.live.voice_name == "Kore"
    assert cfg.live.api_key == "secret-gemini-key"
    # Auto-inferred provider from `opencode/` prefix and NEVER leaks GEMINI_API_KEY!
    assert cfg.computer_use.provider == "opencode"
    assert cfg.computer_use.model == "opencode/muse-ember-1.1-free#max"
    assert cfg.computer_use.api_key == ""

    # Explicit Ollama prefix + custom base_url override.
    monkeypatch.setenv("PLANNER_MODEL", "ollama/gemma4:e2b")
    monkeypatch.setenv("PLANNER_BASE_URL", "http://127.0.0.1:11434/v1")
    cfg_ollama = FifiConfig.load(tmp_path / "missing.yaml")
    assert cfg_ollama.computer_use.provider == "ollama"
    assert cfg_ollama.computer_use.model == "ollama/gemma4:e2b"
    assert cfg_ollama.computer_use.base_url == "http://127.0.0.1:11434/v1"
    assert cfg_ollama.computer_use.api_key == ""

    # Gemini planner (default and gemini-chat) DOES inherit GEMINI_API_KEY when omitted.
    monkeypatch.delenv("PLANNER_MODEL", raising=False)
    monkeypatch.delenv("PLANNER_BASE_URL", raising=False)
    env_file.write_text("GEMINI_API_KEY=secret-gemini-key\n", encoding="utf-8")
    monkeypatch.setenv("PLANNER_PROVIDER", "gemini-chat")
    monkeypatch.setenv("PLANNER_MODEL", "gemini-4-live")
    cfg_gem = FifiConfig.load(tmp_path / "missing.yaml")
    assert cfg_gem.computer_use.provider == "gemini-chat"
    assert cfg_gem.computer_use.api_key == "secret-gemini-key"


def test_gemini_live_cu_provider_and_planner_forward_new_harness_args(
    monkeypatch: Any,
) -> None:
    calls = iter(
        [
            {
                "action": "drag_and_drop",
                "path": "300,300->400,400; 400,400->450,450",
                "target_label": "dog ear",
                "app_name": "paint",
                "intent": "Sketch dog ear in Paint",
                "intent_confidence": 95,
                "understood_intent": "Draw dog ear strokes",
                "clarification_question": "",
            },
            {
                "action": "click_at",
                "x": 390,
                "y": 457,
                "target_label": "Dog nose",
                "coordinate_only": True,
                "app_name": "paint",
                "intent": "Fill dog nose",
                "intent_confidence": 0.92,
                "understood_intent": "Fill nose pixel area",
                "clarification_question": "",
            },
            {
                "action": "inspect",
                "target_label": "Red",
                "intent": "Find Red swatch",
                "intent_confidence": 95,
                "understood_intent": "Locate Red swatch",
                "clarification_question": "",
            },
            {
                "action": "window_control",
                "window_action": "maximize",
                "app_name": "paint",
                "intent": "Maximize Paint",
                "intent_confidence": 95,
                "understood_intent": "Maximize Paint window",
                "clarification_question": "",
            },
        ]
    )

    class _FakeWS:
        def __init__(self) -> None:
            self._setup_sent = False

        def __enter__(self) -> _FakeWS:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def send(self, raw: str) -> None:
            if '"setup"' in raw:
                self._setup_sent = False

        def recv(self, **_kwargs: Any) -> str:
            if not self._setup_sent:
                self._setup_sent = True
                return json.dumps({"setupComplete": {}})
            return json.dumps(
                {
                    "toolCall": {
                        "functionCalls": [
                            {"id": "call-1", "name": "plan_action", "args": next(calls)}
                        ]
                    }
                }
            )

        def close(self) -> None:
            return

    monkeypatch.setattr(cu_gemini, "_connect_live_websocket", lambda *_a, **_kw: _FakeWS())
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (64, 48), (255, 255, 255)).save(buf, format="JPEG")
    jpg = buf.getvalue()

    provider = GeminiComputerUseProvider(api_key="key", model="gemini-4-live")
    planner = ComputerUsePlanner(provider, lambda: ViewportCapture(jpg, 0, 0, 64, 48))

    d_drag = planner.decide("draw dog in paint", [], None)
    assert d_drag.steps[0].tool == "drag_screen"
    assert d_drag.steps[0].args["path"] == "300,300->400,400; 400,400->450,450"
    assert d_drag.steps[0].args["app_name"] == "paint"

    d_click = planner.decide("fill nose", [], None)
    assert d_click.steps[0].tool == "click_screen"
    assert d_click.steps[0].args["coordinate_only"] is True
    assert d_click.steps[0].args["app_name"] == "paint"
    assert d_click.steps[0].args["x"] == 390
    assert d_click.steps[0].args["label"] == "Dog nose"

    d_insp = planner.decide("find red", [], None)
    assert d_insp.steps[0].tool == "inspect_screen"
    assert d_insp.steps[0].args == {"query": "Red"}

    d_win = planner.decide("maximize paint", [], None)
    assert d_win.steps[0].tool == "window_control"
    assert d_win.steps[0].args == {"action": "maximize", "app_name": "paint"}
    assert "force" not in d_win.steps[0].args


def test_chat_completions_planner_parity_guards_and_transport(monkeypatch: Any) -> None:
    # Robust JSON extraction despite prose + trailing braces + float confidence scaling.
    raw_drag = (
        "Thinking: draw curve {not json} next:\n```json\n"
        '{"action":"drag","path":"100,200->1200,-10; 250,300->350,400","label":"arc",'
        '"app_name":"paint","intent_confidence":0.95,"understood_intent":"Draw arc"}\n'
        "``` done {ignored}"
    )
    drag_dec = parse_planner_reply(raw_drag, goal="draw dog")
    assert drag_dec.kind == "steps"
    assert drag_dec.steps[0].tool == "drag_screen"
    assert drag_dec.steps[0].args["path"] == "100,200->1000,0; 250,300->350,400"
    assert drag_dec.steps[0].args["app_name"] == "paint"

    # Clarification gate blocks unconfirmed window_control / inspect / navigate too.
    gated = parse_planner_reply('{"action":"window_control","app_name":"paint"}', goal="paint")
    assert gated.kind == "needs_user"

    # coordinate_only click requires explicit numeric coordinates.
    bad_coord = parse_planner_reply(
        '{"action":"click","coordinate_only":true,"label":"nose","intent_confidence":95,'
        '"understood_intent":"Fill"}',
        goal="fill",
    )
    assert bad_coord.kind == "failed"

    # ChatCompletionsPlanner enforces inspect_screen before accepting done + Gmail guard.
    planner = ChatCompletionsPlanner(
        lambda _m: '{"action":"done","reason":"all set","intent_confidence":95,'
        '"understood_intent":"Draw complete"}',
        _make_capture,
    )
    first_done = planner.decide("draw dog", [], None)
    assert first_done.kind == "steps"
    assert first_done.steps[0].tool == "inspect_screen"
    ev_inspected = [
        StepEvidence(
            ActionStep("inspect_screen", {}), True, "VIEWPORT RIGHT NOW: Paint"
        )
    ]
    second_done = planner.decide("draw dog", ev_inspected, None)
    assert second_done.kind == "done"

    gmail_planner = ChatCompletionsPlanner(
        lambda _m: '{"action":"done","intent_confidence":95,"understood_intent":"open"}',
        _make_capture,
        foreground_fn=lambda: "explorer.exe",
        target_browser="chrome",
    )
    g_focus = gmail_planner.decide("open gmail", [], None)
    assert g_focus.steps[0].tool == "window_control"
    assert g_focus.steps[0].args == {"action": "open", "app_name": "chrome"}

    # Helpers + HTTP adaptation (OpenCode variant + reasoning_effort fallback + list content).
    assert parse_model_variant("opencode/muse-ember-1.1-free#max", "opencode") == (
        "muse-ember-1.1-free",
        "max",
    )
    assert (
        normalize_chat_completions_url("http://127.0.0.1:11434/v1")
        == "http://127.0.0.1:11434/v1/chat/completions"
    )

    seen_reqs: list[dict[str, Any]] = []

    def _fake_post(
        url: str,
        *,
        headers: dict[str, str],
        json: dict[str, Any],
        timeout: float,
    ) -> Any:
        seen_reqs.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        if len(seen_reqs) == 1:
            return SimpleNamespace(
                status_code=400,
                text=(
                    "Unsupported parameter: reasoning_effort and max_tokens, "
                    "use max_completion_tokens"
                ),
                raise_for_status=lambda: (_ for _ in ()).throw(
                    httpx.HTTPStatusError(
                        "400",
                        request=httpx.Request("POST", url),
                        response=httpx.Response(400, text="bad param"),
                    )
                ),
            )
        return SimpleNamespace(
            status_code=200,
            text="ok",
            raise_for_status=lambda: None,
            json=lambda: {
                "choices": [
                    {
                        "message": {
                            "content": [{"type": "text", "text": '{"action":"done"}'}]
                        }
                    }
                ]
            },
        )

    monkeypatch.setattr(httpx, "post", _fake_post)
    complete = build_complete_fn(
        PlannerProvider(
            "opencode",
            "https://opencode.ai/inference/openai/v1",
            "opencode/muse-ember-1.1-free#max",
            requires_api_key=False,
            default_api_key="public",
        ),
        "",
    )
    out = complete([{"role": "user", "content": "hi"}])
    assert out == '{"action":"done"}'
    assert seen_reqs[0]["headers"]["Authorization"] == "Bearer public"
    assert seen_reqs[0]["json"]["model"] == "muse-ember-1.1-free"
    assert seen_reqs[0]["json"]["reasoning_effort"] == "max"
    assert "reasoning_effort" not in seen_reqs[1]["json"]
    assert seen_reqs[1]["json"]["max_completion_tokens"] == 2048


def test_app_runtime_wires_custom_keyless_planner_without_gemini(tmp_path: Path) -> None:
    cfg = FifiConfig.load(tmp_path / "missing.yaml")
    cfg.computer_use.provider = "opencode"
    cfg.computer_use.model = "opencode/muse-ember-1.1-free#max"
    cfg.computer_use.api_key = ""

    log = SessionLogger(path=tmp_path / "session.log", default_stdout=False)
    assert _init_computer_use(cfg, log) is None

    world = WorldStateTracker()
    harness = FifiHarness(
        capture_fn=_make_capture,
        fg_fn=lambda: (7, "Untitled - Paint", "mspaint.exe", (0, 0, 320, 180)),
        windows_fn=lambda _o, _l: ["Untitled - Paint"],
        uia_target_fn=lambda *_a: None,
        focus_label_fn=lambda: "",
        world_state=world,
    )
    ep = EpisodicMemoryStore(tmp_path / "episodes.db")
    try:
        mgr = _build_task_manager(
            config=cfg,
            harness=harness,
            mcp_bridge=None,
            computer_use=None,
            memory=UserMemoryStore(tmp_path / "mem.json"),
            episodic=ep,
            skills=SkillKnowledgeStore(user_dir=tmp_path / "skills"),
            log=log,
        )
        assert mgr is not None
        planner = mgr._planner_factory()
        assert isinstance(planner, ChatCompletionsPlanner)
        assert planner._model_name == "opencode/muse-ember-1.1-free#max"
        assert planner._foreground_fn is not None
    finally:
        ep.close()
