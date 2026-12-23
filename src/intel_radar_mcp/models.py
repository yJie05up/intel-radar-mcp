"""Core data models, error types, and verified X topic metadata for intel-radar."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

_X_TOPIC_BASE = "https://threadnavigator.com/thread/topics"

KNOWN_X_TOPICS: dict[str, dict[str, str]] = {
    "ai-ml": {
        "name_en": "AI & ML",
        "name_zh": "人工智能与机器学习",
        "emoji": "🤖",
        "url": f"{_X_TOPIC_BASE}/ai-ml/",
    },
    "business-startup": {
        "name_en": "Business & Startup",
        "name_zh": "商业与创业",
        "emoji": "💼",
        "url": f"{_X_TOPIC_BASE}/business-startup/",
    },
    "design-ux": {
        "name_en": "Design & UX",
        "name_zh": "设计与体验",
        "emoji": "🎨",
        "url": f"{_X_TOPIC_BASE}/design-ux/",
    },
    "entertainment": {
        "name_en": "Entertainment",
        "name_zh": "娱乐与文化",
        "emoji": "🎬",
        "url": f"{_X_TOPIC_BASE}/entertainment/",
    },
    "finance-crypto": {
        "name_en": "Finance & Crypto",
        "name_zh": "金融与加密",
        "emoji": "💰",
        "url": f"{_X_TOPIC_BASE}/finance-crypto/",
    },
    "marketing-growth": {
        "name_en": "Marketing & Growth",
        "name_zh": "营销与增长",
        "emoji": "📈",
        "url": f"{_X_TOPIC_BASE}/marketing-growth/",
    },
    "news-politics": {
        "name_en": "News & Politics",
        "name_zh": "新闻与政治",
        "emoji": "📰",
        "url": f"{_X_TOPIC_BASE}/news-politics/",
    },
    "personal-life": {
        "name_en": "Personal Life",
        "name_zh": "个人与生活",
        "emoji": "🌱",
        "url": f"{_X_TOPIC_BASE}/personal-life/",
    },
    "productivity": {
        "name_en": "Productivity",
        "name_zh": "效率与方法",
        "emoji": "⚡",
        "url": f"{_X_TOPIC_BASE}/productivity/",
    },
    "science-research": {
        "name_en": "Science & Research",
        "name_zh": "科学与研究",
        "emoji": "🔬",
        "url": f"{_X_TOPIC_BASE}/science-research/",
    },
    "sports": {
        "name_en": "Sports",
        "name_zh": "体育",
        "emoji": "⚽",
        "url": f"{_X_TOPIC_BASE}/sports/",
    },
    "tech-development": {
        "name_en": "Tech & Development",
        "name_zh": "技术与开发",
        "emoji": "💻",
        "url": f"{_X_TOPIC_BASE}/tech-development/",
    },
}

VALID_ERROR_CODES: frozenset[str] = frozenset(
    {
        "http_error",
        "rate_limited",
        "blocked",
        "network_error",
        "parse_error",
        "not_found",
        "invalid_argument",
        "disabled",
        "internal_error",
    }
)


class RadarError(Exception):
    """Structured error raised across intel-radar providers and engine."""

    def __init__(
        self,
        code: str,
        message: str,
        source: str | None = None,
        status_code: int | None = None,
        url: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code if code in VALID_ERROR_CODES else "internal_error"
        self.message = message
        self.source = source
        self.status_code = status_code
        self.url = url

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "source": self.source,
            "status_code": self.status_code,
            "url": self.url,
        }


@dataclass
class SignalItem:
    id: str
    source: str
    title: str
    url: str
    canonical_url: str
    discussion_url: str | None = None
    author: str = ""
    summary: str = ""
    published_at: str | None = None
    content_type: str = "post"
    tags: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    signal_score: float = 0.0
    consensus_count: int = 1
    matched_sources: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SignalDetail:
    id: str
    source: str
    title: str
    url: str
    author: str = ""
    published_at: str | None = None
    content_type: str = "article"
    tags: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    markdown: str = ""
    truncated: bool = False
    media_urls: list[str] = field(default_factory=list)
    comments: list[dict[str, Any]] = field(default_factory=list)
    warning: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SourceStatus:
    source: str
    ok: bool
    enabled: bool = True
    cache_hit: bool = False
    item_count: int = 0
    fetched_at: float | None = None
    error: dict[str, Any] | None = None
    warning: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RadarMeta:
    fetched_at: float
    cache_hit: bool
    raw_count: int
    filtered_count: int
    deduped_count: int = 0
    source_status: dict[str, dict[str, Any]] = field(default_factory=dict)
    source_urls: list[str] = field(default_factory=list)
    warning: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
