"""Tech community providers: Hacker News, Lobste.rs, GitHub Trending, and Dev.to."""

from __future__ import annotations

import html as html_mod
import re
import time
from typing import Any
from urllib.parse import parse_qs, quote, quote_plus, urlparse

from lxml import etree, html as lxml_html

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

_HN_ALGOLIA_BASE = "https://hn.algolia.com/api/v1"
_HN_ITEM_URL = "https://news.ycombinator.com/item?id={id}"
_HN_HOSTS = ("news.ycombinator.com",)
_HN_FEED_TTL = 900
_HN_ITEM_TTL = 7200
_HN_POINTS_SCALE = 500.0
_HN_MAX_COMMENTS = 20

_LOBSTERS_TTL = 1200
_LOBSTERS_SCALE = 100.0
_LOBSTERS_SLUG_RE = re.compile(r"^[a-z0-9_+-]+$", re.IGNORECASE)

_GITHUB_TTL = 3600
_GITHUB_STARS_PERIOD_SCALE = 500.0
_GITHUB_TOTAL_STARS_SCALE = 20000.0
_GITHUB_LANG_RE = re.compile(r"^[A-Za-z0-9_+#.-]+$")
_PERIOD_STARS_RE = re.compile(
    r"([\d,]+)\s+stars?\s+(?:today|this\s+week|this\s+month)",
    re.IGNORECASE,
)

_DEVTO_TTL = 1800
_DEVTO_SCALE = 200.0


def _ws(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", text).strip()


def _parse_int(text: str | None) -> int:
    if not text:
        return 0
    digits = re.sub(r"[^\d]", "", text)
    return int(digits) if digits else 0


def _hour_bucket_cutoff(seconds_ago: int) -> int:
    now_bucket = int(time.time() // 3600) * 3600
    return max(0, now_bucket - seconds_ago)


def _strip_html_plain(raw_html: str | None, max_chars: int = 800) -> str:
    if not raw_html:
        return ""
    md, _, _ = html_to_markdown(html_mod.unescape(raw_html), max_chars=max_chars)
    return md


def _extract_hn_id(url_or_id: str) -> str | None:
    if not isinstance(url_or_id, str):
        return None
    raw = url_or_id.strip()
    if not raw:
        return None
    m_pref = re.fullmatch(r"hn:(\d+)", raw, re.IGNORECASE)
    if m_pref:
        return m_pref.group(1)
    if raw.isdigit():
        return raw
    parsed = urlparse(raw)
    if is_exact_host((parsed.hostname or "").lower(), _HN_HOSTS):
        qs = parse_qs(parsed.query)
        vals = qs.get("id")
        if vals and vals[0].strip().isdigit():
            return vals[0].strip()
    return None


def _flatten_hn_comments(
    children: list[dict[str, Any]] | None,
    *,
    max_comments: int = _HN_MAX_COMMENTS,
    max_depth: int = 2,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []

    def _walk(nodes: list[dict[str, Any]], depth: int) -> None:
        if len(collected) >= max_comments or depth > max_depth:
            return
        for node in nodes:
            if len(collected) >= max_comments:
                return
            if not isinstance(node, dict):
                continue
            raw_text = node.get("text")
            if not raw_text or not str(raw_text).strip():
                continue
            clean_text, _, _ = html_to_markdown(str(raw_text), max_chars=1800)
            if not clean_text.strip():
                continue
            collected.append(
                {
                    "id": str(node.get("id") or ""),
                    "author": str(node.get("author") or "unknown"),
                    "text": clean_text.strip(),
                    "created_at": node.get("created_at"),
                    "depth": depth,
                }
            )
            sub = node.get("children")
            if isinstance(sub, list) and sub and depth < max_depth:
                _walk(sub, depth + 1)

    if isinstance(children, list):
        _walk(children, 0)
    return collected


class HackerNewsProvider(BaseProvider):
    """Fetch Hacker News stories, search results, and full comment threads via Algolia API."""

    name = "hn"
    display_name = "Hacker News"
    category = "tech"
    supports_search = True
    supports_read = True

    def __init__(self, config: ConfigManager, fetcher: HttpFetcher) -> None:
        self.config = config
        self.fetcher = fetcher

    def _hit_to_signal(self, hit: dict[str, Any]) -> SignalItem | None:
        object_id = str(hit.get("objectID") or "").strip()
        if not object_id:
            return None
        title = _ws(hit.get("title") or hit.get("story_title"))
        if not title:
            return None
        discussion_url = _HN_ITEM_URL.format(id=object_id)
        story_url = str(hit.get("url") or "").strip()
        primary_url = story_url or discussion_url
        points = int(hit.get("points") or 0)
        num_comments = int(hit.get("num_comments") or 0)
        raw_tags = hit.get("_tags") or []
        tags = [
            str(t)
            for t in raw_tags
            if isinstance(t, str)
            and t in ("ask_hn", "show_hn", "poll", "job", "front_page")
        ]
        content_type = "ask" if "ask_hn" in tags else ("show" if "show_hn" in tags else "story")
        summary = _strip_html_plain(hit.get("story_text"), max_chars=500)
        score = normalize_signal_score(points, _HN_POINTS_SCALE)

        return SignalItem(
            id=f"hn:{object_id}",
            source=self.name,
            title=title,
            url=primary_url,
            canonical_url=canonicalize_url(primary_url),
            discussion_url=discussion_url,
            author=str(hit.get("author") or ""),
            summary=summary,
            published_at=hit.get("created_at"),
            content_type=content_type,
            tags=tags,
            metrics={"points": points, "comments": num_comments},
            signal_score=score,
            consensus_count=1,
            matched_sources=[self.name],
            extra={"object_id": object_id},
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
        del content_type
        limit = max(1, min(100, int(limit)))
        pages = max(1, min(4, int(pages)))
        hits_per_page = min(100, max(30, limit * pages))
        threshold = max(0.0, float(min_score))

        cat = (category or "").strip().lower()
        endpoint = "search_by_date" if (sort_by or "").strip().lower() == "date" or cat in ("new", "newest") else "search"
        tag = "front_page"
        if cat in ("ask", "ask_hn"):
            tag = "ask_hn"
        elif cat in ("show", "show_hn"):
            tag = "show_hn"
        elif cat in ("story", "stories", "new", "newest"):
            tag = "story"

        params = [f"tags={tag}", f"hitsPerPage={hits_per_page}"]
        tf = (timeframe or "daily").strip().lower()
        if tf == "daily":
            params.append(f"numericFilters=created_at_i>{_hour_bucket_cutoff(86400)}")
        elif tf == "weekly":
            params.append(f"numericFilters=created_at_i>{_hour_bucket_cutoff(7 * 86400)}")
        elif tf == "monthly":
            params.append(f"numericFilters=created_at_i>{_hour_bucket_cutoff(30 * 86400)}")

        url = f"{_HN_ALGOLIA_BASE}/{endpoint}?{'&'.join(params)}"
        data, cache_hit, fetched_at = await self.fetcher.fetch_json(
            url,
            ttl_sec=_HN_FEED_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        hits = data.get("hits", []) if isinstance(data, dict) else []
        items: list[SignalItem] = []
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            item = self._hit_to_signal(hit)
            if item and item.signal_score >= threshold:
                items.append(item)

        if (sort_by or "score").strip().lower() == "date":
            items.sort(key=lambda it: (it.published_at or "", it.signal_score), reverse=True)
        else:
            items.sort(key=lambda it: (-it.signal_score, -int(it.metrics.get("points", 0))))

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
        clean_query = (query or "").strip()
        if not clean_query:
            raise RadarError("invalid_argument", "query must not be empty", source=self.name)
        limit = max(1, min(100, int(limit)))
        threshold = max(0.0, float(min_score))

        tag = "story"
        if topic:
            t_low = topic.strip().lower()
            if t_low in ("ask_hn", "show_hn", "front_page", "poll"):
                tag = t_low

        params = [f"query={quote_plus(clean_query)}", f"tags={tag}", "hitsPerPage=30"]
        if days and int(days) > 0:
            cutoff = _hour_bucket_cutoff(int(days) * 86400)
            params.append(f"numericFilters=created_at_i>{cutoff}")

        url = f"{_HN_ALGOLIA_BASE}/search?{'&'.join(params)}"
        data, cache_hit, fetched_at = await self.fetcher.fetch_json(
            url,
            ttl_sec=_HN_FEED_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        hits = data.get("hits", []) if isinstance(data, dict) else []
        items: list[SignalItem] = []
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            item = self._hit_to_signal(hit)
            if item and item.signal_score >= threshold:
                items.append(item)

        items.sort(key=lambda it: (-it.signal_score, -int(it.metrics.get("points", 0))))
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

    def can_read(self, url_or_id: str) -> bool:
        if not isinstance(url_or_id, str):
            return False
        raw = url_or_id.strip()
        if re.fullmatch(r"hn:\d+", raw, re.IGNORECASE):
            return True
        parsed = urlparse(raw)
        if is_exact_host((parsed.hostname or "").lower(), _HN_HOSTS):
            vals = parse_qs(parsed.query).get("id")
            return bool(vals and vals[0].strip().isdigit())
        return False

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        item_id = _extract_hn_id(url_or_id)
        if not item_id:
            raise RadarError(
                "invalid_argument",
                f"Invalid Hacker News item ID or URL: {url_or_id!r}",
                source=self.name,
            )
        max_chars = int(max_chars)
        if max_chars <= 0:
            raise RadarError("invalid_argument", "max_chars must be > 0", source=self.name)

        api_url = f"{_HN_ALGOLIA_BASE}/items/{item_id}"
        data, cache_hit, fetched_at = await self.fetcher.fetch_json(
            api_url,
            ttl_sec=_HN_ITEM_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        if not isinstance(data, dict):
            raise RadarError("parse_error", "Unexpected HN item JSON payload", source=self.name, url=api_url)

        title = _ws(data.get("title") or f"HN item {item_id}")
        author = str(data.get("author") or "")
        points = int(data.get("points") or 0)
        discussion_url = _HN_ITEM_URL.format(id=item_id)
        linked_url = str(data.get("url") or "").strip()
        sections: list[str] = [f"# {title}", f"- Hacker News: {discussion_url}"]
        if linked_url:
            sections.append(f"- Source URL: {linked_url}")
        sections.append(f"- Author: {author or 'unknown'} | Points: {points}")

        media_urls: list[str] = []
        warnings: list[str] = []

        raw_story_text = data.get("text")
        if raw_story_text:
            story_md, story_media, _ = html_to_markdown(str(raw_story_text), max_chars=max(1000, max_chars // 2))
            media_urls.extend(story_media)
            if story_md.strip():
                sections.append("## Post")
                sections.append(story_md.strip())

        if linked_url and linked_url.startswith(("http://", "https://")):
            linked_host = (urlparse(linked_url).hostname or "").lower()
            if is_exact_host(linked_host, ("reddit.com", "redd.it")):
                warnings.append("Linked Reddit article fetch skipped (OAuth2 required).")
            elif not is_exact_host(linked_host, _HN_HOSTS):
                try:
                    article_html, _, _ = await self.fetcher.fetch_text(
                        linked_url,
                        ttl_sec=_HN_ITEM_TTL,
                        force_refresh=force_refresh,
                        source=self.name,
                    )
                    article_budget = max(2000, max_chars - 5000) if include_comments else max(2000, max_chars - 1000)
                    article_md, art_media, _ = html_to_markdown(
                        article_html,
                        base_url=linked_url,
                        max_chars=article_budget,
                    )
                    for m in art_media:
                        if m not in media_urls:
                            media_urls.append(m)
                    if article_md.strip():
                        sections.append("## Linked Article")
                        sections.append(article_md.strip())
                except Exception as exc:
                    warnings.append(f"Linked article fetch skipped: {exc}")

        comments: list[dict[str, Any]] = []
        if include_comments:
            comments = _flatten_hn_comments(data.get("children"), max_comments=_HN_MAX_COMMENTS)
            if comments:
                sections.append("## Top Comments")
                for c in comments:
                    indent = "  " * int(c.get("depth", 0))
                    sections.append(f"{indent}- **{c['author']}**: {c['text']}")

        markdown = "\n\n".join(sections).strip()
        markdown, truncated = truncate_markdown(markdown, max_chars)
        warning_text = " | ".join(warnings) if warnings else None

        detail = SignalDetail(
            id=f"hn:{item_id}",
            source=self.name,
            title=title,
            url=linked_url or discussion_url,
            author=author,
            published_at=data.get("created_at"),
            content_type="discussion",
            tags=[],
            metrics={"points": points, "comments": len(comments), "discussion_url": discussion_url},
            markdown=markdown,
            truncated=truncated,
            media_urls=media_urls,
            comments=comments,
            warning=warning_text,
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
                warning=warning_text,
            ),
        )


class LobstersProvider(BaseProvider):
    """Fetch Lobste.rs hottest stories or tag feeds."""

    name = "lobsters"
    display_name = "Lobste.rs"
    category = "tech"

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
        del content_type, timeframe
        limit = max(1, min(100, int(limit)))
        pages = max(1, min(3, int(pages)))
        threshold = max(0.0, float(min_score))

        cat = (category or "").strip().lower()
        if not cat or cat in ("hottest", "hot", "all"):
            base_url = "https://lobste.rs/hottest.json"
        elif cat in ("newest", "new"):
            base_url = "https://lobste.rs/newest.json"
        elif cat == "active":
            base_url = "https://lobste.rs/active.json"
        else:
            if not _LOBSTERS_SLUG_RE.fullmatch(cat):
                raise RadarError(
                    "invalid_argument",
                    f"Invalid Lobste.rs tag {category!r}",
                    source=self.name,
                )
            base_url = f"https://lobste.rs/t/{quote(cat, safe='')}.json"

        items: list[SignalItem] = []
        seen_ids: set[str] = set()
        source_urls: list[str] = []
        all_cache_hit = True
        latest_fetched_at = 0.0

        for page_num in range(1, pages + 1):
            url = base_url if page_num == 1 else f"{base_url}?page={page_num}"
            data, hit, fetched_at = await self.fetcher.fetch_json(
                url,
                ttl_sec=_LOBSTERS_TTL,
                force_refresh=force_refresh,
                source=self.name,
            )
            source_urls.append(url)
            all_cache_hit = all_cache_hit and hit
            latest_fetched_at = max(latest_fetched_at, fetched_at)

            if not isinstance(data, list) or not data:
                break

            for entry in data:
                if not isinstance(entry, dict):
                    continue
                short_id = str(entry.get("short_id") or "").strip()
                if not short_id or short_id in seen_ids:
                    continue
                seen_ids.add(short_id)
                title = _ws(entry.get("title"))
                if not title:
                    continue
                discussion_url = str(entry.get("comments_url") or f"https://lobste.rs/s/{short_id}")
                primary_url = str(entry.get("url") or "").strip() or discussion_url
                raw_score = int(entry.get("score") or 0)
                comments = int(entry.get("comment_count") or 0)
                submitter = entry.get("submitter_user")
                author = submitter.get("username", "") if isinstance(submitter, dict) else str(submitter or "")
                score = normalize_signal_score(raw_score, _LOBSTERS_SCALE)
                if score < threshold:
                    continue

                items.append(
                    SignalItem(
                        id=f"lobsters:{short_id}",
                        source=self.name,
                        title=title,
                        url=primary_url,
                        canonical_url=canonicalize_url(primary_url),
                        discussion_url=discussion_url,
                        author=author,
                        summary=_strip_html_plain(entry.get("description"), max_chars=400),
                        published_at=entry.get("created_at"),
                        content_type="story",
                        tags=[str(t) for t in (entry.get("tags") or []) if isinstance(t, str)],
                        metrics={"score": raw_score, "comments": comments},
                        signal_score=score,
                        consensus_count=1,
                        matched_sources=[self.name],
                        extra={"short_id": short_id},
                    )
                )

        if (sort_by or "score").strip().lower() == "date":
            items.sort(key=lambda it: (it.published_at or "", it.signal_score), reverse=True)
        else:
            items.sort(key=lambda it: (-it.signal_score, -int(it.metrics.get("score", 0))))

        selected = items[:limit]
        return ProviderFetchResult(
            items=selected,
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=all_cache_hit,
                item_count=len(selected),
                fetched_at=latest_fetched_at or time.time(),
            ),
            source_urls=source_urls,
        )


def _parse_github_trending(raw_html: str, *, since: str, url: str) -> list[SignalItem]:
    if not raw_html or not raw_html.strip():
        raise RadarError("parse_error", "Empty GitHub Trending HTML", source="github", url=url)
    try:
        doc = lxml_html.fromstring(raw_html)
    except (ValueError, etree.ParserError) as exc:
        raise RadarError("parse_error", f"Failed to parse GitHub Trending HTML: {exc}", source="github", url=url) from exc

    rows = doc.xpath('//article[contains(concat(" ", normalize-space(@class), " "), " Box-row ")]')
    if not rows:
        raise RadarError(
            "parse_error",
            "No <article class='Box-row'> repositories found on GitHub Trending",
            source="github",
            url=url,
        )

    items: list[SignalItem] = []
    for rank, row in enumerate(rows, start=1):
        if not isinstance(row.tag, str):
            continue
        link_els = row.xpath(".//h2//a[@href]")
        if not link_els:
            continue
        href = (link_els[0].get("href") or "").strip().strip("/")
        if not href or "/" not in href:
            continue
        repo_slug = "/".join(part.strip() for part in href.split("/")[:2])
        owner = repo_slug.split("/")[0]
        repo_url = f"https://github.com/{repo_slug}"

        desc_els = row.xpath(".//p")
        description = _ws("".join(desc_els[0].itertext())) if desc_els else ""

        lang_els = row.xpath('.//span[@itemprop="programmingLanguage"]')
        language = _ws("".join(lang_els[0].itertext())) if lang_els else ""

        star_links = row.xpath('.//a[contains(@href, "/stargazers")]')
        total_stars = _parse_int("".join(star_links[0].itertext())) if star_links else 0

        fork_links = row.xpath('.//a[contains(@href, "/forks")]')
        forks = _parse_int("".join(fork_links[0].itertext())) if fork_links else 0

        stars_period = 0
        period_spans = row.xpath('.//span[contains(concat(" ", normalize-space(@class), " "), " float-sm-right ")]')
        if period_spans:
            stars_period = _parse_int("".join(period_spans[0].itertext()))
        if stars_period == 0:
            row_text = _ws("".join(row.itertext()))
            m_period = _PERIOD_STARS_RE.search(row_text)
            if m_period:
                stars_period = _parse_int(m_period.group(1))

        score = (
            normalize_signal_score(stars_period, _GITHUB_STARS_PERIOD_SCALE)
            if stars_period > 0
            else normalize_signal_score(total_stars, _GITHUB_TOTAL_STARS_SCALE)
        )
        tags = [language.lower()] if language else []

        items.append(
            SignalItem(
                id=f"github:{repo_slug}",
                source="github",
                title=repo_slug,
                url=repo_url,
                canonical_url=canonicalize_url(repo_url),
                discussion_url=repo_url,
                author=owner,
                summary=description,
                published_at=None,
                content_type="repo",
                tags=tags,
                metrics={
                    "stars_period": stars_period,
                    "total_stars": total_stars,
                    "forks": forks,
                    "language": language,
                    "since": since,
                },
                signal_score=score,
                consensus_count=1,
                matched_sources=["github"],
                extra={"rank": rank, "since": since},
            )
        )
    return items


class GitHubTrendingProvider(BaseProvider):
    """Fetch GitHub Trending repositories."""

    name = "github"
    display_name = "GitHub Trending"
    category = "tech"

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
        pages: int = 1,
        limit: int = 15,
        sort_by: str = "score",
        force_refresh: bool = False,
    ) -> ProviderFetchResult:
        del content_type, pages
        tf = (timeframe or "daily").strip().lower()
        since = tf if tf in ("daily", "weekly", "monthly") else "daily"
        limit = max(1, min(50, int(limit)))
        threshold = max(0.0, float(min_score))

        lang = (category or "").strip()
        if lang and lang.lower() != "all":
            if not _GITHUB_LANG_RE.fullmatch(lang):
                raise RadarError(
                    "invalid_argument",
                    f"Invalid GitHub Trending language {category!r}",
                    source=self.name,
                )
            url = f"https://github.com/trending/{quote(lang.lower(), safe='')}?since={since}"
        else:
            url = f"https://github.com/trending?since={since}"

        raw_html, cache_hit, fetched_at = await self.fetcher.fetch_text(
            url,
            ttl_sec=_GITHUB_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        items = _parse_github_trending(raw_html, since=since, url=url)
        items = [it for it in items if it.signal_score >= threshold]

        if (sort_by or "score").strip().lower() == "rank":
            items.sort(key=lambda it: int(it.extra.get("rank", 999)))
        else:
            items.sort(
                key=lambda it: (
                    -it.signal_score,
                    -int(it.metrics.get("stars_period", 0)),
                    int(it.extra.get("rank", 999)),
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


class DevToProvider(BaseProvider):
    """Fetch top and searchable articles from the Dev.to public API."""

    name = "devto"
    display_name = "Dev.to"
    category = "tech"
    supports_search = True

    def __init__(self, config: ConfigManager, fetcher: HttpFetcher) -> None:
        self.config = config
        self.fetcher = fetcher

    def _article_to_signal(self, article: dict[str, Any]) -> SignalItem | None:
        art_id = article.get("id")
        title = _ws(article.get("title"))
        url = str(article.get("canonical_url") or article.get("url") or "").strip()
        devto_url = str(article.get("url") or url).strip()
        if not title or not url:
            return None
        user = article.get("user") or {}
        author = str(user.get("username") or user.get("name") or "") if isinstance(user, dict) else ""
        raw_tags = article.get("tag_list") or article.get("tags") or []
        if isinstance(raw_tags, str):
            tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
        elif isinstance(raw_tags, list):
            tags = [str(t).strip() for t in raw_tags if str(t).strip()]
        else:
            tags = []
        reactions = int(article.get("positive_reactions_count") or article.get("public_reactions_count") or 0)
        comments = int(article.get("comments_count") or 0)
        reading_time = int(article.get("reading_time_minutes") or 0)
        score = normalize_signal_score(reactions, _DEVTO_SCALE)

        return SignalItem(
            id=f"devto:{art_id or url}",
            source=self.name,
            title=title,
            url=url,
            canonical_url=canonicalize_url(url),
            discussion_url=devto_url,
            author=author,
            summary=_ws(article.get("description")),
            published_at=article.get("published_at") or article.get("published_timestamp"),
            content_type="article",
            tags=tags,
            metrics={
                "reactions": reactions,
                "comments": comments,
                "reading_time_minutes": reading_time,
            },
            signal_score=score,
            consensus_count=1,
            matched_sources=[self.name],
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
        del content_type, pages
        limit = max(1, min(100, int(limit)))
        threshold = max(0.0, float(min_score))
        tf = (timeframe or "daily").strip().lower()
        top_days = 30 if tf == "monthly" else (365 if tf == "all" else 7)

        url = f"https://dev.to/api/articles?top={top_days}&per_page=30"
        cat = (category or "").strip().lower()
        if cat and cat != "all":
            url += f"&tag={quote_plus(cat)}"

        data, cache_hit, fetched_at = await self.fetcher.fetch_json(
            url,
            ttl_sec=_DEVTO_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        entries = data if isinstance(data, list) else []
        items: list[SignalItem] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            item = self._article_to_signal(entry)
            if item and item.signal_score >= threshold:
                items.append(item)

        if (sort_by or "score").strip().lower() == "date":
            items.sort(key=lambda it: (it.published_at or "", it.signal_score), reverse=True)
        else:
            items.sort(key=lambda it: (-it.signal_score, -int(it.metrics.get("reactions", 0))))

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
        del topic
        clean_query = (query or "").strip()
        if not clean_query:
            raise RadarError("invalid_argument", "query must not be empty", source=self.name)
        limit = max(1, min(100, int(limit)))
        threshold = max(0.0, float(min_score))
        top_days = max(7, min(365, int(days))) if days else 30

        q_low = clean_query.lower()
        q_tokens = [tok for tok in re.split(r"\s+", q_low) if tok]
        source_urls: list[str] = []
        all_cache_hit = True
        latest_fetched_at = 0.0
        seen_ids: set[str] = set()
        candidates: list[SignalItem] = []

        url_main = f"https://dev.to/api/articles?top={top_days}&per_page=100"
        data, hit, fetched_at = await self.fetcher.fetch_json(
            url_main,
            ttl_sec=_DEVTO_TTL,
            force_refresh=force_refresh,
            source=self.name,
        )
        source_urls.append(url_main)
        all_cache_hit = all_cache_hit and hit
        latest_fetched_at = max(latest_fetched_at, fetched_at)

        for entry in (data if isinstance(data, list) else []):
            if not isinstance(entry, dict):
                continue
            item = self._article_to_signal(entry)
            if not item or item.id in seen_ids:
                continue
            haystack = " ".join([item.title, item.summary, " ".join(item.tags)]).lower()
            if q_low in haystack or (q_tokens and all(tok in haystack for tok in q_tokens)):
                seen_ids.add(item.id)
                candidates.append(item)

        if len(candidates) < limit and re.fullmatch(r"[a-z0-9]+", q_low):
            url_tag = f"https://dev.to/api/articles?top={top_days}&per_page=30&tag={quote_plus(q_low)}"
            try:
                tag_data, hit2, fetched_at2 = await self.fetcher.fetch_json(
                    url_tag,
                    ttl_sec=_DEVTO_TTL,
                    force_refresh=force_refresh,
                    source=self.name,
                )
                source_urls.append(url_tag)
                all_cache_hit = all_cache_hit and hit2
                latest_fetched_at = max(latest_fetched_at, fetched_at2)
                for entry in (tag_data if isinstance(tag_data, list) else []):
                    if not isinstance(entry, dict):
                        continue
                    item = self._article_to_signal(entry)
                    if item and item.id not in seen_ids:
                        seen_ids.add(item.id)
                        candidates.append(item)
            except Exception:
                pass

        items = [it for it in candidates if it.signal_score >= threshold]
        items.sort(key=lambda it: (-it.signal_score, -int(it.metrics.get("reactions", 0))))
        selected = items[:limit]
        return ProviderFetchResult(
            items=selected,
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=all_cache_hit,
                item_count=len(selected),
                fetched_at=latest_fetched_at or time.time(),
            ),
            source_urls=source_urls,
        )
