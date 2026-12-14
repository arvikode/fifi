"""Planner adapter: Gemini Computer Use actions become executable Fifi steps.

This is the bridge that lets the task loop run without Gemini Live.  The model
sees the current screen plus the task goal and evidence, and returns one
grounded action which the executor runs through the Fifi harness.
"""

from __future__ import annotations

import base64
import contextlib
import json
import re
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, is_dataclass, replace
from typing import Any, Protocol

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


class ComputerUsePlanner:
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
        self._provider = provider
        self._capture_fn = capture_fn
        self._context_fn = context_fn
        self._foreground_fn = foreground_fn
        self._foreground_title_fn = foreground_title_fn
        self._gmail_chat_active_fn = gmail_chat_active_fn
        self._target_browser = target_browser
        self._intent_confidence_threshold = intent_confidence_threshold
        self._on_trace = on_trace
        self._model_name = model_name or str(getattr(provider, "_model", "") or "")
        self._provider_name = provider_name
        self._task_id = "task"
        self._turn_index = 0
        self._history: list[ComputerUseResult] = []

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

    def decide(
        self,
        goal: str,
        evidence: list[StepEvidence],
        user_answer: str | None,
    ) -> PlannerDecision:
        """Ask the Computer Use model for the next grounded action."""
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
            target = self._explicitly_named_visible_option(
                goal,
                result.question or result.intent or "",
            )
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
        if result.is_complete and (
            not evidence
            or not evidence[-1].ok
            or evidence[-1].step.tool != "inspect_screen"
        ):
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
        if result.is_complete:
            recovery = self._gmail_chat_completion_recovery(goal)
            if recovery is not None:
                return recovery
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
        if (
            "chat" not in goal.lower()
            or "gmail" not in goal.lower()
        ):
            return None
        last_action = next(
            (item for item in reversed(evidence) if item.step.tool != "inspect_screen"),
            None,
        )
        if (
            last_action is None
            or last_action.step.tool != "click_screen"
            or " ".join(str(last_action.step.args.get("label") or "").lower().split())
            != "chat"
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

    def _to_step(self, result: ComputerUseResult) -> ActionStep | None:
        x = round((result.x_norm or 0.0) * 1000)
        y = round((result.y_norm or 0.0) * 1000)
        explicit_label = str(getattr(result, "target_label", "") or "").strip()
        label = (explicit_label or result.intent or "").strip()[:60]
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
            if explicit_label:
                args["label"] = explicit_label[:60]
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
        intent_confidence_threshold: float = 0.80,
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
            "Report intent_confidence from 0 to 100 and understood_intent on every action. "
            f"If confidence is below {round(intent_confidence_threshold * 100)}/100 or the goal "
            "has multiple plausible meanings, ask the user a concise clarification question "
            "and do not act."
        )
        return "\n".join(lines)


# ── OpenAI-compatible planner providers (NVIDIA / OpenRouter / OpenCode) ──────

_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)

_ACTION_PROMPT = (
    "Return exactly ONE JSON action and nothing else: "
    '{"action":"click|type|hotkey|scroll|drag|ask_user|done",'
    '"x":0-1000,"y":0-1000,"label":"","text":"","keys":"","direction":"up|down|left|right",'
    '"end_x":0-1000,"end_y":0-1000,"reason":"","question":"","options":[],'
    '"intent_confidence":0-100,"understood_intent":"","clarification_question":""}'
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


def parse_planner_reply(
    raw: str,
    *,
    goal: str = "",
    intent_confidence_threshold: float = 0.80,
) -> PlannerDecision:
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
    if action in {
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
    }:
        clarification = clarification_for_intent(
            confidence=data.get("intent_confidence"),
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
    target_label = str(data.get("label") or "").strip()[:60]
    if action in {"click", "left_click", "right_click"}:
        args: dict[str, object] = {"x": x, "y": y, "label": target_label or reason}
        if action == "right_click":
            args["button"] = "right"
        return PlannerDecision(
            "steps",
            steps=(ActionStep("click_screen", args, expect="click"),),
            summary=reason,
        )
    if action == "type":
        type_args: dict[str, object] = {
            "text": str(data.get("text") or ""),
            "press_enter": bool(data.get("press_enter", False)),
        }
        if target_label:
            type_args["label"] = target_label
        if data.get("x") is not None and data.get("y") is not None:
            type_args["x"] = x
            type_args["y"] = y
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
        intent_confidence_threshold: float = 0.80,
        on_trace: PlannerTraceSink | None = None,
        model_name: str = "",
        provider_name: str = "openai-compatible",
    ) -> None:
        self._complete_fn = complete_fn
        self._capture_fn = capture_fn
        self._context_fn = context_fn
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

    def decide(
        self,
        goal: str,
        evidence: list[StepEvidence],
        user_answer: str | None,
    ) -> PlannerDecision:
        """Ask the configured model for one next action."""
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
        )
        full_text = f"{prompt}\n{_ACTION_PROMPT}"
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
        sent_summary = (
            f"Goal: {compact_text(goal, 90)} | "
            f"evidence={len(evidence)} step(s) | "
            f"viewport={capture.width}x{capture.height}"
        )
        preview_payload = json.dumps(
            {
                "provider": self._provider_name,
                "model": self._model_name,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": full_text},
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
                sent_text=full_text,
                sent_payload_json=preview_payload,
                sent_images=(sent_img,),
                task_state=TaskState.PLANNING.value,
            )
        )
        t0 = time.monotonic()
        try:
            raw = self._complete_fn([{"role": "user", "content": content}])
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
                    sent_text=full_text,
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
        decision = parse_planner_reply(
            raw,
            goal=goal,
            intent_confidence_threshold=self._intent_confidence_threshold,
        )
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
                sent_text=full_text,
                sent_payload_json=preview_payload,
                sent_images=(sent_img,),
                thinking_short=compact_text(decision.summary or raw, 160),
                thinking_full=decision.summary or raw,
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
