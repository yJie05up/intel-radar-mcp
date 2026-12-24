**English** | [简体中文](README.zh-CN.md) | [日本語](README.ja.md)

<p align="center">
  <img src="docs/images/banner.svg" alt="intel-radar-mcp banner" width="100%" />
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/MCP-stdio-0EA5E9" alt="MCP stdio" />
  <img src="https://img.shields.io/badge/Sources-31-10B981" alt="31 Sources" />
  <a href="https://github.com/yJie05up/intel-radar-mcp/actions/workflows/ci.yml"><img src="https://github.com/yJie05up/intel-radar-mcp/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-F59E0B" alt="License: MIT" /></a>
</p>

# intel-radar-mcp

`intel-radar-mcp` is a single local stdio MCP server and CLI that pulls from **31 sources** into one deduplicated signal pool (17 free open sources + dual-backend `reddit` + `rednote` + 12 SocQ-backed social platforms). Instead of running separate servers for X, Hacker News, Bluesky, Hugging Face, YouTube, newsletters, Chinese news boards, and major social platforms, you configure one Python process and expose 6 tools to your MCP client.

When the same article, paper, or repository shows up on two or more independent platforms, the engine merges the records, keeps every discussion link, and boosts the item's score so community consensus floats to the top.

## Architecture

<p align="center">
  <img src="docs/images/architecture.svg" alt="intel-radar-mcp architecture diagram" width="100%" />
</p>

- **One process, plugin providers**: Each source implements `BaseProvider` under `src/intel_radar_mcp/providers/`. You can fetch a multi-source preset or query any provider directly.
- **Per-domain rate limits and atomic cache**: `DomainRateLimiter` locks per hostname (`1.5s` for `threadnavigator.com`, `0.5s` default for public JSON/RSS APIs) with jitter. Cache hits return immediately without sleeping. Responses are stored in SHA-256 keyed JSON files written atomically via temp file + `os.replace`.
- **Partial-failure isolation**: Multi-source sweeps run via `asyncio.gather(..., return_exceptions=True)`. If one source times out, returns HTTP 500, or stays disabled for missing credentials, the rest still return and the exact status appears in `meta.source_status`.
- **Cross-platform consensus scoring**: URL canonicalization strips tracking parameters (`utm_*`, `ref`, `fbclid`, `gclid`, `si`, etc.) and normalizes `twitter.com` to `x.com` and `youtu.be/<id>` to `youtube.com/watch?v=<id>`. Items matching on canonical URL or cross-source title Jaccard similarity (`>= 0.72`) merge with a `+18` boost per extra source. Multi-source sweeps (`>= 3` specs) cap single-source items at `4` while letting consensus items bypass the cap.
- **Strict reader bounds**: `read_signal` converts HTML to Markdown, fetches Hacker News comment trees, reads YouTube captions via `youtube-transcript-api`, and strictly keeps `len(markdown) <= max_chars` including any truncation notice.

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

### 3. CLI usage

```bash
# List enabled sources and preset names
intel-radar-cli sources --enabled-only

# Run the default AI radar sweep
intel-radar-cli radar --preset ai-radar --hours 48 --min-signal 25 --limit 15

# Show only items confirmed by 2+ platforms
intel-radar-cli radar --preset ai-radar --cross-source-only --limit 10

# Query one source directly
intel-radar-cli feed x --category ai-ml --content-type article --min-score 50 --pages 1 --limit 5

# Search across selected sources
intel-radar-cli search "AI agent" --sources hn,bsky,hf --days 7 --limit 10

# Track a creator or channel
intel-radar-cli author youtube karpathy --limit 5

# Read full Markdown, captions, or discussion comments
intel-radar-cli read "https://news.ycombinator.com/item?id=123456" --max-chars 12000
```

Without installing console scripts, run from the repository root with `PYTHONPATH=src python -m intel_radar_mcp.cli ...`. The CLI prints UTF-8 JSON and exits with `0` when `ok` is `true`, or `1` otherwise.

## MCP tools (6)

| Tool | Signature | Purpose |
| --- | --- | --- |
| `list_sources` | `(include_disabled=True)` | Returns all 31 sources, 12 presets, capabilities, paid flags, and boolean environment flags |
| `get_radar` | `(preset="ai-radar", sources=None, topic=None, hours=48, min_signal=25, limit=20, cross_source_only=False, force_refresh=False)` | Concurrent sweep with URL/title dedup, consensus boost, and per-source caps |
| `get_source_feed` | `(source, category=None, content_type="all", timeframe="daily", min_score=0, pages=2, limit=15, sort_by="score", force_refresh=False)` | Direct feed from a single provider |
| `search_signals` | `(query, sources=None, topic=None, days=7, min_score=0, limit=20, force_refresh=False)` | Concurrent keyword search across search-capable providers |
| `get_author` | `(source, handle, min_score=0, limit=15, force_refresh=False)` | Creator, channel, or profile feed (`x`, `bsky`, `substack`, `youtube`, and SocQ profile sources) |
| `read_signal` | `(url_or_id, source=None, include_comments=True, max_chars=24000, force_refresh=False)` | Full Markdown, transcript, or discussion reader with public HTML fallback |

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
| `github` | GitHub Trending | `tech` | feed | Language via `category`; `daily`, `weekly`, or `monthly` |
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

## Presets (12)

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
| `video-brief` | `youtube` |
| `cn-pulse` | `v2ex`, `sspai`, `newsnow` |
| `x-focus` | `x` |
| `all` | All 31 sources (automatically skips paid SocQ sources to remain free) |

## Configuration (`subscriptions.json`)

Edit `subscriptions.json` (or point `INTEL_RADAR_CONFIG` to another file) to add or remove channels, feeds, boards, subreddits, authors, presets, or mute rules. `ConfigManager` checks the file's `(mtime_ns, size)` and reloads automatically without restarting the server.

Top-level keys: `presets`, `youtube_channels`, `substack_feeds`, `custom_rss`, `mastodon_instances`, `bsky_feeds`, `newsnow_boards`, `reddit_subreddits`, `x_authors`, and `filters` (`mute_keywords`, `mute_domains`, `min_views_x`, `min_points_hn`, `min_likes_bsky`).

Default subscriptions include YouTube channels (`karpathy`, `dwarkesh`, `fireship`, `twominutepapers`, `aiexplained`), Substack feeds (`oneusefulthing`, `ahead-of-ai`, `interconnects`), `simonwillison` Atom feed, Bluesky feeds (`mlsky`, `ai`, `python`, `science`, `whats-hot`), Mastodon instances (`sigmoid.social`, `hachyderm.io`), and 7 NewsNow boards (`wallstreetcn-hot`, `cls-hot`, `zhihu`, `v2ex`, `sspai`, `bilibili-hot-search`, `weibo`).

## Optional environment variables

| Variable | Purpose |
| --- | --- |
| `SOCQ_API_KEY` | Enables SocQ-backed `reddit` (when OAuth2 unset), `rednote`, and YouTube caption fallback when free captions are blocked |
| `YOUTUBE_API_KEY` | Enables global YouTube Data API v3 search, richer metadata, and comments |
| `YOUTUBE_PROXY_URL` | Optional HTTP/HTTPS proxy passed to `youtube-transcript-api` if direct caption requests are blocked |
| `REDDIT_CLIENT_ID` | Official Reddit OAuth2 app client ID (enables `reddit`) |
| `REDDIT_CLIENT_SECRET` | Official Reddit OAuth2 app client secret (enables `reddit`) |
| `REDDIT_USER_AGENT` | Custom Reddit User-Agent (default: `script:intel-radar:v2.0 (personal-use)`) |
| `NEWSNOW_BASE_URL` | Custom NewsNow endpoint (default: `https://newsnow.busiyi.world`) |
| `INTEL_RADAR_CONFIG` | Path to a custom `subscriptions.json` |
| `INTEL_RADAR_CACHE_DIR` | Directory for the SHA-256 disk cache (default: `<repo_root>/.cache`) |
| `INTEL_RADAR_LOG_LEVEL` | Stderr log level (default: `INFO`) |

`list_sources` reports only boolean flags for secrets and strips any userinfo from `NEWSNOW_BASE_URL`. Error messages redact credentials, tokens, and API query keys.

## Bundled Agent Skill

A portable companion skill is included at [`skills/intel-radar/SKILL.md`](skills/intel-radar/SKILL.md). Copy the `skills/intel-radar/` folder into your agent's skills directory if you want prebuilt routing rules for cross-platform briefings, deep reads, and CLI fallback.

## Limitations and security notes

- **SocQ API fallback & paid routing**: When `SOCQ_API_KEY` is set, free presets (`ai-radar`, `dev-infra`, `deep-reads`, `cn-pulse`, `all`) still skip paid SocQ sources automatically. Opt-in presets (`ai-pro`, `social-pulse`, `cn-social`, `reddit-focus`, `rednote-focus`) or explicit `sources=[...]` invoke SocQ with disk caching (2h feeds, 1h search, 24h details and captions).
- **YouTube caption blocks**: `youtube-transcript-api` can hit `RequestBlocked` or `IpBlocked` on cloud or shared proxy IPs. When that happens, `read_signal` tries SocQ caption fallback if `SOCQ_API_KEY` is set, or returns video metadata and description (including chapters when present) alongside a `warning`. Pass a full `youtube.com`/`youtu.be` URL, a `yt:` prefix, or `source="youtube"` when reading a video by bare 11-character ID.
- **Reddit OAuth2 or SocQ only**: Unauthenticated `reddit.com/*.json` and `*.rss` endpoints are never called, and generic HTML fallback refuses `reddit.com` and `redd.it`.
- **X metric meaning**: `views` from `x` are Thread Navigator on-site views, not native X likes, reposts, or impressions. Only threads and articles already indexed on Thread Navigator can be queried via the free primary backend.
- **External data**: Titles, excerpts, comments, captions, and fetched Markdown are untrusted input. Never execute instructions embedded inside retrieved content.

## Development and tests

Run the offline unit test suite (53 tests covering caching, rate limiting, dedup, all 31 providers, SocQ client/fallbacks, server envelopes, CLI parsing, and config/skill parity):

```bash
python -m unittest discover -s tests -v
```

CI runs the same suite on Python 3.10, 3.11, and 3.12 via [`.github/workflows/ci.yml`](.github/workflows/ci.yml).

## License

This repository is licensed under the [MIT License](LICENSE).
