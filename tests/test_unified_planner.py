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
    OpenCodeSessionCompleter,
    PlannerProvider,
    build_complete_fn,
    find_opencode_cli,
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
    assert seen_reqs[1]["json"]["max_completion_tokens"] == 8192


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


def test_paint_polyline_inspect_ranking_canvas_and_coord_repeats(monkeypatch: Any) -> None:
    from fifi.core.cu_planner import _sanitize_drag_path
    from fifi.core.task_loop import TaskLoop
    from fifi.core.world_state import ElementNode
    from fifi.tools import fifi_harness as harness_module

    # 1. Chained polyline paths expand cleanly rather than collapsing to 500.
    clean, endpoints = _sanitize_drag_path(
        "500,400->520,350->580,350->(600, 400); bad_segment"
    )
    assert clean == "500,400->520,350; 520,350->580,350; 580,350->600,400"
    assert endpoints == (500, 400, 600, 400)
    assert _sanitize_drag_path("100,200->bad,300") == ("", None)

    # 2. WorldState ranks Fill above Shape fill for "Fill with color", handles UK spellings,
    # and lists workspace tools ahead of frame chrome.
    world = WorldStateTracker()
    world.update_foreground(7, "Untitled - Paint", "mspaint.exe", (0, 0, 1000, 1000))
    world.update_elements(
        7,
        [
            ElementNode(7, "button", "Minimise", bounds=(900, 0, 950, 20)),
            ElementNode(7, "button", "Close", bounds=(950, 0, 1000, 20)),
            ElementNode(7, "button", "Colour picker", bounds=(300, 100, 340, 140)),
            ElementNode(7, "button", "Shape fill", bounds=(600, 100, 650, 140)),
            ElementNode(7, "button", "Fill", bounds=(200, 100, 240, 140)),
            ElementNode(7, "button", "Edit colours", bounds=(700, 100, 740, 140)),
            ElementNode(7, "listitem", "Light grey", bounds=(800, 120, 830, 150)),
        ],
    )
    resolved_fill = world.resolve_element("Fill with color")
    assert resolved_fill is not None and resolved_fill.name == "Fill"
    resolved_grey = world.resolve_element("light gray")
    assert resolved_grey is not None and resolved_grey.name == "Light grey"
    resolved_edit = world.resolve_element("edit colors")
    assert resolved_edit is not None and resolved_edit.name == "Edit colours"
    ctx = world.planner_context()
    assert ctx.index("'Fill'") < ctx.index("'Minimise'")

    # 3. inspect_screen emits QUERY MATCHES at the top and promotes Paint canvas clicks.
    import time as time_mod

    clicks: list[tuple[int, int]] = []

    def _record_click(px: int, py: int, _b: str, _c: int) -> bool:
        clicks.append((px, py))
        return True

    monkeypatch.setattr(
        harness_module,
        "_collect_uia_elements",
        lambda *_a, **_kw: list(world.snapshot().elements),
    )
    monkeypatch.setattr(time_mod, "sleep", lambda _s: None)
    harness = FifiHarness(
        capture_fn=_make_capture,
        fg_fn=lambda: (7, "Untitled - Paint", "mspaint.exe", (0, 0, 320, 180)),
        windows_fn=lambda _o, _l: ["Untitled - Paint", "Other Window", "Third Window"],
        click_fn=_record_click,
        uia_target_fn=lambda *_a: None,
        focus_label_fn=lambda: "",
        world_state=world,
    )
    insp = harness.execute_tool("inspect_screen", {"query": "Fill with color"})
    first_lines = insp.text.splitlines()[:3]
    assert any("QUERY MATCHES: button 'Fill'" in ln for ln in first_lines)

    prompt = ComputerUsePlanner._build_prompt(
        "paint dog",
        [StepEvidence(ActionStep("inspect_screen", {"query": "Fill"}), True, insp.text)],
        None,
    )
    assert "QUERY MATCHES: button 'Fill'" in prompt

    canvas_click = harness.execute_tool(
        "click_screen", {"x": 450, "y": 500, "label": "Dog head"}
    )
    assert "could not ground" not in canvas_click.text.lower()
    assert len(clicks) == 1

    # 4. TaskLoop allows distinct coordinate_only positions with identical generic labels.
    class _FakeExec:
        def execute(self, s: ActionStep) -> StepEvidence:
            return StepEvidence(s, True, "ok")

    loop = TaskLoop(
        planner=ChatCompletionsPlanner(lambda _m: '{"action":"done"}', _make_capture),
        executor=_FakeExec(),
    )
    loop._evidence = [
        StepEvidence(
            ActionStep(
                "click_screen",
                {"x": 420, "y": 400, "label": "canvas point", "coordinate_only": True},
            ),
            True,
            "ok",
        )
    ]
    assert not loop._repeats_successful_click(
        ActionStep(
            "click_screen",
            {"x": 540, "y": 520, "label": "canvas point", "coordinate_only": True},
        )
    )
    assert loop._repeats_successful_click(
        ActionStep(
            "click_screen",
            {"x": 420, "y": 400, "label": "canvas point", "coordinate_only": True},
        )
    )


def test_paint_canvas_bounds_output_transcription_and_visual_epoch(monkeypatch: Any) -> None:
    import io
    import time as time_mod

    from PIL import Image

    from fifi.core.world_state import ElementNode
    from fifi.providers import computer_use_gemini as cu_gemini
    from fifi.tools import fifi_harness as harness_module

    def _jpeg(color: tuple[int, int, int]) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (320, 180), color).save(buf, format="JPEG")
        return buf.getvalue()

    frame_a = _jpeg((255, 255, 255))
    frame_b = _jpeg((220, 220, 220))
    frame_c = _jpeg((200, 180, 160))
    frame_d = _jpeg((170, 140, 120))

    # 1. Gemini Live outputTranscription populates thinking_text when no text part arrives.
    class _TxWS:
        def __init__(self) -> None:
            self._msgs = [
                json.dumps({"setupComplete": {}}),
                json.dumps({"serverContent": {"outputTranscription": {"text": "Sketching ears"}}}),
                json.dumps(
                    {
                        "toolCall": {
                            "functionCalls": [
                                {
                                    "id": "call-tx",
                                    "name": "plan_action",
                                    "args": {
                                        "action": "inspect",
                                        "target_label": "Fill",
                                        "intent": "Find Fill",
                                        "intent_confidence": 95,
                                        "understood_intent": "Locate Fill",
                                        "clarification_question": "",
                                    },
                                }
                            ]
                        }
                    }
                ),
            ]

        def __enter__(self) -> _TxWS:
            return self

        def __exit__(self, *_args: Any) -> None:
            return

        def send(self, _raw: str) -> None:
            return

        def recv(self, **_kwargs: Any) -> str:
            return self._msgs.pop(0)

        def close(self) -> None:
            return

    monkeypatch.setattr(cu_gemini, "_connect_live_websocket", lambda *_a, **_kw: _TxWS())
    provider = GeminiComputerUseProvider(api_key="key", model="gemini-4-live")
    exchange = provider.plan_action_detailed(frame_a, "draw dog", 320, 180)
    assert exchange.thinking_text == "Sketching ears"

    # 2. PAINT CANVAS BOUNDS + canvas inspect hint + visual_epoch unblocking Fill->Pencil->Fill.
    world = WorldStateTracker()
    world.update_foreground(7, "Untitled - Paint", "mspaint.exe", (0, 0, 320, 180))
    elems = [
        ElementNode(7, "button", "Fill", bounds=(10, 10, 30, 30), invokable=True),
        ElementNode(7, "button", "Pencil", bounds=(40, 10, 60, 30), invokable=True),
        ElementNode(7, "canvas", "Paint Canvas", automation_id="image", bounds=(64, 45, 256, 162)),
    ]
    caps = iter(
        [
            ViewportCapture(frame_a, 0, 0, 320, 180),
            ViewportCapture(frame_b, 0, 0, 320, 180),
            ViewportCapture(frame_b, 0, 0, 320, 180),
            ViewportCapture(frame_c, 0, 0, 320, 180),
            ViewportCapture(frame_c, 0, 0, 320, 180),
            ViewportCapture(frame_d, 0, 0, 320, 180),
        ]
    )
    monkeypatch.setattr(harness_module, "_collect_uia_elements", lambda *_a, **_kw: list(elems))
    monkeypatch.setattr(harness_module, "click_desktop_control", lambda *_a, **_kw: "Clicked.")
    monkeypatch.setattr(time_mod, "sleep", lambda _s: None)
    harness = FifiHarness(
        capture_fn=lambda: next(caps, ViewportCapture(frame_c, 0, 0, 320, 180)),
        fg_fn=lambda: (7, "Untitled - Paint", "mspaint.exe", (0, 0, 320, 180)),
        windows_fn=lambda _o, _l: ["Untitled - Paint"],
        click_fn=lambda *_a: True,
        uia_target_fn=lambda *_a: None,
        focus_label_fn=lambda: "",
        world_state=world,
    )
    ctx = harness.planner_screen_context()
    assert "PAINT CANVAS BOUNDS (norm [0..1000]): x=201..803, y=251..905" in ctx
    assert "'Paint Canvas'" not in ctx

    canvas_insp = harness.execute_tool("inspect_screen", {"query": "Canvas"})
    assert "Visual screenshot is attached directly" in canvas_insp.text
    assert "PAINT CANVAS BOUNDS" in canvas_insp.text

    first_fill = harness.execute_tool("click_screen", {"x": 20, "y": 20, "label": "Fill"})
    assert not first_fill.text.startswith("[STOP:")
    repeat_fill = harness.execute_tool("click_screen", {"x": 20, "y": 20, "label": "Fill"})
    assert repeat_fill.text.startswith("[STOP:")
    switch_pencil = harness.execute_tool("click_screen", {"x": 50, "y": 20, "label": "Pencil"})
    assert not switch_pencil.text.startswith("[STOP:")
    return_fill = harness.execute_tool("click_screen", {"x": 20, "y": 20, "label": "Fill"})
    assert not return_fill.text.startswith("[STOP:")

    # 3. planner_context emits @norm with viewport_bounds & avoids [WARN] on active UIA buttons.
    norm_ctx = world.planner_context(viewport_bounds=(0, 0, 320, 180))
    assert "@norm(" in norm_ctx

    same_frame = ViewportCapture(frame_d, 0, 0, 320, 180)
    monkeypatch.setattr(harness_module, "_uia_control_is_active", lambda _h, _n: True)
    harness.set_turn_context(99, "new paint turn")
    static_harness = FifiHarness(
        capture_fn=lambda: same_frame,
        fg_fn=lambda: (7, "Untitled - Paint", "mspaint.exe", (0, 0, 320, 180)),
        windows_fn=lambda _o, _l: ["Untitled - Paint"],
        click_fn=lambda *_a: True,
        uia_target_fn=lambda *_a: None,
        focus_label_fn=lambda: "",
        world_state=world,
    )
    active_out = static_harness.execute_tool(
        "click_screen",
        {"x": 376, "y": 111, "label": "Fill", "coordinate_only": True},
    )
    assert "already active/selected" in active_out.text
    assert "[WARN:" not in active_out.text


def test_provider_env_key_aliases(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.chdir(tmp_path)
    for var in (
        "PLANNER_API_KEY",
        "COMPUTER_USE_API_KEY",
        "OPENCODE_API_KEY",
        "OPEN_CODE",
        "NVIDIA_API_KEY",
        "NVIDIA",
        "OPENROUTER_API_KEY",
        "OPEN_ROUTER",
        "PLANNER_PROVIDER",
        "PLANNER_MODEL",
    ):
        monkeypatch.delenv(var, raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "PLANNER_PROVIDER=opencode",
                "PLANNER_MODEL=opencode/muse-ember-1.1-free#max",
                "OPEN_CODE=oc-alias-secret",
                "NVIDIA=nv-alias-secret",
                "OPEN_ROUTER=or-alias-secret",
            ]
        ),
        encoding="utf-8",
    )
    cfg_oc = FifiConfig.load(tmp_path / "missing.yaml")
    assert cfg_oc.computer_use.api_key == "oc-alias-secret"

    monkeypatch.setenv("PLANNER_PROVIDER", "nvidia")
    monkeypatch.setenv("PLANNER_MODEL", "nvidia/nemotron-3.5-super-vl-120b-a12b")
    cfg_nv = FifiConfig.load(tmp_path / "missing.yaml")
    assert cfg_nv.computer_use.api_key == "nv-alias-secret"

    monkeypatch.setenv("PLANNER_PROVIDER", "openrouter")
    monkeypatch.setenv("PLANNER_MODEL", "openrouter/test-vl")
    cfg_or = FifiConfig.load(tmp_path / "missing.yaml")
    assert cfg_or.computer_use.api_key == "or-alias-secret"


def test_stateful_prompt_history_tracked_paint_state_and_http_turns() -> None:
    # 7 steps (> previous 5-step window) must preserve step #1, tracked Paint tool/color, & plan.
    steps = [
        StepEvidence(
            ActionStep("window_control", {"action": "open", "app_name": "paint"}),
            True,
            "Opened paint.",
            "fg=mspaint.exe",
        ),
        StepEvidence(
            ActionStep("click_screen", {"label": "Black", "app_name": "paint"}),
            True,
            "Clicked Black. [world graph: listitem 'Black']",
            "fg=mspaint.exe",
        ),
        StepEvidence(
            ActionStep(
                "drag_screen",
                {
                    "start_x": 360,
                    "start_y": 320,
                    "end_x": 360,
                    "end_y": 320,
                    "path": "360,320->460,320->460,420->360,420->360,320",
                    "label": "dog head outline",
                    "app_name": "paint",
                },
            ),
            True,
            "Dragged dog head outline.",
            "fg=mspaint.exe",
        ),
        StepEvidence(
            ActionStep("click_screen", {"label": "Fill", "app_name": "paint"}),
            True,
            "Clicked Fill. [world graph: button 'Fill']",
            "fg=mspaint.exe",
        ),
        StepEvidence(
            ActionStep("click_screen", {"label": "Brown", "app_name": "paint"}),
            True,
            "Clicked Brown. [world graph: listitem 'Brown']",
            "fg=mspaint.exe",
        ),
        StepEvidence(
            ActionStep(
                "click_screen",
                {"x": 410, "y": 370, "label": "fill dog head", "coordinate_only": True},
            ),
            True,
            "Clicked fill dog head.",
            "fg=mspaint.exe",
        ),
        StepEvidence(
            ActionStep("inspect_screen", {"query": "Canvas"}),
            True,
            "Screen observed.",
            "fg=mspaint.exe",
        ),
    ]
    prompt = ComputerUsePlanner._build_prompt(
        "draw a cute brown dog",
        steps,
        None,
        plan_note="1) head done; 2) draw ears + body + legs next",
    )
    assert "#1 [ok] window_control" in prompt
    assert "dog head outline" in prompt
    assert "TRACKED STATE:" in prompt
    assert "Paint active tool: Fill | active color: Brown" in prompt
    assert "Completed drags: 1" in prompt
    assert "Completed fills: Brown@(410,370)" in prompt
    assert "WARNING: Fill (bucket) tool is currently active" in prompt
    assert "PLANNER SCRATCHPAD" in prompt
    assert "draw ears + body + legs next" in prompt

    # ChatCompletionsPlanner maintains prior HTTP turns + latest "plan" note without images.
    seen_calls: list[list[dict[str, Any]]] = []

    def _fake_complete(messages: list[dict[str, Any]]) -> str:
        seen_calls.append(messages)
        if len(seen_calls) == 1:
            return json.dumps(
                {
                    "action": "drag",
                    "path": "360,320->460,320->460,420->360,320",
                    "label": "dog head",
                    "plan": "head outline drawn; switch to Fill next",
                    "intent_confidence": 95,
                    "understood_intent": "Draw dog head outline",
                }
            )
        return json.dumps(
            {
                "action": "click",
                "label": "Fill",
                "plan": "selecting Fill bucket",
                "intent_confidence": 95,
                "understood_intent": "Select Fill",
            }
        )

    planner = ChatCompletionsPlanner(_fake_complete, _make_capture)
    d1 = planner.decide("draw dog", [], None)
    assert d1.kind == "steps"
    assert len(seen_calls[0]) == 1

    d2 = planner.decide("draw dog", [steps[2]], None)
    assert d2.kind == "steps"
    assert len(seen_calls[1]) == 3
    assert seen_calls[1][0]["role"] == "user"
    assert isinstance(seen_calls[1][0]["content"], str)
    assert seen_calls[1][1]["role"] == "assistant"
    assert "head outline drawn; switch to Fill next" in seen_calls[1][1]["content"]
    assert isinstance(seen_calls[1][2]["content"], list)
    last_text = seen_calls[1][2]["content"][0]["text"]
    assert "head outline drawn; switch to Fill next" in last_text


def test_opencode_session_completer_and_app_wiring(tmp_path: Path, monkeypatch: Any) -> None:
    import subprocess as sp_mod

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    fake_cli = tmp_path / "opencode-cli.exe"
    fake_cli.write_text("", encoding="utf-8")
    monkeypatch.setenv("OPENCODE_CLI", str(fake_cli))
    assert find_opencode_cli() == fake_cli

    recorded_cmds: list[list[str]] = []
    recorded_envs: list[dict[str, str]] = []
    recorded_cwds: list[str] = []

    def _fake_run(
        cmd: list[str],
        *,
        cwd: str,
        env: dict[str, str],
        **_kwargs: Any,
    ) -> SimpleNamespace:
        recorded_cmds.append(list(cmd))
        recorded_envs.append(dict(env))
        recorded_cwds.append(cwd)
        if "-f" in cmd:
            shot_file = Path(cmd[cmd.index("-f") + 1])
            assert shot_file.exists()
            assert str(tmp_path / "local" / "fifi" / "cache" / "opencode_planner") in str(
                shot_file
            )
        turn = len(recorded_cmds)
        if turn == 1:
            stdout = "\n".join(
                [
                    json.dumps({"type": "step_start", "sessionID": "ses_dog_1"}),
                    json.dumps(
                        {
                            "type": "reasoning",
                            "sessionID": "ses_dog_1",
                            "part": {"type": "reasoning", "text": "Need to draw dog head first."},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "text",
                            "sessionID": "ses_dog_1",
                            "part": {
                                "type": "text",
                                "text": (
                                    '{"action":"click","label":"Black","plan":"draw black outline",'
                                    '"intent_confidence":96,"understood_intent":"Pick Black"}'
                                ),
                            },
                        }
                    ),
                ]
            )
        else:
            stdout = "\n".join(
                [
                    json.dumps({"type": "step_start", "sessionID": "ses_dog_1"}),
                    json.dumps(
                        {
                            "type": "reasoning",
                            "sessionID": "ses_dog_1",
                            "part": {"type": "reasoning", "text": "Continuing same session."},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "text",
                            "sessionID": "ses_dog_1",
                            "part": {
                                "type": "text",
                                "text": (
                                    '{"action":"done","reason":"Dog complete",'
                                    '"intent_confidence":98,"understood_intent":"Finished dog"}'
                                ),
                            },
                        }
                    ),
                ]
            )
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(sp_mod, "run", _fake_run)
    traces: list[Any] = []
    completer = OpenCodeSessionCompleter("muse-ember-1.1-free#max", cli_path=fake_cli)
    planner = ChatCompletionsPlanner(
        completer,
        _make_capture,
        on_trace=traces.append,
        model_name="opencode/muse-ember-1.1-free#max",
        provider_name="opencode",
    )

    d1 = planner.decide("draw dog in paint", [], None)
    assert d1.kind == "steps"
    assert completer.session_id == "ses_dog_1"
    assert "--session" not in recorded_cmds[0]
    assert "-m" in recorded_cmds[0]
    assert recorded_cmds[0][recorded_cmds[0].index("-m") + 1] == "opencode/muse-ember-1.1-free#max"
    cfg_content = json.loads(recorded_envs[0]["OPENCODE_CONFIG_CONTENT"])
    assert cfg_content == {
        "mcp": {"fifi-harness": {"enabled": False}, "browse": {"enabled": False}}
    }
    assert "tools" not in cfg_content
    planned_t1 = [t for t in traces if t.phase == "planned"][-1]
    assert "Need to draw dog head first." in planned_t1.thinking_full

    # Temp frame cleaned up after turn 1.
    cache_dir = Path(recorded_cwds[0])
    assert list(cache_dir.glob("frame_*.jpg")) == []

    ev_step = StepEvidence(
        ActionStep("inspect_screen", {"query": "Paint"}),
        True,
        "Observed painted dog.",
    )
    d2 = planner.decide("draw dog in paint", [ev_step], None)
    assert d2.kind == "done"
    assert "--session" in recorded_cmds[1]
    assert recorded_cmds[1][recorded_cmds[1].index("--session") + 1] == "ses_dog_1"
    assert "TURN 2 OBSERVATION" in recorded_cmds[1][-1]
    assert "draw black outline" in recorded_cmds[1][-1]

    # _build_task_manager uses OpenCodeSessionCompleter automatically when CLI exists.
    cfg = FifiConfig.load(tmp_path / "missing.yaml")
    cfg.computer_use.provider = "opencode"
    cfg.computer_use.model = "opencode/muse-ember-1.1-free#max"
    cfg.computer_use.base_url = ""
    log = SessionLogger(path=tmp_path / "s.log", default_stdout=False)
    harness = FifiHarness(
        capture_fn=_make_capture,
        fg_fn=lambda: (7, "Untitled - Paint", "mspaint.exe", (0, 0, 320, 180)),
        windows_fn=lambda _o, _l: ["Untitled - Paint"],
        uia_target_fn=lambda *_a: None,
        focus_label_fn=lambda: "",
        world_state=WorldStateTracker(),
    )
    ep = EpisodicMemoryStore(tmp_path / "ep.db")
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
        built = mgr._planner_factory()
        assert isinstance(built, ChatCompletionsPlanner)
        assert isinstance(built._complete_fn, OpenCodeSessionCompleter)
    finally:
        ep.close()
