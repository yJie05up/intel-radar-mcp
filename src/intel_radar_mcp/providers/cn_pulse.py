"""Chinese tech & hot-list providers: V2EX, Sspai (少数派), and NewsNow."""

from __future__ import annotations

import asyncio
import html as html_lib
import os
import re
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, unquote, urlsplit, urlunsplit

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

_V2EX_HOT_URL = "https://www.v2ex.com/api/topics/hot.json"
_V2EX_NODE_URL = "https://www.v2ex.com/api/topics/show.json?node_name="
_V2EX_TOPIC_URL = "https://www.v2ex.com/api/topics/show.json?id="
_V2EX_REPLIES_URL = "https://www.v2ex.com/api/replies/show.json?topic_id="
_SSPAI_FEED_URL = "https://sspai.com/feed"

_V2EX_PATH_RE = re.compile(r"^/t/(\d+)(?:/|$)")
_V2EX_PREFIX_RE = re.compile(r"^v2ex:(\d+)$", re.IGNORECASE)
_DIGITS_RE = re.compile(r"^\d+$")
_BOARD_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_DEFAULT_NEWSNOW_BOARDS = [
    "wallstreetcn-hot",
    "cls-hot",
    "zhihu",
    "v2ex",
    "sspai",
    "bilibili-hot-search",
    "weibo",
]


def _strip_url_userinfo(url: str) -> str:
    """Return URL with any embedded userinfo (user:pass@) removed."""
    if not url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return re.sub(r"(https?://)[^/@\s]+@", r"\1", url, flags=re.IGNORECASE)
    if not parts.hostname:
        return re.sub(r"(https?://)[^/@\s]+@", r"\1", url, flags=re.IGNORECASE)
    host = parts.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    default_port = (parts.scheme.lower() == "http" and port == 80) or (
        parts.scheme.lower() == "https" and port == 443
    )
    netloc = f"{host}:{port}" if (port is not None and not default_port) else host
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _redact_url_creds(text: str, raw_url: str, safe_url: str) -> str:
    """Redact embedded userinfo and raw URL occurrences from error/warning text."""
    out = text or ""
    if raw_url and raw_url != safe_url:
        out = out.replace(raw_url, safe_url)
        try:
            parts = urlsplit(raw_url)
            secrets: list[str] = []
            for item in (parts.password, parts.username):
                if not item:
                    continue
                secrets.append(item)
                secrets.append(unquote(item))
            for secret in sorted({s for s in secrets if len(s) >= 4}, key=len, reverse=True):
                if secret in out:
                    out = out.replace(secret, "[REDACTED]")
        except ValueError:
            pass
    return re.sub(r"(https?://)[^/@\s]+@", r"\1[REDACTED]@", out, flags=re.IGNORECASE)


def _unix_to_iso(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.isdigit():
            value = int(text)
        else:
            return text
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")
        except (OSError, OverflowError, ValueError):
            return None
    return None


def _clean_text(raw: str, max_len: int = 400) -> str:
    if not raw:
        return ""
    text = raw
    if "<" in raw and ">" in raw:
        try:
            text = lxml_html.fromstring(raw).text_content()
        except Exception:
            text = re.sub(r"<[^>]+>", " ", raw)
    text = html_lib.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if max_len > 0 and len(text) > max_len:
        return text[: max(1, max_len - 1)].rstrip() + "…"
    return text


def _rank_score(index: int, total: int, high: float, low: float) -> float:
    if total <= 1:
        return round(high, 1)
    ratio = min(1.0, max(0.0, index / float(total - 1)))
    return round(high - (high - low) * ratio, 1)


def _sort_and_slice(
    items: list[SignalItem],
    *,
    content_type: str = "all",
    min_score: float = 0,
    sort_by: str = "score",
    limit: int = 15,
) -> list[SignalItem]:
    ctype = (content_type or "all").strip().lower()
    filtered = [
        it
        for it in items
        if (ctype in ("", "all") or it.content_type.lower() == ctype)
        and it.signal_score >= min_score
    ]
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


def _extract_v2ex_topic_id(url_or_id: str) -> str | None:
    raw = (url_or_id or "").strip()
    if not raw:
        return None
    m = _V2EX_PREFIX_RE.match(raw)
    if m:
        return m.group(1)
    if _DIGITS_RE.match(raw):
        return raw
    parts = urlsplit(raw)
    if parts.scheme in ("http", "https") and parts.hostname and is_exact_host(parts.hostname, ("v2ex.com",)):
        pm = _V2EX_PATH_RE.match(parts.path)
        if pm:
            return pm.group(1)
    return None


class V2EXProvider(BaseProvider):
    """V2EX hot topics, node feeds, and topic/reply reader."""

    name = "v2ex"
    display_name = "V2EX"
    category = "cn"
    supports_search = False
    supports_author = False
    supports_read = True
    requires_auth = False

    _FEED_TTL = 900
    _READ_TTL = 1800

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
        del timeframe, pages
        cat = (category or "").strip()
        if cat and cat.lower() not in ("all", "hot"):
            url = f"{_V2EX_NODE_URL}{quote(cat, safe='')}"
        else:
            url = _V2EX_HOT_URL

        data, cache_hit, fetched_at = await self.fetcher.fetch_json(
            url,
            ttl_sec=self._FEED_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        if not isinstance(data, list):
            raise RadarError(
                "parse_error",
                "Unexpected V2EX API payload (expected JSON list).",
                source=self.name,
                url=url,
            )

        items: list[SignalItem] = []
        for row in data:
            if not isinstance(row, dict):
                continue
            tid = row.get("id")
            if tid is None:
                continue
            topic_url = str(row.get("url") or f"https://www.v2ex.com/t/{tid}").strip()
            title = str(row.get("title") or topic_url).strip()
            member = row.get("member") if isinstance(row.get("member"), dict) else {}
            author = str(member.get("username") or "").strip()
            node = row.get("node") if isinstance(row.get("node"), dict) else {}
            node_name = str(node.get("name") or "").strip()
            node_title = str(node.get("title") or node_name).strip()
            try:
                replies = int(row.get("replies") or 0)
            except (TypeError, ValueError):
                replies = 0
            summary = _clean_text(str(row.get("content") or ""))
            tags = ["v2ex"]
            if node_name:
                tags.append(node_name)

            items.append(
                SignalItem(
                    id=f"v2ex:{tid}",
                    source=self.name,
                    title=title,
                    url=topic_url,
                    canonical_url=canonicalize_url(topic_url),
                    discussion_url=topic_url,
                    author=author,
                    summary=summary,
                    published_at=_unix_to_iso(row.get("created")),
                    content_type="discussion",
                    tags=tags,
                    metrics={"replies": replies},
                    signal_score=normalize_signal_score(float(replies), 150),
                    consensus_count=1,
                    matched_sources=[self.name],
                    extra={"node": node_name, "node_title": node_title},
                )
            )

        ordered = _sort_and_slice(
            items,
            content_type=content_type,
            min_score=min_score,
            sort_by=sort_by,
            limit=limit,
        )
        return ProviderFetchResult(
            items=ordered,
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=cache_hit,
                item_count=len(ordered),
                fetched_at=fetched_at,
            ),
            source_urls=[url],
        )

    def can_read(self, url_or_id: str) -> bool:
        raw = (url_or_id or "").strip()
        if _V2EX_PREFIX_RE.match(raw):
            return True
        parts = urlsplit(raw)
        if parts.scheme in ("http", "https") and parts.hostname and is_exact_host(parts.hostname, ("v2ex.com",)):
            return bool(_V2EX_PATH_RE.match(parts.path))
        return False

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        tid = _extract_v2ex_topic_id(url_or_id)
        if not tid:
            raise RadarError(
                "invalid_argument",
                f"Invalid V2EX topic URL or ID: '{url_or_id}'.",
                source=self.name,
            )

        topic_url = f"{_V2EX_TOPIC_URL}{tid}"
        data, cache_hit, fetched_at = await self.fetcher.fetch_json(
            topic_url,
            ttl_sec=self._READ_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        if not isinstance(data, list) or not data or not isinstance(data[0], dict):
            raise RadarError(
                "not_found",
                f"V2EX topic {tid} not found.",
                source=self.name,
                status_code=404,
                url=topic_url,
            )

        topic = data[0]
        web_url = str(topic.get("url") or f"https://www.v2ex.com/t/{tid}").strip()
        title = str(topic.get("title") or web_url).strip()
        member = topic.get("member") if isinstance(topic.get("member"), dict) else {}
        author = str(member.get("username") or "").strip()
        node = topic.get("node") if isinstance(topic.get("node"), dict) else {}
        node_name = str(node.get("name") or "").strip()
        published_at = _unix_to_iso(topic.get("created"))
        try:
            reply_count = int(topic.get("replies") or 0)
        except (TypeError, ValueError):
            reply_count = 0

        body_text = str(topic.get("content") or "").strip()
        if not body_text and topic.get("content_rendered"):
            body_text, _, _ = html_to_markdown(
                str(topic["content_rendered"]),
                base_url=web_url,
                max_chars=max_chars,
            )

        comments: list[dict[str, Any]] = []
        warning: str | None = None
        if include_comments:
            replies_url = f"{_V2EX_REPLIES_URL}{tid}"
            try:
                rdata, _, _ = await self.fetcher.fetch_json(
                    replies_url,
                    ttl_sec=self._READ_TTL,
                    force_refresh=force_refresh,
                    source=self.name,
                )
                if isinstance(rdata, list):
                    for rep in rdata[:30]:
                        if not isinstance(rep, dict):
                            continue
                        rmem = rep.get("member") if isinstance(rep.get("member"), dict) else {}
                        rtext = str(rep.get("content") or "").strip()
                        if not rtext and rep.get("content_rendered"):
                            rtext = _clean_text(str(rep["content_rendered"]), max_len=1200)
                        if not rtext:
                            continue
                        comments.append(
                            {
                                "author": str(rmem.get("username") or "").strip(),
                                "published_at": _unix_to_iso(rep.get("created")),
                                "text": rtext,
                            }
                        )
            except Exception as exc:
                warning = f"Failed to fetch V2EX replies: {exc}"

        sections = [f"# {title}", "", f"- **URL**: {web_url}"]
        if author:
            sections.append(f"- **Author**: {author}")
        if node_name:
            sections.append(f"- **Node**: {node_name}")
        if published_at:
            sections.append(f"- **Published**: {published_at}")
        sections.append(f"- **Replies**: {reply_count}")
        sections.append("")
        sections.append(body_text or "*No topic body.*")

        if comments:
            sections.append("")
            sections.append(f"## Replies ({len(comments)} shown)")
            for c in comments:
                c_author = c["author"] or "anonymous"
                sections.append(f"- **{c_author}**: {c['text']}")

        markdown, truncated = truncate_markdown("\n".join(sections).strip(), max_chars)
        tags = ["v2ex"] + ([node_name] if node_name else [])
        detail = SignalDetail(
            id=f"v2ex:{tid}",
            source=self.name,
            title=title,
            url=web_url,
            author=author,
            published_at=published_at,
            content_type="discussion",
            tags=tags,
            metrics={"replies": reply_count},
            markdown=markdown,
            truncated=truncated,
            media_urls=[],
            comments=comments,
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


class SspaiProvider(BaseProvider):
    """少数派 (sspai) editorial feed."""

    name = "sspai"
    display_name = "少数派 (sspai)"
    category = "cn"
    supports_search = False
    supports_author = False
    supports_read = False
    requires_auth = False

    _FEED_TTL = 1800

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
            _SSPAI_FEED_URL,
            ttl_sec=self._FEED_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        raw_items = parse_rss_or_atom(
            xml_text,
            source=self.name,
            default_author="少数派",
            default_tags=["sspai"],
        )
        total = len(raw_items)
        items: list[SignalItem] = []
        for idx, item in enumerate(raw_items):
            item.source = self.name
            item.content_type = "article"
            item.summary = _clean_text(item.summary)
            item.extra.pop("content_html", None)
            if not item.canonical_url:
                item.canonical_url = canonicalize_url(item.url)
            item.signal_score = _rank_score(idx, total, high=65.0, low=30.0)
            item.tags = list(dict.fromkeys([*item.tags, "sspai"]))
            item.matched_sources = [self.name]
            items.append(item)

        ordered = _sort_and_slice(
            items,
            content_type=content_type,
            min_score=min_score,
            sort_by=sort_by,
            limit=limit,
        )
        return ProviderFetchResult(
            items=ordered,
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=cache_hit,
                item_count=len(ordered),
                fetched_at=fetched_at,
            ),
            source_urls=[_SSPAI_FEED_URL],
        )


class NewsNowProvider(BaseProvider):
    """NewsNow multi-board Chinese hot-list aggregator with strict per-board isolation."""

    name = "newsnow"
    display_name = "NewsNow 中文热榜"
    category = "cn"
    supports_search = False
    supports_author = False
    supports_read = False
    requires_auth = False

    _FEED_TTL = 900

    def __init__(self, config: ConfigManager, fetcher: HttpFetcher) -> None:
        self.config = config
        self.fetcher = fetcher

    def _base_url(self) -> str:
        raw = os.environ.get("NEWSNOW_BASE_URL", "https://newsnow.busiyi.world").strip().rstrip("/")
        try:
            parts = urlsplit(raw)
        except ValueError:
            parts = urlsplit("")
        if parts.scheme not in ("http", "https") or not parts.hostname:
            safe_raw = _redact_url_creds(raw, raw, _strip_url_userinfo(raw))
            raise RadarError(
                "invalid_argument",
                f"Invalid NEWSNOW_BASE_URL '{safe_raw}'. Must start with http:// or https://.",
                source=self.name,
            )
        return raw

    def _select_boards(self, category: str | None) -> list[str]:
        cat = (category or "").strip()
        if cat and cat.lower() != "all":
            boards = [b.strip() for b in cat.split(",") if b.strip()]
        else:
            raw_boards = self.config.get().get("newsnow_boards", _DEFAULT_NEWSNOW_BOARDS)
            boards = (
                [str(b).strip() for b in raw_boards if str(b).strip()]
                if isinstance(raw_boards, list)
                else list(_DEFAULT_NEWSNOW_BOARDS)
            )
        valid: list[str] = []
        for board in boards:
            if not _BOARD_RE.match(board):
                raise RadarError(
                    "invalid_argument",
                    f"Invalid NewsNow board ID '{board}'.",
                    source=self.name,
                )
            valid.append(board)
        return list(dict.fromkeys(valid))

    async def _fetch_board(
        self,
        base_url: str,
        board: str,
        *,
        force_refresh: bool,
    ) -> tuple[list[SignalItem], bool, float, str]:
        safe_base_url = _strip_url_userinfo(base_url)
        query_path = f"/api/s?id={quote(board, safe='')}"
        url = f"{base_url}{query_path}"
        safe_url = f"{safe_base_url}{query_path}"
        try:
            data, cache_hit, fetched_at = await self.fetcher.fetch_json(
                url,
                ttl_sec=self._FEED_TTL,
                force_refresh=force_refresh,
                source=self.name,
            )
        except RadarError as exc:
            raise RadarError(
                exc.code,
                _redact_url_creds(exc.message, base_url, safe_base_url),
                source=self.name,
                status_code=exc.status_code,
                url=_strip_url_userinfo(exc.url) if exc.url else safe_url,
            ) from exc
        if not isinstance(data, dict):
            raise RadarError(
                "parse_error",
                f"Unexpected NewsNow payload for board '{board}'.",
                source=self.name,
                url=safe_url,
            )
        status_str = str(data.get("status") or "").lower()
        if status_str == "error":
            raise RadarError(
                "http_error",
                f"NewsNow board '{board}' returned error status.",
                source=self.name,
                url=safe_url,
            )
        raw_items = data.get("items")
        if not isinstance(raw_items, list):
            raise RadarError(
                "parse_error",
                f"NewsNow board '{board}' missing items list.",
                source=self.name,
                url=safe_url,
            )

        total = len(raw_items)
        items: list[SignalItem] = []
        for idx, row in enumerate(raw_items):
            if not isinstance(row, dict):
                continue
            title = str(row.get("title") or "").strip()
            item_url = str(row.get("url") or row.get("mobileUrl") or "").strip()
            if not title or not item_url:
                continue
            rid = str(row.get("id") or idx)
            extra_obj = row.get("extra") if isinstance(row.get("extra"), dict) else {}
            hover = _clean_text(str(extra_obj.get("hover") or extra_obj.get("info") or ""))
            meta_extra: dict[str, Any] = {"board": board, "rank": idx + 1}
            if extra_obj.get("info"):
                meta_extra["info"] = str(extra_obj["info"])
            if extra_obj.get("diff") is not None:
                meta_extra["diff"] = extra_obj["diff"]

            items.append(
                SignalItem(
                    id=f"newsnow:{board}:{rid}",
                    source=self.name,
                    title=title,
                    url=item_url,
                    canonical_url=canonicalize_url(item_url),
                    author=board,
                    summary=hover,
                    published_at=_unix_to_iso(row.get("pubDate") or data.get("updatedTime")),
                    content_type="hot",
                    tags=["newsnow", board],
                    metrics={"rank": idx + 1},
                    signal_score=_rank_score(idx, total, high=70.0, low=25.0),
                    consensus_count=1,
                    matched_sources=[self.name],
                    extra=meta_extra,
                )
            )
        return items, cache_hit, fetched_at, safe_url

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
        base_url = self._base_url()
        safe_base_url = _strip_url_userinfo(base_url)
        boards = self._select_boards(category)
        if not boards:
            return ProviderFetchResult(
                items=[],
                status=SourceStatus(
                    source=self.name,
                    ok=True,
                    enabled=True,
                    item_count=0,
                    fetched_at=time.time(),
                    warning="No newsnow_boards configured in subscriptions.json.",
                ),
            )

        tasks = [
            self._fetch_board(base_url, board, force_refresh=force_refresh)
            for board in boards
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        all_items: list[SignalItem] = []
        source_urls: list[str] = []
        warnings: list[str] = []
        cache_hits: list[bool] = []
        latest_fetched = 0.0
        first_error: dict[str, Any] | None = None

        for board, res in zip(boards, results):
            safe_board_url = f"{safe_base_url}/api/s?id={quote(board, safe='')}"
            source_urls.append(safe_board_url)
            if isinstance(res, BaseException):
                if isinstance(res, RadarError):
                    err = RadarError(
                        res.code,
                        _redact_url_creds(res.message, base_url, safe_base_url),
                        source=res.source or self.name,
                        status_code=res.status_code,
                        url=_strip_url_userinfo(res.url) if res.url else safe_board_url,
                    ).to_dict()
                else:
                    msg = _redact_url_creds(f"{type(res).__name__}: {res}", base_url, safe_base_url)
                    err = RadarError("internal_error", msg, source=self.name, url=safe_board_url).to_dict()
                if first_error is None:
                    first_error = err
                warnings.append(f"{board}: {err.get('message', '')}")
                continue
            b_items, hit, fetched_at, _ = res
            all_items.extend(b_items)
            cache_hits.append(hit)
            latest_fetched = max(latest_fetched, fetched_at)

        if not all_items and warnings and len(warnings) == len(boards):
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

        ordered = _sort_and_slice(
            all_items,
            content_type=content_type,
            min_score=min_score,
            sort_by=sort_by,
            limit=limit,
        )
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
