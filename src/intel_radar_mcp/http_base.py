"""Disk cache, per-domain rate limiter, HTTP fetcher, HTML/RSS/scoring helpers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import random
import re
import tempfile
import time
import weakref
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from lxml import html as lxml_html

from .dedup import canonicalize_url, is_exact_host
from .models import RadarError, SignalItem

logger = logging.getLogger(__name__)

_DEFAULT_CACHE_DIR = Path(__file__).resolve().parents[2] / ".cache"

_DEFAULT_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7",
    "Accept-Encoding": "gzip, deflate",
}

_CF_INTERSTITIAL_MARKERS: tuple[str, ...] = (
    "<title>just a moment...</title>",
    "<title>attention required! | cloudflare</title>",
    "cf-browser-verification",
    "cf_chl_opt",
    "checking your browser before accessing",
    "enable javascript and cookies to continue",
    "verify you are human",
)

_STRIP_TAGS: frozenset[str] = frozenset(
    {
        "script",
        "style",
        "noscript",
        "nav",
        "header",
        "footer",
        "aside",
        "svg",
        "iframe",
        "form",
        "button",
        "input",
        "select",
        "textarea",
        "template",
        "canvas",
    }
)

_NOISE_ATTR_RE = re.compile(
    r"(?:^|[-_\s])"
    r"(?:ad|ads|advert|advertisement|sponsor|sponsored|cookie|consent|"
    r"newsletter-signup|share-buttons|social-share|sidebar|promo)"
    r"(?:[-_\s]|$)",
    re.IGNORECASE,
)

_LANG_CLASS_RE = re.compile(r"(?:language|lang)-([a-zA-Z0-9_+-]+)")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_WS_RE = re.compile(r"[ \t\r\f\v]+")
_HTML_TAG_HINT_RE = re.compile(r"<[a-zA-Z][^>]*>")


def normalize_signal_score(raw_value: float, scale: float) -> float:
    """Smooth log normalization mapping raw engagement into 0.0..100.0."""
    try:
        val = float(raw_value)
    except (TypeError, ValueError):
        return 0.0
    try:
        sc = float(scale)
    except (TypeError, ValueError):
        sc = 1.0
    if not math.isfinite(val) or val <= 0.0:
        return 0.0
    if not math.isfinite(sc) or sc < 1.0:
        sc = 1.0
    score = 100.0 * math.log1p(val) / math.log1p(sc)
    return round(min(100.0, max(0.0, score)), 1)


def truncate_markdown(text: str, max_chars: int) -> tuple[str, bool]:
    """Truncate text so len(result) <= max_chars is strictly guaranteed when max_chars > 0."""
    if max_chars <= 0:
        return ("", bool(text))
    if len(text) <= max_chars:
        return (text, False)

    suffix = "\n\n... [truncated]"
    if len(suffix) >= max_chars:
        return (text[:max_chars], True)

    budget = max_chars - len(suffix)
    head = text[:budget]
    last_break = max(head.rfind("\n"), head.rfind(" "))
    if last_break >= int(budget * 0.8):
        head = head[:last_break]
    head = head.rstrip()
    result = head + suffix
    if len(result) > max_chars:
        return (text[:max_chars], True)
    return (result, True)


def _sanitize_cache_url(url: str) -> str:
    """Strip embedded userinfo from URLs before persisting them in cache JSON."""
    if not url or "@" not in url:
        return url
    try:
        parts = urlsplit(url)
        if not parts.hostname or (parts.username is None and parts.password is None):
            return url
        host = parts.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = parts.port
        netloc = f"{host}:{port}" if port is not None else host
        return parts._replace(netloc=netloc).geturl()
    except ValueError:
        return re.sub(r"(https?://)[^/@\s]+@", r"\1", url, flags=re.IGNORECASE)


class DiskCache:
    """SHA-256 keyed atomic JSON disk cache."""

    def __init__(self, cache_dir: Path | None = None) -> None:
        if cache_dir is not None:
            self.cache_dir = Path(cache_dir)
        else:
            env_dir = os.environ.get("INTEL_RADAR_CACHE_DIR", "").strip()
            self.cache_dir = (
                Path(env_dir).expanduser() if env_dir else _DEFAULT_CACHE_DIR
            )

    def _entry_path(self, url: str) -> Path:
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return self.cache_dir / f"{digest}.json"

    def get_entry(self, url: str, ttl_sec: int) -> tuple[str, float] | None:
        if ttl_sec <= 0:
            return None
        path = self._entry_path(url)
        try:
            raw = path.read_text(encoding="utf-8")
            payload = json.loads(raw)
        except (OSError, ValueError, TypeError):
            return None
        if not isinstance(payload, dict):
            return None
        fetched_at = payload.get("fetched_at")
        text = payload.get("text")
        # Strict exact type check rejects bool (subclass of int).
        if type(fetched_at) not in (int, float) or not isinstance(text, str):
            return None
        ts = float(fetched_at)
        if not math.isfinite(ts):
            return None
        if (time.time() - ts) >= ttl_sec:
            return None
        return (text, ts)

    def get(self, url: str, ttl_sec: int) -> str | None:
        entry = self.get_entry(url, ttl_sec)
        return entry[0] if entry is not None else None

    def set(self, url: str, text: str) -> float:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        path = self._entry_path(url)
        now = time.time()
        payload = {"url": _sanitize_cache_url(url), "fetched_at": now, "text": text}
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=self.cache_dir,
                prefix=".tmp-",
                suffix=".json",
                mode="w",
                encoding="utf-8",
                delete=False,
            ) as fh:
                tmp_path = fh.name
                json.dump(payload, fh, ensure_ascii=False)
                fh.flush()
            os.replace(tmp_path, path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        return now


class DomainRateLimiter:
    """Per-hostname async lock and monotonic pacing with small jitter."""

    def __init__(
        self,
        default_interval: float = 0.5,
        domain_intervals: dict[str, float] | None = None,
        jitter_sec: float = 0.2,
    ) -> None:
        self.default_interval = max(0.0, float(default_interval))
        self.jitter_sec = max(0.0, float(jitter_sec))
        defaults: dict[str, float] = {"threadnavigator.com": 1.5}
        if domain_intervals:
            for host, interval in domain_intervals.items():
                defaults[host.strip().lower().lstrip(".")] = max(0.0, float(interval))
        self.domain_intervals = defaults
        self._last_request: dict[str, float] = {}
        self._loop_locks: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, dict[str, asyncio.Lock]
        ] = weakref.WeakKeyDictionary()

    def _hostname(self, url: str) -> str:
        try:
            return (urlsplit(url).hostname or "").strip().lower().rstrip(".")
        except ValueError:
            return ""

    def _interval_for(self, host: str) -> float:
        if not host:
            return self.default_interval
        for domain, interval in self.domain_intervals.items():
            if is_exact_host(host, (domain,)):
                return interval
        return self.default_interval

    def _get_lock(self, host: str) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        locks = self._loop_locks.get(loop)
        if locks is None:
            locks = {}
            self._loop_locks[loop] = locks
        lock = locks.get(host)
        if lock is None:
            lock = asyncio.Lock()
            locks[host] = lock
        return lock

    async def wait(self, url: str) -> None:
        host = self._hostname(url) or "_default"
        lock = self._get_lock(host)
        async with lock:
            interval = self._interval_for(host)
            now = time.monotonic()
            last = self._last_request.get(host)
            if last is not None and interval > 0.0:
                elapsed = now - last
                remaining = interval - elapsed
                if remaining > 0.0:
                    jitter = random.uniform(0.0, self.jitter_sec) if self.jitter_sec > 0 else 0.0
                    await asyncio.sleep(remaining + jitter)
            self._last_request[host] = time.monotonic()


def _is_cf_blocked(resp: httpx.Response, *, check_cf: bool) -> bool:
    if resp.status_code == 403:
        return True
    cf_mitigated = resp.headers.get("cf-mitigated", "").strip().lower()
    if cf_mitigated == "challenge":
        return True
    if not check_cf:
        return False
    low = (resp.text or "").lower()
    if "<main" in low or '<article id="thread' in low or "<article id='thread" in low:
        return False
    return any(marker in low for marker in _CF_INTERSTITIAL_MARKERS)


class HttpFetcher:
    """Async HTTP fetcher with disk caching, per-domain pacing, and single retry."""

    def __init__(
        self,
        cache: DiskCache | None = None,
        rate_limiter: DomainRateLimiter | None = None,
        client: httpx.AsyncClient | None = None,
        timeout_sec: float = 20.0,
    ) -> None:
        self.cache = cache if cache is not None else DiskCache()
        self.rate_limiter = (
            rate_limiter if rate_limiter is not None else DomainRateLimiter()
        )
        self.timeout_sec = float(timeout_sec)
        self._client = client
        self._owns_client = client is None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout_sec),
                follow_redirects=True,
                headers=dict(_DEFAULT_HEADERS),
            )
        return self._client

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def fetch_text(
        self,
        url: str,
        *,
        ttl_sec: int,
        force_refresh: bool = False,
        headers: dict[str, str] | None = None,
        source: str | None = None,
        check_cf: bool = False,
    ) -> tuple[str, bool, float]:
        if not force_refresh and self.cache is not None and ttl_sec > 0:
            cached = self.cache.get_entry(url, ttl_sec)
            if cached is not None:
                return (cached[0], True, cached[1])

        client = self._get_client()
        resp: httpx.Response | None = None
        last_exc: Exception | None = None

        for attempt in range(2):
            await self.rate_limiter.wait(url)
            try:
                resp = await client.get(url, headers=headers)
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt == 0:
                    await asyncio.sleep(1.5)
                    continue
                raise RadarError(
                    "network_error",
                    f"Network error fetching URL: {type(exc).__name__}: {exc}",
                    source=source,
                    url=url,
                ) from exc

            # Check 5xx retry strictly BEFORE checking body challenge markers.
            if 500 <= resp.status_code < 600:
                if attempt == 0:
                    await asyncio.sleep(1.5)
                    continue
                raise RadarError(
                    "http_error",
                    f"HTTP {resp.status_code} server error.",
                    source=source,
                    status_code=resp.status_code,
                    url=url,
                )
            break

        if resp is None:
            raise RadarError(
                "network_error",
                f"Failed to fetch URL: {last_exc}",
                source=source,
                url=url,
            )

        if _is_cf_blocked(resp, check_cf=check_cf):
            raise RadarError(
                "blocked",
                f"Request blocked (HTTP {resp.status_code}) or bot challenge detected.",
                source=source,
                status_code=resp.status_code,
                url=url,
            )

        if resp.status_code == 404:
            raise RadarError(
                "not_found",
                f"Resource not found (HTTP 404).",
                source=source,
                status_code=404,
                url=url,
            )
        if resp.status_code == 429:
            raise RadarError(
                "rate_limited",
                f"Rate limited (HTTP 429).",
                source=source,
                status_code=429,
                url=url,
            )
        if resp.status_code >= 400:
            raise RadarError(
                "http_error",
                f"HTTP {resp.status_code} error.",
                source=source,
                status_code=resp.status_code,
                url=url,
            )

        text = resp.text
        fetched_at = (
            self.cache.set(url, text)
            if (self.cache is not None and ttl_sec > 0)
            else time.time()
        )
        return (text, False, fetched_at)

    async def fetch_json(
        self,
        url: str,
        *,
        ttl_sec: int,
        force_refresh: bool = False,
        headers: dict[str, str] | None = None,
        source: str | None = None,
    ) -> tuple[Any, bool, float]:
        merged_headers = {"Accept": "application/json"}
        if headers:
            merged_headers.update(headers)
        text, cache_hit, fetched_at = await self.fetch_text(
            url,
            ttl_sec=ttl_sec,
            force_refresh=force_refresh,
            headers=merged_headers,
            source=source,
            check_cf=False,
        )
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise RadarError(
                "parse_error",
                f"Invalid JSON response: {exc}",
                source=source,
                url=url,
            ) from exc
        return (data, cache_hit, fetched_at)

    async def post_form_json(
        self,
        url: str,
        *,
        data: dict[str, str],
        auth: tuple[str, str] | None = None,
        headers: dict[str, str] | None = None,
        source: str | None = None,
    ) -> Any:
        """Send an uncached POST form request and decode JSON without logging credentials."""
        client = self._get_client()
        await self.rate_limiter.wait(url)
        try:
            resp = await client.post(url, data=data, auth=auth, headers=headers)
        except httpx.TransportError as exc:
            raise RadarError(
                "network_error",
                f"Network error during POST: {type(exc).__name__}",
                source=source,
                url=url,
            ) from exc

        if resp.status_code == 429:
            raise RadarError(
                "rate_limited",
                "Rate limited (HTTP 429) during POST.",
                source=source,
                status_code=429,
                url=url,
            )
        if resp.status_code in (401, 403):
            raise RadarError(
                "blocked",
                f"Authentication/authorization failed (HTTP {resp.status_code}).",
                source=source,
                status_code=resp.status_code,
                url=url,
            )
        if resp.status_code >= 400:
            raise RadarError(
                "http_error",
                f"HTTP {resp.status_code} error during POST.",
                source=source,
                status_code=resp.status_code,
                url=url,
            )
        try:
            return resp.json()
        except ValueError as exc:
            raise RadarError(
                "parse_error",
                f"Invalid JSON response during POST: {exc}",
                source=source,
                url=url,
            ) from exc


def _remove_preserving_tail(el: Any) -> None:
    parent = el.getparent()
    if parent is None:
        return
    tail = el.tail or ""
    if tail:
        prev = el.getprevious()
        if prev is not None:
            prev.tail = (prev.tail or "") + tail
        else:
            parent.text = (parent.text or "") + tail
    parent.remove(el)


def _strip_noise_elements(root: Any) -> None:
    to_remove: list[Any] = []
    for el in root.iter():
        if el is root:
            continue
        tag = el.tag
        if not isinstance(tag, str):
            continue
        low_tag = tag.lower()
        if low_tag in _STRIP_TAGS:
            to_remove.append(el)
            continue
        role = (el.get("role") or "").strip().lower()
        if role in ("navigation", "banner", "contentinfo", "complementary"):
            to_remove.append(el)
            continue
        cls_id = f"{el.get('class') or ''} {el.get('id') or ''}".strip()
        if cls_id and _NOISE_ATTR_RE.search(cls_id):
            if low_tag not in ("html", "body", "main", "article"):
                to_remove.append(el)
    # Remove bottom-up / guarding detached descendants
    removed_set: set[Any] = set()
    for el in reversed(to_remove):
        if el in removed_set:
            continue
        if el.getparent() is not None:
            _remove_preserving_tail(el)
            removed_set.add(el)


def _resolve_safe_url(raw: str, base_url: str) -> str:
    candidate = (raw or "").strip()
    if not candidate:
        return ""
    if candidate.startswith(("javascript:", "data:", "vbscript:")):
        return ""
    resolved = urljoin(base_url, candidate) if base_url else candidate
    try:
        scheme = urlsplit(resolved).scheme.lower()
    except ValueError:
        return ""
    if scheme in ("http", "https"):
        return resolved
    return ""


def _collapse_inline(text: str) -> str:
    return _WS_RE.sub(" ", text)


def _render_md(node: Any, base_url: str, media_urls: list[str], seen_media: set[str], *, in_pre: bool = False) -> str:
    tag = node.tag
    if not isinstance(tag, str):
        # HtmlComment / ProcessingInstruction: keep trailing text if outside <pre>.
        return "" if not node.tail else (node.tail if in_pre else _collapse_inline(node.tail))

    low = tag.lower()

    if low == "br":
        return "\n"
    if low == "hr":
        return "\n\n---\n\n"
    if low == "img":
        raw_src = node.get("src") or node.get("data-src") or ""
        img_url = _resolve_safe_url(raw_src, base_url)
        if img_url and img_url not in seen_media:
            seen_media.add(img_url)
            media_urls.append(img_url)
        alt = (node.get("alt") or "").strip().replace("\n", " ")
        return f"![{alt}]({img_url})" if img_url else ""

    if low == "pre":
        lang = ""
        code_children = [c for c in node if isinstance(c.tag, str) and c.tag.lower() == "code"]
        target = code_children[0] if code_children else node
        cls = target.get("class") or node.get("class") or ""
        m = _LANG_CLASS_RE.search(cls)
        if m:
            lang = m.group(1)
        code_text = node.text_content().rstrip("\n")
        return f"\n\n```{lang}\n{code_text}\n```\n\n"

    parts: list[str] = []
    if node.text:
        parts.append(node.text if in_pre else _collapse_inline(node.text))
    for child in node:
        parts.append(_render_md(child, base_url, media_urls, seen_media, in_pre=in_pre))
        if child.tail and isinstance(child.tag, str):
            parts.append(child.tail if in_pre else _collapse_inline(child.tail))
    inner = "".join(parts)

    if low in ("h1", "h2", "h3", "h4", "h5", "h6"):
        level = int(low[1])
        heading = inner.strip()
        return f"\n\n{'#' * level} {heading}\n\n" if heading else ""

    if low == "p":
        body = inner.strip()
        return f"\n\n{body}\n\n" if body else ""

    if low in ("div", "section", "article", "main", "figure", "figcaption"):
        body = inner.strip()
        return f"\n\n{body}\n\n" if body else ""

    if low == "blockquote":
        body = inner.strip()
        if not body:
            return ""
        quoted = "\n".join(f"> {line}" if line.strip() else ">" for line in body.splitlines())
        return f"\n\n{quoted}\n\n"

    if low in ("strong", "b"):
        body = inner.strip()
        return f"**{body}**" if body else ""

    if low in ("em", "i"):
        body = inner.strip()
        return f"*{body}*" if body else ""

    if low == "code":
        body = inner.strip()
        return f"`{body}`" if body else ""

    if low == "a":
        href = _resolve_safe_url(node.get("href") or "", base_url)
        body = inner.strip()
        if href and body:
            return f"[{body}]({href})"
        return body or href

    if low in ("ul", "ol"):
        lines: list[str] = []
        idx = 1
        for child in node:
            if isinstance(child.tag, str) and child.tag.lower() == "li":
                item_text = _render_md(child, base_url, media_urls, seen_media).strip()
                item_text = _MULTI_NEWLINE_RE.sub("\n\n", item_text)
                if item_text:
                    prefix = f"{idx}. " if low == "ol" else "- "
                    lines.append(prefix + item_text.replace("\n", "\n  "))
                    idx += 1
        return ("\n\n" + "\n".join(lines) + "\n\n") if lines else ""

    if low == "li":
        return inner.strip()

    if low == "tr":
        cells: list[str] = []
        for child in node:
            if isinstance(child.tag, str) and child.tag.lower() in ("th", "td"):
                cells.append(_render_md(child, base_url, media_urls, seen_media).strip().replace("\n", " "))
        return ("| " + " | ".join(cells) + " |\n") if cells else ""

    if low == "table":
        rows: list[str] = []
        for el in node.iter():
            if isinstance(el.tag, str) and el.tag.lower() == "tr":
                row = _render_md(el, base_url, media_urls, seen_media)
                if row:
                    rows.append(row)
        return ("\n\n" + "".join(rows) + "\n\n") if rows else ""

    return inner


def html_to_markdown(
    raw_html: str,
    *,
    base_url: str = "",
    max_chars: int = 24000,
) -> tuple[str, list[str], bool]:
    """Convert HTML into clean Markdown, collecting unique media URLs and truncating safely."""
    if not raw_html or not raw_html.strip():
        return ("", [], False)

    try:
        parser = lxml_html.HTMLParser(encoding="utf-8")
        doc = lxml_html.fromstring(raw_html.encode("utf-8", errors="replace"), parser=parser)
    except Exception:
        plain = _WS_RE.sub(" ", raw_html).strip()
        md, truncated = truncate_markdown(plain, max_chars)
        return (md, [], truncated)

    low_raw = raw_html.lower()
    root = doc
    if "<html" in low_raw or "<body" in low_raw:
        for xpath in (".//article", ".//main", ".//*[@role='main']"):
            matches = doc.xpath(xpath)
            if matches:
                best = max(matches, key=lambda n: len((n.text_content() or "").strip()))
                if len((best.text_content() or "").strip()) >= 80:
                    root = best
                    break

    _strip_noise_elements(root)

    media_urls: list[str] = []
    seen_media: set[str] = set()
    rendered = _render_md(root, base_url, media_urls, seen_media)
    cleaned_lines = [line.rstrip() for line in rendered.splitlines()]
    md = "\n".join(cleaned_lines)
    md = _MULTI_NEWLINE_RE.sub("\n\n", md).strip()
    md, truncated = truncate_markdown(md, max_chars)
    return (md, media_urls, truncated)


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _plain_summary(raw: str, max_chars: int = 400) -> str:
    if not raw or not raw.strip():
        return ""
    text = raw.strip()
    if _HTML_TAG_HINT_RE.search(text):
        try:
            doc = lxml_html.fromstring(text)
            text = doc.text_content() or ""
        except Exception:
            text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 3].rstrip() + "..."


def _unique_tags(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for val in values:
        cleaned = (val or "").strip()
        if not cleaned:
            continue
        low = cleaned.lower()
        if low not in seen:
            seen.add(low)
            out.append(cleaned)
    return out


def _pick_atom_link(entry: ET.Element) -> str:
    fallback = ""
    for child in entry:
        if _local_tag(child.tag) != "link":
            continue
        href = (child.attrib.get("href") or child.text or "").strip()
        if not href:
            continue
        rel = (child.attrib.get("rel") or "alternate").strip().lower()
        if rel == "alternate":
            return href
        if not fallback and rel not in ("self", "hub", "replies", "edit"):
            fallback = href
    return fallback


def parse_rss_or_atom(
    xml_text: str,
    *,
    source: str,
    default_author: str = "",
    default_tags: list[str] | None = None,
) -> list[SignalItem]:
    """Parse RSS 2.0, Atom 1.0, and YouTube Atom XML feeds into SignalItem objects."""
    if not xml_text or not xml_text.strip():
        return []
    cleaned_xml = xml_text.lstrip("\ufeff").lstrip()
    try:
        root = ET.fromstring(cleaned_xml)
    except ET.ParseError as exc:
        raise RadarError(
            "parse_error",
            f"Invalid RSS/Atom XML: {exc}",
            source=source,
        ) from exc

    base_tags = list(default_tags or [])
    items: list[SignalItem] = []

    root_local = _local_tag(root.tag)
    if root_local == "feed":
        # Atom 1.0 (including YouTube Atom feeds)
        feed_title = ""
        for ch in root:
            if _local_tag(ch.tag) == "title" and ch.text:
                feed_title = ch.text.strip()
                break
        for entry in root:
            if _local_tag(entry.tag) != "entry":
                continue
            title = ""
            link = _pick_atom_link(entry)
            author = ""
            published_at: str | None = None
            updated_at: str | None = None
            entry_id = ""
            content_raw = ""
            summary_raw = ""
            tags = list(base_tags)
            yt_video_id = ""
            yt_channel_id = ""
            media_desc = ""
            media_thumb = ""
            media_views: int | None = None
            media_likes: int | None = None

            for ch in entry:
                lt = _local_tag(ch.tag)
                if lt == "title" and ch.text and not title:
                    title = ch.text.strip()
                elif lt == "id" and ch.text:
                    entry_id = ch.text.strip()
                elif lt == "published" and ch.text:
                    published_at = ch.text.strip()
                elif lt == "updated" and ch.text:
                    updated_at = ch.text.strip()
                elif lt == "content" and ch.text:
                    content_raw = ch.text
                elif lt == "summary" and ch.text:
                    summary_raw = ch.text
                elif lt == "author":
                    for ach in ch:
                        if _local_tag(ach.tag) == "name" and ach.text:
                            author = ach.text.strip()
                            break
                elif lt == "category":
                    term = (ch.attrib.get("term") or ch.attrib.get("label") or ch.text or "").strip()
                    if term:
                        tags.append(term)
                elif lt == "videoid" and ch.text:
                    yt_video_id = ch.text.strip()
                elif lt == "channelid" and ch.text:
                    yt_channel_id = ch.text.strip()
                elif lt == "group":
                    for gch in ch:
                        glt = _local_tag(gch.tag)
                        if glt == "description" and gch.text:
                            media_desc = gch.text.strip()
                        elif glt == "thumbnail" and not media_thumb:
                            media_thumb = (gch.attrib.get("url") or "").strip()
                        elif glt == "community":
                            for cch in gch:
                                clt = _local_tag(cch.tag)
                                if clt == "statistics":
                                    raw_views = cch.attrib.get("views")
                                    if raw_views and raw_views.isdigit():
                                        media_views = int(raw_views)
                                elif clt == "starrating":
                                    raw_count = cch.attrib.get("count")
                                    if raw_count and raw_count.isdigit():
                                        media_likes = int(raw_count)

            if yt_video_id and not link:
                link = f"https://www.youtube.com/watch?v={yt_video_id}"
            canon = canonicalize_url(link) if link else ""
            raw_summary_src = media_desc or summary_raw or content_raw
            extra: dict[str, Any] = {}
            metrics: dict[str, Any] = {}
            content_type = "article"

            if feed_title:
                extra["feed_title"] = feed_title
            if content_raw:
                extra["content_html"] = content_raw[:100_000]
            if yt_video_id:
                content_type = "video"
                extra["video_id"] = yt_video_id
                if yt_channel_id:
                    extra["channel_id"] = yt_channel_id
                if media_thumb:
                    extra["thumbnail_url"] = media_thumb
                if media_desc:
                    extra["description"] = media_desc
                if media_views is not None:
                    metrics["views"] = media_views
                if media_likes is not None and media_likes > 0:
                    metrics["likes"] = media_likes
                item_id = f"{source}:{yt_video_id}"
            else:
                ident = entry_id or canon or link or title
                item_id = f"{source}:{hashlib.sha1(ident.encode('utf-8')).hexdigest()[:12]}"

            if not title and not link:
                continue

            items.append(
                SignalItem(
                    id=item_id,
                    source=source,
                    title=title or link,
                    url=link or canon,
                    canonical_url=canon or link,
                    author=author or default_author,
                    summary=_plain_summary(raw_summary_src),
                    published_at=published_at or updated_at,
                    content_type=content_type,
                    tags=_unique_tags(tags),
                    metrics=metrics,
                    matched_sources=[source.split(":", 1)[0]],
                    extra=extra,
                )
            )
        return items

    # RSS 2.0 (also tolerate <rdf:RDF> or direct <item> children)
    channel_title = ""
    raw_items: list[ET.Element] = []
    for ch in root:
        lt = _local_tag(ch.tag)
        if lt == "channel":
            for cch in ch:
                clt = _local_tag(cch.tag)
                if clt == "title" and cch.text and not channel_title:
                    channel_title = cch.text.strip()
                elif clt == "item":
                    raw_items.append(cch)
        elif lt == "item":
            raw_items.append(ch)

    for node in raw_items:
        title = ""
        link = ""
        guid = ""
        author = ""
        pub_date: str | None = None
        description = ""
        content_encoded = ""
        tags = list(base_tags)
        enclosure_url = ""

        for ch in node:
            lt = _local_tag(ch.tag)
            if lt == "title" and ch.text and not title:
                title = ch.text.strip()
            elif lt == "link" and ch.text and not link:
                link = ch.text.strip()
            elif lt == "guid" and ch.text:
                guid = ch.text.strip()
            elif lt in ("creator", "author") and ch.text and not author:
                author = ch.text.strip()
            elif lt in ("pubdate", "date", "published") and ch.text and not pub_date:
                pub_date = ch.text.strip()
            elif lt == "description" and ch.text:
                description = ch.text
            elif lt == "encoded" and ch.text:
                content_encoded = ch.text
            elif lt == "category" and ch.text:
                tags.append(ch.text.strip())
            elif lt == "enclosure" and not enclosure_url:
                enclosure_url = (ch.attrib.get("url") or "").strip()

        if not link and guid.startswith(("http://", "https://")):
            link = guid
        if not title and not link:
            continue

        canon = canonicalize_url(link) if link else ""
        ident = guid or canon or link or title
        item_id = f"{source}:{hashlib.sha1(ident.encode('utf-8')).hexdigest()[:12]}"
        extra: dict[str, Any] = {}
        if channel_title:
            extra["feed_title"] = channel_title
        if content_encoded:
            extra["content_html"] = content_encoded[:100_000]
        elif description and _HTML_TAG_HINT_RE.search(description):
            extra["content_html"] = description[:100_000]
        if enclosure_url:
            extra["enclosure_url"] = enclosure_url

        items.append(
            SignalItem(
                id=item_id,
                source=source,
                title=title or link,
                url=link or canon,
                canonical_url=canon or link,
                author=author or default_author,
                summary=_plain_summary(description or content_encoded),
                published_at=pub_date,
                content_type="article",
                tags=_unique_tags(tags),
                metrics={},
                matched_sources=[source.split(":", 1)[0]],
                extra=extra,
            )
        )

    return items


__all__ = [
    "DiskCache",
    "DomainRateLimiter",
    "HttpFetcher",
    "html_to_markdown",
    "is_exact_host",
    "normalize_signal_score",
    "parse_rss_or_atom",
    "truncate_markdown",
]
