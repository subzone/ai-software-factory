"""Web search and page fetching for research agents.

Search uses the Brave Search API when BRAVE_API_KEY is set, otherwise the
in-cluster SearXNG metasearch instance (SEARXNG_URL), and DuckDuckGo's keyless
HTML endpoint as a last resort. Fetching only reaches public internet
addresses: private, loopback, link-local and cluster ranges are refused, also
after redirects, so agents cannot use this tool to probe the cluster.
"""

from __future__ import annotations

import html
import ipaddress
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

USER_AGENT = "Mozilla/5.0 (compatible; ai-factory-research/0.4; +https://github.com/subzone)"
MAX_BYTES = 2_000_000
MAX_REDIRECTS = 5
TEXT_TYPES = ("text/html", "text/plain", "application/xhtml", "application/json", "text/markdown", "text/csv",
              "application/xml", "text/xml", "application/rss", "application/atom")

Resolver = Callable[[str], list[str]]


class WebError(RuntimeError):
    pass


def _resolve(host: str) -> list[str]:
    try:
        return sorted({info[4][0] for info in socket.getaddrinfo(host, None)})
    except socket.gaierror as exc:
        raise WebError(f"cannot resolve {host}: {exc}") from exc


def check_public_url(url: str, resolver: Resolver = _resolve) -> str:
    """Return the URL if it points to the public internet, else raise WebError."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise WebError("only http and https URLs can be fetched")
    host = (parts.hostname or "").lower()
    if not host:
        raise WebError("URL has no host")
    if host == "localhost" or host.endswith((".local", ".internal", ".cluster.local", ".svc", ".localdomain")):
        raise WebError(f"host {host} is internal")
    if parts.port not in (None, 80, 443, 8080, 8443):
        raise WebError(f"port {parts.port} is not allowed")
    try:
        addresses = [str(ipaddress.ip_address(host.strip("[]")))]  # IP literal: check it as written
    except ValueError:
        addresses = resolver(host)
    if not addresses:
        raise WebError(f"cannot resolve {host}")
    for addr in addresses:
        ip = ipaddress.ip_address(addr.split("%")[0])
        if not ip.is_global or ip.is_multicast:
            raise WebError(f"host {host} resolves to a non-public address")
    return url


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # noqa: D401
        return None


@dataclass
class Response:
    url: str
    status: int
    content_type: str
    body: bytes
    location: str = ""


Opener = Callable[[urllib.request.Request, int], Response]


def _open(req: urllib.request.Request, timeout: int) -> Response:
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read(MAX_BYTES + 1)
            return Response(resp.geturl(), resp.status, resp.headers.get("Content-Type", ""), body)
    except urllib.error.HTTPError as exc:
        body = exc.read(MAX_BYTES + 1) if exc.fp else b""
        headers = exc.headers or {}
        return Response(req.full_url, exc.code, headers.get("Content-Type", ""), body, headers.get("Location", ""))
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise WebError(f"request failed: {exc}") from exc


class WebClient:
    def __init__(self, brave_api_key: str = "", opener: Opener = _open, resolver: Resolver = _resolve,
                 timeout: int = 20, searxng_url: str = "") -> None:
        self.brave_api_key = brave_api_key.strip()
        self.searxng_url = searxng_url.strip().rstrip("/")
        self.opener = opener
        self.resolver = resolver
        self.timeout = timeout

    # ------------------------------------------------------------- fetching
    def _get(self, url: str, headers: dict[str, str] | None = None, data: bytes | None = None) -> Response:
        for _ in range(MAX_REDIRECTS + 1):
            check_public_url(url, self.resolver)
            req = urllib.request.Request(url, data=data, headers={
                "User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
                "Accept-Language": "en-US,en;q=0.8", **(headers or {}),
            })
            resp = self.opener(req, self.timeout)
            if resp.status in (301, 302, 303, 307, 308):
                location = resp.location
                if not location:
                    raise WebError(f"redirect without location from {url}")
                url, data = urllib.parse.urljoin(url, location), None
                continue
            if len(resp.body) > MAX_BYTES:
                raise WebError("page is larger than 2 MB")
            return resp
        raise WebError("too many redirects")

    def fetch(self, url: str, max_chars: int = 12000) -> dict[str, Any]:
        max_chars = max(500, min(int(max_chars or 12000), 40000))
        resp = self._get(url)
        ctype = resp.content_type.split(";")[0].strip().lower()
        if resp.status >= 400:
            raise WebError(f"HTTP {resp.status} from {url}")
        if ctype and not ctype.startswith(TEXT_TYPES):
            raise WebError(f"unsupported content type {ctype}: only text pages can be read")
        charset = "utf-8"
        m = re.search(r"charset=([\w-]+)", resp.content_type, re.IGNORECASE)
        if m:
            charset = m.group(1)
        raw = resp.body.decode(charset, errors="replace")
        title = ""
        if "html" in ctype or raw.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
            tm = re.search(r"<title[^>]*>(.*?)</title>", raw, re.IGNORECASE | re.DOTALL)
            title = html.unescape(re.sub(r"\s+", " ", tm.group(1))).strip() if tm else ""
            text = html_to_text(raw)
        else:
            text = raw
        truncated = len(text) > max_chars
        return {"url": resp.url or url, "status": resp.status, "content_type": ctype, "title": title,
                "text": text[:max_chars], "truncated": truncated, "length": len(text)}

    # -------------------------------------------------------------- search
    def search(self, query: str, limit: int = 8) -> dict[str, Any]:
        query = (query or "").strip()
        if not query:
            raise WebError("query is empty")
        limit = max(1, min(int(limit or 8), 15))
        errors: list[str] = []
        for engine, enabled, fn in (("brave", bool(self.brave_api_key), self._brave),
                                    ("searxng", bool(self.searxng_url), self._searxng),
                                    ("duckduckgo", True, self._duckduckgo)):
            if not enabled:
                continue
            try:
                results = fn(query, limit)
            except (WebError, ValueError) as exc:
                errors.append(f"{engine}: {exc}")
                continue
            if results:
                return {"engine": engine, "query": query, "results": results}
            errors.append(f"{engine}: no results")
        raise WebError("search failed (" + "; ".join(errors) + "). Rephrase the query or try again later.")

    @property
    def engine(self) -> str:
        return "brave" if self.brave_api_key else "searxng" if self.searxng_url else "duckduckgo"

    def _searxng(self, query: str, limit: int) -> list[dict[str, str]]:
        # Trusted in-cluster endpoint from configuration: not subject to the public-address check.
        url = f"{self.searxng_url}/search?" + urllib.parse.urlencode({"q": query, "format": "json"})
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        resp = self.opener(req, self.timeout)
        if resp.status >= 400:
            raise WebError(f"SearXNG HTTP {resp.status}")
        data = json.loads(resp.body.decode("utf-8", errors="replace"))
        out, seen = [], set()
        for r in data.get("results", []):
            link = str(r.get("url") or "")
            if not link.startswith("http") or link in seen:
                continue
            seen.add(link)
            out.append({"title": strip_tags(str(r.get("title") or "")), "url": link,
                        "snippet": strip_tags(str(r.get("content") or ""))[:400]})
            if len(out) >= limit:
                break
        return out

    def _brave(self, query: str, limit: int) -> list[dict[str, str]]:
        url = "https://api.search.brave.com/res/v1/web/search?" + urllib.parse.urlencode({"q": query, "count": limit})
        resp = self._get(url, headers={"Accept": "application/json", "X-Subscription-Token": self.brave_api_key})
        if resp.status >= 400:
            raise WebError(f"Brave search HTTP {resp.status}")
        data = json.loads(resp.body.decode("utf-8", errors="replace"))
        return [{"title": r.get("title", ""), "url": r.get("url", ""), "snippet": strip_tags(r.get("description", ""))}
                for r in (data.get("web") or {}).get("results", [])[:limit]]

    def _duckduckgo(self, query: str, limit: int) -> list[dict[str, str]]:
        resp = self._get("https://html.duckduckgo.com/html/", data=urllib.parse.urlencode({"q": query}).encode(),
                         headers={"Content-Type": "application/x-www-form-urlencoded"})
        if resp.status >= 400 or resp.status == 202:
            raise WebError(f"DuckDuckGo HTTP {resp.status} (bot challenge)")
        results = parse_duckduckgo(resp.body.decode("utf-8", errors="replace"), limit)
        if not results:
            resp = self._get("https://lite.duckduckgo.com/lite/?" + urllib.parse.urlencode({"q": query}))
            results = parse_duckduckgo_lite(resp.body.decode("utf-8", errors="replace"), limit)
        return results


# ------------------------------------------------------------------ parsing
_DROP_RE = re.compile(r"<(script|style|noscript|svg|head|nav|footer|form|iframe)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_BLOCK_RE = re.compile(r"</?(p|div|br|li|ul|ol|tr|h[1-6]|section|article|table|blockquote|pre)\b[^>]*>", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")


def strip_tags(text: str) -> str:
    return html.unescape(_TAG_RE.sub("", text or "")).strip()


def html_to_text(raw: str) -> str:
    text = re.sub(r"<!--.*?-->", " ", raw, flags=re.DOTALL)
    text = _DROP_RE.sub(" ", text)
    text = re.sub(r"<h([1-6])[^>]*>", lambda m: "\n" + "#" * int(m.group(1)) + " ", text, flags=re.IGNORECASE)
    text = re.sub(r"<li[^>]*>", "\n- ", text, flags=re.IGNORECASE)
    text = _BLOCK_RE.sub("\n", text)
    text = html.unescape(_TAG_RE.sub(" ", text))
    lines = [re.sub(r"[ \t ]+", " ", line).strip() for line in text.splitlines()]
    out: list[str] = []
    for line in lines:
        if line or (out and out[-1]):
            out.append(line)
    return "\n".join(out).strip()


def _ddg_target(href: str) -> str:
    href = html.unescape(href)
    if "uddg=" in href:
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(href).query)
        href = qs.get("uddg", [href])[0]
    if href.startswith("//"):
        href = "https:" + href
    return href


def parse_duckduckgo(page: str, limit: int) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    blocks = re.split(r'<div[^>]+class="[^"]*\bresult\b[^"]*"', page)[1:]
    for block in blocks:
        link = re.search(r'<a[^>]+class="[^"]*result__a[^"]*"[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, re.DOTALL)
        if not link:
            continue
        url = _ddg_target(link.group(1))
        if "duckduckgo.com/y.js" in url or not url.startswith("http"):
            continue  # ads
        snippet = re.search(r'class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</(?:a|div)>', block, re.DOTALL)
        results.append({"title": strip_tags(link.group(2)), "url": url,
                        "snippet": strip_tags(snippet.group(1)) if snippet else ""})
        if len(results) >= limit:
            break
    return results


def parse_duckduckgo_lite(page: str, limit: int) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    links = re.findall(r"<a[^>]+href=\"([^\"]+)\"[^>]*class=['\"]result-link['\"][^>]*>(.*?)</a>", page, re.DOTALL)
    snippets = re.findall(r"class=['\"]result-snippet['\"][^>]*>(.*?)</td>", page, re.DOTALL)
    for i, (href, title) in enumerate(links):
        url = _ddg_target(href)
        if not url.startswith("http") or "duckduckgo.com/y.js" in url:
            continue
        results.append({"title": strip_tags(title), "url": url,
                        "snippet": strip_tags(snippets[i]) if i < len(snippets) else ""})
        if len(results) >= limit:
            break
    return results
