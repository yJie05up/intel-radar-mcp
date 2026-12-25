"""Unit tests for SeenLedger, BriefingArchive, config v2.3, and engine history/seen integration."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from intel_radar_mcp import BriefingArchive, SeenLedger, __version__, server
from intel_radar_mcp.config import ConfigManager, DEFAULT_SUBSCRIPTIONS
from intel_radar_mcp.dedup import canonicalize_url
from intel_radar_mcp.engine import IntelRadarEngine, build_default_registry
from intel_radar_mcp.http_base import DiskCache, HttpFetcher
from intel_radar_mcp.models import RadarError, SignalItem, SourceStatus
from intel_radar_mcp.providers.base import BaseProvider, ProviderFetchResult, ProviderRegistry
from intel_radar_mcp.state import default_state_dir


def _make_item(
    item_id: str,
    source: str,
    title: str,
    url: str,
    *,
    score: float = 80.0,
    published_at: str | None = None,
) -> SignalItem:
    if published_at is None:
        published_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return SignalItem(
        id=item_id,
        source=source,
        title=title,
        url=url,
        canonical_url=canonicalize_url(url),
        published_at=published_at,
        signal_score=score,
        matched_sources=[source],
    )


class _StubProvider(BaseProvider):
    def __init__(
        self,
        name: str,
        feed_items: list[SignalItem] | None = None,
        search_items: list[SignalItem] | None = None,
    ) -> None:
        self.name = name
        self.display_name = name
        self.supports_search = True
        self.supports_author = False
        self.supports_read = False
        self._feed_items = list(feed_items or [])
        self._search_items = list(search_items or [])
        self.search_calls = 0

    async def fetch_feed(self, **kwargs) -> ProviderFetchResult:
        return ProviderFetchResult(
            items=list(self._feed_items),
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=True,
                item_count=len(self._feed_items),
                fetched_at=datetime.now(timezone.utc).timestamp(),
            ),
            source_urls=["https://example.com/feed"],
        )

    async def search(self, query: str, **kwargs) -> ProviderFetchResult:
        self.search_calls += 1
        return ProviderFetchResult(
            items=list(self._search_items),
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=True,
                item_count=len(self._search_items),
                fetched_at=datetime.now(timezone.utc).timestamp(),
            ),
            source_urls=["https://example.com/search"],
        )


class SeenLedgerTest(unittest.TestCase):
    def test_canonical_url_and_id_matching_and_scope_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = SeenLedger(Path(tmp))
            item1 = _make_item(
                "hn:100",
                "hn",
                "Release v1",
                "http://www.example.com/post/?utm_source=hn&ref=abc",
            )
            self.assertEqual(ledger.mark_seen([item1], scope="daily", briefing_id="2026-12-25-daily"), 1)
            # Re-marking same fresh item returns 0 newly marked
            self.assertEqual(ledger.mark_seen([item1], scope="daily"), 0)

            # Scheme + www + trailing slash + tracking params match
            variant = _make_item(
                "bsky:999",
                "bsky",
                "Same Post",
                "https://example.com/post?fbclid=xyz&utm_medium=social",
            )
            self.assertTrue(ledger.is_seen(variant, scope="daily"))
            # Scope isolation
            self.assertFalse(ledger.is_seen(variant, scope="weekly"))

            # Exact ID match even with different URL
            same_id = _make_item("hn:100", "hn", "Moved Post", "https://other.example.org/new")
            self.assertTrue(ledger.is_seen(same_id, scope="daily"))
            self.assertFalse(ledger.is_seen(same_id, scope="weekly"))

            # Raw URL string accepted by mark_seen & is_seen
            self.assertEqual(ledger.mark_seen(["https://raw.example.com/a?si=123"], scope="weekly"), 1)
            self.assertTrue(ledger.is_seen("http://www.raw.example.com/a/", scope="weekly"))

            # Persistence across instances
            reloaded = SeenLedger(Path(tmp))
            self.assertTrue(reloaded.is_seen(variant, scope="daily"))
            self.assertEqual(reloaded.stats()["total_entries"], 2)
            self.assertEqual(reloaded.stats()["scopes"], {"daily": 1, "weekly": 1})

            # Verify no leftover temp files
            files = [p.name for p in Path(tmp).iterdir()]
            self.assertEqual(files, ["seen.json"])

    def test_ttl_expiry_prune_clear_and_filter_unseen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = SeenLedger(Path(tmp))
            old_ts = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat().replace("+00:00", "Z")
            fresh_item = _make_item("hn:2", "hn", "Fresh", "https://example.com/fresh")
            stale_item = _make_item("hn:1", "hn", "Stale", "https://example.com/stale")
            ledger.mark_seen([fresh_item, stale_item], scope="default")

            # Backdate stale item directly on disk (tests fresh reload without mtime issues)
            data = json.loads(ledger.path.read_text(encoding="utf-8"))
            data["scopes"]["default"]["https://example.com/stale"]["last_seen_at"] = old_ts
            data["scopes"]["default"]["https://example.com/stale"]["first_seen_at"] = old_ts
            ledger.path.write_text(json.dumps(data, indent=2), encoding="utf-8")

            self.assertFalse(ledger.is_seen(stale_item, scope="default", ttl_days=30))
            self.assertTrue(ledger.is_seen(stale_item, scope="default", ttl_days=60))
            self.assertTrue(ledger.is_seen(fresh_item, scope="default", ttl_days=30))

            unseen, filtered_count = ledger.filter_unseen(
                [fresh_item, stale_item], scope="default", ttl_days=30
            )
            self.assertEqual(filtered_count, 1)
            self.assertEqual([it.id for it in unseen], ["hn:1"])

            self.assertEqual(len(ledger.list_entries(scope="default", days=10)), 1)
            self.assertEqual(len(ledger.list_entries(scope="default", days=60)), 2)

            pruned = ledger.prune(ttl_days=30)
            self.assertEqual(pruned, 1)
            self.assertEqual(ledger.stats()["total_entries"], 1)

            cleared = ledger.clear(scope="default")
            self.assertEqual(cleared, 1)
            self.assertEqual(ledger.stats()["total_entries"], 0)

    def test_corrupt_seen_json_recovers_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            seen_path = Path(tmp) / "seen.json"
            seen_path.write_text("{broken json", encoding="utf-8")
            ledger = SeenLedger(Path(tmp))
            self.assertEqual(ledger.stats()["total_entries"], 0)
            self.assertEqual(ledger.mark_seen(["https://example.com/recover"]), 1)
            self.assertTrue(ledger.is_seen("https://example.com/recover"))


class BriefingArchiveTest(unittest.TestCase):
    def test_save_auto_extract_urls_mark_seen_and_disambiguate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            ledger = SeenLedger(state_dir)
            archive = BriefingArchive(state_dir)

            md = (
                "# Daily AI Radar\n\n"
                "## vLLM Inference Update\n"
                "Fast paged attention release at https://github.com/vllm-project/vllm?utm_source=x.\n\n"
                "## 中文模型动态\n"
                "开源大模型量化推理提速方案：https://huggingface.co/papers/2501.00001\n"
            )
            res1 = archive.save(
                md,
                profile="Tech News",
                date_str="2026-12-25",
                mark_seen_ledger=ledger,
                seen_scope="daily",
            )
            self.assertEqual(res1["briefing_id"], "2026-12-25-tech-news")
            self.assertEqual(res1["url_count"], 2)
            self.assertEqual(res1["marked_seen"], 2)
            self.assertTrue(ledger.is_seen("https://github.com/vllm-project/vllm", scope="daily"))
            self.assertTrue(ledger.is_seen("https://huggingface.co/papers/2501.00001", scope="daily"))

            saved_text = Path(res1["path"]).read_text(encoding="utf-8")
            self.assertTrue(saved_text.startswith("---\n"))
            self.assertIn("date: 2026-12-25", saved_text)
            self.assertIn("profile: Tech News", saved_text)
            self.assertIn("item_urls:", saved_text)

            # Second save on same date/profile auto-disambiguates
            res2 = archive.save(md, profile="Tech News", date_str="2026-12-25", overwrite=False)
            self.assertEqual(res2["briefing_id"], "2026-12-25-tech-news-2")

            # Overwrite keeps original briefing_id
            res3 = archive.save(md, profile="Tech News", date_str="2026-12-25", overwrite=True)
            self.assertEqual(res3["briefing_id"], "2026-12-25-tech-news")

    def test_bm25_search_english_chinese_mixed_and_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = BriefingArchive(Path(tmp))
            today = datetime.now(timezone.utc).date()
            recent_date = today.isoformat()
            old_date = (today - timedelta(days=45)).isoformat()

            archive.save(
                "# Recent Tech\n\n"
                "## vLLM Speculative Decoding\n"
                "vLLM introduced speculative decoding benchmarks for serving latency. "
                "See https://github.com/vllm-project/vllm.\n\n"
                "## 大模型量化推理优化\n"
                "讨论了 vLLM 在 INT4 量化推理下的吞吐量提升与显存优化方案。\n",
                profile="tech-news",
                date_str=recent_date,
            )
            archive.save(
                "# Recent Macro\n\n"
                "## Semiconductor Supply Chain\n"
                "Foundry capacity expansion across East Asia.\n",
                profile="macro",
                date_str=recent_date,
            )
            archive.save(
                "# Old Tech\n\n"
                "## Ancient vLLM Note\n"
                "vLLM early release history.\n",
                profile="tech-news",
                date_str=old_date,
            )

            # English query
            en_hits = archive.search("speculative decoding", days=30)
            self.assertGreaterEqual(len(en_hits), 1)
            self.assertIn("vLLM Speculative Decoding", en_hits[0].title)
            self.assertEqual(en_hits[0].source, "history")
            self.assertTrue(en_hits[0].id.startswith(f"history:{recent_date}-tech-news#"))
            self.assertEqual(en_hits[0].url, "https://github.com/vllm-project/vllm")
            self.assertLessEqual(len(en_hits[0].summary), 360)
            self.assertGreaterEqual(en_hits[0].signal_score, 0.0)
            self.assertLessEqual(en_hits[0].signal_score, 100.0)
            self.assertIn("bm25", en_hits[0].extra)

            # Chinese query
            zh_hits = archive.search("量化推理", days=30)
            self.assertGreaterEqual(len(zh_hits), 1)
            self.assertIn("大模型量化推理优化", zh_hits[0].title)

            # Mixed query
            mix_hits = archive.search("vLLM INT4 量化", days=30)
            self.assertGreaterEqual(len(mix_hits), 1)
            self.assertIn("大模型量化推理优化", mix_hits[0].title)

            # Time window filter excludes 45-day-old briefing when days=30
            self.assertEqual(archive.search("Ancient", days=30), [])
            self.assertEqual(len(archive.search("Ancient", days=60)), 1)

            # Profile filter
            self.assertEqual(archive.search("Semiconductor", days=30, profile="tech-news"), [])
            self.assertEqual(len(archive.search("Semiconductor", days=30, profile="macro")), 1)

            # list_briefings newest first
            listing = archive.list_briefings()
            self.assertEqual(len(listing), 3)
            self.assertEqual(listing[-1]["date"], old_date)
            self.assertEqual(len(archive.list_briefings(days=30, profile="tech-news")), 1)

    def test_read_and_path_traversal_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            archive = BriefingArchive(Path(tmp))
            saved = archive.save("# Safe Briefing\n\n## Sec\nHello world.", profile="safe", date_str="2026-12-25")

            detail = archive.read(f"history:{saved['briefing_id']}")
            self.assertEqual(detail.id, f"history:{saved['briefing_id']}")
            self.assertEqual(detail.source, "history")
            self.assertEqual(detail.content_type, "briefing")
            self.assertEqual(detail.tags, ["history", "safe"])
            self.assertIn("Hello world.", detail.markdown)

            # Section fragment stripped safely when reading search result IDs
            detail_frag = archive.read(f"history:{saved['briefing_id']}#1")
            self.assertEqual(detail_frag.id, f"history:{saved['briefing_id']}")

            # Traversal and invalid IDs rejected
            for bad_id in ("../secret", "history:../secret", "a/b", "a\\b", "/etc/passwd", "C:\\Windows\\win.ini", ""):
                with self.assertRaises(RadarError) as ctx:
                    archive.read(bad_id)
                self.assertEqual(ctx.exception.code, "invalid_argument")
                self.assertEqual(ctx.exception.source, "history")

            # Missing valid ID -> not_found
            with self.assertRaises(RadarError) as ctx:
                archive.read("2026-01-01-nonexistent")
            self.assertEqual(ctx.exception.code, "not_found")
            self.assertEqual(ctx.exception.source, "history")


class ConfigAndVersionContractTest(unittest.TestCase):
    def test_subscriptions_json_matches_defaults_and_presets(self) -> None:
        subs_path = REPO_ROOT / "subscriptions.json"
        disk_data = json.loads(subs_path.read_text(encoding="utf-8"))
        self.assertEqual(disk_data, DEFAULT_SUBSCRIPTIONS)
        self.assertEqual(len(DEFAULT_SUBSCRIPTIONS["presets"]), 13)
        self.assertIn("vertical-watch", DEFAULT_SUBSCRIPTIONS["presets"])
        self.assertEqual(
            DEFAULT_SUBSCRIPTIONS["presets"]["vertical-watch"],
            ["github:releases", "custom_rss", "substack", "youtube", "hf:papers"],
        )
        self.assertEqual(__version__, "2.3.0")

    def test_merge_defaults_shallow_merges_state_and_reader(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "subscriptions.json"
            cfg_path.write_text(
                json.dumps({"state": {"seen_ttl_days": 14}, "reader": {"fallback": "jina"}}),
                encoding="utf-8",
            )
            mgr = ConfigManager(cfg_path)
            cfg = mgr.get()
            self.assertEqual(cfg["state"], {"seen_ttl_days": 14, "history_default_days": 30})
            self.assertEqual(cfg["reader"], {"fallback": "jina"})

            with patch.dict(
                os.environ,
                {
                    "GITHUB_TOKEN": "ghp_secret_value_should_never_appear",
                    "INTEL_RADAR_READER_FALLBACK": "NONE",
                    "FEISHU_WEBHOOK_URL": "https://open.feishu.cn/open-apis/bot/v2/hook/secret",
                    "DINGTALK_WEBHOOK_URL": "",
                    "SLACK_WEBHOOK_URL": "",
                    "SMTP_HOST": "smtp.example.com",
                    "SMTP_FROM": "",
                    "SMTP_TO": "ops@example.com",
                    "INTEL_RADAR_STATE_DIR": str(Path(tmp) / "custom_state"),
                },
                clear=False,
            ):
                status = mgr.env_status()
                self.assertTrue(status["github_token_set"])
                self.assertEqual(status["reader_fallback"], "none")
                self.assertTrue(status["feishu_webhook_set"])
                self.assertFalse(status["dingtalk_webhook_set"])
                self.assertFalse(status["slack_webhook_set"])
                self.assertFalse(status["smtp_configured"])
                self.assertEqual(status["state_dir"], str(Path(tmp) / "custom_state"))
                self.assertNotIn("ghp_secret_value_should_never_appear", json.dumps(status))
                self.assertEqual(default_state_dir(), Path(tmp) / "custom_state")

            with patch.dict(
                os.environ,
                {
                    "INTEL_RADAR_READER_FALLBACK": "UNSUPPORTED_MODE",
                    "SMTP_HOST": "smtp.example.com",
                    "SMTP_FROM": "radar@example.com",
                    "SMTP_TO": "ops@example.com",
                },
                clear=False,
            ):
                status2 = mgr.env_status()
                self.assertEqual(status2["reader_fallback"], "none")
                self.assertTrue(status2["smtp_configured"])

    def test_exact_31_providers_and_6_mcp_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = ConfigManager(Path(tmp) / "missing.json")
            fetcher = HttpFetcher(cache=DiskCache(Path(tmp) / "cache"))
            registry = build_default_registry(cfg, fetcher)
            self.assertEqual(len(registry.all()), 31)
            self.assertNotIn("history", [p.name for p in registry.all()])

            tool_names = [t.name for t in server.mcp._tool_manager.list_tools()]
            self.assertEqual(
                set(tool_names),
                {"list_sources", "get_radar", "get_source_feed", "search_signals", "get_author", "read_signal"},
            )
            self.assertEqual(len(tool_names), 6)


class EngineStateAndHistoryTest(unittest.IsolatedAsyncioTestCase):
    async def test_radar_and_source_feed_seen_controls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "subscriptions.json"
            cfg_path.write_text(
                json.dumps({"presets": {"tiny": ["stub"]}}),
                encoding="utf-8",
            )
            items = [
                _make_item("stub:1", "stub", "Top Seen Item", "https://example.com/1", score=95),
                _make_item("stub:2", "stub", "Second Item", "https://example.com/2", score=85),
                _make_item("stub:3", "stub", "Third Item", "https://example.com/3", score=75),
            ]
            stub = _StubProvider("stub", feed_items=items, search_items=items)
            registry = ProviderRegistry()
            registry.register(stub)
            fetcher = HttpFetcher(cache=DiskCache(tmp_path / "cache"))
            engine = IntelRadarEngine(
                config=ConfigManager(cfg_path),
                fetcher=fetcher,
                registry=registry,
                state_dir=tmp_path / "state",
            )
            try:
                # First radar sweep marks top 2 as seen in scope 'morning'
                first, meta1 = await engine.get_radar(
                    preset="tiny", limit=2, mark_seen=True, seen_scope="morning"
                )
                self.assertEqual([it.id for it in first], ["stub:1", "stub:2"])
                self.assertIsNone(meta1.warning)

                # Second sweep with exclude_seen filters BEFORE limit -> returns stub:3
                second, meta2 = await engine.get_radar(
                    preset="tiny", limit=2, exclude_seen=True, seen_scope="morning"
                )
                self.assertEqual([it.id for it in second], ["stub:3"])
                self.assertIn("Filtered 2 previously seen item(s) in scope 'morning'.", meta2.warning or "")

                # Different scope still returns top 2
                other_scope, _ = await engine.get_radar(
                    preset="tiny", limit=2, exclude_seen=True, seen_scope="evening"
                )
                self.assertEqual([it.id for it in other_scope], ["stub:1", "stub:2"])

                # get_source_feed with exclude_seen & mark_seen
                feed1, fmeta1 = await engine.get_source_feed(
                    "stub", limit=1, exclude_seen=True, seen_scope="morning", mark_seen=True
                )
                self.assertEqual([it.id for it in feed1], ["stub:3"])
                self.assertIn("Filtered 2 previously seen item(s) in scope 'morning'.", fmeta1.warning or "")

                feed2, fmeta2 = await engine.get_source_feed(
                    "stub", limit=2, exclude_seen=True, seen_scope="morning"
                )
                self.assertEqual(feed2, [])
                self.assertIn("Filtered 3 previously seen item(s) in scope 'morning'.", fmeta2.warning or "")
            finally:
                await fetcher.aclose()

    async def test_search_and_read_history_and_default_search_excludes_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            stub = _StubProvider(
                "stub",
                search_items=[_make_item("stub:1", "stub", "Stub Hit", "https://example.com/stub")],
            )
            registry = ProviderRegistry()
            registry.register(stub)
            fetcher = HttpFetcher(cache=DiskCache(tmp_path / "cache"))
            engine = IntelRadarEngine(
                config=ConfigManager(tmp_path / "missing.json"),
                fetcher=fetcher,
                registry=registry,
                state_dir=tmp_path / "state",
            )
            try:
                today = datetime.now(timezone.utc).date().isoformat()
                saved_tech = engine.archive.save(
                    "# Tech Digest\n\n"
                    "## MCP Evolution\n"
                    "Intel Radar v2.3 adds persistent history search.\n\n"
                    "## Another History Section\n"
                    "More notes on Intel Radar offline BM25 retrieval.\n",
                    profile="tech-news",
                    date_str=today,
                )
                engine.archive.save(
                    "# Finance Digest\n\n"
                    "## Market Notes\n"
                    "Intel Radar coverage of macro bonds.\n",
                    profile="finance",
                    date_str=today,
                )

                # Default sources=None must NOT hit history
                default_hits, default_meta = await engine.search_signals("Intel Radar", days=7)
                self.assertEqual(stub.search_calls, 1)
                self.assertNotIn("history", default_meta.source_status)
                self.assertEqual([it.source for it in default_hits], ["stub"])

                # Explicit sources=["history"] hits archive and preserves distinct sections
                hist_hits, hist_meta = await engine.search_signals("Intel Radar", sources=["history"], days=7)
                self.assertEqual(stub.search_calls, 1)
                self.assertIn("history", hist_meta.source_status)
                self.assertEqual(len(hist_hits), 3)
                self.assertTrue(all(it.source == "history" for it in hist_hits))

                # Scoped history:<profile>
                tech_hits, tech_meta = await engine.search_signals(
                    "Intel Radar", sources=["history:tech-news"], days=7
                )
                self.assertIn("history:tech-news", tech_meta.source_status)
                self.assertEqual(len(tech_hits), 2)
                self.assertTrue(all("tech-news" in it.tags for it in tech_hits))

                # read_signal with history: prefix and truncation
                detail, rmeta = await engine.read_signal(f"history:{saved_tech['briefing_id']}", max_chars=80)
                self.assertEqual(detail.source, "history")
                self.assertTrue(detail.truncated)
                self.assertLessEqual(len(detail.markdown), 80)
                self.assertIn("history", rmeta.source_status)

                # list_sources exposes state summary and github subscriptions
                list_data, _ = await engine.list_sources()
                self.assertIn("state", list_data)
                self.assertEqual(list_data["state"]["archived_briefings"], 2)
                self.assertIn("github_repos", list_data["subscriptions"])
                self.assertIn("github_users", list_data["subscriptions"])
            finally:
                await fetcher.aclose()


if __name__ == "__main__":
    unittest.main()
