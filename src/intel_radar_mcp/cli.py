"""Command-line interface for Intel Radar MCP tools."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import delivery, server, wizard
from .config import ConfigManager
from .models import RadarError
from .state import _atomic_write_text


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:
                pass


def _parse_csv_sources(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    return parts or None


def _err_envelope(code: str, message: str, source: str | None = None) -> dict[str, Any]:
    return {
        "ok": False,
        "error": {
            "code": code,
            "message": message,
            "source": source,
            "status_code": None,
            "url": None,
        },
    }


def _read_markdown_input(file_path: str | None, *, allow_stdin: bool = True) -> str:
    if file_path:
        path = Path(file_path)
        if not path.is_file():
            raise RadarError("not_found", f"Input file not found: {path}")
        return path.read_text(encoding="utf-8-sig")
    if allow_stdin and not sys.stdin.isatty():
        return sys.stdin.read()
    raise RadarError("invalid_argument", "Provide --file PATH or pipe Markdown via stdin.")


def build_parser() -> argparse.ArgumentParser:
    """Build and return the CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="intel-radar-cli",
        description="Query unified cross-platform intelligence signals via Intel Radar.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_sources = subparsers.add_parser(
        "sources",
        help="List registered sources, presets, capabilities, and safe env status.",
    )
    disabled_group = p_sources.add_mutually_exclusive_group()
    disabled_group.add_argument(
        "--include-disabled",
        dest="include_disabled",
        action="store_true",
        default=True,
        help="Include disabled sources in output (default).",
    )
    disabled_group.add_argument(
        "--enabled-only",
        dest="include_disabled",
        action="store_false",
        help="Show only currently enabled sources.",
    )

    p_radar = subparsers.add_parser(
        "radar",
        help="Fetch, deduplicate, score, and rank cross-platform signals.",
    )
    p_radar.add_argument(
        "--preset",
        default="ai-radar",
        help="Preset name (default: ai-radar).",
    )
    p_radar.add_argument(
        "--sources",
        default=None,
        help="Comma-separated source specs overriding --preset (e.g. x:ai-ml,hn,hf:papers).",
    )
    p_radar.add_argument(
        "--topic",
        default=None,
        help="Optional topic filter (e.g. ai-ml, tech-development).",
    )
    p_radar.add_argument(
        "--hours",
        type=int,
        default=48,
        help="Recency window in hours (default: 48).",
    )
    p_radar.add_argument(
        "--min-signal",
        type=float,
        default=25,
        help="Minimum normalized signal_score threshold (default: 25).",
    )
    p_radar.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Maximum ranked items to return (default: 20).",
    )
    p_radar.add_argument(
        "--cross-source-only",
        action="store_true",
        help="Keep only signals matched across 2 or more sources.",
    )
    p_radar.add_argument(
        "--force-refresh",
        action="store_true",
        help="Bypass disk cache and fetch live upstream data.",
    )
    p_radar.add_argument(
        "--exclude-seen",
        action="store_true",
        help="Exclude previously seen items from the given --seen-scope before slicing to --limit.",
    )
    p_radar.add_argument(
        "--seen-scope",
        default="default",
        help="Seen ledger scope name (default: default).",
    )
    p_radar.add_argument(
        "--mark-seen",
        action="store_true",
        help="Record returned items as seen in --seen-scope.",
    )

    p_feed = subparsers.add_parser(
        "feed",
        help="Fetch a feed directly from a single intel source.",
    )
    p_feed.add_argument("source", help="Registered source name (e.g. x, hn, bsky, hf).")
    p_feed.add_argument(
        "--category",
        default=None,
        help="Optional source-specific category, topic slug, tag, alias, or board.",
    )
    p_feed.add_argument(
        "--content-type",
        default="all",
        help="Content type filter (default: all).",
    )
    p_feed.add_argument(
        "--timeframe",
        default="daily",
        help="Timeframe filter, e.g. daily, weekly, monthly (default: daily).",
    )
    p_feed.add_argument(
        "--min-score",
        type=float,
        default=0,
        help="Minimum normalized signal_score threshold (default: 0).",
    )
    p_feed.add_argument(
        "--pages",
        type=int,
        default=2,
        help="Number of listing pages to scan (default: 2).",
    )
    p_feed.add_argument(
        "--limit",
        type=int,
        default=15,
        help="Maximum items to return (default: 15).",
    )
    p_feed.add_argument(
        "--sort-by",
        default="score",
        help="Sort order (default: score).",
    )
    p_feed.add_argument(
        "--force-refresh",
        action="store_true",
        help="Bypass disk cache and fetch live upstream data.",
    )
    p_feed.add_argument(
        "--exclude-seen",
        action="store_true",
        help="Exclude previously seen items from the given --seen-scope before slicing to --limit.",
    )
    p_feed.add_argument(
        "--seen-scope",
        default="default",
        help="Seen ledger scope name (default: default).",
    )
    p_feed.add_argument(
        "--mark-seen",
        action="store_true",
        help="Record returned items as seen in --seen-scope.",
    )

    p_search = subparsers.add_parser(
        "search",
        help="Search across search-capable intel sources (or explicit history).",
    )
    p_search.add_argument("query", help="Search query string.")
    p_search.add_argument(
        "--sources",
        default=None,
        help="Comma-separated source names/specs to search (e.g. hn,history).",
    )
    p_search.add_argument(
        "--topic",
        default=None,
        help="Optional topic filter.",
    )
    p_search.add_argument(
        "--days",
        type=int,
        default=7,
        help="Lookback window in days (default: 7).",
    )
    p_search.add_argument(
        "--min-score",
        type=float,
        default=0,
        help="Minimum normalized signal_score threshold (default: 0).",
    )
    p_search.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Maximum items to return (default: 20).",
    )
    p_search.add_argument(
        "--force-refresh",
        action="store_true",
        help="Bypass disk cache and fetch live upstream data.",
    )

    p_author = subparsers.add_parser(
        "author",
        help="Fetch profile metadata and recent items for an author or channel.",
    )
    p_author.add_argument(
        "source",
        help="Source name supporting author lookup (e.g. x, bsky, substack, youtube, github).",
    )
    p_author.add_argument("handle", help="Author handle, alias, repo, or channel ID.")
    p_author.add_argument(
        "--min-score",
        type=float,
        default=0,
        help="Minimum normalized signal_score threshold (default: 0).",
    )
    p_author.add_argument(
        "--limit",
        type=int,
        default=15,
        help="Maximum items to return (default: 15).",
    )
    p_author.add_argument(
        "--force-refresh",
        action="store_true",
        help="Bypass disk cache and fetch live upstream data.",
    )

    p_read = subparsers.add_parser(
        "read",
        help="Read full Markdown content, transcript, comments, or archived briefing.",
    )
    p_read.add_argument("url_or_id", help="Public URL or source-specific item ID.")
    p_read.add_argument(
        "--source",
        default=None,
        help="Optional explicit source name to force a reader.",
    )
    p_read.add_argument(
        "--no-comments",
        action="store_true",
        help="Skip fetching comments or replies.",
    )
    p_read.add_argument(
        "--max-chars",
        type=int,
        default=24000,
        help="Maximum Markdown characters to return (default: 24000).",
    )
    p_read.add_argument(
        "--force-refresh",
        action="store_true",
        help="Bypass disk cache and fetch live upstream data.",
    )

    # seen
    p_seen = subparsers.add_parser(
        "seen",
        help="Inspect or manage the persistent seen-signal deduplication ledger.",
    )
    seen_sub = p_seen.add_subparsers(dest="seen_action", required=True)

    p_seen_list = seen_sub.add_parser("list", help="List recorded seen entries.")
    p_seen_list.add_argument("--scope", default=None, help="Filter by scope name.")
    p_seen_list.add_argument("--days", type=int, default=None, help="Lookback window in days.")

    p_seen_mark = seen_sub.add_parser("mark", help="Mark URLs or IDs as seen.")
    p_seen_mark.add_argument("--scope", default="default", help="Scope name (default: default).")
    p_seen_mark.add_argument("--briefing-id", default=None, help="Optional briefing ID tag.")
    p_seen_mark.add_argument("targets", nargs="*", help="URLs or signal IDs to mark seen.")

    p_seen_clear = seen_sub.add_parser("clear", help="Clear seen entries.")
    p_seen_clear.add_argument("--scope", default=None, help="Scope name to clear (default: all).")
    p_seen_clear.add_argument(
        "--older-than-days",
        type=float,
        default=None,
        help="Only remove entries older than this many days.",
    )

    # history
    p_hist = subparsers.add_parser(
        "history",
        help="Save, list, search, and show archived Markdown briefings.",
    )
    hist_sub = p_hist.add_subparsers(dest="history_action", required=True)

    p_hist_save = hist_sub.add_parser("save", help="Save a Markdown briefing to local archive.")
    p_hist_save.add_argument("--file", default=None, help="Path to Markdown file (stdin if omitted).")
    p_hist_save.add_argument("--profile", default="default", help="Profile label (default: default).")
    p_hist_save.add_argument("--date", default=None, help="Override briefing date (YYYY-MM-DD).")
    p_hist_save.add_argument("--title", default=None, help="Override briefing title.")
    p_hist_save.add_argument(
        "--mark-seen",
        action="store_true",
        help="Mark extracted URLs as seen in the briefing profile scope.",
    )

    p_hist_list = hist_sub.add_parser("list", help="List archived briefings newest first.")
    p_hist_list.add_argument("--days", type=int, default=30, help="Lookback window in days (default: 30).")
    p_hist_list.add_argument("--profile", default=None, help="Filter by profile name.")

    p_hist_search = hist_sub.add_parser("search", help="BM25 search over archived briefing sections.")
    p_hist_search.add_argument("query", help="Search query (English, Chinese, or mixed).")
    p_hist_search.add_argument("--days", type=int, default=30, help="Lookback window in days (default: 30).")
    p_hist_search.add_argument("--profile", default=None, help="Filter by profile name.")
    p_hist_search.add_argument("--limit", type=int, default=10, help="Maximum hits (default: 10).")

    p_hist_show = hist_sub.add_parser("show", help="Show a single archived briefing.")
    p_hist_show.add_argument("briefing_id", help="Briefing ID (with or without history: prefix).")

    # init
    subparsers.add_parser(
        "init",
        help="Run the interactive, secret-safe subscription setup wizard.",
    )

    # config
    p_cfg = subparsers.add_parser(
        "config",
        help="Validate, inspect, or update subscriptions.json safely.",
    )
    cfg_sub = p_cfg.add_subparsers(dest="config_action", required=True)
    cfg_sub.add_parser("validate", help="Validate subscriptions.json.")
    cfg_sub.add_parser("show", aliases=["summary"], help="Show secret-free config summary.")

    p_cfg_repo = cfg_sub.add_parser("add-repo", help="Add a GitHub owner/repo to github_repos.")
    p_cfg_repo.add_argument("repo", help="Repository slug in owner/repo format.")

    p_cfg_rss = cfg_sub.add_parser("add-rss", help="Add or update a custom RSS/Atom feed.")
    p_cfg_rss.add_argument("alias", help="Feed alias key.")
    p_cfg_rss.add_argument("url", help="Public http(s):// RSS/Atom URL.")
    p_cfg_rss.add_argument("--name", default=None, help="Optional display name.")

    p_cfg_preset = cfg_sub.add_parser("add-preset", help="Add or update a preset bundle.")
    p_cfg_preset.add_argument("name", help="Preset name.")
    p_cfg_preset.add_argument("csv_specs", help="Comma-separated source specs.")

    # export
    p_export = subparsers.add_parser(
        "export",
        help="Export a briefing or radar preset to md, standalone html, or json.",
    )
    export_src = p_export.add_mutually_exclusive_group()
    export_src.add_argument("--file", "--input", dest="file", default=None, help="Input Markdown file path.")
    export_src.add_argument("--latest", action="store_true", help="Export the latest archived briefing.")
    export_src.add_argument("--preset", default=None, help="Fetch a radar preset and export its digest.")
    p_export.add_argument(
        "--format",
        choices=("md", "html", "json"),
        default="md",
        help="Output format (default: md).",
    )
    p_export.add_argument("--out", "--output", dest="out", default=None, help="Output file path (atomic UTF-8 write).")
    p_export.add_argument("--title", default="Intel Radar Briefing", help="Exported briefing title.")

    # push
    p_push = subparsers.add_parser(
        "push",
        help="Push a Markdown briefing to Feishu, DingTalk, Slack, or Email using env vars.",
    )
    p_push.add_argument(
        "--target",
        required=True,
        choices=("feishu", "dingtalk", "slack", "email"),
        help="Delivery target channel.",
    )
    push_src = p_push.add_mutually_exclusive_group()
    push_src.add_argument("--file", default=None, help="Input Markdown file path (stdin if omitted).")
    push_src.add_argument("--latest", action="store_true", help="Push the latest archived briefing.")
    p_push.add_argument("--title", default="Intel Radar Briefing", help="Message/email title.")
    p_push.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview redacted endpoint and payload without making network requests.",
    )

    return parser


def _dispatch_config(args: argparse.Namespace) -> dict[str, Any]:
    cfg_mgr = ConfigManager()
    action = args.config_action
    if action == "validate":
        path = cfg_mgr.config_path
        if path.is_file():
            try:
                raw_data = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError) as exc:
                return {
                    "ok": False,
                    "valid": False,
                    "config_path": str(path),
                    "config_exists": True,
                    "errors": [f"Failed to parse {path}: {exc}"],
                }
            valid, errors = wizard.validate_subscriptions(raw_data)
            return {
                "ok": valid,
                "valid": valid,
                "config_path": str(path),
                "config_exists": True,
                "errors": errors,
            }
        valid, errors = wizard.validate_subscriptions(cfg_mgr.get())
        return {
            "ok": valid,
            "valid": valid,
            "config_path": str(path),
            "config_exists": False,
            "errors": errors,
        }
    if action in ("show", "summary"):
        return wizard.show_config_summary(cfg_mgr)
    if action == "add-repo":
        return wizard.add_github_repo(cfg_mgr, args.repo)
    if action == "add-rss":
        return wizard.add_rss_feed(cfg_mgr, args.alias, args.url, name=args.name)
    if action == "add-preset":
        specs = _parse_csv_sources(args.csv_specs) or []
        return wizard.add_preset(cfg_mgr, args.name, specs)
    return _err_envelope("invalid_argument", f"Unknown config action: {action}")


async def _dispatch(args: argparse.Namespace) -> dict[str, Any]:
    try:
        if args.command == "sources":
            return await server.list_sources(include_disabled=args.include_disabled)
        if args.command == "radar":
            return await server.get_radar(
                preset=args.preset,
                sources=_parse_csv_sources(args.sources),
                topic=args.topic,
                hours=args.hours,
                min_signal=args.min_signal,
                limit=args.limit,
                cross_source_only=args.cross_source_only,
                force_refresh=args.force_refresh,
                exclude_seen=args.exclude_seen,
                seen_scope=args.seen_scope,
                mark_seen=args.mark_seen,
            )
        if args.command == "feed":
            return await server.get_source_feed(
                source=args.source,
                category=args.category,
                content_type=args.content_type,
                timeframe=args.timeframe,
                min_score=args.min_score,
                pages=args.pages,
                limit=args.limit,
                sort_by=args.sort_by,
                force_refresh=args.force_refresh,
                exclude_seen=args.exclude_seen,
                seen_scope=args.seen_scope,
                mark_seen=args.mark_seen,
            )
        if args.command == "search":
            return await server.search_signals(
                query=args.query,
                sources=_parse_csv_sources(args.sources),
                topic=args.topic,
                days=args.days,
                min_score=args.min_score,
                limit=args.limit,
                force_refresh=args.force_refresh,
            )
        if args.command == "author":
            return await server.get_author(
                source=args.source,
                handle=args.handle,
                min_score=args.min_score,
                limit=args.limit,
                force_refresh=args.force_refresh,
            )
        if args.command == "read":
            return await server.read_signal(
                url_or_id=args.url_or_id,
                source=args.source,
                include_comments=not args.no_comments,
                max_chars=args.max_chars,
                force_refresh=args.force_refresh,
            )
        if args.command == "seen":
            engine = server._get_engine()
            cfg = engine.config.get()
            ttl_days = int((cfg.get("state") or {}).get("seen_ttl_days", 30))
            if args.seen_action == "list":
                entries = engine.seen.list_entries(scope=args.scope, days=args.days)
                return {"ok": True, "data": entries, "count": len(entries)}
            if args.seen_action == "mark":
                if not args.targets:
                    return _err_envelope("invalid_argument", "Provide at least one URL or ID to mark seen.")
                marked = engine.seen.mark_seen(
                    args.targets,
                    scope=args.scope,
                    briefing_id=args.briefing_id,
                    ttl_days=ttl_days,
                )
                return {"ok": True, "scope": args.scope, "marked": marked}
            if args.seen_action == "clear":
                removed = engine.seen.clear(
                    scope=args.scope,
                    older_than_days=args.older_than_days,
                )
                return {"ok": True, "scope": args.scope, "removed": removed}
        if args.command == "history":
            engine = server._get_engine()
            cfg = engine.config.get()
            ttl_days = int((cfg.get("state") or {}).get("seen_ttl_days", 30))
            if args.history_action == "save":
                markdown = _read_markdown_input(args.file, allow_stdin=True)
                res = engine.archive.save(
                    markdown,
                    profile=args.profile,
                    date_str=args.date,
                    title=args.title,
                    mark_seen_ledger=engine.seen if args.mark_seen else None,
                    seen_scope=args.profile,
                    ttl_days=ttl_days,
                )
                return {"ok": True, "data": res}
            if args.history_action == "list":
                entries = engine.archive.list_briefings(days=args.days, profile=args.profile)
                return {"ok": True, "data": entries, "count": len(entries)}
            if args.history_action == "search":
                hits = engine.archive.search(
                    args.query,
                    days=args.days,
                    profile=args.profile,
                    limit=args.limit,
                )
                return {"ok": True, "data": [h.to_dict() for h in hits], "count": len(hits)}
            if args.history_action == "show":
                detail = engine.archive.read(args.briefing_id)
                return {"ok": True, "data": detail.to_dict()}
        if args.command == "config":
            return _dispatch_config(args)
        if args.command == "export":
            engine = server._get_engine()
            meta_dict: dict[str, Any] | None = None
            title = args.title
            if args.file:
                md_text = _read_markdown_input(args.file, allow_stdin=False)
            elif args.latest:
                briefings = engine.archive.list_briefings()
                if not briefings:
                    return _err_envelope("not_found", "No archived briefings found.", source="history")
                detail = engine.archive.read(briefings[0]["briefing_id"])
                md_text = detail.markdown
                if title == "Intel Radar Briefing" and detail.title:
                    title = detail.title
                meta_dict = {"briefing_id": briefings[0]["briefing_id"], "date": detail.published_at}
            elif args.preset:
                items, meta = await engine.get_radar(preset=args.preset)
                md_text = delivery.render_radar_markdown(
                    [it.to_dict() for it in items],
                    title=title,
                )
                meta_dict = meta.to_dict()
            else:
                return _err_envelope(
                    "invalid_argument",
                    "Specify one of --file/--input, --latest, or --preset.",
                )
            exported = delivery.export_briefing(
                md_text,
                fmt=args.format,
                title=title,
                meta=meta_dict,
            )
            if args.out:
                out_path = Path(args.out)
                _atomic_write_text(out_path, exported)
                return {"ok": True, "out": str(out_path), "format": args.format}
            return {"ok": True, "format": args.format, "title": title, "content": exported}
        if args.command == "push":
            if args.latest:
                engine = server._get_engine()
                briefings = engine.archive.list_briefings()
                if not briefings:
                    return _err_envelope("not_found", "No archived briefings found.", source="history")
                detail = engine.archive.read(briefings[0]["briefing_id"])
                md_text = detail.markdown
            else:
                md_text = _read_markdown_input(args.file, allow_stdin=True)
            return await delivery.push_briefing(
                md_text,
                target=args.target,
                title=args.title,
                dry_run=args.dry_run,
            )
        return _err_envelope("invalid_argument", f"Unknown command: {args.command}")
    except RadarError as exc:
        return {"ok": False, "error": exc.to_dict()}
    except Exception as exc:
        return _err_envelope("internal_error", f"{type(exc).__name__}: {exc}")
    finally:
        await server._close_engine()


def main(argv: Sequence[str] | None = None) -> int:
    """Execute the CLI and return 0 on success or 1 on error."""
    _configure_stdio_utf8()
    server._configure_logging()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "init":
        result = wizard.run_interactive_wizard(ConfigManager())
        return 0 if result.get("ok") else 1
    envelope = asyncio.run(_dispatch(args))
    if args.command == "export" and args.out and envelope.get("ok"):
        print(json.dumps(envelope, ensure_ascii=False))
    else:
        print(json.dumps(envelope, ensure_ascii=False, indent=2))
    return 0 if envelope.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
