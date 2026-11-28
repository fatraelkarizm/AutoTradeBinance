import asyncio
from typing import Any

import aiohttp

from src.trading.bot_control import BotControl
from src.trading.trading_mode import MODE_AGGRESSIVE, MODE_NORMAL, TradingMode

from .telegram_notifier import TelegramNotifier

ACTION_PLAY = "play"
ACTION_STOP = "stop"
ACTION_BALANCE = "balance"
ACTION_NORMAL = "mode_normal"
ACTION_AGGRESSIVE = "mode_aggressive"
ACTIONS = (ACTION_PLAY, ACTION_STOP, ACTION_BALANCE, ACTION_NORMAL, ACTION_AGGRESSIVE)
ACTION_TOASTS = {
    ACTION_PLAY: "Bot running",
    ACTION_STOP: "Bot paused: no new entries",
    ACTION_BALANCE: "Fetching balance...",
    ACTION_NORMAL: "Mode: Normal",
    ACTION_AGGRESSIVE: "Mode: Aggressive",
}


class TelegramController:
    POLL_SECONDS = 25
    RETRY_SECONDS = 5
    ACTIVITY_TIMEOUT_SECONDS = 20

    def __init__(
        self,
        logger,
        notifier: TelegramNotifier,
        trading_mode: TradingMode,
        bot_control: BotControl,
        activity_url: str,
        quote_currency: str,
    ) -> None:
        self.logger = logger
        self.notifier = notifier
        self.trading_mode = trading_mode
        self.bot_control = bot_control
        self.activity_url = activity_url
        self.quote_currency = quote_currency
        self.chat_id = str(notifier.chat_id)
        self._offset = 0

    async def run(self) -> None:
        await self.send_menu()
        while True:
            reply = await self.notifier.call(
                "getUpdates",
                {
                    "offset": self._offset,
                    "timeout": self.POLL_SECONDS,
                    "allowed_updates": ["message", "callback_query"],
                },
                request_timeout=self.POLL_SECONDS + 10,
            )
            if reply is None or not reply.get("ok"):
                await asyncio.sleep(self.RETRY_SECONDS)
                continue
            for update in reply.get("result", []):
                self._offset = update["update_id"] + 1
                try:
                    await self.dispatch(update)
                except Exception:
                    self.logger.exception("Telegram control: update %s failed, the menu keeps polling", update.get("update_id"))

    async def dispatch(self, update: dict[str, Any]) -> None:
        callback = update.get("callback_query")
        if callback is not None:
            if self.authorised(callback.get("message", {}).get("chat")):
                await self.handle_action(callback)
            else:
                self.logger.warning("Telegram control: callback from an unauthorised chat ignored")
            return
        message = update.get("message")
        if message is None:
            return
        if not self.authorised(message.get("chat")):
            self.logger.warning("Telegram control: message from an unauthorised chat ignored")
            return
        text = str(message.get("text", "")).strip().lower()
        if text.startswith(("/start", "/menu", "/status", "/balance")):
            await self.send_menu()

    def authorised(self, chat: dict[str, Any] | None) -> bool:
        return chat is not None and str(chat.get("id")) == self.chat_id

    async def handle_action(self, callback: dict[str, Any]) -> None:
        action = str(callback.get("data", ""))
        await self.notifier.call(
            "answerCallbackQuery",
            {"callback_query_id": callback["id"], "text": ACTION_TOASTS.get(action, "Unknown button")},
        )
        if action not in ACTIONS:
            return
        if action == ACTION_PLAY:
            self.bot_control.set_paused(False)
        elif action == ACTION_STOP:
            self.bot_control.set_paused(True)
        elif action == ACTION_NORMAL:
            self.trading_mode.set_mode(MODE_NORMAL)
        elif action == ACTION_AGGRESSIVE:
            self.trading_mode.set_mode(MODE_AGGRESSIVE)
        if action == ACTION_BALANCE:
            await self.send_menu(await self.balance_report())
            return
        message = callback.get("message") or {}
        if "message_id" in message:
            await self.edit_menu(message["message_id"], None)
        else:
            await self.send_menu()

    def header(self) -> str:
        state = "⏸ PAUSED (no new entries)" if self.bot_control.paused else "▶️ RUNNING"
        mode = "⚡ AGGRESSIVE" if self.trading_mode.mode == MODE_AGGRESSIVE else "🟢 NORMAL"
        return f"🤖 LLM Trader\nBot: {state}\nMode: {mode}"

    def keyboard(self) -> dict[str, Any]:
        aggressive = self.trading_mode.mode == MODE_AGGRESSIVE
        return {
            "inline_keyboard": [
                [
                    {"text": "▶️ Play", "callback_data": ACTION_PLAY},
                    {"text": "⏸ Stop", "callback_data": ACTION_STOP},
                ],
                [{"text": "💰 Balance", "callback_data": ACTION_BALANCE}],
                [
                    {"text": ("✅ " if not aggressive else "") + "Normal", "callback_data": ACTION_NORMAL},
                    {"text": ("✅ " if aggressive else "") + "Aggressive", "callback_data": ACTION_AGGRESSIVE},
                ],
            ]
        }

    async def send_menu(self, body: str | None = None) -> None:
        text = self.header() if body is None else f"{self.header()}\n\n{body}"
        await self.notifier.call(
            "sendMessage",
            {"chat_id": self.chat_id, "text": text[: self.notifier.MAX_MESSAGE_LENGTH], "reply_markup": self.keyboard()},
        )

    async def edit_menu(self, message_id: int, body: str | None) -> None:
        text = self.header() if body is None else f"{self.header()}\n\n{body}"
        await self.notifier.call(
            "editMessageText",
            {
                "chat_id": self.chat_id,
                "message_id": message_id,
                "text": text[: self.notifier.MAX_MESSAGE_LENGTH],
                "reply_markup": self.keyboard(),
            },
        )

    async def balance_report(self) -> str:
        try:
            timeout = aiohttp.ClientTimeout(total=self.ACTIVITY_TIMEOUT_SECONDS)
            async with self.notifier.session.get(self.activity_url, timeout=timeout) as response:
                if response.status != 200:
                    return f"Balance unavailable: executor answered HTTP {response.status}"
                activity = await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            return f"Balance unavailable: executor unreachable ({type(error).__name__})"
        except ValueError:
            return "Balance unavailable: executor answered with invalid JSON"
        if not isinstance(activity, dict):
            return "Balance unavailable: executor answered with an unexpected payload"
        return self.format_balance(activity)

    @staticmethod
    def number(value: Any) -> float | None:
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    @classmethod
    def money(cls, value: Any, signed: bool = False) -> str:
        amount = cls.number(value)
        if amount is None:
            return "n/a"
        return f"{amount:+,.2f}" if signed else f"{amount:,.2f}"

    def format_balance(self, activity: dict[str, Any]) -> str:
        summary = activity.get("summary") or {}
        settings = activity.get("settings") or {}
        positions = [row for row in activity.get("open") or [] if isinstance(row, dict)]
        balance = self.number(summary.get("balance"))
        margin_used = sum(self.number(row.get("margin")) or 0.0 for row in positions)
        quote = self.quote_currency
        lines = [f"💰 Account ({activity.get('mode', '?')} / {activity.get('market_type', '?')})"]
        if balance is None:
            lines.append("Balance: unavailable")
        else:
            lines += [
                f"Balance: {balance:,.2f} {quote}",
                f"In use (margin): {margin_used:,.2f} {quote}",
                f"Free: {balance - margin_used:,.2f} {quote}",
            ]
        lines += [
            f"Per trade: {settings.get('margin_per_trade', '?')} {quote} margin x{settings.get('leverage', '?')}",
            f"Take profit: ${settings.get('take_profit_usd', '?')} | Max loss: ${settings.get('max_loss_usd', '?')}",
            f"Trades today: {settings.get('trades_today', 0)}/{settings.get('max_trades_per_day', '?')}",
            (
                f"P&L today: {self.money(summary.get('today_pnl'), True)} | total: "
                f"{self.money(summary.get('total_pnl'), True)} {quote}"
            ),
        ]
        if summary.get("trades"):
            lines.append(f"Win rate: {summary.get('win_rate')}% ({summary.get('wins', 0)}/{summary['trades']})")
        if not positions:
            lines.append("Open positions: none")
        for row in positions:
            pnl_text = self.money(row.get("unrealized_pnl"), True)
            lines.append(
                f"📌 {row.get('symbol')} {row.get('side')} entry {row.get('entry_price')} "
                f"margin {row.get('margin')} uPnL {pnl_text} [{row.get('status')}]"
            )
        return "\n".join(lines)
