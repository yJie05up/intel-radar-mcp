"""Unified multi-source intelligence radar MCP package."""

from __future__ import annotations

from .config import ConfigManager
from .engine import IntelRadarEngine
from .http_base import DiskCache, HttpFetcher
from .models import (
    KNOWN_X_TOPICS,
    RadarError,
    RadarMeta,
    SignalDetail,
    SignalItem,
    SourceStatus,
)

__version__ = "2.0.0"

__all__ = [
    "__version__",
    "ConfigManager",
    "DiskCache",
    "HttpFetcher",
    "IntelRadarEngine",
    "KNOWN_X_TOPICS",
    "RadarError",
    "RadarMeta",
    "SignalDetail",
    "SignalItem",
    "SourceStatus",
]
