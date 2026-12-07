"""Background web research tool (`web_research`) for silent docs/how-to lookup."""

from __future__ import annotations

import contextlib
import html
import re
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote_plus, unquote, urlparse

import httpx

_BLOCK_TAGS = frozenset({"script", "style", "noscript", "svg", "nav", "footer", "header"})
_CAPTCHA_HINTS = (
    "google.com/sorry",
    "/sorry/index",
    "i'm not a robot",
    "verify you are human",
    "cf-turnstile",
    "hcaptcha",
    "recaptcha",
)


class _TextExtractor(HTMLParser):
    """Extract readable body text while skipping scripts, styles, nav, and boilerplate."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        low = tag.lower()
        if low in _BLOCK_TAGS:
            self._skip_depth += 1
        elif (
            low in {"p", "br", "li", "h1", "h2", "h3", "h4", "tr", "div"}
            and self._skip_depth == 0
        ):
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in _BLOCK_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data.strip():
            self._parts.append(data.strip() + " ")

    def text(self) -> str:
        raw = html.unescape("".join(self._parts))
        lines = [" ".join(ln.split()) for ln in raw.splitlines()]
        compact = [ln for ln in lines if ln]
        return "\n".join(compact)


class _DDGResultParser(HTMLParser):
    """Parse titles, target URLs, and snippets from DuckDuckGo's lightweight HTML page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[tuple[str, str, str]] = []
        self._in_title = False
        self._in_snippet = False
        self._cur_title: list[str] = []
        self._cur_url = ""
        self._cur_snippet: list[str] = []

    @staticmethod
    def _unwrap_url(raw_href: str) -> str:
        href = raw_href.strip()
        if href.startswith("//"):
            href = "https:" + href
        parsed = urlparse(href)
        if "duckduckgo.com" in parsed.netloc and parsed.path.startswith("/l/"):
            qs = parse_qs(parsed.query)
            uddg_vals = qs.get("uddg")
            if uddg_vals:
                return unquote(uddg_vals[0])
        return href

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        cls = attr_map.get("class", "")
        if tag.lower() == "a" and "result__a" in cls:
            self._in_title = True
            self._cur_title = []
            self._cur_url = self._unwrap_url(attr_map.get("href", ""))
            self._cur_snippet = []
        elif "result__snippet" in cls:
            self._in_snippet = True
            self._cur_snippet = []

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low == "a" and self._in_title:
            self._in_title = False
        elif self._in_snippet and low in {"a", "div", "span"}:
            self._in_snippet = False
            title = " ".join("".join(self._cur_title).split())
            snip = " ".join("".join(self._cur_snippet).split())
            if title and self._cur_url:
                self.results.append((title, self._cur_url, snip))
            self._cur_title = []
            self._cur_url = ""
            self._cur_snippet = []

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._cur_title.append(data)
        elif self._in_snippet:
            self._cur_snippet.append(data)


def _has_captcha_gate(body: str, url: str = "") -> bool:
    low_body = body.lower()
    low_url = url.lower()
    return any(pat in low_body or pat in low_url for pat in _CAPTCHA_HINTS)


class _YahooResultParser(HTMLParser):
    """Parse titles, unwrapped URLs, and snippets from Yahoo Search HTML cards."""

    _RU_RE = re.compile(r"/RU=([^/]+)/(?:RK|RS)=")

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[tuple[str, str, str]] = []
        self._in_card = False
        self._in_comp_title = False
        self._in_h3 = False
        self._in_comp_text = False
        self._in_p = False
        self._cur_url = ""
        self._cur_title: list[str] = []
        self._cur_snippet: list[str] = []

    @classmethod
    def _unwrap_url(cls, raw_href: str) -> str:
        href = raw_href.strip()
        m = cls._RU_RE.search(href)
        if m:
            return unquote(m.group(1))
        return href

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        cls = attr_map.get("class", "")
        if low == "div" and "algo-sr" in cls:
            self._in_card = True
            self._in_comp_title = False
            self._in_h3 = False
            self._in_comp_text = False
            self._in_p = False
            self._cur_url = ""
            self._cur_title = []
            self._cur_snippet = []
            return
        if not self._in_card:
            return
        if low == "div" and "compTitle" in cls:
            self._in_comp_title = True
            self._in_comp_text = False
        elif low == "a" and self._in_comp_title and not self._cur_url:
            href = self._unwrap_url(attr_map.get("href", ""))
            if href.startswith(("http://", "https://")):
                self._cur_url = href
        elif low == "h3" and self._in_comp_title:
            self._in_h3 = True
            self._cur_title = []
        elif low == "div" and "compText" in cls:
            self._in_comp_title = False
            self._in_comp_text = True
        elif low == "p" and self._in_comp_text:
            self._in_p = True
            self._cur_snippet = []

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low == "h3" and self._in_h3:
            self._in_h3 = False
        elif low == "p" and self._in_p:
            self._in_p = False
            title = " ".join("".join(self._cur_title).split())
            snip = " ".join("".join(self._cur_snippet).split())
            if title and self._cur_url:
                self.results.append((title, self._cur_url, snip))
            self._in_card = False
            self._in_comp_text = False

    def handle_data(self, data: str) -> None:
        if self._in_h3:
            self._cur_title.append(data)
        elif self._in_p:
            self._cur_snippet.append(data)


def _new_client(timeout: float = 8.0) -> httpx.Client:
    return httpx.Client(
        transport=httpx.HTTPTransport(local_address="0.0.0.0"),
        follow_redirects=True,
        timeout=timeout,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )


def fetch_web_text(
    url: str,
    *,
    max_chars: int = 1100,
    client: httpx.Client | None = None,
) -> str:
    """Fetch a public web page quietly over HTTP and extract clean readable text."""
    clean_url = url.strip()
    parsed = urlparse(clean_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    owns = client is None
    http = client or _new_client(timeout=6.0)
    try:
        resp = http.get(clean_url)
        resp.raise_for_status()
        ctype = resp.headers.get("content-type", "").lower()
        if "html" not in ctype and "text" not in ctype:
            return ""
        body = resp.text[:180_000]
        if _has_captcha_gate(body, str(resp.url)):
            return ""
        ext = _TextExtractor()
        ext.feed(body)
        return ext.text()[:max_chars].strip()
    except Exception:
        return ""
    finally:
        if owns:
            http.close()


def _search_yahoo(http: httpx.Client, query: str) -> list[tuple[str, str, str]]:
    with contextlib.suppress(Exception):
        resp = http.get("https://search.yahoo.com/search", params={"p": query, "ei": "UTF-8"})
        if (
            resp.status_code == 200
            and resp.text
            and not _has_captcha_gate(resp.text, str(resp.url))
        ):
            parser = _YahooResultParser()
            parser.feed(resp.text)
            return parser.results[:4]
    return []


def _search_ddg_html(http: httpx.Client, query: str) -> list[tuple[str, str, str]]:
    with contextlib.suppress(Exception):
        resp = http.post("https://html.duckduckgo.com/html/", data={"q": query})
        if (
            resp.status_code == 200
            and resp.text
            and not _has_captcha_gate(resp.text, str(resp.url))
        ):
            parser = _DDGResultParser()
            parser.feed(resp.text)
            return parser.results[:4]
    return []


def _search_ms_learn(http: httpx.Client, query: str) -> list[tuple[str, str, str]]:
    with contextlib.suppress(Exception):
        resp = http.get(
            "https://learn.microsoft.com/api/search",
            params={"search": query, "locale": "en-us", "$top": "3"},
        )
        if resp.status_code == 200:
            items = resp.json().get("results") or []
            out: list[tuple[str, str, str]] = []
            for item in items:
                title = str(item.get("title") or "").strip()
                url = str(item.get("url") or "").strip()
                desc = str(item.get("description") or "").strip()
                if title and url:
                    out.append((title, url, desc))
            return out
    return []


def web_research(
    query: str,
    *,
    fetch_top_page: bool = True,
    max_chars: int = 1800,
    client: httpx.Client | None = None,
) -> str:
    """Search the internet quietly (without touching Chrome) and read top instructions/facts."""
    clean_q = " ".join(query.strip().split())
    if not clean_q:
        return "Please provide a search query to research."

    owns = client is None
    http = client or _new_client(timeout=8.0)
    try:
        results = _search_yahoo(http, clean_q)
        if not results:
            results = _search_ddg_html(http, clean_q)
        if not results:
            results = _search_ms_learn(http, clean_q)

        summary_blocks: list[str] = []
        if not results:
            # Fallback to DuckDuckGo Instant Answer JSON API.
            with contextlib.suppress(Exception):
                api_url = (
                    f"https://api.duckduckgo.com/?q={quote_plus(clean_q)}"
                    "&format=json&no_html=1&skip_disambig=1"
                )
                r2 = http.get(api_url)
                if r2.status_code == 200:
                    data = r2.json()
                    abstract = str(data.get("AbstractText") or "").strip()
                    abs_url = str(data.get("AbstractURL") or "").strip()
                    if abstract:
                        summary_blocks.append(f"Summary ({abs_url}): {abstract[:700]}")
                    for topic in (data.get("RelatedTopics") or [])[:3]:
                        if isinstance(topic, dict) and topic.get("Text"):
                            summary_blocks.append(f"- {str(topic['Text'])[:220]}")

        if results:
            summary_blocks.append("Web results:")
            for idx, (title, url, snip) in enumerate(results, start=1):
                summary_blocks.append(f"[{idx}] {title} ({url})\n    {snip[:260]}")

            if fetch_top_page:
                for _t, top_url, _s in results[:2]:
                    low_u = top_url.lower()
                    if re.search(r"\b(?:youtube\.com|youtu\.be|tiktok\.com|login|signin)\b", low_u):
                        continue
                    excerpt = fetch_web_text(top_url, max_chars=750, client=http)
                    if excerpt and len(excerpt) >= 80:
                        summary_blocks.append(f"Page notes ({top_url}):\n{excerpt}")
                        break

        if not summary_blocks:
            return f"No web documentation results found for '{clean_q}'."
        joined = "\n".join(summary_blocks)
        return joined[:max_chars]
    except Exception as exc:
        return f"Web research unavailable right now: {exc}"
    finally:
        if owns:
            http.close()
