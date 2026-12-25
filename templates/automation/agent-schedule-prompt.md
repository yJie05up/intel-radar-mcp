# Intel Radar 定时精编提示词模板（Antigravity `/schedule` · Claude Code · Codex 通用）

> 复制下面提示词直接粘贴到 Antigravity `/schedule`、Claude Code 定时任务或 Codex 自动化任务中即可使用。
> 所有 Webhook URL、签名密钥与 SMTP 凭据**严格通过环境变量读取**，不要写进提示词或仓库文件。

---

## Prompt（可直接复制）

```text
请执行今日的 Intel Radar 每日情报精编闭环，并严格遵守以下步骤：

1. **读取选稿规则（Markdown Profile）**
   - 读取 `skills/intel-radar/profiles/tech-news.md`，严格按其中的拉取策略、选稿准绳、分类配额（含慢读保底槽位）、精读与历史脉络触发规则、固定输出版式执行。
   - 如需确认当前环境开关（只看布尔值，不打印密钥），运行 `intel-radar-cli config summary`。

2. **增量拉取（自动跳过已推过的旧内容）**
   - 调用 `get_radar`（或 `intel-radar-cli radar`），使用 `preset="ai-radar"`、`hours=48`、`exclude_seen=True`、`seen_scope="tech-news"`。
   - 按 Profile 要求补充慢读源（`deep-reads` / `substack` / `lesswrong` / `custom_rss`），避免快讯淹没深度长文。
   - 如未显式要求启用付费配额，不要默认调用 SocQ 付费社媒源。

3. **深度精读与历史脉络回溯**
   - 对入选的核心信号、Release Notes、深度长文或视频逐条调用 `read_signal` 获取全文/字幕/讨论后再撰写摘要，严禁仅靠标题臆测。
   - 调用 `search_signals(sources=["history"], query=<关键实体>, days=14)` 核对近两周是否已有相关报道，在简报中标注"后续进展 / 脉络衔接"。

4. **生成简报并归档去重**
   - 按 `skills/intel-radar/profiles/tech-news.md` 的固定版式产出中文 Markdown 简报，保留原文链接与讨论区双链。
   - 将简报写入本地归档并标记本轮条目为已读：
     `intel-radar-cli history save --profile tech-news --mark-seen --file <briefing.md>`
   - 如需同时存档独立 HTML 阅读版，执行：
     `intel-radar-cli export --format html --input <briefing.md> --output <briefing.html>`

5. **按环境变量推送（可选）**
   - 检查是否设置了以下任一推送环境变量（仅判断是否存在，严禁回显变量值）：
     - `FEISHU_WEBHOOK_URL` -> `--target feishu`
     - `DINGTALK_WEBHOOK_URL` -> `--target dingtalk`
     - `SLACK_WEBHOOK_URL` -> `--target slack`
     - `SMTP_HOST` + `SMTP_FROM` + `SMTP_TO` -> `--target email`
   - 若已配置目标，先可执行 `--dry-run` 校验载荷与脱敏地址，再执行：
     `intel-radar-cli push --target <target> --file <briefing.md> --title "Intel Radar 每日精编"`
   - 若未配置任何推送目标，仅输出归档路径并简短汇报本轮新增条目数与慢读占比即可。

安全约束：严禁输出、记录或提交任何 Webhook URL/Token、HMAC 密钥、SMTP 密码、`SOCQ_API_KEY` 或 `GITHUB_TOKEN`。
```

---

## 切换其他 Profile

将步骤 1、2、4 中的 `tech-news` 替换为对应模板即可：
- 深度长文周报：`skills/intel-radar/profiles/deep-reads.md`（`seen_scope="deep-reads"`，`hours=168`）
- 中文科技与社区脉搏：`skills/intel-radar/profiles/cn-pulse.md`（`seen_scope="cn-pulse"`，`hours=48`）
- 垂直仓库与作者追踪：`skills/intel-radar/profiles/vertical-watch.md`（`seen_scope="vertical-watch"`，`hours=168`）
