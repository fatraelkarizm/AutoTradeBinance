from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any

import ccxt.async_support as ccxt

from .journal import JsonlJournal, StateStore
from .market_check import MarketReferenceChecker, iso_ms
from .settings import ExecutorSettings
from .venue import BinanceVenue, Fill, client_id

LONG_SIGNALS = {"BUY", "LONG"}
SHORT_SIGNALS = {"SELL", "SHORT"}
MAX_PROCESSED = 1000
MAX_HISTORY = 500
EXIT_RESULTS = {
    "take_profit": "TP",
    "stop_loss": "SL",
    "close_command": "AI CLOSE",
    "smoke_test": "TEST",
    "protection": "CLOSED",
}

log = logging.getLogger("executor")
STALE_CHECK_INTERVALS = 3
STALE_CHECK_FLOOR_SECONDS = 60.0


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def positive(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


class DecisionRejected(Exception):
    pass


class ExecutorService:
    def __init__(self, settings: ExecutorSettings) -> None:
        self.settings = settings
        self.venue = BinanceVenue(settings)
        self.checker = MarketReferenceChecker(
            settings.reference_window_seconds, settings.fill_divergence_max_pct, self.venue.is_futures
        )
        self.verdicts = JsonlJournal(settings.verdict_path)
        self.exits = JsonlJournal(settings.exit_path)
        self.store = StateStore(settings.state_path)
        self.state = self.store.load()
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.in_flight: set[str] = set()
        self.lock = asyncio.Lock()
        self._tasks: list[asyncio.Task] = []

    async def start(self) -> None:
        await self.venue.load()
        log.info(
            "Executor ready: mode=%s market=%s max_position_usdc=%s backstop=%sx tracked=%s",
            self.settings.mode, self.settings.market_type, self.settings.max_position_usdc,
            self.settings.backstop_multiplier, list(self.state["positions"]),
        )
        self._tasks = [asyncio.create_task(self._worker()), asyncio.create_task(self._monitor())]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.checker.close()
        await self.venue.close()

    def submit(self, payload: dict[str, Any]) -> str:
        order_id = str(payload.get("order_id") or "")
        if not order_id:
            material = f"{payload.get('timestamp')}|{payload.get('signal')}|{payload.get('symbol')}"
            order_id = "anon-" + hashlib.sha256(material.encode()).hexdigest()[:16]
            payload["order_id"] = order_id
        if order_id in self.state["processed"] or order_id in self.in_flight:
            return "duplicate"
        self.in_flight.add(order_id)
        self.queue.put_nowait(payload)
        return "queued"

    def position_report(self, symbol: str | None) -> dict[str, Any]:
        positions = self.state["positions"]
        if symbol:
            pos = positions.get(symbol)
            return self._report(pos) if pos else {"open": False, "symbol": symbol}
        return {
            "open": bool(positions),
            "positions": {sym: self._report(pos) for sym, pos in positions.items()},
        }

    def _check_is_fresh(self, pos: dict[str, Any]) -> bool:
        checked = pos.get("checked_at")
        if not checked:
            return False
        try:
            checked_at = datetime.fromisoformat(str(checked))
        except ValueError:
            return False
        limit = max(self.settings.monitor_interval_seconds * STALE_CHECK_INTERVALS, STALE_CHECK_FLOOR_SECONDS)
        return (datetime.now(timezone.utc) - checked_at).total_seconds() <= limit

    def _report(self, pos: dict[str, Any]) -> dict[str, Any]:
        protection = pos.get("protection") or {}
        fresh = self._check_is_fresh(pos)
        active = fresh and pos.get("protection_status") == "active"
        verified = fresh and pos.get("reconcile_status") == "verified"
        reconcile_status = pos.get("reconcile_status", "unverified") if fresh else "stale"
        return {
            "open": True,
            "symbol": pos["symbol"],
            "side": pos["direction"].lower(),
            "quantity": pos["quantity"],
            "entry_price": pos["entry_price"],
            "position_id": pos["position_id"],
            "sl_order_id": protection.get("sl_order_id"),
            "tp_order_id": protection.get("tp_order_id"),
            "stop_loss": pos.get("stop_loss"),
            "take_profit": pos.get("take_profit"),
            "exchange_stop_loss": protection.get("stop_loss"),
            "exchange_take_profit": protection.get("take_profit"),
            "protection_version": pos.get("protection_version", 0),
            "confirmation": {
                "state": "confirmed" if verified else "unconfirmed",
                "confirmed": verified,
                "reconcile_status": reconcile_status,
                "protection_status": pos.get("protection_status", "missing") if fresh else "unknown",
                "protection_verified": active,
                "protection_unresolved": not active,
                "protection_duplicated": False,
                "checked_at": pos.get("checked_at"),
                "check_error": pos.get("check_error"),
            },
        }

    async def _worker(self) -> None:
        while True:
            payload = await self.queue.get()
            order_id = str(payload.get("order_id"))
            try:
                async with self.lock:
                    await self._process(payload)
            except Exception:
                log.exception("Unhandled failure processing %s", order_id)
                self._verdict(payload, "error", "unhandled executor failure", action=self._action(payload))
            finally:
                self.in_flight.discard(order_id)
                self.queue.task_done()

    @staticmethod
    def _action(payload: dict[str, Any]) -> str:
        signal = str(payload.get("signal") or "").upper()
        if signal in LONG_SIGNALS | SHORT_SIGNALS:
            return "ENTRY"
        return signal

    async def _process(self, payload: dict[str, Any]) -> None:
        signal = str(payload.get("signal") or "").upper()
        log.info("Decision %s %s order_id=%s qty=%s sl=%s tp=%s", signal, payload.get("symbol"),
                 payload.get("order_id"), payload.get("quantity"), payload.get("stop_loss"), payload.get("take_profit"))
        try:
            if signal in LONG_SIGNALS | SHORT_SIGNALS:
                await self._enter(payload, "LONG" if signal in LONG_SIGNALS else "SHORT")
            elif signal == "CLOSE":
                await self._close_command(payload)
            elif signal == "UPDATE":
                await self._update(payload)
            else:
                raise DecisionRejected(f"unsupported signal {signal!r}")
        except DecisionRejected as exc:
            log.warning("Blocked %s %s: %s", signal, payload.get("symbol"), exc)
            self._verdict(payload, "blocked", str(exc), action=self._action(payload))
        except ccxt.BaseError as exc:
            log.error("Exchange error on %s %s: %s", signal, payload.get("symbol"), exc)
            self._verdict(payload, "error", f"exchange error: {exc}", action=self._action(payload))

    def _verdict(self, payload: dict[str, Any], verdict: str, reason: str, **extra: Any) -> dict[str, Any]:
        record = {
            "timestamp": now_iso(),
            "order_id": payload.get("order_id"),
            "command_id": payload.get("order_id"),
            "verdict": verdict,
            "reason": reason,
            "signal": str(payload.get("signal") or "").upper(),
            "symbol": payload.get("symbol"),
            "exposure_possible": False,
            **extra,
        }
        self.verdicts.append(record)
        processed = self.state["processed"]
        processed[str(payload.get("order_id"))] = {"verdict": verdict, "at": record["timestamp"]}
        while len(processed) > MAX_PROCESSED:
            processed.pop(next(iter(processed)))
        self.store.save(self.state)
        log.info("Verdict %s for %s %s: %s", verdict, record["signal"], record["symbol"], reason)
        return record

    def _backstop(self, direction: str, entry: float, stop_loss: float) -> float:
        distance = abs(entry - stop_loss) * max(self.settings.backstop_multiplier, 1.0)
        distance = max(distance, entry * self.settings.backstop_min_pct / 100.0)
        return entry - distance if direction == "LONG" else entry + distance

    @staticmethod
    def _check_levels(direction: str, price: float, stop_loss: float, take_profit: float) -> None:
        if direction == "LONG" and not stop_loss < price < take_profit:
            raise DecisionRejected(f"LONG needs SL < price < TP (sl={stop_loss}, price={price}, tp={take_profit})")
        if direction == "SHORT" and not take_profit < price < stop_loss:
            raise DecisionRejected(f"SHORT needs TP < price < SL (tp={take_profit}, price={price}, sl={stop_loss})")

    async def _fill_evidence(self, symbol: str, fill: Fill) -> dict[str, Any]:
        if fill.average is None:
            return {"fill_verification": "unavailable", "verification_reason": "no average fill price"}
        return await self.checker.verify(self.venue.market_id(symbol), fill.timestamp_ms, fill.average)

    async def _enter(self, payload: dict[str, Any], direction: str) -> None:
        symbol = str(payload.get("symbol") or "")
        if not symbol:
            raise DecisionRejected("payload has no symbol")
        if direction == "SHORT" and not self.venue.is_futures:
            raise DecisionRejected("spot account cannot open a SHORT")
        if symbol in self.state["positions"]:
            raise DecisionRejected(f"a {symbol} position is already open")
        open_cap = self.settings.max_open_positions
        if open_cap > 0 and len(self.state["positions"]) >= open_cap:
            raise DecisionRejected(
                f"max open positions reached ({len(self.state['positions'])}/{open_cap}): "
                f"{', '.join(self.state['positions'])}"
            )
        smoke = payload.get("smoke") is True
        cap = self.settings.max_trades_per_day
        if cap > 0 and not smoke:
            today = datetime.now(timezone.utc).date().isoformat()
            entries = self.state.setdefault("entries_by_day", {})
            if entries.get(today, 0) >= cap:
                raise DecisionRejected(f"daily trade cap reached ({cap} entries on {today} UTC)")
        stop_loss = positive(payload.get("stop_loss"))
        take_profit = positive(payload.get("take_profit"))
        if stop_loss is None or take_profit is None:
            raise DecisionRejected("entry without stop_loss and take_profit is refused")
        price = await self.venue.last_price(symbol)
        self._check_levels(direction, price, stop_loss, take_profit)
        leverage = max(1, self.settings.default_leverage) if self.venue.is_futures else 1
        venue_cap = await self.venue.max_leverage(symbol) if self.venue.is_futures else None
        if venue_cap is not None and venue_cap < leverage:
            log.info("%s allows at most %sx — using that instead of %sx", symbol, venue_cap, leverage)
            leverage = venue_cap
        if smoke:
            requested = float(payload["smoke_notional"]) / price
        elif self.settings.margin_per_trade_usdt > 0:
            requested = self.settings.margin_per_trade_usdt * leverage / price
        else:
            requested = positive(payload.get("quantity"))
            if requested is None:
                raise DecisionRejected(f"quantity is not usable ({payload.get('quantity')!r})")
        if not smoke and str(payload.get("sizing") or "") == "risk" and self.settings.max_loss_usd > 0:
            requested = min(requested, self._risk_quantity(price, stop_loss))
        quote_free = await self.venue.quote_free(symbol)
        caps = [requested, quote_free * self.settings.max_quote_balance_fraction * leverage / price]
        if self.settings.max_position_usdc > 0:
            caps.append(self.settings.max_position_usdc / price)
        amount = self.venue.amount(symbol, min(caps))
        notional = amount * price
        if amount <= 0 or notional < self.venue.min_notional(symbol):
            raise DecisionRejected(
                f"order too small after caps: {amount} ({notional:.2f} quote, min {self.venue.min_notional(symbol)}, "
                f"free {quote_free:.2f})"
            )
        await self.venue.ensure_leverage(symbol, leverage)

        order_id = str(payload["order_id"])
        side = "buy" if direction == "LONG" else "sell"
        fill = await self.venue.market_order(symbol, side, amount, client_id(order_id, "entry"))
        if fill.filled <= 0 or fill.average is None:
            self._verdict(payload, "error", f"entry order {fill.order_id} did not fill (status={fill.status})",
                          action="ENTRY", state=fill.status or "unfilled", exchange_order_id=fill.order_id)
            return
        evidence = await self._fill_evidence(symbol, fill)
        position_id = f"{symbol}|{fill.order_id}"
        held = fill.filled
        if not self.venue.is_futures:
            base = self.venue.market(symbol)["base"]
            base_fee = sum(f["cost"] for f in fill.fees if str(f["currency"]).upper() == base)
            held = self.venue.amount(symbol, min(fill.filled - base_fee, await self.venue.base_free(symbol)))
        model_levels = {"stop_loss": stop_loss, "take_profit": take_profit}
        if not smoke:
            stop_loss, take_profit = self._targets(direction, fill.average, held, stop_loss, take_profit)
        position = {
            "symbol": symbol,
            "direction": direction,
            "position_id": position_id,
            "entry_order_id": order_id,
            "exchange_order_id": fill.order_id,
            "quantity": fill.filled,
            "held_amount": held,
            "entry_price": fill.average,
            "entry_time": iso_ms(fill.timestamp_ms),
            "entry_fees": fill.fees,
            "leverage": leverage,
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "model_levels": model_levels,
            "protection": None,
            "protection_status": "missing",
            "reconcile_status": "unverified",
            "protection_version": self._next_protection_version(),
        }
        self.state["positions"][symbol] = position
        if not smoke:
            day = datetime.now(timezone.utc).date().isoformat()
            entries = self.state.setdefault("entries_by_day", {})
            entries[day] = entries.get(day, 0) + 1
            for old_day in sorted(entries)[:-7]:
                entries.pop(old_day, None)
        self.store.save(self.state)
        protection_error = await self._protect(position)
        common = {
            "action": "ENTRY",
            "state": "filled" if fill.status == "closed" else "partially_filled",
            "exposure_possible": True,
            "filled_quantity": fill.filled,
            "average_price": fill.average,
            "fees": fill.fees,
            "fees_known": fill.fees_known,
            "fill_evidence": "exchange_order_fill",
            "exchange_order_id": fill.order_id,
            "position_id": position_id,
            "protection_version": str(position["protection_version"]),
            **evidence,
        }
        if protection_error:
            self._verdict(payload, "error", f"entry filled but protection failed: {protection_error}", **common)
        else:
            self._verdict(payload, "executed", "entry filled and protected", **common)

    async def smoke_run(self, symbol: str, notional: float, hold_seconds: float) -> dict[str, Any]:
        stamp = int(datetime.now(timezone.utc).timestamp())
        report: dict[str, Any] = {"symbol": symbol, "notional": notional, "steps": []}
        async with self.lock:
            if self.state["positions"]:
                raise DecisionRejected(f"a position is already open: {', '.join(self.state['positions'])}")
            price = await self.venue.last_price(symbol)
            entry = {
                "symbol": symbol, "signal": "BUY", "order_id": f"smoke-{stamp}-open", "smoke": True,
                "smoke_notional": notional, "stop_loss": price * 0.98, "take_profit": price * 1.02,
                "timestamp": now_iso(),
            }
            await self._process(entry)
        entry_receipt = self._receipt(entry["order_id"])
        report["steps"].append({"step": "entry", "receipt": entry_receipt})
        if (entry_receipt or {}).get("exposure_possible") is not True or symbol not in self.state["positions"]:
            report["result"] = "entry did not open a position"
            return report
        await asyncio.sleep(max(hold_seconds, 0.0))
        async with self.lock:
            position = self.state["positions"].get(symbol)
            if position is not None and position.get("protection"):
                status = await self.venue.protection_state(symbol, position["protection"])
                report["steps"].append({
                    "step": "protection", "state": status.state, "protection": position["protection"],
                    "protection_status": position.get("protection_status"),
                    "reconcile_status": position.get("reconcile_status"),
                })
            else:
                report["steps"].append({"step": "protection", "state": "missing"})
            close = {"symbol": symbol, "signal": "CLOSE", "order_id": f"smoke-{stamp}-close", "smoke": True,
                     "timestamp": now_iso()}
            await self._process(close)
        report["steps"].append({"step": "close", "receipt": self._receipt(close["order_id"])})
        report["history"] = (self.state.get("history") or [None])[0]
        report["open_positions_after"] = list(self.state["positions"])
        report["result"] = "closed" if symbol not in self.state["positions"] else "STILL OPEN - close it manually"
        return report

    def _receipt(self, order_id: str) -> dict[str, Any] | None:
        path = self.settings.verdict_path
        if not path.exists():
            return None
        for line in reversed(path.read_text(encoding="utf-8").splitlines()):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("order_id") == order_id:
                return entry
        return None

    def _risk_quantity(self, price: float, stop_loss: float) -> float:
        distance = abs(price - stop_loss)
        if distance <= 0 or distance / price * 100.0 > self.settings.max_stop_pct:
            raise DecisionRejected(
                f"stop is {distance / price * 100.0:.2f}% away; the limit for volatility sizing is "
                f"{self.settings.max_stop_pct:g}%"
            )
        fee_per_unit = price * self.settings.taker_fee_pct / 100.0 * 2
        return self.settings.max_loss_usd / (distance + fee_per_unit)

    def _targets(self, direction: str, entry: float, quantity: float, stop_loss: float,
                 take_profit: float) -> tuple[float, float]:
        if quantity <= 0:
            return stop_loss, take_profit
        fees = entry * quantity * self.settings.taker_fee_pct / 100.0 * 2
        sign = 1 if direction == "LONG" else -1
        if self.settings.take_profit_usd > 0:
            take_profit = entry + sign * (self.settings.take_profit_usd + fees) / quantity
        if self.settings.max_loss_usd > 0:
            budget = max(self.settings.max_loss_usd - fees, self.settings.max_loss_usd * 0.25)
            floor = entry - sign * budget / quantity
            stop_loss = max(stop_loss, floor) if direction == "LONG" else min(stop_loss, floor)
        return stop_loss, take_profit

    def _next_protection_version(self) -> int:
        self.state["protection_version"] = int(self.state.get("protection_version", 0)) + 1
        return self.state["protection_version"]

    async def _protect(self, position: dict[str, Any]) -> str | None:
        symbol = position["symbol"]
        backstop = self._backstop(position["direction"], position["entry_price"], position["stop_loss"])
        tag = f"{position['position_id']}|{position['protection_version']}"
        try:
            protection = await self.venue.place_protection(
                symbol, position["direction"], position["held_amount"], backstop, position["take_profit"], tag
            )
        except ccxt.BaseError as exc:
            position["protection"] = None
            position["protection_status"] = "missing"
            self.store.save(self.state)
            log.error("Protection placement failed for %s: %s", symbol, exc)
            return str(exc)
        position["protection"] = protection
        position["protection_status"] = "active"
        position["reconcile_status"] = "verified"
        position["checked_at"] = now_iso()
        self.store.save(self.state)
        log.info("Protection active for %s: SL=%s TP=%s (version %s)", symbol, protection["stop_loss"],
                 protection["take_profit"], position["protection_version"])
        return None

    async def _update(self, payload: dict[str, Any]) -> None:
        symbol = str(payload.get("symbol") or "")
        position = self.state["positions"].get(symbol)
        if position is None:
            raise DecisionRejected(f"no open {symbol} position to update")
        stop_loss = positive(payload.get("stop_loss")) or position["stop_loss"]
        take_profit = positive(payload.get("take_profit")) or position["take_profit"]
        stop_loss, take_profit = self._targets(
            position["direction"], position["entry_price"], position["held_amount"], stop_loss, take_profit
        )
        price = await self.venue.last_price(symbol)
        self._check_levels(position["direction"], price, stop_loss, take_profit)
        old = (position["stop_loss"], position["take_profit"], position["protection"], position["protection_version"])
        await self.venue.cancel_protection(symbol, position["protection"])
        position.update(stop_loss=stop_loss, take_profit=take_profit,
                        protection_version=self._next_protection_version())
        error = await self._protect(position)
        if error:
            position.update(stop_loss=old[0], take_profit=old[1], protection_version=self._next_protection_version())
            restore_error = await self._protect(position)
            self._verdict(payload, "error", f"update failed ({error}); restore "
                          f"{'failed: ' + restore_error if restore_error else 'succeeded'}",
                          action="UPDATE", position_id=position["position_id"],
                          protection_version=str(position["protection_version"]))
            return
        self._verdict(payload, "executed", f"protection replaced: SL={stop_loss} TP={take_profit}",
                      action="UPDATE", position_id=position["position_id"],
                      protection_version=str(position["protection_version"]))

    async def _close_amount(self, position: dict[str, Any]) -> float:
        symbol = position["symbol"]
        if self.venue.is_futures:
            _, contracts = await self.venue.futures_position(symbol)
            return self.venue.amount(symbol, contracts)
        free = await self.venue.base_free(symbol)
        return self.venue.amount(symbol, min(position["held_amount"], free))

    async def _market_exit(self, position: dict[str, Any], reason: str, tag: str) -> Fill | None:
        symbol = position["symbol"]
        await self.venue.cancel_protection(symbol, position.get("protection"))
        position["protection"] = None
        position["protection_status"] = "missing"
        self.store.save(self.state)
        amount = await self._close_amount(position)
        if amount <= 0:
            log.error("Nothing to close for %s (%s)", symbol, reason)
            return None
        side = "sell" if position["direction"] == "LONG" else "buy"
        return await self.venue.market_order(symbol, side, amount, client_id(tag, "close"), reduce_only=True)

    async def _close_command(self, payload: dict[str, Any]) -> None:
        symbol = str(payload.get("symbol") or "")
        position = self.state["positions"].get(symbol)
        if position is None:
            raise DecisionRejected(f"no open {symbol} position tracked by the executor")
        fill = await self._market_exit(position, "close command", str(payload["order_id"]))
        if fill is None or fill.filled <= 0 or fill.average is None:
            self._verdict(payload, "error", "close order did not fill", action="CLOSE",
                          position_id=position["position_id"])
            return
        evidence = await self._fill_evidence(symbol, fill)
        complete = fill.status == "closed"
        if complete:
            self._write_exit(
                position, fill, "smoke_test" if payload.get("smoke") is True else "close_command", evidence,
                protection_order_id=None,
            )
            self.state["positions"].pop(symbol, None)
        else:
            position["held_amount"] = max(position["held_amount"] - fill.filled, 0.0)
        self._verdict(
            payload, "executed" if complete else "error",
            "position closed at market" if complete else "close partially filled",
            action="CLOSE", state="filled" if complete else "partially_filled", close_confirmed=complete,
            average_price=fill.average, filled_quantity=fill.filled, fees=fill.fees, fees_known=fill.fees_known,
            fill_evidence="exchange_order_fill", exchange_order_id=fill.order_id,
            position_id=position["position_id"], protection_version=str(position["protection_version"]),
            **evidence,
        )

    def _write_exit(self, position: dict[str, Any], fill: Fill, reason: str, evidence: dict[str, Any],
                    protection_order_id: str | None) -> None:
        record = {
            "schema_version": 2,
            "event_id": f"{position['position_id']}:{fill.order_id}",
            "timestamp": iso_ms(fill.timestamp_ms),
            "symbol": position["symbol"],
            "side": position["direction"].lower(),
            "exit_reason": reason,
            "evidence": "exchange_order_fill",
            "average_price": fill.average,
            "exit_price": fill.average,
            "filled_quantity": fill.filled,
            "remaining_quantity": 0,
            "fees": fill.fees,
            "fees_known": fill.fees_known,
            "exchange_order_id": fill.order_id,
            "protection_order_id": protection_order_id,
            "position_id": position["position_id"],
            "entry_order_id": position["entry_order_id"],
            "entry_price": position["entry_price"],
            "protection_version": str(position["protection_version"]),
            **evidence,
        }
        self.exits.append(record)
        self._record_history(position, fill, reason)
        log.info("Exit journal: %s %s @ %s qty=%s", position["symbol"], reason, fill.average, fill.filled)

    def _quote_fees(self, symbol: str, fees: list[dict[str, Any]] | None) -> float:
        quote = str(self.venue.market(symbol)["quote"]).upper()
        return sum(float(f["cost"]) for f in fees or [] if str(f.get("currency", "")).upper() == quote)

    def _record_history(self, position: dict[str, Any], fill: Fill, reason: str) -> None:
        entry, exit_price, qty = position["entry_price"], float(fill.average or 0.0), fill.filled
        sign = 1 if position["direction"] == "LONG" else -1
        fees = self._quote_fees(position["symbol"], position.get("entry_fees")) + self._quote_fees(
            position["symbol"], fill.fees)
        pnl = sign * (exit_price - entry) * qty - fees
        margin = entry * qty / max(int(position.get("leverage") or 1), 1)
        opened = datetime.fromisoformat(position["entry_time"])
        closed = datetime.fromisoformat(iso_ms(fill.timestamp_ms))
        self.state.setdefault("history", []).insert(0, {
            "symbol": position["symbol"],
            "side": position["direction"],
            "leverage": position.get("leverage", 1),
            "quantity": qty,
            "entry_price": entry,
            "exit_price": exit_price,
            "stop_loss": position.get("stop_loss"),
            "take_profit": position.get("take_profit"),
            "pnl": round(pnl, 6),
            "fees": round(fees, 6),
            "margin": round(margin, 6),
            "roe_pct": round(pnl / margin * 100, 4) if margin else None,
            "move_pct": round(sign * (exit_price - entry) / entry * 100, 4) if entry else None,
            "result": EXIT_RESULTS.get(reason, reason.upper()),
            "opened_at": position["entry_time"],
            "closed_at": closed.isoformat(),
            "duration_s": max((closed - opened).total_seconds(), 0.0),
        })
        del self.state["history"][MAX_HISTORY:]

    async def activity(self, limit: int = 50) -> dict[str, Any]:
        open_rows = []
        for pos in list(self.state["positions"].values()):
            try:
                mark = await self.venue.last_price(pos["symbol"])
            except ccxt.BaseError:
                mark = None
            sign = 1 if pos["direction"] == "LONG" else -1
            qty, entry = pos["quantity"], pos["entry_price"]
            margin = entry * qty / max(int(pos.get("leverage") or 1), 1)
            pnl = None
            if mark is not None:
                fees = self._quote_fees(pos["symbol"], pos.get("entry_fees")) + (
                    mark * qty * self.settings.taker_fee_pct / 100.0)
                pnl = sign * (mark - entry) * qty - fees
            open_rows.append({
                "symbol": pos["symbol"],
                "side": pos["direction"],
                "leverage": pos.get("leverage", 1),
                "quantity": qty,
                "entry_price": entry,
                "mark_price": mark,
                "stop_loss": pos.get("stop_loss"),
                "take_profit": pos.get("take_profit"),
                "margin": round(margin, 6),
                "unrealized_pnl": round(pnl, 6) if pnl is not None else None,
                "roe_pct": round(pnl / margin * 100, 4) if pnl is not None and margin else None,
                "status": "RUNNING" if pos.get("protection_status") == "active" else "UNPROTECTED",
                "opened_at": pos.get("entry_time"),
            })
        history = self.state.get("history", [])
        today = datetime.now(timezone.utc).date().isoformat()
        wins = [h for h in history if h["pnl"] > 0]
        try:
            balance = await self.venue.wallet_total()
        except ccxt.BaseError:
            balance = None
        return {
            "available": True,
            "source": "executor",
            "mode": self.settings.mode,
            "market_type": self.settings.market_type,
            "settings": {
                "leverage": self.settings.default_leverage,
                "margin_per_trade": self.settings.margin_per_trade_usdt,
                "take_profit_usd": self.settings.take_profit_usd,
                "max_loss_usd": self.settings.max_loss_usd,
                "max_trades_per_day": self.settings.max_trades_per_day,
                "trades_today": self.state.get("entries_by_day", {}).get(today, 0),
            },
            "open": open_rows,
            "history": history[:limit],
            "events": self._recent_verdicts(30),
            "summary": {
                "trades": len(history),
                "wins": len(wins),
                "losses": len(history) - len(wins),
                "win_rate": round(len(wins) / len(history) * 100, 2) if history else None,
                "total_pnl": round(sum(h["pnl"] for h in history), 6),
                "today_pnl": round(sum(h["pnl"] for h in history if h["closed_at"][:10] == today), 6),
                "fees": round(sum(h["fees"] for h in history), 6),
                "best": max((h["pnl"] for h in history), default=None),
                "worst": min((h["pnl"] for h in history), default=None),
                "balance": balance,
            },
        }

    def _recent_verdicts(self, limit: int) -> list[dict[str, Any]]:
        path = self.settings.verdict_path
        if not path.exists():
            return []
        rows: list[dict[str, Any]] = []
        for line in reversed(path.read_text(encoding="utf-8").splitlines()):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            rows.append({
                "time": entry.get("timestamp"),
                "signal": entry.get("signal"),
                "symbol": entry.get("symbol"),
                "verdict": entry.get("verdict"),
                "reason": str(entry.get("reason") or "")[:240],
                "price": entry.get("average_price"),
                "quantity": entry.get("filled_quantity"),
            })
            if len(rows) >= limit:
                break
        return rows

    async def _monitor(self) -> None:
        while True:
            await asyncio.sleep(self.settings.monitor_interval_seconds)
            for symbol in list(self.state["positions"]):
                try:
                    async with self.lock:
                        await self._check_position(symbol)
                except Exception as error:
                    log.exception("Monitor check failed for %s", symbol)
                    async with self.lock:
                        self._mark_check_failed(symbol, error)

    def _mark_check_failed(self, symbol: str, error: Exception) -> None:
        position = self.state["positions"].get(symbol)
        if position is None:
            return
        position["reconcile_status"] = "unverified"
        position["check_error"] = f"{type(error).__name__}: {str(error)[:200]}"
        self.store.save(self.state)

    async def _check_position(self, symbol: str) -> None:
        position = self.state["positions"].get(symbol)
        if position is None:
            return
        protection = position.get("protection")
        if not protection:
            await self._handle_unprotected(position)
            return
        status = await self.venue.protection_state(symbol, protection)
        position["checked_at"] = now_iso()
        position["check_error"] = None
        if status.state == "filled" and status.fill is not None:
            if self.venue.is_futures:
                await self.venue.cancel_protection(symbol, protection)
            evidence = await self._fill_evidence(symbol, status.fill)
            self._write_exit(position, status.fill, status.leg or "protection", evidence,
                             protection_order_id=status.fill.order_id)
            self.state["positions"].pop(symbol, None)
            self.store.save(self.state)
            return
        if status.state == "active":
            position["protection_status"] = "active"
            position["reconcile_status"] = "verified" if await self._holding_matches(position) else "mismatch"
        elif status.state in {"partial", "triggering"}:
            position["protection_status"] = "active"
            position["reconcile_status"] = "unverified"
        else:
            log.warning("Protection for %s is gone without a full fill (%s)", symbol, status.detail)
            position["protection"] = None
            position["protection_status"] = "missing"
            if await self._holding_matches(position):
                await self._handle_unprotected(position)
            else:
                position["reconcile_status"] = "mismatch"
                log.critical("%s holding no longer matches and no exit fill was found — check the exchange", symbol)
        self.store.save(self.state)

    async def _holding_matches(self, position: dict[str, Any]) -> bool:
        symbol = position["symbol"]
        if self.venue.is_futures:
            side, contracts = await self.venue.futures_position(symbol)
            return side == position["direction"].lower() and contracts >= position["held_amount"] * 0.99
        return await self.venue.base_total(symbol) >= position["held_amount"] * 0.98

    async def _handle_unprotected(self, position: dict[str, Any]) -> None:
        symbol = position["symbol"]
        price = await self.venue.last_price(symbol)
        crossed_sl = price <= position["stop_loss"] if position["direction"] == "LONG" else price >= position["stop_loss"]
        crossed_tp = price >= position["take_profit"] if position["direction"] == "LONG" else price <= position["take_profit"]
        if crossed_sl or crossed_tp:
            reason = "stop_loss" if crossed_sl else "take_profit"
            log.warning("%s unprotected and %s crossed at %s — closing at market", symbol, reason, price)
            fill = await self._market_exit(position, reason, f"{position['position_id']}|emergency")
            if fill and fill.filled > 0 and fill.average is not None and fill.status == "closed":
                evidence = await self._fill_evidence(symbol, fill)
                self._write_exit(position, fill, reason, evidence, protection_order_id=None)
                self.state["positions"].pop(symbol, None)
                self.store.save(self.state)
            return
        position["protection_version"] = self._next_protection_version()
        await self._protect(position)
