# Profile: `tech-news`（每日 AI 与工程综合简报）

> 定位：面向开发者与技术决策者的日常早报/晚报。用跨源共识过滤噪音，用**强制慢读保底席位**对抗快讯碎片化，并通过 14 天历史脉络把“今天的新闻”放回连续演进里。

---

## 1. 拉取策略

- **主池（默认免费，0 积分）**：
  - `get_radar(preset="ai-radar", hours=48, min_signal=25, limit=24, exclude_seen=True, seen_scope="tech-news", mark_seen=False)`
- **慢读保底补充池（默认免费，0 积分）**：
  - `get_radar(preset="deep-reads", hours=168, min_signal=20, limit=12, exclude_seen=True, seen_scope="tech-news", mark_seen=False)`
  - 目的：保证即便当天有重磅发布会刷屏，仍有足够多的 `substack`、`lesswrong`、`custom_rss`、`x:articles` 候选进入慢读保底席位。
- **工程发布补充（可选，免费）**：
  - 若主池工程类条目不足，补充 `get_source_feed(source="github", category="releases", limit=10, exclude_seen=True, seen_scope="tech-news", mark_seen=False)`。
- **升级选项（Opt-in 付费，非默认）**：
  - 仅在用户明确要求补充 Reddit / LinkedIn 讨论时，将主池切换为 `preset="ai-pro"`（预估约 15–18 SocQ 积分；命中缓存时 0 积分）。
- **缓存与异常原则**：
  - 默认复用本地磁盘缓存（列表 2h / 搜索 1h / 详情 24h），非用户要求不传 `force_refresh=True`。
  - 局部信源失败或被禁用时继续成稿，在简报末尾透明列出 `meta.source_status` 异常项；遇 `blocked` / `rate_limited` 立即停止重试该源。
  - 切记：草稿阶段保持 `mark_seen=False`，等终稿保存时统一标记已读。

---

## 2. 选稿与降噪准绳

### 必须入选（Must Include）
- `consensus_count >= 2` 的跨平台共识事件（尤其是同时出现在 `hn` / `x` / `bsky` / `hf` / `github` 的一手消息）。
- 有实测数据、开源仓库、论文链接、或官方文档支撑的新模型与工程发布。
- 具名作者撰写的一手架构复盘、事故分析（Postmortem）、技术路线辩论与评测文章。
- 对已追踪议题带来**实质新进展或结论反转**的更新。

### 直接丢弃或降权（Drop / Downrank）
- 无一手链接的传闻、情绪化爆论、纯宣传稿（PR通稿）或“10 个必看 AI 工具”类 SEO 清单。
- 对同一新闻的二次转述/搬运帖：只保留一手来源并把高价值讨论链放进 `discussion_url`。
- 加密/空投/纯融资喊单噪音（除非带来关键行业格局变化）。
- 仅凭 `x` 站内 `views` 虚高的标题党帖（注意：`x` 的 `views` 是 Thread Navigator 站内阅读量，不代表原生 X 浏览或点赞）。
- 14 天内已在 `history` 覆盖且没有任何新事实的冷饭。

---

## 3. 分类配额与快慢均衡

**目标总量：10–14 条**。任何热点快讯都不得挤占慢读保底席位：

| 栏目 | 精确配额 | 候选优先级 |
| --- | --- | --- |
| 1. 跨源共识头条 | **2–4 条** | 优先 `consensus_count >= 2` 的重大技术与产业事件 |
| 2. 模型与研究进展 | **2–3 条** | `hf`（论文/模型）、技术报告、可复现评测 |
| 3. 工程实践与 GitHub 发布 | **2–3 条** | `github` Trending / `releases`、`hn` / `lobsters` 高价值工程工具与实践 |
| 4. 慢读保底（强制） | **2–3 条** | **强制**取自 `deep-reads`、`substack`、`lesswrong`、`custom_rss`（或高质量 `x:articles`）深度长文 |
| 5. 社区争议与实践观察 | **1–2 条** | 一线实测反馈、性能翻车、或观点分歧明显的社区讨论 |

- **单一事件上限**：同一事件/发布会最多占 **2 条**（例如 1 条一手发布 + 1 条深度技术拆解/社区实测）；多余相关报道合并至同条目的延伸链接。
- **快慢防吞没规则**：即使当天突发新闻超过 10 条，也必须从补充池保留 **2–3 条慢读保底**；若 168h 窗口内未读慢读确实不足 2 条，需明确说明原因，不得用短讯凑数。

---

## 4. 精读与历史脉络触发规则

- **强制精读 `read_signal`（每期至少 4–6 条）**：
  - 必读 **跨源共识头条 Top 3**（保留双链接与核心事实、数据或限制条件）。
  - 必读 **慢读保底至少 2 条**（读完整正文核心论点，而非只改写摘要）。
  - 若涉及 YouTube 视频条目，调 `read_signal` 读取字幕（可设 `include_comments=False` 控成本并合理控制 `max_chars`）。
  - 不依赖未经精读的标题推断技术参数、基准分数或结论。
- **强制历史脉络检索（14 天窗口）**：
  - 对本期 Top 3–5 个核心事件/实体（产品名、模型名、项目名），逐一调用：
    `search_signals(query="<核心关键词>", sources=["history"], days=14, limit=8)`
  - 必要时对命中的旧简报调 `read_signal(url_or_id="history:<briefing_id>")` 核对原结论。
  - 在对应条目末尾标注脉络状态：`【新出现】` / `【延续追踪 · 见 YYYY-MM-DD】` / `【结论更新/反转】`。

---

## 5. 固定输出版式与收尾动作

### 固定 Markdown 输出骨架

```markdown
# 每日 AI 与工程简报 · YYYY-MM-DD

> Profile: `tech-news` | 窗口: 主池 48h / 慢读 168h | 作用域: `tech-news` | 预计积分: 0（或实耗 SocQ 积分） | 入选: X 条（含慢读 Y 条）

## 今日研判（3 行以内）
- 用 1–3 句平实语言概括当天主线，不做夸张预测。

## 1. 跨源共识头条（2–4 条）
### <简短标题> · `【新出现 / 延续追踪】`
- **一句话结论**：...
- **核心事实与数据**：...
- **多源信号**：`consensus_count` 个平台（列出源名）
- **链接**：[原文](<url>) | [讨论](<discussion_url>)
- **历史脉络**：（若命中 `history`，简述对比 14 天内上次记录的变化；未命中可写“近 14 天首次出现”）

## 2. 模型与研究进展（2–3 条）
- **<标题>** — <核心突破与实测限制>（[原文](<url>) | [讨论](<discussion_url>)）

## 3. 工程实践与 GitHub 发布（2–3 条）
- **<标题/仓库>** — <解决了什么问题、关键变化或适用边界>（[原文](<url>) | [讨论](<discussion_url>)）

## 4. 慢读保底（2–3 条，已完成正文精读）
### <长文标题> — <作者 / 平台>
- **为什么值得花时间读**：...
- **核心观点与关键论据**：...
- **边界/值得留意的地方**：...
- **链接**：[原文](<url>) | [讨论](<discussion_url>)

## 5. 社区争议与实践观察（1–2 条）
- **<议题>** — <正反核心观点>（[原文](<url>) | [讨论](<discussion_url>)）

## 本期信源状态与待观察
- **异常/未覆盖信源**：（列出 `meta.source_status` 中失败或跳过的源；全部正常写“无”）
- **下期观察点**：1–2 条具体线索。
```

### 收尾动作
1. 将最终成稿保存到本地历史库并同步标记已读（避免下期重复）：
   ```bash
   intel-radar-cli history save --profile tech-news --mark-seen
   ```
   （未安装全局命令时可改用 `PYTHONPATH=src python -m intel_radar_mcp.cli history save --profile tech-news --mark-seen`；按 CLI 实际参数通过文件或标准输入传入正文。）
2. **可选导出**：需要分享静态网页或结构化存档时，执行 `intel-radar-cli export`（支持 `md` / `html` / `json`）。
3. **可选推送**：需要投递到飞书/钉钉/Slack/邮件时，先用 `intel-radar-cli push --dry-run` 校验载荷与脱敏地址，确认无误再正式推送；全程严禁打印或写入 Webhook 原始 URL、Token、API Key 或 SMTP 密码。
