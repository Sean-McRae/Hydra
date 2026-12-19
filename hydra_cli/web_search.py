"""Keyless web search used by the gateway's server-side search emulation.

Uses DuckDuckGo's HTML/Lite endpoints with the Python standard library, so
Claude Code and Codex keep working when they talk to a local model server
instead of Anthropic's or OpenAI's hosted backends.
"""
from __future__ import annotations

import html
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Hydra/0.1"


class _ResultParser(HTMLParser):
    """Extract result links and snippets from DuckDuckGo Lite/HTML pages."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: List[Dict[str, str]] = []
        self._in_link = False
        self._link_text: List[str] = []
        self._link_href = ""
        self._current: Optional[Dict[str, str]] = None
        self._in_snippet = False
        self._snippet_text: List[str] = []

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        attrs_map = {str(k).lower(): str(v or "") for k, v in attrs}
        classes = attrs_map.get("class", "").split()
        if tag == "a" and ("result-link" in classes or "result__a" in classes):
            self._in_link = True
            self._link_text = []
            self._link_href = attrs_map.get("href", "")
        elif tag == "td" and ("result-snippet" in classes or "result__snippet" in classes):
            self._in_snippet = True
            self._snippet_text = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._in_link:
            title = " ".join("".join(self._link_text).split())
            url = _clean_url(self._link_href)
            if url and title:
                self._current = {"title": html.unescape(title), "url": url, "snippet": ""}
                self.results.append(self._current)
            self._in_link = False
            self._link_href = ""
            self._link_text = []
        elif tag in ("td", "div") and self._in_snippet:
            snippet = " ".join("".join(self._snippet_text).split())
            if self._current is not None and not self._current.get("snippet"):
                self._current["snippet"] = html.unescape(snippet)
            self._in_snippet = False
            self._snippet_text = []

    def handle_data(self, data: str) -> None:
        if self._in_link:
            self._link_text.append(data)
        elif self._in_snippet:
            self._snippet_text.append(data)


def _clean_url(raw: str) -> str:
    raw = html.unescape(raw or "").strip()
    if not raw:
        return ""
    if raw.startswith("//"):
        raw = "https:" + raw
    if "uddg=" in raw:
        try:
            parsed = urllib.parse.parse_qs(urllib.parse.urlsplit(raw).query)
            target = (parsed.get("uddg") or [""])[0]
            if target:
                raw = urllib.parse.unquote(target)
        except Exception:
            pass
    return raw


def _host_allowed(url: str, allowed: Optional[List[str]], blocked: Optional[List[str]]) -> bool:
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except Exception:
        return False
    if not host:
        return False

    def matches(domain: str) -> bool:
        d = str(domain).strip().lower().lstrip(".")
        if not d:
            return False
        return host == d or host.endswith("." + d)

    if allowed and not any(matches(d) for d in allowed):
        return False
    if blocked and any(matches(d) for d in blocked):
        return False
    return True


def _parse_results(raw_html: str, limit: int) -> List[Dict[str, str]]:
    parser = _ResultParser()
    try:
        parser.feed(raw_html)
    except Exception:
        pass
    results: List[Dict[str, str]] = []
    seen = set()
    for item in parser.results:
        if item["url"] in seen:
            continue
        seen.add(item["url"])
        results.append(item)
        if len(results) >= limit:
            break
    return results


def _fetch(url: str, timeout: float) -> str:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", "replace")


def search_web(
    query: str,
    allowed_domains: Optional[List[str]] = None,
    blocked_domains: Optional[List[str]] = None,
    limit: int = 8,
    timeout: float = 12.0,
) -> List[Dict[str, str]]:
    """Return web results as ``[{title, url, snippet}, ...]``."""
    query = " ".join(str(query or "").split())
    if not query:
        return []
    encoded = urllib.parse.quote_plus(query)
    urls = [
        f"https://lite.duckduckgo.com/lite/?q={encoded}",
        f"https://html.duckduckgo.com/html/?q={encoded}",
    ]
    errors: List[str] = []
    for url in urls:
        try:
            raw = _fetch(url, timeout)
        except Exception as exc:  # network/DNS/timeout
            errors.append(str(exc))
            continue
        results = _parse_results(raw, max(limit * 2, 16))
        filtered = [r for r in results if _host_allowed(r["url"], allowed_domains, blocked_domains)]
        if filtered:
            return filtered[:limit]
    if errors and not any("HTTP Error" in e for e in errors):
        # Callers turn an empty list into a friendly no-results message.
        return []
    return []


def format_results_text(query: str, results: List[Dict[str, str]], max_chars: int = 6000) -> str:
    query = " ".join(str(query or "").split())
    if not results:
        return f'No web results found for "{query}".'
    lines = [f'Web search results for "{query}":', ""]
    for index, item in enumerate(results, start=1):
        title = item.get("title") or item.get("url") or "Result"
        url = item.get("url") or ""
        snippet = " ".join((item.get("snippet") or "").split())
        line = f"{index}. {title}\n   {url}"
        if snippet:
            line += f"\n   {snippet}"
        lines.append(line)
    text = "\n".join(lines).strip()
    if len(text) > max_chars:
        text = text[: max_chars - 24].rstrip() + "\n... (results truncated)"
    return text


def run_search(
    query: str,
    allowed_domains: Optional[List[str]] = None,
    blocked_domains: Optional[List[str]] = None,
    limit: int = 8,
) -> List[Dict[str, str]]:
    """Search wrapper that never raises for gateway use."""
    try:
        return search_web(query, allowed_domains=allowed_domains, blocked_domains=blocked_domains, limit=limit)
    except Exception:
        return []
