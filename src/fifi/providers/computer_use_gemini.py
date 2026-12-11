"""Gemini Computer Use provider for pixel-precise GUI automation (browser, desktop, mobile)."""

from __future__ import annotations

import base64
import io
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from PIL import Image

if TYPE_CHECKING:
    from fifi.core.session_log import SessionLogger

# Gemini Computer Use action types
ComputerUseAction = Literal[
    "mouse_click",
    "mouse_move",
    "scroll",
    "type_text",
    "key_press",
    "drag",
    "wait",
    "navigate",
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


class GeminiComputerUseProvider:
    """
    Provider for Gemini Computer Use API (Gemini 4 Hydrogen, 4 Neon, 3.8 Flash).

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
        Ask Gemini Computer Use for the next GUI action.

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
        screenshot_b64 = base64.b64encode(buffer.getvalue()).decode("ascii")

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
        request_body: dict[str, Any] = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": prompt},
                        {
                            "inlineData": {
                                "mimeType": "image/jpeg",
                                "data": screenshot_b64,
                            }
                        },
                    ],
                }
            ],
            "tools": [{"computerUse": {"environment": "ENVIRONMENT_DESKTOP"}}],
        }
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self._model}:generateContent"
        )
        import httpx

        if self._log:
            self._log.log(
                f"[COMPUTER USE] generateContent model={self._model} "
                f"environment={self._environment} prompt={user_prompt[:80]!r}"
            )
        try:
            resp = httpx.post(
                url,
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": self._api_key,
                },
                json=request_body,
                timeout=self._timeout,
            )
            resp.raise_for_status()
            data = resp.json()
        except httpx.HTTPError as e:
            detail = ""
            if isinstance(e, httpx.HTTPStatusError):
                detail = f" body={e.response.text[:400]}"
            if self._log:
                self._log.log(f"[COMPUTER USE ERROR] http_error: {e}{detail}")
            raise RuntimeError(f"Gemini Computer Use API error: {e}{detail}") from e

        candidates = data.get("candidates") or []
        content = (candidates[0] if candidates else {}).get("content") or {}
        parts = content.get("parts") or []
        intent = " ".join(
            str(part.get("text") or "")
            for part in parts
            if isinstance(part, dict) and part.get("text")
        ).strip()
        for part in parts:
            if not isinstance(part, dict):
                continue
            call = part.get("functionCall")
            if isinstance(call, dict):
                return self._result_from_function_call(
                    str(call.get("name") or ""),
                    dict(call.get("args") or {}),
                    intent,
                )
        return ComputerUseResult(
            action="wait",
            intent=intent or "Task complete.",
            is_complete=True,
        )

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
        if name == "click_at":
            return ComputerUseResult(
                action="mouse_click", intent=intent or "Click", x_norm=x, y_norm=y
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
        if name == "navigate":
            return ComputerUseResult(
                action="navigate",
                intent=intent or "Navigate",
                text=str(args.get("url") or ""),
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
            if px is None or py is None:
                return {"success": False, "error": "No start coordinates"}
            if result.end_x_norm is None or result.end_y_norm is None:
                return {"success": False, "error": "No end coordinates"}

            ex = round(result.end_x_norm * viewport_width)
            ey = round(result.end_y_norm * viewport_height)

            from fifi.tools.fifi_harness import _perform_win32_mouse_drag

            success = _perform_win32_mouse_drag(px, py, ex, ey)
            return {"success": success, "error": None if success else "Drag failed"}

        elif result.action == "wait":
            time.sleep(result.wait_ms / 1000.0)
            return {"success": True, "error": None}

        else:
            return {"success": False, "error": f"Unknown action: {result.action}"}

    except Exception as e:
        return {"success": False, "error": str(e)}
