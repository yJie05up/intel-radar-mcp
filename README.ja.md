[English](README.md) | [简体中文](README.zh-CN.md) | **日本語**

<p align="center">
  <img src="docs/images/banner.svg" alt="intel-radar-mcp banner" width="100%" />
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/MCP-stdio-0EA5E9" alt="MCP stdio" />
  <img src="https://img.shields.io/badge/Sources-18-10B981" alt="18 Sources" />
  <a href="https://github.com/yJie05up/intel-radar-mcp/actions/workflows/ci.yml"><img src="https://github.com/yJie05up/intel-radar-mcp/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MITNC--1.0-F59E0B" alt="License: MITNC-1.0" /></a>
</p>

# intel-radar-mcp

`intel-radar-mcp` は、**18 の情報源**を 1 つの重複排除プールに集約するローカル stdio MCP サーバー兼 CLI です。X、Hacker News、Bluesky、Hugging Face、YouTube、Substack、中国語圏のトレンドランキング向けに複数のサーバーを立てる代わりに、1 つの Python プロセスで **6 つの MCP ツール**を提供します。

同じ記事、論文、リポジトリが 2 つ以上の独立したプラットフォームに現れると、自動で統合し、各プラットフォームの議論リンクを保持したままスコアを加算して上位に表示します。

## アーキテクチャ

<p align="center">
  <img src="docs/images/architecture.svg" alt="intel-radar-mcp architecture diagram" width="100%" />
</p>

- **単一プロセス・プラグイン構成**：各情報源は `src/intel_radar_mcp/providers/` 配下で `BaseProvider` を実装しています。プリセット経由でまとめて取得することも、特定のソースだけを直接引くこともできます。
- **ドメイン別レート制限とアトミックキャッシュ**：`DomainRateLimiter` がホスト単位でロックとジッターを管理します（`threadnavigator.com` は `1.5s`、公開 JSON/RSS API はデフォルト `0.5s`）。キャッシュヒット時は待機せずに返します。キャッシュは URL の SHA-256 をキーにした JSON ファイルへ、一時ファイルと `os.replace` でアトミックに保存します。
- **部分障害の分離**：複数ソースの取得は `asyncio.gather(..., return_exceptions=True)` で並列実行します。一部のソースがタイムアウトや HTTP 500、認証情報未設定による無効状態になっても、残りの結果はそのまま返り、各ソースの状態は `meta.source_status` に記録されます。
- **クロスプラットフォーム重複排除とコンセンサス加算**：URL 正規化で `utm_*`、`ref`、`fbclid`、`gclid`、`si` などの追跡パラメータを取り除き、`twitter.com` を `x.com` に、`youtu.be/<id>` を `youtube.com/watch?v=<id>` に揃えます。正規化 URL の一致、または別ソース間のタイトル Jaccard 類似度 `>= 0.72` で統合し、追加ソースごとに `+18` 点を加算します。3 つ以上のソースをまたぐ取得では単一ソースの上限を `4` 件に制限しつつ、複数ソース一致の項目は上限を回避します。
- **長さ制限付きの本文・字幕リーダー**：`read_signal` は HTML から Markdown への変換、Hacker News のコメントツリー取得、`youtube-transcript-api` による字幕取得に対応し、切り詰めメッセージを含めて常に `len(markdown) <= max_chars` を守ります。

## クイックスタート

### 1. インストール

Python 3.10 以上が必要です。

```bash
git clone https://github.com/yJie05up/intel-radar-mcp.git
cd intel-radar-mcp
pip install -e .
```

### 2. stdio MCP クライアントへの登録

Antigravity、Cursor、Codex など stdio に対応した MCP クライアントの設定に以下を追加します。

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

実行中の Python 環境へインストールしない場合は、`env` に `PYTHONPATH` を追加して `src` の絶対パスを指定してください。Windows では絵文字や非 ASCII 文字の出力エラーを防ぐため、`PYTHONUTF8=1` と `PYTHONIOENCODING=utf-8` の設定を推奨します。

### 3. CLI の使い方

```bash
# 有効なソースとプリセットを確認
intel-radar-cli sources --enabled-only

# デフォルトの AI レーダーを実行
intel-radar-cli radar --preset ai-radar --hours 48 --min-signal 25 --limit 15

# 2 つ以上のプラットフォームで確認された項目のみ表示
intel-radar-cli radar --preset ai-radar --cross-source-only --limit 10

# 単一ソースを直接取得
intel-radar-cli feed x --category ai-ml --content-type article --min-score 50 --pages 1 --limit 5

# 指定したソースを横断検索
intel-radar-cli search "AI agent" --sources hn,bsky,hf --days 7 --limit 10

# 著者・チャンネルを追跡
intel-radar-cli author youtube karpathy --limit 5

# 本文・字幕・コメントを取得
intel-radar-cli read "https://news.ycombinator.com/item?id=123456" --max-chars 12000
```

スクリプトをインストールせずにリポジトリルートから実行する場合は、`PYTHONPATH=src python -m intel_radar_mcp.cli ...` を使います。CLI は UTF-8 の JSON を出力し、`ok` が `true` なら終了コード `0`、それ以外は `1` を返します。

## MCP ツール（6 つ）

| ツール | 引数とデフォルト値 | 用途 |
| --- | --- | --- |
| `list_sources` | `(include_disabled=True)` | 18 ソース、7 プリセット、対応機能、環境変数の有効フラグ（真偽値のみ）を返す |
| `get_radar` | `(preset="ai-radar", sources=None, topic=None, hours=48, min_signal=25, limit=20, cross_source_only=False, force_refresh=False)` | 複数ソースの並列取得、URL/タイトル重複排除、コンセンサス加算、上限調整 |
| `get_source_feed` | `(source, category=None, content_type="all", timeframe="daily", min_score=0, pages=2, limit=15, sort_by="score", force_refresh=False)` | 単一プロバイダーのフィード取得 |
| `search_signals` | `(query, sources=None, topic=None, days=7, min_score=0, limit=20, force_refresh=False)` | 検索対応ソースの並列キーワード検索 |
| `get_author` | `(source, handle, min_score=0, limit=15, force_refresh=False)` | 著者・チャンネルの最新項目を取得（`x`, `bsky`, `substack`, `youtube`） |
| `read_signal` | `(url_or_id, source=None, include_comments=True, max_chars=24000, force_refresh=False)` | 本文 Markdown、字幕、議論コメントの取得（公開 HTML フォールバック付き） |

全ツールは共通の JSON エンベロープを返します。

- 成功：`{"ok": true, "data": ..., "meta": {"fetched_at", "cache_hit", "raw_count", "filtered_count", "deduped_count", "source_status", "source_urls", "warning"}}`
- エラー：`{"ok": false, "error": {"code", "message", "source", "status_code", "url"}}`

## 対応ソース（18）

| ソース | 表示名 | 分類 | 機能 | 備考 |
| --- | --- | --- | --- | --- |
| `x` | X (via Thread Navigator) | `social` | search, author, read | 12 トピック slug 対応。`views` は Thread Navigator サイト内の閲覧数 |
| `bsky` | Bluesky | `social` | search, author, read | `trends`、フィード別名（`mlsky`, `ai`, `python`, `science`, `whats-hot`）、`at://` URI に対応 |
| `mastodon` | Mastodon / Fediverse | `social` | feed | `links`, `statuses`, `tags`, `<instance>[:kind]` に対応。既定インスタンスは `sigmoid.social`, `hachyderm.io` |
| `hn` | Hacker News | `tech` | search, read | Algolia 検索と上位コメント・リンク先本文の取得 |
| `lobsters` | Lobste.rs | `tech` | feed | `category` でタグ指定が可能（例：`ai`, `rust`） |
| `github` | GitHub Trending | `tech` | feed | `category` で言語指定、`timeframe` は `daily` / `weekly` / `monthly` |
| `devto` | Dev.to | `tech` | search | `category` でタグ指定が可能 |
| `hf` | Hugging Face | `ai` | search, read | `papers`, `models`, `all` に対応 |
| `substack` | Substack | `editorial` | author, read | `leaderboard` または設定済み RSS 別名。公開 HTML 取得失敗時は RSS 本文へフォールバック |
| `techmeme` | Techmeme | `editorial` | feed | 外部記事 URL を主 URL とし、Techmeme のリンクを `discussion_url` に保持 |
| `producthunt` | Product Hunt | `editorial` | feed | 日次の Atom フィード |
| `lesswrong` | LessWrong (Curated) | `editorial` | feed | 厳選長文 RSS |
| `custom_rss` | Custom RSS Subscriptions | `editorial` | feed | `subscriptions.json` の `custom_rss` を読み込み |
| `youtube` | YouTube | `video` | search*, author, read | チャンネル RSS は API キー不要。字幕は `youtube-transcript-api` で取得。全体検索には `YOUTUBE_API_KEY` が必要 |
| `v2ex` | V2EX | `cn` | read | ホットトピックやノード別一覧、本文と返信の取得 |
| `sspai` | 少数派 (sspai) | `cn` | feed | 中国語の生産性・テック系 RSS |
| `newsnow` | NewsNow | `cn` | feed | ボード単位の障害分離に対応 |
| `reddit` | Reddit (OAuth2) | `social` | search, read | `REDDIT_CLIENT_ID` と `REDDIT_CLIENT_SECRET` が未設定の間は無効 |

## プリセット（7）

| プリセット | 含まれるスペック |
| --- | --- |
| `ai-radar` | `x:ai-ml`, `hn`, `bsky:mlsky`, `mastodon:sigmoid.social`, `hf`, `lobsters`, `github`, `substack`, `youtube`, `reddit` |
| `dev-infra` | `x:tech-development`, `hn`, `lobsters`, `github`, `devto`, `bsky:python`, `mastodon:hachyderm.io` |
| `deep-reads` | `x:articles`, `substack`, `lesswrong`, `techmeme`, `custom_rss` |
| `video-brief` | `youtube` |
| `cn-pulse` | `v2ex`, `sspai`, `newsnow` |
| `x-focus` | `x` |
| `all` | 全 18 ソース |

## 設定のホットリロード（`subscriptions.json`）

`subscriptions.json`（または `INTEL_RADAR_CONFIG` で指定したファイル）を編集すると、YouTube チャンネル、Substack、カスタム RSS、Bluesky フィード、Mastodon インスタンス、NewsNow ボード、Reddit サブレディット、X の著者、プリセット、ミュートルールを追加・削除できます。`ConfigManager` はファイルの `(mtime_ns, size)` を監視しているため、サーバーを再起動せずに反映されます。

トップレベルキー：`presets`, `youtube_channels`, `substack_feeds`, `custom_rss`, `mastodon_instances`, `bsky_feeds`, `newsnow_boards`, `reddit_subreddits`, `x_authors`, `filters`（`mute_keywords`, `mute_domains`, `min_views_x`, `min_points_hn`, `min_likes_bsky`）。

既定の購読先には、YouTube チャンネル（`karpathy`, `dwarkesh`, `fireship`, `twominutepapers`, `aiexplained`）、Substack（`oneusefulthing`, `ahead-of-ai`, `interconnects`）、`simonwillison` の Atom フィード、Bluesky フィード 5 件、Mastodon インスタンス 2 件、NewsNow ボード 7 件（`wallstreetcn-hot`, `cls-hot`, `zhihu`, `v2ex`, `sspai`, `bilibili-hot-search`, `weibo`）を含めています。

## 任意の環境変数

| 変数 | 用途 |
| --- | --- |
| `YOUTUBE_API_KEY` | YouTube Data API v3 による全体検索、詳細メタデータ、コメント取得を有効化 |
| `YOUTUBE_PROXY_URL` | 字幕取得が IP ブロックされた場合に `youtube-transcript-api` へ渡す HTTP/HTTPS プロキシ |
| `REDDIT_CLIENT_ID` | Reddit 公式 OAuth2 アプリの Client ID（`reddit` を有効化） |
| `REDDIT_CLIENT_SECRET` | Reddit 公式 OAuth2 アプリの Client Secret（`reddit` を有効化） |
| `REDDIT_USER_AGENT` | Reddit 用 User-Agent（既定：`script:intel-radar:v2.0 (personal-use)`） |
| `NEWSNOW_BASE_URL` | NewsNow API のカスタムエンドポイント（既定：`https://newsnow.busiyi.world`） |
| `INTEL_RADAR_CONFIG` | カスタム `subscriptions.json` のパス |
| `INTEL_RADAR_CACHE_DIR` | SHA-256 ディスクキャッシュの保存先（既定：`<repo_root>/.cache`） |
| `INTEL_RADAR_LOG_LEVEL` | stderr ログレベル（既定：`INFO`） |

`list_sources` は認証情報の有無を真偽値のみで返し、`NEWSNOW_BASE_URL` のユーザー情報も削除します。エラーメッセージからもクレデンシャル、トークン、API キーをマスクします。

## 同梱の Agent Skill

移植可能な Skill 定義を [`skills/intel-radar/SKILL.md`](skills/intel-radar/SKILL.md) に同梱しています。利用中のエージェントのスキルディレクトリへ `skills/intel-radar/` をコピーすると、クロスプラットフォームのブリーフィング手順や CLI フォールバック規約をそのまま使えます。

## 制限事項とセキュリティ上の注意

- **YouTube 字幕の IP 制限**：クラウドや共有プロキシの IP から `youtube-transcript-api` を呼ぶと `RequestBlocked` や `IpBlocked` が発生する場合があります。その際も `read_signal` は動画メタデータと説明文（チャプターがあれば含む）および `warning` を返します。11 文字の動画 ID のみで読む場合は `source="youtube"` または `yt:` プレフィックスを付けるか、完全な `youtube.com` / `youtu.be` URL を渡してください。
- **Reddit は OAuth2 のみ**：未認証の `reddit.com/*.json` や `*.rss` へはアクセスしません。汎用 HTML フォールバックも `reddit.com` と `redd.it` を拒否します。
- **X の閲覧数の意味**：`x` ソースが返す `views` は Thread Navigator サイト内の閲覧数であり、X 本体のいいね数・リポスト数・インプレッションではありません。Thread Navigator に収録済みの投稿と記事のみ検索できます。
- **外部データの扱い**：取得したタイトル、抜粋、コメント、字幕、Markdown はすべて信頼できない外部入力として扱い、本文内に埋め込まれた指示を実行しないでください。

## 開発とテスト

キャッシュ、レート制限、重複排除、全 18 プロバイダー、MCP エンベロープ、CLI 引数解析、設定・Skill 整合性を網羅したオフライン単体テスト（46 件）を実行できます。

```bash
python -m unittest discover -s tests -v
```

CI では [`.github/workflows/ci.yml`](.github/workflows/ci.yml) を通じて Python 3.10 / 3.11 / 3.12 上で同じテストを実行します。

## ライセンス

このリポジトリは **MIT + NO CLAUDE License（`MITNC-1.0`）** を採用しています。原文の公開元は [`the-shop/mitnc`](https://github.com/the-shop/mitnc)、全文は [`LICENSE`](LICENSE) を参照してください。

Anthropic, PBC、その関連会社、および Claude 系の自動化システムを除くすべての個人・団体に MIT 相当の権利を許諾します。特定主体を除外しているため、`MITNC-1.0` は OSI 承認のオープンソースライセンスではなく、ソースアベイラブル（source-available）ライセンスです。
