"""Abstract base provider contract and provider registry."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from typing import Any

from ..config import ConfigManager
from ..http_base import HttpFetcher
from ..models import RadarError, SignalDetail, SignalItem, SourceStatus


@dataclass
class ProviderFetchResult:
    items: list[SignalItem]
    status: SourceStatus
    source_urls: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class BaseProvider(ABC):
    """Base contract implemented by all intel-radar source providers."""

    name: str = ""
    display_name: str = ""
    category: str = "general"
    supports_search: bool = False
    supports_author: bool = False
    supports_read: bool = False
    requires_auth: bool = False

    def __init__(self, config: ConfigManager, fetcher: HttpFetcher) -> None:
        self.config = config
        self.fetcher = fetcher

    def is_enabled(self, config: ConfigManager) -> tuple[bool, str | None]:
        return (True, None)

    def is_paid(self, config: ConfigManager) -> bool:
        del config
        return False

    def describe(self, config: ConfigManager) -> dict[str, Any]:
        enabled, reason = self.is_enabled(config)
        return {
            "name": self.name,
            "display_name": self.display_name or self.name,
            "category": self.category,
            "enabled": enabled,
            "disabled_reason": reason if not enabled else None,
            "paid": self.is_paid(config),
            "supports_search": self.supports_search,
            "supports_author": self.supports_author,
            "supports_read": self.supports_read,
            "requires_auth": self.requires_auth,
        }

    @abstractmethod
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
        """Fetch trending/recent signals from this source."""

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
        raise RadarError(
            "invalid_argument",
            f"Provider '{self.name}' does not support search.",
            source=self.name,
        )

    async def get_author(
        self,
        *,
        handle: str,
        min_score: float = 0,
        limit: int = 15,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], ProviderFetchResult]:
        raise RadarError(
            "invalid_argument",
            f"Provider '{self.name}' does not support author lookup.",
            source=self.name,
        )

    def can_read(self, url_or_id: str) -> bool:
        return False

    async def read_item(
        self,
        url_or_id: str,
        *,
        include_comments: bool = True,
        max_chars: int = 24000,
        force_refresh: bool = False,
    ) -> tuple[SignalDetail, SourceStatus]:
        raise RadarError(
            "invalid_argument",
            f"Provider '{self.name}' does not support reading items.",
            source=self.name,
        )


_MASTODON_KINDS: frozenset[str] = frozenset({"links", "statuses", "tags"})


class ProviderRegistry:
    """Registry mapping source names and shorthand specs to providers."""

    def __init__(self) -> None:
        self._providers: dict[str, BaseProvider] = {}

    def register(self, provider: BaseProvider) -> None:
        key = (provider.name or "").strip().lower()
        if not key:
            raise ValueError(f"Provider {provider!r} must define a non-empty 'name'.")
        if key in self._providers:
            raise ValueError(f"Duplicate provider name '{key}'.")
        self._providers[key] = provider

    def get(self, name: str) -> BaseProvider | None:
        return self._providers.get((name or "").strip().lower())

    def all(self) -> list[BaseProvider]:
        return list(self._providers.values())

    def resolve_spec(self, spec: str) -> tuple[BaseProvider, dict[str, Any]]:
        raw = (spec or "").strip()
        if not raw:
            raise RadarError("invalid_argument", "Source spec must not be empty.")
        if ":" in raw:
            base, arg = raw.split(":", 1)
            base_key = base.strip().lower()
            arg = arg.strip()
        else:
            base_key = raw.lower()
            arg = ""

        provider = self.get(base_key)
        if provider is None:
            raise RadarError(
                "invalid_argument",
                f"Unknown source '{base_key}' in spec '{spec}'.",
                source=base_key,
            )

        if not arg:
            return (provider, {})

        arg_low = arg.lower()
        if base_key == "x" and arg_low in ("article", "articles"):
            return (provider, {"content_type": "article"})
        if base_key == "x" and arg_low in ("thread", "threads"):
            return (provider, {"content_type": "thread"})
        if base_key == "mastodon" and ":" not in arg and arg_low not in _MASTODON_KINDS:
            return (provider, {"category": f"{arg}:links"})
        return (provider, {"category": arg})
