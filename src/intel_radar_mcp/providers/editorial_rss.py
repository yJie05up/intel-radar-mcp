"""Editorial & RSS feed providers for intel-radar."""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import re
import time
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import urlsplit

from lxml import html as lxml_html

from ..config import ConfigManager
from ..dedup import canonicalize_url
from ..http_base import (
    HttpFetcher,
    html_to_markdown,
    is_exact_host,
    normalize_signal_score,
    parse_rss_or_atom,
    truncate_markdown,
)
from ..models import RadarError, SignalDetail, SignalItem, SourceStatus
from .base import BaseProvider, ProviderFetchResult

_SUBSTACK_LEADERBOARD_URL = "https://substack.com/api/v1/category/leaderboard/4/paid"
_TECHMEME_FEED_URL = "https://www.techmeme.com/feed.xml"
_PRODUCTHUNT_FEED_URL = "https://www.producthunt.com/feed"
_LESSWRONG_FEED_URL = "https://www.lesswrong.com/feed.xml?view=curated-rss"

_SUBDOMAIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,62}$")
_DATE_META_NAMES = (
    "article:published_time",
    "og:published_time",
    "publish_date",
    "date",
    "dc.date",
)
_AUTHOR_META_NAMES = (
    "author",
    "article:author",
    "twitter:creator",
    "byl",
)


def _rank_score(index: int, total: int, high: float, low: float) -> float:
    """Compute a descending rank-based signal score in [low, high]."""
    if total <= 1:
        return round(high, 1)
    span = max(0.0, high - low)
    ratio = min(1.0, max(0.0, index / float(total - 1)))
    return round(high - span * ratio, 1)


def _clean_plain_text(raw: str, max_len: int = 450) -> str:
    """Strip HTML tags and normalize whitespace for short summaries."""
    if not raw:
        return ""
    text = raw
    if "<" in raw and ">" in raw:
        try:
            doc = lxml_html.fromstring(raw)
            text = doc.text_content()
        except Exception:
            text = re.sub(r"<[^>]+>", " ", raw)
    text = html_lib.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if max_len > 0 and len(text) > max_len:
        return text[: max(1, max_len - 1)].rstrip() + "…"
    return text


def _normalize_feed_map(raw: Any) -> dict[str, dict[str, str]]:
    """Normalize config feed dictionaries supporting dict or plain-URL entries."""
    out: dict[str, dict[str, str]] = {}
    if not isinstance(raw, dict):
        return out
    for alias, entry in raw.items():
        key = str(alias).strip()
        if not key:
            continue
        if isinstance(entry, str) and entry.strip():
            out[key] = {"url": entry.strip(), "name": key}
        elif isinstance(entry, dict):
            url = str(entry.get("url") or "").strip()
            if url:
                name = str(entry.get("name") or key).strip()
                out[key] = {"url": url, "name": name}
    return out


def _strip_ns(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _extract_feed_html_map(xml_text: str) -> dict[str, str]:
    """Map canonical item URLs to their fullest RSS/Atom HTML content."""
    cleaned = xml_text.lstrip("\ufeff \t\r\n")
    mapping: dict[str, str] = {}
    try:
        root = ET.fromstring(cleaned)
    except ET.ParseError:
        return mapping

    for elem in root.iter():
        if not isinstance(elem.tag, str):
            continue
        local = _strip_ns(elem.tag).lower()
        if local not in ("item", "entry"):
            continue
        link = ""
        content_encoded = ""
        description = ""
        content_atom = ""
        summary_atom = ""
        for child in elem:
            if not isinstance(child.tag, str):
                continue
            ctag = _strip_ns(child.tag).lower()
            text = (child.text or "").strip()
            if ctag == "link":
                if local == "entry":
                    rel = (child.attrib.get("rel") or "alternate").lower()
                    href = (child.attrib.get("href") or "").strip()
                    if href and (rel == "alternate" or not link):
                        link = href
                elif text:
                    link = text
            elif ctag == "encoded" and text:
                content_encoded = text
            elif ctag == "description" and text:
                description = text
            elif ctag == "content" and text:
                content_atom = text
            elif ctag == "summary" and text:
                summary_atom = text
        if not link:
            continue
        best_html = content_encoded or content_atom or description or summary_atom
        if best_html:
            mapping[canonicalize_url(link)] = best_html
    return mapping


def _extract_external_link_from_html(raw_html: str, exclude_domains: tuple[str, ...]) -> str | None:
    """Extract the first substantive external http(s) link from an RSS HTML snippet."""
    if not raw_html or "<a" not in raw_html.lower():
        return None
    try:
        doc = lxml_html.fromstring(raw_html)
    except Exception:
        return None
    for el in doc.iter():
        if not isinstance(el.tag, str) or el.tag.lower() != "a":
            continue
        href = (el.get("href") or "").strip()
        if not href:
            continue
        parts = urlsplit(href)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            continue
        if is_exact_host(parts.hostname, exclude_domains):
            continue
        return href
    return None


def _sort_items(items: list[SignalItem], sort_by: str) -> list[SignalItem]:
    key = (sort_by or "score").strip().lower()
    if key in ("date", "recent", "latest", "time", "published", "newest"):
        return sorted(
            items,
            key=lambda it: (it.published_at or "", it.signal_score),
            reverse=True,
        )
    return sorted(
        items,
        key=lambda it: (it.signal_score, it.published_at or ""),
        reverse=True,
    )


def _filter_items(
    items: list[SignalItem],
    *,
    content_type: str = "all",
    min_score: float = 0,
    sort_by: str = "score",
    limit: int = 15,
) -> list[SignalItem]:
    ctype = (content_type or "all").strip().lower()
    filtered: list[SignalItem] = []
    for item in items:
        if ctype not in ("", "all") and item.content_type.lower() != ctype:
            continue
        if item.signal_score < min_score:
            continue
        filtered.append(item)
    ordered = _sort_items(filtered, sort_by)
    if limit > 0:
        return ordered[:limit]
    return ordered


def _extract_meta_value(doc: Any, names: tuple[str, ...]) -> str:
    lowered = {n.lower() for n in names}
    for el in doc.iter():
        if not isinstance(el.tag, str) or el.tag.lower() != "meta":
            continue
        key = (el.get("property") or el.get("name") or "").strip().lower()
        if key in lowered:
            val = (el.get("content") or "").strip()
            if val:
                return val
    return ""


def _extract_jsonld_article(doc: Any) -> dict[str, Any]:
    for el in doc.iter():
        if not isinstance(el.tag, str) or el.tag.lower() != "script":
            continue
        stype = (el.get("type") or "").strip().lower()
        if stype != "application/ld+json":
            continue
        raw = (el.text or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        candidates = data if isinstance(data, list) else [data]
        for obj in candidates:
            if not isinstance(obj, dict):
                continue
            graph = obj.get("@graph")
            if isinstance(graph, list):
                candidates.extend(x for x in graph if isinstance(x, dict))
            otype = str(obj.get("@type") or "").lower()
            if any(k in otype for k in ("article", "blogposting", "newsarticle", "webpage")):
                return obj
    return {}


def _extract_article_html(raw_html: str) -> tuple[str, str, str, str]:
    """Return (body_html, title, author, published_at) from a public article HTML page."""
    title = ""
    author = ""
    published_at = ""
    body_html = raw_html
    try:
        doc = lxml_html.fromstring(raw_html)
    except Exception:
        return body_html, title, author, published_at

    jsonld = _extract_jsonld_article(doc)
    title = _extract_meta_value(doc, ("og:title", "twitter:title"))
    if not title and isinstance(jsonld.get("headline"), str):
        title = jsonld["headline"].strip()
    if not title:
        title_els = doc.xpath("//title")
        if title_els and isinstance(title_els[0].tag, str):
            title = (title_els[0].text_content() or "").strip()

    author = _extract_meta_value(doc, _AUTHOR_META_NAMES)
    if not author:
        ja = jsonld.get("author")
        if isinstance(ja, dict):
            author = str(ja.get("name") or "").strip()
        elif isinstance(ja, list) and ja:
            first = ja[0]
            if isinstance(first, dict):
                author = str(first.get("name") or "").strip()
            elif isinstance(first, str):
                author = first.strip()
        elif isinstance(ja, str):
            author = ja.strip()

    published_at = _extract_meta_value(doc, _DATE_META_NAMES)
    if not published_at and isinstance(jsonld.get("datePublished"), str):
        published_at = jsonld["datePublished"].strip()
    if not published_at:
        for el in doc.iter():
            if not isinstance(el.tag, str) or el.tag.lower() != "time":
                continue
            dt = (el.get("datetime") or "").strip()
            if dt:
                published_at = dt
                break

    # Prefer main Substack/article body container when present
    for xpath in (
        "//*[contains(concat(' ', normalize-space(@class), ' '), ' body markup ')]",
        "//*[contains(concat(' ', normalize-space(@class), ' '), ' available-content ')]",
        "//article",
        "//main",
    ):
        matches = doc.xpath(xpath)
        if matches and isinstance(matches[0].tag, str):
            candidate = lxml_html.tostring(matches[0], encoding="unicode")
            if len(candidate) >= 200:
                body_html = candidate
                break

    return body_html, title, author, published_at


def _find_error_dict(exc: BaseException, source: str) -> dict[str, Any]:
    if isinstance(exc, RadarError):
        return exc.to_dict()
    return RadarError("internal_error", f"{type(exc).__name__}: {exc}", source=source).to_dict()


class SubstackProvider(BaseProvider):
    """Substack curated feeds, paid leaderboard, author feeds, and public post reader."""

    name = "substack"
    display_name = "Substack"
    category = "editorial"
    supports_search = False
    supports_author = True
    supports_read = True
    requires_auth = False

    _FEED_TTL = 3600
    _READ_TTL = 21600

    def __init__(self, config: ConfigManager, fetcher: HttpFetcher) -> None:
        self.config = config
        self.fetcher = fetcher

    def _get_configured_feeds(self) -> dict[str, dict[str, str]]:
        return _normalize_feed_map(self.config.get().get("substack_feeds", {}))

    def _configured_hosts(self) -> tuple[str, ...]:
        hosts: list[str] = []
        for entry in self._get_configured_feeds().values():
            host = urlsplit(entry["url"]).hostname
            if host:
                hosts.append(host.lower())
        return tuple(dict.fromkeys(hosts))

    async def _fetch_single_feed(
        self,
        alias: str,
        feed_url: str,
        feed_name: str,
        *,
        force_refresh: bool,
    ) -> tuple[list[SignalItem], bool, float, str]:
        xml_text, cache_hit, fetched_at = await self.fetcher.fetch_text(
            feed_url,
            ttl_sec=self._FEED_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        raw_items = parse_rss_or_atom(
            xml_text,
            source=self.name,
            default_author=feed_name,
            default_tags=["substack", alias],
        )
        total = len(raw_items)
        items: list[SignalItem] = []
        for idx, item in enumerate(raw_items):
            item.source = self.name
            item.content_type = "article"
            item.summary = _clean_plain_text(item.summary)
            if not item.canonical_url:
                item.canonical_url = canonicalize_url(item.url)
            if item.signal_score <= 0:
                item.signal_score = _rank_score(idx, total, high=74.0, low=34.0)
            tags = list(dict.fromkeys([*item.tags, "substack", alias]))
            item.tags = tags
            extra = dict(item.extra)
            extra.pop("content_html", None)
            extra.setdefault("feed_alias", alias)
            extra.setdefault("feed_name", feed_name)
            extra.setdefault("feed_url", feed_url)
            item.extra = extra
            if self.name not in item.matched_sources:
                item.matched_sources = [self.name]
            items.append(item)
        return items, cache_hit, fetched_at, feed_url

    async def _fetch_leaderboard(
        self,
        *,
        force_refresh: bool,
    ) -> ProviderFetchResult:
        data, cache_hit, fetched_at = await self.fetcher.fetch_json(
            _SUBSTACK_LEADERBOARD_URL,
            ttl_sec=self._FEED_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        entries: list[Any] = []
        if isinstance(data, list):
            entries = data
        elif isinstance(data, dict):
            for key in ("items", "leaderboard", "publications", "results"):
                val = data.get(key)
                if isinstance(val, list):
                    entries = val
                    break

        items: list[SignalItem] = []
        total = max(1, len(entries))
        for idx, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            pub = entry.get("publication") if isinstance(entry.get("publication"), dict) else entry
            subdomain = str(pub.get("subdomain") or entry.get("subdomain") or "").strip()
            custom_domain = str(pub.get("custom_domain") or entry.get("custom_domain") or "").strip()
            base_url = str(pub.get("base_url") or entry.get("base_url") or entry.get("url") or "").strip()
            if not base_url:
                if custom_domain:
                    base_url = f"https://{custom_domain}"
                elif subdomain:
                    base_url = f"https://{subdomain}.substack.com"
            if not base_url or not urlsplit(base_url).scheme.startswith("http"):
                continue
            name = str(pub.get("name") or entry.get("name") or subdomain or base_url).strip()
            author = str(
                pub.get("author_name")
                or entry.get("author_name")
                or pub.get("copyright")
                or ""
            ).strip()
            bio = _clean_plain_text(
                str(
                    pub.get("hero_text")
                    or pub.get("author_bio")
                    or entry.get("description")
                    or ""
                )
            )
            rank_val = entry.get("rank")
            try:
                rank_num = int(rank_val) if rank_val is not None else idx + 1
            except (TypeError, ValueError):
                rank_num = idx + 1
            subs = pub.get("free_subscriber_count") or entry.get("free_subscriber_count")
            metrics: dict[str, Any] = {"rank": rank_num}
            if isinstance(subs, (int, float)) and not isinstance(subs, bool):
                metrics["subscribers"] = int(subs)
                score = normalize_signal_score(float(subs), 100_000)
            else:
                score = _rank_score(idx, total, high=80.0, low=35.0)
            canon = canonicalize_url(base_url)
            items.append(
                SignalItem(
                    id=f"substack:leaderboard:{subdomain or rank_num}",
                    source=self.name,
                    title=name,
                    url=base_url,
                    canonical_url=canon,
                    author=author,
                    summary=bio,
                    content_type="publication",
                    tags=["substack", "leaderboard"],
                    metrics=metrics,
                    signal_score=score,
                    consensus_count=1,
                    matched_sources=[self.name],
                    extra={"subdomain": subdomain, "rank": rank_num},
                )
            )

        status = SourceStatus(
            source=self.name,
            ok=True,
            enabled=True,
            cache_hit=cache_hit,
            item_count=len(items),
            fetched_at=fetched_at,
        )
        return ProviderFetchResult(
            items=items,
            status=status,
            source_urls=[_SUBSTACK_LEADERBOARD_URL],
        )

    async def fetch_feed(
        self,
        *,
        category: str | None = None,
        content_type: str = "all",
        timeframe: str = "daily",
        min_score: float = 0,
        pages: int = 2,
        limit: int = 15,
        sort_by: str = "score",
        force_refresh: bool = False,
    ) -> ProviderFetchResult:
        del timeframe, pages
        cat = (category or "").strip()
        if cat.lower() == "leaderboard":
            res = await self._fetch_leaderboard(force_refresh=force_refresh)
            filtered = _filter_items(
                res.items,
                content_type=content_type,
                min_score=min_score,
                sort_by=sort_by,
                limit=limit,
            )
            res.items = filtered
            res.status.item_count = len(filtered)
            return res

        feeds = self._get_configured_feeds()
        if cat and cat.lower() != "all":
            matched_key = next((k for k in feeds if k.lower() == cat.lower()), None)
            if not matched_key:
                configured = ", ".join(sorted(feeds)) or "(none)"
                raise RadarError(
                    "invalid_argument",
                    f"Unknown Substack category '{cat}'. Use 'leaderboard', 'all', or a configured alias: {configured}.",
                    source=self.name,
                )
            selected = {matched_key: feeds[matched_key]}
        else:
            selected = feeds

        if not selected:
            return ProviderFetchResult(
                items=[],
                status=SourceStatus(
                    source=self.name,
                    ok=True,
                    enabled=True,
                    item_count=0,
                    fetched_at=time.time(),
                    warning="No substack_feeds configured in subscriptions.json.",
                ),
            )

        tasks = [
            self._fetch_single_feed(
                alias,
                entry["url"],
                entry["name"],
                force_refresh=force_refresh,
            )
            for alias, entry in selected.items()
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        all_items: list[SignalItem] = []
        source_urls: list[str] = []
        warnings: list[str] = []
        cache_hits: list[bool] = []
        latest_fetched = 0.0
        first_error: dict[str, Any] | None = None

        for (alias, entry), res in zip(selected.items(), results):
            source_urls.append(entry["url"])
            if isinstance(res, BaseException):
                err = _find_error_dict(res, self.name)
                if first_error is None:
                    first_error = err
                warnings.append(f"{alias}: {err.get('message', res)}")
                continue
            feed_items, hit, fetched_at, _ = res
            all_items.extend(feed_items)
            cache_hits.append(hit)
            latest_fetched = max(latest_fetched, fetched_at)

        if not all_items and warnings and len(warnings) == len(selected):
            return ProviderFetchResult(
                items=[],
                status=SourceStatus(
                    source=self.name,
                    ok=False,
                    enabled=True,
                    cache_hit=False,
                    item_count=0,
                    fetched_at=time.time(),
                    error=first_error,
                    warning="; ".join(warnings),
                ),
                source_urls=source_urls,
            )

        filtered = _filter_items(
            all_items,
            content_type=content_type,
            min_score=min_score,
            sort_by=sort_by,
            limit=limit,
        )
        return ProviderFetchResult(
            items=filtered,
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=bool(cache_hits) and all(cache_hits),
                item_count=len(filtered),
                fetched_at=latest_fetched or time.time(),
                warning="; ".join(warnings) if warnings else None,
            ),
            source_urls=source_urls,
        )

    async def get_author(
        self,
        *,
        handle: str,
        min_score: float = 0,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], ProviderFetchResult]:
        cleaned = (handle or "").strip().lstrip("@")
        if not cleaned:
            raise RadarError("invalid_argument", "Substack handle cannot be empty.", source=self.name)

        feeds = self._get_configured_feeds()
        matched_key = next((k for k in feeds if k.lower() == cleaned.lower()), None)
        if matched_key:
            feed_url = feeds[matched_key]["url"]
            display_name = feeds[matched_key]["name"]
            alias = matched_key
        else:
            if not _SUBDOMAIN_RE.match(cleaned):
                raise RadarError(
                    "invalid_argument",
                    f"Invalid Substack handle '{cleaned}'. Expected a configured alias or Substack subdomain.",
                    source=self.name,
                )
            feed_url = f"https://{cleaned}.substack.com/feed"
            display_name = cleaned
            alias = cleaned

        items, cache_hit, fetched_at, _ = await self._fetch_single_feed(
            alias,
            feed_url,
            display_name,
            force_refresh=force_refresh,
        )
        filtered = _filter_items(items, min_score=min_score, sort_by="date", limit=limit)
        author_info = {
            "source": self.name,
            "handle": alias,
            "name": display_name,
            "feed_url": feed_url,
            "post_count": len(filtered),
        }
        result = ProviderFetchResult(
            items=filtered,
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=cache_hit,
                item_count=len(filtered),
                fetched_at=fetched_at,
            ),
            source_urls=[feed_url],
        )
        return author_info, result

    def can_read(self, url_or_id: str) -> bool:
        raw = (url_or_id or "").strip()
        if not raw:
            return False
        parts = urlsplit(raw)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        if not parts.path or parts.path == "/":
            return False
        host = parts.hostname.lower()
        if is_exact_host(host, ("substack.com",)):
            return True
        configured_hosts = self._configured_hosts()
        return bool(configured_hosts) and is_exact_host(host, configured_hosts)

    async def _fallback_rss_markdown(
        self,
        url: str,
        *,
        max_chars: int,
    ) -> tuple[str, list[str], bool] | None:
        canon = canonicalize_url(url)
        host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
        feeds = self._get_configured_feeds()
        candidate_feeds = [
            entry["url"]
            for entry in feeds.values()
            if (urlsplit(entry["url"]).hostname or "").lower().removeprefix("www.") == host
        ]
        for feed_url in candidate_feeds:
            try:
                xml_text, _, _ = await self.fetcher.fetch_text(
                    feed_url,
                    ttl_sec=self._FEED_TTL,
                    force_refresh=False,
                    source=self.name,
                )
            except Exception:
                continue
            html_map = _extract_feed_html_map(xml_text)
            rss_html = html_map.get(canon)
            if rss_html:
                return html_to_markdown(rss_html, base_url=url, max_chars=max_chars)
        return None

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        del include_comments
        url = (url_or_id or "").strip()
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise RadarError(
                "invalid_argument",
                f"Substack read_item requires a valid http(s) URL, got '{url_or_id}'.",
                source=self.name,
            )

        warning: str | None = None
        cache_hit = False
        fetched_at = time.time()
        title = ""
        author = ""
        published_at = ""
        markdown = ""
        media_urls: list[str] = []
        truncated = False

        try:
            raw_html, cache_hit, fetched_at = await self.fetcher.fetch_text(
                url,
                ttl_sec=self._READ_TTL,
                force_refresh=force_refresh,
                source=self.name,
            )
            body_html, title, author, published_at = _extract_article_html(raw_html)
            markdown, media_urls, truncated = html_to_markdown(
                body_html,
                base_url=url,
                max_chars=max_chars,
            )
        except Exception as exc:
            rss_fallback = await self._fallback_rss_markdown(url, max_chars=max_chars)
            if rss_fallback is None:
                raise
            markdown, media_urls, truncated = rss_fallback
            warning = f"Fetched full HTML failed ({exc}); fell back to RSS item HTML."

        lower_md = markdown.lower()
        if (
            len(markdown.strip()) < 300
            or "this post is for paid subscribers" in lower_md
        ):
            rss_fallback = await self._fallback_rss_markdown(url, max_chars=max_chars)
            if rss_fallback and len(rss_fallback[0]) > len(markdown):
                markdown, media_urls, truncated = rss_fallback
                warning = "Public web page appeared paywalled or truncated; supplemented from RSS feed."
            elif "this post is for paid subscribers" in lower_md and not warning:
                warning = "This Substack post is paywalled; returned public preview only."

        markdown, trunc2 = truncate_markdown(markdown, max_chars)
        truncated = truncated or trunc2

        detail = SignalDetail(
            id=f"substack:{canonicalize_url(url)}",
            source=self.name,
            title=title or url,
            url=url,
            author=author,
            published_at=published_at or None,
            content_type="article",
            tags=["substack"],
            metrics={},
            markdown=markdown,
            truncated=truncated,
            media_urls=media_urls,
            comments=[],
            warning=warning,
        )
        status = SourceStatus(
            source=self.name,
            ok=True,
            enabled=True,
            cache_hit=cache_hit,
            item_count=1,
            fetched_at=fetched_at,
            warning=warning,
        )
        return detail, status


class TechmemeProvider(BaseProvider):
    """Techmeme curated technology news feed."""

    name = "techmeme"
    display_name = "Techmeme"
    category = "editorial"
    supports_search = False
    supports_author = False
    supports_read = False
    requires_auth = False

    _FEED_TTL = 1200

    def __init__(self, config: ConfigManager, fetcher: HttpFetcher) -> None:
        self.config = config
        self.fetcher = fetcher

    async def fetch_feed(
        self,
        *,
        category: str | None = None,
        content_type: str = "all",
        timeframe: str = "daily",
        min_score: float = 0,
        pages: int = 2,
        limit: int = 15,
        sort_by: str = "score",
        force_refresh: bool = False,
    ) -> ProviderFetchResult:
        del category, timeframe, pages
        xml_text, cache_hit, fetched_at = await self.fetcher.fetch_text(
            _TECHMEME_FEED_URL,
            ttl_sec=self._FEED_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        raw_items = parse_rss_or_atom(
            xml_text,
            source=self.name,
            default_author="Techmeme",
            default_tags=["techmeme"],
        )
        total = len(raw_items)
        items: list[SignalItem] = []
        for idx, item in enumerate(raw_items):
            raw_html_snippet = str(item.extra.pop("content_html", "") or "")
            raw_summary = item.summary or ""
            discussion_url = item.url
            ext_url = _extract_external_link_from_html(
                raw_html_snippet or raw_summary,
                ("techmeme.com",),
            )
            if ext_url:
                item.url = ext_url
                item.canonical_url = canonicalize_url(ext_url)
                item.discussion_url = discussion_url
            elif not item.canonical_url:
                item.canonical_url = canonicalize_url(item.url)
            item.source = self.name
            item.content_type = "news"
            item.summary = _clean_plain_text(raw_summary)
            item.signal_score = _rank_score(idx, total, high=75.0, low=35.0)
            item.tags = list(dict.fromkeys([*item.tags, "techmeme"]))
            item.matched_sources = [self.name]
            items.append(item)

        filtered = _filter_items(
            items,
            content_type=content_type,
            min_score=min_score,
            sort_by=sort_by,
            limit=limit,
        )
        return ProviderFetchResult(
            items=filtered,
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=cache_hit,
                item_count=len(filtered),
                fetched_at=fetched_at,
            ),
            source_urls=[_TECHMEME_FEED_URL],
        )


class ProductHuntProvider(BaseProvider):
    """Product Hunt daily launch feed."""

    name = "producthunt"
    display_name = "Product Hunt"
    category = "editorial"
    supports_search = False
    supports_author = False
    supports_read = False
    requires_auth = False

    _FEED_TTL = 3600

    def __init__(self, config: ConfigManager, fetcher: HttpFetcher) -> None:
        self.config = config
        self.fetcher = fetcher

    async def fetch_feed(
        self,
        *,
        category: str | None = None,
        content_type: str = "all",
        timeframe: str = "daily",
        min_score: float = 0,
        pages: int = 2,
        limit: int = 15,
        sort_by: str = "score",
        force_refresh: bool = False,
    ) -> ProviderFetchResult:
        del category, timeframe, pages
        xml_text, cache_hit, fetched_at = await self.fetcher.fetch_text(
            _PRODUCTHUNT_FEED_URL,
            ttl_sec=self._FEED_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        raw_items = parse_rss_or_atom(
            xml_text,
            source=self.name,
            default_author="",
            default_tags=["producthunt"],
        )
        total = len(raw_items)
        items: list[SignalItem] = []
        for idx, item in enumerate(raw_items):
            item.source = self.name
            item.content_type = "product"
            item.summary = _clean_plain_text(item.summary)
            item.extra.pop("content_html", None)
            if not item.canonical_url:
                item.canonical_url = canonicalize_url(item.url)
            item.signal_score = _rank_score(idx, total, high=70.0, low=30.0)
            item.tags = list(dict.fromkeys([*item.tags, "producthunt"]))
            item.matched_sources = [self.name]
            items.append(item)

        filtered = _filter_items(
            items,
            content_type=content_type,
            min_score=min_score,
            sort_by=sort_by,
            limit=limit,
        )
        return ProviderFetchResult(
            items=filtered,
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=cache_hit,
                item_count=len(filtered),
                fetched_at=fetched_at,
            ),
            source_urls=[_PRODUCTHUNT_FEED_URL],
        )


class LessWrongProvider(BaseProvider):
    """LessWrong curated long-form essays feed."""

    name = "lesswrong"
    display_name = "LessWrong (Curated)"
    category = "editorial"
    supports_search = False
    supports_author = False
    supports_read = False
    requires_auth = False

    _FEED_TTL = 7200

    def __init__(self, config: ConfigManager, fetcher: HttpFetcher) -> None:
        self.config = config
        self.fetcher = fetcher

    async def fetch_feed(
        self,
        *,
        category: str | None = None,
        content_type: str = "all",
        timeframe: str = "daily",
        min_score: float = 0,
        pages: int = 2,
        limit: int = 15,
        sort_by: str = "score",
        force_refresh: bool = False,
    ) -> ProviderFetchResult:
        del category, timeframe, pages
        xml_text, cache_hit, fetched_at = await self.fetcher.fetch_text(
            _LESSWRONG_FEED_URL,
            ttl_sec=self._FEED_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        raw_items = parse_rss_or_atom(
            xml_text,
            source=self.name,
            default_author="",
            default_tags=["lesswrong", "curated"],
        )
        total = len(raw_items)
        items: list[SignalItem] = []
        for idx, item in enumerate(raw_items):
            item.source = self.name
            item.content_type = "article"
            item.summary = _clean_plain_text(item.summary)
            item.extra.pop("content_html", None)
            if not item.canonical_url:
                item.canonical_url = canonicalize_url(item.url)
            item.signal_score = _rank_score(idx, total, high=72.0, low=35.0)
            item.tags = list(dict.fromkeys([*item.tags, "lesswrong", "curated"]))
            item.matched_sources = [self.name]
            items.append(item)

        filtered = _filter_items(
            items,
            content_type=content_type,
            min_score=min_score,
            sort_by=sort_by,
            limit=limit,
        )
        return ProviderFetchResult(
            items=filtered,
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=cache_hit,
                item_count=len(filtered),
                fetched_at=fetched_at,
            ),
            source_urls=[_LESSWRONG_FEED_URL],
        )


class CustomRSSProvider(BaseProvider):
    """User-configured RSS/Atom feeds from subscriptions.json custom_rss."""

    name = "custom_rss"
    display_name = "Custom RSS Subscriptions"
    category = "editorial"
    supports_search = False
    supports_author = False
    supports_read = False
    requires_auth = False

    _FEED_TTL = 1800

    def __init__(self, config: ConfigManager, fetcher: HttpFetcher) -> None:
        self.config = config
        self.fetcher = fetcher

    async def _fetch_one(
        self,
        alias: str,
        feed_url: str,
        feed_name: str,
        *,
        force_refresh: bool,
    ) -> tuple[list[SignalItem], bool, float]:
        xml_text, cache_hit, fetched_at = await self.fetcher.fetch_text(
            feed_url,
            ttl_sec=self._FEED_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        raw_items = parse_rss_or_atom(
            xml_text,
            source=self.name,
            default_author=feed_name,
            default_tags=["custom_rss", alias],
        )
        total = len(raw_items)
        items: list[SignalItem] = []
        for idx, item in enumerate(raw_items):
            item.source = self.name
            item.content_type = "article"
            item.summary = _clean_plain_text(item.summary)
            if not item.canonical_url:
                item.canonical_url = canonicalize_url(item.url)
            item.signal_score = _rank_score(idx, total, high=68.0, low=30.0)
            item.tags = list(dict.fromkeys([*item.tags, "custom_rss", alias]))
            extra = dict(item.extra)
            extra.pop("content_html", None)
            extra.setdefault("feed_alias", alias)
            extra.setdefault("feed_name", feed_name)
            extra.setdefault("feed_url", feed_url)
            item.extra = extra
            item.matched_sources = [self.name]
            items.append(item)
        return items, cache_hit, fetched_at

    async def fetch_feed(
        self,
        *,
        category: str | None = None,
        content_type: str = "all",
        timeframe: str = "daily",
        min_score: float = 0,
        pages: int = 2,
        limit: int = 15,
        sort_by: str = "score",
        force_refresh: bool = False,
    ) -> ProviderFetchResult:
        del timeframe, pages
        feeds = _normalize_feed_map(self.config.get().get("custom_rss", {}))
        cat = (category or "").strip()
        if cat and cat.lower() != "all":
            matched_key = next((k for k in feeds if k.lower() == cat.lower()), None)
            if not matched_key:
                configured = ", ".join(sorted(feeds)) or "(none)"
                raise RadarError(
                    "invalid_argument",
                    f"Unknown custom_rss alias '{cat}'. Configured aliases: {configured}.",
                    source=self.name,
                )
            selected = {matched_key: feeds[matched_key]}
        else:
            selected = feeds

        if not selected:
            return ProviderFetchResult(
                items=[],
                status=SourceStatus(
                    source=self.name,
                    ok=True,
                    enabled=True,
                    item_count=0,
                    fetched_at=time.time(),
                    warning="No custom_rss feeds configured in subscriptions.json.",
                ),
            )

        tasks = [
            self._fetch_one(
                alias,
                entry["url"],
                entry["name"],
                force_refresh=force_refresh,
            )
            for alias, entry in selected.items()
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        all_items: list[SignalItem] = []
        source_urls: list[str] = []
        warnings: list[str] = []
        cache_hits: list[bool] = []
        latest_fetched = 0.0
        first_error: dict[str, Any] | None = None

        for (alias, entry), res in zip(selected.items(), results):
            source_urls.append(entry["url"])
            if isinstance(res, BaseException):
                err = _find_error_dict(res, self.name)
                if first_error is None:
                    first_error = err
                warnings.append(f"{alias}: {err.get('message', res)}")
                continue
            feed_items, hit, fetched_at = res
            all_items.extend(feed_items)
            cache_hits.append(hit)
            latest_fetched = max(latest_fetched, fetched_at)

        if not all_items and warnings and len(warnings) == len(selected):
            return ProviderFetchResult(
                items=[],
                status=SourceStatus(
                    source=self.name,
                    ok=False,
                    enabled=True,
                    cache_hit=False,
                    item_count=0,
                    fetched_at=time.time(),
                    error=first_error,
                    warning="; ".join(warnings),
                ),
                source_urls=source_urls,
            )

        filtered = _filter_items(
            all_items,
            content_type=content_type,
            min_score=min_score,
            sort_by=sort_by,
            limit=limit,
        )
        return ProviderFetchResult(
            items=filtered,
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=bool(cache_hits) and all(cache_hits),
                item_count=len(filtered),
                fetched_at=latest_fetched or time.time(),
                warning="; ".join(warnings) if warnings else None,
            ),
            source_urls=source_urls,
        )
