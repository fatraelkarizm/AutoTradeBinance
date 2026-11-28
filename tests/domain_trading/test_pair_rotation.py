from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

from src.app import CryptoTradingBot
from src.trading.guards.configured_symbol import ConfiguredSymbolGuard
from src.trading.pair_scanner import PairScanner, PairScore


def _candles(trend: float, volume_spike: float, n: int = 121) -> list[list[float]]:
    rows = []
    price = 1.0
    for i in range(n):
        price *= 1 + trend
        volume = 1000.0 * (volume_spike if i == n - 2 else 1.0)
        rows.append([i * 900_000, price, price * 1.004, price * 0.996, price, volume])
    return rows


class FakeExchange:
    def __init__(self, data: dict[str, list]):
        self.data = data

    async def fetch_ohlcv(self, pair, timeframe, limit):
        return self.data[pair]


async def test_scanner_ranks_trending_volume_spike_first() -> None:
    exchange = FakeExchange({
        "DOGE/USDT": _candles(0.0, 1.0),
        "SOL/USDT": _candles(0.004, 3.0),
    })
    manager = SimpleNamespace(find_symbol_exchange=AsyncMock(return_value=(exchange, "binance")))
    scanner = PairScanner(manager, logging.getLogger("test"), "15m")
    ranked = await scanner.rank(["DOGE/USDT", "SOL/USDT"])
    assert [item.symbol for item in ranked] == ["SOL/USDT", "DOGE/USDT"]
    assert ranked[0].volume_ratio == pytest.approx(3.0)
    assert scanner.snapshot()["pairs"][0]["symbol"] == "SOL/USDT"


async def test_scanner_reports_unlisted_pair_without_raising() -> None:
    manager = SimpleNamespace(find_symbol_exchange=AsyncMock(return_value=(None, None)))
    ranked = await PairScanner(manager, logging.getLogger("test"), "15m").rank(["NOPE/USDT"])
    assert ranked[0].error == "not listed" and ranked[0].score < 0


def test_guard_accepts_every_configured_pair_only() -> None:
    config = SimpleNamespace(CRYPTO_PAIR="DOGE/USDT", ALLOWED_PAIRS=["DOGE/USDT", "SOL/USDT"])
    guard = ConfiguredSymbolGuard()
    assert guard.check(SimpleNamespace(symbol="SOL/USDT"), capital=10, config=config).passed
    assert not guard.check(SimpleNamespace(symbol="XRP/USDT"), capital=10, config=config).passed


def _bot(position=None, opens_on: str | None = None) -> CryptoTradingBot:
    bot = object.__new__(CryptoTradingBot)
    bot.config = SimpleNamespace(TRADING_PAIRS=["DOGE/USDT", "SOL/USDT", "XRP/USDT"], SCAN_LLM_CANDIDATES=2, SCAN_GAINERS_ENABLED=False,
                             SCAN_MIN_SETUP_QUALITY=60)
    bot.logger = logging.getLogger("test")
    bot.running = True
    bot.dashboard_state = None
    bot.current_symbol = "DOGE/USDT"
    bot.current_exchange = object()
    bot.current_timeframe = "15m"
    bot.trading_strategy = SimpleNamespace(current_position=position)
    bot.market_analyzer = MagicMock()
    bot.exchange_manager = SimpleNamespace(find_symbol_exchange=AsyncMock(return_value=(object(), "binance")))
    bot.pair_selector = None
    bot.trading_mode = None
    bot.pair_scanner = SimpleNamespace(rank=AsyncMock(return_value=[
        PairScore("XRP/USDT", 80, 30, 0.5, 2, 1, 1.0),
        PairScore("SOL/USDT", 60, 25, 0.4, 1.5, 1, 1.0),
        PairScore("DOGE/USDT", 10, 10, 0.2, 0.5, 0, 1.0),
    ]), snapshot=dict)
    analysed: list[str] = []

    async def check(*_args, **_kwargs):
        analysed.append(bot.current_symbol)
        if bot.current_symbol == opens_on:
            bot.trading_strategy.current_position = SimpleNamespace(symbol=opens_on)
    bot._execute_trading_check = check
    bot.analysed = analysed
    return bot


async def test_flat_rotation_analyses_top_candidates_in_order() -> None:
    bot = _bot()
    await bot._run_cycle(1)
    assert bot.analysed == ["XRP/USDT", "SOL/USDT"]


async def test_rotation_stops_once_a_position_opens() -> None:
    bot = _bot(opens_on="XRP/USDT")
    await bot._run_cycle(1)
    assert bot.analysed == ["XRP/USDT"]


async def test_open_position_pins_the_cycle_to_its_pair() -> None:
    bot = _bot(position=SimpleNamespace(symbol="SOL/USDT"))
    await bot._run_cycle(1)
    assert bot.analysed == ["SOL/USDT"]
    bot.pair_scanner.rank.assert_not_called()


def test_scanner_score_is_bounded() -> None:
    assert PairScanner._combine(100.0, 5.0, 10.0, 10.0) == pytest.approx(100.0)
    assert PairScanner._combine(None, None, None, None) == 0.0
    assert PairScanner._last_finite(np.array([np.nan, 1.0, np.nan])) == 1.0


async def test_ai_screener_picks_replace_the_score_order() -> None:
    from src.trading.pair_selector import PairSelection
    bot = _bot()
    bot.config.SCAN_AI_SCREENER = True
    bot.config.SCAN_MIN_SETUP_QUALITY = 60
    bot.config.SCAN_TARGET_MOVE_PCT = 0.8
    bot.config.SCAN_STOP_MOVE_PCT = 0.6
    bot.pair_scanner.last_selection = None
    bot.pair_selector = SimpleNamespace(select=AsyncMock(return_value=PairSelection(["DOGE/USDT"], True, "AI picked DOGE")))
    await bot._run_cycle(1)
    assert bot.analysed == ["DOGE/USDT"]
    assert bot.pair_scanner.last_selection["picks"] == ["DOGE/USDT"]


async def test_ai_screener_can_skip_the_candle() -> None:
    from src.trading.pair_selector import PairSelection
    bot = _bot()
    bot.config.SCAN_AI_SCREENER = True
    bot.config.SCAN_MIN_SETUP_QUALITY = 60
    bot.config.SCAN_TARGET_MOVE_PCT = 0.8
    bot.config.SCAN_STOP_MOVE_PCT = 0.6
    bot.pair_selector = SimpleNamespace(select=AsyncMock(return_value=PairSelection([], True, "nothing")))
    await bot._run_cycle(1)
    assert bot.analysed == []


async def test_scanner_attaches_a_daily_context() -> None:
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock as AM

    from src.trading.pair_scanner import PairScanner

    exchange = FakeExchange({"SOL/USDT": _candles(-0.004, 1.0)})
    manager = NS(find_symbol_exchange=AM(return_value=(exchange, "binance")))
    ranked = await PairScanner(manager, logging.getLogger("test"), "15m").rank(["SOL/USDT"])
    item = ranked[0]
    assert item.daily_trend == "bearish"
    assert item.features["daily_minus_di"] > item.features["daily_plus_di"]
    assert item.features["daily_change_7d_pct"] < 0
    assert item.to_dict()["daily_trend"] == "bearish"
