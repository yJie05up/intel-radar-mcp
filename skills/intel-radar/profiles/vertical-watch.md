# Profile: `vertical-watch`（低频高信号垂直追踪）

> 定位：盯紧你真正依赖的开源仓库、核心维护者、指定专栏与研究者。**拒绝泛热榜干扰，低频巡检（7 天），只报破坏性变更、关键 Release 与作者亲自发布的一手更新。**

---

## 1. 拉取策略

- **垂直主池（默认免费，168h / 7 天窗口）**：
  - `get_radar(preset="vertical-watch", hours=168, min_signal=15, limit=24, exclude_seen=True, seen_scope="vertical-watch", mark_seen=False)`
  - 覆盖：`github:releases`、`custom_rss`、`substack`、`youtube`、`hf:papers`。
- **定点作者与仓库追踪（默认免费，强烈推荐按订阅清单补齐）**：
  - GitHub 仓库 Release：`get_author(source="github", handle="<owner/repo>", limit=10)`（或 `get_source_feed(source="github", category="repo:<owner/repo>", limit=10, exclude_seen=True, seen_scope="vertical-watch")`）
  - GitHub 开发者动态：`get_author(source="github", handle="<username>", limit=10)`（也可用 `category="users"` 一次扫 `subscriptions.json["github_users"]`）
  - YouTube 指定频道：`get_author(source="youtube", handle="<alias_or_channel_id>", limit=8)`
  - X 指定作者：`get_author(source="x", handle="<handle>", limit=10)`
  - 可选 Substack 作者：`get_author(source="substack", handle="<alias>", limit=5)`
- **严禁泛热榜噪音**：
  - **不**调用全站 `github` Trending、`newsnow`、`producthunt` 或泛话题雷达来“凑数”。
  - **不**主动启用付费 SocQ 源；仅当用户显式指定追踪某位仅在 `linkedin` / `threads` / `telegram` 更新的对象时才按需调用并提示缓存策略。
- **限速与凭据提示**：
  - GitHub 公开 Atom 与 README 无需密钥即可工作；若遇到未认证限速，提醒用户配置可选环境变量 `GITHUB_TOKEN`（绝不打印或写入其值）。
  - 草稿阶段保持 `mark_seen=False`。

---

## 2. 选稿与降噪准绳

### 必须入选（Must Include）
- **破坏性变更（Breaking Changes）**、API / 配置项废弃（Deprecation）、默认行为变更、安全漏洞修复（CVE / Security Advisory）。
- 值得升级或评估的主/次版本 Release（如新增核心特性、性能数量级变化、协议升级）。
- 追踪列表内作者/维护者亲自发布的长文、设计提案、视频教程、或关联 `hf:papers` 新论文。

### 直接丢弃或降权（Drop / Downrank）
- 纯文档错别字修正、CI 流水线微调、依赖自动 bump 等无业务影响的细碎提交或 patch。
- 全站爆火但不在 `github_repos` / `github_users` / `custom_rss` / `substack_feeds` / `youtube_channels` / `x_authors` 关注清单中的泛热点。
- 泛行业评论、二手转载与营销内容。

---

## 3. 分类配额与快慢均衡

**原则：严格宁缺毋滥，通常 3–10 条；若本周确实无实质更新，如实输出“本期无重大变更”即可，严禁凑数。**

| 栏目 | 建议上限 / 节奏 | 说明 |
| --- | --- | --- |
| 1. 重大发布与破坏性变更 | **有则全收（常规 2–4 条）** | 优先 `github:releases` 与定点仓库 Release |
| 2. 追踪作者与频道更新 | **2–4 条** | `github` 用户、`x` 作者、`youtube` 订阅频道 |
| 3. 垂直博客、专栏与论文 | **1–3 条** | `custom_rss`、`substack`、`hf:papers` |

- **单一仓库合并上限**：同一仓库在 7 天内的连续 patch 版本（例如 `v1.4.1`、`v1.4.2`、`v1.4.3`）必须**合并为 1 条**，列出版本区间、累计修复重点与最新 Tag 链接。
- **单一作者上限**：同一作者最多 **2 条**，其余压缩为一行“次要动态”或留到下期。

---

## 4. 精读与历史脉络触发规则

- **强制精读 `read_signal`（所有入选条目 100% 必读）**：
  - GitHub Release：必调 `read_signal(url_or_id="https://github.com/<owner>/<repo>/releases/tag/<tag>", max_chars=24000)` 读取真实 Release Notes；必要时再读仓库链接 `https://github.com/<owner>/<repo>` 获取 README 背景。
  - 严禁只看版本号或 Tag 标题猜测是否存在 Breaking Changes。
  - 专栏/博客/论文/视频：必调 `read_signal` 精读正文或字幕（可设 `include_comments=False` 减少冗余与潜在评论积分）。
- **强制基线脉络检索（30 天窗口）**：
  - 对每个有更新的核心仓库/作者，调用：
    `search_signals(query="<repo_name_or_author>", sources=["history"], days=30, limit=8)`
  - 写清**相对于上次简报基线的增量变化**（例如：“上次记录 `v1.2.0`（2026-12-10）→ 本期跃迁至 `v1.4.1`”）。

---

## 5. 固定输出版式与收尾动作

### 固定 Markdown 输出骨架

```markdown
# 垂直追踪周报 · YYYY-MM-DD

> Profile: `vertical-watch` | 窗口: 168h | 作用域: `vertical-watch` | 预计积分: 0（按需字幕兜底除外）

## 监控基线摘要
- **有实质更新**：`repoA`（vX.Y → vX.Z）、`@author1`、...
- **本期无重要更新 / 仅细碎 patch**：`repoB`、...

## 1. 破坏性变更与升级警报（置顶）
- 若有：逐条列出 **仓库/版本 | 破坏点 | 影响范围 | 迁移动作 | [Release Notes](<url>)**。
- 若无：写明“本期已精读全部入选 Release Notes，未发现已知破坏性变更。”

## 2. 仓库 Release 详情
### <owner/repo> · `<old_tag 或 首次记录>` → `<new_tag>`
- **核心变更**：（仅基于 `read_signal` 真实 Release Notes 归纳）
- **升级建议**：`建议立即升级 / 按需跟进 / 暂缓观察` + 一句话依据
- **历史基线**：...
- **链接**：[Release Notes](<url>) | [仓库 README](<repo_url>)

## 3. 追踪作者与频道更新
- **<作者/频道>（`github` / `x` / `youtube`）** — <核心更新或视频字幕要点>（[链接](<url>)）

## 4. 垂直专栏与关联论文
- **<标题>** — <核心发现或工程启示>（[原文](<url>)）

## 信源状态与下期观察
- **异常/限速信源**：（如有 GitHub 限速等情况，提醒可按需配置 `GITHUB_TOKEN`）
- **下期留意**：即将发版的 PR / Beta / 路线图节点（仅限正文已明确提及者）。
```

### 收尾动作
1. 保存成稿并标记 `vertical-watch` 作用域已读：
   ```bash
   intel-radar-cli history save --profile vertical-watch --mark-seen
   ```
2. **可选导出 / 推送**：适合每周定时跑批，用 `intel-radar-cli export` 留存 HTML/JSON，或通过 `intel-radar-cli push --dry-run` 预检后再推送到飞书/钉钉/Slack/邮件（严禁泄露任何凭据或原始 Webhook URL）。
