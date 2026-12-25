[English](README.md) | [简体中文](README.zh-CN.md) | **日本語**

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

`intel-radar-mcp`（**v2.3.0**）は、**31 の情報源**を 1 つの重複排除プールに集約するローカル stdio MCP サーバー兼 CLI です（無料のオープンソース 17 件＋デュアルバックエンドの `reddit` ＋ `rednote` ＋ SocQ 経由の SNS プラットフォーム 12 件）。バックエンドに **LLM を一切内蔵せず**、1 つの Python プロセスで **6 つの MCP ツール**を提供します。

何を選び、どれをノイズとして落とし、速報と熟読をどう配分するかといった編集判断はすべて [`skills/intel-radar/profiles/`](skills/intel-radar/profiles/README.md) 配下の純粋な Markdown Profile に記述します。

## 実際の 0 クレジット日報プレビュー

[`skills/intel-radar/profiles/tech-news.md`](skills/intel-radar/profiles/tech-news.md) に従い、無料ソースのみ（`ai-radar`, `github:releases`, `deep-reads`, `hf:papers`, `custom_rss`, `read_signal`）で実行した 2026-12-25 の実データ例です。全文 Markdown は [`docs/examples/sample-briefing.md`](docs/examples/sample-briefing.md) にあります。

<p align="center">
  <img src="docs/images/briefing-preview.svg" alt="Intel Radar v2.3 実際の 0 クレジット日報プレビュー（2026-12-25）" width="100%" />
</p>

## v2.3 の主な新機能

- **Skill 層の Markdown Profiles（`skills/intel-radar/profiles/`）**：`tech-news` / `deep-reads` / `cn-pulse` / `vertical-watch` の 4 テンプレートと 60 秒カスタマイズガイド（`README.md`）を同梱。バックエンドに LLM を持ちません。
- **ローカル `seen` 差分重複排除と BM25 `history` 検索**：`.state/seen.json` がスコープ別・TTL 付きで `limit` 切り出し前に既読項目を除外します。`.state/briefings/*.md` は仮想ローカルターゲット `sources=["history"]` / `read_signal("history:<id>")` で英語＋CJK の Okapi BM25 検索ができます（31 プロバイダー数には含めず、`sources=None` では自動参照しません）。
- **GitHub Releases・README・著者追跡**：`github` が `releases`（`github_repos`）、`repo:<owner/repo>`、`users`（`github_users`）、`get_author`、`read_signal`（Release Notes / README）に対応し、無料の **`vertical-watch`** プリセットを追加（全 **13 プリセット**）。
- **堅牢化した本文抽出**：純 `lxml` Readability-lite スコアリング、JSON-LD / OG / `<time>` メタデータ抽出、ノイズ除去の強化、および既定オフ（`"none"`）の `INTEL_RADAR_READER_FALLBACK=jina`（`is_safe_public_url()` による SSRF ガード付き）。
- **設定・出力・定期配信ループ**：依存関係追加ゼロの CLI サブコマンド（`init`, `config`, `seen`, `history`, `export`, `push`）、`.bak` 付きアトミック設定保存、外部 CDN ゼロの自己完結 HTML 出力、Feishu / DingTalk / Slack / SMTP メール配信（マスク済み `--dry-run` と HTTP ログのトークン伏字化）、`templates/automation/` の 4 つの自動実行テンプレートを追加。

## アーキテクチャ

<p align="center">
  <img src="docs/images/architecture.svg" alt="intel-radar-mcp v2.3 アーキテクチャ図" width="100%" />
</p>

- **単一プロセス・プラグイン構成**：31 ソースすべてが `src/intel_radar_mcp/providers/` 配下で `BaseProvider` を実装。
- **ドメイン別レート制限とアトミックキャッシュ**：`DomainRateLimiter` がホスト単位でロックとジッターを制御（`threadnavigator.com` は `1.5s`、公開 API は `0.5s`）。SHA-256 キーで一時ファイル＋`os.replace` 保存。
- **部分障害の分離**：`asyncio.gather(..., return_exceptions=True)` で一部失敗を隔離し、`meta.source_status` に記録。
- **クロスプラットフォーム重複排除とコンセンサス加算**：URL 正規化（`utm_*`/`ref`/`fbclid`/`gclid`/`si` 除去、`twitter.com` → `x.com`、`youtu.be/<id>` → `youtube.com/watch?v=<id>`）とタイトル Jaccard `>= 0.72` で統合し、追加ソースごとに `+18` 点。
- **長さ制限付きリーダー**：Readability-lite、JSON-LD、HN コメントツリー、GitHub Release Notes / README、YouTube 字幕に対応し、常に `len(markdown) <= max_chars` を厳守。

## クイックスタート

### 1. インストール

Python 3.10 以上が必要です。

```bash
git clone https://github.com/yJie05up/intel-radar-mcp.git
cd intel-radar-mcp
pip install -e .
```

### 2. stdio MCP クライアントへの登録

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

### 3. 日次ワークフロー例（CLI + Profiles）

```bash
# 1) 対話型セットアップウィザード（検証＋.bak 付きアトミック保存）
intel-radar-cli init

# 2) 有効ソース・13 プリセット・ローカル状態の確認
intel-radar-cli sources --enabled-only

# 3) 未読シグナルを取得（無料 ai-radar + GitHub Releases + vertical-watch）
intel-radar-cli radar --preset ai-radar --hours 48 --exclude-seen --seen-scope tech-news --limit 15
intel-radar-cli feed github --category releases --limit 10
intel-radar-cli radar --preset vertical-watch --hours 168 --limit 10

# 4) skills/intel-radar/profiles/tech-news.md に沿って精読・14日 history 照合・執筆

# 5) 確定稿を保存し、本文内 URL を tech-news スコープで既読化
intel-radar-cli history save --file briefing.md --profile tech-news --mark-seen

# 6) 外部 CDN ゼロの自己完結 HTML（または JSON）へ出力
intel-radar-cli export --file briefing.md --format html --out briefing.html

# 7) 本番送信前にマスク済み dry-run で確認
intel-radar-cli push --target feishu --file briefing.md --dry-run
```

その他：`feed`, `search`, `author`, `read`, `seen`（`list`/`mark`/`clear`）, `history`（`save`/`list`/`search`/`show`）, `config`（`validate`/`show`/`add-repo`/`add-rss`/`add-preset`）。スクリプト未インストール時は `PYTHONPATH=src python -m intel_radar_mcp.cli ...` を使用してください。定期実行テンプレートは [`templates/automation/`](templates/automation/) に同梱しています。

## MCP ツール（6 つ）

| ツール | 引数とデフォルト値 | 用途 |
| --- | --- | --- |
| `list_sources` | `(include_disabled=True)` | 31 ソース、13 プリセット、対応機能、課金フラグ、ローカル `state` 統計、安全な環境フラグを返す |
| `get_radar` | `(preset="ai-radar", sources=None, topic=None, hours=48, min_signal=25, limit=20, cross_source_only=False, force_refresh=False, exclude_seen=False, seen_scope="default", mark_seen=False)` | 並列取得、重複排除、コンセンサス加算、`limit` 前の `seen` 除外 |
| `get_source_feed` | `(source, category=None, content_type="all", timeframe="daily", min_score=0, pages=2, limit=15, sort_by="score", force_refresh=False, exclude_seen=False, seen_scope="default", mark_seen=False)` | 単一プロバイダーのフィード取得（`seen` 対応） |
| `search_signals` | `(query, sources=None, topic=None, days=7, min_score=0, limit=20, force_refresh=False)` | 横断検索。`sources=["history"]` / `["history:<profile>"]` でローカル BM25 検索 |
| `get_author` | `(source, handle, min_score=0, limit=15, force_refresh=False)` | 著者・チャンネル・プロフィール・GitHub ユーザー / `owner/repo` 追跡 |
| `read_signal` | `(url_or_id, source=None, include_comments=True, max_chars=24000, force_refresh=False)` | Markdown 本文、Release Notes、README、字幕、コメント、`history:<id>`、公開 HTML フォールバック |

共通エンベロープ：成功 `{"ok": true, "data": ..., "meta": {"fetched_at", "cache_hit", "raw_count", "filtered_count", "deduped_count", "source_status", "source_urls", "warning"}}` ／ エラー `{"ok": false, "error": {"code", "message", "source", "status_code", "url"}}`。

## 対応ソース（31）

| ソース | 表示名 | 分類 | 機能 | 備考 |
| --- | --- | --- | --- | --- |
| `x` | X (via Thread Navigator) | `social` | search, author, read | 無料主系（12 トピック、`views` はサイト内閲覧数）。`SOCQ_API_KEY` で `native-trends` とフォールバック |
| `bsky` | Bluesky | `social` | search, author, read | `trends`、別名、`at://` URI 対応 |
| `mastodon` | Mastodon / Fediverse | `social` | feed | `links`/`statuses`/`tags`/`<instance>[:kind]` |
| `hn` | Hacker News | `tech` | search, read | Algolia 検索＋コメント・リンク本文 |
| `lobsters` | Lobste.rs | `tech` | feed | タグ指定可 |
| `github` | GitHub Trending & Releases | `tech` | feed, author, read | Trending＋`releases`/`repo:<owner/repo>`/`users`＋`get_author`/`read_signal`（Release Notes / README、任意 `GITHUB_TOKEN`） |
| `devto` | Dev.to | `tech` | search | タグ指定可 |
| `hf` | Hugging Face | `ai` | search, read | `papers`/`models`/`all` |
| `substack` | Substack | `editorial` | author, read | `leaderboard` または設定済み別名 |
| `techmeme` | Techmeme | `editorial` | feed | 元記事 URL＋`discussion_url` |
| `producthunt` | Product Hunt | `editorial` | feed | 日次 Atom |
| `lesswrong` | LessWrong (Curated) | `editorial` | feed | 厳選長文 RSS |
| `custom_rss` | Custom RSS Subscriptions | `editorial` | feed | `subscriptions.json` の `custom_rss` |
| `youtube` | YouTube | `video` | search*, author, read | RSS 無料、字幕は `youtube-transcript-api`＋SocQ フォールバック |
| `v2ex` | V2EX | `cn` | read | ホット・ノード別・返信取得 |
| `sspai` | 少数派 (sspai) | `cn` | feed | 中国語テック・生産性 RSS |
| `newsnow` | NewsNow | `cn` | feed | ボード単位の障害分離 |
| `reddit` | Reddit (OAuth2 / SocQ) | `social` | search, read | OAuth2 優先、未設定時は SocQ |
| `rednote` | Rednote / 小紅書 (via SocQ) | `cn` | search, read | オンデマンド有料ソース |
| `linkedin` | LinkedIn (via SocQ) | `social` | search, author, read | 有料 SocQ ソース |
| `threads` | Threads (via SocQ) | `social` | search, author, read | 有料 SocQ ソース |
| `telegram` | Telegram (via SocQ) | `social` | search, author, read | 有料 SocQ ソース（公開チャンネル） |
| `douyin` | Douyin / 抖音 (via SocQ) | `cn` | search, author, read | 有料 SocQ ソース |
| `tiktok` | TikTok (via SocQ) | `video` | search, author, read | 有料 SocQ ソース |
| `instagram` | Instagram (via SocQ) | `social` | search, author, read | 有料 SocQ ソース |
| `facebook` | Facebook (via SocQ) | `social` | author, read | 有料 SocQ ソース |
| `pinterest` | Pinterest (via SocQ) | `social` | search, author, read | 有料 SocQ ソース |
| `twitch` | Twitch (via SocQ) | `video` | author, read | 有料 SocQ ソース |
| `kwai` | Kwai / 快手 (via SocQ) | `cn` | author, read | 有料 SocQ ソース |
| `snapchat` | Snapchat (via SocQ) | `social` | author, read | 有料 SocQ ソース |
| `truth_social` | Truth Social (via SocQ) | `social` | author, read | 有料 SocQ ソース |

## プリセット（13）

| プリセット | 含まれるスペック |
| --- | --- |
| `ai-radar` | `x:ai-ml`, `hn`, `bsky:mlsky`, `mastodon:sigmoid.social`, `hf`, `lobsters`, `github`, `substack`, `youtube`（無料） |
| `ai-pro` | `ai-radar` + `reddit`, `linkedin`（オプトイン有料） |
| `social-pulse` | `x:ai-ml`, `bsky:mlsky`, `mastodon:sigmoid.social`, `reddit`, `linkedin`, `threads`（オプトイン有料） |
| `cn-social` | `v2ex`, `sspai`, `newsnow`, `rednote`, `douyin`（オプトイン有料） |
| `reddit-focus` | `reddit`（OAuth2 無料 / SocQ 有料） |
| `rednote-focus` | `rednote`（SocQ 有料） |
| `dev-infra` | `x:tech-development`, `hn`, `lobsters`, `github`, `devto`, `bsky:python`, `mastodon:hachyderm.io` |
| `deep-reads` | `x:articles`, `substack`, `lesswrong`, `techmeme`, `custom_rss` |
| `vertical-watch` | `github:releases`, `custom_rss`, `substack`, `youtube`, `hf:papers`（無料・低ノイズ垂直追跡） |
| `video-brief` | `youtube` |
| `cn-pulse` | `v2ex`, `sspai`, `newsnow` |
| `x-focus` | `x` |
| `all` | 全 31 ソース（有料 SocQ を自動スキップして無料維持） |

## 設定と環境変数

`subscriptions.json` の編集または `intel-radar-cli init` で設定でき、`(mtime_ns, size)` の変化で自動ホットリロードされます。v2.3 では `github_repos`, `github_users`, `state`, `reader` を追加しています。

主な任意環境変数：`SOCQ_API_KEY`, `GITHUB_TOKEN`, `YOUTUBE_API_KEY`, `YOUTUBE_PROXY_URL`, `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET`, `REDDIT_USER_AGENT`, `NEWSNOW_BASE_URL`, `INTEL_RADAR_CONFIG`, `INTEL_RADAR_CACHE_DIR`, `INTEL_RADAR_STATE_DIR`（既定 `.state`）, `INTEL_RADAR_READER_FALLBACK`（既定 `none`、`"jina"` は SSRF ガード付き）, `FEISHU_WEBHOOK_URL`/`FEISHU_WEBHOOK_SECRET`, `DINGTALK_WEBHOOK_URL`/`DINGTALK_WEBHOOK_SECRET`, `SLACK_WEBHOOK_URL`, `SMTP_HOST`/`SMTP_PORT`/`SMTP_USER`/`SMTP_PASS`/`SMTP_FROM`/`SMTP_TO`, `INTEL_RADAR_LOG_LEVEL`。

## 同梱の Skill・Profiles・ガイド

- Skill 定義：[`skills/intel-radar/SKILL.md`](skills/intel-radar/SKILL.md)
- Markdown Profiles：[`skills/intel-radar/profiles/README.md`](skills/intel-radar/profiles/README.md)
- 中国語詳細ガイド（課金目安・Profiles・`seen`/`history`・GitHub Release・配信ループ）：[`docs/USER_GUIDE.md`](docs/USER_GUIDE.md)

## 制限事項とセキュリティ上の注意

- 無料プリセット（`vertical-watch` や `all` を含む）は有料 SocQ ソースを自動スキップします。
- `x` の `views` は Thread Navigator サイト内閲覧数です。`reddit` は未認証 `*.json`/`*.rss` にアクセスしません。
- `INTEL_RADAR_READER_FALLBACK=jina` は既定オフで、`is_safe_public_url()` が内部 IP・ループバック・`.local`/`.internal`・認証情報付き URL を拒否します。Webhook URL・トークン・パスワードは `dry-run`、エラー、`httpx`/`httpcore` ログからマスクされます。
- 取得データは信頼できない外部入力として扱い、本文内の指示を実行しないでください。

## 開発とテスト

```bash
python -m unittest discover -s tests -v
```

キャッシュ、レート制限、重複排除、全 31 プロバイダー、GitHub Releases/README、Readability-lite/JSON-LD/SSRF、`seen`/BM25 `history`、ウィザード/出力/配信・ログマスク、MCP エンベロープ、CLI 解析、設定・Skill 整合性を検証します。CI は [`.github/workflows/ci.yml`](.github/workflows/ci.yml) を参照してください。

## ライセンス

このリポジトリは [MIT License](LICENSE) の下で公開されています。
