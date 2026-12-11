"""3-tier intent router: CLI -> Desktop (CUA) -> Browser (Playwright) -> Computer Use.

Architecture:
    Gemini 4 Live (voice) → Intent Router → 3-tier execution:
        1. CLI tier: Headless system commands (no GUI)
        2. Desktop tier: Windows CUA/UIA for labeled desktop UI
        3. Browser tier: Playwright MCP for labeled web UI
        → Gemini Computer Use (Gemini 4 Hydrogen): Pixel-precise spatial actions

Models:
    - Voice: Gemini 4 Live (real-time audio)
    - Computer Use: Gemini 4 Hydrogen with Computer Use tool (browser/desktop/mobile)
    - Fallback: Claude 3.5 Sonnet Computer Use (if Gemini unavailable)
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fifi.tools.screen import ScreenSnapshot


class ExecutionTier(Enum):
    """Routing tier for action execution."""

    CLI = "cli"  # Headless system commands, no GUI needed
    DESKTOP = "desktop"  # Windows UIA/CUA for labeled desktop apps
    BROWSER = "browser"  # Playwright ARIA for web navigation
    COMPUTER_USE = "computer_use"  # Gemini/Claude Computer Use for spatial tasks


@dataclass(frozen=True, slots=True)
class RoutingDecision:
    """Router output: which tier + why + confidence."""

    tier: ExecutionTier
    reason: str
    confidence: float  # 0.0-1.0
    fallback_tier: ExecutionTier | None = None


# CLI-tier patterns (no GUI needed, pure system commands)
_CLI_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\b(what|current|show)\s+(time|date)\b", "System time query"),
    (r"\b(list|show)\s+(files|folders|directories)\b", "File system query"),
    (r"\b(search|find)\s+file", "File search"),
    (r"\b(copy|move|rename|delete)\s+file", "File operation"),
    (r"\b(start|stop|restart)\s+service\b", "Windows service control"),
    (r"\b(wifi|network|ip address|volume)\b", "System settings query"),
    (r"\bmemory usage\b", "System monitoring"),
)

# Desktop-tier patterns (labeled UIA elements: buttons, menus, text fields)
_DESKTOP_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\b(open|launch|start)\s+(notepad|calculator|paint|word|excel)\b", "Open desktop app"),
    (r"\b(close|exit|quit)\s+(notepad|calculator|word)\b", "Close desktop app"),
    (r"\b(type|write|enter)\s+.*\s+in(to)?\s+(notepad|calculator|field)\b", "Type into app"),
    (r"\b(click|press)\s+(button|menu|ok|cancel|save|file|edit)\b", "Click labeled button"),
    (r"\b(maximize|minimize|restore|snap)\s+window\b", "Window control"),
    (r"\bcalculator\s+.*\s+(plus|minus|times|divided|equals)\b", "Calculator math"),
    (r"\bopen\s+settings\b", "Windows Settings"),
)

# Browser-tier patterns (web navigation, labeled links/forms)
_BROWSER_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\b(go to|navigate to|open)\s+(youtube|gmail|github|google)\b", "Navigate to site"),
    (r"\bsearch\s+(youtube|google|github)\s+for\b", "Search within site"),
    (r"\bclick\s+(link|video|thumbnail|title|button)\b", "Click labeled web element"),
    (r"\b(compose|send|reply)\s+email\b", "Gmail interaction"),
    (r"\bfill\s+(form|field|to|subject|message)\b", "Form filling"),
    (r"\b(scroll|next page|previous page)\s+on\s+(youtube|website)\b", "Web scrolling"),
    (r"\bopen\s+.*\s+tab\b", "Tab management"),
    (r"\bswitch\s+to\s+.*\s+tab\b", "Tab switching"),
)

# Vision-tier patterns (spatial tasks requiring pixel-precise clicking)
_VISION_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\bdraw\s+(a|an|the)\s+\w+", "Drawing task"),
    (r"\b(paint|sketch|doodle)\b", "Visual creation"),
    (r"\b(drag|move)\s+(file|icon|window|this)\b", "Drag operation"),
    (r"\b(crop|resize|rotate)\s+(image|picture|photo)\b", "Image manipulation"),
    (r"\bclick\s+(the|this)\s+(icon|picture|image|red|blue)\b", "Unlabeled visual element"),
    (r"\bfind\s+(and\s+)?click\s+.*\s+(icon|button|that looks)\b", "Visual search + click"),
    (r"\bscroll\s+to\s+(the|that)\s+\w+", "Scroll to visual element"),
    (r"\bselect\s+.*\s+(area|region)\b", "Area selection"),
)

# Foreground app context (affects routing priority)
_BROWSER_PROCESSES: frozenset[str] = frozenset(
    {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe"}
)
_DESKTOP_GUI_APPS: frozenset[str] = frozenset(
    {
        "notepad.exe",
        "calculator.exe",
        "mspaint.exe",
        "winword.exe",
        "excel.exe",
        "code.exe",
        "explorer.exe",
    }
)


def route_intent(
    user_input: str,
    foreground_window: ScreenSnapshot | None = None,
    cua_elements_found: int = 0,
    aria_elements_found: int = 0,
) -> RoutingDecision:
    """
    Route user intent to the optimal execution tier.

    Args:
        user_input: Transcribed user command.
        foreground_window: Active window info (title, process).
        cua_elements_found: Count of UIA elements in current context (0 = unlabeled UI).
        aria_elements_found: Count of ARIA nodes in current browser page.

    Returns:
        RoutingDecision with tier, reason, confidence, and optional fallback.
    """
    lower_input = user_input.lower().strip()

    # Tier 1: CLI (headless) - highest priority if matched
    for pattern, reason in _CLI_PATTERNS:
        if re.search(pattern, lower_input, re.IGNORECASE):
            return RoutingDecision(
                tier=ExecutionTier.CLI,
                reason=reason,
                confidence=0.95,
                fallback_tier=None,  # CLI tasks don't need fallback
            )

    # Context awareness: foreground app biases tier selection
    in_browser = (
        foreground_window is not None
        and foreground_window.foreground_process.lower() in _BROWSER_PROCESSES
    )
    in_desktop_app = (
        foreground_window is not None
        and foreground_window.foreground_process.lower() in _DESKTOP_GUI_APPS
    )

    # Tier 2: Desktop (labeled desktop UI) — checked BEFORE vision so that
    # app-launch commands like "open Paint" use CUA reliably instead of
    # being captured by the broad vision pattern `\b(paint|sketch|doodle)\b`.
    for pattern, reason in _DESKTOP_PATTERNS:
        if re.search(pattern, lower_input, re.IGNORECASE):
            # Boost confidence if desktop app is active and CUA elements exist
            confidence = 0.85 if (in_desktop_app and cua_elements_found > 0) else 0.70
            return RoutingDecision(
                tier=ExecutionTier.DESKTOP,
                reason=reason,
                confidence=confidence,
                fallback_tier=ExecutionTier.COMPUTER_USE if cua_elements_found < 3 else None,
            )

    # Tier 3: Browser (labeled web UI)
    for pattern, reason in _BROWSER_PATTERNS:
        if re.search(pattern, lower_input, re.IGNORECASE):
            # Boost confidence if browser is active and ARIA elements exist
            confidence = 0.90 if (in_browser and aria_elements_found > 0) else 0.75
            return RoutingDecision(
                tier=ExecutionTier.BROWSER,
                reason=reason,
                confidence=confidence,
                fallback_tier=ExecutionTier.COMPUTER_USE if aria_elements_found == 0 else None,
            )

    # Tier 4: Computer Use (spatial/unlabeled) — checked last so labeled UI
    # tiers get first dibs. Only spatial tasks like "draw a circle" land here.
    for pattern, reason in _VISION_PATTERNS:
        if re.search(pattern, lower_input, re.IGNORECASE):
            # High confidence if no labeled elements found
            confidence = 0.90 if (cua_elements_found == 0 and aria_elements_found == 0) else 0.75
            # Fallback to Desktop/Browser if computer use fails
            fallback = ExecutionTier.DESKTOP if in_desktop_app else ExecutionTier.BROWSER
            return RoutingDecision(
                tier=ExecutionTier.COMPUTER_USE,
                reason=reason,
                confidence=confidence,
                fallback_tier=fallback,
            )

    # Context-based fallback for ambiguous commands
    if in_browser and aria_elements_found > 5:
        return RoutingDecision(
            tier=ExecutionTier.BROWSER,
            reason="Browser is active with ARIA elements",
            confidence=0.60,
            fallback_tier=ExecutionTier.COMPUTER_USE,
        )

    if in_desktop_app and cua_elements_found > 3:
        return RoutingDecision(
            tier=ExecutionTier.DESKTOP,
            reason="Desktop app is active with UIA elements",
            confidence=0.60,
            fallback_tier=ExecutionTier.COMPUTER_USE,
        )

    # Default: Computer Use tier (most flexible, works everywhere)
    return RoutingDecision(
        tier=ExecutionTier.COMPUTER_USE,
        reason="No specific tier matched, using Gemini Computer Use for spatial actions",
        confidence=0.50,
        fallback_tier=None,
    )
