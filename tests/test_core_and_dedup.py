"""Offline unit tests for models, config, http_base, and dedup modules."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from intel_radar_mcp.config import ConfigManager, DEFAULT_SUBSCRIPTIONS
from intel_radar_mcp.dedup import (
    apply_filters,
    canonicalize_url,
    dedup_and_rank,
    is_exact_host,
    parse_published_datetime,
    title_fingerprint,
)
from intel_radar_mcp.http_base import (
    DiskCache,
    DomainRateLimiter,
    HttpFetcher,
    html_to_markdown,
    normalize_signal_score,
    parse_rss_or_atom,
    truncate_markdown,
)
from intel_radar_mcp.models import KNOWN_X_TOPICS, RadarError, SignalItem


def _make_item(
    item_id: str,
    source: str,
    title: str,
    url: str,
    *,
    score: float = 50.0,
    published_at: str | None = None,
    discussion_url: str | None = None,
    summary: str = "",
    tags: list[str] | None = None,
    metrics: dict | None = None,
) -> SignalItem:
    return SignalItem(
        id=item_id,
        source=source,
        title=title,
        url=url,
        canonical_url=canonicalize_url(url),
        discussion_url=discussion_url,
        summary=summary,
        published_at=published_at,
        tags=list(tags or []),
        metrics=dict(metrics or {}),
        signal_score=score,
        matched_sources=[source],
    )


class ModelsTest(unittest.TestCase):
    def test_known_x_topics_has_all_12_slugs(self) -> None:
        expected = {
            "ai-ml",
            "business-startup",
            "design-ux",
            "entertainment",
            "finance-crypto",
            "marketing-growth",
            "news-politics",
            "personal-life",
            "productivity",
            "science-research",
            "sports",
            "tech-development",
        }
        self.assertEqual(set(KNOWN_X_TOPICS.keys()), expected)
        for slug, info in KNOWN_X_TOPICS.items():
            self.assertIn("name_en", info)
            self.assertIn("name_zh", info)
            self.assertIn("emoji", info)
            self.assertEqual(
                info["url"],
                f"https://threadnavigator.com/thread/topics/{slug}/",
            )

    def test_radar_error_coerces_unknown_code(self) -> None:
        err = RadarError("not_a_real_code", "boom", source="hn", status_code=500, url="https://example.com")
        self.assertEqual(err.code, "internal_error")
        self.assertEqual(
            err.to_dict(),
            {
                "code": "internal_error",
                "message": "boom",
                "source": "hn",
                "status_code": 500,
                "url": "https://example.com",
            },
        )


class DiskCacheTest(unittest.TestCase):
    def test_hit_miss_expiry_and_corrupt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = DiskCache(Path(tmp))
            url = "https://example.com/feed.xml"
            self.assertIsNone(cache.get(url, 60))

            ts = cache.set(url, "hello world")
            self.assertIsInstance(ts, float)
            self.assertEqual(cache.get(url, 60), "hello world")
            entry = cache.get_entry(url, 60)
            self.assertIsNotNone(entry)
            self.assertEqual(entry[0], "hello world")
            self.assertIsNone(cache.get(url, 0))

            # Expired entry
            path = cache._entry_path(url)
            path.write_text(
                json.dumps({"url": url, "fetched_at": time.time() - 120, "text": "stale"}),
                encoding="utf-8",
            )
            self.assertIsNone(cache.get(url, 60))
            self.assertEqual(cache.get(url, 240), "stale")

            # Corrupt JSON
            path.write_text("{not valid json", encoding="utf-8")
            self.assertIsNone(cache.get(url, 60))

            # Non-dict JSON
            path.write_text("[1, 2, 3]", encoding="utf-8")
            self.assertIsNone(cache.get(url, 60))

    def test_rejects_bool_fetched_at_and_non_finite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = DiskCache(Path(tmp))
            url = "https://example.com/bool"
            path = cache._entry_path(url)
            path.parent.mkdir(parents=True, exist_ok=True)

            path.write_text(
                json.dumps({"url": url, "fetched_at": True, "text": "bad"}),
                encoding="utf-8",
            )
            self.assertIsNone(cache.get_entry(url, 9999999999))

            path.write_text(
                '{"url": "https://example.com/bool", "fetched_at": NaN, "text": "bad"}',
                encoding="utf-8",
            )
            self.assertIsNone(cache.get_entry(url, 9999999999))


class DomainRateLimiterAndHttpFetcherTest(unittest.IsolatedAsyncioTestCase):
    async def test_per_domain_interval_and_jitter(self) -> None:
        limiter = DomainRateLimiter(
            default_interval=0.5,
            domain_intervals={"threadnavigator.com": 1.5},
            jitter_sec=0.0,
        )
        monotonic_vals = iter([10.0, 10.0, 10.2, 11.5, 12.0, 12.0, 12.1, 12.5])
        with (
            patch("intel_radar_mcp.http_base.time.monotonic", side_effect=lambda: next(monotonic_vals)),
            patch("intel_radar_mcp.http_base.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            await limiter.wait("https://threadnavigator.com/thread/")
            mock_sleep.assert_not_awaited()
            await limiter.wait("https://threadnavigator.com/articles/")
            mock_sleep.assert_awaited_once()
            self.assertAlmostEqual(mock_sleep.await_args.args[0], 1.3, places=3)

            await limiter.wait("https://news.ycombinator.com/")
            self.assertEqual(mock_sleep.await_count, 1)
            await limiter.wait("https://news.ycombinator.com/news")
            self.assertEqual(mock_sleep.await_count, 2)
            self.assertAlmostEqual(mock_sleep.await_args.args[0], 0.4, places=3)

    async def test_cache_hit_does_not_sleep(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache = DiskCache(Path(tmp))
            url = "https://example.com/cached"
            cache.set(url, "cached body")
            limiter = DomainRateLimiter(default_interval=30.0, jitter_sec=0.0)
            client = httpx.AsyncClient(
                transport=httpx.MockTransport(lambda req: httpx.Response(500))
            )
            fetcher = HttpFetcher(cache=cache, rate_limiter=limiter, client=client)
            try:
                with patch("intel_radar_mcp.http_base.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
                    text, hit, _ = await fetcher.fetch_text(url, ttl_sec=60)
                self.assertEqual(text, "cached body")
                self.assertTrue(hit)
                mock_sleep.assert_not_awaited()
            finally:
                await client.aclose()

    async def test_status_codes_404_429_403_and_cf_headers(self) -> None:
        routes = {
            "https://example.com/404": httpx.Response(404, text="missing"),
            "https://example.com/429": httpx.Response(429, text="slow down"),
            "https://example.com/403": httpx.Response(403, text="forbidden"),
            "https://example.com/cf-hdr": httpx.Response(
                200,
                text="<html><main>hi</main></html>",
                headers={"cf-mitigated": "challenge"},
            ),
            "https://example.com/cf-page": httpx.Response(
                200,
                text="<html><head><title>Just a moment...</title></head><body>cf_chl_opt</body></html>",
            ),
            "https://example.com/jsd-ok": httpx.Response(
                200,
                text=(
                    "<html><body><main><h1>Real Content</h1></main>"
                    '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>'
                    "</body></html>"
                ),
            ),
        }
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: routes[str(req.url)])
        )
        with tempfile.TemporaryDirectory() as tmp:
            fetcher = HttpFetcher(
                cache=DiskCache(Path(tmp)),
                rate_limiter=DomainRateLimiter(default_interval=0.0, jitter_sec=0.0),
                client=client,
            )
            try:
                expected_errors = [
                    ("https://example.com/404", "not_found", 404, False),
                    ("https://example.com/429", "rate_limited", 429, False),
                    ("https://example.com/403", "blocked", 403, True),
                    ("https://example.com/cf-hdr", "blocked", 200, True),
                    ("https://example.com/cf-page", "blocked", 200, True),
                ]
                for url, code, status, check_cf in expected_errors:
                    with self.assertRaises(RadarError) as ctx:
                        await fetcher.fetch_text(url, ttl_sec=0, check_cf=check_cf)
                    self.assertEqual(ctx.exception.code, code, msg=url)
                    self.assertEqual(ctx.exception.status_code, status, msg=url)

                # Passive jsd beacon on a real page with <main> must NOT false-positive
                text, hit, _ = await fetcher.fetch_text(
                    "https://example.com/jsd-ok",
                    ttl_sec=0,
                    check_cf=True,
                )
                self.assertFalse(hit)
                self.assertIn("Real Content", text)
            finally:
                await client.aclose()

    async def test_5xx_retries_before_cf_check(self) -> None:
        calls = 0

        def handler(req: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(
                    503,
                    text="<html><head><title>Just a moment...</title></head><body>cf_chl_opt</body></html>",
                    headers={"cf-mitigated": "challenge"},
                )
            return httpx.Response(200, text="<main><p>Recovered</p></main>")

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with tempfile.TemporaryDirectory() as tmp:
            fetcher = HttpFetcher(
                cache=DiskCache(Path(tmp)),
                rate_limiter=DomainRateLimiter(default_interval=0.0, jitter_sec=0.0),
                client=client,
            )
            try:
                with patch("intel_radar_mcp.http_base.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
                    text, hit, _ = await fetcher.fetch_text(
                        "https://example.com/flaky",
                        ttl_sec=0,
                        check_cf=True,
                    )
                self.assertEqual(calls, 2)
                self.assertFalse(hit)
                self.assertIn("Recovered", text)
                mock_sleep.assert_awaited_once_with(1.5)
            finally:
                await client.aclose()

    async def test_transport_error_and_double_500(self) -> None:
        calls = {"net": 0, "srv": 0}

        def handler(req: httpx.Request) -> httpx.Response:
            if str(req.url).endswith("/net"):
                calls["net"] += 1
                if calls["net"] == 1:
                    raise httpx.ConnectError("transient", request=req)
                return httpx.Response(200, text='{"ok": true}')
            calls["srv"] += 1
            return httpx.Response(502, text="bad gateway")

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with tempfile.TemporaryDirectory() as tmp:
            fetcher = HttpFetcher(
                cache=DiskCache(Path(tmp)),
                rate_limiter=DomainRateLimiter(default_interval=0.0, jitter_sec=0.0),
                client=client,
            )
            try:
                with patch("intel_radar_mcp.http_base.asyncio.sleep", new_callable=AsyncMock):
                    data, _, _ = await fetcher.fetch_json("https://example.com/net", ttl_sec=0)
                    self.assertEqual(data, {"ok": True})
                    self.assertEqual(calls["net"], 2)

                    with self.assertRaises(RadarError) as ctx:
                        await fetcher.fetch_text("https://example.com/srv", ttl_sec=0)
                    self.assertEqual(ctx.exception.code, "http_error")
                    self.assertEqual(ctx.exception.status_code, 502)
                    self.assertEqual(calls["srv"], 2)
            finally:
                await client.aclose()

    async def test_post_form_json_success_and_errors(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            path = req.url.path
            if path == "/token":
                return httpx.Response(200, json={"access_token": "tok123", "expires_in": 3600})
            if path == "/unauth":
                return httpx.Response(401, text="denied")
            if path == "/rl":
                return httpx.Response(429, text="rate limited")
            if path == "/badjson":
                return httpx.Response(200, text="not json")
            return httpx.Response(500, text="oops")

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with tempfile.TemporaryDirectory() as tmp:
            fetcher = HttpFetcher(
                cache=DiskCache(Path(tmp)),
                rate_limiter=DomainRateLimiter(default_interval=0.0, jitter_sec=0.0),
                client=client,
            )
            try:
                payload = await fetcher.post_form_json(
                    "https://example.com/token",
                    data={"grant_type": "client_credentials"},
                    auth=("cid", "csec"),
                    source="reddit",
                )
                self.assertEqual(payload["access_token"], "tok123")

                for path, code in (
                    ("/unauth", "blocked"),
                    ("/rl", "rate_limited"),
                    ("/badjson", "parse_error"),
                    ("/err", "http_error"),
                ):
                    with self.assertRaises(RadarError) as ctx:
                        await fetcher.post_form_json(
                            f"https://example.com{path}",
                            data={},
                            source="reddit",
                        )
                    self.assertEqual(ctx.exception.code, code, msg=path)
            finally:
                await client.aclose()


class MarkdownAndRssTest(unittest.TestCase):
    def test_truncate_markdown_strict_length(self) -> None:
        long_text = "word " * 120
        for limit in (500, 120, 40, 10, 1):
            out, truncated = truncate_markdown(long_text, limit)
            self.assertTrue(truncated)
            self.assertLessEqual(len(out), limit)

        empty, trunc_zero = truncate_markdown("abc", 0)
        self.assertEqual(empty, "")
        self.assertTrue(trunc_zero)

        short, trunc_short = truncate_markdown("hello", 20)
        self.assertEqual(short, "hello")
        self.assertFalse(trunc_short)

    def test_html_to_markdown_comment_safety_and_tail_preservation(self) -> None:
        raw_html = (
            "<html><body>"
            "<nav>Site Nav</nav>"
            "<article>"
            "<h1>Hello</h1>"
            "<p>Before<!-- ignored comment -->after<script>bad()</script>kept</p>"
            '<p><a href="/docs">Docs</a> and <img src="/pic.png" alt="Diagram">'
            '<img src="javascript:alert(1)" alt="Bad"></p>'
            "<div class='sidebar'>Sidebar noise</div>"
            "</article>"
            "</body></html>"
        )
        md, media, truncated = html_to_markdown(raw_html, base_url="https://example.com/blog/post", max_chars=2000)
        self.assertFalse(truncated)
        self.assertIn("# Hello", md)
        self.assertIn("Before", md)
        self.assertIn("after", md)
        self.assertEqual(md.count("after"), 1)
        self.assertIn("kept", md)
        self.assertNotIn("bad()", md)
        self.assertNotIn("Site Nav", md)
        self.assertNotIn("Sidebar noise", md)
        self.assertIn("[Docs](https://example.com/docs)", md)
        self.assertEqual(media, ["https://example.com/pic.png"])

        clipped, _, was_trunc = html_to_markdown(raw_html, base_url="https://example.com/", max_chars=25)
        self.assertTrue(was_trunc)
        self.assertLessEqual(len(clipped), 25)

    def test_parse_rss_2_atom_and_youtube_atom(self) -> None:
        rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:content="http://purl.org/rss/1.0/modules/content/">
          <channel>
            <title>Test RSS</title>
            <item>
              <title>RSS Post</title>
              <link>https://example.com/rss-post?utm_source=feed</link>
              <guid>rss-1</guid>
              <dc:creator>Alice</dc:creator>
              <pubDate>Mon, 22 Dec 2025 10:00:00 GMT</pubDate>
              <category>AI</category>
              <description><![CDATA[<p>Short summary</p>]]></description>
              <content:encoded><![CDATA[<p>Full HTML body</p>]]></content:encoded>
              <enclosure url="https://example.com/audio.mp3" />
            </item>
          </channel>
        </rss>"""
        rss_items = parse_rss_or_atom(rss_xml, source="custom_rss", default_tags=["feed"])
        self.assertEqual(len(rss_items), 1)
        self.assertEqual(rss_items[0].author, "Alice")
        self.assertEqual(rss_items[0].canonical_url, "https://example.com/rss-post")
        self.assertEqual(rss_items[0].extra["content_html"], "<p>Full HTML body</p>")
        self.assertEqual(rss_items[0].extra["enclosure_url"], "https://example.com/audio.mp3")
        self.assertIn("AI", rss_items[0].tags)

        atom_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>Test Atom</title>
          <entry>
            <id>tag:example.com,2025:1</id>
            <title>Atom Essay</title>
            <link rel="alternate" href="https://example.com/atom-essay/" />
            <author><name>Bob</name></author>
            <published>2025-12-22T09:00:00Z</published>
            <category term="systems" />
            <summary>Atom summary text</summary>
          </entry>
        </feed>"""
        atom_items = parse_rss_or_atom(atom_xml, source="custom_rss")
        self.assertEqual(len(atom_items), 1)
        self.assertEqual(atom_items[0].title, "Atom Essay")
        self.assertEqual(atom_items[0].canonical_url, "https://example.com/atom-essay")
        self.assertEqual(atom_items[0].author, "Bob")

        yt_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom"
              xmlns:yt="http://www.youtube.com/xml/schemas/2015"
              xmlns:media="http://search.yahoo.com/mrss/">
          <title>Karpathy</title>
          <entry>
            <yt:videoId>dQw4w9WgXcQ</yt:videoId>
            <yt:channelId>UCXUPKJO5MZQN11PqgIvyuvQ</yt:channelId>
            <title>Deep Dive</title>
            <link rel="alternate" href="https://www.youtube.com/watch?v=dQw4w9WgXcQ"/>
            <author><name>Andrej Karpathy</name></author>
            <published>2025-12-21T12:00:00+00:00</published>
            <media:group>
              <media:description>Video description here</media:description>
              <media:thumbnail url="https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg"/>
              <media:community>
                <media:starRating count="4200"/>
                <media:statistics views="123456"/>
              </media:community>
            </media:group>
          </entry>
        </feed>"""
        yt_items = parse_rss_or_atom(yt_xml, source="youtube")
        self.assertEqual(len(yt_items), 1)
        self.assertEqual(yt_items[0].content_type, "video")
        self.assertEqual(yt_items[0].id, "youtube:dQw4w9WgXcQ")
        self.assertEqual(yt_items[0].metrics["views"], 123456)
        self.assertEqual(yt_items[0].metrics["likes"], 4200)
        self.assertEqual(yt_items[0].extra["thumbnail_url"], "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg")

        with self.assertRaises(RadarError) as ctx:
            parse_rss_or_atom("<broken><xml", source="custom_rss")
        self.assertEqual(ctx.exception.code, "parse_error")

    def test_normalize_signal_score_bounds(self) -> None:
        self.assertEqual(normalize_signal_score(0, 500), 0.0)
        self.assertEqual(normalize_signal_score(-5, 500), 0.0)
        self.assertEqual(normalize_signal_score(float("nan"), 500), 0.0)
        self.assertEqual(normalize_signal_score(500, 500), 100.0)
        self.assertEqual(normalize_signal_score(5000, 500), 100.0)
        mid = normalize_signal_score(50, 500)
        self.assertGreater(mid, 0.0)
        self.assertLess(mid, 100.0)


class DedupAndFilterTest(unittest.TestCase):
    def test_canonicalize_url_and_exact_host(self) -> None:
        self.assertEqual(
            canonicalize_url("https://www.example.com/post/?utm_source=x&fbclid=1&ref=hn&si=2&s=20&t=9&page=2"),
            "https://example.com/post?page=2",
        )
        self.assertEqual(
            canonicalize_url("https://twitter.com/karpathy/status/12345?s=20&t=abc"),
            "https://x.com/karpathy/status/12345",
        )
        # Non-matching suffix must NOT be rewritten
        self.assertEqual(
            canonicalize_url("https://nottwitter.com/user/status/123/"),
            "https://nottwitter.com/user/status/123",
        )
        self.assertEqual(
            canonicalize_url("https://youtu.be/dQw4w9WgXcQ?si=xyz&t=42"),
            "https://youtube.com/watch?v=dQw4w9WgXcQ",
        )
        self.assertEqual(
            canonicalize_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ&utm_medium=social"),
            "https://youtube.com/watch?v=dQw4w9WgXcQ",
        )
        self.assertTrue(is_exact_host("sub.x.com.", ("x.com",)))
        self.assertTrue(is_exact_host("x.com", ("x.com",)))
        self.assertFalse(is_exact_host("notx.com", ("x.com",)))
        self.assertFalse(is_exact_host("[::1]", ("x.com",)))

    def test_apply_filters(self) -> None:
        now = datetime.now(timezone.utc)
        recent = (now - timedelta(hours=2)).isoformat()
        old = (now - timedelta(hours=72)).isoformat()
        items = [
            _make_item("1", "hn", "Keep AI launch", "https://good.com/a", score=60, published_at=recent),
            _make_item("2", "hn", "Crypto giveaway", "https://good.com/b", score=80, published_at=recent),
            _make_item("3", "hn", "Spam domain post", "https://sub.spam.com/c", score=80, published_at=recent),
            _make_item("4", "hn", "Not spam domain", "https://notspam.com/d", score=70, published_at=recent),
            _make_item("5", "hn", "Old post", "https://good.com/e", score=80, published_at=old),
            _make_item("6", "hn", "Undated post", "https://good.com/f", score=65, published_at="2 hours ago"),
            _make_item("7", "hn", "Low score", "https://good.com/g", score=10, published_at=recent),
        ]
        filtered = apply_filters(
            items,
            mute_keywords=["crypto"],
            mute_domains=["spam.com"],
            hours=24,
            min_signal=25,
        )
        ids = {it.id for it in filtered}
        self.assertEqual(ids, {"1", "4", "6"})

    def test_dedup_exact_url_jaccard_and_cross_source_only(self) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        a = _make_item(
            "hn:1",
            "hn",
            "OpenAI Releases GPT-5 Benchmark",
            "http://example.com/gpt5/?utm_source=hn",
            score=60.0,
            published_at=now_iso,
            discussion_url="https://news.ycombinator.com/item?id=1",
        )
        b = _make_item(
            "x:2",
            "x",
            "OpenAI Releases GPT-5 Benchmark Report",
            "https://www.example.com/gpt5",
            score=50.0,
            published_at=now_iso,
            discussion_url="https://threadnavigator.com/thread/2/",
        )
        c = _make_item(
            "bsky:3",
            "bsky",
            "DeepSeek V4 Open Weights Release Benchmark Analysis",
            "https://bsky.app/profile/a/post/1",
            score=55.0,
            published_at=now_iso,
        )
        d = _make_item(
            "lobsters:4",
            "lobsters",
            "DeepSeek V4 Open Weights Release Benchmark",
            "https://deepseek.com/v4",
            score=45.0,
            published_at=now_iso,
        )
        # Same source with similar title but distinct URL must NOT merge
        e = _make_item(
            "hn:5",
            "hn",
            "Rust Async Runtime Performance Guide Part One",
            "https://rust.example/part1",
            score=95.0,
            published_at=now_iso,
        )
        f = _make_item(
            "hn:6",
            "hn",
            "Rust Async Runtime Performance Guide Part Two",
            "https://rust.example/part2",
            score=92.0,
            published_at=now_iso,
        )

        # Verify CJK fingerprinting
        self.assertTrue(title_fingerprint("人工智能大模型发布评测"))

        ranked = dedup_and_rank([a, b, c, d, e, f], consensus_boost=18.0, limit=10)
        # Consensus clusters (count=2) must rank ahead of single-source 95.0 score items
        self.assertEqual(ranked[0].consensus_count, 2)
        self.assertEqual(ranked[1].consensus_count, 2)
        self.assertEqual(ranked[0].matched_sources, ["hn", "x"])
        self.assertEqual(ranked[0].signal_score, 78.0)
        self.assertIn("https://news.ycombinator.com/item?id=1", ranked[0].extra["discussion_urls"])
        self.assertIn("https://threadnavigator.com/thread/2/", ranked[0].extra["discussion_urls"])
        self.assertEqual(ranked[1].matched_sources, ["bsky", "lobsters"])
        self.assertEqual(ranked[1].signal_score, 73.0)
        # Two HN items remained separate
        self.assertEqual(len(ranked), 4)

        only_cross = dedup_and_rank([a, b, c, d, e, f], cross_source_only=True, limit=10)
        self.assertEqual(len(only_cross), 2)
        self.assertTrue(all(it.consensus_count >= 2 for it in only_cross))

    def test_parse_published_datetime(self) -> None:
        self.assertIsNotNone(parse_published_datetime("2025-12-22T10:00:00Z"))
        self.assertIsNotNone(parse_published_datetime("Mon, 22 Dec 2025 10:00:00 GMT"))
        self.assertIsNotNone(parse_published_datetime("2025-12-22"))
        self.assertIsNone(parse_published_datetime("2 hours ago"))


class ConfigManagerTest(unittest.TestCase):
    def test_hot_reload_and_corrupt_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "subscriptions.json"
            cfg_path.write_text(
                json.dumps({"newsnow_boards": ["zhihu"], "filters": {"mute_keywords": ["spam"]}}),
                encoding="utf-8",
            )
            cm = ConfigManager(cfg_path)
            cfg1 = cm.get()
            self.assertEqual(cfg1["newsnow_boards"], ["zhihu"])
            self.assertEqual(cfg1["filters"]["mute_keywords"], ["spam"])
            # Shallow merge retains default preset keys and filter keys
            self.assertIn("ai-radar", cfg1["presets"])
            self.assertEqual(cfg1["filters"]["min_points_hn"], DEFAULT_SUBSCRIPTIONS["filters"]["min_points_hn"])

            # Hot reload with bumped mtime
            future = time.time() + 10
            cfg_path.write_text(json.dumps({"newsnow_boards": ["v2ex", "weibo"]}), encoding="utf-8")
            os.utime(cfg_path, (future, future))
            self.assertEqual(cm.get()["newsnow_boards"], ["v2ex", "weibo"])

            # Corrupt file falls back to defaults gracefully
            future2 = future + 10
            cfg_path.write_text("{corrupt", encoding="utf-8")
            os.utime(cfg_path, (future2, future2))
            self.assertEqual(cm.get()["newsnow_boards"], DEFAULT_SUBSCRIPTIONS["newsnow_boards"])

    def test_env_status_never_leaks_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "subscriptions.json"
            cfg_path.write_text("{}", encoding="utf-8")
            env_updates = {
                "YOUTUBE_API_KEY": "yt-super-secret-key",
                "YOUTUBE_PROXY_URL": "http://user:proxypass@proxy.local:8080",
                "REDDIT_CLIENT_ID": "reddit-secret-id",
                "REDDIT_CLIENT_SECRET": "reddit-secret-val",
                "NEWSNOW_BASE_URL": "https://admin:topsecret@newsnow.internal:8443/api/",
            }
            with patch.dict(os.environ, env_updates, clear=False):
                status = ConfigManager(cfg_path).env_status()
            serialized = json.dumps(status)
            self.assertTrue(status["youtube_api_key_set"])
            self.assertTrue(status["youtube_proxy_configured"])
            self.assertTrue(status["reddit_oauth_configured"])
            self.assertEqual(status["newsnow_base_url"], "https://newsnow.internal:8443/api")
            for secret in ("yt-super-secret-key", "proxypass", "reddit-secret-id", "reddit-secret-val", "topsecret", "admin"):
                self.assertNotIn(secret, serialized)


if __name__ == "__main__":
    unittest.main()
