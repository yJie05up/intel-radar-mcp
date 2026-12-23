"""Open social providers: Bluesky (public ATProto API) and Mastodon/Fediverse."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any
from urllib.parse import quote, quote_plus, urljoin, urlparse

from ..config import ConfigManager
from ..dedup import canonicalize_url
from ..http_base import (
    HttpFetcher,
    html_to_markdown,
    is_exact_host,
    normalize_signal_score,
    truncate_markdown,
)
from ..models import RadarError, SignalDetail, SignalItem, SourceStatus
from .base import BaseProvider, ProviderFetchResult

_BSKY_API_BASE = "https://public.api.bsky.app/xrpc"
_BSKY_DEFAULT_FEED = (
    "at://did:plc:z72i7hdynmk6r22z27h6tvur/app.bsky.feed.generator/whats-hot"
)
_BSKY_HOSTS = ("bsky.app",)
_BSKY_TTL = 900
_BSKY_THREAD_TTL = 3600
_BSKY_SCORE_SCALE = 4000.0
_BSKY_TRENDS_SCALE = 5000.0
_AT_POST_RE = re.compile(r"^at://([^/]+)/app\.bsky\.feed\.post/([^/]+)$")
_BSKY_WEB_POST_RE = re.compile(r"^/profile/([^/]+)/post/([^/?#]+)/?$")

_MASTODON_TTL = 900
_MASTODON_LINK_SCALE = 200.0
_MASTODON_STATUS_SCALE = 250.0
_MASTODON_TAG_SCALE = 500.0
_INSTANCE_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*\.[a-z]{2,}$", re.IGNORECASE)


def _ws(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", text).strip()


def _at_uri_to_web_url(uri: str, handle: str = "") -> str:
    match = _AT_POST_RE.match(uri or "")
    if not match:
        return ""
    did, rkey = match.group(1), match.group(2)
    actor = handle.lstrip("@").strip() if handle else did
    return f"https://bsky.app/profile/{actor}/post/{rkey}"


def _extract_bsky_external_url(post: dict[str, Any]) -> tuple[str | None, str]:
    embed = post.get("embed")
    if not isinstance(embed, dict):
        return None, ""
    ext = embed.get("external")
    if not isinstance(ext, dict):
        media = embed.get("media")
        if isinstance(media, dict):
            ext = media.get("external")
    if isinstance(ext, dict):
        uri = str(ext.get("uri") or "").strip()
        title = _ws(ext.get("title"))
        if uri.startswith(("http://", "https://")):
            return uri, title
    return None, ""


def _parse_bsky_post(post: dict[str, Any]) -> SignalItem | None:
    if not isinstance(post, dict):
        return None
    uri = str(post.get("uri") or "").strip()
    author_obj = post.get("author") or {}
    handle = str(author_obj.get("handle") or "").strip() if isinstance(author_obj, dict) else ""
    display_name = str(author_obj.get("displayName") or "").strip() if isinstance(author_obj, dict) else ""
    record = post.get("record") or {}
    text = str(record.get("text") or "").strip() if isinstance(record, dict) else ""
    web_url = _at_uri_to_web_url(uri, handle)
    if not web_url:
        return None

    likes = int(post.get("likeCount") or 0)
    reposts = int(post.get("repostCount") or 0)
    replies = int(post.get("replyCount") or 0)
    quotes = int(post.get("quoteCount") or 0)
    weighted = likes + 2 * reposts
    score = normalize_signal_score(weighted, _BSKY_SCORE_SCALE)

    ext_url, ext_title = _extract_bsky_external_url(post)
    first_line = _ws(text.splitlines()[0]) if text else ext_title
    title = (first_line[:140].rstrip() + "...") if len(first_line) > 140 else first_line
    if not title:
        title = ext_title or f"Post by @{handle or 'unknown'}"

    extra: dict[str, Any] = {"uri": uri}
    if display_name:
        extra["author_name"] = display_name
    if ext_url:
        extra["external_url"] = ext_url

    return SignalItem(
        id=f"bsky:{uri}",
        source="bsky",
        title=title,
        url=web_url,
        canonical_url=canonicalize_url(web_url),
        discussion_url=web_url,
        author=f"@{handle}" if handle else "",
        summary=_ws(text),
        published_at=(record.get("createdAt") if isinstance(record, dict) else None) or post.get("indexedAt"),
        content_type="post",
        tags=[],
        metrics={
            "likes": likes,
            "reposts": reposts,
            "replies": replies,
            "quotes": quotes,
        },
        signal_score=score,
        consensus_count=1,
        matched_sources=["bsky"],
        extra=extra,
    )


def _flatten_bsky_replies(
    replies: list[dict[str, Any]] | None,
    *,
    max_replies: int = 25,
    max_depth: int = 2,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []

    def _walk(nodes: list[dict[str, Any]], depth: int) -> None:
        if len(collected) >= max_replies or depth > max_depth:
            return
        for node in nodes:
            if len(collected) >= max_replies or not isinstance(node, dict):
                continue
            post = node.get("post")
            if isinstance(post, dict):
                author_obj = post.get("author") or {}
                handle = str(author_obj.get("handle") or "unknown") if isinstance(author_obj, dict) else "unknown"
                record = post.get("record") or {}
                text = _ws(record.get("text")) if isinstance(record, dict) else ""
                if text:
                    collected.append(
                        {
                            "id": str(post.get("uri") or ""),
                            "author": f"@{handle}",
                            "text": text,
                            "created_at": record.get("createdAt") if isinstance(record, dict) else None,
                            "depth": depth,
                        }
                    )
            sub = node.get("replies")
            if isinstance(sub, list) and sub and depth < max_depth:
                _walk(sub, depth + 1)

    if isinstance(replies, list):
        _walk(replies, 0)
    return collected


class BlueskyProvider(BaseProvider):
    """Fetch Bluesky feeds, trends, search posts, author feeds, and post threads."""

    name = "bsky"
    display_name = "Bluesky"
    category = "social"
    supports_search = True
    supports_author = True
    supports_read = True

    def __init__(self, config: ConfigManager, fetcher: HttpFetcher) -> None:
        self.config = config
        self.fetcher = fetcher

    def _resolve_feed_uri(self, category: str | None) -> str:
        cat = (category or "").strip()
        if not cat or cat.lower() in ("all", "default", "whats-hot"):
            configured = self.config.get().get("bsky_feeds") or []
            for entry in configured:
                if isinstance(entry, dict) and entry.get("alias") == "whats-hot" and entry.get("uri"):
                    return str(entry["uri"])
            return _BSKY_DEFAULT_FEED

        if cat.startswith("at://"):
            return cat

        low = cat.lower()
        for entry in (self.config.get().get("bsky_feeds") or []):
            if isinstance(entry, dict):
                alias = str(entry.get("alias") or "").strip().lower()
                if alias == low and entry.get("uri"):
                    return str(entry["uri"])

        raise RadarError(
            "invalid_argument",
            f"Unknown Bluesky feed alias {category!r}. Pass a configured alias, 'trends', or an 'at://' URI.",
            source=self.name,
        )

    async def fetch_feed(
        self,
        *,
        category: str | None = None,
        content_type: str = "all",
        timeframe: str = "daily",
        min_score: float = 0,
        pages: int = 1,
        limit: int = 15,
        sort_by: str = "score",
        force_refresh: bool = False,
    ) -> ProviderFetchResult:
        del content_type, timeframe
        limit = max(1, min(100, int(limit)))
        threshold = max(0.0, float(min_score))

        if (category or "").strip().lower() == "trends":
            url = f"{_BSKY_API_BASE}/app.bsky.unspecced.getTrends?limit=25"
            data, cache_hit, fetched_at = await self.fetcher.fetch_json(
                url,
                ttl_sec=_BSKY_TTL,
                force_refresh=force_refresh,
                source=self.name,
            )
            trends = data.get("trends", []) if isinstance(data, dict) else []
            items: list[SignalItem] = []
            for idx, tr in enumerate(trends, start=1):
                if not isinstance(tr, dict):
                    continue
                topic = _ws(tr.get("displayName") or tr.get("topic"))
                if not topic:
                    continue
                raw_link = str(tr.get("link") or "").strip()
                web_url = urljoin("https://bsky.app", raw_link) if raw_link else f"https://bsky.app/search?q={quote_plus(topic)}"
                post_count = int(tr.get("postCount") or 0)
                score = (
                    normalize_signal_score(post_count, _BSKY_TRENDS_SCALE)
                    if post_count > 0
                    else round(max(25.0, 80.0 - idx * 2.0), 1)
                )
                if score < threshold:
                    continue
                tr_cat = str(tr.get("category") or "").strip()
                items.append(
                    SignalItem(
                        id=f"bsky:trend:{topic.lower()}",
                        source=self.name,
                        title=topic,
                        url=web_url,
                        canonical_url=canonicalize_url(web_url),
                        discussion_url=web_url,
                        author="Bluesky Trends",
                        summary=f"Trending on Bluesky ({post_count} posts)" if post_count else "Trending on Bluesky",
                        published_at=tr.get("startedAt"),
                        content_type="trend",
                        tags=[tr_cat] if tr_cat else ["trends"],
                        metrics={"post_count": post_count, "rank": idx},
                        signal_score=score,
                        consensus_count=1,
                        matched_sources=[self.name],
                    )
                )
            selected = items[:limit]
            return ProviderFetchResult(
                items=selected,
                status=SourceStatus(
                    source=self.name,
                    ok=True,
                    enabled=True,
                    cache_hit=cache_hit,
                    item_count=len(selected),
                    fetched_at=fetched_at,
                ),
                source_urls=[url],
            )

        feed_uri = self._resolve_feed_uri(category)
        fetch_limit = min(100, max(30, limit * max(1, int(pages))))
        url = f"{_BSKY_API_BASE}/app.bsky.feed.getFeed?feed={quote_plus(feed_uri)}&limit={fetch_limit}"
        data, cache_hit, fetched_at = await self.fetcher.fetch_json(
            url,
            ttl_sec=_BSKY_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        entries = data.get("feed", []) if isinstance(data, dict) else []
        items = []
        seen_ids: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            post = entry.get("post")
            item = _parse_bsky_post(post) if isinstance(post, dict) else None
            if item and item.id not in seen_ids and item.signal_score >= threshold:
                seen_ids.add(item.id)
                items.append(item)

        if (sort_by or "score").strip().lower() == "date":
            items.sort(key=lambda it: (it.published_at or "", it.signal_score), reverse=True)
        else:
            items.sort(key=lambda it: (-it.signal_score, -int(it.metrics.get("likes", 0))))

        selected = items[:limit]
        return ProviderFetchResult(
            items=selected,
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=cache_hit,
                item_count=len(selected),
                fetched_at=fetched_at,
            ),
            source_urls=[url],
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
        clean_query = (query or "").strip()
        if not clean_query:
            raise RadarError("invalid_argument", "query must not be empty", source=self.name)
        limit = max(1, min(100, int(limit)))
        threshold = max(0.0, float(min_score))

        fetch_limit = min(100, max(25, limit))
        url = f"{_BSKY_API_BASE}/app.bsky.feed.searchPosts?q={quote_plus(clean_query)}&sort=top&limit={fetch_limit}"
        try:
            data, cache_hit, fetched_at = await self.fetcher.fetch_json(
                url,
                ttl_sec=_BSKY_TTL,
                force_refresh=force_refresh,
                source=self.name,
            )
        except RadarError as exc:
            return ProviderFetchResult(
                items=[],
                status=SourceStatus(
                    source=self.name,
                    ok=False,
                    enabled=True,
                    item_count=0,
                    fetched_at=time.time(),
                    error=exc.to_dict(),
                    warning=f"Bluesky search endpoint unavailable ({exc.code}): {exc.message}",
                ),
                source_urls=[url],
            )

        posts = data.get("posts", []) if isinstance(data, dict) else []
        items: list[SignalItem] = []
        for post in posts:
            item = _parse_bsky_post(post)
            if item and item.signal_score >= threshold:
                items.append(item)

        items.sort(key=lambda it: (-it.signal_score, -int(it.metrics.get("likes", 0))))
        selected = items[:limit]
        return ProviderFetchResult(
            items=selected,
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=cache_hit,
                item_count=len(selected),
                fetched_at=fetched_at,
            ),
            source_urls=[url],
        )

    async def get_author(
        self,
        *,
        handle: str,
        min_score: float = 0,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], ProviderFetchResult]:
        actor = (handle or "").strip().lstrip("@")
        if not actor:
            raise RadarError("invalid_argument", "Bluesky handle must not be empty", source=self.name)
        limit = max(1, min(100, int(limit)))
        threshold = max(0.0, float(min_score))

        fetch_limit = min(100, max(20, limit))
        url = f"{_BSKY_API_BASE}/app.bsky.feed.getAuthorFeed?actor={quote_plus(actor)}&limit={fetch_limit}"
        data, cache_hit, fetched_at = await self.fetcher.fetch_json(
            url,
            ttl_sec=_BSKY_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )

        entries = data.get("feed", []) if isinstance(data, dict) else []
        profile: dict[str, Any] = {
            "handle": f"@{actor}",
            "name": actor,
            "url": f"https://bsky.app/profile/{actor}",
        }
        items: list[SignalItem] = []
        seen_ids: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            post = entry.get("post")
            if not isinstance(post, dict):
                continue
            author_obj = post.get("author") or {}
            if isinstance(author_obj, dict) and author_obj.get("handle") and profile["name"] == actor:
                p_handle = str(author_obj.get("handle"))
                profile["handle"] = f"@{p_handle}"
                profile["name"] = str(author_obj.get("displayName") or p_handle)
                profile["did"] = str(author_obj.get("did") or "")
                profile["url"] = f"https://bsky.app/profile/{p_handle}"
            item = _parse_bsky_post(post)
            if item and item.id not in seen_ids and item.signal_score >= threshold:
                seen_ids.add(item.id)
                items.append(item)

        items.sort(key=lambda it: (it.published_at or "", it.signal_score), reverse=True)
        selected = items[:limit]
        return (
            profile,
            ProviderFetchResult(
                items=selected,
                status=SourceStatus(
                    source=self.name,
                    ok=True,
                    enabled=True,
                    cache_hit=cache_hit,
                    item_count=len(selected),
                    fetched_at=fetched_at,
                ),
                source_urls=[url],
            ),
        )

    def can_read(self, url_or_id: str) -> bool:
        if not isinstance(url_or_id, str):
            return False
        raw = url_or_id.strip()
        if _AT_POST_RE.match(raw):
            return True
        parsed = urlparse(raw)
        if is_exact_host((parsed.hostname or "").lower(), _BSKY_HOSTS):
            return bool(_BSKY_WEB_POST_RE.match(parsed.path or ""))
        return False

    async def _resolve_to_at_uri(self, url_or_id: str, force_refresh: bool) -> str:
        raw = url_or_id.strip()
        if _AT_POST_RE.match(raw):
            return raw
        parsed = urlparse(raw)
        if is_exact_host((parsed.hostname or "").lower(), _BSKY_HOSTS):
            match = _BSKY_WEB_POST_RE.match(parsed.path or "")
            if match:
                actor, rkey = match.group(1), match.group(2)
                if not actor.startswith("did:"):
                    resolve_url = f"{_BSKY_API_BASE}/com.atproto.identity.resolveHandle?handle={quote_plus(actor)}"
                    try:
                        rdata, _, _ = await self.fetcher.fetch_json(
                            resolve_url,
                            ttl_sec=_BSKY_THREAD_TTL,
                            force_refresh=force_refresh,
                            source=self.name,
                        )
                        if isinstance(rdata, dict) and rdata.get("did"):
                            actor = str(rdata["did"])
                    except Exception:
                        pass
                return f"at://{actor}/app.bsky.feed.post/{rkey}"
        raise RadarError(
            "invalid_argument",
            f"Invalid Bluesky post URL or AT URI: {url_or_id!r}",
            source=self.name,
        )

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        max_chars = int(max_chars)
        if max_chars <= 0:
            raise RadarError("invalid_argument", "max_chars must be > 0", source=self.name)

        at_uri = await self._resolve_to_at_uri(url_or_id, force_refresh=force_refresh)
        url = f"{_BSKY_API_BASE}/app.bsky.feed.getPostThread?uri={quote_plus(at_uri)}&depth=2"
        data, cache_hit, fetched_at = await self.fetcher.fetch_json(
            url,
            ttl_sec=_BSKY_THREAD_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        thread = data.get("thread") if isinstance(data, dict) else None
        post = thread.get("post") if isinstance(thread, dict) else None
        if not isinstance(post, dict):
            raise RadarError("parse_error", "Could not parse Bluesky post thread", source=self.name, url=url)

        author_obj = post.get("author") or {}
        handle = str(author_obj.get("handle") or "") if isinstance(author_obj, dict) else ""
        display_name = str(author_obj.get("displayName") or "") if isinstance(author_obj, dict) else ""
        record = post.get("record") or {}
        body = str(record.get("text") or "").strip() if isinstance(record, dict) else ""
        web_url = _at_uri_to_web_url(str(post.get("uri") or at_uri), handle) or url_or_id
        ext_url, ext_title = _extract_bsky_external_url(post)

        likes = int(post.get("likeCount") or 0)
        reposts = int(post.get("repostCount") or 0)
        reply_count = int(post.get("replyCount") or 0)
        first_line = _ws(body.splitlines()[0]) if body else ext_title
        title = (first_line[:120].rstrip() + "...") if len(first_line) > 120 else (first_line or f"Post by @{handle}")

        sections: list[str] = [
            f"**{display_name or handle}** (@{handle})" if handle else f"**{display_name or 'Bluesky Post'}**",
            body,
        ]
        if ext_url:
            sections.append(f"Linked: [{ext_title or ext_url}]({ext_url})")

        comments: list[dict[str, Any]] = []
        if include_comments and isinstance(thread, dict):
            comments = _flatten_bsky_replies(thread.get("replies"), max_replies=25)
            if comments:
                sections.append("## Replies")
                for c in comments:
                    indent = "  " * int(c.get("depth", 0))
                    sections.append(f"{indent}- **{c['author']}**: {c['text']}")

        markdown = "\n\n".join(s for s in sections if s).strip()
        markdown, truncated = truncate_markdown(markdown, max_chars)

        detail = SignalDetail(
            id=f"bsky:{post.get('uri') or at_uri}",
            source=self.name,
            title=title,
            url=web_url,
            author=f"@{handle}" if handle else display_name,
            published_at=(record.get("createdAt") if isinstance(record, dict) else None) or post.get("indexedAt"),
            content_type="thread",
            tags=[],
            metrics={"likes": likes, "reposts": reposts, "replies": reply_count},
            markdown=markdown,
            truncated=truncated,
            media_urls=[],
            comments=comments,
        )
        return (
            detail,
            SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=cache_hit,
                item_count=1,
                fetched_at=fetched_at,
            ),
        )


def _sum_mastodon_history(history: Any) -> tuple[int, int]:
    total_uses = 0
    total_accounts = 0
    if isinstance(history, list):
        for entry in history:
            if not isinstance(entry, dict):
                continue
            try:
                total_uses += int(entry.get("uses") or 0)
            except (ValueError, TypeError):
                pass
            try:
                total_accounts += int(entry.get("accounts") or 0)
            except (ValueError, TypeError):
                pass
    return total_uses, total_accounts


class MastodonProvider(BaseProvider):
    """Fetch trending links, statuses, and hashtags across Mastodon/Fediverse instances."""

    name = "mastodon"
    display_name = "Mastodon / Fediverse"
    category = "social"

    def __init__(self, config: ConfigManager, fetcher: HttpFetcher) -> None:
        self.config = config
        self.fetcher = fetcher

    def _parse_targets(self, category: str | None) -> tuple[list[str], str]:
        default_instances = self.config.get().get("mastodon_instances") or [
            "sigmoid.social",
            "hachyderm.io",
        ]
        instances = [str(inst).strip().lower() for inst in default_instances if str(inst).strip()]
        cat = (category or "").strip().lower()
        if not cat or cat in ("all", "links"):
            return instances, "links"
        if cat in ("statuses", "tags"):
            return instances, cat

        if ":" in cat:
            inst_part, kind_part = cat.split(":", 1)
            inst_part = inst_part.strip()
            kind_part = kind_part.strip() or "links"
        else:
            inst_part, kind_part = cat, "links"

        if not _INSTANCE_RE.fullmatch(inst_part):
            raise RadarError(
                "invalid_argument",
                f"Invalid Mastodon target/instance {category!r}",
                source=self.name,
            )
        if kind_part not in ("links", "statuses", "tags"):
            raise RadarError(
                "invalid_argument",
                f"Invalid Mastodon trend kind {kind_part!r}. Must be one of: links, statuses, tags.",
                source=self.name,
            )
        return [inst_part], kind_part

    async def _fetch_instance(
        self,
        instance: str,
        kind: str,
        *,
        force_refresh: bool,
    ) -> tuple[list[SignalItem], str, bool, float]:
        url = f"https://{instance}/api/v1/trends/{kind}?limit=20"
        data, cache_hit, fetched_at = await self.fetcher.fetch_json(
            url,
            ttl_sec=_MASTODON_TTL,
            force_refresh=force_refresh,
            headers={
                "User-Agent": "intel-radar/2.0 (+personal-mcp-aggregator)",
                "Accept": "application/json",
            },
            source=self.name,
        )
        entries = data if isinstance(data, list) else []
        items: list[SignalItem] = []

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if kind == "links":
                ext_url = str(entry.get("url") or "").strip()
                title = _ws(entry.get("title"))
                if not ext_url or not title:
                    continue
                uses, accounts = _sum_mastodon_history(entry.get("history"))
                score = normalize_signal_score(accounts + uses, _MASTODON_LINK_SCALE)
                items.append(
                    SignalItem(
                        id=f"mastodon:{instance}:link:{canonicalize_url(ext_url)}",
                        source=self.name,
                        title=title,
                        url=ext_url,
                        canonical_url=canonicalize_url(ext_url),
                        discussion_url=f"https://{instance}",
                        author=str(entry.get("author_name") or entry.get("provider_name") or instance),
                        summary=_ws(entry.get("description")),
                        published_at=entry.get("published_at"),
                        content_type="article",
                        tags=[instance, "links"],
                        metrics={"uses": uses, "accounts": accounts, "instance": instance},
                        signal_score=score,
                        consensus_count=1,
                        matched_sources=[self.name],
                        extra={"instance": instance, "provider_name": entry.get("provider_name") or ""},
                    )
                )
            elif kind == "statuses":
                status_id = str(entry.get("id") or "").strip()
                status_url = str(entry.get("url") or entry.get("uri") or "").strip()
                if not status_url:
                    continue
                raw_content = str(entry.get("content") or "")
                md_text, _, _ = html_to_markdown(raw_content, max_chars=800)
                first_line = _ws(md_text.splitlines()[0]) if md_text else ""
                title = (first_line[:140].rstrip() + "...") if len(first_line) > 140 else (first_line or f"Status {status_id}")
                acct_obj = entry.get("account") or {}
                acct = str(acct_obj.get("acct") or "") if isinstance(acct_obj, dict) else ""
                favs = int(entry.get("favourites_count") or 0)
                reblogs = int(entry.get("reblogs_count") or 0)
                replies = int(entry.get("replies_count") or 0)
                score = normalize_signal_score(favs + 2 * reblogs, _MASTODON_STATUS_SCALE)
                items.append(
                    SignalItem(
                        id=f"mastodon:{instance}:status:{status_id or status_url}",
                        source=self.name,
                        title=title,
                        url=status_url,
                        canonical_url=canonicalize_url(status_url),
                        discussion_url=status_url,
                        author=f"@{acct}" if acct else instance,
                        summary=_ws(md_text),
                        published_at=entry.get("created_at"),
                        content_type="post",
                        tags=[instance, "statuses"],
                        metrics={"favourites": favs, "reblogs": reblogs, "replies": replies, "instance": instance},
                        signal_score=score,
                        consensus_count=1,
                        matched_sources=[self.name],
                        extra={"instance": instance},
                    )
                )
            elif kind == "tags":
                tag_name = _ws(entry.get("name"))
                if not tag_name:
                    continue
                tag_url = str(entry.get("url") or f"https://{instance}/tags/{quote(tag_name, safe='')}")
                uses, accounts = _sum_mastodon_history(entry.get("history"))
                score = normalize_signal_score(accounts + uses, _MASTODON_TAG_SCALE)
                items.append(
                    SignalItem(
                        id=f"mastodon:{instance}:tag:{tag_name.lower()}",
                        source=self.name,
                        title=f"#{tag_name}",
                        url=tag_url,
                        canonical_url=canonicalize_url(tag_url),
                        discussion_url=tag_url,
                        author=instance,
                        summary=f"Trending hashtag on {instance} ({uses} uses, {accounts} accounts)",
                        published_at=None,
                        content_type="trend",
                        tags=[instance, "tags", tag_name.lower()],
                        metrics={"uses": uses, "accounts": accounts, "instance": instance},
                        signal_score=score,
                        consensus_count=1,
                        matched_sources=[self.name],
                        extra={"instance": instance},
                    )
                )

        return items, url, cache_hit, fetched_at

    async def fetch_feed(
        self,
        *,
        category: str | None = None,
        content_type: str = "all",
        timeframe: str = "daily",
        min_score: float = 0,
        pages: int = 1,
        limit: int = 15,
        sort_by: str = "score",
        force_refresh: bool = False,
    ) -> ProviderFetchResult:
        del content_type, timeframe, pages
        limit = max(1, min(100, int(limit)))
        threshold = max(0.0, float(min_score))
        instances, kind = self._parse_targets(category)

        results = await asyncio.gather(
            *(
                self._fetch_instance(inst, kind, force_refresh=force_refresh)
                for inst in instances
            ),
            return_exceptions=True,
        )

        items: list[SignalItem] = []
        seen_urls: set[str] = set()
        source_urls: list[str] = []
        warnings: list[str] = []
        first_error: dict[str, Any] | None = None
        any_ok = False
        all_cache_hit = True
        latest_fetched_at = 0.0

        for inst, res in zip(instances, results):
            if isinstance(res, Exception):
                err_dict = (
                    res.to_dict()
                    if isinstance(res, RadarError)
                    else {"code": "network_error", "message": str(res), "source": self.name}
                )
                if first_error is None:
                    first_error = err_dict
                warnings.append(f"{inst} ({kind}) failed: {err_dict.get('message', res)}")
                continue

            inst_items, inst_url, hit, fetched_at = res
            any_ok = True
            source_urls.append(inst_url)
            all_cache_hit = all_cache_hit and hit
            latest_fetched_at = max(latest_fetched_at, fetched_at)

            for item in inst_items:
                if item.signal_score < threshold:
                    continue
                if item.canonical_url in seen_urls:
                    continue
                seen_urls.add(item.canonical_url)
                items.append(item)

        if (sort_by or "score").strip().lower() == "date":
            items.sort(key=lambda it: (it.published_at or "", it.signal_score), reverse=True)
        else:
            items.sort(key=lambda it: (-it.signal_score, -int(it.metrics.get("accounts", 0))))

        selected = items[:limit]
        warning_text = " | ".join(warnings) if warnings else None
        return ProviderFetchResult(
            items=selected,
            status=SourceStatus(
                source=self.name,
                ok=any_ok,
                enabled=True,
                cache_hit=all_cache_hit if any_ok else False,
                item_count=len(selected),
                fetched_at=latest_fetched_at or time.time(),
                error=None if any_ok else first_error,
                warning=warning_text,
            ),
            source_urls=source_urls,
        )
