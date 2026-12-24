"""Cost-guarded async client for SocQ (https://api.socq.ai) social data API."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from typing import Any
from urllib.parse import unquote

import httpx

from .config import ConfigManager
from .http_base import DiskCache
from .models import RadarError

SOCQ_BASE_URL = "https://api.socq.ai"
_DEFAULT_HEADERS: dict[str, str] = {
    "Accept": "application/json",
    "Accept-Encoding": "gzip, deflate",
    "X-Socq-Source": "skill-rest",
}
_TERMINAL_OK = frozenset({"succeeded", "completed"})
_TERMINAL_FAIL = frozenset({"failed", "cancelled", "canceled", "error"})
_BEARER_RE = re.compile(r"(Bearer\s+)[^\s\"']+", re.IGNORECASE)


def _redact_secret(text: str, api_key: str) -> str:
    out = _BEARER_RE.sub(r"\1[REDACTED]", text or "")
    for secret in {api_key, unquote(api_key)} if api_key else set():
        if secret and len(secret) >= 4 and secret in out:
            out = out.replace(secret, "[REDACTED]")
    return out


class SocQClient:
    """Shared async client implementing submit -> poll -> cache for SocQ Agent API."""

    def __init__(
        self,
        config: ConfigManager,
        cache: DiskCache | None = None,
        http_client: httpx.AsyncClient | None = None,
        poll_interval_sec: float = 1.5,
        max_wait_sec: float = 60.0,
    ) -> None:
        self.config = config
        self.cache = cache if cache is not None else DiskCache()
        self._client = http_client
        self._owns_client = http_client is None
        self.poll_interval_sec = max(0.05, float(poll_interval_sec))
        self.max_wait_sec = max(1.0, float(max_wait_sec))

    def _api_key(self) -> str:
        return os.environ.get("SOCQ_API_KEY", "").strip()

    def is_configured(self) -> bool:
        return bool(self._api_key())

    def _socq_cfg(self) -> dict[str, Any]:
        raw = self.config.get().get("socq", {})
        return raw if isinstance(raw, dict) else {}

    def max_results_per_call(self) -> int:
        raw = self._socq_cfg().get("max_results_per_call", 20)
        try:
            val = int(raw)
        except (TypeError, ValueError):
            val = 20
        return max(1, min(50, val))

    def feed_ttl_sec(self) -> int:
        return max(60, int(self._socq_cfg().get("feed_ttl_sec", 7200)))

    def search_ttl_sec(self) -> int:
        return max(60, int(self._socq_cfg().get("search_ttl_sec", 3600)))

    def detail_ttl_sec(self) -> int:
        return max(60, int(self._socq_cfg().get("detail_ttl_sec", 86400)))

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(30.0),
                follow_redirects=True,
                headers=dict(_DEFAULT_HEADERS),
            )
        return self._client

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def _require_key(self, source: str) -> str:
        key = self._api_key()
        if not key:
            raise RadarError(
                "disabled",
                "Set SOCQ_API_KEY env var to enable SocQ-backed access.",
                source=source,
            )
        return key

    def _auth_headers(self, api_key: str, *, json_body: bool = False) -> dict[str, str]:
        headers = dict(_DEFAULT_HEADERS)
        headers["Authorization"] = f"Bearer {api_key}"
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _raise_for_status(
        self,
        resp: httpx.Response,
        *,
        source: str,
        url: str,
        api_key: str,
    ) -> None:
        sc = resp.status_code
        if sc < 400:
            return
        snippet = _redact_secret((resp.text or ""), api_key)[:300]
        if sc == 402:
            raise RadarError(
                "rate_limited",
                f"SocQ insufficient credits (HTTP 402): {snippet}" if snippet else "SocQ insufficient credits (HTTP 402).",
                source=source,
                status_code=402,
                url=url,
            )
        if sc in (401, 403):
            raise RadarError(
                "blocked",
                f"SocQ authentication failed (HTTP {sc}). Check SOCQ_API_KEY.",
                source=source,
                status_code=sc,
                url=url,
            )
        if sc == 404:
            raise RadarError(
                "not_found",
                f"SocQ resource not found (HTTP 404): {snippet}" if snippet else "SocQ resource not found (HTTP 404).",
                source=source,
                status_code=404,
                url=url,
            )
        if sc == 429:
            raise RadarError(
                "rate_limited",
                f"SocQ rate limit reached (HTTP 429).",
                source=source,
                status_code=429,
                url=url,
            )
        if sc in (400, 422):
            raise RadarError(
                "invalid_argument",
                f"SocQ rejected request parameters (HTTP {sc}): {snippet}",
                source=source,
                status_code=sc,
                url=url,
            )
        raise RadarError(
            "http_error",
            f"SocQ API returned HTTP {sc}: {snippet}",
            source=source,
            status_code=sc,
            url=url,
        )

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        api_key: str,
        source: str,
        json_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        client = self._get_client()
        headers = self._auth_headers(api_key, json_body=(json_payload is not None))
        last_exc: RadarError | None = None

        for attempt in (0, 1):
            try:
                if method == "POST":
                    resp = await client.post(url, json=json_payload, headers=headers)
                else:
                    resp = await client.get(url, headers=headers)
            except httpx.TransportError as exc:
                last_exc = RadarError(
                    "network_error",
                    f"SocQ network error: {_redact_secret(str(exc), api_key)}",
                    source=source,
                    url=url,
                )
                if attempt == 0:
                    await asyncio.sleep(1.0)
                    continue
                raise last_exc from exc

            if resp.status_code >= 500 and attempt == 0:
                await asyncio.sleep(1.0)
                continue

            self._raise_for_status(resp, source=source, url=url, api_key=api_key)
            try:
                data = resp.json()
            except Exception as exc:
                raise RadarError(
                    "parse_error",
                    f"Invalid JSON from SocQ API: {_redact_secret(str(exc), api_key)}",
                    source=source,
                    url=url,
                ) from exc
            if not isinstance(data, dict):
                raise RadarError(
                    "parse_error",
                    "Unexpected non-object JSON response from SocQ API.",
                    source=source,
                    url=url,
                )
            return data

        assert last_exc is not None
        raise last_exc

    async def get_account(self) -> dict[str, Any]:
        """Fetch account status and credit balance (0 credits consumed, uncached)."""
        api_key = self._require_key("socq")
        url = f"{SOCQ_BASE_URL}/v1/account"
        payload = await self._request_json("GET", url, api_key=api_key, source="socq")
        data = payload.get("data")
        return data if isinstance(data, dict) else payload

    async def run_task(
        self,
        endpoint: str,
        payload: dict[str, Any],
        *,
        ttl_sec: int,
        force_refresh: bool = False,
        source: str = "socq",
        limit: int = 50,
    ) -> tuple[list[dict[str, Any]], dict[str, Any], bool, float]:
        """Submit a SocQ async task, poll until completion, and cache normalized results.

        Returns ``(items, task_meta, cache_hit, fetched_at)``.
        """
        clean_ep = endpoint.strip().lstrip("/")
        cache_key = (
            f"socq://{clean_ep}?body="
            f"{json.dumps(payload, sort_keys=True, ensure_ascii=False)}"
        )

        if not force_refresh and self.cache is not None and ttl_sec > 0:
            cached = self.cache.get_entry(cache_key, ttl_sec)
            if cached is not None:
                raw_text, cached_at = cached
                try:
                    blob = json.loads(raw_text)
                    items = blob.get("items")
                    meta = blob.get("meta")
                    if isinstance(items, list) and isinstance(meta, dict):
                        cached_meta = dict(meta)
                        cached_meta["credits_amount"] = 0
                        cached_meta["cached"] = True
                        return (items, cached_meta, True, float(cached_at))
                except (ValueError, TypeError, AttributeError):
                    pass

        api_key = self._require_key(source)
        submit_url = f"{SOCQ_BASE_URL}/v1/{clean_ep}"
        submit_resp = await self._request_json(
            "POST",
            submit_url,
            api_key=api_key,
            source=source,
            json_payload=payload,
        )
        submit_data = submit_resp.get("data") if isinstance(submit_resp.get("data"), dict) else submit_resp
        task_id = str(submit_data.get("task_id") or "").strip()
        if not task_id:
            raise RadarError(
                "parse_error",
                f"SocQ submit response for '{clean_ep}' did not include task_id.",
                source=source,
                url=submit_url,
            )

        poll_limit = max(1, min(50, int(limit)))
        poll_url = f"{SOCQ_BASE_URL}/v1/tasks/{task_id}?limit={poll_limit}"
        deadline = time.monotonic() + self.max_wait_sec
        step = 0
        task_data: dict[str, Any] = {}

        while True:
            poll_resp = await self._request_json(
                "GET",
                poll_url,
                api_key=api_key,
                source=source,
            )
            task_data = poll_resp.get("data") if isinstance(poll_resp.get("data"), dict) else poll_resp
            status = str(task_data.get("status") or "").strip().lower()
            if status in _TERMINAL_OK:
                break
            if status in _TERMINAL_FAIL:
                err_detail = _redact_secret(
                    str(task_data.get("error") or task_data.get("message") or status),
                    api_key,
                )
                raise RadarError(
                    "http_error",
                    f"SocQ task {task_id} ({clean_ep}) failed: {err_detail}",
                    source=source,
                    url=poll_url,
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RadarError(
                    "network_error",
                    f"SocQ task {task_id} ({clean_ep}) timed out after {self.max_wait_sec:.0f}s (last status: {status or 'unknown'}).",
                    source=source,
                    url=poll_url,
                )
            delay = min(4.0, self.poll_interval_sec + step * 0.5)
            await asyncio.sleep(min(delay, remaining))
            step += 1

        results_obj = task_data.get("results")
        raw_items = results_obj.get("items") if isinstance(results_obj, dict) else []
        items = [it for it in raw_items if isinstance(it, dict)] if isinstance(raw_items, list) else []
        task_meta: dict[str, Any] = {
            "task_id": task_id,
            "public_id": task_data.get("public_id") or clean_ep,
            "result_count": task_data.get("result_count", len(items)),
            "credits_amount": task_data.get("credits_amount"),
            "cached": False,
        }

        fetched_at = time.time()
        if self.cache is not None and ttl_sec > 0:
            try:
                fetched_at = float(
                    self.cache.set(
                        cache_key,
                        json.dumps({"items": items, "meta": task_meta}, ensure_ascii=False),
                    )
                )
            except Exception:
                pass
        return (items, task_meta, False, fetched_at)
