"""Unified orchestration engine for intel-radar."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import time
from typing import Any
from urllib.parse import urlsplit

from lxml import html as lxml_html

from .config import ConfigManager
from .dedup import apply_filters, dedup_and_rank, is_exact_host
from .http_base import HttpFetcher, html_to_markdown
from .models import (
    KNOWN_X_TOPICS,
    RadarError,
    RadarMeta,
    SignalDetail,
    SignalItem,
    SourceStatus,
)
from .providers.ai_research import HuggingFaceProvider
from .providers.base import BaseProvider, ProviderFetchResult, ProviderRegistry
from .providers.cn_pulse import NewsNowProvider, SspaiProvider, V2EXProvider
from .providers.editorial_rss import (
    CustomRSSProvider,
    LessWrongProvider,
    ProductHuntProvider,
    SubstackProvider,
    TechmemeProvider,
)
from .providers.open_social import BlueskyProvider, MastodonProvider
from .providers.reddit import RedditOAuthProvider
from .providers.rednote import RednoteProvider
from .providers.socq_social import (
    DouyinProvider,
    FacebookProvider,
    InstagramProvider,
    KwaiProvider,
    LinkedInProvider,
    PinterestProvider,
    SnapchatProvider,
    TelegramProvider,
    ThreadsProvider,
    TikTokProvider,
    TruthSocialProvider,
    TwitchProvider,
)
from .providers.tech_community import (
    DevToProvider,
    GitHubTrendingProvider,
    HackerNewsProvider,
    LobstersProvider,
)
from .providers.x_thread_navigator import XThreadNavigatorProvider
from .providers.youtube import YouTubeProvider
from .socq_client import SocQClient

logger = logging.getLogger(__name__)


def build_default_registry(
    config: ConfigManager,
    fetcher: HttpFetcher,
    socq: SocQClient | None = None,
) -> ProviderRegistry:
    """Instantiate and register all 31 default intel-radar providers."""
    shared_socq = socq if socq is not None else SocQClient(config, getattr(fetcher, "cache", None))
    registry = ProviderRegistry()
    providers: list[BaseProvider] = [
        XThreadNavigatorProvider(config, fetcher, socq=shared_socq),
        BlueskyProvider(config, fetcher),
        MastodonProvider(config, fetcher),
        HackerNewsProvider(config, fetcher),
        LobstersProvider(config, fetcher),
        GitHubTrendingProvider(config, fetcher),
        DevToProvider(config, fetcher),
        HuggingFaceProvider(config, fetcher),
        SubstackProvider(config, fetcher),
        TechmemeProvider(config, fetcher),
        ProductHuntProvider(config, fetcher),
        LessWrongProvider(config, fetcher),
        CustomRSSProvider(config, fetcher),
        YouTubeProvider(config, fetcher, socq=shared_socq),
        V2EXProvider(config, fetcher),
        SspaiProvider(config, fetcher),
        NewsNowProvider(config, fetcher),
        RedditOAuthProvider(config, fetcher, socq=shared_socq),
        RednoteProvider(config, fetcher, socq=shared_socq),
        LinkedInProvider(config, fetcher, socq=shared_socq),
        ThreadsProvider(config, fetcher, socq=shared_socq),
        TelegramProvider(config, fetcher, socq=shared_socq),
        DouyinProvider(config, fetcher, socq=shared_socq),
        TikTokProvider(config, fetcher, socq=shared_socq),
        InstagramProvider(config, fetcher, socq=shared_socq),
        FacebookProvider(config, fetcher, socq=shared_socq),
        PinterestProvider(config, fetcher, socq=shared_socq),
        TwitchProvider(config, fetcher, socq=shared_socq),
        KwaiProvider(config, fetcher, socq=shared_socq),
        SnapchatProvider(config, fetcher, socq=shared_socq),
        TruthSocialProvider(config, fetcher, socq=shared_socq),
    ]
    for provider in providers:
        registry.register(provider)
    return registry


def _dedup_urls(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for u in urls:
        cleaned = (u or "").strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def _status_key(existing: dict[str, dict[str, Any]], preferred: str, fallback: str) -> str:
    if preferred not in existing:
        return preferred
    if fallback not in existing:
        return fallback
    idx = 2
    while f"{fallback}#{idx}" in existing:
        idx += 1
    return f"{fallback}#{idx}"


def _build_meta(
    *,
    statuses: dict[str, dict[str, Any]],
    source_urls: list[str],
    raw_count: int,
    filtered_count: int,
    deduped_count: int,
    extra_warnings: list[str] | None = None,
) -> RadarMeta:
    timestamps: list[float] = []
    ok_statuses: list[dict[str, Any]] = []
    error_count = 0
    warnings: list[str] = list(extra_warnings or [])

    for name, st in statuses.items():
        ts = st.get("fetched_at")
        if type(ts) in (int, float):
            timestamps.append(float(ts))
        if st.get("ok"):
            ok_statuses.append(st)
        elif st.get("enabled", True):
            error_count += 1
            err = st.get("error") or {}
            msg = err.get("message") or st.get("warning") or "failed"
            warnings.append(f"{name}: {msg}")
        elif st.get("warning"):
            warnings.append(f"{name} (disabled): {st['warning']}")
        if st.get("ok") and st.get("warning"):
            warnings.append(f"{name}: {st['warning']}")

    fetched_at = max(timestamps) if timestamps else time.time()
    cache_hit = bool(ok_statuses) and error_count == 0 and all(
        bool(st.get("cache_hit")) for st in ok_statuses
    )
    warning_text = " | ".join(w for w in warnings if w) or None

    return RadarMeta(
        fetched_at=fetched_at,
        cache_hit=cache_hit,
        raw_count=raw_count,
        filtered_count=filtered_count,
        deduped_count=deduped_count,
        source_status=statuses,
        source_urls=_dedup_urls(source_urls),
        warning=warning_text,
    )


def _extract_html_title(raw_html: str, fallback: str) -> str:
    try:
        parser = lxml_html.HTMLParser(encoding="utf-8")
        doc = lxml_html.fromstring(raw_html.encode("utf-8", errors="replace"), parser=parser)
    except Exception:
        return fallback
    og_titles = doc.xpath("//meta[@property='og:title']/@content")
    if og_titles and str(og_titles[0]).strip():
        return str(og_titles[0]).strip()
    titles = doc.xpath("//title/text()")
    if titles and str(titles[0]).strip():
        return str(titles[0]).strip()
    h1s = doc.xpath("//h1")
    if h1s:
        text = (h1s[0].text_content() or "").strip()
        if text:
            return text
    return fallback


def _apply_source_minimums(items: list[SignalItem], filters: dict[str, Any]) -> list[SignalItem]:
    """Enforce optional per-source raw metric thresholds from subscriptions.json['filters']."""
    min_views_x = int(filters.get("min_views_x") or 0)
    min_points_hn = int(filters.get("min_points_hn") or 0)
    min_likes_bsky = int(filters.get("min_likes_bsky") or 0)
    if min_views_x <= 0 and min_points_hn <= 0 and min_likes_bsky <= 0:
        return items
    kept: list[SignalItem] = []
    for item in items:
        if item.source == "x" and min_views_x > 0 and "views" in item.metrics:
            if int(item.metrics.get("views") or 0) < min_views_x:
                continue
        elif item.source == "hn" and min_points_hn > 0 and "points" in item.metrics:
            if int(item.metrics.get("points") or 0) < min_points_hn:
                continue
        elif item.source == "bsky" and min_likes_bsky > 0 and "likes" in item.metrics:
            if int(item.metrics.get("likes") or 0) < min_likes_bsky:
                continue
        kept.append(item)
    return kept


_PAID_OPT_IN_PRESETS: frozenset[str] = frozenset(
    {"ai-pro", "social-pulse", "cn-social", "reddit-focus", "rednote-focus"}
)


class IntelRadarEngine:
    """Unified multi-source intelligence radar engine."""

    def __init__(
        self,
        config: ConfigManager | None = None,
        fetcher: HttpFetcher | None = None,
        registry: ProviderRegistry | None = None,
        socq: SocQClient | None = None,
    ) -> None:
        self.config = config if config is not None else ConfigManager()
        self.fetcher = fetcher if fetcher is not None else HttpFetcher()
        self._owns_fetcher = fetcher is None
        self.socq = (
            socq
            if socq is not None
            else SocQClient(self.config, getattr(self.fetcher, "cache", None))
        )
        self._owns_socq = socq is None
        self.registry = (
            registry
            if registry is not None
            else build_default_registry(self.config, self.fetcher, socq=self.socq)
        )

    async def aclose(self) -> None:
        if self._owns_socq:
            await self.socq.aclose()
        if self._owns_fetcher:
            await self.fetcher.aclose()

    async def list_sources(
        self,
        include_disabled: bool = True,
    ) -> tuple[dict[str, Any], RadarMeta]:
        cfg = self.config.get()
        all_providers = self.registry.all()
        described: list[dict[str, Any]] = []
        statuses: dict[str, dict[str, Any]] = {}
        now = time.time()

        for provider in all_providers:
            info = provider.describe(self.config)
            enabled = bool(info["enabled"])
            statuses[provider.name] = SourceStatus(
                source=provider.name,
                ok=enabled,
                enabled=enabled,
                cache_hit=True,
                item_count=0,
                fetched_at=now,
                warning=info.get("disabled_reason"),
            ).to_dict()
            if include_disabled or enabled:
                described.append(info)

        data = {
            "sources": described,
            "presets": cfg.get("presets", {}),
            "x_topics": KNOWN_X_TOPICS,
            "env_status": self.config.env_status(),
            "subscriptions": {
                "youtube_channels": list(cfg.get("youtube_channels", {}).keys()),
                "substack_feeds": list(cfg.get("substack_feeds", {}).keys()),
                "custom_rss": list(cfg.get("custom_rss", {}).keys()),
                "mastodon_instances": list(cfg.get("mastodon_instances", [])),
                "bsky_feeds": [
                    f.get("alias")
                    for f in cfg.get("bsky_feeds", [])
                    if isinstance(f, dict) and f.get("alias")
                ],
                "newsnow_boards": list(cfg.get("newsnow_boards", [])),
                "reddit_subreddits": list(cfg.get("reddit_subreddits", [])),
                "x_authors": list(cfg.get("x_authors", [])),
                "linkedin_profiles": list(cfg.get("linkedin_profiles", [])),
                "threads_users": list(cfg.get("threads_users", [])),
                "telegram_channels": list(cfg.get("telegram_channels", [])),
                "douyin_users": list(cfg.get("douyin_users", [])),
                "facebook_pages": list(cfg.get("facebook_pages", [])),
            },
        }
        meta = RadarMeta(
            fetched_at=now,
            cache_hit=True,
            raw_count=len(all_providers),
            filtered_count=len(described),
            deduped_count=len(described),
            source_status=statuses,
            source_urls=[],
            warning=None,
        )
        return (data, meta)

    async def get_radar(
        self,
        preset: str = "ai-radar",
        sources: list[str] | None = None,
        topic: str | None = None,
        hours: int = 48,
        min_signal: float = 25,
        limit: int = 20,
        cross_source_only: bool = False,
        force_refresh: bool = False,
    ) -> tuple[list[SignalItem], RadarMeta]:
        cfg = self.config.get()
        presets: dict[str, list[str]] = cfg.get("presets", {})
        filters: dict[str, Any] = cfg.get("filters", {})

        explicit_sources = sources is not None and len(sources) > 0
        preset_key = (preset or "ai-radar").strip()
        if explicit_sources:
            specs = [s.strip() for s in sources if isinstance(s, str) and s.strip()]
            allow_paid = True
        else:
            if preset_key not in presets:
                avail = ", ".join(sorted(presets.keys()))
                raise RadarError(
                    "invalid_argument",
                    f"Unknown preset '{preset_key}'. Available presets: {avail}.",
                )
            specs = [s.strip() for s in presets[preset_key] if isinstance(s, str) and s.strip()]
            allow_paid = preset_key in _PAID_OPT_IN_PRESETS

        if not specs:
            raise RadarError("invalid_argument", "No sources resolved for radar request.")

        statuses: dict[str, dict[str, Any]] = {}
        tasks: list[tuple[str, BaseProvider, dict[str, Any]]] = []

        for spec in specs:
            provider, spec_kwargs = self.registry.resolve_spec(spec)
            skey = _status_key(statuses, spec if ":" in spec else provider.name, spec)
            enabled, reason = provider.is_enabled(self.config)
            if not enabled:
                statuses[skey] = SourceStatus(
                    source=provider.name,
                    ok=False,
                    enabled=False,
                    cache_hit=False,
                    item_count=0,
                    fetched_at=None,
                    warning=reason,
                ).to_dict()
                continue
            if not allow_paid and provider.is_paid(self.config):
                statuses[skey] = SourceStatus(
                    source=provider.name,
                    ok=False,
                    enabled=True,
                    cache_hit=False,
                    item_count=0,
                    fetched_at=None,
                    warning=(
                        f"Paid SocQ source '{provider.name}' skipped in free preset '{preset_key}'; "
                        "use preset='ai-pro'/'social-pulse'/'cn-social'/'reddit-focus'/'rednote-focus' "
                        "or pass sources=[...] explicitly."
                    ),
                ).to_dict()
                continue

            kwargs = dict(spec_kwargs)
            if topic and topic.strip() and provider.name == "x":
                kwargs["category"] = topic.strip()
            # Reserve slot so status key assignment stays unique across duplicate specs
            statuses[skey] = {}
            tasks.append((skey, provider, kwargs))

        raw_items: list[SignalItem] = []
        source_urls: list[str] = []

        if tasks:
            coros = [
                provider.fetch_feed(
                    category=kwargs.get("category"),
                    content_type=kwargs.get("content_type", "all"),
                    timeframe="daily",
                    min_score=0,
                    pages=1,
                    limit=max(15, limit),
                    sort_by="score",
                    force_refresh=force_refresh,
                )
                for _, provider, kwargs in tasks
            ]
            results = await asyncio.gather(*coros, return_exceptions=True)

            for (skey, provider, _), res in zip(tasks, results):
                if isinstance(res, RadarError):
                    statuses[skey] = SourceStatus(
                        source=provider.name,
                        ok=False,
                        enabled=True,
                        error=res.to_dict(),
                    ).to_dict()
                elif isinstance(res, BaseException):
                    logger.warning(
                        "Unexpected error in provider %s: %s",
                        provider.name,
                        res,
                    )
                    err = RadarError(
                        "internal_error",
                        f"{type(res).__name__}: {res}",
                        source=provider.name,
                    )
                    statuses[skey] = SourceStatus(
                        source=provider.name,
                        ok=False,
                        enabled=True,
                        error=err.to_dict(),
                    ).to_dict()
                else:
                    fetch_res: ProviderFetchResult = res
                    statuses[skey] = fetch_res.status.to_dict()
                    raw_items.extend(fetch_res.items)
                    source_urls.extend(fetch_res.source_urls)

        filtered = _apply_source_minimums(raw_items, filters)
        filtered = apply_filters(
            filtered,
            mute_keywords=filters.get("mute_keywords", []),
            mute_domains=filters.get("mute_domains", []),
            hours=hours,
            min_signal=min_signal,
        )
        ranked = dedup_and_rank(
            filtered,
            consensus_boost=18.0,
            cross_source_only=cross_source_only,
            limit=limit,
            max_per_source=4 if len(specs) >= 3 else None,
        )
        meta = _build_meta(
            statuses=statuses,
            source_urls=source_urls,
            raw_count=len(raw_items),
            filtered_count=len(filtered),
            deduped_count=len(ranked),
        )
        return (ranked, meta)

    async def get_source_feed(
        self,
        source: str,
        category: str | None = None,
        content_type: str = "all",
        timeframe: str = "daily",
        min_score: float = 0,
        pages: int = 2,
        limit: int = 15,
        sort_by: str = "score",
        force_refresh: bool = False,
    ) -> tuple[list[SignalItem], RadarMeta]:
        provider, spec_kwargs = self.registry.resolve_spec(source)
        enabled, reason = provider.is_enabled(self.config)
        if not enabled:
            raise RadarError(
                "disabled",
                reason or f"Source '{provider.name}' is disabled.",
                source=provider.name,
            )

        effective_category = category if category is not None else spec_kwargs.get("category")
        effective_type = (
            content_type
            if content_type != "all"
            else spec_kwargs.get("content_type", "all")
        )

        fetch_res = await provider.fetch_feed(
            category=effective_category,
            content_type=effective_type,
            timeframe=timeframe,
            min_score=min_score,
            pages=pages,
            limit=limit,
            sort_by=sort_by,
            force_refresh=force_refresh,
        )
        filters = self.config.get().get("filters", {})
        mute_kw = filters.get("mute_keywords", [])
        mute_dom = filters.get("mute_domains", [])
        filtered = (
            apply_filters(
                fetch_res.items,
                mute_keywords=mute_kw,
                mute_domains=mute_dom,
                hours=None,
                min_signal=0,
            )
            if (mute_kw or mute_dom)
            else list(fetch_res.items)
        )
        items = filtered[:limit] if limit > 0 else []
        meta = _build_meta(
            statuses={provider.name: fetch_res.status.to_dict()},
            source_urls=fetch_res.source_urls,
            raw_count=len(fetch_res.items),
            filtered_count=len(filtered),
            deduped_count=len(items),
        )
        return (items, meta)

    async def search_signals(
        self,
        query: str,
        sources: list[str] | None = None,
        topic: str | None = None,
        days: int = 7,
        min_score: float = 0,
        limit: int = 20,
        force_refresh: bool = False,
    ) -> tuple[list[SignalItem], RadarMeta]:
        clean_query = (query or "").strip()
        if not clean_query:
            raise RadarError("invalid_argument", "Search query must not be empty.")

        filters = self.config.get().get("filters", {})
        statuses: dict[str, dict[str, Any]] = {}
        tasks: list[tuple[str, BaseProvider]] = []

        if sources is not None and len(sources) > 0:
            for spec in sources:
                if not isinstance(spec, str) or not spec.strip():
                    continue
                provider, _ = self.registry.resolve_spec(spec)
                skey = _status_key(statuses, provider.name, spec.strip())
                enabled, reason = provider.is_enabled(self.config)
                if not enabled:
                    statuses[skey] = SourceStatus(
                        source=provider.name,
                        ok=False,
                        enabled=False,
                        warning=reason,
                    ).to_dict()
                    continue
                if not provider.supports_search:
                    err = RadarError(
                        "invalid_argument",
                        f"Source '{provider.name}' does not support search.",
                        source=provider.name,
                    )
                    statuses[skey] = SourceStatus(
                        source=provider.name,
                        ok=False,
                        enabled=True,
                        error=err.to_dict(),
                    ).to_dict()
                    continue
                statuses[skey] = {}
                tasks.append((skey, provider))
        else:
            for provider in self.registry.all():
                if not provider.supports_search:
                    continue
                enabled, reason = provider.is_enabled(self.config)
                if not enabled:
                    statuses[provider.name] = SourceStatus(
                        source=provider.name,
                        ok=False,
                        enabled=False,
                        warning=reason,
                    ).to_dict()
                    continue
                statuses[provider.name] = {}
                tasks.append((provider.name, provider))

        raw_items: list[SignalItem] = []
        source_urls: list[str] = []

        if tasks:
            coros = [
                provider.search(
                    query=clean_query,
                    topic=topic,
                    days=days,
                    min_score=min_score,
                    limit=max(15, limit),
                    force_refresh=force_refresh,
                )
                for _, provider in tasks
            ]
            results = await asyncio.gather(*coros, return_exceptions=True)

            for (skey, provider), res in zip(tasks, results):
                if isinstance(res, RadarError):
                    statuses[skey] = SourceStatus(
                        source=provider.name,
                        ok=False,
                        enabled=True,
                        error=res.to_dict(),
                    ).to_dict()
                elif isinstance(res, BaseException):
                    logger.warning(
                        "Unexpected search error in provider %s: %s",
                        provider.name,
                        res,
                    )
                    err = RadarError(
                        "internal_error",
                        f"{type(res).__name__}: {res}",
                        source=provider.name,
                    )
                    statuses[skey] = SourceStatus(
                        source=provider.name,
                        ok=False,
                        enabled=True,
                        error=err.to_dict(),
                    ).to_dict()
                else:
                    fetch_res: ProviderFetchResult = res
                    statuses[skey] = fetch_res.status.to_dict()
                    raw_items.extend(fetch_res.items)
                    source_urls.extend(fetch_res.source_urls)

        hours = days * 24 if (days is not None and days > 0) else None
        filtered = apply_filters(
            raw_items,
            mute_keywords=filters.get("mute_keywords", []),
            mute_domains=filters.get("mute_domains", []),
            hours=hours,
            min_signal=min_score,
        )
        search_cap = max(3, math.ceil(max(1, limit) / len(tasks))) if len(tasks) >= 2 else None
        ranked = dedup_and_rank(
            filtered,
            consensus_boost=18.0,
            cross_source_only=False,
            limit=limit,
            max_per_source=search_cap,
        )
        meta = _build_meta(
            statuses=statuses,
            source_urls=source_urls,
            raw_count=len(raw_items),
            filtered_count=len(filtered),
            deduped_count=len(ranked),
        )
        return (ranked, meta)

    async def get_author(
        self,
        source: str,
        handle: str,
        min_score: float = 0,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], RadarMeta]:
        clean_handle = (handle or "").strip()
        if not clean_handle:
            raise RadarError("invalid_argument", "Author handle must not be empty.")
        provider, _ = self.registry.resolve_spec(source)
        enabled, reason = provider.is_enabled(self.config)
        if not enabled:
            raise RadarError(
                "disabled",
                reason or f"Source '{provider.name}' is disabled.",
                source=provider.name,
            )
        if not provider.supports_author:
            raise RadarError(
                "invalid_argument",
                f"Source '{provider.name}' does not support author lookup.",
                source=provider.name,
            )

        profile, fetch_res = await provider.get_author(
            handle=clean_handle,
            min_score=min_score,
            limit=limit,
            force_refresh=force_refresh,
        )
        items = fetch_res.items[:limit] if limit > 0 else []
        data = {
            "author": profile,
            "items": [it.to_dict() for it in items],
        }
        meta = _build_meta(
            statuses={provider.name: fetch_res.status.to_dict()},
            source_urls=fetch_res.source_urls,
            raw_count=len(fetch_res.items),
            filtered_count=len(fetch_res.items),
            deduped_count=len(items),
        )
        return (data, meta)

    async def read_signal(
        self,
        url_or_id: str,
        source: str | None = None,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, RadarMeta]:
        target = (url_or_id or "").strip()
        if not target:
            raise RadarError("invalid_argument", "url_or_id must not be empty.")

        chosen: BaseProvider | None = None
        if source is not None and source.strip():
            chosen, _ = self.registry.resolve_spec(source)
            enabled, reason = chosen.is_enabled(self.config)
            if not enabled:
                raise RadarError(
                    "disabled",
                    reason or f"Source '{chosen.name}' is disabled.",
                    source=chosen.name,
                )
            if not chosen.supports_read:
                raise RadarError(
                    "invalid_argument",
                    f"Source '{chosen.name}' does not support reading items.",
                    source=chosen.name,
                )
        else:
            for provider in self.registry.all():
                if provider.supports_read and provider.can_read(target):
                    chosen = provider
                    break
            if chosen is not None:
                enabled, reason = chosen.is_enabled(self.config)
                if not enabled:
                    raise RadarError(
                        "disabled",
                        reason or f"Source '{chosen.name}' is disabled.",
                        source=chosen.name,
                    )

        if chosen is not None:
            detail, status = await chosen.read_item(
                target,
                include_comments=include_comments,
                max_chars=max_chars,
                force_refresh=force_refresh,
            )
            meta = _build_meta(
                statuses={chosen.name: status.to_dict()},
                source_urls=[detail.url or target],
                raw_count=1,
                filtered_count=1,
                deduped_count=1,
                extra_warnings=[detail.warning] if detail.warning and not status.warning else None,
            )
            return (detail, meta)

        # Generic fallback for arbitrary public http(s) URLs.
        try:
            parts = urlsplit(target)
        except ValueError as exc:
            raise RadarError(
                "invalid_argument",
                f"Invalid URL or unsupported ID: {target}",
            ) from exc

        scheme = parts.scheme.lower()
        host = (parts.hostname or "").strip().lower()
        if scheme not in ("http", "https") or not host:
            raise RadarError(
                "invalid_argument",
                f"No provider matches '{target}' and it is not a public http(s) URL.",
            )

        # Hard guard: never fall back to unauthenticated Reddit scraping.
        if is_exact_host(host, ("reddit.com", "redd.it")):
            raise RadarError(
                "disabled",
                "Reddit requires OAuth2 credentials (REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET). Unauthenticated reddit.com fetches are disabled.",
                source="reddit",
                url=target,
            )

        raw_html, cache_hit, fetched_at = await self.fetcher.fetch_text(
            target,
            ttl_sec=3600,
            force_refresh=force_refresh,
            source="generic",
            check_cf=True,
        )
        title = _extract_html_title(raw_html, fallback=target)
        markdown, media_urls, truncated = html_to_markdown(
            raw_html,
            base_url=target,
            max_chars=max_chars,
        )
        detail = SignalDetail(
            id=f"url:{hashlib.sha1(target.encode('utf-8')).hexdigest()[:12]}",
            source="generic",
            title=title,
            url=target,
            content_type="article",
            markdown=markdown,
            truncated=truncated,
            media_urls=media_urls,
        )
        status = SourceStatus(
            source="generic",
            ok=True,
            enabled=True,
            cache_hit=cache_hit,
            item_count=1,
            fetched_at=fetched_at,
        )
        meta = _build_meta(
            statuses={"generic": status.to_dict()},
            source_urls=[target],
            raw_count=1,
            filtered_count=1,
            deduped_count=1,
        )
        return (detail, meta)
