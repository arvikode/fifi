"""Planner adapter: Gemini Computer Use actions become executable Fifi steps.

This is the bridge that lets the task loop run without Gemini Live.  The model
sees the current screen plus the task goal and evidence, and returns one
grounded action which the executor runs through the Fifi harness.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Protocol

from fifi.core.task_loop import ActionStep, PlannerDecision, StepEvidence
from fifi.providers.computer_use_gemini import (
    ComputerUseResult,
    GeminiComputerUseProvider,
)


class CaptureLike(Protocol):
    """Minimal viewport capture shape needed by the planner."""

    @property
    def jpeg_bytes(self) -> bytes:
        """JPEG frame of the current viewport."""
        ...

    @property
    def width(self) -> int:
        """Viewport width in pixels."""
        ...

    @property
    def height(self) -> int:
        """Viewport height in pixels."""
        ...


_MAX_HISTORY = 8


class ComputerUsePlanner:
    """Turns Computer Use results into ``ActionStep`` decisions."""

    def __init__(
        self,
        provider: GeminiComputerUseProvider,
        capture_fn: Callable[[], CaptureLike | None],
        *,
        context_fn: Callable[[str], str] | None = None,
        foreground_fn: Callable[[], str] | None = None,
        target_browser: str = "chrome",
    ) -> None:
        self._provider = provider
        self._capture_fn = capture_fn
        self._context_fn = context_fn
        self._foreground_fn = foreground_fn
        self._target_browser = target_browser
        self._history: list[ComputerUseResult] = []

    def decide(
        self,
        goal: str,
        evidence: list[StepEvidence],
        user_answer: str | None,
    ) -> PlannerDecision:
        """Ask the Computer Use model for the next grounded action."""
        focus_step = self._required_browser_focus_step(goal)
        if focus_step is not None:
            return PlannerDecision("steps", steps=(focus_step,))
        memory_context = self._context_fn(goal) if self._context_fn is not None else ""
        capture = self._capture_fn()
        if capture is None:
            return PlannerDecision("failed", summary="No screenshot available to plan from.")
        prompt = self._build_prompt(goal, evidence, user_answer, memory_context)
        try:
            result = self._provider.plan_action(
                capture.jpeg_bytes,
                prompt,
                capture.width,
                capture.height,
                previous_actions=self._history[-_MAX_HISTORY:],
            )
        except Exception as exc:  # provider/network failure must pause, not loop
            return PlannerDecision(
                "needs_user",
                summary=f"I couldn't reach the planner: {exc}",
                question="Should I retry the task?",
                options=("retry", "cancel"),
            )
        focus_step = self._required_browser_focus_step(goal)
        if focus_step is not None:
            return PlannerDecision("steps", steps=(focus_step,))
        self._history.append(result)
        self._history = self._history[-_MAX_HISTORY:]

        if result.safety_decision == "blocked":
            return PlannerDecision(
                "needs_user",
                summary=f"The planner blocked that action ({result.safety_category or 'safety'}).",
                question="How would you like me to proceed?",
                options=("retry", "cancel"),
            )
        if result.safety_decision == "require_confirmation":
            return PlannerDecision(
                "needs_user",
                summary=result.intent or "The planner needs confirmation.",
                question=result.intent or "May I continue with that action?",
                options=("yes", "no"),
            )
        if result.action == "ask_user":
            return PlannerDecision(
                "needs_user",
                summary=result.intent or "The screen requires your choice.",
                question=(
                    result.question
                    or result.intent
                    or "How would you like me to proceed?"
                ),
                options=result.options,
            )
        if result.is_complete and not any(item.ok for item in evidence):
            return PlannerDecision(
                "steps",
                steps=(
                    ActionStep(
                        "inspect_screen",
                        {},
                        expect="current screen observed before task completion",
                    ),
                ),
                summary="Checking the current screen before accepting completion.",
            )
        if result.is_complete:
            return PlannerDecision("done", summary=result.intent or "Task complete.")

        step = self._to_step(result)
        if step is None:
            return PlannerDecision(
                "failed",
                summary=f"Planner returned an unsupported action: {result.action}",
            )
        if (
            self._foreground_fn is not None
            and "gmail" in goal.lower()
            and step.tool != "window_control"
        ):
            step = replace(step, required_foreground=self._target_browser)
        return PlannerDecision("steps", steps=(step,), summary=result.intent)

    def _required_browser_focus_step(self, goal: str) -> ActionStep | None:
        """Keep Gmail tasks in the configured browser before planning or acting."""
        if (
            self._foreground_fn is None
            or "gmail" not in goal.lower()
            or self._target_browser.lower() in self._foreground_fn().lower()
        ):
            return None
        return ActionStep(
            "window_control",
            {"action": "open", "app_name": self._target_browser},
            expect=f"{self._target_browser} foreground",
        )

    def _to_step(self, result: ComputerUseResult) -> ActionStep | None:
        x = round((result.x_norm or 0.0) * 1000)
        y = round((result.y_norm or 0.0) * 1000)
        label = (result.intent or "")[:60]
        if result.action == "mouse_click":
            return ActionStep(
                "click_screen",
                {
                    "x": x,
                    "y": y,
                    "label": label,
                    "button": result.button or "left",
                    "clicks": result.clicks,
                },
                expect=f"click {label or (x, y)}",
            )
        if result.action == "scroll":
            return ActionStep(
                "scroll_screen",
                {
                    "direction": result.scroll_direction or "down",
                    "amount": max(1, result.scroll_amount // 100),
                    "x": x,
                    "y": y,
                },
                expect="page scrolled",
            )
        if result.action == "type_text" and result.text:
            args: dict[str, object] = {"text": result.text, "press_enter": False}
            if result.x_norm is not None and result.y_norm is not None:
                args["x"] = round(result.x_norm * 1000)
                args["y"] = round(result.y_norm * 1000)
            if result.key == "enter":
                args["press_enter"] = True
            return ActionStep("type_text", args, expect="text entered")
        if result.action == "navigate" and result.text:
            return ActionStep(
                "browser_action",
                {"action": "open_url", "value": result.text},
                expect="page navigated",
            )
        if result.action == "key_press" and result.key:
            if result.key.lower() == "win" and result.text:
                return ActionStep(
                    "window_control",
                    {"action": "open", "app_name": result.text},
                    expect=f"open {result.text}",
                )
            return ActionStep("press_hotkey", {"keys": result.key}, expect="key pressed")
        if result.action == "drag":
            return ActionStep(
                "drag_screen",
                {
                    "start_x": x,
                    "start_y": y,
                    "end_x": round((result.end_x_norm or 0.0) * 1000),
                    "end_y": round((result.end_y_norm or 0.0) * 1000),
                    "label": label,
                },
                expect="drag completed",
            )
        if result.action in {"wait", "mouse_move"}:
            return ActionStep("inspect_screen", {}, expect="screen observed")
        return None

    @staticmethod
    def _build_prompt(
        goal: str,
        evidence: list[StepEvidence],
        user_answer: str | None,
        memory_context: str = "",
    ) -> str:
        lines = [f"TASK: {goal}"]
        lines.append(
            "Reason from the current screen and observed tool evidence, not from assumptions "
            "about the app or the task. If the expected target is absent or the screen shows an "
            "unexpected prerequisite, choose a step that matches what is actually visible or ask "
            "the user when their choice or authentication is required. A click or pixel change "
            "alone does not prove success; mark the task complete only after the requested result "
            "is visible. Do not repeat a failed or ungrounded target unless the screen state "
            "changes. If the screen presents multiple accounts, profiles, identities, or other "
            "choices requiring the user's preference or authorization, ask_user with the visible "
            "choices; never guess or choose one for the user."
        )
        if memory_context.strip():
            lines.append(
                "MEMORY CONTEXT (preferences and past episodes):\n"
                f"{memory_context.strip()}"
            )
        if evidence:
            lines.append("PREVIOUS STEPS:")
            for item in evidence[-5:]:
                status = "ok" if item.ok else "FAILED"
                lines.append(
                    f"- [{status}] {item.step.tool} {item.step.args} -> {item.output[:360]}"
                )
                if item.world_summary:
                    lines.append(f"  state: {item.world_summary[:200]}")
        if user_answer:
            lines.append(f"USER ANSWER: {user_answer}")
        lines.append(
            "Choose ONE next action. If the task is finished, set is_complete. "
            "If you need the user, ask clearly."
        )
        return "\n".join(lines)


# ── OpenAI-compatible planner providers (NVIDIA / OpenRouter / OpenCode) ──────

_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)

_ACTION_PROMPT = (
    "Return exactly ONE JSON action and nothing else: "
    '{"action":"click|type|hotkey|scroll|drag|ask_user|done",'
    '"x":0-1000,"y":0-1000,"text":"","keys":"","direction":"up|down|left|right",'
    '"end_x":0-1000,"end_y":0-1000,"reason":"","question":"","options":[]}'
)


@dataclass(frozen=True, slots=True)
class PlannerProvider:
    """An OpenAI-compatible chat-completions endpoint."""

    name: str
    base_url: str
    model: str


PLANNER_PROVIDERS: dict[str, PlannerProvider] = {
    "gemini": PlannerProvider(
        "gemini",
        "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "gemini-4-live",
    ),
    "nvidia": PlannerProvider(
        "nvidia",
        "https://integrate.api.nvidia.com/v1/chat/completions",
        "nvidia/nemotron-3.5-super-vl-120b-a12b",
    ),
    "openrouter": PlannerProvider(
        "openrouter",
        "https://openrouter.ai/api/v1/chat/completions",
        "nvidia/nemotron-3.5-super-vl:free",
    ),
    "opencode": PlannerProvider(
        "opencode",
        "https://opencode.ai/inference/openai/v1/chat/completions",
        "nemotron-3.5-super-vl-free",
    ),
}


def _clamp_coord(value: Any) -> int:
    try:
        return max(0, min(1000, round(float(value))))
    except (TypeError, ValueError):
        return 500


def parse_planner_reply(raw: str) -> PlannerDecision:
    """Parse a JSON action from any planner model into a decision."""
    match = _JSON_OBJECT_RE.search(raw or "")
    if match is None:
        return PlannerDecision(
            "failed", summary=f"Planner returned no action JSON: {(raw or '')[:160]}"
        )
    try:
        data: Any = json.loads(match.group(0))
    except json.JSONDecodeError:
        return PlannerDecision(
            "failed", summary=f"Planner returned invalid JSON: {(raw or '')[:160]}"
        )
    if not isinstance(data, dict):
        return PlannerDecision("failed", summary="Planner JSON was not an object.")
    action = str(data.get("action") or "").strip().lower()
    reason = str(data.get("reason") or "")[:120]
    x = _clamp_coord(data.get("x"))
    y = _clamp_coord(data.get("y"))
    if action in {"done", "finished", "complete"}:
        return PlannerDecision("done", summary=reason or "Task complete.")
    if action in {"ask_user", "needs_user", "question"}:
        question = str(data.get("question") or reason or "How should I proceed?")
        options = tuple(str(item) for item in (data.get("options") or ()))[:4]
        return PlannerDecision(
            "needs_user",
            summary=reason or question,
            question=question,
            options=options,
        )
    if action in {"click", "left_click", "right_click"}:
        args: dict[str, object] = {"x": x, "y": y, "label": reason}
        if action == "right_click":
            args["button"] = "right"
        return PlannerDecision(
            "steps",
            steps=(ActionStep("click_screen", args, expect="click"),),
            summary=reason,
        )
    if action == "type":
        return PlannerDecision(
            "steps",
            steps=(
                ActionStep(
                    "type_text",
                    {"text": str(data.get("text") or ""), "press_enter": False},
                    expect="text entered",
                ),
            ),
            summary=reason,
        )
    if action == "hotkey":
        return PlannerDecision(
            "steps",
            steps=(
                ActionStep(
                    "press_hotkey", {"keys": str(data.get("keys") or "")}, expect="key"
                ),
            ),
            summary=reason,
        )
    if action == "scroll":
        direction = str(data.get("direction") or "down").lower()
        if direction not in {"up", "down", "left", "right"}:
            direction = "down"
        return PlannerDecision(
            "steps",
            steps=(
                ActionStep(
                    "scroll_screen",
                    {"direction": direction, "amount": 5},
                    expect="scrolled",
                ),
            ),
            summary=reason,
        )
    if action == "drag":
        return PlannerDecision(
            "steps",
            steps=(
                ActionStep(
                    "drag_screen",
                    {
                        "start_x": x,
                        "start_y": y,
                        "end_x": _clamp_coord(data.get("end_x")),
                        "end_y": _clamp_coord(data.get("end_y")),
                        "label": reason,
                    },
                    expect="dragged",
                ),
            ),
            summary=reason,
        )
    return PlannerDecision(
        "failed", summary=f"Planner returned an unsupported action: {action or '(none)'}"
    )


class ChatCompletionsPlanner:
    """Planner for OpenAI-compatible vision models (NVIDIA, OpenRouter, OpenCode)."""

    def __init__(
        self,
        complete_fn: Callable[[list[dict[str, Any]]], str],
        capture_fn: Callable[[], CaptureLike | None],
        *,
        context_fn: Callable[[str], str] | None = None,
    ) -> None:
        self._complete_fn = complete_fn
        self._capture_fn = capture_fn
        self._context_fn = context_fn

    def decide(
        self,
        goal: str,
        evidence: list[StepEvidence],
        user_answer: str | None,
    ) -> PlannerDecision:
        """Ask the configured model for one next action."""
        capture = self._capture_fn()
        if capture is None:
            return PlannerDecision("failed", summary="No screenshot available to plan from.")
        memory_context = self._context_fn(goal) if self._context_fn is not None else ""
        prompt = ComputerUsePlanner._build_prompt(
            goal, evidence, user_answer, memory_context
        )
        content: list[dict[str, Any]] = [
            {"type": "text", "text": f"{prompt}\n{_ACTION_PROMPT}"},
            {
                "type": "image_url",
                "image_url": {
                    "url": "data:image/jpeg;base64,"
                    + base64.b64encode(capture.jpeg_bytes).decode("ascii")
                },
            },
        ]
        try:
            raw = self._complete_fn([{"role": "user", "content": content}])
        except Exception as exc:
            return PlannerDecision(
                "needs_user",
                summary=f"I couldn't reach the planner: {exc}",
                question="Should I retry the task?",
                options=("retry", "cancel"),
            )
        return parse_planner_reply(raw)


def build_complete_fn(
    provider: PlannerProvider, api_key: str, *, timeout: float = 90.0
) -> Callable[[list[dict[str, Any]]], str]:
    """Build a chat-completions callable for an OpenAI-compatible provider."""

    def complete(messages: list[dict[str, Any]]) -> str:
        import httpx

        try:
            resp = httpx.post(
                provider.base_url,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": provider.model,
                    "messages": messages,
                    "max_tokens": 400,
                    "temperature": 0,
                },
                timeout=timeout,
            )
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(
                f"{provider.name} planner error: {exc} body={exc.response.text[:300]}"
            ) from exc
        except httpx.HTTPError as exc:
            raise RuntimeError(f"{provider.name} planner error: {exc}") from exc
        data: Any = resp.json()
        choices = data.get("choices") or []
        message = (choices[0] if choices else {}).get("message") or {}
        return str(message.get("content") or "")

    return complete
