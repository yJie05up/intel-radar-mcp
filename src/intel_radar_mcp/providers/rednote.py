"""Rednote / 小红书 provider backed by SocQ API (paid, strictly on-demand)."""

from __future__ import annotations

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

_REDNOTE_HOSTS = ("xiaohongshu.com", "xhslink.com")
_DISABLED_MSG = "Set SOCQ_API_KEY env var to enable Rednote / 小红书 via SocQ."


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
        return str(raw.get("name") or raw.get("username") or "").strip()
    if isinstance(raw, str):
        return raw.strip()
    return ""


def _parse_metrics(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for src_key, dst_key in (
        ("likes_count", "likes"),
        ("comments_count", "comments"),
        ("shares_count", "shares"),
        ("views_count", "views"),
        ("collects_count", "collects"),
    ):
        if raw.get(src_key) is not None:
            out[dst_key] = _safe_int(raw.get(src_key))
    return out


def _map_note_item(item: dict[str, Any], *, rank_idx: int, total: int, source_name: str) -> SignalItem | None:
    nid = str(item.get("id") or "").strip()
    url = str(item.get("url") or "").strip()
    if not nid and not url:
        return None
    if not nid:
        nid = url.rstrip("/").split("/")[-1].split("?")[0]
    body = str(item.get("text") or item.get("desc") or "").strip()
    title = str(item.get("title") or "").strip() or _first_line(body) or f"Rednote note {nid}"
    summary = re.sub(r"\s+", " ", body).strip()
    if len(summary) > 360:
        summary = summary[:359].rstrip() + "…"
    metrics = _parse_metrics(item.get("metrics"))
    likes = metrics.get("likes", 0)
    comments = metrics.get("comments", 0)
    collects = metrics.get("collects", 0)
    weighted = likes + 2 * comments + collects
    if weighted > 0:
        score = normalize_signal_score(float(weighted), 5000.0)
    else:
        span = max(1, total - 1)
        score = round(65.0 - (30.0 * rank_idx / span), 1)
    tags = ["rednote"]
    raw_tags = item.get("hashtags")
    if isinstance(raw_tags, list):
        for t in raw_tags[:6]:
            s = str(t).strip().lstrip("#")
            if s and s not in tags:
                tags.append(s)
    return SignalItem(
        id=f"rednote:{nid}",
        source=source_name,
        title=title,
        url=url or f"https://www.xiaohongshu.com/explore/{nid}",
        canonical_url=canonicalize_url(url) if url else f"https://xiaohongshu.com/explore/{nid}",
        discussion_url=url or None,
        author=_parse_author(item.get("author")),
        summary=summary,
        published_at=str(item.get("published_at") or "").strip() or None,
        content_type="note",
        tags=tags,
        metrics=metrics,
        signal_score=score,
        consensus_count=1,
        matched_sources=[source_name],
        extra={"backend": "socq", "resource": item.get("resource")},
    )


def _credit_note(task_meta: dict[str, Any], cache_hit: bool, ttl_sec: int) -> str | None:
    if cache_hit:
        return None
    credits = task_meta.get("credits_amount")
    if credits is None:
        return None
    hours = max(1, ttl_sec // 3600)
    return f"SocQ backend (credits used: {credits}; cached {hours}h)"


class RednoteProvider(BaseProvider):
    """Rednote / 小红书 provider powered by SocQ (paid, strictly on-demand)."""

    name = "rednote"
    display_name = "Rednote / 小红书 (via SocQ)"
    category = "cn"
    supports_search = True
    supports_author = False
    supports_read = True
    requires_auth = True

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
        cap = self.socq.max_results_per_call()
        eff_limit = max(1, min(cap, int(limit) if limit > 0 else cap))
        ttl = self.socq.search_ttl_sec()
        # OpenAPI: rednote/home-recommendations caps results_limit at 40.
        payload = {
            "category": (category or "homefeed_recommend").strip() or "homefeed_recommend",
            "media_type": "all",
            "results_limit": min(40, eff_limit),
        }
        raw_items, task_meta, hit, fetched_at = await self.socq.run_task(
            "rednote/home-recommendations",
            payload,
            ttl_sec=ttl,
            force_refresh=force_refresh,
            source=self.name,
            limit=eff_limit,
        )
        items: list[SignalItem] = []
        total = len(raw_items)
        for idx, row in enumerate(raw_items):
            mapped = _map_note_item(row, rank_idx=idx, total=total, source_name=self.name)
            if mapped is not None and mapped.signal_score >= min_score:
                items.append(mapped)

        if (sort_by or "score").strip().lower() in ("date", "recent", "latest", "new"):
            items.sort(key=lambda it: (it.published_at or "", it.signal_score), reverse=True)
        else:
            items.sort(key=lambda it: (it.signal_score, it.published_at or ""), reverse=True)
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
                warning=_credit_note(task_meta, hit, ttl),
            ),
            source_urls=["https://api.socq.ai/v1/rednote/home-recommendations"],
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
        self._require_enabled()
        q = (query or "").strip()
        if not q:
            raise RadarError("invalid_argument", "Rednote search query cannot be empty.", source=self.name)

        cap = self.socq.max_results_per_call()
        eff_limit = max(1, min(cap, int(limit) if limit > 0 else cap))
        ttl = self.socq.search_ttl_sec()
        if days <= 1:
            pub_window = "day"
        elif days <= 7:
            pub_window = "week"
        elif days <= 180:
            pub_window = "six_months"
        else:
            pub_window = "all"

        payload = {
            "query": q,
            "sort_by": "general",
            "media_type": "all",
            "published_within": pub_window,
        }
        raw_items, task_meta, hit, fetched_at = await self.socq.run_task(
            "rednote/search-notes",
            payload,
            ttl_sec=ttl,
            force_refresh=force_refresh,
            source=self.name,
            limit=eff_limit,
        )
        items: list[SignalItem] = []
        total = len(raw_items)
        for idx, row in enumerate(raw_items):
            mapped = _map_note_item(row, rank_idx=idx, total=total, source_name=self.name)
            if mapped is not None and mapped.signal_score >= min_score:
                items.append(mapped)
        items.sort(key=lambda it: (it.signal_score, it.published_at or ""), reverse=True)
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
                warning=_credit_note(task_meta, hit, ttl),
            ),
            source_urls=["https://api.socq.ai/v1/rednote/search-notes"],
        )

    def can_read(self, url_or_id: str) -> bool:
        raw = (url_or_id or "").strip()
        try:
            parts = urlsplit(raw)
        except ValueError:
            return False
        return (
            parts.scheme in ("http", "https")
            and bool(parts.hostname)
            and is_exact_host(parts.hostname, _REDNOTE_HOSTS)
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
        target = (url_or_id or "").strip()
        if not self.can_read(target):
            raise RadarError(
                "invalid_argument",
                "Rednote read_signal requires a valid xiaohongshu.com or xhslink.com URL (with xsec_token when applicable).",
                source=self.name,
            )

        ttl = self.socq.detail_ttl_sec()
        raw_notes, note_meta, note_hit, fetched_at = await self.socq.run_task(
            "rednote/note-detail",
            {"url": target},
            ttl_sec=ttl,
            force_refresh=force_refresh,
            source=self.name,
            limit=5,
        )
        if not raw_notes:
            raise RadarError(
                "not_found",
                "Rednote note detail returned no results.",
                source=self.name,
                status_code=404,
            )

        note = raw_notes[0]
        nid = str(note.get("id") or "").strip() or target.rstrip("/").split("/")[-1].split("?")[0]
        body = str(note.get("text") or note.get("desc") or "").strip()
        title = str(note.get("title") or "").strip() or _first_line(body) or f"Rednote note {nid}"
        author = _parse_author(note.get("author"))
        published_at = str(note.get("published_at") or "").strip() or None
        metrics = _parse_metrics(note.get("metrics"))
        note_url = str(note.get("url") or target).strip()

        media_urls: list[str] = []
        raw_media = note.get("media")
        if isinstance(raw_media, list):
            for m in raw_media:
                u = m.get("url") if isinstance(m, dict) else m
                if isinstance(u, str) and u.startswith(("http://", "https://")) and u not in media_urls:
                    media_urls.append(u)

        comments: list[dict[str, Any]] = []
        warnings: list[str] = []
        w0 = _credit_note(note_meta, note_hit, ttl)
        if w0:
            warnings.append(w0)
        comments_hit = True

        if include_comments:
            try:
                raw_comments, c_meta, c_hit, _ = await self.socq.run_task(
                    "rednote/note-comments",
                    {"url": target},
                    ttl_sec=ttl,
                    force_refresh=force_refresh,
                    source=self.name,
                    limit=20,
                )
                comments_hit = c_hit
                wc = _credit_note(c_meta, c_hit, ttl)
                if wc:
                    warnings.append(wc)
                for row in raw_comments[:20]:
                    text = str(row.get("text") or "").strip()
                    if not text:
                        continue
                    c_metrics = _parse_metrics(row.get("metrics"))
                    comments.append(
                        {
                            "author": _parse_author(row.get("author")),
                            "score": c_metrics.get("likes", 0),
                            "published_at": str(row.get("published_at") or "").strip() or None,
                            "text": text[:800],
                        }
                    )
            except RadarError as exc:
                warnings.append(f"Comments fetch failed: {exc.message}")

        sections = [f"# {title}", "", f"- **URL**: {note_url}"]
        if author:
            sections.append(f"- **Author**: {author}")
        if published_at:
            sections.append(f"- **Published**: {published_at}")
        if metrics:
            metric_str = " | ".join(f"{k}: {v}" for k, v in metrics.items())
            sections.append(f"- **Metrics**: {metric_str}")
        sections.append("")
        sections.append(body or "*No note text.*")
        if comments:
            sections.append("")
            sections.append(f"## Top Comments ({len(comments)} shown)")
            for c in comments:
                c_author = c["author"] or "anonymous"
                sections.append(f"- **{c_author}** ({c['score']}): {c['text']}")

        markdown, truncated = truncate_markdown("\n".join(sections).strip(), max_chars)
        warning = "; ".join(warnings) if warnings else None
        detail = SignalDetail(
            id=f"rednote:{nid}",
            source=self.name,
            title=title,
            url=note_url,
            author=author,
            published_at=published_at,
            content_type="note",
            tags=["rednote"],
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
            cache_hit=(note_hit and comments_hit),
            item_count=1,
            fetched_at=fetched_at,
            warning=warning,
        )
        return detail, status
