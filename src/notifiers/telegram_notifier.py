import asyncio
import io
import math
from typing import TYPE_CHECKING, Any

import aiohttp

from src.trading.lifecycle import (
    VERIFICATION_EXCHANGE_VERIFIED,
    VERIFICATION_EXECUTOR_REPORTED,
    VERIFICATION_UNVERIFIED,
)
from src.utils.time_utils import utc_stamp

from .base_notifier import format_commission
from .console_notifier import ConsoleNotifier

if TYPE_CHECKING:
    from src.config.loader import Config
    from src.parsing.unified_parser import UnifiedParser
    from src.utils.format_utils import FormatUtils


PRICE_SIGNIFICANT_DIGITS = 5


class TelegramNotifier(ConsoleNotifier):
    API_ROOT = "https://api.telegram.org"
    MAX_MESSAGE_LENGTH = 4096
    REQUEST_TIMEOUT_SECONDS = 15

    def __init__(
        self,
        logger,
        config: "Config",
        unified_parser: "UnifiedParser",
        formatter: "FormatUtils",
        session: aiohttp.ClientSession,
        bot_token: str,
        chat_id: str,
    ) -> None:
        super().__init__(logger, config, unified_parser, formatter)
        self.session = session
        self.chat_id = chat_id
        self.method_root = f"{self.API_ROOT}/bot{bot_token}"

    @staticmethod
    def price(value: float | None) -> str:
        if value is None or not math.isfinite(value):
            return "n/a"
        magnitude = abs(value)
        if magnitude == 0 or magnitude >= 1000:
            return f"${value:,.2f}"
        decimals = max(2, PRICE_SIGNIFICANT_DIGITS - 1 - math.floor(math.log10(magnitude)))
        return f"${value:,.{decimals}f}"

    async def start(self) -> None:
        self.logger.info("TelegramNotifier: mirroring position events to Telegram chat %s", self.chat_id)

    async def call(self, method: str, payload: dict[str, Any], request_timeout: float | None = None) -> dict | None:
        try:
            timeout = aiohttp.ClientTimeout(total=request_timeout or self.REQUEST_TIMEOUT_SECONDS)
            async with self.session.post(f"{self.method_root}/{method}", json=payload, timeout=timeout) as response:
                if response.status != 200:
                    body = (await response.text())[:200]
                    self.logger.warning("Telegram %s rejected: HTTP %s %s", method, response.status, body)
                    return None
                return await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            self.logger.warning("Telegram %s failed: %s", method, type(error).__name__)
            return None

    async def push(self, text: str) -> None:
        await self.call(
            "sendMessage",
            {
                "chat_id": self.chat_id,
                "text": text[: self.MAX_MESSAGE_LENGTH],
                "disable_web_page_preview": True,
            },
        )

    async def send_message(
        self,
        message: str,
        channel_id: int | None = None,
        expire_after: int | None = None,
    ) -> None:
        await super().send_message(message, channel_id, expire_after)
        await self.push(message)

    async def send_analysis_notification(
        self,
        result: dict,
        symbol: str,
        timeframe: str,
        channel_id: int | None = None,
        chart_image: io.BytesIO | None = None,
        execution_note: str | None = None,
    ) -> None:
        await super().send_analysis_notification(
            result, symbol, timeframe, channel_id, chart_image, execution_note
        )
        analysis = result.get("analysis")
        if not analysis:
            return
        fields = self.extract_analysis_fields(analysis)
        lines = [f"ANALYSIS {symbol} ({timeframe}): {fields['signal']} ({fields['confidence']}%)"]
        for label, key in (("Entry", "entry_price"), ("SL", "stop_loss"), ("TP", "take_profit")):
            if fields[key]:
                lines.append(f"{label}: {self.price(fields[key])}")
        if fields["risk_reward_ratio"]:
            lines.append(f"R:R: {fields['risk_reward_ratio']:.2f}")
        if execution_note:
            lines.append(f"NOT EXECUTED: {execution_note}")
        await self.push("\n".join(lines))

    async def send_position_status(
        self,
        position: Any,
        current_price: float,
        channel_id: int | None = None,
        *,
        verification: str = VERIFICATION_UNVERIFIED,
        verified_at: Any = None,
        verification_detail: str | None = None,
    ) -> None:
        await super().send_position_status(
            position,
            current_price,
            channel_id,
            verification=verification,
            verified_at=verified_at,
            verification_detail=verification_detail,
        )
        pnl_pct, pnl_quote = self.calculate_position_pnl(position, current_price)
        stop_distance, target_distance = self.calculate_stop_target_distances(position, current_price)
        _, emoji = self.get_pnl_styling(pnl_pct)
        if verification == VERIFICATION_EXCHANGE_VERIFIED:
            state = f"exchange-verified ({verified_at or 'unknown'})"
        elif verification == VERIFICATION_EXECUTOR_REPORTED:
            state = "executor-reported, NOT exchange-verified"
        else:
            state = f"UNVERIFIED: {verification_detail or 'no exchange verification yet'}"
        lines = [
            f"{emoji} OPEN {position.direction} {position.symbol}",
            f"State: {state}",
            f"Entry: {self.price(position.entry_price)} | Now: {self.price(current_price)}",
            f"Qty: {self.formatter.fmt(position.size)}",
        ]
        if position.quote_amount > 0:
            lines.append(f"Invested: ${position.quote_amount:,.2f}")
        lines += [
            f"Unrealized P&L: {pnl_pct:+.2f}% (${pnl_quote:+,.2f} {self.config.QUOTE_CURRENCY})",
            f"SL: {self.price(position.stop_loss)} ({stop_distance:+.2f}%)",
            f"TP: {self.price(position.take_profit)} ({target_distance:+.2f}%)",
            f"Confidence: {position.confidence} | Size: {position.size_pct * 100:.2f}%",
            f"Entry fee: {format_commission(position.entry_fee)}",
            f"Held: {self.calculate_time_held(position.entry_time):.1f}h since {utc_stamp(position.entry_time)}",
        ]
        await self.push("\n".join(lines))

    async def send_performance_stats(
        self,
        trade_history: list[dict[str, Any]],
        symbol: str,
        channel_id: int | None = None,
    ) -> None:
        await super().send_performance_stats(trade_history, symbol, channel_id)
        stats = self.calculate_performance_stats(trade_history)
        if not stats:
            return
        lines = [
            f"PERFORMANCE {symbol}",
            f"Closed trades: {stats['closed_trades']}",
            f"Total P&L: ${stats['total_pnl_quote']:+,.2f} ({stats['total_pnl_pct']:+.2f}%)",
            f"Win rate: {stats['win_rate']:.1f}% ({stats['winning_trades']}/{stats['closed_trades']})",
            f"Net P&L: ${stats['net_pnl']:+,.2f}",
        ]
        last = stats.get("last_closed_trade")
        if last:
            lines.append(
                f"Last: {last['outcome']} ${last['pnl_quote']:+,.2f} ({last['pnl_pct']:+.2f}%)"
                + (f" - {last['close_reason']}" if last.get("close_reason") else "")
            )
        await self.push("\n".join(lines))
