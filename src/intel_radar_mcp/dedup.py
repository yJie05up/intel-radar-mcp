"""URL canonicalization, filtering, and cross-source deduplication/ranking."""

from __future__ import annotations

import copy
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .models import SignalItem

_TRACKING_PARAMS: frozenset[str] = frozenset(
    {
        "ref",
        "fbclid",
        "gclid",
        "mc_cid",
        "mc_eid",
        "s",
        "t",
        "si",
    }
)

_EN_STOPWORDS: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "for",
        "with",
        "that",
        "this",
        "from",
        "are",
        "was",
        "were",
        "been",
        "have",
        "has",
        "had",
        "not",
        "but",
        "you",
        "your",
        "our",
        "out",
        "new",
        "how",
        "why",
        "what",
        "when",
        "who",
        "where",
        "all",
        "can",
        "will",
        "just",
        "into",
        "about",
        "more",
        "than",
        "over",
        "after",
        "before",
        "its",
        "via",
        "using",
        "use",
        "on",
        "in",
        "at",
        "to",
        "of",
        "by",
        "as",
        "is",
        "it",
        "be",
        "we",
        "my",
        "no",
        "so",
        "if",
        "up",
        "do",
        "show",
        "ask",
        "hn",
        "rt",
    }
)

_CJK_STOP_CHARS: frozenset[str] = frozenset(
    {"的", "了", "是", "在", "和", "与", "及", "或", "也", "都", "不", "就", "吗", "呢", "啊"}
)

_CJK_STOP_BIGRAMS: frozenset[str] = frozenset(
    {"的是", "我们", "你们", "他们", "一个", "这个", "那个", "什么", "怎么", "如何", "为什么", "可以", "已经"}
)

_LATIN_TOKEN_RE = re.compile(r"[a-z0-9]+")
_CJK_RUN_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")


def is_exact_host(host: str, domains: tuple[str, ...] | list[str]) -> bool:
    """Return True iff host matches a listed domain exactly or as a subdomain."""
    norm_host = host.strip().lower().rstrip(".")
    if not norm_host or norm_host.startswith("["):
        return False
    for raw_domain in domains:
        domain = raw_domain.strip().lower().lstrip(".").rstrip(".")
        if not domain:
            continue
        if norm_host == domain or norm_host.endswith("." + domain):
            return True
    return False


def _extract_host(url: str) -> str:
    if not url:
        return ""
    try:
        host = urlsplit(url.strip()).hostname
    except ValueError:
        return ""
    return (host or "").strip().lower().rstrip(".")


def canonicalize_url(url: str) -> str:
    """Normalize a URL by stripping tracking parameters, www., and trailing slashes."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw

    if not parts.scheme or not parts.hostname:
        return raw

    scheme = parts.scheme.lower()
    host = parts.hostname.lower().rstrip(".")
    if host.startswith("www.") and len(host) > 4:
        host = host[4:]

    # Filter tracking query parameters while keeping meaningful ones (e.g., YouTube v)
    query_pairs = parse_qsl(parts.query, keep_blank_values=False)
    filtered_pairs: list[tuple[str, str]] = []
    for k, v in query_pairs:
        kl = k.lower()
        if kl.startswith("utm_") or kl in _TRACKING_PARAMS:
            continue
        filtered_pairs.append((k, v))

    # Normalize youtu.be/<id> -> https://youtube.com/watch?v=<id>
    if host == "youtu.be":
        segments = [seg for seg in parts.path.split("/") if seg]
        if segments:
            video_id = segments[0]
            extra_pairs = [(k, v) for k, v in filtered_pairs if k.lower() != "v"]
            extra_pairs.sort(key=lambda kv: (kv[0].lower(), kv[0], kv[1]))
            yt_query = urlencode([("v", video_id), *extra_pairs], doseq=True)
            return urlunsplit(("https", "youtube.com", "/watch", yt_query, ""))

    # Exact-host normalize Twitter aliases to x.com
    if host in ("twitter.com", "mobile.twitter.com", "m.twitter.com"):
        host = "x.com"
    elif host == "m.youtube.com":
        host = "youtube.com"

    # Reassemble netloc keeping non-default ports
    port = parts.port
    default_port = (scheme == "http" and port == 80) or (
        scheme == "https" and port == 443
    )
    if ":" in host and not host.startswith("["):
        netloc_host = f"[{host}]"
    else:
        netloc_host = host
    netloc = (
        f"{netloc_host}:{port}"
        if (port is not None and not default_port)
        else netloc_host
    )

    path = parts.path.rstrip("/")
    filtered_pairs.sort(key=lambda kv: (kv[0].lower(), kv[0], kv[1]))
    query = urlencode(filtered_pairs, doseq=True)
    return urlunsplit((scheme, netloc, path, query, ""))


def _url_match_key(url: str) -> str:
    """Scheme-agnostic canonical key so http:// and https:// copies dedup together."""
    canon = canonicalize_url(url)
    if canon.startswith("http://"):
        return "https://" + canon[len("http://") :]
    return canon


def title_fingerprint(title: str) -> set[str]:
    """Build a normalized token set supporting English words and CJK bigrams/chars."""
    text = (title or "").strip().lower()
    if not text:
        return set()

    tokens: set[str] = set()
    for word in _LATIN_TOKEN_RE.findall(text):
        if len(word) >= 2 and word not in _EN_STOPWORDS:
            tokens.add(word)

    for run in _CJK_RUN_RE.findall(text):
        if len(run) == 1:
            if run not in _CJK_STOP_CHARS:
                tokens.add(run)
        else:
            for idx in range(len(run) - 1):
                bg = run[idx : idx + 2]
                if bg not in _CJK_STOP_BIGRAMS:
                    tokens.add(bg)
            if not any(run[idx : idx + 2] not in _CJK_STOP_BIGRAMS for idx in range(len(run) - 1)):
                for ch in run:
                    if ch not in _CJK_STOP_CHARS:
                        tokens.add(ch)

    return tokens


def _jaccard_similarity(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    union = len(a | b)
    return inter / union if union else 0.0


def parse_published_datetime(value: str | None) -> datetime | None:
    """Parse ISO-8601 or RFC-2822 timestamp into timezone-aware UTC datetime."""
    if not value or not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None

    iso_candidate = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        dt = datetime.fromisoformat(iso_candidate)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        pass

    try:
        dt = parsedate_to_datetime(raw)
        if dt is not None:
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except (TypeError, ValueError, IndexError):
        pass

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue

    return None


def _base_source(source: str) -> str:
    return (source or "").split(":", 1)[0].strip().lower() or (source or "").strip().lower()


def _clone_item(item: SignalItem) -> SignalItem:
    return SignalItem(
        id=item.id,
        source=item.source,
        title=item.title,
        url=item.url,
        canonical_url=item.canonical_url,
        discussion_url=item.discussion_url,
        author=item.author,
        summary=item.summary,
        published_at=item.published_at,
        content_type=item.content_type,
        tags=list(item.tags),
        metrics=copy.deepcopy(item.metrics),
        signal_score=float(item.signal_score),
        consensus_count=int(item.consensus_count),
        matched_sources=list(item.matched_sources),
        extra=copy.deepcopy(item.extra),
    )


def apply_filters(
    items: list[SignalItem],
    *,
    mute_keywords: list[str],
    mute_domains: list[str],
    hours: int | None = None,
    min_signal: float = 0,
) -> list[SignalItem]:
    """Filter signals by minimum score, mute keywords, exact mute domains, and recency."""
    norm_keywords = [
        kw.strip().lower() for kw in (mute_keywords or []) if isinstance(kw, str) and kw.strip()
    ]
    norm_domains = tuple(
        d.strip().lower() for d in (mute_domains or []) if isinstance(d, str) and d.strip()
    )
    cutoff: datetime | None = None
    if hours is not None and hours > 0:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)

    result: list[SignalItem] = []
    for item in items:
        if item.signal_score < min_signal:
            continue

        if norm_keywords:
            haystack = " ".join(
                [item.title or "", item.summary or "", " ".join(item.tags or [])]
            ).lower()
            if any(kw in haystack for kw in norm_keywords):
                continue

        if norm_domains:
            hosts = (
                _extract_host(item.canonical_url),
                _extract_host(item.url),
            )
            if any(h and is_exact_host(h, norm_domains) for h in hosts):
                continue

        if cutoff is not None:
            dt = parse_published_datetime(item.published_at)
            # Keep items with missing or unparseable dates instead of silently dropping them
            if dt is not None and dt < cutoff:
                continue

        result.append(item)

    return result


def _merge_metrics(target: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(target)
    for key, val in incoming.items():
        if key not in merged or merged[key] is None:
            merged[key] = copy.deepcopy(val)
            continue
        cur = merged[key]
        if (
            type(cur) in (int, float)
            and type(val) in (int, float)
            and val > cur
        ):
            merged[key] = val
    return merged


def _merge_tags(existing: list[str], incoming: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for tag in (*existing, *incoming):
        cleaned = str(tag).strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            out.append(cleaned)
    return out


def _collect_discussion_urls(target: SignalItem, incoming: SignalItem) -> list[str]:
    existing_raw = target.extra.get("discussion_urls", [])
    candidates: list[str] = []
    if isinstance(existing_raw, list):
        candidates.extend(str(u).strip() for u in existing_raw if u)
    for u in (
        target.discussion_url,
        incoming.discussion_url,
        incoming.url if incoming.url and _url_match_key(incoming.url) != _url_match_key(target.url) else None,
    ):
        if u and u.strip():
            candidates.append(u.strip())

    seen: set[str] = set()
    deduped: list[str] = []
    for u in candidates:
        k = _url_match_key(u) or u
        if k not in seen:
            seen.add(k)
            deduped.append(u)
    return deduped


def _pick_richer_title(current: str, candidate: str) -> str:
    cur = (current or "").strip()
    cand = (candidate or "").strip()
    if not cur:
        return cand
    if not cand:
        return cur
    if len(cand) > len(cur) and len(cand) <= 200:
        return cand
    return cur


def _sort_ts(value: str | None) -> float:
    dt = parse_published_datetime(value)
    return dt.timestamp() if dt is not None else 0.0


def dedup_and_rank(
    items: list[SignalItem],
    *,
    consensus_boost: float = 18.0,
    cross_source_only: bool = False,
    limit: int = 20,
    max_per_source: int | None = None,
) -> list[SignalItem]:
    """Deduplicate items across sources by canonical URL or title Jaccard >= 0.72, then rank."""
    if not items or limit <= 0:
        return []

    # Process higher-scoring items first so cluster representatives start strong.
    ordered = sorted(
        (_clone_item(it) for it in items),
        key=lambda it: (float(it.signal_score), _sort_ts(it.published_at)),
        reverse=True,
    )

    clusters: list[dict[str, Any]] = []
    url_index: dict[str, int] = {}

    for item in ordered:
        canon = canonicalize_url(item.canonical_url or item.url)
        item.canonical_url = canon
        ukey = _url_match_key(canon) if canon else ""
        item_sources = (
            {_base_source(s) for s in item.matched_sources if s}
            if item.matched_sources
            else {_base_source(item.source)}
        )
        fp = title_fingerprint(item.title)

        matched_idx: int | None = None
        if ukey and ukey in url_index:
            matched_idx = url_index[ukey]
        elif len(fp) >= 2:
            for idx, cluster in enumerate(clusters):
                if item_sources.isdisjoint(cluster["sources"]):
                    other_fp: set[str] = cluster["fp"]
                    if len(other_fp) >= 2 and _jaccard_similarity(fp, other_fp) >= 0.72:
                        matched_idx = idx
                        break

        if matched_idx is None:
            sorted_sources = sorted(s for s in item_sources if s)
            item.matched_sources = sorted_sources
            item.consensus_count = max(1, len(sorted_sources))
            cluster_idx = len(clusters)
            clusters.append(
                {
                    "rep": item,
                    "sources": set(sorted_sources),
                    "fp": fp,
                    "max_score": float(item.signal_score),
                    "url_keys": {ukey} if ukey else set(),
                    "merged_count": 1,
                }
            )
            if ukey:
                url_index[ukey] = cluster_idx
            continue

        cluster = clusters[matched_idx]
        rep: SignalItem = cluster["rep"]
        cluster["merged_count"] += 1
        cluster["max_score"] = max(cluster["max_score"], float(item.signal_score))
        cluster["sources"].update(s for s in item_sources if s)

        if ukey and ukey not in url_index:
            url_index[ukey] = matched_idx
            cluster["url_keys"].add(ukey)

        rep.title = _pick_richer_title(rep.title, item.title)
        if len((item.summary or "").strip()) > len((rep.summary or "").strip()):
            rep.summary = item.summary
        if not rep.url and item.url:
            rep.url = item.url
        if not rep.canonical_url and item.canonical_url:
            rep.canonical_url = item.canonical_url
        if not rep.discussion_url and item.discussion_url:
            rep.discussion_url = item.discussion_url
        if not rep.author and item.author:
            rep.author = item.author

        rep_ts = _sort_ts(rep.published_at)
        item_ts = _sort_ts(item.published_at)
        if item_ts > rep_ts:
            rep.published_at = item.published_at

        rep.tags = _merge_tags(rep.tags, item.tags)
        rep.metrics = _merge_metrics(rep.metrics, item.metrics)

        alt_urls = _collect_discussion_urls(rep, item)
        if alt_urls:
            rep.extra["discussion_urls"] = alt_urls

        for ek, ev in item.extra.items():
            if ek == "discussion_urls":
                continue
            if ek not in rep.extra or not rep.extra[ek]:
                rep.extra[ek] = copy.deepcopy(ev)

    ranked: list[SignalItem] = []
    for cluster in clusters:
        rep = cluster["rep"]
        sorted_sources = sorted(cluster["sources"])
        rep.matched_sources = sorted_sources
        rep.consensus_count = max(1, len(sorted_sources))
        rep.signal_score = round(
            min(
                100.0,
                cluster["max_score"] + consensus_boost * (rep.consensus_count - 1),
            ),
            1,
        )
        if cross_source_only and rep.consensus_count < 2:
            continue
        ranked.append(rep)

    ranked.sort(
        key=lambda it: (
            it.consensus_count > 1,
            it.signal_score,
            _sort_ts(it.published_at),
            it.published_at or "",
        ),
        reverse=True,
    )
    if max_per_source is None or max_per_source <= 0:
        return ranked[:limit]

    selected: list[SignalItem] = []
    per_source_counts: dict[str, int] = {}
    for item in ranked:
        if len(selected) >= limit:
            break
        if item.consensus_count >= 2:
            selected.append(item)
            continue
        src_key = (
            item.matched_sources[0]
            if item.matched_sources
            else _base_source(item.source)
        )
        count = per_source_counts.get(src_key, 0)
        if count >= max_per_source:
            continue
        per_source_counts[src_key] = count + 1
        selected.append(item)
    return selected
