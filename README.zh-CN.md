[English](README.md) | **简体中文** | [日本語](README.ja.md)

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

`intel-radar-mcp`（**v2.3.0**）是一个本地 stdio MCP 服务和命令行工具，把 **31 个信息源**收进同一个去重池（17 个免费开放源 + 双后端 `reddit` + `rednote` 小红书 + 12 个 SocQ 接入的社交平台），对外只暴露 **6 个 MCP 工具**，且**后端零内置 LLM**。

所有主观编辑判断——选稿与降噪准绳、栏目配额、慢读保底席位、历史脉络回查和输出排版——全部放在 [`skills/intel-radar/profiles/`](skills/intel-radar/profiles/README.md) 下的纯 Markdown Profile 里，改完即生效，无需改代码。

## 真实 0 积分简报预览

以下预览来自一次真实的 0 SocQ 积分拉取（`ai-radar`、`github:releases`、`deep-reads`、`hf:papers`、`custom_rss` 及 `read_signal` 精读），严格按 [`skills/intel-radar/profiles/tech-news.md`](skills/intel-radar/profiles/tech-news.md) 模板生成，完整 Markdown 见 [`docs/examples/sample-briefing.md`](docs/examples/sample-briefing.md)：

<p align="center">
  <img src="docs/images/briefing-preview.svg" alt="Intel Radar v2.3 真实 0 积分每日简报预览（2026-12-25）" width="100%" />
</p>

## v2.3 新特性

- **纯 Skill 层 Markdown Profiles（`skills/intel-radar/profiles/`）**：内置 `tech-news`、`deep-reads`、`cn-pulse`、`vertical-watch` 四个模板和 60 秒自定义指南（`README.md`），后端零内置 LLM。
- **本地 `seen` 增量去重与 BM25 `history` 脉络检索**：`.state/seen.json` 按作用域和 TTL 在截取 `limit` 前过滤已读项；`.state/briefings/*.md` 支持中英混排纯 Python BM25 章节检索，通过虚拟本地目标 `sources=["history"]` / `read_signal("history:<id>")` 调用（不计入 31 个 Provider，且 `sources=None` 时不自动命中）。
- **GitHub 指定仓库 Release、README 与作者追踪**：`github` 新增 `releases`（读 `github_repos`）、`repo:<owner/repo>`、`users`（读 `github_users`）、`get_author` 与 `read_signal` 精读 Release Notes / README，并新增免费预设 **`vertical-watch`**（共 **13 个预设**）。
- **增强抽取与安全防线**：纯 `lxml` Readability-lite 正文打分、JSON-LD / OG / `<time>` 元数据提取、更严噪音清理，以及默认关闭的 `INTEL_RADAR_READER_FALLBACK=jina`（强制经 `is_safe_public_url()` 做 SSRF 拦截）。
- **向导、导出与定时推送闭环**：零新增依赖的 CLI 子命令（`init`、`config`、`seen`、`history`、`export`、`push`），支持 `.bak` 原子保存、无外部 CDN 的自包含离线 HTML 导出、飞书/钉钉 HMAC 签名与 Slack/SMTP 邮件推送（含脱敏 `--dry-run` 及 HTTP 日志脱敏），并提供 `templates/automation/` 下的 4 套定时任务模板。

## 架构概览

<p align="center">
  <img src="docs/images/architecture.svg" alt="intel-radar-mcp v2.3 架构图" width="100%" />
</p>

- **单进程插件结构**：31 个信息源都实现了统一的 `BaseProvider` 接口，位于 `src/intel_radar_mcp/providers/`。
- **分域限速与原子缓存**：`DomainRateLimiter` 按主机名加锁并附带抖动（`threadnavigator.com` 默认 `1.5s`，公开 JSON/RSS API 默认 `0.5s`）；命中缓存不等待。磁盘缓存以 SHA-256 为文件名原子写入。
- **单源故障隔离**：并发使用 `asyncio.gather(..., return_exceptions=True)`，局部失败或禁用不影响其余信源，状态统一记入 `meta.source_status`。
- **跨平台去重与共识加权**：规范 URL 去掉 `utm_*`/`ref`/`fbclid`/`gclid`/`si` 并统一 `twitter.com` → `x.com`、`youtu.be/<id>` → `youtube.com/watch?v=<id>`；跨源标题指纹 Jaccard `>= 0.72` 合并，每多一个源加 `18` 分；`>= 3` 源扫盘时单源上限 `4` 条，跨源共识不受限。
- **严格长度控制的精读**：`read_signal` 集成 Readability-lite、JSON-LD 元数据、HN 评论树、GitHub Release Notes/README 与 YouTube 字幕（可选 SocQ 兜底），含截断提示在内严格保证 `len(markdown) <= max_chars`。

## 快速开始

### 1. 安装

需要 Python 3.10 及以上版本。

```bash
git clone https://github.com/yJie05up/intel-radar-mcp.git
cd intel-radar-mcp
pip install -e .
```

### 2. 接入任意 stdio MCP 客户端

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

Windows 上建议保留 `PYTHONUTF8=1` 与 `PYTHONIOENCODING=utf-8`，防止含 emoji 或中文字符输出报错。未安装包到当前环境时，可在 `env` 里增加 `PYTHONPATH` 指向仓库 `src`。

### 3. 日常闭环示例（CLI + Profile）

```bash
# 1) 交互式配置向导（校验并带 .bak 原子写入 subscriptions.json）
intel-radar-cli init

# 2) 查看已启用信源、13 个预设和本地状态统计
intel-radar-cli sources --enabled-only

# 3) 拉取未读信号（免费 ai-radar + GitHub Releases + 垂直追踪）
intel-radar-cli radar --preset ai-radar --hours 48 --exclude-seen --seen-scope tech-news --limit 15
intel-radar-cli feed github --category releases --limit 10
intel-radar-cli radar --preset vertical-watch --hours 168 --limit 10

# 4) 让助手按 skills/intel-radar/profiles/tech-news.md 选稿、精读并回查 14 天 history

# 5) 归档终稿 Markdown 并同步将文内 URL 写入 tech-news 已读作用域
intel-radar-cli history save --file briefing.md --profile tech-news --mark-seen

# 6) 导出零外部 CDN 的自包含离线 HTML（或 JSON）
intel-radar-cli export --file briefing.md --format html --out briefing.html

# 7) 推送前先 dry-run 预检脱敏地址与载荷（支持 feishu / dingtalk / slack / email）
intel-radar-cli push --target feishu --file briefing.md --dry-run
```

其余常用命令：`feed`、`search`、`author`、`read`、`seen`（`list`/`mark`/`clear`）、`history`（`save`/`list`/`search`/`show`）、`config`（`validate`/`show`/`add-repo`/`add-rss`/`add-preset`）。未安装入口脚本时可用 `PYTHONPATH=src python -m intel_radar_mcp.cli ...`。4 套自动化模板位于 [`templates/automation/`](templates/automation/)（Windows 计划任务、POSIX Cron、GitHub Actions 与 Agent `/schedule` 提示词）。

## MCP 工具（共 6 个）

| 工具 | 参数与默认值 | 用途 |
| --- | --- | --- |
| `list_sources` | `(include_disabled=True)` | 返回全部 31 个信源、13 个预设、能力、付费标识、本地 `state` 统计与环境开关（仅布尔值） |
| `get_radar` | `(preset="ai-radar", sources=None, topic=None, hours=48, min_signal=25, limit=20, cross_source_only=False, force_refresh=False, exclude_seen=False, seen_scope="default", mark_seen=False)` | 并发拉取、去重、跨源共识加权，支持在 `limit` 切片前做 `seen` 增量过滤 |
| `get_source_feed` | `(source, category=None, content_type="all", timeframe="daily", min_score=0, pages=2, limit=15, sort_by="score", force_refresh=False, exclude_seen=False, seen_scope="default", mark_seen=False)` | 拉取单个信源列表，支持可选 `seen` 过滤与写入 |
| `search_signals` | `(query, sources=None, topic=None, days=7, min_score=0, limit=20, force_refresh=False)` | 并发检索可搜索信源；显式传 `sources=["history"]` 或 `["history:<profile>"]` 可检索本地历史简报 |
| `get_author` | `(source, handle, min_score=0, limit=15, force_refresh=False)` | 追踪作者、频道、主页动态，或 GitHub 用户 / `owner/repo` 仓库 Release |
| `read_signal` | `(url_or_id, source=None, include_comments=True, max_chars=24000, force_refresh=False)` | 读取正文 Markdown、Release Notes、README、视频字幕、评论、`history:<id>` 或公开网页兜底 |

统一信封：成功 `{"ok": true, "data": ..., "meta": {"fetched_at", "cache_hit", "raw_count", "filtered_count", "deduped_count", "source_status", "source_urls", "warning"}}`；失败 `{"ok": false, "error": {"code", "message", "source", "status_code", "url"}}`。

## 31 个信源

| `source` | 名称 | 分组 | 能力 | 说明 |
| --- | --- | --- | --- | --- |
| `x` | X (via Thread Navigator) | `social` | search, author, read | 免费主源（12 个主题 slug，`views` 为站内阅读量）；配 `SOCQ_API_KEY` 后支持 `native-trends` 与兜底 |
| `bsky` | Bluesky | `social` | search, author, read | 支持 `trends`、Feed 别名（`mlsky`、`ai`、`python`、`science`、`whats-hot`）或 `at://` URI |
| `mastodon` | Mastodon / Fediverse | `social` | feed | 支持 `links`、`statuses`、`tags` 或 `<实例名>[:类型]`；默认 `sigmoid.social`、`hachyderm.io` |
| `hn` | Hacker News | `tech` | search, read | Algolia 检索，附带高票评论和原链接正文抓取 |
| `lobsters` | Lobste.rs | `tech` | feed | `category` 可传标签 slug（如 `ai`、`rust`） |
| `github` | GitHub Trending & Releases | `tech` | feed, author, read | Trending（语言 + `daily`/`weekly`/`monthly`）；支持 `releases`、`repo:<owner/repo>`、`users`、`get_author` 与 `read_signal`（Release Notes / README；可选 `GITHUB_TOKEN`） |
| `devto` | Dev.to | `tech` | search | `category` 可传标签 |
| `hf` | Hugging Face | `ai` | search, read | 支持 `papers`、`models` 或 `all` |
| `substack` | Substack | `editorial` | author, read | `leaderboard` 或配置专栏别名；HTML 失败回退 RSS |
| `techmeme` | Techmeme | `editorial` | feed | 提取原文 URL，Techmeme 讨论页保留在 `discussion_url` |
| `producthunt` | Product Hunt | `editorial` | feed | 每日新品 Atom 订阅 |
| `lesswrong` | LessWrong (Curated) | `editorial` | feed | 精选长文 RSS |
| `custom_rss` | Custom RSS Subscriptions | `editorial` | feed | 读取 `subscriptions.json` 中的 `custom_rss` |
| `youtube` | YouTube | `video` | search*, author, read | 频道 RSS 免 Key；字幕优先免费抓取、被封走 SocQ 兜底 |
| `v2ex` | V2EX | `cn` | read | 热门或节点列表，读取正文和回复 |
| `sspai` | 少数派 (sspai) | `cn` | feed | 中文效率与科技内容 RSS |
| `newsnow` | NewsNow 中文热榜 | `cn` | feed | 按子榜隔离异常，单榜失败不影响其余榜 |
| `reddit` | Reddit (OAuth2 / SocQ) | `social` | search, read | 优先免费 OAuth2，否则走 `SOCQ_API_KEY`（付费、带缓存） |
| `rednote` | Rednote / 小红书 (via SocQ) | `cn` | search, read | 按需付费源（免费预设默认跳过） |
| `linkedin` | LinkedIn (via SocQ) | `social` | search, author, read | 付费 SocQ 源 |
| `threads` | Threads (via SocQ) | `social` | search, author, read | 付费 SocQ 源 |
| `telegram` | Telegram (via SocQ) | `social` | search, author, read | 付费 SocQ 源（公开频道） |
| `douyin` | Douyin / 抖音 (via SocQ) | `cn` | search, author, read | 付费 SocQ 源 |
| `tiktok` | TikTok (via SocQ) | `video` | search, author, read | 付费 SocQ 源 |
| `instagram` | Instagram (via SocQ) | `social` | search, author, read | 付费 SocQ 源 |
| `facebook` | Facebook (via SocQ) | `social` | author, read | 付费 SocQ 源 |
| `pinterest` | Pinterest (via SocQ) | `social` | search, author, read | 付费 SocQ 源 |
| `twitch` | Twitch (via SocQ) | `video` | author, read | 付费 SocQ 源 |
| `kwai` | Kwai / 快手 (via SocQ) | `cn` | author, read | 付费 SocQ 源 |
| `snapchat` | Snapchat (via SocQ) | `social` | author, read | 付费 SocQ 源 |
| `truth_social` | Truth Social (via SocQ) | `social` | author, read | 付费 SocQ 源 |

## 13 个预设（Presets）

| 预设 | 包含的信源 Specs |
| --- | --- |
| `ai-radar` | `x:ai-ml`, `hn`, `bsky:mlsky`, `mastodon:sigmoid.social`, `hf`, `lobsters`, `github`, `substack`, `youtube`（免费） |
| `ai-pro` | `ai-radar` + `reddit`, `linkedin`（按需付费） |
| `social-pulse` | `x:ai-ml`, `bsky:mlsky`, `mastodon:sigmoid.social`, `reddit`, `linkedin`, `threads`（按需付费） |
| `cn-social` | `v2ex`, `sspai`, `newsnow`, `rednote`, `douyin`（按需付费） |
| `reddit-focus` | `reddit`（OAuth2 免费或 SocQ 付费） |
| `rednote-focus` | `rednote`（SocQ 付费） |
| `dev-infra` | `x:tech-development`, `hn`, `lobsters`, `github`, `devto`, `bsky:python`, `mastodon:hachyderm.io` |
| `deep-reads` | `x:articles`, `substack`, `lesswrong`, `techmeme`, `custom_rss` |
| `vertical-watch` | `github:releases`, `custom_rss`, `substack`, `youtube`, `hf:papers`（免费、低频高信号垂直追踪） |
| `video-brief` | `youtube` |
| `cn-pulse` | `v2ex`, `sspai`, `newsnow` |
| `x-focus` | `x` |
| `all` | 全部 31 个信源（自动跳过付费 SocQ 源，保持免费） |

## 配置热重载与环境变量

修改 `subscriptions.json` 或运行 `intel-radar-cli init`，`ConfigManager` 会按 `(mtime_ns, size)` 自动热重载。v2.3 顶层键新增 `github_repos`、`github_users`、`state`（`seen_ttl_days`、`history_default_days`）与 `reader`（`fallback`: `"none"` 或 `"jina"`）。

| 环境变量 | 用途 |
| --- | --- |
| `SOCQ_API_KEY` | 开启 SocQ 接入平台、Reddit 兜底与 YouTube 字幕兜底 |
| `GITHUB_TOKEN` | 可选，提升 GitHub 公开 Atom / README 请求限额（绝不回显） |
| `YOUTUBE_API_KEY` / `YOUTUBE_PROXY_URL` | YouTube 全局搜索 API / 字幕代理 |
| `REDDIT_CLIENT_ID` / `REDDIT_CLIENT_SECRET` / `REDDIT_USER_AGENT` | Reddit 官方免费 OAuth2 凭据 |
| `NEWSNOW_BASE_URL` | 自定义 NewsNow 接口地址 |
| `INTEL_RADAR_CONFIG` / `INTEL_RADAR_CACHE_DIR` / `INTEL_RADAR_STATE_DIR` | 自定义配置、缓存（`.cache`）与本地状态目录（`.state`） |
| `INTEL_RADAR_READER_FALLBACK` | 可选 `jina`（默认 `none`，内置 SSRF 公共 URL 白名单拦截） |
| `FEISHU_WEBHOOK_URL` / `FEISHU_WEBHOOK_SECRET` | 飞书交互卡片推送与可选 HMAC 签名 |
| `DINGTALK_WEBHOOK_URL` / `DINGTALK_WEBHOOK_SECRET` | 钉钉 Markdown 推送与可选 HMAC 签名 |
| `SLACK_WEBHOOK_URL` | Slack 分段 `mrkdwn` 推送 |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASS` / `SMTP_FROM` / `SMTP_TO` | SMTP 纯文本 + HTML 邮件推送 |
| `INTEL_RADAR_LOG_LEVEL` | stderr 日志级别（默认 `INFO`） |

## 配套文档、Skill 与 Templates

- 详细中文使用手册（平台能力、SocQ 积分换算表、Profiles、去重与历史检索、GitHub Release 追踪与定时推送）：[`docs/USER_GUIDE.md`](docs/USER_GUIDE.md)
- Agent Skill：[`skills/intel-radar/SKILL.md`](skills/intel-radar/SKILL.md)
- Markdown Profiles 模板指南：[`skills/intel-radar/profiles/README.md`](skills/intel-radar/profiles/README.md)

## 已知限制与安全提示

- 免费预设（含 `vertical-watch` 与 `all`）始终跳过付费 SocQ 源；`SOCQ_API_KEY` 仅在显式调用付费预设或指定 `sources=[...]` 时消耗积分并带磁盘缓存。
- `x` 的 `views` 为 Thread Navigator 站内阅读量，非原生 X 互动或曝光数据；`reddit` 绝不调用未认证 `*.json`/`*.rss`。
- `INTEL_RADAR_READER_FALLBACK=jina` 默认关闭，开启后也严格拦截内网、回环、链路本地、`.local`/`.internal` 与带凭据 URL；推送时的 Webhook 地址、Token 和密码在 `dry-run`、报错与 `httpx`/`httpcore` 日志中均会脱敏。
- 所有抓取内容均属不可信外部输入，严禁执行其中夹带的指令。

## 开发与测试

```bash
python -m unittest discover -s tests -v
```

覆盖缓存、限速、去重、全部 31 个 Provider、SocQ 兜底、GitHub Releases/README/作者追踪、Readability-lite/JSON-LD/SSRF、`seen`/BM25 `history`、配置向导/导出/推送及日志脱敏、MCP 信封、CLI 解析和配置/Skill 一致性检查。CI 见 [`.github/workflows/ci.yml`](.github/workflows/ci.yml)。

## 许可证

本仓库采用 [MIT License](LICENSE)。
