"""Subscription configuration validator, atomic writer, mutators, and interactive wizard."""

from __future__ import annotations

import copy
import json
import math
import os
import re
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .config import ConfigManager, DEFAULT_SUBSCRIPTIONS

_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_VALID_READER_FALLBACKS: frozenset[str] = frozenset({"none", "jina"})
_POSITIVE_SOCQ_KEYS: tuple[str, ...] = (
    "max_results_per_call",
    "feed_ttl_sec",
    "search_ttl_sec",
    "detail_ttl_sec",
)
_POSITIVE_STATE_KEYS: tuple[str, ...] = (
    "seen_ttl_days",
    "history_default_days",
)
_MUTE_LIST_KEYS: tuple[str, ...] = ("mute_keywords", "mute_domains")
_NUMERIC_MIN_FILTER_KEYS: tuple[str, ...] = (
    "min_views_x",
    "min_points_hn",
    "min_likes_bsky",
)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f\s]")


def _is_valid_http_url(raw: Any) -> bool:
    if not isinstance(raw, str):
        return False
    cleaned = raw.strip()
    if not cleaned or _CONTROL_CHAR_RE.search(cleaned):
        return False
    try:
        parts = urlsplit(cleaned)
        _ = parts.port
    except ValueError:
        return False
    return parts.scheme.lower() in {"http", "https"} and bool(parts.hostname)


def _is_valid_github_repo(raw: Any) -> bool:
    if not isinstance(raw, str):
        return False
    cleaned = raw.strip()
    if not _GITHUB_REPO_RE.match(cleaned):
        return False
    owner, name = cleaned.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        return False
    return True


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_non_negative_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value)) and float(value) >= 0.0


def validate_subscriptions(data: dict[str, Any]) -> tuple[bool, list[str]]:
    """Validate a subscriptions.json object and return ``(is_valid, errors)``."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return (False, ["Top-level configuration must be a JSON object."])

    # presets: dict[str, list[str]]
    if "presets" in data:
        presets = data["presets"]
        if not isinstance(presets, dict):
            errors.append("'presets' must be a JSON object mapping preset names to string lists.")
        else:
            for name, specs in presets.items():
                if not isinstance(name, str) or not name.strip():
                    errors.append(f"'presets' contains an invalid empty preset name: {name!r}.")
                    continue
                if not isinstance(specs, list):
                    errors.append(f"'presets.{name}' must be a list of source spec strings.")
                    continue
                for idx, spec in enumerate(specs):
                    if not isinstance(spec, str) or not spec.strip():
                        errors.append(
                            f"'presets.{name}[{idx}]' must be a non-empty string."
                        )

    # youtube_channels: dict[str, str | dict]
    if "youtube_channels" in data:
        channels = data["youtube_channels"]
        if not isinstance(channels, dict):
            errors.append("'youtube_channels' must be a JSON object.")
        else:
            for alias, entry in channels.items():
                if not isinstance(alias, str) or not alias.strip():
                    errors.append(f"'youtube_channels' contains an invalid alias: {alias!r}.")
                    continue
                if isinstance(entry, str):
                    val = entry.strip()
                    if not val:
                        errors.append(f"'youtube_channels.{alias}' must not be empty.")
                    elif "://" in val and not _is_valid_http_url(val):
                        errors.append(
                            f"'youtube_channels.{alias}' must be a valid http(s):// URL or channel ID."
                        )
                elif isinstance(entry, dict):
                    channel_id = entry.get("channel_id")
                    url = entry.get("url")
                    has_cid = isinstance(channel_id, str) and bool(channel_id.strip())
                    has_url = url is not None
                    if not has_cid and not has_url:
                        errors.append(
                            f"'youtube_channels.{alias}' must define a non-empty 'channel_id' or 'url'."
                        )
                    if channel_id is not None and (
                        not isinstance(channel_id, str) or not channel_id.strip()
                    ):
                        errors.append(
                            f"'youtube_channels.{alias}.channel_id' must be a non-empty string."
                        )
                    if has_url and not _is_valid_http_url(url):
                        errors.append(
                            f"'youtube_channels.{alias}.url' must be a valid http(s):// URL."
                        )
                    if "name" in entry and not isinstance(entry["name"], str):
                        errors.append(f"'youtube_channels.{alias}.name' must be a string.")
                else:
                    errors.append(
                        f"'youtube_channels.{alias}' must be a string or JSON object."
                    )

    # substack_feeds / custom_rss: dict[str, str | dict with valid http(s) url]
    for section in ("substack_feeds", "custom_rss"):
        if section not in data:
            continue
        feeds = data[section]
        if not isinstance(feeds, dict):
            errors.append(f"'{section}' must be a JSON object.")
            continue
        for alias, entry in feeds.items():
            if not isinstance(alias, str) or not alias.strip():
                errors.append(f"'{section}' contains an invalid alias: {alias!r}.")
                continue
            if isinstance(entry, str):
                if not _is_valid_http_url(entry):
                    errors.append(f"'{section}.{alias}' must be a valid http(s):// URL.")
            elif isinstance(entry, dict):
                if not _is_valid_http_url(entry.get("url")):
                    errors.append(
                        f"'{section}.{alias}.url' must be a valid http(s):// URL."
                    )
                if "name" in entry and not isinstance(entry["name"], str):
                    errors.append(f"'{section}.{alias}.name' must be a string.")
            else:
                errors.append(f"'{section}.{alias}' must be a URL string or JSON object.")

    # github_repos: list of owner/repo
    if "github_repos" in data:
        repos = data["github_repos"]
        if not isinstance(repos, list):
            errors.append("'github_repos' must be a list of 'owner/repo' strings.")
        else:
            for idx, repo in enumerate(repos):
                if not _is_valid_github_repo(repo):
                    errors.append(
                        f"'github_repos[{idx}]' ({repo!r}) must match 'owner/repo'."
                    )

    # github_users: list of non-empty strings
    if "github_users" in data:
        users = data["github_users"]
        if not isinstance(users, list):
            errors.append("'github_users' must be a list of non-empty strings.")
        else:
            for idx, user in enumerate(users):
                if (
                    not isinstance(user, str)
                    or not user.strip()
                    or _CONTROL_CHAR_RE.search(user.strip())
                ):
                    errors.append(
                        f"'github_users[{idx}]' ({user!r}) must be a non-empty username without whitespace."
                    )

    # filters: mute lists + non-negative numeric mins
    if "filters" in data:
        filters = data["filters"]
        if not isinstance(filters, dict):
            errors.append("'filters' must be a JSON object.")
        else:
            for key in _MUTE_LIST_KEYS:
                if key not in filters:
                    continue
                val = filters[key]
                if not isinstance(val, list):
                    errors.append(f"'filters.{key}' must be a list of strings.")
                else:
                    for idx, entry in enumerate(val):
                        if not isinstance(entry, str) or not entry.strip():
                            errors.append(
                                f"'filters.{key}[{idx}]' must be a non-empty string."
                            )
            min_keys = set(_NUMERIC_MIN_FILTER_KEYS) | {
                k for k in filters if isinstance(k, str) and k.startswith("min_")
            }
            for key in sorted(min_keys):
                if key in filters and not _is_non_negative_number(filters[key]):
                    errors.append(
                        f"'filters.{key}' must be a non-negative finite number."
                    )

    # socq: positive ints
    if "socq" in data:
        socq = data["socq"]
        if not isinstance(socq, dict):
            errors.append("'socq' must be a JSON object.")
        else:
            check_keys = set(_POSITIVE_SOCQ_KEYS) | {
                k for k in socq if isinstance(k, str)
            }
            for key in sorted(check_keys):
                if key not in socq:
                    continue
                if not _is_strict_int(socq[key]) or socq[key] <= 0:
                    errors.append(f"'socq.{key}' must be a positive integer.")

    # state: positive ints seen_ttl_days, history_default_days
    if "state" in data:
        state_cfg = data["state"]
        if not isinstance(state_cfg, dict):
            errors.append("'state' must be a JSON object.")
        else:
            for key in _POSITIVE_STATE_KEYS:
                if key not in state_cfg:
                    continue
                if not _is_strict_int(state_cfg[key]) or state_cfg[key] <= 0:
                    errors.append(f"'state.{key}' must be a positive integer.")

    # reader: fallback in {"none", "jina"}
    if "reader" in data:
        reader_cfg = data["reader"]
        if not isinstance(reader_cfg, dict):
            errors.append("'reader' must be a JSON object.")
        elif "fallback" in reader_cfg:
            fb = reader_cfg["fallback"]
            if not isinstance(fb, str) or fb not in _VALID_READER_FALLBACKS:
                errors.append(
                    f"'reader.fallback' ({fb!r}) must be one of {sorted(_VALID_READER_FALLBACKS)}."
                )

    return (len(errors) == 0, errors)


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def save_subscriptions_atomic(
    path: Path,
    data: dict[str, Any],
    *,
    make_backup: bool = True,
) -> Path | None:
    """Atomically write pretty UTF-8 JSON to ``path``, optionally creating ``<path>.bak``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    backup_path: Path | None = None
    if make_backup and target.is_file():
        backup_path = target.with_name(f"{target.name}.bak")
        _atomic_write_bytes(backup_path, target.read_bytes())

    rendered = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    _atomic_write_bytes(target, rendered.encode("utf-8"))
    return backup_path


def _load_editable_config(cfg_mgr: ConfigManager) -> tuple[dict[str, Any] | None, str | None]:
    path = cfg_mgr.config_path
    if not path.is_file():
        return (copy.deepcopy(cfg_mgr.get()), None)
    try:
        raw = path.read_text(encoding="utf-8-sig")
        parsed = json.loads(raw)
    except (OSError, ValueError) as exc:
        return (None, f"Failed to read existing config {path}: {exc}")
    if not isinstance(parsed, dict):
        return (None, f"Existing config {path} must be a JSON object.")
    return (parsed, None)


def _delivery_env_flags() -> dict[str, bool]:
    smtp_host = bool(os.environ.get("SMTP_HOST", "").strip())
    smtp_from = bool(os.environ.get("SMTP_FROM", "").strip())
    smtp_to = bool(os.environ.get("SMTP_TO", "").strip())
    return {
        "feishu_webhook_set": bool(os.environ.get("FEISHU_WEBHOOK_URL", "").strip()),
        "feishu_secret_set": bool(os.environ.get("FEISHU_WEBHOOK_SECRET", "").strip()),
        "dingtalk_webhook_set": bool(os.environ.get("DINGTALK_WEBHOOK_URL", "").strip()),
        "dingtalk_secret_set": bool(os.environ.get("DINGTALK_WEBHOOK_SECRET", "").strip()),
        "slack_webhook_set": bool(os.environ.get("SLACK_WEBHOOK_URL", "").strip()),
        "smtp_configured": smtp_host and smtp_from and smtp_to,
    }


def add_github_repo(cfg_mgr: ConfigManager, repo: str) -> dict[str, Any]:
    """Validate and add a GitHub ``owner/repo`` entry to subscriptions.json."""
    config_path = str(cfg_mgr.config_path)
    cleaned = (repo or "").strip()
    if not _is_valid_github_repo(cleaned):
        return {
            "ok": False,
            "config_path": config_path,
            "backup_path": None,
            "errors": [f"Invalid GitHub repository '{repo}'; expected 'owner/repo'."],
        }

    data, load_err = _load_editable_config(cfg_mgr)
    if load_err or data is None:
        return {
            "ok": False,
            "config_path": config_path,
            "backup_path": None,
            "errors": [load_err or "Failed to load configuration."],
        }

    existing_repos = data.get("github_repos")
    if existing_repos is None:
        repos: list[str] = []
        data["github_repos"] = repos
    elif not isinstance(existing_repos, list):
        return {
            "ok": False,
            "config_path": config_path,
            "backup_path": None,
            "errors": ["'github_repos' must be a list of 'owner/repo' strings."],
        }
    else:
        repos = list(existing_repos)
        data["github_repos"] = repos

    lower_set = {str(r).strip().lower() for r in repos if isinstance(r, str)}
    if cleaned.lower() in lower_set:
        valid, errors = validate_subscriptions(data)
        if not valid:
            return {
                "ok": False,
                "config_path": config_path,
                "backup_path": None,
                "errors": errors,
            }
        return {
            "ok": True,
            "config_path": config_path,
            "backup_path": None,
            "repo": cleaned,
            "added": False,
            "already_exists": True,
            "github_repos_count": len(repos),
        }

    repos.append(cleaned)
    valid, errors = validate_subscriptions(data)
    if not valid:
        return {
            "ok": False,
            "config_path": config_path,
            "backup_path": None,
            "errors": errors,
        }

    backup = save_subscriptions_atomic(cfg_mgr.config_path, data, make_backup=True)
    return {
        "ok": True,
        "config_path": config_path,
        "backup_path": str(backup) if backup is not None else None,
        "repo": cleaned,
        "added": True,
        "already_exists": False,
        "github_repos_count": len(repos),
    }


def add_rss_feed(
    cfg_mgr: ConfigManager,
    alias: str,
    url: str,
    name: str | None = None,
) -> dict[str, Any]:
    """Validate and add or update a ``custom_rss`` feed entry in subscriptions.json."""
    config_path = str(cfg_mgr.config_path)
    clean_alias = (alias or "").strip()
    clean_url = (url or "").strip()
    if not clean_alias:
        return {
            "ok": False,
            "config_path": config_path,
            "backup_path": None,
            "errors": ["RSS feed alias must not be empty."],
        }
    if not _is_valid_http_url(clean_url):
        return {
            "ok": False,
            "config_path": config_path,
            "backup_path": None,
            "errors": [f"Invalid RSS feed URL '{url}'; expected a valid http(s):// URL."],
        }

    data, load_err = _load_editable_config(cfg_mgr)
    if load_err or data is None:
        return {
            "ok": False,
            "config_path": config_path,
            "backup_path": None,
            "errors": [load_err or "Failed to load configuration."],
        }

    existing_feeds = data.get("custom_rss")
    if existing_feeds is None:
        feeds: dict[str, Any] = {}
        data["custom_rss"] = feeds
    elif not isinstance(existing_feeds, dict):
        return {
            "ok": False,
            "config_path": config_path,
            "backup_path": None,
            "errors": ["'custom_rss' must be a JSON object."],
        }
    else:
        feeds = existing_feeds

    existed = clean_alias in feeds
    prev_entry = feeds.get(clean_alias)
    prev_name = prev_entry.get("name") if isinstance(prev_entry, dict) else None
    clean_name = (
        name.strip()
        if isinstance(name, str) and name.strip()
        else (prev_name if isinstance(prev_name, str) and prev_name.strip() else clean_alias)
    )
    feeds[clean_alias] = {"url": clean_url, "name": clean_name}

    valid, errors = validate_subscriptions(data)
    if not valid:
        return {
            "ok": False,
            "config_path": config_path,
            "backup_path": None,
            "errors": errors,
        }

    backup = save_subscriptions_atomic(cfg_mgr.config_path, data, make_backup=True)
    return {
        "ok": True,
        "config_path": config_path,
        "backup_path": str(backup) if backup is not None else None,
        "alias": clean_alias,
        "url": clean_url,
        "name": clean_name,
        "updated": existed,
        "custom_rss_count": len(feeds),
    }


def add_preset(cfg_mgr: ConfigManager, name: str, specs: list[str]) -> dict[str, Any]:
    """Validate and add or update a preset in subscriptions.json."""
    config_path = str(cfg_mgr.config_path)
    clean_name = (name or "").strip()
    if not clean_name:
        return {
            "ok": False,
            "config_path": config_path,
            "backup_path": None,
            "errors": ["Preset name must not be empty."],
        }

    seen_specs: set[str] = set()
    clean_specs: list[str] = []
    for raw_spec in specs or []:
        if not isinstance(raw_spec, str):
            return {
                "ok": False,
                "config_path": config_path,
                "backup_path": None,
                "errors": [f"Preset spec must be a string, got {type(raw_spec).__name__}."],
            }
        spec = raw_spec.strip()
        if spec and spec not in seen_specs:
            seen_specs.add(spec)
            clean_specs.append(spec)
    if not clean_specs:
        return {
            "ok": False,
            "config_path": config_path,
            "backup_path": None,
            "errors": ["Preset must include at least one non-empty source spec."],
        }

    data, load_err = _load_editable_config(cfg_mgr)
    if load_err or data is None:
        return {
            "ok": False,
            "config_path": config_path,
            "backup_path": None,
            "errors": [load_err or "Failed to load configuration."],
        }

    existing_presets = data.get("presets")
    if existing_presets is None:
        presets: dict[str, Any] = {}
        data["presets"] = presets
    elif not isinstance(existing_presets, dict):
        return {
            "ok": False,
            "config_path": config_path,
            "backup_path": None,
            "errors": ["'presets' must be a JSON object."],
        }
    else:
        presets = existing_presets

    existed = clean_name in presets
    presets[clean_name] = clean_specs

    valid, errors = validate_subscriptions(data)
    if not valid:
        return {
            "ok": False,
            "config_path": config_path,
            "backup_path": None,
            "errors": errors,
        }

    backup = save_subscriptions_atomic(cfg_mgr.config_path, data, make_backup=True)
    return {
        "ok": True,
        "config_path": config_path,
        "backup_path": str(backup) if backup is not None else None,
        "preset": clean_name,
        "specs": clean_specs,
        "updated": existed,
        "presets_count": len(presets),
    }


def show_config_summary(cfg_mgr: ConfigManager) -> dict[str, Any]:
    """Return a secret-free summary of subscriptions, counts, keys, and env status."""
    data = cfg_mgr.get()
    valid, errors = validate_subscriptions(data)
    env = cfg_mgr.env_status()
    presets = data.get("presets") if isinstance(data.get("presets"), dict) else {}
    yt = data.get("youtube_channels") if isinstance(data.get("youtube_channels"), dict) else {}
    substack = data.get("substack_feeds") if isinstance(data.get("substack_feeds"), dict) else {}
    custom_rss = data.get("custom_rss") if isinstance(data.get("custom_rss"), dict) else {}
    github_repos = data.get("github_repos") if isinstance(data.get("github_repos"), list) else []
    github_users = data.get("github_users") if isinstance(data.get("github_users"), list) else []
    filters = data.get("filters") if isinstance(data.get("filters"), dict) else {}
    mute_kw = filters.get("mute_keywords") if isinstance(filters.get("mute_keywords"), list) else []
    mute_dom = filters.get("mute_domains") if isinstance(filters.get("mute_domains"), list) else []

    return {
        "ok": valid,
        "valid": valid,
        "errors": errors,
        "config_path": env.get("config_path", str(cfg_mgr.config_path)),
        "config_exists": bool(env.get("config_exists", cfg_mgr.config_path.is_file())),
        "counts": {
            "presets": len(presets),
            "youtube_channels": len(yt),
            "substack_feeds": len(substack),
            "custom_rss": len(custom_rss),
            "github_repos": len(github_repos),
            "github_users": len(github_users),
            "mastodon_instances": len(data.get("mastodon_instances") or []),
            "bsky_feeds": len(data.get("bsky_feeds") or []),
            "newsnow_boards": len(data.get("newsnow_boards") or []),
            "reddit_subreddits": len(data.get("reddit_subreddits") or []),
            "x_authors": len(data.get("x_authors") or []),
            "mute_keywords": len(mute_kw),
            "mute_domains": len(mute_dom),
        },
        "keys": {
            "presets": sorted(str(k) for k in presets),
            "youtube_channels": sorted(str(k) for k in yt),
            "substack_feeds": sorted(str(k) for k in substack),
            "custom_rss": sorted(str(k) for k in custom_rss),
            "github_repos": list(github_repos),
            "github_users": list(github_users),
        },
        "env_status": env,
        "delivery_env_status": _delivery_env_flags(),
    }


_PROFILE_LABELS: dict[str, str] = {
    "1": "AI & Tech Free",
    "2": "Dev & Vertical Watch",
    "3": "Chinese Pulse",
    "4": "Full Social w/ SocQ",
    "5": "Keep current",
}


def _apply_starter_profile(data: dict[str, Any], choice: str) -> str:
    presets = data.setdefault("presets", {})
    if choice == "1":
        if not presets.get("ai-radar"):
            presets["ai-radar"] = copy.deepcopy(DEFAULT_SUBSCRIPTIONS["presets"]["ai-radar"])
        data.setdefault("filters", copy.deepcopy(DEFAULT_SUBSCRIPTIONS["filters"]))
        data.setdefault("state", {"seen_ttl_days": 30, "history_default_days": 14})
        data.setdefault("reader", {"fallback": "none"})
    elif choice == "2":
        presets["vertical-watch"] = list(
            presets.get("vertical-watch")
            or copy.deepcopy(DEFAULT_SUBSCRIPTIONS["presets"]["vertical-watch"])
        )
        data.setdefault("github_repos", [])
        data.setdefault("github_users", [])
        data.setdefault("state", {"seen_ttl_days": 30, "history_default_days": 30})
    elif choice == "3":
        presets["cn-pulse"] = copy.deepcopy(DEFAULT_SUBSCRIPTIONS["presets"]["cn-pulse"])
        data.setdefault(
            "newsnow_boards", copy.deepcopy(DEFAULT_SUBSCRIPTIONS["newsnow_boards"])
        )
        data.setdefault("state", {"seen_ttl_days": 30, "history_default_days": 14})
    elif choice == "4":
        for pname in ("ai-pro", "social-pulse", "cn-social"):
            presets.setdefault(pname, copy.deepcopy(DEFAULT_SUBSCRIPTIONS["presets"][pname]))
        data.setdefault("socq", copy.deepcopy(DEFAULT_SUBSCRIPTIONS["socq"]))
        data.setdefault("state", {"seen_ttl_days": 30, "history_default_days": 14})
    return _PROFILE_LABELS.get(choice, _PROFILE_LABELS["5"])


def run_interactive_wizard(
    cfg_mgr: ConfigManager,
    *,
    input_fn: Callable[[str], str] = input,
    print_fn: Callable[..., None] = print,
) -> dict[str, Any]:
    """Run an interactive, secret-safe setup wizard writing subscriptions.json atomically."""
    config_path = str(cfg_mgr.config_path)
    env = cfg_mgr.env_status()
    delivery_env = _delivery_env_flags()

    print_fn("=== Intel Radar Setup Wizard ===")
    print_fn(f"Config path: {config_path} (exists={env.get('config_exists', False)})")
    print_fn("Environment status (values hidden):")
    for key in (
        "youtube_api_key_set",
        "youtube_proxy_configured",
        "reddit_oauth_configured",
        "socq_api_key_set",
        "github_token_set",
    ):
        print_fn(f"  - {key}: {bool(env.get(key, False))}")
    for key, val in delivery_env.items():
        print_fn(f"  - {key}: {val}")

    data, load_err = _load_editable_config(cfg_mgr)
    if load_err or data is None:
        print_fn(f"Error: {load_err}")
        return {
            "ok": False,
            "saved": False,
            "cancelled": False,
            "config_path": config_path,
            "backup_path": None,
            "errors": [load_err or "Failed to load configuration."],
        }

    print_fn("\nStarter profiles:")
    for key, label in _PROFILE_LABELS.items():
        print_fn(f"  [{key}] {label}")
    raw_choice = (input_fn("Choose starter profile [1-5, Enter=5]: ") or "").strip()
    choice = raw_choice if raw_choice in _PROFILE_LABELS else "5"
    if raw_choice and raw_choice not in _PROFILE_LABELS:
        print_fn(f"Unknown choice '{raw_choice}'; keeping current configuration.")
    profile_label = _apply_starter_profile(data, choice)
    changes: list[str] = []
    if choice != "5":
        changes.append(f"Applied starter profile: {profile_label}")

    # Guided optional prompts (Enter to skip)
    yt_input = (
        input_fn("Add YouTube channel (alias=UC..., Enter to skip): ") or ""
    ).strip()
    if yt_input:
        if "=" not in yt_input:
            print_fn("Skipped YouTube channel: expected 'alias=UC...'.")
        else:
            alias, cid = (part.strip() for part in yt_input.split("=", 1))
            if alias and cid:
                yt_map = data.setdefault("youtube_channels", {})
                if isinstance(yt_map, dict):
                    yt_map[alias] = {"channel_id": cid, "name": alias}
                    changes.append(f"Added YouTube channel '{alias}' ({cid})")
                else:
                    print_fn("Warning: existing 'youtube_channels' is not an object.")
            else:
                print_fn("Skipped YouTube channel: alias and channel ID must be non-empty.")

    rss_input = (input_fn("Add RSS feed (alias=url, Enter to skip): ") or "").strip()
    if rss_input:
        if "=" not in rss_input:
            print_fn("Skipped RSS feed: expected 'alias=url'.")
        else:
            alias, url = (part.strip() for part in rss_input.split("=", 1))
            if alias and _is_valid_http_url(url):
                rss_map = data.setdefault("custom_rss", {})
                if isinstance(rss_map, dict):
                    rss_map[alias] = {"url": url, "name": alias}
                    changes.append(f"Added RSS feed '{alias}'")
                else:
                    print_fn("Warning: existing 'custom_rss' is not an object.")
            else:
                print_fn("Skipped RSS feed: alias must be non-empty and URL must be http(s)://.")

    repo_input = (input_fn("Add GitHub repo (owner/repo, Enter to skip): ") or "").strip()
    if repo_input:
        if _is_valid_github_repo(repo_input):
            repos = data.setdefault("github_repos", [])
            if isinstance(repos, list):
                if repo_input.lower() not in {str(r).lower() for r in repos if isinstance(r, str)}:
                    repos.append(repo_input)
                    changes.append(f"Added GitHub repo '{repo_input}'")
            else:
                print_fn("Warning: existing 'github_repos' is not a list.")
        else:
            print_fn(f"Skipped GitHub repo '{repo_input}': expected 'owner/repo'.")

    mute_input = (input_fn("Add mute keyword (Enter to skip): ") or "").strip()
    if mute_input:
        filters = data.setdefault("filters", {})
        if isinstance(filters, dict):
            mutes = filters.setdefault("mute_keywords", [])
            if isinstance(mutes, list):
                if mute_input not in mutes:
                    mutes.append(mute_input)
                    changes.append(f"Added mute keyword '{mute_input}'")
            else:
                print_fn("Warning: existing 'filters.mute_keywords' is not a list.")
        else:
            print_fn("Warning: existing 'filters' is not an object.")

    preset_input = (
        input_fn("Add custom preset (name=spec1,spec2, Enter to skip): ") or ""
    ).strip()
    if preset_input:
        if "=" not in preset_input:
            print_fn("Skipped custom preset: expected 'name=spec1,spec2'.")
        else:
            pname, raw_specs = (part.strip() for part in preset_input.split("=", 1))
            specs = [s.strip() for s in raw_specs.split(",") if s.strip()]
            if pname and specs:
                presets = data.setdefault("presets", {})
                if isinstance(presets, dict):
                    presets[pname] = specs
                    changes.append(f"Set preset '{pname}' ({', '.join(specs)})")
                else:
                    print_fn("Warning: existing 'presets' is not an object.")
            else:
                print_fn("Skipped custom preset: name and at least one spec required.")

    valid, errors = validate_subscriptions(data)
    if not valid:
        print_fn("Validation failed:")
        for err in errors:
            print_fn(f"  - {err}")
        return {
            "ok": False,
            "saved": False,
            "cancelled": False,
            "config_path": config_path,
            "backup_path": None,
            "profile": profile_label,
            "changes": changes,
            "errors": errors,
        }

    print_fn("\nSummary:")
    print_fn(f"  Profile: {profile_label}")
    print_fn(f"  Presets: {len(data.get('presets') or {})}")
    print_fn(f"  YouTube channels: {len(data.get('youtube_channels') or {})}")
    print_fn(f"  Custom RSS feeds: {len(data.get('custom_rss') or {})}")
    print_fn(f"  GitHub repos: {len(data.get('github_repos') or [])}")
    for note in changes:
        print_fn(f"  * {note}")

    confirm = (input_fn("Save configuration? [Y/n]: ") or "").strip().lower()
    if confirm in {"n", "no"}:
        print_fn("Cancelled; no changes were written.")
        return {
            "ok": True,
            "saved": False,
            "cancelled": True,
            "config_path": config_path,
            "backup_path": None,
            "profile": profile_label,
            "changes": changes,
        }

    backup = save_subscriptions_atomic(cfg_mgr.config_path, data, make_backup=True)
    backup_str = str(backup) if backup is not None else None
    print_fn(f"Saved {config_path}" + (f" (backup: {backup_str})" if backup_str else ""))
    return {
        "ok": True,
        "saved": True,
        "cancelled": False,
        "config_path": config_path,
        "backup_path": backup_str,
        "profile": profile_label,
        "changes": changes,
    }
