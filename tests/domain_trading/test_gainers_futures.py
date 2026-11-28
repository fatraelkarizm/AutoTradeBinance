from __future__ import annotations

import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from executor.market_check import FUTURES_AGG_TRADES_URL, MarketReferenceChecker
from src.platforms.exchange_manager import FUTURES_KEY, ExchangeManager
from src.trading.data_models import market_verification_is_verified
from src.trading.executor_reconciliation import quote_asset
from src.trading.pair_scanner import PairScanner


def _market(base: str, *, underlying: str = "COIN", contract: str = "PERPETUAL", active: bool = True) -> dict:
    return {
        "swap": True, "linear": True, "active": active, "quote": "USDT",
        "info": {"underlyingType": underlying, "contractType": contract},
        "symbol": f"{base}/USDT:USDT",
    }


def _ticker(pct: float | None, volume: float) -> dict:
    return {"percentage": pct, "quoteVolume": volume}


class FakeFutures:
    def __init__(self) -> None:
        self.markets = {
            "AAA/USDT:USDT": _market("AAA"),
            "BBB/USDT:USDT": _market("BBB"),
            "EQ/USDT:USDT": _market("EQ", underlying="EQUITY", contract="TRADIFI_PERPETUAL"),
            "THIN/USDT:USDT": _market("THIN"),
            "FLAT/USDT:USDT": _market("FLAT"),
            "OFF/USDT:USDT": _market("OFF", active=False),
            "CORE/USDT:USDT": _market("CORE"),
        }
        self.tickers = {
            "AAA/USDT:USDT": _ticker(35.0, 90e6),
            "BBB/USDT:USDT": _ticker(12.0, 25e6),
            "EQ/USDT:USDT": _ticker(95.0, 50e6),
            "THIN/USDT:USDT": _ticker(40.0, 1e6),
            "FLAT/USDT:USDT": _ticker(2.0, 500e6),
            "OFF/USDT:USDT": _ticker(60.0, 100e6),
            "CORE/USDT:USDT": _ticker(25.0, 100e6),
        }

    async def fetch_tickers(self) -> dict:
        return self.tickers


def _scanner(exchange: FakeFutures | None) -> PairScanner:
    manager = SimpleNamespace(get_futures_exchange=AsyncMock(return_value=exchange))
    return PairScanner(manager, logging.getLogger("test"), "15m")


async def test_gainers_keep_only_liquid_crypto_perps_above_the_threshold() -> None:
    found = await _scanner(FakeFutures()).discover_gainers(10, 20e6, 5, exclude=["CORE/USDT:USDT"])
    assert found == ["AAA/USDT:USDT", "BBB/USDT:USDT"]


async def test_gainers_respect_the_pair_limit_and_strongest_first() -> None:
    found = await _scanner(FakeFutures()).discover_gainers(10, 20e6, 1, exclude=[])
    assert found == ["AAA/USDT:USDT"]


async def test_gainers_empty_when_futures_exchange_is_unavailable() -> None:
    assert await _scanner(None).discover_gainers(10, 20e6, 5, exclude=[]) == []


async def test_gainers_survive_a_ticker_failure() -> None:
    exchange = FakeFutures()
    exchange.fetch_tickers = AsyncMock(side_effect=RuntimeError("down"))
    assert await _scanner(exchange).discover_gainers(10, 20e6, 5, exclude=[]) == []


async def test_exchange_manager_routes_colon_symbols_to_futures() -> None:
    manager = ExchangeManager.__new__(ExchangeManager)
    manager.logger = logging.getLogger("test")
    futures = object()
    manager.exchanges = {FUTURES_KEY: futures}
    manager.symbols_by_exchange = {FUTURES_KEY: {"AAA/USDT:USDT"}}
    manager.get_futures_exchange = AsyncMock(return_value=futures)
    assert await manager.find_symbol_exchange("AAA/USDT:USDT") == (futures, FUTURES_KEY)
    assert await manager.find_symbol_exchange("ZZZ/USDT:USDT") == (None, None)


def test_quote_asset_ignores_the_settle_suffix() -> None:
    assert quote_asset("AAA/USDT:USDT") == "USDT"
    assert quote_asset("DOGE/USDT") == "USDT"


def _verified(source: str) -> dict:
    now = datetime.now(timezone.utc)
    stamp = now.isoformat()
    return {
        "fill_verification": "verified", "reference_source": source, "fill_timestamp": stamp,
        "reference_timestamp": stamp, "reference_price": 1.0, "reference_window_seconds": 60,
    }


def test_both_aggtrade_reference_sources_count_as_verified() -> None:
    assert market_verification_is_verified(_verified("binance_spot_agg_trades"))
    assert market_verification_is_verified(_verified("binance_futures_agg_trades"))
    assert not market_verification_is_verified(_verified("some_other_source"))


async def test_reference_falls_back_to_futures_for_unlisted_spot_symbols(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    trades = [{"p": "1.00", "T": 1_790_000_000_500}, {"p": "1.01", "T": 1_790_000_001_000}]

    async def fake_get(self, url, params=None):
        calls.append(url)
        request = httpx.Request("GET", url)
        if "fapi" not in url:
            return httpx.Response(400, json={"code": -1121}, request=request)
        return httpx.Response(200, json=trades, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    checker = MarketReferenceChecker(60.0, 0.5, futures=False)
    try:
        result = await checker.verify("AAAUSDT", 1_790_000_002_000, 1.005)
    finally:
        await checker.close()
    assert calls[-1] == FUTURES_AGG_TRADES_URL
    assert result["reference_source"] == "binance_futures_agg_trades"
    assert result["fill_verification"] == "verified"
    assert market_verification_is_verified(result)


async def test_reference_pages_past_one_thousand_trades(monkeypatch: pytest.MonkeyPatch) -> None:
    fill_ms = 1_790_000_060_000
    stale = [{"p": "0.4149", "T": fill_ms - 60_000 + i} for i in range(1000)]
    recent = [{"p": "0.4030", "T": fill_ms - 500 + i} for i in range(300)]
    calls: list[int] = []

    async def fake_get(self, url, params=None):
        calls.append(params["startTime"])
        request = httpx.Request("GET", url)
        page = stale if len(calls) == 1 else recent
        return httpx.Response(200, json=page, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    checker = MarketReferenceChecker(60.0, 0.5, futures=False)
    try:
        result = await checker.verify("ICNTUSDT", fill_ms, 0.4033)
    finally:
        await checker.close()
    assert len(calls) == 2 and calls[1] == stale[-1]["T"] + 1
    assert result["reference_price"] == pytest.approx(0.4030)
    assert result["fill_verification"] == "verified" and result["reference_sample_count"] == 1300


async def test_a_futures_fill_is_checked_against_futures_trades_not_spot(monkeypatch: pytest.MonkeyPatch) -> None:
    fill_ms = 1_795_188_621_289
    calls: list[str] = []

    async def fake_get(self, url, params=None):
        calls.append(url)
        request = httpx.Request("GET", url)
        price = "0.01230" if "fapi" in url else "0.01276"
        return httpx.Response(200, json=[{"p": price, "T": fill_ms - 1000}], request=request)

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    checker = MarketReferenceChecker(60.0, 0.5, futures=True)
    try:
        result = await checker.verify("RAREUSDT", fill_ms, 0.0123)
    finally:
        await checker.close()
    assert calls == [FUTURES_AGG_TRADES_URL]
    assert result["reference_source"] == "binance_futures_agg_trades"
    assert result["fill_verification"] == "verified"
