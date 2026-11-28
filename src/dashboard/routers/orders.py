import asyncio
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Query

from src.managers.cycle_metrics import DEFAULT_RELATIVE_PATH, load_cycles
from src.trading.data_models import ENTRY_SIGNALS, EXIT_SIGNALS, LONG_ENTRY_SIGNALS

EXECUTOR_TIMEOUT_SECONDS = 4.0
DECISION_LIMIT = 30
SCAN_TTL_SECONDS = 86400.0


class OrdersRouter:
    def __init__(self, config, logger, persistence=None, dashboard_state=None, trading_mode=None):
        self.router = APIRouter(prefix="/api/orders", tags=["orders"])
        self.config = config
        self.logger = logger
        self.persistence = persistence
        self.dashboard_state = dashboard_state
        self.trading_mode = trading_mode
        self.router.add_api_route("/activity", self.get_activity, methods=["GET"])

    async def get_activity(self, limit: int = Query(default=50, ge=1, le=500)) -> dict[str, Any]:

        if self.config.EXECUTOR_API_ENABLED and self.config.EXECUTOR_API_URL:
            payload = await self._executor_activity(limit)
        else:
            payload = await asyncio.to_thread(self._paper_activity, limit)
        payload["decisions"] = await asyncio.to_thread(self._recent_decisions, DECISION_LIMIT)
        payload["scan"] = (
            self.dashboard_state.get_cached("pair_scan", ttl_seconds=SCAN_TTL_SECONDS)
            if self.dashboard_state is not None else None
        )
        payload["pairs"] = list(self.config.TRADING_PAIRS)
        payload["trading_mode"] = self.trading_mode.snapshot() if self.trading_mode is not None else None
        return payload

    def _recent_decisions(self, limit: int) -> list[dict[str, Any]]:

        if self.persistence is None:
            return []
        records = load_cycles(Path(self.persistence.data_dir) / DEFAULT_RELATIVE_PATH)
        rows = []
        for record in reversed(records[-limit:]):
            rows.append({
                "time": record.get("ts"),
                "symbol": record.get("symbol"),
                "signal": record.get("signal"),
                "action": record.get("action"),
                "intent_state": record.get("intent_state"),
                "guarded": bool(record.get("guarded")),
                "error": record.get("error"),
                "latency_s": round(float(record["latency_ms"]) / 1000, 1)
                if isinstance(record.get("latency_ms"), (int, float)) else None,
                "cost_usd": record.get("inference_cost_usd"),
            })
        return rows

    async def _executor_activity(self, limit: int) -> dict[str, Any]:

        base = str(self.config.EXECUTOR_API_URL).rstrip("/").removesuffix("/decision")
        try:
            async with httpx.AsyncClient(timeout=EXECUTOR_TIMEOUT_SECONDS) as client:
                response = await client.get(f"{base}/activity", params={"limit": limit})
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            self.logger.warning("Order activity: executor unavailable (%s)", type(exc).__name__)
            return {"available": False, "source": "executor",
                    "error": "Executor is not reachable - start it with start_trading.ps1"}
        return payload if isinstance(payload, dict) else {"available": False, "source": "executor"}

    def _paper_activity(self, limit: int) -> dict[str, Any]:

        if self.persistence is None:
            return {"available": False, "source": "paper", "error": "No trade history store"}
        trades = self.persistence.load_trade_history()
        history = self._pair_trades(trades)
        position = self.persistence.load_position()
        open_rows = []
        if position is not None:
            open_rows.append({
                "symbol": position.symbol,
                "side": position.direction,
                "leverage": 1,
                "quantity": position.size,
                "entry_price": position.entry_price,
                "mark_price": None,
                "stop_loss": position.stop_loss,
                "take_profit": position.take_profit,
                "margin": position.entry_price * position.size,
                "unrealized_pnl": None,
                "roe_pct": None,
                "status": "RUNNING",
                "opened_at": position.entry_time.isoformat(),
            })
        today = datetime.now(timezone.utc).date().isoformat()
        wins = [row for row in history if row["pnl"] > 0]
        return {
            "available": True,
            "source": "paper",
            "mode": "paper",
            "market_type": self.config.MARKET_TYPE,
            "settings": {},
            "open": open_rows,
            "history": history[:limit],
            "events": [],
            "summary": {
                "trades": len(history),
                "wins": len(wins),
                "losses": len(history) - len(wins),
                "win_rate": round(len(wins) / len(history) * 100, 2) if history else None,
                "total_pnl": round(sum(row["pnl"] for row in history), 6),
                "today_pnl": round(sum(row["pnl"] for row in history if row["closed_at"][:10] == today), 6),
                "fees": round(sum(row["fees"] for row in history), 6),
                "best": max((row["pnl"] for row in history), default=None),
                "worst": min((row["pnl"] for row in history), default=None),
                "balance": None,
            },
        }

    @staticmethod
    def _pair_trades(trades: list[dict[str, Any]]) -> list[dict[str, Any]]:

        rows: list[dict[str, Any]] = []
        entry: dict[str, Any] | None = None
        for trade in trades:
            action = str(trade.get("action") or "").upper()
            if action in ENTRY_SIGNALS:
                entry = trade
                continue
            if action not in EXIT_SIGNALS or entry is None:
                continue
            entry_price = OrdersRouter._number(entry.get("price"))
            exit_price = OrdersRouter._number(trade.get("price"))
            quantity = OrdersRouter._number(trade.get("quantity")) or OrdersRouter._number(entry.get("quantity"))
            if not entry_price or not exit_price or not quantity:
                entry = None
                continue
            sign = 1 if str(entry.get("action")).upper() in LONG_ENTRY_SIGNALS else -1
            fees = (OrdersRouter._number(entry.get("fee")) or 0.0) + (OrdersRouter._number(trade.get("fee")) or 0.0)
            pnl = sign * (exit_price - entry_price) * quantity - fees
            margin = entry_price * quantity
            opened, closed = str(entry.get("timestamp") or ""), str(trade.get("timestamp") or "")
            rows.append({
                "symbol": trade.get("symbol") or entry.get("symbol"),
                "side": "LONG" if sign > 0 else "SHORT",
                "leverage": 1,
                "quantity": quantity,
                "entry_price": entry_price,
                "exit_price": exit_price,
                "stop_loss": entry.get("stop_loss"),
                "take_profit": entry.get("take_profit"),
                "pnl": round(pnl, 6),
                "fees": round(fees, 6),
                "margin": round(margin, 6),
                "roe_pct": round(pnl / margin * 100, 4),
                "move_pct": round(sign * (exit_price - entry_price) / entry_price * 100, 4),
                "result": OrdersRouter._result(str(trade.get("reasoning") or "")),
                "opened_at": opened,
                "closed_at": closed,
                "duration_s": OrdersRouter._duration(opened, closed),
            })
            entry = None
        rows.reverse()
        return rows

    @staticmethod
    def _result(reasoning: str) -> str:

        text = reasoning.lower()
        if "take_profit" in text or "take profit" in text:
            return "TP"
        if "stop_loss" in text or "stop loss" in text:
            return "SL"
        return "CLOSED"

    @staticmethod
    def _number(value: Any) -> float | None:

        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) else None

    @staticmethod
    def _duration(opened: str, closed: str) -> float | None:

        try:
            return max((datetime.fromisoformat(closed) - datetime.fromisoformat(opened)).total_seconds(), 0.0)
        except ValueError:
            return None
