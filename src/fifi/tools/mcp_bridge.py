"""Budgeted MCP client bridge for @playwright/mcp and Windows-MCP."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import difflib
import json
import os
import re
import shutil
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlparse

import httpx

if TYPE_CHECKING:
    from mcp import StdioServerParameters
    from mcp.types import CallToolResult

from fifi.config import MCPConfig
from fifi.providers.base import ToolDefinition
from fifi.tools.desktop_harness import control_desktop_window, focus_window_reliable

PLAYWRIGHT_ALLOWED_TOOLS: tuple[str, ...] = (
    "browser_navigate",
    "browser_navigate_back",
    "browser_snapshot",
    "browser_find",
    "browser_click",
    "browser_type",
    "browser_press_key",
    "browser_select_option",
    "browser_tabs",
    "browser_wait_for",
    "browser_close",
)

SAFE_WINDOWS_ALLOWED_TOOLS: frozenset[str] = frozenset(
    {"Snapshot", "App", "Click", "Type", "Scroll", "Shortcut", "WaitFor", "Wait"}
)

_INTERACTIVE_ARIA_ROLES = (
    "button",
    "link",
    "textbox",
    "searchbox",
    "combobox",
    "tab",
    "menuitem",
    "checkbox",
    "radio",
    "heading",
    "slider",
    "switch",
    "option",
)
_CODE_BLOCK_RE = re.compile(r"### Ran Playwright code\s*```js.*?```\s*", re.DOTALL)
_SNAPSHOT_LINK_RE = re.compile(r"-\s*\[Snapshot\]\(([^)]+\.yml)\)")
_INLINE_YAML_RE = re.compile(r"```ya?ml\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_REF_LINE_RE = re.compile(r"\[ref=([A-Za-z0-9_-]+)\]")
_QUOTED_NAME_RE = re.compile(r'"([^"]+)"')
_EXPLICIT_PW_REF_RE = re.compile(r"^(?:f\d+)?e\d+$", re.IGNORECASE)


def default_playwright_mcp_root() -> Path:
    """Keep local @playwright/mcp cache and snapshots under LocalAppData on C:\\."""
    local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return local_app_data / "fifi" / "mcp"


def resolve_playwright_mcp_command(explicit: str | None = None) -> list[str] | None:
    """Resolve local @playwright/mcp binary on C:\\ first, falling back to `npx -y`."""
    if explicit and explicit.strip():
        return [explicit.strip()]
    local_bin = default_playwright_mcp_root() / "node_modules" / ".bin"
    for name in ("playwright-mcp.cmd", "playwright-mcp"):
        candidate = local_bin / name
        if candidate.exists():
            return [str(candidate)]
    found = shutil.which("playwright-mcp.cmd") or shutil.which("playwright-mcp")
    if found:
        return [found]
    npx = shutil.which("npx.cmd") or shutil.which("npx")
    if npx:
        return [npx, "-y", "@playwright/mcp@latest"]
    return None


def _normalize_aria_node_line(line: str) -> str:
    """Unwrap Playwright single-quoted ARIA node strings (`- 'link "..." [ref=e1]':`)."""
    stripped = line.lstrip(" ")
    indent = line[: len(line) - len(stripped)]
    if stripped.startswith("- '"):
        body = stripped[3:]
        if body.endswith("':"):
            body = body[:-2] + ":"
        elif body.endswith("'"):
            body = body[:-1]
        return f"{indent}- {body}"
    return line


def _aria_node_body_text(line: str) -> str:
    norm = _normalize_aria_node_line(line).lstrip(" ").removeprefix("- ").strip()
    if norm.startswith("'"):
        norm = norm[1:]
    return norm


_DURATION_TAIL_RE = re.compile(
    r"\s+\d+\s+(?:hours?|minutes?|seconds?)(?:,\s*\d+\s+(?:minutes?|seconds?))*\s*$",
    re.IGNORECASE,
)
_NOISE_ARIA_LABELS: tuple[str, ...] = (
    "more actions",
    "collaboration channels",
    "skip navigation",
    "keyboard shortcuts",
    "verified",
    "tooltip",
)


@dataclass(frozen=True, slots=True)
class PlaywrightPageItem:
    """Structured interactive item extracted from a Playwright ARIA snapshot."""

    ref: str
    title: str
    role: str
    href: str = ""
    section: Literal["content", "shorts", "chrome", "ad"] = "content"


def _is_aria_chrome_line(norm_body: str, in_chrome_region: bool) -> bool:
    low = norm_body.lower()
    if in_chrome_region:
        return True
    return low.startswith("tab ")


def _extract_quoted_or_label(norm_body: str) -> str:
    quoted = [str(q).strip() for q in _QUOTED_NAME_RE.findall(norm_body) if str(q).strip()]
    if quoted:
        return quoted[0]
    cleaned = re.sub(r"\[[^\]]+\]", "", norm_body)
    cleaned = re.sub(
        r"^(?:link|button|heading|textbox|searchbox|combobox|tab|menuitem|"
        r"checkbox|radio|option|slider|switch)\b",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    return str(cleaned.strip(" :'\""))


def _clean_item_title(raw_title: str) -> str:
    trimmed = " ".join(raw_title.split()).strip()
    without_dur = _DURATION_TAIL_RE.sub("", trimmed).strip()
    return without_dur if len(without_dur) >= 3 else trimmed


def parse_playwright_snapshot(
    raw_or_yaml: str, *, snapshot_dir: Path | None = None
) -> tuple[str, str, list[PlaywrightPageItem]]:
    """Extract (url, title, ordered interactive items) cleanly from Playwright MCP output."""
    url_m = re.search(r"^\s*-\s*Page URL:\s*(.+)$", raw_or_yaml, re.MULTILINE)
    title_m = re.search(r"^\s*-\s*Page Title:\s*(.+)$", raw_or_yaml, re.MULTILINE)
    page_url = url_m.group(1).strip() if url_m else ""
    page_title = title_m.group(1).strip() if title_m else ""

    extracted = _extract_playwright_yaml(raw_or_yaml, snapshot_dir=snapshot_dir)
    aria_roots = ("- generic", "- banner", "- main", "- heading", "- link", "- button")
    if extracted is not None:
        yaml_text = extracted[0]
    elif "[ref=" in raw_or_yaml or any(
        ln.lstrip().startswith(aria_roots)
        for ln in raw_or_yaml.splitlines()[:25]
    ):
        yaml_text = raw_or_yaml
    else:
        return page_url, page_title, []

    raw_lines = [ln.rstrip() for ln in yaml_text.splitlines() if ln.strip()]
    stack: list[tuple[int, str]] = []
    shorts_container_indent: int | None = None
    ad_container_indent: int | None = None
    tablist_container_indent: int | None = None
    items: list[PlaywrightPageItem] = []
    seen_keys: set[tuple[str, str]] = set()

    for idx, raw_ln in enumerate(raw_lines):
        norm_ln = _normalize_aria_node_line(raw_ln)
        indent = len(norm_ln) - len(norm_ln.lstrip(" "))
        body = _aria_node_body_text(norm_ln)
        low = body.lower()

        while stack and stack[-1][0] >= indent:
            popped_indent, _ = stack.pop()
            if shorts_container_indent is not None and popped_indent <= shorts_container_indent:
                shorts_container_indent = None
            if ad_container_indent is not None and popped_indent <= ad_container_indent:
                ad_container_indent = None
            if tablist_container_indent is not None and popped_indent <= tablist_container_indent:
                tablist_container_indent = None

        if low.startswith("tablist"):
            tablist_container_indent = stack[-1][0] if stack else max(-1, indent - 2)
        if low.startswith('heading "shorts"'):
            shorts_container_indent = stack[-1][0] if stack else max(-1, indent - 2)
        elif (
            low.startswith("heading ")
            and "shorts" not in low
            and shorts_container_indent is not None
            and indent <= shorts_container_indent + 2
        ):
            shorts_container_indent = None
        if ": sponsored" in low or low.startswith(('link "ad:', "'link \"ad:")):
            # Climb 2 generic levels inside ad container so sibling buttons/links are marked 'ad'.
            ad_container_indent = stack[-2][0] if len(stack) >= 2 else (
                stack[-1][0] if stack else max(-1, indent - 2)
            )
            if items:
                # Retroactively mark any leading ad sibling button in the same card block.
                for rev_idx in range(len(items) - 1, -1, -1):
                    prev_it = items[rev_idx]
                    if prev_it.role in {"Button", "Link"} and prev_it.section == "content":
                        items[rev_idx] = PlaywrightPageItem(
                            ref=prev_it.ref,
                            title=prev_it.title,
                            role=prev_it.role,
                            href=prev_it.href,
                            section="ad",
                        )
                    else:
                        break

        stack.append((indent, low))

        ref_m = _REF_LINE_RE.search(norm_ln)
        if not ref_m or "/url:" in low or "[aria-hidden]" in low:
            continue

        matched_role: str | None = None
        for role in _INTERACTIVE_ARIA_ROLES:
            if low.startswith(role + " ") or low.startswith(role + ":") or low == role:
                matched_role = role
                break
        if matched_role is None or matched_role == "heading":
            continue

        raw_label = _extract_quoted_or_label(body)
        low_label = raw_label.lower()
        if not raw_label or any(noise in low_label for noise in _NOISE_ARIA_LABELS):
            continue
        if matched_role == "button" and low_label.startswith("go to channel "):
            continue

        href = ""
        for look_idx in range(idx + 1, min(idx + 4, len(raw_lines))):
            nxt = raw_lines[look_idx]
            nxt_indent = len(nxt) - len(nxt.lstrip(" "))
            if nxt_indent <= indent:
                break
            nxt_clean = nxt.strip()
            if nxt_clean.startswith("- /url:"):
                href = nxt_clean.removeprefix("- /url:").strip()
                break

        ancestors = [anc for _, anc in stack[:-1]]
        in_chrome = (
            tablist_container_indent is not None
            or any(
                anc.startswith(("banner", "navigation", "contentinfo", "tablist"))
                for anc in ancestors
            )
        )
        in_heading = any(anc.startswith(("heading ", "heading:")) for anc in ancestors)
        is_ad = (
            ad_container_indent is not None
            or low_label.startswith("ad:")
            or "sponsored" in low_label
            or (": sponsored" in low)
        )
        if is_ad:
            section: Literal["content", "shorts", "chrome", "ad"] = "ad"
        elif in_chrome:
            section = "chrome"
        elif "/shorts/" in href.lower() or shorts_container_indent is not None:
            section = "shorts"
        else:
            section = "content"

        if "/watch" in href.lower():
            item_role = "Video"
        elif "/shorts/" in href.lower() or section == "shorts":
            item_role = "Short"
        elif matched_role == "link" and in_heading:
            item_role = "HeadingLink"
        elif matched_role == "link":
            item_role = "Link"
        elif matched_role == "button":
            item_role = "Button"
        else:
            item_role = matched_role.title()

        clean_title = _clean_item_title(raw_label)
        dedupe_key = (ref_m.group(1), href or clean_title.lower())
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)
        items.append(
            PlaywrightPageItem(
                ref=ref_m.group(1),
                title=clean_title,
                role=item_role,
                href=href,
                section=section,
            )
        )

    return page_url, page_title, items


def _phonetic_fuzzy_norm(text: str) -> str:
    """Fold repeated vowels and common Whisper consonant/vowel confusions gently."""
    compact = "".join(re.findall(r"[a-z0-9]+", text.lower()))
    compact = re.sub(r"([aeiou])\1+", r"\1", compact)
    compact = compact.replace("oo", "u").replace("ou", "u").replace("v", "w").replace("q", "k")
    return re.sub(r"(.)\1+", r"\1", compact)


_QUERY_NOISE_WORDS: frozenset[str] = frozenset(
    {
        "the",
        "a",
        "an",
        "featuring",
        "starring",
        "having",
        "with",
        "about",
        "called",
        "named",
        "titled",
        "song",
        "video",
        "track",
    }
)


def _score_title_match(query: str, title: str) -> float:
    q_clean = " ".join(re.findall(r"[a-z0-9]+", query.lower()))
    t_clean = " ".join(re.findall(r"[a-z0-9]+", title.lower()))
    if not q_clean or not t_clean:
        return 0.0
    if q_clean == t_clean:
        return 1.0
    if q_clean in t_clean:
        return 0.94 if len(q_clean) >= 4 else 0.80

    raw_q_words = q_clean.split()
    core_q_words = [w for w in raw_q_words if w not in _QUERY_NOISE_WORDS]
    q_words = core_q_words or raw_q_words
    q_core = " ".join(q_words)
    if len(q_core) >= 4 and q_core in t_clean:
        return 0.92

    t_words = t_clean.split()
    # Token overlap + fuzzy per-word similarity handles Whisper spellings cleanly.
    tok_scores: list[float] = []
    for qw in q_words:
        q_ph = _phonetic_fuzzy_norm(qw)
        best_w = 0.0
        for tw in t_words:
            if qw == tw:
                best_w = 1.0
                break
            if len(qw) >= 3 and len(tw) >= 3 and (qw in tw or tw in qw):
                best_w = max(best_w, 0.86)
            else:
                r1 = difflib.SequenceMatcher(None, qw, tw).ratio()
                r2 = difflib.SequenceMatcher(None, q_ph, _phonetic_fuzzy_norm(tw)).ratio()
                best_w = max(best_w, r1, r2)
        tok_scores.append(best_w)
    avg_tok = sum(tok_scores) / max(1, len(tok_scores))

    # Windowed compact similarity catches split/merged spoken names ("Alakalua" vs "Alaakaa Loova").
    q_comp = _phonetic_fuzzy_norm(q_core)
    best_win = 0.0
    for start in range(len(t_words)):
        for span in range(1, min(4, len(t_words) - start) + 1):
            sub_comp = _phonetic_fuzzy_norm("".join(t_words[start : start + span]))
            if sub_comp:
                best_win = max(
                    best_win,
                    difflib.SequenceMatcher(None, q_comp, sub_comp).ratio(),
                )
    return max(avg_tok * 0.92, best_win)


def match_playwright_page_item(
    items: list[PlaywrightPageItem],
    *,
    query: str = "",
    ordinal: int | None = None,
    prefer_media: bool = True,
) -> PlaywrightPageItem | None:
    """Match an extracted Playwright page item by fuzzy title and/or 1-based ordinal."""
    if not items:
        return None
    low_q = query.strip().lower()
    wants_shorts = any(w in low_q for w in ("short", "shorts", "reel", "reels"))

    # Separate true playable videos / heading links from channel/profile links & ads.
    videos_and_headings = [
        it
        for it in items
        if it.section == "content"
        and it.role in {"Video", "HeadingLink"}
        and not it.href.startswith("/@")
    ]
    non_channel_links = [
        it
        for it in items
        if it.section == "content"
        and it.role == "Link"
        and not it.href.startswith("/@")
    ]
    primary = videos_and_headings or non_channel_links or [
        it for it in items if it.section == "content"
    ]
    shorts = [it for it in items if it.section == "shorts"]
    if wants_shorts and shorts:
        candidates = [*shorts, *primary]
    elif primary:
        candidates = [*primary, *shorts] if wants_shorts else primary
    else:
        candidates = shorts or [it for it in items if it.section != "ad"]

    if not low_q:
        if ordinal is not None and 1 <= ordinal <= len(candidates):
            return candidates[ordinal - 1]
        return candidates[0] if candidates else None

    search_pool = list(candidates)
    for it in non_channel_links:
        if it not in search_pool:
            search_pool.append(it)
    if not prefer_media or any(
        w in low_q for w in ("sign in", "search", "settings", "home", "guide", "back", "next")
    ):
        for it in items:
            if it not in search_pool and it.section != "ad":
                search_pool.append(it)

    scored: list[tuple[float, PlaywrightPageItem]] = []
    for idx, it in enumerate(search_pool):
        sc = _score_title_match(low_q, it.title)
        if ordinal is not None and idx == ordinal - 1:
            sc += 0.04
        scored.append((sc, it))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    if scored and scored[0][0] >= 0.56:
        return scored[0][1]
    return None


def _prune_aria_yaml_lines(
    yaml_text: str, *, max_lines: int = 55, max_chars: int = 1350
) -> str:
    """Prioritize main page content & key controls within 4K token budgets."""
    raw_lines = [ln.rstrip() for ln in yaml_text.splitlines() if ln.strip()]
    selected: list[str] = []
    seen: set[str] = set()

    def _compact_indent(line: str) -> str:
        norm = _normalize_aria_node_line(line)
        stripped = norm.lstrip(" ")
        has_indent = len(norm) > len(stripped)
        return ("  " + stripped) if has_indent else stripped

    def _add(line: str) -> bool:
        comp = _compact_indent(line)
        if comp in seen:
            return True
        if "/url:" in comp and len(comp) > 95:
            comp = comp[:92] + "..."
        elif len(comp) > 130:
            ref_m = _REF_LINE_RE.search(comp)
            if ref_m:
                ref_body = ref_m.group(0)[1:-1]
                ref_tag = f'" [{ref_body}]' if '"' in comp else f" [{ref_body}]"
                budget = max(32, 130 - len(ref_tag) - 3)
                comp = comp[:budget].rstrip(' ":') + "..." + ref_tag
            else:
                comp = comp[:127] + "..."
        next_len = sum(len(x) + 1 for x in selected) + len(comp)
        if selected and (len(selected) >= max_lines or next_len > max_chars):
            return False
        seen.add(comp)
        selected.append(comp)
        return True

    primary_content: list[str] = []
    heading_links: list[str] = []
    shorts_content: list[str] = []
    essential_chrome: list[str] = []
    secondary_controls: list[str] = []
    informative_other: list[str] = []

    stack: list[tuple[int, str]] = []
    tablist_root: int | None = None
    ad_root: int | None = None
    for idx, ln in enumerate(raw_lines):
        norm_ln = _normalize_aria_node_line(ln)
        indent = len(norm_ln) - len(norm_ln.lstrip(" "))
        body = _aria_node_body_text(norm_ln)
        low = body.lower()
        while stack and stack[-1][0] >= indent:
            popped_ind, _ = stack.pop()
            if tablist_root is not None and popped_ind <= tablist_root:
                tablist_root = None
            if ad_root is not None and popped_ind <= ad_root:
                ad_root = None
        if low.startswith("tablist"):
            tablist_root = stack[-1][0] if stack else max(-1, indent - 2)
        if ": sponsored" in low or low.startswith('link "ad:'):
            ad_root = (
                stack[-2][0]
                if len(stack) >= 2
                else (stack[-1][0] if stack else max(-1, indent - 2))
            )
        stack.append((indent, low))

        if "[ref=" not in norm_ln or "/url:" in low or "[aria-hidden]" in low:
            continue

        is_interactive = any(
            low.startswith(role + " ") or low.startswith(role + ":")
            for role in _INTERACTIVE_ARIA_ROLES
        )
        if not is_interactive:
            if not low.startswith("generic "):
                informative_other.append(norm_ln)
            continue

        has_label = bool(_QUOTED_NAME_RE.search(body)) or bool(
            re.sub(
                r"^(?:link|button|heading|textbox|searchbox|combobox|tab|menuitem|"
                r"checkbox|radio|option|slider|switch)\b|\[[^\]]+\]|:",
                "",
                body,
                flags=re.IGNORECASE,
            ).strip()
        )
        # Skip empty heading wrappers (- heading [level=3] [ref=e256]:) and unlabelled ad buttons.
        if not has_label:
            continue

        label_low = _extract_quoted_or_label(body).lower()
        if (
            any(noise in label_low for noise in _NOISE_ARIA_LABELS)
            or label_low.startswith("go to channel ")
            or ad_root is not None
        ):
            secondary_controls.append(norm_ln)
            continue

        ancestors = [anc for _, anc in stack[:-1]]
        in_chrome = _is_aria_chrome_line(
            body,
            tablist_root is not None
            or any(
                anc.startswith(("banner", "navigation", "contentinfo", "tablist"))
                for anc in ancestors
            ),
        )
        in_heading = any(anc.startswith(("heading ", "heading:")) for anc in ancestors)
        nxt_url = ""
        if idx + 1 < len(raw_lines):
            nxt_s = raw_lines[idx + 1].strip()
            if nxt_s.startswith("- /url:"):
                nxt_url = nxt_s.removeprefix("- /url:").strip().lower()

        if in_chrome:
            if (
                len(essential_chrome) < 5
                or "[selected]" in low
                or low.startswith(("combobox ", "searchbox "))
            ):
                essential_chrome.append(norm_ln)
            else:
                secondary_controls.append(norm_ln)
        elif "/shorts/" in nxt_url or low.startswith('heading "shorts"'):
            shorts_content.append(norm_ln)
        elif (
            in_heading
            or "/watch" in nxt_url
            or low.startswith(("heading ", "textbox ", "searchbox ", "combobox "))
        ):
            heading_links.append(norm_ln)
        elif "/@" in nxt_url:
            # Put channel profile links after primary video titles/articles.
            secondary_controls.append(norm_ln)
        else:
            primary_content.append(norm_ln)

    # Pass 1: Headings/video cards & inputs first, then other main content links, then search bar.
    for ln in (*heading_links, *primary_content):
        if not _add(ln):
            break
    # Pass 2: Essential search/header controls & top tabs.
    if len(selected) < max_lines:
        for ln in essential_chrome:
            if not _add(ln):
                break
    # Pass 3: Shorts shelf, secondary tabs/chrome & informative non-generic elements.
    if len(selected) < max_lines:
        for ln in (*shorts_content, *secondary_controls, *informative_other):
            if not _add(ln):
                break

    if not selected:
        selected = [_compact_indent(ln)[:130] for ln in raw_lines[: min(25, max_lines)]]

    omitted = max(0, len(raw_lines) - len(selected))
    out = "\n".join(selected)
    if omitted > 0:
        out += f"\n... ({omitted} more lines omitted; use browser_find to search text)"
    return out


def _cleanup_old_snapshots(snapshot_dir: Path, *, keep: int = 8) -> None:
    with contextlib.suppress(OSError):
        files = sorted(
            snapshot_dir.glob("page-*.yml"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in files[keep:]:
            stale.unlink(missing_ok=True)


def _extract_playwright_yaml(
    raw_text: str, snapshot_dir: Path | None = None
) -> tuple[str, tuple[int, int]] | None:
    """Locate `.yml` file snapshot or inline ```yaml block inside Playwright output."""
    snap_match = _SNAPSHOT_LINK_RE.search(raw_text)
    if snap_match:
        raw_link = snap_match.group(1).strip()
        candidates = [Path(raw_link)]
        if snapshot_dir is not None:
            candidates.insert(0, snapshot_dir / Path(raw_link).name)
        for cand in candidates:
            with contextlib.suppress(OSError):
                if cand.is_file():
                    return (
                        cand.read_text(encoding="utf-8", errors="replace"),
                        (snap_match.start(), snap_match.end()),
                    )
    inline_match = _INLINE_YAML_RE.search(raw_text)
    if inline_match:
        return inline_match.group(1), (inline_match.start(), inline_match.end())
    return None


def _is_explicit_playwright_selector(target: str) -> bool:
    t = target.strip()
    if not t:
        return True
    if _EXPLICIT_PW_REF_RE.fullmatch(t):
        return True
    return t.startswith(("#", ".", "[", "//", "xpath=", "css=", "text=", "aria/", "role=")) or (
        ">>" in t
    )


def match_aria_ref_for_target(yaml_text: str, target_query: str) -> str | None:
    """Resolve a spoken element label like 'Learn more' to an ARIA snapshot ref like 'e13'."""
    query = " ".join(target_query.strip().lower().split())
    if not query or len(query) < 2:
        return None
    best_ref: str | None = None
    best_score = -1
    for line in yaml_text.splitlines():
        norm_line = _normalize_aria_node_line(line)
        ref_m = _REF_LINE_RE.search(norm_line)
        if not ref_m:
            continue
        low_line = norm_line.lower()
        if "/url:" in low_line:
            continue
        stripped = _aria_node_body_text(norm_line).lower()
        is_interactive = any(
            stripped.startswith(role + " ") or stripped.startswith(role + ":")
            for role in _INTERACTIVE_ARIA_ROLES
        )
        quoted = [q.lower().strip() for q in _QUOTED_NAME_RE.findall(norm_line)]
        score = 0
        if any(q == query for q in quoted):
            score = 100 if is_interactive else 80
        elif any(query in q or q in query for q in quoted if q):
            score = 70 if is_interactive else 50
        elif query in low_line:
            score = 60 if is_interactive else 35
        if score > best_score:
            best_score = score
            best_ref = ref_m.group(1)
    if best_ref is not None and best_score >= 50:
        return best_ref
    _u, _t, items = parse_playwright_snapshot(yaml_text)
    matched = match_playwright_page_item(items, query=query, prefer_media=False)
    if matched is not None:
        return matched.ref
    if re.search(
        r"\b(?:first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th|sixth|6th|"
        r"seventh|7th|eighth|8th|ninth|9th|tenth|10th)\b",
        query,
    ):
        ord_map = {
            "first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3,
            "fourth": 4, "4th": 4, "fifth": 5, "5th": 5, "sixth": 6, "6th": 6,
            "seventh": 7, "7th": 7, "eighth": 8, "8th": 8, "ninth": 9, "9th": 9,
            "tenth": 10, "10th": 10,
        }
        ord_val = next(
            (ord_map[w] for w in re.findall(r"[a-z0-9]+", query.lower()) if w in ord_map),
            None,
        )
        if ord_val is not None:
            ord_item = match_playwright_page_item(
                items, query="", ordinal=ord_val, prefer_media=True
            )
            if ord_item is not None:
                return ord_item.ref
    return best_ref


def compact_playwright_output(
    raw_text: str,
    *,
    snapshot_dir: Path | None = None,
    max_chars: int = 1800,
    max_lines: int = 55,
) -> str:
    """Strip code boilerplate, inline pruned `.yml` ARIA snapshots, and cap token size."""
    cleaned = _CODE_BLOCK_RE.sub("", raw_text).strip()
    if not cleaned:
        return "Done."

    extracted = _extract_playwright_yaml(cleaned, snapshot_dir=snapshot_dir)
    if extracted is not None:
        yaml_text, (start_idx, end_idx) = extracted
        if yaml_text.strip():
            pruned = _prune_aria_yaml_lines(
                yaml_text, max_lines=max_lines, max_chars=max(500, max_chars - 320)
            )
            cleaned = (cleaned[:start_idx] + pruned + cleaned[end_idx:]).strip()
    if snapshot_dir is not None:
        _cleanup_old_snapshots(snapshot_dir)

    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 45].rstrip() + "\n... (truncated; use browser_find)"
    return cleaned


def compact_windows_output(
    raw_text: str, *, max_chars: int = 1800, max_lines: int = 60
) -> str:
    """Keep Windows-MCP headers intact and prune long element lists inside context limits."""
    clean = raw_text.strip()
    if not clean:
        return "Done."
    # Unwrap FastMCP single-element JSON string lists if present cleanly.
    if clean.startswith('["') and clean.endswith('"]'):
        with contextlib.suppress(Exception):
            loaded = json.loads(clean)
            if isinstance(loaded, list) and loaded:
                clean = "\n".join(str(x) for x in loaded).strip()
    lines = [ln.rstrip() for ln in clean.splitlines() if ln.strip()]
    if len(lines) <= max_lines and len(clean) <= max_chars:
        return clean

    out_lines: list[str] = []
    total = 0
    for ln in lines:
        if len(ln) > 160:
            ln = ln[:157] + "..."
        if out_lines and (len(out_lines) >= max_lines or total + len(ln) + 1 > max_chars - 40):
            break
        out_lines.append(ln)
        total += len(ln) + 1
    omitted = max(0, len(lines) - len(out_lines))
    rendered = "\n".join(out_lines)
    if omitted > 0:
        rendered += f"\n... ({omitted} more lines omitted)"
    return rendered


def _extract_result_text(result: CallToolResult) -> str:
    parts: list[str] = []
    for item in result.content:
        txt = getattr(item, "text", None)
        if isinstance(txt, str) and txt.strip():
            parts.append(txt.strip())
    if parts:
        return "\n".join(parts)
    if result.structured_content is not None:
        return json.dumps(result.structured_content)
    return ""


def normalize_mcp_result(
    server: str,
    tool_name: str,
    result: CallToolResult,
    *,
    snapshot_dir: Path | None = None,
    max_chars: int = 1800,
) -> str:
    """Convert an MCP `CallToolResult` into concise token-budgeted text."""
    del tool_name
    raw = _extract_result_text(result)
    if result.is_error:
        msg = raw or "Unknown MCP tool failure."
        return f"MCP tool error: {msg[:max_chars]}"
    if server == "playwright":
        return compact_playwright_output(raw, snapshot_dir=snapshot_dir, max_chars=max_chars)
    return compact_windows_output(raw, max_chars=max_chars)


def _coerce_tool_args(server: str, mcp_tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Normalize common small-LLM argument quirks (`ref` -> `target`, numeric strings)."""
    out = dict(args)
    if server == "playwright":
        if mcp_tool_name in {"browser_click", "browser_type", "browser_select_option"} and (
            "target" not in out and isinstance(out.get("ref"), str)
        ):
            out["target"] = out.pop("ref")
        if mcp_tool_name == "browser_type" and isinstance(out.get("submit"), str):
            out["submit"] = out["submit"].strip().lower() in {"true", "1", "yes"}
        return out

    # Windows-MCP argument coercion.
    if mcp_tool_name == "App":
        if "mode" not in out or not out.get("mode"):
            for mkey in ("action", "state"):
                if isinstance(out.get(mkey), str) and out[mkey].strip():
                    out["mode"] = out.pop(mkey)
                    break
        for alias in ("app_name", "app", "target", "window_name", "window", "title"):
            if alias in out:
                val = out.pop(alias)
                if ("name" not in out or not str(out.get("name") or "").strip()) and val:
                    out["name"] = val
    if "label" in out and isinstance(out["label"], str):
        with contextlib.suppress(ValueError):
            out["label"] = int(out["label"].strip())
    if "clicks" in out and isinstance(out["clicks"], str):
        with contextlib.suppress(ValueError):
            out["clicks"] = int(out["clicks"].strip())
    if "wheel_times" in out and isinstance(out["wheel_times"], str):
        with contextlib.suppress(ValueError):
            out["wheel_times"] = int(out["wheel_times"].strip())
    for bkey in ("use_vision", "use_dom", "use_annotation", "use_ui_tree", "clear", "press_enter"):
        if bkey in out and isinstance(out[bkey], str):
            out[bkey] = out[bkey].strip().lower() in {"true", "1", "yes"}
    return out


def _fallback_playwright_tools() -> list[ToolDefinition]:
    return [
        ToolDefinition(
            name="browser_navigate",
            description="Open or navigate Chrome to a URL (e.g. https://www.youtube.com, https://translate.google.com).",
            parameters={
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
        ),
        ToolDefinition(
            name="browser_snapshot",
            description="Capture an accessibility snapshot `[ref=e...]` of the active Chrome page.",
            parameters={
                "type": "object",
                "properties": {
                    "depth": {"type": "integer"},
                    "target": {"type": "string"},
                },
            },
        ),
        ToolDefinition(
            name="browser_find",
            description="Find matching text/elements in the current Chrome page snapshot.",
            parameters={
                "type": "object",
                "properties": {"text": {"type": "string"}, "maxResults": {"type": "integer"}},
                "required": ["text"],
            },
        ),
        ToolDefinition(
            name="browser_click",
            description=(
                "Click a Chrome element using its `target` ref from browser_snapshot (e.g. 'e13')."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "Snapshot ref ID like 'e13'"},
                    "element": {"type": "string", "description": "Human description of element"},
                    "doubleClick": {"type": "boolean"},
                },
                "required": ["target"],
            },
        ),
        ToolDefinition(
            name="browser_type",
            description=(
                "Type text into a Chrome input ref from browser_snapshot and optionally submit."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "Snapshot ref ID like 'e5'"},
                    "text": {"type": "string"},
                    "element": {"type": "string"},
                    "submit": {"type": "boolean"},
                },
                "required": ["target", "text"],
            },
        ),
        ToolDefinition(
            name="browser_press_key",
            description=(
                "Press a keyboard key in Chrome (e.g. 'PageDown', 'PageUp', 'Enter', 'Escape')."
            ),
            parameters={
                "type": "object",
                "properties": {"key": {"type": "string"}},
                "required": ["key"],
            },
        ),
        ToolDefinition(
            name="browser_select_option",
            description="Select dropdown option(s) on a Chrome element ref.",
            parameters={
                "type": "object",
                "properties": {
                    "target": {"type": "string"},
                    "values": {"type": "array", "items": {"type": "string"}},
                    "element": {"type": "string"},
                },
                "required": ["target", "values"],
            },
        ),
        ToolDefinition(
            name="browser_tabs",
            description="List, create ('new'), select ('select' + index), or close Chrome tabs.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "description": "list, new, close, or select"},
                    "index": {"type": "integer"},
                    "url": {"type": "string"},
                },
                "required": ["action"],
            },
        ),
        ToolDefinition(
            name="browser_wait_for",
            description="Wait for text to appear/disappear or wait `time` seconds in Chrome.",
            parameters={
                "type": "object",
                "properties": {
                    "time": {"type": "number"},
                    "text": {"type": "string"},
                    "textGone": {"type": "string"},
                },
            },
        ),
        ToolDefinition(
            name="browser_navigate_back",
            description="Go back to the previous page in Chrome.",
            parameters={"type": "object", "properties": {}},
        ),
        ToolDefinition(
            name="browser_close",
            description="Close the current browser page.",
            parameters={"type": "object", "properties": {}},
        ),
    ]


def _fallback_windows_tools(allowed_raw: tuple[str, ...]) -> list[ToolDefinition]:
    defs = {
        "Snapshot": ToolDefinition(
            name="win_snapshot",
            description=(
                "Inspect live Windows desktop windows and interactive UI controls with integer "
                "`label` IDs so you can click/type in any app (keep use_vision=false)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "use_vision": {"type": "boolean"},
                    "use_ui_tree": {"type": "boolean"},
                },
            },
        ),
        "App": ToolDefinition(
            name="win_app",
            description=(
                "Launch, focus/switch, maximize, minimize, restore, fullscreen, or resize a window."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "description": (
                            "launch, switch, maximize, minimize, restore, fullscreen, snap_left, "
                            "snap_right, or resize"
                        ),
                    },
                    "name": {"type": "string", "description": "App or window title"},
                },
                "required": ["mode"],
            },
        ),
        "Click": ToolDefinition(
            name="win_click",
            description="Click a Windows UI element by `label` ID from win_snapshot (or [x, y]).",
            parameters={
                "type": "object",
                "properties": {
                    "label": {"type": "integer", "description": "Element label from win_snapshot"},
                    "loc": {"type": "array", "items": {"type": "integer"}},
                    "button": {"type": "string"},
                    "clicks": {"type": "integer"},
                },
            },
        ),
        "Type": ToolDefinition(
            name="win_type",
            description="Type text into a Windows UI element by `label` ID (or [x, y]).",
            parameters={
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "label": {"type": "integer"},
                    "loc": {"type": "array", "items": {"type": "integer"}},
                    "clear": {"type": "boolean"},
                    "press_enter": {"type": "boolean"},
                },
                "required": ["text"],
            },
        ),
        "Scroll": ToolDefinition(
            name="win_scroll",
            description=(
                "Scroll up/down/left/right on the active Windows window or element `label`."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "label": {"type": "integer"},
                    "direction": {"type": "string", "description": "up, down, left, right"},
                    "wheel_times": {"type": "integer"},
                },
            },
        ),
        "Shortcut": ToolDefinition(
            name="win_shortcut",
            description=(
                "Send a Windows keyboard shortcut (e.g. 'ctrl+c', 'alt+tab', 'alt+2', 'escape')."
            ),
            parameters={
                "type": "object",
                "properties": {"shortcut": {"type": "string"}},
                "required": ["shortcut"],
            },
        ),
        "WaitFor": ToolDefinition(
            name="win_wait_for",
            description="Wait until a Windows window/text/element condition becomes true.",
            parameters={
                "type": "object",
                "properties": {
                    "condition": {"type": "string"},
                    "text": {"type": "string"},
                    "window_name": {"type": "string"},
                    "timeout": {"type": "number"},
                },
                "required": ["condition"],
            },
        ),
    }
    return [defs[raw] for raw in allowed_raw if raw in defs]


@dataclass(slots=True)
class _ServerSpec:
    name: Literal["playwright", "windows"]
    params: StdioServerParameters


def _playwright_snapshot_needs_settle(raw_text: str, yaml_text: str) -> bool:
    """Return True when a freshly navigated SPA returned only a top banner shell."""
    low = f"{raw_text}\n{yaml_text}".lower()
    if any(
        k in low
        for k in (
            "/sorry/",
            "i'm not a robot",
            "recaptcha",
            "hcaptcha",
            "cf-turnstile",
            "verify you are human",
        )
    ):
        return False
    if not yaml_text.strip():
        return "about:blank" not in low
    non_empty = [ln for ln in yaml_text.splitlines() if ln.strip()]
    if len(non_empty) < 16:
        return True
    _u, _t, items = parse_playwright_snapshot(yaml_text)
    return not any(it.section in {"content", "shorts"} for it in items)


class _MCPServerRunner:
    """Single-task owner for an MCP stdio session so anyio cancel scopes never cross tasks."""

    def __init__(
        self,
        spec: _ServerSpec,
        *,
        snapshot_dir: Path | None,
        max_chars: int,
        on_playwright_snapshot: Callable[[str, str, str], None] | None = None,
    ) -> None:
        self._spec = spec
        self._snapshot_dir = snapshot_dir
        self._max_chars = max_chars
        self._on_playwright_snapshot = on_playwright_snapshot
        self._req_queue: asyncio.Queue[tuple[str, Any, concurrent.futures.Future[Any]] | None] = (
            asyncio.Queue()
        )
        self._task: asyncio.Task[None] | None = None
        self.live_schemas: dict[str, ToolDefinition] = {}

    def start_in_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._task is None or self._task.done():
            self._task = loop.create_task(self._run(), name=f"fifi-mcp-{self._spec.name}")

    async def _run(self) -> None:
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client

        try:
            async with (
                stdio_client(self._spec.params) as (read_s, write_s),
                ClientSession(read_s, write_s) as session,
            ):
                await asyncio.wait_for(session.initialize(), timeout=20.0)
                listed = await asyncio.wait_for(session.list_tools(), timeout=10.0)
                for tool in listed.tools:
                    pub_name = (
                        f"win_{_pascal_to_snake(tool.name)}"
                        if self._spec.name == "windows"
                        else tool.name
                    )
                    desc_lines = (tool.description or "").strip().splitlines()
                    first_desc = desc_lines[0][:140] if desc_lines else "MCP tool."
                    raw_schema = (
                        getattr(tool, "inputSchema", None)
                        or getattr(tool, "input_schema", None)
                    )
                    self.live_schemas[pub_name] = ToolDefinition(
                        name=pub_name,
                        description=first_desc,
                        parameters=_compact_tool_schema(
                            dict(raw_schema) if isinstance(raw_schema, dict) else None
                        ),
                    )
                while True:
                    item = await self._req_queue.get()
                    if item is None:
                        break
                    kind, payload, fut = item
                    if fut.cancelled():
                        continue
                    try:
                        if kind == "ping":
                            fut.set_result(True)
                        elif kind == "call":
                            raw_name, raw_args = payload
                            call_args = dict(raw_args)
                            if (
                                self._spec.name == "playwright"
                                and raw_name
                                in {
                                    "browser_click",
                                    "browser_type",
                                    "browser_select_option",
                                }
                                and isinstance(call_args.get("target"), str)
                                and not _is_explicit_playwright_selector(call_args["target"])
                            ):
                                snap_res = await session.call_tool("browser_snapshot", {})
                                snap_raw = _extract_result_text(snap_res)
                                yaml_ext = _extract_playwright_yaml(
                                    snap_raw, snapshot_dir=self._snapshot_dir
                                )
                                yaml_body = yaml_ext[0] if yaml_ext is not None else snap_raw
                                matched_ref = match_aria_ref_for_target(
                                    yaml_body, call_args["target"]
                                )
                                if matched_ref is not None:
                                    call_args["target"] = matched_ref
                            res = await session.call_tool(raw_name, call_args)
                            if (
                                self._spec.name == "playwright"
                                and raw_name == "browser_navigate"
                                and not res.is_error
                            ):
                                nav_raw = _extract_result_text(res)
                                nav_yaml_ext = _extract_playwright_yaml(
                                    nav_raw, snapshot_dir=self._snapshot_dir
                                )
                                nav_yaml = nav_yaml_ext[0] if nav_yaml_ext is not None else ""
                                if _playwright_snapshot_needs_settle(nav_raw, nav_yaml):
                                    await asyncio.sleep(0.85)
                                    settle_res = await session.call_tool("browser_snapshot", {})
                                    if not settle_res.is_error:
                                        settle_raw = _extract_result_text(settle_res)
                                        settle_ext = _extract_playwright_yaml(
                                            settle_raw, snapshot_dir=self._snapshot_dir
                                        )
                                        settle_yaml = (
                                            settle_ext[0] if settle_ext is not None else ""
                                        )
                                        if len(settle_yaml) > len(nav_yaml):
                                            res = settle_res
                                            nav_raw = settle_raw
                                            nav_yaml = settle_yaml
                                if self._on_playwright_snapshot is not None:
                                    self._on_playwright_snapshot(raw_name, nav_raw, nav_yaml)
                            elif (
                                self._spec.name == "playwright"
                                and not res.is_error
                                and self._on_playwright_snapshot is not None
                            ):
                                pw_raw = _extract_result_text(res)
                                pw_yaml_ext = _extract_playwright_yaml(
                                    pw_raw, snapshot_dir=self._snapshot_dir
                                )
                                self._on_playwright_snapshot(
                                    raw_name,
                                    pw_raw,
                                    pw_yaml_ext[0] if pw_yaml_ext is not None else "",
                                )
                            txt = normalize_mcp_result(
                                self._spec.name,
                                raw_name,
                                res,
                                snapshot_dir=self._snapshot_dir,
                                max_chars=self._max_chars,
                            )
                            fut.set_result(txt)
                    except BaseException as exc:
                        if not fut.done():
                            fut.set_exception(exc)
        except BaseException as exc:
            while not self._req_queue.empty():
                pending = self._req_queue.get_nowait()
                if pending is not None and not pending[2].done():
                    pending[2].set_exception(exc)

    def submit(
        self,
        loop: asyncio.AbstractEventLoop,
        kind: str,
        payload: Any,
        *,
        timeout: float,
    ) -> Any:
        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()

        def _enqueue() -> None:
            self.start_in_loop(loop)
            self._req_queue.put_nowait((kind, payload, fut))

        loop.call_soon_threadsafe(_enqueue)
        return fut.result(timeout=timeout)

    async def shutdown_async(self) -> None:
        self._req_queue.put_nowait(None)
        if self._task is not None and not self._task.done():
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(self._task, timeout=3.0)


def _extract_cdp_port(cdp_url: str | None) -> int | None:
    if not cdp_url:
        return None
    parsed = urlparse(cdp_url.strip())
    return parsed.port or 9222


def _cdp_endpoint_reachable(cdp_url: str | None) -> bool:
    if not cdp_url:
        return False
    target = cdp_url.strip().rstrip("/") + "/json/version"
    try:
        resp = httpx.get(target, timeout=0.35)
        return resp.status_code == 200
    except httpx.HTTPError:
        return False


def _mark_chrome_clean_exit(profile_dir: Path) -> None:
    """Clear Chrome 'Crashed' exit_type so 'Restore pages?' never blocks automated runs."""
    prefs = profile_dir / "Default" / "Preferences"
    if not prefs.is_file():
        return
    with contextlib.suppress(Exception):
        raw = json.loads(prefs.read_text(encoding="utf-8", errors="replace"))
        if isinstance(raw, dict):
            prof = raw.get("profile")
            if isinstance(prof, dict) and prof.get("exit_type") != "Normal":
                prof["exit_type"] = "Normal"
                prof["exited_cleanly"] = True
                prefs.write_text(json.dumps(raw), encoding="utf-8")


def _compact_tool_schema(raw_schema: dict[str, Any] | None) -> dict[str, Any]:
    """Prune verbose FastMCP/Playwright schema metadata so 15-27 tools fit inside 4K ctx."""
    if not isinstance(raw_schema, dict):
        return {"type": "object", "properties": {}}
    props = raw_schema.get("properties")
    compact_props: dict[str, Any] = {}
    if isinstance(props, dict):
        for key, val in props.items():
            if not isinstance(val, dict):
                continue
            cleaned: dict[str, Any] = {}
            for keep_key in ("type", "enum", "items", "default"):
                if keep_key in val:
                    cleaned[keep_key] = val[keep_key]
            if "anyOf" in val and "type" not in cleaned and isinstance(val["anyOf"], list):
                types = [
                    str(opt["type"])
                    for opt in val["anyOf"]
                    if isinstance(opt, dict) and opt.get("type") not in (None, "null")
                ]
                if types:
                    cleaned["type"] = types[0]
            desc = str(val.get("description") or "").strip().splitlines()
            if desc and desc[0]:
                cleaned["description"] = desc[0][:68]
            compact_props[str(key)] = cleaned or {"type": "string"}
    out: dict[str, Any] = {"type": "object", "properties": compact_props}
    req = raw_schema.get("required")
    if isinstance(req, list) and req:
        out["required"] = [str(r) for r in req]
    return out


def _pascal_to_snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


class MCPToolBridge:
    """Synchronous facade managing @playwright/mcp & Windows-MCP with C:\\ caching & budgeting."""

    def __init__(self, config: MCPConfig | None = None) -> None:
        self._config = config or MCPConfig()
        root = default_playwright_mcp_root()
        self._profile_dir = self._config.playwright_user_data_dir or (root / "chrome_profile")
        self._snapshot_dir = self._config.playwright_output_dir or (root / "snapshots")

        safe_win = tuple(t for t in self._config.windows_tools if t in SAFE_WINDOWS_ALLOWED_TOOLS)
        self._safe_windows_raw = safe_win or (
            "Snapshot",
            "App",
            "Click",
            "Type",
            "Scroll",
            "Shortcut",
        )
        self._win_name_map: dict[str, str] = {
            f"win_{_pascal_to_snake(raw)}": raw for raw in self._safe_windows_raw
        }
        self._pw_fallback = {t.name: t for t in _fallback_playwright_tools()}
        self._win_fallback = {t.name: t for t in _fallback_windows_tools(self._safe_windows_raw)}

        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_error: BaseException | None = None
        self._loop_ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._runners: dict[Literal["playwright", "windows"], _MCPServerRunner] = {}
        self._closed = False
        self._browser_window_adjusted = False
        self._pw_state_lock = threading.Lock()
        self._pw_active = False
        self._pw_url = ""
        self._pw_title = ""
        self._pw_tabs: list[str] = []
        self._pw_items: list[PlaywrightPageItem] = []
        self._pw_raw_snapshot = ""
        self._pw_updated_at = 0.0
        self._pw_refreshing = False

    @property
    def snapshot_dir(self) -> Path:
        return self._snapshot_dir

    @property
    def playwright_active(self) -> bool:
        with self._pw_state_lock:
            return self._pw_active

    @property
    def search_engine(self) -> str:
        """Configured generic web search engine used outside dedicated site contexts."""
        return self._config.search_engine

    def _write_playwright_mcp_config(self) -> Path:
        cfg_dir = self._snapshot_dir.parent
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = cfg_dir / "playwright-config.json"
        launch_args = [
            "--no-first-run",
            "--no-default-browser-check",
            "--hide-crash-restore-bubble",
            "--disable-session-crashed-bubble",
        ]
        if not self._config.playwright_headless:
            if self._config.playwright_window_mode == "fullscreen":
                launch_args.append("--start-fullscreen")
            elif self._config.playwright_window_mode == "maximized":
                launch_args.append("--start-maximized")
            cdp_port = _extract_cdp_port(self._config.playwright_cdp_url)
            if cdp_port is not None:
                launch_args.append(f"--remote-debugging-port={cdp_port}")
        browser_cfg: dict[str, Any] = {
            "launchOptions": {
                "args": launch_args,
                "ignoreDefaultArgs": [
                    "--enable-automation",
                    "--disable-blink-features=AutomationControlled",
                ],
            }
        }
        if (
            not self._config.playwright_headless
            and self._config.playwright_window_mode != "normal"
        ):
            browser_cfg["contextOptions"] = {"viewport": None}
        cfg_path.write_text(json.dumps({"browser": browser_cfg}, indent=2), encoding="utf-8")
        return cfg_path

    def _build_spec(self, server: Literal["playwright", "windows"]) -> _ServerSpec | None:
        from mcp import StdioServerParameters

        if server == "playwright":
            if not (self._config.enabled and self._config.playwright_enabled):
                return None
            cmd_parts = resolve_playwright_mcp_command(self._config.playwright_command)
            if not cmd_parts:
                return None
            self._profile_dir.mkdir(parents=True, exist_ok=True)
            self._snapshot_dir.mkdir(parents=True, exist_ok=True)
            _mark_chrome_clean_exit(self._profile_dir)
            base_tail = [
                "--output-dir",
                str(self._snapshot_dir),
                "--file-paths",
                "absolute",
                "--timeout-action",
                "5000",
                "--timeout-navigation",
                "30000",
            ]
            if not self._config.playwright_headless and _cdp_endpoint_reachable(
                self._config.playwright_cdp_url
            ):
                assert self._config.playwright_cdp_url is not None
                args = [
                    *cmd_parts[1:],
                    "--cdp-endpoint",
                    self._config.playwright_cdp_url.strip(),
                    *base_tail,
                ]
            elif not self._config.playwright_headless and self._config.playwright_use_extension:
                args = [
                    *cmd_parts[1:],
                    "--extension",
                    "--browser",
                    self._config.playwright_browser,
                    *base_tail,
                ]
            else:
                cfg_path = self._write_playwright_mcp_config()
                args = [
                    *cmd_parts[1:],
                    "--browser",
                    self._config.playwright_browser,
                    "--user-data-dir",
                    str(self._profile_dir),
                    "--config",
                    str(cfg_path),
                    *base_tail,
                ]
            if self._config.playwright_headless:
                args.append("--headless")
            return _ServerSpec(
                name="playwright",
                params=StdioServerParameters(command=cmd_parts[0], args=args),
            )

        if not (self._config.enabled and self._config.windows_enabled and sys.platform == "win32"):
            return None
        env = dict(os.environ)
        env["ANONYMIZED_TELEMETRY"] = "false"
        env["WINDOWS_MCP_WATCHDOG"] = "off"
        env["PYTHONIOENCODING"] = "utf-8"
        args = [
            "-m",
            "windows_mcp",
            "serve",
            "--transport",
            "stdio",
            "--tools",
            ",".join(self._safe_windows_raw),
        ]
        return _ServerSpec(
            name="windows",
            params=StdioServerParameters(command=sys.executable, args=args, env=env),
        )

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is not None and not self._loop.is_closed():
                return self._loop
            self._loop_ready.clear()

            def _thread_main() -> None:
                loop: asyncio.AbstractEventLoop | None = None
                try:
                    loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(loop)
                    self._loop = loop
                    self._loop_error = None
                except BaseException as exc:
                    self._loop_error = exc
                    return
                finally:
                    self._loop_ready.set()
                try:
                    loop.run_forever()
                finally:
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        with contextlib.suppress(Exception):
                            loop.run_until_complete(
                                asyncio.gather(*pending, return_exceptions=True)
                            )
                    loop.close()

            self._thread = threading.Thread(
                target=_thread_main, name="fifi-mcp-loop", daemon=True
            )
            self._thread.start()
        self._loop_ready.wait(timeout=5.0)
        if self._loop is None:
            err = self._loop_error or TimeoutError("MCP event loop did not initialize")
            raise RuntimeError(f"MCP event loop unavailable: {err}") from self._loop_error
        return self._loop

    def _get_runner(self, server: Literal["playwright", "windows"]) -> _MCPServerRunner | None:
        if self._closed:
            return None
        with self._lock:
            existing = self._runners.get(server)
            if existing is not None:
                return existing
            spec = self._build_spec(server)
            if spec is None:
                return None
            runner = _MCPServerRunner(
                spec,
                snapshot_dir=self._snapshot_dir if server == "playwright" else None,
                max_chars=self._config.snapshot_max_chars,
                on_playwright_snapshot=(
                    self._on_playwright_snapshot_raw if server == "playwright" else None
                ),
            )
            self._runners[server] = runner
            return runner

    @property
    def playwright_enabled(self) -> bool:
        return bool(self._config.enabled and self._config.playwright_enabled)

    @property
    def windows_enabled(self) -> bool:
        return bool(
            self._config.enabled
            and self._config.windows_enabled
            and sys.platform == "win32"
        )

    def can_reuse_existing_chrome(self) -> bool:
        """Return True if Playwright MCP can attach to the user's running Chrome."""
        if not self.playwright_enabled or self._config.playwright_headless:
            return False
        if self._config.playwright_use_extension:
            return True
        return _cdp_endpoint_reachable(self._config.playwright_cdp_url)

    def ensure_started(self, server: Literal["playwright", "windows"]) -> bool:
        """Start the requested MCP stdio server lazily and confirm tool handshake succeeds."""
        runner = self._get_runner(server)
        if runner is None:
            return False
        try:
            loop = self._ensure_loop()
            runner.submit(loop, "ping", None, timeout=self._config.call_timeout_seconds)
            return True
        except Exception:
            with self._lock:
                self._runners.pop(server, None)
            return False

    def is_tool(self, name: str) -> bool:
        return name in self._pw_fallback or name in self._win_name_map

    def tool_definitions(
        self,
        *,
        include_playwright: bool = True,
        include_windows: bool = True,
    ) -> list[ToolDefinition]:
        """Return budgeted ToolDefinitions (using live MCP schemas once initialized)."""
        out: list[ToolDefinition] = []
        if include_playwright and self.playwright_enabled:
            pw_runner = self._runners.get("playwright")
            live_pw = pw_runner.live_schemas if pw_runner else {}
            for name in PLAYWRIGHT_ALLOWED_TOOLS:
                if name in live_pw:
                    out.append(live_pw[name])
                elif name in self._pw_fallback:
                    out.append(self._pw_fallback[name])
        if include_windows and self.windows_enabled:
            win_runner = self._runners.get("windows")
            live_win = win_runner.live_schemas if win_runner else {}
            for pub_name in self._win_name_map:
                if pub_name in live_win:
                    out.append(live_win[pub_name])
                elif pub_name in self._win_fallback:
                    out.append(self._win_fallback[pub_name])
        return out

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> str:
        """Invoke a Playwright or Windows MCP tool synchronously with snapshot compression."""
        args = dict(arguments or {})
        server: Literal["playwright", "windows"]
        raw_name: str
        if name in self._pw_fallback:
            server = "playwright"
            raw_name = name
        elif name in self._win_name_map:
            server = "windows"
            raw_name = self._win_name_map[name]
        else:
            return f"MCP tool '{name}' is not enabled."

        # Route window state verbs cleanly through Win32/UIA rather than raw Windows-MCP resize.
        win_modes = {
            "maximize",
            "minimize",
            "restore",
            "normal",
            "normal_size",
            "original",
            "original_size",
            "original_window_size",
            "shrink",
            "fullscreen",
            "full_screen",
            "snap_left",
            "snap_right",
            "unmaximize",
        }
        coerced = _coerce_tool_args(server, raw_name, args)
        mode_val = str(coerced.get("mode", "")).strip().lower().replace(" ", "_")
        if server == "windows" and raw_name == "App" and mode_val in win_modes:
            return control_desktop_window(str(coerced.get("name", "") or ""), mode_val)
        reuse_modes = {
            "",
            "launch",
            "switch",
            "focus",
            "bring_to_front",
            "bring_into_view",
            "show",
        }
        if (
            server == "windows"
            and raw_name == "App"
            and mode_val in reuse_modes
            and sys.platform == "win32"
            and not bool(args.get("new_window"))
            and args.get("reuse_existing", True) is not False
        ):
            target_name = str(
                coerced.get("name", "") or coerced.get("executable", "") or ""
            ).strip()
            if target_name and focus_window_reliable(target_name):
                return f"Brought your open {target_name} window into view."

        runner = self._get_runner(server)
        if runner is None:
            return f"MCP server '{server}' is unavailable."

        try:
            loop = self._ensure_loop()
            result_text = str(
                runner.submit(
                    loop,
                    "call",
                    (raw_name, coerced),
                    timeout=self._config.call_timeout_seconds,
                )
            )
        except Exception as exc:
            # Drop stale session once so subsequent calls cleanly respawn if the server exited.
            with self._lock:
                self._runners.pop(server, None)
            return f"MCP tool error ({name}): {exc}"

        if (
            server == "playwright"
            and raw_name in {"browser_navigate", "browser_tabs"}
            and not self._config.playwright_headless
            and sys.platform == "win32"
        ):
            target_browser = (
                "msedge" if self._config.playwright_browser == "msedge" else "chrome"
            )
            focus_window_reliable(target_browser)
            if not self._browser_window_adjusted and self._config.playwright_window_mode in {
                "fullscreen",
                "maximized",
            }:
                self._browser_window_adjusted = True
                wmode = (
                    "fullscreen"
                    if self._config.playwright_window_mode == "fullscreen"
                    else "maximize"
                )
                control_desktop_window(target_browser, wmode)
        if server == "playwright" and raw_name == "browser_close":
            with self._pw_state_lock:
                self._pw_active = False
                self._pw_url = ""
                self._pw_title = ""
                self._pw_tabs = []
                self._pw_items = []
                self._pw_raw_snapshot = ""
                self._pw_updated_at = 0.0
        return result_text

    def _on_playwright_snapshot_raw(
        self, tool_name: str, raw_text: str, full_yaml: str
    ) -> None:
        self.update_playwright_snapshot(tool_name, raw_text, yaml_body=full_yaml)

    def update_playwright_snapshot(
        self, tool_name: str, raw_text: str, *, yaml_body: str = ""
    ) -> None:
        """Keep cached Playwright URL, title, tabs, and parsed page items synchronized."""
        if tool_name == "browser_close":
            with self._pw_state_lock:
                self._pw_active = False
                self._pw_url = ""
                self._pw_title = ""
                self._pw_tabs = []
                self._pw_items = []
                self._pw_raw_snapshot = ""
                self._pw_updated_at = 0.0
            return

        source_for_parse = raw_text
        if yaml_body.strip():
            # Pair header lines from raw_text with the unpruned YAML body.
            hdrs = "\n".join(
                ln
                for ln in raw_text.splitlines()
                if ln.lstrip().startswith(("- Page URL:", "- Page Title:"))
            )
            source_for_parse = f"{hdrs}\n```yaml\n{yaml_body}\n```" if hdrs else yaml_body

        parsed_url, parsed_title, parsed_items = parse_playwright_snapshot(
            source_for_parse, snapshot_dir=self._snapshot_dir
        )
        tabs_found: list[str] = []
        if tool_name == "browser_tabs" or "Open tabs" in raw_text:
            for ln in raw_text.splitlines():
                tm = re.match(r"^\s*(?:[-*]\s*)?\d+\s*:\s*(.+)$", ln)
                if tm:
                    tab_lbl = re.sub(r"\(current\)", "", tm.group(1), flags=re.IGNORECASE)
                    tab_lbl = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", tab_lbl).strip(" []")
                    if tab_lbl:
                        tabs_found.append(tab_lbl[:64])

        with self._pw_state_lock:
            same_url = bool(parsed_url and self._pw_url and parsed_url == self._pw_url)
            self._pw_active = True
            self._pw_updated_at = time.monotonic()
            if parsed_url:
                self._pw_url = parsed_url
            if parsed_title:
                self._pw_title = parsed_title
            if tabs_found:
                self._pw_tabs = tabs_found
            # Keep richer full-YAML parsed items if a follow-up call only echoed truncated output.
            keep_existing = bool(
                not yaml_body.strip()
                and same_url
                and len(self._pw_items) > len(parsed_items)
            )
            if not keep_existing and (parsed_items or yaml_body.strip()):
                self._pw_items = parsed_items
                self._pw_raw_snapshot = yaml_body or source_for_parse

    def cached_playwright_items(
        self,
    ) -> tuple[str, str, list[PlaywrightPageItem], float]:
        with self._pw_state_lock:
            return self._pw_url, self._pw_title, list(self._pw_items), self._pw_updated_at

    def refresh_browser_context(self, *, force: bool = True) -> dict[str, Any]:
        """Refresh live Playwright ARIA page metadata synchronously or from cache."""
        with self._pw_state_lock:
            active = self._pw_active
            age = time.monotonic() - self._pw_updated_at if self._pw_updated_at else 999.0
        if not active and not force:
            return {}
        if force or age >= 2.0:
            res = self.call_tool("browser_snapshot", {})
            if not res.startswith("MCP tool error:"):
                # call_tool with a monkeypatched stub may bypass _MCPServerRunner callback.
                _, _, _, updated_at = self.cached_playwright_items()
                if time.monotonic() - updated_at > 1.0 or not self._pw_items:
                    self.update_playwright_snapshot("browser_snapshot", res)
        return self._format_browser_context_dict()

    def _format_browser_context_dict(self) -> dict[str, Any]:
        with self._pw_state_lock:
            if not self._pw_active and not self._pw_items and not self._pw_url:
                return {}
            url = self._pw_url
            title = self._pw_title
            tabs = list(self._pw_tabs)
            items = list(self._pw_items)

        videos = [
            it
            for it in items
            if it.section == "content"
            and it.role in {"Video", "HeadingLink"}
            and not it.href.startswith("/@")
        ]
        other_content = [
            it
            for it in items
            if it.section == "content"
            and it.role not in {"Video", "HeadingLink"}
            and not it.href.startswith("/@")
        ]
        ranked = videos + other_content + [
            it for it in items if it.section == "shorts"
        ]
        if not ranked:
            ranked = [it for it in items if it.section != "ad"]
        els = [
            {
                "name": it.title[:90],
                "role": it.role,
                "href": it.href,
                "x": 0,
                "y": 0,
            }
            for it in ranked[:32]
        ]
        snip_titles = "; ".join(it.title[:48] for it in ranked[:5])
        snippet = f"{title} — {snip_titles}".strip(" —") if snip_titles else title
        return {
            "url": url,
            "title": title,
            "tabs": tabs,
            "snippet": snippet,
            "elements": els,
        }

    def capture_browser_context(self) -> dict[str, Any]:
        """Non-blocking live Chrome context reader wired into ScreenAwarenessEngine."""
        with self._pw_state_lock:
            active = self._pw_active
            updated_at = self._pw_updated_at
            refreshing = self._pw_refreshing
        if not active:
            return {}

        has_live_runner = self._runners.get("playwright") is not None
        age = (time.monotonic() - updated_at) if updated_at else 999.0
        if has_live_runner and age >= 6.0 and not refreshing and not self._closed:
            def _bg_refresh() -> None:
                try:
                    self.refresh_browser_context(force=True)
                except Exception:
                    pass
                finally:
                    with self._pw_state_lock:
                        self._pw_refreshing = False

            with self._pw_state_lock:
                if not self._pw_refreshing:
                    self._pw_refreshing = True
                    threading.Thread(
                        target=_bg_refresh,
                        name="fifi-pw-ctx-refresh",
                        daemon=True,
                    ).start()
        return self._format_browser_context_dict()

    def close(self) -> None:
        """Terminate child MCP servers and background event loop cleanly."""
        self._closed = True
        self._browser_window_adjusted = False
        with self._pw_state_lock:
            self._pw_active = False
        with self._lock:
            runners = list(self._runners.values())
            self._runners.clear()
            loop = self._loop
            thread = self._thread
            self._loop = None
            self._thread = None

        if loop is not None and not loop.is_closed():
            if runners:
                async def _stop_all() -> None:
                    await asyncio.gather(
                        *(r.shutdown_async() for r in runners),
                        return_exceptions=True,
                    )

                with contextlib.suppress(Exception):
                    fut = asyncio.run_coroutine_threadsafe(_stop_all(), loop)
                    fut.result(timeout=4.0)
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(loop.stop)
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
