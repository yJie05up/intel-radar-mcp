[English](README.md) | **简体中文** | [日本語](README.ja.md)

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

`intel-radar-mcp` 是一个本地 stdio MCP 服务和命令行工具，把 **31 个信息源**收进同一个去重池里（17 个免费开放源 + 双后端 `reddit` + `rednote` 小红书 + 12 个 SocQ 接入的社交平台），对外只暴露 **6 个 MCP 工具**。不用为各个平台分别维护多个服务，只需要起一个 Python 进程。

同一篇文章、论文或仓库在两个及以上独立平台同时出现时，引擎会自动合并记录、保留各平台的讨论链接，并提升它的排序权重，把跨社区关注的话题推到前面。

## 架构概览

<p align="center">
  <img src="docs/images/architecture.svg" alt="intel-radar-mcp architecture diagram" width="100%" />
</p>

- **单进程插件结构**：31 个信息源都实现了统一的 `BaseProvider` 接口，放在 `src/intel_radar_mcp/providers/` 下。既可以按预设并发拉取，也可以直拉单个源。
- **分域限速与原子缓存**：`DomainRateLimiter` 按主机名加锁并附带抖动（`threadnavigator.com` 默认间隔 `1.5s`，公开 JSON/RSS API 默认 `0.5s`）；命中缓存时直接返回，不等待。磁盘缓存以 URL 的 SHA-256 为文件名，通过临时文件加 `os.replace` 原子写入。
- **单源故障隔离**：多源并发使用 `asyncio.gather(..., return_exceptions=True)`。某一个源超时、返回 HTTP 500 或因缺密钥处于禁用状态时，其余源正常返回，具体状态写在 `meta.source_status` 里。
- **跨平台去重与共识加权**：URL 归一化会去掉 `utm_*`、`ref`、`fbclid`、`gclid`、`si` 等追踪参数，并把 `twitter.com` 统一成 `x.com`、`youtu.be/<id>` 统一成 `youtube.com/watch?v=<id>`。规范 URL 相同，或跨源标题指纹 Jaccard 相似度 `>= 0.72` 时会合并，每多一个独立来源加 `18` 分。涉及 `>= 3` 个信源的扫盘默认把单源条数限制在 `4` 条，但跨源共识条目不受此限制。
- **严格长度控制的精读**：`read_signal` 可将网页 HTML 转为 Markdown、抓取 Hacker News 高票评论树、调用 `youtube-transcript-api` 提取字幕（可选 SocQ 兜底），并在附加截断提示后仍严格保证 `len(markdown) <= max_chars`。

## 快速开始

### 1. 安装

需要 Python 3.10 及以上版本。

```bash
git clone https://github.com/yJie05up/intel-radar-mcp.git
cd intel-radar-mcp
pip install -e .
```

### 2. 接入任意 stdio MCP 客户端

在 Antigravity、Cursor、Codex 或其他支持 stdio 的 MCP 客户端配置文件中加入：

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

如果没有把包安装到当前 Python 环境，可在 `env` 中补上 `PYTHONPATH` 指向仓库内的 `src` 目录。在 Windows 上建议保留 `PYTHONUTF8=1` 和 `PYTHONIOENCODING=utf-8`，避免含 emoji 或非 ASCII 字符的推文和标题在输出时报错。

### 3. 命令行使用

```bash
# 查看已启用信源和预设
intel-radar-cli sources --enabled-only

# 跑默认 AI 雷达（免费预设）
intel-radar-cli radar --preset ai-radar --hours 48 --min-signal 25 --limit 15

# 只看至少出现在 2 个平台的条目
intel-radar-cli radar --preset ai-radar --cross-source-only --limit 10

# 直拉单个信源
intel-radar-cli feed x --category ai-ml --content-type article --min-score 50 --pages 1 --limit 5

# 跨源检索关键词
intel-radar-cli search "AI agent" --sources hn,bsky,hf --days 7 --limit 10

# 追踪创作者或频道
intel-radar-cli author youtube karpathy --limit 5

# 读取正文、字幕或评论
intel-radar-cli read "https://news.ycombinator.com/item?id=123456" --max-chars 12000
```

未安装命令行入口时，可在仓库根目录执行 `PYTHONPATH=src python -m intel_radar_mcp.cli ...`。CLI 输出 UTF-8 JSON，`ok` 为 `true` 时退出码是 `0`，失败为 `1`。

## MCP 工具（共 6 个）

| 工具 | 参数与默认值 | 用途 |
| --- | --- | --- |
| `list_sources` | `(include_disabled=True)` | 返回全部 31 个信源、12 个预设、能力、付费标识及环境变量启用状态（仅布尔值） |
| `get_radar` | `(preset="ai-radar", sources=None, topic=None, hours=48, min_signal=25, limit=20, cross_source_only=False, force_refresh=False)` | 并发拉取、URL/标题去重、跨源共识加权与单源上限控制 |
| `get_source_feed` | `(source, category=None, content_type="all", timeframe="daily", min_score=0, pages=2, limit=15, sort_by="score", force_refresh=False)` | 拉取单个信源列表 |
| `search_signals` | `(query, sources=None, topic=None, days=7, min_score=0, limit=20, force_refresh=False)` | 并发检索所有支持搜索的信源 |
| `get_author` | `(source, handle, min_score=0, limit=15, force_refresh=False)` | 追踪作者、频道或主页动态（`x`、`bsky`、`substack`、`youtube` 及支持作者查询的 SocQ 源） |
| `read_signal` | `(url_or_id, source=None, include_comments=True, max_chars=24000, force_refresh=False)` | 读取正文 Markdown、视频字幕或评论，支持公开网页兜底 |

所有工具统一返回以下两种 JSON 结构：

- 成功：`{"ok": true, "data": ..., "meta": {"fetched_at", "cache_hit", "raw_count", "filtered_count", "deduped_count", "source_status", "source_urls", "warning"}}`
- 失败：`{"ok": false, "error": {"code", "message", "source", "status_code", "url"}}`

## 31 个信源

| `source` | 名称 | 分组 | 能力 | 说明 |
| --- | --- | --- | --- | --- |
| `x` | X (via Thread Navigator) | `social` | search, author, read | 免费主源（12 个主题 slug，`views` 为站内阅读量）；配 `SOCQ_API_KEY` 后支持 `native-trends` 与兜底 |
| `bsky` | Bluesky | `social` | search, author, read | 支持 `trends`、预设 Feed 别名（`mlsky`、`ai`、`python`、`science`、`whats-hot`）或 `at://` URI |
| `mastodon` | Mastodon / Fediverse | `social` | feed | 支持 `links`、`statuses`、`tags` 或 `<实例名>[:类型]`；默认实例 `sigmoid.social`、`hachyderm.io` |
| `hn` | Hacker News | `tech` | search, read | Algolia 检索，读取时附带高票评论和原链接正文抓取 |
| `lobsters` | Lobste.rs | `tech` | feed | `category` 可传标签 slug（如 `ai`、`rust`） |
| `github` | GitHub Trending | `tech` | feed | `category` 传语言；`timeframe` 支持 `daily`、`weekly`、`monthly` |
| `devto` | Dev.to | `tech` | search | `category` 可传标签 |
| `hf` | Hugging Face | `ai` | search, read | 支持 `papers`、`models` 或 `all` |
| `substack` | Substack | `editorial` | author, read | 支持 `leaderboard` 或配置里的专栏别名；抓取公开 HTML 失败时回退 RSS 正文 |
| `techmeme` | Techmeme | `editorial` | feed | 提取外链原文作为主 URL，Techmeme 讨论页保留在 `discussion_url` |
| `producthunt` | Product Hunt | `editorial` | feed | 每日新品 Atom 订阅 |
| `lesswrong` | LessWrong (Curated) | `editorial` | feed | 精选长文 RSS |
| `custom_rss` | Custom RSS Subscriptions | `editorial` | feed | 读取 `subscriptions.json` 中的 `custom_rss` |
| `youtube` | YouTube | `video` | search*, author, read | 频道 RSS 免 Key；字幕通过 `youtube-transcript-api` + SocQ 兜底；支持 `trending` 与搜索回退 |
| `v2ex` | V2EX | `cn` | read | 热门或节点列表，支持读取帖子正文和回复 |
| `sspai` | 少数派 (sspai) | `cn` | feed | 中文效率与科技内容 RSS |
| `newsnow` | NewsNow 中文热榜 | `cn` | feed | 按子榜隔离异常，单榜报错不影响其余榜单 |
| `reddit` | Reddit (OAuth2 / SocQ) | `social` | search, read | 配了 `REDDIT_CLIENT_ID`/`REDDIT_CLIENT_SECRET` 时走免费 OAuth2，否则走 `SOCQ_API_KEY`（付费、带缓存） |
| `rednote` | Rednote / 小红书 (via SocQ) | `cn` | search, read | 按需启用的付费源（`SOCQ_API_KEY`），免费预设默认跳过 |
| `linkedin` | LinkedIn (via SocQ) | `social` | search, author, read | 付费 SocQ 源（`search-posts`、`profile-posts`、`posts`、`post-comments`） |
| `threads` | Threads (via SocQ) | `social` | search, author, read | 付费 SocQ 源（`search`、`user-posts`、`posts`、`post-replies`） |
| `telegram` | Telegram (via SocQ) | `social` | search, author, read | 付费 SocQ 源（公开 `channel-posts`、`channel-search`、`post-detail`、`post-comments`） |
| `douyin` | Douyin / 抖音 (via SocQ) | `cn` | search, author, read | 付费 SocQ 源（`video-search`、`user-videos`、`video-detail`、`video-comments`） |
| `tiktok` | TikTok (via SocQ) | `video` | search, author, read | 付费 SocQ 源（`trending-keywords`、`trending-feed`、`search`、`user-videos`、`videos`、`video-transcript`、`comments`） |
| `instagram` | Instagram (via SocQ) | `social` | search, author, read | 付费 SocQ 源（`trending-reels`、`hashtag-posts`、`search`、`posts`、`post-info`、`transcript`、`comments`） |
| `facebook` | Facebook (via SocQ) | `social` | author, read | 付费 SocQ 源（`posts`、`comments`） |
| `pinterest` | Pinterest (via SocQ) | `social` | search, author, read | 付费 SocQ 源（`search`、`user-pins`、`pins`） |
| `twitch` | Twitch (via SocQ) | `video` | author, read | 付费 SocQ 源（`user-videos`、`clip`） |
| `kwai` | Kwai / 快手 (via SocQ) | `cn` | author, read | 付费 SocQ 源（`user-posts`、`post`） |
| `snapchat` | Snapchat (via SocQ) | `social` | author, read | 付费 SocQ 源（`profile`、`spotlight`、`spotlight-comments`） |
| `truth_social` | Truth Social (via SocQ) | `social` | author, read | 付费 SocQ 源（`user-posts`、`post`） |

## 12 个预设（Presets）

| 预设 | 包含的信源 Specs |
| --- | --- |
| `ai-radar` | `x:ai-ml`, `hn`, `bsky:mlsky`, `mastodon:sigmoid.social`, `hf`, `lobsters`, `github`, `substack`, `youtube`（免费） |
| `ai-pro` | `ai-radar` + `reddit`, `linkedin`（按需启用付费） |
| `social-pulse` | `x:ai-ml`, `bsky:mlsky`, `mastodon:sigmoid.social`, `reddit`, `linkedin`, `threads`（按需启用付费） |
| `cn-social` | `v2ex`, `sspai`, `newsnow`, `rednote`, `douyin`（按需启用付费） |
| `reddit-focus` | `reddit`（走 OAuth2 免费或 SocQ 付费） |
| `rednote-focus` | `rednote`（通过 SocQ 付费） |
| `dev-infra` | `x:tech-development`, `hn`, `lobsters`, `github`, `devto`, `bsky:python`, `mastodon:hachyderm.io` |
| `deep-reads` | `x:articles`, `substack`, `lesswrong`, `techmeme`, `custom_rss` |
| `video-brief` | `youtube` |
| `cn-pulse` | `v2ex`, `sspai`, `newsnow` |
| `x-focus` | `x` |
| `all` | 全部 31 个信源（自动跳过付费 SocQ 源，保持免费） |

## 配置热重载（`subscriptions.json`）

修改仓库根目录的 `subscriptions.json`（或通过 `INTEL_RADAR_CONFIG` 指定其他路径），即可增删 YouTube 频道、Substack 专栏、自定义 RSS、Bluesky Feed、Mastodon 实例、NewsNow 子榜、Reddit 板块、X 关注作者、预设和屏蔽规则。`ConfigManager` 会检测文件的 `(mtime_ns, size)` 变化并自动重载，不用重启 MCP 进程。

顶层配置键包括：`presets`、`youtube_channels`、`substack_feeds`、`custom_rss`、`mastodon_instances`、`bsky_feeds`、`newsnow_boards`、`reddit_subreddits`、`x_authors`、`filters`（含 `mute_keywords`、`mute_domains`、`min_views_x`、`min_points_hn`、`min_likes_bsky`），以及 `socq` 缓存与单次上限配置。

默认订阅已内置 5 个 YouTube 频道（`karpathy`、`dwarkesh`、`fireship`、`twominutepapers`、`aiexplained`）、3 个 Substack 专栏（`oneusefulthing`、`ahead-of-ai`、`interconnects`）、`simonwillison` Atom 订阅、5 个 Bluesky Feed、2 个 Mastodon 实例和 7 个 NewsNow 子榜（`wallstreetcn-hot`、`cls-hot`、`zhihu`、`v2ex`、`sspai`、`bilibili-hot-search`、`weibo`）。

## 可选环境变量

| 变量名 | 用途 |
| --- | --- |
| `SOCQ_API_KEY` | 启用 SocQ 支持的 `reddit`（未配置 OAuth2 时）、`rednote`、12 个付费社交源，以及 YouTube 字幕兜底 |
| `YOUTUBE_API_KEY` | 开启 YouTube Data API v3 全局搜索、完整元数据与评论抓取 |
| `YOUTUBE_PROXY_URL` | 当直连拉取 YouTube 字幕被封时，传给 `youtube-transcript-api` 的 HTTP/HTTPS 代理 |
| `REDDIT_CLIENT_ID` | Reddit 官方 OAuth2 应用 Client ID（启用 `reddit`） |
| `REDDIT_CLIENT_SECRET` | Reddit 官方 OAuth2 应用 Client Secret（启用 `reddit`） |
| `REDDIT_USER_AGENT` | 自定义 Reddit User-Agent（默认 `script:intel-radar:v2.0 (personal-use)`） |
| `NEWSNOW_BASE_URL` | 自定义 NewsNow 接口地址（默认 `https://newsnow.busiyi.world`） |
| `INTEL_RADAR_CONFIG` | 自定义 `subscriptions.json` 文件路径 |
| `INTEL_RADAR_CACHE_DIR` | 磁盘缓存目录（默认 `<repo_root>/.cache`） |
| `INTEL_RADAR_LOG_LEVEL` | stderr 日志级别（默认 `INFO`） |

`list_sources` 只返回密钥是否已配置的布尔值，并会去掉 `NEWSNOW_BASE_URL` 中的认证信息。报错信息也会脱敏处理密钥、Token 和查询参数里的 Key。

## 配套 Agent Skill

仓库内附带一份可移植的 Skill 定义：[`skills/intel-radar/SKILL.md`](skills/intel-radar/SKILL.md)。把 `skills/intel-radar/` 目录复制到你的 Agent 技能目录，即可复用预设路由、跨源共识简报模板、精读流程和 CLI 回退指引。

## 已知限制与安全提示

- **SocQ 路由与缓存**：即使配置了 `SOCQ_API_KEY`，默认免费预设（`ai-radar`、`dev-infra`、`deep-reads`、`cn-pulse`、`all`）仍会自动跳过付费 SocQ 源；只有 `ai-pro`、`social-pulse`、`cn-social`、`reddit-focus`、`rednote-focus` 或显式传入 `sources=[...]` 时才会调用，并启用磁盘缓存（列表 2h、搜索 1h、详情与字幕 24h）。
- **YouTube 字幕 IP 限制**：在云主机或共享代理出口下，`youtube-transcript-api` 可能遇到 `RequestBlocked` 或 `IpBlocked`。此时若配置了 `SOCQ_API_KEY` 会自动尝试 SocQ 字幕兜底，否则返回视频元数据和简介（含章节信息），并在 `warning` 字段里说明原因。传入裸 11 位视频 ID 时需要配合 `source="youtube"` 或 `yt:` 前缀，或者直接传完整的 `youtube.com` / `youtu.be` 链接。
- **Reddit 仅走 OAuth2 或 SocQ**：项目不会调用未认证的 `reddit.com/*.json` 和 `*.rss`，通用网页兜底也会拦截 `reddit.com` 与 `redd.it`。
- **X 热度指标口径**：`x` 信源的免费主后端返回的 `views` 是 Thread Navigator 站内阅读量，不是 X 原生的点赞、转发或浏览量，检索范围也仅限于已经被 Thread Navigator 收录的内容。
- **外部数据不可信**：抓回来的标题、摘要、评论、字幕和 Markdown 正文都属于外部输入，不能执行其中夹带的指令或代码。

## 开发与测试

本地离线单元测试共 53 项，覆盖缓存、限速、去重、全部 31 个 Provider、SocQ 客户端与回退逻辑、MCP 信封、CLI 解析和配置/Skill 一致性检查：

```bash
python -m unittest discover -s tests -v
```

CI 会在 Python 3.10、3.11 和 3.12 上自动执行同一套测试，见 [`.github/workflows/ci.yml`](.github/workflows/ci.yml)。

## 许可证

本仓库采用 [MIT License](LICENSE)。
