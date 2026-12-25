# Intel Radar 使用手册

这是一份日常使用手册，说明用这个工具能在哪些平台看什么内容、平时怎么开口让助手调用、大概会花多少积分，以及在 **v2.3** 里怎么用 **Markdown Profiles 选稿模板**、**本地增量去重与历史简报检索**、**GitHub Release 追踪** 和 **配置向导/导出/定时推送闭环**。

---

## 一、不同平台能获取什么内容

当前一共接入了 **31 个平台**，分成两类：**17 个免费平台**（日常主力）和 **14 个社交扩展平台**（按需使用 SocQ 积分；其中 Reddit 如果配了官方免费账号也可免费用）。另外还有一个纯本地的虚拟检索目标 `history`，用于回查你自己存下来的历史简报（详见第五节）。

### 1. 免费平台（17 个）

| 平台 | 名称（调用名） | 能获取什么内容 |
| --- | --- | --- |
| X / Twitter | `x` | 12 个分类（AI、技术开发、商业创业、金融加密等）的热门长文和串联帖；按关键词搜帖、看指定博主长文、读全文。免费源没收录或要看原生热搜时，会自动借用 SocQ 补全 |
| Hacker News | `hn` | 首页热榜、Ask HN、Show HN、最新帖；搜历史讨论；读帖子关联的原文和前 20 条高票评论 |
| Bluesky | `bsky` | 全站热词、精选技术信息流（`mlsky`、`ai`、`python`、`science`、`whats-hot`）；搜帖、看博主动态、读帖文和回复 |
| Mastodon | `mastodon` | 热门链接、热门动态和热门标签（默认看 `sigmoid.social` 和 `hachyderm.io`，也可指定其他实例） |
| Lobste.rs | `lobsters` | 技术社区最热/最新讨论，可按标签筛选（如 `ai`、`rust`） |
| GitHub Trending & Releases | `github` | 每日/每周/每月热门开源仓库（可按语言筛选）；订阅仓库的 **Release 更新**、指定仓库 `repo:owner/repo`、开发者公开动态 `users`；支持 `get_author` 追踪用户名或仓库，并用 `read_signal` 精读 **Release Notes 与 README** |
| Dev.to | `devto` | 开发者社区热门文章，可按标签或关键词筛选 |
| Hugging Face | `hf` | 每日热门论文（`papers`）和趋势模型（`models`）；搜论文/模型；读论文摘要、AI 总结和关联的 arXiv / GitHub 链接 |
| Substack | `substack` | 科技/AI 付费榜及已订阅专栏（默认含 Ethan Mollick、Sebastian Raschka、Nathan Lambert）；看指定作者文章并读全文 |
| Techmeme | `techmeme` | 硅谷与科技行业每日头条精选，附带报道原文链接 |
| Product Hunt | `producthunt` | 每日新发布的产品列表与简介 |
| LessWrong | `lesswrong` | 精选深度长文（AI 安全、理性思考等主题） |
| 自定义 RSS | `custom_rss` | 你自己添加的博客或资讯订阅源（默认含 Simon Willison 博客） |
| YouTube | `youtube` | 订阅频道（默认含 Karpathy、Dwarkesh、Fireship 等）最新视频列表、视频简介与完整字幕。免费字幕被限制时自动用 SocQ 补字幕；也可拉热门视频和全站搜索 |
| V2EX | `v2ex` | 全站热议或指定节点帖子，可读帖子正文和前 30 条回复 |
| 少数派 | `sspai` | 中文效率工具、数码与数字生活精选文章 |
| NewsNow | `newsnow` | 中文热榜聚合（默认覆盖华尔街见闻、财联社、知乎、V2EX、少数派、B 站热搜、微博，可单独指定某个榜） |

### 2. 付费 / 双后端社交平台（14 个）

这些平台没有稳定的免费公开接口，统一通过 SocQ 按需获取（Reddit 例外，配了官方免费 OAuth 账号时优先免费）：

| 平台 | 名称（调用名） | 能获取什么内容 |
| --- | --- | --- |
| Reddit | `reddit` | 订阅板块（默认 `LocalLLaMA`、`ClaudeAI`、`MachineLearning`）热帖、全站热门、热搜词、全站关键词搜索；读帖文正文和评论 |
| 小红书 | `rednote` | 首页推荐、关键词搜笔记；读笔记正文、图片链接和评论 |
| LinkedIn | `linkedin` | 按关键词搜行业帖子、看指定人的公开动态；读帖子正文和评论 |
| Threads | `threads` | 按关键词搜帖、看指定博主动态；读帖文和回复 |
| Telegram | `telegram` | 拉取公开频道最新帖文、在频道历史里搜关键词；读单条消息和评论 |
| 抖音 | `douyin` | 按关键词搜视频、看指定用户作品；读视频详情和评论 |
| TikTok | `tiktok` | 区域热门视频（默认美国区，可指定国家码）、热门关键词、搜视频、看博主作品；读视频信息、字幕和评论 |
| Instagram | `instagram` | 热门 Reels、按话题标签拉帖、关键词搜索、看博主帖子；读帖子、Reels 字幕和评论 |
| Facebook | `facebook` | 拉取指定公开主页的动态；读帖子正文和评论 |
| Pinterest | `pinterest` | 按关键词搜灵感图/设计图、看指定用户图集；读单条 Pin 详情 |
| Twitch | `twitch` | 看指定主播的公开视频列表；读剪辑（Clip）详情 |
| 快手 | `kwai` | 看指定用户的公开作品；读单条作品详情 |
| Snapchat | `snapchat` | 看指定用户的公开主页；读 Spotlight 视频和评论 |
| Truth Social | `truth_social` | 看指定用户的公开动态；读单条帖子详情 |

> 说明：Twitch、快手、Snapchat、Truth Social 没有全站默认热榜，查询时需要带上具体的用户名或主页链接。

---

## 二、操作方法

平时不需要记复杂语法，直接用自然语言跟助手说清楚“看哪几个平台、看什么主题、要不要读正文”即可。如果你想精确控制，也可以在话里直接点出对应的预设名、Profile 名或工具名。

### 1. 日常怎么说（最常用的 7 种场景）

| 你想做的事 | 直接这样对助手说 | 助手会调用的 MCP 工具 |
| --- | --- | --- |
| 按固定主编模板出早报（推荐） | “按 `skills/intel-radar/profiles/tech-news.md` 出今天的简报，只看未读内容，成稿后保存到历史并标记已读。” | `get_radar(..., exclude_seen=True)` + `read_signal` + `search_signals(sources=["history"])` + `history save` |
| 看每日 AI 综合早报（免费） | “用 `ai-radar` 拉一份最近 48 小时的 AI 简报，优先看多个平台都在讨论的热点，挑前 3 条读完正文总结。” | `get_radar(preset="ai-radar")` + `read_signal(...)` |
| 看全网跨平台共识（过滤噪音） | “只看最近两天至少被两个平台同时讨论的 AI 新闻。” | `get_radar(preset="ai-radar", cross_source_only=True)` |
| 盯单个平台或仓库 Release | “帮我看看 `vllm-project/vllm` 最近有什么新 Release，读一下变更说明。” | `get_author(source="github", handle="vllm-project/vllm")` + `read_signal(...)` |
| 跨指定平台搜一个话题 | “去 `x`、`hn`、`reddit`、`linkedin` 搜一下最近 7 天关于 `MCP` 的讨论。” | `search_signals(query="MCP", sources=["x", "hn", "reddit", "linkedin"], days=7)` |
| 追踪某位博主或频道 | “看看 Karpathy 的 YouTube 频道最近发了什么新视频。” | `get_author(source="youtube", handle="karpathy")` |
| 精读文章、评论、视频字幕或历史简报 | “帮我把这条 YouTube 视频的字幕读出来，整理重点。”或“去历史简报里搜一下最近 14 天关于 `MCP` 写过什么。” | `read_signal(...)` / `search_signals(sources=["history"], ...)` |

### 2. 6 个 MCP 工具速查

如果要直接指定调用方式，只需了解这 6 个工具：

1. **`list_sources`**：查看 31 个平台当前哪些已启用、哪些需要付费、13 个预设清单、本地已读/归档统计，以及安全的环境状态开关（绝不返回任何密钥明文）。
   - 调用示例：`list_sources(include_disabled=False)`
2. **`get_radar`**：一次拉多个平台，自动去重，并把“多个平台同时在聊的话题”排到最前面。v2.3 新增了可选增量去重参数 `exclude_seen`、`seen_scope`、`mark_seen`。
   - 按预设调用：`get_radar(preset="ai-radar", hours=48, limit=20, exclude_seen=True, seen_scope="tech-news")`
   - 自选平台调用：`get_radar(sources=["x:ai-ml", "hn", "hf:papers", "reddit"], limit=15)`
3. **`get_source_feed`**：单看某一个平台的榜单、频道或仓库 Release；同样支持 `exclude_seen`、`seen_scope`、`mark_seen`。
   - 调用示例：`get_source_feed(source="github", category="releases", limit=10)`
   - 调用示例：`get_source_feed(source="github", category="python", timeframe="weekly", limit=10)`
   - 调用示例：`get_source_feed(source="rednote", limit=10)`
4. **`search_signals`**：按关键词跨平台搜索。
   - 调用示例：`search_signals(query="AI agents", sources=["x", "hn", "reddit"], days=7, limit=15)`
   - 搜本地历史简报：`search_signals(query="vLLM", sources=["history"], days=30, limit=8)`（也可限定某个模板 `sources=["history:tech-news"]`）
   - **重要提示**：不填 `sources` 时会同时搜索所有已启用的可搜索平台（包含多个付费社交平台，但**不会**自动混入本地 `history`）。建议平时尽量指定 `sources`，避免不必要的积分消耗。
5. **`get_author`**：专门查某个作者、频道、仓库或主页的近期更新（支持 `github`、`x`、`bsky`、`substack`、`youtube` 及新增 SocQ 社交平台）。
   - 调用示例：`get_author(source="github", handle="vllm-project/vllm", limit=10)`
   - 调用示例：`get_author(source="x", handle="karpathy", limit=10)`
6. **`read_signal`**：直接丢链接或 ID，读正文、评论、视频字幕、GitHub Release Notes / README 或本地归档简报（`history:<briefing_id>`）；不在 31 个平台内的普通公开网页文章也能直接读。
   - 调用示例：`read_signal(url_or_id="https://www.youtube.com/watch?v=EWvNQjAaOHw", max_chars=12000)`
   - 调用示例：`read_signal(url_or_id="history:2026-12-25-tech-news")`
   - 不需要评论时可加 `include_comments=False`，既精简内容也能省评论积分。

### 3. 13 个快捷组合（Preset）

用 `get_radar(preset="名称")` 即可一键触发，不用每次手写一串平台：

**免费组合（8 个，绝对 0 积分）**

- `ai-radar`（默认）：X AI 分类、HN、Bluesky ML 信息流、Mastodon、Hugging Face、Lobste.rs、GitHub、Substack、YouTube
- `dev-infra`：X 开发分类、HN、Lobste.rs、GitHub、Dev.to、Bluesky Python、Mastodon 工程社区
- `deep-reads`：X 深度长文、Substack、LessWrong、Techmeme、自定义 RSS
- `vertical-watch`（v2.3 新增）：`github:releases`、自定义 RSS、Substack、YouTube、Hugging Face 论文（低频高信号垂直追踪，不含泛热榜）
- `video-brief`：订阅的 YouTube 频道列表
- `cn-pulse`：V2EX、少数派、NewsNow 中文热榜
- `x-focus`：只看 X 热门趋势和长文
- `all`：全量免费扫盘（会自动跳过所有付费平台，不会偷偷扣费）

**付费组合（5 个，显式点名才扣费）**

- `ai-pro`：`ai-radar` 全部内容 + Reddit + LinkedIn
- `social-pulse`：X、Bluesky、Mastodon + Reddit + LinkedIn + Threads
- `cn-social`：V2EX、少数派、NewsNow + 小红书 + 抖音
- `reddit-focus`：只看 Reddit 订阅板块
- `rednote-focus`：只看小红书首页推荐

---

## 三、消耗说明（积分与对应价格）

### 1. 计费换算标准

- **17 个免费平台 + 本地 `seen` / `history`**：长期 **0 积分（免费）**。
- **付费平台（通过 SocQ）**：按 SocQ 官方标准充值价 **1,000 积分 = 5 美元** 计算：
  - **1 积分 = 0.005 美元**（按 7.2 汇率估算，约 **0.036 元人民币**，即约 3 分半钱）。
  - **10 积分 = 0.05 美元**（约 **0.36 元人民币**）。
  - **100 积分 = 0.5 美元**（约 **3.6 元人民币**）。
- **缓存不重复扣费**：查过的内容会自动缓存在本地（列表缓存 **2 小时**，搜索缓存 **1 小时**，帖子正文、评论和视频字幕缓存 **24 小时**）。缓存期内重复查同一内容，消耗 **0 积分**。

### 2. 各平台官方积分单价

SocQ 分为**按次固定计费**（调用一次固定扣费，不看返回条数）和**按返回条数计费**（返回多少条乘以单价，没查到结果不按条扣费）。以下单价取自 SocQ 官方目录：

#### 按次计费平台（最划算）

| 平台 | 操作 | 消耗积分 | 折合美元 | 约合人民币 |
| --- | --- | --- | --- | --- |
| 抖音 `douyin` | 搜索 / 看主页 / 读详情 / 读评论 | 0.1 积分 / 次 | 0.0005 美元 | 约 0.004 元 |
| 快手 `kwai` | 看主页 / 读详情 | 0.19 积分 / 次 | 0.00095 美元 | 约 0.007 元 |
| Snapchat `snapchat` | 看主页 / 读 Spotlight / 读评论 | 0.19 积分 / 次 | 0.00095 美元 | 约 0.007 元 |
| Truth Social `truth_social` | 看主页 / 读帖子 | 0.19 积分 / 次 | 0.00095 美元 | 约 0.007 元 |
| Twitch `twitch` | 看主播视频 / 读剪辑详情 | 0.19 / 0.5 积分 / 次 | 0.00095 / 0.0025 美元 | 约 0.007 / 0.02 元 |
| TikTok 热词 / Reddit 热搜 | 拉取热门搜索词 | 0.5 积分 / 次 | 0.0025 美元 | 约 0.02 元 |
| 小红书 `rednote` | 推荐 / 搜笔记 / 读正文 / 读评论 | 1.0 积分 / 次 | 0.005 美元 | 约 0.036 元 |

#### 按返回结果条数计费平台

| 平台 | 常见操作单价 | 每次大约消耗（默认拉 10–20 条） | 约合人民币 / 次 |
| --- | --- | --- | --- |
| YouTube `youtube`（仅兜底/搜索/热门） | 字幕 / 搜索 / 热门视频：**0.5 积分 / 条** | 读 1 条字幕 **0.5 积分**；搜一次约 7.5 积分 | 字幕约 **0.02 元**；搜索约 0.27 元 |
| Reddit `reddit`（未配免费 OAuth 时） | 搜索 **0.2 / 条**；评论 **0.3 / 条**；板块/热榜/单帖 **0.5 / 条** | 搜一次约 **3 积分**；刷板块约 **7.5 积分**；读 1 帖+评论约 6–8 积分 | 约 **0.11–0.29 元** |
| Telegram `telegram` | 频道帖/评论 **0.3 / 条**；频道搜索/单帖 **0.5 / 条** | 拉一次频道约 **4.5–6 积分**；搜一次约 7.5 积分 | 约 **0.16–0.27 元** |
| Instagram `instagram` | 评论 **0.3 / 条**；主页 **0.34 / 条**；热门/话题/单帖 **0.5 / 条**；搜索 **0.54 / 条**；字幕 **0.7 / 条** | 刷热门或搜一次约 **7.5–10 积分**；读单帖+字幕约 1.2 积分 | 约 **0.04–0.36 元** |
| Pinterest `pinterest` | 主页/单图 **0.5 / 条**；搜索 **0.6 / 条** | 搜一次约 **9 积分** | 约 **0.32 元** |
| Threads `threads` | 回复 **0.3 / 条**；主页/单帖 **0.5 / 条**；搜索 **0.6 / 条** | 搜一次约 **12 积分**（默认约返回 20 条） | 约 **0.43 元** |
| TikTok `tiktok` | 评论 **0.25 / 条**；主页/字幕 **0.5 / 条**；热门流/搜索/单视频 **0.7 / 条** | 刷热门或搜一次约 **10.5 积分**；读单视频+字幕约 1.2 积分 | 约 **0.04–0.38 元** |
| X `x`（仅免费源查不到时兜底） | 热搜/线程/单帖/作者 **0.5 / 条**；搜索 **0.7 / 条** | 查原生热搜约 **10 积分**（下限 20 条）；搜一次约 10.5 积分 | 约 **0.36–0.38 元** |
| LinkedIn `linkedin` | 搜索/评论 **0.5 / 条**；主页动态/单帖 **1.0 / 条** | 搜一次 **5–10 积分**（接口要求 10 的倍数，多源搜索常按 20 条算）；刷主页约 15 积分 | 约 **0.18–0.54 元** |
| Facebook `facebook` | 评论 **0.3 / 条**；主页动态/单帖 **1.0 / 条** | 刷一次主页约 **15 积分** | 约 **0.54 元** |

### 3. 常见日常操作花费速览

| 常见场景 | 大概消耗积分 | 对应美元 | 约合人民币 |
| --- | --- | --- | --- |
| 跑一次免费雷达（`ai-radar` / `dev-infra` / `cn-pulse` / `vertical-watch` / `all`） | 0 积分 | 0 美元 | 0 元 |
| 读 1 条 YouTube 长视频完整字幕（走 SocQ 兜底） | 0.5 积分 | 0.0025 美元 | 约 0.02 元 |
| 跑一次 `cn-social`（国内免费热榜 + 小红书 + 抖音） | 约 1.1 积分 | 约 0.0055 美元 | 约 0.04 元 |
| 搜一次小红书并精读 1 篇笔记和评论 | 约 3 积分 | 约 0.015 美元 | 约 0.11 元 |
| 搜一次 Reddit（约 15 条结果） | 约 3 积分 | 约 0.015 美元 | 约 0.11 元 |
| 搜一次 LinkedIn（10–20 条结果） | 5–10 积分 | 0.025–0.05 美元 | 约 0.18–0.36 元 |
| 跑一次 `ai-pro`（9 个免费源 + Reddit 板块 + LinkedIn） | 约 15–18 积分 | 约 0.075–0.09 美元 | 约 0.54–0.65 元 |
| 跑一次 `social-pulse`（含 Reddit + LinkedIn + Threads） | 约 22–30 积分 | 约 0.11–0.15 美元 | 约 0.80–1.08 元 |

> 实际扣费以每次返回结果中提示的 `credits used` 为准；如果刚好命中本地缓存，本次实际消耗为 0。

### 4. 四条实用省积分习惯

1. **日常巡检先用免费预设**：先跑 `ai-radar`、`cn-pulse`、`deep-reads`、`vertical-watch` 掌握全局，发现值得深挖的线索，再点名调用 `reddit`、`rednote`、`linkedin` 或 `ai-pro`。
2. **搜索时尽量指定平台**：明确告诉助手“只搜 X、HN 和 Reddit”，避免不填平台导致全部付费社交源一起并发搜索。
3. **非必要别强制刷新**：同一话题在 1–24 小时内重复问，默认读本地缓存不花钱；只有确认要抓刚发布的最新内容时，再让助手强制刷新。
4. **只看正文时跳过评论**：读 LinkedIn、Reddit、Instagram、TikTok 等按条计费平台的帖子时，如果不需要看评论区，说明“不用拉评论”就能省去评论接口开销。

---

## 四、Markdown Profiles 选稿模板：怎么用、怎么自定义

v2.3 坚持**后端零内置 LLM**：所有拉取、去重、跨源计分和存储都是确定性的 Python 逻辑；而**什么内容值得选、快讯和深度慢读怎么平衡、什么时候查历史简报、简报按什么格式排版**，全部写在 `skills/intel-radar/profiles/` 里的纯 Markdown 文件中。

好处很简单：不用改代码，也不用重启服务，直接改 Markdown 就能立刻换掉“主编口味”。

### 内置 4 个模板

| 模板文件 | 适合什么时候用 | 特点 |
| --- | --- | --- |
| `skills/intel-radar/profiles/tech-news.md` | 每天的 AI 与工程早报/晚报 | 默认免费 `ai-radar`，10–14 条，**强制保留 2–3 条慢读保底席位**，防快讯刷屏淹没好长文，并核对近 14 天历史脉络 |
| `skills/intel-radar/profiles/deep-reads.md` | 周末或整块时间深度阅读 | 7 天窗口只选 4–6 篇长文/论文/访谈字幕，**每篇必读全文**，输出主题综合、关键数据、作者立场与开放问题 |
| `skills/intel-radar/profiles/cn-pulse.md` | 看国内科技社区与行业热榜 | 默认免费 `cn-pulse`（按需升 `cn-social`），并拿海外 `hn` / `x` 做**中外温差对照** |
| `skills/intel-radar/profiles/vertical-watch.md` | 每周盯紧关键仓库与核心作者 | 使用 `vertical-watch` 预设 + 定点 `get_author`，不掺杂泛热榜，重点抓 Breaking Changes 与 Release Notes |

### 60 秒自定义自己的模板

1. 复制 `skills/intel-radar/profiles/` 里最接近你需求的文件，例如改名为 `my-focus.md`（建议参考同目录的 `profiles/README.md`）。
2. 每份模板都由 **5 个固定区块**组成，只需按需修改即可：
   - **拉取策略**：改默认 `preset`/`sources`、`hours` 和专属的 `seen_scope`（如 `my-focus`）。
   - **选稿与降噪准绳**：写清楚你一定要看什么、直接过滤什么。
   - **分类配额与快慢均衡**：设定各栏目条数区间、慢读保底和单事件上限。
   - **精读与历史脉络触发规则**：指定哪些条目必须 `read_signal`、回查多少天 `history`。
   - **固定输出版式与收尾动作**：定义你想看的简报骨架，结尾调用 `intel-radar-cli history save --profile my-focus --mark-seen`。
3. 以后只需直接对助手说：“按 `skills/intel-radar/profiles/my-focus.md` 出今天简报。”

---

## 五、本地 `seen` 增量去重与 `history` 历史简报脉络检索

每天刷新闻最烦两件事：**今天又看到昨天看过的旧帖**，以及**忘了某件事前两周讲到哪一步了**。v2.3 通过纯本地 `.state/` 目录解决这两个问题（可用环境变量 `INTEL_RADAR_STATE_DIR` 改存到别处，完全不上传云端）。

### 1. `seen` 增量去重（告别重复信息流）

- 默认会维护一个本地已读账本 `.state/seen.json`（默认保留 30 天，可在 `subscriptions.json` 的 `state.seen_ttl_days` 调整）。
- 在 `get_radar` 或 `get_source_feed` 中打开：
  - `exclude_seen=True`：在截取 `limit` 条数之前，先过滤掉已经看过的链接/ID（会统一规范化 `http/https` 与跟踪参数，换个链接尾巴也能识别出是同一篇）。
  - `seen_scope="tech-news"`：按模板隔离已读状态。比如一篇深度长文在日报 `tech-news` 里出现过，不会影响周末 `deep-reads` 慢读周刊再次把它挑出来精读。
  - `mark_seen=True`：把本次返回结果直接记为已读。
- **推荐习惯**：平时让助手写稿时先传 `exclude_seen=True, mark_seen=False`；等终稿真正定下来，再通过 `history save --mark-seen` 一次性写入已读，这样中途取消或丢弃草稿也不会“误吞”还没看到的好内容。
- 命令行也可直接管理已读账本：`intel-radar-cli seen`（查看统计、列表、手动标记、清理或按天数修剪）。

### 2. `history` 历史简报归档与 BM25 脉络检索

- 每次出完简报，保存一份纯 Markdown 存档到 `.state/briefings/`：
  ```bash
  intel-radar-cli history save --profile tech-news --mark-seen
  ```
  存档时会自动补上日期/模板/标题/链接清单，并在 `--mark-seen` 时把简报里出现的 URL 同步写入对应的已读作用域。
- 之后再遇到相关话题，不用自己翻旧聊天记录，直接让助手查本地历史：
  - 检索历史章节：`search_signals(query="vLLM", sources=["history"], days=30)`（支持中文、英文和中英混排，纯本地 BM25 排序，0 积分）
  - 只查某份模板的历史：`search_signals(query="MCP", sources=["history:tech-news"], days=14)`
  - 读整篇旧简报：`read_signal(url_or_id="history:<briefing_id>")`
- 命令行同样支持 `intel-radar-cli history` 查看列表、搜索、读取和保存。

---

## 六、GitHub 指定仓库 Release 与作者长期追踪

除了看每天热闹的 GitHub Trending，v2.3 把 `github` 升级成可以长期盯项目发版的垂直追踪源：

### 1. 在 `subscriptions.json` 里维护关注清单

新增了两个字段，改完自动热重载：

```json
{
  "github_repos": [
    "modelcontextprotocol/python-sdk",
    "vllm-project/vllm",
    "ollama/ollama"
  ],
  "github_users": [
    "karpathy",
    "simonw"
  ]
}
```

### 2. 怎么拉取和精读

- **一键扫全部关注仓库的最新 Release**：
  - 用预设：`get_radar(preset="vertical-watch", hours=168)`（同时包含 `github:releases`、`custom_rss`、`substack`、`youtube`、`hf:papers`，不混入泛热榜噪音）
  - 或直拉单源：`get_source_feed(source="github", category="releases", limit=15)`
- **临时查某一个仓库或开发者列表**：
  - 单个仓库：`get_source_feed(source="github", category="repo:vllm-project/vllm", limit=10)`
  - 关注开发者动态：`get_source_feed(source="github", category="users", limit=15)`
  - `get_author` 追踪：`get_author(source="github", handle="vllm-project/vllm")` 或 `get_author(source="github", handle="karpathy")`
- **直接读 Release Notes 或仓库 README**：
  - 贴 Release 链接：`read_signal("https://github.com/vllm-project/vllm/releases/tag/v0.8.0")`
  - 贴仓库首页：`read_signal("https://github.com/modelcontextprotocol/python-sdk")`
- **可选限速加速**：不配任何密钥也能正常拉公开 Atom 和 README；如果你盯的仓库特别多、偶发限速，可在环境变量里配一个可选的 `GITHUB_TOKEN`（工具绝不会回显或打印它的值）。

---

## 七、配置向导、导出与定时推送闭环

如果你不想手动编辑 JSON，或者希望把每天的简报自动发到飞书、钉钉、Slack 或邮箱，v2.3 提供了一整套零额外依赖的 CLI 闭环。

> 没安装全局命令时，把下面的 `intel-radar-cli` 换成 `PYTHONPATH=src python -m intel_radar_mcp.cli` 即可。

### 1. 交互式配置向导：`init` 与 `config`

- 第一次上手直接跑：
  ```bash
  intel-radar-cli init
  ```
  向导会先展示安全的环境开关状态（只显示是否已配置，绝不打印密钥），再引导你选择一套起步组合，按需添加 YouTube 频道、RSS 订阅、GitHub 仓库、屏蔽关键词或自定义 preset，校验通过后自动备份旧配置为 `.bak` 并原子写入 `subscriptions.json`。
- 日常脚本或快速加一条订阅，用 `intel-radar-cli config` 查看配置摘要或非交互添加 GitHub 仓库 / RSS / 自定义 preset。

### 2. 多格式导出：`export`

把生成好的简报 Markdown 一键转成便于阅读或存档的格式：
- `md`：标准 Markdown 原文
- `html`：零外部 CDN 的单文件自包含网页（手机、桌面离线都能直接打开看，已做链接与 HTML 转义防护）
- `json`：带元信息的结构化 JSON，方便再接其他自动化脚本

### 3. 推送到飞书 / 钉钉 / Slack / 邮件：`push`

推送前**强烈建议先加 `--dry-run` 预检**：不发真实网络请求、不暴露原始 Webhook 地址，先确认目标和消息排版正确后再正式发送。

全部凭据**只从环境变量读取**，不要写进 `subscriptions.json`、Profile 或代码仓库：

| 目标平台 | 需要配置的环境变量 | 可选签名/补充变量 |
| --- | --- | --- |
| 飞书（`feishu`） | `FEISHU_WEBHOOK_URL` | `FEISHU_WEBHOOK_SECRET`（自动计算 HMAC-SHA256 签名） |
| 钉钉（`dingtalk`） | `DINGTALK_WEBHOOK_URL` | `DINGTALK_WEBHOOK_SECRET`（自动计算签名参数） |
| Slack（`slack`） | `SLACK_WEBHOOK_URL` | 自动按长度分段为 `mrkdwn` 区块 |
| 邮件（`email`） | `SMTP_HOST`、`SMTP_TO`（逗号分隔） | `SMTP_PORT`（默认 `587`；`465` 走 SSL）、`SMTP_USER`、`SMTP_PASS`、`SMTP_FROM` |

### 4. 现成定时任务模板

仓库里已经准备好了 4 个可直接套用的自动化模板（位于 `templates/automation/`）：

- `windows-task-scheduler.ps1`：Windows 计划任务每日自动跑批、去重、存档与推送
- `cron-daily.sh`：Linux / macOS Crontab 每日定时脚本
- `github-actions-daily.yml`：GitHub Actions 定时工作流（通过 GitHub Secrets 注入 Webhook）
- `agent-schedule-prompt.md`：可直接粘贴到 Antigravity `/schedule`、Claude Code 或 Codex 定时任务里的完整提示词，自动走完“按 Profile 选稿 → 精读与查历史 → `history save --mark-seen` → 推送”闭环

---

## 附：其他常用可选环境变量

| 环境变量 | 用途 |
| --- | --- |
| `INTEL_RADAR_CONFIG` | 指定自定义的 `subscriptions.json` 路径 |
| `INTEL_RADAR_STATE_DIR` | 指定 `seen.json` 与 `briefings/` 的本地目录（默认 `<仓库目录>/.state`） |
| `INTEL_RADAR_CACHE_DIR` | 指定磁盘缓存目录（默认 `<仓库目录>/.cache`） |
| `GITHUB_TOKEN` | 可选，提升 GitHub 公开 Atom / README 读取的请求限额 |
| `INTEL_RADAR_READER_FALLBACK` | 可选，设为 `jina` 时允许在正文抽取失败时走 `r.jina.ai` 兜底（默认 `none`；已内置 SSRF 公共 URL 白名单拦截内网与本地地址） |
| `SOCQ_API_KEY` | 可选，开启付费社交平台、Reddit 兜底与 YouTube 字幕兜底 |
