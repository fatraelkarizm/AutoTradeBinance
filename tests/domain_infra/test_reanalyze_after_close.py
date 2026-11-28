from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.app import CryptoTradingBot
from src.config.loader import Config
from src.trading.position_status_monitor import PositionStatusMonitor


def _bot(enabled: bool) -> CryptoTradingBot:
    bot = object.__new__(CryptoTradingBot)
    bot.config = SimpleNamespace(REANALYZE_AFTER_CLOSE=enabled)
    bot.logger = logging.getLogger("test")
    bot.running = True
    bot._force_analysis = asyncio.Event()
    bot._reanalysis_after_close_pending = False
    return bot


async def test_close_during_analysis_survives_the_next_wait() -> None:
    bot = _bot(True)
    bot.request_reanalysis_after_close()
    assert await asyncio.wait_for(bot._interruptible_sleep(3600), 1) is True
    assert bot._reanalysis_after_close_pending is False


async def test_close_is_ignored_when_disabled() -> None:
    bot = _bot(False)
    bot.request_reanalysis_after_close()
    assert bot._reanalysis_after_close_pending is False
    assert await bot._interruptible_sleep(0.01) is False


async def test_handle_position_closed_calls_the_hook() -> None:
    called: list[bool] = []
    monitor = PositionStatusMonitor(
        logger=logging.getLogger("test"),
        config=SimpleNamespace(MAIN_CHANNEL_ID=None),
        persistence=MagicMock(),
        trading_strategy=MagicMock(),
        exit_monitor=SimpleNamespace(clear_state=AsyncMock()),
        notifier=None,
        active_tasks=set(),
        is_running=lambda: True,
        fetch_current_ticker=AsyncMock(return_value=None),
        interruptible_sleep=AsyncMock(),
        get_symbol=lambda: "BTC/USDT",
        on_position_closed=lambda: called.append(True),
    )
    await monitor.handle_position_closed("stop_loss")
    assert called == [True]


def test_loader_parses_scan_pairs_into_symbols(tmp_path: Path) -> None:
    source = tmp_path / "base.ini"
    template = Path("config/config.ini.example").read_text(encoding="utf-8")
    source.write_text(
        template.replace("scan_pairs =", "scan_pairs = SOL/USDT, xrp/usdt,BTC/USDC"), encoding="utf-8"
    )
    pairs = Config(config_path=str(source)).TRADING_PAIRS
    assert pairs == ["BTC/USDC", "SOL/USDT", "XRP/USDT"]


@pytest.mark.parametrize("enabled", [True, False])
def test_loader_reads_the_flag(tmp_path: Path, enabled: bool) -> None:
    source = tmp_path / "base.ini"
    template = Path("config/config.ini.example").read_text(encoding="utf-8")
    source.write_text(
        template.replace("reanalyze_after_close = false", f"reanalyze_after_close = {str(enabled).lower()}"),
        encoding="utf-8",
    )
    assert Config(config_path=str(source)).REANALYZE_AFTER_CLOSE is enabled
