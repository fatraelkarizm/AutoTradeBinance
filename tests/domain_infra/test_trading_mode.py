from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.app import CryptoTradingBot
from src.dashboard.routers.mode import ModeRouter
from src.trading.trading_mode import MODE_AGGRESSIVE, MODE_NORMAL, TradingMode


def _config(default: str = "normal") -> SimpleNamespace:
    return SimpleNamespace(
        TRADING_MODE_DEFAULT=default, SCAN_GAINERS_ENABLED=False, SCAN_MIN_SETUP_QUALITY=60, SCAN_LLM_CANDIDATES=2,
        SCAN_AGGRESSIVE_MIN_QUALITY=50, SCAN_AGGRESSIVE_CANDIDATES=3,
        SCAN_GAINERS_MIN_PCT=10, SCAN_GAINERS_MAX_PAIRS=5,
    )


def _mode(tmp_path, default: str = "normal") -> TradingMode:
    return TradingMode(tmp_path / "mode.json", logging.getLogger("test"), _config(default))


def test_normal_uses_the_base_scan_values(tmp_path) -> None:
    settings = _mode(tmp_path).scan_settings()
    assert (settings.mode, settings.gainers, settings.min_quality, settings.candidates) == (MODE_NORMAL, False, 60, 2)


def test_aggressive_turns_gainers_on_and_loosens_the_screener(tmp_path) -> None:
    mode = _mode(tmp_path)
    assert mode.set_mode(MODE_AGGRESSIVE) is True
    settings = mode.scan_settings()
    assert (settings.gainers, settings.min_quality, settings.candidates) == (True, 50, 3)
    assert mode.set_mode(MODE_AGGRESSIVE) is False


def test_choice_survives_a_restart(tmp_path) -> None:
    _mode(tmp_path).set_mode(MODE_AGGRESSIVE)
    assert _mode(tmp_path).mode == MODE_AGGRESSIVE
    assert json.loads((tmp_path / "mode.json").read_text())["mode"] == MODE_AGGRESSIVE


def test_unreadable_file_falls_back_to_the_default(tmp_path) -> None:
    (tmp_path / "mode.json").write_text("{not json")
    assert _mode(tmp_path, default="aggressive").mode == MODE_AGGRESSIVE


def test_invalid_mode_is_rejected(tmp_path) -> None:
    with pytest.raises(ValueError):
        _mode(tmp_path).set_mode("yolo")


def test_listeners_hear_about_changes(tmp_path) -> None:
    mode = _mode(tmp_path)
    heard: list[str] = []
    mode.subscribe(heard.append)
    mode.set_mode(MODE_AGGRESSIVE)
    mode.set_mode(MODE_AGGRESSIVE)
    mode.set_mode(MODE_NORMAL)
    assert heard == [MODE_AGGRESSIVE, MODE_NORMAL]


def _client(tmp_path, local: bool) -> tuple[TestClient, TradingMode]:
    mode = _mode(tmp_path)
    app = FastAPI()
    app.include_router(ModeRouter(mode, logging.getLogger("test"), is_local=lambda _request: local).router)
    return TestClient(app), mode


def test_endpoint_switches_the_mode_from_localhost(tmp_path) -> None:
    client, mode = _client(tmp_path, local=True)
    reply = client.post("/api/mode", json={"mode": "aggressive"})
    assert reply.status_code == 200 and reply.json()["changed"] is True
    assert mode.mode == MODE_AGGRESSIVE
    assert client.get("/api/mode").json()["gainers"] is True


def test_endpoint_refuses_requests_from_outside(tmp_path) -> None:
    client, mode = _client(tmp_path, local=False)
    assert client.post("/api/mode", json={"mode": "aggressive"}).status_code == 403
    assert mode.mode == MODE_NORMAL
    assert client.get("/api/mode").status_code == 200


def test_endpoint_validates_the_mode(tmp_path) -> None:
    client, _ = _client(tmp_path, local=True)
    assert client.post("/api/mode", json={"mode": "yolo"}).status_code == 422
    assert client.post("/api/mode", json={}).status_code == 422


async def test_bot_rescans_immediately_after_a_switch(tmp_path) -> None:
    import asyncio
    bot = object.__new__(CryptoTradingBot)
    bot.logger = logging.getLogger("test")
    bot.running = True
    bot.config = SimpleNamespace(REANALYZE_AFTER_CLOSE=False)
    bot._force_analysis = asyncio.Event()
    bot._reanalysis_after_close_pending = False
    bot.trading_mode = _mode(tmp_path)
    bot.trading_mode.subscribe(bot._on_mode_changed)
    bot.trading_mode.set_mode(MODE_AGGRESSIVE)
    assert await asyncio.wait_for(bot._interruptible_sleep(3600), 1) is True


def test_bot_falls_back_to_config_without_a_mode_object() -> None:
    bot = object.__new__(CryptoTradingBot)
    bot.trading_mode = None
    bot.config = _config()
    settings = bot._scan_settings()
    assert (settings.gainers, settings.min_quality, settings.candidates) == (False, 60, 2)



def _real_guard_client(tmp_path, client_ip: str) -> tuple[TestClient, TradingMode]:
    from src.dashboard.routers.settings import SettingsRouter

    mode = _mode(tmp_path)
    guard = SettingsRouter(logger=logging.getLogger("test"))
    app = FastAPI()
    app.include_router(ModeRouter(mode, logging.getLogger("test"), is_local=guard.is_local_request).router)
    return TestClient(app, base_url="http://127.0.0.1:8000", client=(client_ip, 50000)), mode


@pytest.mark.parametrize(
    ("client_ip", "headers", "expected"),
    [
        ("127.0.0.1", {}, 200),
        ("127.0.0.1", {"Origin": "http://localhost:8000"}, 200),
        ("127.0.0.1", {"Origin": "http://evil.example"}, 403),
        ("127.0.0.1", {"Referer": "http://evil.example/page"}, 403),
        ("127.0.0.1", {"CF-Connecting-IP": "203.0.113.9"}, 403),
        ("127.0.0.1", {"X-Forwarded-For": "203.0.113.9"}, 403),
        ("203.0.113.9", {}, 403),
    ],
)
def test_real_loopback_guard_protects_the_mode_switch(tmp_path, client_ip, headers, expected) -> None:
    client, mode = _real_guard_client(tmp_path, client_ip)
    reply = client.post("/api/mode", json={"mode": "aggressive"}, headers=headers)
    assert reply.status_code == expected
    assert (mode.mode == MODE_AGGRESSIVE) is (expected == 200)


def test_executor_payload_asks_for_risk_sizing_only_when_aggressive(tmp_path) -> None:
    from src.trading.data_models import TradeDecision
    from src.trading.executor_handler import ExecutorHandler

    config = SimpleNamespace(EXECUTOR_API_ENABLED=True, ENTRY_ORDER_TYPE="market")
    mode = _mode(tmp_path)
    handler = ExecutorHandler(MagicMock(), config, logging.getLogger("test"), trading_mode=mode)
    decision = TradeDecision(
        timestamp=__import__("datetime").datetime.now(__import__("datetime").timezone.utc), symbol="DOGE/USDT",
        action="BUY", confidence="HIGH", price=1.0, stop_loss=0.9, take_profit=1.2, position_size=0.1,
        quote_amount=10.0, quantity=10.0, fee=0.0, reasoning="t",
    )
    assert "sizing" not in handler._build({"signal": "BUY"}, decision, "DOGE/USDT")
    mode.set_mode(MODE_AGGRESSIVE)
    assert handler._build({"signal": "BUY"}, decision, "DOGE/USDT")["sizing"] == "risk"
