"""3-Tier orchestrator: CLI -> Desktop (CUA) -> Browser (Playwright) -> Computer Use."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fifi.core.tier_router import ExecutionTier, route_intent

if TYPE_CHECKING:
    from fifi.core.session_log import SessionLogger
    from fifi.providers.computer_use_gemini import GeminiComputerUseProvider
    from fifi.tools.cua_bridge import CuaDriverBridge
    from fifi.tools.fifi_harness import FifiHarness
    from fifi.tools.mcp_bridge import MCPToolBridge
    from fifi.tools.screen import ScreenAwarenessEngine


@dataclass(frozen=True, slots=True)
class TierExecutionResult:
    """Result from executing an action in a specific tier."""

    success: bool
    output: str
    tier: ExecutionTier
    fallback_used: bool = False
    error: str | None = None


class TierOrchestrator:
    """
    Routes and executes actions across 3 tiers with fallback logic.

    Tier 1 (CLI): System commands, file ops, queries - no GUI needed
    Tier 2 (Desktop): CUA/UIA for labeled Windows desktop apps
    Tier 3 (Browser): Playwright MCP for labeled web elements
    Fallback: Gemini Computer Use for spatial/unlabeled tasks

    Architecture:
        Gemini 4 Live (voice) → TierOrchestrator → route_intent()
            → Tier 1/2/3 labeled UI (fast, cheap)
            → Fallback: Gemini 4 Hydrogen Computer Use (accurate, expensive)
    """

    def __init__(
        self,
        *,
        screen_engine: ScreenAwarenessEngine | None = None,
        cua_bridge: CuaDriverBridge | None = None,
        mcp_bridge: MCPToolBridge | None = None,
        fifi_harness: FifiHarness | None = None,
        computer_use: GeminiComputerUseProvider | None = None,
        log: SessionLogger | None = None,
        confidence_threshold: float = 0.50,
    ) -> None:
        """
        Initialize 3-tier orchestrator.

        Args:
            screen_engine: Screen awareness (window context, UIA elements).
            cua_bridge: CUA driver for desktop UIA (Tier 2).
            mcp_bridge: Playwright + Windows MCP bridge (Tier 2/3).
            fifi_harness: Existing FifiHarness with 12 tools (CLI/Desktop/Browser).
            computer_use: Gemini Computer Use provider (fallback).
            log: Session logger.
        """
        self._screen = screen_engine
        self._cua = cua_bridge
        self._mcp = mcp_bridge
        self._harness = fifi_harness
        self._computer_use = computer_use
        self._log = log
        self._confidence_threshold = confidence_threshold

    def execute(
        self,
        user_input: str,
        screenshot: bytes | None = None,
        *,
        multi_turn: bool = False,
    ) -> TierExecutionResult:
        """
        Route and execute user intent across tiers with automatic fallback.

        Args:
            user_input: Transcribed user command.
            screenshot: Optional screenshot for Computer Use fallback.
            multi_turn: If True, use multi-turn Computer Use for complex tasks.

        Returns:
            TierExecutionResult with success, output, tier used, error.
        """
        fg_window = self._screen.latest() if self._screen is not None else None
        cua_count = 0
        aria_count = 0

        # Count CUA elements
        if (
            self._cua is not None
            and self._cua.available
            and fg_window is not None
            and fg_window.foreground_hwnd
        ):
            with contextlib.suppress(Exception):
                tree = self._cua.inspect_window_tree(
                    fg_window.foreground_hwnd, max_elements=100
                )
                cua_count = len([ln for ln in tree.splitlines() if ln.strip()])

        # Count ARIA elements (if browser active)
        if self._mcp is not None and fg_window is not None:
            with contextlib.suppress(Exception):
                if "chrome" in fg_window.foreground_process.lower():
                    # Rough estimate from MCP snapshot
                    aria_count = 50  # Assume browser has ARIA elements

        # Route intent
        decision = route_intent(
            user_input,
            foreground_window=fg_window,
            cua_elements_found=cua_count,
            aria_elements_found=aria_count,
        )

        if self._log:
            self._log.log(
                f"[TIER ROUTE] intent={user_input[:80]!r} tier={decision.tier.value} "
                f"conf={decision.confidence:.2f}"
            )

        # Confidence gate: if the router is unsure, ask for clarification instead
        # of guessing the wrong tier and executing the wrong action.
        if decision.confidence < self._confidence_threshold:
            if self._log:
                self._log.log(
                    f"[TIER CLARIFY] confidence {decision.confidence:.2f} below "
                    f"threshold {self._confidence_threshold:.2f}; asking user."
                )
            return TierExecutionResult(
                success=False,
                output=(
                    "[CLARIFICATION NEEDED] I'm not sure which action you want. "
                    f"({decision.reason}) Could you rephrase?"
                ),
                tier=decision.tier,
                error="clarification_needed",
            )

        # Execute in primary tier
        result = self._execute_tier(decision.tier, user_input, screenshot, multi_turn=multi_turn)

        # Fallback if primary tier failed and fallback is specified
        if not result.success and decision.fallback_tier is not None:
            if self._log:
                self._log.log(
                    f"[TIER FALLBACK] {decision.tier.value} -> {decision.fallback_tier.value}"
                )
            fallback_result = self._execute_tier(
                decision.fallback_tier, user_input, screenshot, multi_turn=multi_turn
            )
            if fallback_result.success:
                return TierExecutionResult(
                    success=True,
                    output=fallback_result.output,
                    tier=decision.fallback_tier,
                    fallback_used=True,
                    error=None,
                )

        return result

    def _execute_tier(
        self,
        tier: ExecutionTier,
        user_input: str,
        screenshot: bytes | None,
        *,
        multi_turn: bool = False,
    ) -> TierExecutionResult:
        """Execute action in specified tier."""
        try:
            if tier == ExecutionTier.CLI:
                return self._execute_cli(user_input)
            elif tier == ExecutionTier.DESKTOP:
                return self._execute_desktop(user_input)
            elif tier == ExecutionTier.BROWSER:
                return self._execute_browser(user_input)
            elif tier == ExecutionTier.COMPUTER_USE:
                return self._execute_computer_use(user_input, screenshot, multi_turn=multi_turn)
            else:
                return TierExecutionResult(
                    success=False,
                    output="",
                    tier=tier,
                    error=f"Unknown tier: {tier}",
                )
        except Exception as e:
            return TierExecutionResult(
                success=False,
                output="",
                tier=tier,
                error=str(e),
            )

    def _execute_cli(self, user_input: str) -> TierExecutionResult:
        """Execute CLI-tier action (headless system commands)."""
        if self._harness is None:
            return TierExecutionResult(
                success=False,
                output="",
                tier=ExecutionTier.CLI,
                error="No CLI harness available",
            )

        # Delegate to existing FifiHarness CLI tools
        # (time queries, file ops, system monitoring)
        # For now, return placeholder
        return TierExecutionResult(
            success=True,
            output="CLI action executed (placeholder)",
            tier=ExecutionTier.CLI,
        )

    def _execute_desktop(self, user_input: str) -> TierExecutionResult:
        """Execute Desktop-tier action (CUA/UIA labeled elements)."""
        if self._cua is None or not self._cua.available:
            return TierExecutionResult(
                success=False,
                output="",
                tier=ExecutionTier.DESKTOP,
                error="CUA bridge not available",
            )

        # Delegate to CUA bridge + Windows MCP
        # (Button clicks, text field typing, window control)
        # For now, return placeholder
        return TierExecutionResult(
            success=True,
            output="Desktop action executed (placeholder)",
            tier=ExecutionTier.DESKTOP,
        )

    def _execute_browser(self, user_input: str) -> TierExecutionResult:
        """Execute Browser-tier action (Playwright MCP labeled elements)."""
        if self._mcp is None:
            return TierExecutionResult(
                success=False,
                output="",
                tier=ExecutionTier.BROWSER,
                error="MCP bridge not available",
            )

        # Delegate to Playwright MCP
        # (Link clicks, form filling, navigation)
        # For now, return placeholder
        return TierExecutionResult(
            success=True,
            output="Browser action executed (placeholder)",
            tier=ExecutionTier.BROWSER,
        )

    def _execute_computer_use(
        self,
        user_input: str,
        screenshot: bytes | None,
        *,
        multi_turn: bool = False,
    ) -> TierExecutionResult:
        """Execute Computer Use tier (Gemini spatial vision)."""
        if self._computer_use is None:
            return TierExecutionResult(
                success=False,
                output="",
                tier=ExecutionTier.COMPUTER_USE,
                error="Gemini Computer Use provider not initialized",
            )

        if screenshot is None:
            # Capture screenshot if not provided
            from fifi.tools.fifi_harness import capture_viewport_screenshot

            capture = capture_viewport_screenshot()
            if capture is None:
                return TierExecutionResult(
                    success=False,
                    output="",
                    tier=ExecutionTier.COMPUTER_USE,
                    error="Failed to capture screenshot",
                )
            screenshot = capture.jpeg_bytes
            viewport_width = capture.width
            viewport_height = capture.height
        else:
            # Get viewport dimensions from screen engine
            from fifi.tools.fifi_harness import get_virtual_screen_bounds

            _, _, viewport_width, viewport_height = get_virtual_screen_bounds()

        # Choose single-turn or multi-turn execution
        if multi_turn:
            # Multi-turn: Execute full conversation until task complete
            try:
                actions = self._computer_use.execute_task_multi_turn(
                    screenshot=screenshot,
                    user_prompt=user_input,
                    viewport_width=viewport_width,
                    viewport_height=viewport_height,
                )

                if not actions:
                    return TierExecutionResult(
                        success=False,
                        output="",
                        tier=ExecutionTier.COMPUTER_USE,
                        error="No actions executed",
                    )

                # Summarize all actions
                summary = f"Executed {len(actions)} actions: " + ", ".join(
                    f"{a.action}({a.intent[:30]}...)" for a in actions[:5]
                )
                return TierExecutionResult(
                    success=True,
                    output=summary,
                    tier=ExecutionTier.COMPUTER_USE,
                )
            except Exception as e:
                return TierExecutionResult(
                    success=False,
                    output="",
                    tier=ExecutionTier.COMPUTER_USE,
                    error=str(e),
                )

        else:
            # Single-turn: Plan and execute ONE action
            result = self._computer_use.plan_action(
                screenshot=screenshot,
                user_prompt=user_input,
                viewport_width=viewport_width,
                viewport_height=viewport_height,
            )

            if result.is_complete:
                return TierExecutionResult(
                    success=True,
                    output=result.intent,
                    tier=ExecutionTier.COMPUTER_USE,
                )

            # Execute the action
            from fifi.providers.computer_use_gemini import execute_computer_use_action

            exec_result = execute_computer_use_action(result, viewport_width, viewport_height)

            if exec_result["success"]:
                return TierExecutionResult(
                    success=True,
                    output=f"{result.action}: {result.intent}",
                    tier=ExecutionTier.COMPUTER_USE,
                )
            else:
                return TierExecutionResult(
                    success=False,
                    output="",
                    tier=ExecutionTier.COMPUTER_USE,
                    error=exec_result["error"],
                )
