"""Hot-reloading subscription configuration and safe environment status."""

from __future__ import annotations

import copy
import json
import logging
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger(__name__)

_DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_NEWSNOW_URL = "https://newsnow.busiyi.world"

DEFAULT_SUBSCRIPTIONS: dict[str, Any] = {
    "presets": {
        "ai-radar": [
            "x:ai-ml",
            "hn",
            "bsky:mlsky",
            "mastodon:sigmoid.social",
            "hf",
            "lobsters",
            "github",
            "substack",
            "youtube",
        ],
        "ai-pro": [
            "x:ai-ml",
            "hn",
            "bsky:mlsky",
            "mastodon:sigmoid.social",
            "hf",
            "lobsters",
            "github",
            "substack",
            "youtube",
            "reddit",
            "linkedin",
        ],
        "social-pulse": [
            "x:ai-ml",
            "bsky:mlsky",
            "mastodon:sigmoid.social",
            "reddit",
            "linkedin",
            "threads",
        ],
        "cn-social": [
            "v2ex",
            "sspai",
            "newsnow",
            "rednote",
            "douyin",
        ],
        "reddit-focus": [
            "reddit",
        ],
        "rednote-focus": [
            "rednote",
        ],
        "dev-infra": [
            "x:tech-development",
            "hn",
            "lobsters",
            "github",
            "devto",
            "bsky:python",
            "mastodon:hachyderm.io",
        ],
        "deep-reads": [
            "x:articles",
            "substack",
            "lesswrong",
            "techmeme",
            "custom_rss",
        ],
        "video-brief": [
            "youtube",
        ],
        "cn-pulse": [
            "v2ex",
            "sspai",
            "newsnow",
        ],
        "x-focus": [
            "x",
        ],
        "vertical-watch": [
            "github:releases",
            "custom_rss",
            "substack",
            "youtube",
            "hf:papers",
        ],
        "all": [
            "x",
            "bsky",
            "mastodon",
            "hn",
            "lobsters",
            "github",
            "devto",
            "hf",
            "substack",
            "techmeme",
            "producthunt",
            "lesswrong",
            "youtube",
            "v2ex",
            "sspai",
            "newsnow",
            "custom_rss",
            "reddit",
            "rednote",
            "linkedin",
            "threads",
            "telegram",
            "douyin",
            "tiktok",
            "instagram",
            "facebook",
            "pinterest",
            "twitch",
            "kwai",
            "snapchat",
            "truth_social",
        ],
    },
    "youtube_channels": {
        "karpathy": {
            "channel_id": "UCXUPKJO5MZQN11PqgIvyuvQ",
            "name": "Andrej Karpathy",
        },
        "dwarkesh": {
            "channel_id": "UCXl4i9dYBrFOabk0xGmbkRA",
            "name": "Dwarkesh Patel",
        },
        "fireship": {
            "channel_id": "UCsBjURrPoezykLs9EqgamOA",
            "name": "Fireship",
        },
        "twominutepapers": {
            "channel_id": "UCbfYPyITQ-7l4upoX8nvctg",
            "name": "Two Minute Papers",
        },
        "aiexplained": {
            "channel_id": "UCNJ1Ymd5yFuUPtn21xtRbbw",
            "name": "AI Explained",
        },
    },
    "substack_feeds": {
        "oneusefulthing": {
            "url": "https://www.oneusefulthing.org/feed",
            "name": "One Useful Thing (Ethan Mollick)",
        },
        "ahead-of-ai": {
            "url": "https://magazine.sebastianraschka.com/feed",
            "name": "Ahead of AI (Sebastian Raschka)",
        },
        "interconnects": {
            "url": "https://www.interconnects.ai/feed",
            "name": "Interconnects (Nathan Lambert)",
        },
    },
    "custom_rss": {
        "simonwillison": {
            "url": "https://simonwillison.net/atom/everything/",
            "name": "Simon Willison's Weblog",
        },
    },
    "mastodon_instances": [
        "sigmoid.social",
        "hachyderm.io",
    ],
    "bsky_feeds": [
        {
            "alias": "mlsky",
            "uri": "at://did:plc:rwkarouaeku2g6qkvqkirwa5/app.bsky.feed.generator/MLSky",
        },
        {
            "alias": "ai",
            "uri": "at://did:plc:ugbenc43qu4v3hemephm2cry/app.bsky.feed.generator/aaamqhwmov3y4",
        },
        {
            "alias": "python",
            "uri": "at://did:plc:te235k5t6h4hp3awy5tuajxx/app.bsky.feed.generator/aaajf4zkrdcte",
        },
        {
            "alias": "science",
            "uri": "at://did:plc:jfhpnnst6flqway4eaeqzj2a/app.bsky.feed.generator/for-science",
        },
        {
            "alias": "whats-hot",
            "uri": "at://did:plc:z72i7hdynmk6r22z27h6tvur/app.bsky.feed.generator/whats-hot",
        },
    ],
    "newsnow_boards": [
        "wallstreetcn-hot",
        "cls-hot",
        "zhihu",
        "v2ex",
        "sspai",
        "bilibili-hot-search",
        "weibo",
    ],
    "reddit_subreddits": [
        "LocalLLaMA",
        "ClaudeAI",
        "MachineLearning",
    ],
    "x_authors": [
        "eladgil",
        "karpathy",
        "sama",
        "claudeai",
    ],
    "linkedin_profiles": [],
    "threads_users": [],
    "telegram_channels": [
        "https://t.me/durov",
    ],
    "douyin_users": [],
    "facebook_pages": [
        "https://www.facebook.com/Meta",
    ],
    "github_repos": [
        "modelcontextprotocol/python-sdk",
        "vllm-project/vllm",
        "ollama/ollama",
    ],
    "github_users": [
        "karpathy",
        "simonw",
    ],
    "filters": {
        "mute_keywords": [],
        "mute_domains": [],
        "min_views_x": 50,
        "min_points_hn": 80,
        "min_likes_bsky": 30,
    },
    "socq": {
        "max_results_per_call": 20,
        "feed_ttl_sec": 7200,
        "search_ttl_sec": 3600,
        "detail_ttl_sec": 86400,
    },
    "state": {
        "seen_ttl_days": 30,
        "history_default_days": 30,
    },
    "reader": {
        "fallback": "none",
    },
}


def _strip_url_credentials(raw_url: str) -> str:
    """Return URL without embedded userinfo (username/password)."""
    try:
        parts = urlsplit(raw_url.strip())
        port = parts.port
    except ValueError:
        return _DEFAULT_NEWSNOW_URL
    if not parts.scheme or not parts.hostname:
        return _DEFAULT_NEWSNOW_URL
    host = parts.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port is not None else host
    return urlunsplit((parts.scheme.lower(), netloc, parts.path.rstrip("/"), "", ""))


class ConfigManager:
    """Loads subscriptions.json with automatic mtime-based hot reload."""

    def __init__(self, config_path: Path | None = None) -> None:
        if config_path is not None:
            self.config_path = Path(config_path)
        else:
            env_path = os.environ.get("INTEL_RADAR_CONFIG", "").strip()
            self.config_path = (
                Path(env_path).expanduser()
                if env_path
                else _DEFAULT_REPO_ROOT / "subscriptions.json"
            )
        self._mtime_ns: int | None = None
        self._file_size: int | None = None
        self._data: dict[str, Any] = copy.deepcopy(DEFAULT_SUBSCRIPTIONS)
        self._reload_if_needed()

    def _merge_defaults(self, loaded: dict[str, Any]) -> dict[str, Any]:
        merged = copy.deepcopy(DEFAULT_SUBSCRIPTIONS)
        for key, value in loaded.items():
            if key in ("presets", "filters", "socq", "state", "reader") and isinstance(value, dict):
                base_section = merged.get(key, {})
                if isinstance(base_section, dict):
                    combined = copy.deepcopy(base_section)
                    combined.update(copy.deepcopy(value))
                    merged[key] = combined
                else:
                    merged[key] = copy.deepcopy(value)
            else:
                merged[key] = copy.deepcopy(value)
        return merged

    def _reload_if_needed(self) -> None:
        try:
            st = self.config_path.stat()
        except OSError:
            if self._mtime_ns is not None or self._file_size is not None:
                logger.warning(
                    "Config file %s unavailable; falling back to defaults.",
                    self.config_path,
                )
            self._mtime_ns = None
            self._file_size = None
            self._data = copy.deepcopy(DEFAULT_SUBSCRIPTIONS)
            return

        if st.st_mtime_ns == self._mtime_ns and st.st_size == self._file_size:
            return

        self._mtime_ns = st.st_mtime_ns
        self._file_size = st.st_size
        try:
            raw = self.config_path.read_text(encoding="utf-8-sig")
            parsed = json.loads(raw)
        except (OSError, ValueError) as exc:
            logger.warning(
                "Failed to load config %s (%s); falling back to defaults.",
                self.config_path,
                exc,
            )
            self._data = copy.deepcopy(DEFAULT_SUBSCRIPTIONS)
            return

        if not isinstance(parsed, dict):
            logger.warning(
                "Config %s must be a JSON object; falling back to defaults.",
                self.config_path,
            )
            self._data = copy.deepcopy(DEFAULT_SUBSCRIPTIONS)
            return

        self._data = self._merge_defaults(parsed)

    def get(self) -> dict[str, Any]:
        """Return a deep copy of the current subscriptions configuration."""
        self._reload_if_needed()
        return copy.deepcopy(self._data)

    def env_status(self) -> dict[str, Any]:
        """Return safe booleans and non-secret endpoints/paths without leaking secrets."""
        reddit_id_set = bool(os.environ.get("REDDIT_CLIENT_ID", "").strip())
        reddit_secret_set = bool(os.environ.get("REDDIT_CLIENT_SECRET", "").strip())
        raw_newsnow = os.environ.get("NEWSNOW_BASE_URL", "").strip()
        newsnow_url = (
            _strip_url_credentials(raw_newsnow) if raw_newsnow else _DEFAULT_NEWSNOW_URL
        )
        raw_cache_dir = os.environ.get("INTEL_RADAR_CACHE_DIR", "").strip()
        cache_dir = (
            str(Path(raw_cache_dir).expanduser())
            if raw_cache_dir
            else str(_DEFAULT_REPO_ROOT / ".cache")
        )
        raw_state_dir = os.environ.get("INTEL_RADAR_STATE_DIR", "").strip()
        state_dir = (
            str(Path(raw_state_dir).expanduser())
            if raw_state_dir
            else str(_DEFAULT_REPO_ROOT / ".state")
        )
        cfg = self.get()
        reader_cfg = cfg.get("reader") if isinstance(cfg.get("reader"), dict) else {}
        raw_reader_fallback = (
            os.environ.get("INTEL_RADAR_READER_FALLBACK", "").strip()
            or str(reader_cfg.get("fallback") or "none").strip()
        ).lower()
        reader_fallback = "jina" if raw_reader_fallback == "jina" else "none"
        return {
            "youtube_api_key_set": bool(os.environ.get("YOUTUBE_API_KEY", "").strip()),
            "youtube_proxy_configured": bool(
                os.environ.get("YOUTUBE_PROXY_URL", "").strip()
            ),
            "reddit_client_id_set": reddit_id_set,
            "reddit_client_secret_set": reddit_secret_set,
            "reddit_oauth_configured": reddit_id_set and reddit_secret_set,
            "socq_api_key_set": bool(os.environ.get("SOCQ_API_KEY", "").strip()),
            "github_token_set": bool(os.environ.get("GITHUB_TOKEN", "").strip()),
            "reader_fallback": reader_fallback,
            "feishu_webhook_set": bool(os.environ.get("FEISHU_WEBHOOK_URL", "").strip()),
            "dingtalk_webhook_set": bool(os.environ.get("DINGTALK_WEBHOOK_URL", "").strip()),
            "slack_webhook_set": bool(os.environ.get("SLACK_WEBHOOK_URL", "").strip()),
            "smtp_configured": (
                bool(os.environ.get("SMTP_HOST", "").strip())
                and bool(os.environ.get("SMTP_FROM", "").strip())
                and bool(os.environ.get("SMTP_TO", "").strip())
            ),
            "newsnow_base_url": newsnow_url,
            "cache_dir": cache_dir,
            "state_dir": state_dir,
            "config_path": str(self.config_path),
            "config_exists": self.config_path.is_file(),
        }
