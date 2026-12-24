"""YouTube provider with Atom channel feeds, optional Data API v3, and transcript fallback."""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

import httpx
from lxml import html as lxml_html

from ..config import ConfigManager
from ..dedup import canonicalize_url
from ..http_base import (
    HttpFetcher,
    is_exact_host,
    normalize_signal_score,
    truncate_markdown,
)
from ..models import RadarError, SignalDetail, SignalItem, SourceStatus
from ..socq_client import SocQClient
from .base import BaseProvider, ProviderFetchResult

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{20,24}$")
_KEY_PARAM_RE = re.compile(r"([?&]key=)[^&\s\"']+", re.IGNORECASE)

_YT_RSS_BASE = "https://www.youtube.com/feeds/videos.xml?channel_id="
_YT_API_BASE = "https://www.googleapis.com/youtube/v3"
_YT_WATCH_BASE = "https://www.youtube.com/watch?v="

_ATOM_NS = "http://www.w3.org/2005/Atom"
_YT_NS = "http://www.youtube.com/xml/schemas/2015"
_MEDIA_NS = "http://search.yahoo.com/mrss/"

_TRANSCRIPT_LANGS = ["zh-Hans", "zh-Hant", "zh", "en"]
_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def extract_video_id(url_or_id: str) -> str:
    """Extract an 11-character YouTube video ID from URLs, prefixed IDs, or bare IDs."""
    raw = (url_or_id or "").strip()
    if not raw:
        raise RadarError("invalid_argument", "YouTube video URL or ID cannot be empty.", source="youtube")

    lower = raw.lower()
    for prefix in ("yt:", "youtube:"):
        if lower.startswith(prefix):
            candidate = raw[len(prefix) :].strip()
            if _VIDEO_ID_RE.match(candidate):
                return candidate
            raise RadarError(
                "invalid_argument",
                f"Invalid YouTube video ID '{candidate}'. Expected 11 characters.",
                source="youtube",
            )

    if _VIDEO_ID_RE.match(raw):
        return raw

    normalized = raw
    if "://" not in normalized and re.match(
        r"^(?:www\.|m\.)?(?:youtube\.com|youtu\.be)/", normalized, re.IGNORECASE
    ):
        normalized = "https://" + normalized

    parts = urlsplit(normalized)
    host = (parts.hostname or "").lower()

    if is_exact_host(host, ("youtu.be",)):
        seg = parts.path.strip("/").split("/")[0] if parts.path.strip("/") else ""
        if _VIDEO_ID_RE.match(seg):
            return seg

    if is_exact_host(host, ("youtube.com",)):
        path = parts.path.rstrip("/")
        if path == "/watch":
            qs = parse_qs(parts.query)
            v = (qs.get("v") or [""])[0].strip()
            if _VIDEO_ID_RE.match(v):
                return v
        else:
            segs = [s for s in path.split("/") if s]
            if len(segs) >= 2 and segs[0] in ("shorts", "live", "embed", "v"):
                if _VIDEO_ID_RE.match(segs[1]):
                    return segs[1]

    raise RadarError(
        "invalid_argument",
        f"Could not extract a valid 11-character YouTube video ID from '{url_or_id}'.",
        source="youtube",
    )


def _format_timestamp(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _build_secret_list(*values: str) -> list[str]:
    secrets: list[str] = []
    for val in values:
        if not val:
            continue
        secrets.append(val)
        try:
            parsed = urlsplit(val)
            if parsed.password:
                secrets.append(parsed.password)
                secrets.append(unquote(parsed.password))
            if parsed.username:
                secrets.append(parsed.username)
                secrets.append(unquote(parsed.username))
        except Exception:
            pass
    return sorted({s for s in secrets if len(s) >= 4}, key=len, reverse=True)


def _redact(text: str, secrets: list[str]) -> str:
    out = _KEY_PARAM_RE.sub(r"\1REDACTED", text or "")
    for secret in secrets:
        if secret in out:
            out = out.replace(secret, "[REDACTED]")
    return out


def _normalize_channels(raw: Any) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    if not isinstance(raw, dict):
        return out
    for alias, entry in raw.items():
        key = str(alias).strip()
        if not key:
            continue
        if isinstance(entry, str) and entry.strip():
            out[key] = {"channel_id": entry.strip(), "name": key}
        elif isinstance(entry, dict):
            cid = str(entry.get("channel_id") or entry.get("id") or "").strip()
            if cid:
                out[key] = {
                    "channel_id": cid,
                    "name": str(entry.get("name") or key).strip(),
                }
    return out


def _parse_youtube_atom(
    xml_text: str,
    *,
    alias: str,
    channel_name: str,
) -> tuple[list[SignalItem], dict[str, dict[str, Any]]]:
    """Parse YouTube channel Atom XML into SignalItems plus full-description lookup."""
    cleaned = xml_text.lstrip("\ufeff \t\r\n")
    root = ET.fromstring(cleaned)
    items: list[SignalItem] = []
    meta_by_vid: dict[str, dict[str, Any]] = {}

    feed_title = (root.findtext(f"{{{_ATOM_NS}}}title") or "").strip() or channel_name
    for entry in root.findall(f"{{{_ATOM_NS}}}entry"):
        vid = (entry.findtext(f"{{{_YT_NS}}}videoId") or "").strip()
        link = ""
        for link_el in entry.findall(f"{{{_ATOM_NS}}}link"):
            rel = (link_el.attrib.get("rel") or "alternate").lower()
            href = (link_el.attrib.get("href") or "").strip()
            if href and (rel == "alternate" or not link):
                link = href
        if not vid and link:
            try:
                vid = extract_video_id(link)
            except RadarError:
                vid = ""
        if not vid:
            continue
        watch_url = f"{_YT_WATCH_BASE}{vid}"
        title = (entry.findtext(f"{{{_ATOM_NS}}}title") or "").strip() or watch_url
        author = (
            entry.findtext(f"{{{_ATOM_NS}}}author/{{{_ATOM_NS}}}name") or ""
        ).strip() or feed_title
        published_at = (
            entry.findtext(f"{{{_ATOM_NS}}}published")
            or entry.findtext(f"{{{_ATOM_NS}}}updated")
            or ""
        ).strip() or None

        description = ""
        views: int | None = None
        thumbnail_url = ""
        media_group = entry.find(f"{{{_MEDIA_NS}}}group")
        if media_group is not None:
            description = (
                media_group.findtext(f"{{{_MEDIA_NS}}}description") or ""
            ).strip()
            thumb_el = media_group.find(f"{{{_MEDIA_NS}}}thumbnail")
            if thumb_el is not None:
                thumbnail_url = (thumb_el.attrib.get("url") or "").strip()
            stats_el = media_group.find(
                f"{{{_MEDIA_NS}}}community/{{{_MEDIA_NS}}}statistics"
            )
            if stats_el is not None:
                raw_views = stats_el.attrib.get("views")
                if raw_views is not None:
                    try:
                        views = int(raw_views)
                    except ValueError:
                        views = None

        summary = re.sub(r"\s+", " ", description).strip()
        if len(summary) > 450:
            summary = summary[:449].rstrip() + "…"

        metrics: dict[str, Any] = {}
        if views is not None:
            metrics["views"] = views
            score = normalize_signal_score(float(views), 1_000_000)
        else:
            score = 35.0

        extra: dict[str, Any] = {"video_id": vid, "channel_alias": alias}
        if thumbnail_url:
            extra["thumbnail_url"] = thumbnail_url

        items.append(
            SignalItem(
                id=f"yt:{vid}",
                source="youtube",
                title=title,
                url=watch_url,
                canonical_url=canonicalize_url(watch_url),
                author=author,
                summary=summary,
                published_at=published_at,
                content_type="video",
                tags=["youtube", alias] if alias else ["youtube"],
                metrics=metrics,
                signal_score=score,
                consensus_count=1,
                matched_sources=["youtube"],
                extra=extra,
            )
        )
        meta_by_vid[vid] = {
            "title": title,
            "author": author,
            "published_at": published_at,
            "views": views,
            "description": description,
            "thumbnail_url": thumbnail_url,
        }

    return items, meta_by_vid


def _extract_balanced_json(text: str, marker: str) -> dict[str, Any] | None:
    idx = text.find(marker)
    if idx < 0:
        return None
    brace_start = text.find("{", idx + len(marker))
    if brace_start < 0:
        return None
    depth = 0
    in_str = False
    escape = False
    for pos in range(brace_start, len(text)):
        ch = text[pos]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                blob = text[brace_start : pos + 1]
                try:
                    parsed = json.loads(blob)
                    return parsed if isinstance(parsed, dict) else None
                except Exception:
                    return None
    return None


def _parse_watch_page_metadata(raw_html: str) -> dict[str, Any]:
    """Extract best-effort video metadata from a YouTube watch page HTML."""
    meta: dict[str, Any] = {}
    player = _extract_balanced_json(raw_html, "ytInitialPlayerResponse =")
    if player is None:
        player = _extract_balanced_json(raw_html, "var ytInitialPlayerResponse =")
    if isinstance(player, dict):
        details = player.get("videoDetails")
        if isinstance(details, dict):
            if details.get("title"):
                meta["title"] = str(details["title"]).strip()
            if details.get("author"):
                meta["author"] = str(details["author"]).strip()
            if details.get("shortDescription"):
                meta["description"] = str(details["shortDescription"]).strip()
            if details.get("viewCount") is not None:
                try:
                    meta["views"] = int(details["viewCount"])
                except (TypeError, ValueError):
                    pass
            if details.get("lengthSeconds") is not None:
                try:
                    meta["duration_sec"] = int(details["lengthSeconds"])
                except (TypeError, ValueError):
                    pass
        mf = player.get("microformat")
        if isinstance(mf, dict):
            pmf = mf.get("playerMicroformatRenderer")
            if isinstance(pmf, dict):
                pub = pmf.get("publishDate") or pmf.get("uploadDate")
                if isinstance(pub, str) and pub.strip():
                    meta["published_at"] = pub.strip()

    try:
        doc = lxml_html.fromstring(raw_html)
        for el in doc.iter():
            if not isinstance(el.tag, str) or el.tag.lower() != "meta":
                continue
            key = (el.get("property") or el.get("name") or el.get("itemprop") or "").lower()
            val = (el.get("content") or "").strip()
            if not val:
                continue
            if key in ("og:title", "name") and not meta.get("title"):
                meta["title"] = val
            elif key in ("og:description", "description") and not meta.get("description"):
                meta["description"] = val
            elif key in ("datepublished", "uploaddate") and not meta.get("published_at"):
                meta["published_at"] = val
    except Exception:
        pass

    return meta


def _fetch_transcript_sync(video_id: str, proxy_url: str) -> list[Any]:
    """Fetch transcript snippets using youtube_transcript_api 1.2.x API."""
    from youtube_transcript_api import YouTubeTranscriptApi

    kwargs: dict[str, Any] = {}
    if proxy_url:
        from youtube_transcript_api.proxies import GenericProxyConfig

        kwargs["proxy_config"] = GenericProxyConfig(
            http_url=proxy_url,
            https_url=proxy_url,
        )
    api = YouTubeTranscriptApi(**kwargs)
    fetched = api.fetch(video_id, languages=_TRANSCRIPT_LANGS)
    return list(fetched)


def _format_transcript(snippets: list[Any]) -> str:
    lines: list[str] = []
    for item in snippets:
        if isinstance(item, dict):
            start = item.get("start", 0.0)
            text = item.get("text", "")
        else:
            start = getattr(item, "start", 0.0)
            text = getattr(item, "text", "")
        try:
            ts = _format_timestamp(float(start))
        except (TypeError, ValueError):
            ts = "00:00"
        cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
        if cleaned:
            lines.append(f"[{ts}] {cleaned}")
    return "\n".join(lines)


def _map_socq_yt_item(
    row: dict[str, Any],
    *,
    rank_idx: int,
    total: int,
    tag: str,
) -> SignalItem | None:
    if not isinstance(row, dict):
        return None
    url = str(row.get("url") or "").strip()
    vid = str(row.get("id") or row.get("video_id") or "").strip()
    if not vid and url:
        try:
            vid = extract_video_id(url)
        except RadarError:
            vid = ""
    if not vid:
        return None
    watch_url = f"{_YT_WATCH_BASE}{vid}"
    title = str(row.get("title") or "").strip() or watch_url
    desc = str(row.get("description") or row.get("text") or "").strip()
    if len(desc) > 450:
        desc = desc[:449].rstrip() + "…"
    author_raw = row.get("author")
    if isinstance(author_raw, dict):
        author = str(author_raw.get("name") or author_raw.get("username") or "").strip()
    else:
        author = str(author_raw or row.get("channel_name") or "").strip()
    metrics_raw = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
    metrics: dict[str, Any] = {}
    for src_k, dst_k in (("views_count", "views"), ("likes_count", "likes"), ("comments_count", "comments")):
        val = metrics_raw.get(src_k)
        if val is not None:
            try:
                metrics[dst_k] = int(float(str(val).replace(",", "")))
            except (TypeError, ValueError):
                pass
    if "views" in metrics:
        score = normalize_signal_score(float(metrics["views"]), 1_000_000.0)
    else:
        span = max(1, total - 1)
        score = round(65.0 - (30.0 * rank_idx / span), 1)
    return SignalItem(
        id=f"yt:{vid}",
        source="youtube",
        title=title,
        url=watch_url,
        canonical_url=canonicalize_url(watch_url),
        author=author,
        summary=desc,
        published_at=str(row.get("published_at") or "").strip() or None,
        content_type="video",
        tags=["youtube", tag],
        metrics=metrics,
        signal_score=score,
        consensus_count=1,
        matched_sources=["youtube"],
        extra={"video_id": vid, "backend": "socq"},
    )


def _sort_and_slice(
    items: list[SignalItem],
    *,
    min_score: float,
    sort_by: str,
    limit: int,
) -> list[SignalItem]:
    filtered = [it for it in items if it.signal_score >= min_score]
    key = (sort_by or "score").strip().lower()
    if key in ("date", "recent", "latest", "time", "published", "newest"):
        ordered = sorted(
            filtered,
            key=lambda it: (it.published_at or "", it.signal_score),
            reverse=True,
        )
    else:
        ordered = sorted(
            filtered,
            key=lambda it: (it.signal_score, it.published_at or ""),
            reverse=True,
        )
    return ordered[:limit] if limit > 0 else ordered


class YouTubeProvider(BaseProvider):
    """YouTube channel RSS, optional Data API v3 search/metadata, and resilient transcript reader."""

    name = "youtube"
    display_name = "YouTube"
    category = "video"
    supports_search = True
    supports_author = True
    supports_read = True
    requires_auth = False

    _FEED_TTL = 3600
    _SEARCH_TTL = 1800
    _WATCH_TTL = 21600
    _TRANSCRIPT_TTL = 86400

    def __init__(
        self,
        config: ConfigManager,
        fetcher: HttpFetcher,
        socq: SocQClient | None = None,
    ) -> None:
        self.config = config
        self.fetcher = fetcher
        self.socq = socq if socq is not None else SocQClient(config, getattr(fetcher, "cache", None))

    def _get_channels(self) -> dict[str, dict[str, str]]:
        return _normalize_channels(self.config.get().get("youtube_channels", {}))

    async def _fetch_channel_atom(
        self,
        alias: str,
        channel_id: str,
        channel_name: str,
        *,
        force_refresh: bool,
    ) -> tuple[list[SignalItem], bool, float, str]:
        url = f"{_YT_RSS_BASE}{channel_id}"
        xml_text, cache_hit, fetched_at = await self.fetcher.fetch_text(
            url,
            ttl_sec=self._FEED_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        try:
            items, _ = _parse_youtube_atom(
                xml_text,
                alias=alias,
                channel_name=channel_name,
            )
        except ET.ParseError as exc:
            raise RadarError(
                "parse_error",
                f"Failed to parse YouTube Atom feed for '{alias}': {exc}",
                source=self.name,
                url=url,
            ) from exc
        return items, cache_hit, fetched_at, url

    async def _yt_api_get_json(
        self,
        endpoint: str,
        params: dict[str, Any],
        api_key: str,
        *,
        ttl_sec: int,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], bool, float, str]:
        """Call YouTube Data API v3 without ever writing API key to cache keys, URLs, or errors."""
        secrets = _build_secret_list(api_key)
        clean_params = {k: str(v) for k, v in params.items() if v is not None}
        cache_key = f"{_YT_API_BASE}/{endpoint}?{urlencode(sorted(clean_params.items()))}"

        cache = getattr(self.fetcher, "cache", None)
        if not force_refresh and cache is not None and hasattr(cache, "get_entry"):
            entry = cache.get_entry(cache_key, ttl_sec)
            if entry is not None:
                cached_text, cached_at = entry
                try:
                    return json.loads(cached_text), True, float(cached_at), cache_key
                except Exception:
                    pass

        full_params = dict(clean_params)
        full_params["key"] = api_key
        request_url = f"{_YT_API_BASE}/{endpoint}"
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.get(
                    request_url,
                    params=full_params,
                    headers={"User-Agent": _DEFAULT_UA},
                )
        except httpx.HTTPError as exc:
            raise RadarError(
                "network_error",
                f"YouTube API network error: {_redact(str(exc), secrets)}",
                source=self.name,
                url=cache_key,
            ) from exc

        if resp.status_code >= 400:
            code = "http_error"
            if resp.status_code == 404:
                code = "not_found"
            elif resp.status_code == 429:
                code = "rate_limited"
            elif resp.status_code == 403:
                code = "blocked"
            detail = _redact(resp.text, secrets)[:300]
            raise RadarError(
                code,
                f"YouTube Data API returned HTTP {resp.status_code}: {detail}",
                source=self.name,
                status_code=resp.status_code,
                url=cache_key,
            )

        try:
            data = resp.json()
        except Exception as exc:
            raise RadarError(
                "parse_error",
                f"Invalid JSON from YouTube Data API: {_redact(str(exc), secrets)}",
                source=self.name,
                url=cache_key,
            ) from exc

        fetched_at = time.time()
        if cache is not None and hasattr(cache, "set"):
            try:
                fetched_at = float(cache.set(cache_key, json.dumps(data, ensure_ascii=False)))
            except Exception:
                pass
        return data, False, fetched_at, cache_key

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
        ctype = (content_type or "all").strip().lower()
        if ctype not in ("", "all", "video"):
            return ProviderFetchResult(
                items=[],
                status=SourceStatus(
                    source=self.name,
                    ok=True,
                    enabled=True,
                    item_count=0,
                    fetched_at=time.time(),
                ),
            )

        cat = (category or "").strip()
        if cat.lower() == "trending":
            if not self.socq.is_configured():
                raise RadarError(
                    "disabled",
                    "Set SOCQ_API_KEY env var to fetch YouTube trending videos via SocQ.",
                    source=self.name,
                )
            cap = self.socq.max_results_per_call()
            eff_limit = max(1, min(cap, int(limit) if limit > 0 else cap))
            ttl = self.socq.feed_ttl_sec()
            rows, meta, hit, ts = await self.socq.run_task(
                "youtube/trending-videos",
                {
                    "category": "Science & Technology",
                    "region": "US",
                    "results_limit": eff_limit,
                },
                ttl_sec=ttl,
                force_refresh=force_refresh,
                source=self.name,
                limit=eff_limit,
            )
            mapped = [
                it
                for idx, row in enumerate(rows)
                if (it := _map_socq_yt_item(row, rank_idx=idx, total=len(rows), tag="trending")) is not None
            ]
            ordered = _sort_and_slice(mapped, min_score=min_score, sort_by=sort_by, limit=eff_limit)
            hours = max(1, ttl // 3600)
            warn = (
                f"YouTube trending via SocQ (cached {hours}h)"
                if hit
                else f"YouTube trending via SocQ (credits used: {meta.get('credits_amount')}; cached {hours}h)"
            )
            return ProviderFetchResult(
                items=ordered,
                status=SourceStatus(
                    source=self.name,
                    ok=True,
                    enabled=True,
                    cache_hit=hit,
                    item_count=len(ordered),
                    fetched_at=ts,
                    warning=warn,
                ),
                source_urls=["https://api.socq.ai/v1/youtube/trending-videos"],
            )

        channels = self._get_channels()
        selected: dict[str, dict[str, str]] = {}
        if cat and cat.lower() != "all":
            matched_key = next((k for k in channels if k.lower() == cat.lower()), None)
            if matched_key:
                selected[matched_key] = channels[matched_key]
            elif _CHANNEL_ID_RE.match(cat):
                selected[cat] = {"channel_id": cat, "name": cat}
            else:
                configured = ", ".join(sorted(channels)) or "(none)"
                raise RadarError(
                    "invalid_argument",
                    f"Unknown YouTube channel alias '{cat}'. Provide a UC... channel ID or one of: {configured}.",
                    source=self.name,
                )
        else:
            selected = channels

        if not selected:
            return ProviderFetchResult(
                items=[],
                status=SourceStatus(
                    source=self.name,
                    ok=True,
                    enabled=True,
                    item_count=0,
                    fetched_at=time.time(),
                    warning="No youtube_channels configured in subscriptions.json.",
                ),
            )

        tasks = [
            self._fetch_channel_atom(
                alias,
                entry["channel_id"],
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
            source_urls.append(f"{_YT_RSS_BASE}{entry['channel_id']}")
            if isinstance(res, BaseException):
                err = (
                    res.to_dict()
                    if isinstance(res, RadarError)
                    else RadarError("internal_error", f"{type(res).__name__}: {res}", source=self.name).to_dict()
                )
                if first_error is None:
                    first_error = err
                warnings.append(f"{alias}: {err.get('message', res)}")
                continue
            items, hit, fetched_at, _ = res
            all_items.extend(items)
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

        ordered = _sort_and_slice(all_items, min_score=min_score, sort_by=sort_by, limit=limit)
        return ProviderFetchResult(
            items=ordered,
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=bool(cache_hits) and all(cache_hits),
                item_count=len(ordered),
                fetched_at=latest_fetched or time.time(),
                warning="; ".join(warnings) if warnings else None,
            ),
            source_urls=source_urls,
        )

    async def search(
        self,
        *,
        query: str,
        topic: str | None = None,
        days: int = 7,
        min_score: float = 0,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> ProviderFetchResult:
        del topic
        q = (query or "").strip()
        if not q:
            raise RadarError("invalid_argument", "YouTube search query cannot be empty.", source=self.name)

        api_key = os.environ.get("YOUTUBE_API_KEY", "").strip()
        if not api_key:
            socq_fallback_err: str | None = None
            if self.socq.is_configured():
                try:
                    cap = self.socq.max_results_per_call()
                    eff_limit = max(1, min(cap, int(limit) if limit > 0 else cap))
                    ttl = self.socq.search_ttl_sec()
                    rows, meta, hit, ts = await self.socq.run_task(
                        "youtube/search",
                        {
                            "query": q,
                            "sort_by": "relevance",
                            "results_limit": eff_limit,
                        },
                        ttl_sec=ttl,
                        force_refresh=force_refresh,
                        source=self.name,
                        limit=eff_limit,
                    )
                    socq_items = [
                        it
                        for idx, row in enumerate(rows)
                        if (it := _map_socq_yt_item(row, rank_idx=idx, total=len(rows), tag="search")) is not None
                    ]
                    ordered = _sort_and_slice(socq_items, min_score=min_score, sort_by="score", limit=eff_limit)
                    hours = max(1, ttl // 3600)
                    warn = (
                        f"YOUTUBE_API_KEY is not set; used SocQ YouTube search (cached {hours}h)"
                        if hit
                        else f"YOUTUBE_API_KEY is not set; used SocQ YouTube search (credits used: {meta.get('credits_amount')}; cached {hours}h)"
                    )
                    return ProviderFetchResult(
                        items=ordered,
                        status=SourceStatus(
                            source=self.name,
                            ok=True,
                            enabled=True,
                            cache_hit=hit,
                            item_count=len(ordered),
                            fetched_at=ts,
                            warning=warn,
                        ),
                        source_urls=["https://api.socq.ai/v1/youtube/search"],
                    )
                except Exception as exc:
                    socq_fallback_err = _redact(str(exc), _build_secret_list())[:160]

            feed_res = await self.fetch_feed(
                limit=100,
                sort_by="date",
                force_refresh=force_refresh,
            )
            q_lower = q.lower()
            tokens = [tok for tok in q_lower.split() if tok]
            matched: list[SignalItem] = []
            for item in feed_res.items:
                haystack = f"{item.title} {item.summary} {item.author} {' '.join(item.tags)}".lower()
                if q_lower in haystack or (tokens and all(tok in haystack for tok in tokens)):
                    matched.append(item)
            ordered = _sort_and_slice(matched, min_score=min_score, sort_by="score", limit=limit)
            warning = (
                "YOUTUBE_API_KEY is not set; searched locally across subscribed YouTube channel feeds only. "
                "Set YOUTUBE_API_KEY to enable global YouTube search."
            )
            if socq_fallback_err:
                warning = f"SocQ YouTube search failed ({socq_fallback_err}); {warning}"
            if feed_res.status.warning:
                warning = f"{warning} ({feed_res.status.warning})"
            return ProviderFetchResult(
                items=ordered,
                status=SourceStatus(
                    source=self.name,
                    ok=feed_res.status.ok,
                    enabled=True,
                    cache_hit=feed_res.status.cache_hit,
                    item_count=len(ordered),
                    fetched_at=feed_res.status.fetched_at,
                    error=feed_res.status.error,
                    warning=warning,
                ),
                source_urls=feed_res.source_urls,
            )

        max_results = max(5, min(50, limit if limit > 0 else 15))
        params: dict[str, Any] = {
            "part": "snippet",
            "type": "video",
            "order": "viewCount",
            "q": q,
            "maxResults": max_results,
        }
        if days and days > 0:
            cutoff = datetime.now(timezone.utc) - timedelta(days=int(days))
            params["publishedAfter"] = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")

        search_data, hit1, fetched1, url1 = await self._yt_api_get_json(
            "search",
            params,
            api_key,
            ttl_sec=self._SEARCH_TTL,
            force_refresh=force_refresh,
        )
        raw_entries = search_data.get("items") or []
        vids: list[str] = []
        snippets_by_id: dict[str, dict[str, Any]] = {}
        for row in raw_entries:
            if not isinstance(row, dict):
                continue
            vid = str((row.get("id") or {}).get("videoId") or "").strip()
            if not _VIDEO_ID_RE.match(vid):
                continue
            vids.append(vid)
            snippets_by_id[vid] = row.get("snippet") if isinstance(row.get("snippet"), dict) else {}

        stats_by_id: dict[str, dict[str, Any]] = {}
        source_urls = [url1]
        warning: str | None = None
        if vids:
            try:
                vid_data, _, _, url2 = await self._yt_api_get_json(
                    "videos",
                    {"part": "snippet,statistics", "id": ",".join(vids)},
                    api_key,
                    ttl_sec=self._SEARCH_TTL,
                    force_refresh=force_refresh,
                )
                source_urls.append(url2)
                for row in vid_data.get("items") or []:
                    if not isinstance(row, dict):
                        continue
                    rid = str(row.get("id") or "").strip()
                    if not rid:
                        continue
                    if isinstance(row.get("statistics"), dict):
                        stats_by_id[rid] = row["statistics"]
                    if isinstance(row.get("snippet"), dict):
                        snippets_by_id[rid] = row["snippet"]
            except RadarError as exc:
                warning = f"Video statistics enrichment failed: {exc.message}"

        items: list[SignalItem] = []
        for vid in vids:
            snip = snippets_by_id.get(vid, {})
            stat = stats_by_id.get(vid, {})
            watch_url = f"{_YT_WATCH_BASE}{vid}"
            title = html_lib.unescape(str(snip.get("title") or watch_url)).strip()
            desc = str(snip.get("description") or "").strip()
            if len(desc) > 450:
                desc = desc[:449].rstrip() + "…"
            author = str(snip.get("channelTitle") or "").strip()
            pub = str(snip.get("publishedAt") or "").strip() or None
            views_val = stat.get("viewCount")
            likes_val = stat.get("likeCount")
            metrics: dict[str, Any] = {}
            if views_val is not None:
                try:
                    metrics["views"] = int(views_val)
                except (TypeError, ValueError):
                    pass
            if likes_val is not None:
                try:
                    metrics["likes"] = int(likes_val)
                except (TypeError, ValueError):
                    pass
            score = (
                normalize_signal_score(float(metrics["views"]), 1_000_000)
                if "views" in metrics
                else 40.0
            )
            items.append(
                SignalItem(
                    id=f"yt:{vid}",
                    source=self.name,
                    title=title,
                    url=watch_url,
                    canonical_url=canonicalize_url(watch_url),
                    author=author,
                    summary=desc,
                    published_at=pub,
                    content_type="video",
                    tags=["youtube", "search"],
                    metrics=metrics,
                    signal_score=score,
                    consensus_count=1,
                    matched_sources=[self.name],
                    extra={"video_id": vid},
                )
            )

        ordered = _sort_and_slice(items, min_score=min_score, sort_by="score", limit=limit)
        return ProviderFetchResult(
            items=ordered,
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=hit1,
                item_count=len(ordered),
                fetched_at=fetched1,
                warning=warning,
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
            raise RadarError("invalid_argument", "YouTube channel handle or ID cannot be empty.", source=self.name)

        channels = self._get_channels()
        matched_key = next(
            (
                k
                for k, v in channels.items()
                if k.lower() == cleaned.lower() or v["name"].lower() == cleaned.lower()
            ),
            None,
        )
        if matched_key:
            cid = channels[matched_key]["channel_id"]
            cname = channels[matched_key]["name"]
            alias = matched_key
        elif _CHANNEL_ID_RE.match(cleaned):
            cid = cleaned
            cname = cleaned
            alias = cleaned
        else:
            configured = ", ".join(sorted(channels)) or "(none)"
            raise RadarError(
                "invalid_argument",
                f"Unknown YouTube channel '{cleaned}'. Provide a UC... channel ID or configured alias: {configured}.",
                source=self.name,
            )

        items, hit, fetched_at, url = await self._fetch_channel_atom(
            alias,
            cid,
            cname,
            force_refresh=force_refresh,
        )
        ordered = _sort_and_slice(items, min_score=min_score, sort_by="date", limit=limit)
        author_info = {
            "source": self.name,
            "handle": alias,
            "channel_id": cid,
            "name": cname,
            "url": f"https://www.youtube.com/channel/{cid}",
            "video_count": len(ordered),
        }
        result = ProviderFetchResult(
            items=ordered,
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=hit,
                item_count=len(ordered),
                fetched_at=fetched_at,
            ),
            source_urls=[url],
        )
        return author_info, result

    def can_read(self, url_or_id: str) -> bool:
        raw = (url_or_id or "").strip()
        if not raw:
            return False
        lower = raw.lower()
        if lower.startswith("yt:") or lower.startswith("youtube:"):
            try:
                extract_video_id(raw)
                return True
            except RadarError:
                return False
        parts = urlsplit(raw)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        if not is_exact_host(parts.hostname, ("youtube.com", "youtu.be")):
            return False
        try:
            extract_video_id(raw)
            return True
        except RadarError:
            return False

    def _lookup_cached_rss_meta(self, video_id: str) -> dict[str, Any]:
        """Look up metadata from already-cached channel Atom feeds without extra network hits."""
        cache = getattr(self.fetcher, "cache", None)
        if cache is None or not hasattr(cache, "get_entry"):
            return {}
        for alias, entry in self._get_channels().items():
            url = f"{_YT_RSS_BASE}{entry['channel_id']}"
            cached = cache.get_entry(url, self._FEED_TTL * 24)
            if cached is None:
                continue
            try:
                _, meta_map = _parse_youtube_atom(
                    cached[0],
                    alias=alias,
                    channel_name=entry["name"],
                )
            except Exception:
                continue
            if video_id in meta_map:
                return meta_map[video_id]
        return {}

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        vid = extract_video_id(url_or_id)
        watch_url = f"{_YT_WATCH_BASE}{vid}"
        proxy_url = os.environ.get("YOUTUBE_PROXY_URL", "").strip()
        api_key = os.environ.get("YOUTUBE_API_KEY", "").strip()
        secrets = _build_secret_list(proxy_url, api_key)

        transcript_text = ""
        transcript_cache_hit = False
        transcript_error: str | None = None
        fetched_at = time.time()

        transcript_cache_key = f"youtube-transcript://{vid}"
        cache = getattr(self.fetcher, "cache", None)
        if not force_refresh and cache is not None and hasattr(cache, "get_entry"):
            cached = cache.get_entry(transcript_cache_key, self._TRANSCRIPT_TTL)
            if cached is not None:
                transcript_text = cached[0]
                fetched_at = float(cached[1])
                transcript_cache_hit = True

        if not transcript_text:
            try:
                snippets = await asyncio.to_thread(_fetch_transcript_sync, vid, proxy_url)
                transcript_text = _format_transcript(snippets)
                if not transcript_text:
                    transcript_error = "Transcript returned empty content."
                elif cache is not None and hasattr(cache, "set"):
                    try:
                        fetched_at = float(cache.set(transcript_cache_key, transcript_text))
                    except Exception:
                        pass
            except Exception as exc:
                err_name = type(exc).__name__
                err_msg = _redact(str(exc), secrets)
                if len(err_msg) > 220:
                    err_msg = err_msg[:219] + "…"
                transcript_error = f"{err_name}: {err_msg}" if err_msg else err_name

        warning_parts: list[str] = []
        # Fallback to SocQ YouTube Transcripts API when free captions fail and SOCQ_API_KEY is set.
        if not transcript_text and self.socq.is_configured():
            try:
                socq_items, socq_meta, socq_hit, socq_ts = await self.socq.run_task(
                    "youtube/transcripts",
                    {"urls": [watch_url], "language": "en"},
                    ttl_sec=self._TRANSCRIPT_TTL,
                    force_refresh=force_refresh,
                    source=self.name,
                    limit=5,
                )
                socq_text = ""
                if socq_items and isinstance(socq_items[0], dict):
                    socq_text = str(socq_items[0].get("text") or "").strip()
                if socq_text:
                    transcript_text = socq_text
                    transcript_cache_hit = socq_hit
                    fetched_at = socq_ts
                    if cache is not None and hasattr(cache, "set") and not socq_hit:
                        try:
                            cache.set(transcript_cache_key, transcript_text)
                        except Exception:
                            pass
                    credits_used = socq_meta.get("credits_amount")
                    note = (
                        "Free YouTube captions were unavailable; fetched transcript via SocQ fallback (cached 24h)"
                        if socq_hit
                        else f"Free YouTube captions were unavailable; fetched transcript via SocQ fallback (credits used: {credits_used}; cached 24h)"
                    )
                    warning_parts.append(note)
            except Exception as socq_exc:
                err_txt = _redact(str(socq_exc), secrets)[:160]
                warning_parts.append(f"SocQ transcript fallback failed: {err_txt}")

        # Gather best-effort video metadata (non-fatal)
        meta: dict[str, Any] = self._lookup_cached_rss_meta(vid)
        comments: list[dict[str, Any]] = []

        if api_key:
            try:
                vdata, _, _, _ = await self._yt_api_get_json(
                    "videos",
                    {"part": "snippet,statistics", "id": vid},
                    api_key,
                    ttl_sec=self._WATCH_TTL,
                    force_refresh=force_refresh,
                )
                rows = vdata.get("items") or []
                if rows and isinstance(rows[0], dict):
                    snip = rows[0].get("snippet") or {}
                    stat = rows[0].get("statistics") or {}
                    if snip.get("title"):
                        meta["title"] = str(snip["title"]).strip()
                    if snip.get("channelTitle"):
                        meta["author"] = str(snip["channelTitle"]).strip()
                    if snip.get("description"):
                        meta["description"] = str(snip["description"]).strip()
                    if snip.get("publishedAt"):
                        meta["published_at"] = str(snip["publishedAt"]).strip()
                    if stat.get("viewCount") is not None:
                        try:
                            meta["views"] = int(stat["viewCount"])
                        except (TypeError, ValueError):
                            pass
                    if stat.get("likeCount") is not None:
                        try:
                            meta["likes"] = int(stat["likeCount"])
                        except (TypeError, ValueError):
                            pass
            except Exception as exc:
                warning_parts.append(
                    f"YouTube API metadata fetch failed: {_redact(str(exc), secrets)[:160]}"
                )

        if not meta.get("title") or not meta.get("description"):
            try:
                watch_html, _, _ = await self.fetcher.fetch_text(
                    watch_url,
                    ttl_sec=self._WATCH_TTL,
                    force_refresh=force_refresh,
                    source=self.name,
                )
                page_meta = _parse_watch_page_metadata(watch_html)
                for key, val in page_meta.items():
                    if val and (key not in meta or not meta[key]):
                        meta[key] = val
            except Exception:
                pass

        if include_comments and api_key:
            try:
                cdata, _, _, _ = await self._yt_api_get_json(
                    "commentThreads",
                    {
                        "part": "snippet",
                        "videoId": vid,
                        "order": "relevance",
                        "maxResults": 20,
                        "textFormat": "plainText",
                    },
                    api_key,
                    ttl_sec=self._SEARCH_TTL,
                    force_refresh=force_refresh,
                )
                for row in cdata.get("items") or []:
                    if not isinstance(row, dict):
                        continue
                    top = ((row.get("snippet") or {}).get("topLevelComment") or {}).get("snippet") or {}
                    text = str(top.get("textDisplay") or top.get("textOriginal") or "").strip()
                    if not text:
                        continue
                    comments.append(
                        {
                            "author": str(top.get("authorDisplayName") or "").strip(),
                            "published_at": str(top.get("publishedAt") or "").strip() or None,
                            "likes": int(top.get("likeCount") or 0),
                            "text": text[:800],
                        }
                    )
            except Exception:
                warning_parts.append("Comments unavailable or disabled on YouTube Data API.")

        title = str(meta.get("title") or watch_url)
        author = str(meta.get("author") or "")
        published_at = meta.get("published_at")
        description = str(meta.get("description") or "").strip()
        metrics: dict[str, Any] = {}
        if meta.get("views") is not None:
            metrics["views"] = meta["views"]
        if meta.get("likes") is not None:
            metrics["likes"] = meta["likes"]
        if meta.get("duration_sec") is not None:
            metrics["duration_sec"] = meta["duration_sec"]

        sections: list[str] = [f"# {title}", ""]
        meta_lines: list[str] = [f"- **URL**: {watch_url}"]
        if author:
            meta_lines.append(f"- **Channel**: {author}")
        if published_at:
            meta_lines.append(f"- **Published**: {published_at}")
        if "views" in metrics:
            meta_lines.append(f"- **Views**: {metrics['views']:,}")
        if "duration_sec" in metrics:
            meta_lines.append(f"- **Duration**: {_format_timestamp(float(metrics['duration_sec']))}")
        sections.extend(meta_lines)
        sections.append("")

        if description:
            desc_text = description
            if transcript_text:
                desc_cap = max(300, max_chars // 4)
                if len(desc_text) > desc_cap:
                    desc_text = desc_text[: desc_cap - 1].rstrip() + "…"
            sections.append("## Description")
            sections.append(desc_text)
            sections.append("")

        if transcript_text:
            sections.append("## Transcript")
            sections.append(transcript_text)
        else:
            warning_parts.insert(
                0,
                f"YouTube captions unavailable ({transcript_error or 'unknown error'}). "
                "Returned video metadata and description instead. "
                "Set YOUTUBE_PROXY_URL if captions are IP-blocked, or YOUTUBE_API_KEY for richer metadata/comments.",
            )
            if not description:
                sections.append("*No description or transcript available for this video.*")

        full_markdown = "\n".join(sections).strip()
        markdown, truncated = truncate_markdown(full_markdown, max_chars)
        warning = " ".join(warning_parts) if warning_parts else None
        if warning:
            warning = _redact(warning, secrets)

        detail = SignalDetail(
            id=f"yt:{vid}",
            source=self.name,
            title=title,
            url=watch_url,
            author=author,
            published_at=published_at,
            content_type="video",
            tags=["youtube"],
            metrics=metrics,
            markdown=markdown,
            truncated=truncated,
            media_urls=[meta["thumbnail_url"]] if meta.get("thumbnail_url") else [],
            comments=comments,
            warning=warning,
        )
        status = SourceStatus(
            source=self.name,
            ok=True,
            enabled=True,
            cache_hit=transcript_cache_hit,
            item_count=1,
            fetched_at=fetched_at,
            warning=warning,
        )
        return detail, status
