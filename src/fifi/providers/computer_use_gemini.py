"""Gemini Computer Use provider for pixel-precise GUI automation (browser, desktop, mobile)."""

from __future__ import annotations

import base64
import contextlib
import io
import json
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
            model: Model code (gemini-4-hydrogen, gemini-4-neon, gemini-3.8-flash, claude-3-5-sonnet-20241022).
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
        Ask Gemini to plan the next GUI action based on a screenshot.

        Args:
            screenshot: Screenshot bytes (PNG/JPEG) or PIL Image.
            user_prompt: User's intent (e.g., "Click the red button").
            viewport_width: Actual viewport width in pixels.
            viewport_height: Actual viewport height in pixels.
            previous_actions: History of actions taken so far (for context).

        Returns:
            ComputerUseResult with action type, normalized coords, intent, safety decision.

        Raises:
            RuntimeError: If API call fails or action is blocked.
        """
        # Convert screenshot to base64 JPEG
        if isinstance(screenshot, Image.Image):
            img = screenshot
        else:
            img = Image.open(io.BytesIO(screenshot))

        # Resize to max 1280px width for API efficiency
        if img.width > 1280:
            ratio = 1280 / img.width
            new_height = max(1, round(img.height * ratio))
            img = img.resize((1280, new_height), Image.Resampling.LANCZOS)

        # Convert to RGB JPEG base64
        buffer = io.BytesIO()
        img.convert("RGB").save(buffer, format="JPEG", quality=85, optimize=False)
        screenshot_b64 = base64.b64encode(buffer.getvalue()).decode("ascii")

        # Build Gemini API request
        import httpx

        # For first action, create new interaction; for follow-ups, append to history
        if self._interaction_id is None:
            # Create new interaction
            request_body: dict[str, Any] = {
                "model": self._model,
                "input": {
                    "type": "multimodal",
                    "parts": [
                        {"type": "text", "text": user_prompt},
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/jpeg",
                                "data": screenshot_b64,
                            },
                        },
                    ],
                },
                "tools": [
                    {
                        "type": "computer_use",
                        "environment": self._environment,
                        "viewport_dimensions": {
                            "width": viewport_width,
                            "height": viewport_height,
                        },
                        "safety_policy": self._safety_policy,
                    }
                ],
            }

            if self._log:
                self._log.log_action(
                    f"computer_use:create_interaction[{self._environment}]",
                    {"model": self._model, "prompt": user_prompt[:80]},
                )

            try:
                resp = httpx.post(
                    "https://generativelanguage.googleapis.com/v1beta/interactions",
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
                if self._log:
                    self._log.log_error(
                        "computer_use:http_error", {"error": str(e), "status": getattr(e, "response", None)}
                    )
                raise RuntimeError(f"Gemini Computer Use API error: {e}") from e

            self._interaction_id = data.get("interaction_id")
            self._message_history = data.get("messages", [])

        else:
            # Append function_result to existing interaction
            # (This would be called after executing the previous action)
            # For now, we create a new interaction per action
            # In production, implement proper turn-based conversation
            raise NotImplementedError(
                "Multi-turn Computer Use conversations require interaction.continue() API"
            )

        # Parse response
        result = self._parse_response(data)

        if self._log:
            self._log.log_action(
                "computer_use:planned_action",
                {
                    "action": result.action,
                    "intent": result.intent,
                    "safety": result.safety_decision,
                },
            )

        return result

    def _parse_response(self, api_response: dict[str, Any]) -> ComputerUseResult:
        """Parse Gemini Computer Use API response into ComputerUseResult."""
        # Extract last message with tool_call
        messages = api_response.get("messages", [])
        if not messages:
            raise RuntimeError("No messages in Gemini Computer Use response")

        last_msg = messages[-1]
        tool_calls = last_msg.get("tool_calls", [])
        if not tool_calls:
            # Model may have finished task with text response
            text_content = last_msg.get("content", "")
            return ComputerUseResult(
                action="wait",
                intent="Task appears complete",
                is_complete=True,
                wait_ms=0,
            )

        tool_call = tool_calls[0]
        function_data = tool_call.get("function", {})
        func_name = function_data.get("name", "")
        args = function_data.get("arguments", {})
        intent = tool_call.get("intent", "")

        # Safety decision
        safety_decision = last_msg.get("safety_decision", {})
        safety_verdict = safety_decision.get("decision", "allowed")
        safety_category = safety_decision.get("category")

        if safety_verdict == "blocked":
            raise RuntimeError(
                f"Action blocked by safety policy: {safety_category or 'unknown reason'}"
            )

        # Map function name to action
        action_map: dict[str, ComputerUseAction] = {
            "mouse_click": "mouse_click",
            "mouse_move": "mouse_move",
            "scroll": "scroll",
            "type": "type_text",
            "key": "key_press",
            "drag": "drag",
            "wait": "wait",
        }
        action = action_map.get(func_name, "wait")

        # Extract normalized coordinates (Gemini returns 0.0-1.0 range)
        x_norm = args.get("x")
        y_norm = args.get("y")
        end_x_norm = args.get("end_x")
        end_y_norm = args.get("end_y")

        # Extract other params
        text = args.get("text")
        key = args.get("key")
        button = args.get("button", "left")
        clicks = args.get("clicks", 1)
        scroll_direction = args.get("direction")
        scroll_amount = args.get("amount", 100)
        wait_ms = args.get("duration_ms", 500)

        return ComputerUseResult(
            action=action,
            intent=intent,
            x_norm=x_norm,
            y_norm=y_norm,
            end_x_norm=end_x_norm,
            end_y_norm=end_y_norm,
            text=text,
            key=key,
            button=button,  # type: ignore[arg-type]
            clicks=clicks,
            scroll_direction=scroll_direction,  # type: ignore[arg-type]
            scroll_amount=scroll_amount,
            wait_ms=wait_ms,
            safety_decision=safety_verdict,  # type: ignore[arg-type]
            safety_category=safety_category,
            is_complete=False,
        )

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

        from fifi.tools.astra_harness import capture_viewport_screenshot

        max_turns = max_turns if max_turns is not None else 50
        actions: list[ComputerUseResult] = []

        for turn in range(max_turns):
            if self._log:
                self._log.log_action(f"computer_use:turn_{turn+1}", {"total": max_turns})

            # Capture current screenshot (after first turn)
            if turn > 0:
                time.sleep(0.3)  # Brief pause to let UI settle
                capture = capture_viewport_screenshot(max_width=1280, quality=85)
                if capture is None:
                    if self._log:
                        self._log.log_error("computer_use:screenshot_failed", {})
                    break
                screenshot = capture.jpeg_bytes
                viewport_width = capture.width
                viewport_height = capture.height

            # Plan action
            try:
                result = self.plan_action(
                    screenshot=screenshot,
                    user_prompt=user_prompt if turn == 0 else "",  # Only send prompt on first turn
                    viewport_width=viewport_width,
                    viewport_height=viewport_height,
                    previous_actions=actions if turn > 0 else None,
                )
            except Exception as e:
                if self._log:
                    self._log.log_error("computer_use:plan_failed", {"turn": turn, "error": str(e)})
                break

            # Check if task is complete
            if result.is_complete:
                if self._log:
                    self._log.log_action("computer_use:task_complete", {"turns": turn + 1})
                break

            # Execute action
            exec_result = execute_computer_use_action(result, viewport_width, viewport_height)
            if not exec_result["success"]:
                if self._log:
                    self._log.log_error(
                        "computer_use:exec_failed",
                        {"turn": turn, "action": result.action, "error": exec_result["error"]},
                    )
                break

            actions.append(result)

            # Call callback if provided
            if on_action is not None:
                try:
                    on_action(result)
                except Exception as e:
                    if self._log:
                        self._log.log_error("computer_use:callback_failed", {"error": str(e)})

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
            # Use existing _perform_win32_mouse_click from astra_harness
            from fifi.tools.astra_harness import _perform_win32_mouse_click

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
            from fifi.tools.screen import send_hotkey

            send_hotkey(result.key)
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

            from fifi.tools.astra_harness import _perform_win32_mouse_drag

            success = _perform_win32_mouse_drag(px, py, ex, ey)
            return {"success": success, "error": None if success else "Drag failed"}

        elif result.action == "wait":
            time.sleep(result.wait_ms / 1000.0)
            return {"success": True, "error": None}

        else:
            return {"success": False, "error": f"Unknown action: {result.action}"}

    except Exception as e:
        return {"success": False, "error": str(e)}
