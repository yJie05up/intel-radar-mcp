"""X (Twitter) provider backed by Thread Navigator public HTML pages."""

from __future__ import annotations

import html as html_mod
import json
import re
import time
from typing import Any
from urllib.parse import parse_qs, quote_plus, urljoin, urlparse

from lxml import etree, html as lxml_html

from ..config import ConfigManager
from ..dedup import canonicalize_url
from ..http_base import (
    HttpFetcher,
    is_exact_host,
    normalize_signal_score,
    truncate_markdown,
)
from ..models import KNOWN_X_TOPICS, RadarError, SignalDetail, SignalItem, SourceStatus
from ..socq_client import SocQClient
from .base import BaseProvider, ProviderFetchResult

_BASE_URL = "https://threadnavigator.com"
_LIST_TTL_SEC = 1200
_DETAIL_TTL_SEC = 21600
_X_VIEWS_SCALE = 3000.0
_X_HOSTS = ("x.com", "twitter.com")
_TN_HOSTS = ("threadnavigator.com",)

_THREAD_LINK_RE = re.compile(r"^/thread/(\d+)/$")
_TOPIC_PATH_RE = re.compile(r"^/thread/topics/([a-z0-9-]+)/?$", re.IGNORECASE)
_AUTHOR_PATH_RE = re.compile(r"^/author/([A-Za-z0-9_]+)/?$", re.IGNORECASE)
_HANDLE_EXACT_RE = re.compile(r"^@([A-Za-z0-9_]{1,30})$")
_HANDLE_FIND_RE = re.compile(r"(?<![A-Za-z0-9_])@([A-Za-z0-9_]{1,30})")
_HANDLE_SLUG_RE = re.compile(r"^[a-z0-9_]{1,30}$")
_COUNT_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*([kKmMbB])?(?![a-zA-Z])")
_READ_MIN_RE = re.compile(r"\b(\d+)\s*min(?:ute)?s?\s*(?:read)?\b", re.IGNORECASE)
_READ_TIME_STRICT_RE = re.compile(r"\b(\d+\s*min(?:ute)?s?\s*read)\b", re.IGNORECASE)
_READ_TIME_REJECT_RE = re.compile(r"\bmin(?:ute)?s?\s*read\b", re.IGNORECASE)
_ARIA_READ_PREFIX_RE = re.compile(r"^Read\s+(?:article|thread|video)\s*:\s*", re.IGNORECASE)
_ARIA_GENERIC_BY_RE = re.compile(r"^read\s+(?:thread|article|video)\s+by\s+@", re.IGNORECASE)
_ICON_TAGS = frozenset({"i", "svg", "path"})
_BADGE_TYPE_RE = re.compile(r"\b(article|thread|video)\b", re.IGNORECASE)
_AUTHOR_TOTAL_RE = re.compile(
    r"(\d[\d,]*(?:\.\d+)?)\s*([kKmMbB])?(?![a-zA-Z])\s*(?:unrolled\s+)?(?:threads?|posts?|articles?)\b",
    re.IGNORECASE,
)
_TOPIC_NAME_TO_SLUG = {
    info["name_en"].lower(): slug for slug, info in KNOWN_X_TOPICS.items()
}
_TOPIC_NAME_TO_SLUG.update(
    {
        "ai & machine learning": "ai-ml",
        "personal & life": "personal-life",
        "business & startups": "business-startup",
    }
)
_LANG_CLASS_RE = re.compile(r"\blanguage-([A-Za-z0-9_+-]+)")

_NOISE_CLASSES = frozenset({"adsense-slot", "tn-ad-slot", "highlight-btn"})
_NOISE_IDS = frozenset({"endOfThreadSignupCard"})
_NOISE_TAGS = frozenset({"script", "style", "button", "noscript", "svg"})
_ACTIVE_PAGE_CLASSES = frozenset({"active", "current", "btn-active", "is-active", "page-active"})
_DISABLED_CLASSES = frozenset({"disabled", "cursor-not-allowed", "pointer-events-none"})
_MEDIA_IGNORE_TOKENS = (
    "favicon",
    "avatar",
    "profile_images",
    "/logo",
    "logo.",
    "twemoji",
    "adsense",
    "googlesyndication",
    "doubleclick",
)


def _normalize_ws(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", text).strip()


def _el_text(el: Any) -> str:
    if el is None:
        return ""
    return _normalize_ws("".join(el.itertext()))


def _has_class(el: Any, class_name: str) -> bool:
    if el is None or not isinstance(el.tag, str):
        return False
    cls = el.get("class")
    return bool(cls and class_name in cls.split())


def _has_any_class(el: Any, class_names: frozenset[str]) -> bool:
    if el is None or not isinstance(el.tag, str):
        return False
    cls = el.get("class")
    if not cls:
        return False
    return bool(class_names.intersection(cls.split()))


def _abs_url(href: str | None) -> str:
    if not href:
        return ""
    return urljoin(f"{_BASE_URL}/", href.strip())


def _host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def _is_read_time_text(text: str | None) -> bool:
    if not text:
        return False
    return bool(_READ_TIME_REJECT_RE.search(text))


def _sanitize_published_date(candidate: str | None) -> str | None:
    cleaned = _normalize_ws(candidate)
    if not cleaned or _is_read_time_text(cleaned):
        return None
    return cleaned


def _parse_doc(raw_html: str, *, url: str | None = None) -> Any:
    if not raw_html or not raw_html.strip():
        raise RadarError("parse_error", "Empty HTML document", source="x", url=url)
    try:
        return lxml_html.fromstring(raw_html)
    except (ValueError, etree.ParserError) as exc:
        raise RadarError("parse_error", f"Failed to parse HTML: {exc}", source="x", url=url) from exc


def _get_main(doc: Any) -> Any:
    mains = doc.xpath("//main")
    return mains[0] if mains else None


def _parse_count(text: str | None) -> int:
    if not text:
        return 0
    cleaned = _normalize_ws(text)
    match = _COUNT_RE.search(cleaned)
    if not match:
        return 0
    raw_num = match.group(1).replace(",", "")
    suffix = (match.group(2) or "").lower()
    try:
        value = float(raw_num)
    except ValueError:
        return 0
    if suffix == "k":
        value *= 1_000
    elif suffix == "m":
        value *= 1_000_000
    elif suffix == "b":
        value *= 1_000_000_000
    return int(round(value))


def _parse_read_minutes(text: str | None) -> int | None:
    if not text:
        return None
    match = _READ_MIN_RE.search(_normalize_ws(text))
    return int(match.group(1)) if match else None


def _extract_topic_slug(href: str | None) -> str | None:
    if not href:
        return None
    parsed = urlparse(href.strip())
    match = _TOPIC_PATH_RE.match(parsed.path)
    if match:
        return match.group(1).lower()
    path = parsed.path.rstrip("/")
    if path in ("/articles", "/thread") and parsed.query:
        qs = parse_qs(parsed.query)
        values = qs.get("topic")
        if values:
            slug = values[0].strip().lower()
            if re.fullmatch(r"[a-z0-9-]+", slug):
                return slug
    return None


def _extract_unique_topics(root: Any) -> list[str]:
    topics: list[str] = []
    seen: set[str] = set()
    for link in root.xpath(".//a[@href]"):
        slug = _extract_topic_slug(link.get("href"))
        if slug and slug not in seen:
            seen.add(slug)
            topics.append(slug)
    return topics


def _next_element(el: Any) -> Any:
    nxt = el.getnext()
    while nxt is not None and not isinstance(nxt.tag, str):
        nxt = nxt.getnext()
    return nxt


def _extract_views(root: Any) -> int:
    for icon in root.xpath('.//i[@data-lucide="eye"]'):
        if icon.tail and re.search(r"\d", icon.tail):
            return _parse_count(icon.tail)
        nxt = _next_element(icon)
        if nxt is not None:
            nxt_text = _el_text(nxt)
            if re.search(r"\d", nxt_text):
                return _parse_count(nxt_text)
        parent = icon.getparent()
        if parent is not None:
            has_other_icons = bool(
                parent.xpath('.//i[@data-lucide="clock" or @data-lucide="book-open"]')
            )
            if not has_other_icons:
                parent_text = _el_text(parent)
                if re.search(r"\d", parent_text):
                    return _parse_count(parent_text)
            parent_nxt = _next_element(parent)
            if parent_nxt is not None:
                pn_text = _el_text(parent_nxt)
                if re.search(r"\d", pn_text):
                    return _parse_count(pn_text)
    return 0


def _extract_detail_published_date(header_el: Any) -> str | None:
    """Strictly extract detail published date from calendar icon or <time> only.

    Never reads clock icons and explicitly rejects any '* min read' text.
    """
    for icon in header_el.xpath('.//i[@data-lucide="calendar"]'):
        parent = icon.getparent()
        if parent is not None:
            for attr in ("title", "datetime"):
                cand = _sanitize_published_date(parent.get(attr))
                if cand:
                    return cand
            tail_cand = _sanitize_published_date(icon.tail)
            if tail_cand:
                return tail_cand
            nxt = _next_element(icon)
            if nxt is not None:
                for attr in ("title", "datetime"):
                    cand = _sanitize_published_date(nxt.get(attr))
                    if cand:
                        return cand
                nxt_cand = _sanitize_published_date(_el_text(nxt))
                if nxt_cand:
                    return nxt_cand
            has_other_icons = bool(
                parent.xpath('.//i[@data-lucide="clock" or @data-lucide="book-open" or @data-lucide="eye"]')
            )
            if not has_other_icons:
                parent_cand = _sanitize_published_date(_el_text(parent))
                if parent_cand:
                    return parent_cand
            grand = parent.getparent()
            if (
                grand is not None
                and isinstance(grand.tag, str)
                and grand.tag.lower() in ("span", "time")
            ):
                for attr in ("title", "datetime"):
                    cand = _sanitize_published_date(grand.get(attr))
                    if cand:
                        return cand

    for time_el in header_el.xpath(".//time"):
        for attr in ("datetime", "title"):
            cand = _sanitize_published_date(time_el.get(attr))
            if cand:
                return cand
        text_cand = _sanitize_published_date(_el_text(time_el))
        if text_cand:
            return text_cand

    return None


def _extract_card_date(root: Any) -> tuple[str, str | None]:
    """Extract card date prioritizing calendar/<time>, rejecting '* min read'."""
    strict_date = _extract_detail_published_date(root)
    if strict_date:
        return strict_date, strict_date

    for icon in root.xpath('.//i[@data-lucide="clock"]'):
        parent = icon.getparent()
        if parent is None:
            continue
        published_date = _sanitize_published_date(parent.get("title"))
        relative_time = _sanitize_published_date(_el_text(parent)) or ""
        if not published_date:
            grand = parent.getparent()
            if (
                grand is not None
                and isinstance(grand.tag, str)
                and grand.tag.lower() in ("span", "time")
            ):
                published_date = _sanitize_published_date(grand.get("title"))
        if not relative_time:
            nxt = _next_element(icon)
            if nxt is not None:
                relative_time = _sanitize_published_date(_el_text(nxt)) or ""
        if relative_time or published_date:
            return relative_time, published_date
    return "", None


def _is_inside_badge(el: Any, stop_at: Any) -> bool:
    cur = el
    while cur is not None and cur is not stop_at:
        if isinstance(cur.tag, str):
            cls = (cur.get("class") or "").split()
            if any(c == "badge" or c.startswith("badge-") for c in cls):
                return True
        cur = cur.getparent()
    return False


def _extract_read_time(root: Any) -> tuple[str | None, int | None]:
    for icon_name in ("clock", "book-open"):
        for icon in root.xpath(f'.//i[@data-lucide="{icon_name}"]'):
            parent = icon.getparent()
            if parent is None or _is_inside_badge(parent, root):
                continue
            for candidate in (
                _normalize_ws(icon.tail),
                _el_text(_next_element(icon)),
                _el_text(parent),
            ):
                if not candidate:
                    continue
                match = _READ_TIME_STRICT_RE.search(candidate)
                if match:
                    text = _normalize_ws(match.group(1))
                    return text, _parse_read_minutes(text)

    parts: list[str] = []
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        tag = el.tag.lower()
        if tag in ("p", "h1", "h2", "h3", "script", "style"):
            continue
        if _is_inside_badge(el, root):
            continue
        if el.text:
            parts.append(el.text)
    match = _READ_TIME_STRICT_RE.search(_normalize_ws(" ".join(parts)))
    if match:
        text = _normalize_ws(match.group(1))
        return text, _parse_read_minutes(text)
    return None, None


def _build_x_url(author_handle: str, thread_id: str) -> str | None:
    if author_handle.startswith("@") and len(author_handle) > 1 and thread_id.isdigit():
        return f"https://x.com/{author_handle.lstrip('@')}/status/{thread_id}"
    return None


def extract_thread_id(thread_id_or_url: str) -> str:
    """Extract numeric thread ID from an ID string, Thread Navigator URL, or X status URL."""
    if not isinstance(thread_id_or_url, str):
        raise RadarError(
            "invalid_argument",
            f"Expected string thread ID or URL, got {type(thread_id_or_url).__name__}",
            source="x",
        )
    raw = thread_id_or_url.strip()
    if not raw:
        raise RadarError("invalid_argument", "Thread ID or URL must not be empty", source="x")
    if re.fullmatch(r"\d+", raw):
        return raw

    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if is_exact_host(host, _TN_HOSTS):
        match = re.search(r"/thread/(\d+)(?:/|$)", path)
        if match:
            return match.group(1)
    if is_exact_host(host, _X_HOSTS):
        match = re.search(r"/status/(\d+)(?:/|$)", path)
        if match:
            return match.group(1)

    raise RadarError(
        "invalid_argument",
        f"Invalid X thread ID or URL: {thread_id_or_url!r}",
        source="x",
    )


def parse_topics(raw_html: str) -> list[dict[str, Any]]:
    """Parse topic directory cards from /thread/topics/."""
    doc = _parse_doc(raw_html, url=f"{_BASE_URL}/thread/topics/")
    main = _get_main(doc)
    if main is None:
        return []

    topics: list[dict[str, Any]] = []
    seen: set[str] = set()
    for anchor in main.xpath(".//a[@href]"):
        if not _has_class(anchor, "card"):
            continue
        href = anchor.get("href") or ""
        match = _TOPIC_PATH_RE.match(urlparse(href.strip()).path)
        if not match:
            continue
        slug = match.group(1).lower()
        if slug in seen:
            continue
        seen.add(slug)

        h2_list = anchor.xpath(".//h2")
        name = _el_text(h2_list[0]) if h2_list else ""
        if not name and slug in KNOWN_X_TOPICS:
            name = KNOWN_X_TOPICS[slug]["name_en"]
        if not name:
            name = slug

        p_list = anchor.xpath(".//p")
        description = _el_text(p_list[0]) if p_list else ""

        emoji = ""
        count = 0
        fallback_count = 0
        for el in anchor.iter():
            if not isinstance(el.tag, str) or el is anchor:
                continue
            tag = el.tag.lower()
            if tag in ("h2", "p", "script", "style"):
                continue
            if el.xpath("ancestor::h2 | ancestor::p"):
                continue
            if any(isinstance(c.tag, str) and c.tag.lower() not in _ICON_TAGS for c in el):
                continue
            text = _el_text(el)
            if not text:
                continue
            if not emoji and not re.search(r"[A-Za-z0-9]", text) and len(text) <= 8:
                emoji = text
            elif re.search(r"\d", text):
                parsed_num = _parse_count(text)
                if re.search(r"\b(?:threads?|articles?|posts?|items?)\b", text, re.IGNORECASE):
                    count = parsed_num
                elif fallback_count == 0:
                    fallback_count = parsed_num

        if not emoji and slug in KNOWN_X_TOPICS:
            emoji = KNOWN_X_TOPICS[slug]["emoji"]
        if count == 0:
            count = fallback_count

        topics.append(
            {
                "slug": slug,
                "name": name,
                "emoji": emoji,
                "description": description,
                "count": count,
                "url": _abs_url(f"/thread/topics/{slug}/"),
            }
        )
    return topics


def _extract_card_author(card_body: Any, card_div: Any) -> str:
    for el in card_body.iter():
        if not isinstance(el.tag, str):
            continue
        if el.tag.lower() in ("p", "h3", "script", "style"):
            continue
        if el.xpath("ancestor::p | ancestor::h3"):
            continue
        if any(isinstance(c.tag, str) for c in el):
            continue
        text = _el_text(el)
        if _HANDLE_EXACT_RE.match(text):
            return text

    for a in card_div.xpath(".//a[@href]"):
        href = a.get("href") or ""
        match = _AUTHOR_PATH_RE.match(urlparse(href).path)
        if match:
            a_text = _el_text(a)
            handle_m = _HANDLE_FIND_RE.search(a_text)
            if handle_m:
                return f"@{handle_m.group(1)}"
            return f"@{match.group(1)}"

    for img in card_div.xpath(".//img[@alt]"):
        alt = _normalize_ws(img.get("alt"))
        if alt.startswith("@"):
            handle_m = _HANDLE_FIND_RE.search(alt)
            if handle_m:
                return f"@{handle_m.group(1)}"

    meta_parts: list[str] = []
    for el in card_body.iter():
        if not isinstance(el.tag, str):
            continue
        if el.tag.lower() in ("p", "h3", "script", "style"):
            continue
        if el.xpath("ancestor::p | ancestor::h3"):
            continue
        if el.text:
            meta_parts.append(el.text)
    handle_m = _HANDLE_FIND_RE.search(_normalize_ws(" ".join(meta_parts)))
    if handle_m:
        return f"@{handle_m.group(1)}"
    return ""


def _extract_card_content_type(card_div: Any, default_content_type: str) -> str:
    for el in card_div.iter():
        if not isinstance(el.tag, str):
            continue
        cls = (el.get("class") or "").split()
        if any(c == "badge" or c.startswith("badge-") for c in cls):
            text = _el_text(el)
            match = _BADGE_TYPE_RE.search(text)
            if match:
                return match.group(1).lower()

    for el in card_div.iter():
        if not isinstance(el.tag, str):
            continue
        if el.tag.lower() in ("p", "h1", "h2", "h3", "script", "style"):
            continue
        if el.xpath("ancestor::p | ancestor::h3"):
            continue
        if el.tag.lower() == "a":
            href = el.get("href") or ""
            if _extract_topic_slug(href) or _THREAD_LINK_RE.fullmatch(href.strip()):
                continue
        if any(isinstance(c.tag, str) and c.tag.lower() != "i" for c in el):
            continue
        text = _el_text(el)
        if not text or len(text) > 20:
            continue
        cleaned = re.sub(r"^[^A-Za-z]+|[^A-Za-z]+$", "", text).lower()
        if cleaned in ("article", "thread", "video"):
            return cleaned
    return default_content_type


def _has_next_pagination(main: Any) -> bool:
    containers = main.xpath(
        './/nav[contains(translate(@aria-label,"PAGINATION","pagination"),"pagination") '
        'or contains(concat(" ", normalize-space(@class), " "), " pagination ")]'
        ' | .//*[self::div or self::ul][contains(concat(" ", normalize-space(@class), " "), " pagination ")]'
    )
    container = containers[0] if containers else main
    in_dedicated_container = bool(containers)

    current_page: int | None = None
    for el in container.iter():
        if not isinstance(el.tag, str):
            continue
        is_active = el.get("aria-current") == "page" or _has_any_class(el, _ACTIVE_PAGE_CLASSES)
        if is_active:
            text = _el_text(el)
            if text.isdigit():
                current_page = int(text)
                break

    if current_page is None and in_dedicated_container:
        for span in container.xpath(".//span"):
            text = _el_text(span)
            if text.isdigit():
                current_page = int(text)
                break

    effective_page = current_page if current_page is not None else 1

    for anchor in container.xpath(".//a[@href]"):
        if anchor.get("aria-disabled") == "true" or anchor.get("tabindex") == "-1":
            continue
        if _has_any_class(anchor, _DISABLED_CLASSES):
            continue
        href = anchor.get("href") or ""
        qs = parse_qs(urlparse(href).query)
        page_num: int | None = None
        if "page" in qs and qs["page"]:
            raw_p = qs["page"][0].strip()
            if raw_p.isdigit():
                page_num = int(raw_p)

        if page_num is not None and page_num > effective_page:
            return True

        rel_tokens = (anchor.get("rel") or "").lower().split()
        has_chevron = bool(anchor.xpath('.//i[@data-lucide="chevron-right"]'))
        label = _el_text(anchor).lower()
        is_next_label = (
            "next" in rel_tokens
            or has_chevron
            or bool(re.search(r"\bnext\b", label))
            or label in ("›", "»", "→")
        )
        if is_next_label and (page_num is None or page_num > effective_page):
            return True

    return False


def _extract_badge_topics(card_el: Any) -> list[str]:
    topics: list[str] = []
    seen: set[str] = set()
    for el in card_el.iter():
        if not isinstance(el.tag, str):
            continue
        cls = (el.get("class") or "").split()
        if not any(c == "badge" or c.startswith("badge-") for c in cls):
            continue
        text = _el_text(el)
        if not text:
            continue
        cleaned = re.sub(r"^[^A-Za-z0-9]+", "", text).strip().lower()
        if not cleaned or cleaned in ("article", "thread", "video"):
            continue
        slug = _TOPIC_NAME_TO_SLUG.get(cleaned)
        if not slug:
            for name_en, candidate_slug in _TOPIC_NAME_TO_SLUG.items():
                if name_en in cleaned:
                    slug = candidate_slug
                    break
        if slug and slug not in seen:
            seen.add(slug)
            topics.append(slug)
    return topics


def _parse_list_page(
    raw_html: str,
    *,
    default_content_type: str = "thread",
    rank_offset: int = 0,
    url: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    doc = _parse_doc(raw_html, url=url)
    main = _get_main(doc)
    if main is None:
        return [], False

    cards: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for card_el in main.iter():
        if not isinstance(card_el.tag, str) or not _has_class(card_el, "card"):
            continue
        tag = card_el.tag.lower()
        if tag == "a":
            href = (card_el.get("href") or "").strip()
            match = _THREAD_LINK_RE.fullmatch(href)
            if not match:
                continue
            thread_links: list[tuple[str, Any]] = [(match.group(1), card_el)]
        elif tag == "div":
            thread_links = []
            for anchor in card_el.xpath(".//a[@href]"):
                href = (anchor.get("href") or "").strip()
                match = _THREAD_LINK_RE.fullmatch(href)
                if match:
                    thread_links.append((match.group(1), anchor))
            if not thread_links:
                continue

            nested_has_thread = False
            for inner in card_el.iter():
                if inner is card_el or not isinstance(inner.tag, str) or not _has_class(inner, "card"):
                    continue
                inner_tag = inner.tag.lower()
                if inner_tag == "a" and _THREAD_LINK_RE.fullmatch((inner.get("href") or "").strip()):
                    nested_has_thread = True
                    break
                if inner_tag == "div" and any(
                    _THREAD_LINK_RE.fullmatch((a.get("href") or "").strip())
                    for a in inner.xpath(".//a[@href]")
                ):
                    nested_has_thread = True
                    break
            if nested_has_thread:
                continue
        else:
            continue

        thread_id = thread_links[0][0]
        if thread_id in seen_ids:
            continue
        seen_ids.add(thread_id)

        body_candidates = [el for el in card_el.xpath(".//div") if _has_class(el, "card-body")]
        card_body = body_candidates[0] if body_candidates else card_el

        author_handle = _extract_card_author(card_body, card_el)
        content_type = _extract_card_content_type(card_el, default_content_type)

        excerpt = ""
        for p_el in card_body.xpath(".//p"):
            text = _el_text(p_el)
            if text and not _HANDLE_EXACT_RE.match(text):
                excerpt = text
                break

        h3_list = card_el.xpath(".//h3")
        title = _el_text(h3_list[0]) if h3_list else ""
        if not title:
            for tid, anchor in thread_links:
                if tid != thread_id:
                    continue
                aria = _normalize_ws(anchor.get("aria-label"))
                if not aria or _ARIA_GENERIC_BY_RE.match(aria):
                    continue
                cleaned_aria = _ARIA_READ_PREFIX_RE.sub("", aria).strip()
                if cleaned_aria:
                    title = cleaned_aria
                    break
        if not title and excerpt:
            title = excerpt[:120].strip()

        topics = _extract_unique_topics(card_el)
        if not topics and tag == "a":
            topics = _extract_badge_topics(card_el)
        relative_time, published_date = _extract_card_date(card_el)
        read_time, read_minutes = _extract_read_time(card_el)
        views = _extract_views(card_el)
        x_url = _build_x_url(author_handle, thread_id)

        cards.append(
            {
                "thread_id": thread_id,
                "url": f"{_BASE_URL}/thread/{thread_id}/",
                "x_url": x_url,
                "title": title,
                "excerpt": excerpt,
                "author_handle": author_handle,
                "content_type": content_type,
                "topics": topics,
                "views": views,
                "relative_time": relative_time,
                "published_date": published_date,
                "read_time": read_time,
                "read_minutes": read_minutes,
                "site_rank": rank_offset + len(cards) + 1,
            }
        )

    return cards, _has_next_pagination(main)


def _parse_author_profile(raw_html: str, handle: str, *, url: str | None = None) -> dict[str, Any]:
    clean_handle = handle.strip().lstrip("@").lower()
    profile: dict[str, Any] = {
        "name": clean_handle,
        "handle": f"@{clean_handle}" if clean_handle else "",
        "x_url": f"https://x.com/{clean_handle}" if clean_handle else None,
        "total_threads": None,
        "topics": [],
    }

    doc = _parse_doc(raw_html, url=url)
    main = _get_main(doc)
    if main is None:
        return profile

    header_card = None
    for div in main.xpath(".//div"):
        if not _has_class(div, "card"):
            continue
        has_thread_link = any(
            _THREAD_LINK_RE.fullmatch((a.get("href") or "").strip())
            for a in div.xpath(".//a[@href]")
        )
        if not has_thread_link:
            header_card = div
            break

    if header_card is None:
        headers = main.xpath(".//header")
        header_card = headers[0] if headers else main

    h1_list = header_card.xpath(".//h1")
    h2_list = header_card.xpath(".//h2")
    if h1_list and _el_text(h1_list[0]):
        profile["name"] = _el_text(h1_list[0])
    elif h2_list and _el_text(h2_list[0]):
        profile["name"] = _el_text(h2_list[0])

    for el in header_card.iter():
        if not isinstance(el.tag, str):
            continue
        if el.tag.lower() in ("p", "h1", "h2", "script", "style"):
            continue
        if el.xpath("ancestor::p | ancestor::h1 | ancestor::h2"):
            continue
        if any(isinstance(c.tag, str) for c in el):
            continue
        text = _el_text(el)
        if _HANDLE_EXACT_RE.match(text):
            profile["handle"] = text
            break

    for anchor in header_card.xpath(".//a[@href]"):
        href = (anchor.get("href") or "").strip()
        parsed = urlparse(href)
        host = (parsed.hostname or "").lower()
        if is_exact_host(host, _X_HOSTS) and "/status/" not in parsed.path:
            profile["x_url"] = href
            break

    stat_parts: list[str] = []
    for el in header_card.iter():
        if not isinstance(el.tag, str):
            continue
        if el.tag.lower() in ("p", "script", "style"):
            continue
        if el.xpath("ancestor::p"):
            continue
        text = _el_text(el)
        if not text:
            continue
        match = _AUTHOR_TOTAL_RE.search(text)
        if match and len(text) <= 40:
            profile["total_threads"] = _parse_count(match.group(0))
            break
        if el.text:
            stat_parts.append(el.text)
    if profile["total_threads"] is None:
        match = _AUTHOR_TOTAL_RE.search(_normalize_ws(" ".join(stat_parts)))
        if match:
            profile["total_threads"] = _parse_count(match.group(0))

    profile["topics"] = _extract_unique_topics(header_card)
    return profile


def _extract_jsonld_article(doc: Any) -> dict[str, Any] | None:
    article_types = {"Article", "NewsArticle", "BlogPosting"}

    def _matches_article_type(node: dict[str, Any]) -> bool:
        t = node.get("@type")
        if isinstance(t, str):
            return t in article_types
        if isinstance(t, list):
            return any(isinstance(item, str) and item in article_types for item in t)
        return False

    for script in doc.xpath('//script[@type="application/ld+json"]'):
        raw = script.text or ""
        if not raw.strip():
            continue
        try:
            payload = json.loads(raw)
        except (ValueError, TypeError):
            continue
        queue: list[Any] = payload if isinstance(payload, list) else [payload]
        while queue:
            item = queue.pop(0)
            if not isinstance(item, dict):
                continue
            if _matches_article_type(item):
                return item
            graph = item.get("@graph")
            if isinstance(graph, list):
                queue.extend(graph)
    return None


def _strip_noise(container: Any) -> None:
    to_remove: list[Any] = []
    for el in container.iter():
        if not isinstance(el.tag, str) or el is container:
            continue
        tag = el.tag.lower()
        el_id = el.get("id") or ""
        if tag in _NOISE_TAGS or el_id in _NOISE_IDS or _has_any_class(el, _NOISE_CLASSES):
            to_remove.append(el)
    for node in to_remove:
        parent = node.getparent()
        if parent is not None:
            if node.tail:
                prev = node.getprevious()
                if prev is not None:
                    prev.tail = (prev.tail or "") + node.tail
                else:
                    parent.text = (parent.text or "") + node.tail
            parent.remove(node)


def _is_content_media_url(src: str, img_el: Any = None) -> bool:
    if not src:
        return False
    low = src.strip().lower()
    if low.startswith(("data:", "javascript:", "blob:")):
        return False
    if any(token in low for token in _MEDIA_IGNORE_TOKENS):
        return False
    if img_el is not None:
        alt = _normalize_ws(img_el.get("alt"))
        if alt.startswith("@"):
            return False
        cls = (img_el.get("class") or "").lower()
        if "avatar" in cls:
            return False
        if "rounded-full" in cls:
            width = (img_el.get("width") or "").strip()
            height = (img_el.get("height") or "").strip()
            if (width.isdigit() and int(width) <= 80) or (height.isdigit() and int(height) <= 80):
                return False
    return True


def _record_media(url: str, media_urls: list[str], seen: set[str]) -> str:
    abs_u = _abs_url(url)
    if abs_u and abs_u not in seen:
        seen.add(abs_u)
        media_urls.append(abs_u)
    return abs_u


def _render_single_inline(child: Any, media_urls: list[str], seen_media: set[str]) -> str:
    tag = child.tag.lower()
    if tag == "br":
        return "\n"
    if tag in ("strong", "b"):
        inner = _render_inline(child, media_urls, seen_media).strip()
        return f"**{inner}**" if inner else ""
    if tag in ("em", "i"):
        if child.get("data-lucide"):
            return ""
        inner = _render_inline(child, media_urls, seen_media).strip()
        return f"*{inner}*" if inner else ""
    if tag == "code":
        raw = "".join(child.itertext())
        if not raw:
            return ""
        fence = "``" if "`" in raw else "`"
        return f"{fence}{raw}{fence}"
    if tag == "a":
        href = (child.get("href") or "").strip()
        inner = _render_inline(child, media_urls, seen_media).strip()
        if not href or href.startswith("#") or href.lower().startswith("javascript:"):
            return inner
        abs_href = _abs_url(href)
        label = inner or abs_href
        return f"[{label}]({abs_href})"
    if tag == "img":
        src = (child.get("src") or child.get("data-src") or "").strip()
        if _is_content_media_url(src, child):
            abs_src = _record_media(src, media_urls, seen_media)
            alt = _normalize_ws(child.get("alt"))
            return f"![{alt}]({abs_src})"
        return ""
    return _render_inline(child, media_urls, seen_media)


def _render_inline(node: Any, media_urls: list[str], seen_media: set[str]) -> str:
    parts: list[str] = []
    if node.text:
        parts.append(node.text)
    for child in node:
        if isinstance(child.tag, str):
            parts.append(_render_single_inline(child, media_urls, seen_media))
        if child.tail:
            parts.append(child.tail)
    return "".join(parts)


def _collapse_inline_ws(text: str) -> str:
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    return "\n".join(lines).strip()


def _render_list(
    list_el: Any,
    ordered: bool,
    indent: int,
    media_urls: list[str],
    seen_media: set[str],
) -> str:
    lines: list[str] = []
    idx = 1
    prefix_pad = "  " * indent
    for child in list_el:
        if not isinstance(child.tag, str) or child.tag.lower() != "li":
            continue
        marker = f"{idx}." if ordered else "-"
        idx += 1
        inline_parts: list[str] = []
        nested_blocks: list[str] = []
        if child.text:
            inline_parts.append(child.text)
        for sub in child:
            if not isinstance(sub.tag, str):
                if sub.tail:
                    inline_parts.append(sub.tail)
                continue
            stag = sub.tag.lower()
            if stag in ("ul", "ol"):
                nested_blocks.append(
                    _render_list(sub, stag == "ol", indent + 1, media_urls, seen_media)
                )
            else:
                inline_parts.append(_render_single_inline(sub, media_urls, seen_media))
            if sub.tail:
                inline_parts.append(sub.tail)
        item_text = _collapse_inline_ws("".join(inline_parts))
        if item_text:
            lines.append(f"{prefix_pad}{marker} {item_text}")
        elif not nested_blocks:
            continue
        for nb in nested_blocks:
            if nb:
                lines.append(nb)
    return "\n".join(lines)


def _render_table(table_el: Any, media_urls: list[str], seen_media: set[str]) -> str:
    rows: list[list[str]] = []
    for tr in table_el.xpath(".//tr"):
        cells: list[str] = []
        for cell in tr:
            if not isinstance(cell.tag, str) or cell.tag.lower() not in ("th", "td"):
                continue
            text = _collapse_inline_ws(_render_inline(cell, media_urls, seen_media))
            cells.append(text.replace("\n", " ").replace("|", "\\|"))
        if cells:
            rows.append(cells)
    if not rows:
        return ""
    col_count = max(len(r) for r in rows)
    padded = [r + [""] * (col_count - len(r)) for r in rows]
    lines = [
        "| " + " | ".join(padded[0]) + " |",
        "| " + " | ".join("---" for _ in range(col_count)) + " |",
    ]
    for row in padded[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def _render_blocks(node: Any, media_urls: list[str], seen_media: set[str]) -> list[str]:
    blocks: list[str] = []
    inline_buf: list[str] = []

    def _flush_inline() -> None:
        if not inline_buf:
            return
        text = _collapse_inline_ws("".join(inline_buf))
        inline_buf.clear()
        if text:
            blocks.append(text)

    if node.text and node.text.strip():
        inline_buf.append(node.text)

    for child in node:
        if not isinstance(child.tag, str):
            if child.tail:
                inline_buf.append(child.tail)
            continue
        tag = child.tag.lower()
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            _flush_inline()
            level = int(tag[1])
            text = _collapse_inline_ws(_render_inline(child, media_urls, seen_media))
            if text:
                blocks.append(f"{'#' * level} {text.replace(chr(10), ' ')}")
        elif tag == "p":
            _flush_inline()
            text = _collapse_inline_ws(_render_inline(child, media_urls, seen_media))
            if text:
                blocks.append(text)
        elif tag in ("ul", "ol"):
            _flush_inline()
            rendered = _render_list(child, tag == "ol", 0, media_urls, seen_media)
            if rendered:
                blocks.append(rendered)
        elif tag == "blockquote":
            _flush_inline()
            inner_blocks = _render_blocks(child, media_urls, seen_media)
            if inner_blocks:
                quoted = "\n\n".join(inner_blocks)
                blocks.append(
                    "\n".join(f"> {line}" if line else ">" for line in quoted.split("\n"))
                )
        elif tag == "pre":
            _flush_inline()
            code_el = child.xpath("./code")
            lang = ""
            if code_el:
                cls = code_el[0].get("class") or ""
                lang_m = _LANG_CLASS_RE.search(cls)
                if lang_m:
                    lang = lang_m.group(1)
                raw_code = "".join(code_el[0].itertext())
            else:
                raw_code = "".join(child.itertext())
            raw_code = raw_code.strip("\r\n")
            blocks.append(f"```{lang}\n{raw_code}\n```")
        elif tag == "hr":
            _flush_inline()
            blocks.append("---")
        elif tag == "table":
            _flush_inline()
            tbl = _render_table(child, media_urls, seen_media)
            if tbl:
                blocks.append(tbl)
        elif tag in (
            "div",
            "section",
            "article",
            "figure",
            "figcaption",
            "header",
            "footer",
            "main",
        ):
            _flush_inline()
            blocks.extend(_render_blocks(child, media_urls, seen_media))
        elif tag == "img":
            _flush_inline()
            src = (child.get("src") or child.get("data-src") or "").strip()
            if _is_content_media_url(src, child):
                abs_src = _record_media(src, media_urls, seen_media)
                alt = _normalize_ws(child.get("alt"))
                blocks.append(f"![{alt}]({abs_src})")
        else:
            inline_buf.append(_render_single_inline(child, media_urls, seen_media))

        if child.tail:
            inline_buf.append(child.tail)

    _flush_inline()
    return blocks


def _clean_markdown(md: str) -> str:
    md = md.replace("\r\n", "\n").replace("\r", "\n")
    md = re.sub(r"[ \t]+\n", "\n", md)
    md = re.sub(r"\n{3,}", "\n\n", md)
    return md.strip()


def _extract_jsonld_author(jsonld: dict[str, Any] | None) -> tuple[str, str]:
    if not jsonld:
        return "", ""
    author = jsonld.get("author")
    if isinstance(author, list) and author:
        author = author[0]
    if isinstance(author, str):
        name = author.strip()
        handle = name if name.startswith("@") else ""
        return name, handle
    if not isinstance(author, dict):
        return "", ""
    name = str(author.get("name") or "").strip()
    handle = ""
    alt_name = str(author.get("alternateName") or "").strip()
    if alt_name.startswith("@"):
        handle = alt_name
    if not handle:
        author_url = str(author.get("url") or "").strip()
        if author_url:
            parsed = urlparse(author_url)
            author_m = _AUTHOR_PATH_RE.match(parsed.path)
            if author_m:
                handle = f"@{author_m.group(1)}"
            elif is_exact_host((parsed.hostname or "").lower(), _X_HOSTS):
                seg = parsed.path.strip("/").split("/")[0]
                if seg and re.fullmatch(r"[A-Za-z0-9_]{1,30}", seg):
                    handle = f"@{seg}"
    return name, handle


def _parse_thread_detail(
    raw_html: str,
    thread_id: str,
    max_chars: int = 24000,
    url: str | None = None,
) -> SignalDetail:
    doc = _parse_doc(raw_html, url=url)
    jsonld = _extract_jsonld_article(doc)

    article_nodes = doc.xpath('//article[@id="thread"]')
    article_el = article_nodes[0] if article_nodes else None

    if article_el is None and jsonld is None:
        raise RadarError(
            "parse_error",
            f"Could not find <article id='thread'> or JSON-LD Article for thread {thread_id}",
            source="x",
            url=url,
        )

    title = ""
    author_name = ""
    author_handle = ""
    topics: list[str] = []
    views = 0
    published_date: str | None = None
    read_time: str | None = None
    total_posts: int | None = None
    content_type = "thread"
    media_urls: list[str] = []
    seen_media: set[str] = set()
    markdown = ""

    if article_el is not None:
        raw_total = (article_el.get("data-total-posts") or "").strip()
        if raw_total.isdigit():
            total_posts = int(raw_total)

        header_nodes = article_el.xpath("./header") or article_el.xpath(".//header")
        header_el = header_nodes[0] if header_nodes else None
        if header_el is not None:
            topics = _extract_unique_topics(header_el)
            h1_list = header_el.xpath(".//h1")
            if h1_list:
                title = _el_text(h1_list[0])

            for anchor in header_el.xpath(".//a[@href]"):
                href = (anchor.get("href") or "").strip()
                author_m = _AUTHOR_PATH_RE.match(urlparse(href).path)
                if author_m:
                    a_text = _normalize_ws(" ".join(t for t in anchor.itertext() if t))
                    handle_m = _HANDLE_FIND_RE.search(a_text)
                    if handle_m:
                        author_handle = f"@{handle_m.group(1)}"
                        name_candidate = _normalize_ws(a_text.replace(handle_m.group(0), ""))
                        if name_candidate:
                            author_name = name_candidate
                    else:
                        author_handle = f"@{author_m.group(1)}"
                        if a_text:
                            author_name = a_text
                    if not author_name:
                        for sub in anchor.iter():
                            if not isinstance(sub.tag, str) or any(
                                isinstance(c.tag, str) for c in sub
                            ):
                                continue
                            st = _el_text(sub)
                            if st and not st.startswith("@"):
                                author_name = st
                                break
                    break

            if not author_handle:
                handle_m = _HANDLE_FIND_RE.search(_el_text(header_el))
                if handle_m:
                    author_handle = f"@{handle_m.group(1)}"

            views = _extract_views(header_el)
            published_date = _extract_detail_published_date(header_el)
            read_time, _ = _extract_read_time(header_el)

        prose_nodes = article_el.xpath(
            './article[contains(concat(" ", normalize-space(@class), " "), " prose ")]'
        )
        if not prose_nodes:
            prose_nodes = article_el.xpath(
                './/article[contains(concat(" ", normalize-space(@class), " "), " prose ")]'
            )

        if prose_nodes:
            content_type = "article"
            prose_el = prose_nodes[0]
            _strip_noise(prose_el)
            markdown = "\n\n".join(_render_blocks(prose_el, media_urls, seen_media)).strip()
        else:
            post_nodes = article_el.xpath('./div[starts-with(@id,"post-")]')
            if not post_nodes:
                post_nodes = article_el.xpath('.//div[starts-with(@id,"post-")]')
            if post_nodes:
                content_type = "thread"
                post_sections: list[str] = []
                for idx, post_el in enumerate(post_nodes, start=1):
                    _strip_noise(post_el)
                    reading_nodes = [
                        el
                        for el in post_el.iter()
                        if isinstance(el.tag, str) and _has_class(el, "reading-text")
                    ]
                    body_chunks: list[str] = []
                    if reading_nodes:
                        for rnode in reading_nodes:
                            chunk = "\n\n".join(_render_blocks(rnode, media_urls, seen_media)).strip()
                            if chunk:
                                body_chunks.append(chunk)
                    else:
                        chunk = "\n\n".join(_render_blocks(post_el, media_urls, seen_media)).strip()
                        if chunk:
                            body_chunks.append(chunk)

                    for img in post_el.xpath(".//img"):
                        src = (img.get("src") or img.get("data-src") or "").strip()
                        if _is_content_media_url(src, img):
                            abs_src = _abs_url(src)
                            if abs_src not in seen_media:
                                _record_media(src, media_urls, seen_media)
                                alt = _normalize_ws(img.get("alt"))
                                body_chunks.append(f"![{alt}]({abs_src})")

                    post_body = "\n\n".join(body_chunks).strip()
                    if post_body:
                        post_sections.append(f"### {idx}.\n\n{post_body}")

                markdown = "\n\n".join(post_sections)
                if total_posts is None:
                    total_posts = len(post_nodes)

    if jsonld:
        if not title and jsonld.get("headline"):
            title = _normalize_ws(html_mod.unescape(str(jsonld["headline"])))
        ld_name, ld_handle = _extract_jsonld_author(jsonld)
        if not author_name and ld_name:
            author_name = ld_name
        if not author_handle and ld_handle:
            author_handle = ld_handle
        if not published_date and jsonld.get("datePublished"):
            published_date = _sanitize_published_date(str(jsonld["datePublished"]))
        if not markdown and jsonld.get("articleBody"):
            content_type = "article"
            markdown = html_mod.unescape(str(jsonld["articleBody"]))
            images = jsonld.get("image")
            if isinstance(images, str):
                images = [images]
            if isinstance(images, list):
                for img_item in images:
                    img_url = img_item.get("url") if isinstance(img_item, dict) else img_item
                    if isinstance(img_url, str) and _is_content_media_url(img_url):
                        _record_media(img_url, media_urls, seen_media)

    if not markdown.strip():
        raise RadarError(
            "parse_error",
            f"No article body or thread posts extracted for thread {thread_id}",
            source="x",
            url=url,
        )

    markdown = _clean_markdown(markdown)
    markdown, truncated = truncate_markdown(markdown, max_chars)

    if not author_name and author_handle:
        author_name = author_handle.lstrip("@")

    tn_url = f"{_BASE_URL}/thread/{thread_id}/"
    x_url = _build_x_url(author_handle, thread_id)
    metrics: dict[str, Any] = {
        "views": views,
        "total_posts": total_posts,
        "read_time": read_time,
    }
    if author_name:
        metrics["author_name"] = author_name
    metrics["thread_navigator_url"] = tn_url

    return SignalDetail(
        id=f"x:{thread_id}",
        source="x",
        title=title,
        url=x_url or tn_url,
        author=author_handle or author_name,
        published_at=published_date,
        content_type=content_type,
        tags=topics,
        metrics=metrics,
        markdown=markdown,
        truncated=truncated,
        media_urls=media_urls,
    )


def _card_to_signal(card: dict[str, Any]) -> SignalItem:
    tn_url = card["url"]
    x_url = card["x_url"]
    primary_url = x_url or tn_url
    views = int(card.get("views") or 0)
    score = normalize_signal_score(views, _X_VIEWS_SCALE)
    extra: dict[str, Any] = {
        "thread_id": card["thread_id"],
        "thread_navigator_url": tn_url,
        "site_rank": card["site_rank"],
    }
    if x_url:
        extra["x_url"] = x_url
    if card.get("relative_time"):
        extra["relative_time"] = card["relative_time"]
    if card.get("read_time"):
        extra["read_time"] = card["read_time"]
    if card.get("read_minutes") is not None:
        extra["read_minutes"] = card["read_minutes"]

    return SignalItem(
        id=f"x:{card['thread_id']}",
        source="x",
        title=card["title"],
        url=primary_url,
        canonical_url=canonicalize_url(primary_url),
        discussion_url=tn_url,
        author=card["author_handle"],
        summary=card["excerpt"],
        published_at=card["published_date"] or (card["relative_time"] or None),
        content_type=card["content_type"],
        tags=list(card["topics"]),
        metrics={"views": views},
        signal_score=score,
        consensus_count=1,
        matched_sources=["x"],
        extra=extra,
    )


class XThreadNavigatorProvider(BaseProvider):
    """Fetch X threads, long-form articles, authors, and details via Thread Navigator."""

    name = "x"
    display_name = "X (via Thread Navigator)"
    category = "social"
    supports_search = True
    supports_author = True
    supports_read = True

    def __init__(
        self,
        config: ConfigManager,
        fetcher: HttpFetcher,
        socq: SocQClient | None = None,
    ) -> None:
        self.config = config
        self.fetcher = fetcher
        self.socq = socq if socq is not None else SocQClient(config, getattr(fetcher, "cache", None))

    def _socq_cap(self, limit: int) -> int:
        cap = self.socq.max_results_per_call()
        return max(1, min(cap, int(limit) if limit > 0 else cap))

    @staticmethod
    def _socq_note(task_meta: dict[str, Any], hit: bool, ttl_sec: int, label: str) -> str:
        hours = max(1, ttl_sec // 3600)
        if hit:
            return f"{label} via SocQ (cached {hours}h)"
        credits = task_meta.get("credits_amount")
        return f"{label} via SocQ (credits used: {credits}; cached {hours}h)"

    def _map_socq_x_item(
        self,
        row: dict[str, Any],
        *,
        rank_idx: int,
        total: int,
        content_type: str = "post",
    ) -> SignalItem | None:
        if not isinstance(row, dict):
            return None
        url = str(row.get("url") or "").strip()
        raw_id = str(row.get("id") or "").strip()
        text = str(row.get("text") or row.get("title") or row.get("name") or "").strip()
        keyword = str(row.get("keyword") or row.get("trend") or "").strip()
        title = str(row.get("title") or keyword or "").strip()
        if not title and text:
            first = re.sub(r"\s+", " ", text).strip()
            title = first[:90] + ("…" if len(first) > 90 else "")
        if not url and keyword:
            url = f"https://x.com/search?q={quote_plus(keyword)}"
        if not raw_id and url:
            m = re.search(r"/status/(\d+)", url)
            raw_id = m.group(1) if m else url.rstrip("/").split("/")[-1][:24]
        if not raw_id and not title:
            return None
        if not title:
            title = f"X {content_type} {raw_id}"
        author_raw = row.get("author")
        author = ""
        if isinstance(author_raw, dict):
            uname = str(author_raw.get("username") or author_raw.get("handle") or "").strip().lstrip("@")
            author = f"@{uname}" if uname else str(author_raw.get("name") or "").strip()
        elif isinstance(author_raw, str):
            author = author_raw.strip()

        metrics_raw = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
        metrics: dict[str, Any] = {}
        for src_k, dst_k in (
            ("views_count", "views"),
            ("likes_count", "likes"),
            ("retweets_count", "reposts"),
            ("reposts_count", "reposts"),
            ("replies_count", "replies"),
            ("comments_count", "replies"),
            ("bookmarks_count", "bookmarks"),
        ):
            val = metrics_raw.get(src_k)
            if val is not None:
                try:
                    metrics[dst_k] = int(float(str(val).replace(",", "")))
                except (TypeError, ValueError):
                    pass

        weighted = (
            int(metrics.get("likes", 0))
            + 2 * int(metrics.get("reposts", 0))
            + 2 * int(metrics.get("replies", 0))
            + int(metrics.get("bookmarks", 0))
        )
        if weighted > 0:
            score = normalize_signal_score(float(weighted), 5000.0)
        elif metrics.get("views", 0):
            score = normalize_signal_score(float(metrics["views"]), 100_000.0)
        else:
            span = max(1, total - 1)
            score = round(65.0 - (30.0 * rank_idx / span), 1)

        summary = re.sub(r"\s+", " ", text).strip()
        if len(summary) > 360:
            summary = summary[:359].rstrip() + "…"

        return SignalItem(
            id=f"x:{raw_id or rank_idx}",
            source=self.name,
            title=title,
            url=url or f"https://x.com/i/status/{raw_id}",
            canonical_url=canonicalize_url(url) if url.startswith(("http://", "https://")) else url,
            discussion_url=url or None,
            author=author,
            summary=summary,
            published_at=str(row.get("published_at") or row.get("created_at") or "").strip() or None,
            content_type=content_type,
            tags=["x", "socq"],
            metrics=metrics,
            signal_score=score,
            consensus_count=1,
            matched_sources=[self.name],
            extra={"backend": "socq"},
        )

    def _validate_topic(self, topic: str | None) -> str | None:
        if topic is None:
            return None
        slug = topic.strip().lower()
        if not slug:
            return None
        if slug not in KNOWN_X_TOPICS:
            valid = ", ".join(sorted(KNOWN_X_TOPICS.keys()))
            raise RadarError(
                "invalid_argument",
                f"Unknown X topic {topic!r}. Valid slugs: {valid}",
                source=self.name,
            )
        return slug

    def _validate_content_type(self, content_type: str) -> str:
        ct = (content_type or "all").strip().lower()
        if ct not in ("all", "article", "thread"):
            raise RadarError(
                "invalid_argument",
                f"Invalid content_type {content_type!r}. Must be one of: all, article, thread.",
                source=self.name,
            )
        return ct

    async def fetch_feed(
        self,
        *,
        category: str | None = None,
        content_type: str = "all",
        timeframe: str = "daily",
        min_score: float = 0,
        pages: int = 2,
        limit: int = 15,
        sort_by: str = "score",
        force_refresh: bool = False,
    ) -> ProviderFetchResult:
        del timeframe
        if (category or "").strip().lower() == "native-trends":
            if not self.socq.is_configured():
                raise RadarError(
                    "disabled",
                    "Set SOCQ_API_KEY env var to fetch native X trends via SocQ.",
                    source=self.name,
                )
            eff_limit = self._socq_cap(limit)
            ttl = self.socq.feed_ttl_sec()
            # OpenAPI: x/trends requires results_limit >= 20.
            rows, meta, hit, ts = await self.socq.run_task(
                "x/trends",
                {"woeids": [1], "results_limit": max(20, eff_limit)},
                ttl_sec=ttl,
                force_refresh=force_refresh,
                source=self.name,
                limit=eff_limit,
            )
            mapped = [
                it
                for idx, row in enumerate(rows)
                if (it := self._map_socq_x_item(row, rank_idx=idx, total=len(rows), content_type="trend")) is not None
                and it.signal_score >= float(min_score)
            ]
            selected = mapped[:eff_limit]
            return ProviderFetchResult(
                items=selected,
                status=SourceStatus(
                    source=self.name,
                    ok=True,
                    enabled=True,
                    cache_hit=hit,
                    item_count=len(selected),
                    fetched_at=ts,
                    warning=self._socq_note(meta, hit, ttl, "Native X trends"),
                ),
                source_urls=["https://api.socq.ai/v1/x/trends"],
            )

        slug = self._validate_topic(category)
        ct = self._validate_content_type(content_type)
        pages = max(1, min(5, int(pages)))
        limit = max(1, min(50, int(limit)))
        threshold = max(0.0, float(min_score))

        raw_cards: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        source_urls: list[str] = []
        all_cache_hit = True
        latest_fetched_at = 0.0

        for page_num in range(1, pages + 1):
            if ct == "article":
                url = f"{_BASE_URL}/articles/?trending=true"
                if slug:
                    url += f"&topic={slug}"
                if page_num > 1:
                    url += f"&page={page_num}"
                default_ct = "article"
            elif slug is not None:
                url = f"{_BASE_URL}/thread/topics/{slug}/"
                if page_num > 1:
                    url += f"?page={page_num}"
                default_ct = "thread"
            else:
                url = f"{_BASE_URL}/thread/?trending=true"
                if page_num > 1:
                    url += f"&page={page_num}"
                default_ct = "thread"

            raw_html, hit, fetched_at = await self.fetcher.fetch_text(
                url,
                ttl_sec=_LIST_TTL_SEC,
                force_refresh=force_refresh,
                source=self.name,
                check_cf=True,
            )
            source_urls.append(url)
            all_cache_hit = all_cache_hit and hit
            latest_fetched_at = max(latest_fetched_at, fetched_at)

            page_cards, has_next = _parse_list_page(
                raw_html,
                default_content_type=default_ct,
                rank_offset=len(raw_cards),
                url=url,
            )
            if page_num == 1 and not page_cards:
                raise RadarError(
                    "parse_error",
                    "No X cards extracted; Thread Navigator HTML may have changed",
                    source=self.name,
                    url=url,
                )

            for card in page_cards:
                if card["thread_id"] not in seen_ids:
                    seen_ids.add(card["thread_id"])
                    raw_cards.append(card)

            if not has_next:
                break

        items = [_card_to_signal(card) for card in raw_cards]
        if ct == "article":
            items = [it for it in items if it.content_type == "article"]
        elif ct == "thread":
            items = [it for it in items if it.content_type == "thread"]

        items = [it for it in items if it.signal_score >= threshold]

        sb = (sort_by or "score").strip().lower()
        if sb in ("site_rank", "rank"):
            items.sort(key=lambda it: int(it.extra.get("site_rank", 9999)))
        elif sb == "date":
            items.sort(key=lambda it: (it.published_at or "", it.signal_score), reverse=True)
        else:
            items.sort(key=lambda it: (-it.signal_score, int(it.extra.get("site_rank", 9999))))

        warning: str | None = None
        if raw_cards and not items:
            warning = (
                f"No X items matched filters (content_type={ct}, min_score={threshold}). "
                "Try lowering min_score or increasing pages."
            )

        selected = items[:limit]
        return ProviderFetchResult(
            items=selected,
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=all_cache_hit,
                item_count=len(selected),
                fetched_at=latest_fetched_at or time.time(),
                warning=warning,
            ),
            source_urls=source_urls,
        )

    async def search(
        self,
        *,
        query: str,
        topic: str | None = None,
        days: int = 7,
        min_score: float = 0,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> ProviderFetchResult:
        del days
        clean_query = (query or "").strip()
        if not clean_query:
            raise RadarError("invalid_argument", "query must not be empty", source=self.name)

        articles_only = False
        slug: str | None = None
        if topic:
            low_topic = topic.strip().lower()
            if low_topic in ("article", "articles"):
                articles_only = True
            else:
                slug = self._validate_topic(low_topic)

        encoded_q = quote_plus(clean_query)
        threshold = max(0.0, float(min_score))
        limit = max(1, min(50, int(limit)))

        raw_cards: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        source_urls: list[str] = []
        all_cache_hit = True
        latest_fetched_at = 0.0
        primary_err: RadarError | None = None

        try:
            for page_num in (1, 2):
                if articles_only:
                    url = f"{_BASE_URL}/articles/?search={encoded_q}&trending=true"
                    default_ct = "article"
                else:
                    url = f"{_BASE_URL}/thread/?search={encoded_q}&trending=true"
                    default_ct = "thread"
                if page_num > 1:
                    url += f"&page={page_num}"

                raw_html, hit, fetched_at = await self.fetcher.fetch_text(
                    url,
                    ttl_sec=_LIST_TTL_SEC,
                    force_refresh=force_refresh,
                    source=self.name,
                    check_cf=True,
                )
                source_urls.append(url)
                all_cache_hit = all_cache_hit and hit
                latest_fetched_at = max(latest_fetched_at, fetched_at)

                doc = _parse_doc(raw_html, url=url)
                if page_num == 1 and _get_main(doc) is None:
                    raise RadarError(
                        "parse_error",
                        "Missing <main> element on search page; Thread Navigator HTML may have changed",
                        source=self.name,
                        url=url,
                    )

                page_cards, has_next = _parse_list_page(
                    raw_html,
                    default_content_type=default_ct,
                    rank_offset=len(raw_cards),
                    url=url,
                )
                for card in page_cards:
                    if card["thread_id"] not in seen_ids:
                        seen_ids.add(card["thread_id"])
                        raw_cards.append(card)

                if not has_next:
                    break
        except RadarError as exc:
            if exc.code not in ("blocked", "parse_error") or not self.socq.is_configured():
                raise
            primary_err = exc

        items = [_card_to_signal(card) for card in raw_cards]
        if articles_only:
            items = [it for it in items if it.content_type == "article"]
        if slug:
            items = [it for it in items if slug in it.tags]
        items = [it for it in items if it.signal_score >= threshold]
        items.sort(key=lambda it: (-it.signal_score, int(it.extra.get("site_rank", 9999))))

        if (primary_err is not None or (not items and not raw_cards)) and self.socq.is_configured():
            try:
                eff_limit = self._socq_cap(limit)
                ttl = self.socq.search_ttl_sec()
                rows, meta, hit, ts = await self.socq.run_task(
                    "x/search",
                    {"query": clean_query, "results_limit": eff_limit, "sort_by": "top"},
                    ttl_sec=ttl,
                    force_refresh=force_refresh,
                    source=self.name,
                    limit=eff_limit,
                )
                socq_items = [
                    it
                    for idx, row in enumerate(rows)
                    if (it := self._map_socq_x_item(row, rank_idx=idx, total=len(rows), content_type="post")) is not None
                    and it.signal_score >= threshold
                ]
                socq_items.sort(key=lambda it: it.signal_score, reverse=True)
                selected = socq_items[:eff_limit]
                reason = primary_err.code if primary_err is not None else "no Thread Navigator results"
                return ProviderFetchResult(
                    items=selected,
                    status=SourceStatus(
                        source=self.name,
                        ok=True,
                        enabled=True,
                        cache_hit=hit,
                        item_count=len(selected),
                        fetched_at=ts,
                        warning=self._socq_note(meta, hit, ttl, f"Thread Navigator fallback ({reason})"),
                    ),
                    source_urls=[*source_urls, "https://api.socq.ai/v1/x/search"],
                )
            except RadarError as socq_exc:
                if primary_err is not None:
                    raise primary_err from socq_exc
                warning = f"No X search results found for {clean_query!r}; SocQ fallback failed: {socq_exc.message}"
                return ProviderFetchResult(
                    items=[],
                    status=SourceStatus(
                        source=self.name,
                        ok=True,
                        enabled=True,
                        cache_hit=all_cache_hit,
                        item_count=0,
                        fetched_at=latest_fetched_at or time.time(),
                        warning=warning,
                    ),
                    source_urls=source_urls,
                )

        if primary_err is not None:
            raise primary_err

        warning = None
        if not items:
            if not raw_cards:
                warning = f"No X search results found for {clean_query!r}."
            else:
                warning = (
                    f"No X search results matched filters (topic={slug}, min_score={threshold})."
                )

        selected = items[:limit]
        return ProviderFetchResult(
            items=selected,
            status=SourceStatus(
                source=self.name,
                ok=True,
                enabled=True,
                cache_hit=all_cache_hit,
                item_count=len(selected),
                fetched_at=latest_fetched_at or time.time(),
                warning=warning,
            ),
            source_urls=source_urls,
        )

    async def get_author(
        self,
        *,
        handle: str,
        min_score: float = 0,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], ProviderFetchResult]:
        slug = (handle or "").strip().lstrip("@").lower()
        if not _HANDLE_SLUG_RE.fullmatch(slug):
            raise RadarError(
                "invalid_argument",
                f"Invalid X handle {handle!r}. Expected alphanumeric/underscore handle.",
                source=self.name,
            )

        threshold = max(0.0, float(min_score))
        limit = max(1, min(50, int(limit)))

        profile: dict[str, Any] = {
            "name": slug,
            "handle": f"@{slug}",
            "x_url": f"https://x.com/{slug}",
            "total_threads": None,
            "topics": [],
        }
        raw_cards: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        source_urls: list[str] = []
        all_cache_hit = True
        latest_fetched_at = 0.0
        primary_err: RadarError | None = None

        try:
            for page_num in (1, 2):
                url = f"{_BASE_URL}/author/{slug}/"
                if page_num > 1:
                    url += f"?page={page_num}"

                raw_html, hit, fetched_at = await self.fetcher.fetch_text(
                    url,
                    ttl_sec=_LIST_TTL_SEC,
                    force_refresh=force_refresh,
                    source=self.name,
                    check_cf=True,
                )
                source_urls.append(url)
                all_cache_hit = all_cache_hit and hit
                latest_fetched_at = max(latest_fetched_at, fetched_at)

                if page_num == 1:
                    doc = _parse_doc(raw_html, url=url)
                    if _get_main(doc) is None:
                        raise RadarError(
                            "parse_error",
                            "Missing <main> element on author page; Thread Navigator HTML may have changed",
                            source=self.name,
                            url=url,
                        )
                    profile = _parse_author_profile(raw_html, slug, url=url)

                page_cards, has_next = _parse_list_page(
                    raw_html,
                    default_content_type="thread",
                    rank_offset=len(raw_cards),
                    url=url,
                )
                profile_handle = (profile.get("handle") or "").strip()
                if profile_handle and not profile_handle.startswith("@"):
                    profile_handle = f"@{profile_handle}"
                for card in page_cards:
                    tid = card["thread_id"]
                    if tid not in seen_ids:
                        if not card["author_handle"] and profile_handle:
                            card["author_handle"] = profile_handle
                            card["x_url"] = _build_x_url(profile_handle, tid)
                        seen_ids.add(tid)
                        raw_cards.append(card)

                if not has_next:
                    break
        except RadarError as exc:
            if exc.code not in ("not_found", "blocked", "parse_error") or not self.socq.is_configured():
                raise
            primary_err = exc

        items = [_card_to_signal(card) for card in raw_cards]
        items = [it for it in items if it.signal_score >= threshold]
        items.sort(key=lambda it: int(it.extra.get("site_rank", 9999)))

        if (primary_err is not None or (not items and not raw_cards)) and self.socq.is_configured():
            try:
                eff_limit = self._socq_cap(limit)
                ttl = self.socq.feed_ttl_sec()
                rows, meta, hit, ts = await self.socq.run_task(
                    "x/user-posts",
                    {"usernames": [slug], "results_limit": eff_limit},
                    ttl_sec=ttl,
                    force_refresh=force_refresh,
                    source=self.name,
                    limit=eff_limit,
                )
                socq_items = [
                    it
                    for idx, row in enumerate(rows)
                    if (it := self._map_socq_x_item(row, rank_idx=idx, total=len(rows), content_type="post")) is not None
                    and it.signal_score >= threshold
                ]
                selected = socq_items[:eff_limit]
                reason = primary_err.code if primary_err is not None else "no Thread Navigator threads"
                return (
                    profile,
                    ProviderFetchResult(
                        items=selected,
                        status=SourceStatus(
                            source=self.name,
                            ok=True,
                            enabled=True,
                            cache_hit=hit,
                            item_count=len(selected),
                            fetched_at=ts,
                            warning=self._socq_note(meta, hit, ttl, f"Author posts fallback ({reason})"),
                        ),
                        source_urls=[*source_urls, "https://api.socq.ai/v1/x/user-posts"],
                    ),
                )
            except RadarError as socq_exc:
                if primary_err is not None:
                    raise primary_err from socq_exc

        if primary_err is not None:
            raise primary_err

        warning: str | None = None
        if not items:
            if not raw_cards:
                warning = f"No X threads found for author @{slug}."
            else:
                warning = f"No X threads for @{slug} matched min_score={threshold}."

        selected = items[:limit]
        return (
            profile,
            ProviderFetchResult(
                items=selected,
                status=SourceStatus(
                    source=self.name,
                    ok=True,
                    enabled=True,
                    cache_hit=all_cache_hit,
                    item_count=len(selected),
                    fetched_at=latest_fetched_at or time.time(),
                    warning=warning,
                ),
                source_urls=source_urls,
            ),
        )

    def can_read(self, url_or_id: str) -> bool:
        if not isinstance(url_or_id, str):
            return False
        raw = url_or_id.strip()
        if not raw:
            return False
        if re.fullmatch(r"\d{10,}", raw):
            return True
        parsed = urlparse(raw)
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""
        if is_exact_host(host, _TN_HOSTS) and re.search(r"/thread/\d+(?:/|$)", path):
            return True
        if is_exact_host(host, _X_HOSTS) and re.search(r"/status/\d+(?:/|$)", path):
            return True
        return False

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        del include_comments
        thread_id = extract_thread_id(url_or_id)
        max_chars = int(max_chars)
        if max_chars <= 0:
            raise RadarError("invalid_argument", "max_chars must be > 0", source=self.name)

        url = f"{_BASE_URL}/thread/{thread_id}/"
        try:
            raw_html, cache_hit, fetched_at = await self.fetcher.fetch_text(
                url,
                ttl_sec=_DETAIL_TTL_SEC,
                force_refresh=force_refresh,
                source=self.name,
                check_cf=True,
            )
            detail = _parse_thread_detail(raw_html, thread_id=thread_id, max_chars=max_chars, url=url)
            return (
                detail,
                SourceStatus(
                    source=self.name,
                    ok=True,
                    enabled=True,
                    cache_hit=cache_hit,
                    item_count=1,
                    fetched_at=fetched_at,
                ),
            )
        except RadarError as exc:
            if exc.code not in ("not_found", "blocked", "parse_error") or not self.socq.is_configured():
                raise
            raw_target = (url_or_id or "").strip()
            parsed = urlparse(raw_target)
            x_url = (
                raw_target
                if is_exact_host((parsed.hostname or "").lower(), _X_HOSTS)
                else f"https://x.com/i/status/{thread_id}"
            )
            ttl = self.socq.detail_ttl_sec()
            cap = min(self.socq.max_results_per_call(), 20)
            rows: list[dict[str, Any]] = []
            meta: dict[str, Any] = {}
            hit = False
            ts = time.time()
            used_ep = "x/thread-context"
            try:
                rows, meta, hit, ts = await self.socq.run_task(
                    "x/thread-context",
                    {"urls": [x_url], "results_limit": cap},
                    ttl_sec=ttl,
                    force_refresh=force_refresh,
                    source=self.name,
                    limit=cap,
                )
            except RadarError:
                rows = []
            if not rows:
                used_ep = "x/posts"
                try:
                    rows, meta, hit, ts = await self.socq.run_task(
                        "x/posts",
                        {"urls": [x_url]},
                        ttl_sec=ttl,
                        force_refresh=force_refresh,
                        source=self.name,
                        limit=5,
                    )
                except RadarError as posts_exc:
                    raise exc from posts_exc
            if not rows:
                raise exc

            first = rows[0]
            author_raw = first.get("author")
            author = ""
            if isinstance(author_raw, dict):
                uname = str(author_raw.get("username") or author_raw.get("handle") or "").strip().lstrip("@")
                author = f"@{uname}" if uname else str(author_raw.get("name") or "").strip()
            elif isinstance(author_raw, str):
                author = author_raw.strip()
            lead_text = str(first.get("text") or "").strip()
            title = str(first.get("title") or "").strip() or (
                re.sub(r"\s+", " ", lead_text)[:90] if lead_text else f"X post {thread_id}"
            )
            published_at = str(first.get("published_at") or first.get("created_at") or "").strip() or None
            metrics_raw = first.get("metrics") if isinstance(first.get("metrics"), dict) else {}
            sections = [f"# {title}", "", f"- **URL**: {first.get('url') or x_url}"]
            if author:
                sections.append(f"- **Author**: {author}")
            if published_at:
                sections.append(f"- **Published**: {published_at}")
            if metrics_raw:
                sections.append(
                    "- **Metrics**: " + " | ".join(f"{k}: {v}" for k, v in metrics_raw.items() if v is not None)
                )
            sections.append("")
            for idx, post in enumerate(rows, start=1):
                ptext = str(post.get("text") or "").strip()
                if not ptext:
                    continue
                if len(rows) > 1:
                    sections.append(f"### {idx}.\n\n{ptext}")
                else:
                    sections.append(ptext)
                sections.append("")
            markdown, truncated = truncate_markdown("\n".join(sections).strip(), max_chars)
            warning = self._socq_note(meta, hit, ttl, f"Thread Navigator fallback ({exc.code} -> {used_ep})")
            detail = SignalDetail(
                id=f"x:{thread_id}",
                source=self.name,
                title=title,
                url=str(first.get("url") or x_url),
                author=author,
                published_at=published_at,
                content_type="thread" if len(rows) > 1 else "post",
                tags=["x", "socq"],
                metrics=dict(metrics_raw),
                markdown=markdown,
                truncated=truncated,
                warning=warning,
            )
            return (
                detail,
                SourceStatus(
                    source=self.name,
                    ok=True,
                    enabled=True,
                    cache_hit=hit,
                    item_count=1,
                    fetched_at=ts,
                    warning=warning,
                ),
            )
