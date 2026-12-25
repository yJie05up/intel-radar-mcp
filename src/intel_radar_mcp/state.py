"""Local state ledger (seen deduplication) and Markdown briefing archive with BM25 search."""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import threading
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from .dedup import _url_match_key, canonicalize_url, title_fingerprint
from .models import RadarError, SignalDetail, SignalItem

_DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[2]
_SEEN_SCHEMA_VERSION = 1

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SLUG_INVALID_RE = re.compile(r"[^a-z0-9-]+")
_MULTI_DASH_RE = re.compile(r"-{2,}")
_URL_RE = re.compile(r"https?://[^\s<>\"')\]\}]+")
_HEADING_H1_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)
_SECTION_HEADING_RE = re.compile(r"^(#{2,3})\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^\s*```")
_LATIN_TOKEN_RE = re.compile(r"[a-z0-9]+")
_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
_WS_RE = re.compile(r"\s+")
_SAFE_BRIEFING_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_FRAGMENT_RE = re.compile(r"#(\d+)$")

_BM25_K1 = 1.5
_BM25_B = 0.75
_SNIPPET_MAX_CHARS = 360


def default_state_dir(config_path: Path | None = None) -> Path:
    """Resolve the local state directory from env var or <repo_root>/.state."""
    del config_path
    raw = os.environ.get("INTEL_RADAR_STATE_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return _DEFAULT_REPO_ROOT / ".state"


def _atomic_write_text(path: Path, text: str) -> None:
    """Write UTF-8 text atomically via NamedTemporaryFile + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(text)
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


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso_utc(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    candidate = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        if _DATE_RE.match(raw):
            try:
                return datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            except ValueError:
                return None
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _parse_date_str(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if _DATE_RE.match(raw):
        try:
            return date.fromisoformat(raw)
        except ValueError:
            return None
    dt = _parse_iso_utc(raw)
    return dt.date() if dt is not None else None


def _sanitize_slug(raw: str) -> str:
    slug = _SLUG_INVALID_RE.sub("-", (raw or "").strip().lower())
    slug = _MULTI_DASH_RE.sub("-", slug).strip("-")
    return slug or "briefing"


def _extract_urls(text: str) -> list[str]:
    """Extract, canonicalize, and deduplicate http(s) URLs from text."""
    seen: set[str] = set()
    urls: list[str] = []
    for match in _URL_RE.findall(text or ""):
        cleaned = match.rstrip(".,;:!?")
        if not cleaned:
            continue
        canon = canonicalize_url(cleaned)
        key = _url_match_key(canon) or canon
        if key not in seen:
            seen.add(key)
            urls.append(canon)
    return urls


def _format_yaml_scalar(value: str) -> str:
    cleaned = str(value).replace("\r", " ").replace("\n", " ").strip()
    if not cleaned:
        return '""'
    if (
        any(ch in cleaned for ch in (":", "#", '"', "'", "[", "]", "{", "}", ","))
        or cleaned.startswith(("-", " ", "\t", "!", "&", "*", "?", "|", ">", "@", "`"))
        or cleaned.endswith((" ", "\t"))
    ):
        return json.dumps(cleaned, ensure_ascii=False)
    return cleaned


def _unquote_yaml_scalar(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        if val[0] == '"':
            try:
                parsed = json.loads(val)
                if isinstance(parsed, str):
                    return parsed
            except ValueError:
                pass
        return val[1:-1]
    return val


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str, bool]:
    """Pure-stdlib parser for simple YAML-like frontmatter blocks."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.startswith("---\n"):
        return ({}, normalized, False)

    end_idx = normalized.find("\n---", 3)
    if end_idx == -1:
        return ({}, normalized, False)

    after_marker = end_idx + 4
    if after_marker < len(normalized) and normalized[after_marker] == "\n":
        body = normalized[after_marker + 1 :]
    elif after_marker == len(normalized):
        body = ""
    else:
        return ({}, normalized, False)

    fm_block = normalized[4:end_idx]
    meta: dict[str, Any] = {}
    current_list_key: str | None = None

    for line in fm_block.split("\n"):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if current_list_key is not None and re.match(r"^\s+-\s*", line):
            item_raw = re.sub(r"^\s+-\s*", "", line, count=1)
            meta[current_list_key].append(_unquote_yaml_scalar(item_raw))
            continue
        current_list_key = None
        if ":" not in line:
            continue
        key, raw_val = line.split(":", 1)
        key = key.strip()
        if not key:
            continue
        val = raw_val.strip()
        if val == "":
            meta[key] = []
            current_list_key = key
        else:
            meta[key] = _unquote_yaml_scalar(val)

    return (meta, body, True)


def _render_frontmatter(
    *,
    date_str: str,
    profile: str,
    title: str,
    item_urls: list[str],
) -> str:
    lines = [
        "---",
        f"date: {date_str}",
        f"profile: {_format_yaml_scalar(profile)}",
        f"title: {_format_yaml_scalar(title)}",
        "item_urls:",
    ]
    for url in item_urls:
        lines.append(f"  - {_format_yaml_scalar(url)}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def _bm25_tokens(text: str) -> list[str]:
    """Hybrid tokenizer returning Latin words (>=2 chars) plus CJK unigrams and bigrams."""
    low = (text or "").lower()
    if not low:
        return []
    tokens: list[str] = [tok for tok in _LATIN_TOKEN_RE.findall(low) if len(tok) >= 2]
    for run in _CJK_RUN_RE.findall(low):
        for ch in run:
            tokens.append(ch)
        for idx in range(len(run) - 1):
            tokens.append(run[idx : idx + 2])
    return tokens


def _split_sections(body: str, fallback_title: str) -> list[tuple[str, str]]:
    """Split Markdown body on ##/### headings, ignoring fenced code blocks."""
    sections: list[tuple[str, str]] = []
    current_heading: str | None = None
    buffer: list[str] = []
    in_fence = False

    def _flush() -> None:
        content = "\n".join(buffer).strip()
        if content or current_heading is not None:
            heading = current_heading if current_heading is not None else fallback_title
            if content:
                sections.append((heading, content))
        buffer.clear()

    for line in body.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            buffer.append(line)
            continue
        if not in_fence:
            match = _SECTION_HEADING_RE.match(line)
            if match:
                _flush()
                current_heading = match.group(2).strip()
                continue
        buffer.append(line)

    _flush()
    if not sections and body.strip():
        sections.append((fallback_title, body.strip()))
    return sections


def _build_snippet(text: str, query: str, query_tokens: list[str], max_chars: int = _SNIPPET_MAX_CHARS) -> str:
    compact = _WS_RE.sub(" ", text or "").strip()
    if len(compact) <= max_chars:
        return compact

    low = compact.lower()
    hit_pos = low.find(query.lower()) if query else -1
    if hit_pos == -1:
        for tok in query_tokens:
            pos = low.find(tok)
            if pos != -1:
                hit_pos = pos
                break

    if hit_pos == -1 or hit_pos < max_chars // 2:
        snippet = compact[: max_chars - 3].rstrip() + "..."
        return snippet

    start = max(0, hit_pos - max_chars // 3)
    end = min(len(compact), start + max_chars)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(compact) else ""
    avail = max_chars - len(prefix) - len(suffix)
    slice_text = compact[start : start + avail].strip()
    return f"{prefix}{slice_text}{suffix}"


def _extract_item_fields(item: SignalItem | dict[str, Any] | str) -> tuple[str, str, str, str, str]:
    """Return (item_id, canonical_url, url_match_key, title, source)."""
    if isinstance(item, SignalItem):
        raw_url = (item.canonical_url or item.url or "").strip()
        canon = canonicalize_url(raw_url) if raw_url else ""
        ukey = _url_match_key(canon) if canon else ""
        return (
            (item.id or "").strip(),
            canon,
            ukey,
            (item.title or "").strip(),
            (item.source or "").strip(),
        )
    if isinstance(item, dict):
        raw_url = str(item.get("canonical_url") or item.get("url") or "").strip()
        canon = canonicalize_url(raw_url) if raw_url else ""
        ukey = _url_match_key(canon) if canon else ""
        return (
            str(item.get("id") or "").strip(),
            canon,
            ukey,
            str(item.get("title") or "").strip(),
            str(item.get("source") or "").strip(),
        )
    if isinstance(item, str):
        raw_url = item.strip()
        if raw_url.startswith(("http://", "https://")):
            canon = canonicalize_url(raw_url)
            ukey = _url_match_key(canon) if canon else ""
            return ("", canon, ukey, "", "")
        return (raw_url, "", "", "", "")
    return ("", "", "", "", "")


def _is_entry_fresh(entry: dict[str, Any], cutoff: datetime | None) -> bool:
    if cutoff is None:
        return True
    last_dt = _parse_iso_utc(entry.get("last_seen_at"))
    if last_dt is None:
        last_dt = _parse_iso_utc(entry.get("first_seen_at"))
    if last_dt is None:
        return False
    return last_dt >= cutoff


class SeenLedger:
    """Persistent atomic JSON ledger tracking previously delivered/seen signals."""

    def __init__(self, state_dir: Path | None = None) -> None:
        self.state_dir = Path(state_dir) if state_dir is not None else default_state_dir()
        self.path = self.state_dir / "seen.json"
        self._lock = threading.Lock()

    def _empty_data(self) -> dict[str, Any]:
        return {"version": _SEEN_SCHEMA_VERSION, "scopes": {}}

    def _load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return self._empty_data()
        try:
            raw = self.path.read_text(encoding="utf-8-sig")
            parsed = json.loads(raw)
        except (OSError, ValueError):
            return self._empty_data()
        if not isinstance(parsed, dict):
            return self._empty_data()
        scopes = parsed.get("scopes")
        if not isinstance(scopes, dict):
            return self._empty_data()
        clean_scopes: dict[str, dict[str, dict[str, Any]]] = {}
        for scope_name, entries in scopes.items():
            if not isinstance(scope_name, str) or not isinstance(entries, dict):
                continue
            clean_entries: dict[str, dict[str, Any]] = {}
            for key, entry in entries.items():
                if isinstance(key, str) and isinstance(entry, dict):
                    clean_entries[key] = entry
            clean_scopes[scope_name] = clean_entries
        return {"version": _SEEN_SCHEMA_VERSION, "scopes": clean_scopes}

    def _save(self, data: dict[str, Any]) -> None:
        payload = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        _atomic_write_text(self.path, payload)

    def _cutoff(self, ttl_days: int | float | None) -> datetime | None:
        if ttl_days is None or ttl_days <= 0:
            return None
        return _now_utc() - timedelta(days=float(ttl_days))

    def _matches_scope(
        self,
        scope_map: dict[str, dict[str, Any]],
        item_id: str,
        ukey: str,
        cutoff: datetime | None,
        active_ids: set[str] | None = None,
    ) -> bool:
        if ukey:
            entry = scope_map.get(ukey)
            if entry is not None and _is_entry_fresh(entry, cutoff):
                return True
        if item_id:
            for candidate_key in (f"id:{item_id}", item_id):
                entry = scope_map.get(candidate_key)
                if entry is not None and _is_entry_fresh(entry, cutoff):
                    return True
            if active_ids is not None:
                return item_id in active_ids
            for entry in scope_map.values():
                if entry.get("id") == item_id and _is_entry_fresh(entry, cutoff):
                    return True
        return False

    def is_seen(
        self,
        item: SignalItem | dict[str, Any] | str,
        scope: str = "default",
        ttl_days: int = 30,
    ) -> bool:
        """Return True if item matches a non-expired URL or ID entry in scope."""
        item_id, _, ukey, _, _ = _extract_item_fields(item)
        if not item_id and not ukey:
            return False
        scope_key = (scope or "default").strip() or "default"
        data = self._load()
        scope_map = data["scopes"].get(scope_key)
        if not scope_map:
            return False
        return self._matches_scope(scope_map, item_id, ukey, self._cutoff(ttl_days))

    def filter_unseen(
        self,
        items: list[SignalItem],
        scope: str = "default",
        ttl_days: int = 30,
    ) -> tuple[list[SignalItem], int]:
        """Filter out items already seen within ttl_days; return (unseen, filtered_count)."""
        if not items:
            return ([], 0)
        scope_key = (scope or "default").strip() or "default"
        data = self._load()
        scope_map = data["scopes"].get(scope_key)
        if not scope_map:
            return (list(items), 0)
        cutoff = self._cutoff(ttl_days)
        active_ids: set[str] = {
            str(entry["id"])
            for entry in scope_map.values()
            if entry.get("id") and _is_entry_fresh(entry, cutoff)
        }
        unseen: list[SignalItem] = []
        seen_count = 0
        for item in items:
            item_id, _, ukey, _, _ = _extract_item_fields(item)
            if self._matches_scope(scope_map, item_id, ukey, cutoff, active_ids=active_ids):
                seen_count += 1
            else:
                unseen.append(item)
        return (unseen, seen_count)

    def mark_seen(
        self,
        items_or_urls: Iterable[SignalItem | dict[str, Any] | str],
        scope: str = "default",
        briefing_id: str | None = None,
        ttl_days: int = 30,
    ) -> int:
        """Record items or URLs in scope; return count of newly marked or revived entries."""
        scope_key = (scope or "default").strip() or "default"
        now_iso = _format_utc(_now_utc())
        cutoff = self._cutoff(ttl_days)
        marked_new = 0

        with self._lock:
            data = self._load()
            scope_map = data["scopes"].setdefault(scope_key, {})
            dirty = False

            for raw_item in items_or_urls:
                item_id, canon_url, ukey, title, source = _extract_item_fields(raw_item)
                if not ukey and not item_id:
                    continue
                primary_key = ukey if ukey else f"id:{item_id}"
                existing = scope_map.get(primary_key)
                if existing is None and item_id and ukey:
                    id_entry = scope_map.get(f"id:{item_id}")
                    if id_entry is not None:
                        existing = scope_map.pop(f"id:{item_id}")
                        dirty = True

                if existing is None:
                    scope_map[primary_key] = {
                        "id": item_id,
                        "canonical_url": canon_url,
                        "title": title,
                        "source": source,
                        "first_seen_at": now_iso,
                        "last_seen_at": now_iso,
                        "briefing_id": briefing_id,
                    }
                    marked_new += 1
                    dirty = True
                else:
                    was_fresh = _is_entry_fresh(existing, cutoff)
                    if not was_fresh:
                        existing["first_seen_at"] = now_iso
                        marked_new += 1
                    existing["last_seen_at"] = now_iso
                    if item_id and not existing.get("id"):
                        existing["id"] = item_id
                    if canon_url and not existing.get("canonical_url"):
                        existing["canonical_url"] = canon_url
                    if title and not existing.get("title"):
                        existing["title"] = title
                    if source and not existing.get("source"):
                        existing["source"] = source
                    if briefing_id is not None:
                        existing["briefing_id"] = briefing_id
                    scope_map[primary_key] = existing
                    dirty = True

            if dirty:
                self._save(data)

        return marked_new

    def list_entries(
        self,
        scope: str | None = None,
        days: int | None = None,
    ) -> list[dict[str, Any]]:
        """List stored seen entries, newest last_seen_at first."""
        data = self._load()
        cutoff = self._cutoff(days) if (days is not None and days > 0) else None
        scope_filter = (scope or "").strip() if scope is not None else None
        entries: list[dict[str, Any]] = []

        for scope_name, scope_map in data["scopes"].items():
            if scope_filter and scope_name != scope_filter:
                continue
            for key, entry in scope_map.items():
                if cutoff is not None and not _is_entry_fresh(entry, cutoff):
                    continue
                row = dict(entry)
                row["scope"] = scope_name
                row["key"] = key
                entries.append(row)

        entries.sort(key=lambda row: str(row.get("last_seen_at") or ""), reverse=True)
        return entries

    def clear(
        self,
        scope: str | None = None,
        older_than_days: int | float | None = None,
    ) -> int:
        """Delete entries matching scope and optional age threshold; return removed count."""
        scope_filter = (scope or "").strip() if scope is not None else None
        cutoff = (
            _now_utc() - timedelta(days=float(older_than_days))
            if (older_than_days is not None and older_than_days >= 0)
            else None
        )
        removed = 0

        with self._lock:
            data = self._load()
            scopes_dict = data["scopes"]
            target_scopes = (
                [scope_filter]
                if (scope_filter is not None and scope_filter in scopes_dict)
                else ([] if scope_filter is not None else list(scopes_dict.keys()))
            )
            for sname in target_scopes:
                scope_map = scopes_dict.get(sname, {})
                if cutoff is None:
                    removed += len(scope_map)
                    scopes_dict.pop(sname, None)
                else:
                    to_delete = [
                        key
                        for key, entry in scope_map.items()
                        if not _is_entry_fresh(entry, cutoff)
                    ]
                    for key in to_delete:
                        del scope_map[key]
                        removed += 1
                    if not scope_map:
                        scopes_dict.pop(sname, None)

            if removed > 0:
                self._save(data)

        return removed

    def prune(self, ttl_days: int = 30) -> int:
        """Remove entries older than ttl_days across all scopes."""
        if ttl_days is None or ttl_days <= 0:
            return 0
        return self.clear(scope=None, older_than_days=ttl_days)

    def stats(self) -> dict[str, Any]:
        """Return summary statistics for the ledger."""
        data = self._load()
        scope_counts = {name: len(entries) for name, entries in sorted(data["scopes"].items())}
        return {
            "state_dir": str(self.state_dir),
            "path": str(self.path),
            "exists": self.path.is_file(),
            "total_entries": sum(scope_counts.values()),
            "scopes": scope_counts,
        }


class BriefingArchive:
    """Plain-Markdown briefing archive with stdlib frontmatter and BM25 section search."""

    def __init__(self, state_dir: Path | None = None) -> None:
        self.state_dir = Path(state_dir) if state_dir is not None else default_state_dir()
        self.briefings_dir = self.state_dir / "briefings"

    def _validate_briefing_id(self, raw_id: str, *, allow_fragment: bool = False) -> str:
        bid = (raw_id or "").strip()
        if bid.lower().startswith("history:"):
            bid = bid[len("history:") :].strip()
        if not bid or "\x00" in bid or ".." in bid or "/" in bid or "\\" in bid:
            raise RadarError(
                "invalid_argument",
                f"Invalid briefing ID '{raw_id}'.",
                source="history",
            )
        if allow_fragment:
            bid = _FRAGMENT_RE.sub("", bid)
        if Path(bid).is_absolute() or ":" in bid or not _SAFE_BRIEFING_ID_RE.match(bid):
            raise RadarError(
                "invalid_argument",
                f"Invalid briefing ID '{raw_id}'.",
                source="history",
            )
        base_dir = self.briefings_dir.resolve()
        candidate = (base_dir / f"{bid}.md").resolve()
        if candidate.parent != base_dir:
            raise RadarError(
                "invalid_argument",
                f"Invalid briefing ID '{raw_id}'.",
                source="history",
            )
        return bid

    def _resolve_date_str(self, date_str: str | None) -> str:
        if date_str is None or not str(date_str).strip():
            return _now_utc().date().isoformat()
        parsed = _parse_date_str(date_str)
        if parsed is None:
            raise RadarError(
                "invalid_argument",
                f"Invalid date_str '{date_str}'; expected YYYY-MM-DD.",
                source="history",
            )
        return parsed.isoformat()

    def _pick_target_id(self, date_str: str, slug: str, overwrite: bool) -> str:
        base_id = f"{date_str}-{slug}"
        if overwrite or not (self.briefings_dir / f"{base_id}.md").exists():
            return base_id
        idx = 2
        while (self.briefings_dir / f"{base_id}-{idx}.md").exists():
            idx += 1
        return f"{base_id}-{idx}"

    def _derive_title(self, body: str, profile: str, date_str: str) -> str:
        match = _HEADING_H1_RE.search(body or "")
        if match and match.group(1).strip():
            return match.group(1).strip()
        return f"{profile} Briefing ({date_str})"

    def save(
        self,
        markdown: str,
        *,
        profile: str = "default",
        date_str: str | None = None,
        title: str | None = None,
        item_urls: list[str] | None = None,
        overwrite: bool = False,
        mark_seen_ledger: SeenLedger | None = None,
        seen_scope: str | None = None,
        ttl_days: int = 30,
    ) -> dict[str, Any]:
        """Persist a Markdown briefing atomically and optionally mark its URLs seen."""
        clean_md = (markdown or "").replace("\r\n", "\n").replace("\r", "\n")
        existing_meta, body, has_fm = _parse_frontmatter(clean_md)

        eff_date = self._resolve_date_str(
            date_str if date_str is not None else existing_meta.get("date")
        )
        eff_profile = (
            str(existing_meta.get("profile") or profile or "default").strip()
            if has_fm and existing_meta.get("profile")
            else (profile or "default").strip() or "default"
        )
        slug = _sanitize_slug(eff_profile)
        briefing_id = self._pick_target_id(eff_date, slug, overwrite=overwrite)
        target_path = self.briefings_dir / f"{briefing_id}.md"

        if item_urls is not None:
            urls = _extract_urls("\n".join(str(u) for u in item_urls if u))
        elif has_fm and isinstance(existing_meta.get("item_urls"), list) and existing_meta["item_urls"]:
            urls = _extract_urls("\n".join(str(u) for u in existing_meta["item_urls"] if u))
        else:
            urls = _extract_urls(body)

        if has_fm:
            eff_title = str(title or existing_meta.get("title") or "").strip() or self._derive_title(
                body, eff_profile, eff_date
            )
            output_text = clean_md if clean_md.endswith("\n") else clean_md + "\n"
        else:
            eff_title = (title or "").strip() or self._derive_title(body, eff_profile, eff_date)
            fm_text = _render_frontmatter(
                date_str=eff_date,
                profile=eff_profile,
                title=eff_title,
                item_urls=urls,
            )
            body_text = body if body.endswith("\n") else body + "\n"
            output_text = fm_text + "\n" + body_text

        _atomic_write_text(target_path, output_text)

        marked_count = 0
        if mark_seen_ledger is not None and urls:
            target_scope = (seen_scope or eff_profile or "default").strip() or "default"
            marked_count = mark_seen_ledger.mark_seen(
                urls,
                scope=target_scope,
                briefing_id=briefing_id,
                ttl_days=ttl_days,
            )

        return {
            "briefing_id": briefing_id,
            "path": str(target_path),
            "date": eff_date,
            "profile": eff_profile,
            "title": eff_title,
            "url_count": len(urls),
            "marked_seen": marked_count,
        }

    def _read_entry_meta(self, path: Path) -> dict[str, Any]:
        briefing_id = path.stem
        try:
            text = path.read_text(encoding="utf-8-sig")
        except OSError:
            return {}
        fm, body, _ = _parse_frontmatter(text)
        raw_date = fm.get("date")
        parsed_date = _parse_date_str(raw_date)
        if parsed_date is None and _DATE_RE.match(briefing_id[:10]):
            parsed_date = _parse_date_str(briefing_id[:10])
        if parsed_date is None:
            try:
                parsed_date = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).date()
            except OSError:
                parsed_date = _now_utc().date()
        eff_profile = str(fm.get("profile") or "default").strip() or "default"
        eff_title = str(fm.get("title") or "").strip() or self._derive_title(
            body, eff_profile, parsed_date.isoformat()
        )
        urls = fm.get("item_urls")
        if isinstance(urls, list) and urls:
            url_count = len(urls)
        else:
            url_count = len(_extract_urls(body))
        try:
            size_bytes = path.stat().st_size
        except OSError:
            size_bytes = len(text.encode("utf-8"))
        return {
            "briefing_id": briefing_id,
            "path": str(path),
            "date": parsed_date.isoformat(),
            "_date_obj": parsed_date,
            "profile": eff_profile,
            "title": eff_title,
            "url_count": url_count,
            "size_bytes": size_bytes,
            "_body": body,
        }

    def list_briefings(
        self,
        days: int | None = None,
        profile: str | None = None,
    ) -> list[dict[str, Any]]:
        """List archived briefings newest first, optionally filtered by days and profile."""
        if not self.briefings_dir.is_dir():
            return []
        cutoff_date = (
            (_now_utc() - timedelta(days=int(days))).date()
            if (days is not None and days > 0)
            else None
        )
        profile_filter = profile.strip().lower() if (profile and profile.strip()) else None
        records: list[dict[str, Any]] = []

        for md_path in self.briefings_dir.glob("*.md"):
            if not md_path.is_file():
                continue
            info = self._read_entry_meta(md_path)
            if not info:
                continue
            if cutoff_date is not None and info["_date_obj"] < cutoff_date:
                continue
            if profile_filter and info["profile"].lower() != profile_filter:
                continue
            records.append(info)

        records.sort(key=lambda r: (r["date"], r["briefing_id"]), reverse=True)
        return [
            {
                "briefing_id": r["briefing_id"],
                "path": r["path"],
                "date": r["date"],
                "profile": r["profile"],
                "title": r["title"],
                "url_count": r["url_count"],
                "size_bytes": r["size_bytes"],
            }
            for r in records
        ]

    def read(self, briefing_id: str) -> SignalDetail:
        """Read a single archived briefing as a SignalDetail."""
        bid = self._validate_briefing_id(briefing_id, allow_fragment=True)
        path = self.briefings_dir / f"{bid}.md"
        if not path.is_file():
            raise RadarError(
                "not_found",
                f"Briefing '{bid}' not found in archive.",
                source="history",
            )
        try:
            full_text = path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise RadarError(
                "internal_error",
                f"Failed to read briefing '{bid}': {exc}",
                source="history",
            ) from exc

        fm, body, _ = _parse_frontmatter(full_text)
        eff_profile = str(fm.get("profile") or "default").strip() or "default"
        parsed_date = _parse_date_str(fm.get("date"))
        if parsed_date is None and _DATE_RE.match(bid[:10]):
            parsed_date = _parse_date_str(bid[:10])
        eff_date = parsed_date.isoformat() if parsed_date is not None else None
        eff_title = str(fm.get("title") or "").strip() or self._derive_title(
            body, eff_profile, eff_date or ""
        )
        return SignalDetail(
            id=f"history:{bid}",
            source="history",
            title=eff_title,
            url=path.resolve().as_uri(),
            published_at=eff_date,
            content_type="briefing",
            tags=["history", eff_profile],
            markdown=full_text,
        )

    def search(
        self,
        query: str,
        *,
        days: int = 30,
        profile: str | None = None,
        limit: int = 10,
    ) -> list[SignalItem]:
        """Pure-Python BM25 section search across archived briefings."""
        clean_query = (query or "").strip()
        if not clean_query or limit <= 0 or not self.briefings_dir.is_dir():
            return []

        cutoff_date = (
            (_now_utc() - timedelta(days=int(days))).date()
            if (days is not None and days > 0)
            else None
        )
        profile_filter = profile.strip().lower() if (profile and profile.strip()) else None

        docs: list[dict[str, Any]] = []
        for md_path in sorted(self.briefings_dir.glob("*.md")):
            if not md_path.is_file():
                continue
            info = self._read_entry_meta(md_path)
            if not info:
                continue
            if cutoff_date is not None and info["_date_obj"] < cutoff_date:
                continue
            if profile_filter and info["profile"].lower() != profile_filter:
                continue
            sections = _split_sections(info["_body"], info["title"])
            for sec_idx, (heading, sec_body) in enumerate(sections, start=1):
                combined = f"{heading}\n{sec_body}"
                tokens = _bm25_tokens(combined)
                docs.append(
                    {
                        "briefing_id": info["briefing_id"],
                        "path": md_path.resolve(),
                        "date": info["date"],
                        "date_ord": info["_date_obj"].toordinal(),
                        "profile": info["profile"],
                        "sec_idx": sec_idx,
                        "heading": heading,
                        "body": sec_body,
                        "text_lower": combined.lower(),
                        "tf": Counter(tokens),
                        "dl": len(tokens),
                        "fp": title_fingerprint(heading),
                    }
                )

        if not docs:
            return []

        query_lower = clean_query.lower()
        query_tokens = _bm25_tokens(clean_query)
        unique_q_tokens = list(dict.fromkeys(query_tokens))
        num_docs = len(docs)
        avgdl = sum(d["dl"] for d in docs) / num_docs if num_docs else 1.0
        if avgdl <= 0:
            avgdl = 1.0

        df_map: dict[str, int] = {
            tok: sum(1 for d in docs if d["tf"].get(tok, 0) > 0)
            for tok in unique_q_tokens
        }
        idf_map: dict[str, float] = {
            tok: math.log(1.0 + (num_docs - df + 0.5) / (df + 0.5))
            for tok, df in df_map.items()
        }

        scored: list[tuple[float, dict[str, Any]]] = []
        for doc in docs:
            tf_counter: Counter[str] = doc["tf"]
            dl = doc["dl"]
            score = 0.0
            for tok in unique_q_tokens:
                tf = tf_counter.get(tok, 0)
                if tf <= 0:
                    continue
                denom = tf + _BM25_K1 * (1.0 - _BM25_B + _BM25_B * dl / avgdl)
                score += idf_map[tok] * (tf * (_BM25_K1 + 1.0)) / denom

            phrase_hit = query_lower in doc["text_lower"]
            if phrase_hit:
                score += 1.5 + 0.25 * score

            if score > 0.0:
                scored.append((score, doc))

        if not scored:
            return []

        scored.sort(
            key=lambda pair: (-pair[0], -pair[1]["date_ord"], pair[1]["briefing_id"], pair[1]["sec_idx"])
        )
        max_score = scored[0][0]
        results: list[SignalItem] = []

        for score, doc in scored[:limit]:
            urls = _extract_urls(doc["body"])
            primary_url = urls[0] if urls else doc["path"].as_uri()
            norm_score = round(min(100.0, max(0.0, 100.0 * score / max_score)), 1)
            snippet = _build_snippet(doc["body"], clean_query, unique_q_tokens, _SNIPPET_MAX_CHARS)
            results.append(
                SignalItem(
                    id=f"history:{doc['briefing_id']}#{doc['sec_idx']}",
                    source="history",
                    title=f"[{doc['date']}] {doc['heading']}",
                    url=primary_url,
                    canonical_url=canonicalize_url(primary_url),
                    published_at=doc["date"],
                    content_type="briefing_section",
                    summary=snippet,
                    tags=["history", doc["profile"]],
                    signal_score=norm_score,
                    matched_sources=["history"],
                    extra={
                        "briefing_id": doc["briefing_id"],
                        "file_path": str(doc["path"]),
                        "section": doc["heading"],
                        "bm25": round(score, 4),
                    },
                )
            )

        return results
