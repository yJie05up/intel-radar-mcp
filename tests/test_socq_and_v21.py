"""Offline unit tests for v2.1 SocQ integration, cost guardrails, and QA polish."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from intel_radar_mcp.config import ConfigManager, _strip_url_credentials
from intel_radar_mcp.engine import IntelRadarEngine
from intel_radar_mcp.http_base import DiskCache
from intel_radar_mcp.models import RadarError, SignalItem, SourceStatus
from intel_radar_mcp.providers.base import BaseProvider, ProviderFetchResult, ProviderRegistry
from intel_radar_mcp.providers.cn_pulse import _redact_url_creds
from intel_radar_mcp.providers.reddit import RedditOAuthProvider
from intel_radar_mcp.providers.rednote import RednoteProvider
from intel_radar_mcp.providers.socq_social import (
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
from intel_radar_mcp.providers.x_thread_navigator import XThreadNavigatorProvider
from intel_radar_mcp.providers.youtube import YouTubeProvider, _build_secret_list
from intel_radar_mcp.socq_client import SocQClient


class _FakeSocQ:
    def __init__(self, responses: dict[str, tuple[list[dict[str, Any]], dict[str, Any]]] | None = None, configured: bool = True) -> None:
        self._configured = configured
        self.responses = dict(responses or {})
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def is_configured(self) -> bool:
        return self._configured

    def max_results_per_call(self) -> int:
        return 15

    def feed_ttl_sec(self) -> int:
        return 7200

    def search_ttl_sec(self) -> int:
        return 3600

    def detail_ttl_sec(self) -> int:
        return 86400

    async def run_task(
        self,
        endpoint: str,
        payload: dict[str, Any],
        *,
        ttl_sec: int,
        force_refresh: bool = False,
        source: str = "socq",
        limit: int = 50,
    ) -> tuple[list[dict[str, Any]], dict[str, Any], bool, float]:
        del ttl_sec, force_refresh, source, limit
        self.calls.append((endpoint, payload))
        if endpoint not in self.responses:
            raise RadarError("not_found", f"No fake response for {endpoint}", status_code=404)
        items, meta = self.responses[endpoint]
        return (list(items), dict(meta), False, 1766500000.0)


class _DummyFetcher:
    def __init__(self, cache: DiskCache | None = None) -> None:
        self.cache = cache

    async def fetch_text(self, url: str, **kwargs: Any) -> tuple[str, bool, float]:
        del url, kwargs
        return ("<html><head><title>Video</title></head><body></body></html>", False, 1766500000.0)


class SocQClientTest(unittest.IsolatedAsyncioTestCase):
    async def test_submit_poll_cache_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigManager(Path(tmp) / "subscriptions.json")
            cache = DiskCache(Path(tmp) / "cache")
            calls: list[str] = []
            poll_count = 0

            def handler(request: httpx.Request) -> httpx.Response:
                nonlocal poll_count
                calls.append(f"{request.method} {request.url.path}")
                if request.url.path == "/v1/account":
                    return httpx.Response(200, json={"code": 200, "data": {"credits_balance": 1000}})
                if request.method == "POST" and request.url.path == "/v1/reddit/search":
                    self.assertEqual(request.headers.get("accept-encoding"), "gzip, deflate")
                    self.assertEqual(request.headers.get("x-socq-source"), "skill-rest")
                    return httpx.Response(200, json={"code": 200, "data": {"task_id": "t_123"}})
                if request.method == "GET" and request.url.path == "/v1/tasks/t_123":
                    poll_count += 1
                    if poll_count == 1:
                        return httpx.Response(200, json={"code": 200, "data": {"task_id": "t_123", "status": "running"}})
                    return httpx.Response(
                        200,
                        json={
                            "code": 200,
                            "data": {
                                "task_id": "t_123",
                                "status": "succeeded",
                                "public_id": "reddit/search",
                                "result_count": 1,
                                "credits_amount": 0.2,
                                "results": {"items": [{"id": "p1", "text": "Hello Reddit"}]},
                            },
                        },
                    )
                if request.url.path == "/v1/reddit/popular-feed":
                    return httpx.Response(402, text="no credits sk-test-secret-9999")
                return httpx.Response(404)

            transport = httpx.MockTransport(handler)
            async with httpx.AsyncClient(transport=transport) as http_client:
                socq = SocQClient(cfg, cache=cache, http_client=http_client, poll_interval_sec=0.05)
                with patch.dict(os.environ, {"SOCQ_API_KEY": "sk-test-secret-9999"}, clear=False):
                    acct = await socq.get_account()
                    self.assertEqual(acct["credits_balance"], 1000)

                    items, meta, hit, _ = await socq.run_task(
                        "reddit/search", {"query": "ai"}, ttl_sec=3600, source="reddit"
                    )
                    self.assertFalse(hit)
                    self.assertEqual(len(items), 1)
                    self.assertEqual(meta["credits_amount"], 0.2)

                    # Second call hits disk cache (0 credits, no HTTP calls)
                    before = len(calls)
                    items2, meta2, hit2, _ = await socq.run_task(
                        "reddit/search", {"query": "ai"}, ttl_sec=3600, source="reddit"
                    )
                    self.assertTrue(hit2)
                    self.assertEqual(meta2["credits_amount"], 0)
                    self.assertEqual(len(items2), 1)
                    self.assertEqual(len(calls), before)

                    # Verify secret never written to cache JSON
                    for cache_file in (Path(tmp) / "cache").glob("*.json"):
                        self.assertNotIn("sk-test-secret-9999", cache_file.read_text(encoding="utf-8"))

                    # 402 error redacts API key
                    with self.assertRaises(RadarError) as ctx:
                        await socq.run_task("reddit/popular-feed", {}, ttl_sec=3600, source="reddit")
                    self.assertEqual(ctx.exception.code, "rate_limited")
                    self.assertEqual(ctx.exception.status_code, 402)
                    self.assertNotIn("sk-test-secret-9999", ctx.exception.message)


class DualBackendRedditAndRednoteTest(unittest.IsolatedAsyncioTestCase):
    async def test_reddit_switches_to_socq_and_rednote_works(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigManager(Path(tmp) / "subscriptions.json")
            fake_socq = _FakeSocQ(
                {
                    "reddit/trending-searches": (
                        [{"keyword": "Local LLM", "rank": 1, "url": "https://www.reddit.com/search/?q=Local+LLM"}],
                        {"credits_amount": 0.5},
                    ),
                    "reddit/search": (
                        [
                            {
                                "id": "abc99",
                                "url": "https://www.reddit.com/r/LocalLLaMA/comments/abc99/test/",
                                "text": "Awesome local model\nDetails here",
                                "author": {"username": "alice"},
                                "metrics": {"likes_count": 200, "comments_count": 40},
                            }
                        ],
                        {"credits_amount": 0.2},
                    ),
                    "reddit/posts": (
                        [{"id": "abc99", "url": "https://www.reddit.com/r/LocalLLaMA/comments/abc99/test/", "text": "Post body", "metrics": {"likes_count": 200, "comments_count": 1}}],
                        {"credits_amount": 0.5},
                    ),
                    "reddit/comments": (
                        [{"author": {"username": "bob"}, "text": "Nice!", "metrics": {"likes_count": 10}}],
                        {"credits_amount": 0.3},
                    ),
                    "rednote/search-notes": (
                        [{"id": "xhs1", "url": "https://www.xiaohongshu.com/explore/xhs1?xsec_token=tok", "text": "AI工作流笔记", "metrics": {"likes_count": 500}}],
                        {"credits_amount": 1.0},
                    ),
                }
            )
            with patch.dict(os.environ, {"REDDIT_CLIENT_ID": "", "REDDIT_CLIENT_SECRET": ""}, clear=False):
                reddit = RedditOAuthProvider(cfg, _DummyFetcher(), socq=fake_socq)  # type: ignore[arg-type]
                self.assertTrue(reddit.is_enabled(cfg)[0])
                self.assertTrue(reddit.is_paid(cfg))
                self.assertEqual(reddit.describe(cfg)["backend"], "socq")

                tr = await reddit.fetch_feed(category="trending", limit=5)
                self.assertEqual(tr.items[0].title, "Local LLM")
                self.assertIn("credits used: 0.5", tr.status.warning or "")

                sr = await reddit.search(query="local llm", limit=5)
                self.assertEqual(sr.items[0].title, "Awesome local model")
                self.assertIn("r/LocalLLaMA", sr.items[0].tags)

                rd, rst = await reddit.read_item("https://www.reddit.com/r/LocalLLaMA/comments/abc99/test/", max_chars=2000)
                self.assertTrue(rst.ok)
                self.assertIn("Post body", rd.markdown)
                self.assertEqual(len(rd.comments), 1)

                rednote = RednoteProvider(cfg, _DummyFetcher(), socq=fake_socq)  # type: ignore[arg-type]
                self.assertTrue(rednote.is_paid(cfg))
                self.assertTrue(rednote.can_read("https://www.xiaohongshu.com/explore/xhs1?xsec_token=tok"))
                self.assertFalse(rednote.can_read("https://evil-xiaohongshu.com/explore/xhs1"))
                xr = await rednote.search(query="AI", limit=5)
                self.assertEqual(xr.items[0].title, "AI工作流笔记")

    async def test_youtube_falls_back_to_socq_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigManager(Path(tmp) / "subscriptions.json")
            cache = DiskCache(Path(tmp) / "cache")
            fake_socq = _FakeSocQ(
                {
                    "youtube/transcripts": (
                        [{"id": "EWvNQjAaOHw", "text": "Transcript via SocQ fallback content."}],
                        {"credits_amount": 0.5},
                    )
                }
            )
            yt = YouTubeProvider(cfg, _DummyFetcher(cache=cache), socq=fake_socq)  # type: ignore[arg-type]
            with patch("intel_radar_mcp.providers.youtube._fetch_transcript_sync", side_effect=RuntimeError("RequestBlocked")):
                detail, status = await yt.read_item("https://www.youtube.com/watch?v=EWvNQjAaOHw", max_chars=2000)
                self.assertTrue(status.ok)
                self.assertIn("Transcript via SocQ fallback content.", detail.markdown)
                self.assertIn("SocQ fallback", detail.warning or "")
                self.assertLessEqual(len(detail.markdown), 2000)


class PaidGuardAndQaPolishTest(unittest.IsolatedAsyncioTestCase):
    async def test_free_preset_skips_paid_and_enforces_filters_and_search_diversity(self) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()

        class _PaidStub(BaseProvider):
            name = "rednote"
            display_name = "Rednote"
            category = "cn"
            def is_paid(self, config: ConfigManager) -> bool:
                return True
            async def fetch_feed(self, **kwargs: Any) -> ProviderFetchResult:
                raise AssertionError("Paid provider must NOT be called in free preset!")

        class _FreeStub(BaseProvider):
            def __init__(self, cfg: ConfigManager, fetcher: Any, name: str, items: list[SignalItem]) -> None:
                super().__init__(cfg, fetcher)
                self.name = name
                self.supports_search = True
                self._items = items
            async def fetch_feed(self, **kwargs: Any) -> ProviderFetchResult:
                return ProviderFetchResult(self._items, SourceStatus(source=self.name, ok=True, item_count=len(self._items)))
            async def search(self, **kwargs: Any) -> ProviderFetchResult:
                return ProviderFetchResult(self._items, SourceStatus(source=self.name, ok=True, item_count=len(self._items)))

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "subscriptions.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "presets": {"all": ["hn", "x", "rednote"]},
                        "filters": {"min_points_hn": 80, "min_views_x": 50, "min_likes_bsky": 30},
                    }
                ),
                encoding="utf-8",
            )
            cfg = ConfigManager(cfg_path)
            reg = ProviderRegistry()
            hn_items = [
                SignalItem(id=f"hn:{i}", source="hn", title=f"HN {i}", url=f"https://hn.ex/{i}", canonical_url=f"https://hn.ex/{i}", published_at=now_iso, signal_score=95.0 - i, metrics={"points": 200 if i < 5 else 20})
                for i in range(6)
            ]
            x_items = [
                SignalItem(id=f"x:{i}", source="x", title=f"X {i}", url=f"https://x.ex/{i}", canonical_url=f"https://x.ex/{i}", published_at=now_iso, signal_score=70.0 - i, metrics={"views": 100 if i < 3 else 5})
                for i in range(4)
            ]
            reg.register(_FreeStub(cfg, None, "hn", hn_items))
            reg.register(_FreeStub(cfg, None, "x", x_items))
            reg.register(_PaidStub(cfg, None))
            engine = IntelRadarEngine(config=cfg, fetcher=_DummyFetcher(), registry=reg)  # type: ignore[arg-type]

            items, meta = await engine.get_radar(preset="all", hours=48, min_signal=0, limit=10)
            # Paid skipped, min_points_hn dropped hn:5, min_views_x dropped x:3
            self.assertIn("Paid SocQ source", meta.source_status["rednote"]["warning"])
            ids = {it.id for it in items}
            self.assertNotIn("hn:5", ids)
            self.assertNotIn("x:3", ids)

            # 2-source search diversity: both hn and x appear in top 6!
            s_items, _ = await engine.search_signals("ai", sources=["hn", "x"], limit=6)
            self.assertEqual(len(s_items), 6)
            self.assertIn("hn", {it.source for it in s_items})
            self.assertIn("x", {it.source for it in s_items})

    def test_security_polish_helpers(self) -> None:
        # Malformed port does not raise ValueError
        self.assertEqual(_strip_url_credentials("https://user:pass@example.com:badport/api"), "https://newsnow.busiyi.world")

        # DiskCache strips embedded URL userinfo before persisting JSON
        with tempfile.TemporaryDirectory() as tmp:
            cache = DiskCache(Path(tmp))
            cache.set("https://alice:supersecret@example.com/api", "ok")
            saved = next(Path(tmp).glob("*.json")).read_text(encoding="utf-8")
            self.assertNotIn("supersecret", saved)

        # Unquoted secrets included in YouTube secret list
        secrets = _build_secret_list("http://user:my%20secret@proxy.local:8080")
        self.assertIn("my secret", secrets)

        # cn_pulse ignores <4 char words when redacting credentials
        redacted = _redact_url_creds("bad request at https://ab:superpass@host/api", "https://ab:superpass@host", "https://host")
        self.assertNotIn("superpass", redacted)
        self.assertIn("bad", redacted)


class SocQSocialAndFallbackV22Test(unittest.IsolatedAsyncioTestCase):
    async def test_all_12_socq_social_providers_contracts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigManager(Path(tmp) / "subscriptions.json")
            sample_item = [{"id": "s1", "url": "https://example.com/p/1", "text": "High signal post", "metrics": {"likes_count": 42}}]
            fake_socq = _FakeSocQ(
                {
                    ep: (sample_item, {"credits_amount": 0.5})
                    for ep in (
                        "linkedin/search-posts", "linkedin/profile-posts", "linkedin/posts", "linkedin/post-comments",
                        "threads/search", "threads/user-posts", "threads/posts", "threads/post-replies",
                        "telegram/channel-posts", "telegram/channel-search", "telegram/post-detail", "telegram/post-comments",
                        "douyin/video-search", "douyin/user-videos", "douyin/video-detail", "douyin/video-comments",
                        "tiktok/trending-keywords", "tiktok/trending-feed", "tiktok/search", "tiktok/user-videos", "tiktok/videos", "tiktok/video-transcript", "tiktok/comments",
                        "instagram/trending-reels", "instagram/hashtag-posts", "instagram/search", "instagram/posts", "instagram/post-info", "instagram/transcript", "instagram/comments",
                        "facebook/posts", "facebook/comments",
                        "pinterest/search", "pinterest/user-pins", "pinterest/pins",
                        "twitch/user-videos", "twitch/clip",
                        "kwai/user-posts", "kwai/post",
                        "snapchat/profile", "snapchat/spotlight", "snapchat/spotlight-comments",
                        "truth-social/user-posts", "truth-social/post",
                    )
                }
            )
            disabled_socq = _FakeSocQ(configured=False)
            classes = [
                (LinkedInProvider, "https://www.linkedin.com/posts/abc", "https://evil-linkedin.com/posts/abc"),
                (ThreadsProvider, "https://www.threads.net/@meta/post/1", "https://evil-threads.net/@meta/post/1"),
                (TelegramProvider, "https://t.me/durov/10", "https://evil-t.me/durov/10"),
                (DouyinProvider, "https://www.douyin.com/video/123", "https://evil-douyin.com/video/123"),
                (TikTokProvider, "https://www.tiktok.com/@ai/video/1", "https://evil-tiktok.com/@ai/video/1"),
                (InstagramProvider, "https://www.instagram.com/reel/abc/", "https://evil-instagram.com/reel/abc/"),
                (FacebookProvider, "https://www.facebook.com/Meta/posts/1", "https://evil-facebook.com/Meta/posts/1"),
                (PinterestProvider, "https://www.pinterest.com/pin/123/", "https://evil-pinterest.com/pin/123/"),
                (TwitchProvider, "https://clips.twitch.tv/Clip1", "https://evil-twitch.tv/Clip1"),
                (KwaiProvider, "https://www.kuaishou.com/short-video/1", "https://evil-kuaishou.com/short-video/1"),
                (SnapchatProvider, "https://www.snapchat.com/spotlight/1", "https://evil-snapchat.com/spotlight/1"),
                (TruthSocialProvider, "https://truthsocial.com/@user/1", "https://evil-truthsocial.com/@user/1"),
            ]
            for cls, good_url, bad_url in classes:
                p_off = cls(cfg, _DummyFetcher(), socq=disabled_socq)  # type: ignore[arg-type]
                self.assertFalse(p_off.is_enabled(cfg)[0], cls.__name__)
                self.assertTrue(p_off.is_paid(cfg), cls.__name__)

                p = cls(cfg, _DummyFetcher(), socq=fake_socq)  # type: ignore[arg-type]
                self.assertTrue(p.is_enabled(cfg)[0], cls.__name__)
                self.assertTrue(p.can_read(good_url), f"{cls.__name__} should accept {good_url}")
                self.assertFalse(p.can_read(bad_url), f"{cls.__name__} should reject {bad_url}")

                # feed: account-only providers pass category; the rest work out-of-the-box
                cat = "sampleuser" if cls in (TwitchProvider, KwaiProvider, SnapchatProvider, TruthSocialProvider) else None
                feed_res = await p.fetch_feed(category=cat, limit=3)
                self.assertTrue(feed_res.status.ok, cls.__name__)
                self.assertEqual(len(feed_res.items), 1, cls.__name__)

                if p.supports_search:
                    s_res = await p.search(query="AI", limit=3)
                    self.assertTrue(s_res.status.ok, cls.__name__)
                if p.supports_author:
                    prof, a_res = await p.get_author(handle="sampleuser", limit=3)
                    self.assertTrue(a_res.status.ok, cls.__name__)
                    self.assertEqual(prof["source"], p.name)
                detail, st = await p.read_item(good_url, max_chars=500)
                self.assertTrue(st.ok, cls.__name__)
                self.assertLessEqual(len(detail.markdown), 500)

            # Verify strict OpenAPI 3.1 payloads (no disallowed params; min/multipleOf constraints respected)
            for ep, payload in fake_socq.calls:
                if ep == "threads/search":
                    self.assertEqual(set(payload.keys()), {"query"})
                elif ep == "douyin/video-search":
                    self.assertEqual(set(payload.keys()), {"query"})
                elif ep == "telegram/channel-posts":
                    self.assertIn("url", payload)
                    self.assertNotIn("urls", payload)
                elif ep == "linkedin/search-posts":
                    self.assertGreaterEqual(payload["results_limit"], 10)
                    self.assertEqual(payload["results_limit"] % 10, 0)
                elif ep == "tiktok/trending-feed":
                    self.assertGreaterEqual(payload["results_limit"], 4)
                elif ep == "tiktok/user-videos":
                    self.assertGreaterEqual(payload["results_limit"], 20)
                elif ep == "douyin/user-videos":
                    self.assertLessEqual(payload["results_limit"], 20)

    async def test_x_and_youtube_socq_fallbacks(self) -> None:
        class _NotFoundFetcher:
            cache = None
            async def fetch_text(self, url: str, **kwargs: Any) -> tuple[str, bool, float]:
                del kwargs
                if "search=" in url:
                    return ("<html><body><main></main></body></html>", False, 1766500000.0)
                raise RadarError("not_found", "404", source="x", status_code=404, url=url)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigManager(Path(tmp) / "subscriptions.json")
            fake_socq = _FakeSocQ(
                {
                    "x/trends": ([{"keyword": "#AI", "url": "https://x.com/search?q=AI"}], {"credits_amount": 0.5}),
                    "x/search": ([{"id": "101", "url": "https://x.com/alice/status/101", "text": "Fallback X search hit", "author": {"username": "alice"}, "metrics": {"likes_count": 100}}], {"credits_amount": 0.5}),
                    "x/user-posts": ([{"id": "102", "url": "https://x.com/bob/status/102", "text": "Fallback author post", "author": {"username": "bob"}, "metrics": {"likes_count": 50}}], {"credits_amount": 0.5}),
                    "x/thread-context": ([{"id": "103", "url": "https://x.com/carol/status/103", "text": "Thread part 1", "author": {"username": "carol"}}, {"id": "104", "text": "Thread part 2"}], {"credits_amount": 0.5}),
                    "youtube/trending-videos": ([{"id": "EWvNQjAaOHw", "title": "Trending AI Video", "url": "https://www.youtube.com/watch?v=EWvNQjAaOHw", "metrics": {"views_count": 12000}}], {"credits_amount": 0.5}),
                    "youtube/search": ([{"id": "EWvNQjAaOHw", "title": "Searched AI Video", "url": "https://www.youtube.com/watch?v=EWvNQjAaOHw", "metrics": {"views_count": 8000}}], {"credits_amount": 0.5}),
                }
            )
            xp = XThreadNavigatorProvider(cfg, _NotFoundFetcher(), socq=fake_socq)  # type: ignore[arg-type]
            tr = await xp.fetch_feed(category="native-trends", limit=5)
            self.assertEqual(tr.items[0].title, "#AI")
            sr = await xp.search(query="claude", limit=5)
            self.assertIn("Fallback X search hit", sr.items[0].title)
            _, ar = await xp.get_author(handle="bob", limit=5)
            self.assertIn("Fallback author post", ar.items[0].title)
            detail, st = await xp.read_item("https://x.com/carol/status/103", max_chars=2000)
            self.assertTrue(st.ok)
            self.assertIn("Thread part 2", detail.markdown)

            yp = YouTubeProvider(cfg, _DummyFetcher(), socq=fake_socq)  # type: ignore[arg-type]
            with patch.dict(os.environ, {"YOUTUBE_API_KEY": ""}, clear=False):
                yt_tr = await yp.fetch_feed(category="trending", limit=5)
                self.assertEqual(yt_tr.items[0].title, "Trending AI Video")
                yt_sr = await yp.search(query="karpathy", limit=5)
                self.assertEqual(yt_sr.items[0].title, "Searched AI Video")


if __name__ == "__main__":
    unittest.main()
