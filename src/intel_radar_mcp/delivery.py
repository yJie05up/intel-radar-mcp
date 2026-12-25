"""Deterministic briefing rendering, safe HTML/JSON export, webhook signing, and delivery."""

from __future__ import annotations

import asyncio
import base64
from collections import Counter, defaultdict
from collections.abc import Iterable
from contextlib import contextmanager
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import hashlib
import hmac
import html
import json
import logging
import os
import re
import smtplib
import ssl
import threading
import time
from typing import Any, Iterator
from urllib.parse import parse_qsl, quote_plus, urlsplit, urlunsplit

import httpx

_VALID_EXPORT_FORMATS: frozenset[str] = frozenset({"md", "html", "json"})
_VALID_PUSH_TARGETS: frozenset[str] = frozenset({"feishu", "dingtalk", "slack", "email"})
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_WS_RUN_RE = re.compile(r"\s+")
_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")
_HR_RE = re.compile(r"^\s*(?:-\s*){3,}$|^\s*(?:\*\s*){3,}$|^\s*(?:_\s*){3,}$")
_UL_ITEM_RE = re.compile(r"^\s*[-*+]\s+(.*)$")
_OL_ITEM_RE = re.compile(r"^\s*\d+[.)]\s+(.*)$")
_BQ_RE = re.compile(r"^\s*>\s?(.*)$")
_FENCE_OPEN_RE = re.compile(r"^\s*```([A-Za-z0-9_+-]*)\s*$")
_FENCE_CLOSE_RE = re.compile(r"^\s*```\s*$")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"')\]\}]+")

_SLACK_MAX_SECTION_CHARS = 2900
_FEISHU_MAX_CHARS = 20000
_DINGTALK_MAX_CHARS = 18000


def _is_safe_http_url(raw: str | None) -> bool:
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


def _clean_single_line(text: Any, max_len: int | None = None) -> str:
    compact = _WS_RUN_RE.sub(" ", str(text or "")).strip()
    if max_len is not None and len(compact) > max_len:
        return compact[: max(0, max_len - 3)].rstrip() + "..."
    return compact


def _escape_md_label(text: str) -> str:
    return text.replace("[", "\\[").replace("]", "\\]")


def _format_signal_bullet(item: dict[str, Any]) -> str:
    title = _clean_single_line(item.get("title") or item.get("url") or "Untitled")
    url = str(item.get("url") or "").strip()
    discussion_url = str(item.get("discussion_url") or "").strip()

    if _is_safe_http_url(url):
        headline = f"[{_escape_md_label(title)}]({url})"
    else:
        headline = title

    if (
        _is_safe_http_url(discussion_url)
        and discussion_url.rstrip("/") != url.rstrip("/")
    ):
        headline = f"{headline} ([Discussion]({discussion_url}))"

    meta_parts: list[str] = []
    matched = item.get("matched_sources")
    source = _clean_single_line(item.get("source") or "unknown")
    if isinstance(matched, list) and len(matched) >= 2:
        meta_parts.append("sources: " + ", ".join(_clean_single_line(s) for s in matched if s))
    else:
        meta_parts.append(f"source: {source}")

    consensus = int(item.get("consensus_count") or 1)
    if consensus >= 2:
        meta_parts.append(f"consensus: {consensus}")

    raw_score = item.get("signal_score")
    if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
        meta_parts.append(f"score: {float(raw_score):.1f}")

    author = _clean_single_line(item.get("author") or "")
    if author:
        meta_parts.append(f"author: {author}")

    line = f"- **{headline}** — {' · '.join(meta_parts)}"
    summary = _clean_single_line(item.get("summary") or "", max_len=260)
    if summary:
        line += f"\n  > {summary}"
    return line


def render_radar_markdown(
    items: list[dict[str, Any]],
    *,
    title: str = "Intel Radar Briefing",
    date_str: str | None = None,
) -> str:
    """Render a deterministic Markdown digest (zero LLM) highlighting consensus first."""
    eff_date = (
        date_str.strip()
        if isinstance(date_str, str) and date_str.strip()
        else datetime.now(timezone.utc).date().isoformat()
    )
    eff_title = _clean_single_line(title) or "Intel Radar Briefing"
    lines: list[str] = [
        f"# {eff_title}",
        "",
        f"_Date: {eff_date} | Items: {len(items)}_",
        "",
    ]

    if not items:
        lines.append("_No items matched._")
        return "\n".join(lines) + "\n"

    consensus_items: list[dict[str, Any]] = []
    by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for item in items:
        if not isinstance(item, dict):
            continue
        consensus = int(item.get("consensus_count") or 1)
        if consensus >= 2:
            consensus_items.append(item)
        else:
            src = _clean_single_line(item.get("source") or "other") or "other"
            by_source[src].append(item)

    def _sort_key(entry: dict[str, Any]) -> tuple[int, float, str]:
        consensus = int(entry.get("consensus_count") or 1)
        score = entry.get("signal_score")
        score_f = float(score) if isinstance(score, (int, float)) and not isinstance(score, bool) else 0.0
        return (-consensus, -score_f, _clean_single_line(entry.get("title") or "").lower())

    if consensus_items:
        lines.append("## Cross-Source Consensus")
        lines.append("")
        for item in sorted(consensus_items, key=_sort_key):
            lines.append(_format_signal_bullet(item))
            lines.append("")

    if by_source:
        lines.append("## By Source")
        lines.append("")
        for src in sorted(by_source):
            lines.append(f"### {src}")
            lines.append("")
            for item in sorted(by_source[src], key=_sort_key):
                lines.append(_format_signal_bullet(item))
                lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _render_inline(raw_text: str) -> str:
    """Escape text and safely render inline code, http(s) links, and **bold**."""
    placeholders: dict[str, str] = {}
    counter = 0

    def _stash(html_fragment: str) -> str:
        nonlocal counter
        token = f"\x00PH{counter}\x00"
        counter += 1
        placeholders[token] = html_fragment
        return token

    def _replace_code(match: re.Match[str]) -> str:
        return _stash(f"<code>{html.escape(match.group(1), quote=True)}</code>")

    text = _INLINE_CODE_RE.sub(_replace_code, raw_text)

    def _replace_link(match: re.Match[str]) -> str:
        label_raw = match.group(1)
        url_raw = match.group(2).strip()
        if label_raw in placeholders:
            label_html = label_raw
        else:
            label_html = _apply_bold(html.escape(label_raw, quote=True))
        if _is_safe_http_url(url_raw):
            safe_href = html.escape(url_raw, quote=True)
            return _stash(
                f'<a href="{safe_href}" target="_blank" rel="noopener noreferrer">{label_html}</a>'
            )
        # Reject javascript:, data:, vbscript:, file:, etc. — emit plain escaped label only.
        return _stash(label_html)

    def _apply_bold(escaped_text: str) -> str:
        return _BOLD_RE.sub(r"<strong>\1</strong>", escaped_text)

    text = _MD_LINK_RE.sub(_replace_link, text)
    text = html.escape(text, quote=True)
    text = _apply_bold(text)

    # Expand placeholders (loop covers links containing inline-code placeholders).
    for _ in range(3):
        replaced = False
        for token, frag in placeholders.items():
            if token in text:
                text = text.replace(token, frag)
                replaced = True
        if not replaced:
            break
    return text


_STANDALONE_CSS = """
:root {
  --bg: #f8fafc;
  --card: #ffffff;
  --text: #0f172a;
  --muted: #475569;
  --border: #e2e8f0;
  --accent: #2563eb;
  --code-bg: #f1f5f9;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 24px 16px 48px;
  background: var(--bg);
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans CJK SC", sans-serif;
  line-height: 1.65;
  -webkit-font-smoothing: antialiased;
}
main.briefing {
  max-width: 820px;
  margin: 0 auto;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 36px 40px;
  box-shadow: 0 1px 3px rgba(15, 23, 42, 0.05);
}
h1, h2, h3, h4 {
  color: var(--text);
  line-height: 1.3;
  margin-top: 1.6em;
  margin-bottom: 0.55em;
}
h1 {
  margin-top: 0;
  font-size: 1.75rem;
  border-bottom: 2px solid var(--border);
  padding-bottom: 0.45em;
}
h2 {
  font-size: 1.3rem;
  border-bottom: 1px solid var(--border);
  padding-bottom: 0.3em;
}
h3 { font-size: 1.08rem; color: #1e293b; }
h4 { font-size: 0.98rem; color: var(--muted); }
p { margin: 0.65em 0; }
a {
  color: var(--accent);
  text-decoration: none;
  border-bottom: 1px solid rgba(37, 99, 235, 0.25);
}
a:hover { border-bottom-color: var(--accent); }
ul, ol {
  margin: 0.5em 0 0.85em;
  padding-left: 1.5em;
}
li { margin: 0.38em 0; }
blockquote {
  margin: 0.65em 0;
  padding: 0.45em 0.9em;
  color: var(--muted);
  border-left: 3px solid var(--accent);
  background: #f8fafc;
  border-radius: 0 6px 6px 0;
}
code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", monospace;
  font-size: 0.9em;
  background: var(--code-bg);
  padding: 0.12em 0.35em;
  border-radius: 4px;
}
pre {
  background: #0f172a;
  color: #e2e8f0;
  padding: 14px 16px;
  border-radius: 8px;
  overflow-x: auto;
  margin: 0.9em 0;
}
pre code {
  background: transparent;
  color: inherit;
  padding: 0;
  font-size: 0.87em;
}
hr {
  border: 0;
  border-top: 1px solid var(--border);
  margin: 1.4em 0;
}
@media (max-width: 640px) {
  body { padding: 12px 10px 32px; }
  main.briefing { padding: 20px 18px; border-radius: 8px; }
  h1 { font-size: 1.4rem; }
}
@media print {
  body { background: #ffffff; padding: 0; }
  main.briefing { border: none; box-shadow: none; padding: 0; max-width: none; }
}
""".strip()


def markdown_to_standalone_html(
    markdown_text: str,
    *,
    title: str = "Intel Radar Briefing",
) -> str:
    """Convert Markdown into a safe, self-contained responsive HTML5 document (zero CDNs)."""
    lines = (markdown_text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    idx = 0
    total = len(lines)

    while idx < total:
        line = lines[idx]

        if not line.strip():
            idx += 1
            continue

        # Fenced code block
        fence_match = _FENCE_OPEN_RE.match(line)
        if fence_match:
            lang = fence_match.group(1)
            code_lines: list[str] = []
            idx += 1
            while idx < total and not _FENCE_CLOSE_RE.match(lines[idx]):
                code_lines.append(lines[idx])
                idx += 1
            if idx < total:
                idx += 1
            cls_attr = f' class="language-{html.escape(lang, quote=True)}"' if lang else ""
            escaped_code = html.escape("\n".join(code_lines), quote=True)
            out.append(f"<pre><code{cls_attr}>{escaped_code}</code></pre>")
            continue

        # Horizontal rule
        if _HR_RE.match(line):
            out.append("<hr>")
            idx += 1
            continue

        # Heading h1-h4
        heading_match = _HEADING_RE.match(line)
        if heading_match:
            level = len(heading_match.group(1))
            out.append(f"<h{level}>{_render_inline(heading_match.group(2))}</h{level}>")
            idx += 1
            continue

        # Blockquote
        bq_match = _BQ_RE.match(line)
        if bq_match:
            bq_lines: list[str] = []
            while idx < total:
                m = _BQ_RE.match(lines[idx])
                if not m:
                    break
                bq_lines.append(m.group(1))
                idx += 1
            inner = "<br>".join(_render_inline(b) for b in bq_lines)
            out.append(f"<blockquote><p>{inner}</p></blockquote>")
            continue

        # Unordered list
        if _UL_ITEM_RE.match(line):
            items_html: list[str] = []
            while idx < total:
                m = _UL_ITEM_RE.match(lines[idx])
                if not m:
                    break
                item_parts = [_render_inline(m.group(1))]
                idx += 1
                while idx < total and _BQ_RE.match(lines[idx]):
                    bqm = _BQ_RE.match(lines[idx])
                    if bqm is not None:
                        item_parts.append(
                            f"<blockquote><p>{_render_inline(bqm.group(1))}</p></blockquote>"
                        )
                    idx += 1
                items_html.append(f"<li>{''.join(item_parts)}</li>")
            out.append("<ul>" + "".join(items_html) + "</ul>")
            continue

        # Ordered list
        if _OL_ITEM_RE.match(line):
            items_html = []
            while idx < total:
                m = _OL_ITEM_RE.match(lines[idx])
                if not m:
                    break
                items_html.append(f"<li>{_render_inline(m.group(1))}</li>")
                idx += 1
            out.append("<ol>" + "".join(items_html) + "</ol>")
            continue

        # Paragraph
        para_lines: list[str] = []
        while idx < total:
            cur = lines[idx]
            if (
                not cur.strip()
                or _FENCE_OPEN_RE.match(cur)
                or _HR_RE.match(cur)
                or _HEADING_RE.match(cur)
                or _BQ_RE.match(cur)
                or _UL_ITEM_RE.match(cur)
                or _OL_ITEM_RE.match(cur)
            ):
                break
            para_lines.append(cur)
            idx += 1
        out.append("<p>" + "<br>".join(_render_inline(p) for p in para_lines) + "</p>")

    safe_title = html.escape(_clean_single_line(title) or "Intel Radar Briefing", quote=True)
    body_html = "\n".join(out)
    return (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{safe_title}</title>\n"
        f"<style>\n{_STANDALONE_CSS}\n</style>\n"
        "</head>\n"
        "<body>\n"
        '<main class="briefing">\n'
        f"{body_html}\n"
        "</main>\n"
        "</body>\n"
        "</html>\n"
    )


def export_briefing(
    markdown_text: str,
    *,
    fmt: str = "md",
    title: str = "Intel Radar Briefing",
    meta: dict[str, Any] | None = None,
) -> str:
    """Export a briefing as ``md``, ``html``, or ``json``."""
    norm_fmt = (fmt or "").strip().lower()
    if norm_fmt not in _VALID_EXPORT_FORMATS:
        raise ValueError(
            f"Unsupported export format {fmt!r}. Expected one of: {', '.join(sorted(_VALID_EXPORT_FORMATS))}."
        )
    if norm_fmt == "md":
        return markdown_text
    if norm_fmt == "html":
        return markdown_to_standalone_html(markdown_text, title=title)
    payload = {
        "title": title,
        "format": "json",
        "markdown": markdown_text,
        "meta": meta if meta is not None else {},
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def sign_feishu(timestamp: str, secret: str) -> str:
    """Compute Feishu custom bot webhook HMAC-SHA256 base64 signature."""
    key = f"{timestamp}\n{secret}".encode("utf-8")
    digest = hmac.new(key, b"", digestmod=hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def sign_dingtalk(timestamp_ms: str, secret: str) -> str:
    """Compute DingTalk custom bot webhook HMAC-SHA256 URL-encoded base64 signature."""
    key = secret.encode("utf-8")
    message = f"{timestamp_ms}\n{secret}".encode("utf-8")
    digest = hmac.new(key, message, digestmod=hashlib.sha256).digest()
    return quote_plus(base64.b64encode(digest).decode("utf-8"))


def redact_webhook_url(url: str) -> str:
    """Redact userinfo, query values, fragments, and token-like final path segments."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return "[REDACTED_URL]"
    if not parts.scheme or not parts.hostname:
        return "[REDACTED_URL]"

    host = parts.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port is not None else host

    path = parts.path
    if path:
        segments = path.split("/")
        for idx in range(len(segments) - 1, -1, -1):
            if segments[idx]:
                if len(segments[idx]) >= 12:
                    segments[idx] = "[REDACTED]"
                break
        path = "/".join(segments)

    query = ""
    if parts.query:
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        query = "&".join(f"{quote_plus(k)}=[REDACTED]" for k, _ in pairs)

    return urlunsplit((parts.scheme.lower(), netloc, path, query, ""))


def _redact_error_text(text: str, secrets: Iterable[str]) -> str:
    redacted = _URL_IN_TEXT_RE.sub(lambda m: redact_webhook_url(m.group(0)), text or "")
    for secret in secrets:
        if secret and len(secret) >= 4:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


_LOG_GUARD_LOCK = threading.Lock()
_LOG_GUARD_REFCOUNT = 0
_LOG_GUARD_SECRETS: Counter[str] = Counter()
_HTTP_LOGGER_NAMES: tuple[str, ...] = (
    "httpx",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
)


class _WebhookLogRedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            formatted = record.getMessage()
        except Exception:
            return True
        with _LOG_GUARD_LOCK:
            secrets = tuple(_LOG_GUARD_SECRETS.keys())
        redacted = _redact_error_text(formatted, secrets)
        if redacted != formatted:
            record.msg = redacted
            record.args = ()
        return True


_WEBHOOK_LOG_FILTER = _WebhookLogRedactingFilter()


@contextmanager
def _redact_http_logs(secrets: Iterable[str]) -> Iterator[None]:
    """Attach a ref-counted redacting filter to httpx/httpcore loggers during webhook POSTs."""
    global _LOG_GUARD_REFCOUNT
    clean_secrets = [s for s in secrets if s and len(s) >= 4]
    with _LOG_GUARD_LOCK:
        _LOG_GUARD_REFCOUNT += 1
        for sec in clean_secrets:
            _LOG_GUARD_SECRETS[sec] += 1
        if _LOG_GUARD_REFCOUNT == 1:
            for name in _HTTP_LOGGER_NAMES:
                logging.getLogger(name).addFilter(_WEBHOOK_LOG_FILTER)
    try:
        yield
    finally:
        with _LOG_GUARD_LOCK:
            for sec in clean_secrets:
                remaining = _LOG_GUARD_SECRETS.get(sec, 0) - 1
                if remaining <= 0:
                    _LOG_GUARD_SECRETS.pop(sec, None)
                else:
                    _LOG_GUARD_SECRETS[sec] = remaining
            _LOG_GUARD_REFCOUNT = max(0, _LOG_GUARD_REFCOUNT - 1)
            if _LOG_GUARD_REFCOUNT == 0:
                for name in _HTTP_LOGGER_NAMES:
                    logging.getLogger(name).removeFilter(_WEBHOOK_LOG_FILTER)


def _truncate_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    suffix = "\n\n... [truncated]"
    return text[: max(0, max_chars - len(suffix))].rstrip() + suffix


def _chunk_mrkdwn(text: str, max_chars: int = _SLACK_MAX_SECTION_CHARS) -> list[str]:
    cleaned = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        return ["(empty briefing)"]
    chunks: list[str] = []
    remaining = cleaned
    while len(remaining) > max_chars:
        split_at = remaining.rfind("\n", 0, max_chars + 1)
        if split_at <= 0:
            split_at = max_chars
        part = remaining[:split_at].rstrip()
        if not part:
            part = remaining[:max_chars]
            split_at = max_chars
        chunks.append(part)
        remaining = remaining[split_at:].lstrip("\n")
    if remaining:
        chunks.append(remaining)
    return chunks


def _extract_url_secrets(raw_url: str) -> list[str]:
    secrets: list[str] = []
    if not raw_url:
        return secrets
    secrets.append(raw_url)
    try:
        parts = urlsplit(raw_url)
    except ValueError:
        return secrets
    for _, val in parse_qsl(parts.query, keep_blank_values=False):
        if len(val) >= 4:
            secrets.append(val)
    if parts.path:
        for seg in reversed(parts.path.split("/")):
            if seg:
                if len(seg) >= 12:
                    secrets.append(seg)
                break
    return secrets


def _append_dingtalk_signature(url: str, timestamp_ms: str, secret: str) -> str:
    parts = urlsplit(url)
    sig = sign_dingtalk(timestamp_ms, secret)
    sig_q = f"timestamp={quote_plus(timestamp_ms)}&sign={sig}"
    new_query = f"{parts.query}&{sig_q}" if parts.query else sig_q
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def _build_feishu_payload(
    markdown_text: str,
    title: str,
    secret: str,
    *,
    mask_signature: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": title[:120]},
                "template": "blue",
            },
            "elements": [
                {
                    "tag": "markdown",
                    "content": _truncate_text(markdown_text, _FEISHU_MAX_CHARS),
                }
            ],
        },
    }
    if secret:
        ts = str(int(time.time()))
        payload["timestamp"] = ts
        payload["sign"] = "[REDACTED]" if mask_signature else sign_feishu(ts, secret)
    return payload


def _build_dingtalk_payload(markdown_text: str, title: str) -> dict[str, Any]:
    return {
        "msgtype": "markdown",
        "markdown": {
            "title": title[:100],
            "text": _truncate_text(markdown_text, _DINGTALK_MAX_CHARS),
        },
    }


def _build_slack_payload(markdown_text: str, title: str) -> dict[str, Any]:
    chunks = _chunk_mrkdwn(markdown_text, _SLACK_MAX_SECTION_CHARS)
    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": title[:150]},
        }
    ]
    for chunk in chunks:
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": chunk},
            }
        )
    return {
        "text": title[:150],
        "blocks": blocks,
    }


def _send_smtp_sync(
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    sender: str,
    recipients: list[str],
    subject: str,
    plain_text: str,
    html_text: str,
) -> None:
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg.attach(MIMEText(plain_text, "plain", "utf-8"))
    msg.attach(MIMEText(html_text, "html", "utf-8"))

    context = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=20, context=context) as smtp:
            if user:
                smtp.login(user, password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=20) as smtp:
            smtp.ehlo()
            smtp.starttls(context=context)
            smtp.ehlo()
            if user:
                smtp.login(user, password)
            smtp.send_message(msg)


async def push_briefing(
    markdown_text: str,
    *,
    target: str,
    title: str = "Intel Radar Briefing",
    dry_run: bool = False,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Push a briefing to Feishu, DingTalk, Slack, or Email using env vars strictly."""
    norm_target = (target or "").strip().lower()
    if norm_target not in _VALID_PUSH_TARGETS:
        return {
            "ok": False,
            "dry_run": dry_run,
            "target": norm_target,
            "error": (
                f"Unsupported push target {target!r}. "
                f"Expected one of: {', '.join(sorted(_VALID_PUSH_TARGETS))}."
            ),
        }

    eff_title = _clean_single_line(title) or "Intel Radar Briefing"

    if norm_target == "email":
        host = os.environ.get("SMTP_HOST", "").strip()
        raw_port = os.environ.get("SMTP_PORT", "587").strip() or "587"
        user = os.environ.get("SMTP_USER", "").strip()
        password = os.environ.get("SMTP_PASS", "")
        sender = os.environ.get("SMTP_FROM", "").strip()
        raw_to = os.environ.get("SMTP_TO", "")
        recipients = [addr.strip() for addr in raw_to.split(",") if addr.strip()]
        try:
            port = int(raw_port)
            if not (1 <= port <= 65535):
                raise ValueError("port out of range")
        except ValueError:
            return {
                "ok": False,
                "dry_run": dry_run,
                "target": norm_target,
                "error": f"Invalid SMTP_PORT value: {raw_port!r}.",
            }

        html_body = markdown_to_standalone_html(markdown_text, title=eff_title)
        endpoint = f"smtp://{host}:{port}" if host else "[NOT_SET]"
        preview = {
            "from": sender or "[NOT_SET]",
            "to": recipients,
            "subject": eff_title,
            "content_types": ["text/plain", "text/html"],
            "text_chars": len(markdown_text),
            "html_chars": len(html_body),
            "auth_configured": bool(user and password),
        }
        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "target": norm_target,
                "endpoint": endpoint,
                "payload_preview": preview,
            }

        missing = [
            name
            for name, val in (
                ("SMTP_HOST", host),
                ("SMTP_FROM", sender),
                ("SMTP_TO", recipients),
            )
            if not val
        ]
        if missing:
            return {
                "ok": False,
                "dry_run": False,
                "target": norm_target,
                "endpoint": endpoint,
                "error": f"Missing required environment variables: {', '.join(missing)}.",
            }

        try:
            await asyncio.to_thread(
                _send_smtp_sync,
                host=host,
                port=port,
                user=user,
                password=password,
                sender=sender,
                recipients=recipients,
                subject=eff_title,
                plain_text=markdown_text,
                html_text=html_body,
            )
        except Exception as exc:
            return {
                "ok": False,
                "dry_run": False,
                "target": norm_target,
                "endpoint": endpoint,
                "error": _redact_error_text(f"{type(exc).__name__}: {exc}", [password]),
            }
        return {
            "ok": True,
            "dry_run": False,
            "target": norm_target,
            "endpoint": endpoint,
            "recipients_count": len(recipients),
        }

    # Webhook targets: feishu, dingtalk, slack
    if norm_target == "feishu":
        raw_url = os.environ.get("FEISHU_WEBHOOK_URL", "").strip()
        secret = os.environ.get("FEISHU_WEBHOOK_SECRET", "").strip()
        env_name = "FEISHU_WEBHOOK_URL"
        preview = _build_feishu_payload(markdown_text, eff_title, secret, mask_signature=True)
        request_url = raw_url
        payload = _build_feishu_payload(markdown_text, eff_title, secret, mask_signature=False)
    elif norm_target == "dingtalk":
        raw_url = os.environ.get("DINGTALK_WEBHOOK_URL", "").strip()
        secret = os.environ.get("DINGTALK_WEBHOOK_SECRET", "").strip()
        env_name = "DINGTALK_WEBHOOK_URL"
        payload = _build_dingtalk_payload(markdown_text, eff_title)
        preview = {
            **payload,
            "signed": bool(secret),
        }
        request_url = raw_url
        if raw_url and secret:
            ts_ms = str(int(time.time() * 1000))
            request_url = _append_dingtalk_signature(raw_url, ts_ms, secret)
    else:  # slack
        raw_url = os.environ.get("SLACK_WEBHOOK_URL", "").strip()
        secret = ""
        env_name = "SLACK_WEBHOOK_URL"
        payload = _build_slack_payload(markdown_text, eff_title)
        preview = payload
        request_url = raw_url

    endpoint = redact_webhook_url(raw_url) if raw_url else "[NOT_SET]"
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "target": norm_target,
            "endpoint": endpoint,
            "payload_preview": preview,
        }

    if not raw_url:
        return {
            "ok": False,
            "dry_run": False,
            "target": norm_target,
            "endpoint": "[NOT_SET]",
            "error": f"Missing required environment variable: {env_name}.",
        }
    if not _is_safe_http_url(raw_url):
        return {
            "ok": False,
            "dry_run": False,
            "target": norm_target,
            "endpoint": endpoint,
            "error": f"Invalid webhook URL in {env_name}; expected http(s)://.",
        }

    owns_client = http_client is None
    client = http_client if http_client is not None else httpx.AsyncClient(timeout=20.0)
    secrets_to_scrub = [*_extract_url_secrets(raw_url), request_url, secret]
    try:
        with _redact_http_logs(secrets_to_scrub):
            resp = await client.post(request_url, json=payload)
        resp.raise_for_status()
        body_json: dict[str, Any] | None = None
        try:
            parsed = resp.json()
            if isinstance(parsed, dict):
                body_json = parsed
        except ValueError:
            body_json = None

        if norm_target == "feishu" and body_json is not None:
            code = body_json.get("code", body_json.get("StatusCode"))
            if code not in (None, 0):
                msg = body_json.get("msg") or body_json.get("StatusMessage") or f"code={code}"
                return {
                    "ok": False,
                    "dry_run": False,
                    "target": norm_target,
                    "endpoint": endpoint,
                    "status_code": resp.status_code,
                    "error": _redact_error_text(f"Feishu error: {msg}", secrets_to_scrub),
                }
        if norm_target == "dingtalk" and body_json is not None:
            errcode = body_json.get("errcode")
            if errcode not in (None, 0):
                errmsg = body_json.get("errmsg") or f"errcode={errcode}"
                return {
                    "ok": False,
                    "dry_run": False,
                    "target": norm_target,
                    "endpoint": endpoint,
                    "status_code": resp.status_code,
                    "error": _redact_error_text(f"DingTalk error: {errmsg}", secrets_to_scrub),
                }

        return {
            "ok": True,
            "dry_run": False,
            "target": norm_target,
            "endpoint": endpoint,
            "status_code": resp.status_code,
        }
    except Exception as exc:
        return {
            "ok": False,
            "dry_run": False,
            "target": norm_target,
            "endpoint": endpoint,
            "error": _redact_error_text(f"{type(exc).__name__}: {exc}", secrets_to_scrub),
        }
    finally:
        if owns_client:
            await client.aclose()
