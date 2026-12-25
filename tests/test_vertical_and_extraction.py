"""Offline unit tests for GitHub Trending & Releases vertical and HTML extraction/SSRF helpers."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from intel_radar_mcp.config import ConfigManager
from intel_radar_mcp.http_base import (
    extract_html_metadata,
    fetch_reader_fallback,
    html_to_markdown,
    is_safe_public_url,
)
from intel_radar_mcp.models import RadarError
from intel_radar_mcp.providers.tech_community import GitHubTrendingProvider


class FakeFetcher:
    """Minimal offline HttpFetcher stub matching provider and reader fallback contracts."""

    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = dict(responses)
        self.calls: list[dict[str, Any]] = []
        self.cache = None

    def _lookup(self, url: str) -> Any:
        if url in self.responses:
            return self.responses[url]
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
                "url": url,
                "ttl_sec": ttl_sec,
                "force_refresh": force_refresh,
                "headers": dict(headers) if headers else {},
                "source": source,
                "check_cf": check_cf,
            }
        )
        val = self._lookup(url)
        if isinstance(val, BaseException):
            raise val
        return (str(val), False, 1700000000.0)


def _temp_config(data: dict[str, Any]) -> tuple[tempfile.TemporaryDirectory[str], ConfigManager]:
    tmp = tempfile.TemporaryDirectory()
    cfg_path = Path(tmp.name) / "subscriptions.json"
    cfg_path.write_text(json.dumps(data), encoding="utf-8")
    return tmp, ConfigManager(cfg_path)


def _iso_hours_ago(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _release_atom(repo: str, entries: list[tuple[str, str, str, str]]) -> str:
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<feed xmlns="http://www.w3.org/2005/Atom">',
        f"<title>Release notes from {repo}</title>",
    ]
    for tag, title, updated, content_html in entries:
        parts.append(
            f"<entry>"
            f"<id>tag:github.com,2008:Repository/1/{tag}</id>"
            f"<updated>{updated}</updated>"
            f'<link rel="alternate" type="text/html" href="https://github.com/{repo}/releases/tag/{tag}"/>'
            f"<title>{title}</title>"
            f'<content type="html"><![CDATA[{content_html}]]></content>'
            f"<author><name>maintainer</name></author>"
            f"</entry>"
        )
    parts.append("</feed>")
    return "\n".join(parts)


def _user_atom(username: str, entries: list[tuple[str, str, str, str]]) -> str:
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<feed xmlns="http://www.w3.org/2005/Atom">',
        f"<title>{username} activity</title>",
    ]
    for idx, (title, link, updated, content_html) in enumerate(entries, start=1):
        parts.append(
            f"<entry>"
            f"<id>tag:github.com,2008:PushEvent/{idx}</id>"
            f"<published>{updated}</published>"
            f'<link rel="alternate" type="text/html" href="{link}"/>'
            f"<title>{title}</title>"
            f'<content type="html"><![CDATA[{content_html}]]></content>'
            f"<author><name>{username}</name></author>"
            f"</entry>"
        )
    parts.append("</feed>")
    return "\n".join(parts)


class GitHubVerticalTest(unittest.IsolatedAsyncioTestCase):
    async def test_metadata_and_empty_config_warnings(self) -> None:
        tmp, cfg = _temp_config({"github_repos": [], "github_users": []})
        try:
            gh = GitHubTrendingProvider(cfg, FakeFetcher({}))
            self.assertEqual(gh.name, "github")
            self.assertEqual(gh.display_name, "GitHub Trending & Releases")
            self.assertEqual(gh.category, "tech")
            self.assertTrue(gh.supports_author)
            self.assertTrue(gh.supports_read)

            rel_res = await gh.fetch_feed(category="releases")
            self.assertTrue(rel_res.status.ok)
            self.assertEqual(rel_res.items, [])
            self.assertIn("github_repos", rel_res.status.warning or "")

            usr_res = await gh.fetch_feed(category="users")
            self.assertTrue(usr_res.status.ok)
            self.assertEqual(usr_res.items, [])
            self.assertIn("github_users", usr_res.status.warning or "")
        finally:
            tmp.cleanup()

    async def test_releases_recency_isolation_and_repo_shortcuts(self) -> None:
        atom_a = _release_atom(
            "acme/alpha",
            [
                ("v4.0.0", "Release v4.0.0", _iso_hours_ago(4), "<h2>Highlights</h2><p>Fast startup.</p>"),
                ("v3.0.0", "Release v3.0.0", _iso_hours_ago(48), "<p>Two days old.</p>"),
                ("v2.0.0", "Release v2.0.0", _iso_hours_ago(120), "<p>Five days old.</p>"),
                ("v1.0.0", "Release v1.0.0", _iso_hours_ago(400), "<p>Old release.</p>"),
            ],
        )
        fetcher = FakeFetcher(
            {
                "https://github.com/acme/alpha/releases.atom": atom_a,
                "https://github.com/acme/broken/releases.atom": RadarError(
                    "http_error", "502 upstream down", source="github", status_code=502
                ),
            }
        )
        tmp, cfg = _temp_config({"github_repos": ["acme/alpha", "acme/broken"]})
        try:
            gh = GitHubTrendingProvider(cfg, fetcher)
            res = await gh.fetch_feed(category="releases", limit=10)
            self.assertTrue(res.status.ok)
            self.assertEqual(len(res.items), 4)
            self.assertIn("acme/broken", res.status.warning or "")

            by_id = {it.id: it for it in res.items}
            self.assertEqual(by_id["github:release:acme/alpha@v4.0.0"].signal_score, 82.0)
            self.assertEqual(by_id["github:release:acme/alpha@v3.0.0"].signal_score, 76.0)
            self.assertEqual(by_id["github:release:acme/alpha@v2.0.0"].signal_score, 70.0)
            self.assertEqual(by_id["github:release:acme/alpha@v1.0.0"].signal_score, 62.0)

            top = by_id["github:release:acme/alpha@v4.0.0"]
            self.assertEqual(top.source, "github")
            self.assertEqual(top.content_type, "release")
            self.assertEqual(top.tags, ["github", "release", "acme", "alpha"])
            self.assertNotIn("content_html", top.extra)
            self.assertEqual(top.extra["repo"], "acme/alpha")
            self.assertEqual(top.extra["tag"], "v4.0.0")
            self.assertIn("Fast startup.", top.summary)

            # Single repo via repo: prefix and bare owner/repo
            r1 = await gh.fetch_feed(category="repo:acme/alpha", limit=2)
            self.assertEqual(len(r1.items), 2)
            r2 = await gh.fetch_feed(category="acme/alpha", limit=2)
            self.assertEqual(len(r2.items), 2)
            with self.assertRaises(RadarError) as ctx:
                await gh.fetch_feed(category="repo:../bad")
            self.assertEqual(ctx.exception.code, "invalid_argument")
        finally:
            tmp.cleanup()

    async def test_users_activity_and_get_author(self) -> None:
        user_atom = _user_atom(
            "octocat",
            [
                ("Pushed today", "https://github.com/octocat/hello", _iso_hours_ago(3), "<p>Commit A</p>"),
                ("Opened PR", "https://github.com/octocat/world", _iso_hours_ago(50), "<p>PR B</p>"),
                ("Starred repo", "https://github.com/acme/alpha", _iso_hours_ago(120), "<p>Star C</p>"),
                ("Old event", "https://github.com/octocat/old", _iso_hours_ago(300), "<p>Old D</p>"),
            ],
        )
        repo_atom = _release_atom(
            "acme/alpha",
            [("v4.0.0", "Release v4.0.0", _iso_hours_ago(5), "<p>Notes</p>")],
        )
        fetcher = FakeFetcher(
            {
                "https://github.com/octocat.atom": user_atom,
                "https://github.com/ghost-user.atom": RadarError("not_found", "404", source="github", status_code=404),
                "https://github.com/acme/alpha/releases.atom": repo_atom,
            }
        )
        tmp, cfg = _temp_config({"github_users": ["@octocat", "ghost-user"]})
        try:
            gh = GitHubTrendingProvider(cfg, fetcher)
            res = await gh.fetch_feed(category="users", limit=10)
            self.assertTrue(res.status.ok)
            self.assertEqual(len(res.items), 4)
            self.assertIn("ghost-user", res.status.warning or "")
            scores = [it.signal_score for it in res.items]
            self.assertEqual(scores, [70.0, 62.0, 55.0, 48.0])
            self.assertEqual(res.items[0].content_type, "activity")
            self.assertEqual(res.items[0].tags, ["github", "activity", "octocat"])
            self.assertNotIn("content_html", res.items[0].extra)

            # get_author for user (with @) and repo
            u_profile, u_res = await gh.get_author("@octocat", limit=3)
            self.assertEqual(u_profile["type"], "user")
            self.assertEqual(u_profile["handle"], "octocat")
            self.assertEqual(len(u_res.items), 3)

            r_profile, r_res = await gh.get_author(handle="acme/alpha", limit=3)
            self.assertEqual(r_profile["type"], "repo")
            self.assertEqual(r_profile["handle"], "acme/alpha")
            self.assertEqual(len(r_res.items), 1)
        finally:
            tmp.cleanup()

    async def test_can_read_and_read_item_modes(self) -> None:
        release_atom = _release_atom(
            "acme/alpha",
            [("v4.0.0", "Release v4.0.0", _iso_hours_ago(2), "<h2>Changes</h2><p>Added Atom support.</p>")],
        )
        release_html = """
        <html><head><title>Release v0.9.0 · acme/alpha</title>
        <meta property="article:published_time" content="2025-11-01T12:00:00Z"></head>
        <body><nav>Nav chrome</nav>
        <div class="markdown-body"><p>Legacy HTML release notes extracted when tag missing from Atom.</p></div>
        </body></html>"""
        repo_html = (
            '<html><body><nav>Header links</nav>'
            '<div id="readme"><article class="markdown-body">'
            "<h1>Acme Alpha</h1>"
            "<p>A fast and reliable agent library built with standard Python tooling and clean async APIs.</p>"
            "<p>Install it cleanly and run offline tests with zero external databases required.</p>"
            "</article></div></body></html>"
        )
        tiny_repo_html = '<html><body><div id="readme"><article class="markdown-body"><p>Short</p></article></div></body></html>'
        raw_readme = "# Acme Tiny\n\nFull raw README markdown fetched directly from raw.githubusercontent.com fallback endpoint."

        fetcher = FakeFetcher(
            {
                "https://github.com/acme/alpha/releases.atom": release_atom,
                "https://github.com/acme/alpha/releases/tag/v0.9.0": release_html,
                "https://github.com/acme/alpha": repo_html,
                "https://github.com/acme/tiny": tiny_repo_html,
                "https://raw.githubusercontent.com/acme/tiny/HEAD/README.md": raw_readme,
            }
        )
        tmp, cfg = _temp_config({})
        try:
            gh = GitHubTrendingProvider(cfg, fetcher)
            # can_read matrix
            self.assertTrue(gh.can_read("https://github.com/acme/alpha"))
            self.assertTrue(gh.can_read("https://github.com/acme/alpha/releases/tag/v4.0.0"))
            self.assertTrue(gh.can_read("https://www.github.com/acme/alpha/releases/tag/v1.0"))
            self.assertFalse(gh.can_read("https://github.com/trending"))
            self.assertFalse(gh.can_read("https://github.com/topics/ai"))
            self.assertFalse(gh.can_read("https://github.com/explore"))
            self.assertFalse(gh.can_read("https://github.com/apps/dependabot"))
            self.assertFalse(gh.can_read("https://github.com/issues/123"))
            self.assertFalse(gh.can_read("https://github.com/pulls/45"))
            self.assertFalse(gh.can_read("https://github.com/security/advisories"))
            self.assertFalse(gh.can_read("https://github.com/enterprise/startups"))
            self.assertFalse(gh.can_read("https://github.com/acme/alpha/issues/42"))
            self.assertFalse(gh.can_read("https://evil-github.com/acme/alpha"))
            self.assertFalse(gh.can_read("https://gist.github.com/octocat/123456"))

            # Release via Atom
            d_rel, st_rel = await gh.read_item(
                "https://github.com/acme/alpha/releases/tag/v4.0.0", max_chars=2000
            )
            self.assertTrue(st_rel.ok)
            self.assertEqual(d_rel.id, "github:release:acme/alpha@v4.0.0")
            self.assertIn("Added Atom support.", d_rel.markdown)

            # Release fallback to HTML when tag absent from Atom
            d_fb, st_fb = await gh.read_item(
                "https://github.com/acme/alpha/releases/tag/v0.9.0", max_chars=2000
            )
            self.assertTrue(st_fb.ok)
            self.assertIn("Legacy HTML release notes", d_fb.markdown)
            self.assertEqual(d_fb.published_at, "2025-11-01T12:00:00Z")
            self.assertNotIn("Nav chrome", d_fb.markdown)

            # Repo README via #readme / article.markdown-body
            d_repo, st_repo = await gh.read_item("https://github.com/acme/alpha", max_chars=120)
            self.assertTrue(st_repo.ok)
            self.assertTrue(d_repo.truncated)
            self.assertLessEqual(len(d_repo.markdown), 120)
            self.assertIn("Acme Alpha", d_repo.markdown)

            # Repo README raw fallback when HTML README too short
            d_tiny, st_tiny = await gh.read_item("https://github.com/acme/tiny", max_chars=2000)
            self.assertTrue(st_tiny.ok)
            self.assertIn("raw.githubusercontent.com fallback", d_tiny.markdown)
        finally:
            tmp.cleanup()

    async def test_github_token_header_and_redaction(self) -> None:
        secret = "ghp_TESTSECRETTOKEN1234567890abcdef"
        fetcher = FakeFetcher(
            {
                "https://github.com/acme/secret/releases.atom": RadarError(
                    "http_error",
                    f"Auth failed with Bearer {secret}",
                    source="github",
                    status_code=401,
                    url=f"https://github.com/acme/secret/releases.atom?token={secret}",
                ),
                "https://github.com/acme/ok/releases.atom": _release_atom(
                    "acme/ok",
                    [("v1.0", "Release v1.0", _iso_hours_ago(1), "<p>Ok</p>")],
                ),
            }
        )
        tmp, cfg = _temp_config({"github_repos": ["acme/secret", "acme/ok"]})
        try:
            with patch.dict(os.environ, {"GITHUB_TOKEN": secret}, clear=False):
                gh = GitHubTrendingProvider(cfg, fetcher)
                # Partial failure warning must redact token while header receives it
                res = await gh.fetch_feed(category="releases")
                self.assertTrue(res.status.ok)
                self.assertIn("[REDACTED]", res.status.warning or "")
                self.assertNotIn(secret, res.status.warning or "")
                self.assertEqual(fetcher.calls[0]["headers"].get("Authorization"), f"Bearer {secret}")

                # Single repo fetch raising RadarError must redact message and URL
                with self.assertRaises(RadarError) as ctx:
                    await gh.fetch_feed(category="repo:acme/secret")
                self.assertNotIn(secret, ctx.exception.message)
                self.assertNotIn(secret, ctx.exception.url or "")
                self.assertIn("[REDACTED]", ctx.exception.message)
        finally:
            tmp.cleanup()


class ExtractionAndSsrfTest(unittest.IsolatedAsyncioTestCase):
    def test_extract_html_metadata_jsonld_graph_og_time_canonical(self) -> None:
        html_graph = """
        <html>
          <head>
            <title>Fallback Title</title>
            <link rel="canonical" href="https://example.com/canonical-post">
            <meta property="og:title" content="OG Post Title">
            <script type="application/ld+json">
              {
                "@context": "https://schema.org",
                "@graph": [
                  {"@type": "WebPage", "name": "Site Page", "url": "https://example.com/page"},
                  {
                    "@type": ["NewsArticle", "Article"],
                    "headline": "Graph Headline",
                    "author": [{"name": "Alice"}, {"name": "Bob"}],
                    "datePublished": "2025-12-10T08:30:00Z",
                    "articleBody": "Full structured body from JSON-LD graph node."
                  }
                ]
              }
            </script>
          </head>
          <body><p>Hi</p></body>
        </html>"""
        meta = extract_html_metadata(html_graph)
        self.assertEqual(meta["title"], "Graph Headline")
        self.assertEqual(meta["author"], "Alice, Bob")
        self.assertEqual(meta["published_at"], "2025-12-10T08:30:00Z")
        self.assertEqual(meta["canonical_url"], "https://example.com/canonical-post")
        self.assertEqual(meta["article_body"], "Full structured body from JSON-LD graph node.")

        html_meta_only = """
        <html>
          <head>
            <title>Page Title Tag</title>
            <meta property="og:title" content="OG Only Title">
            <meta property="og:url" content="https://example.com/og-url">
            <meta name="author" content="Carol">
          </head>
          <body><time datetime="2025-11-22T09:00:00Z">Nov 22</time></body>
        </html>"""
        meta2 = extract_html_metadata(html_meta_only)
        self.assertEqual(meta2["title"], "OG Only Title")
        self.assertEqual(meta2["author"], "Carol")
        self.assertEqual(meta2["published_at"], "2025-11-22T09:00:00Z")
        self.assertEqual(meta2["canonical_url"], "https://example.com/og-url")
        self.assertEqual(meta2["article_body"], "")

    def test_readability_lite_noisy_div_only_blog_and_noise_stripping(self) -> None:
        prose_p1 = (
            "Designing resilient information pipelines requires careful parsing, strict URL validation, "
            "and predictable failure isolation across every upstream provider."
        )
        prose_p2 = (
            "By scoring candidate blocks using text length, link density, and punctuation frequency, "
            "a lightweight extractor reliably separates real essays from navigation chrome."
        )
        noisy_html = f"""
        <html>
          <body>
            <div class="nav-links">
              <a href="/1">Home</a> <a href="/2">Docs</a> <a href="/3">Pricing</a>
              <a href="/4">About</a> <a href="/5">Blog</a> <a href="/6">Careers</a>
              <a href="/7">Terms</a> <a href="/8">Privacy</a> <a href="/9">Status</a>
            </div>
            <div class="breadcrumb"><a href="/">Home</a> / <a href="/blog">Blog</a></div>
            <div class="toc"><ul><li><a href="#s1">Intro</a></li><li><a href="#s2">Design</a></li></ul></div>
            <div class="prose-wrapper">
              <div class="essay-body">
                <p>{prose_p1}</p>
                <p>{prose_p2}</p>
                <div hidden>Secret hidden junk that must never appear.</div>
                <div aria-hidden="true">Screen reader hidden junk must drop.</div>
                <div class="author-bio">Author bio noise text.</div>
                <div class="paywall">Subscribe to keep reading paywall text.</div>
              </div>
              <div class="comments">
                <div class="comment-list"><p>Random noisy comment one! Comment two? Comment three.</p></div>
              </div>
              <div class="related-posts"><p>Related post A. Related post B. Related post C.</p></div>
            </div>
          </body>
        </html>"""
        md, _, truncated = html_to_markdown(noisy_html, max_chars=5000)
        self.assertFalse(truncated)
        self.assertIn("resilient information pipelines", md)
        self.assertIn("separates real essays", md)
        for dropped in (
            "Secret hidden junk",
            "Screen reader hidden junk",
            "Random noisy comment",
            "Related post A",
            "Author bio noise",
            "Subscribe to keep reading",
            "Breadcrumb",
            "Pricing",
        ):
            self.assertNotIn(dropped, md)

    def test_content_container_selection_and_jsonld_spa_fallback(self) -> None:
        container_html = """
        <html><body>
          <div class="outer-chrome"><a href="/a">Link A</a> <a href="/b">Link B</a></div>
          <div class="post-content">
            <h2>Container Essay</h2>
            <p>This content sits inside a .post-content div with enough body text to clear the threshold cleanly.</p>
          </div>
        </body></html>"""
        md, _, _ = html_to_markdown(container_html)
        self.assertIn("Container Essay", md)
        self.assertNotIn("Link A", md)

        spa_body = (
            "This complete article body came directly from JSON-LD because the HTML shell was rendered "
            "client-side by a single-page application. " * 4
        ).strip()
        spa_html = f"""
        <html>
          <head>
            <script type="application/ld+json">
              {json.dumps({"@type": "Article", "headline": "SPA Post", "articleBody": spa_body})}
            </script>
          </head>
          <body><div id="root">Loading...</div></body>
        </html>"""
        spa_md, _, spa_trunc = html_to_markdown(spa_html, max_chars=250)
        self.assertTrue(spa_trunc)
        self.assertLessEqual(len(spa_md), 250)
        self.assertIn("JSON-LD because the HTML shell", spa_md)

    def test_is_safe_public_url_ssrf_matrix(self) -> None:
        blocked = [
            "http://127.0.0.1",
            "http://localhost:8080",
            "http://sub.localhost/path",
            "http://10.0.0.5",
            "http://100.64.0.1",
            "http://100.100.100.200/latest/meta-data/",
            "http://2130706433",
            "http://0x7f000001",
            "http://0177.0.0.1",
            "http://127.1",
            "http://169.254.169.254/latest",
            "http://[::1]",
            "http://[::ffff:127.0.0.1]/admin",
            "http://user:pass@example.com",
            "http://foo.local",
            "http://metadata.google.internal",
            "file:///etc/passwd",
        ]
        for bad in blocked:
            ok, reason = is_safe_public_url(bad)
            self.assertFalse(ok, msg=f"Expected blocked URL: {bad}")
            self.assertTrue(reason, msg=f"Expected reason for blocked URL: {bad}")

        allowed = [
            "https://example.com/post",
            "http://93.184.216.34/article",
        ]
        for good in allowed:
            ok, reason = is_safe_public_url(good)
            self.assertTrue(ok, msg=f"Expected allowed URL: {good} (got {reason})")
            self.assertIsNone(reason)

    async def test_fetch_reader_fallback_opt_in_and_ssrf_guard(self) -> None:
        fetcher = FakeFetcher(
            {
                "https://r.jina.ai/https://example.com/post": "# Remote Title\n\n" + ("word " * 80),
            }
        )
        # Disabled when mode != "jina"
        res_off = await fetch_reader_fallback(fetcher, "https://example.com/post", mode="none")
        self.assertIsNone(res_off)
        self.assertEqual(fetcher.calls, [])

        # Refuses SSRF URL when mode == "jina"
        with self.assertRaises(RadarError) as ctx:
            await fetch_reader_fallback(fetcher, "http://127.0.0.1:9000/secret", mode="jina")
        self.assertEqual(ctx.exception.code, "invalid_argument")
        self.assertEqual(fetcher.calls, [])

        # Succeeds when opted in with safe public URL and enforces max_chars strictly
        res_on = await fetch_reader_fallback(
            fetcher, "https://example.com/post", mode="jina", max_chars=90
        )
        self.assertIsNotNone(res_on)
        md, hit, fetched_at, note = res_on
        self.assertLessEqual(len(md), 90)
        self.assertIn("Remote Title", md)
        self.assertFalse(hit)
        self.assertEqual(fetched_at, 1700000000.0)
        self.assertIn("r.jina.ai", note)
        self.assertEqual(fetcher.calls[0]["headers"].get("Accept"), "text/markdown")
        self.assertEqual(fetcher.calls[0]["source"], "reader_fallback")


if __name__ == "__main__":
    unittest.main()
