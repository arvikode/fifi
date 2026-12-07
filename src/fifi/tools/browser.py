"""Hybrid maximized single-window tabbed Chrome/Edge controller via Playwright."""

from __future__ import annotations

import contextlib
import difflib
import json
import os
import queue
import re
import threading
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

_SITE_ALIASES: dict[str, str] = {
    "google": "https://www.google.com",
    "youtube": "https://www.youtube.com",
    "gmail": "https://mail.google.com",
    "github": "https://github.com",
    "wikipedia": "https://en.wikipedia.org",
    "reddit": "https://www.reddit.com",
    "linkedin": "https://www.linkedin.com",
    "amazon": "https://www.amazon.com",
    "chatgpt": "https://chatgpt.com",
    "claude": "https://claude.ai",
    "maps": "https://maps.google.com",
    "google maps": "https://maps.google.com",
    "news": "https://news.google.com",
}

_SEARCH_TEMPLATES: dict[str, str] = {
    "duckduckgo": "https://duckduckgo.com/?q={q}",
    "google": "https://www.google.com/search?q={q}",
    "bing": "https://www.bing.com/search?q={q}",
    "youtube": "https://www.youtube.com/results?search_query={q}",
    "wikipedia": "https://en.wikipedia.org/wiki/Special:Search?search={q}",
    "github": "https://github.com/search?q={q}",
    "amazon": "https://www.amazon.com/s?k={q}",
    "reddit": "https://www.reddit.com/search/?q={q}",
}


def _detect_browser_captcha_page(url: str, body_text: str = "") -> bool:
    """Return True when a page displays a CAPTCHA or anti-bot verification gate."""
    hay = f"{url} {body_text[:1500]}".lower()
    return any(
        pat in hay
        for pat in (
            "google.com/sorry",
            "/sorry/index",
            "i'm not a robot",
            "our systems have detected unusual traffic",
            "verify you are human",
            "confirm you're not a bot",
            "cf-turnstile",
            "hcaptcha",
            "recaptcha",
        )
    )

_ORDINALS: dict[str, int] = {
    "first": 1,
    "1st": 1,
    "one": 1,
    "second": 2,
    "2nd": 2,
    "two": 2,
    "third": 3,
    "3rd": 3,
    "three": 3,
    "fourth": 4,
    "4th": 4,
    "four": 4,
    "fifth": 5,
    "5th": 5,
    "five": 5,
    "sixth": 6,
    "6th": 6,
    "six": 6,
    "seventh": 7,
    "7th": 7,
    "seven": 7,
    "eighth": 8,
    "8th": 8,
    "eight": 8,
    "ninth": 9,
    "9th": 9,
    "nine": 9,
    "tenth": 10,
    "10th": 10,
    "ten": 10,
}

_FILLER_TARGET_WORDS: frozenset[str] = frozenset(
    {
        "the",
        "on",
        "result",
        "results",
        "link",
        "links",
        "item",
        "items",
        "video",
        "videos",
        "song",
        "songs",
        "track",
        "tracks",
        "tile",
        "tiles",
        "card",
        "cards",
        "clip",
        "thumbnail",
        "button",
        "option",
        "youtube",
        "google",
        "number",
        "one",
    }
)

_VISUAL_SCREEN_INDEX_JS = """(maxItems) => {
    const vw = window.innerWidth || 1280;
    const vh = window.innerHeight || 720;
    const out = [];
    const seen = new Set();
    const host = (location.hostname || '').toLowerCase();

    if (host.includes('youtube.com')) {
        const cards = Array.from(document.querySelectorAll(
            'ytd-video-renderer, ytd-rich-item-renderer, ' +
            'ytd-compact-video-renderer, ytd-playlist-video-renderer'
        ));
        const pool = cards.length > 0
            ? cards
            : Array.from(document.querySelectorAll('yt-lockup-view-model'));
        for (const card of pool) {
            const adSel =
                'ytd-ad-slot-renderer, ytd-in-feed-ad-layout-renderer, ' +
                'ytd-promoted-sparkles-web-renderer, [hidden]';
            if (card.closest(adSel) || card.querySelector('ytd-in-feed-ad-layout-renderer')) {
                continue;
            }
            const rect = card.getBoundingClientRect();
            if (rect.width < 40 || rect.height < 40) continue;
            if (rect.right <= 0 || rect.left >= vw - 12 || rect.bottom <= 0) continue;
            const anchor =
                card.querySelector('a#video-title, a#video-title-link') ||
                card.querySelector('a[class*="Title" i], h3 a') ||
                Array.from(card.querySelectorAll('a[href*="/watch"]')).find((el) => {
                    const label = (
                        el.getAttribute('title') || el.innerText || ''
                    ).replace(/\\s+/g, ' ').trim();
                    return label.length >= 4 && !/^\\d+:\\d+(?::\\d+)?$/.test(label) &&
                        label !== 'LIVE' && label !== 'Watch';
                });
            if (!anchor) continue;
            const href = (anchor.href || '').split('&pp=')[0];
            if (!href || !href.includes('/watch') || seen.has(href)) continue;
            const headingEl = card.querySelector('h3, #video-title, a[class*="Title" i]');
            const raw = (
                anchor.getAttribute('title') ||
                (headingEl ? headingEl.innerText : '') ||
                anchor.innerText ||
                anchor.getAttribute('aria-label') ||
                ''
            ).replace(/\\s+/g, ' ').trim();
            if (!raw || raw.length < 3 || /^\\d+:\\d+(?::\\d+)?$/.test(raw)) continue;
            seen.add(href);
            const aRect = anchor.getBoundingClientRect();
            const useA = aRect.width > 5 && aRect.height > 5;
            out.push({
                name: raw.slice(0, 90),
                role: 'Video',
                href,
                x: Math.round(useA ? aRect.left + aRect.width / 2 : rect.left + rect.width / 2),
                y: Math.round(useA ? aRect.top + aRect.height / 2 : rect.top + rect.height / 2),
                top: Math.round(rect.top),
                left: Math.round(rect.left),
            });
        }
        out.sort((a, b) => (Math.floor(a.top / 120) - Math.floor(b.top / 120)) || a.left - b.left);
    }

    if (out.length === 0) {
        const sel = 'main a, h3 a, a h3, article a, [role="main"] a, a, button';
        const els = document.querySelectorAll(sel);
        for (const el of els) {
            const rect = el.getBoundingClientRect();
            if (rect.width < 8 || rect.height < 8) continue;
            if (rect.right <= 0 || rect.left >= vw || rect.bottom <= 0) continue;
            if (rect.top >= vh * 2.2) continue;
            const raw = (
                el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || ''
            ).replace(/\\s+/g, ' ').trim();
            if (!raw || raw.length < 2 || raw.length > 100 || seen.has(raw.toLowerCase())) continue;
            seen.add(raw.toLowerCase());
            const tag = (el.tagName || '').toLowerCase();
            out.push({
                name: raw.slice(0, 90),
                role: tag === 'button' ? 'Button' : 'Link',
                href: el.href || '',
                x: Math.round(rect.left + rect.width / 2),
                y: Math.round(rect.top + rect.height / 2),
                top: Math.round(rect.top),
                left: Math.round(rect.left),
            });
            if (out.length >= maxItems) break;
        }
        out.sort((a, b) => (Math.floor(a.top / 60) - Math.floor(b.top / 60)) || (a.left - b.left));
    }
    return out.slice(0, maxItems);
}"""


def default_browser_profile_dir() -> Path:
    """Keep Fifi's persistent Chrome/Edge profile on C:\\ outside personal logins."""
    local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    return local_app_data / "fifi" / "browser_profile"


def normalize_url_or_site(target: str) -> str:
    """Convert natural spoken site names or domains into valid HTTPS URLs."""
    raw = target.strip().strip("\"'")
    if not raw:
        return "https://www.google.com"
    spoken = re.sub(r"\s+dot\s+", ".", raw, flags=re.IGNORECASE).strip()
    lower = spoken.lower().rstrip(".!?")
    if lower in _SITE_ALIASES:
        return _SITE_ALIASES[lower]
    if lower.startswith(("http://", "https://")):
        return spoken
    if "." in lower and " " not in lower:
        return f"https://{spoken}"
    encoded = urllib.parse.quote_plus(raw)
    return f"https://www.google.com/search?q={encoded}"


def _host_key(url: str) -> str:
    netloc = urllib.parse.urlparse(url).netloc.lower()
    return netloc.removeprefix("www.")


@dataclass
class _BrowserJob:
    fn: Callable[[], str]
    done: threading.Event
    result: str = ""
    error: Exception | None = None


class BrowserController:
    """Thread-safe Playwright controller maintaining one maximized tabbed Chrome/Edge window."""

    def __init__(
        self,
        profile_dir: Path | None = None,
        preferred_channel: str = "chrome",
        cdp_url: str = "http://127.0.0.1:9222",
    ) -> None:
        self._profile_dir = profile_dir or default_browser_profile_dir()
        self._preferred_channel = preferred_channel
        self._cdp_url = cdp_url

        self._jobs: queue.Queue[_BrowserJob | None] = queue.Queue()
        self._worker: threading.Thread | None = None
        self._worker_lock = threading.Lock()

        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._using_cdp = False
        self._busy = False
        self._cache_lock = threading.Lock()
        self._cached_context: dict[str, Any] = {}

    def is_running(self) -> bool:
        """Return True once Fifi has an active browser context open."""
        return self._context is not None and self._page is not None

    def cached_screen_context(self) -> dict[str, Any]:
        """Return the last captured browser DOM snapshot with 0 ms wait."""
        with self._cache_lock:
            return dict(self._cached_context)

    def _run_on_worker(self, fn: Callable[[], str], timeout: float = 20.0) -> str:
        with self._worker_lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(
                    target=self._worker_loop,
                    name="fifi-browser",
                    daemon=True,
                )
                self._worker.start()

        job = _BrowserJob(fn=fn, done=threading.Event())
        self._jobs.put(job)
        if not job.done.wait(timeout=timeout):
            raise TimeoutError("Browser action timed out.")
        if job.error is not None:
            raise job.error
        return job.result

    def _worker_loop(self) -> None:
        try:
            while True:
                job = self._jobs.get()
                if job is None:
                    return
                self._busy = True
                try:
                    job.result = job.fn()
                except Exception as exc:
                    job.error = exc
                finally:
                    self._busy = False
                    job.done.set()
        finally:
            self._cleanup_worker_resources()

    def _cleanup_worker_resources(self) -> None:
        with contextlib.suppress(Exception):
            if self._context is not None and not self._using_cdp:
                self._context.close()
        with contextlib.suppress(Exception):
            if self._browser is not None and self._using_cdp:
                self._browser.close()
        with contextlib.suppress(Exception):
            if self._playwright is not None:
                self._playwright.stop()
        self._page = None
        self._context = None
        self._browser = None
        self._playwright = None

    def close(self) -> None:
        """Close the Playwright worker and persistent browser session cleanly."""
        worker = self._worker
        if worker is not None and worker.is_alive():
            self._jobs.put(None)
            worker.join(timeout=3.0)
        self._worker = None

    def _cdp_reachable(self) -> bool:
        try:
            resp = httpx.get(f"{self._cdp_url}/json/version", timeout=0.35)
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    def _maximize_window(self, page: Any) -> None:
        """Force real OS maximized state so Chrome always fills the desktop properly."""
        with contextlib.suppress(Exception):
            cdp = page.context.new_cdp_session(page)
            win = cdp.send("Browser.getWindowForTarget")
            cdp.send(
                "Browser.setWindowBounds",
                {"windowId": win["windowId"], "bounds": {"windowState": "maximized"}},
            )
            cdp.detach()

    def _mark_profile_clean_exit(self) -> None:
        """Clear Chrome 'Crashed' flag so the 'Restore pages?' popup never blocks views."""
        prefs_path = self._profile_dir / "Default" / "Preferences"
        if not prefs_path.exists():
            return
        with contextlib.suppress(Exception):
            raw = json.loads(prefs_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw, dict):
                prof = raw.get("profile")
                if isinstance(prof, dict) and prof.get("exit_type") != "Normal":
                    prof["exit_type"] = "Normal"
                    prof["exited_cleanly"] = True
                    prefs_path.write_text(json.dumps(raw), encoding="utf-8")

    def _launch_persistent_context(self) -> Any:
        self._using_cdp = False
        self._profile_dir.mkdir(parents=True, exist_ok=True)
        self._mark_profile_clean_exit()
        channels = (
            [self._preferred_channel, "msedge", None]
            if self._preferred_channel == "chrome"
            else [self._preferred_channel, "chrome", None]
        )
        last_exc: Exception | None = None
        for channel in channels:
            try:
                kwargs: dict[str, Any] = {
                    "user_data_dir": str(self._profile_dir),
                    "headless": False,
                    "viewport": None,
                    "args": [
                        "--no-first-run",
                        "--start-maximized",
                        "--hide-crash-restore-bubble",
                        "--disable-session-crashed-bubble",
                    ],
                }
                if channel is not None:
                    kwargs["channel"] = channel
                ctx = self._playwright.chromium.launch_persistent_context(**kwargs)
                return ctx
            except Exception as exc:
                last_exc = exc
                continue
        raise RuntimeError(f"Could not launch Chrome/Edge browser: {last_exc}")

    def _ensure_page(self, *, new_tab: bool = False, new_window: bool = False) -> Any:
        if new_window and self._context is not None:
            # Explicit user request for a separate OS window launches a fresh context/page.
            self._cleanup_worker_resources()

        if self._page is not None and not new_tab and not new_window:
            try:
                if not self._page.is_closed():
                    return self._page
            except Exception:
                self._page = None

        if self._context is not None and not new_window:
            try:
                if new_tab:
                    self._page = self._context.new_page()
                    return self._page
                pages = [p for p in self._context.pages if not p.is_closed()]
                self._page = pages[-1] if pages else self._context.new_page()
                return self._page
            except Exception:
                self._cleanup_worker_resources()

        from playwright.sync_api import sync_playwright

        self._playwright = sync_playwright().start()

        if self._cdp_reachable():
            self._browser = self._playwright.chromium.connect_over_cdp(self._cdp_url)
            self._using_cdp = True
            self._context = (
                self._browser.contexts[0]
                if self._browser.contexts
                else self._browser.new_context()
            )
            pages = [p for p in self._context.pages if not p.is_closed()]
            if new_tab or not pages:
                self._page = self._context.new_page()
            else:
                self._page = pages[-1]
            self._maximize_window(self._page)
            return self._page

        self._context = self._launch_persistent_context()
        pages = [p for p in self._context.pages if not p.is_closed()]
        self._page = pages[0] if pages else self._context.new_page()
        self._maximize_window(self._page)
        return self._page

    def _should_open_new_tab(self, page: Any, target_url: str) -> bool:
        current = (page.url or "").strip()
        if not current or current in {"about:blank", "chrome://newtab/", "edge://newtab/"}:
            return False
        cur_host = _host_key(current)
        dst_host = _host_key(target_url)
        if not cur_host or not dst_host:
            return False
        # Navigating from a distinct open site to another site opens a tidy tab in the same window.
        return cur_host != dst_host and "google." not in cur_host

    def _wait_if_youtube_hydrating(self, page: Any, timeout_ms: int = 4000) -> None:
        if "youtube.com" in (page.url or "").lower():
            with contextlib.suppress(Exception):
                page.wait_for_selector(
                    "ytd-rich-item-renderer, ytd-video-renderer, "
                    "yt-lockup-view-model, a[href*='/watch']",
                    timeout=timeout_ms,
                )

    def _snapshot_page_unlocked(self, page: Any, max_items: int = 24) -> dict[str, Any]:
        title = ""
        url = ""
        tabs: list[str] = []
        elements: list[dict[str, Any]] = []
        snippet = ""
        with contextlib.suppress(Exception):
            url = page.url or ""
            title = (page.title() or "").strip()
        with contextlib.suppress(Exception):
            if self._context is not None:
                tabs = [
                    ((p.title() or "").strip() or (p.url or "Tab"))
                    for p in self._context.pages
                    if not p.is_closed()
                ]
        with contextlib.suppress(Exception):
            raw_els = page.evaluate(_VISUAL_SCREEN_INDEX_JS, max_items)
            if isinstance(raw_els, list):
                elements = raw_els
        with contextlib.suppress(Exception):
            snippet = page.evaluate(
                "() => (document.body ? document.body.innerText : '')"
                ".replace(/\\s+/g, ' ').trim().slice(0, 320)"
            )
        snapshot = {
            "url": url,
            "title": title,
            "tabs": tabs,
            "elements": elements,
            "snippet": snippet,
        }
        with self._cache_lock:
            self._cached_context = snapshot
        return snapshot

    def capture_screen_context(self) -> dict[str, Any]:
        """Collect current browser tabs & visually ordered tiles without blocking user tasks."""
        if not self.is_running() or self._busy:
            return self.cached_screen_context()

        box: dict[str, Any] = {}

        def _act() -> str:
            if self._page is not None and not self._page.is_closed():
                box.update(self._snapshot_page_unlocked(self._page))
            return "ok"

        try:
            self._run_on_worker(_act, timeout=1.5)
            return box or self.cached_screen_context()
        except Exception:
            return self.cached_screen_context()

    def _focus_os_browser(self) -> None:
        with contextlib.suppress(Exception):
            from fifi.tools.screen import focus_window_by_name

            focus_window_by_name("chrome") or focus_window_by_name("edge")

    def _verify_navigation(
        self,
        page: Any,
        expected_url: str,
        before_url: str,
        label: str,
    ) -> tuple[bool, str]:
        """Confirm browser URL/page state actually changed instead of trusting goto blindly."""
        exp_host = _host_key(expected_url)
        actual_url = (page.url or "").strip()
        if (
            before_url
            and exp_host
            and _host_key(actual_url) == _host_key(before_url)
            and exp_host != _host_key(before_url)
        ):
            with contextlib.suppress(Exception):
                page.wait_for_url(
                    lambda u: _host_key(str(u)) != _host_key(before_url),
                    timeout=1500,
                )
            actual_url = (page.url or "").strip()

        title = ""
        with contextlib.suppress(Exception):
            title = (page.title() or "").strip()

        if not actual_url or actual_url == "about:blank" or actual_url.startswith("chrome-error://"):
            return (
                False,
                f"I tried opening {label}, but the page failed to load ({actual_url or 'blank'}).",
            )
        if (
            before_url
            and exp_host
            and _host_key(before_url) != exp_host
            and _host_key(actual_url) == _host_key(before_url)
        ):
            return (
                False,
                f"I tried opening {label}, but Chrome is still on {title or actual_url}.",
            )
        return True, f"Opened {title or label}."

    def has_site_tab(self, host_hint: str) -> bool:
        """Check whether an open Chrome/Edge tab matches `host_hint` (e.g. 'youtube.com')."""
        needle = host_hint.strip().lower()
        if not needle:
            return False
        cached = self.cached_screen_context()
        if needle in str(cached.get("url") or "").lower():
            return True
        tabs = cached.get("tabs") or []
        if isinstance(tabs, list) and any(needle.split(".")[0] in str(t).lower() for t in tabs):
            return True
        if self._context is None:
            return False
        with contextlib.suppress(Exception):
            for p in self._context.pages:
                if not p.is_closed() and (
                    needle in (p.url or "").lower()
                    or needle.split(".")[0] in (p.title() or "").lower()
                ):
                    return True
        return False

    def _find_matching_tab_unlocked(self, target: str) -> Any | None:
        if self._context is None or not target.strip():
            return None
        url = normalize_url_or_site(target)
        dst_host = _host_key(url)
        low = target.strip().lower()
        pages = [p for p in self._context.pages if not p.is_closed()]
        for p in reversed(pages):
            p_url = (p.url or "").strip()
            p_host = _host_key(p_url)
            p_title = (p.title() or "").strip().lower()
            if dst_host and p_host == dst_host:
                return p
            if low and (low in p_title or low in p_url.lower()):
                return p
        return None

    def open_browser(
        self,
        target: str = "",
        *,
        new_tab: bool = False,
        new_window: bool = False,
        prefer_existing_tab: bool = False,
    ) -> str:
        """Open Fifi's maximized Chrome/Edge browser and verify navigation visually."""
        def _act() -> str:
            page = self._ensure_page(new_tab=new_tab, new_window=new_window)
            self._maximize_window(page)
            page.bring_to_front()
            self._focus_os_browser()
            if target.strip():
                url = normalize_url_or_site(target)
                before_url = (page.url or "").strip()
                dst_host = _host_key(url)
                cur_host = _host_key(before_url)
                is_bare_site = target.strip().lower() in _SITE_ALIASES or (
                    urllib.parse.urlparse(url).path in {"", "/"}
                )
                if (
                    not new_tab
                    and not new_window
                    and (prefer_existing_tab or (is_bare_site and cur_host != dst_host))
                ):
                    existing = self._find_matching_tab_unlocked(target)
                    if existing is not None:
                        self._page = existing
                        self._maximize_window(existing)
                        existing.bring_to_front()
                        self._focus_os_browser()
                        snap = self._snapshot_page_unlocked(existing)
                        title = str(snap.get("title") or "").strip()
                        return f"Switched to {title or target.strip()}."
                if not new_tab and not new_window and self._should_open_new_tab(page, url):
                    page = self._ensure_page(new_tab=True)
                    page.bring_to_front()
                    self._focus_os_browser()
                    before_url = (page.url or "").strip()
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=15000)
                except Exception as exc:
                    self._snapshot_page_unlocked(page)
                    return f"I couldn't open {target.strip()}: {exc}"
                self._wait_if_youtube_hydrating(page, timeout_ms=4000)
                self._snapshot_page_unlocked(page)
                self._focus_os_browser()
                _ok, verified_msg = self._verify_navigation(page, url, before_url, target.strip())
                return verified_msg
            if not page.url or page.url == "about:blank":
                try:
                    page.goto(
                        "https://www.google.com", wait_until="domcontentloaded", timeout=15000
                    )
                except Exception as exc:
                    self._snapshot_page_unlocked(page)
                    return f"Opened Chrome, though the start page didn't load: {exc}"
            snap = self._snapshot_page_unlocked(page)
            self._focus_os_browser()
            cur_url = str(snap.get("url") or "")
            if cur_url.startswith("chrome-error://"):
                return "Opened Chrome, though the active tab failed to load."
            title = str(snap.get("title") or "").strip()
            if new_tab:
                return (
                    f"Opened a new browser tab ({title})."
                    if title
                    else "Opened a new browser tab."
                )
            return f"Chrome is open on {title}." if title else "Chrome is open."

        return self._run_on_worker(_act)

    def navigate(self, target: str) -> str:
        """Navigate the browser to a website URL or named site."""
        return self.open_browser(target)

    def search(self, query: str, site: str | None = None, *, new_tab: bool = False) -> str:
        """Search on a named website (YouTube, Google, etc.) or active page search bar."""
        clean_q = query.strip()
        if not clean_q:
            return "What would you like me to search for?"

        def _act() -> str:
            page = self._ensure_page(new_tab=new_tab)
            self._maximize_window(page)
            page.bring_to_front()
            self._focus_os_browser()
            site_key = (site or "").strip().lower()
            before_url = (page.url or "").strip()
            if site_key in _SEARCH_TEMPLATES:
                url = _SEARCH_TEMPLATES[site_key].format(q=urllib.parse.quote_plus(clean_q))
                if not new_tab and self._should_open_new_tab(page, url):
                    page = self._ensure_page(new_tab=True)
                    page.bring_to_front()
                    self._focus_os_browser()
                    before_url = (page.url or "").strip()
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=15000)
                except Exception as exc:
                    self._snapshot_page_unlocked(page)
                    return f"I couldn't search {site_key.title()} for {clean_q}: {exc}"
                self._wait_if_youtube_hydrating(page, timeout_ms=4500)
                snap = self._snapshot_page_unlocked(page)
                if _detect_browser_captcha_page(
                    str(page.url or ""), str(snap.get("snippet") or "")
                ):
                    return (
                        "Chrome hit a human-verification / CAPTCHA check on that page, so I "
                        "stopped automation there. Please complete the check yourself in Chrome "
                        "and tell me when to continue."
                    )
                ok, err_msg = self._verify_navigation(page, url, before_url, site_key.title())
                if not ok:
                    return err_msg
                n_items = len(snap.get("elements") or [])
                if n_items > 0:
                    return f"Searched {site_key.title()} for {clean_q} — showing {n_items} items."
                return f"Searched {site_key.title()} for {clean_q}."

            current_url = before_url.lower()
            if current_url and current_url != "about:blank" and not site_key:
                for active_site in ("youtube", "github", "wikipedia", "reddit", "amazon"):
                    if active_site in current_url:
                        url = _SEARCH_TEMPLATES[active_site].format(
                            q=urllib.parse.quote_plus(clean_q)
                        )
                        try:
                            page.goto(url, wait_until="domcontentloaded", timeout=15000)
                        except Exception as exc:
                            self._snapshot_page_unlocked(page)
                            return (
                                f"I couldn't search {active_site.title()} for {clean_q}: {exc}"
                            )
                        self._wait_if_youtube_hydrating(page, timeout_ms=4500)
                        snap = self._snapshot_page_unlocked(page)
                        if _detect_browser_captcha_page(
                            str(page.url or ""), str(snap.get("snippet") or "")
                        ):
                            return (
                                "Chrome hit a human-verification / CAPTCHA check on that page, "
                                "so I stopped automation there. Please complete the check yourself "
                                "in Chrome and tell me when to continue."
                            )
                        ok, err_msg = self._verify_navigation(
                            page, url, before_url, active_site.title()
                        )
                        if not ok:
                            return err_msg
                        n_items = len(snap.get("elements") or [])
                        if n_items > 0:
                            return (
                                f"Searched {active_site.title()} for {clean_q} — "
                                f"showing {n_items} items."
                            )
                        return f"Searched {active_site.title()} for {clean_q}."
                box = page.locator(
                    'input[type="search"]:visible, input[name="search_query"]:visible, '
                    'input[name="q"]:visible, textarea[name="q"]:visible, '
                    'input[placeholder*="Search" i]:visible'
                ).first
                if box.count() > 0:
                    box.fill(clean_q)
                    box.press("Enter")
                    with contextlib.suppress(Exception):
                        page.wait_for_url(lambda u: str(u) != before_url, timeout=2000)
                    with contextlib.suppress(Exception):
                        page.wait_for_load_state("domcontentloaded", timeout=10000)
                    self._wait_if_youtube_hydrating(page, timeout_ms=4000)
                    snap = self._snapshot_page_unlocked(page)
                    after_url = (page.url or "").strip()
                    snippet_low = str(snap.get("snippet") or "").lower()
                    if _detect_browser_captcha_page(after_url, snippet_low):
                        return (
                            "Chrome hit a human-verification / CAPTCHA check on that page, so I "
                            "stopped automation there. Please complete the check yourself in "
                            "Chrome and tell me when to continue."
                        )
                    if after_url != before_url or clean_q.lower() in snippet_low:
                        return f"Searched for {clean_q}."
                    return (
                        f"Entered {clean_q} in search, though the results page didn't update yet."
                    )

            url = _SEARCH_TEMPLATES["duckduckgo"].format(q=urllib.parse.quote_plus(clean_q))
            if not new_tab and self._should_open_new_tab(page, url):
                page = self._ensure_page(new_tab=True)
                page.bring_to_front()
                self._focus_os_browser()
                before_url = (page.url or "").strip()
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=15000)
            except Exception as exc:
                self._snapshot_page_unlocked(page)
                return f"I couldn't search DuckDuckGo for {clean_q}: {exc}"
            snap = self._snapshot_page_unlocked(page)
            if _detect_browser_captcha_page(
                str(page.url or ""), str(snap.get("snippet") or "")
            ):
                return (
                    "Chrome hit a human-verification / CAPTCHA check on that page, so I stopped "
                    "automation there. Please complete the check yourself in Chrome and tell me "
                    "when to continue."
                )
            ok, err_msg = self._verify_navigation(page, url, before_url, "DuckDuckGo")
            if not ok:
                return err_msg
            return f"Searched DuckDuckGo for {clean_q}."

        return self._run_on_worker(_act)

    def switch_tab(self, target: str) -> str:
        """Switch to next, previous, numbered, or named Chrome tab."""
        low = target.strip().lower()

        def _act() -> str:
            page = self._ensure_page()
            if self._context is None:
                return "Chrome isn't open."
            pages = [p for p in self._context.pages if not p.is_closed()]
            if len(pages) <= 1:
                return "Only one browser tab is open."
            try:
                cur_idx = pages.index(page)
            except ValueError:
                cur_idx = len(pages) - 1

            chosen = page
            if "next" in low:
                chosen = pages[(cur_idx + 1) % len(pages)]
            elif "prev" in low or "last" in low:
                chosen = pages[(cur_idx - 1) % len(pages)]
            else:
                tokens = [t for t in re.findall(r"[a-z0-9]+", low)]
                ord_num = next((_ORDINALS[t] for t in tokens if t in _ORDINALS), None)
                if ord_num is None:
                    ord_num = next((int(t) for t in tokens if t.isdigit()), None)
                if ord_num is not None and 1 <= ord_num <= len(pages):
                    chosen = pages[ord_num - 1]
                else:
                    match = next(
                        (
                            p
                            for p in pages
                            if low in (p.title() or "").lower() or low in (p.url or "").lower()
                        ),
                        None,
                    )
                    if match is None:
                        return f"I couldn't find a tab matching '{target}'."
                    chosen = match
            self._page = chosen
            chosen.bring_to_front()
            self._focus_os_browser()
            self._snapshot_page_unlocked(chosen)
            return f"Switched to {chosen.title().strip() or 'tab'}."

        return self._run_on_worker(_act)

    def close_current_tab(self) -> str:
        """Close the active browser tab while keeping the window alive cleanly."""
        def _act() -> str:
            if self._page is None or self._page.is_closed() or self._context is None:
                return "No browser tab is open."
            title = (self._page.title() or "").strip() or "current tab"
            self._page.close()
            pages = [p for p in self._context.pages if not p.is_closed()]
            self._page = pages[-1] if pages else None
            if self._page is not None:
                self._page.bring_to_front()
                self._snapshot_page_unlocked(self._page)
            return f"Closed {title}."

        return self._run_on_worker(_act)

    def scroll(self, direction: str = "down", amount: float = 0.8) -> str:
        """Scroll active page & verify actual pixel/content movement before confirming."""
        dir_low = direction.strip().lower() or "down"

        def _measure(page: Any) -> dict[str, Any]:
            res = page.evaluate(
                """() => {
                    const doc = document.documentElement || document.body;
                    const winY = Math.round(window.scrollY || doc.scrollTop || 0);
                    const totalH = (doc.scrollHeight || 0) - window.innerHeight;
                    const winMax = Math.max(0, Math.round(totalH));
                    let cTop = 0;
                    let cMax = 0;
                    const cx = Math.floor((window.innerWidth || 1280) / 2);
                    const cy = Math.floor((window.innerHeight || 720) / 2);
                    let node = document.elementFromPoint(cx, cy);
                    while (node && node !== document.body && node !== document.documentElement) {
                        const st = getComputedStyle(node);
                        const oy = (st.overflowY || '').toLowerCase();
                        const canScroll = node.scrollHeight > node.clientHeight + 20;
                        if ((oy === 'auto' || oy === 'scroll') && canScroll) {
                            cTop = Math.round(node.scrollTop);
                            cMax = Math.round(node.scrollHeight - node.clientHeight);
                            break;
                        }
                        node = node.parentElement;
                    }
                    const items = document.querySelectorAll(
                        'ytd-video-renderer, ytd-rich-item-renderer, h1, h2, h3'
                    );
                    let firstTxt = '';
                    let firstTop = 0;
                    for (const el of items) {
                        const r = el.getBoundingClientRect();
                        const visible = r.width > 20 && r.height > 10 && r.bottom > 60;
                        if (visible && r.top < window.innerHeight) {
                            const t = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                            if (t.length >= 3) {
                                firstTxt = t.slice(0, 55);
                                firstTop = Math.round(r.top);
                                break;
                            }
                        }
                    }
                    return {winY, winMax, cTop, cMax, firstTxt, firstTop};
                }"""
            )
            if isinstance(res, dict):
                return res
            return {"winY": 0, "winMax": 0, "cTop": 0, "cMax": 0, "firstTxt": "", "firstTop": 0}

        def _act() -> str:
            page = self._ensure_page()
            page.bring_to_front()
            before = _measure(page)
            if dir_low == "top":
                if int(before.get("winY", 0)) <= 4 and int(before.get("cTop", 0)) <= 4:
                    return "You're already at the top of this page."
                page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
                page.wait_for_timeout(100)
                self._snapshot_page_unlocked(page)
                return "Scrolled to the top."
            if dir_low == "bottom":
                page.evaluate(
                    "window.scrollTo({top: document.body.scrollHeight, behavior: 'instant'})"
                )
                page.wait_for_timeout(100)
                self._snapshot_page_unlocked(page)
                return "Scrolled to the bottom."

            sign = -1 if dir_low == "up" else 1
            vp = page.viewport_size or {"width": 1280, "height": 720}
            dy = int(max(420, vp["height"] * amount) * sign)

            with contextlib.suppress(Exception):
                page.mouse.move(vp["width"] // 2, vp["height"] // 2)
                page.mouse.wheel(0, dy)
            page.wait_for_timeout(220)
            after = _measure(page)

            def _moved(b: dict[str, Any], a: dict[str, Any]) -> bool:
                d_win = abs(int(a.get("winY", 0)) - int(b.get("winY", 0)))
                d_cnt = abs(int(a.get("cTop", 0)) - int(b.get("cTop", 0)))
                d_top = abs(int(a.get("firstTop", 0)) - int(b.get("firstTop", 0)))
                title_changed = a.get("firstTxt") != b.get("firstTxt") and d_top >= 8
                return d_win >= 12 or d_cnt >= 12 or title_changed

            if not _moved(before, after):
                with contextlib.suppress(Exception):
                    page.evaluate(
                        """(deltaY) => {
                            window.scrollBy(0, deltaY);
                            const cx = Math.floor((window.innerWidth || 1280) / 2);
                            const cy = Math.floor((window.innerHeight || 720) / 2);
                            let n = document.elementFromPoint(cx, cy);
                            while (n && n !== document.body && n !== document.documentElement) {
                                const oy = (getComputedStyle(n).overflowY || '').toLowerCase();
                                const big = n.scrollHeight > n.clientHeight + 20;
                                if ((oy === 'auto' || oy === 'scroll') && big) {
                                    n.scrollTop += deltaY;
                                    break;
                                }
                                n = n.parentElement;
                            }
                        }""",
                        dy,
                    )
                page.wait_for_timeout(120)
                after = _measure(page)

            if not _moved(before, after):
                with contextlib.suppress(Exception):
                    page.keyboard.press("PageDown" if sign > 0 else "PageUp")
                page.wait_for_timeout(120)
                after = _measure(page)

            snap = self._snapshot_page_unlocked(page)
            if not _moved(before, after):
                win_max = int(before.get("winMax", 0))
                win_y = int(before.get("winY", 0))
                cnt_max = int(before.get("cMax", 0))
                cnt_y = int(before.get("cTop", 0))
                at_bottom = (
                    (win_max > 0 and win_y >= win_max - 12)
                    or (cnt_max > 0 and cnt_y >= cnt_max - 12)
                )
                at_top = int(before.get("winY", 0)) <= 4 and int(before.get("cTop", 0)) <= 4
                if sign > 0 and at_bottom:
                    return "You're already at the bottom of this page."
                if sign < 0 and at_top:
                    return "You're already at the top of this page."
                return "I tried scrolling, but this page didn't move."

            els = snap.get("elements") or []
            hint = ""
            if isinstance(els, list) and els and isinstance(els[0], dict):
                first_name = str(els[0].get("name") or "").strip()
                if first_name:
                    hint = f" Now showing {first_name[:42]}."
            return f"Scrolled {'up' if sign < 0 else 'down'}.{hint}"

        return self._run_on_worker(_act)

    def paginate(self, direction: str = "next") -> str:
        """Navigate pagination ('next'/'previous') or browser history ('back'/'forward')."""
        dir_low = direction.strip().lower()

        def _act() -> str:
            page = self._ensure_page()
            if dir_low == "back":
                page.go_back(wait_until="domcontentloaded", timeout=10000)
                return "Went back."
            if dir_low == "forward":
                page.go_forward(wait_until="domcontentloaded", timeout=10000)
                return "Went forward."

            selectors: tuple[str, ...]
            if dir_low in {"prev", "previous"}:
                selectors = (
                    'a[rel="prev"]:visible',
                    'button[aria-label*="Previous" i]:visible',
                    'a[aria-label*="Previous" i]:visible',
                    'a:has-text("Previous"):visible',
                    'button:has-text("Previous"):visible',
                )
            else:
                selectors = (
                    'a[rel="next"]:visible',
                    "#pnnext:visible",
                    'button[aria-label*="Next" i]:visible',
                    'a[aria-label*="Next" i]:visible',
                    'a:has-text("Next"):visible',
                    'button:has-text("Next"):visible',
                )

            for sel in selectors:
                loc = page.locator(sel).first
                if loc.count() > 0:
                    loc.click(timeout=5000)
                    page.wait_for_load_state("domcontentloaded", timeout=10000)
                    return (
                        "Moved to the previous page."
                        if dir_low in {"prev", "previous"}
                        else "Moved to the next page."
                    )
            return "I couldn't find a page button on this page."

        return self._run_on_worker(_act)

    def skip_youtube_ad(self, wait_seconds: float = 8.0) -> str:
        """Click YouTube's Skip Ad button, waiting briefly if the countdown is finishing."""
        import time as _time

        def _act() -> str:
            page = self._ensure_page()
            if "youtube.com" not in (page.url or "").lower():
                yt_tab = self._find_matching_tab_unlocked("youtube")
                if yt_tab is not None:
                    self._page = yt_tab
                    page = yt_tab
                else:
                    return "No YouTube tab is open right now."
            self._maximize_window(page)
            page.bring_to_front()
            self._focus_os_browser()

            deadline = _time.monotonic() + max(0.5, wait_seconds)
            saw_ad = False
            while True:
                probe = page.evaluate(
                    """() => {
                        const sels = [
                            '.ytp-skip-ad-button',
                            '.ytp-ad-skip-button',
                            '.ytp-ad-skip-button-modern',
                            'button.ytp-ad-skip-button-modern',
                            '[id^="skip-button"] button',
                            'button[id^="skip-button"]',
                            '.video-ads button[aria-label*="Skip" i]',
                            'button[aria-label*="Skip ad" i]',
                            'button[aria-label*="Skip Ads" i]'
                        ];
                        const visible = (el) => {
                            if (!el) return false;
                            const r = el.getBoundingClientRect();
                            if (r.width < 4 || r.height < 4) return false;
                            const st = getComputedStyle(el);
                            if (st.display === 'none' || st.visibility === 'hidden' ||
                                st.opacity === '0') return false;
                            if (el.disabled || el.getAttribute('aria-disabled') === 'true') {
                                return false;
                            }
                            return true;
                        };
                        let btn = null;
                        for (const s of sels) {
                            const cand = document.querySelector(s);
                            if (visible(cand)) { btn = cand; break; }
                        }
                        if (!btn) {
                            const adBtns = document.querySelectorAll(
                                '.video-ads button, .ytp-ad-player-overlay button'
                            );
                            for (const b of adBtns) {
                                const txt = (
                                    b.innerText || b.getAttribute('aria-label') || ''
                                ).trim().toLowerCase();
                                if (txt.startsWith('skip') && visible(b)) { btn = b; break; }
                            }
                        }
                        const adEl = document.querySelector(
                            '.ad-showing, .ad-interrupting, .ytp-ad-player-overlay, ' +
                            '.ytp-ad-preview-container, .ytp-ad-text'
                        );
                        const adActive = Boolean(adEl);
                        if (btn) {
                            const r = btn.getBoundingClientRect();
                            btn.click();
                            return {
                                clicked: true,
                                adActive,
                                x: Math.round(r.left + r.width / 2),
                                y: Math.round(r.top + r.height / 2)
                            };
                        }
                        const previewTxt = adEl ? (adEl.innerText || '').trim().slice(0, 60) : '';
                        return {clicked: false, adActive, previewTxt};
                    }"""
                )
                if isinstance(probe, dict) and probe.get("clicked"):
                    page.wait_for_timeout(180)
                    still_ad = bool(
                        page.evaluate(
                            "() => Boolean(document.querySelector("
                            "'.ytp-skip-ad-button, .ytp-ad-skip-button, .ytp-ad-skip-button-modern'"
                            "))"
                        )
                    )
                    if still_ad:
                        cx = int(probe.get("x") or 0)
                        cy = int(probe.get("y") or 0)
                        if cx > 0 and cy > 0:
                            page.mouse.click(cx, cy)
                            page.wait_for_timeout(180)
                    self._snapshot_page_unlocked(page)
                    return "Skipped the YouTube ad."

                ad_active = bool(isinstance(probe, dict) and probe.get("adActive"))
                if ad_active:
                    saw_ad = True
                if not ad_active and not saw_ad:
                    return "No YouTube ad is playing right now."
                if _time.monotonic() >= deadline:
                    if saw_ad:
                        return "A YouTube ad is playing, but the Skip button isn't clickable yet."
                    return "No skippable YouTube ad appeared."
                page.wait_for_timeout(250)

        return self._run_on_worker(_act, timeout=max(12.0, wait_seconds + 4.0))

    def click_target(self, target: str) -> str:
        """Click a visual tile, YouTube card, button, link, or ordinal result cleanly."""
        clean = target.strip()
        if not clean:
            return "Tell me what to click."
        if re.fullmatch(r"skip(?:\s+(?:the\s+|this\s+)?ads?)?", clean, re.IGNORECASE) and (
            self.has_site_tab("youtube.com")
        ):
            return self.skip_youtube_ad()

        def _act() -> str:
            page = self._ensure_page()
            page.bring_to_front()
            self._wait_if_youtube_hydrating(page, timeout_ms=3500)

            tokens = re.findall(r"[a-z0-9]+", clean.lower())
            ordinal_idx: int | None = None
            filtered = [w for w in tokens if w not in _FILLER_TARGET_WORDS]
            if clean.lower() in {"that", "it", "that one", "this", "this one"}:
                ordinal_idx = 1
            elif len(filtered) <= 1:
                ordinal_idx = next((_ORDINALS[w] for w in tokens if w in _ORDINALS), None)
                if ordinal_idx is None:
                    ordinal_idx = next(
                        (int(w) for w in tokens if w.isdigit() and 1 <= int(w) <= 20), None
                    )

            is_youtube = "youtube.com" in (page.url or "").lower()
            visual_items = page.evaluate(_VISUAL_SCREEN_INDEX_JS, 24)
            if isinstance(visual_items, list) and visual_items:
                chosen: dict[str, Any] | None = None
                if ordinal_idx is not None and 1 <= ordinal_idx <= len(visual_items):
                    chosen = visual_items[ordinal_idx - 1]
                else:
                    q_words = [
                        w for w in tokens if w not in {"the", "a", "an", "on"} and len(w) >= 2
                    ]
                    best_score = 0.0
                    for item in visual_items:
                        low_name = str(item.get("name") or "").lower()
                        if clean.lower() == low_name:
                            chosen = item
                            break
                        if clean.lower() in low_name:
                            score = 0.92
                        elif q_words:
                            hits = sum(1 for w in q_words if w in low_name)
                            score = hits / len(q_words)
                        else:
                            score = 0.0
                        if score > best_score and score >= 0.55:
                            best_score = score
                            chosen = item
                    if chosen is None and q_words:
                        q_flat = "".join(q_words)
                        fuzzy_best = 0.0
                        for item in visual_items:
                            low_name = str(item.get("name") or "").lower()
                            item_words = re.findall(r"[a-z0-9]+", low_name)
                            item_prefix = "".join(item_words[: max(1, len(q_words))])
                            sim_flat = (
                                difflib.SequenceMatcher(None, q_flat, item_prefix).ratio()
                                if q_flat and item_prefix
                                else 0.0
                            )
                            word_sims = [
                                max(
                                    (
                                        difflib.SequenceMatcher(None, qw, iw).ratio()
                                        for iw in item_words
                                    ),
                                    default=0.0,
                                )
                                for qw in q_words
                            ]
                            avg_word = sum(word_sims) / len(word_sims)
                            f_score = max(sim_flat, avg_word)
                            if f_score > fuzzy_best and f_score >= 0.66:
                                fuzzy_best = f_score
                                chosen = item

                if chosen is not None:
                    label = str(chosen.get("name") or "item")[:60]
                    href = str(chosen.get("href") or "")
                    cx = int(chosen.get("x") or 0)
                    cy = int(chosen.get("y") or 0)
                    before_url = page.url or ""
                    clicked_ok = False
                    if href and is_youtube:
                        # Prefer direct DOM anchor click so hover overlays never block tiles.
                        clicked_ok = bool(
                            page.evaluate(
                                """(targetHref) => {
                                    const links = document.querySelectorAll('a[href*="/watch"]');
                                    for (const a of links) {
                                        if ((a.href || '').split('&pp=')[0] === targetHref) {
                                            a.scrollIntoView({block: 'center'});
                                            a.click();
                                            return true;
                                        }
                                    }
                                    return false;
                                }""",
                                href,
                            )
                        )
                    if clicked_ok and href and href != before_url:
                        with contextlib.suppress(Exception):
                            page.wait_for_url(
                                lambda u: u != before_url, timeout=1800
                            )
                    need_mouse = not clicked_ok or (bool(href) and page.url == before_url)
                    if need_mouse and cx > 0 and cy > 0:
                        page.mouse.click(cx, cy)
                        clicked_ok = True
                    if clicked_ok:
                        with contextlib.suppress(Exception):
                            page.wait_for_load_state("domcontentloaded", timeout=5000)
                        self._wait_if_youtube_hydrating(page, timeout_ms=2000)
                        self._snapshot_page_unlocked(page)
                        if href and href != before_url and (page.url or "") == before_url:
                            return f"I clicked {label}, though the page didn't navigate yet."
                        return f"Playing {label}." if is_youtube else f"Clicked {label}."

            exact_or_partial = page.get_by_role(
                "link", name=re.compile(re.escape(clean), re.IGNORECASE)
            ).first
            if exact_or_partial.count() > 0:
                before_url = page.url or ""
                exact_or_partial.scroll_into_view_if_needed(timeout=2000)
                exact_or_partial.click(timeout=5000)
                with contextlib.suppress(Exception):
                    page.wait_for_load_state("domcontentloaded", timeout=8000)
                snap = self._snapshot_page_unlocked(page)
                after_title = str(snap.get("title") or "").strip()
                if (page.url or "") != before_url and after_title:
                    return f"Clicked {clean} — now on {after_title}."
                return f"Clicked {clean}."

            btn = page.get_by_role(
                "button", name=re.compile(re.escape(clean), re.IGNORECASE)
            ).first
            if btn.count() > 0:
                btn.scroll_into_view_if_needed(timeout=2000)
                btn.click(timeout=5000)
                self._snapshot_page_unlocked(page)
                return f"Clicked {clean}."

            txt = page.get_by_text(re.compile(re.escape(clean), re.IGNORECASE)).first
            if txt.count() > 0:
                before_url = page.url or ""
                txt.scroll_into_view_if_needed(timeout=2000)
                txt.click(timeout=5000)
                self._snapshot_page_unlocked(page)
                return f"Clicked {clean}."
            if isinstance(visual_items, list) and visual_items:
                top_names = ", ".join(
                    f"{i}. {str(it.get('name') or '')[:35]}"
                    for i, it in enumerate(visual_items[:3], 1)
                )
                return f"I couldn't find '{clean}' on this page. Visible items are {top_names}."
            return f"I couldn't find '{clean}' on this page."

        return self._run_on_worker(_act)

    def type_text(self, text: str, target: str | None = None, submit: bool = True) -> str:
        """Type text into a matching or active input field on the browser page."""
        def _act() -> str:
            page = self._ensure_page()
            if target and target.strip():
                field = page.locator(
                    f'input[placeholder*="{target}" i]:visible, '
                    f'textarea[placeholder*="{target}" i]:visible, '
                    f'input[aria-label*="{target}" i]:visible'
                ).first
            else:
                field = page.locator(
                    'input:focus, textarea:focus, input[type="search"]:visible, '
                    'input[type="text"]:visible, textarea:visible'
                ).first
            if field.count() == 0:
                return "I couldn't find a text box to type into on this page."
            before_url = page.url or ""
            field.fill(text)
            if submit:
                field.press("Enter")
                with contextlib.suppress(Exception):
                    page.wait_for_load_state("domcontentloaded", timeout=5000)
                snap = self._snapshot_page_unlocked(page)
                after_url = (page.url or "").strip()
                if after_url and after_url != before_url and snap.get("title"):
                    return f"Typed {text} and opened {snap['title']}."
                return f"Typed and submitted {text}."
            actual_val = ""
            with contextlib.suppress(Exception):
                actual_val = str(field.input_value() or "")
            if text in actual_val:
                return f"Typed {text}."
            return f"Tried typing into the field, though its text is '{actual_val[:40]}'."

        return self._run_on_worker(_act)

    def summarize_page(self) -> str:
        """Return compact page title, URL, headings, and top interactive elements."""
        def _act() -> str:
            page = self._ensure_page()
            title = page.title().strip() or "(untitled)"
            url = page.url or ""
            items: list[str] = page.evaluate(
                """() => {
                    const out = [];
                    const els = document.querySelectorAll('h1, h2, h3, a, button');
                    for (const el of els) {
                        const rect = el.getBoundingClientRect();
                        if (rect.width < 2 || rect.height < 2) continue;
                        const t = (el.innerText || '').replace(/\\s+/g, ' ').trim();
                        if (t.length >= 2 && t.length <= 90 && !out.includes(t)) {
                            out.push(t);
                            if (out.length >= 12) break;
                        }
                    }
                    return out;
                }"""
            )
            body = page.evaluate(
                "() => (document.body ? document.body.innerText : '')"
                ".replace(/\\s+/g, ' ').trim().slice(0, 500)"
            )
            return f"Page: {title} ({url}). Key items: {', '.join(items[:8])}. Snippet: {body}"

        return self._run_on_worker(_act)
