from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx

AGG_TRADES_URL = "https://api.binance.com/api/v3/aggTrades"
FUTURES_AGG_TRADES_URL = "https://fapi.binance.com/fapi/v1/aggTrades"
REFERENCE_SOURCE = "binance_spot_agg_trades"
FUTURES_REFERENCE_SOURCE = "binance_futures_agg_trades"
PAGE_LIMIT = 1000
MAX_PAGES = 12


def iso_ms(ms: float) -> str:
    return datetime.fromtimestamp(float(ms) / 1000.0, tz=timezone.utc).isoformat()


class MarketReferenceChecker:
    def __init__(self, window_seconds: float, max_deviation_pct: float, futures: bool) -> None:
        self.window_seconds = window_seconds
        self.max_deviation_pct = max_deviation_pct
        self.url = FUTURES_AGG_TRADES_URL if futures else AGG_TRADES_URL
        self.source = FUTURES_REFERENCE_SOURCE if futures else REFERENCE_SOURCE
        self._client = httpx.AsyncClient(timeout=10.0)

    async def close(self) -> None:
        await self._client.aclose()

    async def _window_trades(self, market_id: str, start_ms: int, fill_ms: int,
                             result: dict[str, Any]) -> list[dict[str, Any]]:
        url = self.url
        trades: list[dict[str, Any]] = []
        cursor = start_ms
        for _ in range(MAX_PAGES):
            params = {"symbol": market_id, "startTime": cursor, "endTime": fill_ms, "limit": PAGE_LIMIT}
            resp = await self._client.get(url, params=params)
            if resp.status_code == 400 and url == AGG_TRADES_URL and not trades:
                url = FUTURES_AGG_TRADES_URL
                result["reference_source"] = FUTURES_REFERENCE_SOURCE
                result["reference_url"] = FUTURES_AGG_TRADES_URL
                resp = await self._client.get(url, params=params)
            resp.raise_for_status()
            page = resp.json()
            trades.extend(row for row in page if int(row["T"]) <= fill_ms)
            if len(page) < PAGE_LIMIT:
                break
            cursor = int(page[-1]["T"]) + 1
            if cursor > fill_ms:
                break
        return trades

    async def verify(self, market_id: str, fill_ms: int, fill_price: float) -> dict[str, Any]:
        window_ms = int(self.window_seconds * 1000)
        start_ms = fill_ms - window_ms
        result: dict[str, Any] = {
            "fill_verification": "unavailable",
            "reference_price": None,
            "deviation_pct": None,
            "reference_source": self.source,
            "fill_timestamp": iso_ms(fill_ms),
            "reference_timestamp": None,
            "reference_window_start": iso_ms(start_ms),
            "reference_window_end": iso_ms(fill_ms),
            "reference_window_seconds": self.window_seconds,
            "reference_symbol": market_id,
            "verification_reason": None,
            "reference_url": self.url,
            "reference_sample_count": 0,
            "reference_low": None,
            "reference_high": None,
            "fill_checks": None,
            "verification_error": None,
        }
        if self.max_deviation_pct <= 0:
            result["fill_verification"] = "disabled"
            result["verification_reason"] = "FILL_DIVERGENCE_MAX_PCT=0"
            return result
        try:
            trades = await self._window_trades(market_id, start_ms, fill_ms, result)
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            result["verification_error"] = f"{type(exc).__name__}: {exc}"
            result["verification_reason"] = "reference request failed"
            return result
        if not trades:
            result["verification_reason"] = "no public trade in the reference window"
            return result
        prices = [float(t["p"]) for t in trades]
        last = trades[-1]
        reference = float(last["p"])
        deviation = (fill_price - reference) / reference * 100.0
        result.update(
            reference_price=reference,
            reference_timestamp=iso_ms(int(last["T"])),
            reference_sample_count=len(trades),
            reference_low=min(prices),
            reference_high=max(prices),
            deviation_pct=round(deviation, 6),
        )
        low_band = min(prices) * (1 - self.max_deviation_pct / 100.0)
        high_band = max(prices) * (1 + self.max_deviation_pct / 100.0)
        if abs(deviation) <= self.max_deviation_pct or low_band <= fill_price <= high_band:
            result["fill_verification"] = "verified"
            result["verification_reason"] = f"fill within {self.max_deviation_pct}% of the real market"
        else:
            result["fill_verification"] = "divergent"
            result["verification_reason"] = (
                f"fill deviates {deviation:+.3f}% from the last real-market print (limit {self.max_deviation_pct}%)"
            )
        return result
