from unittest.mock import AsyncMock, MagicMock

import aiohttp

from src.notifiers import ConsoleNotifier, TelegramNotifier


def make_notifier(session):
    return TelegramNotifier(MagicMock(), MagicMock(), MagicMock(), MagicMock(), session, "123:abc", "42")


class FakeResponse:
    def __init__(self, status):
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def text(self):
        return "rejected"

    async def json(self):
        return {"ok": True}


async def test_send_message_posts_to_the_configured_chat():
    session = MagicMock()
    session.post = MagicMock(return_value=FakeResponse(200))
    notifier = make_notifier(session)

    await notifier.send_message("position opened")

    args, kwargs = session.post.call_args
    assert args[0] == "https://api.telegram.org/bot123:abc/sendMessage"
    assert kwargs["json"]["chat_id"] == "42"
    assert kwargs["json"]["text"] == "position opened"


async def test_a_transport_failure_never_reaches_the_trading_cycle():
    session = MagicMock()
    session.post = MagicMock(side_effect=aiohttp.ClientConnectionError())
    notifier = make_notifier(session)

    await notifier.send_message("position opened")

    notifier.logger.warning.assert_called_once()


async def test_a_rejected_request_is_logged_not_raised():
    session = MagicMock()
    session.post = MagicMock(return_value=FakeResponse(400))
    notifier = make_notifier(session)
    notifier.push = AsyncMock(wraps=notifier.push)

    await notifier.send_message("x")

    notifier.logger.warning.assert_called_once()


def test_the_telegram_notifier_is_a_console_notifier():
    assert issubclass(TelegramNotifier, ConsoleNotifier)


def test_low_priced_coins_keep_distinct_entry_stop_and_target_prices():
    prices = [TelegramNotifier.price(value) for value in (0.02027, 0.01945, 0.0216)]

    assert prices == ["$0.020270", "$0.019450", "$0.021600"]
    assert TelegramNotifier.price(97123.456) == "$97,123.46"
    assert TelegramNotifier.price(None) == "n/a"
