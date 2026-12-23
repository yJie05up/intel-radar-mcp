"""Offline unit tests for X, HN, Lobste.rs, GitHub Trending, Dev.to, Bluesky, Mastodon, and HF."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from intel_radar_mcp.config import ConfigManager
from intel_radar_mcp.models import RadarError
from intel_radar_mcp.providers.ai_research import HuggingFaceProvider
from intel_radar_mcp.providers.open_social import BlueskyProvider, MastodonProvider
from intel_radar_mcp.providers.tech_community import (
    DevToProvider,
    GitHubTrendingProvider,
    HackerNewsProvider,
    LobstersProvider,
)
from intel_radar_mcp.providers.x_thread_navigator import (
    XThreadNavigatorProvider,
    extract_thread_id,
    parse_topics,
)


class FakeFetcher:
    """Minimal offline HttpFetcher stub matching provider method contracts."""

    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = dict(responses)
        self.calls: list[dict[str, Any]] = []
        self.cache = None

    def _lookup(self, url: str) -> Any:
        if url in self.responses:
            return self.responses[url]
        for key, val in self.responses.items():
            if key in url:
                return val
        raise AssertionError(f"Unexpected URL fetched: {url}")

    async def fetch_text(
        self,
        url: str,
        *,
        ttl_sec: int,
        force_refresh: bool = False,
        headers: dict[str, str] | None = None,
        source: str | None = None,
        check_cf: bool = False,
    ) -> tuple[str, bool, float]:
        self.calls.append(
            {
                "kind": "text",
                "url": url,
                "ttl_sec": ttl_sec,
                "force_refresh": force_refresh,
                "headers": headers,
                "source": source,
                "check_cf": check_cf,
            }
        )
        val = self._lookup(url)
        if isinstance(val, BaseException):
            raise val
        return (str(val), False, 1700000000.0)

    async def fetch_json(
        self,
        url: str,
        *,
        ttl_sec: int,
        force_refresh: bool = False,
        headers: dict[str, str] | None = None,
        source: str | None = None,
    ) -> tuple[Any, bool, float]:
        self.calls.append(
            {
                "kind": "json",
                "url": url,
                "ttl_sec": ttl_sec,
                "force_refresh": force_refresh,
                "headers": headers,
                "source": source,
            }
        )
        val = self._lookup(url)
        if isinstance(val, BaseException):
            raise val
        return (val, False, 1700000000.0)


def _temp_config() -> tuple[tempfile.TemporaryDirectory[str], ConfigManager]:
    tmp = tempfile.TemporaryDirectory()
    cfg_path = Path(tmp.name) / "subscriptions.json"
    cfg_path.write_text("{}", encoding="utf-8")
    return tmp, ConfigManager(cfg_path)


class XThreadNavigatorProviderTest(unittest.IsolatedAsyncioTestCase):
    def test_extract_thread_id_and_exact_host(self) -> None:
        self.assertEqual(extract_thread_id("2135043503075835908"), "2135043503075835908")
        self.assertEqual(
            extract_thread_id("https://threadnavigator.com/thread/2135043503075835908/"),
            "2135043503075835908",
        )
        self.assertEqual(
            extract_thread_id("https://x.com/karpathy/status/2135043503075835908"),
            "2135043503075835908",
        )
        for bad in (
            "https://notx.com/karpathy/status/2135043503075835908",
            "https://evil-threadnavigator.com/thread/2135043503075835908/",
            "not-an-id",
        ):
            with self.assertRaises(RadarError) as ctx:
                extract_thread_id(bad)
            self.assertEqual(ctx.exception.code, "invalid_argument", msg=bad)

        tmp, cfg = _temp_config()
        try:
            provider = XThreadNavigatorProvider(cfg, FakeFetcher({}))
            self.assertTrue(provider.can_read("https://x.com/user/status/2135043503075835908"))
            self.assertFalse(provider.can_read("https://notx.com/user/status/2135043503075835908"))
            self.assertFalse(provider.can_read("12345678"))  # short HN-like numeric ID
        finally:
            tmp.cleanup()

    def test_parse_topics_with_icon_counts(self) -> None:
        html = """
        <main>
          <a href="/thread/topics/ai-ml/" class="card shadow">
            <span>🤖</span>
            <h2>AI &amp; Machine Learning</h2>
            <p>Models, agents, and research.</p>
            <span><i data-lucide="file-text"></i> 1,234 threads</span>
          </a>
        </main>"""
        topics = parse_topics(html)
        self.assertEqual(len(topics), 1)
        self.assertEqual(topics[0]["slug"], "ai-ml")
        self.assertEqual(topics[0]["count"], 1234)
        self.assertEqual(topics[0]["emoji"], "🤖")

    async def test_detail_v11_fixes_date_vs_clock_and_strict_max_chars(self) -> None:
        detail_clock_only = """
        <html>
          <head>
            <script type="application/ld+json">
              {"@type":"Article","headline":"JSON-LD Title","datePublished":"2025-12-20T10:00:00Z"}
            </script>
          </head>
          <body>
            <article id="thread" data-total-posts="2">
              <header>
                <h1>Deep Agent Architecture</h1>
                <a href="/author/karpathy/"><span>Andrej Karpathy</span><span>@karpathy</span></a>
                <span><i data-lucide="eye"></i> 1.2K</span>
                <span><i data-lucide="clock"></i> ~15 min read</span>
              </header>
              <article class="prose">
                <p>Alpha<!-- hidden -->beta<script>drop()</script>gamma</p>
                <p>Long body section """ + ("word " * 80) + """</p>
              </article>
            </article>
          </body>
        </html>"""

        detail_no_jsonld = """
        <html><body>
          <article id="thread">
            <header>
              <h1>Clock Only No Date</h1>
              <a href="/author/sama/"><span>Sam</span><span>@sama</span></a>
              <span><i data-lucide="clock"></i> ~15 min read</span>
            </header>
            <article class="prose"><p>Body text without calendar date.</p></article>
          </article>
        </body></html>"""

        detail_calendar = """
        <html><body>
          <article id="thread">
            <header>
              <h1>With Calendar</h1>
              <span><i data-lucide="calendar"></i> Dec 19, 2025</span>
              <span><i data-lucide="clock"></i> ~8 min read</span>
            </header>
            <article class="prose"><p>Has explicit calendar icon.</p></article>
          </article>
        </body></html>"""

        fetcher = FakeFetcher(
            {
                "https://threadnavigator.com/thread/111111111111/": detail_clock_only,
                "https://threadnavigator.com/thread/222222222222/": detail_no_jsonld,
                "https://threadnavigator.com/thread/333333333333/": detail_calendar,
            }
        )
        tmp, cfg = _temp_config()
        try:
            provider = XThreadNavigatorProvider(cfg, fetcher)
            d1, st1 = await provider.read_item("111111111111", max_chars=80)
            self.assertTrue(st1.ok)
            self.assertEqual(d1.published_at, "2025-12-20T10:00:00Z")
            self.assertEqual(d1.metrics["read_time"], "15 min read")
            self.assertEqual(d1.metrics["author_name"], "Andrej Karpathy")
            self.assertEqual(d1.author, "@karpathy")
            self.assertTrue(d1.truncated)
            self.assertLessEqual(len(d1.markdown), 80)

            d1_full, _ = await provider.read_item("111111111111", max_chars=5000)
            self.assertIn("Alphabeta", d1_full.markdown)
            self.assertIn("gamma", d1_full.markdown)
            self.assertNotIn("drop()", d1_full.markdown)

            # Without calendar/<time>/JSON-LD, published_at must remain None (NEVER "~15 min read")
            d2, _ = await provider.read_item("222222222222", max_chars=500)
            self.assertIsNone(d2.published_at)
            self.assertEqual(d2.metrics["read_time"], "15 min read")

            # Calendar icon provides published_at cleanly
            d3, _ = await provider.read_item("333333333333", max_chars=500)
            self.assertEqual(d3.published_at, "Dec 19, 2025")
            self.assertEqual(d3.metrics["read_time"], "8 min read")

            # All Thread Navigator fetches must pass check_cf=True
            self.assertTrue(all(call["check_cf"] is True for call in fetcher.calls))
        finally:
            tmp.cleanup()

    async def test_author_anchor_cards_generic_aria_rejection_and_backfill(self) -> None:
        author_html = """
        <main>
          <div class="card profile">
            <h1>Andrej Karpathy</h1>
            <span>@karpathy</span>
            <span>2 Unrolled Threads</span>
          </div>
          <a class="card" href="/thread/999999999999/" aria-label="Read thread by @karpathy">
            <div class="card-body">
              <span class="badge">Tech &amp; Development</span>
              <p>Fallback excerpt title from author card body.</p>
              <span><i data-lucide="eye"></i> 892</span>
            </div>
          </a>
        </main>"""
        fetcher = FakeFetcher({"https://threadnavigator.com/author/karpathy/": author_html})
        tmp, cfg = _temp_config()
        try:
            provider = XThreadNavigatorProvider(cfg, fetcher)
            profile, res = await provider.get_author(handle="@karpathy", limit=10)
            self.assertEqual(profile["total_threads"], 2)
            self.assertEqual(len(res.items), 1)
            item = res.items[0]
            self.assertEqual(item.title, "Fallback excerpt title from author card body.")
            self.assertEqual(item.author, "@karpathy")
            self.assertEqual(item.url, "https://x.com/karpathy/status/999999999999")
            self.assertIn("tech-development", item.tags)
            self.assertEqual(item.metrics["views"], 892)
            self.assertTrue(all(call["check_cf"] is True for call in fetcher.calls))
        finally:
            tmp.cleanup()

    async def test_feed_validation_and_empty_parse_error(self) -> None:
        fetcher = FakeFetcher({"https://threadnavigator.com/thread/?trending=true": "<main></main>"})
        tmp, cfg = _temp_config()
        try:
            provider = XThreadNavigatorProvider(cfg, fetcher)
            with self.assertRaises(RadarError) as ctx:
                await provider.fetch_feed(category="not-a-topic")
            self.assertEqual(ctx.exception.code, "invalid_argument")
            with self.assertRaises(RadarError) as ctx2:
                await provider.fetch_feed(content_type="podcast")
            self.assertEqual(ctx2.exception.code, "invalid_argument")
            with self.assertRaises(RadarError) as ctx3:
                await provider.fetch_feed(pages=1)
            self.assertEqual(ctx3.exception.code, "parse_error")
            with self.assertRaises(RadarError) as ctx4:
                await provider.search(query="   ")
            self.assertEqual(ctx4.exception.code, "invalid_argument")
        finally:
            tmp.cleanup()


class TechCommunityProvidersTest(unittest.IsolatedAsyncioTestCase):
    async def test_hacker_news_feed_search_and_resilient_read(self) -> None:
        feed_payload = {
            "hits": [
                {
                    "objectID": "40001",
                    "title": "Launch HN: Fast MCP",
                    "url": "https://fastmcp.example/article",
                    "author": "pg",
                    "points": 250,
                    "num_comments": 42,
                    "_tags": ["story", "front_page"],
                    "created_at": "2025-12-22T08:00:00Z",
                }
            ]
        }
        item_payload = {
            "id": 40001,
            "title": "Launch HN: Fast MCP",
            "url": "https://fastmcp.example/article",
            "author": "pg",
            "points": 250,
            "created_at": "2025-12-22T08:00:00Z",
            "children": [
                {
                    "id": 50001,
                    "author": "alice",
                    "text": "<p>Great tool!</p>",
                    "created_at": "2025-12-22T09:00:00Z",
                    "children": [
                        {
                            "id": 50002,
                            "author": "bob",
                            "text": "<p>Agreed.</p>",
                            "created_at": "2025-12-22T09:05:00Z",
                            "children": [],
                        }
                    ],
                }
            ],
        }
        fetcher = FakeFetcher(
            {
                "https://hn.algolia.com/api/v1/search?": feed_payload,
                "https://hn.algolia.com/api/v1/items/40001": item_payload,
                "https://fastmcp.example/article": RadarError("blocked", "403 forbidden", source="hn", status_code=403),
            }
        )
        tmp, cfg = _temp_config()
        try:
            hn = HackerNewsProvider(cfg, fetcher)
            res = await hn.fetch_feed(category="front_page", limit=5)
            self.assertTrue(res.status.ok)
            self.assertEqual(len(res.items), 1)
            self.assertEqual(res.items[0].url, "https://fastmcp.example/article")
            self.assertEqual(res.items[0].discussion_url, "https://news.ycombinator.com/item?id=40001")

            self.assertTrue(hn.can_read("hn:40001"))
            self.assertTrue(hn.can_read("https://news.ycombinator.com/item?id=40001"))
            self.assertFalse(hn.can_read("https://evil-news.ycombinator.com/item?id=40001"))

            # Linked article error must NOT drop HN comments
            detail, st = await hn.read_item("https://news.ycombinator.com/item?id=40001", include_comments=True)
            self.assertTrue(st.ok)
            self.assertEqual(len(detail.comments), 2)
            self.assertIn("Great tool!", detail.markdown)
            self.assertIsNotNone(detail.warning)
            self.assertIn("Linked article fetch skipped", detail.warning)

            detail_nc, _ = await hn.read_item("hn:40001", include_comments=False)
            self.assertEqual(detail_nc.comments, [])
        finally:
            tmp.cleanup()

    async def test_lobsters_github_and_devto(self) -> None:
        lob_data = [
            {
                "short_id": "abc123",
                "title": "Rust Memory Model",
                "url": "https://rust.example/mem",
                "comments_url": "https://lobste.rs/s/abc123",
                "score": 55,
                "comment_count": 12,
                "submitter_user": {"username": "jdoe"},
                "tags": ["rust"],
                "created_at": "2025-12-22T08:00:00Z",
            },
            {
                "short_id": "def456",
                "title": "SQLite Internals",
                "url": "",
                "comments_url": "https://lobste.rs/s/def456",
                "score": 30,
                "comment_count": 4,
                "submitter_user": "alice",
                "tags": ["databases"],
            },
        ]
        gh_html = """
        <main>
          <article class="Box-row">
            <!-- comment node safety -->
            <h2><a href="/org/repo-one">org / repo-one</a></h2>
            <p>Fast agent framework</p>
            <span itemprop="programmingLanguage">Python</span>
            <a href="/org/repo-one/stargazers">12,345</a>
            <a href="/org/repo-one/forks">678</a>
            <span class="float-sm-right">420 stars today</span>
          </article>
          <article class="Box-row">
            <h2><a href="/org/repo-two">org / repo-two</a></h2>
            <p>Fallback total stars</p>
            <a href="/org/repo-two/stargazers">5,000</a>
          </article>
        </main>"""
        devto_data = [
            {
                "id": 101,
                "title": "Python MCP Patterns",
                "canonical_url": "https://blog.example/mcp",
                "url": "https://dev.to/u/mcp",
                "user": {"username": "devu"},
                "tag_list": ["python", "ai"],
                "positive_reactions_count": 88,
                "comments_count": 9,
                "description": "Building reliable MCP servers",
                "published_at": "2025-12-22T07:00:00Z",
            }
        ]
        fetcher = FakeFetcher(
            {
                "https://lobste.rs/hottest.json": lob_data,
                "https://github.com/trending/python?since=weekly": gh_html,
                "https://dev.to/api/articles?top=7&per_page=30&tag=python": devto_data,
                "https://dev.to/api/articles?top=7&per_page=100": devto_data,
                "https://dev.to/api/articles?top=7&per_page=30&tag=mcp": RadarError("http_error", "timeout"),
            }
        )
        tmp, cfg = _temp_config()
        try:
            lob = LobstersProvider(cfg, fetcher)
            lres = await lob.fetch_feed(pages=1, limit=5)
            self.assertEqual(len(lres.items), 2)
            self.assertEqual(lres.items[0].author, "jdoe")
            self.assertEqual(lres.items[1].author, "alice")
            with self.assertRaises(RadarError):
                await lob.fetch_feed(category="bad/tag")

            gh = GitHubTrendingProvider(cfg, fetcher)
            gres = await gh.fetch_feed(category="python", timeframe="weekly", limit=5)
            self.assertEqual(len(gres.items), 2)
            self.assertEqual(gres.items[0].title, "org/repo-one")
            self.assertEqual(gres.items[0].metrics["stars_period"], 420)
            self.assertGreater(gres.items[1].signal_score, 0.0)
            with self.assertRaises(RadarError):
                await gh.fetch_feed(category="bad lang!")

            devto = DevToProvider(cfg, fetcher)
            dres = await devto.fetch_feed(category="python", limit=5)
            self.assertEqual(len(dres.items), 1)
            sres = await devto.search(query="mcp", days=7, limit=5)
            self.assertEqual(len(sres.items), 1)
            self.assertEqual(sres.items[0].canonical_url, "https://blog.example/mcp")
        finally:
            tmp.cleanup()


class OpenSocialAndHuggingFaceTest(unittest.IsolatedAsyncioTestCase):
    async def test_bluesky_feeds_search_error_envelope_and_read(self) -> None:
        feed_data = {
            "feed": [
                {
                    "post": {
                        "uri": "at://did:plc:abc/app.bsky.feed.post/xyz",
                        "author": {"handle": "alice.bsky.social", "displayName": "Alice"},
                        "record": {"text": "Cool AI post\nMore details", "createdAt": "2025-12-22T09:00:00Z"},
                        "likeCount": 120,
                        "repostCount": 30,
                        "replyCount": 5,
                        "quoteCount": 2,
                        "embed": {"external": {"uri": "https://example.com/ai", "title": "AI Post"}},
                    }
                }
            ]
        }
        trends_data = {
            "trends": [{"topic": "AI Agents", "displayName": "AI Agents", "postCount": 1200, "link": "/search?q=AI"}]
        }
        thread_data = {
            "thread": {
                "post": feed_data["feed"][0]["post"],
                "replies": [
                    {
                        "post": {
                            "uri": "at://did:plc:def/app.bsky.feed.post/r1",
                            "author": {"handle": "bob.bsky.social"},
                            "record": {"text": "Nice find!"},
                        }
                    }
                ],
            }
        }
        fetcher = FakeFetcher(
            {
                "app.bsky.feed.getFeed": feed_data,
                "app.bsky.unspecced.getTrends": trends_data,
                "app.bsky.feed.searchPosts": RadarError("blocked", "403 auth required", source="bsky", status_code=403),
                "com.atproto.identity.resolveHandle": {"did": "did:plc:abc"},
                "app.bsky.feed.getPostThread": thread_data,
            }
        )
        tmp, cfg = _temp_config()
        try:
            bsky = BlueskyProvider(cfg, fetcher)
            res = await bsky.fetch_feed(category="whats-hot", limit=5)
            self.assertTrue(res.status.ok)
            self.assertEqual(res.items[0].url, "https://bsky.app/profile/alice.bsky.social/post/xyz")
            self.assertEqual(res.items[0].extra["external_url"], "https://example.com/ai")

            tres = await bsky.fetch_feed(category="trends", limit=5)
            self.assertEqual(tres.items[0].title, "AI Agents")

            # Search 403 must return ok=False envelope without raising
            sres = await bsky.search(query="agents")
            self.assertFalse(sres.status.ok)
            self.assertEqual(sres.status.error["code"], "blocked")
            self.assertIsNotNone(sres.status.warning)

            self.assertTrue(bsky.can_read("https://bsky.app/profile/alice.bsky.social/post/xyz"))
            self.assertTrue(bsky.can_read("at://did:plc:abc/app.bsky.feed.post/xyz"))
            self.assertFalse(bsky.can_read("https://evil-bsky.app/profile/a/post/xyz"))

            detail, dst = await bsky.read_item("https://bsky.app/profile/alice.bsky.social/post/xyz", max_chars=2000)
            self.assertTrue(dst.ok)
            self.assertIn("Nice find!", detail.markdown)
            self.assertEqual(len(detail.comments), 1)
        finally:
            tmp.cleanup()

    async def test_mastodon_multi_instance_isolation_and_external_links(self) -> None:
        links_payload = [
            {
                "url": "https://fastmcp.example/article",
                "title": "Fast MCP Guide",
                "description": "Shared across Fediverse",
                "provider_name": "Example",
                "history": [{"uses": "40", "accounts": "25"}],
            }
        ]
        fetcher = FakeFetcher(
            {
                "https://sigmoid.social/api/v1/trends/links": links_payload,
                "https://hachyderm.io/api/v1/trends/links": RadarError("http_error", "500 boom", status_code=500),
            }
        )
        tmp, cfg = _temp_config()
        try:
            masto = MastodonProvider(cfg, fetcher)
            res = await masto.fetch_feed(category="links", limit=10)
            self.assertTrue(res.status.ok)
            self.assertEqual(len(res.items), 1)
            self.assertEqual(res.items[0].url, "https://fastmcp.example/article")
            self.assertIn("hachyderm.io", res.status.warning)

            with self.assertRaises(RadarError):
                await masto.fetch_feed(category="invalid")
        finally:
            tmp.cleanup()

    async def test_huggingface_papers_models_partial_failure_and_read(self) -> None:
        papers_payload = [
            {
                "paper": {
                    "id": "2512.12345",
                    "title": "Sparse Attention Scaling",
                    "authors": [{"name": "Alice"}, {"name": "Bob"}],
                    "ai_summary": "A concise summary.",
                    "summary": "Full abstract text.",
                    "upvotes": 140,
                    "githubRepo": "https://github.com/org/sparse",
                    "githubStars": 900,
                    "publishedAt": "2025-12-21T00:00:00Z",
                },
                "numComments": 7,
            }
        ]
        fetcher = FakeFetcher(
            {
                "https://huggingface.co/api/daily_papers?limit=30": papers_payload,
                "https://huggingface.co/api/models?": RadarError("http_error", "503 down", status_code=503),
                "https://huggingface.co/api/papers/2512.12345": papers_payload[0],
            }
        )
        tmp, cfg = _temp_config()
        try:
            hf = HuggingFaceProvider(cfg, fetcher)
            res = await hf.fetch_feed(limit=10)
            self.assertTrue(res.status.ok)
            self.assertEqual(len(res.items), 1)
            self.assertEqual(res.items[0].url, "https://huggingface.co/papers/2512.12345")
            self.assertEqual(res.items[0].extra["arxiv_url"], "https://arxiv.org/abs/2512.12345")
            self.assertIn("hf:models failed", res.status.warning)

            self.assertTrue(hf.can_read("https://huggingface.co/papers/2512.12345"))
            self.assertTrue(hf.can_read("2512.12345"))
            self.assertFalse(hf.can_read("https://huggingface.co/meta-llama/Llama-3"))

            detail, dst = await hf.read_item("https://huggingface.co/papers/2512.12345", max_chars=200)
            self.assertTrue(dst.ok)
            self.assertIn("Sparse Attention Scaling", detail.markdown)
            self.assertLessEqual(len(detail.markdown), 200)
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
