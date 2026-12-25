# 每日 AI 与工程简报 · 2026-12-25

> Profile: `tech-news` | 窗口: 主池 48h / 慢读 168h | 作用域: `tech-news`（示例展示未写入 `.state/`） | 实耗积分: **0**（全程免费信源，`SOCQ_API_KEY` 未启用） | 入选: **13 条**（含慢读保底 **3 条**）

## 今日研判
- 今天工程与安全线的跨源共识集中在供应链风险（上游 `anacron` 后门）与 `sans-io` 纯逻辑语言设计（Roc v0.1）；模型与基础设施侧，混合架构注意力下沉问题与 RSI/Harness 自演化成为 Hugging Face 论文焦点，`ollama` 与 `vllm` 同步发版。
- 行业格局上，黄仁勋复职后首次访谈表态英伟达将下场做前沿开放模型，HN 社区围绕“纵向整合 vs 重蹈 MIPS 覆辙”与监管博弈产生明显分歧。

## 1. 跨源共识头条（2 条）

### 上游 `anacron` 自 2025 年 12 月起存在后门 · `【首次出现 · 待深核】`
- **一句话结论**：开源安全邮件列表 `oss-security` 披露上游 `anacron` 自 2025 年 12 月起被植入后门，同时登上 Hacker News 与 Lobste.rs。
- **核心事实与边界**：`read_signal` 直抓 Openwall 邮件列表页时仅提取到站点导航菜单，未能直接取回邮件正文，因此本简报不臆测漏洞细节；Lobste.rs 讨论页同时关联了 `codon.org.uk` 的后续处置文章《Anacron was backdoored, what now》，建议运维与发行版维护者优先点击原文与跟进贴核查受影响版本。
- **多源信号**：`consensus_count = 2`（`hn`, `lobsters`）
- **链接**：[原文（Openwall）](https://www.openwall.com/lists/oss-security/2026/12/24/12) | [讨论（Lobste.rs）](https://lobste.rs/s/4fbd1w/backdoor_upstream_anacron_since_dec_2025) | [延伸阅读（codon.org.uk）](https://codon.org.uk/~mjg59/blog/p/anacron-was-backdoored-what-now/)
- **历史脉络**：首次冷启动示例，本地 `history` 暂无近 14 天记录。

### Roc v0.1 与 `sans-io` 编程模型 · `【首次出现】`
- **一句话结论**：Arjun Bajaj 实测刚发布 v0.1 的函数式语言 Roc，认为其“编译器强制纯净 + 宿主 `platform` 托管全部副作用”的设计天然契合 `sans-io` 与确定性仿真测试（DST）。
- **核心事实与数据**：已通过 `read_signal` 读取正文——Roc 标准库不包含任何隐式环境 IO（无内置 `sleep` 或 `Tcp.connect`）；带副作用的函数必须以 `!` 结尾并由编译器禁止纯函数调用。所有内存管理、`crash/expect/dbg` 与 IO 都通过窄接口交由 Rust / Zig / Go / C/C++ 等宿主提供，从而大幅缩小副作用表面积并便于替换为 mock/仿真接口。
- **多源信号**：`consensus_count = 2`（`hn`, `lobsters`）
- **链接**：[原文（Arjun Bajaj）](https://arjunbajaj.com/roc-is-sans-io/) | [讨论（Hacker News）](https://news.ycombinator.com/item?id=51042528)
- **历史脉络**：首次冷启动示例，近 14 天无历史记录。

## 2. 模型与研究进展（3 条）

- **ReSink: Why Retaining Recurrent State Breaks Attention Sinks in Hybrid LLM**（`hf`，`2026-12-19`）— 混合语言模型在固定尺寸线性循环与 Softmax 注意力之间交替以限制长上下文 KV-Cache 显存，论文分析为何保留循环状态会破坏注意力下沉（Attention Sink）机制（[论文](https://huggingface.co/papers/2612.32186)）
- **Multivac-RSI: Enabling General Recursive Self-Improvement with a Unified Loop and Gate**（`hf`，`2026-12-23`）— 提出面向通用递归自我改进（RSI）的统一循环与门控平台，探索在多种目标下演化任意对象（[论文](https://huggingface.co/papers/2612.39353)）
- **RSI-Galaxy: Evolve, Scale and Internalize Harness for General Agents**（`hf`，`2026-12-24`）— 关注长时程工具调用 Agent 的可靠性瓶颈：通过演化、扩展与内化外围 Harness（提示、工具与执行脚手架）提升通用 Agent 表现（[论文](https://huggingface.co/papers/2612.41368)）

## 3. 工程实践与 GitHub 发布（3 条）

- **`ollama/ollama` `v0.40.26`**（`github:releases`，`2026-12-25`，已精读 Release Notes）— 重点改进：Muse Glimmer 1.0/1.5 工具调用更稳定（`#20728`, `#20855`）；Claude Code 在 MLX 运行时下编辑回复后仍保留 Prompt Cache（`#20855`）；加速 OpenAI 兼容 Responses API 的长流式输出（`#20733`）；修复 `/v1/chat/completions` 前序空参数工具调用报错（`#20595`）及 macOS 安装脚本无法拉起问题（`#16640`）（[Release Notes](https://github.com/ollama/ollama/releases/tag/v0.40.26) | [完整对比](https://github.com/ollama/ollama/compare/v0.40.25...v0.40.26)）
- **`vllm-project/vllm` `v0.36.0`**（`github:releases`，`2026-12-24`，已精读 Atom 摘要）— 正式版镜像同步至 Hugging Face 容器仓库（此前 `v0.36.0rc2` 修复 MiniMax-M3 视觉塔 eager 前向传播的峰值激活分块问题）（[Release Notes](https://github.com/vllm-project/vllm/releases/tag/v0.36.0) | [RC2 对比](https://github.com/vllm-project/vllm/releases/tag/v0.36.0rc2)）
- **`NVIDIA/NOCA`**（`github` Trending）— 英伟达开源 Computer-Use Agent 与 CLI 工具，面向隔离目标机上的桌面、浏览器与终端自动化工作流（[仓库](https://github.com/NVIDIA/NOCA)）

## 4. 慢读保底（3 条，均已完成 `read_signal` 正文核读）

### Is It Still Worth Learning to Code in the Age of AI? — Sebastian Raschka, PhD（`substack`）
- **为什么值得读**：面对读者“AI 时代还有没有必要学写代码”的提问，作者给出务实且克制的正面回答。
- **核心观点与论据**：即使本人每天都用编码 Agent（例如维护个人网站），**能亲手读懂代码**依然不可替代——很多时候实现 Attention Sink 的几行代码，比整页文字配架构图更能说清本质。
- **边界与延伸**：本文为《Ahead of AI》配套短评，全文较精炼；文内另附作者延伸笔记链接供深读。
- **链接**：[原文（Substack）](https://magazine.sebastianraschka.com/p/is-it-still-worth-learning-to-code-60925b42) | [延伸笔记](https://sebastianraschka.com/blog/2026/learning-to-code-with-agents.html)

### AI 10X acceleration in 2027 — Elad Gil（`x:articles`）
- **为什么值得读**：尝试用“指数能力 vs 线性扩散”解释实验室、科技圈与传统行业之间的巨大体感断层。
- **核心观点与论据**：作者指出 AI 能力呈指数复利，但信息传播与组织部署接近线性，由此拉出两条鸿沟：**理解鸿沟（Understanding Gap）**与**部署鸿沟（Deployment Gap）**；因此当前实验室与上游 Token 公司的收入，放到 3–5 年后全球真正普及的视角下仍显早期。作者也坦承节奏过快、其中许多判断可能会错。
- **口径说明**：本次试读受 `--max-chars 4000` 截断，仅基于已读前半部分归纳；`x` 的 `views = 3103` 为 Thread Navigator 站内阅读量，不代表 X 原生浏览量。
- **链接**：[原文（X）](https://x.com/eladgil/status/2133665154470683001) | [展开页（Thread Navigator）](https://threadnavigator.com/thread/2133665154470683001/)

### Quoting Boris Cherny: We are entering the software singularity — Simon Willison（`custom_rss`）
- **为什么值得读**：记录了头部编码 Agent 团队内部代码占比与研发规划方式的真实剧变。
- **核心观点与论据**：Simon Willison 摘录 Boris Cherny（Claude Code）表述：2025 年 2 月上线时 Anthropic 合并代码中只有极低个位数比例由 Claude 编写，15 个月后升至 80% 以上，如今已接近 100%；同时团队首份路线图原计划 4–6 个月，随后压缩至 2–3 个月、1 个月，现已放弃长期路线图，改为持续打磨“决定下一步做什么”的迭代流程。
- **边界**：属于单家前沿 AI 实验室内部案例，外推到强合规或传统企业软件时需考虑验证与组织阻力差异。
- **链接**：[摘录（Simon Willison）](https://simonwillison.net/2026/Dec/23/boris-cherny/) | [原文（Boris Cherny）](https://borischerny.com/ai/2026/12/21/software-singularity.html)

## 5. 社区争议与实践观察（2 条）

- **黄仁勋称英伟达将成为前沿 AI 模型公司**（`hn`，`1186` 分，已读 20 条热评）— 报道称其在复职后首次 No Priors 访谈中提出发力前沿开放模型并在存疑场景改为“只租不卖”芯片。HN 讨论呈两极：一方认为可对冲 TRACE / SAFE AI 等监管法案、用开放权重消解垄断指控；另一方担心重蹈当年 **MIPS 自做工作站、逼走芯片客户** 的覆辙（也有人反驳苹果纵向整合是砍供应商而非与客户直接竞争）（[报道原文](https://vectorwire.ai/article/jensen-huang-says-nvidia-will-now-be-a-frontier-ai-model-company-9abdda) | [HN 讨论](https://news.ycombinator.com/item?id=51036170)）
- **荷兰法院裁定 Meta 暂停在荷销售智能眼镜 / X 向全员开放长文发布**（`hn` / `techmeme`，`2026-12-24`–`25`）— 两条平台政策与合规信号：Reuters 报道荷兰法院叫停 Meta 智能眼镜在荷销售（[报道](https://www.reuters.com/world/dutch-court-orders-meta-halt-sales-smart-glasses-netherlands-2026-12-24/) | [HN 讨论](https://news.ycombinator.com/item?id=51036098)）；Digital Trends 报道 X 将原本仅限 Premium 用户的长文发布开放给所有用户并更新 iOS 编辑器（[报道](https://www.digitaltrends.com/social-media/got-more-to-say-than-a-post-allows-x-now-lets-anyone-publish-articles/) | [Techmeme](https://www.techmeme.com/261225/p2#a261225p2)）

## 本期信源状态与待观察
- **拉取状态**：`ai-radar`（9 源全部成功）、`github:releases`（成功）、`deep-reads`（5 源全部成功）；`hf:papers`、`lesswrong`、`custom_rss` 全部正常，**0 失败、0 SocQ 积分消耗**。
- **抽取质量透明提示**：Openwall 邮件列表页直抓仅命中导航栏，LessWrong 单篇测试页仅返回极短外壳——未脑补未读正文；如需对类似极简旧站或 SPA 兜底，可按需显式开启 `INTEL_RADAR_READER_FALLBACK=jina`（默认关闭且受 SSRF 白名单保护）。
- **下期观察点**：跟进上游 `anacron` 后门涉及的发行版排查结论；留意 `ollama` 与 `vllm` 新版在长上下文与 Tool Calling 场景的实际反馈。
