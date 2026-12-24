"""Offline unit tests for Substack, Techmeme, ProductHunt, LessWrong, CustomRSS, YouTube, V2EX, sspai, NewsNow, and Reddit."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from intel_radar_mcp.config import ConfigManager
from intel_radar_mcp.http_base import DiskCache
from intel_radar_mcp.models import RadarError
from intel_radar_mcp.providers.cn_pulse import NewsNowProvider, SspaiProvider, V2EXProvider
from intel_radar_mcp.providers.editorial_rss import (
    CustomRSSProvider,
    LessWrongProvider,
    ProductHuntProvider,
    SubstackProvider,
    TechmemeProvider,
)
from intel_radar_mcp.providers.reddit import RedditOAuthProvider
from intel_radar_mcp.providers.youtube import YouTubeProvider, extract_video_id


class FakeFetcher:
    """Minimal offline HttpFetcher stub including post_form_json and optional DiskCache."""

    def __init__(self, responses: dict[str, Any], cache: DiskCache | None = None) -> None:
        self.responses = dict(responses)
        self.cache = cache
        self.calls: list[dict[str, Any]] = []

    def _lookup(self, url: str) -> Any:
        if url in self.responses:
            val = self.responses[url]
        else:
            val = None
            for key, candidate in self.responses.items():
                if key in url:
                    val = candidate
                    break
            if val is None:
                raise AssertionError(f"Unexpected URL fetched: {url}")
        if callable(val):
            return val(url)
        return val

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
        self.calls.append({"kind": "text", "url": url, "headers": headers, "check_cf": check_cf})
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
        self.calls.append({"kind": "json", "url": url, "headers": headers})
        val = self._lookup(url)
        if isinstance(val, BaseException):
            raise val
        return (val, False, 1700000000.0)

    async def post_form_json(
        self,
        url: str,
        *,
        data: dict[str, str],
        auth: tuple[str, str] | None = None,
        headers: dict[str, str] | None = None,
        source: str | None = None,
    ) -> Any:
        self.calls.append({"kind": "post", "url": url, "data": data, "auth": auth, "headers": headers})
        val = self._lookup(url)
        if isinstance(val, BaseException):
            raise val
        return val


def _temp_config(payload: dict[str, Any] | None = None) -> tuple[tempfile.TemporaryDirectory[str], ConfigManager]:
    tmp = tempfile.TemporaryDirectory()
    cfg_path = Path(tmp.name) / "subscriptions.json"
    cfg_path.write_text(json.dumps(payload or {}), encoding="utf-8")
    return tmp, ConfigManager(cfg_path)


_SAMPLE_SUBSTACK_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
  <channel>
    <title>One Useful Thing</title>
    <item>
      <title>Working With AI</title>
      <link>https://www.oneusefulthing.org/p/working-with-ai</link>
      <pubDate>Mon, 22 Dec 2025 10:00:00 GMT</pubDate>
      <description>Short preview.</description>
      <content:encoded><![CDATA[<p>""" + ("Detailed essay sentence. " * 25) + """</p>]]></content:encoded>
    </item>
  </channel>
</rss>"""


class EditorialAndRssProvidersTest(unittest.IsolatedAsyncioTestCase):
    async def test_substack_leaderboard_feeds_author_and_rss_fallback(self) -> None:
        leaderboard = [
            {
                "rank": 1,
                "publication": {
                    "subdomain": "stratechery",
                    "custom_domain": "stratechery.com",
                    "name": "Stratechery",
                    "author_name": "Ben Thompson",
                    "hero_text": "Tech strategy",
                    "free_subscriber_count": 50000,
                },
            }
        ]
        fetcher = FakeFetcher(
            {
                "https://substack.com/api/v1/category/leaderboard/4/paid": leaderboard,
                "https://www.oneusefulthing.org/feed": _SAMPLE_SUBSTACK_RSS,
                "https://magazine.sebastianraschka.com/feed": RadarError("http_error", "timeout"),
                "https://www.interconnects.ai/feed": _SAMPLE_SUBSTACK_RSS,
                "https://www.oneusefulthing.org/p/working-with-ai": "<html><body><p>This post is for paid subscribers only.</p></body></html>",
            }
        )
        tmp, cfg = _temp_config()
        try:
            sub = SubstackProvider(cfg, fetcher)
            lb = await sub.fetch_feed(category="leaderboard", limit=5)
            self.assertTrue(lb.status.ok)
            self.assertEqual(lb.items[0].url, "https://stratechery.com")
            self.assertEqual(lb.items[0].metrics["rank"], 1)

            # Multi-feed fetch isolates failing feed
            feed_res = await sub.fetch_feed(limit=10)
            self.assertTrue(feed_res.status.ok)
            self.assertTrue(feed_res.items)
            self.assertIn("ahead-of-ai", feed_res.status.warning)
            self.assertNotIn("content_html", feed_res.items[0].extra)

            # Author lookup by configured alias
            author_info, ares = await sub.get_author(handle="oneusefulthing", limit=5)
            self.assertEqual(author_info["handle"], "oneusefulthing")
            self.assertEqual(len(ares.items), 1)

            self.assertTrue(sub.can_read("https://www.oneusefulthing.org/p/working-with-ai"))
            self.assertTrue(sub.can_read("https://foo.substack.com/p/hello"))
            self.assertFalse(sub.can_read("https://notsubstack.com/p/hello"))
            self.assertFalse(sub.can_read("https://foo.substack.com/"))

            # Paywalled short HTML falls back to fuller RSS item HTML
            detail, dst = await sub.read_item(
                "https://www.oneusefulthing.org/p/working-with-ai",
                max_chars=120,
            )
            self.assertTrue(dst.ok)
            self.assertIn("Detailed essay sentence", detail.markdown)
            self.assertLessEqual(len(detail.markdown), 120)
            self.assertIsNotNone(detail.warning)
        finally:
            tmp.cleanup()

    async def test_techmeme_producthunt_lesswrong_and_custom_rss(self) -> None:
        techmeme_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>Techmeme</title>
          <item>
            <title>Major AI Release</title>
            <link>https://www.techmeme.com/251222/p1</link>
            <description><![CDATA[<a href="https://www.techmeme.com/251222/p1">Techmeme</a> <a href="https://techcrunch.com/2025/12/22/ai-release">Full story</a>]]></description>
          </item>
        </channel></rss>"""
        ph_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom"><title>Product Hunt</title>
          <entry><title>Cool App</title><link rel="alternate" href="https://www.producthunt.com/posts/cool-app"/><summary>New launch</summary></entry>
        </feed>"""
        lw_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>LessWrong</title>
          <item><title>Alignment Essay</title><link>https://www.lesswrong.com/posts/abc/essay</link><description>Deep essay</description></item>
        </channel></rss>"""
        fetcher = FakeFetcher(
            {
                "https://www.techmeme.com/feed.xml": techmeme_xml,
                "https://www.producthunt.com/feed": ph_xml,
                "https://www.lesswrong.com/feed.xml?view=curated-rss": lw_xml,
                "https://good.example/feed.xml": lw_xml,
                "https://bad.example/feed.xml": RadarError("http_error", "502 down", status_code=502),
            }
        )
        tmp, cfg = _temp_config(
            {
                "custom_rss": {
                    "good": {"url": "https://good.example/feed.xml", "name": "Good Feed"},
                    "bad": {"url": "https://bad.example/feed.xml", "name": "Bad Feed"},
                }
            }
        )
        try:
            tm = await TechmemeProvider(cfg, fetcher).fetch_feed(limit=5)
            self.assertEqual(tm.items[0].url, "https://techcrunch.com/2025/12/22/ai-release")
            self.assertEqual(tm.items[0].discussion_url, "https://www.techmeme.com/251222/p1")
            self.assertNotIn("content_html", tm.items[0].extra)

            ph = await ProductHuntProvider(cfg, fetcher).fetch_feed(limit=5)
            self.assertEqual(ph.items[0].content_type, "product")

            lw = await LessWrongProvider(cfg, fetcher).fetch_feed(limit=5)
            self.assertIn("curated", lw.items[0].tags)

            cr = CustomRSSProvider(cfg, fetcher)
            cres = await cr.fetch_feed(limit=10)
            self.assertTrue(cres.status.ok)
            self.assertEqual(len(cres.items), 1)
            self.assertIn("bad", cres.status.warning)

            with self.assertRaises(RadarError):
                await cr.fetch_feed(category="missing")
        finally:
            tmp.cleanup()


class YouTubeProviderTest(unittest.IsolatedAsyncioTestCase):
    def test_extract_video_id_variants(self) -> None:
        vid = "dQw4w9WgXcQ"
        valid_inputs = [
            vid,
            f"yt:{vid}",
            f"youtube:{vid}",
            f"https://www.youtube.com/watch?v={vid}&t=10",
            f"https://youtu.be/{vid}?si=abc",
            f"https://www.youtube.com/shorts/{vid}",
            f"https://www.youtube.com/live/{vid}",
            f"https://www.youtube.com/embed/{vid}",
            f"https://www.youtube.com/v/{vid}",
        ]
        for raw in valid_inputs:
            self.assertEqual(extract_video_id(raw), vid, msg=raw)

        for bad in ("", "short", f"https://evil-youtube.com/watch?v={vid}", "yt:bad"):
            with self.assertRaises(RadarError) as ctx:
                extract_video_id(bad)
            self.assertEqual(ctx.exception.code, "invalid_argument", msg=bad)

    async def test_rss_feed_local_search_and_transcript_fallback(self) -> None:
        yt_atom = """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom"
              xmlns:yt="http://www.youtube.com/xml/schemas/2015"
              xmlns:media="http://search.yahoo.com/mrss/">
          <title>Andrej Karpathy</title>
          <entry>
            <yt:videoId>dQw4w9WgXcQ</yt:videoId>
            <yt:channelId>UCXUPKJO5MZQN11PqgIvyuvQ</yt:channelId>
            <title>LLM Intro Lecture</title>
            <link rel="alternate" href="https://www.youtube.com/watch?v=dQw4w9WgXcQ"/>
            <author><name>Andrej Karpathy</name></author>
            <published>2025-12-21T12:00:00+00:00</published>
            <media:group>
              <media:description>Complete intro to transformers.</media:description>
              <media:thumbnail url="https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg"/>
              <media:community><media:statistics views="500000"/></media:community>
            </media:group>
          </entry>
        </feed>"""
        watch_html = (
            '<html><script>var ytInitialPlayerResponse = '
            '{"videoDetails":{"title":"LLM Intro Lecture","author":"Andrej Karpathy",'
            '"shortDescription":"Watch page fallback description.","viewCount":"500000","lengthSeconds":"360"}};'
            "</script></html>"
        )
        with tempfile.TemporaryDirectory() as tmp:
            cache = DiskCache(Path(tmp) / "cache")
            cfg_path = Path(tmp) / "subscriptions.json"
            cfg_path.write_text(
                json.dumps({"youtube_channels": {"karpathy": {"channel_id": "UCXUPKJO5MZQN11PqgIvyuvQ", "name": "Andrej Karpathy"}}}),
                encoding="utf-8",
            )
            cfg = ConfigManager(cfg_path)
            fetcher = FakeFetcher(
                {
                    "https://www.youtube.com/feeds/videos.xml?channel_id=UCXUPKJO5MZQN11PqgIvyuvQ": yt_atom,
                    "https://www.youtube.com/watch?v=dQw4w9WgXcQ": watch_html,
                },
                cache=cache,
            )
            yt = YouTubeProvider(cfg, fetcher)

            with patch.dict(os.environ, {"YOUTUBE_API_KEY": "", "YOUTUBE_PROXY_URL": ""}, clear=False):
                fres = await yt.fetch_feed(category="karpathy", limit=5)
                self.assertTrue(fres.status.ok)
                self.assertEqual(fres.items[0].metrics["views"], 500000)

                sres = await yt.search(query="transformers", limit=5)
                self.assertTrue(sres.status.ok)
                self.assertEqual(len(sres.items), 1)
                self.assertIn("YOUTUBE_API_KEY is not set", sres.status.warning)

                # Mock transcript success
                class _Snippet:
                    def __init__(self, start: float, text: str) -> None:
                        self.start = start
                        self.text = text

                fake_mod = types.ModuleType("youtube_transcript_api")

                class _FakeApiOk:
                    def __init__(self, **kwargs: Any) -> None:
                        pass

                    def fetch(self, video_id: str, languages: list[str] | None = None) -> list[Any]:
                        return [_Snippet(0.0, "Welcome everyone"), {"start": 65.0, "text": "Transformers explained"}]

                fake_mod.YouTubeTranscriptApi = _FakeApiOk
                with patch.dict(sys.modules, {"youtube_transcript_api": fake_mod}):
                    detail, dst = await yt.read_item("https://youtu.be/dQw4w9WgXcQ", max_chars=2000)
                self.assertTrue(dst.ok)
                self.assertIn("[00:00] Welcome everyone", detail.markdown)
                self.assertIn("[01:05] Transformers explained", detail.markdown)
                self.assertIsNone(detail.warning)

                # Mock RequestBlocked graceful fallback + proxy secret redaction
                class RequestBlocked(Exception):
                    pass

                class _FakeApiBlocked:
                    def __init__(self, **kwargs: Any) -> None:
                        pass

                    def fetch(self, video_id: str, languages: list[str] | None = None) -> list[Any]:
                        raise RequestBlocked("blocked via http://user:topsecret@proxy.local:8080")

                fake_mod_blocked = types.ModuleType("youtube_transcript_api")
                fake_mod_blocked.YouTubeTranscriptApi = _FakeApiBlocked
                fake_proxies = types.ModuleType("youtube_transcript_api.proxies")

                class _FakeProxyCfg:
                    def __init__(self, http_url: str, https_url: str) -> None:
                        self.http_url = http_url
                        self.https_url = https_url

                fake_proxies.GenericProxyConfig = _FakeProxyCfg

                with patch.dict(
                    os.environ,
                    {"YOUTUBE_PROXY_URL": "http://user:topsecret@proxy.local:8080"},
                    clear=False,
                ), patch.dict(
                    sys.modules,
                    {
                        "youtube_transcript_api": fake_mod_blocked,
                        "youtube_transcript_api.proxies": fake_proxies,
                    },
                ):
                    detail_fb, st_fb = await yt.read_item(
                        "dQw4w9WgXcQ",
                        max_chars=500,
                        force_refresh=True,
                    )
                self.assertTrue(st_fb.ok)
                self.assertIn("Watch page fallback description.", detail_fb.markdown)
                self.assertIsNotNone(detail_fb.warning)
                self.assertNotIn("topsecret", detail_fb.warning)
                self.assertLessEqual(len(detail_fb.markdown), 500)

    async def test_youtube_api_key_search_does_not_leak_key_in_urls(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            if req.url.path.endswith("/search"):
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": {"videoId": "dQw4w9WgXcQ"},
                                "snippet": {
                                    "title": "API Search Result",
                                    "description": "Found via API v3",
                                    "channelTitle": "Chan",
                                    "publishedAt": "2025-12-22T00:00:00Z",
                                },
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "dQw4w9WgXcQ",
                            "snippet": {
                                "title": "API Search Result",
                                "description": "Found via API v3",
                                "channelTitle": "Chan",
                                "publishedAt": "2025-12-22T00:00:00Z",
                            },
                            "statistics": {"viewCount": "99999", "likeCount": "1234"},
                        }
                    ]
                },
            )

        real_async_client = httpx.AsyncClient

        def fake_client_factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_async_client(*args, **kwargs)

        tmp, cfg = _temp_config()
        try:
            yt = YouTubeProvider(cfg, FakeFetcher({}))
            with (
                patch.dict(os.environ, {"YOUTUBE_API_KEY": "super-secret-yt-key"}, clear=False),
                patch("intel_radar_mcp.providers.youtube.httpx.AsyncClient", side_effect=fake_client_factory),
            ):
                res = await yt.search(query="mcp", limit=5)
            self.assertTrue(res.status.ok)
            self.assertEqual(res.items[0].metrics["views"], 99999)
            for u in res.source_urls:
                self.assertNotIn("super-secret-yt-key", u)
        finally:
            tmp.cleanup()


class CnPulseProvidersTest(unittest.IsolatedAsyncioTestCase):
    async def test_v2ex_sspai_and_newsnow_board_isolation(self) -> None:
        v2ex_topics = [
            {
                "id": 123456,
                "title": "AI 工具讨论",
                "url": "https://www.v2ex.com/t/123456",
                "content": "大家怎么看？",
                "replies": 45,
                "created": 1766390400,
                "member": {"username": "alice"},
                "node": {"name": "programmer", "title": "程序员"},
            }
        ]
        v2ex_replies = [
            {"member": {"username": "bob"}, "content": "非常好用", "created": 1766390500}
        ]
        sspai_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>少数派</title>
          <item><title>效率指南</title><link>https://sspai.com/post/999</link><description>工具评测</description></item>
        </channel></rss>"""
        fetcher = FakeFetcher(
            {
                "https://www.v2ex.com/api/topics/hot.json": v2ex_topics,
                "https://www.v2ex.com/api/topics/show.json?node_name=python": v2ex_topics,
                "https://www.v2ex.com/api/topics/show.json?id=123456": v2ex_topics,
                "https://www.v2ex.com/api/replies/show.json?topic_id=123456": v2ex_replies,
                "https://sspai.com/feed": sspai_xml,
                "/api/s?id=zhihu": {
                    "status": "success",
                    "updatedTime": 1766390400000,
                    "items": [{"id": "z1", "title": "知乎热榜 1", "url": "https://zhihu.com/q/1"}],
                },
                "/api/s?id=weibo": RadarError("http_error", "HTTP 500", status_code=500),
            }
        )
        tmp, cfg = _temp_config({"newsnow_boards": ["zhihu", "weibo"]})
        try:
            v2ex = V2EXProvider(cfg, fetcher)
            vr = await v2ex.fetch_feed(limit=5)
            self.assertEqual(vr.items[0].metrics["replies"], 45)
            vn = await v2ex.fetch_feed(category="python", limit=5)
            self.assertEqual(len(vn.items), 1)
            self.assertTrue(v2ex.can_read("https://www.v2ex.com/t/123456"))
            self.assertTrue(v2ex.can_read("v2ex:123456"))
            self.assertFalse(v2ex.can_read("https://evil-v2ex.com/t/123456"))
            vd, vst = await v2ex.read_item("https://www.v2ex.com/t/123456", max_chars=2000)
            self.assertTrue(vst.ok)
            self.assertIn("非常好用", vd.markdown)
            self.assertEqual(len(vd.comments), 1)

            sp = await SspaiProvider(cfg, fetcher).fetch_feed(limit=5)
            self.assertEqual(sp.items[0].content_type, "article")

            nn = NewsNowProvider(cfg, fetcher)
            nr = await nn.fetch_feed(limit=10)
            self.assertTrue(nr.status.ok)
            self.assertEqual(len(nr.items), 1)
            self.assertEqual(nr.items[0].extra["board"], "zhihu")
            self.assertIn("weibo", nr.status.warning)

            with self.assertRaises(RadarError):
                await nn.fetch_feed(category="bad board!")
        finally:
            tmp.cleanup()


class RedditOAuthProviderTest(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_when_env_unset(self) -> None:
        tmp, cfg = _temp_config()
        try:
            reddit = RedditOAuthProvider(cfg, FakeFetcher({}))
            with patch.dict(
                os.environ,
                {"REDDIT_CLIENT_ID": "", "REDDIT_CLIENT_SECRET": "", "SOCQ_API_KEY": ""},
                clear=False,
            ):
                enabled, reason = reddit.is_enabled(cfg)
                self.assertFalse(enabled)
                self.assertIn("REDDIT_CLIENT_ID", reason)
                with self.assertRaises(RadarError) as ctx:
                    await reddit.fetch_feed()
                self.assertEqual(ctx.exception.code, "disabled")
        finally:
            tmp.cleanup()

    async def test_oauth_token_401_refresh_and_secret_redaction(self) -> None:
        token_calls = 0
        listing_calls = 0
        listing_payload = {
            "data": {
                "children": [
                    {
                        "kind": "t3",
                        "data": {
                            "id": "abc123",
                            "title": "Local LLM Benchmark",
                            "subreddit": "LocalLLaMA",
                            "author": "researcher",
                            "permalink": "/r/LocalLLaMA/comments/abc123/local_llm/",
                            "url": "https://www.reddit.com/r/LocalLLaMA/comments/abc123/local_llm/",
                            "is_self": True,
                            "selftext": "Benchmark numbers.",
                            "score": 320,
                            "num_comments": 48,
                            "created_utc": 1766390400,
                        },
                    }
                ]
            }
        }
        comments_payload = [
            listing_payload,
            {
                "data": {
                    "children": [
                        {"kind": "t1", "data": {"body": "[deleted]", "author": "[deleted]", "score": 0}},
                        {"kind": "t1", "data": {"body": "Great benchmark!", "author": "reader", "score": 25}},
                    ]
                }
            },
        ]

        def token_stub(url: str) -> dict[str, Any]:
            nonlocal token_calls
            token_calls += 1
            return {"access_token": f"tok-secret-{token_calls}", "expires_in": 3600}

        def listing_stub(url: str) -> Any:
            nonlocal listing_calls
            listing_calls += 1
            if listing_calls == 1:
                raise RadarError("http_error", "401 expired tok-secret-1", status_code=401, url=url)
            return listing_payload

        fetcher = FakeFetcher(
            {
                "https://www.reddit.com/api/v1/access_token": token_stub,
                "https://oauth.reddit.com/r/LocalLLaMA/top": listing_stub,
                "https://oauth.reddit.com/comments/abc123": comments_payload,
                "https://oauth.reddit.com/search": RadarError(
                    "http_error",
                    "leak cid=my-secret-id sec=my-secret-val tok=tok-secret-2",
                    status_code=500,
                ),
            }
        )
        tmp, cfg = _temp_config({"reddit_subreddits": ["LocalLLaMA"]})
        try:
            reddit = RedditOAuthProvider(cfg, fetcher)
            with patch.dict(
                os.environ,
                {"REDDIT_CLIENT_ID": "my-secret-id", "REDDIT_CLIENT_SECRET": "my-secret-val"},
                clear=False,
            ):
                self.assertTrue(reddit.is_enabled(cfg)[0])
                res = await reddit.fetch_feed(category="LocalLLaMA", limit=5)
                self.assertTrue(res.status.ok)
                self.assertEqual(token_calls, 2)  # initial + single 401 refresh
                self.assertEqual(listing_calls, 2)
                self.assertEqual(len(res.items), 1)
                self.assertEqual(res.items[0].id, "reddit:abc123")

                self.assertTrue(reddit.can_read("https://www.reddit.com/r/LocalLLaMA/comments/abc123/local_llm/"))
                self.assertTrue(reddit.can_read("reddit:abc123"))
                self.assertFalse(reddit.can_read("https://notreddit.com/r/LocalLLaMA/comments/abc123/"))

                detail, dst = await reddit.read_item("reddit:abc123")
                self.assertTrue(dst.ok)
                self.assertEqual(len(detail.comments), 1)
                self.assertEqual(detail.comments[0]["text"], "Great benchmark!")

                # Verify secrets redacted from raised RadarError
                with self.assertRaises(RadarError) as ctx:
                    await reddit.search(query="benchmark")
                for secret in ("my-secret-id", "my-secret-val", "tok-secret-2"):
                    self.assertNotIn(secret, ctx.exception.message)
                self.assertIn("[REDACTED]", ctx.exception.message)
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
