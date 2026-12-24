"""Offline unit tests for IntelRadarEngine, FastMCP server, CLI, and config/skill parity."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from intel_radar_mcp import cli, server
from intel_radar_mcp.config import ConfigManager, DEFAULT_SUBSCRIPTIONS
from intel_radar_mcp.dedup import canonicalize_url
from intel_radar_mcp.engine import IntelRadarEngine, build_default_registry
from intel_radar_mcp.http_base import DiskCache
from intel_radar_mcp.models import RadarError, RadarMeta, SignalDetail, SignalItem, SourceStatus
from intel_radar_mcp.providers.base import BaseProvider, ProviderFetchResult, ProviderRegistry

EXPECTED_31_PROVIDERS = {
    "x",
    "bsky",
    "mastodon",
    "hn",
    "lobsters",
    "github",
    "devto",
    "hf",
    "substack",
    "techmeme",
    "producthunt",
    "lesswrong",
    "custom_rss",
    "youtube",
    "v2ex",
    "sspai",
    "newsnow",
    "reddit",
    "rednote",
    "linkedin",
    "threads",
    "telegram",
    "douyin",
    "tiktok",
    "instagram",
    "facebook",
    "pinterest",
    "twitch",
    "kwai",
    "snapchat",
    "truth_social",
}

EXPECTED_6_TOOLS = {
    "list_sources",
    "get_radar",
    "get_source_feed",
    "search_signals",
    "get_author",
    "read_signal",
}


class _StubFetcher:
    def __init__(self, html_map: dict[str, str] | None = None) -> None:
        self.html_map = dict(html_map or {})
        self.calls: list[str] = []
        self.cache: DiskCache | None = None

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
        self.calls.append(url)
        if url not in self.html_map:
            raise RadarError("not_found", f"No fixture for {url}", source=source, status_code=404, url=url)
        return (self.html_map[url], False, 1700000000.0)

    async def aclose(self) -> None:
        return None


class _StubProvider(BaseProvider):
    def __init__(
        self,
        config: ConfigManager,
        fetcher: Any,
        *,
        name: str,
        enabled: bool = True,
        supports_search: bool = False,
        supports_author: bool = False,
        supports_read: bool = False,
        items: list[SignalItem] | None = None,
        exc: BaseException | None = None,
    ) -> None:
        super().__init__(config, fetcher)
        self.name = name
        self.display_name = name.upper()
        self._enabled = enabled
        self.supports_search = supports_search
        self.supports_author = supports_author
        self.supports_read = supports_read
        self._items = list(items or [])
        self._exc = exc
        self.last_category: str | None = None

    def is_enabled(self, config: ConfigManager) -> tuple[bool, str | None]:
        del config
        return (self._enabled, None if self._enabled else f"{self.name} disabled")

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
        del content_type, timeframe, min_score, pages, limit, sort_by, force_refresh
        self.last_category = category
        if self._exc is not None:
            raise self._exc
        return ProviderFetchResult(
            items=list(self._items),
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=False,
                item_count=len(self._items),
                fetched_at=1700000000.0,
            ),
            source_urls=[f"https://{self.name}.example/feed"],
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
        del query, topic, days, min_score, limit, force_refresh
        if self._exc is not None:
            raise self._exc
        return ProviderFetchResult(
            items=list(self._items),
            status=SourceStatus(source=self.name, ok=True, enabled=True, item_count=len(self._items), fetched_at=1700000000.0),
            source_urls=[f"https://{self.name}.example/search"],
        )

    def can_read(self, url_or_id: str) -> bool:
        return self.supports_read and url_or_id.startswith(f"{self.name}:")

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        del include_comments, max_chars, force_refresh
        return (
            SignalDetail(id=url_or_id, source=self.name, title=f"Detail {url_or_id}", url=f"https://{self.name}.example/{url_or_id}", markdown="# Content"),
            SourceStatus(source=self.name, ok=True, enabled=True, item_count=1, fetched_at=1700000000.0),
        )


class EngineTest(unittest.IsolatedAsyncioTestCase):
    async def test_default_registry_has_exact_31_providers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "subscriptions.json"
            cfg_path.write_text("{}", encoding="utf-8")
            cfg = ConfigManager(cfg_path)
            fetcher = _StubFetcher()
            registry = build_default_registry(cfg, fetcher)  # type: ignore[arg-type]
            names = {p.name for p in registry.all()}
            self.assertEqual(names, EXPECTED_31_PROVIDERS)
            self.assertEqual(len(registry.all()), 31)

            engine = IntelRadarEngine(config=cfg, fetcher=fetcher, registry=registry)  # type: ignore[arg-type]
            with patch.dict(
                os.environ,
                {"REDDIT_CLIENT_ID": "", "REDDIT_CLIENT_SECRET": "", "SOCQ_API_KEY": ""},
                clear=False,
            ):
                all_data, meta = await engine.list_sources(include_disabled=True)
                self.assertEqual(len(all_data["sources"]), 31)
                self.assertEqual(meta.raw_count, 31)
                enabled_data, _ = await engine.list_sources(include_disabled=False)
                enabled_names = {s["name"] for s in enabled_data["sources"]}
                self.assertNotIn("reddit", enabled_names)
                self.assertNotIn("rednote", enabled_names)
                self.assertNotIn("linkedin", enabled_names)
                self.assertEqual(len(enabled_names), 17)

            with patch.dict(
                os.environ,
                {"REDDIT_CLIENT_ID": "", "REDDIT_CLIENT_SECRET": "", "SOCQ_API_KEY": "sk-dummy-test"},
                clear=False,
            ):
                socq_enabled, _ = await engine.list_sources(include_disabled=False)
                self.assertEqual(len(socq_enabled["sources"]), 31)

    async def test_get_radar_partial_failure_tolerance_and_consensus(self) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        shared_url = "https://shared.example/launch"
        x_item = SignalItem(
            id="x:1",
            source="x",
            title="Shared AI Launch",
            url=shared_url,
            canonical_url=canonicalize_url(shared_url),
            published_at=now_iso,
            signal_score=50.0,
            matched_sources=["x"],
        )
        hn_item = SignalItem(
            id="hn:2",
            source="hn",
            title="Shared AI Launch",
            url=shared_url + "?utm_source=hn",
            canonical_url=canonicalize_url(shared_url + "?utm_source=hn"),
            published_at=now_iso,
            signal_score=60.0,
            matched_sources=["hn"],
        )

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "subscriptions.json"
            cfg_path.write_text("{}", encoding="utf-8")
            cfg = ConfigManager(cfg_path)
            fetcher = _StubFetcher()
            reg = ProviderRegistry()
            x_prov = _StubProvider(cfg, fetcher, name="x", supports_search=True, supports_read=True, items=[x_item])
            hn_prov = _StubProvider(cfg, fetcher, name="hn", supports_search=True, items=[hn_item])
            bad_prov = _StubProvider(cfg, fetcher, name="bsky", exc=RadarError("blocked", "403", source="bsky", status_code=403))
            boom_prov = _StubProvider(cfg, fetcher, name="hf", exc=RuntimeError("unexpected"))
            dis_prov = _StubProvider(cfg, fetcher, name="reddit", enabled=False)
            for p in (x_prov, hn_prov, bad_prov, boom_prov, dis_prov):
                reg.register(p)

            engine = IntelRadarEngine(config=cfg, fetcher=fetcher, registry=reg)  # type: ignore[arg-type]
            items, meta = await engine.get_radar(
                sources=["x:articles", "hn", "bsky", "hf", "reddit"],
                topic="ai-ml",
                hours=48,
                min_signal=25,
                limit=10,
            )
            self.assertEqual(x_prov.last_category, "ai-ml")
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].consensus_count, 2)
            self.assertEqual(items[0].matched_sources, ["hn", "x"])
            self.assertEqual(items[0].signal_score, 78.0)
            self.assertFalse(meta.source_status["bsky"]["ok"])
            self.assertEqual(meta.source_status["bsky"]["error"]["code"], "blocked")
            self.assertEqual(meta.source_status["hf"]["error"]["code"], "internal_error")
            self.assertFalse(meta.source_status["reddit"]["enabled"])
            self.assertIsNotNone(meta.warning)

            with self.assertRaises(RadarError) as ctx:
                await engine.get_radar(preset="does-not-exist")
            self.assertEqual(ctx.exception.code, "invalid_argument")

    async def test_search_source_feed_and_read_signal_routing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "subscriptions.json"
            cfg_path.write_text(json.dumps({"filters": {"mute_keywords": ["muted"]}}), encoding="utf-8")
            cfg = ConfigManager(cfg_path)
            fetcher = _StubFetcher(
                {
                    "https://example.com/essay": "<html><head><title>Example Essay</title></head><body><main><p>Readable body text.</p></main></body></html>"
                }
            )
            reg = ProviderRegistry()
            reg.register(
                _StubProvider(
                    cfg,
                    fetcher,
                    name="hn",
                    supports_search=True,
                    supports_read=True,
                    items=[
                        SignalItem(id="1", source="hn", title="Keep", url="https://a.example", canonical_url="https://a.example", signal_score=60.0),
                        SignalItem(id="2", source="hn", title="Muted item", url="https://b.example", canonical_url="https://b.example", signal_score=70.0),
                    ],
                )
            )
            reg.register(_StubProvider(cfg, fetcher, name="lobsters", supports_search=False))
            reg.register(_StubProvider(cfg, fetcher, name="reddit", enabled=False, supports_read=True))

            engine = IntelRadarEngine(config=cfg, fetcher=fetcher, registry=reg)  # type: ignore[arg-type]

            feed_items, _ = await engine.get_source_feed("hn", limit=10)
            self.assertEqual([it.id for it in feed_items], ["1"])

            with self.assertRaises(RadarError) as ctx_empty:
                await engine.search_signals("   ")
            self.assertEqual(ctx_empty.exception.code, "invalid_argument")

            s_items, s_meta = await engine.search_signals("ai", sources=["hn", "lobsters"])
            self.assertEqual(len(s_items), 1)
            self.assertEqual(s_meta.source_status["lobsters"]["error"]["code"], "invalid_argument")

            # Provider auto-match
            d_prov, _ = await engine.read_signal("hn:42")
            self.assertEqual(d_prov.source, "hn")

            # Hard guard: never fall back to unauthenticated Reddit fetching
            for red_url in ("https://www.reddit.com/r/LocalLLaMA/comments/abc123/test/", "https://redd.it/abc123"):
                with self.assertRaises(RadarError) as ctx_red:
                    await engine.read_signal(red_url)
                self.assertEqual(ctx_red.exception.code, "disabled", msg=red_url)
            self.assertEqual(fetcher.calls, [])

            # Generic public HTML fallback
            d_gen, _ = await engine.read_signal("https://example.com/essay")
            self.assertEqual(d_gen.source, "generic")
            self.assertEqual(d_gen.title, "Example Essay")
            self.assertIn("Readable body text.", d_gen.markdown)

            with self.assertRaises(RadarError) as ctx_bad:
                await engine.read_signal("not-a-valid-url")
            self.assertEqual(ctx_bad.exception.code, "invalid_argument")


class ServerAndCliTest(unittest.IsolatedAsyncioTestCase):
    async def test_mcp_server_registers_exact_6_tools(self) -> None:
        tools = await server.mcp.list_tools()
        tool_names = {t.name for t in tools}
        self.assertEqual(tool_names, EXPECTED_6_TOOLS)
        self.assertEqual(len(tools), 6)

    async def test_server_uniform_success_and_error_envelopes(self) -> None:
        fake_meta = RadarMeta(fetched_at=1700000000.0, cache_hit=True, raw_count=1, filtered_count=1, deduped_count=1)
        fake_item = SignalItem(id="hn:1", source="hn", title="T", url="https://a.example", canonical_url="https://a.example")

        fake_engine = AsyncMock()
        fake_engine.get_radar.return_value = ([fake_item], fake_meta)
        fake_engine.get_source_feed.side_effect = RadarError("rate_limited", "429 slow", source="x", status_code=429)
        fake_engine.search_signals.side_effect = RuntimeError("kaboom")

        with patch.object(server, "_get_engine", return_value=fake_engine):
            ok_env = await server.get_radar(preset="ai-radar", limit=5)
            self.assertTrue(ok_env["ok"])
            self.assertEqual(len(ok_env["data"]), 1)
            self.assertIn("source_status", ok_env["meta"])

            err_env = await server.get_source_feed("x")
            self.assertFalse(err_env["ok"])
            self.assertEqual(err_env["error"]["code"], "rate_limited")
            self.assertEqual(err_env["error"]["status_code"], 429)

            int_env = await server.search_signals("ai")
            self.assertFalse(int_env["ok"])
            self.assertEqual(int_env["error"]["code"], "internal_error")
            self.assertIn("RuntimeError", int_env["error"]["message"])

    def test_cli_parser_and_exit_codes(self) -> None:
        self.assertEqual(cli._parse_csv_sources("x:ai-ml, hn , , hf:papers"), ["x:ai-ml", "hn", "hf:papers"])
        self.assertIsNone(cli._parse_csv_sources(None))

        parser = cli.build_parser()
        args = parser.parse_args(
            ["radar", "--preset", "dev-infra", "--sources", "x:ai-ml,hn", "--hours", "24", "--cross-source-only", "--force-refresh"]
        )
        self.assertEqual(args.command, "radar")
        self.assertTrue(args.cross_source_only)
        self.assertTrue(args.force_refresh)

        s_args = parser.parse_args(["sources", "--enabled-only"])
        self.assertFalse(s_args.include_disabled)

        r_args = parser.parse_args(["read", "hn:123", "--no-comments", "--max-chars", "5000"])
        self.assertTrue(r_args.no_comments)
        self.assertEqual(r_args.max_chars, 5000)

        with self.assertRaises(SystemExit) as bad_exit:
            parser.parse_args(["nonexistent"])
        self.assertEqual(bad_exit.exception.code, 2)

        ok_mock = AsyncMock(return_value={"ok": True, "data": {"sources": []}, "meta": {}})
        err_mock = AsyncMock(return_value={"ok": False, "error": {"code": "invalid_argument", "message": "bad"}})

        buf = io.StringIO()
        with (
            patch.object(server, "list_sources", ok_mock),
            patch.object(server, "_close_engine", AsyncMock()),
            redirect_stdout(buf),
        ):
            rc = cli.main(["sources", "--enabled-only"])
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(buf.getvalue())["ok"])

        buf_err = io.StringIO()
        with (
            patch.object(server, "get_source_feed", err_mock),
            patch.object(server, "_close_engine", AsyncMock()),
            redirect_stdout(buf_err),
        ):
            rc_err = cli.main(["feed", "unknown"])
        self.assertEqual(rc_err, 1)
        self.assertFalse(json.loads(buf_err.getvalue())["ok"])


class StaticConfigAndSkillParityTest(unittest.TestCase):
    def test_subscriptions_json_matches_defaults(self) -> None:
        subs_path = REPO_ROOT / "subscriptions.json"
        data = json.loads(subs_path.read_text(encoding="utf-8"))
        self.assertEqual(data, DEFAULT_SUBSCRIPTIONS)
        self.assertEqual(len(data["presets"]), 12)

    def test_mcp_config_and_skills_static_check(self) -> None:
        license_path = REPO_ROOT / "LICENSE"
        self.assertTrue(license_path.is_file())
        self.assertIn("MIT License", license_path.read_text(encoding="utf-8"))

        for readme_name in ("README.md", "README.zh-CN.md", "README.ja.md"):
            self.assertTrue((REPO_ROOT / readme_name).is_file(), f"Missing {readme_name}")

        bundled_skill = REPO_ROOT / "skills" / "intel-radar" / "SKILL.md"
        self.assertTrue(bundled_skill.is_file())
        skill_text = bundled_skill.read_text(encoding="utf-8")
        for tool in EXPECTED_6_TOOLS:
            self.assertIn(tool, skill_text)
        for prov in EXPECTED_31_PROVIDERS:
            self.assertIn(f"`{prov}`", skill_text)

        mcp_cfg_path = Path.home() / ".gemini" / "config" / "mcp_config.json"
        if mcp_cfg_path.is_file():
            cfg = json.loads(mcp_cfg_path.read_text(encoding="utf-8"))
            servers = cfg.get("mcpServers", {})
            if "intel-radar" in servers:
                self.assertFalse(servers["intel-radar"].get("disabled", False))
                self.assertIn("fastsh", servers)
            if "thread-navigator" in servers:
                self.assertTrue(servers["thread-navigator"].get("disabled", False))


if __name__ == "__main__":
    unittest.main()
