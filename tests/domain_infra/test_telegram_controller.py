from unittest.mock import AsyncMock, MagicMock

from src.notifiers import TelegramController
from src.trading.bot_control import BotControl
from src.trading.trading_mode import MODE_AGGRESSIVE, MODE_NORMAL


class FakeMode:
    def __init__(self):
        self.mode = MODE_NORMAL

    def set_mode(self, mode):
        self.mode = mode
        return True


def make_controller(tmp_path):
    notifier = MagicMock()
    notifier.chat_id = "42"
    notifier.MAX_MESSAGE_LENGTH = 4096
    notifier.call = AsyncMock(return_value={"ok": True})
    control = BotControl(tmp_path / "control.json", MagicMock())
    mode = FakeMode()
    controller = TelegramController(MagicMock(), notifier, mode, control, "http://x/activity", "USDT")
    return controller, notifier, control, mode


def callback(chat_id, data):
    return {
        "update_id": 1,
        "callback_query": {"id": "cb", "data": data, "message": {"message_id": 7, "chat": {"id": chat_id}}},
    }


async def test_stop_and_play_toggle_the_pause_flag(tmp_path):
    controller, _, control, _ = make_controller(tmp_path)

    await controller.dispatch(callback(42, "stop"))
    assert control.paused is True

    await controller.dispatch(callback(42, "play"))
    assert control.paused is False


async def test_a_stranger_cannot_control_the_bot(tmp_path):
    controller, notifier, control, mode = make_controller(tmp_path)

    await controller.dispatch(callback(999, "stop"))
    await controller.dispatch(callback(999, "mode_aggressive"))

    assert control.paused is False
    assert mode.mode == MODE_NORMAL
    notifier.call.assert_not_called()


async def test_mode_buttons_switch_the_trading_mode(tmp_path):
    controller, _, _, mode = make_controller(tmp_path)

    await controller.dispatch(callback(42, "mode_aggressive"))

    assert mode.mode == MODE_AGGRESSIVE


async def test_an_unknown_action_changes_nothing(tmp_path):
    controller, _, control, mode = make_controller(tmp_path)

    await controller.dispatch(callback(42, "format_disk"))

    assert control.paused is False
    assert mode.mode == MODE_NORMAL


def test_balance_report_shows_balance_margin_and_free(tmp_path):
    controller, *_ = make_controller(tmp_path)
    activity = {
        "mode": "live",
        "market_type": "futures",
        "settings": {"margin_per_trade": 5, "leverage": 10, "trades_today": 1, "max_trades_per_day": 8},
        "summary": {"balance": 100.0, "today_pnl": 1.5, "total_pnl": 3.0, "trades": 2, "wins": 1, "win_rate": 50.0},
        "open": [{"symbol": "BTC/USDT", "side": "LONG", "entry_price": 1, "margin": 5.0, "unrealized_pnl": 0.2,
                  "status": "RUNNING"}],
    }

    text = controller.format_balance(activity)

    assert "Balance: 100.00 USDT" in text
    assert "In use (margin): 5.00 USDT" in text
    assert "Free: 95.00 USDT" in text
    assert "BTC/USDT LONG" in text


def test_the_pause_flag_survives_a_restart(tmp_path):
    first = BotControl(tmp_path / "control.json", MagicMock())
    first.set_paused(True)

    second = BotControl(tmp_path / "control.json", MagicMock())

    assert second.paused is True


def test_listeners_fire_only_on_a_real_change(tmp_path):
    control = BotControl(tmp_path / "control.json", MagicMock())
    seen = []
    control.subscribe(seen.append)

    control.set_paused(False)
    control.set_paused(True)
    control.set_paused(True)

    assert seen == [True]


async def test_balance_button_posts_a_new_message_instead_of_editing_a_buried_one(tmp_path):
    controller, notifier, *_ = make_controller(tmp_path)
    controller.balance_report = AsyncMock(return_value="Balance: 1.00 USDT")

    await controller.dispatch(callback(42, "balance"))

    methods = [call.args[0] for call in notifier.call.await_args_list]
    assert methods == ["answerCallbackQuery", "sendMessage"]
    assert "Balance: 1.00 USDT" in notifier.call.await_args_list[1].args[1]["text"]


async def test_a_failing_update_does_not_kill_the_button_loop(tmp_path):
    controller, notifier, control, _ = make_controller(tmp_path)
    updates = [
        {"ok": True, "result": [{"update_id": 1, "callback_query": "broken"}, callback(42, "stop")]},
    ]

    async def fake_call(method, payload, request_timeout=None):
        if method == "getUpdates":
            if not updates:
                raise RuntimeError("stop polling")
            return updates.pop(0)
        return {"ok": True}

    notifier.call = AsyncMock(side_effect=fake_call)

    try:
        await controller.run()
    except RuntimeError:
        pass

    assert control.paused is True
    controller.logger.exception.assert_called_once()


def test_balance_report_tolerates_missing_and_null_numbers(tmp_path):
    controller, *_ = make_controller(tmp_path)
    activity = {
        "summary": {"balance": None, "today_pnl": None, "total_pnl": "x", "trades": 3, "win_rate": 33.3},
        "settings": None,
        "open": [{"symbol": "PIPPIN/USDT:USDT", "side": "LONG", "margin": None, "unrealized_pnl": None}],
    }

    text = controller.format_balance(activity)

    assert "Balance: unavailable" in text
    assert "P&L today: n/a | total: n/a USDT" in text
    assert "PIPPIN/USDT:USDT LONG" in text
