"""数据中台指标 API 的只读客户端。

RAG 只消费已登记指标，不直连业务库、不自行生成 SQL。目录与业务日期范围做短缓存，
避免每次聊天都重复拉取；所有异常向上抛出，由数据问答层转成明确提示。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import date

import httpx

from app.core import config as cfg


class MetricsAPIError(Exception):
    """指标服务不可用或拒绝查询。"""


@dataclass
class _CacheEntry:
    value: object
    expires_at: float


class MetricsClient:
    def __init__(self, base_url: str | None = None, timeout: float | None = None):
        self.base_url = (base_url or cfg.METRICS_API_BASE_URL).rstrip("/")
        self.timeout = timeout or cfg.METRICS_API_TIMEOUT
        self._cache: dict[str, _CacheEntry] = {}

    def _cached(self, key: str):
        entry = self._cache.get(key)
        if entry and entry.expires_at > time.monotonic():
            return entry.value
        return None

    def _put(self, key: str, value, ttl: int = 300) -> None:
        self._cache[key] = _CacheEntry(value, time.monotonic() + ttl)

    async def _get(self, path: str, params: dict | None = None) -> dict:
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.get(f"{self.base_url}{path}", params=params)
        except httpx.RequestError as exc:
            raise MetricsAPIError(f"指标服务连接失败：{exc}") from exc
        if resp.status_code != 200:
            detail = ""
            try:
                detail = resp.json().get("detail", "")
            except Exception:  # noqa: BLE001
                detail = resp.text[:200]
            raise MetricsAPIError(f"指标服务返回 HTTP {resp.status_code}：{detail}")
        return resp.json()

    async def catalog(self) -> list[dict]:
        cached = self._cached("catalog")
        if cached is not None:
            return cached
        payload = await self._get("/metrics/catalog")
        metrics = payload.get("metrics", [])
        self._put("catalog", metrics)
        return metrics

    async def business_today(self) -> date:
        """以中台最大业务日期作为“今天”，避免机器日期超出真实数据范围。"""
        cached = self._cached("business_today")
        if cached is not None:
            return cached
        try:
            payload = await self._get("/health")
            raw = (payload.get("date_range") or [None, None])[1]
            today = date.fromisoformat(raw) if raw else date.fromisoformat(cfg.DATA_QA_BUSINESS_DATE)
        except (MetricsAPIError, ValueError, TypeError):
            today = date.fromisoformat(cfg.DATA_QA_BUSINESS_DATE)
        self._put("business_today", today)
        return today

    async def query(self, metric: str, start: str, end: str, group_by: str) -> dict:
        return await self._get("/metrics", {
            "metric": metric,
            "start": start,
            "end": end,
            "group_by": group_by,
        })


_default_client: MetricsClient | None = None


def get_metrics_client() -> MetricsClient:
    global _default_client
    if _default_client is None:
        _default_client = MetricsClient()
    return _default_client
