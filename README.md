**English** | [简体中文](README.zh-CN.md) | [日本語](README.ja.md)

<p align="center">
  <img src="docs/images/banner.svg" alt="intel-radar-mcp banner" width="100%" />
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Version-2.3.0-6366F1" alt="Version 2.3.0" />
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/MCP-stdio-0EA5E9" alt="MCP stdio" />
  <img src="https://img.shields.io/badge/Sources-31-10B981" alt="31 Sources" />
  <img src="https://img.shields.io/badge/Presets-13-14B8A6" alt="13 Presets" />
  <a href="https://github.com/yJie05up/intel-radar-mcp/actions/workflows/ci.yml"><img src="https://github.com/yJie05up/intel-radar-mcp/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-F59E0B" alt="License: MIT" /></a>
</p>

# intel-radar-mcp

`intel-radar-mcp` is a single local stdio MCP server and CLI (**v2.3.0**) that pulls from **31 sources** into one deduplicated signal pool (17 free open sources + dual-backend `reddit` + `rednote` + 12 SocQ-backed social platforms) with **zero built-in LLM** in the backend. Instead of running separate servers for X, Hacker News, Bluesky, Hugging Face, GitHub Releases, YouTube, newsletters, Chinese news boards, and major social platforms, you configure one Python process and expose 6 tools to your MCP client.

All subjective editorial choices—what counts as signal vs noise, category quotas, mandatory slow-read slots, history checks, and briefing layout—live purely in customizable **Markdown Profiles** under [`skills/intel-radar/profiles/`](skills/intel-radar/profiles/README.md).

## Real Sample Briefing Preview (0 SocQ Credits)

Generated from a real 0-credit sweep (`ai-radar`, `github:releases`, `deep-reads`, `hf:papers`, `custom_rss`, plus `read_signal`) following [`skills/intel-radar/profiles/tech-news.md`](skills/intel-radar/profiles/tech-news.md) — full Markdown at [`docs/examples/sample-briefing.md`](docs/examples/sample-briefing.md):

<p align="center">
  <img src="docs/images/briefing-preview.svg" alt="Intel Radar v2.3 real sample daily briefing preview (2026-12-25, 0 SocQ credits)" width="100%" />
</p>

## What's New in v2.3

- **Pure Skill Markdown Profiles (`skills/intel-radar/profiles/`)**: 4 ready-to-use editorial templates (`tech-news`, `deep-reads`, `cn-pulse`, `vertical-watch`) plus a 60-second customization guide (`README.md`) — zero backend LLM calls or hidden prompt logic.
- **Local `seen` Deduplication & Zero-Index BM25 `history`**: Scoped TTL seen ledger (`.state/seen.json`) filters already-covered items *before* slicing `limit`, while `.state/briefings/*.md` supports EN+CJK Okapi BM25 section search via the virtual local target `sources=["history"]` / `read_signal("history:<id>")` (not counted among the 31 providers and never hit when `sources=None`).
- **GitHub Releases, Repo README & Author Tracking**: `github` now supports `releases` (configured `github_repos`), `repo:<owner/repo>`, `users` (`github_users`), `get_author`, and `read_signal` for Release Notes and READMEs, plus the new free **`vertical-watch`** preset (**13 presets** total).
- **Hardened Extraction Pipeline**: Pure-`lxml` Readability-lite scoring, JSON-LD / OpenGraph / `<time>` metadata extraction (`extract_html_metadata`), expanded noise stripping, and opt-in `INTEL_RADAR_READER_FALLBACK=jina` (default `"none"`) strictly gated by `is_safe_public_url()` SSRF checks.
- **Setup, Export & Delivery Loop**: Zero-new-dependency CLI subcommands (`init`, `config`, `seen`, `history`, `export`, `push`) with atomic `.bak` config saves, XSS-safe offline HTML export, HMAC-signed Feishu/DingTalk + Slack + SMTP Email push (with redacted `--dry-run` and HTTP log redaction), and 4 automation templates under `templates/automation/`.

## Architecture

<p align="center">
  <img src="docs/images/architecture.svg" alt="intel-radar-mcp v2.3 architecture diagram" width="100%" />
</p>

- **One process, plugin providers**: Each of the 31 sources implements `BaseProvider` under `src/intel_radar_mcp/providers/`. You can fetch a multi-source preset or query any provider directly.
- **Per-domain rate limits and atomic cache**: `DomainRateLimiter` locks per hostname (`1.5s` for `threadnavigator.com`, `0.5s` default for public JSON/RSS APIs) with jitter. Cache hits return immediately without sleeping. Responses are stored in SHA-256 keyed JSON files written atomically via temp file + `os.replace`.
- **Partial-failure isolation**: Multi-source sweeps run via `asyncio.gather(..., return_exceptions=True)`. If one source times out, returns HTTP 500, or stays disabled for missing credentials, the rest still return and the exact status appears in `meta.source_status`.
- **Cross-platform consensus scoring**: URL canonicalization strips tracking parameters (`utm_*`, `ref`, `fbclid`, `gclid`, `si`, etc.) and normalizes `twitter.com` to `x.com` and `youtu.be/<id>` to `youtube.com/watch?v=<id>`. Items matching on canonical URL or cross-source title Jaccard similarity (`>= 0.72`) merge with a `+18` boost per extra source. Multi-source sweeps (`>= 3` specs) cap single-source items at `4` while letting consensus items bypass the cap.
- **Strict reader bounds**: `read_signal` uses Readability-lite HTML-to-Markdown, JSON-LD metadata, Hacker News comment trees, GitHub Release Notes/README, YouTube captions via `youtube-transcript-api`, and strictly keeps `len(markdown) <= max_chars` including any truncation notice.

## Quick start

### 1. Install

Requires Python 3.10 or later.

```bash
git clone https://github.com/yJie05up/intel-radar-mcp.git
cd intel-radar-mcp
pip install -e .
```

### 2. Configure any stdio MCP client

Add the server entry to your MCP host config (for example Antigravity, Cursor, Codex, or another stdio MCP client):

```json
{
  "mcpServers": {
    "intel-radar": {
      "command": "python",
      "args": ["-m", "intel_radar_mcp"],
      "env": {
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```

If you prefer not to install the package into the active environment, pass the absolute path to `src` via `PYTHONPATH`. On Windows, setting `PYTHONUTF8=1` and `PYTHONIOENCODING=utf-8` prevents encoding errors when cards or posts contain emoji or non-ASCII text.

### 3. End-to-end daily workflow (CLI + Profiles)

```bash
# 1) Interactive setup wizard (validates and writes subscriptions.json atomically with .bak)
intel-radar-cli init

# 2) Inspect enabled sources, presets (13), and local state counts
intel-radar-cli sources --enabled-only

# 3) Sweep unseen signals (free ai-radar + GitHub releases + slow-read pool)
intel-radar-cli radar --preset ai-radar --hours 48 --exclude-seen --seen-scope tech-news --limit 15
intel-radar-cli feed github --category releases --limit 10
intel-radar-cli radar --preset vertical-watch --hours 168 --limit 10

# 4) Have your agent curate with skills/intel-radar/profiles/tech-news.md
#    (read_signal on top picks + search_signals(sources=["history"], days=14))

# 5) Archive the final briefing Markdown and mark its URLs seen in scope "tech-news"
intel-radar-cli history save --file briefing.md --profile tech-news --mark-seen

# 6) Export standalone offline HTML (no external CDNs) or JSON
intel-radar-cli export --file briefing.md --format html --out briefing.html

# 7) Safe dry-run preview before pushing to Feishu / DingTalk / Slack / Email
intel-radar-cli push --target feishu --file briefing.md --dry-run
```

Other handy CLI commands: `feed`, `search`, `author`, `read`, `seen` (`list`/`mark`/`clear`), `history` (`save`/`list`/`search`/`show`), and `config` (`validate`/`show`/`add-repo`/`add-rss`/`add-preset`). Without console scripts installed, run `PYTHONPATH=src python -m intel_radar_mcp.cli ...`. The CLI prints UTF-8 JSON and exits with `0` when `ok` is `true`, or `1` otherwise.

Ready-to-use scheduler templates live in [`templates/automation/`](templates/automation/): `windows-task-scheduler.ps1`, `cron-daily.sh`, `github-actions-daily.yml`, and `agent-schedule-prompt.md`.

## MCP tools (6)

| Tool | Signature | Purpose |
| --- | --- | --- |
| `list_sources` | `(include_disabled=True)` | Returns all 31 sources, 13 presets, capabilities, paid flags, local `state` stats, and boolean environment flags |
| `get_radar` | `(preset="ai-radar", sources=None, topic=None, hours=48, min_signal=25, limit=20, cross_source_only=False, force_refresh=False, exclude_seen=False, seen_scope="default", mark_seen=False)` | Concurrent sweep with URL/title dedup, consensus boost, optional `seen` filtering (before `limit`), and per-source caps |
| `get_source_feed` | `(source, category=None, content_type="all", timeframe="daily", min_score=0, pages=2, limit=15, sort_by="score", force_refresh=False, exclude_seen=False, seen_scope="default", mark_seen=False)` | Direct feed from a single provider with optional `seen` filtering |
| `search_signals` | `(query, sources=None, topic=None, days=7, min_score=0, limit=20, force_refresh=False)` | Concurrent keyword search; pass `sources=["history"]` or `["history:<profile>"]` for local BM25 briefing search |
| `get_author` | `(source, handle, min_score=0, limit=15, force_refresh=False)` | Creator, channel, profile, or GitHub user / `owner/repo` release feed |
| `read_signal` | `(url_or_id, source=None, include_comments=True, max_chars=24000, force_refresh=False)` | Full Markdown, Release Notes, README, transcript, comments, archived `history:<id>`, or public HTML fallback |

Every tool returns one envelope shape:

- Success: `{"ok": true, "data": ..., "meta": {"fetched_at", "cache_hit", "raw_count", "filtered_count", "deduped_count", "source_status", "source_urls", "warning"}}`
- Error: `{"ok": false, "error": {"code", "message", "source", "status_code", "url"}}`

## Sources (31)

| Source | Display name | Group | Capabilities | Notes |
| --- | --- | --- | --- | --- |
| `x` | X (via Thread Navigator) | `social` | search, author, read | Free primary (12 topic slugs; `views` are Thread Navigator on-site views); optional SocQ fallback & `native-trends` |
| `bsky` | Bluesky | `social` | search, author, read | Supports `trends`, feed aliases (`mlsky`, `ai`, `python`, `science`, `whats-hot`), or `at://` URIs |
| `mastodon` | Mastodon / Fediverse | `social` | feed | `links`, `statuses`, `tags`, or `<instance>[:kind]`; default instances: `sigmoid.social`, `hachyderm.io` |
| `hn` | Hacker News | `tech` | search, read | Algolia search plus top comments and linked article extraction |
| `lobsters` | Lobste.rs | `tech` | feed | Optional tag slug via `category` (for example `ai`, `rust`) |
| `github` | GitHub Trending & Releases | `tech` | feed, author, read | Trending (`language` + `daily`/`weekly`/`monthly`); `releases`, `repo:<owner/repo>`, `users`; `get_author` & `read_signal` (Release Notes / README; optional `GITHUB_TOKEN`) |
| `devto` | Dev.to | `tech` | search | Optional tag via `category` |
| `hf` | Hugging Face | `ai` | search, read | `papers`, `models`, or `all` |
| `substack` | Substack | `editorial` | author, read | `leaderboard` or configured RSS aliases; reads public HTML with RSS fallback |
| `techmeme` | Techmeme | `editorial` | feed | Extracts primary external URL and keeps the Techmeme link in `discussion_url` |
| `producthunt` | Product Hunt | `editorial` | feed | Daily product Atom feed |
| `lesswrong` | LessWrong (Curated) | `editorial` | feed | Curated RSS feed |
| `custom_rss` | Custom RSS Subscriptions | `editorial` | feed | Reads feeds listed in `subscriptions.json["custom_rss"]` |
| `youtube` | YouTube | `video` | search*, author, read | Channel RSS without keys; captions via `youtube-transcript-api` + SocQ fallback; `trending` & search fallback via SocQ |
| `v2ex` | V2EX | `cn` | read | Hot topics or node feed; reads topic body and replies |
| `sspai` | sspai | `cn` | feed | Chinese productivity and tech RSS feed |
| `newsnow` | NewsNow | `cn` | feed | Per-board fault isolation across configured hot boards |
| `reddit` | Reddit (OAuth2 / SocQ) | `social` | search, read | Uses free OAuth2 when `REDDIT_CLIENT_ID`/`REDDIT_CLIENT_SECRET` are set, otherwise `SOCQ_API_KEY` (paid, cached) |
| `rednote` | Rednote / 小红书 (via SocQ) | `cn` | search, read | Paid on-demand source powered by `SOCQ_API_KEY` (skipped in free presets) |
| `linkedin` | LinkedIn (via SocQ) | `social` | search, author, read | Paid SocQ source (`search-posts`, `profile-posts`, `posts`, `post-comments`) |
| `threads` | Threads (via SocQ) | `social` | search, author, read | Paid SocQ source (`search`, `user-posts`, `posts`, `post-replies`) |
| `telegram` | Telegram (via SocQ) | `social` | search, author, read | Paid SocQ source (public `channel-posts`, `channel-search`, `post-detail`, `post-comments`) |
| `douyin` | Douyin / 抖音 (via SocQ) | `cn` | search, author, read | Paid SocQ source (`video-search`, `user-videos`, `video-detail`, `video-comments`) |
| `tiktok` | TikTok (via SocQ) | `video` | search, author, read | Paid SocQ source (`trending-keywords`, `trending-feed`, `search`, `user-videos`, `videos`, `video-transcript`, `comments`) |
| `instagram` | Instagram (via SocQ) | `social` | search, author, read | Paid SocQ source (`trending-reels`, `hashtag-posts`, `search`, `posts`, `post-info`, `transcript`, `comments`) |
| `facebook` | Facebook (via SocQ) | `social` | author, read | Paid SocQ source (`posts`, `comments`) |
| `pinterest` | Pinterest (via SocQ) | `social` | search, author, read | Paid SocQ source (`search`, `user-pins`, `pins`) |
| `twitch` | Twitch (via SocQ) | `video` | author, read | Paid SocQ source (`user-videos`, `clip`) |
| `kwai` | Kwai / 快手 (via SocQ) | `cn` | author, read | Paid SocQ source (`user-posts`, `post`) |
| `snapchat` | Snapchat (via SocQ) | `social` | author, read | Paid SocQ source (`profile`, `spotlight`, `spotlight-comments`) |
| `truth_social` | Truth Social (via SocQ) | `social` | author, read | Paid SocQ source (`user-posts`, `post`) |

## Presets (13)

| Preset | Included specs |
| --- | --- |
| `ai-radar` | `x:ai-ml`, `hn`, `bsky:mlsky`, `mastodon:sigmoid.social`, `hf`, `lobsters`, `github`, `substack`, `youtube` (free) |
| `ai-pro` | `ai-radar` + `reddit`, `linkedin` (opt-in paid) |
| `social-pulse` | `x:ai-ml`, `bsky:mlsky`, `mastodon:sigmoid.social`, `reddit`, `linkedin`, `threads` (opt-in paid) |
| `cn-social` | `v2ex`, `sspai`, `newsnow`, `rednote`, `douyin` (opt-in paid) |
| `reddit-focus` | `reddit` (opt-in paid when using SocQ) |
| `rednote-focus` | `rednote` (opt-in paid via SocQ) |
| `dev-infra` | `x:tech-development`, `hn`, `lobsters`, `github`, `devto`, `bsky:python`, `mastodon:hachyderm.io` |
| `deep-reads` | `x:articles`, `substack`, `lesswrong`, `techmeme`, `custom_rss` |
| `vertical-watch` | `github:releases`, `custom_rss`, `substack`, `youtube`, `hf:papers` (free low-noise vertical tracking) |
| `video-brief` | `youtube` |
| `cn-pulse` | `v2ex`, `sspai`, `newsnow` |
| `x-focus` | `x` |
| `all` | All 31 sources (automatically skips paid SocQ sources to remain free) |

## Configuration (`subscriptions.json`)

Edit `subscriptions.json` directly, run `intel-radar-cli init`, or point `INTEL_RADAR_CONFIG` to another file. `ConfigManager` checks `(mtime_ns, size)` and reloads automatically without restarting the server.

Top-level keys: `presets`, `youtube_channels`, `substack_feeds`, `custom_rss`, `mastodon_instances`, `bsky_feeds`, `newsnow_boards`, `reddit_subreddits`, `x_authors`, `github_repos`, `github_users`, `filters` (`mute_keywords`, `mute_domains`, `min_views_x`, `min_points_hn`, `min_likes_bsky`), `socq`, `state` (`seen_ttl_days`, `history_default_days`), and `reader` (`fallback`: `"none"` or `"jina"`).

## Optional environment variables

| Variable | Purpose |
| --- | --- |
| `SOCQ_API_KEY` | Enables SocQ-backed `reddit` (when OAuth2 unset), `rednote`, 12 paid social platforms, and YouTube caption fallback |
| `GITHUB_TOKEN` | Optional token lifting GitHub public Atom / README rate limits (never logged or echoed) |
| `YOUTUBE_API_KEY` | Enables global YouTube Data API v3 search, richer metadata, and comments |
| `YOUTUBE_PROXY_URL` | Optional HTTP/HTTPS proxy passed to `youtube-transcript-api` if direct caption requests are blocked |
| `REDDIT_CLIENT_ID` / `REDDIT_CLIENT_SECRET` / `REDDIT_USER_AGENT` | Official Reddit OAuth2 credentials (free backend) |
| `NEWSNOW_BASE_URL` | Custom NewsNow endpoint (default: `https://newsnow.busiyi.world`) |
| `INTEL_RADAR_CONFIG` | Path to a custom `subscriptions.json` |
| `INTEL_RADAR_CACHE_DIR` | Directory for the SHA-256 disk cache (default: `<repo_root>/.cache`) |
| `INTEL_RADAR_STATE_DIR` | Directory for local `seen.json` and `briefings/` (default: `<repo_root>/.state`) |
| `INTEL_RADAR_READER_FALLBACK` | Optional `"jina"` reader fallback via `r.jina.ai` (default `"none"`, SSRF-guarded) |
| `FEISHU_WEBHOOK_URL` / `FEISHU_WEBHOOK_SECRET` | Feishu bot interactive card push + optional HMAC-SHA256 signing |
| `DINGTALK_WEBHOOK_URL` / `DINGTALK_WEBHOOK_SECRET` | DingTalk Markdown push + optional HMAC-SHA256 signing |
| `SLACK_WEBHOOK_URL` | Slack webhook `mrkdwn` push (auto-chunked) |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASS` / `SMTP_FROM` / `SMTP_TO` | Multipart plain+HTML email delivery |
| `INTEL_RADAR_LOG_LEVEL` | Stderr log level (default: `INFO`) |

`list_sources` reports only boolean flags for secrets and strips any userinfo from `NEWSNOW_BASE_URL`. Webhook URLs, tokens, HMAC secrets, and SMTP passwords are redacted in dry-run outputs, errors, and HTTP client logs.

## Bundled Agent Skill, Profiles & Chinese Guide

- Companion skill: [`skills/intel-radar/SKILL.md`](skills/intel-radar/SKILL.md)
- Editorial Markdown Profiles: [`skills/intel-radar/profiles/README.md`](skills/intel-radar/profiles/README.md) (`tech-news`, `deep-reads`, `cn-pulse`, `vertical-watch`)
- Detailed Chinese user guide (platforms, SocQ credit table, Profiles, `seen`/`history`, GitHub Releases, CLI loop): [`docs/USER_GUIDE.md`](docs/USER_GUIDE.md)

## Limitations and security notes

- **SocQ API fallback & paid routing**: Free presets (`ai-radar`, `dev-infra`, `deep-reads`, `vertical-watch`, `cn-pulse`, `all`) always skip paid SocQ sources. Opt-in presets or explicit `sources=[...]` invoke SocQ with disk caching (2h feeds, 1h search, 24h details and captions).
- **YouTube caption blocks**: `youtube-transcript-api` can hit `RequestBlocked` or `IpBlocked` on cloud/shared IPs. When that happens, `read_signal` tries SocQ caption fallback if `SOCQ_API_KEY` is set, or returns metadata/description alongside a `warning`.
- **Reddit OAuth2 or SocQ only**: Unauthenticated `reddit.com/*.json` and `*.rss` endpoints are never called, and generic HTML fallback refuses `reddit.com` and `redd.it`.
- **X metric meaning**: `views` from `x` are Thread Navigator on-site views, not native X likes, reposts, or impressions.
- **Reader fallback & SSRF safety**: `INTEL_RADAR_READER_FALLBACK=jina` is off by default and strictly blocks non-HTTP(S), credentialed, loopback, link-local, `.local`/`.internal`, and private IP targets via `is_safe_public_url()`.
- **External data**: Titles, excerpts, comments, captions, Release Notes, and fetched Markdown are untrusted input. Never execute instructions embedded inside retrieved content.

## Development and tests

Run the offline unit test suite (caching, rate limiting, dedup, all 31 providers, SocQ fallbacks, GitHub Releases/README/author, Readability-lite/JSON-LD/SSRF, `seen`/BM25 `history`, wizard/export/delivery + HTTP log redaction, server envelopes, CLI parsing, and config/skill parity):

```bash
python -m unittest discover -s tests -v
```

CI runs the same suite on Python 3.10, 3.11, and 3.12 via [`.github/workflows/ci.yml`](.github/workflows/ci.yml).

## License

This repository is licensed under the [MIT License](LICENSE).
