from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from typing import Any

import ccxt.async_support as ccxt

from .settings import ExecutorSettings

OPEN_STATES = {"open", "new", "partially_filled"}


@dataclass
class Fill:
    order_id: str
    status: str
    filled: float
    average: float | None
    timestamp_ms: int
    fees: list[dict[str, Any]] = field(default_factory=list)
    fees_known: bool = False

    @property
    def remaining_zero(self) -> bool:
        return self.status == "closed"


@dataclass
class ProtectionState:
    state: str
    fill: Fill | None = None
    leg: str | None = None
    detail: str = ""


def client_id(*parts: str) -> str:
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:24]
    return f"llm-{digest}"


class BinanceVenue:
    def __init__(self, settings: ExecutorSettings) -> None:
        self.settings = settings
        self.is_futures = settings.market_type == "futures"
        options: dict[str, Any] = {
            "defaultType": "future" if self.is_futures else "spot",
            "fetchMarkets": {"types": ["linear"] if self.is_futures else ["spot"]},
            "fetchCurrencies": False,
        }
        if not self.is_futures:
            options["warnOnFetchOpenOrdersWithoutSymbol"] = False
        self.exchange = ccxt.binance(
            {
                "apiKey": settings.api_key,
                "secret": settings.api_secret,
                "enableRateLimit": True,
                "options": options,
            }
        )
        if settings.mode == "testnet":
            self.exchange.set_sandbox_mode(True)
        elif settings.mode == "demo":
            self.exchange.enable_demo_trading(True)
        self._leverage_set: set[str] = set()

    async def load(self) -> None:
        await self.exchange.load_markets()

    async def close(self) -> None:
        await self.exchange.close()

    def market(self, symbol: str) -> dict[str, Any]:
        lookup = symbol
        if self.is_futures and lookup in self.exchange.markets and not self.exchange.markets[lookup].get("swap"):
            settle = lookup.split("/")[1]
            lookup = f"{lookup}:{settle}"
        if self.is_futures and lookup not in self.exchange.markets:
            settle = symbol.split("/")[1]
            lookup = f"{symbol}:{settle}"
        return self.exchange.market(lookup)

    def market_id(self, symbol: str) -> str:
        return str(self.market(symbol)["id"])

    def amount(self, symbol: str, amount: float) -> float:
        market = self.market(symbol)
        try:
            return float(self.exchange.amount_to_precision(market["symbol"], amount))
        except ccxt.InvalidOrder:
            return 0.0

    def price(self, symbol: str, price: float) -> str:
        return str(self.exchange.price_to_precision(self.market(symbol)["symbol"], price))

    def min_notional(self, symbol: str) -> float:
        limits = self.market(symbol).get("limits") or {}
        cost = (limits.get("cost") or {}).get("min")
        return float(cost) if cost else 5.0

    async def last_price(self, symbol: str) -> float:
        ticker = await self.exchange.fetch_ticker(self.market(symbol)["symbol"])
        return float(ticker["last"])

    async def quote_free(self, symbol: str) -> float:
        market = self.market(symbol)
        balance = await self.exchange.fetch_balance()
        quote = market["settle"] if self.is_futures else market["quote"]
        return float((balance.get(quote) or {}).get("free") or 0.0)

    async def wallet_total(self, currency: str = "USDT") -> float:
        balance = await self.exchange.fetch_balance()
        return float((balance.get(currency) or {}).get("total") or 0.0)

    async def base_total(self, symbol: str) -> float:
        market = self.market(symbol)
        balance = await self.exchange.fetch_balance()
        return float((balance.get(market["base"]) or {}).get("total") or 0.0)

    async def base_free(self, symbol: str) -> float:
        market = self.market(symbol)
        balance = await self.exchange.fetch_balance()
        return float((balance.get(market["base"]) or {}).get("free") or 0.0)

    async def futures_position(self, symbol: str) -> tuple[str | None, float]:
        market = self.market(symbol)
        positions = await self.exchange.fetch_positions([market["symbol"]])
        for pos in positions:
            contracts = float(pos.get("contracts") or 0.0)
            if contracts > 0:
                return str(pos.get("side") or ""), contracts
        return None, 0.0

    async def max_leverage(self, symbol: str) -> int | None:
        if not self.is_futures:
            return None
        try:
            brackets = await self.exchange.fapiPrivateGetLeverageBracket({"symbol": self.market(symbol)["id"]})
        except ccxt.BaseError:
            return None
        entry = brackets[0] if isinstance(brackets, list) and brackets else brackets
        levels = (entry or {}).get("brackets") or []
        return int(levels[0]["initialLeverage"]) if levels else None

    async def ensure_leverage(self, symbol: str, leverage: int) -> None:
        if not self.is_futures:
            return
        market = self.market(symbol)
        key = f"{market['symbol']}:{leverage}"
        if key in self._leverage_set:
            return
        try:
            await self.exchange.set_margin_mode(self.settings.margin_mode, market["symbol"])
        except ccxt.ExchangeError as exc:
            if "-4046" not in str(exc) and "No need to change" not in str(exc):
                raise
        await self.exchange.set_leverage(leverage, market["symbol"])
        self._leverage_set.add(key)

    async def fill_of(self, symbol: str, order_id: str) -> Fill:
        market = self.market(symbol)
        order = await self.exchange.fetch_order(order_id, market["symbol"])
        fees: list[dict[str, Any]] = []
        fees_known = False
        filled = float(order.get("filled") or 0.0)
        if filled > 0:
            trades = await self._order_trades(market["symbol"], order_id)
            for trade in trades:
                fee = trade.get("fee") or {}
                if fee.get("currency") is not None and fee.get("cost") is not None:
                    fees.append({"currency": fee["currency"], "cost": float(fee["cost"])})
            fees_known = bool(trades) and len(fees) == len(trades)
        timestamp = order.get("lastTradeTimestamp") or order.get("lastUpdateTimestamp") or order.get("timestamp")
        average = order.get("average")
        if (average is None or not math.isfinite(float(average))) and filled > 0 and order.get("cost"):
            average = float(order["cost"]) / filled
        return Fill(
            order_id=str(order["id"]),
            status=str(order.get("status") or ""),
            filled=filled,
            average=float(average) if average is not None else None,
            timestamp_ms=int(timestamp or self.exchange.milliseconds()),
            fees=fees,
            fees_known=fees_known,
        )

    async def _order_trades(self, market_symbol: str, order_id: str) -> list[dict[str, Any]]:
        try:
            if self.is_futures:
                return await self.exchange.fetch_my_trades(market_symbol, None, None, {"orderId": order_id})
            return await self.exchange.fetch_order_trades(order_id, market_symbol)
        except ccxt.BaseError:
            return []

    async def market_order(self, symbol: str, side: str, amount: float, cid: str, reduce_only: bool = False) -> Fill:
        market = self.market(symbol)
        params: dict[str, Any] = {"newClientOrderId": cid}
        if self.is_futures and reduce_only:
            params["reduceOnly"] = True
        order = await self.exchange.create_order(market["symbol"], "market", side, amount, None, params)
        try:
            return await self.fill_of(symbol, str(order["id"]))
        except ccxt.BaseError:
            filled = float(order.get("filled") or 0.0)
            average = order.get("average")
            return Fill(
                order_id=str(order["id"]),
                status=str(order.get("status") or ""),
                filled=filled,
                average=float(average) if average is not None else None,
                timestamp_ms=int(order.get("timestamp") or self.exchange.milliseconds()),
            )

    async def place_protection(
        self, symbol: str, direction: str, amount: float, stop_loss: float, take_profit: float, tag: str
    ) -> dict[str, Any]:
        if self.is_futures:
            return await self._place_futures_protection(symbol, direction, stop_loss, take_profit, tag)
        return await self._place_spot_oco(symbol, amount, stop_loss, take_profit, tag)

    async def _place_spot_oco(
        self, symbol: str, amount: float, stop_loss: float, take_profit: float, tag: str
    ) -> dict[str, Any]:
        market = self.market(symbol)
        order_types = set((market.get("info") or {}).get("orderTypes") or [])
        params: dict[str, Any] = {
            "symbol": market["id"],
            "side": "SELL",
            "quantity": self.exchange.amount_to_precision(market["symbol"], amount),
            "aboveType": "LIMIT_MAKER",
            "abovePrice": self.price(symbol, take_profit),
            "aboveClientOrderId": client_id(tag, "tp"),
            "belowClientOrderId": client_id(tag, "sl"),
            "listClientOrderId": client_id(tag, "oco"),
            "newOrderRespType": "FULL",
        }
        if "STOP_LOSS" in order_types:
            params["belowType"] = "STOP_LOSS"
            params["belowStopPrice"] = self.price(symbol, stop_loss)
        else:
            limit = stop_loss * (1 - self.settings.stop_limit_slippage_pct / 100.0)
            params["belowType"] = "STOP_LOSS_LIMIT"
            params["belowStopPrice"] = self.price(symbol, stop_loss)
            params["belowPrice"] = self.price(symbol, limit)
            params["belowTimeInForce"] = "GTC"
        response = await self.exchange.privatePostOrderListOco(params)
        sl_id = tp_id = None
        for report in response.get("orderReports") or []:
            kind = str(report.get("type") or "")
            if kind.startswith("STOP_LOSS"):
                sl_id = str(report["orderId"])
            elif kind in {"LIMIT_MAKER", "TAKE_PROFIT", "TAKE_PROFIT_LIMIT"}:
                tp_id = str(report["orderId"])
        if not sl_id or not tp_id:
            raise RuntimeError(f"OCO response without both legs: {response}")
        return {
            "kind": "spot_oco",
            "list_id": str(response.get("orderListId")),
            "sl_order_id": sl_id,
            "tp_order_id": tp_id,
            "stop_loss": float(params["belowStopPrice"]),
            "take_profit": float(params["abovePrice"]),
            "amount": float(params["quantity"]),
        }

    async def _place_futures_protection(
        self, symbol: str, direction: str, stop_loss: float, take_profit: float, tag: str
    ) -> dict[str, Any]:
        market = self.market(symbol)
        close_side = "SELL" if direction == "LONG" else "BUY"
        base = {
            "algoType": "CONDITIONAL",
            "symbol": market["id"],
            "side": close_side,
            "closePosition": "true",
            "workingType": "MARK_PRICE",
            "priceProtect": "true",
        }
        sl = await self.exchange.fapiPrivatePostAlgoOrder(
            {**base, "type": "STOP_MARKET", "triggerPrice": self.price(symbol, stop_loss), "clientAlgoId": client_id(tag, "sl")}
        )
        try:
            tp = await self.exchange.fapiPrivatePostAlgoOrder(
                {**base, "type": "TAKE_PROFIT_MARKET", "triggerPrice": self.price(symbol, take_profit), "clientAlgoId": client_id(tag, "tp")}
            )
        except ccxt.BaseError:
            await self.exchange.fapiPrivateDeleteAlgoOrder({"algoId": sl["algoId"]})
            raise
        return {
            "kind": "futures_algo",
            "sl_order_id": str(sl["algoId"]),
            "tp_order_id": str(tp["algoId"]),
            "stop_loss": float(self.price(symbol, stop_loss)),
            "take_profit": float(self.price(symbol, take_profit)),
        }

    async def cancel_protection(self, symbol: str, protection: dict[str, Any] | None) -> None:
        if not protection:
            return
        market = self.market(symbol)
        if protection.get("kind") == "spot_oco":
            try:
                await self.exchange.privateDeleteOrderList({"symbol": market["id"], "orderListId": protection["list_id"]})
            except ccxt.OrderNotFound:
                pass
            except ccxt.ExchangeError as exc:
                if "-2011" not in str(exc) and "Unknown order" not in str(exc):
                    raise
            return
        for key in ("sl_order_id", "tp_order_id"):
            algo_id = protection.get(key)
            if not algo_id:
                continue
            try:
                await self.exchange.fapiPrivateDeleteAlgoOrder({"algoId": algo_id})
            except ccxt.ExchangeError as exc:
                if "-2011" not in str(exc) and "not exist" not in str(exc).lower() and "-4" not in str(exc):
                    raise

    async def protection_state(self, symbol: str, protection: dict[str, Any]) -> ProtectionState:
        if protection.get("kind") == "spot_oco":
            return await self._spot_protection_state(symbol, protection)
        return await self._futures_protection_state(symbol, protection)

    async def _spot_protection_state(self, symbol: str, protection: dict[str, Any]) -> ProtectionState:
        legs = {"stop_loss": protection["sl_order_id"], "take_profit": protection["tp_order_id"]}
        statuses: dict[str, Fill] = {}
        for leg, order_id in legs.items():
            statuses[leg] = await self.fill_of(symbol, order_id)
        for leg, fill in statuses.items():
            if fill.filled > 0 and fill.status == "closed":
                return ProtectionState("filled", fill, leg)
        for leg, fill in statuses.items():
            if fill.filled > 0:
                return ProtectionState("partial", fill, leg, f"{leg} partially filled")
        if all(f.status in OPEN_STATES for f in statuses.values()):
            return ProtectionState("active")
        return ProtectionState("missing", detail=", ".join(f"{k}={v.status}" for k, v in statuses.items()))

    async def _futures_protection_state(self, symbol: str, protection: dict[str, Any]) -> ProtectionState:
        states: dict[str, dict[str, Any]] = {}
        for leg, key in (("stop_loss", "sl_order_id"), ("take_profit", "tp_order_id")):
            states[leg] = await self.exchange.fapiPrivateGetAlgoOrder({"algoId": protection[key]})
        for leg, info in states.items():
            actual = str(info.get("actualOrderId") or "")
            if actual:
                fill = await self.fill_of(symbol, actual)
                if fill.filled > 0 and fill.status == "closed":
                    return ProtectionState("filled", fill, leg)
                if fill.filled > 0:
                    return ProtectionState("partial", fill, leg, f"{leg} partially filled")
                return ProtectionState("triggering", None, leg)
        if all(str(i.get("algoStatus") or "").upper() == "NEW" for i in states.values()):
            return ProtectionState("active")
        return ProtectionState(
            "missing", detail=", ".join(f"{k}={i.get('algoStatus')}" for k, i in states.items())
        )
