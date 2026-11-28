from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from executor.market_check import iso_ms
from executor.service import ExecutorService
from executor.settings import ExecutorSettings
from executor.venue import Fill, ProtectionState
from src.trading.data_models import (
    MARKET_VERIFICATION_FIELDS,
    market_verification_is_verified,
)
from src.trading.executor_reconciliation import (
    EXIT_EVIDENCE_KINDS,
    ExecutorReconciliationMixin,
    ExitEvidence,
    ExitRecords,
)

SYMBOL = "BTC/USDT"
NOW_MS = 1_790_000_000_000


class FakeChecker:
    async def verify(self, market_id: str, fill_ms: int, fill_price: float) -> dict[str, Any]:
        return {
            "fill_verification": "verified",
            "reference_price": fill_price,
            "deviation_pct": 0.0,
            "reference_source": "binance_spot_agg_trades",
            "fill_timestamp": iso_ms(fill_ms),
            "reference_timestamp": iso_ms(fill_ms - 1000),
            "reference_window_start": iso_ms(fill_ms - 60_000),
            "reference_window_end": iso_ms(fill_ms),
            "reference_window_seconds": 60.0,
            "reference_symbol": market_id,
            "verification_reason": "test",
            "reference_url": "test",
            "reference_sample_count": 3,
            "reference_low": fill_price,
            "reference_high": fill_price,
            "fill_checks": None,
            "verification_error": None,
        }

    async def close(self) -> None:
        return None


class FakeVenue:
    is_futures = False

    def __init__(self) -> None:
        self.price = 100_000.0
        self.base = 0.0
        self.orders = 0
        self.protection_result = ProtectionState("active")
        self.cancelled: list[dict] = []

    def market(self, symbol: str) -> dict[str, Any]:
        return {"base": "BTC", "quote": "USDT", "id": "BTCUSDT", "symbol": symbol}

    def market_id(self, symbol: str) -> str:
        return "BTCUSDT"

    def amount(self, symbol: str, amount: float) -> float:
        return float(f"{int(amount * 1e5) / 1e5:.5f}")

    def min_notional(self, symbol: str) -> float:
        return 5.0

    async def last_price(self, symbol: str) -> float:
        return self.price

    async def quote_free(self, symbol: str) -> float:
        return 10_000.0

    async def base_free(self, symbol: str) -> float:
        return self.base

    async def wallet_total(self, currency: str = "USDT") -> float:
        return 10_000.0

    async def base_total(self, symbol: str) -> float:
        return self.base

    async def max_leverage(self, symbol: str) -> int | None:
        return None

    async def ensure_leverage(self, symbol: str, leverage: int) -> None:
        return None

    async def market_order(self, symbol: str, side: str, amount: float, cid: str, reduce_only: bool = False) -> Fill:
        self.orders += 1
        self.base += amount if side == "buy" else -amount
        return Fill(str(self.orders), "closed", amount, self.price, NOW_MS + self.orders * 1000,
                    [{"currency": "USDT", "cost": round(amount * self.price * 0.001, 8)}], True)

    async def place_protection(self, symbol, direction, amount, stop_loss, take_profit, tag) -> dict[str, Any]:
        return {"kind": "spot_oco", "list_id": "L1", "sl_order_id": "SL1", "tp_order_id": "TP1",
                "stop_loss": stop_loss, "take_profit": take_profit, "amount": amount}

    async def cancel_protection(self, symbol: str, protection: dict | None) -> None:
        if protection:
            self.cancelled.append(protection)

    async def protection_state(self, symbol: str, protection: dict) -> ProtectionState:
        return self.protection_result


@pytest.fixture
def service(tmp_path: Path) -> ExecutorService:
    settings = ExecutorSettings(
        api_key="k", api_secret="s", mode="testnet", market_type="spot", host="127.0.0.1", port=9199,
        verdict_path=tmp_path / "verdicts.jsonl", exit_path=tmp_path / "exits.jsonl",
        state_path=tmp_path / "state.json", max_position_usdc=100.0, max_quote_balance_fraction=0.95,
        default_leverage=1, margin_mode="isolated", margin_per_trade_usdt=0.0, take_profit_usd=0.0,
        max_loss_usd=0.0, taker_fee_pct=0.05, max_trades_per_day=0, max_open_positions=1, max_stop_pct=8.0, backstop_multiplier=1.0, backstop_min_pct=0.0, stop_limit_slippage_pct=0.5,
        fill_divergence_max_pct=0.5, reference_window_seconds=60.0, monitor_interval_seconds=10.0,
    )
    svc = ExecutorService(settings)
    svc.venue = FakeVenue()
    svc.checker = FakeChecker()
    return svc


def lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def entry_payload(order_id: str = "ord-1", signal: str = "BUY") -> dict[str, Any]:
    return {"timestamp": "2026-11-19T00:00:00+00:00", "symbol": SYMBOL, "signal": signal, "order_type": "market",
            "order_id": order_id, "quantity": 0.01, "entry_price": None, "stop_loss": 98_000.0,
            "take_profit": 105_000.0, "reduce_only": False, "leverage": 1, "confidence": "HIGH", "reasoning": "t"}


async def test_entry_receipt_satisfies_the_bot_contract(service: ExecutorService) -> None:
    await service._process(entry_payload())
    receipt = lines(service.settings.verdict_path)[-1]
    assert receipt["verdict"] == "executed"
    assert ExecutorReconciliationMixin._entry_fill_is_proven(receipt)
    assert receipt["fill_evidence"] in EXIT_EVIDENCE_KINDS
    assert receipt["signal"] == "BUY" and receipt["position_id"]
    assert receipt["filled_quantity"] == pytest.approx(0.001)
    assert market_verification_is_verified({k: receipt.get(k) for k in MARKET_VERIFICATION_FIELDS})
    assert ExitRecords._actual_fees({**receipt, "symbol": SYMBOL}) is not None

    report = service.position_report(SYMBOL)
    local = SimpleNamespace(size=receipt["filled_quantity"], entry_price=receipt["average_price"], direction="LONG")
    assert ExecutorReconciliationMixin._executor_exchange_verified(report, SYMBOL, local)


async def test_exchange_side_stop_writes_a_learnable_exit(service: ExecutorService) -> None:
    await service._process(entry_payload())
    service.venue.protection_result = ProtectionState(
        "filled", Fill("SL1", "closed", 0.001, 97_990.0, NOW_MS + 60_000,
                       [{"currency": "USDT", "cost": 0.098}], True), "stop_loss")
    await service._check_position(SYMBOL)
    record = lines(service.settings.exit_path)[-1]
    verified, rejection = ExitRecords.verify(record)
    assert rejection is None and verified is not None
    assert verified.exit_reason == "stop_loss" and verified.quantity == pytest.approx(0.001)
    learnable, why = ExitRecords.is_learnable(ExitEvidence(
        source="executor_exit_journal", price=verified.exit_price, quantity=verified.quantity,
        event_id=verified.event_id, fill_verification=verified.fill_verification,
        market_verification=verified.market_verification))
    assert learnable, why
    assert service.position_report(SYMBOL) == {"open": False, "symbol": SYMBOL}


async def test_close_command_receipt_is_bookable(service: ExecutorService) -> None:
    await service._process(entry_payload())
    await service._process({"symbol": SYMBOL, "signal": "CLOSE", "order_id": "close-1", "quantity": 0.001})
    receipt = lines(service.settings.verdict_path)[-1]
    record, rejection = ExitRecords.from_receipt(receipt, symbol=SYMBOL)
    assert record is not None, rejection
    assert service.venue.cancelled
    assert not service.state["positions"]


async def test_update_replaces_protection(service: ExecutorService) -> None:
    await service._process(entry_payload())
    await service._process({"symbol": SYMBOL, "signal": "UPDATE", "order_id": "upd-1",
                            "stop_loss": 99_000.0, "take_profit": 106_000.0})
    receipt = lines(service.settings.verdict_path)[-1]
    assert receipt["verdict"] == "executed"
    assert service.state["positions"][SYMBOL]["protection"]["stop_loss"] == 99_000.0


async def test_spot_short_and_duplicates_are_refused(service: ExecutorService) -> None:
    await service._process(entry_payload("short-1", "SELL"))
    assert lines(service.settings.verdict_path)[-1]["verdict"] == "blocked"
    assert service.submit(entry_payload("short-1")) == "duplicate"
    await service._process(entry_payload("ord-2"))
    await service._process(entry_payload("ord-3"))
    assert lines(service.settings.verdict_path)[-1]["verdict"] == "blocked"


async def test_closed_trades_land_in_the_activity_history(service: ExecutorService) -> None:
    await service._process(entry_payload())
    service.venue.protection_result = ProtectionState(
        "filled", Fill("TP1", "closed", 0.001, 105_000.0, NOW_MS + 120_000,
                       [{"currency": "USDT", "cost": 0.105}], True), "take_profit")
    await service._check_position(SYMBOL)

    async def wallet_total(currency: str = "USDT") -> float:
        return 104.9
    service.venue.wallet_total = wallet_total
    activity = await service.activity()
    assert activity["open"] == []
    trade = activity["history"][0]
    assert trade["result"] == "TP" and trade["side"] == "LONG"
    assert trade["pnl"] == pytest.approx(5.0 - 0.1 - 0.105)
    assert trade["duration_s"] == pytest.approx(119.0)
    assert activity["summary"]["wins"] == 1 and activity["summary"]["balance"] == 104.9
    assert activity["events"][0]["signal"] == "BUY"


async def test_open_position_reports_unrealized_pnl(service: ExecutorService) -> None:
    await service._process(entry_payload())
    service.venue.price = 101_000.0
    row = (await service.activity())["open"][0]
    assert row["status"] == "RUNNING"
    assert row["unrealized_pnl"] == pytest.approx(1.0 - 0.1 - 101_000.0 * 0.001 * 0.0005)


async def test_futures_dollar_targets_fix_tp_and_cap_the_loss(service: ExecutorService) -> None:
    from dataclasses import replace
    service.settings = replace(service.settings, market_type="futures", default_leverage=5,
                               margin_per_trade_usdt=10.0, take_profit_usd=1.0, max_loss_usd=1.0,
                               taker_fee_pct=0.05)
    service.venue.is_futures = True
    leverages: list[int] = []

    async def record_leverage(symbol: str, leverage: int) -> None:
        leverages.append(leverage)
    service.venue.ensure_leverage = record_leverage

    async def futures_position(symbol: str) -> tuple[str, float]:
        return "short", 0.0005
    service.venue.futures_position = futures_position

    payload = entry_payload("fut-1", "SHORT")
    payload.update(stop_loss=110_000.0, take_profit=90_000.0, leverage=50, quantity=5.0)
    await service._process(payload)
    receipt = lines(service.settings.verdict_path)[-1]
    assert receipt["verdict"] == "executed", receipt
    assert leverages == [5]
    position = service.state["positions"][SYMBOL]
    qty, entry = position["quantity"], position["entry_price"]
    assert qty * entry == pytest.approx(50.0, rel=0.01)
    fees = entry * qty * 0.0005 * 2
    assert (entry - position["take_profit"]) * qty - fees == pytest.approx(1.0, rel=1e-6)
    assert (position["stop_loss"] - entry) * qty + fees == pytest.approx(1.0, rel=1e-6)
    assert position["model_levels"] == {"stop_loss": 110_000.0, "take_profit": 90_000.0}


async def test_daily_trade_cap_blocks_the_next_entry(service: ExecutorService) -> None:
    from dataclasses import replace
    service.settings = replace(service.settings, max_trades_per_day=2)
    for n in range(3):
        await service._process(entry_payload(f"cap-{n}"))
        if SYMBOL in service.state["positions"]:
            await service._process({"symbol": SYMBOL, "signal": "CLOSE", "order_id": f"cap-close-{n}"})
    verdicts = [row for row in lines(service.settings.verdict_path) if row["signal"] == "BUY"]
    assert [row["verdict"] for row in verdicts] == ["executed", "executed", "blocked"]
    assert "daily trade cap" in verdicts[-1]["reason"]
    assert service.venue.orders == 4


async def test_entry_with_crossed_levels_is_blocked(service: ExecutorService) -> None:
    payload = entry_payload()
    payload["stop_loss"] = 101_000.0
    await service._process(payload)
    assert lines(service.settings.verdict_path)[-1]["verdict"] == "blocked"
    assert service.venue.orders == 0


async def test_leverage_is_capped_to_the_coin_maximum(service: ExecutorService) -> None:
    from dataclasses import replace
    service.settings = replace(service.settings, market_type="futures", default_leverage=15,
                               margin_per_trade_usdt=10.0)
    service.venue.is_futures = True
    used: list[int] = []

    async def cap(symbol: str) -> int:
        return 5

    async def record(symbol: str, leverage: int) -> None:
        used.append(leverage)

    async def futures_position(symbol: str) -> tuple[str, float]:
        return "long", 0.0005
    service.venue.max_leverage = cap
    service.venue.ensure_leverage = record
    service.venue.futures_position = futures_position
    await service._process(entry_payload("cap-lev"))
    assert used == [5]
    assert service.state["positions"][SYMBOL]["leverage"] == 5
    assert service.state["positions"][SYMBOL]["quantity"] * 100_000 == pytest.approx(50.0, rel=0.02)


def _futures(service: ExecutorService, **changes) -> None:
    from dataclasses import replace
    service.settings = replace(service.settings, market_type="futures", default_leverage=15,
                               margin_per_trade_usdt=10.0, take_profit_usd=1.0, max_loss_usd=1.0, **changes)
    service.venue.is_futures = True

    async def futures_position(symbol: str) -> tuple[str, float]:
        return "long", 1.0
    service.venue.futures_position = futures_position


async def test_risk_sizing_shrinks_the_position_so_the_stop_loses_one_dollar(service: ExecutorService) -> None:
    _futures(service)
    payload = entry_payload("risk-1")
    payload.update(sizing="risk", stop_loss=97_000.0, take_profit=106_000.0)
    await service._process(payload)
    receipt = lines(service.settings.verdict_path)[-1]
    assert receipt["verdict"] == "executed", receipt
    position = service.state["positions"][SYMBOL]
    qty, entry = position["quantity"], position["entry_price"]
    fees = entry * qty * 0.0005 * 2
    assert qty * entry < 50.0
    assert (entry - position["stop_loss"]) * qty + fees == pytest.approx(1.0, rel=0.02)
    assert (position["take_profit"] - entry) * qty - fees == pytest.approx(1.0, rel=1e-6)


async def test_risk_sizing_never_exceeds_the_margin_cap(service: ExecutorService) -> None:
    _futures(service, max_position_usdc=200.0)
    payload = entry_payload("risk-2")
    payload.update(sizing="risk", stop_loss=99_900.0, take_profit=100_500.0)
    await service._process(payload)
    position = service.state["positions"][SYMBOL]
    assert position["quantity"] * position["entry_price"] <= 150.0 * 1.001


async def test_risk_sizing_refuses_a_stop_that_is_too_far(service: ExecutorService) -> None:
    _futures(service, max_stop_pct=5.0)
    payload = entry_payload("risk-3")
    payload.update(sizing="risk", stop_loss=90_000.0, take_profit=120_000.0)
    await service._process(payload)
    receipt = lines(service.settings.verdict_path)[-1]
    assert receipt["verdict"] == "blocked" and "volatility sizing" in receipt["reason"]
    assert service.venue.orders == 0


async def test_fixed_sizing_is_unchanged_without_the_flag(service: ExecutorService) -> None:
    _futures(service, max_position_usdc=200.0)
    payload = entry_payload("fixed-1")
    payload.update(stop_loss=97_000.0, take_profit=106_000.0)
    await service._process(payload)
    position = service.state["positions"][SYMBOL]
    assert position["quantity"] * position["entry_price"] == pytest.approx(150.0, rel=0.01)


async def test_smoke_run_opens_protects_and_closes_a_tiny_position(service: ExecutorService) -> None:
    from dataclasses import replace
    service.settings = replace(service.settings, max_trades_per_day=1, margin_per_trade_usdt=10.0,
                               take_profit_usd=1.0, max_loss_usd=1.0)
    report = await service.smoke_run(SYMBOL, 6.0, 0.0)
    assert report["result"] == "closed" and report["open_positions_after"] == []
    entry, protection, close = report["steps"]
    assert entry["receipt"]["verdict"] == "executed"
    assert entry["receipt"]["filled_quantity"] * 100_000 == pytest.approx(6.0, rel=0.02)
    assert protection["state"] == "active"
    assert close["receipt"]["verdict"] == "executed"
    assert report["history"]["result"] == "TEST"
    assert service.state.get("entries_by_day", {}) == {}
    await service._process(entry_payload("real-after-smoke"))
    assert lines(service.settings.verdict_path)[-1]["verdict"] == "executed"


async def test_smoke_run_refuses_when_a_position_is_open(service: ExecutorService) -> None:
    from executor.service import DecisionRejected
    await service._process(entry_payload())
    with pytest.raises(DecisionRejected):
        await service.smoke_run(SYMBOL, 6.0, 0.0)


def test_test_trade_endpoint_demands_confirmation_and_small_size(service: ExecutorService) -> None:
    from fastapi.testclient import TestClient

    from executor.server import build_app
    client = TestClient(build_app(service.settings))
    assert client.post("/test-trade", json={"symbol": SYMBOL, "notional": 6}).status_code == 403
    denied = client.post("/test-trade", json={"symbol": SYMBOL, "notional": 500, "hold_seconds": 5,
                                              "confirm": "I_ACCEPT_TEST_ORDER"})
    assert denied.status_code == 422


async def test_futures_fills_read_their_fees_from_my_trades() -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from executor.venue import BinanceVenue

    venue = BinanceVenue.__new__(BinanceVenue)
    venue.is_futures = True
    venue.market = lambda symbol: {"symbol": "DOGE/USDT:USDT"}
    venue.exchange = SimpleNamespace(
        fetch_order=AsyncMock(return_value={"id": "9", "status": "closed", "filled": 100.0, "average": 0.0595,
                                            "lastTradeTimestamp": 1_795_000_000_000}),
        fetch_my_trades=AsyncMock(return_value=[{"fee": {"currency": "USDT", "cost": 0.003}}]),
        fetch_order_trades=AsyncMock(side_effect=RuntimeError("spot only")),
        milliseconds=lambda: 1,
    )
    fill = await venue.fill_of("DOGE/USDT", "9")
    assert fill.fees == [{"currency": "USDT", "cost": 0.003}] and fill.fees_known is True
    venue.exchange.fetch_my_trades.assert_awaited_once_with("DOGE/USDT:USDT", None, None, {"orderId": "9"})
    venue.exchange.fetch_order_trades.assert_not_awaited()


async def test_a_failed_venue_check_stops_the_exchange_verified_claim(service: ExecutorService) -> None:
    await service._process(entry_payload())
    receipt = lines(service.settings.verdict_path)[-1]
    local = SimpleNamespace(size=receipt["filled_quantity"], entry_price=receipt["average_price"], direction="LONG")
    assert ExecutorReconciliationMixin._executor_exchange_verified(service.position_report(SYMBOL), SYMBOL, local)

    service._mark_check_failed(SYMBOL, RuntimeError("-2015 Invalid API-key"))

    report = service.position_report(SYMBOL)
    assert not ExecutorReconciliationMixin._executor_exchange_verified(report, SYMBOL, local)
    assert "Invalid API-key" in report["confirmation"]["check_error"]


async def test_a_stale_venue_check_is_not_reported_as_verified(service: ExecutorService) -> None:
    await service._process(entry_payload())
    receipt = lines(service.settings.verdict_path)[-1]
    local = SimpleNamespace(size=receipt["filled_quantity"], entry_price=receipt["average_price"], direction="LONG")
    service.state["positions"][SYMBOL]["checked_at"] = "2020-01-01T00:00:00+00:00"

    report = service.position_report(SYMBOL)

    assert report["confirmation"]["reconcile_status"] == "stale"
    assert not ExecutorReconciliationMixin._executor_exchange_verified(report, SYMBOL, local)
