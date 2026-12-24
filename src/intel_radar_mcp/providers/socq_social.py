"""SocQ-backed social platform providers filling gaps with no free baseline."""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
import time
from typing import Any
from urllib.parse import urlsplit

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

_DISABLED_MSG = "Set SOCQ_API_KEY env var to enable SocQ-backed social platforms."


def _safe_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip().replace(",", "")
    if not text:
        return 0
    try:
        return int(float(text))
    except ValueError:
        return 0


def _first_line(text: str, limit: int = 90) -> str:
    for line in (text or "").splitlines():
        cleaned = re.sub(r"\s+", " ", line).strip()
        if cleaned:
            return cleaned[:limit] + ("…" if len(cleaned) > limit else "")
    return ""


def _parse_author(raw: Any) -> str:
    if isinstance(raw, dict):
        return str(
            raw.get("name")
            or raw.get("display_name")
            or raw.get("username")
            or raw.get("handle")
            or ""
        ).strip()
    if isinstance(raw, str):
        return raw.strip()
    return ""


def _parse_metrics(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for src_key, dst_key in (
        ("likes_count", "likes"),
        ("like_count", "likes"),
        ("likes", "likes"),
        ("comments_count", "comments"),
        ("comment_count", "comments"),
        ("replies_count", "replies"),
        ("shares_count", "shares"),
        ("reposts_count", "reposts"),
        ("retweets_count", "reposts"),
        ("views_count", "views"),
        ("view_count", "views"),
        ("views", "views"),
        ("collects_count", "collects"),
        ("bookmarks_count", "bookmarks"),
        ("reactions_count", "reactions"),
        ("followers_count", "followers"),
    ):
        if raw.get(src_key) is not None and dst_key not in out:
            out[dst_key] = _safe_int(raw.get(src_key))
    return out


def _extract_body(row: dict[str, Any]) -> str:
    for key in ("text", "caption", "desc", "description", "content", "body", "transcript", "summary"):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_media_urls(row: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    for key in ("media", "images", "attachments"):
        raw = row.get(key)
        if isinstance(raw, list):
            for entry in raw:
                u = entry.get("url") if isinstance(entry, dict) else entry
                if isinstance(u, str) and u.startswith(("http://", "https://")) and u not in urls:
                    urls.append(u)
    for key in ("thumbnail_url", "cover_url", "video_url", "image_url"):
        val = row.get(key)
        if isinstance(val, str) and val.startswith(("http://", "https://")) and val not in urls:
            urls.append(val)
    return urls


def _credit_note(task_meta: dict[str, Any], cache_hit: bool, ttl_sec: int) -> str | None:
    if cache_hit:
        return None
    credits = task_meta.get("credits_amount")
    if credits is None:
        return None
    hours = max(1, ttl_sec // 3600)
    return f"SocQ backend (credits used: {credits}; cached {hours}h)"


def _map_social_item(
    row: dict[str, Any],
    *,
    source_name: str,
    content_type: str,
    fallback_url: str,
    rank_idx: int,
    total: int,
    score_scale: float = 5000.0,
) -> SignalItem | None:
    url = str(row.get("url") or row.get("permalink") or row.get("link") or "").strip()
    raw_id = str(row.get("id") or row.get("post_id") or row.get("video_id") or "").strip()
    body = _extract_body(row)
    title = str(row.get("title") or row.get("keyword") or row.get("name") or "").strip()
    if not title:
        title = _first_line(body)
    if not raw_id and not url and not title:
        return None
    if not url:
        url = fallback_url
    if not raw_id:
        digest = hashlib.sha1(f"{source_name}:{url}:{title}".encode("utf-8")).hexdigest()[:12]
        raw_id = digest
    if not title:
        title = f"{source_name} item {raw_id}"

    summary = re.sub(r"\s+", " ", body).strip()
    if len(summary) > 360:
        summary = summary[:359].rstrip() + "…"

    metrics = _parse_metrics(row.get("metrics"))
    weighted = (
        metrics.get("likes", 0)
        + 2 * (metrics.get("comments", 0) + metrics.get("replies", 0))
        + metrics.get("shares", 0)
        + metrics.get("reposts", 0)
        + metrics.get("collects", 0)
        + metrics.get("bookmarks", 0)
        + metrics.get("reactions", 0)
    )
    if weighted > 0:
        score = normalize_signal_score(float(weighted), score_scale)
    elif metrics.get("views", 0) > 0:
        score = normalize_signal_score(float(metrics["views"]), max(score_scale * 20.0, 100_000.0))
    else:
        span = max(1, total - 1)
        score = round(65.0 - (30.0 * rank_idx / span), 1)

    tags = [source_name]
    raw_tags = row.get("hashtags") or row.get("tags")
    if isinstance(raw_tags, list):
        for t in raw_tags[:6]:
            s = str(t).strip().lstrip("#")
            if s and s not in tags:
                tags.append(s)

    published_at = str(row.get("published_at") or row.get("created_at") or "").strip() or None
    return SignalItem(
        id=f"{source_name}:{raw_id}",
        source=source_name,
        title=title,
        url=url,
        canonical_url=canonicalize_url(url) if url.startswith(("http://", "https://")) else url,
        discussion_url=url if url.startswith(("http://", "https://")) else None,
        author=_parse_author(row.get("author")),
        summary=summary,
        published_at=published_at,
        content_type=content_type,
        tags=tags,
        metrics=metrics,
        signal_score=score,
        consensus_count=1,
        matched_sources=[source_name],
        extra={"backend": "socq", "resource": row.get("resource")},
    )


def _format_comments(raw_rows: list[dict[str, Any]], limit: int = 20) -> list[dict[str, Any]]:
    comments: list[dict[str, Any]] = []
    for row in raw_rows[:limit]:
        if not isinstance(row, dict):
            continue
        text = _extract_body(row)
        if not text:
            continue
        c_metrics = _parse_metrics(row.get("metrics"))
        comments.append(
            {
                "author": _parse_author(row.get("author")),
                "score": c_metrics.get("likes", 0),
                "published_at": str(row.get("published_at") or row.get("created_at") or "").strip() or None,
                "text": text[:800],
            }
        )
    return comments


def _build_detail_markdown(
    *,
    title: str,
    url: str,
    author: str,
    published_at: str | None,
    metrics: dict[str, int],
    body: str,
    transcript: str,
    comments: list[dict[str, Any]],
    max_chars: int,
) -> tuple[str, bool]:
    sections = [f"# {title}", "", f"- **URL**: {url}"]
    if author:
        sections.append(f"- **Author**: {author}")
    if published_at:
        sections.append(f"- **Published**: {published_at}")
    if metrics:
        sections.append("- **Metrics**: " + " | ".join(f"{k}: {v}" for k, v in metrics.items()))
    sections.append("")
    if body:
        sections.append(body)
    elif not transcript:
        sections.append("*No text body returned.*")
    if transcript:
        sections.extend(["", "## Transcript", transcript])
    if comments:
        sections.extend(["", f"## Top Comments ({len(comments)} shown)"])
        for c in comments:
            c_author = c["author"] or "anonymous"
            sections.append(f"- **{c_author}** ({c['score']}): {c['text']}")
    return truncate_markdown("\n".join(sections).strip(), max_chars)


def _is_http_url(value: str) -> bool:
    try:
        parts = urlsplit((value or "").strip())
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def _sort_and_slice(
    items: list[SignalItem],
    *,
    min_score: float,
    sort_by: str,
    limit: int,
) -> list[SignalItem]:
    filtered = [it for it in items if it.signal_score >= min_score]
    if (sort_by or "score").strip().lower() in ("date", "recent", "latest", "new"):
        filtered.sort(key=lambda it: (it.published_at or "", it.signal_score), reverse=True)
    else:
        filtered.sort(key=lambda it: (it.signal_score, it.published_at or ""), reverse=True)
    return filtered[:limit] if limit > 0 else filtered


class _SocQSocialProvider(BaseProvider):
    """Shared base class for paid-only SocQ social platform providers."""

    hosts: tuple[str, ...] = ()
    default_content_type: str = "post"
    score_scale: float = 5000.0
    requires_auth: bool = True

    def __init__(
        self,
        config: ConfigManager,
        fetcher: HttpFetcher,
        socq: SocQClient | None = None,
    ) -> None:
        super().__init__(config, fetcher)
        self.socq = socq if socq is not None else SocQClient(config, getattr(fetcher, "cache", None))

    def is_enabled(self, config: ConfigManager) -> tuple[bool, str | None]:
        del config
        if self.socq.is_configured():
            return (True, None)
        return (False, _DISABLED_MSG)

    def is_paid(self, config: ConfigManager) -> bool:
        del config
        return True

    def describe(self, config: ConfigManager) -> dict[str, Any]:
        info = super().describe(config)
        info["backend"] = "socq" if self.socq.is_configured() else "disabled"
        return info

    def _require_enabled(self) -> None:
        if not self.socq.is_configured():
            raise RadarError("disabled", _DISABLED_MSG, source=self.name)

    def _eff_limit(self, limit: int) -> int:
        cap = self.socq.max_results_per_call()
        return max(1, min(cap, int(limit) if limit > 0 else cap))

    def can_read(self, url_or_id: str) -> bool:
        if not self.hosts:
            return False
        raw = (url_or_id or "").strip()
        try:
            parts = urlsplit(raw)
        except ValueError:
            return False
        return (
            parts.scheme in ("http", "https")
            and bool(parts.hostname)
            and is_exact_host(parts.hostname, self.hosts)
        )

    def _require_readable_url(self, target: str) -> str:
        clean = (target or "").strip()
        if not self.can_read(clean):
            expected = " / ".join(self.hosts)
            raise RadarError(
                "invalid_argument",
                f"{self.name} read_signal requires a valid {expected} URL.",
                source=self.name,
            )
        return clean

    async def _run_list_task(
        self,
        endpoint: str,
        payload: dict[str, Any],
        *,
        ttl_sec: int,
        limit: int,
        min_score: float = 0,
        sort_by: str = "score",
        content_type: str | None = None,
        force_refresh: bool = False,
    ) -> ProviderFetchResult:
        eff_limit = self._eff_limit(limit)
        raw_items, task_meta, hit, fetched_at = await self.socq.run_task(
            endpoint,
            payload,
            ttl_sec=ttl_sec,
            force_refresh=force_refresh,
            source=self.name,
            limit=eff_limit,
        )
        fallback_url = f"https://api.socq.ai/v1/{endpoint.lstrip('/')}"
        total = len(raw_items)
        items: list[SignalItem] = []
        for idx, row in enumerate(raw_items):
            if not isinstance(row, dict):
                continue
            mapped = _map_social_item(
                row,
                source_name=self.name,
                content_type=content_type or self.default_content_type,
                fallback_url=fallback_url,
                rank_idx=idx,
                total=total,
                score_scale=self.score_scale,
            )
            if mapped is not None:
                items.append(mapped)
        ordered = _sort_and_slice(items, min_score=min_score, sort_by=sort_by, limit=eff_limit)
        return ProviderFetchResult(
            items=ordered,
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=hit,
                item_count=len(ordered),
                fetched_at=fetched_at,
                warning=_credit_note(task_meta, hit, ttl_sec),
            ),
            source_urls=[fallback_url],
        )

    async def _run_detail_task(
        self,
        detail_endpoint: str,
        detail_payload: dict[str, Any],
        target_url: str,
        *,
        content_type: str | None = None,
        comments_endpoint: str | None = None,
        comments_payload: dict[str, Any] | None = None,
        transcript_endpoint: str | None = None,
        transcript_payload: dict[str, Any] | None = None,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        ttl = self.socq.detail_ttl_sec()
        raw_items, meta, hit, fetched_at = await self.socq.run_task(
            detail_endpoint,
            detail_payload,
            ttl_sec=ttl,
            force_refresh=force_refresh,
            source=self.name,
            limit=5,
        )
        if not raw_items:
            raise RadarError(
                "not_found",
                f"{self.name} detail returned no results.",
                source=self.name,
                status_code=404,
                url=target_url,
            )
        row = raw_items[0]
        raw_id = str(row.get("id") or "").strip()
        if not raw_id:
            raw_id = hashlib.sha1(target_url.encode("utf-8")).hexdigest()[:12]
        body = _extract_body(row)
        title = str(row.get("title") or "").strip() or _first_line(body) or f"{self.name} item {raw_id}"
        author = _parse_author(row.get("author"))
        published_at = str(row.get("published_at") or row.get("created_at") or "").strip() or None
        metrics = _parse_metrics(row.get("metrics"))
        item_url = str(row.get("url") or target_url).strip()
        media_urls = _extract_media_urls(row)

        warnings: list[str] = []
        w0 = _credit_note(meta, hit, ttl)
        if w0:
            warnings.append(w0)

        transcript = ""
        all_hit = hit
        if transcript_endpoint and transcript_payload is not None:
            try:
                t_rows, t_meta, t_hit, _ = await self.socq.run_task(
                    transcript_endpoint,
                    transcript_payload,
                    ttl_sec=ttl,
                    force_refresh=force_refresh,
                    source=self.name,
                    limit=5,
                )
                all_hit = all_hit and t_hit
                wt = _credit_note(t_meta, t_hit, ttl)
                if wt:
                    warnings.append(wt)
                if t_rows and isinstance(t_rows[0], dict):
                    transcript = str(t_rows[0].get("text") or t_rows[0].get("transcript") or "").strip()
            except RadarError as exc:
                warnings.append(f"Transcript unavailable: {exc.message}")

        comments: list[dict[str, Any]] = []
        if include_comments and comments_endpoint and comments_payload is not None:
            try:
                c_rows, c_meta, c_hit, _ = await self.socq.run_task(
                    comments_endpoint,
                    comments_payload,
                    ttl_sec=ttl,
                    force_refresh=force_refresh,
                    source=self.name,
                    limit=20,
                )
                all_hit = all_hit and c_hit
                wc = _credit_note(c_meta, c_hit, ttl)
                if wc:
                    warnings.append(wc)
                comments = _format_comments(c_rows, limit=20)
            except RadarError as exc:
                warnings.append(f"Comments fetch failed: {exc.message}")

        markdown, truncated = _build_detail_markdown(
            title=title,
            url=item_url,
            author=author,
            published_at=published_at,
            metrics=metrics,
            body=body,
            transcript=transcript,
            comments=comments,
            max_chars=max_chars,
        )
        warning = "; ".join(warnings) if warnings else None
        detail = SignalDetail(
            id=f"{self.name}:{raw_id}",
            source=self.name,
            title=title,
            url=item_url,
            author=author,
            published_at=published_at,
            content_type=content_type or self.default_content_type,
            tags=[self.name],
            metrics=metrics,
            markdown=markdown,
            truncated=truncated,
            media_urls=media_urls,
            comments=comments,
            warning=warning,
        )
        status = SourceStatus(
            source=self.name,
            ok=True,
            enabled=True,
            cache_hit=all_hit,
            item_count=1,
            fetched_at=fetched_at,
            warning=warning,
        )
        return detail, status

    async def _author_result(
        self,
        *,
        handle: str,
        profile_url: str,
        endpoint: str,
        payload: dict[str, Any],
        limit: int,
        min_score: float,
        force_refresh: bool,
    ) -> tuple[dict[str, Any], ProviderFetchResult]:
        res = await self._run_list_task(
            endpoint,
            payload,
            ttl_sec=self.socq.feed_ttl_sec(),
            limit=limit,
            min_score=min_score,
            sort_by="date",
            force_refresh=force_refresh,
        )
        profile = {
            "source": self.name,
            "handle": handle,
            "url": profile_url,
            "post_count": len(res.items),
        }
        return profile, res

    def _config_list(self, key: str) -> list[str]:
        raw = self.config.get().get(key, [])
        if not isinstance(raw, list):
            return []
        return [str(x).strip() for x in raw if str(x).strip()]

    async def _fetch_multi_urls(
        self,
        *,
        urls: list[str],
        endpoint: str,
        build_payload: Any,
        limit: int,
        min_score: float,
        sort_by: str,
        force_refresh: bool,
    ) -> ProviderFetchResult:
        selected = urls[:3]
        eff_limit = self._eff_limit(limit)
        per_limit = max(3, eff_limit // max(1, len(selected)))
        ttl = self.socq.feed_ttl_sec()

        coros = [
            self._run_list_task(
                endpoint,
                build_payload(u, per_limit),
                ttl_sec=ttl,
                limit=per_limit,
                min_score=0,
                sort_by=sort_by,
                force_refresh=force_refresh,
            )
            for u in selected
        ]
        results = await asyncio.gather(*coros, return_exceptions=True)
        items: list[SignalItem] = []
        warnings: list[str] = []
        cache_hits: list[bool] = []
        source_urls: list[str] = []
        latest_ts = 0.0
        first_err: dict[str, Any] | None = None

        for u, res in zip(selected, results):
            if isinstance(res, BaseException):
                err = (
                    res.to_dict()
                    if isinstance(res, RadarError)
                    else RadarError("internal_error", f"{type(res).__name__}: {res}", source=self.name).to_dict()
                )
                if first_err is None:
                    first_err = err
                warnings.append(f"{u}: {err.get('message', res)}")
                continue
            items.extend(res.items)
            cache_hits.append(res.status.cache_hit)
            latest_ts = max(latest_ts, res.status.fetched_at or 0.0)
            source_urls.extend(res.source_urls)
            if res.status.warning:
                warnings.append(res.status.warning)

        if not items and first_err is not None and not cache_hits:
            return ProviderFetchResult(
                items=[],
                status=SourceStatus(
                    source=self.name,
                    ok=False,
                    enabled=True,
                    cache_hit=False,
                    item_count=0,
                    fetched_at=time.time(),
                    error=first_err,
                    warning="; ".join(warnings) if warnings else None,
                ),
                source_urls=source_urls,
            )

        ordered = _sort_and_slice(items, min_score=min_score, sort_by=sort_by, limit=eff_limit)
        return ProviderFetchResult(
            items=ordered,
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=bool(cache_hits) and all(cache_hits),
                item_count=len(ordered),
                fetched_at=latest_ts or time.time(),
                warning="; ".join(warnings) if warnings else None,
            ),
            source_urls=list(dict.fromkeys(source_urls)),
        )


def _normalize_profile_url(handle: str, base_url: str) -> tuple[str, str]:
    raw = (handle or "").strip()
    if _is_http_url(raw):
        clean_slug = raw.rstrip("/").split("/")[-1].lstrip("@") or raw
        return clean_slug, raw
    slug = raw.lstrip("@").strip("/")
    return slug, base_url.format(handle=slug)


class LinkedInProvider(_SocQSocialProvider):
    """LinkedIn posts search, profile feeds, post detail, and comments via SocQ."""

    name = "linkedin"
    display_name = "LinkedIn (via SocQ)"
    category = "social"
    hosts = ("linkedin.com", "lnkd.in")
    supports_search = True
    supports_author = True
    supports_read = True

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
        del content_type, timeframe, pages
        self._require_enabled()
        cat = (category or "").strip()
        if _is_http_url(cat):
            return await self._run_list_task(
                "linkedin/profile-posts",
                {"urls": [cat], "results_limit": self._eff_limit(limit)},
                ttl_sec=self.socq.feed_ttl_sec(),
                limit=limit,
                min_score=min_score,
                sort_by=sort_by,
                force_refresh=force_refresh,
            )
        profiles = self._config_list("linkedin_profiles")
        if not cat and profiles:
            urls = [_normalize_profile_url(p, "https://www.linkedin.com/in/{handle}/")[1] for p in profiles]
            return await self._run_list_task(
                "linkedin/profile-posts",
                {"urls": urls[:5], "results_limit": self._eff_limit(limit)},
                ttl_sec=self.socq.feed_ttl_sec(),
                limit=limit,
                min_score=min_score,
                sort_by=sort_by,
                force_refresh=force_refresh,
            )
        query = cat or "AI agents OR LLM engineering"
        return await self.search(
            query=query,
            min_score=min_score,
            limit=limit,
            force_refresh=force_refresh,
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
        del topic, days
        self._require_enabled()
        q = (query or "").strip()
        if not q:
            raise RadarError("invalid_argument", "LinkedIn search query cannot be empty.", source=self.name)
        eff = self._eff_limit(limit)
        # OpenAPI: linkedin/search-posts requires minimum 10 and multipleOf 10.
        api_limit = max(10, math.ceil(eff / 10) * 10)
        return await self._run_list_task(
            "linkedin/search-posts",
            {"query": q, "results_limit": api_limit},
            ttl_sec=self.socq.search_ttl_sec(),
            limit=eff,
            min_score=min_score,
            force_refresh=force_refresh,
        )

    async def get_author(
        self,
        *,
        handle: str,
        min_score: float = 0,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], ProviderFetchResult]:
        self._require_enabled()
        slug, url = _normalize_profile_url(handle, "https://www.linkedin.com/in/{handle}/")
        if not slug:
            raise RadarError("invalid_argument", "LinkedIn handle or profile URL cannot be empty.", source=self.name)
        return await self._author_result(
            handle=slug,
            profile_url=url,
            endpoint="linkedin/profile-posts",
            payload={"urls": [url], "results_limit": self._eff_limit(limit)},
            limit=limit,
            min_score=min_score,
            force_refresh=force_refresh,
        )

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        self._require_enabled()
        target = self._require_readable_url(url_or_id)
        return await self._run_detail_task(
            "linkedin/posts",
            {"urls": [target]},
            target,
            comments_endpoint="linkedin/post-comments",
            comments_payload={"url": target},
            include_comments=include_comments,
            max_chars=max_chars,
            force_refresh=force_refresh,
        )


class ThreadsProvider(_SocQSocialProvider):
    """Meta Threads search, user posts, post detail, and replies via SocQ."""

    name = "threads"
    display_name = "Threads (via SocQ)"
    category = "social"
    hosts = ("threads.net", "threads.com")
    supports_search = True
    supports_author = True
    supports_read = True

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
        del content_type, timeframe, pages
        self._require_enabled()
        cat = (category or "").strip()
        users = self._config_list("threads_users")
        if cat.startswith("@") or _is_http_url(cat):
            _, url = _normalize_profile_url(cat, "https://www.threads.net/@{handle}")
            return await self._run_list_task(
                "threads/user-posts",
                {"urls": [url], "results_limit": self._eff_limit(limit)},
                ttl_sec=self.socq.feed_ttl_sec(),
                limit=limit,
                min_score=min_score,
                sort_by=sort_by,
                force_refresh=force_refresh,
            )
        if not cat and users:
            urls = [_normalize_profile_url(u, "https://www.threads.net/@{handle}")[1] for u in users]
            return await self._run_list_task(
                "threads/user-posts",
                {"urls": urls[:5], "results_limit": self._eff_limit(limit)},
                ttl_sec=self.socq.feed_ttl_sec(),
                limit=limit,
                min_score=min_score,
                sort_by=sort_by,
                force_refresh=force_refresh,
            )
        return await self.search(
            query=cat or "AI",
            min_score=min_score,
            limit=limit,
            force_refresh=force_refresh,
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
        del topic, days
        self._require_enabled()
        q = (query or "").strip()
        if not q:
            raise RadarError("invalid_argument", "Threads search query cannot be empty.", source=self.name)
        # OpenAPI: threads/search only accepts query (and optional callback_url) — no results_limit.
        return await self._run_list_task(
            "threads/search",
            {"query": q},
            ttl_sec=self.socq.search_ttl_sec(),
            limit=limit,
            min_score=min_score,
            force_refresh=force_refresh,
        )

    async def get_author(
        self,
        *,
        handle: str,
        min_score: float = 0,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], ProviderFetchResult]:
        self._require_enabled()
        slug, url = _normalize_profile_url(handle, "https://www.threads.net/@{handle}")
        if not slug:
            raise RadarError("invalid_argument", "Threads handle or URL cannot be empty.", source=self.name)
        return await self._author_result(
            handle=f"@{slug}",
            profile_url=url,
            endpoint="threads/user-posts",
            payload={"urls": [url], "results_limit": self._eff_limit(limit)},
            limit=limit,
            min_score=min_score,
            force_refresh=force_refresh,
        )

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        self._require_enabled()
        target = self._require_readable_url(url_or_id)
        return await self._run_detail_task(
            "threads/posts",
            {"urls": [target]},
            target,
            comments_endpoint="threads/post-replies",
            comments_payload={"urls": [target]},
            include_comments=include_comments,
            max_chars=max_chars,
            force_refresh=force_refresh,
        )


class TelegramProvider(_SocQSocialProvider):
    """Telegram public channel posts, channel search, post detail, and comments via SocQ."""

    name = "telegram"
    display_name = "Telegram (via SocQ)"
    category = "social"
    hosts = ("t.me", "telegram.me")
    supports_search = True
    supports_author = True
    supports_read = True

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
        del content_type, timeframe, pages
        self._require_enabled()
        cat = (category or "").strip()
        if cat:
            _, ch_url = _normalize_profile_url(cat, "https://t.me/{handle}")
            return await self._run_list_task(
                "telegram/channel-posts",
                {"url": ch_url, "results_limit": self._eff_limit(limit)},
                ttl_sec=self.socq.feed_ttl_sec(),
                limit=limit,
                min_score=min_score,
                sort_by=sort_by,
                force_refresh=force_refresh,
            )
        channels = self._config_list("telegram_channels")
        if not channels:
            raise RadarError(
                "invalid_argument",
                "Provide category=<channel> or configure telegram_channels in subscriptions.json.",
                source=self.name,
            )
        urls = [_normalize_profile_url(ch, "https://t.me/{handle}")[1] for ch in channels]
        return await self._fetch_multi_urls(
            urls=urls,
            endpoint="telegram/channel-posts",
            build_payload=lambda u, per_lim: {"url": u, "results_limit": per_lim},
            limit=limit,
            min_score=min_score,
            sort_by=sort_by,
            force_refresh=force_refresh,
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
        del days
        self._require_enabled()
        q = (query or "").strip()
        if not q:
            raise RadarError("invalid_argument", "Telegram search query cannot be empty.", source=self.name)
        if topic and topic.strip():
            _, ch_url = _normalize_profile_url(topic.strip(), "https://t.me/{handle}")
            return await self._run_list_task(
                "telegram/channel-search",
                {"url": ch_url, "query": q, "results_limit": self._eff_limit(limit)},
                ttl_sec=self.socq.search_ttl_sec(),
                limit=limit,
                min_score=min_score,
                force_refresh=force_refresh,
            )
        channels = self._config_list("telegram_channels")
        if not channels:
            raise RadarError(
                "invalid_argument",
                "Telegram channel search requires topic=<channel> or telegram_channels in subscriptions.json.",
                source=self.name,
            )
        urls = [_normalize_profile_url(ch, "https://t.me/{handle}")[1] for ch in channels[:2]]
        return await self._fetch_multi_urls(
            urls=urls,
            endpoint="telegram/channel-search",
            build_payload=lambda u, per_lim: {"url": u, "query": q, "results_limit": per_lim},
            limit=limit,
            min_score=min_score,
            sort_by="score",
            force_refresh=force_refresh,
        )

    async def get_author(
        self,
        *,
        handle: str,
        min_score: float = 0,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], ProviderFetchResult]:
        self._require_enabled()
        slug, url = _normalize_profile_url(handle, "https://t.me/{handle}")
        if not slug:
            raise RadarError("invalid_argument", "Telegram channel handle or URL cannot be empty.", source=self.name)
        return await self._author_result(
            handle=f"@{slug}",
            profile_url=url,
            endpoint="telegram/channel-posts",
            payload={"url": url, "results_limit": self._eff_limit(limit)},
            limit=limit,
            min_score=min_score,
            force_refresh=force_refresh,
        )

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        self._require_enabled()
        target = self._require_readable_url(url_or_id)
        return await self._run_detail_task(
            "telegram/post-detail",
            {"urls": [target]},
            target,
            comments_endpoint="telegram/post-comments",
            comments_payload={"url": target, "results_limit": 20},
            include_comments=include_comments,
            max_chars=max_chars,
            force_refresh=force_refresh,
        )


class DouyinProvider(_SocQSocialProvider):
    """Douyin / 抖音 video search, user videos, detail, and comments via SocQ."""

    name = "douyin"
    display_name = "Douyin / 抖音 (via SocQ)"
    category = "cn"
    hosts = ("douyin.com", "iesdouyin.com")
    default_content_type = "video"
    score_scale = 20000.0
    supports_search = True
    supports_author = True
    supports_read = True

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
        del content_type, timeframe, pages
        self._require_enabled()
        cat = (category or "").strip()
        if _is_http_url(cat):
            api_limit = min(20, self._eff_limit(limit))
            return await self._run_list_task(
                "douyin/user-videos",
                {"url": cat, "results_limit": api_limit},
                ttl_sec=self.socq.feed_ttl_sec(),
                limit=limit,
                min_score=min_score,
                sort_by=sort_by,
                force_refresh=force_refresh,
            )
        users = self._config_list("douyin_users")
        if not cat and users:
            first = users[0]
            api_limit = min(20, self._eff_limit(limit))
            payload: dict[str, Any] = (
                {"url": first, "results_limit": api_limit}
                if _is_http_url(first)
                else {"user_id": first, "results_limit": api_limit}
            )
            return await self._run_list_task(
                "douyin/user-videos",
                payload,
                ttl_sec=self.socq.feed_ttl_sec(),
                limit=limit,
                min_score=min_score,
                sort_by=sort_by,
                force_refresh=force_refresh,
            )
        return await self.search(
            query=cat or "AI 工具",
            min_score=min_score,
            limit=limit,
            force_refresh=force_refresh,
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
        del topic, days
        self._require_enabled()
        q = (query or "").strip()
        if not q:
            raise RadarError("invalid_argument", "Douyin search query cannot be empty.", source=self.name)
        # OpenAPI: douyin/video-search only accepts query — no results_limit.
        return await self._run_list_task(
            "douyin/video-search",
            {"query": q},
            ttl_sec=self.socq.search_ttl_sec(),
            limit=limit,
            min_score=min_score,
            force_refresh=force_refresh,
        )

    async def get_author(
        self,
        *,
        handle: str,
        min_score: float = 0,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], ProviderFetchResult]:
        self._require_enabled()
        raw = (handle or "").strip()
        if not raw:
            raise RadarError("invalid_argument", "Douyin user_id or URL cannot be empty.", source=self.name)
        payload: dict[str, Any] = {"results_limit": min(20, self._eff_limit(limit))}
        if _is_http_url(raw):
            payload["url"] = raw
            profile_url = raw
        else:
            payload["user_id"] = raw
            profile_url = f"https://www.douyin.com/user/{raw}"
        return await self._author_result(
            handle=raw,
            profile_url=profile_url,
            endpoint="douyin/user-videos",
            payload=payload,
            limit=limit,
            min_score=min_score,
            force_refresh=force_refresh,
        )

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        self._require_enabled()
        target = self._require_readable_url(url_or_id)
        return await self._run_detail_task(
            "douyin/video-detail",
            {"url": target},
            target,
            comments_endpoint="douyin/video-comments",
            comments_payload={"url": target, "results_limit": 20},
            include_comments=include_comments,
            max_chars=max_chars,
            force_refresh=force_refresh,
        )


class TikTokProvider(_SocQSocialProvider):
    """TikTok trending keywords/feed, search, user videos, transcripts, and comments via SocQ."""

    name = "tiktok"
    display_name = "TikTok (via SocQ)"
    category = "video"
    hosts = ("tiktok.com",)
    default_content_type = "video"
    score_scale = 25000.0
    supports_search = True
    supports_author = True
    supports_read = True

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
        del content_type, timeframe, pages
        self._require_enabled()
        cat = (category or "").strip()
        if cat.lower() in ("trends", "keywords", "trending-keywords"):
            return await self._run_list_task(
                "tiktok/trending-keywords",
                {},
                ttl_sec=self.socq.feed_ttl_sec(),
                limit=limit,
                min_score=min_score,
                sort_by=sort_by,
                content_type="trend",
                force_refresh=force_refresh,
            )
        region = cat.upper() if re.fullmatch(r"[A-Za-z]{2}", cat) else "US"
        eff = self._eff_limit(limit)
        # OpenAPI: tiktok/trending-feed requires minimum 4.
        return await self._run_list_task(
            "tiktok/trending-feed",
            {"region": region, "results_limit": max(4, eff)},
            ttl_sec=self.socq.feed_ttl_sec(),
            limit=eff,
            min_score=min_score,
            sort_by=sort_by,
            force_refresh=force_refresh,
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
        del topic, days
        self._require_enabled()
        q = (query or "").strip()
        if not q:
            raise RadarError("invalid_argument", "TikTok search query cannot be empty.", source=self.name)
        return await self._run_list_task(
            "tiktok/search",
            {"query": q, "results_limit": self._eff_limit(limit)},
            ttl_sec=self.socq.search_ttl_sec(),
            limit=limit,
            min_score=min_score,
            force_refresh=force_refresh,
        )

    async def get_author(
        self,
        *,
        handle: str,
        min_score: float = 0,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], ProviderFetchResult]:
        self._require_enabled()
        slug = (handle or "").strip().lstrip("@")
        if not slug:
            raise RadarError("invalid_argument", "TikTok username cannot be empty.", source=self.name)
        # OpenAPI: tiktok/user-videos requires minimum 20.
        eff = self._eff_limit(limit)
        return await self._author_result(
            handle=f"@{slug}",
            profile_url=f"https://www.tiktok.com/@{slug}",
            endpoint="tiktok/user-videos",
            payload={"usernames": [slug], "results_limit": max(20, eff)},
            limit=eff,
            min_score=min_score,
            force_refresh=force_refresh,
        )

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        self._require_enabled()
        target = self._require_readable_url(url_or_id)
        return await self._run_detail_task(
            "tiktok/videos",
            {"urls": [target]},
            target,
            comments_endpoint="tiktok/comments",
            comments_payload={"urls": [target], "results_limit": 20},
            transcript_endpoint="tiktok/video-transcript",
            transcript_payload={"urls": [target]},
            include_comments=include_comments,
            max_chars=max_chars,
            force_refresh=force_refresh,
        )


class InstagramProvider(_SocQSocialProvider):
    """Instagram trending reels, hashtags, search, user posts, transcripts, and comments via SocQ."""

    name = "instagram"
    display_name = "Instagram (via SocQ)"
    category = "social"
    hosts = ("instagram.com", "instagr.am")
    score_scale = 20000.0
    supports_search = True
    supports_author = True
    supports_read = True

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
        del content_type, timeframe, pages
        self._require_enabled()
        cat = (category or "").strip()
        if cat.startswith("#") or cat.lower().startswith("hashtag:"):
            tag = cat.split(":", 1)[1].strip() if ":" in cat else cat
            tag = tag.lstrip("#").strip()
            eff = self._eff_limit(limit)
            # OpenAPI: instagram/hashtag-posts requires minimum 10.
            return await self._run_list_task(
                "instagram/hashtag-posts",
                {"hashtags": [tag], "results_limit": max(10, eff)},
                ttl_sec=self.socq.feed_ttl_sec(),
                limit=eff,
                min_score=min_score,
                sort_by=sort_by,
                force_refresh=force_refresh,
            )
        return await self._run_list_task(
            "instagram/trending-reels",
            {},
            ttl_sec=self.socq.feed_ttl_sec(),
            limit=limit,
            min_score=min_score,
            sort_by=sort_by,
            content_type="video",
            force_refresh=force_refresh,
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
        del topic, days
        self._require_enabled()
        q = (query or "").strip()
        if not q:
            raise RadarError("invalid_argument", "Instagram search query cannot be empty.", source=self.name)
        return await self._run_list_task(
            "instagram/search",
            {"query": q, "results_limit": self._eff_limit(limit)},
            ttl_sec=self.socq.search_ttl_sec(),
            limit=limit,
            min_score=min_score,
            force_refresh=force_refresh,
        )

    async def get_author(
        self,
        *,
        handle: str,
        min_score: float = 0,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], ProviderFetchResult]:
        self._require_enabled()
        slug = (handle or "").strip().lstrip("@")
        if not slug:
            raise RadarError("invalid_argument", "Instagram username cannot be empty.", source=self.name)
        return await self._author_result(
            handle=f"@{slug}",
            profile_url=f"https://www.instagram.com/{slug}/",
            endpoint="instagram/posts",
            payload={"usernames": [slug], "results_limit": self._eff_limit(limit)},
            limit=limit,
            min_score=min_score,
            force_refresh=force_refresh,
        )

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        self._require_enabled()
        target = self._require_readable_url(url_or_id)
        is_reel = "/reel/" in target.lower() or "/reels/" in target.lower()
        return await self._run_detail_task(
            "instagram/post-info",
            {"urls": [target]},
            target,
            comments_endpoint="instagram/comments",
            comments_payload={"urls": [target], "results_limit": 20},
            transcript_endpoint="instagram/transcript" if is_reel else None,
            transcript_payload={"urls": [target]} if is_reel else None,
            include_comments=include_comments,
            max_chars=max_chars,
            force_refresh=force_refresh,
        )


class FacebookProvider(_SocQSocialProvider):
    """Facebook page/profile posts and comments via SocQ."""

    name = "facebook"
    display_name = "Facebook (via SocQ)"
    category = "social"
    hosts = ("facebook.com", "fb.com", "fb.watch")
    supports_search = False
    supports_author = True
    supports_read = True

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
        del content_type, timeframe, pages
        self._require_enabled()
        cat = (category or "").strip()
        if cat:
            _, page_url = _normalize_profile_url(cat, "https://www.facebook.com/{handle}")
            urls = [page_url]
        else:
            configured = self._config_list("facebook_pages")
            if not configured:
                raise RadarError(
                    "invalid_argument",
                    "Provide category=<page_or_url> or configure facebook_pages in subscriptions.json.",
                    source=self.name,
                )
            urls = [_normalize_profile_url(p, "https://www.facebook.com/{handle}")[1] for p in configured[:5]]
        return await self._run_list_task(
            "facebook/posts",
            {"urls": urls, "results_limit": self._eff_limit(limit)},
            ttl_sec=self.socq.feed_ttl_sec(),
            limit=limit,
            min_score=min_score,
            sort_by=sort_by,
            force_refresh=force_refresh,
        )

    async def get_author(
        self,
        *,
        handle: str,
        min_score: float = 0,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], ProviderFetchResult]:
        self._require_enabled()
        slug, url = _normalize_profile_url(handle, "https://www.facebook.com/{handle}")
        if not slug:
            raise RadarError("invalid_argument", "Facebook page handle or URL cannot be empty.", source=self.name)
        return await self._author_result(
            handle=slug,
            profile_url=url,
            endpoint="facebook/posts",
            payload={"urls": [url], "results_limit": self._eff_limit(limit)},
            limit=limit,
            min_score=min_score,
            force_refresh=force_refresh,
        )

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        self._require_enabled()
        target = self._require_readable_url(url_or_id)
        return await self._run_detail_task(
            "facebook/posts",
            {"urls": [target]},
            target,
            comments_endpoint="facebook/comments",
            comments_payload={"urls": [target], "results_limit": 20},
            include_comments=include_comments,
            max_chars=max_chars,
            force_refresh=force_refresh,
        )


class PinterestProvider(_SocQSocialProvider):
    """Pinterest pin search, user pins, and pin detail via SocQ."""

    name = "pinterest"
    display_name = "Pinterest (via SocQ)"
    category = "social"
    hosts = ("pinterest.com", "pin.it")
    default_content_type = "image"
    supports_search = True
    supports_author = True
    supports_read = True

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
        del content_type, timeframe, pages, sort_by
        self._require_enabled()
        return await self.search(
            query=(category or "UI design OR AI").strip() or "UI design OR AI",
            min_score=min_score,
            limit=limit,
            force_refresh=force_refresh,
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
        del topic, days
        self._require_enabled()
        q = (query or "").strip()
        if not q:
            raise RadarError("invalid_argument", "Pinterest search query cannot be empty.", source=self.name)
        return await self._run_list_task(
            "pinterest/search",
            {"query": q, "results_limit": self._eff_limit(limit)},
            ttl_sec=self.socq.search_ttl_sec(),
            limit=limit,
            min_score=min_score,
            force_refresh=force_refresh,
        )

    async def get_author(
        self,
        *,
        handle: str,
        min_score: float = 0,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], ProviderFetchResult]:
        self._require_enabled()
        slug, url = _normalize_profile_url(handle, "https://www.pinterest.com/{handle}/")
        if not slug:
            raise RadarError("invalid_argument", "Pinterest username or URL cannot be empty.", source=self.name)
        return await self._author_result(
            handle=slug,
            profile_url=url,
            endpoint="pinterest/user-pins",
            payload={"urls": [url], "results_limit": self._eff_limit(limit)},
            limit=limit,
            min_score=min_score,
            force_refresh=force_refresh,
        )

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        del include_comments
        self._require_enabled()
        target = self._require_readable_url(url_or_id)
        return await self._run_detail_task(
            "pinterest/pins",
            {"urls": [target]},
            target,
            max_chars=max_chars,
            force_refresh=force_refresh,
        )


class TwitchProvider(_SocQSocialProvider):
    """Twitch user videos and clip details via SocQ."""

    name = "twitch"
    display_name = "Twitch (via SocQ)"
    category = "video"
    hosts = ("twitch.tv", "clips.twitch.tv")
    default_content_type = "video"
    supports_search = False
    supports_author = True
    supports_read = True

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
        del content_type, timeframe, pages
        self._require_enabled()
        username = (category or "").strip().lstrip("@")
        if not username:
            raise RadarError(
                "invalid_argument",
                "Twitch requires category=<username> (or use get_author('twitch', '<username>')).",
                source=self.name,
            )
        return await self._run_list_task(
            "twitch/user-videos",
            {"username": username},
            ttl_sec=self.socq.feed_ttl_sec(),
            limit=limit,
            min_score=min_score,
            sort_by=sort_by,
            force_refresh=force_refresh,
        )

    async def get_author(
        self,
        *,
        handle: str,
        min_score: float = 0,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], ProviderFetchResult]:
        self._require_enabled()
        slug = (handle or "").strip().lstrip("@")
        if not slug:
            raise RadarError("invalid_argument", "Twitch username cannot be empty.", source=self.name)
        return await self._author_result(
            handle=slug,
            profile_url=f"https://www.twitch.tv/{slug}",
            endpoint="twitch/user-videos",
            payload={"username": slug},
            limit=limit,
            min_score=min_score,
            force_refresh=force_refresh,
        )

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        del include_comments
        self._require_enabled()
        target = self._require_readable_url(url_or_id)
        return await self._run_detail_task(
            "twitch/clip",
            {"url": target},
            target,
            max_chars=max_chars,
            force_refresh=force_refresh,
        )


class KwaiProvider(_SocQSocialProvider):
    """Kwai / 快手 user posts and post detail via SocQ."""

    name = "kwai"
    display_name = "Kwai / 快手 (via SocQ)"
    category = "cn"
    hosts = ("kuaishou.com", "kwai.com")
    default_content_type = "video"
    score_scale = 20000.0
    supports_search = False
    supports_author = True
    supports_read = True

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
        del content_type, timeframe, pages
        self._require_enabled()
        cat = (category or "").strip()
        if not cat:
            raise RadarError(
                "invalid_argument",
                "Kwai requires category=<username_or_url> (or use get_author('kwai', '<username_or_url>')).",
                source=self.name,
            )
        payload = {"url": cat} if _is_http_url(cat) else {"username": cat}
        return await self._run_list_task(
            "kwai/user-posts",
            payload,
            ttl_sec=self.socq.feed_ttl_sec(),
            limit=limit,
            min_score=min_score,
            sort_by=sort_by,
            force_refresh=force_refresh,
        )

    async def get_author(
        self,
        *,
        handle: str,
        min_score: float = 0,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], ProviderFetchResult]:
        self._require_enabled()
        raw = (handle or "").strip()
        if not raw:
            raise RadarError("invalid_argument", "Kwai username or URL cannot be empty.", source=self.name)
        payload = {"url": raw} if _is_http_url(raw) else {"username": raw}
        profile_url = raw if _is_http_url(raw) else f"https://www.kuaishou.com/profile/{raw}"
        return await self._author_result(
            handle=raw,
            profile_url=profile_url,
            endpoint="kwai/user-posts",
            payload=payload,
            limit=limit,
            min_score=min_score,
            force_refresh=force_refresh,
        )

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        del include_comments
        self._require_enabled()
        target = self._require_readable_url(url_or_id)
        return await self._run_detail_task(
            "kwai/post",
            {"url": target},
            target,
            max_chars=max_chars,
            force_refresh=force_refresh,
        )


class SnapchatProvider(_SocQSocialProvider):
    """Snapchat public profile, spotlight videos, and comments via SocQ."""

    name = "snapchat"
    display_name = "Snapchat (via SocQ)"
    category = "social"
    hosts = ("snapchat.com",)
    default_content_type = "video"
    supports_search = False
    supports_author = True
    supports_read = True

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
        del content_type, timeframe, pages
        self._require_enabled()
        username = (category or "").strip().lstrip("@")
        if not username:
            raise RadarError(
                "invalid_argument",
                "Snapchat requires category=<username> (or use get_author('snapchat', '<username>')).",
                source=self.name,
            )
        return await self._run_list_task(
            "snapchat/profile",
            {"username": username},
            ttl_sec=self.socq.feed_ttl_sec(),
            limit=limit,
            min_score=min_score,
            sort_by=sort_by,
            force_refresh=force_refresh,
        )

    async def get_author(
        self,
        *,
        handle: str,
        min_score: float = 0,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], ProviderFetchResult]:
        self._require_enabled()
        slug = (handle or "").strip().lstrip("@")
        if not slug:
            raise RadarError("invalid_argument", "Snapchat username cannot be empty.", source=self.name)
        return await self._author_result(
            handle=slug,
            profile_url=f"https://www.snapchat.com/add/{slug}",
            endpoint="snapchat/profile",
            payload={"username": slug},
            limit=limit,
            min_score=min_score,
            force_refresh=force_refresh,
        )

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        self._require_enabled()
        target = self._require_readable_url(url_or_id)
        return await self._run_detail_task(
            "snapchat/spotlight",
            {"url": target},
            target,
            comments_endpoint="snapchat/spotlight-comments",
            comments_payload={"url": target},
            include_comments=include_comments,
            max_chars=max_chars,
            force_refresh=force_refresh,
        )


class TruthSocialProvider(_SocQSocialProvider):
    """Truth Social user posts and post detail via SocQ."""

    name = "truth_social"
    display_name = "Truth Social (via SocQ)"
    category = "social"
    hosts = ("truthsocial.com",)
    supports_search = False
    supports_author = True
    supports_read = True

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
        del content_type, timeframe, pages
        self._require_enabled()
        username = (category or "").strip().lstrip("@")
        if not username:
            raise RadarError(
                "invalid_argument",
                "Truth Social requires category=<username> (or use get_author('truth_social', '<username>')).",
                source=self.name,
            )
        return await self._run_list_task(
            "truth-social/user-posts",
            {"username": username},
            ttl_sec=self.socq.feed_ttl_sec(),
            limit=limit,
            min_score=min_score,
            sort_by=sort_by,
            force_refresh=force_refresh,
        )

    async def get_author(
        self,
        *,
        handle: str,
        min_score: float = 0,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], ProviderFetchResult]:
        self._require_enabled()
        slug = (handle or "").strip().lstrip("@")
        if not slug:
            raise RadarError("invalid_argument", "Truth Social username cannot be empty.", source=self.name)
        return await self._author_result(
            handle=f"@{slug}",
            profile_url=f"https://truthsocial.com/@{slug}",
            endpoint="truth-social/user-posts",
            payload={"username": slug},
            limit=limit,
            min_score=min_score,
            force_refresh=force_refresh,
        )

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        del include_comments
        self._require_enabled()
        target = self._require_readable_url(url_or_id)
        return await self._run_detail_task(
            "truth-social/post",
            {"url": target},
            target,
            max_chars=max_chars,
            force_refresh=force_refresh,
        )
