"""Command-line interface for Intel Radar MCP tools."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from typing import Any

from . import server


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

    p_search = subparsers.add_parser(
        "search",
        help="Search across search-capable intel sources.",
    )
    p_search.add_argument("query", help="Search query string.")
    p_search.add_argument(
        "--sources",
        default=None,
        help="Comma-separated source names/specs to search.",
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
    p_author.add_argument("source", help="Source name supporting author lookup (e.g. x, bsky, substack, youtube).")
    p_author.add_argument("handle", help="Author handle, alias, or channel ID.")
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
        help="Read full Markdown content, transcript, or comments for a signal.",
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

    return parser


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
        return {
            "ok": False,
            "error": {
                "code": "invalid_argument",
                "message": f"Unknown command: {args.command}",
                "source": None,
                "status_code": None,
                "url": None,
            },
        }
    finally:
        await server._close_engine()


def main(argv: Sequence[str] | None = None) -> int:
    """Execute the CLI and return 0 on success or 1 on error."""
    _configure_stdio_utf8()
    server._configure_logging()
    parser = build_parser()
    args = parser.parse_args(argv)
    envelope = asyncio.run(_dispatch(args))
    print(json.dumps(envelope, ensure_ascii=False, indent=2))
    return 0 if envelope.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
