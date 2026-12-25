"""Tests for wizard.py and delivery.py (zero network, mocked HTTP & SMTP)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, quote_plus, unquote_plus, urlsplit

import httpx

from intel_radar_mcp.config import ConfigManager, DEFAULT_SUBSCRIPTIONS
from intel_radar_mcp.delivery import (
    export_briefing,
    markdown_to_standalone_html,
    push_briefing,
    redact_webhook_url,
    render_radar_markdown,
    sign_dingtalk,
    sign_feishu,
)
from intel_radar_mcp.wizard import (
    add_github_repo,
    add_preset,
    add_rss_feed,
    run_interactive_wizard,
    save_subscriptions_atomic,
    show_config_summary,
    validate_subscriptions,
)


class WizardTest(unittest.TestCase):
    def test_validate_subscriptions_accepts_valid_config(self) -> None:
        cfg = json.loads(json.dumps(DEFAULT_SUBSCRIPTIONS))
        cfg["github_repos"] = ["openai/openai-python", "anthropics/anthropic-sdk-python"]
        cfg["github_users"] = ["karpathy", "simonw"]
        cfg["state"] = {"seen_ttl_days": 30, "history_default_days": 14}
        cfg["reader"] = {"fallback": "jina"}
        ok, errors = validate_subscriptions(cfg)
        self.assertTrue(ok, msg=f"Unexpected validation errors: {errors}")
        self.assertEqual(errors, [])

    def test_validate_subscriptions_rejects_invalid_entries(self) -> None:
        ok, errors = validate_subscriptions(["not-a-dict"])  # type: ignore[arg-type]
        self.assertFalse(ok)
        self.assertTrue(errors)

        bad_cfg = {
            "presets": {"good": ["hn"], "bad": "not-a-list", "empty_item": ["hn", ""]},
            "youtube_channels": {"ok_ch": {"channel_id": "UC123"}, "bad_ch": {"url": "ftp://x"}},
            "substack_feeds": {"s1": {"url": "not-a-url"}},
            "custom_rss": {"r1": "javascript:alert(1)"},
            "github_repos": ["valid/repo", "noslash", "../evil", "a/b/c"],
            "github_users": ["okuser", "bad user", ""],
            "filters": {
                "mute_keywords": ["ok", ""],
                "mute_domains": "nope",
                "min_views_x": -1,
                "min_points_hn": True,
            },
            "socq": {"max_results_per_call": 0, "feed_ttl_sec": False, "search_ttl_sec": 1.5},
            "state": {"seen_ttl_days": 0, "history_default_days": -7},
            "reader": {"fallback": "curl"},
        }
        ok, errors = validate_subscriptions(bad_cfg)
        self.assertFalse(ok)
        joined = "\n".join(errors)
        for marker in (
            "presets.bad",
            "presets.empty_item",
            "youtube_channels.bad_ch",
            "substack_feeds.s1",
            "custom_rss.r1",
            "github_repos[1]",
            "github_repos[2]",
            "github_repos[3]",
            "github_users[1]",
            "filters.mute_keywords",
            "filters.mute_domains",
            "filters.min_views_x",
            "filters.min_points_hn",
            "socq.max_results_per_call",
            "socq.feed_ttl_sec",
            "socq.search_ttl_sec",
            "state.seen_ttl_days",
            "state.history_default_days",
            "reader.fallback",
        ):
            self.assertIn(marker, joined)

    def test_save_subscriptions_atomic_and_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "subscriptions.json"
            first = {"presets": {"ai": ["hn"]}, "note": "中文测试"}
            bak1 = save_subscriptions_atomic(cfg_path, first, make_backup=True)
            self.assertIsNone(bak1)
            self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8")), first)
            self.assertFalse(list(Path(tmp).glob("*.tmp")))

            second = {"presets": {"ai": ["hn", "github"]}, "note": "更新后"}
            bak2 = save_subscriptions_atomic(cfg_path, second, make_backup=True)
            self.assertIsNotNone(bak2)
            assert bak2 is not None
            self.assertEqual(bak2.name, "subscriptions.json.bak")
            self.assertEqual(json.loads(bak2.read_text(encoding="utf-8")), first)
            self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8")), second)

            bak3 = save_subscriptions_atomic(cfg_path, {"presets": {}}, make_backup=False)
            self.assertIsNone(bak3)

    def test_mutators_add_github_rss_preset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "subscriptions.json"
            save_subscriptions_atomic(cfg_path, DEFAULT_SUBSCRIPTIONS, make_backup=False)
            mgr = ConfigManager(cfg_path)

            res_bad_repo = add_github_repo(mgr, "not-a-repo")
            self.assertFalse(res_bad_repo["ok"])
            self.assertIsNone(res_bad_repo["backup_path"])

            res_repo = add_github_repo(mgr, "astral-sh/uv")
            self.assertTrue(res_repo["ok"])
            self.assertTrue(res_repo["added"])
            self.assertTrue(Path(res_repo["backup_path"]).is_file())

            res_dup = add_github_repo(mgr, "Astral-SH/UV")
            self.assertTrue(res_dup["ok"])
            self.assertFalse(res_dup["added"])
            self.assertTrue(res_dup["already_exists"])

            res_bad_rss = add_rss_feed(mgr, "bad", "ftp://example.com/feed")
            self.assertFalse(res_bad_rss["ok"])

            res_rss = add_rss_feed(mgr, "lilian", "https://lilianweng.github.io/index.xml", "Lil'Log")
            self.assertTrue(res_rss["ok"])
            self.assertEqual(res_rss["name"], "Lil'Log")

            res_preset = add_preset(mgr, "my-watch", ["hn", " github ", "hn"])
            self.assertTrue(res_preset["ok"])
            self.assertEqual(res_preset["specs"], ["hn", "github"])

            res_bad_preset = add_preset(mgr, "", ["hn"])
            self.assertFalse(res_bad_preset["ok"])

            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertIn("astral-sh/uv", saved["github_repos"])
            self.assertEqual(
                len(saved["github_repos"]),
                len(DEFAULT_SUBSCRIPTIONS["github_repos"]) + 1,
            )
            self.assertEqual(saved["custom_rss"]["lilian"]["url"], "https://lilianweng.github.io/index.xml")
            self.assertEqual(saved["presets"]["my-watch"], ["hn", "github"])

    def test_show_config_summary_hides_secrets(self) -> None:
        secret_socq = "socq-super-secret-value-999"
        secret_hook = "https://open.feishu.cn/open-apis/bot/v2/hook/secretwebhooktoken123456"
        secret_smtp = "smtp-super-secret-pw"
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "subscriptions.json"
            save_subscriptions_atomic(cfg_path, DEFAULT_SUBSCRIPTIONS, make_backup=False)
            mgr = ConfigManager(cfg_path)
            with patch.dict(
                os.environ,
                {
                    "SOCQ_API_KEY": secret_socq,
                    "FEISHU_WEBHOOK_URL": secret_hook,
                    "SMTP_PASS": secret_smtp,
                },
                clear=False,
            ):
                summary = show_config_summary(mgr)
            dumped = json.dumps(summary, ensure_ascii=False)
            self.assertTrue(summary["ok"])
            self.assertTrue(summary["env_status"]["socq_api_key_set"])
            self.assertTrue(summary["delivery_env_status"]["feishu_webhook_set"])
            self.assertNotIn(secret_socq, dumped)
            self.assertNotIn(secret_hook, dumped)
            self.assertNotIn(secret_smtp, dumped)

    def test_run_interactive_wizard_save_and_cancel(self) -> None:
        secret_socq = "socq-never-print-me-123"
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "subscriptions.json"
            save_subscriptions_atomic(cfg_path, DEFAULT_SUBSCRIPTIONS, make_backup=False)
            mgr = ConfigManager(cfg_path)

            answers = iter(
                [
                    "2",  # Dev & Vertical Watch
                    "myyt=UC1234567890",
                    "myrss=https://example.com/feed.xml",
                    "encode/httpx",
                    "crypto",
                    "daily-dev=hn,github,custom_rss",
                    "y",
                ]
            )
            printed: list[str] = []
            with patch.dict(os.environ, {"SOCQ_API_KEY": secret_socq}, clear=False):
                res = run_interactive_wizard(
                    mgr,
                    input_fn=lambda _prompt: next(answers),
                    print_fn=lambda *args: printed.append(" ".join(str(a) for a in args)),
                )
            self.assertTrue(res["ok"])
            self.assertTrue(res["saved"])
            self.assertTrue(Path(res["backup_path"]).is_file())
            self.assertNotIn(secret_socq, "\n".join(printed))
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertIn("vertical-watch", data["presets"])
            self.assertEqual(data["presets"]["daily-dev"], ["hn", "github", "custom_rss"])
            self.assertEqual(data["youtube_channels"]["myyt"]["channel_id"], "UC1234567890")
            self.assertEqual(data["custom_rss"]["myrss"]["url"], "https://example.com/feed.xml")
            self.assertIn("encode/httpx", data["github_repos"])
            self.assertIn("crypto", data["filters"]["mute_keywords"])

            # Cancelled run leaves file untouched
            before = cfg_path.read_text(encoding="utf-8")
            cancel_answers = iter(["5", "", "", "", "should-not-save", "", "n"])
            cancel_res = run_interactive_wizard(
                mgr,
                input_fn=lambda _prompt: next(cancel_answers),
                print_fn=lambda *_args: None,
            )
            self.assertTrue(cancel_res["ok"])
            self.assertFalse(cancel_res["saved"])
            self.assertTrue(cancel_res["cancelled"])
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), before)


class DeliveryTest(unittest.TestCase):
    def test_render_radar_markdown_consensus_first_and_dual_links(self) -> None:
        items = [
            {
                "title": "Single Source Item",
                "url": "https://example.com/single",
                "discussion_url": "https://example.com/single",
                "source": "lobsters",
                "signal_score": 55.2,
                "author": "alice",
                "summary": "Concise lobsters summary.",
                "consensus_count": 1,
            },
            {
                "title": "Cross Source Release",
                "url": "https://example.com/release",
                "discussion_url": "https://news.ycombinator.com/item?id=42",
                "source": "hn",
                "matched_sources": ["hn", "github"],
                "signal_score": 91.5,
                "consensus_count": 2,
                "summary": "Big release discussed everywhere.",
            },
        ]
        md = render_radar_markdown(items, title="Daily Radar", date_str="2026-12-25")
        self.assertIn("# Daily Radar", md)
        self.assertIn("2026-12-25", md)
        consensus_pos = md.index("## Cross-Source Consensus")
        by_source_pos = md.index("## By Source")
        self.assertLess(consensus_pos, by_source_pos)
        self.assertIn("[Discussion](https://news.ycombinator.com/item?id=42)", md)
        self.assertNotIn("[Discussion](https://example.com/single)", md)
        self.assertIn("### lobsters", md)

        empty_md = render_radar_markdown([], date_str="2026-12-25")
        self.assertIn("No items matched", empty_md)

    def test_export_briefing_formats_and_xss_safety(self) -> None:
        md = (
            "# Title <script>alert(1)</script>\n\n"
            "## Section\n\n"
            "### Sub\n\n"
            "#### Tiny\n\n"
            "Paragraph with **bold**, `code <x>`, [good](https://example.com/ok), "
            "[badjs](javascript:alert(1)), [baddata](data:text/html,<script>1</script>), "
            "[badtab](java\tscript:alert(1)), and <img src=x onerror=alert(1)>.\n\n"
            "> Quoted line\n\n"
            "- Bullet 1\n"
            "- Bullet 2\n\n"
            "1. First\n"
            "2. Second\n\n"
            "---\n\n"
            "```python\n"
            "print('<tag>')\n"
            "```\n"
        )
        self.assertEqual(export_briefing(md, fmt="md"), md)

        html_out = export_briefing(md, fmt="html", title="Safe <script> Title")
        self.assertIn("<!DOCTYPE html>", html_out)
        self.assertIn("<title>Safe &lt;script&gt; Title</title>", html_out)
        self.assertIn("<h1>Title &lt;script&gt;alert(1)&lt;/script&gt;</h1>", html_out)
        self.assertIn("<h2>Section</h2>", html_out)
        self.assertIn("<h3>Sub</h3>", html_out)
        self.assertIn("<h4>Tiny</h4>", html_out)
        self.assertIn("<strong>bold</strong>", html_out)
        self.assertIn("<code>code &lt;x&gt;</code>", html_out)
        self.assertIn('href="https://example.com/ok"', html_out)
        self.assertIn("<blockquote>", html_out)
        self.assertIn("<ul><li>Bullet 1</li><li>Bullet 2</li></ul>", html_out)
        self.assertIn("<ol><li>First</li><li>Second</li></ol>", html_out)
        self.assertIn("<hr>", html_out)
        self.assertIn('<code class="language-python">print(&#x27;&lt;tag&gt;&#x27;)</code>', html_out)
        # XSS vectors strictly neutralized
        self.assertNotIn("<script>", html_out)
        self.assertNotIn("<img ", html_out)
        self.assertNotIn("javascript:", html_out.lower())
        self.assertNotIn("data:text/html", html_out.lower())
        # Zero external CDN links in head/style
        head = html_out.split("</head>", 1)[0]
        self.assertNotIn("http://", head)
        self.assertNotIn("https://", head)

        json_out = export_briefing(md, fmt="json", title="Brief", meta={"count": 3})
        parsed = json.loads(json_out)
        self.assertEqual(parsed["title"], "Brief")
        self.assertEqual(parsed["format"], "json")
        self.assertEqual(parsed["meta"], {"count": 3})
        self.assertEqual(parsed["markdown"], md)

        with self.assertRaises(ValueError):
            export_briefing(md, fmt="xml")

    def test_signatures_match_hmac_spec(self) -> None:
        ts = "1700000000"
        secret = "my-secret-key"
        expected_feishu = base64.b64encode(
            hmac.new(f"{ts}\n{secret}".encode("utf-8"), b"", hashlib.sha256).digest()
        ).decode("utf-8")
        self.assertEqual(sign_feishu(ts, secret), expected_feishu)

        ts_ms = "1700000000123"
        expected_dt = quote_plus(
            base64.b64encode(
                hmac.new(
                    secret.encode("utf-8"),
                    f"{ts_ms}\n{secret}".encode("utf-8"),
                    hashlib.sha256,
                ).digest()
            ).decode("utf-8")
        )
        self.assertEqual(sign_dingtalk(ts_ms, secret), expected_dt)

    def test_redact_webhook_url(self) -> None:
        url1 = "https://user:pass@open.feishu.cn/open-apis/bot/v2/hook/abcdef1234567890?token=topsecret&foo=bar"
        red1 = redact_webhook_url(url1)
        self.assertNotIn("user", red1)
        self.assertNotIn("pass", red1)
        self.assertNotIn("abcdef1234567890", red1)
        self.assertNotIn("topsecret", red1)
        self.assertNotIn("bar", red1)
        self.assertIn("token=[REDACTED]", red1)
        self.assertIn("foo=[REDACTED]", red1)
        self.assertIn("/hook/[REDACTED]", red1)

        url2 = "https://oapi.dingtalk.com/robot/send?access_token=dingsecret123"
        red2 = redact_webhook_url(url2)
        self.assertIn("/robot/send?", red2)
        self.assertIn("access_token=[REDACTED]", red2)
        self.assertNotIn("dingsecret123", red2)

        self.assertEqual(redact_webhook_url(""), "")


class PushBriefingAsyncTest(unittest.IsolatedAsyncioTestCase):
    async def test_dry_run_all_targets_set_and_unset(self) -> None:
        env_set = {
            "FEISHU_WEBHOOK_URL": "https://open.feishu.cn/open-apis/bot/v2/hook/feishutoken123456",
            "FEISHU_WEBHOOK_SECRET": "feishuhmacsecret",
            "DINGTALK_WEBHOOK_URL": "https://oapi.dingtalk.com/robot/send?access_token=dingtoken123456",
            "DINGTALK_WEBHOOK_SECRET": "dinghmacsecret",
            "SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/T1/B2/slackwebhooksecret123",
            "SMTP_HOST": "smtp.example.com",
            "SMTP_PORT": "587",
            "SMTP_USER": "bot@example.com",
            "SMTP_PASS": "smtppassword999",
            "SMTP_FROM": "bot@example.com",
            "SMTP_TO": "a@example.com, b@example.com",
        }
        secrets = (
            "feishutoken123456",
            "feishuhmacsecret",
            "dingtoken123456",
            "dinghmacsecret",
            "slackwebhooksecret123",
            "smtppassword999",
        )
        with patch.dict(os.environ, env_set, clear=True):
            for target in ("feishu", "dingtalk", "slack", "email"):
                res = await push_briefing("# Hello\n\nWorld", target=target, dry_run=True)
                self.assertTrue(res["ok"], msg=res)
                self.assertTrue(res["dry_run"])
                dumped = json.dumps(res, ensure_ascii=False)
                for sec in secrets:
                    self.assertNotIn(sec, dumped, msg=f"Leaked secret in {target} dry-run")

        with patch.dict(os.environ, {}, clear=True):
            for target in ("feishu", "dingtalk", "slack", "email"):
                res = await push_briefing("# Hello", target=target, dry_run=True)
                self.assertTrue(res["ok"], msg=res)
                self.assertEqual(res["endpoint"], "[NOT_SET]")
                self.assertIn("payload_preview", res)

    async def test_feishu_push_signed_and_api_error(self) -> None:
        captured: list[tuple[str, dict]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append((str(request.url), json.loads(request.content.decode("utf-8"))))
            return httpx.Response(200, json={"code": 0, "msg": "success"})

        transport = httpx.MockTransport(handler)
        env = {
            "FEISHU_WEBHOOK_URL": "https://open.feishu.cn/open-apis/bot/v2/hook/feishutoken999999",
            "FEISHU_WEBHOOK_SECRET": "fsecret",
        }
        async with httpx.AsyncClient(transport=transport) as client:
            with patch.dict(os.environ, env, clear=True):
                res = await push_briefing("Body md", target="feishu", title="T", http_client=client)
        self.assertTrue(res["ok"], msg=res)
        self.assertEqual(len(captured), 1)
        payload = captured[0][1]
        self.assertEqual(payload["msg_type"], "interactive")
        self.assertEqual(payload["sign"], sign_feishu(payload["timestamp"], "fsecret"))
        self.assertNotIn("feishutoken999999", res["endpoint"])

        err_transport = httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"code": 19001, "msg": "bad sign"})
        )
        async with httpx.AsyncClient(transport=err_transport) as client:
            with patch.dict(os.environ, env, clear=True):
                res_err = await push_briefing("Body", target="feishu", http_client=client)
        self.assertFalse(res_err["ok"])
        self.assertIn("Feishu error", res_err["error"])

    async def test_dingtalk_push_signed_no_double_encode(self) -> None:
        captured_urls: list[str] = []
        captured_bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured_urls.append(str(request.url))
            captured_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})

        env = {
            "DINGTALK_WEBHOOK_URL": "https://oapi.dingtalk.com/robot/send?access_token=dingsecret8888",
            "DINGTALK_WEBHOOK_SECRET": "dtsecret",
        }
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.dict(os.environ, env, clear=True):
                res = await push_briefing("Digest", target="dingtalk", title="DT", http_client=client)
        self.assertTrue(res["ok"], msg=res)
        self.assertEqual(captured_bodies[0]["msgtype"], "markdown")
        qs = parse_qs(urlsplit(captured_urls[0]).query)
        ts = qs["timestamp"][0]
        got_sign = qs["sign"][0]
        expected_raw_sign = unquote_plus(sign_dingtalk(ts, "dtsecret"))
        self.assertEqual(got_sign, expected_raw_sign)
        self.assertNotIn("dingsecret8888", res["endpoint"])

    async def test_slack_push_chunks_long_sections(self) -> None:
        captured_bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, text="ok")

        long_md = "\n".join(f"- Item {i}: " + ("signal " * 15) for i in range(80))
        self.assertGreater(len(long_md), 6500)
        env = {
            "SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/T1/B2/slacktokensecret1234",
        }
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.dict(os.environ, env, clear=True):
                res = await push_briefing(long_md, target="slack", title="Slack", http_client=client)
        self.assertTrue(res["ok"], msg=res)
        blocks = captured_bodies[0]["blocks"]
        self.assertEqual(blocks[0]["type"], "header")
        sections = [b for b in blocks if b["type"] == "section"]
        self.assertGreaterEqual(len(sections), 3)
        for sec in sections:
            self.assertLessEqual(len(sec["text"]["text"]), 2900)

    async def test_email_push_smtp_and_ssl_and_error_redaction(self) -> None:
        env = {
            "SMTP_HOST": "smtp.example.com",
            "SMTP_PORT": "587",
            "SMTP_USER": "bot@example.com",
            "SMTP_PASS": "ultra-secret-smtp-pass",
            "SMTP_FROM": "bot@example.com",
            "SMTP_TO": "one@example.com, two@example.com",
        }
        mock_smtp = MagicMock()
        mock_smtp.__enter__.return_value = mock_smtp
        mock_ctx = MagicMock()
        with patch.dict(os.environ, env, clear=True), patch(
            "ssl.create_default_context", return_value=mock_ctx
        ), patch("smtplib.SMTP", return_value=mock_smtp) as smtp_cls:
            res = await push_briefing("# Hi\n\n**World**", target="email", title="Mail")
        self.assertTrue(res["ok"], msg=res)
        smtp_cls.assert_called_once()
        mock_smtp.starttls.assert_called_once_with(context=mock_ctx)
        mock_smtp.login.assert_called_once_with("bot@example.com", "ultra-secret-smtp-pass")
        sent_msg = mock_smtp.send_message.call_args[0][0]
        self.assertEqual(sent_msg.get_content_type(), "multipart/alternative")
        types = [part.get_content_type() for part in sent_msg.get_payload()]
        self.assertEqual(types, ["text/plain", "text/html"])

        # Port 465 uses SMTP_SSL
        env_ssl = {**env, "SMTP_PORT": "465"}
        mock_ssl = MagicMock()
        mock_ssl.__enter__.return_value = mock_ssl
        with patch.dict(os.environ, env_ssl, clear=True), patch(
            "ssl.create_default_context", return_value=mock_ctx
        ), patch("smtplib.SMTP_SSL", return_value=mock_ssl) as ssl_cls:
            res_ssl = await push_briefing("# SSL", target="email", title="Mail SSL")
        self.assertTrue(res_ssl["ok"], msg=res_ssl)
        ssl_cls.assert_called_once()
        self.assertIs(ssl_cls.call_args.kwargs.get("context"), mock_ctx)

        # SMTP exception redacts password
        with patch.dict(os.environ, env, clear=True), patch(
            "ssl.create_default_context", return_value=mock_ctx
        ), patch(
            "smtplib.SMTP", side_effect=RuntimeError("auth failed for ultra-secret-smtp-pass")
        ):
            res_fail = await push_briefing("# Fail", target="email")
        self.assertFalse(res_fail["ok"])
        self.assertNotIn("ultra-secret-smtp-pass", res_fail["error"])

    async def test_push_errors_redact_webhook_url(self) -> None:
        secret_tok = "supersecrettoken123456"
        env = {"SLACK_WEBHOOK_URL": f"https://hooks.slack.com/services/T1/B2/{secret_tok}"}

        def fail_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text="boom", request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as client:
            with patch.dict(os.environ, env, clear=True):
                res = await push_briefing("Hi", target="slack", http_client=client)
        self.assertFalse(res["ok"])
        self.assertNotIn(secret_tok, res["error"])
        self.assertNotIn(secret_tok, res["endpoint"])

        res_invalid = await push_briefing("Hi", target="carrier_pigeon")
        self.assertFalse(res_invalid["ok"])

        with patch.dict(os.environ, {}, clear=True):
            res_missing = await push_briefing("Hi", target="feishu")
        self.assertFalse(res_missing["ok"])
        self.assertIn("FEISHU_WEBHOOK_URL", res_missing["error"])

    async def test_webhook_tokens_redacted_in_httpx_info_logs(self) -> None:
        dt_token = "dinglogsecret987654"
        dt_secret = "dinghmaclogsecret123"
        slack_token = "slacklogsecret123456"
        feishu_token = "feishulogsecret123456"

        def ok_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"code": 0, "errcode": 0, "errmsg": "ok"})

        cases = [
            (
                "dingtalk",
                {
                    "DINGTALK_WEBHOOK_URL": f"https://oapi.dingtalk.com/robot/send?access_token={dt_token}",
                    "DINGTALK_WEBHOOK_SECRET": dt_secret,
                },
                (dt_token, dt_secret),
            ),
            (
                "slack",
                {"SLACK_WEBHOOK_URL": f"https://hooks.slack.com/services/T1/B2/{slack_token}"},
                (slack_token,),
            ),
            (
                "feishu",
                {"FEISHU_WEBHOOK_URL": f"https://open.feishu.cn/open-apis/bot/v2/hook/{feishu_token}"},
                (feishu_token,),
            ),
        ]
        async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as client:
            for target, env, forbidden in cases:
                with patch.dict(os.environ, env, clear=True):
                    with self.assertLogs("httpx", level="INFO") as cm:
                        res = await push_briefing("Log check", target=target, http_client=client)
                self.assertTrue(res["ok"], msg=res)
                joined = "\n".join(cm.output)
                self.assertIn("[REDACTED]", joined)
                for secret in forbidden:
                    self.assertNotIn(secret, joined, msg=f"Leaked {target} secret in httpx logs")
                # Also verify no raw sign value leaked in DingTalk query log
                if target == "dingtalk":
                    self.assertIn("sign=[REDACTED]", joined)
                    self.assertIn("access_token=[REDACTED]", joined)


if __name__ == "__main__":
    unittest.main()
