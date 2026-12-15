"""Planner adapter: Gemini Computer Use actions become executable Fifi steps.

This is the bridge that lets the task loop run without Gemini Live.  The model
sees the current screen plus the task goal and evidence, and returns one
grounded action which the executor runs through the Fifi harness.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, is_dataclass, replace
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from fifi.core.intent_gate import clarification_for_intent
from fifi.core.planner_trace import (
    PlannerActionTrace,
    PlannerImageArtifact,
    PlannerTraceEvent,
    PlannerTraceSink,
    compact_text,
)
from fifi.core.task_loop import ActionStep, PlannerDecision, StepEvidence, TaskState
from fifi.providers.computer_use_gemini import (
    PLANNER_HARNESS_INSTRUCTIONS,
    ComputerUseCallError,
    ComputerUseExchange,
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
_ACTIONABLE_CHAT_ACTIONS = frozenset(
    {
        "done",
        "finished",
        "complete",
        "click",
        "left_click",
        "right_click",
        "type",
        "hotkey",
        "scroll",
        "drag",
        "inspect",
        "window_control",
        "open_app",
        "switch_app",
        "navigate",
    }
)


def _normalize_confidence(value: Any) -> int | None:
    """Normalize integer or 0..1 float confidence into an int 0..100."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if 0 <= value <= 100 else None
    if isinstance(value, float):
        scaled = round(value * 100) if 0.0 < value <= 1.0 else round(value)
        return scaled if 0 <= scaled <= 100 else None
    return None


def _sanitize_drag_path(raw_path: str) -> tuple[str, tuple[int, int, int, int] | None]:
    """Validate/clamp multi-stroke segments and polylines and return (clean_path, endpoints)."""
    cleaned_segments: list[str] = []
    first_pt: tuple[int, int] | None = None
    last_pt: tuple[int, int] | None = None
    for chain in raw_path.replace("|", ";").split(";"):
        if "->" not in chain:
            continue
        pts: list[tuple[int, int]] = []
        valid_chain = True
        for raw_pt in chain.split("->"):
            cleaned_pt = raw_pt.strip().strip("()[]")
            if "," not in cleaned_pt:
                valid_chain = False
                break
            xs, ys = cleaned_pt.split(",", 1)
            px = _opt_coord(xs)
            py = _opt_coord(ys)
            if px is None or py is None:
                valid_chain = False
                break
            pts.append((px, py))
        if not valid_chain or len(pts) < 2:
            continue
        if first_pt is None:
            first_pt = pts[0]
        last_pt = pts[-1]
        for idx in range(len(pts) - 1):
            sx, sy = pts[idx]
            ex, ey = pts[idx + 1]
            cleaned_segments.append(f"{sx},{sy}->{ex},{ey}")
    if not cleaned_segments or first_pt is None or last_pt is None:
        return "", None
    return "; ".join(cleaned_segments), (*first_pt, *last_pt)


def _extract_first_json_object(raw: str) -> dict[str, Any] | None:
    """Decode the first valid JSON object embedded in text, ignoring fences/prose."""
    text = raw or ""
    decoder = json.JSONDecoder()
    idx = 0
    while idx < len(text):
        brace = text.find("{", idx)
        if brace == -1:
            return None
        try:
            obj, _end = decoder.raw_decode(text, brace)
        except json.JSONDecodeError:
            idx = brace + 1
            continue
        if isinstance(obj, dict):
            return obj
        idx = brace + 1
    return None


class _VisualPlannerBase:
    """Shared browser/desktop policy guards for ComputerUse and ChatCompletions planners."""

    def __init__(
        self,
        *,
        context_fn: Callable[[str], str] | None = None,
        foreground_fn: Callable[[], str] | None = None,
        foreground_title_fn: Callable[[], str] | None = None,
        gmail_chat_active_fn: Callable[[], bool | None] | None = None,
        target_browser: str = "chrome",
        intent_confidence_threshold: float = 0.80,
        on_trace: PlannerTraceSink | None = None,
        model_name: str = "",
        provider_name: str = "",
    ) -> None:
        self._context_fn = context_fn
        self._foreground_fn = foreground_fn
        self._foreground_title_fn = foreground_title_fn
        self._gmail_chat_active_fn = gmail_chat_active_fn
        self._target_browser = target_browser
        self._intent_confidence_threshold = intent_confidence_threshold
        self._on_trace = on_trace
        self._model_name = model_name
        self._provider_name = provider_name
        self._task_id = "task"
        self._turn_index = 0

    def set_trace_context(
        self,
        task_id: str,
        turn_index: int,
        on_trace: PlannerTraceSink | None = None,
    ) -> None:
        """Bind task/turn metadata and trace sink for the upcoming decision."""
        self._task_id = task_id
        self._turn_index = turn_index
        if on_trace is not None:
            self._on_trace = on_trace

    def _emit(self, event: PlannerTraceEvent) -> None:
        if self._on_trace is None:
            return
        with contextlib.suppress(Exception):
            self._on_trace(event)

    def _emit_policy_decision(
        self,
        *,
        goal: str,
        evidence: list[StepEvidence],
        user_answer: str | None,
        reason: str,
        decision: PlannerDecision,
    ) -> PlannerDecision:
        actions = tuple(
            PlannerActionTrace(
                tool=s.tool,
                args=dict(s.args),
                expect=s.expect,
                status="planned",
            )
            for s in decision.steps
        )
        self._emit(
            PlannerTraceEvent(
                task_id=self._task_id,
                turn_index=self._turn_index,
                phase="planned",
                goal=goal,
                user_answer=user_answer,
                model=self._model_name,
                provider=self._provider_name,
                sent_summary=f"Deterministic state guard ({reason}) | evidence={len(evidence)}",
                thinking_short=compact_text(decision.summary or reason, 160),
                thinking_full=decision.summary or reason,
                received_short=(
                    f"{decision.kind.upper()}: "
                    f"{compact_text(decision.summary or reason, 140)}"
                ),
                received_raw=decision.summary or reason,
                decision_kind=decision.kind,
                decision_summary=decision.summary,
                question=decision.question,
                options=decision.options,
                actions=actions,
                task_state=TaskState.PLANNING.value,
            )
        )
        return decision

    def _pre_decide_policy(
        self,
        goal: str,
        evidence: list[StepEvidence],
        user_answer: str | None,
    ) -> PlannerDecision | None:
        focus_step = self._required_browser_focus_step(goal)
        if focus_step is not None:
            return self._emit_policy_decision(
                goal=goal,
                evidence=evidence,
                user_answer=user_answer,
                reason="required_browser_focus",
                decision=PlannerDecision(
                    "steps",
                    steps=(focus_step,),
                    summary=f"Focusing {self._target_browser} before browser actions.",
                ),
            )
        chat_click_state = self._gmail_chat_click_state(goal, evidence)
        if chat_click_state is not None:
            return self._emit_policy_decision(
                goal=goal,
                evidence=evidence,
                user_answer=user_answer,
                reason="gmail_chat_click_state",
                decision=chat_click_state,
            )
        chat_active = self._gmail_chat_active_state(goal)
        if chat_active is True:
            return self._emit_policy_decision(
                goal=goal,
                evidence=evidence,
                user_answer=user_answer,
                reason="gmail_chat_active",
                decision=PlannerDecision(
                    "done",
                    summary="Gmail's main content exposes the requested Chat view.",
                ),
            )
        inbox_step = self._gmail_chat_inbox_step(goal, chat_active)
        if inbox_step is not None:
            return self._emit_policy_decision(
                goal=goal,
                evidence=evidence,
                user_answer=user_answer,
                reason="gmail_inbox_route",
                decision=PlannerDecision(
                    "steps",
                    steps=(inbox_step,),
                    summary="Gmail Inbox is active; grounding the requested Chat navigation.",
                ),
            )
        return None

    def _enforce_completion_and_foreground(
        self,
        goal: str,
        evidence: list[StepEvidence],
        decision: PlannerDecision,
    ) -> PlannerDecision:
        if decision.kind == "needs_user" and decision.question:
            target = self._explicitly_named_visible_option(goal, decision.question)
            if target is not None:
                recovery_step = ActionStep(
                    "click_screen",
                    {"x": 500, "y": 500, "label": target},
                    expect=f"select explicitly named visible option {target}",
                )
                if self._foreground_fn is not None and "gmail" in goal.lower():
                    recovery_step = replace(
                        recovery_step,
                        required_foreground=self._target_browser,
                    )
                return PlannerDecision(
                    "steps",
                    steps=(recovery_step,),
                    summary=(
                        f"Grounding the explicitly named option {target!r} before "
                        "asking for its location."
                    ),
                )
            return decision
        if decision.kind == "done":
            if not evidence or not evidence[-1].ok or evidence[-1].step.tool != "inspect_screen":
                return PlannerDecision(
                    "steps",
                    steps=(
                        ActionStep(
                            "inspect_screen",
                            {},
                            expect="current screen inspected after the latest action",
                        ),
                    ),
                    summary=(
                        "Checking the current screen after the latest action before "
                        "accepting completion."
                    ),
                )
            recovery = self._gmail_chat_completion_recovery(goal)
            if recovery is not None:
                return recovery
            return decision
        if (
            decision.kind == "steps"
            and decision.steps
            and self._foreground_fn is not None
            and "gmail" in goal.lower()
        ):
            updated = tuple(
                replace(step, required_foreground=self._target_browser)
                if step.tool != "window_control" and not step.required_foreground
                else step
                for step in decision.steps
            )
            if updated != decision.steps:
                return replace(decision, steps=updated)
        return decision

    def _gmail_chat_completion_recovery(self, goal: str) -> PlannerDecision | None:
        """Do not accept a Gmail Chat completion while a different page is active."""
        if (
            self._foreground_title_fn is None
            or "chat" not in goal.lower()
            or "gmail" not in goal.lower()
        ):
            return None

        title = self._foreground_title_fn().strip()
        low_title = title.lower()
        if any(
            marker in low_title
            for marker in ("who's using chrome", "choose a profile", "sign in", "google accounts")
        ):
            return PlannerDecision(
                "needs_user",
                summary="Gmail requires a profile choice or authentication.",
                question=(
                    "Chrome is showing a profile or sign-in screen. Choose the Aravind "
                    "profile or finish signing in, then tell me to continue."
                ),
            )

        if "gmail" not in low_title:
            step = ActionStep(
                "browser_action",
                {"action": "open_url", "value": "https://mail.google.com"},
                expect="Gmail opened in the selected browser profile",
                required_foreground=self._target_browser,
            )
            return PlannerDecision(
                "steps",
                steps=(step,),
                summary="The active window is not Gmail; opening the explicitly requested site.",
            )

        page_title = re.split(r"\s+-\s+", low_title, maxsplit=1)[0]
        if "chat" not in page_title:
            step = ActionStep(
                "click_screen",
                {"x": 500, "y": 500, "label": "Chat"},
                expect="Gmail Chat is the active page",
                required_foreground=self._target_browser,
            )
            return PlannerDecision(
                "steps",
                steps=(step,),
                summary="Gmail is open but its active page title does not confirm Chat.",
            )
        return None

    def _gmail_chat_active_state(self, goal: str) -> bool | None:
        if (
            self._gmail_chat_active_fn is None
            or "chat" not in goal.lower()
            or "gmail" not in goal.lower()
        ):
            return None
        return self._gmail_chat_active_fn()

    def _gmail_chat_inbox_step(
        self,
        goal: str,
        chat_active: bool | None,
    ) -> ActionStep | None:
        """Ground the explicit Chat navigation when Gmail Inbox is already active."""
        if (
            self._foreground_title_fn is None
            or "chat" not in goal.lower()
            or "gmail" not in goal.lower()
        ):
            return None
        title = self._foreground_title_fn().strip().lower()
        if "gmail" not in title:
            return None
        if self._gmail_chat_active_fn is not None and chat_active is not False:
            return None
        page_title = re.split(r"\s+-\s+", title, maxsplit=1)[0]
        if "chat" in page_title:
            return None
        step = ActionStep(
            "click_screen",
            {"x": 500, "y": 500, "label": "Chat"},
            expect="Gmail Chat is the active page",
        )
        if self._foreground_fn is not None:
            step = replace(step, required_foreground=self._target_browser)
        return step

    def _gmail_chat_click_state(
        self,
        goal: str,
        evidence: list[StepEvidence],
    ) -> PlannerDecision | None:
        """Complete a grounded Chat navigation only after a fresh browser inspection."""
        if "chat" not in goal.lower() or "gmail" not in goal.lower():
            return None
        last_action = next(
            (item for item in reversed(evidence) if item.step.tool != "inspect_screen"),
            None,
        )
        if (
            last_action is None
            or last_action.step.tool != "click_screen"
            or " ".join(str(last_action.step.args.get("label") or "").lower().split()) != "chat"
        ):
            return None
        if (
            not last_action.ok
            or "screen pixels look unchanged" in last_action.output.lower()
        ):
            return PlannerDecision(
                "needs_user",
                summary="The grounded Chat click did not produce a verified visible change.",
                question="The Chat control did not visibly open. Should I retry the click?",
                options=("retry", "cancel"),
            )
        click_index = evidence.index(last_action)
        inspected = any(
            item.ok and item.step.tool == "inspect_screen"
            for item in evidence[click_index + 1 :]
        )
        if inspected:
            chat_active = self._gmail_chat_active_state(goal)
            if self._gmail_chat_active_fn is not None and chat_active is not True:
                return PlannerDecision(
                    "needs_user",
                    summary="The Chat click ran, but the active Gmail Chat view wasn't verified.",
                    question="I couldn't confirm that Gmail Chat opened. Should I retry the click?",
                    options=("retry", "cancel"),
                )
            return PlannerDecision(
                "done",
                summary=(
                    "The visible Chat link was grounded, the screen changed, and a fresh "
                    "browser inspection succeeded."
                ),
            )
        return PlannerDecision(
            "steps",
            steps=(
                ActionStep(
                    "inspect_screen",
                    {},
                    expect="Gmail Chat remains active after the latest action",
                    required_foreground=self._target_browser,
                ),
            ),
            summary="The Chat link changed the screen; inspecting the browser before completion.",
        )

    @staticmethod
    def _explicitly_named_visible_option(goal: str, question: str) -> str | None:
        """Recover a grounded action when the model only asks where a named option is."""
        low_question = question.casefold()
        if not any(term in low_question for term in ("spot", "location", "where", "find")):
            return None
        if not any(
            term in low_question
            for term in ("profile", "account", "identity", "option", "tile")
        ):
            return None
        for candidate in re.findall(r"""["'“]([^"'”]+)["'”]""", question):
            target = " ".join(candidate.split()).strip()
            if target and re.search(
                rf"(?<!\w){re.escape(target)}(?!\w)",
                goal,
                re.IGNORECASE,
            ):
                return target
        return None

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


class ComputerUsePlanner(_VisualPlannerBase):
    """Turns Computer Use results into ``ActionStep`` decisions."""

    def __init__(
        self,
        provider: GeminiComputerUseProvider,
        capture_fn: Callable[[], CaptureLike | None],
        *,
        context_fn: Callable[[str], str] | None = None,
        foreground_fn: Callable[[], str] | None = None,
        foreground_title_fn: Callable[[], str] | None = None,
        gmail_chat_active_fn: Callable[[], bool | None] | None = None,
        target_browser: str = "chrome",
        intent_confidence_threshold: float = 0.80,
        on_trace: PlannerTraceSink | None = None,
        model_name: str = "",
        provider_name: str = "gemini",
    ) -> None:
        super().__init__(
            context_fn=context_fn,
            foreground_fn=foreground_fn,
            foreground_title_fn=foreground_title_fn,
            gmail_chat_active_fn=gmail_chat_active_fn,
            target_browser=target_browser,
            intent_confidence_threshold=intent_confidence_threshold,
            on_trace=on_trace,
            model_name=model_name or str(getattr(provider, "_model", "") or ""),
            provider_name=provider_name,
        )
        self._provider = provider
        self._capture_fn = capture_fn
        self._history: list[ComputerUseResult] = []

    def decide(
        self,
        goal: str,
        evidence: list[StepEvidence],
        user_answer: str | None,
    ) -> PlannerDecision:
        """Ask the Computer Use model for the next grounded action."""
        pre_decision = self._pre_decide_policy(goal, evidence, user_answer)
        if pre_decision is not None:
            return pre_decision
        memory_context = self._context_fn(goal) if self._context_fn is not None else ""
        capture = self._capture_fn()
        if capture is None:
            self._emit(
                PlannerTraceEvent(
                    task_id=self._task_id,
                    turn_index=self._turn_index,
                    phase="error",
                    goal=goal,
                    user_answer=user_answer,
                    model=self._model_name,
                    provider=self._provider_name,
                    error="No screenshot available to plan from.",
                    task_state=TaskState.FAILED.value,
                )
            )
            return PlannerDecision("failed", summary="No screenshot available to plan from.")
        prompt = self._build_prompt(
            goal,
            evidence,
            user_answer,
            memory_context,
            self._intent_confidence_threshold,
        )
        sent_img = PlannerImageArtifact(
            label=f"Screen ({capture.width}x{capture.height})",
            jpeg_bytes=capture.jpeg_bytes,
            width=capture.width,
            height=capture.height,
        )
        sent_summary = (
            f"Goal: {compact_text(goal, 90)} | "
            f"evidence={len(evidence)} step(s) | "
            f"viewport={capture.width}x{capture.height}"
            + (f" | answer={compact_text(user_answer, 50)}" if user_answer else "")
        )
        preview_payload = json.dumps(
            {
                "provider": self._provider_name,
                "model": self._model_name,
                "viewport": f"{capture.width}x{capture.height}",
                "previous_actions": [
                    f"{item.action}: {item.intent}" for item in self._history[-_MAX_HISTORY:]
                ],
                "prompt": prompt,
            },
            indent=2,
            ensure_ascii=False,
        )
        self._emit(
            PlannerTraceEvent(
                task_id=self._task_id,
                turn_index=self._turn_index,
                phase="sending",
                goal=goal,
                user_answer=user_answer,
                model=self._model_name,
                provider=self._provider_name,
                sent_summary=sent_summary,
                sent_text=prompt,
                sent_payload_json=preview_payload,
                sent_images=(sent_img,),
                task_state=TaskState.PLANNING.value,
            )
        )
        exchange: ComputerUseExchange | None = None
        t0 = time.monotonic()
        try:
            if hasattr(self._provider, "plan_action_detailed"):
                exchange = self._provider.plan_action_detailed(
                    capture.jpeg_bytes,
                    prompt,
                    capture.width,
                    capture.height,
                    previous_actions=self._history[-_MAX_HISTORY:],
                )
                result = exchange.result
            else:
                result = self._provider.plan_action(
                    capture.jpeg_bytes,
                    prompt,
                    capture.width,
                    capture.height,
                    previous_actions=self._history[-_MAX_HISTORY:],
                )
        except Exception as exc:  # provider/network failure must pause, not loop
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            err_sent_text = prompt
            err_payload = preview_payload
            err_raw = str(exc)
            if isinstance(exc, ComputerUseCallError):
                err_sent_text = exc.sent_prompt or prompt
                err_payload = exc.sent_payload_json or preview_payload
                err_raw = exc.raw_response_json or str(exc)
                latency_ms = exc.latency_ms or latency_ms
            self._emit(
                PlannerTraceEvent(
                    task_id=self._task_id,
                    turn_index=self._turn_index,
                    phase="error",
                    goal=goal,
                    user_answer=user_answer,
                    model=self._model_name,
                    provider=self._provider_name,
                    sent_summary=sent_summary,
                    sent_text=err_sent_text,
                    sent_payload_json=err_payload,
                    sent_images=(sent_img,),
                    received_short=compact_text(str(exc), 160),
                    received_raw=err_raw,
                    decision_kind="needs_user",
                    decision_summary=f"I couldn't reach the planner: {exc}",
                    question="Should I retry the task?",
                    options=("retry", "cancel"),
                    task_state=TaskState.WAITING_FOR_USER.value,
                    latency_ms=latency_ms,
                    error=str(exc),
                )
            )
            return PlannerDecision(
                "needs_user",
                summary=f"I couldn't reach the planner: {exc}",
                question="Should I retry the task?",
                options=("retry", "cancel"),
            )
        latency_ms = (
            exchange.latency_ms
            if exchange is not None
            else round((time.monotonic() - t0) * 1000.0, 1)
        )
        decision = self._decision_from_result(goal, evidence, result)
        actions = tuple(
            PlannerActionTrace(
                tool=s.tool,
                args=dict(s.args),
                expect=s.expect,
                status="planned",
            )
            for s in decision.steps
        )
        thinking_parts: list[str] = []
        if exchange is not None and exchange.thinking_text:
            thinking_parts.append(exchange.thinking_text)
        if result.understood_intent:
            conf_str = (
                f" ({result.intent_confidence}/100)"
                if result.intent_confidence is not None
                else ""
            )
            thinking_parts.append(f"Understood{conf_str}: {result.understood_intent}")
        if result.intent:
            thinking_parts.append(f"Intent: {result.intent}")
        if exchange is not None and exchange.usage_metadata:
            usage_bits = [
                f"{k}={v}"
                for k, v in exchange.usage_metadata.items()
                if isinstance(v, (int, float, str))
            ]
            if usage_bits:
                thinking_parts.append("Tokens: " + ", ".join(usage_bits))
        thinking_full = "\n".join(thinking_parts).strip() or result.intent or decision.summary
        thinking_short = compact_text(
            (exchange.thinking_text if exchange is not None and exchange.thinking_text else "")
            or result.intent
            or decision.summary,
            160,
        )
        if exchange is not None and exchange.raw_response_json:
            raw_back = exchange.raw_response_json
        elif is_dataclass(result):
            raw_back = json.dumps(asdict(result), indent=2, ensure_ascii=False)
        else:
            raw_back = str(result)
        step_summary = ", ".join(f"{s.tool}({s.args})" for s in decision.steps)
        received_short = (
            f"{decision.kind.upper()}: {step_summary or compact_text(decision.summary, 140)}"
        )
        self._emit(
            PlannerTraceEvent(
                task_id=self._task_id,
                turn_index=self._turn_index,
                phase="planned",
                goal=goal,
                user_answer=user_answer,
                model=(
                    exchange.model
                    if exchange is not None and exchange.model
                    else self._model_name
                ),
                provider=self._provider_name,
                sent_summary=sent_summary,
                sent_text=exchange.sent_prompt if exchange is not None else prompt,
                sent_payload_json=(
                    exchange.sent_payload_json
                    if exchange is not None and exchange.sent_payload_json
                    else preview_payload
                ),
                sent_images=(sent_img,),
                thinking_short=thinking_short,
                thinking_full=thinking_full,
                received_short=received_short,
                received_raw=raw_back,
                decision_kind=decision.kind,
                decision_summary=decision.summary,
                question=decision.question,
                options=decision.options,
                actions=actions,
                task_state=TaskState.PLANNING.value,
                latency_ms=latency_ms,
            )
        )
        return decision

    def _decision_from_result(
        self,
        goal: str,
        evidence: list[StepEvidence],
        result: ComputerUseResult,
    ) -> PlannerDecision:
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
            raw_needs_user = PlannerDecision(
                "needs_user",
                summary=result.intent or "The screen requires your choice.",
                question=(
                    result.question
                    or result.intent
                    or "How would you like me to proceed?"
                ),
                options=result.options,
            )
            return self._enforce_completion_and_foreground(goal, evidence, raw_needs_user)
        clarification = clarification_for_intent(
            confidence=result.intent_confidence,
            understood_intent=result.understood_intent,
            goal=goal,
            threshold=self._intent_confidence_threshold,
            question=result.clarification_question,
        )
        if clarification is not None:
            return PlannerDecision(
                "needs_user",
                summary=(
                    "I haven't acted because the requested outcome wasn't understood "
                    f"clearly enough ({result.intent_confidence!r}/100)."
                ),
                question=clarification,
            )
        if result.is_complete:
            return self._enforce_completion_and_foreground(
                goal,
                evidence,
                PlannerDecision("done", summary=result.intent or "Task complete."),
            )

        step = self._to_step(result)
        if step is None:
            return PlannerDecision(
                "failed",
                summary=f"Planner returned an unsupported action: {result.action}",
            )
        return self._enforce_completion_and_foreground(
            goal,
            evidence,
            PlannerDecision("steps", steps=(step,), summary=result.intent),
        )

    def _to_step(self, result: ComputerUseResult) -> ActionStep | None:
        x = _clamp_coord(result.x_norm * 1000) if result.x_norm is not None else None
        y = _clamp_coord(result.y_norm * 1000) if result.y_norm is not None else None
        explicit_label = str(getattr(result, "target_label", "") or "").strip()
        label = (explicit_label or result.intent or "").strip()[:60]
        app_name = str(getattr(result, "app_name", "") or "").strip()
        coordinate_only = bool(getattr(result, "coordinate_only", False))
        path_raw = str(getattr(result, "path", "") or "").strip()
        window_action = str(getattr(result, "window_action", "") or "").strip().lower()
        clear_first = bool(getattr(result, "clear_first", False))

        if result.action == "mouse_click":
            if coordinate_only and (x is None or y is None):
                return None
            if x is None or y is None:
                if not label:
                    return None
                cx, cy = 500, 500
            else:
                cx, cy = x, y
            args: dict[str, object] = {
                "x": cx,
                "y": cy,
                "label": label or "canvas point",
                "button": result.button or "left",
                "clicks": result.clicks,
            }
            if coordinate_only:
                args["coordinate_only"] = True
            if app_name:
                args["app_name"] = app_name
            return ActionStep(
                "click_screen",
                args,
                expect=f"click {label or (cx, cy)}",
            )
        if result.action == "scroll":
            scroll_args: dict[str, object] = {
                "direction": result.scroll_direction or "down",
                "amount": max(1, result.scroll_amount // 100),
            }
            if x is not None and y is not None:
                scroll_args["x"] = x
                scroll_args["y"] = y
            if app_name:
                scroll_args["app_name"] = app_name
            return ActionStep(
                "scroll_screen",
                scroll_args,
                expect="page scrolled",
            )
        if result.action == "type_text" and (result.text or clear_first):
            args = {"text": result.text or "", "press_enter": False}
            if explicit_label:
                args["label"] = explicit_label[:60]
            if x is not None and y is not None:
                args["x"] = x
                args["y"] = y
            if clear_first:
                args["clear_first"] = True
            if result.key == "enter" and result.text:
                args["press_enter"] = True
            if app_name:
                args["app_name"] = app_name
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
            key_args: dict[str, object] = {"keys": result.key}
            if app_name:
                key_args["app_name"] = app_name
            return ActionStep("press_hotkey", key_args, expect="key pressed")
        if result.action == "window_control":
            act = window_action or "switch"
            target = app_name or str(result.text or explicit_label or "").strip()
            win_args: dict[str, object] = {"action": act}
            if target:
                win_args["app_name"] = target
            return ActionStep(
                "window_control",
                win_args,
                expect=f"{act} {target or 'window'}",
            )
        if result.action == "inspect":
            inspect_args: dict[str, object] = {}
            if explicit_label:
                inspect_args["query"] = explicit_label[:60]
            return ActionStep("inspect_screen", inspect_args, expect="screen inspected")
        if result.action == "drag":
            clean_path, endpoints = _sanitize_drag_path(path_raw) if path_raw else ("", None)
            if clean_path and endpoints is not None:
                sx, sy, ex, ey = endpoints
                drag_args: dict[str, object] = {
                    "start_x": x if x is not None else sx,
                    "start_y": y if y is not None else sy,
                    "end_x": (
                        _clamp_coord(result.end_x_norm * 1000)
                        if result.end_x_norm is not None
                        else ex
                    ),
                    "end_y": (
                        _clamp_coord(result.end_y_norm * 1000)
                        if result.end_y_norm is not None
                        else ey
                    ),
                    "path": clean_path,
                    "label": label or "canvas strokes",
                }
            else:
                if (
                    x is None
                    or y is None
                    or result.end_x_norm is None
                    or result.end_y_norm is None
                ):
                    return None
                drag_args = {
                    "start_x": x,
                    "start_y": y,
                    "end_x": _clamp_coord(result.end_x_norm * 1000),
                    "end_y": _clamp_coord(result.end_y_norm * 1000),
                    "label": label or "drag",
                }
            if app_name:
                drag_args["app_name"] = app_name
            return ActionStep(
                "drag_screen",
                drag_args,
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
        intent_confidence_threshold: float = 0.80,
        *,
        plan_note: str = "",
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
            "choices unless the task or user's answer explicitly names one visible option. In "
            "that case, choose only the exact named option; ask_user if it is absent or ambiguous."
        )
        lines.append(
            "The user's explicit task authorizes ordinary navigation and window/tab switching "
            "needed to complete it. Do not ask again for permission to open or inspect a named "
            "destination. Ask only for a genuinely missing user choice, authentication, "
            "confirmation-required action, or unclear intent."
        )
        if memory_context.strip():
            lines.append(
                "MEMORY CONTEXT (preferences and past episodes):\n"
                f"{memory_context.strip()}"
            )
        if evidence:
            lines.append("PREVIOUS STEPS:")
            split_idx = max(0, len(evidence) - 4)
            earlier = evidence[:split_idx]
            if len(earlier) > 28:
                shown_earlier: list[tuple[int, StepEvidence | None]] = [
                    (idx + 1, item) for idx, item in enumerate(earlier[:4])
                ]
                shown_earlier.append((-1, None))
                tail_start = len(earlier) - 24
                shown_earlier.extend(
                    (tail_start + off + 1, item) for off, item in enumerate(earlier[-24:])
                )
            else:
                shown_earlier = [(idx + 1, item) for idx, item in enumerate(earlier)]
            for idx, item in shown_earlier:
                if item is None:
                    lines.append(f"- ... ({len(earlier) - 28} earlier steps omitted) ...")
                    continue
                status = "ok" if item.ok else "FAILED"
                first_out = item.output.splitlines()[0] if item.output else ""
                brief_args = _compact_step_args(item.step.args)
                lines.append(
                    f"- #{idx} [{status}] {item.step.tool}({brief_args}) -> "
                    f"{compact_text(first_out, 85)}"
                )
            recent = evidence[split_idx:]
            prev_world = ""
            for offset, item in enumerate(recent):
                idx = split_idx + offset + 1
                status = "ok" if item.ok else "FAILED"
                out_limit = 650 if offset >= len(recent) - 2 else 320
                lines.append(
                    f"- #{idx} [{status}] {item.step.tool} {item.step.args} -> "
                    f"{item.output[:out_limit]}"
                )
                world = item.world_summary.strip()
                if world and (offset == len(recent) - 1 or world != prev_world):
                    lines.append(f"  state: {world[:200]}")
                if world:
                    prev_world = world
        tracked = _summarize_tracked_state(evidence)
        if tracked:
            lines.append(f"TRACKED STATE:\n{tracked}")
        if plan_note.strip():
            lines.append(f"PLANNER SCRATCHPAD (your prior plan): {plan_note.strip()}")
        if user_answer:
            lines.append(_format_user_or_observer_note(user_answer))
        lines.append(
            "Choose ONE next action. If the task is finished, set is_complete. "
            "Report intent_confidence from 0 to 100 and understood_intent on every action. "
            f"If confidence is below {round(intent_confidence_threshold * 100)}/100 or the goal "
            "has multiple plausible meanings, ask the user a concise clarification question "
            "and do not act."
        )
        return "\n".join(lines)


def _format_user_or_observer_note(user_answer: str) -> str:
    """Render user answers distinctly from continuous Live vision observer feedback."""
    cleaned = user_answer.strip()
    prefix = "[LIVE OBSERVER FEEDBACK]"
    if prefix in cleaned:
        return (
            "LIVE SCREEN OBSERVER FEEDBACK (from real-time vision stream — "
            f"adjust next step cleanly): {cleaned}"
        )
    return f"USER ANSWER: {cleaned}"


# ── OpenAI-compatible planner providers (NVIDIA / OpenRouter / OpenCode) ──────

_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)
_UIA_MATCH_RE = re.compile(
    r"\[world graph:\s*(?:button|listitem|menuitem|radiobutton|checkbox|combobox)\s+'([^']+)'\]",
    re.IGNORECASE,
)
_PAINT_TOOLS = frozenset(
    {
        "pencil",
        "fill",
        "text",
        "eraser",
        "colour picker",
        "color picker",
        "magnifier",
        "brushes",
        "brush",
    }
)
_PAINT_COLORS = frozenset(
    {
        "black",
        "grey",
        "gray",
        "dark red",
        "red",
        "orange",
        "yellow",
        "green",
        "turquoise",
        "indigo",
        "purple",
        "white",
        "light grey",
        "light gray",
        "brown",
        "rose",
        "gold",
        "light yellow",
        "lime",
        "light turquoise",
        "blue-grey",
        "blue-gray",
        "lavender",
    }
)
_MAX_HTTP_HISTORY_TURNS = 10

_ACTION_PROMPT = (
    "Return exactly ONE JSON action and nothing else: "
    '{"action":"click|left_click|right_click|type|hotkey|scroll|drag|inspect|'
    'window_control|open_app|switch_app|navigate|ask_user|done",'
    '"x":0-1000,"y":0-1000,"label":"","coordinate_only":false,"clicks":1,'
    '"text":"","clear_first":false,"press_enter":false,"keys":"",'
    '"direction":"up|down|left|right","end_x":0-1000,"end_y":0-1000,"path":"",'
    '"app_name":"","window_action":"open|switch|maximize|minimize|restore|close|list_open",'
    '"url":"","reason":"","question":"","options":[],'
    '"intent_confidence":0-100,"understood_intent":"","clarification_question":"","plan":""}'
)


def _compact_step_args(args: dict[str, Any]) -> str:
    """Format step arguments compactly for long chronological history lines."""
    parts: list[str] = []
    path_val = str(args.get("path") or "").strip()
    for key, val in args.items():
        if val in ("", None, False):
            continue
        if key == "path" and path_val:
            pts = [p.strip() for p in re.split(r"\s*(?:->|;)\s*", path_val) if p.strip()]
            if len(pts) > 2:
                parts.append(f"path={pts[0]}..{pts[-1]}({len(pts)}pts)")
            else:
                parts.append(f"path={path_val}")
            continue
        parts.append(f"{key}={compact_text(str(val), 48)}")
    return ", ".join(parts)


def _summarize_tracked_state(evidence: list[StepEvidence]) -> str:
    """Derive deterministic UI/Paint state across all steps so planners never lose track."""
    if not evidence:
        return ""
    paint_seen = False
    active_tool = ""
    active_color = ""
    drag_count = 0
    stroke_segments = 0
    drawn_labels: list[str] = []
    fill_clicks: list[str] = []
    coord_clicks: list[str] = []

    for item in evidence:
        out_low = item.output.lower()
        world_low = item.world_summary.lower()
        app_arg = str(item.step.args.get("app_name") or "").strip().lower()
        if "mspaint" in out_low or "mspaint" in world_low or app_arg in {"paint", "mspaint"}:
            paint_seen = True
        if not item.ok:
            continue
        tool = item.step.tool
        args = item.step.args
        if tool == "click_screen":
            coord_only = bool(args.get("coordinate_only", False))
            if not coord_only:
                matched = _UIA_MATCH_RE.search(item.output)
                candidate = (
                    matched.group(1).strip() if matched else str(args.get("label") or "").strip()
                )
                low_cand = candidate.lower()
                if low_cand in _PAINT_TOOLS or "brush" in low_cand:
                    active_tool = candidate
                elif low_cand in _PAINT_COLORS:
                    active_color = candidate
            else:
                pt = f"({args.get('x')},{args.get('y')})"
                lbl = compact_text(str(args.get("label") or "").strip(), 32)
                if active_tool.lower() == "fill":
                    fill_clicks.append(f"{active_color or 'current'}@{pt}")
                else:
                    coord_clicks.append(f"{lbl or 'pt'}@{pt}")
        elif tool == "drag_screen":
            drag_count += 1
            path_str = str(args.get("path") or "").strip()
            stroke_segments += (path_str.count(";") + 1) if path_str else 1
            lbl = compact_text(str(args.get("label") or "").strip(), 36)
            sx = args.get("start_x", "")
            sy = args.get("start_y", "")
            ex = args.get("end_x", "")
            ey = args.get("end_y", "")
            desc = lbl or "stroke"
            drawn_labels.append(f"{desc}[{sx},{sy}..{ex},{ey}]")

    lines: list[str] = []
    if paint_seen or active_tool or active_color:
        lines.append(
            f"- Paint active tool: {active_tool or 'unknown'} | "
            f"active color: {active_color or 'unknown'}"
        )
    if drag_count:
        recent_drags = "; ".join(drawn_labels[-6:])
        lines.append(
            f"- Completed drags: {drag_count} ({stroke_segments} segment(s)) — {recent_drags}"
        )
    if fill_clicks:
        lines.append(f"- Completed fills: {', '.join(fill_clicks[-8:])}")
    elif coord_clicks:
        lines.append(f"- Recent coordinate clicks: {', '.join(coord_clicks[-6:])}")
    if active_tool.lower() == "fill":
        lines.append(
            "- WARNING: Fill (bucket) tool is currently active — click inside closed outlined "
            "regions to fill them, OR click Pencil/Brush BEFORE issuing any drag_screen!"
        )
    return "\n".join(lines)


def _extract_plan_note(raw: str) -> str:
    """Read optional `"plan"` scratchpad text from planner JSON output."""
    data = _extract_first_json_object(raw or "")
    if not isinstance(data, dict):
        return ""
    plan_val = data.get("plan")
    if not isinstance(plan_val, str):
        return ""
    return compact_text(plan_val, 480)


def _build_opencode_delta_prompt(
    *,
    goal: str,
    evidence: list[StepEvidence],
    user_answer: str | None,
    memory_context: str,
    plan_note: str,
    turn_number: int,
) -> str:
    """Build a crisp delta observation for OpenCode `--session` turns after turn 1."""
    lines = [f"TURN {turn_number} OBSERVATION (task: {goal})"]
    if evidence:
        lines.append("LATEST STEP RESULT(S):")
        recent = evidence[-2:]
        start_idx = len(evidence) - len(recent) + 1
        for offset, item in enumerate(recent):
            status = "ok" if item.ok else "FAILED"
            lines.append(
                f"- #{start_idx + offset} [{status}] {item.step.tool} {item.step.args} -> "
                f"{item.output[:650]}"
            )
    tracked = _summarize_tracked_state(evidence)
    if tracked:
        lines.append(f"TRACKED STATE:\n{tracked}")
    if plan_note.strip():
        lines.append(f"YOUR PREVIOUS PLAN NOTE: {plan_note.strip()}")
    if memory_context.strip():
        lines.append(f"CURRENT CONTEXT:\n{memory_context.strip()}")
    if user_answer:
        lines.append(_format_user_or_observer_note(user_answer))
    lines.append(
        "Inspect the attached current screenshot, continue from your previous session progress, "
        "do NOT invoke workspace tools, and return ONLY ONE JSON action object:\n"
        f"{_ACTION_PROMPT}"
    )
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class PlannerProvider:
    """An OpenAI-compatible chat-completions endpoint."""

    name: str
    base_url: str
    model: str
    requires_api_key: bool = True
    default_api_key: str = ""


PLANNER_PROVIDERS: dict[str, PlannerProvider] = {
    "gemini": PlannerProvider(
        "gemini",
        "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "gemini-4-live",
    ),
    "gemini-chat": PlannerProvider(
        "gemini-chat",
        "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "gemini-4-live",
    ),
    "openai": PlannerProvider(
        "openai",
        "https://api.openai.com/v1/chat/completions",
        "gpt-4o",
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
        "https://opencode.ai/zen/v1/chat/completions",
        "opencode/muse-ember-1.1-free#max",
        requires_api_key=False,
        default_api_key="public",
    ),
    "ollama": PlannerProvider(
        "ollama",
        "http://127.0.0.1:11434/v1/chat/completions",
        "gemma4:e2b",
        requires_api_key=False,
        default_api_key="",
    ),
    "custom": PlannerProvider(
        "custom",
        "",
        "",
        requires_api_key=False,
        default_api_key="",
    ),
}


def normalize_chat_completions_url(url: str) -> str:
    """Ensure an OpenAI-compatible base URL points to `/chat/completions`."""
    cleaned = url.strip().rstrip("/")
    if not cleaned:
        return ""
    if cleaned.endswith("/chat/completions"):
        return cleaned
    if cleaned.endswith("/v1") or cleaned.endswith("/openai"):
        return f"{cleaned}/chat/completions"
    return f"{cleaned}/chat/completions"


def parse_model_variant(model: str, provider_name: str = "") -> tuple[str, str | None]:
    """Extract optional `#variant` (`reasoning_effort`) and strip redundant provider prefixes."""
    cleaned = model.strip()
    variant: str | None = None
    if "#" in cleaned:
        cleaned, raw_variant = cleaned.rsplit("#", 1)
        cleaned = cleaned.strip()
        raw_variant = raw_variant.strip().lower()
        if raw_variant in {"minimal", "low", "medium", "high", "xhigh", "max"}:
            variant = raw_variant
    low_prov = provider_name.strip().lower()
    if (
        (low_prov == "opencode" and cleaned.lower().startswith("opencode/"))
        or (low_prov == "ollama" and cleaned.lower().startswith("ollama/"))
    ):
        cleaned = cleaned.split("/", 1)[1]
    return cleaned, variant


def _clamp_coord(value: Any) -> int:
    try:
        return max(0, min(1000, round(float(value))))
    except (TypeError, ValueError):
        return 500


def _opt_coord(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        return max(0, min(1000, round(float(value))))
    except (TypeError, ValueError):
        return None


def parse_planner_reply(
    raw: str,
    *,
    goal: str = "",
    intent_confidence_threshold: float = 0.80,
) -> PlannerDecision:
    """Parse a JSON action from any planner model into a decision."""
    data = _extract_first_json_object(raw or "")
    if data is None:
        raw_clean = (raw or "").strip()
        if "{" in raw_clean:
            return PlannerDecision(
                "failed", summary=f"Planner returned invalid JSON: {raw_clean[:160]}"
            )
        return PlannerDecision(
            "failed", summary=f"Planner returned no action JSON: {raw_clean[:160]}"
        )
    action = str(data.get("action") or "").strip().lower()
    reason = str(data.get("reason") or "")[:120]
    x = _opt_coord(data.get("x"))
    y = _opt_coord(data.get("y"))
    app_name = str(data.get("app_name") or "").strip()[:60]
    if action in _ACTIONABLE_CHAT_ACTIONS:
        confidence = _normalize_confidence(data.get("intent_confidence"))
        clarification = clarification_for_intent(
            confidence=confidence,
            understood_intent=str(data.get("understood_intent") or ""),
            goal=goal,
            threshold=intent_confidence_threshold,
            question=str(data.get("clarification_question") or ""),
        )
        if clarification is not None:
            return PlannerDecision(
                "needs_user",
                summary=(
                    "I haven't acted because the requested outcome wasn't understood "
                    "clearly enough."
                ),
                question=clarification,
            )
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
    target_label = str(data.get("label") or data.get("target_label") or "").strip()[:60]
    if action in {"click", "left_click", "right_click"}:
        coord_only = bool(data.get("coordinate_only", False))
        if coord_only:
            if x is None or y is None:
                return PlannerDecision(
                    "failed",
                    summary="coordinate_only click requires numeric x and y coordinates.",
                )
            cx, cy = x, y
            lbl = target_label or reason or "canvas point"
        else:
            cx = _clamp_coord(data.get("x"))
            cy = _clamp_coord(data.get("y"))
            lbl = target_label or reason
        args: dict[str, object] = {"x": cx, "y": cy, "label": lbl}
        if action == "right_click":
            args["button"] = "right"
        try:
            clicks = max(1, min(3, int(data.get("clicks") or 1)))
        except (TypeError, ValueError):
            clicks = 1
        if clicks != 1:
            args["clicks"] = clicks
        if coord_only:
            args["coordinate_only"] = True
        if app_name:
            args["app_name"] = app_name
        return PlannerDecision(
            "steps",
            steps=(ActionStep("click_screen", args, expect="click"),),
            summary=reason,
        )
    if action == "type":
        text_val = str(data.get("text") or "")
        clear_first = bool(data.get("clear_first", False))
        type_args: dict[str, object] = {
            "text": text_val,
            "press_enter": bool(data.get("press_enter", False)) if text_val else False,
        }
        if target_label:
            type_args["label"] = target_label
        if clear_first:
            type_args["clear_first"] = True
        if x is not None and y is not None:
            type_args["x"] = x
            type_args["y"] = y
        if app_name:
            type_args["app_name"] = app_name
        return PlannerDecision(
            "steps",
            steps=(
                ActionStep(
                    "type_text",
                    type_args,
                    expect="text entered",
                ),
            ),
            summary=reason,
        )
    if action == "hotkey":
        key_args: dict[str, object] = {"keys": str(data.get("keys") or "")}
        if app_name:
            key_args["app_name"] = app_name
        return PlannerDecision(
            "steps",
            steps=(ActionStep("press_hotkey", key_args, expect="key"),),
            summary=reason,
        )
    if action == "scroll":
        direction = str(data.get("direction") or "down").lower()
        if direction not in {"up", "down", "left", "right"}:
            direction = "down"
        scroll_args: dict[str, object] = {"direction": direction, "amount": 5}
        if x is not None and y is not None:
            scroll_args["x"] = x
            scroll_args["y"] = y
        if app_name:
            scroll_args["app_name"] = app_name
        return PlannerDecision(
            "steps",
            steps=(
                ActionStep(
                    "scroll_screen",
                    scroll_args,
                    expect="scrolled",
                ),
            ),
            summary=reason,
        )
    if action == "drag":
        raw_path = str(data.get("path") or "").strip()
        clean_path, endpoints = _sanitize_drag_path(raw_path) if raw_path else ("", None)
        ex = _opt_coord(data.get("end_x"))
        ey = _opt_coord(data.get("end_y"))
        if clean_path and endpoints is not None:
            sx0, sy0, ex0, ey0 = endpoints
            drag_args: dict[str, object] = {
                "start_x": sx0 if x is None else x,
                "start_y": sy0 if y is None else y,
                "end_x": ex0 if ex is None else ex,
                "end_y": ey0 if ey is None else ey,
                "path": clean_path,
                "label": target_label or reason or "canvas strokes",
            }
        else:
            if x is None or y is None or ex is None or ey is None:
                return PlannerDecision(
                    "failed",
                    summary="drag action requires valid start/end coordinates or path.",
                )
            drag_args = {
                "start_x": x,
                "start_y": y,
                "end_x": ex,
                "end_y": ey,
                "label": target_label or reason or "drag",
            }
        if app_name:
            drag_args["app_name"] = app_name
        return PlannerDecision(
            "steps",
            steps=(ActionStep("drag_screen", drag_args, expect="dragged"),),
            summary=reason,
        )
    if action == "inspect":
        inspect_args: dict[str, object] = {}
        query_val = target_label or str(data.get("query") or "").strip()[:60]
        if query_val:
            inspect_args["query"] = query_val
        return PlannerDecision(
            "steps",
            steps=(ActionStep("inspect_screen", inspect_args, expect="screen inspected"),),
            summary=reason or "Inspect screen",
        )
    if action in {"window_control", "open_app", "switch_app"}:
        default_win_act = "open" if action == "open_app" else "switch"
        win_act = str(data.get("window_action") or default_win_act).strip().lower()
        target_app = app_name or target_label
        win_args: dict[str, object] = {"action": win_act}
        if target_app:
            win_args["app_name"] = target_app
        return PlannerDecision(
            "steps",
            steps=(ActionStep("window_control", win_args, expect=f"{win_act} window"),),
            summary=reason or f"{win_act} {target_app}",
        )
    if action == "navigate":
        url_val = str(data.get("url") or data.get("text") or "").strip()
        if not url_val:
            return PlannerDecision("failed", summary="navigate action requires a url.")
        return PlannerDecision(
            "steps",
            steps=(
                ActionStep(
                    "browser_action",
                    {"action": "open_url", "value": url_val},
                    expect="page navigated",
                ),
            ),
            summary=reason or f"Open {url_val}",
        )
    return PlannerDecision(
        "failed", summary=f"Planner returned an unsupported action: {action or '(none)'}"
    )


@runtime_checkable
class _SessionCompleter(Protocol):
    """Protocol for persistent CLI/session completers such as OpenCode CLI."""

    @property
    def session_id(self) -> str | None: ...

    @property
    def last_reasoning(self) -> str: ...

    def complete_turn(
        self,
        *,
        prompt: str,
        delta_prompt: str,
        jpeg_bytes: bytes | None,
        reset_session: bool = False,
    ) -> str: ...


class ChatCompletionsPlanner(_VisualPlannerBase):
    """Planner for OpenAI-compatible & OpenCode session vision models."""

    def __init__(
        self,
        complete_fn: Callable[[list[dict[str, Any]]], str],
        capture_fn: Callable[[], CaptureLike | None],
        *,
        context_fn: Callable[[str], str] | None = None,
        foreground_fn: Callable[[], str] | None = None,
        foreground_title_fn: Callable[[], str] | None = None,
        gmail_chat_active_fn: Callable[[], bool | None] | None = None,
        target_browser: str = "chrome",
        intent_confidence_threshold: float = 0.80,
        on_trace: PlannerTraceSink | None = None,
        model_name: str = "",
        provider_name: str = "openai-compatible",
    ) -> None:
        super().__init__(
            context_fn=context_fn,
            foreground_fn=foreground_fn,
            foreground_title_fn=foreground_title_fn,
            gmail_chat_active_fn=gmail_chat_active_fn,
            target_browser=target_browser,
            intent_confidence_threshold=intent_confidence_threshold,
            on_trace=on_trace,
            model_name=model_name,
            provider_name=provider_name,
        )
        self._complete_fn = complete_fn
        self._capture_fn = capture_fn
        self._plan_note = ""
        self._conversation_turns: list[tuple[str, str]] = []

    def decide(
        self,
        goal: str,
        evidence: list[StepEvidence],
        user_answer: str | None,
    ) -> PlannerDecision:
        """Ask the configured model for one next action."""
        pre_decision = self._pre_decide_policy(goal, evidence, user_answer)
        if pre_decision is not None:
            return pre_decision
        reset_session = not evidence and user_answer is None
        if reset_session:
            self._plan_note = ""
            self._conversation_turns.clear()
        capture = self._capture_fn()
        if capture is None:
            self._emit(
                PlannerTraceEvent(
                    task_id=self._task_id,
                    turn_index=self._turn_index,
                    phase="error",
                    goal=goal,
                    user_answer=user_answer,
                    model=self._model_name,
                    provider=self._provider_name,
                    error="No screenshot available to plan from.",
                    task_state=TaskState.FAILED.value,
                )
            )
            return PlannerDecision("failed", summary="No screenshot available to plan from.")
        memory_context = self._context_fn(goal) if self._context_fn is not None else ""
        prompt = ComputerUsePlanner._build_prompt(
            goal,
            evidence,
            user_answer,
            memory_context,
            self._intent_confidence_threshold,
            plan_note=self._plan_note,
        )
        full_text = f"{PLANNER_HARNESS_INSTRUCTIONS}\n\n{prompt}\n{_ACTION_PROMPT}"
        session_completer = (
            self._complete_fn if isinstance(self._complete_fn, _SessionCompleter) else None
        )
        prior_sid = str(session_completer.session_id or "") if session_completer else ""
        delta_prompt = ""
        if session_completer is not None:
            delta_prompt = _build_opencode_delta_prompt(
                goal=goal,
                evidence=evidence,
                user_answer=user_answer,
                memory_context=memory_context,
                plan_note=self._plan_note,
                turn_number=max(self._turn_index + 1, len(evidence) + 1),
            )
        shown_sent_text = (
            delta_prompt
            if (session_completer is not None and prior_sid and not reset_session)
            else full_text
        )
        content: list[dict[str, Any]] = [
            {"type": "text", "text": full_text},
            {
                "type": "image_url",
                "image_url": {
                    "url": "data:image/jpeg;base64,"
                    + base64.b64encode(capture.jpeg_bytes).decode("ascii")
                },
            },
        ]
        sent_img = PlannerImageArtifact(
            label=f"Screen ({capture.width}x{capture.height})",
            jpeg_bytes=capture.jpeg_bytes,
            width=capture.width,
            height=capture.height,
        )
        session_tag = (
            f" | session={prior_sid or 'new'}"
            if session_completer is not None
            else f" | history_turns={len(self._conversation_turns)}"
            if self._conversation_turns
            else ""
        )
        sent_summary = (
            f"Goal: {compact_text(goal, 90)} | "
            f"evidence={len(evidence)} step(s) | "
            f"viewport={capture.width}x{capture.height}"
            f"{session_tag}"
        )
        preview_payload = json.dumps(
            {
                "provider": self._provider_name,
                "model": self._model_name,
                "history_turns": len(self._conversation_turns),
                "session_id": prior_sid,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": shown_sent_text},
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": (
                                        f"<jpeg: {len(capture.jpeg_bytes)} bytes, "
                                        f"{capture.width}x{capture.height}>"
                                    )
                                },
                            },
                        ],
                    }
                ],
            },
            indent=2,
            ensure_ascii=False,
        )
        self._emit(
            PlannerTraceEvent(
                task_id=self._task_id,
                turn_index=self._turn_index,
                phase="sending",
                goal=goal,
                user_answer=user_answer,
                model=self._model_name,
                provider=self._provider_name,
                sent_summary=sent_summary,
                sent_text=shown_sent_text,
                sent_payload_json=preview_payload,
                sent_images=(sent_img,),
                task_state=TaskState.PLANNING.value,
            )
        )
        t0 = time.monotonic()
        try:
            if session_completer is not None:
                full_cli_prompt = (
                    f"{full_text}\n"
                    "IMPORTANT: Workspace tool execution is disabled for visual planning. "
                    "Do NOT attempt to call tools; inspect the attached screenshot and reply "
                    "ONLY with the single JSON action object."
                )
                raw = session_completer.complete_turn(
                    prompt=full_cli_prompt,
                    delta_prompt=delta_prompt,
                    jpeg_bytes=capture.jpeg_bytes,
                    reset_session=reset_session,
                )
            else:
                messages: list[dict[str, Any]] = []
                recent_turns = self._conversation_turns[-_MAX_HTTP_HISTORY_TURNS:]
                for prev_user, prev_assistant in recent_turns:
                    messages.append({"role": "user", "content": prev_user})
                    messages.append({"role": "assistant", "content": prev_assistant})
                messages.append({"role": "user", "content": content})
                raw = self._complete_fn(messages)
        except Exception as exc:
            latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
            self._emit(
                PlannerTraceEvent(
                    task_id=self._task_id,
                    turn_index=self._turn_index,
                    phase="error",
                    goal=goal,
                    user_answer=user_answer,
                    model=self._model_name,
                    provider=self._provider_name,
                    sent_summary=sent_summary,
                    sent_text=shown_sent_text,
                    sent_payload_json=preview_payload,
                    sent_images=(sent_img,),
                    received_short=compact_text(str(exc), 160),
                    received_raw=str(exc),
                    decision_kind="needs_user",
                    decision_summary=f"I couldn't reach the planner: {exc}",
                    question="Should I retry the task?",
                    options=("retry", "cancel"),
                    task_state=TaskState.WAITING_FOR_USER.value,
                    latency_ms=latency_ms,
                    error=str(exc),
                )
            )
            return PlannerDecision(
                "needs_user",
                summary=f"I couldn't reach the planner: {exc}",
                question="Should I retry the task?",
                options=("retry", "cancel"),
            )
        latency_ms = round((time.monotonic() - t0) * 1000.0, 1)
        new_plan = _extract_plan_note(raw)
        if new_plan:
            self._plan_note = new_plan
        last_step_note = (
            f"Last step [{('ok' if evidence[-1].ok else 'FAILED')}]: "
            f"{evidence[-1].step.tool} -> {compact_text(evidence[-1].output, 220)}"
            if evidence
            else f"Initial observation for task: {compact_text(goal, 180)}"
        )
        turn_digest = f"[Turn {self._turn_index + 1}] {last_step_note}"
        self._conversation_turns.append((turn_digest, raw))
        parsed = parse_planner_reply(
            raw,
            goal=goal,
            intent_confidence_threshold=self._intent_confidence_threshold,
        )
        decision = self._enforce_completion_and_foreground(goal, evidence, parsed)
        actions = tuple(
            PlannerActionTrace(
                tool=s.tool,
                args=dict(s.args),
                expect=s.expect,
                status="planned",
            )
            for s in decision.steps
        )
        step_summary = ", ".join(f"{s.tool}({s.args})" for s in decision.steps)
        cli_reasoning = (
            session_completer.last_reasoning.strip() if session_completer is not None else ""
        )
        thinking_full = (
            f"{cli_reasoning}\n\nDecision: {decision.summary}"
            if cli_reasoning and decision.summary
            else cli_reasoning or decision.summary or raw
        )
        thinking_short = compact_text(decision.summary or cli_reasoning or raw, 160)
        self._emit(
            PlannerTraceEvent(
                task_id=self._task_id,
                turn_index=self._turn_index,
                phase="planned",
                goal=goal,
                user_answer=user_answer,
                model=self._model_name,
                provider=self._provider_name,
                sent_summary=sent_summary,
                sent_text=shown_sent_text,
                sent_payload_json=preview_payload,
                sent_images=(sent_img,),
                thinking_short=thinking_short,
                thinking_full=thinking_full,
                received_short=(
                    f"{decision.kind.upper()}: "
                    f"{step_summary or compact_text(decision.summary, 140)}"
                ),
                received_raw=raw,
                decision_kind=decision.kind,
                decision_summary=decision.summary,
                question=decision.question,
                options=decision.options,
                actions=actions,
                task_state=TaskState.PLANNING.value,
                latency_ms=latency_ms,
            )
        )
        return decision


def _extract_message_text(message: dict[str, Any]) -> str:
    """Extract plain text from string or multipart list chat-completion content."""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks = [
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") in {"text", "output_text", None}
        ]
        joined = "\n".join(c for c in chunks if c)
        if joined:
            return joined
    return str(content or "")


def find_opencode_cli() -> Path | None:
    """Locate `opencode-cli.exe` / `opencode` portably across standard Windows install paths."""
    env_cli = os.environ.get("OPENCODE_CLI", "").strip()
    if env_cli and Path(env_cli).is_file():
        return Path(env_cli)
    for name in ("opencode", "opencode-cli"):
        hit = shutil.which(name)
        if hit:
            return Path(hit)
    local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    app_data = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    candidates: list[Path] = [
        local_app / "Programs" / "ai.opencode.desktop" / "resources" / "opencode-cli.exe",
        Path.home() / ".opencode" / "bin" / "opencode.exe",
        Path.home() / ".bun" / "bin" / "opencode.exe",
        app_data / "npm" / "opencode.cmd",
        Path.home() / "scoop" / "shims" / "opencode.exe",
    ]
    nvm_dir = local_app / "nvm"
    if nvm_dir.is_dir():
        candidates.extend(nvm_dir.glob("*/node_modules/@opencode/cli/bin/opencode.exe"))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _opencode_planner_cache_dir() -> Path:
    """Return isolated scratch workspace/frame dir under `%LOCALAPPDATA%\\fifi\\`."""
    local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    cache_dir = local_app / "fifi" / "cache" / "opencode_planner"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


def _format_opencode_cli_model(model: str) -> str:
    """Normalize an OpenCode planner model identifier for `opencode-cli -m`."""
    cleaned = model.strip()
    if not cleaned:
        return "opencode/muse-ember-1.1-free#max"
    base, sep, variant = cleaned.partition("#")
    base = base.strip()
    if "/" not in base:
        base = f"opencode/{base}"
    return f"{base}{sep}{variant.strip()}" if sep else base


def _decode_data_url_jpeg(messages: list[dict[str, Any]]) -> tuple[str, bytes | None]:
    """Extract plain prompt text and optional base64 JPEG from the latest user message."""
    if not messages:
        return "", None
    last = messages[-1].get("content")
    if isinstance(last, str):
        return last, None
    if not isinstance(last, list):
        return str(last or ""), None
    text_parts: list[str] = []
    jpeg_bytes: bytes | None = None
    for part in last:
        if not isinstance(part, dict):
            continue
        if part.get("type") in {"text", "output_text", None}:
            txt = str(part.get("text") or "")
            if txt:
                text_parts.append(txt)
        elif part.get("type") == "image_url":
            img_obj = part.get("image_url")
            url = str(img_obj.get("url") or "") if isinstance(img_obj, dict) else ""
            if url.startswith("data:image/") and ";base64," in url:
                b64 = url.split(";base64,", 1)[1]
                with contextlib.suppress(Exception):
                    jpeg_bytes = base64.b64decode(b64)
    return "\n".join(text_parts), jpeg_bytes


_ORIG_SUBPROCESS_RUN = subprocess.run


class OpenCodeSessionCompleter:
    """Persistent multi-turn OpenCode CLI completer (`--session` + `-f` vision frames)."""

    def __init__(
        self,
        model: str,
        *,
        cli_path: Path | None = None,
        timeout: float = 90.0,
    ) -> None:
        self._cli_path = cli_path or find_opencode_cli()
        self._model = _format_opencode_cli_model(model)
        self._timeout = max(30.0, float(timeout))
        self._session_id: str | None = None
        self._last_reasoning: str = ""

    @property
    def session_id(self) -> str | None:
        """Current OpenCode CLI conversation session ID across turns."""
        return self._session_id

    @property
    def last_reasoning(self) -> str:
        """Full `--thinking` reasoning trace from the latest OpenCode CLI turn."""
        return self._last_reasoning

    def _run_once(
        self,
        *,
        prompt_text: str,
        jpeg_bytes: bytes | None,
        session_id: str | None,
    ) -> tuple[int, str | None, str, str, str]:
        if self._cli_path is None:
            raise RuntimeError("OpenCode CLI executable was not found on this machine.")
        cache_dir = _opencode_planner_cache_dir()
        shot_path: Path | None = None
        if jpeg_bytes:
            shot_path = cache_dir / f"frame_{uuid.uuid4().hex[:10]}.jpg"
            shot_path.write_bytes(jpeg_bytes)
        cmd: list[str] = [
            str(self._cli_path),
            "run",
            "--standalone",
            "--archived",
            "-m",
            self._model,
            "--format",
            "json",
            "--thinking",
        ]
        if session_id:
            cmd.extend(["--session", session_id])
        if shot_path is not None:
            cmd.extend(["-f", str(shot_path)])
        cmd.extend(["--", prompt_text])
        env = os.environ.copy()
        # Disable MCP servers inside planner subprocess; do NOT pass tools:*:false.
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(
            {
                "mcp": {
                    "fifi-harness": {"enabled": False},
                    "browse": {"enabled": False},
                }
            }
        )
        proc: subprocess.Popen[str] | None = None
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if sys.platform == "win32":
            creationflags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        try:
            if subprocess.run is not _ORIG_SUBPROCESS_RUN:
                res = subprocess.run(
                    cmd,
                    cwd=str(cache_dir),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self._timeout,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    check=False,
                )
                rc = int(res.returncode)
                stdout_txt = res.stdout
                stderr_txt = res.stderr
            else:
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(cache_dir),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=creationflags,
                )
                stdout_txt, stderr_txt = proc.communicate(timeout=self._timeout)
                rc = int(proc.returncode)
        except subprocess.TimeoutExpired as exc:
            if proc is not None:
                if sys.platform == "win32":
                    with contextlib.suppress(Exception):
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                            capture_output=True,
                            check=False,
                            timeout=3,
                        )
                with contextlib.suppress(Exception):
                    proc.kill()
                with contextlib.suppress(Exception):
                    proc.communicate(timeout=2)
            raise RuntimeError(
                f"opencode planner timed out after {int(self._timeout)}s"
            ) from exc
        finally:
            if shot_path is not None:
                with contextlib.suppress(OSError):
                    shot_path.unlink()

        new_sid: str | None = session_id
        reasoning_parts: list[str] = []
        text_parts: list[str] = []
        error_parts: list[str] = []
        for raw_line in (stdout_txt or "").splitlines():
            line = raw_line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            sid = ev.get("sessionID")
            if isinstance(sid, str) and sid.strip():
                new_sid = sid.strip()
            ev_type = ev.get("type")
            raw_part = ev.get("part")
            part: dict[str, Any] = raw_part if isinstance(raw_part, dict) else {}
            if ev_type == "reasoning":
                txt = part.get("text")
                if isinstance(txt, str) and txt.strip():
                    reasoning_parts.append(txt.strip())
            elif ev_type == "text":
                txt = part.get("text")
                if isinstance(txt, str) and txt.strip():
                    text_parts.append(txt.strip())
            elif ev_type == "error":
                err_obj = ev.get("error") or part
                error_parts.append(str(err_obj))

        reasoning = "\n".join(reasoning_parts).strip()
        reply = "\n".join(text_parts).strip()
        err_msg = "; ".join(error_parts).strip() or (stderr_txt or "").strip()
        return rc, new_sid, reasoning, reply, err_msg

    def complete_turn(
        self,
        *,
        prompt: str,
        delta_prompt: str,
        jpeg_bytes: bytes | None,
        reset_session: bool = False,
    ) -> str:
        """Execute one stateful OpenCode CLI planner turn and retain `session_id`."""
        if reset_session:
            self._session_id = None
            self._last_reasoning = ""
        use_sid = self._session_id
        send_prompt = delta_prompt if (use_sid and delta_prompt.strip()) else prompt
        rc, new_sid, reasoning, reply, err_msg = self._run_once(
            prompt_text=send_prompt,
            jpeg_bytes=jpeg_bytes,
            session_id=use_sid,
        )
        # If resuming a session failed before emitting text, fall back cleanly once to a fresh one.
        if use_sid and (rc != 0 or not reply):
            self._session_id = None
            rc, new_sid, reasoning, reply, err_msg = self._run_once(
                prompt_text=prompt,
                jpeg_bytes=jpeg_bytes,
                session_id=None,
            )
        self._last_reasoning = reasoning
        if new_sid:
            self._session_id = new_sid
        if not reply and reasoning and "{" in reasoning and "}" in reasoning:
            reply = reasoning
        if rc != 0 and not reply:
            raise RuntimeError(f"opencode planner failed (rc={rc}): {err_msg or 'unknown error'}")
        if not reply:
            raise RuntimeError(
                f"opencode planner returned empty output: {err_msg or 'no text event'}"
            )
        return reply

    def __call__(self, messages: list[dict[str, Any]]) -> str:
        prompt_text, jpeg_bytes = _decode_data_url_jpeg(messages)
        return self.complete_turn(
            prompt=prompt_text,
            delta_prompt=prompt_text,
            jpeg_bytes=jpeg_bytes,
            reset_session=len(messages) <= 1 and self._session_id is None,
        )


def build_opencode_complete_fn(
    model: str,
    *,
    cli_path: Path | None = None,
    timeout: float = 90.0,
) -> OpenCodeSessionCompleter:
    """Create a stateful OpenCode CLI session completer for `ChatCompletionsPlanner`."""
    return OpenCodeSessionCompleter(model, cli_path=cli_path, timeout=timeout)


def build_complete_fn(
    provider: PlannerProvider, api_key: str, *, timeout: float = 90.0
) -> Callable[[list[dict[str, Any]]], str]:
    """Build a chat-completions callable for an OpenAI-compatible provider."""
    endpoint = normalize_chat_completions_url(provider.base_url)
    model_id, variant = parse_model_variant(provider.model, provider.name)
    effective_key = api_key.strip() or provider.default_api_key

    def complete(messages: list[dict[str, Any]]) -> str:
        import httpx

        headers: dict[str, str] = {"Content-Type": "application/json"}
        if effective_key:
            headers["Authorization"] = f"Bearer {effective_key}"
        payload: dict[str, Any] = {
            "model": model_id,
            "messages": messages,
            "max_tokens": 8192,
            "temperature": 0,
        }
        if variant is not None:
            payload["reasoning_effort"] = variant

        def _post(body: dict[str, Any]) -> httpx.Response:
            return httpx.post(endpoint, headers=headers, json=body, timeout=timeout)

        try:
            resp = _post(payload)
            if resp.status_code == 400:
                err_low = resp.text.lower()
                adapted = dict(payload)
                retry = False
                if "max_tokens" in err_low and "max_completion_tokens" in err_low:
                    adapted["max_completion_tokens"] = adapted.pop("max_tokens", 8192)
                    retry = True
                if "reasoning_effort" in err_low and "reasoning_effort" in adapted:
                    adapted.pop("reasoning_effort", None)
                    retry = True
                if retry:
                    resp = _post(adapted)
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
        if not isinstance(message, dict):
            return ""
        return _extract_message_text(message)

    return complete
