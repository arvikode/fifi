"""Gemini Computer Use provider for pixel-precise GUI automation (browser, desktop, mobile)."""

from __future__ import annotations

import base64
import io
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

from PIL import Image

if TYPE_CHECKING:
    from fifi.core.session_log import SessionLogger

_LIVE_WS_URI = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)

PLANNER_HARNESS_INSTRUCTIONS = (
    "You are Fifi's desktop task planner. You already receive the live desktop "
    "screenshot on every turn; plan ONE grounded next action.\n"
    "- TARGETING: When clicking or typing into a UI control, button, menu, or swatch, set "
    "target_label to its exact short visible text (not a full sentence). If clicking a "
    "non-UIA surface (such as Paint canvas pixels/fills or a map), set coordinate_only=true "
    "with a short descriptive label and exact normalized [0..1000] coordinates.\n"
    "- FOCUS LOCK: When automating a specific desktop app (e.g. 'paint', 'notepad', 'chrome'), "
    "use window_control/open_app to launch/switch/maximize it first, and pass app_name on "
    "subsequent clicks, drags, typing, or hotkeys so focus cannot drift between turns.\n"
    "- WEB NAVIGATION: To open ANY website or URL in Chrome (such as 'Excalidraw', "
    "'excalidraw.com', Gmail, Docs, YouTube, or play2048.co), ALWAYS use action='navigate' with "
    "url='https://...' directly in ONE step — NEVER click Chrome's Address bar or ctrl+l.\n"
    "- INSPECTING CONTROLS: Only call inspect(target_label=...) to look up a UI button/control's "
    "@norm(x, y) coordinates (e.g. 'Fill', 'Pencil', 'Brown', 'Gold'), or once with empty "
    "target_label to verify completion before done. Never repeatedly query 'Canvas'.\n"
    "- PAINT & DRAWINGS: Keep every stroke and fill inside PAINT CANVAS BOUNDS (when shown). "
    "Sketch a complete recognizable multi-part outline in Black BEFORE coloring (select "
    "Pencil/Brushes, draw large closed shapes ~200-350 norm units wide for head, ears, torso, "
    "4 legs, tail, eyes, nose using path='x1,y1->x2,y2; ...' up to 36 strokes/call adjusted "
    "for 16:9 dx≈0.56*dy), then pick colour swatches and Fill closed interiors with "
    "coordinate_only=true. Do NOT mark done until the visible canvas actually shows the "
    "complete colored drawing.\n"
    "- BROWSER GAMES & KEYBOARD SEQUENCES: To focus or click web `<canvas>` games/boards, pass "
    "coordinate_only=true inside the board. After focusing a puzzle/game board once (e.g. 2048), "
    "ALWAYS batch 4-8 ';'-separated moves per turn (e.g. keys='left; up; right; down; left') "
    "rather than sending 1 single arrow key per turn.\n"
    "- SAFETY & COMPLETION: Report intent_confidence (0-100) and understood_intent on every "
    "action; ask_user below threshold or when visible accounts/choices conflict. Never claim an "
    "action already succeeded or pass destructive close without confirmation."
)

_PLANNER_FUNCTION_DECLARATION: dict[str, Any] = {
    "name": "plan_action",
    "description": (
        "Choose exactly one next desktop action, or ask the user to decide among visible "
        "choices before continuing."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": [
                    "click_at",
                    "hover_at",
                    "type_text_at",
                    "key_combination",
                    "scroll_document",
                    "drag_and_drop",
                    "navigate",
                    "go_back",
                    "go_forward",
                    "open_app",
                    "window_control",
                    "inspect",
                    "ask_user",
                    "done",
                ],
            },
            "target_label": {
                "type": "STRING",
                "description": (
                    "Exact short visible label of the target control, input box, swatch, or "
                    "inspect query (e.g. 'Chat', 'File', 'Fill', 'Red', 'Dog nose')."
                ),
            },
            "intent": {"type": "STRING"},
            "intent_confidence": {
                "type": "INTEGER",
                "description": (
                    "Your confidence from 0 to 100 that you correctly understood the "
                    "user's intended outcome, not confidence in clicking the coordinates."
                ),
            },
            "understood_intent": {
                "type": "STRING",
                "description": "Brief restatement of the user's intended outcome.",
            },
            "clarification_question": {
                "type": "STRING",
                "description": (
                    "Question to ask if intent confidence is below the required threshold."
                ),
            },
            "x": {"type": "INTEGER", "description": "Normalized coordinate from 0 to 1000."},
            "y": {"type": "INTEGER", "description": "Normalized coordinate from 0 to 1000."},
            "end_x": {"type": "INTEGER", "description": "Normalized coordinate from 0 to 1000."},
            "end_y": {"type": "INTEGER", "description": "Normalized coordinate from 0 to 1000."},
            "path": {
                "type": "STRING",
                "description": (
                    "Optional batched drag strokes (up to 36) like '300,300->400,400; ...' "
                    "in [0..1000] coordinates."
                ),
            },
            "clicks": {
                "type": "INTEGER",
                "description": "1 for single click, 2 for double click.",
            },
            "coordinate_only": {
                "type": "BOOLEAN",
                "description": (
                    "Set true when clicking raw canvas/pixel positions (e.g. Paint Fill) "
                    "without UIA button grounding."
                ),
            },
            "text": {"type": "STRING"},
            "press_enter": {"type": "BOOLEAN"},
            "clear_first": {
                "type": "BOOLEAN",
                "description": "Select-all and clear the field before typing.",
            },
            "keys": {"type": "STRING"},
            "direction": {
                "type": "STRING",
                "enum": ["up", "down", "left", "right"],
            },
            "url": {"type": "STRING"},
            "app_name": {
                "type": "STRING",
                "description": (
                    "App/window name (e.g. 'paint', 'notepad', 'chrome') for open_app/"
                    "window_control or to lock foreground before clicking/dragging/typing."
                ),
            },
            "window_action": {
                "type": "STRING",
                "enum": ["open", "switch", "maximize", "minimize", "restore", "close", "list_open"],
                "description": "Action to perform when action='window_control'.",
            },
            "question": {"type": "STRING"},
            "options": {"type": "ARRAY", "items": {"type": "STRING"}},
        },
        "required": [
            "action",
            "intent",
            "intent_confidence",
            "understood_intent",
            "clarification_question",
        ],
    },
}


def _sanitize_ws_packet(obj: Any) -> Any:
    """Copy a Live WebSocket JSON packet while replacing huge binary payloads."""
    if isinstance(obj, dict):
        sanitized: dict[str, Any] = {}
        for key, value in obj.items():
            if (
                key == "data"
                and isinstance(value, str)
                and len(value) > 256
            ):
                sanitized[key] = f"<binary: {len(value)} base64 chars>"
            else:
                sanitized[key] = _sanitize_ws_packet(value)
        return sanitized
    if isinstance(obj, list):
        return [_sanitize_ws_packet(item) for item in obj]
    return obj


def _connect_live_websocket(api_key: str, timeout_seconds: float) -> Any:
    """Open one authenticated Gemini Live session for a planner turn."""
    from websockets.sync.client import connect

    return connect(
        _LIVE_WS_URI,
        additional_headers={"x-goog-api-key": api_key},
        open_timeout=min(10.0, timeout_seconds),
        close_timeout=2.0,
        max_size=16 * 1024 * 1024,
    )


# Gemini Computer Use action types
ComputerUseAction = Literal[
    "mouse_click",
    "mouse_move",
    "scroll",
    "type_text",
    "key_press",
    "drag",
    "wait",
    "inspect",
    "window_control",
    "navigate",
    "ask_user",
]


@dataclass(frozen=True, slots=True)
class ComputerUseResult:
    """Result from Gemini Computer Use API."""

    action: ComputerUseAction
    intent: str  # Model's reasoning behind the action
    # Normalized coordinates [0.0-1.0] for screen-independent actions
    x_norm: float | None = None
    y_norm: float | None = None
    end_x_norm: float | None = None  # For drag actions
    end_y_norm: float | None = None
    text: str | None = None  # Text to type
    key: str | None = None  # Key to press (Enter, Escape, etc.)
    button: Literal["left", "right", "middle"] | None = "left"
    clicks: int = 1
    scroll_direction: Literal["up", "down", "left", "right"] | None = None
    scroll_amount: int = 100  # Pixels
    wait_ms: int = 500  # Milliseconds to wait
    safety_decision: Literal["allowed", "require_confirmation", "blocked"] | None = None
    safety_category: str | None = None
    is_complete: bool = False  # True if task is done
    question: str = ""
    options: tuple[str, ...] = ()
    intent_confidence: int | None = None
    understood_intent: str = ""
    clarification_question: str = ""
    target_label: str = ""
    path: str = ""
    coordinate_only: bool = False
    app_name: str = ""
    window_action: str = ""
    clear_first: bool = False


@dataclass(frozen=True, slots=True)
class ComputerUseExchange:
    """Full request/response telemetry for one Computer Use planner call."""

    result: ComputerUseResult
    model: str
    endpoint: str
    sent_prompt: str
    sent_payload_json: str
    sent_image_jpeg: bytes
    sent_width: int
    sent_height: int
    thinking_text: str = ""
    raw_response_json: str = ""
    usage_metadata: dict[str, Any] = field(default_factory=dict)
    latency_ms: float = 0.0


class ComputerUseCallError(RuntimeError):
    """Provider failure that preserves the request/response debug trace."""

    def __init__(
        self,
        message: str,
        *,
        model: str = "",
        endpoint: str = "",
        sent_prompt: str = "",
        sent_payload_json: str = "",
        sent_image_jpeg: bytes = b"",
        sent_width: int = 0,
        sent_height: int = 0,
        raw_response_json: str = "",
        latency_ms: float = 0.0,
    ) -> None:
        super().__init__(message)
        self.model = model
        self.endpoint = endpoint
        self.sent_prompt = sent_prompt
        self.sent_payload_json = sent_payload_json
        self.sent_image_jpeg = sent_image_jpeg
        self.sent_width = sent_width
        self.sent_height = sent_height
        self.raw_response_json = raw_response_json
        self.latency_ms = latency_ms


class GeminiComputerUseProvider:
    """
    Provider for desktop action planning through the Gemini Live WebSocket API.

    Supports browser, desktop, and mobile environments with pixel-precise
    click/type/scroll actions in normalized coordinates.

    API docs: https://aistudio.google.com/docs/computer-use
    """

    def __init__(
        self,
        *,
        api_key: str,
        model: str = "gemini-4-hydrogen",
        environment: Literal["browser", "desktop", "mobile"] = "desktop",
        safety_policy: str = "default",
        log: SessionLogger | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        """
        Initialize Gemini Computer Use provider.

        Args:
            api_key: API key for Computer Use provider.
            model: Model code (gemini-4-hydrogen, gemini-4-neon, or claude-3-5-sonnet-20241022).
            environment: Target environment (browser, desktop, mobile).
            safety_policy: Safety policy category (default, restricted, permissive).
            log: Optional session logger.
            timeout_seconds: HTTP timeout for API calls.
        """
        self._api_key = api_key
        self._model = model
        self._environment = environment
        self._safety_policy = safety_policy
        self._log = log
        self._timeout = timeout_seconds
        self._interaction_id: str | None = None
        self._message_history: list[dict[str, Any]] = []

    def plan_action(
        self,
        screenshot: bytes | Image.Image,
        user_prompt: str,
        viewport_width: int,
        viewport_height: int,
        *,
        previous_actions: list[ComputerUseResult] | None = None,
    ) -> ComputerUseResult:
        """
        Ask Gemini Live for the next GUI action using one function-calling turn.

        Args:
            screenshot: Screenshot bytes (PNG/JPEG) or PIL Image.
            user_prompt: User's intent (e.g., "Click the red button").
            viewport_width: Actual viewport width in pixels.
            viewport_height: Actual viewport height in pixels.
            previous_actions: History of actions taken so far (for context).

        Returns:
            ComputerUseResult with action type, normalized coords, intent, safety decision.

        Raises:
            RuntimeError: If the API call fails.
        """
        return self.plan_action_detailed(
            screenshot,
            user_prompt,
            viewport_width,
            viewport_height,
            previous_actions=previous_actions,
        ).result

    def plan_action_detailed(
        self,
        screenshot: bytes | Image.Image,
        user_prompt: str,
        viewport_width: int,
        viewport_height: int,
        *,
        previous_actions: list[ComputerUseResult] | None = None,
    ) -> ComputerUseExchange:
        """Ask Gemini Live for the next GUI action and return full trace telemetry."""
        if isinstance(screenshot, Image.Image):
            img = screenshot
        else:
            img = Image.open(io.BytesIO(screenshot))
        if img.width > 1280:
            ratio = 1280 / img.width
            new_height = max(1, round(img.height * ratio))
            img = img.resize((1280, new_height), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        img.convert("RGB").save(buffer, format="JPEG", quality=85, optimize=False)
        jpeg_bytes = buffer.getvalue()
        screenshot_b64 = base64.b64encode(jpeg_bytes).decode("ascii")

        context = ""
        if previous_actions:
            lines = [
                f"{index}. {prev.action}: {prev.intent}"
                for index, prev in enumerate(previous_actions[-6:], 1)
            ]
            context = "\nPrevious actions:\n" + "\n".join(lines)
        prompt = (
            f"{user_prompt}{context}\n"
            f"Viewport: {viewport_width}x{viewport_height}. "
            "Choose the single next GUI action, or finish if the task is complete."
        )
        setup_body: dict[str, Any] = {
            "setup": {
                "model": f"models/{self._model}",
                "generationConfig": {"responseModalities": ["AUDIO"]},
                "systemInstruction": {
                    "parts": [{"text": PLANNER_HARNESS_INSTRUCTIONS}]
                },
                "tools": [
                    {
                        "functionDeclarations": [
                            _PLANNER_FUNCTION_DECLARATION
                        ]
                    }
                ],
            }
        }
        preview_body: dict[str, Any] = {
            "setup": setup_body["setup"],
            "realtimeInput": [
                {
                    "video": {
                        "mimeType": "image/jpeg",
                        "data": (
                            f"<jpeg: {len(jpeg_bytes)} bytes, "
                            f"{img.width}x{img.height}>"
                        ),
                    }
                },
                {"text": prompt},
            ],
        }
        sent_payload_json = json.dumps(preview_body, indent=2, ensure_ascii=False)
        if self._log:
            self._log.log(
                f"[COMPUTER USE] Live WebSocket model={self._model} "
                f"environment={self._environment} prompt={user_prompt[:80]!r}"
            )
        t0 = time.monotonic()
        packets_received: list[dict[str, Any]] = []
        thought_parts: list[str] = []
        text_parts: list[str] = []
        transcript_parts: list[str] = []
        usage_dict: dict[str, Any] = {}
        try:
            with _connect_live_websocket(self._api_key, self._timeout) as ws:
                ws.send(json.dumps(setup_body))
                setup_raw = ws.recv(timeout=self._timeout)
                setup_packet = json.loads(
                    setup_raw.decode("utf-8") if isinstance(setup_raw, bytes) else setup_raw
                )
                if isinstance(setup_packet, dict):
                    packets_received.append(_sanitize_ws_packet(setup_packet))
                if "setupComplete" not in setup_packet:
                    raise RuntimeError(
                        f"Unexpected Gemini Live planner setup response: "
                        f"{list(setup_packet.keys())}"
                    )

                ws.send(
                    json.dumps(
                        {
                            "realtimeInput": {
                                "video": {
                                    "mimeType": "image/jpeg",
                                    "data": screenshot_b64,
                                }
                            }
                        }
                    )
                )
                ws.send(json.dumps({"realtimeInput": {"text": prompt}}))

                deadline = time.monotonic() + self._timeout
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("Timed out waiting for a Gemini Live planner action.")
                    raw = ws.recv(timeout=remaining)
                    packet = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
                    if isinstance(packet, dict):
                        packets_received.append(_sanitize_ws_packet(packet))
                        usage_meta = packet.get("usageMetadata")
                        if isinstance(usage_meta, dict):
                            usage_dict.update(usage_meta)
                    if "error" in packet:
                        raise RuntimeError(f"Gemini Live planner error: {packet['error']}")

                    server_content = packet.get("serverContent")
                    if isinstance(server_content, dict):
                        model_turn = server_content.get("modelTurn")
                        parts = (
                            model_turn.get("parts", [])
                            if isinstance(model_turn, dict)
                            else []
                        )
                        for part in parts:
                            if not isinstance(part, dict):
                                continue
                            part_text = str(part.get("text") or "").strip()
                            if not part_text:
                                continue
                            if part.get("thought") is True:
                                thought_parts.append(part_text)
                            else:
                                text_parts.append(part_text)
                        out_tr = server_content.get("outputTranscription")
                        if isinstance(out_tr, dict):
                            tr_text = str(out_tr.get("text") or "")
                            if tr_text:
                                transcript_parts.append(tr_text)

                    tool_call = packet.get("toolCall")
                    calls = (
                        tool_call.get("functionCalls", [])
                        if isinstance(tool_call, dict)
                        else []
                    )
                    for call in calls:
                        if not isinstance(call, dict) or call.get("name") != "plan_action":
                            continue
                        args = call.get("args")
                        if not isinstance(args, dict):
                            raise RuntimeError(
                                "Gemini Live planner returned invalid action arguments."
                            )
                        action_name = str(args.get("action") or "")
                        intent = str(args.get("intent") or "")
                        result = self._result_from_function_call(
                            action_name, args, intent
                        )
                        raw_confidence = args.get("intent_confidence")
                        confidence: int | None = None
                        if isinstance(raw_confidence, int) and not isinstance(
                            raw_confidence, bool
                        ):
                            if 0 <= raw_confidence <= 100:
                                confidence = raw_confidence
                        elif isinstance(raw_confidence, float):
                            scaled = (
                                round(raw_confidence * 100)
                                if 0.0 < raw_confidence <= 1.0
                                else round(raw_confidence)
                            )
                            if 0 <= scaled <= 100:
                                confidence = scaled
                        result = replace(
                            result,
                            intent_confidence=confidence,
                            understood_intent=str(
                                args.get("understood_intent") or ""
                            ).strip(),
                            clarification_question=str(
                                args.get("clarification_question") or ""
                            ).strip(),
                            target_label=str(
                                args.get("target_label") or ""
                            ).strip(),
                            path=str(args.get("path") or "").strip(),
                            coordinate_only=bool(args.get("coordinate_only", False)),
                            app_name=str(args.get("app_name") or "").strip(),
                            window_action=str(args.get("window_action") or "").strip(),
                            clear_first=bool(args.get("clear_first", False)),
                        )
                        if action_name == "done":
                            result = replace(
                                result,
                                action="wait",
                                intent=intent or "Task complete.",
                                is_complete=True,
                            )
                        if self._log:
                            coordinates = ""
                            if result.x_norm is not None and result.y_norm is not None:
                                coordinates = (
                                    f" x={round(result.x_norm * 1000)}"
                                    f" y={round(result.y_norm * 1000)}"
                                )
                            if result.action == "key_press" and result.key:
                                coordinates += f" key={result.key}"
                                if result.key.lower() == "win" and result.text:
                                    coordinates += f" app={result.text[:48]!r}"
                            self._log.log(
                                f"[COMPUTER USE] planned action={result.action}"
                                f"{coordinates} complete={result.is_complete}"
                            )
                        call_id = call.get("id")
                        if call_id:
                            ws.send(
                                json.dumps(
                                    {
                                        "toolResponse": {
                                            "functionResponses": [
                                                {
                                                    "id": call_id,
                                                    "name": "plan_action",
                                                    "response": {"result": "Action plan received."},
                                                }
                                            ]
                                        }
                                    }
                                )
                            )
                        latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
                        thinking_chunks = [t for t in thought_parts if t]
                        if not thinking_chunks and text_parts:
                            thinking_chunks = [t for t in text_parts if t]
                        thinking_text = "\n\n".join(thinking_chunks).strip()
                        if not thinking_text and transcript_parts:
                            thinking_text = "".join(transcript_parts).strip()
                        return ComputerUseExchange(
                            result=result,
                            model=self._model,
                            endpoint=_LIVE_WS_URI,
                            sent_prompt=prompt,
                            sent_payload_json=sent_payload_json,
                            sent_image_jpeg=jpeg_bytes,
                            sent_width=img.width,
                            sent_height=img.height,
                            thinking_text=thinking_text,
                            raw_response_json=json.dumps(
                                packets_received, indent=2, ensure_ascii=False
                            ),
                            usage_metadata=usage_dict,
                            latency_ms=latency_ms,
                        )
                    if isinstance(server_content, dict) and server_content.get("turnComplete"):
                        raise RuntimeError(
                            "Gemini Live planner completed without calling plan_action."
                        )
        except Exception as exc:
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            if self._log:
                self._log.log(
                    f"[COMPUTER USE ERROR] live_websocket_error "
                    f"{type(exc).__name__}: {str(exc)[:400]}"
                )
            msg = (
                str(exc)
                if isinstance(exc, RuntimeError)
                else f"Gemini Live planner error ({type(exc).__name__}): {exc}"
            )
            raise ComputerUseCallError(
                msg,
                model=self._model,
                endpoint=_LIVE_WS_URI,
                sent_prompt=prompt,
                sent_payload_json=sent_payload_json,
                sent_image_jpeg=jpeg_bytes,
                sent_width=img.width,
                sent_height=img.height,
                raw_response_json=(
                    json.dumps(packets_received, indent=2, ensure_ascii=False)
                    if packets_received
                    else str(exc)
                ),
                latency_ms=latency_ms,
            ) from exc

    def _result_from_function_call(
        self, name: str, args: dict[str, Any], intent: str
    ) -> ComputerUseResult:
        """Map a Gemini Computer Use function call to a normalized result."""

        def norm(value: Any) -> float | None:
            try:
                return max(0.0, min(1.0, float(value) / 1000.0))
            except (TypeError, ValueError):
                return None

        x = norm(args.get("x"))
        y = norm(args.get("y"))
        raw_clicks = args.get("clicks", 1)
        try:
            clicks = max(1, min(3, int(raw_clicks)))
        except (TypeError, ValueError):
            clicks = 1
        if name == "click_at":
            return ComputerUseResult(
                action="mouse_click",
                intent=intent or "Click",
                x_norm=x,
                y_norm=y,
                clicks=clicks,
            )
        if name == "hover_at":
            return ComputerUseResult(
                action="mouse_move", intent=intent or "Hover", x_norm=x, y_norm=y
            )
        if name == "type_text_at":
            return ComputerUseResult(
                action="type_text",
                intent=intent or "Type text",
                x_norm=x,
                y_norm=y,
                text=str(args.get("text") or ""),
                key="enter" if args.get("press_enter") else None,
            )
        if name == "key_combination":
            raw_keys = args.get("keys")
            keys = (
                "+".join(str(k) for k in raw_keys)
                if isinstance(raw_keys, list)
                else str(raw_keys or "")
            )
            return ComputerUseResult(
                action="key_press", intent=intent or f"Press {keys}", key=keys
            )
        if name == "scroll_document":
            direction = str(args.get("direction") or "down").lower()
            if direction not in {"up", "down", "left", "right"}:
                direction = "down"
            return ComputerUseResult(
                action="scroll",
                intent=intent or f"Scroll {direction}",
                x_norm=x,
                y_norm=y,
                scroll_direction=direction,  # type: ignore[arg-type]
                scroll_amount=500,
            )
        if name == "drag_and_drop":
            return ComputerUseResult(
                action="drag",
                intent=intent or "Drag",
                x_norm=x,
                y_norm=y,
                end_x_norm=norm(args.get("end_x")),
                end_y_norm=norm(args.get("end_y")),
            )
        if name == "inspect":
            return ComputerUseResult(action="inspect", intent=intent or "Inspect screen")
        if name == "window_control":
            return ComputerUseResult(
                action="window_control",
                intent=intent or "Control window",
            )
        if name == "navigate":
            return ComputerUseResult(
                action="navigate",
                intent=intent or "Navigate",
                text=str(args.get("url") or ""),
            )
        if name == "ask_user":
            raw_options = args.get("options")
            options = (
                tuple(
                    str(option).strip()[:100]
                    for option in raw_options
                    if str(option).strip()
                )[:8]
                if isinstance(raw_options, list)
                else ()
            )
            question = str(
                args.get("question") or intent or "How would you like me to proceed?"
            )
            return ComputerUseResult(
                action="ask_user",
                intent=intent or question,
                question=question[:400],
                options=options,
            )
        if name == "go_back":
            return ComputerUseResult(
                action="key_press", intent=intent or "Go back", key="alt+Left"
            )
        if name == "go_forward":
            return ComputerUseResult(
                action="key_press", intent=intent or "Go forward", key="alt+Right"
            )
        if name == "open_app":
            return ComputerUseResult(
                action="key_press",
                intent=intent or "Open app",
                key="win",
                text=str(args.get("app_name") or ""),
            )
        return ComputerUseResult(action="wait", intent=intent or name)

    def execute_task_multi_turn(
        self,
        screenshot: bytes | Image.Image,
        user_prompt: str,
        viewport_width: int,
        viewport_height: int,
        *,
        max_turns: int | None = None,
        on_action: Callable[[ComputerUseResult], None] | None = None,
    ) -> list[ComputerUseResult]:
        """
        Execute a full multi-turn task until completion.

        Args:
            screenshot: Initial screenshot bytes (PNG/JPEG) or PIL Image.
            user_prompt: User's intent (e.g., "Draw a dog in Paint").
            viewport_width: Actual viewport width in pixels.
            viewport_height: Actual viewport height in pixels.
            max_turns: Maximum turns (default: from config).
            on_action: Optional callback called after each action executes.

        Returns:
            List of all ComputerUseResults executed.

        Raises:
            RuntimeError: If API call fails or action is blocked.
        """
        import time

        from fifi.tools.fifi_harness import capture_viewport_screenshot

        max_turns = max_turns if max_turns is not None else 50
        actions: list[ComputerUseResult] = []

        for turn in range(max_turns):
            if self._log:
                self._log.log(f"[COMPUTER USE] turn={turn + 1}/{max_turns}")

            # Capture current screenshot (after first turn)
            if turn > 0:
                time.sleep(0.3)  # Brief pause to let UI settle
                capture = capture_viewport_screenshot(max_width=1280, quality=85)
                if capture is None:
                    if self._log:
                        self._log.log("[COMPUTER USE ERROR] screenshot_failed")
                    break
                screenshot = capture.jpeg_bytes
                viewport_width = capture.width
                viewport_height = capture.height

            # Plan action
            try:
                result = self.plan_action(
                    screenshot=screenshot,
                    user_prompt=user_prompt if turn == 0 else "",
                    viewport_width=viewport_width,
                    viewport_height=viewport_height,
                    previous_actions=actions if turn > 0 else None,
                )
            except Exception as e:
                if self._log:
                    self._log.log(f"[COMPUTER USE ERROR] plan_failed turn={turn}: {e}")
                break

            # Check if task is complete
            if result.is_complete:
                if self._log:
                    self._log.log(f"[COMPUTER USE] task_complete turns={turn + 1}")
                break

            # Execute action
            exec_result = execute_computer_use_action(result, viewport_width, viewport_height)
            if not exec_result["success"]:
                if self._log:
                    self._log.log(
                        f"[COMPUTER USE ERROR] exec_failed turn={turn} "
                        f"action={result.action}: {exec_result['error']}"
                    )
                break

            actions.append(result)

            # Call callback if provided
            if on_action is not None:
                try:
                    on_action(result)
                except Exception as e:
                    if self._log:
                        self._log.log(f"[COMPUTER USE ERROR] callback_failed: {e}")

            # Brief pause before next turn
            time.sleep(0.5)

        return actions

    def reset(self) -> None:
        """Reset interaction state (start new task)."""
        self._interaction_id = None
        self._message_history = []


def execute_computer_use_action(
    result: ComputerUseResult,
    viewport_width: int,
    viewport_height: int,
) -> dict[str, Any]:
    """
    Execute a Gemini Computer Use action using Win32 SendInput.

    Args:
        result: ComputerUseResult from plan_action().
        viewport_width: Actual viewport width to denormalize coordinates.
        viewport_height: Actual viewport height.

    Returns:
        Execution outcome dict {"success": bool, "error": str | None}.
    """
    import sys
    import time

    if sys.platform != "win32":
        return {"success": False, "error": "Windows-only"}

    # Denormalize coordinates
    if result.x_norm is not None and result.y_norm is not None:
        px = round(result.x_norm * viewport_width)
        py = round(result.y_norm * viewport_height)
    else:
        px, py = None, None

    try:
        if result.action == "mouse_click":
            if px is None or py is None:
                return {"success": False, "error": "No coordinates"}
            # Use existing _perform_win32_mouse_click from fifi_harness
            from fifi.tools.fifi_harness import _perform_win32_mouse_click

            success = _perform_win32_mouse_click(
                px, py, button=result.button or "left", clicks=result.clicks
            )
            return {"success": success, "error": None if success else "Click failed"}

        elif result.action == "type_text":
            if not result.text:
                return {"success": False, "error": "No text to type"}
            from fifi.tools.screen import send_unicode_text

            send_unicode_text(result.text)
            return {"success": True, "error": None}

        elif result.action == "key_press":
            if not result.key:
                return {"success": False, "error": "No key specified"}
            if result.key.lower() == "win" and result.text:
                from fifi.tools.apps import open_desktop_app

                outcome = open_desktop_app(result.text)
                if any(
                    marker in outcome.lower()
                    for marker in ("couldn't", "could not", "not supported")
                ):
                    return {"success": False, "error": outcome}
                return {"success": True, "error": None}
            from fifi.tools.desktop_harness import send_desktop_hotkey

            send_desktop_hotkey(result.key)
            return {"success": True, "error": None}

        elif result.action == "scroll":
            # Use Win32 mouse wheel
            import ctypes

            user32 = ctypes.windll.user32
            direction = result.scroll_direction or "down"
            amount = result.scroll_amount
            # WHEEL_DELTA = 120 per notch
            delta = -(amount // 15) if direction in {"down", "right"} else (amount // 15)

            if direction in {"up", "down"}:
                user32.mouse_event(0x0800, 0, 0, delta, 0)  # MOUSEEVENTF_WHEEL
            else:
                user32.mouse_event(0x1000, 0, 0, delta, 0)  # MOUSEEVENTF_HWHEEL
            return {"success": True, "error": None}

        elif result.action == "drag":
            from fifi.tools.fifi_harness import _parse_drag_path, _perform_win32_mouse_drag

            segments = _parse_drag_path(result.path) if result.path else []
            if segments:
                for (raw_sx, raw_sy), (raw_ex, raw_ey) in segments[:36]:
                    sx = round(max(0.0, min(1000.0, raw_sx)) / 1000.0 * viewport_width)
                    sy = round(max(0.0, min(1000.0, raw_sy)) / 1000.0 * viewport_height)
                    ex = round(max(0.0, min(1000.0, raw_ex)) / 1000.0 * viewport_width)
                    ey = round(max(0.0, min(1000.0, raw_ey)) / 1000.0 * viewport_height)
                    if not _perform_win32_mouse_drag(sx, sy, ex, ey):
                        return {"success": False, "error": "Drag failed"}
                return {"success": True, "error": None}
            if px is None or py is None:
                return {"success": False, "error": "No start coordinates"}
            if result.end_x_norm is None or result.end_y_norm is None:
                return {"success": False, "error": "No end coordinates"}

            ex = round(result.end_x_norm * viewport_width)
            ey = round(result.end_y_norm * viewport_height)

            success = _perform_win32_mouse_drag(px, py, ex, ey)
            return {"success": success, "error": None if success else "Drag failed"}

        elif result.action == "wait":
            time.sleep(result.wait_ms / 1000.0)
            return {"success": True, "error": None}

        elif result.action == "ask_user":
            return {
                "success": False,
                "error": result.question or "This action requires user input.",
            }

        else:
            return {"success": False, "error": f"Unknown action: {result.action}"}

    except Exception as e:
        return {"success": False, "error": str(e)}
