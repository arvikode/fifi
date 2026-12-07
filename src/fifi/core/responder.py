"""Personalized, model-independent responder with action fast-paths, tools, & two-tier memory."""

from __future__ import annotations

import contextlib
import json
import platform
import queue
import re
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from urllib.parse import quote_plus

import httpx

from fifi.core.improvement import ImprovementEntry, ImprovementStore
from fifi.core.memory import MemoryOutcome, UserMemoryStore
from fifi.core.notes import NoteManager
from fifi.core.skills import SkillKnowledgeStore
from fifi.providers.base import ChatMessage, LLMProvider, LLMResponse, ToolDefinition
from fifi.tools.apps import close_desktop_app, open_desktop_app
from fifi.tools.browser import BrowserController
from fifi.tools.desktop_harness import (
    click_desktop_control,
    close_window_by_hwnd,
    control_desktop_window,
    focus_window_reliable,
    list_matching_windows,
    read_notepad_text,
    send_desktop_hotkey,
    tokenize_calculator_steps,
    write_notepad_text,
)
from fifi.tools.mcp_bridge import (
    MCPToolBridge,
    match_playwright_page_item,
    parse_playwright_snapshot,
)
from fifi.tools.screen import ScreenAwarenessEngine, parse_ordinal_word, read_hwnd_uia_elements
from fifi.tools.web_research import web_research

_TIME_QUERY_RE = re.compile(
    r"\b(?:what(?:'s| is)?(?: the)?(?: current)? time|tell me the time|time right now)\b",
    re.IGNORECASE,
)
_DATE_QUERY_RE = re.compile(
    r"\b(?:what(?:'s| is)?(?: the)?(?: today'?s)? date|what(?:'s| is) the date today|"
    r"what date is it|what day(?: of the week)? is (?:it|today)|today'?s date)\b",
    re.IGNORECASE,
)
_GREETING_RE = re.compile(
    r"^(?:(?:hi|hey|hello|yo|hiya|good morning|good afternoon|good evening|howdy)"
    r"(?:[\s,]+(?:there|fifi))?|(?:hey|hi|ok|okay)?[\s,]*fifi|"
    r"how are you(?: doing)?|how(?:'s| is) it going|what(?:'s| is) up)[.!?]*$",
    re.IGNORECASE,
)
_CAPABILITIES_RE = re.compile(
    r"^(?:(?:so\s+)?(?:what can you do|what do you do|what are your capabilities|"
    r"what are you able to do|how can you help(?:\s+me)?|who are you))"
    r"(?:[\s,]+fifi)?[.!?]*$",
    re.IGNORECASE,
)
_REMEMBER_CMD_RE = re.compile(
    r"^(?:please\s+)?remember\s+(?:that\s+)?(.+)$",
    re.IGNORECASE,
)
_FORGET_CMD_RE = re.compile(
    r"^(?:please\s+)?forget\s+(?:about\s+|that\s+)?(.+)$",
    re.IGNORECASE,
)
_WHAT_REMEMBER_RE = re.compile(
    r"\b(?:what do you (?:remember|know) about me|my preferences|what are my settings)\b",
    re.IGNORECASE,
)
_RULE_CUE_RE = re.compile(
    r"^(?:please\s+)?(?:from now on|always|never|don't ever|do not ever|stop)\b[\s,]*(.+)$",
    re.IGNORECASE,
)
_PREF_BROWSER_RE = re.compile(
    r"\b(?:i prefer|my (?:default|favorite) browser is|i switched to|always use)\s+"
    r"(chrome|google chrome|edge|microsoft edge|firefox|brave)\b",
    re.IGNORECASE,
)
_PREF_EDITOR_RE = re.compile(
    r"\b(?:i prefer|my (?:default|favorite) editor is|always use)\s+"
    r"(vs code|vscode|antigravity|cursor|notepad\+\+|notepad)\b",
    re.IGNORECASE,
)
_PREF_STYLE_RE = re.compile(
    r"\b(?:keep (?:your )?(?:answers|replies|responses)\s+(short|brief|concise|detailed)|"
    r"i prefer\s+(short|brief|concise|detailed)\s+(?:answers|replies|responses))\b",
    re.IGNORECASE,
)
_APPROVE_RE = re.compile(
    r"^(?:yes|yeah|yep|yup|sure|ok|okay|please do|save it|go ahead|approve|confirm|do it)"
    r"(?:[\s,]+(?:please do|please|save it|go ahead|do it|confirm))*[.!]*$",
    re.IGNORECASE,
)
_REJECT_RE = re.compile(
    r"^(?:no|nope|nah|don't|do not|cancel|skip|never mind|just this once)"
    r"(?:[\s,]+(?:don't|do not|cancel|skip|it|save it|thanks|thank you))*[.!]*$",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")

_POLITE_PREFIX_RE = re.compile(
    r"^(?:(?:ok|okay|alright|so|well|now|hey|hi|please)[\s,]+)*"
    r"(?:can you|could you|would you|will you|please)[\s,]+",
    re.IGNORECASE,
)
_ACTION_FILLER_TAIL_RE = re.compile(
    r"(?:\s+(?:for me|please|right now|now|right away|real quick|quickly|"
    r"actually|instead|then|too|also|as well|"
    r"in chrome|in edge|in browser|in the browser|on the browser|on chrome|on the screen))+[.!?]*$",
    re.IGNORECASE,
)
_LEADING_ARTICLE_RE = re.compile(r"^(?:the|my|a|an)\s+", re.IGNORECASE)
_NEW_WINDOW_RE = re.compile(
    r"^(?:open|launch|start)\s+(?:a\s+)?new\s+(?:chrome\s+|edge\s+)?(?:browser\s+)?window\b",
    re.IGNORECASE,
)
_NEW_TAB_RE = re.compile(
    r"^(?:open|start)\s+(?:a\s+)?new\s+tab\b",
    re.IGNORECASE,
)
_PLAY_RESULT_RE = re.compile(
    r"^(?:play|open|select|watch)\s+(?:on\s+)?(?:the\s+|that\s+)?"
    r"(first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th|sixth|6th|seventh|7th|"
    r"eighth|8th|ninth|9th|tenth|10th)\s+"
    r"(?:(?:youtube|top|suggested|next)\s+)?"
    r"(?:song|video|track|tile|card|clip|thumbnail|result|link|item|one)\b[.!?]*$|"
    r"^(?:play|open|select|watch)\s+(?:that one|this one|it|that|this|"
    r"(?:the\s+|that\s+)(?:first|second|third|fourth|fifth|1st|2nd|3rd|4th|5th))[.!?]*$",
    re.IGNORECASE,
)
_NAMED_PLAY_RE = re.compile(
    r"^(?:click\s+)?(?:play|select|open|watch)\s+(?:the\s+|that\s+)?"
    r"(?:(?:first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th|sixth|6th|"
    r"seventh|7th|eighth|8th|ninth|9th|tenth|10th)\s+)?"
    r"(?:(?:youtube|top|suggested|next)\s+)?"
    r"(?:song|video|track|tile|card|clip|result|link|item|one)"
    r"(?:\s+(?:that has|that says|saying|called|named|about|with|titled|from|by|"
    r"featuring|starring|having))?\s+(.+?)[.!?]*$|"
    r"^(?:click\s+)?(?:play|watch)\s+(.+?)[.!?]*$",
    re.IGNORECASE,
)
_PLAY_QUOTED_TILE_RE = re.compile(
    r"^(?:.*\b)?there(?:'s| is)\s+(?:a\s+|an\s+)?(?:tile|title|video|song|card|item)\s+"
    r"(?:that\s+|which\s+)?(?:says|called|named|titled)[\s,:]+(.+?)"
    r"(?:[,\s]+(?:please\s+)?(?:play|open|click|select)\s+"
    r"(?:that|this|the|it).*)?[.!?]*$",
    re.IGNORECASE,
)
_DISMISS_POPUP_RE = re.compile(
    r"^(?:close|hide|dismiss|remove|clear|cancel)\s+(?:the\s+|that\s+|this\s+)?"
    r"(?:re\s*-?\s*store\s+pages?|store\s+pages?|3\s+store\s+pages?|rest\s+of\s+pages?|"
    r"pop\s*-?\s*up|dialog|banner|bubble|notification)\b.*$",
    re.IGNORECASE,
)
_VOICE_ENROLL_RE = re.compile(
    r"^(?:learn|enroll|remember)\s+my\s+voice[.!?]*$",
    re.IGNORECASE,
)
_VOICE_RESET_RE = re.compile(
    r"^(?:reset|forget|clear|re-learn|relearn)\s+my\s+voice[.!?]*$",
    re.IGNORECASE,
)
_SWITCH_TAB_RE = re.compile(
    r"^(?:switch|go|move)(?:\s+to)?\s+(?:the\s+)?(.+?)\s+tab\b.*$|"
    r"^(next|previous|prev)\s+tab\b.*$",
    re.IGNORECASE,
)
_CLOSE_TAB_RE = re.compile(
    r"^close\s+(?:this\s+|the\s+|current\s+)?tab\b.*$",
    re.IGNORECASE,
)
_SKIP_AD_RE = re.compile(
    r"^(?:please\s+)?(?:(?:press|click|hit|tap)\s+(?:on\s+)?(?:the\s+)?)?"
    r"skip(?:\s+(?:the\s+|this\s+)?ads?)?"
    r"(?:\s+(?:button|now|when\s+it\s+pops?\s+up|if\s+it\s+pops?\s+up))?[.!?]*$",
    re.IGNORECASE,
)
_SWITCH_APP_RE = re.compile(
    r"^(?:switch|go\s+back|move\s+back|come\s+back|back|return|focus|bring\s+up|pull\s+up)\s+"
    r"(?:to\s+)?(?:the\s+|my\s+)?(.+?)(?:\s+(?:window|app))?[.!?]*$|"
    r"^(?:bring|put|show)\s+(?:the\s+|my\s+)?(.+?)\s+"
    r"(?:back\s+)?(?:into\s+view|interview|to\s+(?:the\s+)?front|forward|up|in\s+front)"
    r"[.!?]*$|"
    r"^show\s+(?:me\s+)?(?:the\s+|my\s+)?(.+?)\s+window[.!?]*$|"
    r"^(?:switch|change)\s+(browser|window|app)[.!?]*$",
    re.IGNORECASE,
)
_OPEN_COUNT_RE = re.compile(
    r"^(?:(?:is|are)\s+there\s+(?:one\s+more|another|any\s+other|more\s+than\s+one|two|multiple)"
    r"\s+|how\s+many\s+)(.+?)(?:\s+(?:windows?|apps?|instances?))?"
    r"(?:\s+(?:open|running)(?:\s+right\s+now)?)?[.?]*$",
    re.IGNORECASE,
)
_NOTES_STOP_RE = re.compile(
    r"^(?:stop|pause|finish|exit|end|cancel|quit|done\s+(?:with)?)\s+"
    r"(?:taking\s+)?(?:the\s+|my\s+)?(?:notes?|nodes?|note\s+taking|ideation)[.!?]*$",
    re.IGNORECASE,
)
_EXPLICIT_NOTES_INTENT_RE = re.compile(
    r"\b(?:note|notes|node|nodes|notepad|ideat\w*|jot|bullet|pointer)\b",
    re.IGNORECASE,
)
_NOTES_COMPLAINT_OR_ABORT_RE = re.compile(
    r"\b(?:did not ask|didn't ask|never asked|not ask|"
    r"why (?:do|did) you (?:have|open|go into|start|take)|"
    r"spin up|don't open|do not open|didn't tell you|did not tell you)\b",
    re.IGNORECASE,
)
_NOTES_NEW_RE = re.compile(
    r"^(?:start|take|open)\s+(?:a\s+)?(?:new|fresh)\s+(?:notes?|notepad\s+notes?)"
    r"(?:\s+((?:about|on|for|regarding)\s+.+?))?[.!?]*$",
    re.IGNORECASE,
)
_NOTES_REORG_RE = re.compile(
    r"^(?:reorganize|rearrange|organize|tidy(?:\s+up)?|clean(?:\s+up)?|review|check)"
    r"\s+(?:my\s+|the\s+)?notes?(?:\s+(?:for\s+readability|and\s+rearrange))?[.!?]*$",
    re.IGNORECASE,
)
_NOTES_START_RE = re.compile(
    r"^(?:(?:open\s+notepad\s+and\s+)?(?:start\s+)?take\s+notes?"
    r"|resume\s+(?:my\s+)?notes?|back\s+to\s+(?:my\s+)?notes?"
    r"|take\s+(?:a\s+)?note|add\s+(?:this\s+)?to\s+(?:my\s+)?notes?"
    r"|add\s+(?:a\s+)?note(?:\s+to\s+(?:my\s+)?notes?)?"
    r"|note\s+this\s+down|write\s+this\s+in\s+(?:my\s+)?notes?)"
    r"(?:\s+(?:again|in\s+notepad))?(?:[\s,:-]+(.+?))?[.!?]*$",
    re.IGNORECASE,
)
_NOTE_POINTER_REF_RE = re.compile(
    r"\b(?:point|pointer|bullet|item|section|first|second|third|fourth|fifth|1st|2nd|3rd)\b",
    re.IGNORECASE,
)
_QUESTION_LIKE_RE = re.compile(
    r"^(?:what|who|when|where|why|how|is|are|do|does|did|can|could|would|should|tell me|explain)\b",
    re.IGNORECASE,
)


_CANNED_TAIL_RE = re.compile(
    r"(?:^|\s+)(?:"
    r"how (?:else )?(?:can|may) i (?:help|assist)(?: you)?[^.?!]*\??|"
    r"(?:is there )?(?:anything|something) (?:"
    r"(?:else )?(?:i can|you(?:'d| would)?\s+(?:like|need)(?: me to)?|to)\s+(?:help|assist|do)"
    r"|specific you(?:'d| would)?\s+like\s+me\s+to\s+do"
    r")[^.?!]*\??|"
    r"let me know if (?:you need|there(?:'s| is)) (?:anything else|more help)[^.?!]*[.!]?|"
    r"what would you like (?:me )?to do(?: today| next| now)?\??"
    r")\s*$",
    re.IGNORECASE,
)

_EXPLICIT_MEMORY_CUE_RE = re.compile(
    r"\b(?:remember|prefer|preference|favorite|favourite|default|"
    r"from now on|always|never|call me|my name|save that|keep my|forget)\b",
    re.IGNORECASE,
)

_OPEN_CALC_MATH_RE = re.compile(
    r"^(?:open|launch|start)\s+(?:the\s+)?(?:calculator|calc)(?:\s+app)?"
    r"\s+(?:and\s+)?(?:(?:do|calculate|compute|solve|type|enter|press)\s+|"
    r"(?:to|two)\s+(?=\d|one|two|three|four|five|six|seven|eight|nine|ten|zero))?"
    r"(.+?)[.!?]*$|"
    r"^(?:calculate|compute|solve|press|enter)\s+(.+?)"
    r"(?:\s+(?:in|on|using)\s+(?:the\s+)?calculator)?[.!?]*$|"
    r"^do\s+(?:the\s+)?(?:calculation\s+(?:of\s+)?)?(.+?)\s+(?:in|on|with)\s+(?:the\s+)?calculator[.!?]*$",
    re.IGNORECASE,
)

_OPEN_APP_TYPE_RE = re.compile(
    r"^(?:open|launch|start)\s+(notepad)\s+(?:and\s+)?(?:type|write)\s+(.+?)[.!?]*$",
    re.IGNORECASE,
)

_MATH_WORDS: dict[str, str] = {
    "zero": "0",
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
    "ten": "10",
    "eleven": "11",
    "twelve": "12",
    "thirteen": "13",
    "fourteen": "14",
    "fifteen": "15",
    "sixteen": "16",
    "seventeen": "17",
    "eighteen": "18",
    "nineteen": "19",
    "twenty": "20",
    "thirty": "30",
    "forty": "40",
    "fifty": "50",
    "sixty": "60",
    "seventy": "70",
    "eighty": "80",
    "ninety": "90",
    "hundred": "100",
    "plus": "+",
    "add": "+",
    "minus": "-",
    "subtract": "-",
    "less": "-",
    "times": "*",
    "multiply": "*",
    "multiplication": "*",
    "multiplied": "*",
    "into": "*",
    "x": "*",
    "divide": "/",
    "divided": "/",
    "over": "/",
    "point": ".",
    "dot": ".",
}


def _parse_single_math_number(phrase: str) -> str | None:
    """Convert a short spoken number phrase like 'twenty five' or '4.5' into numeric text."""
    tokens = re.findall(r"\d+\.\d+|\d+|point|dot|[a-z]+", phrase.lower())
    out: list[str] = []
    for tok in tokens:
        if re.fullmatch(r"\d+(?:\.\d+)?", tok):
            out.append(tok)
        elif tok in _MATH_WORDS and _MATH_WORDS[tok] not in {"+", "-", "*", "/"}:
            mapped = _MATH_WORDS[tok]
            if (
                out
                and out[-1].isdigit()
                and mapped.isdigit()
                and int(out[-1]) in {20, 30, 40, 50, 60, 70, 80, 90}
                and int(mapped) < 10
            ):
                out[-1] = str(int(out[-1]) + int(mapped))
            elif mapped == "." and out and "." not in out[-1]:
                out[-1] = out[-1] + "."
            else:
                out.append(mapped)
        elif tok in {"the", "of", "number"}:
            continue
        else:
            return None
    val = "".join(out)
    return val if re.fullmatch(r"\d+(?:\.\d+)?", val) else None


def _rewrite_math_phrases(cleaned: str) -> str:
    """Normalize spoken unary/scientific phrases (`square root of four`) to tokens (`sqrt(4)`)."""
    out = cleaned

    def _repl_unary(fn: str) -> Callable[[re.Match[str]], str]:
        def _inner(match: re.Match[str]) -> str:
            raw_arg = match.group(1).strip()
            num = _parse_single_math_number(raw_arg)
            if num is None:
                return match.group(0)
            return f" {fn}({num}) "

        return _inner

    out = re.sub(
        r"\b(?:the\s+)?(?:square\s+root|sq\s*root|under\s+root|sqrt)"
        r"(?:\s+of)?\s+([a-z0-9.\s]+?)(?=\s*(?:\b(?:plus|minus|times|divided|over|multiplied)\b|"
        r"[+\-*/]|$))",
        _repl_unary("sqrt"),
        out,
    )
    out = re.sub(
        r"\b(?:the\s+)?(?:cube\s+root|cbrt)(?:\s+of)?\s+([a-z0-9.\s]+?)"
        r"(?=\s*(?:\b(?:plus|minus|times|divided|over|multiplied)\b|[+\-*/]|$))",
        _repl_unary("cbrt"),
        out,
    )
    out = re.sub(
        r"\b([a-z0-9.\s]+?)\s+squared\b",
        _repl_unary("sq"),
        out,
    )
    out = re.sub(
        r"\b(?:the\s+)?square\s+of\s+([a-z0-9.\s]+?)"
        r"(?=\s*(?:\b(?:plus|minus|times|divided|over|multiplied)\b|[+\-*/]|$))",
        _repl_unary("sq"),
        out,
    )

    def _repl_power(match: re.Match[str]) -> str:
        base = _parse_single_math_number(match.group(1).strip())
        exp = _parse_single_math_number(match.group(2).strip())
        if base is None or exp is None:
            return match.group(0)
        return f" {base} ^ {exp} "

    out = re.sub(
        r"\b([a-z0-9.\s]+?)\s+(?:to\s+the\s+power\s+of|raised\s+to(?:\s+the\s+power\s+of)?|"
        r"power)\s+([a-z0-9.\s]+?)"
        r"(?=\s*(?:\b(?:plus|minus|times|divided|over|multiplied)\b|[+\-*/]|$))",
        _repl_power,
        out,
    )
    return out


def _extract_math_sequence(raw: str) -> list[str]:
    """Normalize spoken math text into ordered operator, number, and function tokens."""
    # Ignore echoed answers after "equals" and trailing app qualifiers like "in the calculator app".
    truncated = re.sub(r"\bequals?\b.*$", " ", raw.lower())
    truncated = re.sub(
        r"\b(?:in|on|using|with)\s+(?:the\s+)?calculator(?:\s+app)?\b",
        " ",
        truncated,
    )
    cleaned = re.sub(
        r"\b(?:the\s+calculation\s+of|calculation\s+of|calculate|what\s+is)\b",
        " ",
        truncated,
    )
    cleaned = _rewrite_math_phrases(cleaned).replace("√", " sqrt ")
    tokens = re.findall(
        r"\d+\.\d+|\d+|sqrt|cbrt|sq|sin|cos|tan|log|ln|pi|[+\-*/^%()]|(?:[a-z]+)",
        cleaned,
    )
    seq: list[str] = []
    direct_tokens = {
        "+",
        "-",
        "*",
        "/",
        "^",
        "%",
        "(",
        ")",
        "sqrt",
        "cbrt",
        "sq",
        "sin",
        "cos",
        "tan",
        "log",
        "ln",
        "pi",
    }
    for tok in tokens:
        if re.fullmatch(r"\d+(?:\.\d+)?", tok) or tok in direct_tokens:
            seq.append(tok)
        elif tok in _MATH_WORDS:
            mapped = _MATH_WORDS[tok]
            # Combine compound numbers like "twenty five" -> "25" cleanly.
            if (
                seq
                and seq[-1].isdigit()
                and mapped.isdigit()
                and int(seq[-1]) in {20, 30, 40, 50, 60, 70, 80, 90}
                and int(mapped) < 10
            ):
                seq[-1] = str(int(seq[-1]) + int(mapped))
            else:
                seq.append(mapped)
    return seq


def _parse_spoken_math(raw: str) -> tuple[str, str] | None:
    """Convert spoken math ('five times five', 'square root of 4') into Calculator keys."""
    seq = _extract_math_sequence(raw)
    has_fn = any(s in {"sqrt", "cbrt", "sq", "sin", "cos", "tan", "log", "ln", "%"} for s in seq)
    ops = [s for s in seq if s in {"+", "-", "*", "/", "^"}]
    nums = [s for s in seq if re.fullmatch(r"\d+(?:\.\d+)?", s) or s == "pi"]
    if not nums:
        return None
    if has_fn:
        key_expr = "".join(seq)
        if not tokenize_calculator_steps(key_expr):
            return None
        if ops and not key_expr.endswith("="):
            key_expr += "="
        display_expr = (
            " ".join(seq)
            .replace("sqrt ( ", "sqrt(")
            .replace("cbrt ( ", "cbrt(")
            .replace("sq ( ", "sq(")
            .replace(" )", ")")
        )
        return key_expr, display_expr
    if not ops or len(nums) < 2:
        return None
    if seq[0] in {"+", "*", "/", "^"} or seq[-1] in {"+", "-", "*", "/", "^"}:
        return None
    key_seq = "".join(seq) + "="
    display_expr = " ".join(seq)
    return key_seq, display_expr


def _parse_calc_followup(raw: str) -> tuple[str, str] | None:
    """Parse stateful follow-up math ('add 11 to it', 'double it', 'square root of that')."""
    low = " ".join(raw.lower().strip(" .,!?").split())
    if not low:
        return None
    shorthands: tuple[tuple[str, tuple[str, str]], ...] = (
        (
            r"^(?:double|times\s+(?:two|2))(?:\s+(?:it|that|this|the\s+result|current))?$",
            ("*2=", "* 2"),
        ),
        (
            r"^(?:half|halve)(?:\s+of)?(?:\s+(?:it|that|this|the\s+result|current))?$",
            ("/2=", "/ 2"),
        ),
        (
            r"^(?:(?:take|find|get)\s+)?(?:the\s+)?square\s+root"
            r"(?:\s+of\s+(?:it|that|this|the\s+result|current))?$",
            ("sqrt", "sqrt"),
        ),
        (
            r"^(?:(?:take|find|get)\s+)?(?:the\s+)?cube\s+root"
            r"(?:\s+of\s+(?:it|that|this|the\s+result|current))?$",
            ("cbrt", "cbrt"),
        ),
        (
            r"^square\s+(?:it|that|this|the\s+result|current)$",
            ("sq", "sq"),
        ),
    )
    for pat, pair in shorthands:
        if re.match(pat, low):
            return pair

    seq = _extract_math_sequence(low)
    if (
        len(seq) == 2
        and seq[0] in {"+", "-", "*", "/", "^"}
        and (bool(re.fullmatch(r"\d+(?:\.\d+)?", seq[1])) or seq[1] == "pi")
    ):
        return f"{seq[0]}{seq[1]}=", f"{seq[0]} {seq[1]}"
    return None


def _extract_calc_result(outcome: str) -> str | None:
    m = re.search(r"the result is\s+(-?[\d,]+(?:\.\d+)?)", outcome, re.IGNORECASE)
    return m.group(1).replace(",", "") if m else None


def _strip_polite_prefix(text: str) -> str:
    cleaned = text.strip()
    while True:
        updated = _POLITE_PREFIX_RE.sub("", cleaned).strip()
        updated = re.sub(
            r"^(?:ok|okay|alright|please|so|now|then|well|just|no|uh+|um+|hmm+|"
            r"hey fifi|fifi)[\s,]+",
            "",
            updated,
            flags=re.IGNORECASE,
        ).strip()
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned


def _strip_canned_tails(text: str) -> str:
    cleaned = text.strip()
    while cleaned:
        updated = _CANNED_TAIL_RE.sub("", cleaned).strip()
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned


def _strip_command_fillers(text: str) -> str:
    """Remove standalone hesitation sounds & normalize known Whisper command homophones."""
    if re.match(r"^(?:type|write|enter|remember|note)\b", text.strip(), re.IGNORECASE):
        return text
    cleaned = re.sub(
        r"(?:^|[,\s]+)\b(?:uh+|um+|er+|hmm+)\b(?=[,\s]+|[.!?]*$)",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\b(?:broza|broser|browzer|browsa|brouser)\b", "browser", cleaned, flags=re.I)
    return " ".join(cleaned.strip(" ,").split())


def _clean_action_target(raw: str) -> str:
    target = _ACTION_FILLER_TAIL_RE.sub("", raw.strip()).strip(" .,!?\"'")
    target = _LEADING_ARTICLE_RE.sub("", target).strip()
    target = _strip_command_fillers(target)
    target = _LEADING_ARTICLE_RE.sub("", target).strip()
    return target


def _singular_app_name(raw: str) -> str:
    low = raw.strip().lower()
    if low.endswith("s") and len(low) > 2:
        singular = low[:-1]
        if singular in _KNOWN_APPS or singular in _BROWSER_APP_NAMES:
            return singular
    return low


# Action routing patterns (<1 ms deterministic path)
_COMPOUND_SEARCH_RE = re.compile(
    r"^open\s+(?:the\s+)?"
    r"(browser|chrome|google chrome|edge|google|youtube|github|wikipedia|reddit|amazon)"
    r"\s+(?:and\s+)?(?:just\s+start\s+typing|type|search(?:\s+for)?)\s+(.+?)[.!?]*$",
    re.IGNORECASE,
)
_SITE_SEARCH_RE = re.compile(
    r"^search\s+(google|youtube|github|wikipedia|reddit|amazon)\s+(?:for\s+)?(.+?)[.!?]*$",
    re.IGNORECASE,
)
_ON_SITE_SEARCH_RE = re.compile(
    r"^search(?:\s+for)?\s+(.+?)\s+on\s+"
    r"(google|youtube|github|wikipedia|reddit|amazon)[.!?]*$",
    re.IGNORECASE,
)
_GENERIC_SEARCH_RE = re.compile(
    r"^(?:search(?:\s+for)?|google|look\s+up)\s+(.+?)[.!?]*$",
    re.IGNORECASE,
)
_OPEN_URL_RE = re.compile(
    r"^(?:open|go to|navigate to|visit|launch)\s+(.+?)[.!?]*$",
    re.IGNORECASE,
)
_CLOSE_APP_RE = re.compile(
    r"^close\s+(?:the\s+)?(.+?)[.!?]*$",
    re.IGNORECASE,
)
_SCROLL_RE = re.compile(
    r"^(?:(?:keep|continue)\s+)?scroll(?:ing)?(?:\s+(?:to\s+(?:the\s+)?)?"
    r"(up|down|top|bottom))?(?:\s+(?:(a bit|a little|more|again|further)))?[.!?]*$|"
    r"^.*?\b(?:scroll(?:ing)?|go|move)\s+(?:a\s+(?:little\s+)?bit\s+)?"
    r"(up|down|to the top|to the bottom)\b.*$",
    re.IGNORECASE,
)
_REPEAT_SCROLL_RE = re.compile(
    r"^(?:one more(?:\s+time)?|again|one little bit more|"
    r"(?:a\s+)?little bit more|more|keep going|do that again)[.!?]*$",
    re.IGNORECASE,
)
_PAGINATE_RE = re.compile(
    r"^(?:(next|previous|prev)\s+page|go\s+(back|forward)|page\s+(next|back|previous))[.!?]*$",
    re.IGNORECASE,
)
_CLICK_RE = re.compile(
    r"^(?:click|tap|select|hit|press)\s+(?:on\s+)?(?:the\s+)?(.+?)[.!?]*$",
    re.IGNORECASE,
)
_TYPE_TEXT_RE = re.compile(
    r"^(?:type|write|enter)\s+(.+?)(?:\s+(?:into|in)\s+(?:the\s+)?(.+?))?[.!?]*$",
    re.IGNORECASE,
)
_READ_PAGE_RE = re.compile(
    r"\b(?:what(?:'s| is| are) (?:in |on |under )?(?:this|the|my) (?:page|screen)|"
    r"what(?:'s| is| are) (?:in |on |under )?(?:the )?"
    r"(?:tile|video|card|item|song|result|tab|option)\s*#?\d+|"
    r"what(?:'s| is| are) (?:in |on )?(?:the )?"
    r"(?:first|second|third|fourth|fifth|1st|2nd|3rd|4th|5th)\s+"
    r"(?:tile|video|card|item|song|result)|"
    r"(?:do we have|is)\s+[a-z0-9 ]{2,24}\s+open|"
    r"which\s+(?:window|app|tab|page|site)s?\s+(?:is|are)\s+open|"
    r"what do you see(?: on (?:the )?screen)?|"
    r"read (?:this|the) (?:page|screen)|"
    r"summarize (?:this|the) (?:page|screen)|"
    r"what (?:window|app|tabs?) (?:is|are) open)\b",
    re.IGNORECASE,
)
_MIGHT_NEED_TOOL_RE = re.compile(
    r"\b(?:open|close|launch|start|go|visit|take|move|show|search|scroll|click|tap|press|hit|"
    r"type|write|play|pause|resume|mute|unmute|remember|forget|switch|check|verify|status|"
    r"see|read|summarize|hide|dismiss|screen|window|tab|running|dim|brightness|youtube|"
    r"chrome|browser|edge|calculator|calc|notepad|app|shortcut|hotkey|calculate|compute|"
    r"add|subtract|sum|multiply|times|divide|divided|plus|minus|double|half|halve|"
    r"equals?|five|redo|skip|ad|ads|note|notes|ideate|reorganize|rearrange|organize|"
    r"pointer|bullet|back|forward|refresh|reload|zoom|focus|teach|skill|learn|fix|"
    r"maximize|maximise|minimize|minimise|restore|unmaximize|fullscreen|snap|"
    r"sqrt|root|square|power|exponent|percent|scientific|translate|translator|reuse|"
    r"enable|disable|turn|toggle|change|set|make|adjust|configure|export|import|save|"
    r"copy|paste|undo|next|previous|short|shorts|lookup|research|figure|settings|"
    r"menu|try|select|highlight|rename|delete|remove|download|upload|print)\b|"
    r"\b(?:how (?:do|can|to) i|look up|figure out)\b",
    re.IGNORECASE,
)
_WINDOW_MAX_MIN_RE = re.compile(
    r"^(maximize|maximise|minimize|minimise|restore|unmaximize|unmaximise|shrink)"
    r"(?:\s+(?:the\s+|my\s+)?(.+?))?[.!?]*$",
    re.IGNORECASE,
)
_WINDOW_STATE_PUT_RE = re.compile(
    r"^(?:put|make|set|bring)\s+(?:the\s+|my\s+)?(.+?)\s+"
    r"(?:(?:back\s+)?(?:in(?:to)?|to|on)\s+)?(?:its\s+|a\s+|the\s+)?"
    r"(full\s*screen|fullscreen|maximized?|maximised?|minimized?|minimised?|"
    r"(?:original|normal|default|regular)(?:\s+window)?(?:\s+size)?|"
    r"left\s+half|right\s+half)(?:\s+(?:mode|state))?[.!?]*$",
    re.IGNORECASE,
)
_FULLSCREEN_CMD_RE = re.compile(
    r"^(?:(enter|go|toggle|switch\s+to|exit|leave)\s+)?(full\s*screen|fullscreen)"
    r"(?:\s+mode)?(?:\s+(?:for|on|in)\s+(?:the\s+)?(.+?))?[.!?]*$",
    re.IGNORECASE,
)
_SNAP_WINDOW_RE = re.compile(
    r"^snap\s+(?:(?:the\s+)?(.+?)\s+)?(?:to\s+(?:the\s+)?)?(left|right)"
    r"(?:\s+half|\s+side)?[.!?]*$",
    re.IGNORECASE,
)
_BROWSER_NAV_CMD_RE = re.compile(
    r"^(?:(?:go\s+)?(back|forward)|(?:go\s+)?(refresh|reload))"
    r"(?:\s+(?:the\s+)?(?:page|browser|tab|chrome))?[.!?]*$",
    re.IGNORECASE,
)
_REOPEN_TAB_RE = re.compile(
    r"^reopen\s+(?:the\s+)?(?:last\s+)?closed\s+tab[.!?]*$",
    re.IGNORECASE,
)
_ZOOM_CMD_RE = re.compile(
    r"^(?:zoom\s+(in|out)|(?:reset|normal)\s+zoom|zoom\s+reset)[.!?]*$",
    re.IGNORECASE,
)
_CORRECTION_CUE_RE = re.compile(
    r"\b(?:not working|didn't work|did not work|still not|is not in|isn't in|"
    r"you didn't|you failed|wrong|that's wrong|fix this|should have|shouldn't|"
    r"can't you|why is it|tell antigravity)\b",
    re.IGNORECASE,
)
_FEEDBACK_QUERY_RE = re.compile(
    r"^(?:what did you (?:fail|struggle) on|what needs fixing|"
    r"show (?:your )?(?:self[- ]?improvement|feedback|issue|bug) (?:notes|queue|list)|"
    r"open improvement queue)[.!?]*$",
    re.IGNORECASE,
)
_LOG_ISSUE_RE = re.compile(
    r"^(?:log (?:this as )?(?:an? )?(?:issue|bug|improvement)|"
    r"tell antigravity to fix|save for code fix)[:\s-]*(.+)$",
    re.IGNORECASE,
)

_KNOWN_WEB_SERVICE_URLS: dict[str, tuple[str, str]] = {
    "translator": ("Google Translate", "https://translate.google.com"),
    "translate": ("Google Translate", "https://translate.google.com"),
    "google translate": ("Google Translate", "https://translate.google.com"),
    "weather": ("Weather", "https://duckduckgo.com/?q=weather"),
    "speed test": ("Speedtest", "https://www.speedtest.net"),
    "speedtest": ("Speedtest", "https://www.speedtest.net"),
    "calendar": ("Google Calendar", "https://calendar.google.com"),
    "google calendar": ("Google Calendar", "https://calendar.google.com"),
    "drive": ("Google Drive", "https://drive.google.com"),
    "google drive": ("Google Drive", "https://drive.google.com"),
    "gmail": ("Gmail", "https://mail.google.com"),
}
_UNVERIFIED_ACTION_CLAIM_RE = re.compile(
    r"\b(?:"
    r"(?:i(?:'m| am|'ve| have|'ll| will)\s+(?:now\s+)?(?:try(?:ing)?\s+to\s+)?|"
    r"let\s+me\s+(?:now\s+)?)"
    r"(?:open(?:ing|ed)?|launch(?:ing|ed)?|clos(?:e|ing|ed)|click(?:ing|ed)?|"
    r"press(?:ing|ed)?|typ(?:e|ing|ed)|enter(?:ing|ed)?|comput(?:e|ing|ed)?|"
    r"multipl(?:y|ying|ied)|calculat(?:e|ing|ed)|perform(?:ing|ed)?|execut(?:e|ing|ed)|"
    r"put(?:ting)?|scroll(?:ing|ed)?|dim(?:ming|med)?|check(?:ing|ed)?|"
    r"start(?:ing|ed)?|verif(?:y|ying|ied)|play(?:ing|ed)?|skip(?:ping|ped)?|"
    r"switch(?:ing|ed)?|navigat(?:e|ing|ed)|search(?:ing|ed)?|select(?:ing|ed)?|"
    r"watch(?:ing|ed)?|resum(?:e|ing|ed)|paus(?:e|ing|ed)|mut(?:e|ing|ed)|unmut(?:e|ing|ed))"
    r")|"
    r"(?:^|[.!?]\s+)(?:opening|opened|launching|launched|closing|closed|"
    r"clicking|clicked|pressing|pressed|typing|typed|entering|entered|"
    r"calculating|calculated|scrolled|dimming|dimmed|checking|checked|started|"
    r"playing|played|skipping|skipped|switching|switched|navigating|navigated|"
    r"searching|searched|selecting|selected|watching|watched|resuming|resumed|"
    r"pausing|paused|muting|muted|unmuting|unmuted)\s+[a-z0-9]",
    re.IGNORECASE,
)

_BROWSER_APP_NAMES: frozenset[str] = frozenset(
    {"browser", "my browser", "the browser", "web browser", "chrome", "google chrome", "edge"}
)
_WEB_SITES: frozenset[str] = frozenset(
    {
        "google",
        "youtube",
        "gmail",
        "github",
        "wikipedia",
        "reddit",
        "linkedin",
        "amazon",
        "chatgpt",
        "claude",
        "maps",
        "google maps",
        "news",
    }
)
_KNOWN_APPS: frozenset[str] = frozenset(
    {
        "notepad",
        "calculator",
        "calc",
        "explorer",
        "file explorer",
        "files",
        "terminal",
        "cmd",
        "command prompt",
        "powershell",
        "vscode",
        "vs code",
        "visual studio code",
        "paint",
        "task manager",
        "settings",
        "windows settings",
        "edge",
        "microsoft edge",
        "chrome",
        "google chrome",
    }
)

_BUILTIN_TOOLS: list[ToolDefinition] = [
    ToolDefinition(
        name="get_current_datetime",
        description="Get the current local date, day of week, and wall-clock time on this laptop.",
        parameters={"type": "object", "properties": {}},
    ),
    ToolDefinition(
        name="remember_preference",
        description="Save a user preference or rule. Critical updates automatically ask approval.",
        parameters={
            "type": "object",
            "properties": {
                "key": {
                    "type": "string",
                    "description": "Short key (e.g. 'browser', 'rule', 'fact')",
                },
                "value": {"type": "string", "description": "Value or rule to save"},
            },
            "required": ["value"],
        },
    ),
    ToolDefinition(
        name="forget_preference",
        description="Forget a saved preference or rule matching a keyword.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keyword to forget"},
            },
            "required": ["query"],
        },
    ),
    ToolDefinition(
        name="open_app",
        description="Open a Windows desktop app such as Chrome, Notepad, Calculator, VS Code.",
        parameters={
            "type": "object",
            "properties": {"app_name": {"type": "string", "description": "Application name"}},
            "required": ["app_name"],
        },
    ),
    ToolDefinition(
        name="close_app",
        description="Close a running Windows desktop app such as Notepad or Calculator.",
        parameters={
            "type": "object",
            "properties": {"app_name": {"type": "string", "description": "Application name"}},
            "required": ["app_name"],
        },
    ),
    ToolDefinition(
        name="desktop_calc",
        description=(
            "Reuse or open Windows Calculator and click buttons for arithmetic, roots, "
            "powers, or follow-ups on the live display (begin with +, -, *, /, or sqrt "
            "to continue without clearing)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "expression": {
                    "type": "string",
                    "description": (
                        "Math expression such as 5*5, sqrt(121), or live continuation +11"
                    ),
                }
            },
            "required": ["expression"],
        },
    ),
    ToolDefinition(
        name="desktop_click",
        description=(
            "Invoke or click a named UI button or control in a Windows desktop app "
            "(for example Five, Multiply by, Equals, or Save)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Control or button name such as Five or Equals",
                },
                "app_name": {
                    "type": "string",
                    "description": "Optional app or window name like Calculator or Notepad",
                },
            },
            "required": ["target"],
        },
    ),
    ToolDefinition(
        name="desktop_type",
        description="Focus or open a desktop app (e.g. Notepad) and enter text reliably.",
        parameters={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Text to type"},
                "app_name": {"type": "string", "description": "Optional target app name"},
                "submit": {"type": "boolean", "description": "Whether to press Enter after typing"},
            },
            "required": ["text"],
        },
    ),
    ToolDefinition(
        name="desktop_hotkey",
        description="Press a Windows keyboard shortcut or key (e.g. 'ctrl+c', 'enter').",
        parameters={
            "type": "object",
            "properties": {
                "keys": {"type": "string", "description": "Key or chord like 'ctrl+s' or 'enter'"}
            },
            "required": ["keys"],
        },
    ),
    ToolDefinition(
        name="browser_open",
        description="Open Fifi's visible Chrome browser and optionally go to a URL or site.",
        parameters={
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "description": "Website name or URL (e.g. 'youtube', 'github.com')",
                }
            },
        },
    ),
    ToolDefinition(
        name="browser_search",
        description="Search Google, YouTube, Wikipedia, GitHub, or the open page's search bar.",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query text"},
                "site": {
                    "type": "string",
                    "description": "Optional target site: google, youtube, wikipedia, github",
                },
            },
            "required": ["query"],
        },
    ),
    ToolDefinition(
        name="browser_click",
        description=(
            "Click a visible link, tile, video, button, or ordinal item ('first result') "
            "in Chrome. ALWAYS call this BEFORE claiming you are playing or clicking something."
        ),
        parameters={
            "type": "object",
            "properties": {"target": {"type": "string", "description": "Visible label or 'first'"}},
            "required": ["target"],
        },
    ),
    ToolDefinition(
        name="browser_scroll",
        description="Scroll the open web page up, down, to top, or to bottom.",
        parameters={
            "type": "object",
            "properties": {
                "direction": {"type": "string", "description": "down, up, top, or bottom"}
            },
            "required": ["direction"],
        },
    ),
    ToolDefinition(
        name="browser_paginate",
        description="Go to the next or previous page, or navigate browser back/forward.",
        parameters={
            "type": "object",
            "properties": {
                "direction": {"type": "string", "description": "next, previous, back, or forward"}
            },
            "required": ["direction"],
        },
    ),
    ToolDefinition(
        name="browser_read_page",
        description="Read the open webpage title, links/buttons, and main text snippet.",
        parameters={"type": "object", "properties": {}},
    ),
    ToolDefinition(
        name="screen_inspect",
        description=(
            "Inspect live open Windows apps, active foreground window, open Chrome tabs, URL, "
            "and up to 45 interactive buttons/controls so you can figure out unfamiliar UI actions."
        ),
        parameters={"type": "object", "properties": {}},
    ),
    ToolDefinition(
        name="browser_skip_ad",
        description=(
            "Skip a YouTube video ad by clicking Skip / Skip Ad (waits briefly if the "
            "5-second countdown is still finishing). Automatically focuses the YouTube tab."
        ),
        parameters={
            "type": "object",
            "properties": {
                "wait_seconds": {
                    "type": "number",
                    "description": "Max seconds to wait for Skip button (default 8)",
                }
            },
        },
    ),
    ToolDefinition(
        name="browser_switch_tab",
        description=(
            "Switch Chrome to 'next', 'previous', a tab number ('1', '2'), or a site/title "
            "like 'youtube' or 'github'."
        ),
        parameters={
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Tab name, number, next, or previous"}
            },
            "required": ["target"],
        },
    ),
    ToolDefinition(
        name="switch_app",
        description=(
            "Switch focus seamlessly to an already-open desktop app (Notepad, Calculator, "
            "VS Code), browser (Chrome, Edge), or website tab (YouTube, GitHub)."
        ),
        parameters={
            "type": "object",
            "properties": {
                "app_name": {
                    "type": "string",
                    "description": "App, browser, or site name (e.g. 'notepad', 'youtube', 'edge')",
                }
            },
            "required": ["app_name"],
        },
    ),
    ToolDefinition(
        name="notes_action",
        description=(
            "Open or resume structured ideation note-taking in Windows Notepad. Summarizes "
            "spoken thoughts into clean pointers, updates old pointers, reorganizes for "
            "readability, or pauses/starts fresh notes."
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "description": "start, add, update, reorganize, stop, new, or status",
                },
                "content": {
                    "type": "string",
                    "description": "Spoken note thought, topic, or pointer update instruction",
                },
            },
            "required": ["action"],
        },
    ),
    ToolDefinition(
        name="teach_skill",
        description=(
            "Save reusable workflow guidance or user context to Fifi's skill files on C:\\ "
            "when the user teaches how an app, site, or workflow should behave."
        ),
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Short kebab-case skill name"},
                "triggers": {
                    "type": "string",
                    "description": "Comma-separated keywords/app/site triggers",
                },
                "guidance": {
                    "type": "string",
                    "description": "Concise bullet-point behavior rules to remember",
                },
            },
            "required": ["name", "guidance"],
        },
    ),
    ToolDefinition(
        name="report_self_improvement",
        description=(
            "Log a diagnostic self-improvement note when a task failed, user corrected you, "
            "or a missing feature/code fix is needed so Fifi/Antigravity can improve."
        ),
        parameters={
            "type": "object",
            "properties": {
                "diagnosis": {
                    "type": "string",
                    "description": "What failed or didn't match expectation",
                },
                "suggested_fix": {
                    "type": "string",
                    "description": "Concise rule, skill, or code improvement needed",
                },
                "target_layer": {
                    "type": "string",
                    "description": "rule, skill, or code",
                },
            },
            "required": ["diagnosis", "suggested_fix"],
        },
    ),
    ToolDefinition(
        name="web_research",
        description=(
            "Silently search the web in the background without touching Chrome to look up "
            "app keyboard shortcuts, settings paths, how-to steps, or troubleshooting docs "
            "before acting on Windows apps or websites."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Concise search query for how-to steps, shortcuts, or docs",
                }
            },
            "required": ["query"],
        },
    ),
]


@dataclass(frozen=True, slots=True)
class ResponderResult:
    """Normalized answer returned by FifiResponder."""

    reply: str
    latency_ms: float
    model: str


def _format_time_spoken(now: datetime) -> str:
    return now.strftime("%I:%M %p").lstrip("0")


def _format_date_spoken(now: datetime) -> str:
    return now.strftime("%A, %B %d, %Y").replace(" 0", " ")


def iter_sentences_from_deltas(deltas: Iterator[str]) -> Iterator[str]:
    """Buffer streaming token deltas into natural spoken chunks for low-latency TTS."""
    buf = ""
    emitted_first = False
    for delta in deltas:
        buf += delta
        parts = _SENTENCE_SPLIT_RE.split(buf)
        if len(parts) > 1:
            for sentence in parts[:-1]:
                cleaned = sentence.strip()
                if cleaned:
                    emitted_first = True
                    yield cleaned
            buf = parts[-1]
            continue
        if not emitted_first:
            clause_m = re.match(r"^(.{22,}?[,;:])\s+(.+)$", buf, re.DOTALL)
            if clause_m and len(clause_m.group(1).split()) >= 5:
                emitted_first = True
                yield clause_m.group(1).strip()
                buf = clause_m.group(2)
    tail = buf.strip()
    if tail:
        yield tail


class FifiResponder:
    """Answers spoken questions and triggers real-time desktop/browser actions."""

    def __init__(
        self,
        llm: LLMProvider,
        memory: UserMemoryStore | None = None,
        browser: BrowserController | None = None,
        screen: ScreenAwarenessEngine | None = None,
        app_opener: Callable[[str], str] = open_desktop_app,
        app_closer: Callable[[str], str] = close_desktop_app,
        now_fn: Callable[[], datetime] = datetime.now,
        on_action: Callable[[str, str, str], None] | None = None,
        on_progress: Callable[[str], None] | None = None,
        voice_enroller: Callable[[], str] | None = None,
        voice_resetter: Callable[[], str] | None = None,
        max_history_turns: int = 10,
        skills: SkillKnowledgeStore | None = None,
        notes: NoteManager | None = None,
        notepad_reader: Callable[[], str | None] | None = None,
        notepad_writer: Callable[[str, bool], str] | None = None,
        deep_llm: LLMProvider | None = None,
        progress_filler_delay_sec: float = 0.65,
        mcp_bridge: MCPToolBridge | None = None,
        improvements: ImprovementStore | None = None,
        window_focuser: Callable[[str], int] = focus_window_reliable,
        window_lister: Callable[[str], list[tuple[int, str, str]]] = list_matching_windows,
        window_closer: Callable[[int], bool] = close_window_by_hwnd,
    ) -> None:
        self._llm = llm
        self._deep_llm = deep_llm
        self._progress_filler_delay_sec = max(0.0, float(progress_filler_delay_sec))
        self._mcp = mcp_bridge
        self._memory = memory
        if improvements is not None:
            self._improvements = improvements
        elif memory is not None:
            self._improvements = ImprovementStore(
                path=memory.path.parent / "improvement_queue.jsonl"
            )
        else:
            self._improvements = ImprovementStore()
        self._browser = browser
        self._screen = screen
        self._app_opener = app_opener
        self._app_closer = app_closer
        self._now_fn = now_fn
        self._on_action = on_action
        self._on_progress = on_progress
        self._voice_enroller = voice_enroller
        self._voice_resetter = voice_resetter
        self._skills = skills or SkillKnowledgeStore()
        if notes is not None:
            self._notes = notes
        elif memory is not None:
            self._notes = NoteManager(notes_dir=memory.path.parent / "notes")
        else:
            self._notes = NoteManager()
        self._notepad_reader = notepad_reader
        self._notepad_writer = notepad_writer
        self._window_focuser = window_focuser
        self._window_lister = window_lister
        self._window_closer = window_closer
        self._pending_close_windows: tuple[str, list[tuple[int, str, str]]] | None = None
        self._last_calc_state: tuple[str, str] | None = None
        self._last_scroll_dir: str | None = None
        self._active_user_text = ""
        self._last_progress = ""
        self._progress_q: queue.Queue[tuple[str, str]] | None = None
        self._history_lock = threading.RLock()
        self._history: deque[ChatMessage] = deque(maxlen=max_history_turns * 2)
        self._pending_interruption: dict[str, str] | None = None

    def mark_last_reply_interrupted(
        self,
        prior_prompt: str,
        spoken_so_far: str,
        unspoken_tail: str = "",
    ) -> None:
        """Truncate history to what Fifi actually spoke and stage interruption context."""
        clean_prior = prior_prompt.strip()
        clean_spoken = spoken_so_far.strip()
        marker = (
            f"{clean_spoken} [interrupted by user]"
            if clean_spoken
            else "[interrupted before reply]"
        )
        with self._history_lock:
            hist = list(self._history)
            if (
                len(hist) >= 2
                and hist[-2].role == "user"
                and hist[-1].role == "assistant"
                and (not clean_prior or hist[-2].content == clean_prior)
            ):
                hist[-1] = ChatMessage(role="assistant", content=marker)
                self._history.clear()
                self._history.extend(hist)
            elif clean_prior:
                self._history.append(ChatMessage(role="user", content=clean_prior))
                self._history.append(ChatMessage(role="assistant", content=marker))
            self._pending_interruption = {
                "prior_prompt": clean_prior,
                "spoken_so_far": clean_spoken,
                "unspoken_tail": unspoken_tail.strip(),
            }

    def clear_interruption_context(self) -> None:
        with self._history_lock:
            self._pending_interruption = None

    def _emit_action(self, kind: str, detail: str, outcome: str) -> None:
        if self._on_action is not None:
            self._on_action(kind, detail, outcome)

    def _emit_progress(self, detail: str) -> None:
        clean = detail.strip()
        self._last_progress = clean
        if self._on_progress is not None:
            self._on_progress(clean)
        pq = self._progress_q
        if pq is not None and clean:
            pq.put(("progress", clean))

    def _inspect_live_screen(
        self, *, max_elements: int = 45, emit_progress: bool = True
    ) -> str:
        """Collect fresh OS windows + browser page summary for verification."""
        if emit_progress:
            self._emit_progress("Looking at your screen now.")
        use_pw_mcp = bool(
            self._browser is None and self._mcp is not None and self._mcp.playwright_enabled
        )
        snap = self._screen.refresh_now(force_uia=True) if self._screen is not None else None
        bdata: dict[str, Any] = {}
        if use_pw_mcp and self._mcp is not None and (
            self._mcp.playwright_active or (snap is not None and snap.is_browser_foreground)
        ):
            with contextlib.suppress(Exception):
                bdata = self._mcp.refresh_browser_context(force=True)
            if self._screen is not None:
                snap = self._screen.refresh_now(force_uia=False)
        summary = snap.compact_summary(max_elements=max_elements) if snap is not None else ""
        if (not summary or "Active Browser Page:" not in summary) and bdata:
            b_title = str(bdata.get("title") or "")
            b_url = str(bdata.get("url") or "")
            b_els = bdata.get("elements") or []
            lines = [ln for ln in (summary,) if ln]
            if b_title or b_url:
                lines.append(f"Active Browser Page: {b_title} ({b_url})")
            if isinstance(b_els, list) and b_els:
                items = [
                    f"[{i}] {el.get('role', 'Item')}: {str(el.get('name', ''))[:68]}"
                    for i, el in enumerate(b_els[:max_elements], 1)
                    if isinstance(el, dict) and el.get("name")
                ]
                if items:
                    lines.append("Visible Screen Items:\n" + "\n".join(items))
            summary = "\n".join(lines).strip()
        browser_open = bool(
            self._browser is not None and getattr(self._browser, "is_running", lambda: True)()
        )
        if not summary or ("Active Browser Page:" not in summary and browser_open):
            summarize_fn = (
                getattr(self._browser, "summarize_page", None)
                if self._browser is not None
                else None
            )
            if browser_open and callable(summarize_fn):
                with contextlib.suppress(Exception):
                    page_summary = str(summarize_fn())
                    summary = f"{summary}\n{page_summary}".strip() if summary else page_summary
        return summary or "No active window or browser page is open yet."

    @staticmethod
    def _detect_captcha_gate(raw_output: str) -> str | None:
        low = raw_output.lower()
        if any(
            pat in low
            for pat in (
                "google.com/sorry",
                "/sorry/index",
                "i'm not a robot",
                "our systems have detected unusual traffic",
                "verify you are human",
                "confirm you're not a bot",
                "confirm you\u2019re not a bot",
                "cf-turnstile",
                "hcaptcha",
                "recaptcha",
            )
        ):
            return (
                "Chrome hit a human-verification / CAPTCHA check on that page, so I stopped "
                "automation there. Please complete the check yourself in Chrome and let me know "
                "once you're through."
            )
        return None

    @staticmethod
    def _is_captcha_outcome(outcome: str) -> bool:
        low = outcome.lower()
        return "human-verification" in low or "captcha check" in low

    @staticmethod
    def _format_browser_spoken_reply(summary: str, raw_mcp_output: str) -> str:
        raw = raw_mcp_output.strip()
        blocker = FifiResponder._detect_captcha_gate(raw)
        if blocker is not None:
            return blocker
        if "MCP tool error:" in raw:
            err = raw.split("MCP tool error:", 1)[-1]
            clean_err = " ".join(
                ln.lstrip("# ").strip()
                for ln in err.splitlines()
                if ln.strip() and not ln.strip().startswith("### ")
            ).strip()
            return f"I hit a browser issue: {clean_err[:140]}"
        if (
            "### Page" in raw
            or "- Page URL:" in raw
            or "- Page Title:" in raw
            or "### Snapshot" in raw
            or "### Result" in raw
            or "### Events" in raw
            or "New console entries:" in raw
            or "[ref=" in raw
            or bool(re.search(r"^\s*[-*]?\s*\d+:\s", raw, re.MULTILINE))
        ):
            return summary
        return raw or summary

    def _mcp_play_or_click_target(
        self,
        target_desc: str,
        *,
        ordinal: int | None = None,
        prefer_media: bool = True,
        explicit_on_screen: bool = False,
    ) -> tuple[bool, str]:
        """Snapshot the active Playwright tab and click a matched visible item or ordinal."""
        assert self._mcp is not None
        snap_raw = self._mcp.call_tool("browser_snapshot", {})
        blocker = self._detect_captcha_gate(snap_raw)
        if blocker is not None:
            return True, blocker
        if "MCP tool error:" in snap_raw:
            return False, self._format_browser_spoken_reply(
                "Chrome isn't ready to inspect right now.", snap_raw
            )

        snap_dir = getattr(self._mcp, "snapshot_dir", None)
        page_url, page_title, items = parse_playwright_snapshot(
            snap_raw, snapshot_dir=snap_dir
        )
        if (
            not items
            and page_url
            and "about:blank" not in page_url.lower()
            and self._detect_captcha_gate(snap_raw) is None
        ):
            time.sleep(0.55)
            retry_raw = self._mcp.call_tool("browser_snapshot", {})
            blocker2 = self._detect_captcha_gate(retry_raw)
            if blocker2 is not None:
                return True, blocker2
            if "MCP tool error:" not in retry_raw:
                snap_raw = retry_raw
                page_url, page_title, items = parse_playwright_snapshot(
                    snap_raw, snapshot_dir=snap_dir
                )

        if hasattr(self._mcp, "update_playwright_snapshot"):
            with contextlib.suppress(Exception):
                self._mcp.update_playwright_snapshot("browser_snapshot", snap_raw)
        if self._screen is not None:
            with contextlib.suppress(Exception):
                self._screen.refresh_now(force_uia=False)

        chosen = match_playwright_page_item(
            items,
            query=target_desc,
            ordinal=ordinal,
            prefer_media=prefer_media,
        )
        if chosen is not None:
            click_raw = self._mcp.call_tool("browser_click", {"target": chosen.ref})
            click_blocker = self._detect_captcha_gate(click_raw)
            if click_blocker is not None:
                return True, click_blocker
            if "MCP tool error:" in click_raw:
                return False, self._format_browser_spoken_reply(
                    f"I couldn't click {chosen.title[:48]}.", click_raw
                )
            if hasattr(self._mcp, "update_playwright_snapshot") and (
                "- Page URL:" in click_raw or "[ref=" in click_raw
            ):
                with contextlib.suppress(Exception):
                    self._mcp.update_playwright_snapshot("browser_click", click_raw)
            spoken = chosen.title[:75].rstrip(" |-:,.") or chosen.title[:75].strip()
            is_video = (
                prefer_media
                and (
                    chosen.role in {"Video", "Short"}
                    or "/watch" in chosen.href.lower()
                    or "/shorts/" in chosen.href.lower()
                )
            )
            return True, f"Playing {spoken}." if is_video else f"Clicked {spoken}."

        # Explicit target/ordinal missing on page: fail honestly instead of guessing/lying.
        content_items = [
            it for it in items if it.section in {"content", "shorts"} and it.title
        ]
        label = target_desc or (f"item #{ordinal}" if ordinal is not None else "that item")
        page_lbl = page_title[:40] if page_title else "this Chrome page"
        if content_items:
            visible = "; ".join(it.title[:42] for it in content_items[:3])
            msg = (
                f"I looked at {page_lbl} and couldn't find '{label}' — "
                f"right now I see: {visible}."
            )
            return bool(explicit_on_screen or ordinal is not None), msg
        if not items and ("about:blank" in page_url.lower() or not page_url):
            return True, (
                "No webpage is loaded in Fifi's Chrome tab yet — say which site or song "
                "you want me to open."
            )
        return True, (
            f"I checked {page_lbl}, but no selectable items are loaded on the screen yet."
        )

    @staticmethod
    def _adapt_skills_ctx_for_mcp(skills_ctx: str) -> str:
        """Keep built-in skill playbooks accurate to the active MCP tool surface."""
        if not skills_ctx:
            return skills_ctx
        adapted = skills_ctx
        adapted = re.sub(
            r"\s*\(or\s+`browser_skip_ad`[^)]*\)|"
            r"`?browser_skip_ad`?\s+(?:in legacy browser mode|for YouTube ad skipping)",
            "`browser_click` after `browser_snapshot`",
            adapted,
            flags=re.IGNORECASE,
        )
        adapted = adapted.replace("`browser_skip_ad`", "`browser_click`")
        adapted = adapted.replace("`switch_app`", "`win_app`")
        adapted = adapted.replace("`browser_switch_tab`", "`browser_tabs`")
        adapted = adapted.replace("`screen_inspect`", "`browser_snapshot`")
        adapted = adapted.replace("`browser_open`", "`browser_navigate`")
        adapted = adapted.replace("`browser_search`", "`browser_navigate`")
        adapted = adapted.replace("`browser_scroll`", "`browser_press_key`")
        return adapted

    def _switch_mcp_tab(self, target_tab: str) -> str:
        assert self._mcp is not None
        listed = self._mcp.call_tool("browser_tabs", {"action": "list"})
        if "MCP tool error:" in listed:
            return self._format_browser_spoken_reply("Couldn't list Chrome tabs.", listed)
        tabs: list[tuple[int, str, bool]] = []
        for line in listed.splitlines():
            m = re.match(r"^\s*(?:[-*]\s*)?(\d+)\s*:\s*(.*)$", line)
            if not m:
                continue
            idx = int(m.group(1))
            rest = m.group(2).strip()
            is_cur = "(current)" in rest.lower()
            label = re.sub(r"\(current\)", "", rest, flags=re.IGNORECASE).strip()
            tabs.append((idx, label, is_cur))
        if not tabs:
            return "No open Chrome tabs found."
        cur_pos = next((i for i, (_idx, _lbl, cur) in enumerate(tabs) if cur), 0)
        low = target_tab.lower().strip()
        chosen: tuple[int, str, bool] | None = None
        if low in {"next", "other"}:
            chosen = tabs[(cur_pos + 1) % len(tabs)]
        elif low in {"previous", "prev", "back"}:
            chosen = tabs[(cur_pos - 1) % len(tabs)]
        else:
            ord_idx = parse_ordinal_word(low)
            if ord_idx is not None and 1 <= ord_idx <= len(tabs):
                chosen = tabs[ord_idx - 1]
            else:
                chosen = next((t for t in tabs if low in t[1].lower()), None)
        if chosen is None:
            return f"I couldn't find an open Chrome tab matching {target_tab}."
        sel = self._mcp.call_tool("browser_tabs", {"action": "select", "index": chosen[0]})
        raw_title = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", chosen[1]).strip(" []")
        clean_title = raw_title[:48] or f"tab {chosen[0] + 1}"
        return self._format_browser_spoken_reply(f"Switched to {clean_title}.", sel)

    def _dispatch_window_command(self, norm: str) -> tuple[str, str, str] | None:
        raw_action = ""
        raw_target = ""
        m1 = _WINDOW_MAX_MIN_RE.match(norm)
        if m1:
            raw_action = m1.group(1).lower().replace("maximise", "maximize").replace(
                "minimise", "minimize"
            ).replace("unmaximise", "restore").replace("unmaximize", "restore")
            raw_target = (m1.group(2) or "").strip()
        else:
            m2 = _WINDOW_STATE_PUT_RE.match(norm)
            if m2:
                raw_target = m2.group(1).strip()
                st = m2.group(2).lower().strip()
                if "full" in st:
                    raw_action = "fullscreen"
                elif "max" in st:
                    raw_action = "maximize"
                elif "min" in st:
                    raw_action = "minimize"
                elif "left" in st:
                    raw_action = "snap_left"
                elif "right" in st:
                    raw_action = "snap_right"
                else:
                    raw_action = "restore"
            else:
                m3 = _FULLSCREEN_CMD_RE.match(norm)
                if m3:
                    verb = (m3.group(1) or "").lower().strip()
                    raw_action = "restore" if verb in {"exit", "leave"} else "fullscreen"
                    raw_target = (m3.group(3) or "").strip()
                else:
                    m4 = _SNAP_WINDOW_RE.match(norm)
                    if m4:
                        raw_target = (m4.group(1) or "").strip()
                        raw_action = f"snap_{m4.group(2).lower()}"
        if not raw_action:
            return None
        cleaned_raw = re.sub(
            r"(?:^|\b)(?:back\s+)?to\s+(?:its\s+|the\s+)?"
            r"(?:original|normal|default|regular|previous|small(?:er)?)"
            r"(?:\s+window)?(?:\s+(?:size|state|mode))?\s*$",
            "",
            raw_target,
            flags=re.IGNORECASE,
        ).strip()
        cleaned_raw = re.sub(r"(?:^|\s)\bback\s*$", "", cleaned_raw, flags=re.IGNORECASE).strip()
        target = _clean_action_target(cleaned_raw) if cleaned_raw else ""
        active_aliases = {
            "this",
            "the",
            "that",
            "current",
            "it",
            "active",
            "screen",
            "window",
            "current window",
            "this window",
            "active window",
            "size",
            "window size",
            "original size",
            "original window size",
            "normal size",
        }
        if target.lower() in active_aliases:
            target = ""
        if target and any(w in target.lower() for w in (" and ", " then ")):
            return None
        reply = control_desktop_window(target, raw_action)
        return raw_action, target or "active", reply

    @staticmethod
    def _resolve_mcp_target_url(raw_target: str) -> str:
        t = raw_target.strip()
        if not t:
            return "https://www.google.com"
        low = t.lower()
        known = {
            "youtube": "https://www.youtube.com",
            "google": "https://www.google.com",
            "github": "https://github.com",
            "wikipedia": "https://en.wikipedia.org",
            "reddit": "https://www.reddit.com",
            "amazon": "https://www.amazon.com",
            "linkedin": "https://www.linkedin.com",
            "chatgpt": "https://chatgpt.com",
            "claude": "https://claude.ai",
            "maps": "https://maps.google.com",
            "google maps": "https://maps.google.com",
            "news": "https://news.google.com",
        }
        if low in known:
            return known[low]
        if low in _KNOWN_WEB_SERVICE_URLS:
            return _KNOWN_WEB_SERVICE_URLS[low][1]
        if low.startswith(("http://", "https://")):
            return t
        return f"https://{t}" if "." in t else f"https://www.google.com/search?q={quote_plus(t)}"

    def _default_search_engine(self) -> str:
        if self._mcp is not None:
            eng = str(getattr(self._mcp, "search_engine", "duckduckgo") or "duckduckgo").lower()
            if eng in {"duckduckgo", "google", "bing"}:
                return eng
        return "duckduckgo"

    def _infer_active_search_site(self, norm_query: str) -> str | None:
        low = norm_query.lower()
        if re.search(
            r"\b(?:on|in)\s+(?:google|bing|duckduckgo|the\s+web)\b|^google\s+", low
        ):
            return None
        if self._screen is None:
            return None
        snap = self._screen.latest()
        hay = f"{snap.browser_url} {snap.browser_title} {snap.foreground_title}".lower()
        for site in ("youtube", "github", "wikipedia", "reddit", "amazon"):
            if site in hay:
                return site
        return None

    @staticmethod
    def _mcp_search_url(
        query: str, site: str | None = None, *, default_engine: str = "duckduckgo"
    ) -> str:
        q = quote_plus(query.strip())
        low_site = (site or default_engine or "duckduckgo").lower().strip()
        if low_site == "youtube":
            return f"https://www.youtube.com/results?search_query={q}"
        if low_site == "wikipedia":
            return f"https://en.wikipedia.org/wiki/Special:Search?search={q}"
        if low_site == "github":
            return f"https://github.com/search?q={q}"
        if low_site == "reddit":
            return f"https://www.reddit.com/search/?q={q}"
        if low_site == "amazon":
            return f"https://www.amazon.com/s?k={q}"
        if low_site == "google":
            return f"https://www.google.com/search?q={q}"
        if low_site == "bing":
            return f"https://www.bing.com/search?q={q}"
        return f"https://duckduckgo.com/?q={q}"

    def _mcp_progress_text(self, tool_name: str, args: dict[str, Any]) -> str:
        if tool_name == "browser_navigate":
            return f"Opening {args.get('url') or 'Chrome'}."
        if tool_name == "browser_snapshot":
            return "Checking the Chrome page."
        if tool_name == "browser_find":
            return "Searching the Chrome page."
        if tool_name == "browser_click":
            return "Clicking on the Chrome page."
        if tool_name == "browser_type":
            return "Typing into Chrome."
        if tool_name == "browser_wait_for":
            return "Waiting for Chrome to update."
        if tool_name == "browser_tabs":
            return "Managing Chrome tabs."
        if tool_name == "win_snapshot":
            return "Looking at desktop controls."
        if tool_name == "win_app":
            return f"Working on {args.get('name') or 'that desktop app'}."
        if tool_name == "win_click":
            return "Clicking the desktop control."
        if tool_name == "win_type":
            return "Typing into the desktop app."
        if tool_name == "win_shortcut":
            return f"Pressing {args.get('shortcut') or 'shortcut'}."
        if tool_name == "win_wait_for":
            return "Waiting for the window to update."
        return f"Running {tool_name.replace('_', ' ')}."

    def _tools_for_turn(
        self, cleaned: str, *, include_all_mcp: bool = False
    ) -> list[ToolDefinition]:
        """Select clean scoped tools per turn so edge LLMs stay fast inside num_ctx=4096."""
        if self._is_calculator_follow_up_turn(cleaned) and not include_all_mcp:
            calc_names = {"desktop_calc", "desktop_click", "screen_inspect", "open_app"}
            return [t for t in _BUILTIN_TOOLS if t.name in calc_names]
        if self._mcp is None:
            return _BUILTIN_TOOLS

        core_names = {
            "get_current_datetime",
            "remember_preference",
            "forget_preference",
            "desktop_calc",
            "web_research",
            "teach_skill",
            "report_self_improvement",
        }
        if (
            self._notes.active_mode or _EXPLICIT_NOTES_INTENT_RE.search(cleaned)
        ) and not _NOTES_COMPLAINT_OR_ABORT_RE.search(cleaned):
            core_names.add("notes_action")
        core_tools = [t for t in _BUILTIN_TOOLS if t.name in core_names]

        low = cleaned.lower()
        snap = self._screen.latest() if self._screen is not None else None
        browser_fg = bool(snap and (snap.is_browser_foreground or snap.browser_url))
        explicit_browser = bool(
            re.search(
                r"\b(?:chrome|edge|browser|youtube|google|github|wikipedia|reddit|amazon|"
                r"translate|translator|website|web|page|tab|tabs|link|video|song|skip|"
                r"ad|ads|search|scroll|http|www|\.com|\.org|\.in)\b",
                low,
            )
        )
        explicit_desktop = bool(
            re.search(
                r"\b(?:window|windows|app|desktop|calculator|notepad|settings|explorer|"
                r"paint|vscode|dialog|popup|fix|shortcut)\b",
                low,
            )
        )
        browser_cue = (
            include_all_mcp
            or explicit_browser
            or (browser_fg and not explicit_desktop)
        )
        desktop_cue = (
            include_all_mcp
            or explicit_desktop
            or (not browser_fg and not explicit_browser)
        )

        mcp_tools = self._mcp.tool_definitions(
            include_playwright=browser_cue,
            include_windows=desktop_cue,
        )
        # Keep open_app/close_app available as native desktop fallbacks alongside Windows-MCP.
        fallback_desktop = (
            [t for t in _BUILTIN_TOOLS if t.name in {"open_app", "close_app"}]
            if desktop_cue
            else []
        )
        return [*core_tools, *mcp_tools, *fallback_desktop]

    def _read_notepad(self) -> str:
        if self._notepad_reader is not None:
            return self._notepad_reader() or ""
        if sys.platform == "win32" and self._app_opener is open_desktop_app:
            return read_notepad_text() or ""
        return ""

    def _write_notepad(self, text: str, *, new_tab: bool = False) -> str:
        if self._notepad_writer is not None:
            return self._notepad_writer(text, new_tab)
        if sys.platform == "win32" and self._app_opener is open_desktop_app:
            return write_notepad_text(text, self._app_opener, new_tab=new_tab)
        return self._app_opener("notepad")

    def _pause_notes_if_active(self) -> None:
        if self._notes.active_mode:
            self._notes.set_active_mode(False)

    def _execute_notes_action(self, action: str, content: str = "") -> str:
        act = action.strip().lower() or "start"
        if act in {"stop", "pause", "done", "exit"}:
            return self._notes.pause_or_stop()
        if act == "status":
            return self._notes.prompt_summary() or "No active note session yet."
        if act == "new":
            self._emit_progress("Opening a fresh note in Notepad...")
            res = self._notes.start_or_resume(
                topic_or_content=content,
                new_note=True,
                llm=self._llm,
            )
            self._write_notepad(res.rendered_text, new_tab=True)
            return res.reply
        if act in {"start", "resume"}:
            self._emit_progress("Opening Notepad for your notes...")
            live_txt = self._read_notepad()
            res = self._notes.start_or_resume(
                topic_or_content=content,
                new_note=False,
                llm=self._llm,
                current_notepad_text=live_txt,
            )
            self._write_notepad(res.rendered_text, new_tab=res.new_tab)
            return res.reply
        if act == "reorganize":
            self._emit_progress("Reviewing and reorganizing your notes in Notepad...")
            live_txt = self._read_notepad()
            res = self._notes.process_utterance(
                content,
                llm=self._llm,
                force_reorganize=True,
                current_notepad_text=live_txt,
            )
            self._write_notepad(res.rendered_text, new_tab=False)
            return res.reply

        self._emit_progress("Updating structured notes in Notepad...")
        live_txt = self._read_notepad()
        res = self._notes.process_utterance(
            content,
            llm=self._llm,
            current_notepad_text=live_txt,
        )
        self._write_notepad(res.rendered_text, new_tab=False)
        return res.reply

    def _switch_to_target(self, raw_target: str) -> tuple[str, str]:
        """Switch seamlessly between desktop apps, browsers, browser tabs, and active notes."""
        target = _clean_action_target(raw_target)
        low = target.lower()

        if low in {"notes", "note", "my notes", "note taking", "ideation"} or (
            low == "notepad" and self._notes.has_active_note()
        ):
            reply = self._execute_notes_action("resume")
            return "notes_action", reply

        self._pause_notes_if_active()

        if low in {"browser", "other browser"}:
            snap = self._screen.latest() if self._screen is not None else None
            fg_proc = (snap.foreground_process if snap is not None else "").lower()
            if "chrome" in fg_proc:
                hwnd = focus_window_reliable("msedge") if sys.platform == "win32" else 0
                if hwnd:
                    return "switch_app", "Switched to Microsoft Edge."
                return "open_app", self._app_opener("edge")
            if self._browser is not None:
                return "browser_open", self._browser.open_browser("")
            return "open_app", self._app_opener("chrome")

        if low in {"edge", "microsoft edge"}:
            self._emit_progress("Switching to Microsoft Edge...")
            if sys.platform == "win32" or self._window_focuser is not focus_window_reliable:
                hwnd = self._window_focuser("msedge")
                if hwnd:
                    return "switch_app", "Switched to Microsoft Edge."
            return "open_app", self._app_opener("edge")

        if low in _BROWSER_APP_NAMES:
            self._emit_progress("Switching to Chrome...")
            if self._browser is not None and getattr(self._browser, "is_running", lambda: True)():
                return "browser_open", self._browser.open_browser("")
            if sys.platform == "win32" or self._window_focuser is not focus_window_reliable:
                hwnd = self._window_focuser("chrome")
                if hwnd:
                    return "switch_app", "Switched to Chrome."
            return "open_app", self._app_opener("chrome")

        has_site_tab = (
            self._browser is not None
            and callable(getattr(self._browser, "has_site_tab", None))
            and self._browser.has_site_tab(low)
        )
        if self._browser is not None and (
            low in _WEB_SITES
            or "." in low
            or low.startswith(("http://", "https://"))
            or has_site_tab
        ):
            self._emit_progress(f"Switching to {target}...")
            return "browser_open", self._browser.open_browser(target)

        self._emit_progress(f"Switching to {target}...")
        if sys.platform == "win32" or self._window_focuser is not focus_window_reliable:
            hwnd = self._window_focuser(target)
            if hwnd:
                return "switch_app", f"Switched to {target}."
        return "open_app", self._app_opener(target)

    def _close_target_with_disambiguation(
        self, raw_target: str, *, close_all: bool = False
    ) -> tuple[str, str]:
        """Close an app window safely, asking the user when 2+ matching windows are open."""
        canon = _singular_app_name(_clean_action_target(raw_target))
        use_live_windows = (
            self._app_closer is close_desktop_app
            or self._window_lister is not list_matching_windows
        )
        matches = self._window_lister(canon) if use_live_windows else []
        if len(matches) >= 2 and not close_all:
            self._pending_close_windows = (canon, matches)
            w1 = matches[0][1]
            w2 = matches[1][1]
            return (
                "disambiguate",
                f"There are {len(matches)} {canon} windows open — the active one ({w1}) "
                f"and another ({w2}). Which one should I close: the first, the second, or both?",
            )
        if close_all and matches:
            closed_cnt = sum(1 for h, _t, _p in matches if self._window_closer(h))
            remaining = self._window_lister(canon)
            if remaining or closed_cnt == 0:
                self._app_closer(canon)
            return "closed", f"Closed all {len(matches)} {canon} windows."
        if (
            len(matches) == 1
            and self._app_closer is close_desktop_app
            and self._window_closer(matches[0][0])
        ):
            return "closed", f"Closed {canon}."
        return "closed", self._app_closer(canon or raw_target)

    def _resolve_pending_close(self, cleaned: str) -> str | None:
        """Resolve follow-up selection when 2+ matching windows were open to close."""
        pending = self._pending_close_windows
        if pending is None:
            return None
        canon, matches = pending
        low = _strip_command_fillers(_strip_polite_prefix(cleaned)).lower()
        if re.search(r"\b(?:no|nope|cancel|neither|keep|never mind|don't)\b", low):
            self._pending_close_windows = None
            return f"Okay, keeping all {canon} windows open."
        if re.search(r"\b(?:both|all|all of them|every)\b", low):
            self._pending_close_windows = None
            _kind, msg = self._close_target_with_disambiguation(canon, close_all=True)
            return msg
        chosen_idx: int | None = None
        chosen_label = ""
        if re.search(r"\b(?:first|1st|active|current|front|this one)\b", low) or low in {
            "1",
            "one",
        }:
            chosen_idx = 0
            chosen_label = "first"
        elif re.search(r"\b(?:second|2nd|other|background|last|new)\b", low) or low in {
            "2",
            "two",
        }:
            chosen_idx = min(1, len(matches) - 1)
            chosen_label = "second"
        elif m_num := re.search(r"\b(\d+)\b", low):
            idx = int(m_num.group(1)) - 1
            if 0 <= idx < len(matches):
                chosen_idx = idx
                chosen_label = f"#{idx + 1}"
        if chosen_idx is not None:
            self._pending_close_windows = None
            hwnd = matches[chosen_idx][0]
            if self._window_closer(hwnd):
                left = max(0, len(matches) - 1)
                suffix = f" ({left} still open)." if left else "."
                return f"Closed the {chosen_label} {canon} window{suffix}"
            return f"Couldn't close that {canon} window directly — please try closing all."
        # User pivoted to an unrelated command; clear pending close cleanly.
        self._pending_close_windows = None
        return None

    def clear_history(self) -> None:
        """Reset short-term conversation memory."""
        with self._history_lock:
            self._history.clear()
            self._pending_interruption = None

    def _try_action_fast_path(self, cleaned: str) -> ResponderResult | None:
        started = time.perf_counter()
        norm = _strip_command_fillers(_strip_polite_prefix(cleaned))

        if _NOTES_COMPLAINT_OR_ABORT_RE.search(norm) and _EXPLICIT_NOTES_INTENT_RE.search(norm):
            was_active = self._notes.active_mode
            self._pause_notes_if_active()
            reply = (
                "Sorry about that — I stopped note-taking and won't add notes unless you ask."
                if was_active
                else "Understood — I won't open or add notes unless you ask."
            )
            self._emit_action("notes_action", "abort_unrequested", reply)
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-notes",
            )

        if _NOTES_STOP_RE.match(norm):
            reply = self._execute_notes_action("stop")
            self._emit_action("notes_action", "stop", reply)
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-notes",
            )

        notes_new_m = _NOTES_NEW_RE.match(norm)
        if notes_new_m:
            topic = (notes_new_m.group(1) or "").strip()
            reply = self._execute_notes_action("new", topic)
            self._emit_action("notes_action", f"new topic={topic!r}", reply)
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-notes",
            )

        if _NOTES_REORG_RE.match(norm):
            reply = self._execute_notes_action("reorganize")
            self._emit_action("notes_action", "reorganize", reply)
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-notes",
            )

        notes_start_m = _NOTES_START_RE.match(norm)
        if notes_start_m:
            note_payload = (notes_start_m.group(1) or "").strip()
            reply = self._execute_notes_action("start", note_payload)
            self._emit_action("notes_action", f"start content={note_payload[:60]!r}", reply)
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-notes",
            )

        if _SKIP_AD_RE.match(norm):
            snap = self._screen.latest() if self._screen is not None else None
            yt_in_browser = bool(
                self._browser is not None
                and (
                    (
                        callable(getattr(self._browser, "has_site_tab", None))
                        and self._browser.has_site_tab("youtube.com")
                    )
                    or "youtube" in norm.lower()
                    or "ad" in norm.lower()
                    or (
                        snap is not None
                        and "youtube" in (snap.foreground_title + snap.browser_url).lower()
                    )
                )
            )
            if yt_in_browser and self._browser is not None:
                self._pause_notes_if_active()
                self._emit_progress("Skipping YouTube ad...")
                reply = self._browser.skip_youtube_ad()
                self._emit_action("browser_skip_ad", norm[:40], reply)
                self._record_turn(cleaned, reply)
                return ResponderResult(
                    reply=reply,
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    model="local-browser",
                )
            if (
                snap is not None
                and "youtube" in snap.foreground_title.lower()
                and self._screen is not None
            ):
                self._pause_notes_if_active()
                reply = self._screen.click_uia_match("Skip")
                self._emit_action("screen_click", "Skip", reply)
                self._record_turn(cleaned, reply)
                return ResponderResult(
                    reply=reply,
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    model="local-screen",
                )

            if (
                self._browser is None
                and self._mcp is not None
                and self._mcp.playwright_enabled
            ):
                self._pause_notes_if_active()
                self._emit_progress("Skipping YouTube ad...")
                raw = self._mcp.call_tool("browser_click", {"target": "Skip"})
                reply = self._format_browser_spoken_reply("Skipped the ad.", raw)
                self._emit_action("browser_skip_ad", norm[:40], reply[:120])
                self._record_turn(cleaned, reply)
                return ResponderResult(
                    reply=reply,
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    model="local-browser",
                )

        use_pw_mcp = bool(
            self._browser is None and self._mcp is not None and self._mcp.playwright_enabled
        )

        win_cmd = self._dispatch_window_command(norm)
        if win_cmd is not None:
            self._pause_notes_if_active()
            w_act, w_target, reply = win_cmd
            self._emit_action(f"window_{w_act}", f"target={w_target!r}", reply)
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-window",
            )

        if (self._browser is not None or use_pw_mcp):
            nav_cmd_m = _BROWSER_NAV_CMD_RE.match(norm)
            if nav_cmd_m:
                self._pause_notes_if_active()
                nav_word = (nav_cmd_m.group(1) or nav_cmd_m.group(2) or "").lower()
                if self._browser is not None:
                    if nav_word in {"back", "forward"}:
                        reply = self._browser.paginate(
                            "previous" if nav_word == "back" else "next"
                        )
                    else:
                        reply = self._browser.open_browser("")
                else:
                    assert self._mcp is not None
                    if nav_word == "back":
                        raw = self._mcp.call_tool("browser_navigate_back", {})
                        if "MCP tool error:" in raw:
                            raw = self._mcp.call_tool(
                                "browser_press_key", {"key": "Alt+ArrowLeft"}
                            )
                        reply = self._format_browser_spoken_reply("Went back in Chrome.", raw)
                    elif nav_word == "forward":
                        raw = self._mcp.call_tool(
                            "browser_press_key", {"key": "Alt+ArrowRight"}
                        )
                        reply = self._format_browser_spoken_reply("Went forward in Chrome.", raw)
                    else:
                        raw = self._mcp.call_tool("browser_press_key", {"key": "F5"})
                        reply = self._format_browser_spoken_reply("Refreshed the page.", raw)
                self._emit_action("browser_nav", f"cmd={nav_word}", reply[:120])
                self._record_turn(cleaned, reply)
                return ResponderResult(
                    reply=reply,
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    model="local-browser",
                )

            if _REOPEN_TAB_RE.match(norm) and use_pw_mcp:
                assert self._mcp is not None
                raw = self._mcp.call_tool("browser_press_key", {"key": "Control+Shift+t"})
                reply = self._format_browser_spoken_reply("Reopened the closed tab.", raw)
                self._emit_action("browser_tab", "reopen closed tab", reply[:120])
                self._record_turn(cleaned, reply)
                return ResponderResult(
                    reply=reply,
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    model="local-browser",
                )

        zoom_m = _ZOOM_CMD_RE.match(norm)
        if zoom_m:
            z_dir = (zoom_m.group(1) or "reset").lower()
            snap_z = self._screen.latest() if self._screen is not None else None
            use_pw_zoom = bool(
                use_pw_mcp and (snap_z is None or snap_z.is_browser_foreground)
            )
            if use_pw_zoom and self._mcp is not None:
                key = "Control+Equal" if z_dir == "in" else (
                    "Control+Minus" if z_dir == "out" else "Control+0"
                )
                raw = self._mcp.call_tool("browser_press_key", {"key": key})
                reply = self._format_browser_spoken_reply(
                    f"Zoomed {z_dir}." if z_dir != "reset" else "Reset zoom.", raw
                )
            else:
                hk = "ctrl+=" if z_dir == "in" else ("ctrl+-" if z_dir == "out" else "ctrl+0")
                reply = (
                    send_desktop_hotkey(hk)
                    if sys.platform == "win32"
                    else f"Requested zoom {z_dir}."
                )
            self._emit_action("zoom", f"dir={z_dir}", reply[:120])
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-browser" if use_pw_zoom else "local-app",
            )

        def _fast_open_url(
            url: str, action_detail: str, spoken_summary: str | None = None
        ) -> ResponderResult:
            self._pause_notes_if_active()
            if self._browser is not None:
                reply = self._browser.open_browser(url)
                action_out = reply[:120]
            else:
                assert self._mcp is not None
                raw = self._mcp.call_tool("browser_navigate", {"url": url})
                if self._screen is not None:
                    with contextlib.suppress(Exception):
                        self._screen.refresh_now(force_uia=False)
                host = url.removeprefix("https://www.").removeprefix("https://").split("/")[0]
                summary = spoken_summary or f"Opened {host} in Chrome."
                reply = self._format_browser_spoken_reply(summary, raw)
                action_out = raw[:120]
            self._emit_action("browser_open", action_detail, action_out)
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-browser",
            )

        if _NEW_WINDOW_RE.match(norm) and self._browser is not None:
            self._pause_notes_if_active()
            self._emit_progress("Opening new Chrome window...")
            reply = self._browser.open_browser("", new_window=True)
            self._emit_action("browser_open", "new_window=True", reply)
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-browser",
            )

        if _NEW_TAB_RE.match(norm) and (self._browser is not None or use_pw_mcp):
            self._pause_notes_if_active()
            self._emit_progress("Opening a new browser tab.")
            if self._browser is not None:
                reply = self._browser.open_browser("", new_tab=True)
                action_out = reply[:120]
            else:
                assert self._mcp is not None
                raw = self._mcp.call_tool("browser_tabs", {"action": "new"})
                reply = self._format_browser_spoken_reply("Opened a new browser tab.", raw)
                action_out = raw[:120]
            self._emit_action("browser_open", "new_tab=True", action_out)
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-browser",
            )

        comp_m = _COMPOUND_SEARCH_RE.match(norm)
        if comp_m and (self._browser is not None or use_pw_mcp):
            self._pause_notes_if_active()
            raw_site = comp_m.group(1).lower()
            site = None if raw_site in {"browser", "chrome", "google chrome", "edge"} else raw_site
            if site is None:
                site = self._infer_active_search_site(norm)
            query = _ACTION_FILLER_TAIL_RE.sub("", comp_m.group(2)).strip()
            engine = self._default_search_engine()
            label = (site or engine).title()
            self._emit_progress(f"Searching {label} for {query}.")
            if self._browser is not None:
                reply = self._browser.search(query, site=site)
                action_out = reply[:120]
            else:
                assert self._mcp is not None
                raw = self._mcp.call_tool(
                    "browser_navigate",
                    {"url": self._mcp_search_url(query, site, default_engine=engine)},
                )
                if self._screen is not None:
                    with contextlib.suppress(Exception):
                        self._screen.refresh_now(force_uia=False)
                reply = self._format_browser_spoken_reply(
                    f"Searching {label} for {query}.", raw
                )
                action_out = raw[:120]
            self._emit_action(
                "browser_search",
                f"site={site or 'active/google'} query={query!r}",
                action_out,
            )
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-browser",
            )

        site_m = _SITE_SEARCH_RE.match(norm)
        if site_m and (self._browser is not None or use_pw_mcp):
            self._pause_notes_if_active()
            site = site_m.group(1).lower()
            query = _ACTION_FILLER_TAIL_RE.sub("", site_m.group(2)).strip()
            self._emit_progress(f"Searching {site.title()} for {query}.")
            if self._browser is not None:
                reply = self._browser.search(query, site=site)
                action_out = reply[:120]
            else:
                assert self._mcp is not None
                raw = self._mcp.call_tool(
                    "browser_navigate", {"url": self._mcp_search_url(query, site)}
                )
                if self._screen is not None:
                    with contextlib.suppress(Exception):
                        self._screen.refresh_now(force_uia=False)
                reply = self._format_browser_spoken_reply(
                    f"Searching {site.title()} for {query}.", raw
                )
                action_out = raw[:120]
            self._emit_action("browser_search", f"site={site} query={query!r}", action_out)
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-browser",
            )

        on_site_m = _ON_SITE_SEARCH_RE.match(norm)
        if on_site_m and (self._browser is not None or use_pw_mcp):
            self._pause_notes_if_active()
            query = on_site_m.group(1)
            site = on_site_m.group(2).lower()
            self._emit_progress(f"Searching {site.title()} for {query}.")
            if self._browser is not None:
                reply = self._browser.search(query, site=site)
                action_out = reply[:120]
            else:
                assert self._mcp is not None
                raw = self._mcp.call_tool(
                    "browser_navigate", {"url": self._mcp_search_url(query, site)}
                )
                if self._screen is not None:
                    with contextlib.suppress(Exception):
                        self._screen.refresh_now(force_uia=False)
                reply = self._format_browser_spoken_reply(
                    f"Searching {site.title()} for {query}.", raw
                )
                action_out = raw[:120]
            self._emit_action("browser_search", f"site={site} query={query!r}", action_out)
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-browser",
            )

        gen_m = _GENERIC_SEARCH_RE.match(norm)
        if gen_m and (self._browser is not None or use_pw_mcp):
            self._pause_notes_if_active()
            query = _ACTION_FILLER_TAIL_RE.sub("", gen_m.group(1)).strip()
            active_site = self._infer_active_search_site(norm)
            engine = self._default_search_engine()
            label = (active_site or engine).title()
            self._emit_progress(f"Searching {label} for {query}.")
            if self._browser is not None:
                reply = self._browser.search(query, site=active_site)
                action_out = reply[:120]
            else:
                assert self._mcp is not None
                raw = self._mcp.call_tool(
                    "browser_navigate",
                    {"url": self._mcp_search_url(query, active_site, default_engine=engine)},
                )
                if self._screen is not None:
                    with contextlib.suppress(Exception):
                        self._screen.refresh_now(force_uia=False)
                reply = self._format_browser_spoken_reply(
                    f"Searching {label} for {query}.", raw
                )
                action_out = raw[:120]
            self._emit_action(
                "browser_search", f"site={active_site or engine} query={query!r}", action_out
            )
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-browser",
            )

        if _CLOSE_TAB_RE.match(norm) and (self._browser is not None or use_pw_mcp):
            self._pause_notes_if_active()
            if self._browser is not None:
                reply = self._browser.close_current_tab()
                action_out = reply[:120]
            else:
                assert self._mcp is not None
                raw = self._mcp.call_tool("browser_tabs", {"action": "close"})
                reply = self._format_browser_spoken_reply("Closed the tab.", raw)
                action_out = raw[:120]
            self._emit_action("browser_tab", "close tab", action_out)
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-browser",
            )

        tab_m = _SWITCH_TAB_RE.match(norm)
        if tab_m and (self._browser is not None or use_pw_mcp):
            self._pause_notes_if_active()
            target_tab = (tab_m.group(1) or tab_m.group(2) or "next").strip()
            if self._browser is not None:
                reply = self._browser.switch_tab(target_tab)
            else:
                reply = self._switch_mcp_tab(target_tab)
            self._emit_action("browser_tab", f"switch={target_tab}", reply[:120])
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-browser",
            )

        if _VOICE_ENROLL_RE.match(norm) and self._voice_enroller is not None:
            reply = self._voice_enroller()
            self._emit_action("voice_enroll", "learn user voice", reply)
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-voice",
            )

        if _VOICE_RESET_RE.match(norm) and self._voice_resetter is not None:
            reply = self._voice_resetter()
            self._emit_action("voice_reset", "clear user voiceprint", reply)
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-voice",
            )

        scroll_m = _SCROLL_RE.match(norm)
        repeat_scroll = self._last_scroll_dir is not None and _REPEAT_SCROLL_RE.match(norm)
        if scroll_m or repeat_scroll:
            raw_dir = (
                (scroll_m.group(1) or scroll_m.group(2) or "down")
                if scroll_m
                else (self._last_scroll_dir or "down")
            ).lower()
            direction = raw_dir.replace("to the ", "").strip()
            modifier = (scroll_m.group(3) or "").lower() if scroll_m else norm.lower()
            amount = 0.48 if any(w in modifier for w in ("little", "bit")) else 0.85
            snap = self._screen.latest() if self._screen is not None else None
            browser_running = bool(
                self._browser is not None
                and getattr(self._browser, "is_running", lambda: True)()
            )
            use_foreground_os = bool(
                snap is not None
                and snap.foreground_hwnd
                and not snap.is_browser_foreground
                and not browser_running
            )
            if self._browser is not None and browser_running and not (
                snap is not None and snap.foreground_hwnd and not snap.is_browser_foreground
            ):
                reply = (
                    self._browser.scroll(direction, amount=amount)
                    if callable(getattr(self._browser, "capture_screen_context", None))
                    else self._browser.scroll(direction)
                )
                self._emit_action("browser_scroll", f"direction={direction}", reply)
                model_used = "local-browser"
            elif use_pw_mcp and self._mcp is not None and (
                snap is None
                or not snap.foreground_hwnd
                or snap.is_browser_foreground
                or "chrome" in norm.lower()
            ):
                key_map = {
                    "up": "PageUp",
                    "down": "PageDown",
                    "top": "Home",
                    "bottom": "End",
                }
                raw = self._mcp.call_tool(
                    "browser_press_key", {"key": key_map.get(direction, "PageDown")}
                )
                reply = self._format_browser_spoken_reply(f"Scrolled {direction}.", raw)
                self._emit_action("browser_scroll", f"direction={direction}", reply[:120])
                model_used = "local-browser"
            elif self._screen is not None and (use_foreground_os or snap is not None):
                reply = self._screen.scroll_active(direction)
                self._emit_action("screen_scroll", f"direction={direction}", reply)
                model_used = "local-screen"
            elif self._browser is not None:
                reply = self._browser.scroll(direction)
                self._emit_action("browser_scroll", f"direction={direction}", reply)
                model_used = "local-browser"
            else:
                return None
            self._last_scroll_dir = direction
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model=model_used,
            )

        page_m = _PAGINATE_RE.match(norm)
        if page_m and self._browser is not None:
            self._pause_notes_if_active()
            direction = page_m.group(1) or page_m.group(2) or page_m.group(3) or "next"
            reply = self._browser.paginate(direction)
            self._emit_action("browser_paginate", f"direction={direction}", reply)
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-browser",
            )

        count_m = _OPEN_COUNT_RE.match(norm)
        if count_m:
            raw_cnt_tgt = _singular_app_name(_clean_action_target(count_m.group(1)))
            if raw_cnt_tgt in _KNOWN_APPS or raw_cnt_tgt in _BROWSER_APP_NAMES:
                matches = self._window_lister(raw_cnt_tgt)
                n_open = len(matches)
                if n_open == 0:
                    reply = f"No, there are no {raw_cnt_tgt} windows open right now."
                elif n_open == 1:
                    reply = f"There is 1 {raw_cnt_tgt} window open right now."
                else:
                    reply = f"Yes, there are {n_open} {raw_cnt_tgt} windows open right now."
                self._emit_action("window_count", f"app={raw_cnt_tgt} count={n_open}", reply)
                self._record_turn(cleaned, reply)
                return ResponderResult(
                    reply=reply,
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    model="local-app",
                )

        switch_m = _SWITCH_APP_RE.match(norm)
        if switch_m and not (
            (self._notes.active_mode or self._notes.has_active_note())
            and _NOTE_POINTER_REF_RE.search(norm)
        ):
            raw_sw = (
                switch_m.group(1)
                or switch_m.group(2)
                or switch_m.group(3)
                or switch_m.group(4)
                or ""
            ).strip()
            cleaned_sw = _singular_app_name(_clean_action_target(raw_sw))
            is_compound_switch = bool(re.search(r"\b(?:and|then)\b", raw_sw, re.IGNORECASE))
            if (
                not is_compound_switch
                and (
                    cleaned_sw in _KNOWN_APPS
                    or cleaned_sw in _BROWSER_APP_NAMES
                    or cleaned_sw in _WEB_SITES
                    or cleaned_sw in {"browser", "other browser", "notes", "note", "my notes"}
                    or "." in cleaned_sw
                    or (
                        self._browser is not None
                        and callable(getattr(self._browser, "has_site_tab", None))
                        and self._browser.has_site_tab(cleaned_sw)
                    )
                )
            ):
                act_kind, reply = self._switch_to_target(cleaned_sw or raw_sw)
                self._emit_action(act_kind, f"target={raw_sw!r}", reply)
                self._record_turn(cleaned, reply)
                return ResponderResult(
                    reply=reply,
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    model="local-notes" if act_kind == "notes_action" else "local-app",
                )

        play_m = _PLAY_RESULT_RE.match(norm)
        if play_m and (self._browser is not None or use_pw_mcp):
            self._pause_notes_if_active()
            ordinal_word = (play_m.group(1) or play_m.group(2) or "first").lower()
            ord_idx = parse_ordinal_word(ordinal_word) or 1
            if self._browser is not None:
                reply = self._browser.click_target(ordinal_word)
                detail = f"target={ordinal_word!r}"
            else:
                self._emit_progress("Checking the items on your Chrome screen.")
                _handled, reply = self._mcp_play_or_click_target(
                    "", ordinal=ord_idx, prefer_media=True, explicit_on_screen=True
                )
                detail = f"ordinal={ord_idx}"
            self._emit_action("browser_click", detail, reply[:120])
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-browser",
            )

        if _DISMISS_POPUP_RE.match(norm) and self._screen is not None:
            reply = self._screen.dismiss_foreground_popup()
            self._emit_action("screen_dismiss", norm[:60], reply)
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-screen",
            )

        quoted_tile_m = _PLAY_QUOTED_TILE_RE.match(norm)
        if quoted_tile_m and (self._browser is not None or use_pw_mcp):
            tile_target = _clean_action_target(quoted_tile_m.group(1))
            if tile_target:
                self._pause_notes_if_active()
                if self._browser is not None:
                    reply = self._browser.click_target(tile_target)
                else:
                    self._emit_progress(f"Finding {tile_target} on your screen.")
                    _handled, reply = self._mcp_play_or_click_target(
                        tile_target,
                        ordinal=parse_ordinal_word(norm),
                        prefer_media=True,
                        explicit_on_screen=True,
                    )
                self._emit_action("browser_click", f"target={tile_target!r}", reply[:120])
                self._record_turn(cleaned, reply)
                return ResponderResult(
                    reply=reply,
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    model="local-browser",
                )

        named_play_m = _NAMED_PLAY_RE.match(norm)
        if named_play_m and (self._browser is not None or use_pw_mcp):
            raw_play = named_play_m.group(1) or named_play_m.group(2) or ""
            ord_hint = parse_ordinal_word(norm)
            cleaned_inner = re.sub(
                r"^(?:the\s+|that\s+)?(?:(?:first|1st|second|2nd|third|3rd|fourth|4th|"
                r"fifth|5th|sixth|6th|seventh|7th|eighth|8th|ninth|9th|tenth|10th)\s+)?"
                r"(?:(?:youtube|top|suggested|next)\s+)?"
                r"(?:song|video|track|tile|card|clip|result|link|item|one)\s+"
                r"(?:(?:that\s+)?(?:has|says|saying|called|named|about|with|titled|from|by|featuring|starring|having)\s+)?",
                "",
                raw_play.strip(),
                flags=re.IGNORECASE,
            ).strip()
            target_desc = _clean_action_target(cleaned_inner or raw_play)
            if target_desc and target_desc.lower() not in {
                "music",
                "some music",
                "something",
                "anything",
                "a song",
                "a video",
            }:
                self._pause_notes_if_active()
                if self._browser is not None:
                    reply = self._browser.click_target(target_desc)
                else:
                    self._emit_progress(f"Looking for {target_desc} on your screen.")
                    _handled, reply = self._mcp_play_or_click_target(
                        target_desc,
                        ordinal=ord_hint,
                        prefer_media=True,
                        explicit_on_screen=True,
                    )
                self._emit_action("browser_click", f"target={target_desc!r}", reply[:120])
                self._record_turn(cleaned, reply)
                return ResponderResult(
                    reply=reply,
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    model="local-browser",
                )

        calc_m = _OPEN_CALC_MATH_RE.match(norm)
        calc_spoken: tuple[str, str] | None = None
        calc_visible = False
        calc_active = self._is_calculator_active(norm)
        if calc_m:
            raw_expr = calc_m.group(1) or calc_m.group(2) or calc_m.group(3) or ""
            calc_spoken = _parse_spoken_math(raw_expr)
            if calc_spoken is None and calc_active:
                calc_spoken = _parse_calc_followup(raw_expr)
        elif self._screen is not None and calc_active:
            snap_calc = self._screen.latest()
            calc_visible = (
                "calculator" in norm.lower()
                or "calculator" in (snap_calc.foreground_title or "").lower()
                or any("calculator" in w.lower() for w in snap_calc.open_windows)
            )
            tail_clauses = re.split(
                r"\b(?:show me|i meant|meant|calculate|compute|solve|do|what is)\b",
                norm,
                flags=re.IGNORECASE,
            )
            if len(tail_clauses) > 1:
                calc_spoken = _parse_spoken_math(tail_clauses[-1])
            if calc_spoken is None:
                calc_spoken = _parse_spoken_math(norm)
            if calc_spoken is None:
                calc_spoken = _parse_calc_followup(norm)
        if calc_spoken is not None and self._screen is not None:
            self._pause_notes_if_active()
            key_seq, display_expr = calc_spoken
            progress_msg = (
                f"Checking Calculator on your screen for {display_expr}."
                if (calc_visible or calc_active)
                else f"Opening Calculator for {display_expr}."
            )
            self._emit_progress(progress_msg)
            reply = self._screen.run_calculator_expression(
                key_seq, display_expr, self._app_opener
            )
            res_num = _extract_calc_result(reply)
            if res_num is not None:
                self._last_calc_state = (display_expr, res_num)
            self._emit_action("desktop_calc", f"expr={display_expr}", reply)
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-app",
            )

        app_type_m = _OPEN_APP_TYPE_RE.match(norm)
        if app_type_m and self._screen is not None:
            app_name = app_type_m.group(1)
            text_val = app_type_m.group(2).strip()
            if text_val:
                self._emit_progress(f"Opening {app_name} and typing...")
                reply = self._screen.open_and_type(app_name, text_val, self._app_opener)
                self._emit_action("desktop_type", f"app={app_name} text={text_val!r}", reply)
                self._record_turn(cleaned, reply)
                return ResponderResult(
                    reply=reply,
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    model="local-app",
                )

        open_m = _OPEN_URL_RE.match(norm)
        if open_m:
            raw_open_arg = open_m.group(1).strip()
            wants_fullscreen_open = bool(
                re.search(r"\bin\s+(?:full\s*screen|fullscreen)(?:\s+mode)?$", raw_open_arg, re.I)
            )
            cleaned_open_arg = re.sub(
                r"\s*\bin\s+(?:full\s*screen|fullscreen)(?:\s+mode)?$",
                "",
                raw_open_arg,
                flags=re.IGNORECASE,
            ).strip()
            target = _clean_action_target(cleaned_open_arg or raw_open_arg)
            low = target.lower()
            if (
                (self._browser is not None or use_pw_mcp)
                and (
                    low in _BROWSER_APP_NAMES
                    or low in _WEB_SITES
                    or "." in low
                    or low.startswith(("http://", "https://"))
                )
            ):
                if self._browser is not None:
                    self._pause_notes_if_active()
                    site_target = "" if low in _BROWSER_APP_NAMES else target
                    self._emit_progress(f"Opening {site_target or 'Chrome'}...")
                    reply = self._browser.open_browser(site_target)
                    if wants_fullscreen_open:
                        control_desktop_window("chrome", "fullscreen")
                    self._emit_action("browser_open", f"target={site_target or 'default'}", reply)
                    self._record_turn(cleaned, reply)
                    return ResponderResult(
                        reply=reply,
                        latency_ms=(time.perf_counter() - started) * 1000.0,
                        model="local-browser",
                    )
                nav_url = self._resolve_mcp_target_url("" if low in _BROWSER_APP_NAMES else target)
                nice_name = "Chrome" if low in _BROWSER_APP_NAMES else target
                self._emit_progress(f"Opening {nice_name} in Chrome.")
                res_open = _fast_open_url(
                    nav_url, f"target={nav_url}", f"Opened {nice_name} in Chrome."
                )
                if wants_fullscreen_open:
                    control_desktop_window("chrome", "fullscreen")
                return res_open
            if (self._browser is not None or use_pw_mcp) and low in _KNOWN_WEB_SERVICE_URLS:
                svc_label, svc_url = _KNOWN_WEB_SERVICE_URLS[low]
                self._emit_progress(f"Opening {svc_label} in Chrome.")
                return _fast_open_url(
                    svc_url, f"target={svc_url}", f"Opened {svc_label} in Chrome."
                )
            if low in _KNOWN_APPS or len(low.split()) <= 3:
                self._pause_notes_if_active()
                self._emit_progress(f"Checking for {target} on your PC.")
                reply = self._app_opener(target)
                if not reply.startswith("I couldn't find"):
                    self._emit_action("open_app", f"app={target}", reply)
                    self._record_turn(cleaned, reply)
                    return ResponderResult(
                        reply=reply,
                        latency_ms=(time.perf_counter() - started) * 1000.0,
                        model="local-app",
                    )

        # Compound close commands e.g. "close the notes, close the calculator please"
        if re.match(r"^close\b", norm, re.IGNORECASE) and ("," in norm or " and " in norm.lower()):
            segments = [
                _clean_action_target(re.sub(r"^(?:close|the)\s+", "", seg.strip(), flags=re.I))
                for seg in re.split(r"\s*,\s*|\s+\band\b\s+", norm, flags=re.IGNORECASE)
                if seg.strip()
            ]
            mapped_targets: list[str] = []
            for seg in segments:
                low_seg = _singular_app_name(seg)
                if low_seg in {"note", "notes", "node", "nodes"}:
                    low_seg = "notepad"
                if low_seg in _KNOWN_APPS or low_seg in _BROWSER_APP_NAMES:
                    mapped_targets.append(low_seg)
            if len(mapped_targets) >= 2:
                replies: list[str] = []
                for tgt_item in mapped_targets:
                    if tgt_item == "notepad":
                        self._pause_notes_if_active()
                    if tgt_item in _BROWSER_APP_NAMES:
                        if self._browser is not None:
                            self._browser.close()
                            replies.append("Closed Chrome.")
                        elif use_pw_mcp and self._mcp is not None:
                            self._mcp.call_tool("browser_close", {})
                            replies.append("Closed Chrome.")
                        else:
                            replies.append(self._app_closer(tgt_item))
                    else:
                        _k, single_msg = self._close_target_with_disambiguation(
                            tgt_item, close_all=False
                        )
                        replies.append(single_msg)
                combined_reply = " ".join(replies)
                self._emit_action(
                    "close_app", f"apps={','.join(mapped_targets)}", combined_reply[:120]
                )
                self._record_turn(cleaned, combined_reply)
                return ResponderResult(
                    reply=combined_reply,
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    model="local-app",
                )

        close_m = _CLOSE_APP_RE.match(norm)
        if close_m:
            raw_close_arg = close_m.group(1).strip()
            close_all = bool(re.match(r"^(?:all(?:\s+of\s+the)?|both)\s+", raw_close_arg, re.I))
            stripped_close_arg = re.sub(
                r"^(?:all(?:\s+of\s+the)?|both)\s+", "", raw_close_arg, flags=re.I
            )
            app_target = _clean_action_target(stripped_close_arg)
            low_close = _singular_app_name(app_target)
            if low_close in {"note", "notes", "node", "nodes"}:
                low_close = "notepad"
            if low_close in _BROWSER_APP_NAMES:
                self._pause_notes_if_active()
                use_live_win = (
                    self._app_closer is close_desktop_app
                    or self._window_lister is not list_matching_windows
                )
                matches = (
                    self._window_lister("edge" if "edge" in low_close else "chrome")
                    if use_live_win
                    else []
                )
                if len(matches) >= 2 and not close_all:
                    _kind, reply = self._close_target_with_disambiguation(
                        "edge" if "edge" in low_close else "chrome", close_all=False
                    )
                    self._emit_action("close_app", f"app={app_target}", reply[:120])
                    self._record_turn(cleaned, reply)
                    return ResponderResult(
                        reply=reply,
                        latency_ms=(time.perf_counter() - started) * 1000.0,
                        model="local-browser",
                    )
                if self._browser is not None:
                    self._browser.close()
                    reply = "Closed Chrome."
                elif use_pw_mcp and self._mcp is not None:
                    raw = self._mcp.call_tool("browser_close", {})
                    if "MCP tool error:" in raw:
                        reply = self._app_closer(
                            "edge" if "edge" in low_close else "chrome"
                        )
                    else:
                        reply = self._format_browser_spoken_reply("Closed Chrome.", raw)
                else:
                    reply = self._app_closer("edge" if "edge" in low_close else "chrome")
                self._emit_action("close_app", f"app={app_target}", reply[:120])
                self._record_turn(cleaned, reply)
                return ResponderResult(
                    reply=reply,
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    model="local-browser",
                )
            if low_close in _KNOWN_APPS:
                if low_close == "notepad":
                    self._pause_notes_if_active()
                _kind, reply = self._close_target_with_disambiguation(
                    low_close, close_all=close_all
                )
                self._emit_action("close_app", f"app={low_close}", reply)
                self._record_turn(cleaned, reply)
                return ResponderResult(
                    reply=reply,
                    latency_ms=(time.perf_counter() - started) * 1000.0,
                    model="local-app",
                )

        click_m = _CLICK_RE.match(norm)
        if click_m and (self._browser is not None or self._screen is not None):
            target_label = _clean_action_target(click_m.group(1))
            click_ord = parse_ordinal_word(target_label)
            stripped_ord_query = re.sub(
                r"^(?:the\s+|that\s+)?(?:first|1st|second|2nd|third|3rd|fourth|4th|"
                r"fifth|5th|sixth|6th|seventh|7th|eighth|8th|ninth|9th|tenth|10th)\s+"
                r"(?:(?:youtube|top|suggested|next)\s+)?"
                r"(?:song|video|track|tile|card|clip|result|link|item|one|option)?$",
                "",
                target_label.strip(),
                flags=re.IGNORECASE,
            ).strip()
            click_query = "" if (click_ord is not None and not stripped_ord_query) else target_label
            snap = self._screen.latest() if self._screen is not None else None
            prefer_uia = bool(
                self._screen is not None
                and snap is not None
                and snap.foreground_hwnd
                and not snap.is_browser_foreground
            )
            if prefer_uia and self._screen is not None:
                reply = self._screen.click_uia_match(target_label)
                if reply.startswith("I couldn't find") and self._browser is not None:
                    br_reply = self._browser.click_target(target_label)
                    if not br_reply.startswith("I couldn't find"):
                        reply = br_reply
                        model_used = "local-browser"
                        self._emit_action("browser_click", f"target={target_label!r}", reply)
                    else:
                        self._emit_action("screen_click", f"target={target_label!r}", reply)
                        model_used = "local-screen"
                elif (
                    reply.startswith("I couldn't find")
                    and use_pw_mcp
                    and self._mcp is not None
                    and self._mcp.playwright_active
                ):
                    handled, mcp_reply = self._mcp_play_or_click_target(
                        click_query,
                        ordinal=click_ord,
                        prefer_media=False,
                        explicit_on_screen=True,
                    )
                    if handled and not mcp_reply.startswith("I looked at "):
                        reply = mcp_reply
                        model_used = "local-browser"
                        self._emit_action("browser_click", f"target={target_label!r}", reply[:120])
                    else:
                        self._emit_action("screen_click", f"target={target_label!r}", reply)
                        model_used = "local-screen"
                else:
                    self._emit_action("screen_click", f"target={target_label!r}", reply)
                    model_used = "local-screen"
            elif self._browser is not None:
                reply = self._browser.click_target(target_label)
                if reply.startswith("I couldn't find") and self._screen is not None:
                    uia_reply = self._screen.click_uia_match(target_label)
                    if not uia_reply.startswith("I couldn't find"):
                        reply = uia_reply
                self._emit_action("browser_click", f"target={target_label!r}", reply)
                model_used = "local-browser"
            elif use_pw_mcp and self._mcp is not None:
                _handled, reply = self._mcp_play_or_click_target(
                    click_query,
                    ordinal=click_ord,
                    prefer_media=False,
                    explicit_on_screen=True,
                )
                if (
                    reply.startswith(("I looked at ", "I checked ", "I couldn't find"))
                    and self._screen is not None
                ):
                    uia_reply = self._screen.click_uia_match(target_label)
                    if not uia_reply.startswith("I couldn't find"):
                        reply = uia_reply
                self._emit_action("browser_click", f"target={target_label!r}", reply[:120])
                model_used = "local-browser"
            elif self._screen is not None:
                reply = self._screen.click_uia_match(target_label)
                self._emit_action("screen_click", f"target={target_label!r}", reply)
                model_used = "local-screen"
            else:
                return None
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model=model_used,
            )

        type_m = _TYPE_TEXT_RE.match(norm)
        if type_m and self._browser is not None:
            typed_text = type_m.group(1)
            field_target = type_m.group(2)
            reply = self._browser.type_text(typed_text, target=field_target)
            self._emit_action(
                "browser_type",
                f"target={field_target or 'focused'} text={typed_text!r}",
                reply,
            )
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-browser",
            )

        if _READ_PAGE_RE.search(norm) and (
            self._screen is not None or self._browser is not None or use_pw_mcp
        ):
            summary = self._inspect_live_screen()
            self._emit_action("screen_inspect", "live screen summary", summary[:120])
            try:
                messages = self._build_messages(
                    f"User asked: {cleaned}. Live screen context:\n{summary}\n"
                    "Answer directly in 1 or 2 natural spoken sentences naming 2 or 3 specific "
                    "visible titles or controls on the screen."
                )
                resp = self._llm.chat(messages=messages, tools=None)
                reply = _strip_canned_tails(resp.content) or summary
                model_used = resp.model or "local-screen"
            except Exception:
                reply = summary
                model_used = "local-screen"
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model=model_used,
            )

        if (
            self._notes.active_mode
            and not _QUESTION_LIKE_RE.match(norm)
            and not _NOTES_COMPLAINT_OR_ABORT_RE.search(norm)
            and not _WINDOW_MAX_MIN_RE.match(norm)
            and not re.match(
                r"^(?:teach\b|save\s+a\s+skill\b|dim\b|set\s+brightness\b|"
                r"turn\s+(?:up|down)\s+volume\b|close\b|open\b|switch\b|bring\b)",
                norm,
                re.IGNORECASE,
            )
        ):
            reply = self._execute_notes_action("add", cleaned)
            self._emit_action("notes_action", f"ideate={cleaned[:60]!r}", reply)
            self._record_turn(cleaned, reply)
            return ResponderResult(
                reply=reply,
                latency_ms=(time.perf_counter() - started) * 1000.0,
                model="local-notes",
            )

        return None

    def _try_fast_path(self, cleaned: str) -> ResponderResult | None:
        if self._memory is not None and self._memory.pending_proposal() is not None:
            if _APPROVE_RE.match(cleaned):
                msg = self._memory.approve_pending() or "Saved."
                self._record_turn(cleaned, msg)
                return ResponderResult(reply=msg, latency_ms=0.2, model="local-memory")
            if _REJECT_RE.match(cleaned):
                msg = self._memory.reject_pending() or "Okay, skipped."
                self._record_turn(cleaned, msg)
                return ResponderResult(reply=msg, latency_ms=0.2, model="local-memory")
            self._memory.clear_pending()

        if self._pending_close_windows is not None:
            close_reply = self._resolve_pending_close(cleaned)
            if close_reply is not None:
                self._emit_action("close_app", "disambiguated window", close_reply[:120])
                self._record_turn(cleaned, close_reply)
                return ResponderResult(reply=close_reply, latency_ms=0.2, model="local-app")

        now = self._now_fn()
        if _TIME_QUERY_RE.search(cleaned) and not _DATE_QUERY_RE.search(cleaned):
            reply = f"It's {_format_time_spoken(now)}."
            self._record_turn(cleaned, reply)
            return ResponderResult(reply=reply, latency_ms=0.1, model="local-clock")

        if _DATE_QUERY_RE.search(cleaned):
            reply = f"Today is {_format_date_spoken(now)}."
            self._record_turn(cleaned, reply)
            return ResponderResult(reply=reply, latency_ms=0.1, model="local-clock")

        if _GREETING_RE.match(cleaned):
            hour = now.hour
            low_g = cleaned.lower()
            if "how are you" in low_g or "how's it going" in low_g:
                reply = "Doing great and ready — what would you like me to do?"
            elif "morning" in low_g:
                reply = "Good morning! How can I help?"
            elif "afternoon" in low_g:
                reply = "Good afternoon! What can I help with?"
            elif "evening" in low_g:
                reply = "Good evening! What would you like me to do?"
            elif hour < 12:
                reply = "Hey! Good morning — I'm ready when you are."
            elif hour < 18:
                reply = "Hey! I'm here and listening — what do you need?"
            else:
                reply = "Hey! I'm ready — what would you like me to do?"
            self._record_turn(cleaned, reply)
            return ResponderResult(reply=reply, latency_ms=0.1, model="local-chat")

        if _CAPABILITIES_RE.match(cleaned):
            reply = (
                "I'm Fifi — I can open and navigate Chrome websites or tabs, maximize, "
                "minimize, or switch Windows apps, run Calculator math, take structured "
                "notes in Notepad, and answer questions hands-free."
            )
            self._record_turn(cleaned, reply)
            return ResponderResult(reply=reply, latency_ms=0.1, model="local-chat")

        if self._memory is not None:
            rem_match = _REMEMBER_CMD_RE.match(cleaned)
            if rem_match:
                outcome = self._memory.remember_fact(rem_match.group(1), explicit=True)
                self._record_turn(cleaned, outcome.message)
                return ResponderResult(reply=outcome.message, latency_ms=0.2, model="local-memory")

            fgt_match = _FORGET_CMD_RE.match(cleaned)
            if fgt_match:
                outcome = self._memory.propose_update(
                    "forget", "forget", fgt_match.group(1), explicit=True
                )
                self._record_turn(cleaned, outcome.message)
                return ResponderResult(reply=outcome.message, latency_ms=0.2, model="local-memory")

            if _WHAT_REMEMBER_RE.search(cleaned):
                reply = self._memory.describe_for_user()
                self._record_turn(cleaned, reply)
                return ResponderResult(reply=reply, latency_ms=0.2, model="local-memory")

        if _FEEDBACK_QUERY_RE.match(cleaned):
            reply = self._improvements.summarize_open_for_speech()
            self._record_turn(cleaned, reply)
            return ResponderResult(reply=reply, latency_ms=0.2, model="local-rsi")

        issue_m = _LOG_ISSUE_RE.match(cleaned)
        if issue_m:
            detail_txt = issue_m.group(1).strip()
            self._improvements.record(
                ImprovementEntry(
                    kind="capability_gap",
                    prompt=cleaned,
                    diagnosis=detail_txt,
                    suggested_fix=detail_txt,
                    target_layer="code",
                )
            )
            reply = (
                "Logged that improvement note for Antigravity — you can inspect it with "
                "fifi feedback or ask Antigravity to fix my queue."
            )
            self._record_turn(cleaned, reply)
            return ResponderResult(reply=reply, latency_ms=0.2, model="local-rsi")

        return self._try_action_fast_path(cleaned)

    def _learn_implicit_from_utterance(self, cleaned: str) -> MemoryOutcome | None:
        """Detect implicit habits, style choices, and first-go behavioral rules in <0.5 ms."""
        if self._memory is None:
            return None

        style_m = _PREF_STYLE_RE.search(cleaned)
        if style_m:
            style = (style_m.group(1) or style_m.group(2) or "concise").lower()
            return self._memory.set_preference(
                "style",
                f"{style}, natural, conversational",
                explicit=False,
            )

        browser_m = _PREF_BROWSER_RE.search(cleaned)
        if browser_m:
            return self._memory.set_preference(
                "browser",
                browser_m.group(1).title(),
                explicit=False,
            )

        editor_m = _PREF_EDITOR_RE.search(cleaned)
        if editor_m:
            return self._memory.set_preference(
                "editor",
                editor_m.group(1),
                explicit=False,
            )

        rule_m = _RULE_CUE_RE.match(cleaned)
        if rule_m:
            return self._memory.add_rule(cleaned, explicit=False)

        return None

    def _build_messages(self, cleaned: str) -> list[ChatMessage]:
        now = self._now_fn()
        personalization = self._memory.render_prompt_context() if self._memory else ""
        screen_ctx = ""
        active_app = ""
        active_url = ""
        open_wins: list[str] = []
        if self._screen is not None:
            snap = self._screen.latest()
            if snap.captured_at > 0.0:
                screen_ctx = (
                    f"\nCurrent screen observation:\n{snap.compact_summary(max_elements=24)}\n"
                )
                active_app = f"{snap.foreground_title} {snap.foreground_process}".strip()
                active_url = snap.browser_url
                open_wins = list(snap.open_windows)
        skills_ctx = self._skills.select_prompt_context(
            cleaned,
            active_app=active_app,
            active_url=active_url,
            open_windows=open_wins,
            max_chars=1250,
        )
        if self._mcp is not None and skills_ctx:
            skills_ctx = self._adapt_skills_ctx_for_mcp(skills_ctx)
        note_ctx = self._notes.prompt_summary()
        with self._history_lock:
            hist_msgs = list(self._history)
            interr = dict(self._pending_interruption) if self._pending_interruption else None
        interr_ctx = ""
        if interr is not None:
            spoken_part = interr.get("spoken_so_far") or "(nothing spoken aloud yet)"
            interr_ctx = (
                "LIVE INTERRUPTION CONTEXT: The user interrupted your previous response to "
                f"{interr.get('prior_prompt', '')!r} after you said: {spoken_part!r}. "
                "Synthesize BOTH what the user said before and what they just said now, reach a "
                "clear conclusion, and respond directly or take the updated action."
            )
        calc_state_ctx = (
            f"Last Calculator action: expression={self._last_calc_state[0]} "
            f"| result={self._last_calc_state[1]}"
            if (self._last_calc_state is not None and self._is_calculator_active(cleaned))
            else ""
        )
        extra_blocks = "\n".join(
            b for b in (skills_ctx, note_ctx, calc_state_ctx, interr_ctx) if b
        )
        extra_section = f"\n{extra_blocks}\n" if extra_blocks else ""
        mcp_guidance = (
            " MCP TOOLS ACTIVE: For Chrome/web tasks use browser_* (@playwright/mcp: "
            "inspect with browser_snapshot or browser_find, then click/type using the ref ID "
            'target such as "e13"). For desktop windows/apps use win_* (Windows-MCP: inspect '
            "with win_snapshot, click/type by integer label ID, win_app with modes launch, "
            "switch, maximize, minimize, restore, or fullscreen, "
            "win_shortcut for hotkeys, or desktop_calc for math)."
            if self._mcp is not None
            else ""
        )
        system_prompt = (
            "You are Fifi, a hyper-personalized hands-free desktop problem-solver on Windows. "
            f"Local date/time: {_format_date_spoken(now)} at {_format_time_spoken(now)} "
            f"(OS: {platform.system()} {platform.release()}). "
            f"{personalization}{screen_ctx}{extra_section} "
            "Speak directly in 1 or 2 natural spoken sentences like a real person talking live. "
            "You can operate ANY Windows app or website independently using universal OS logic: "
            "inspect live controls first, navigate standard menus/tabs/buttons/shortcuts "
            "(Ctrl+F find, Ctrl+S save, Alt+F4 close, F11 fullscreen, Ctrl+W close tab, "
            "context menus, Settings), act via UI tools, and verify the resulting state. "
            "If an app control, shortcut, or workflow is unfamiliar or fails, use web_research "
            "to look it up silently without disturbing Chrome, try the researched steps on screen, "
            "and save repeatable workflows with teach_skill. "
            "You also handle Calculator math, Notepad ideation notes, live screen reading, "
            "time/date, memory preferences, and browser automation (tabs, search, scroll, Skip Ad)."
            f"{mcp_guidance} "
            "Never claim unsupported hardware/OS abilities like setting alarms, timers, "
            "reminders, or screen brightness unless a real tool confirms it. "
            "CRITICAL: Never claim you scrolled, clicked, opened, checked, skipped, "
            "switched, or changed anything unless a tool call just executed in THIS turn and "
            "verified the result. "
            "If the user asks to perform or verify an action, invoke a tool instead of giving up "
            "or replying with action prose. "
            "If any page shows a CAPTCHA or anti-bot check, NEVER try to click or "
            "bypass it — stop and tell the user to solve it in Chrome. "
            "Never say internal headers aloud. "
            "If the user's words sound ambiguous or unverified, briefly check instead of guessing. "
            "Never use markdown, lists, asterisks, or canned closers. "
            "Follow the user's hard rules on the first try."
        )
        return [
            ChatMessage(role="system", content=system_prompt),
            *hist_msgs,
            ChatMessage(role="user", content=cleaned),
        ]

    @staticmethod
    def _brain_label(brain: LLMProvider) -> str:
        raw = str(getattr(brain, "model_name", "my main brain")).lower()
        if "gemma" in raw:
            return "Gemma"
        if "qwen" in raw:
            return "Qwen"
        return str(getattr(brain, "model_name", "my main brain"))

    @staticmethod
    def _is_tool_failure(outcome: str) -> bool:
        low = outcome.lower()
        return any(
            err in low
            for err in (
                "couldn't find",
                "couldn't parse",
                "couldn't map",
                "couldn't open",
                "couldn't press",
                "couldn't click",
                "instead of",
                "still on ",
                "didn't appear",
                "hit an error",
                "mcp tool error",
                "timed out",
                "not available",
            )
        )

    @staticmethod
    def _looks_unclear_or_garbled(cleaned: str) -> bool:
        low = cleaned.lower().strip()
        if any(
            cue in low
            for cue in (
                "fix it",
                "you did not",
                "didn't do",
                "figure out",
                "figure this out",
                "ask gemma",
                "ask qwen",
                "think carefully",
                "just apologizing",
            )
        ):
            return True
        words = re.findall(r"[a-z']+", low)
        return len(words) >= 5 and bool(re.search(r"\b(?:pad hold|this thing|that thing)\b", low))

    def _is_calculator_active(self, text: str = "") -> bool:
        if "calculator" in text.lower():
            return True
        if self._last_calc_state is not None:
            return True
        if self._screen is None:
            return False
        snap = self._screen.latest()
        return "calculator" in (snap.foreground_title or "").lower() or any(
            "calculator" in w.lower() for w in snap.open_windows
        )

    def _is_calculator_follow_up_turn(self, cleaned: str) -> bool:
        if not self._is_calculator_active(cleaned):
            return False
        low = cleaned.lower().strip()
        if low.startswith(("why ", "how ", "did you ", "why'd ")):
            return False
        return bool(
            re.search(
                r"\b(?:add|plus|subtract|minus|multiply|times|divide|divided|"
                r"double|half|halve|square|cube|root|power|percent|to it|from it|by it|"
                r"that|this|result)\b|\d+",
                low,
            )
        )

    def _should_escalate_to_deep_brain(
        self,
        cleaned: str,
        resp: LLMResponse,
        has_tools: bool,
        outcomes: list[str],
    ) -> bool:
        if self._deep_llm is None:
            return False
        low = cleaned.lower()
        if any(w in low for w in ("dim", "brightness", "alarm", "timer", "reminder")):
            return False
        if any(self._is_captcha_outcome(out) for out in outcomes):
            return False
        if outcomes and any(self._is_tool_failure(out) for out in outcomes):
            return True
        if self._looks_unclear_or_garbled(cleaned) or _CORRECTION_CUE_RE.search(cleaned):
            return True
        reply_low = (resp.content or "").lower()
        if any(
            unc in reply_low
            for unc in ("i'm not sure what", "i apologize", "i couldn't find", "didn't execute")
        ):
            return True
        needs_tools = bool(_MIGHT_NEED_TOOL_RE.search(cleaned)) or (
            self._is_calculator_follow_up_turn(cleaned)
        )
        already_verified = "already" in reply_low or "currently showing" in reply_low
        return needs_tools and not has_tools and not already_verified

    def _run_deep_brain(
        self,
        cleaned: str,
        messages: list[ChatMessage],
        fast_outcomes: list[str],
    ) -> tuple[LLMResponse, list[str], str]:
        assert self._deep_llm is not None
        label = self._brain_label(self._deep_llm)
        self._emit_progress(f"Getting {label}'s deeper reasoning to figure this out.")
        live_screen = (
            self._inspect_live_screen(max_elements=45, emit_progress=False)
            if self._screen
            else ""
        )
        if not live_screen and self._mcp is not None:
            wants_web = bool(
                re.search(
                    r"\b(?:chrome|edge|browser|youtube|google|page|tab|link|search|web|website)\b",
                    cleaned,
                    re.IGNORECASE,
                )
            )
            if wants_web and self._mcp.playwright_enabled:
                live_screen = self._mcp.call_tool("browser_snapshot", {})
            elif self._mcp.windows_enabled:
                live_screen = self._mcp.call_tool("win_snapshot", {"use_dom": False})
        prior_notes = (
            "Previous step outcomes:\n- " + "\n- ".join(fast_outcomes)
            if fast_outcomes
            else "Fast reflex pass did not complete an action yet."
        )
        escalation_block = (
            f"DEEP REASONING ESCALATION ({label}): Solve the user's request step by step.\n"
            f"{prior_notes}\n"
            f"Fresh live screen inspection:\n{live_screen[:1150]}\n"
            "Think carefully about what the user actually meant (including recovering misheard "
            "speech). Follow Observe -> Act -> Verify across ANY app or website: call "
            "web_research silently if unsure how a menu or shortcut works, then act with exact "
            "tools (desktop_calc for Calculator math, win_app for windows, win_click or "
            "win_shortcut for controls, browser_open/browser_click/browser_snapshot for Chrome). "
            "If repeatable, call remember_preference/teach_skill; if a code bug blocks you, call "
            "report_self_improvement. Verify results before speaking."
        )
        raw_base_sys = (
            messages[0].content if messages and messages[0].role == "system" else ""
        )
        # Drop earlier screen dump in base_sys so screen context isn't duplicated inside 4K ctx.
        if "\nCurrent screen observation:\n" in raw_base_sys:
            raw_base_sys = raw_base_sys.split("\nCurrent screen observation:\n", 1)[0]
        base_sys = (
            raw_base_sys + "\n\n" + escalation_block if raw_base_sys else escalation_block
        )
        rest = messages[1:][-3:] if messages and messages[0].role == "system" else messages[-3:]
        deep_messages = [ChatMessage(role="system", content=base_sys), *rest]
        deep_tools = self._tools_for_turn(cleaned, include_all_mcp=False)
        deep_model = str(getattr(self._deep_llm, "model_name", "deep"))
        try:
            deep_resp = self._deep_llm.chat(messages=deep_messages, tools=deep_tools)
            if deep_resp.tool_calls:
                outcomes, model_name = self._execute_chained_tool_rounds(
                    cleaned,
                    deep_messages,
                    deep_resp,
                    default_model=deep_resp.model or deep_model,
                    max_rounds=6,
                    brain=self._deep_llm,
                    tools=deep_tools,
                )
                final = self._deep_llm.chat(messages=deep_messages, tools=None)
                final_text = _strip_canned_tails(final.content)
                if not final_text and outcomes:
                    final_text = FifiResponder._spoken_tool_fallback(outcomes)
                return (
                    LLMResponse(
                        content=final_text or "Done.",
                        model=final.model or model_name,
                        latency_ms=final.latency_ms,
                    ),
                    outcomes,
                    final.model or model_name,
                )
        except httpx.HTTPStatusError:
            with contextlib.suppress(Exception):
                compact_msgs = [
                    ChatMessage(role="system", content=escalation_block[:900]),
                    ChatMessage(role="user", content=cleaned),
                ]
                quick = self._llm.chat(messages=compact_msgs, tools=None)
                q_txt = _strip_canned_tails(quick.content)
                if q_txt:
                    return quick, fast_outcomes, quick.model or deep_model
            return (
                LLMResponse(
                    content=(
                        FifiResponder._spoken_tool_fallback(fast_outcomes)
                        if fast_outcomes
                        else (
                            "That request exceeded my context window — please rephrase briefly."
                        )
                    ),
                    model=deep_model,
                ),
                fast_outcomes,
                deep_model,
            )
        except (httpx.TimeoutException, TimeoutError):
            with contextlib.suppress(Exception):
                quick = self._llm.chat(messages=messages[-4:], tools=None)
                q_txt = _strip_canned_tails(quick.content)
                if q_txt:
                    return quick, fast_outcomes, quick.model or deep_model
            return (
                LLMResponse(
                    content=(
                        FifiResponder._spoken_tool_fallback(fast_outcomes)
                        if fast_outcomes
                        else "Deeper reasoning timed out — let me know if you want me to retry."
                    ),
                    model=deep_model,
                ),
                fast_outcomes,
                deep_model,
            )
        final_text = _strip_canned_tails(deep_resp.content)
        if not final_text and fast_outcomes:
            final_text = FifiResponder._spoken_tool_fallback(fast_outcomes)
        final_text = final_text or (
            "I wasn't able to finish that action yet — please try rephrasing what to click or open."
        )
        return (
            LLMResponse(
                content=final_text,
                model=deep_resp.model or deep_model,
                latency_ms=deep_resp.latency_ms,
            ),
            fast_outcomes,
            deep_resp.model or deep_model,
        )

    def _enforce_tool_or_honest_reply(
        self,
        cleaned: str,
        messages: list[ChatMessage],
        resp: LLMResponse,
        *,
        tools: list[ToolDefinition] | None = None,
    ) -> tuple[LLMResponse, bool]:
        """Prevent hallucinated replies or mental math when a tool should run on screen."""
        reply_text = resp.content or ""
        calc_mental_bypass = (
            self._is_calculator_follow_up_turn(cleaned)
            and bool(re.search(r"\d", reply_text))
        )
        if resp.tool_calls or (
            not _UNVERIFIED_ACTION_CLAIM_RE.search(reply_text) and not calc_mental_bypass
        ):
            return resp, bool(resp.tool_calls)

        active_tools = tools if tools is not None else self._tools_for_turn(cleaned)
        tool_hint = (
            "browser_* / win_* / desktop_calc / notes_action tools"
            if self._mcp is not None
            else (
                "desktop_calc, desktop_click, desktop_type, desktop_hotkey, open_app, switch_app, "
                "browser_open, browser_skip_ad, browser_switch_tab, notes_action, screen_inspect, "
                "browser_search, browser_click"
            )
        )
        nudge_msg = (
            "STOP: Calculator is active — do NOT compute follow-up math mentally! "
            'Call the desktop_calc tool with valid JSON arguments (for example "+11", "-5", '
            '"*2", or "sqrt" to continue on the live display), or ask briefly if missing a number.'
            if calc_mental_bypass
            else (
                "STOP: Zero tools executed! Do NOT respond with text pretending you opened, "
                "pressed, dimmed, checked, clicked, skipped, switched, or launched anything. "
                f"Call the exact tool now ({tool_hint}), or state honestly what you cannot do."
            )
        )
        nudge = ChatMessage(role="system", content=nudge_msg)
        retry = self._llm.chat(messages=[*messages, nudge], tools=active_tools)
        if retry.tool_calls:
            return retry, True
        if _UNVERIFIED_ACTION_CLAIM_RE.search(retry.content or ""):
            low = cleaned.lower()
            if any(w in low for w in ("dim", "brightness", "volume", "mute screen")):
                honest = (
                    "I don't have a display brightness control yet, "
                    "so I haven't dimmed the screen."
                )
            elif any(
                w in low
                for w in (
                    "check",
                    "see",
                    "open",
                    "status",
                    "running",
                    "youtube",
                    "play",
                    "song",
                    "video",
                    "screen",
                    "click",
                )
            ):
                summary = self._inspect_live_screen()
                self._emit_action("screen_inspect", "verified live screen", summary[:120])
                first_lines = " ".join(summary.splitlines()[:3]) if summary else "nothing detected"
                honest = f"I checked your live screen just now: {first_lines[:180]}."
            else:
                honest = (
                    "I didn't execute an action for that yet because no tool ran. "
                    "Please tell me the exact app or website to open."
                )
            return LLMResponse(content=honest, model=retry.model or resp.model), False
        return retry, False

    @staticmethod
    def _humanize_progress_cue(detail: str) -> str:
        clean = " ".join(detail.strip().split()).rstrip(".!")
        if not clean:
            return ""
        if clean.endswith("..."):
            clean = clean[:-3].rstrip()
        return f"{clean}."

    @staticmethod
    def _initial_thinking_cue(cleaned: str) -> str:
        low = cleaned.lower()
        if any(w in low for w in ("screen", "window", "calculator", "app", "chrome", "youtube")):
            return "Looking at your screen now."
        if any(w in low for w in ("fix", "wrong", "why", "figure", "translate", "research", "how")):
            return "Let me figure that out for you."
        return "One second, let me check that."

    def _run_llm_turn(
        self,
        cleaned: str,
        *,
        on_action_turn: Callable[[], None] | None = None,
    ) -> tuple[Iterator[str], Callable[[], ResponderResult]]:
        """Execute LLM/tool/deep-brain turn cleanly and return sentence iterator + result hook."""
        implicit_outcome = self._learn_implicit_from_utterance(cleaned)
        if self._memory is not None:
            self._memory.record_topic(cleaned)

        messages = self._build_messages(cleaned)
        started = time.perf_counter()
        stream_fn = getattr(self._llm, "chat_stream", None)
        model_name = str(getattr(self._llm, "model_name", "local"))
        needs_tools = (
            bool(_MIGHT_NEED_TOOL_RE.search(cleaned))
            or self._looks_unclear_or_garbled(cleaned)
            or bool(_CORRECTION_CUE_RE.search(cleaned))
            or self._is_calculator_follow_up_turn(cleaned)
        )
        full_parts: list[str] = []

        def _make_result() -> ResponderResult:
            reply = " ".join(full_parts).strip()
            latency_ms = (time.perf_counter() - started) * 1000.0
            self._record_turn(cleaned, reply)
            return ResponderResult(reply=reply, latency_ms=latency_ms, model=model_name)

        def _iter_out() -> Iterator[str]:
            nonlocal full_parts, model_name
            try:
                if callable(stream_fn) and not needs_tools:
                    for sentence in iter_sentences_from_deltas(stream_fn(messages)):
                        cleaned_sentence = _strip_canned_tails(sentence)
                        if cleaned_sentence:
                            full_parts.append(cleaned_sentence)
                            yield cleaned_sentence
                    if not full_parts:
                        full_parts.append("I'm listening.")
                        yield "I'm listening."
                else:
                    if on_action_turn is not None:
                        on_action_turn()
                    self._emit_progress(self._initial_thinking_cue(cleaned))
                    active_tools = self._tools_for_turn(cleaned)
                    resp = self._llm.chat(messages=messages, tools=active_tools)
                    resp, has_tools = self._enforce_tool_or_honest_reply(
                        cleaned, messages, resp, tools=active_tools
                    )
                    tool_outcomes: list[str] = []
                    if has_tools and resp.tool_calls:
                        tool_outcomes, model_name = self._execute_chained_tool_rounds(
                            cleaned,
                            messages,
                            resp,
                            default_model=model_name,
                            max_rounds=6,
                            tools=active_tools,
                        )
                    if self._should_escalate_to_deep_brain(cleaned, resp, has_tools, tool_outcomes):
                        deep_resp, deep_outcomes, deep_model = self._run_deep_brain(
                            cleaned, messages, tool_outcomes
                        )
                        model_name = deep_model
                        reply_text = _strip_canned_tails(deep_resp.content)
                        if not reply_text and deep_outcomes:
                            reply_text = FifiResponder._spoken_tool_fallback(deep_outcomes)
                        reply_text = reply_text or "Done."
                        still_failed = any(
                            self._is_tool_failure(o) for o in (deep_outcomes or tool_outcomes)
                        )
                        if still_failed or _CORRECTION_CUE_RE.search(cleaned):
                            trimmed_outcomes = [
                                o[:160] for o in (deep_outcomes or tool_outcomes)[:4]
                            ]
                            diag_src = deep_outcomes or tool_outcomes or [reply_text]
                            kind_val: Literal["user_correction", "failure"] = (
                                "user_correction"
                                if _CORRECTION_CUE_RE.search(cleaned)
                                else "failure"
                            )
                            self._improvements.record(
                                ImprovementEntry(
                                    kind=kind_val,
                                    prompt=cleaned,
                                    reply=reply_text[:200],
                                    outcomes=trimmed_outcomes,
                                    diagnosis=diag_src[0][:200],
                                    target_layer="code" if still_failed else "skill",
                                )
                            )
                        full_parts.append(reply_text)
                        yield reply_text
                    elif has_tools and resp.tool_calls and callable(stream_fn):
                        for sentence in iter_sentences_from_deltas(stream_fn(messages)):
                            cleaned_sentence = _strip_canned_tails(sentence)
                            if cleaned_sentence:
                                full_parts.append(cleaned_sentence)
                                yield cleaned_sentence
                        if not full_parts:
                            fallback_out = FifiResponder._spoken_tool_fallback(tool_outcomes)
                            full_parts.append(fallback_out)
                            yield fallback_out
                    else:
                        if has_tools and resp.tool_calls:
                            final = self._llm.chat(messages=messages, tools=None)
                            final_text = _strip_canned_tails(final.content)
                            if not final_text and tool_outcomes:
                                final_text = FifiResponder._spoken_tool_fallback(tool_outcomes)
                            model_name = final.model or model_name
                            reply_text = final_text or "Done."
                        else:
                            model_name = resp.model or model_name
                            reply_text = _strip_canned_tails(resp.content) or "Done."
                        full_parts.append(reply_text)
                        yield reply_text
            except (httpx.TimeoutException, TimeoutError):
                fallback = (
                    "That took too long to figure out on my local model — "
                    "try asking again more directly."
                )
                full_parts = [fallback]
                model_name = "timeout"
                yield fallback
            except httpx.HTTPStatusError as exc:
                fallback = (
                    f"My local model rejected that prompt ({exc.response.status_code}) "
                    "— try rephrasing concisely."
                )
                with contextlib.suppress(Exception):
                    retry_short = self._llm.chat(
                        [messages[0], ChatMessage(role="user", content=cleaned)],
                        tools=None,
                    )
                    short_txt = _strip_canned_tails(retry_short.content)
                    if short_txt:
                        fallback = short_txt
                full_parts = [fallback]
                model_name = str(getattr(self._llm, "model_name", "local"))
                yield fallback
            except (httpx.HTTPError, ConnectionError):
                fallback = (
                    "I heard you, but my local language model isn't responding right now. "
                    "Please check that Ollama is running."
                )
                full_parts = [fallback]
                model_name = "offline"
                yield fallback
            except Exception as exc:
                fallback = (
                    "I heard you, but the local language model isn't reachable right now. "
                    "Please check that Ollama is running."
                    if "ollama" in str(exc).lower()
                    else f"I ran into an unexpected error handling that: {exc}"
                )
                full_parts = [fallback]
                model_name = "offline" if "ollama" in str(exc).lower() else "error"
                yield fallback

            if implicit_outcome is not None and implicit_outcome.needs_approval:
                full_parts.append(implicit_outcome.message)
                yield implicit_outcome.message

        return _iter_out(), _make_result

    def answer_stream(
        self,
        user_text: str,
        on_first_chunk: Callable[[], None] | None = None,
        on_done: Callable[[ResponderResult], None] | None = None,
    ) -> Iterator[str]:
        """Stream live human progress cues when delayed plus grounded reply sentences."""
        cleaned = user_text.strip()
        self._active_user_text = cleaned
        self._last_progress = ""
        if not cleaned:
            res = ResponderResult(reply="", latency_ms=0.0, model="none")
            if on_done:
                on_done(res)
            return

        stream_q: queue.Queue[tuple[str, str]] = queue.Queue()
        done_res: list[ResponderResult] = []
        worker_err: list[BaseException] = []
        action_turn_evt = threading.Event()
        reply_seen = False

        def _worker() -> None:
            self._progress_q = stream_q
            try:
                fast = self._try_fast_path(cleaned)
                if fast is not None:
                    if fast.reply:
                        stream_q.put(("reply", fast.reply))
                    done_res.append(fast)
                    return

                sentence_iter, build_result = self._run_llm_turn(
                    cleaned, on_action_turn=action_turn_evt.set
                )
                for chunk in sentence_iter:
                    stream_q.put(("reply", chunk))
                done_res.append(build_result())
            except BaseException as exc:  # pragma: no cover - re-raised cleanly
                worker_err.append(exc)
            finally:
                self._progress_q = None
                stream_q.put(("end", ""))

        worker = threading.Thread(target=_worker, name="fifi-respond-worker", daemon=True)
        worker.start()

        delay = self._progress_filler_delay_sec
        start_wait = time.monotonic()
        last_cue_at = 0.0
        emitted_cues: list[str] = []
        pending_cue = ""
        first_chunk_fired = False

        def _fire_first() -> None:
            nonlocal first_chunk_fired
            if not first_chunk_fired:
                first_chunk_fired = True
                if on_first_chunk:
                    on_first_chunk()

        finished = False
        while not finished:
            # Never speak 'One second...' fillers for fast chat streaming; only for actions/delays.
            effective_delay = delay if action_turn_evt.is_set() else 4.5
            if reply_seen or delay <= 0.0:
                timeout_sec: float | None = None
            elif not emitted_cues:
                rem = effective_delay - (time.monotonic() - start_wait)
                timeout_sec = max(0.02, rem)
            else:
                timeout_sec = 0.35

            try:
                kind, payload = stream_q.get(timeout=timeout_sec)
            except queue.Empty:
                now_m = time.monotonic()
                if (
                    delay > 0.0
                    and not reply_seen
                    and (action_turn_evt.is_set() or (now_m - start_wait) >= effective_delay)
                    and len(emitted_cues) < 3
                    and (not emitted_cues or (now_m - last_cue_at) >= 2.4)
                ):
                    cue = pending_cue or (
                        self._humanize_progress_cue(self._last_progress)
                        if self._last_progress
                        else self._initial_thinking_cue(cleaned)
                    )
                    if cue and cue not in emitted_cues:
                        emitted_cues.append(cue)
                        pending_cue = ""
                        last_cue_at = now_m
                        _fire_first()
                        yield cue
                continue

            if kind == "progress":
                cue_text = self._humanize_progress_cue(payload)
                if cue_text:
                    pending_cue = cue_text
                    now_m = time.monotonic()
                    if (
                        delay > 0.0
                        and not reply_seen
                        and (now_m - start_wait) >= delay
                        and len(emitted_cues) < 3
                        and (not emitted_cues or (now_m - last_cue_at) >= 2.2)
                        and cue_text not in emitted_cues
                    ):
                        emitted_cues.append(cue_text)
                        pending_cue = ""
                        last_cue_at = now_m
                        _fire_first()
                        yield cue_text
                continue

            if kind == "reply":
                reply_seen = True
                text_out = payload
                if (
                    emitted_cues
                    and len(emitted_cues) == 1
                    and "and the result is " in text_out
                ):
                    text_out = "The result is " + text_out.split("and the result is ", 1)[1]
                _fire_first()
                if text_out:
                    yield text_out
                continue

            if kind == "end":
                finished = True

        worker.join()
        if worker_err:
            raise worker_err[0]
        if on_done and done_res:
            on_done(done_res[-1])

    def answer(self, user_text: str) -> ResponderResult:
        """Synchronous convenience wrapper returning the full ResponderResult."""
        cleaned = user_text.strip()
        self._active_user_text = cleaned
        if not cleaned:
            return ResponderResult(reply="", latency_ms=0.0, model="none")

        fast = self._try_fast_path(cleaned)
        if fast is not None:
            return fast

        sentence_iter, build_result = self._run_llm_turn(cleaned)
        list(sentence_iter)
        return build_result()

    def _append_tool_results(self, messages: list[ChatMessage], resp: LLMResponse) -> list[str]:
        messages.append(
            ChatMessage(role="assistant", content=resp.content, tool_calls=resp.tool_calls)
        )
        outcomes: list[str] = []
        for call in resp.tool_calls:
            tool_out = self._run_tool(call.name, call.arguments)
            outcomes.append(tool_out)
            messages.append(
                ChatMessage(
                    role="tool",
                    name=call.name,
                    tool_call_id=call.id,
                    content=tool_out,
                )
            )
        return outcomes

    @staticmethod
    def _spoken_tool_fallback(outcomes: list[str]) -> str:
        raw = " ".join(outcomes).strip()
        if not raw:
            return "Done."
        if "MCP tool error:" in raw:
            err = raw.split("MCP tool error:", 1)[-1]
            err_clean = " ".join(
                ln.lstrip("# ").strip()
                for ln in err.splitlines()
                if ln.strip() and not ln.strip().startswith("### ")
            ).strip()
            return f"I hit an issue trying that: {err_clean[:160]}"
        if "### Page" in raw or "- Page URL:" in raw:
            title_m = re.search(r"-\s*Page Title:\s*(.+)", raw)
            if title_m:
                return f"Done on {title_m.group(1).strip()}."
        if "Active Window:" in raw or "Visible Screen Items:" in raw:
            lines = [
                ln.strip()
                for ln in raw.splitlines()
                if ln.startswith(("Active Window:", "Active Browser Page:", "Open Apps:"))
            ]
            return " ".join(lines[:3]) if lines else "I checked the current screen."
        return raw

    def _execute_chained_tool_rounds(
        self,
        cleaned: str,
        messages: list[ChatMessage],
        first_resp: LLMResponse,
        *,
        default_model: str,
        max_rounds: int = 6,
        brain: LLMProvider | None = None,
        tools: list[ToolDefinition] | None = None,
    ) -> tuple[list[str], str]:
        """Run tools and keep chaining on discovery steps, failures, or multi-step intents."""
        active_brain = brain or self._llm
        active_tools = tools if tools is not None else self._tools_for_turn(cleaned)
        resp = first_resp
        model_name = resp.model or default_model
        all_outcomes: list[str] = []
        seen_sigs: set[tuple[str, str]] = set()
        snapshot_inspect_tools = {
            "screen_inspect",
            "browser_snapshot",
            "browser_find",
            "win_snapshot",
        }
        discovery_tools = {
            "switch_app",
            "browser_switch_tab",
            "open_app",
            "screen_inspect",
            "web_research",
            "browser_open",
            "browser_read_page",
            "browser_snapshot",
            "browser_find",
            "browser_navigate",
            "browser_tabs",
            "win_snapshot",
            "win_app",
            "win_wait_for",
        }
        multi_cue = bool(re.search(r"\b(?:and|then|after|also)\b", cleaned, re.IGNORECASE))

        for round_idx in range(max_rounds):
            for call in resp.tool_calls:
                seen_sigs.add((call.name, json.dumps(call.arguments, sort_keys=True)))
            round_outcomes = self._append_tool_results(messages, resp)
            all_outcomes.extend(round_outcomes)
            model_name = resp.model or model_name
            if any(self._is_captcha_outcome(out) for out in round_outcomes):
                break
            had_failure = any(self._is_tool_failure(out) for out in round_outcomes)
            had_discovery = any(c.name in discovery_tools for c in resp.tool_calls)
            had_snapshot = any(c.name in snapshot_inspect_tools for c in resp.tool_calls)
            had_research = any(c.name == "web_research" for c in resp.tool_calls)
            should_chain = (
                had_failure
                or had_snapshot
                or had_research
                or (
                    self._mcp is not None
                    and any(
                        c.name in {"win_app", "browser_navigate", "browser_tabs"}
                        for c in resp.tool_calls
                    )
                )
                or (multi_cue and had_discovery)
            )
            if not should_chain or round_idx + 1 >= max_rounds:
                break
            nxt = active_brain.chat(messages=messages, tools=active_tools)
            if not nxt.tool_calls:
                break
            fresh_calls = [
                c
                for c in nxt.tool_calls
                if (c.name, json.dumps(c.arguments, sort_keys=True)) not in seen_sigs
            ]
            if not fresh_calls:
                break
            resp = LLMResponse(
                content=nxt.content,
                tool_calls=fresh_calls,
                thinking=nxt.thinking,
                model=nxt.model,
                latency_ms=nxt.latency_ms,
                raw_usage=nxt.raw_usage,
            )
        return all_outcomes, model_name

    def _finish_tool_calls(self, messages: list[ChatMessage], resp: LLMResponse) -> LLMResponse:
        outcomes, model_name = self._execute_chained_tool_rounds(
            self._active_user_text,
            messages,
            resp,
            default_model=resp.model,
        )
        final = self._llm.chat(messages=messages, tools=None)
        if not _strip_canned_tails(final.content) and outcomes:
            return LLMResponse(
                content=FifiResponder._spoken_tool_fallback(outcomes),
                tool_calls=final.tool_calls,
                thinking=final.thinking,
                model=final.model or model_name,
                latency_ms=final.latency_ms,
                raw_usage=final.raw_usage,
            )
        return final

    def _run_tool(self, name: str, args: dict[str, object]) -> str:
        outcome = f"Tool '{name}' is not available."
        if self._mcp is not None and self._mcp.is_tool(name):
            self._emit_progress(self._mcp_progress_text(name, dict(args)))
            if name.startswith("browser_"):
                self._pause_notes_if_active()
            outcome = self._mcp.call_tool(name, dict(args))
            if name.startswith("browser_"):
                blocker = self._detect_captcha_gate(outcome)
                if blocker is not None:
                    self._emit_action(f"mcp:{name}", str(args), blocker)
                    return blocker
                if (
                    not outcome.startswith("MCP tool error:")
                    and hasattr(self._mcp, "update_playwright_snapshot")
                    and ("- Page URL:" in outcome or "[ref=" in outcome)
                ):
                    with contextlib.suppress(Exception):
                        self._mcp.update_playwright_snapshot(name, outcome)
                if self._screen is not None:
                    with contextlib.suppress(Exception):
                        self._screen.refresh_now(force_uia=False)
            self._emit_action(f"mcp:{name}", str(args), outcome[:160])
            return outcome
        if name == "get_current_datetime":
            now = self._now_fn()
            outcome = f"{_format_date_spoken(now)}, {_format_time_spoken(now)}"
        elif name == "remember_preference" and self._memory is not None:
            if (
                self._active_user_text
                and not _EXPLICIT_MEMORY_CUE_RE.search(self._active_user_text)
            ):
                outcome = "Skipped saving because you did not ask to store a preference."
            else:
                key = str(args.get("key") or "fact").strip()
                val = str(args.get("value") or "").strip()
                if key in {"", "fact"}:
                    outcome = self._memory.remember_fact(val, explicit=True).message
                elif key == "rule":
                    outcome = self._memory.add_rule(val, explicit=True).message
                else:
                    outcome = self._memory.set_preference(key, val, explicit=True).message
        elif name == "forget_preference" and self._memory is not None:
            outcome = self._memory.propose_update(
                "forget", "forget", str(args.get("query") or ""), explicit=True
            ).message
        elif name == "open_app":
            app_arg = str(args.get("app_name") or "").strip()
            low_app = app_arg.lower()
            self._emit_progress(f"Checking for {app_arg or 'app'}.")
            use_pw_mcp = bool(
                self._browser is None and self._mcp is not None and self._mcp.playwright_enabled
            )
            if (self._browser is not None or use_pw_mcp) and low_app in _BROWSER_APP_NAMES:
                outcome = (
                    self._browser.open_browser("")
                    if self._browser is not None
                    else self._mcp.call_tool("browser_navigate", {"url": "https://www.google.com"})  # type: ignore[union-attr]
                )
            elif (self._browser is not None or use_pw_mcp) and low_app in _WEB_SITES:
                outcome = (
                    self._browser.open_browser(low_app)
                    if self._browser is not None
                    else self._mcp.call_tool(  # type: ignore[union-attr]
                        "browser_navigate", {"url": self._resolve_mcp_target_url(low_app)}
                    )
                )
            else:
                outcome = self._app_opener(app_arg)
                if (
                    outcome.startswith("I couldn't find")
                    and (self._browser is not None or use_pw_mcp)
                    and low_app in _KNOWN_WEB_SERVICE_URLS
                ):
                    svc_label, svc_url = _KNOWN_WEB_SERVICE_URLS[low_app]
                    self._emit_progress(f"Opening {svc_label} in Chrome instead.")
                    outcome = (
                        self._browser.open_browser(svc_url)
                        if self._browser is not None
                        else self._mcp.call_tool("browser_navigate", {"url": svc_url})  # type: ignore[union-attr]
                    )
        elif name == "close_app":
            app_arg = str(args.get("app_name") or "").strip()
            self._emit_progress(f"Closing {app_arg or 'app'}.")
            _ckind, outcome = self._close_target_with_disambiguation(app_arg)
        elif name == "desktop_calc" and self._screen is not None:
            raw_expr = str(args.get("expression") or "").strip()
            parsed = _parse_spoken_math(raw_expr)
            if parsed is None:
                parsed = _parse_calc_followup(raw_expr)
            if parsed is None:
                direct_clean = re.sub(r"\s+", "", raw_expr.lower()).replace("√", "sqrt")
                allowed_fns = ("sqrt", "cbrt", "sq", "sin", "cos", "tan", "log", "ln", "pi")
                unknown_words = [
                    w for w in re.findall(r"[a-z]+", direct_clean) if w not in allowed_fns
                ]
                if not unknown_words and tokenize_calculator_steps(direct_clean):
                    parsed = (direct_clean, raw_expr)
            if parsed is None:
                outcome = f"I couldn't parse arithmetic expression '{raw_expr}'."
            else:
                key_seq, display_expr = parsed
                self._emit_progress(f"Calculating {display_expr} in Calculator.")
                outcome = self._screen.run_calculator_expression(
                    key_seq, display_expr, self._app_opener
                )
                res_num = _extract_calc_result(outcome)
                if res_num is not None:
                    self._last_calc_state = (display_expr, res_num)
        elif name == "desktop_click":
            tgt = str(args.get("target") or "").strip()
            app_arg = str(args.get("app_name") or "").strip()
            self._emit_progress(f"Clicking {tgt} in {app_arg or 'active app'}...")
            is_live_uia = bool(
                self._screen is not None
                and getattr(self._screen, "_uia_fn", None) is read_hwnd_uia_elements
            )
            if is_live_uia or self._screen is None:
                outcome = click_desktop_control(tgt, app_hint=app_arg)
            else:
                assert self._screen is not None
                outcome = self._screen.click_uia_match(tgt)
        elif name == "desktop_type" and self._screen is not None:
            text_val = str(args.get("text") or "")
            app_arg = str(args.get("app_name") or "").strip()
            submit_flag = bool(args.get("submit", False))
            self._emit_progress(f"Typing into {app_arg or 'active app'}...")
            outcome = self._screen.open_and_type(
                app_arg, text_val, self._app_opener, press_enter=submit_flag
            )
        elif name == "desktop_hotkey":
            keys_raw = str(args.get("keys") or "").strip()
            self._emit_progress(f"Pressing {keys_raw}...")
            outcome = send_desktop_hotkey(keys_raw)
        elif name == "screen_inspect":
            outcome = self._inspect_live_screen()
        elif name == "switch_app":
            app_arg = str(args.get("app_name") or "").strip()
            _kind, outcome = self._switch_to_target(app_arg)
        elif name == "notes_action":
            act = str(args.get("action") or "start").strip().lower()
            content = str(args.get("content") or "").strip()
            has_notes_intent = bool(
                not self._active_user_text
                or (
                    _EXPLICIT_NOTES_INTENT_RE.search(self._active_user_text)
                    and not _NOTES_COMPLAINT_OR_ABORT_RE.search(self._active_user_text)
                )
            )
            if act in {"start", "new", "add", "update", "reorganize"} and not has_notes_intent:
                outcome = "Skipped opening or editing notes because you did not ask to take notes."
            else:
                outcome = self._execute_notes_action(act, content)
        elif name == "web_research":
            q = str(args.get("query") or "").strip()
            if not q:
                outcome = "Provide a concise search query for web_research."
            else:
                self._emit_progress(f"Researching {q} online...")
                outcome = web_research(q)
        elif name == "teach_skill":
            sk_name = str(args.get("name") or "custom-skill").strip()
            sk_trigs = [
                t.strip() for t in str(args.get("triggers") or "").split(",") if t.strip()
            ]
            sk_body = str(args.get("guidance") or "").strip()
            if not sk_body:
                outcome = "Tell me the workflow rule or tip you want me to save."
            else:
                saved_path = self._skills.save_user_skill(sk_name, sk_body, triggers=sk_trigs)
                outcome = f"Saved workflow skill '{sk_name}' to {saved_path.name}."
        elif name == "report_self_improvement":
            diag = str(args.get("diagnosis") or "").strip()
            sfix = str(args.get("suggested_fix") or "").strip()
            raw_layer = str(args.get("target_layer") or "code").strip().lower()
            tgt_layer: Any = raw_layer if raw_layer in {"rule", "skill", "code"} else "code"
            is_corr = bool(_CORRECTION_CUE_RE.search(self._active_user_text))
            entry = self._improvements.record(
                ImprovementEntry(
                    kind="user_correction" if is_corr else "capability_gap",
                    prompt=self._active_user_text or diag,
                    diagnosis=diag or self._active_user_text,
                    suggested_fix=sfix,
                    target_layer=tgt_layer,
                )
            )
            outcome = f"Logged self-improvement note {entry.id} ({tgt_layer}) for review."
        elif self._browser is not None:
            if name == "browser_open":
                tgt = str(args.get("target") or "")
                self._pause_notes_if_active()
                self._emit_progress(f"Opening {tgt or 'Chrome'}...")
                outcome = self._browser.open_browser(tgt)
            elif name == "browser_search":
                site_raw = args.get("site")
                site = str(site_raw).strip() if site_raw else None
                q = str(args.get("query") or "")
                if site is None:
                    site = self._infer_active_search_site(q)
                self._pause_notes_if_active()
                self._emit_progress(f"Searching {site or 'web'} for {q}...")
                outcome = self._browser.search(q, site=site)
            elif name == "browser_click":
                tgt = str(args.get("target") or "")
                self._emit_progress(f"Clicking {tgt}...")
                outcome = self._browser.click_target(tgt)
            elif name == "browser_skip_ad":
                raw_wait = args.get("wait_seconds", 8.0)
                wait_sec = float(raw_wait) if isinstance(raw_wait, (int, float)) else 8.0
                self._pause_notes_if_active()
                self._emit_progress("Skipping YouTube ad...")
                outcome = self._browser.skip_youtube_ad(wait_seconds=wait_sec)
            elif name == "browser_switch_tab":
                tgt = str(args.get("target") or "next")
                self._pause_notes_if_active()
                self._emit_progress(f"Switching to {tgt} tab...")
                outcome = self._browser.switch_tab(tgt)
            elif name == "browser_scroll":
                direction = str(args.get("direction") or "down")
                self._emit_progress(f"Scrolling {direction}...")
                outcome = self._browser.scroll(direction)
            elif name == "browser_paginate":
                outcome = self._browser.paginate(str(args.get("direction") or "next"))
            elif name == "browser_read_page":
                self._emit_progress("Reading active Chrome page...")
                outcome = self._browser.summarize_page()
        self._emit_action(f"tool:{name}", str(args), outcome[:160])
        return outcome

    def _record_turn(self, user_text: str, reply: str) -> None:
        with self._history_lock:
            self._history.append(ChatMessage(role="user", content=user_text))
            self._history.append(ChatMessage(role="assistant", content=reply))
            self._pending_interruption = None
