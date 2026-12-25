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
from .socq_client import SocQClient
from .state import BriefingArchive, SeenLedger

__version__ = "2.3.0"

__all__ = [
    "__version__",
    "BriefingArchive",
    "ConfigManager",
    "DiskCache",
    "HttpFetcher",
    "IntelRadarEngine",
    "KNOWN_X_TOPICS",
    "RadarError",
    "RadarMeta",
    "SeenLedger",
    "SignalDetail",
    "SignalItem",
    "SocQClient",
    "SourceStatus",
]
