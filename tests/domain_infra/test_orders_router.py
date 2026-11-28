from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from src.dashboard.routers.orders import OrdersRouter


def _router(enabled: bool, history: list | None = None) -> OrdersRouter:
    persistence = MagicMock()
    persistence.load_trade_history.return_value = history or []
    persistence.load_position.return_value = None
    persistence.data_dir = "does-not-exist"
    config = SimpleNamespace(EXECUTOR_API_ENABLED=enabled, EXECUTOR_API_URL="http://127.0.0.1:9/decision",
                             MARKET_TYPE="spot", TRADING_PAIRS=["BTC/USDT"], ALLOWED_PAIRS=["BTC/USDT"])
    return OrdersRouter(config=config, logger=logging.getLogger("test"), persistence=persistence)


async def test_paper_mode_pairs_entries_and_exits() -> None:
    history = [
        {"timestamp": "2026-11-19T00:00:00+00:00", "symbol": "BTC/USDT", "action": "BUY", "price": 100.0,
         "quantity": 2.0, "fee": 0.1, "stop_loss": 95.0, "take_profit": 110.0},
        {"timestamp": "2026-11-19T01:00:00+00:00", "symbol": "BTC/USDT", "action": "CLOSE", "price": 110.0,
         "quantity": 2.0, "fee": 0.1, "reasoning": "Executor confirmed flat: take_profit @ 110"},
        {"timestamp": "2026-11-19T02:00:00+00:00", "symbol": "BTC/USDT", "action": "SELL", "price": 100.0,
         "quantity": 1.0, "fee": 0.0},
        {"timestamp": "2026-11-19T02:30:00+00:00", "symbol": "BTC/USDT", "action": "CLOSE", "price": 103.0,
         "quantity": 1.0, "fee": 0.0, "reasoning": "stop_loss hit"},
    ]
    data = await _router(False, history).get_activity(limit=50)
    assert data["source"] == "paper"
    newest, oldest = data["history"]
    assert oldest["result"] == "TP" and oldest["pnl"] == pytest.approx(19.8)
    assert oldest["duration_s"] == pytest.approx(3600.0)
    assert newest["side"] == "SHORT" and newest["result"] == "SL" and newest["pnl"] == pytest.approx(-3.0)
    assert data["summary"]["wins"] == 1 and data["summary"]["losses"] == 1


async def test_executor_offline_is_reported_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(*_args, **_kwargs):
        raise httpx.ConnectError("refused")
    monkeypatch.setattr(httpx.AsyncClient, "get", refuse)
    data = await _router(True).get_activity(limit=10)
    assert data["available"] is False and data["source"] == "executor"
