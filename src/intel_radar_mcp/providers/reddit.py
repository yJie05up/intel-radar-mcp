"""Reddit OAuth2 provider (official client_credentials API only; never unauthenticated JSON/RSS)."""

from __future__ import annotations

import asyncio
import html as html_lib
import os
import re
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urlsplit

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

_TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
_OAUTH_BASE = "https://oauth.reddit.com"
_DEFAULT_USER_AGENT = "script:intel-radar:v2.0 (personal-use)"
_DEFAULT_SUBREDDITS = ["LocalLLaMA", "ClaudeAI", "MachineLearning"]

_SUBREDDIT_RE = re.compile(r"^[A-Za-z0-9_]{2,21}$")
_POST_ID_RE = re.compile(r"^[A-Za-z0-9]{4,12}$")
_COMMENTS_PATH_RE = re.compile(r"/comments/([A-Za-z0-9]{4,12})(?:/|$)")
_SUBREDDIT_PATH_RE = re.compile(r"/r/([A-Za-z0-9_]{2,21})(?:/|$)", re.IGNORECASE)
_REDDIT_HOSTS = ("reddit.com", "old.reddit.com", "www.reddit.com", "oauth.reddit.com")
_DISABLED_MSG = (
    "Set REDDIT_CLIENT_ID & REDDIT_CLIENT_SECRET (free OAuth2) or "
    "SOCQ_API_KEY (SocQ paid API) to enable Reddit."
)


def _redact_secrets(text: str, secrets: list[str]) -> str:
    out = text or ""
    for secret in sorted({s for s in secrets if s and len(s) >= 4}, key=len, reverse=True):
        if secret in out:
            out = out.replace(secret, "[REDACTED]")
    return out


def _unix_to_iso(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat().replace("+00:00", "Z")
        except (OSError, OverflowError, ValueError):
            return None
    return None


def _clean_subreddit(name: str) -> str:
    cleaned = (name or "").strip()
    if cleaned.lower().startswith("/r/"):
        cleaned = cleaned[3:]
    elif cleaned.lower().startswith("r/"):
        cleaned = cleaned[2:]
    return cleaned.strip("/")


def _extract_post_id(url_or_id: str) -> str | None:
    raw = (url_or_id or "").strip()
    if not raw:
        return None
    if raw.lower().startswith("reddit:"):
        cand = raw[7:].strip()
        return cand if _POST_ID_RE.match(cand) else None
    if _POST_ID_RE.match(raw):
        return raw
    parts = urlsplit(raw)
    if parts.scheme in ("http", "https") and parts.hostname and is_exact_host(parts.hostname, ("reddit.com",)):
        m = _COMMENTS_PATH_RE.search(parts.path)
        if m:
            return m.group(1)
    return None


def _time_param(timeframe: str) -> str:
    tf = (timeframe or "daily").strip().lower()
    if tf in ("daily", "day", "24h"):
        return "day"
    if tf in ("weekly", "week", "7d"):
        return "week"
    if tf in ("monthly", "month", "30d"):
        return "month"
    if tf in ("yearly", "year"):
        return "year"
    if tf == "all":
        return "all"
    return "day"


def _search_time_param(days: int) -> str:
    if days <= 1:
        return "day"
    if days <= 7:
        return "week"
    if days <= 31:
        return "month"
    if days <= 366:
        return "year"
    return "all"


def _sort_and_slice(
    items: list[SignalItem],
    *,
    min_score: float,
    sort_by: str,
    limit: int,
) -> list[SignalItem]:
    filtered = [it for it in items if it.signal_score >= min_score]
    key = (sort_by or "score").strip().lower()
    if key in ("date", "recent", "latest", "time", "published", "newest", "new"):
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


def _flatten_comments(children: list[Any], out: list[dict[str, Any]], max_count: int = 25) -> None:
    for node in children:
        if len(out) >= max_count:
            return
        if not isinstance(node, dict) or node.get("kind") != "t1":
            continue
        data = node.get("data")
        if not isinstance(data, dict):
            continue
        body = html_lib.unescape(str(data.get("body") or "")).strip()
        if not body or body in ("[deleted]", "[removed]"):
            continue
        author = str(data.get("author") or "").strip()
        try:
            score = int(data.get("score") or 0)
        except (TypeError, ValueError):
            score = 0
        out.append(
            {
                "author": author,
                "score": score,
                "published_at": _unix_to_iso(data.get("created_utc")),
                "text": body[:1000],
            }
        )
        replies = data.get("replies")
        if isinstance(replies, dict):
            sub_children = (replies.get("data") or {}).get("children")
            if isinstance(sub_children, list):
                _flatten_comments(sub_children, out, max_count=max_count)


def _safe_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(float(str(value).replace(",", "").strip()))
    except ValueError:
        return 0


def _first_line(text: str, max_len: int = 120) -> str:
    for line in (text or "").splitlines():
        cleaned = re.sub(r"\s+", " ", line).strip()
        if cleaned:
            return cleaned[:max_len] + ("…" if len(cleaned) > max_len else "")
    return ""


def _socq_credit_warning(task_meta: dict[str, Any], cache_hit: bool, ttl_sec: int) -> str | None:
    if cache_hit:
        return None
    credits = task_meta.get("credits_amount")
    if credits is None:
        return None
    hours = max(1, ttl_sec // 3600)
    return f"SocQ backend (credits used: {credits}; cached {hours}h)"


def _parse_socq_post(item: dict[str, Any], source_name: str, rank_idx: int = 0, total: int = 1) -> SignalItem | None:
    pid = str(item.get("id") or "").strip()
    url = str(item.get("url") or "").strip()
    if not pid and not url:
        return None
    if not pid:
        m = _COMMENTS_PATH_RE.search(url)
        pid = m.group(1) if m else url.rstrip("/").split("/")[-1][:16]
    raw_text = str(item.get("text") or "").strip()
    title = str(item.get("title") or "").strip() or _first_line(raw_text) or f"Reddit post {pid}"
    summary = re.sub(r"\s+", " ", raw_text).strip()
    if len(summary) > 400:
        summary = summary[:399].rstrip() + "…"
    author_obj = item.get("author")
    author = ""
    if isinstance(author_obj, dict):
        author = str(author_obj.get("username") or author_obj.get("name") or "").strip()
    elif isinstance(author_obj, str):
        author = author_obj.strip()
    raw_metrics = item.get("metrics") if isinstance(item.get("metrics"), dict) else {}
    likes = _safe_int(raw_metrics.get("likes_count"))
    comments = _safe_int(raw_metrics.get("comments_count"))
    metrics: dict[str, Any] = {}
    if raw_metrics.get("likes_count") is not None:
        metrics["score"] = likes
    if raw_metrics.get("comments_count") is not None:
        metrics["comments"] = comments
    weighted = max(0, likes) + 2 * max(0, comments)
    if weighted > 0:
        score = normalize_signal_score(float(weighted), 1000.0)
    else:
        span = max(1, total - 1)
        score = round(65.0 - (25.0 * rank_idx / span), 1)
    tags = ["reddit"]
    sub_m = _SUBREDDIT_PATH_RE.search(url)
    if sub_m:
        tags.append(f"r/{sub_m.group(1)}")
    return SignalItem(
        id=f"reddit:{pid}",
        source=source_name,
        title=title,
        url=url or f"https://www.reddit.com/comments/{pid}/",
        canonical_url=canonicalize_url(url) if url else f"https://reddit.com/comments/{pid}",
        discussion_url=url or None,
        author=author,
        summary=summary,
        published_at=str(item.get("published_at") or "").strip() or None,
        content_type="discussion",
        tags=tags,
        metrics=metrics,
        signal_score=score,
        consensus_count=1,
        matched_sources=[source_name],
        extra={"backend": "socq", "subreddit": sub_m.group(1) if sub_m else None},
    )


class RedditOAuthProvider(BaseProvider):
    """Dual-backend Reddit provider: free OAuth2 first, automatic SocQ fallback."""

    name = "reddit"
    display_name = "Reddit (OAuth2 / SocQ)"
    category = "social"
    supports_search = True
    supports_author = False
    supports_read = True
    requires_auth = True

    _FEED_TTL = 900
    _READ_TTL = 1800

    def __init__(
        self,
        config: ConfigManager,
        fetcher: HttpFetcher,
        socq: SocQClient | None = None,
    ) -> None:
        self.config = config
        self.fetcher = fetcher
        self.socq = socq if socq is not None else SocQClient(config, getattr(fetcher, "cache", None))
        self._token: str | None = None
        self._token_expires_at: float = 0.0
        self._token_lock = asyncio.Lock()

    def _credentials(self) -> tuple[str, str, str]:
        cid = os.environ.get("REDDIT_CLIENT_ID", "").strip()
        csec = os.environ.get("REDDIT_CLIENT_SECRET", "").strip()
        ua = os.environ.get("REDDIT_USER_AGENT", _DEFAULT_USER_AGENT).strip() or _DEFAULT_USER_AGENT
        return cid, csec, ua

    def _backend(self) -> str | None:
        cid, csec, _ = self._credentials()
        if cid and csec:
            return "oauth2"
        if self.socq.is_configured():
            return "socq"
        return None

    def is_enabled(self, config: ConfigManager) -> tuple[bool, str | None]:
        del config
        if self._backend() is not None:
            return True, None
        return False, _DISABLED_MSG

    def is_paid(self, config: ConfigManager) -> bool:
        del config
        return self._backend() == "socq"

    def describe(self, config: ConfigManager) -> dict[str, Any]:
        info = super().describe(config)
        info["backend"] = self._backend() or "disabled"
        return info

    def _require_enabled(self) -> tuple[str, str, str]:
        cid, csec, ua = self._credentials()
        if not cid or not csec:
            raise RadarError("disabled", _DISABLED_MSG, source=self.name)
        return cid, csec, ua

    async def _get_access_token(self, *, force_refresh: bool = False) -> tuple[str, str]:
        cid, csec, ua = self._require_enabled()
        secrets = [cid, csec]
        async with self._token_lock:
            now = time.monotonic()
            if not force_refresh and self._token and now < self._token_expires_at - 60.0:
                return self._token, ua

            try:
                payload = await self.fetcher.post_form_json(
                    _TOKEN_URL,
                    data={"grant_type": "client_credentials"},
                    auth=(cid, csec),
                    headers={"User-Agent": ua},
                    source=self.name,
                )
            except RadarError as exc:
                raise RadarError(
                    exc.code,
                    _redact_secrets(exc.message, secrets),
                    source=self.name,
                    status_code=exc.status_code,
                    url=_TOKEN_URL,
                ) from exc

            if not isinstance(payload, dict):
                raise RadarError(
                    "parse_error",
                    "Invalid JSON object from Reddit OAuth2 token endpoint.",
                    source=self.name,
                    url=_TOKEN_URL,
                )

            token = str(payload.get("access_token") or "").strip()
            if not token:
                raise RadarError(
                    "blocked",
                    "Reddit OAuth2 response did not contain an access_token.",
                    source=self.name,
                    url=_TOKEN_URL,
                )

            expires_in = payload.get("expires_in", 3600)
            try:
                ttl = max(60.0, float(expires_in))
            except (TypeError, ValueError):
                ttl = 3600.0
            self._token = token
            self._token_expires_at = time.monotonic() + ttl
            return token, ua

    async def _oauth_get_json(
        self,
        path_and_query: str,
        *,
        ttl_sec: int,
        force_refresh: bool = False,
    ) -> tuple[Any, bool, float, str]:
        if not path_and_query.startswith("/"):
            raise RadarError("invalid_argument", "Reddit OAuth path must start with '/'.", source=self.name)
        url = f"{_OAUTH_BASE}{path_and_query}"
        parts = urlsplit(url)
        if not parts.hostname or not is_exact_host(parts.hostname, ("oauth.reddit.com",)):
            raise RadarError("invalid_argument", "Refusing non-oauth.reddit.com host.", source=self.name)

        cid, csec, _ = self._require_enabled()
        token, ua = await self._get_access_token(force_refresh=False)
        secrets = [cid, csec, token]

        try:
            data, hit, fetched_at = await self.fetcher.fetch_json(
                url,
                ttl_sec=ttl_sec,
                force_refresh=force_refresh,
                headers={"Authorization": f"Bearer {token}", "User-Agent": ua},
                source=self.name,
            )
            return data, hit, fetched_at, url
        except RadarError as exc:
            if exc.status_code == 401:
                token, ua = await self._get_access_token(force_refresh=True)
                secrets.append(token)
                try:
                    data, hit, fetched_at = await self.fetcher.fetch_json(
                        url,
                        ttl_sec=ttl_sec,
                        force_refresh=True,
                        headers={"Authorization": f"Bearer {token}", "User-Agent": ua},
                        source=self.name,
                    )
                    return data, hit, fetched_at, url
                except RadarError as retry_exc:
                    raise RadarError(
                        retry_exc.code,
                        _redact_secrets(retry_exc.message, secrets),
                        source=self.name,
                        status_code=retry_exc.status_code,
                        url=retry_exc.url,
                    ) from retry_exc
            raise RadarError(
                exc.code,
                _redact_secrets(exc.message, secrets),
                source=self.name,
                status_code=exc.status_code,
                url=exc.url,
            ) from exc

    def _parse_listing(self, payload: Any) -> list[SignalItem]:
        if not isinstance(payload, dict):
            return []
        children = (payload.get("data") or {}).get("children")
        if not isinstance(children, list):
            return []
        items: list[SignalItem] = []
        for child in children:
            if not isinstance(child, dict) or child.get("kind") != "t3":
                continue
            d = child.get("data")
            if not isinstance(d, dict):
                continue
            pid = str(d.get("id") or "").strip()
            if not pid:
                continue
            title = html_lib.unescape(str(d.get("title") or "")).strip()
            subreddit = str(d.get("subreddit") or "").strip()
            permalink = str(d.get("permalink") or f"/comments/{pid}/").strip()
            discussion_url = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else permalink
            raw_url = html_lib.unescape(str(d.get("url") or "")).strip()
            is_self = bool(d.get("is_self"))
            if is_self or not raw_url or not urlsplit(raw_url).scheme.startswith("http"):
                url = discussion_url
            else:
                url = raw_url

            author = str(d.get("author") or "").strip()
            selftext = html_lib.unescape(str(d.get("selftext") or "")).strip()
            summary = re.sub(r"\s+", " ", selftext).strip()
            if len(summary) > 400:
                summary = summary[:399].rstrip() + "…"
            try:
                score_val = int(d.get("score") or 0)
            except (TypeError, ValueError):
                score_val = 0
            try:
                num_comments = int(d.get("num_comments") or 0)
            except (TypeError, ValueError):
                num_comments = 0
            upvote_ratio = d.get("upvote_ratio")
            metrics: dict[str, Any] = {
                "score": score_val,
                "comments": num_comments,
            }
            if isinstance(upvote_ratio, (int, float)) and not isinstance(upvote_ratio, bool):
                metrics["upvote_ratio"] = float(upvote_ratio)

            tags = ["reddit"]
            if subreddit:
                tags.append(f"r/{subreddit}")

            items.append(
                SignalItem(
                    id=f"reddit:{pid}",
                    source=self.name,
                    title=title or url,
                    url=url,
                    canonical_url=canonicalize_url(url),
                    discussion_url=discussion_url,
                    author=author,
                    summary=summary,
                    published_at=_unix_to_iso(d.get("created_utc")),
                    content_type="discussion" if is_self else "link",
                    tags=tags,
                    metrics=metrics,
                    signal_score=normalize_signal_score(float(max(0, score_val) + 2 * max(0, num_comments)), 1000),
                    consensus_count=1,
                    matched_sources=[self.name],
                    extra={"subreddit": subreddit, "is_self": is_self},
                )
            )
        return items

    def _select_subreddits(self, category: str | None) -> list[str]:
        cat = (category or "").strip()
        if cat and cat.lower() != "all":
            raw_list = [cat_part for cat_part in cat.split(",") if cat_part.strip()]
        else:
            cfg = self.config.get().get("reddit_subreddits", _DEFAULT_SUBREDDITS)
            raw_list = [str(s) for s in cfg] if isinstance(cfg, list) else list(_DEFAULT_SUBREDDITS)

        out: list[str] = []
        for entry in raw_list:
            sub = _clean_subreddit(entry)
            if not _SUBREDDIT_RE.match(sub):
                raise RadarError(
                    "invalid_argument",
                    f"Invalid subreddit name '{entry}'.",
                    source=self.name,
                )
            out.append(sub)
        return list(dict.fromkeys(out))

    async def _fetch_subreddit(
        self,
        sub: str,
        *,
        listing: str,
        t_param: str,
        per_sub_limit: int,
        force_refresh: bool,
    ) -> tuple[list[SignalItem], bool, float, str]:
        if listing == "hot":
            path = f"/r/{sub}/hot?limit={per_sub_limit}&raw_json=1"
        else:
            path = f"/r/{sub}/top?t={t_param}&limit={per_sub_limit}&raw_json=1"
        payload, hit, fetched_at, url = await self._oauth_get_json(
            path,
            ttl_sec=self._FEED_TTL,
            force_refresh=force_refresh,
        )
        return self._parse_listing(payload), hit, fetched_at, url

    async def _fetch_feed_socq(
        self,
        *,
        category: str | None,
        timeframe: str,
        min_score: float,
        limit: int,
        sort_by: str,
        force_refresh: bool,
    ) -> ProviderFetchResult:
        cat = (category or "").strip()
        cat_low = cat.lower()
        cap = self.socq.max_results_per_call()
        eff_limit = max(1, min(cap, int(limit) if limit > 0 else cap))
        ttl = self.socq.feed_ttl_sec()
        sort_low = (sort_by or "score").strip().lower()
        socq_sort = "new" if sort_low in ("date", "recent", "latest", "new") else ("hot" if sort_low in ("hot", "trending") else "top")
        tf_param = _time_param(timeframe)

        if cat_low == "trending":
            raw_items, task_meta, hit, fetched_at = await self.socq.run_task(
                "reddit/trending-searches",
                {},
                ttl_sec=ttl,
                force_refresh=force_refresh,
                source=self.name,
                limit=25,
            )
            total = len(raw_items)
            items: list[SignalItem] = []
            for idx, row in enumerate(raw_items):
                kw = str(row.get("keyword") or row.get("id") or "").strip()
                if not kw:
                    continue
                rank = _safe_int(row.get("rank")) or (idx + 1)
                url = str(row.get("url") or f"https://www.reddit.com/search/?q={quote(kw)}").strip()
                span = max(1, total - 1)
                score = round(80.0 - (40.0 * idx / span), 1)
                if score < min_score:
                    continue
                items.append(
                    SignalItem(
                        id=f"reddit:trend:{rank}:{kw[:24]}",
                        source=self.name,
                        title=kw,
                        url=url,
                        canonical_url=canonicalize_url(url),
                        discussion_url=url,
                        published_at=str(row.get("collected_at") or "").strip() or None,
                        content_type="trend",
                        tags=["reddit", "trending-searches"],
                        metrics={"rank": rank},
                        signal_score=score,
                        consensus_count=1,
                        matched_sources=[self.name],
                        extra={"backend": "socq", "resource": "trending-searches"},
                    )
                )
            items = items[:eff_limit]
            return ProviderFetchResult(
                items=items,
                status=SourceStatus(
                    source=self.name,
                    ok=True,
                    enabled=True,
                    cache_hit=hit,
                    item_count=len(items),
                    fetched_at=fetched_at,
                    warning=_socq_credit_warning(task_meta, hit, ttl),
                ),
                source_urls=["https://api.socq.ai/v1/reddit/trending-searches"],
            )

        if cat_low == "popular":
            payload = {
                "sort_by": socq_sort,
                "published_within": tf_param,
                "results_limit": eff_limit,
            }
            raw_items, task_meta, hit, fetched_at = await self.socq.run_task(
                "reddit/popular-feed",
                payload,
                ttl_sec=ttl,
                force_refresh=force_refresh,
                source=self.name,
                limit=eff_limit,
            )
            endpoint_url = "https://api.socq.ai/v1/reddit/popular-feed"
        else:
            subs = self._select_subreddits(category)
            if not subs:
                return ProviderFetchResult(
                    items=[],
                    status=SourceStatus(
                        source=self.name,
                        ok=True,
                        enabled=True,
                        item_count=0,
                        fetched_at=time.time(),
                        warning="No reddit_subreddits configured in subscriptions.json.",
                    ),
                )
            selected_subs = subs[:3]
            per_sub = max(3, min(20, eff_limit // len(selected_subs)))
            payload = {
                "urls": [f"https://www.reddit.com/r/{s}/" for s in selected_subs],
                "results_limit": per_sub,
                "sort_by": socq_sort,
            }
            raw_items, task_meta, hit, fetched_at = await self.socq.run_task(
                "reddit/subreddit-posts",
                payload,
                ttl_sec=ttl,
                force_refresh=force_refresh,
                source=self.name,
                limit=eff_limit,
            )
            endpoint_url = "https://api.socq.ai/v1/reddit/subreddit-posts"

        parsed_items: list[SignalItem] = []
        total = len(raw_items)
        for idx, row in enumerate(raw_items):
            mapped = _parse_socq_post(row, self.name, rank_idx=idx, total=total)
            if mapped is not None:
                parsed_items.append(mapped)
        ordered = _sort_and_slice(parsed_items, min_score=min_score, sort_by=sort_by, limit=eff_limit)
        return ProviderFetchResult(
            items=ordered,
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=hit,
                item_count=len(ordered),
                fetched_at=fetched_at,
                warning=_socq_credit_warning(task_meta, hit, ttl),
            ),
            source_urls=[endpoint_url],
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
        del pages
        backend = self._backend()
        if backend == "socq":
            return await self._fetch_feed_socq(
                category=category,
                timeframe=timeframe,
                min_score=min_score,
                limit=limit,
                sort_by=sort_by,
                force_refresh=force_refresh,
            )
        self._require_enabled()
        subs = self._select_subreddits(category)
        if not subs:
            return ProviderFetchResult(
                items=[],
                status=SourceStatus(
                    source=self.name,
                    ok=True,
                    enabled=True,
                    item_count=0,
                    fetched_at=time.time(),
                    warning="No reddit_subreddits configured in subscriptions.json.",
                ),
            )

        tf_lower = (timeframe or "daily").strip().lower()
        sort_lower = (sort_by or "score").strip().lower()
        listing = "hot" if tf_lower == "hot" or sort_lower in ("hot", "trending") else "top"
        t_param = _time_param(timeframe)
        per_sub_limit = max(10, min(50, limit if limit > 0 else 15))

        tasks = [
            self._fetch_subreddit(
                sub,
                listing=listing,
                t_param=t_param,
                per_sub_limit=per_sub_limit,
                force_refresh=force_refresh,
            )
            for sub in subs
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        all_items: list[SignalItem] = []
        source_urls: list[str] = []
        warnings: list[str] = []
        cache_hits: list[bool] = []
        latest_fetched = 0.0
        first_error: dict[str, Any] | None = None

        for sub, res in zip(subs, results):
            if isinstance(res, BaseException):
                err = (
                    res.to_dict()
                    if isinstance(res, RadarError)
                    else RadarError("internal_error", f"{type(res).__name__}: {res}", source=self.name).to_dict()
                )
                if first_error is None:
                    first_error = err
                warnings.append(f"r/{sub}: {err.get('message', res)}")
                continue
            sub_items, hit, fetched_at, url = res
            source_urls.append(url)
            all_items.extend(sub_items)
            cache_hits.append(hit)
            latest_fetched = max(latest_fetched, fetched_at)

        if not all_items and warnings and len(warnings) == len(subs):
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

        ctype = (content_type or "all").strip().lower()
        if ctype not in ("", "all"):
            all_items = [it for it in all_items if it.content_type.lower() == ctype]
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
        backend = self._backend()
        q = (query or "").strip()
        if not q:
            raise RadarError("invalid_argument", "Reddit search query cannot be empty.", source=self.name)
        if backend == "socq":
            cap = self.socq.max_results_per_call()
            eff_limit = max(1, min(cap, int(limit) if limit > 0 else cap))
            ttl = self.socq.search_ttl_sec()
            pub_window = _search_time_param(days)
            payload = {
                "query": q,
                "results_limit": eff_limit,
                "published_within": pub_window,
            }
            raw_items, task_meta, hit, fetched_at = await self.socq.run_task(
                "reddit/search",
                payload,
                ttl_sec=ttl,
                force_refresh=force_refresh,
                source=self.name,
                limit=eff_limit,
            )
            parsed: list[SignalItem] = []
            total = len(raw_items)
            for idx, row in enumerate(raw_items):
                mapped = _parse_socq_post(row, self.name, rank_idx=idx, total=total)
                if mapped is not None:
                    parsed.append(mapped)
            sub_filter = _clean_subreddit(topic).lower() if topic else ""
            if sub_filter:
                parsed = [it for it in parsed if (it.extra.get("subreddit") or "").lower() == sub_filter]
            ordered = _sort_and_slice(parsed, min_score=min_score, sort_by="score", limit=eff_limit)
            return ProviderFetchResult(
                items=ordered,
                status=SourceStatus(
                    source=self.name,
                    ok=True,
                    enabled=True,
                    cache_hit=hit,
                    item_count=len(ordered),
                    fetched_at=fetched_at,
                    warning=_socq_credit_warning(task_meta, hit, ttl),
                ),
                source_urls=["https://api.socq.ai/v1/reddit/search"],
            )

        self._require_enabled()

        t_param = _search_time_param(days)
        fetch_limit = max(15, min(50, limit if limit > 0 else 15))
        encoded_q = quote(q, safe="")
        sub = _clean_subreddit(topic) if topic else ""
        if sub and _SUBREDDIT_RE.match(sub):
            path = f"/r/{sub}/search?q={encoded_q}&restrict_sr=1&sort=top&t={t_param}&limit={fetch_limit}&raw_json=1"
        else:
            path = f"/search?q={encoded_q}&sort=top&t={t_param}&limit={fetch_limit}&raw_json=1"

        payload, hit, fetched_at, url = await self._oauth_get_json(
            path,
            ttl_sec=self._FEED_TTL,
            force_refresh=force_refresh,
        )
        items = self._parse_listing(payload)
        ordered = _sort_and_slice(items, min_score=min_score, sort_by="score", limit=limit)
        return ProviderFetchResult(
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

    def can_read(self, url_or_id: str) -> bool:
        raw = (url_or_id or "").strip()
        if raw.lower().startswith("reddit:"):
            return _extract_post_id(raw) is not None
        parts = urlsplit(raw)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        if not is_exact_host(parts.hostname, ("reddit.com",)):
            return False
        return bool(_COMMENTS_PATH_RE.search(parts.path))

    async def _read_item_socq(
        self,
        url_or_id: str,
        *,
        include_comments: bool,
        max_chars: int,
        force_refresh: bool,
    ) -> tuple[SignalDetail, SourceStatus]:
        raw = (url_or_id or "").strip()
        pid = _extract_post_id(raw)
        if not pid:
            raise RadarError(
                "invalid_argument",
                f"Invalid Reddit post URL or ID: '{url_or_id}'.",
                source=self.name,
            )
        post_url = raw if raw.startswith(("http://", "https://")) else f"https://www.reddit.com/comments/{pid}/"
        ttl = self.socq.detail_ttl_sec()
        raw_posts, p_meta, p_hit, fetched_at = await self.socq.run_task(
            "reddit/posts",
            {"urls": [post_url]},
            ttl_sec=ttl,
            force_refresh=force_refresh,
            source=self.name,
            limit=5,
        )
        if not raw_posts:
            raise RadarError("not_found", f"Reddit post {pid} not found via SocQ.", source=self.name, status_code=404)
        post = raw_posts[0]
        raw_text = str(post.get("text") or "").strip()
        title = str(post.get("title") or "").strip() or _first_line(raw_text) or f"Reddit post {pid}"
        discussion_url = str(post.get("url") or post_url).strip()
        author_obj = post.get("author")
        author = (
            str(author_obj.get("username") or author_obj.get("name") or "").strip()
            if isinstance(author_obj, dict)
            else str(author_obj or "").strip()
        )
        published_at = str(post.get("published_at") or "").strip() or None
        raw_metrics = post.get("metrics") if isinstance(post.get("metrics"), dict) else {}
        score_val = _safe_int(raw_metrics.get("likes_count"))
        num_comments = _safe_int(raw_metrics.get("comments_count"))
        sub_m = _SUBREDDIT_PATH_RE.search(discussion_url)
        subreddit = sub_m.group(1) if sub_m else ""

        warnings: list[str] = []
        wp = _socq_credit_warning(p_meta, p_hit, ttl)
        if wp:
            warnings.append(wp)

        comments: list[dict[str, Any]] = []
        c_hit = True
        if include_comments:
            try:
                raw_comments, c_meta, c_hit, _ = await self.socq.run_task(
                    "reddit/comments",
                    {"urls": [discussion_url]},
                    ttl_sec=ttl,
                    force_refresh=force_refresh,
                    source=self.name,
                    limit=25,
                )
                wc = _socq_credit_warning(c_meta, c_hit, ttl)
                if wc:
                    warnings.append(wc)
                for row in raw_comments[:25]:
                    c_text = str(row.get("text") or "").strip()
                    if not c_text:
                        continue
                    c_author_obj = row.get("author")
                    c_author = (
                        str(c_author_obj.get("username") or c_author_obj.get("name") or "").strip()
                        if isinstance(c_author_obj, dict)
                        else str(c_author_obj or "").strip()
                    )
                    c_metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
                    comments.append(
                        {
                            "author": c_author,
                            "score": _safe_int(c_metrics.get("likes_count")),
                            "published_at": str(row.get("published_at") or "").strip() or None,
                            "text": c_text[:1000],
                        }
                    )
            except RadarError as exc:
                warnings.append(f"Comments unavailable: {exc.message}")

        sections = [f"# {title}", "", f"- **URL**: {discussion_url}"]
        if subreddit:
            sections.append(f"- **Subreddit**: r/{subreddit}")
        if author:
            sections.append(f"- **Author**: u/{author}")
        if published_at:
            sections.append(f"- **Published**: {published_at}")
        sections.append(f"- **Score**: {score_val} | **Comments**: {num_comments}")
        sections.append("")
        sections.append(raw_text or "*No post body.*")
        if comments:
            sections.append("")
            sections.append(f"## Top Comments ({len(comments)} shown)")
            for c in comments:
                c_author = c["author"] or "anonymous"
                sections.append(f"- **u/{c_author}** ({c['score']}): {c['text']}")

        markdown, truncated = truncate_markdown("\n".join(sections).strip(), max_chars)
        warning = "; ".join(warnings) if warnings else None
        tags = ["reddit"] + ([f"r/{subreddit}"] if subreddit else [])
        detail = SignalDetail(
            id=f"reddit:{pid}",
            source=self.name,
            title=title,
            url=discussion_url,
            author=author,
            published_at=published_at,
            content_type="discussion",
            tags=tags,
            metrics={"score": score_val, "comments": num_comments},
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
            cache_hit=(p_hit and c_hit),
            item_count=1,
            fetched_at=fetched_at,
            warning=warning,
        )
        return detail, status

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        if self._backend() == "socq":
            return await self._read_item_socq(
                url_or_id,
                include_comments=include_comments,
                max_chars=max_chars,
                force_refresh=force_refresh,
            )
        self._require_enabled()
        pid = _extract_post_id(url_or_id)
        if not pid:
            raise RadarError(
                "invalid_argument",
                f"Invalid Reddit post URL or ID: '{url_or_id}'.",
                source=self.name,
            )

        path = f"/comments/{pid}?limit=30&depth=2&sort=top&raw_json=1"
        payload, hit, fetched_at, _ = await self._oauth_get_json(
            path,
            ttl_sec=self._READ_TTL,
            force_refresh=force_refresh,
        )
        if not isinstance(payload, list) or not payload:
            raise RadarError("not_found", f"Reddit post {pid} not found.", source=self.name, status_code=404)

        post_children = ((payload[0] or {}).get("data") or {}).get("children") or []
        if not post_children or not isinstance(post_children[0], dict):
            raise RadarError("not_found", f"Reddit post {pid} not found.", source=self.name, status_code=404)
        post = post_children[0].get("data") or {}
        title = html_lib.unescape(str(post.get("title") or "")).strip() or f"Reddit post {pid}"
        subreddit = str(post.get("subreddit") or "").strip()
        author = str(post.get("author") or "").strip()
        permalink = str(post.get("permalink") or f"/comments/{pid}/").strip()
        discussion_url = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else permalink
        ext_url = html_lib.unescape(str(post.get("url") or "")).strip()
        published_at = _unix_to_iso(post.get("created_utc"))
        selftext = html_lib.unescape(str(post.get("selftext") or "")).strip()
        try:
            score_val = int(post.get("score") or 0)
        except (TypeError, ValueError):
            score_val = 0
        try:
            num_comments = int(post.get("num_comments") or 0)
        except (TypeError, ValueError):
            num_comments = 0

        comments: list[dict[str, Any]] = []
        if include_comments and len(payload) > 1 and isinstance(payload[1], dict):
            c_children = (payload[1].get("data") or {}).get("children")
            if isinstance(c_children, list):
                _flatten_comments(c_children, comments, max_count=25)

        sections = [f"# {title}", "", f"- **URL**: {discussion_url}"]
        if ext_url and ext_url != discussion_url:
            sections.append(f"- **Linked URL**: {ext_url}")
        if subreddit:
            sections.append(f"- **Subreddit**: r/{subreddit}")
        if author:
            sections.append(f"- **Author**: u/{author}")
        if published_at:
            sections.append(f"- **Published**: {published_at}")
        sections.append(f"- **Score**: {score_val} | **Comments**: {num_comments}")
        sections.append("")
        if selftext:
            sections.append(selftext)
        elif ext_url and ext_url != discussion_url:
            sections.append(f"External link: {ext_url}")
        else:
            sections.append("*No post body.*")

        if comments:
            sections.append("")
            sections.append(f"## Top Comments ({len(comments)} shown)")
            for c in comments:
                c_author = c["author"] or "anonymous"
                sections.append(f"- **u/{c_author}** ({c['score']}): {c['text']}")

        markdown, truncated = truncate_markdown("\n".join(sections).strip(), max_chars)
        tags = ["reddit"] + ([f"r/{subreddit}"] if subreddit else [])
        detail = SignalDetail(
            id=f"reddit:{pid}",
            source=self.name,
            title=title,
            url=discussion_url,
            author=author,
            published_at=published_at,
            content_type="discussion" if post.get("is_self") else "link",
            tags=tags,
            metrics={"score": score_val, "comments": num_comments},
            markdown=markdown,
            truncated=truncated,
            media_urls=[],
            comments=comments,
            warning=None,
        )
        status = SourceStatus(
            source=self.name,
            ok=True,
            enabled=True,
            cache_hit=hit,
            item_count=1,
            fetched_at=fetched_at,
        )
        return detail, status
