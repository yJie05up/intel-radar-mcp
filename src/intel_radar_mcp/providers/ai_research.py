"""AI research provider backed by Hugging Face Daily Papers and Trending Models APIs."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any
from urllib.parse import quote_plus, urlparse

from ..config import ConfigManager
from ..dedup import canonicalize_url
from ..http_base import (
    HttpFetcher,
    is_exact_host,
    normalize_signal_score,
    truncate_markdown,
)
from ..models import RadarError, SignalDetail, SignalItem, SourceStatus
from .base import BaseProvider, ProviderFetchResult

_HF_API_BASE = "https://huggingface.co/api"
_HF_HOSTS = ("huggingface.co",)
_HF_TTL = 3600
_HF_PAPER_SCALE = 150.0
_HF_MODEL_SCALE = 500.0
_ARXIV_ID_RE = re.compile(r"^\d{4}\.\d{4,5}(?:v\d+)?$")
_HF_PAPER_PATH_RE = re.compile(r"^/papers/(\d{4}\.\d{4,5}(?:v\d+)?)/?$")


def _ws(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", text).strip()


def _extract_authors(raw_authors: Any) -> list[str]:
    if not isinstance(raw_authors, list):
        return []
    names: list[str] = []
    for author in raw_authors:
        if isinstance(author, dict):
            name = _ws(author.get("name"))
            if name:
                names.append(name)
        elif isinstance(author, str) and author.strip():
            names.append(author.strip())
    return names


def _extract_hf_paper_id(url_or_id: str) -> str | None:
    if not isinstance(url_or_id, str):
        return None
    raw = url_or_id.strip()
    if _ARXIV_ID_RE.fullmatch(raw):
        return raw
    m_pref = re.fullmatch(r"hf:(\d{4}\.\d{4,5}(?:v\d+)?)", raw, re.IGNORECASE)
    if m_pref:
        return m_pref.group(1)
    parsed = urlparse(raw)
    if is_exact_host((parsed.hostname or "").lower(), _HF_HOSTS):
        match = _HF_PAPER_PATH_RE.match(parsed.path or "")
        if match:
            return match.group(1)
    return None


class HuggingFaceProvider(BaseProvider):
    """Fetch Hugging Face Daily Papers, trending models, search results, and paper abstracts."""

    name = "hf"
    display_name = "Hugging Face"
    category = "ai"
    supports_search = True
    supports_read = True

    def __init__(self, config: ConfigManager, fetcher: HttpFetcher) -> None:
        self.config = config
        self.fetcher = fetcher

    def _paper_to_signal(self, entry: dict[str, Any]) -> SignalItem | None:
        paper = entry.get("paper") if isinstance(entry.get("paper"), dict) else entry
        paper_id = str(paper.get("id") or entry.get("id") or "").strip()
        if not paper_id:
            return None
        title = _ws(paper.get("title") or entry.get("title"))
        if not title:
            return None
        summary = _ws(paper.get("ai_summary") or paper.get("summary") or entry.get("summary"))
        authors = _extract_authors(paper.get("authors") or entry.get("authors"))
        upvotes = int(paper.get("upvotes") or entry.get("upvotes") or 0)
        comments = int(entry.get("numComments") or paper.get("numComments") or 0)
        github_repo = str(paper.get("githubRepo") or entry.get("githubRepo") or "").strip()
        github_stars = paper.get("githubStars") or entry.get("githubStars")
        published_at = paper.get("publishedAt") or entry.get("publishedAt")

        hf_url = f"https://huggingface.co/papers/{paper_id}"
        arxiv_url = f"https://arxiv.org/abs/{paper_id}" if _ARXIV_ID_RE.fullmatch(paper_id) else ""
        metrics: dict[str, Any] = {"upvotes": upvotes, "comments": comments}
        if isinstance(github_stars, int):
            metrics["github_stars"] = github_stars

        extra: dict[str, Any] = {}
        if arxiv_url:
            extra["arxiv_url"] = arxiv_url
        if github_repo:
            extra["github_repo"] = github_repo

        return SignalItem(
            id=f"hf:paper:{paper_id}",
            source=self.name,
            title=title,
            url=hf_url,
            canonical_url=canonicalize_url(hf_url),
            discussion_url=hf_url,
            author=", ".join(authors[:3]) + (" et al." if len(authors) > 3 else ""),
            summary=summary[:500].strip(),
            published_at=published_at,
            content_type="paper",
            tags=["paper", "ai"],
            metrics=metrics,
            signal_score=normalize_signal_score(upvotes, _HF_PAPER_SCALE),
            consensus_count=1,
            matched_sources=[self.name],
            extra=extra,
        )

    def _model_to_signal(self, model: dict[str, Any]) -> SignalItem | None:
        model_id = str(model.get("id") or model.get("modelId") or "").strip()
        if not model_id:
            return None
        url = f"https://huggingface.co/{model_id}"
        author = model_id.split("/")[0] if "/" in model_id else str(model.get("author") or "")
        trending_score = float(model.get("trendingScore") or 0.0)
        downloads = int(model.get("downloads") or 0)
        likes = int(model.get("likes") or 0)
        pipeline_tag = str(model.get("pipeline_tag") or "").strip()
        raw_tags = model.get("tags") or []
        tags = ["model"]
        if pipeline_tag:
            tags.append(pipeline_tag)
        if isinstance(raw_tags, list):
            for t in raw_tags:
                if isinstance(t, str) and t and t not in tags and len(tags) < 6:
                    tags.append(t)

        summary_parts: list[str] = []
        if pipeline_tag:
            summary_parts.append(pipeline_tag)
        summary_parts.append(f"likes: {likes}, downloads: {downloads}")
        if trending_score > 0:
            summary_parts.append(f"trending: {trending_score:.1f}")

        raw_signal = trending_score if trending_score > 0 else float(likes)
        return SignalItem(
            id=f"hf:model:{model_id}",
            source=self.name,
            title=model_id,
            url=url,
            canonical_url=canonicalize_url(url),
            discussion_url=url,
            author=author,
            summary=" | ".join(summary_parts),
            published_at=model.get("lastModified") or model.get("createdAt"),
            content_type="model",
            tags=tags,
            metrics={
                "trending_score": round(trending_score, 2),
                "downloads": downloads,
                "likes": likes,
            },
            signal_score=normalize_signal_score(raw_signal, _HF_MODEL_SCALE),
            consensus_count=1,
            matched_sources=[self.name],
        )

    async def _fetch_papers(self, *, force_refresh: bool) -> tuple[list[SignalItem], str, bool, float]:
        url = f"{_HF_API_BASE}/daily_papers?limit=30"
        data, cache_hit, fetched_at = await self.fetcher.fetch_json(
            url,
            ttl_sec=_HF_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        entries = data if isinstance(data, list) else []
        items: list[SignalItem] = []
        for entry in entries:
            if isinstance(entry, dict):
                item = self._paper_to_signal(entry)
                if item:
                    items.append(item)
        return items, url, cache_hit, fetched_at

    async def _fetch_models(
        self,
        *,
        limit: int = 25,
        query: str | None = None,
        force_refresh: bool = False,
    ) -> tuple[list[SignalItem], str, bool, float]:
        url = f"{_HF_API_BASE}/models?sort=trendingScore&direction=-1&limit={limit}"
        if query:
            url += f"&search={quote_plus(query)}"
        data, cache_hit, fetched_at = await self.fetcher.fetch_json(
            url,
            ttl_sec=_HF_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        entries = data if isinstance(data, list) else []
        items: list[SignalItem] = []
        for entry in entries:
            if isinstance(entry, dict):
                item = self._model_to_signal(entry)
                if item:
                    items.append(item)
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
        del timeframe, pages
        limit = max(1, min(100, int(limit)))
        threshold = max(0.0, float(min_score))

        cat = (category or "").strip().lower()
        ct = (content_type or "all").strip().lower()
        if cat not in ("", "all", "papers", "models"):
            raise RadarError(
                "invalid_argument",
                f"Invalid Hugging Face category {category!r}. Must be one of: papers, models, all.",
                source=self.name,
            )

        want_papers = cat in ("", "all", "papers") and ct in ("all", "paper", "article")
        want_models = cat in ("", "all", "models") and ct in ("all", "model")
        if not want_papers and not want_models:
            want_papers = cat != "models"
            want_models = cat != "papers"

        tasks = []
        labels = []
        if want_papers:
            tasks.append(self._fetch_papers(force_refresh=force_refresh))
            labels.append("papers")
        if want_models:
            tasks.append(self._fetch_models(limit=25, force_refresh=force_refresh))
            labels.append("models")

        results = await asyncio.gather(*tasks, return_exceptions=True)

        items: list[SignalItem] = []
        source_urls: list[str] = []
        warnings: list[str] = []
        first_error: dict[str, Any] | None = None
        any_ok = False
        all_cache_hit = True
        latest_fetched_at = 0.0

        for label, res in zip(labels, results):
            if isinstance(res, Exception):
                err_dict = (
                    res.to_dict()
                    if isinstance(res, RadarError)
                    else {"code": "network_error", "message": str(res), "source": self.name}
                )
                if first_error is None:
                    first_error = err_dict
                warnings.append(f"hf:{label} failed: {err_dict.get('message', res)}")
                continue
            sub_items, sub_url, hit, fetched_at = res
            any_ok = True
            source_urls.append(sub_url)
            all_cache_hit = all_cache_hit and hit
            latest_fetched_at = max(latest_fetched_at, fetched_at)
            for item in sub_items:
                if item.signal_score >= threshold:
                    items.append(item)

        if (sort_by or "score").strip().lower() == "date":
            items.sort(key=lambda it: (it.published_at or "", it.signal_score), reverse=True)
        else:
            items.sort(key=lambda it: -it.signal_score)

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
        clean_query = (query or "").strip()
        if not clean_query:
            raise RadarError("invalid_argument", "query must not be empty", source=self.name)
        limit = max(1, min(100, int(limit)))
        threshold = max(0.0, float(min_score))
        q_low = clean_query.lower()
        q_tokens = [tok for tok in re.split(r"\s+", q_low) if tok]

        top_low = (topic or "").strip().lower()
        want_papers = top_low in ("", "all", "papers", "paper")
        want_models = top_low in ("", "all", "models", "model")

        tasks = []
        labels = []
        if want_papers:
            tasks.append(self._fetch_papers(force_refresh=force_refresh))
            labels.append("papers")
        if want_models:
            tasks.append(self._fetch_models(limit=15, query=clean_query, force_refresh=force_refresh))
            labels.append("models")

        results = await asyncio.gather(*tasks, return_exceptions=True)

        items: list[SignalItem] = []
        source_urls: list[str] = []
        warnings: list[str] = []
        first_error: dict[str, Any] | None = None
        any_ok = False
        all_cache_hit = True
        latest_fetched_at = 0.0

        for label, res in zip(labels, results):
            if isinstance(res, Exception):
                err_dict = (
                    res.to_dict()
                    if isinstance(res, RadarError)
                    else {"code": "network_error", "message": str(res), "source": self.name}
                )
                if first_error is None:
                    first_error = err_dict
                warnings.append(f"hf:{label} failed: {err_dict.get('message', res)}")
                continue
            sub_items, sub_url, hit, fetched_at = res
            any_ok = True
            source_urls.append(sub_url)
            all_cache_hit = all_cache_hit and hit
            latest_fetched_at = max(latest_fetched_at, fetched_at)

            if label == "papers":
                for item in sub_items:
                    haystack = " ".join([item.title, item.summary, item.author]).lower()
                    if q_low in haystack or (q_tokens and all(tok in haystack for tok in q_tokens)):
                        if item.signal_score >= threshold:
                            items.append(item)
            else:
                for item in sub_items:
                    if item.signal_score >= threshold:
                        items.append(item)

        items.sort(key=lambda it: -it.signal_score)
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

    def can_read(self, url_or_id: str) -> bool:
        return _extract_hf_paper_id(url_or_id) is not None

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        del include_comments
        paper_id = _extract_hf_paper_id(url_or_id)
        if not paper_id:
            raise RadarError(
                "invalid_argument",
                f"Invalid Hugging Face paper URL or arXiv ID: {url_or_id!r}",
                source=self.name,
            )
        max_chars = int(max_chars)
        if max_chars <= 0:
            raise RadarError("invalid_argument", "max_chars must be > 0", source=self.name)

        api_url = f"{_HF_API_BASE}/papers/{paper_id}"
        data, cache_hit, fetched_at = await self.fetcher.fetch_json(
            api_url,
            ttl_sec=_HF_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        if not isinstance(data, dict):
            raise RadarError("parse_error", "Unexpected Hugging Face paper JSON payload", source=self.name, url=api_url)

        paper = data.get("paper") if isinstance(data.get("paper"), dict) else data
        title = _ws(paper.get("title") or data.get("title") or f"Paper {paper_id}")
        authors = _extract_authors(paper.get("authors") or data.get("authors"))
        summary = _ws(paper.get("summary") or data.get("summary"))
        ai_summary = _ws(paper.get("ai_summary") or data.get("ai_summary"))
        published_at = paper.get("publishedAt") or data.get("publishedAt")
        upvotes = int(paper.get("upvotes") or data.get("upvotes") or 0)
        num_comments = int(data.get("numComments") or paper.get("numComments") or 0)
        github_repo = str(paper.get("githubRepo") or data.get("githubRepo") or "").strip()
        github_stars = paper.get("githubStars") or data.get("githubStars")

        hf_url = f"https://huggingface.co/papers/{paper_id}"
        arxiv_url = f"https://arxiv.org/abs/{paper_id}" if _ARXIV_ID_RE.fullmatch(paper_id) else ""

        lines: list[str] = [f"# {title}"]
        if authors:
            lines.append(f"**Authors**: {', '.join(authors)}")
        if published_at:
            lines.append(f"**Published**: {published_at}")
        lines.append(f"**Upvotes**: {upvotes} | **Comments**: {num_comments}")
        links = [f"[Hugging Face]({hf_url})"]
        if arxiv_url:
            links.append(f"[arXiv]({arxiv_url})")
        if github_repo:
            gh_label = f"GitHub ({github_stars} stars)" if isinstance(github_stars, int) else "GitHub"
            links.append(f"[{gh_label}]({github_repo})")
        lines.append("**Links**: " + " | ".join(links))

        if ai_summary:
            lines.append("## AI Summary")
            lines.append(ai_summary)
        if summary:
            lines.append("## Abstract")
            lines.append(summary)

        markdown = "\n\n".join(lines).strip()
        markdown, truncated = truncate_markdown(markdown, max_chars)

        metrics: dict[str, Any] = {"upvotes": upvotes, "comments": num_comments}
        if isinstance(github_stars, int):
            metrics["github_stars"] = github_stars
        if arxiv_url:
            metrics["arxiv_url"] = arxiv_url
        if github_repo:
            metrics["github_repo"] = github_repo

        detail = SignalDetail(
            id=f"hf:paper:{paper_id}",
            source=self.name,
            title=title,
            url=hf_url,
            author=", ".join(authors[:5]) + (" et al." if len(authors) > 5 else ""),
            published_at=published_at,
            content_type="paper",
            tags=["paper", "ai"],
            metrics=metrics,
            markdown=markdown,
            truncated=truncated,
            media_urls=[],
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
