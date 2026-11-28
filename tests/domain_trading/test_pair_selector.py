from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

from src.trading.pair_scanner import PairScore
from src.trading.pair_selector import PairSelector


def _ranked() -> list[PairScore]:
    return [
        PairScore("SOL/USDT", 64, 27, 0.42, 1.3, 0.7, 75.0, features={"rsi": 61.0, "change_mid_pct": 1.2}),
        PairScore("XRP/USDT", 57, 24, 0.43, 0.6, 1.0, 0.98, features={"rsi": 40.0}),
        PairScore("DOGE/USDT", 39, 16, 0.38, 0.4, 0.5, 0.059, features={}),
    ]


def _selector(reply: str | Exception) -> PairSelector:
    send = AsyncMock(side_effect=reply) if isinstance(reply, Exception) else AsyncMock(return_value=reply)
    return PairSelector(SimpleNamespace(send_prompt=send), logging.getLogger("test"), SimpleNamespace(TIMEFRAME="15m"))


async def test_screener_annotates_every_pair_and_keeps_quality_picks() -> None:
    reply = "thinking...\n```json\n" + json.dumps({
        "pairs": [
            {"symbol": "SOL/USDT", "bias": "LONG", "setup_quality": 78, "reason": "trend + volume"},
            {"symbol": "XRP/USDT", "bias": "SHORT", "setup_quality": 52, "reason": "weak"},
            {"symbol": "DOGE/USDT", "bias": "NONE", "setup_quality": 20, "reason": "flat"},
        ],
        "deep_analyze": ["SOL/USDT", "XRP/USDT", "DOGE/USDT"],
    }) + "\n```"
    ranked = _ranked()
    selection = await _selector(reply).select(ranked, 2, 60, 0.8, 0.6)
    assert selection.used_ai and selection.picks == ["SOL/USDT"]
    assert ranked[0].ai_pick and ranked[0].ai_bias == "LONG" and ranked[0].ai_quality == 78
    assert ranked[1].ai_bias == "SHORT" and not ranked[1].ai_pick
    assert ranked[2].ai_reason == "flat"


async def test_screener_may_skip_every_pair() -> None:
    reply = json.dumps({"pairs": [{"symbol": "SOL/USDT", "bias": "NONE", "setup_quality": 30}], "deep_analyze": []})
    selection = await _selector(reply).select(_ranked(), 2, 60, 0.8, 0.6)
    assert selection.used_ai and selection.picks == []


async def test_unusable_reply_falls_back_to_score_order() -> None:
    selection = await _selector("I think SOL looks good").select(_ranked(), 2, 60, 0.8, 0.6)
    assert not selection.used_ai and selection.picks == ["SOL/USDT", "XRP/USDT"]


async def test_provider_failure_falls_back_to_score_order() -> None:
    selection = await _selector(RuntimeError("down")).select(_ranked(), 1, 60, 0.8, 0.6)
    assert not selection.used_ai and selection.picks == ["SOL/USDT"]


def test_prompt_table_lists_every_pair() -> None:
    table = PairSelector._table(_ranked())
    assert table.count("\n") == 2 and "SOL/USDT" in table and "n/a" in table


async def test_aggressive_prompt_does_not_reject_pairs_for_high_atr() -> None:
    selector = _selector(json.dumps({"pairs": [], "deep_analyze": []}))
    await selector.select(_ranked(), 2, 50, 0.8, 0.6, volatility_sizing=True)
    system = selector.model_manager.send_prompt.call_args.kwargs["system_message"]
    assert "NOT a reason to reject" in system and "hit by noise" not in system
    fixed = _selector(json.dumps({"pairs": [], "deep_analyze": []}))
    await fixed.select(_ranked(), 2, 50, 0.8, 0.6)
    assert "hit by noise" in fixed.model_manager.send_prompt.call_args.kwargs["system_message"]


def test_daily_label_needs_a_real_trend_and_agreeing_price() -> None:
    from src.trading.pair_scanner import PairScanner

    assert PairScanner._daily_label(30.0, 10.0, 35.0, -4.0) == "bearish"
    assert PairScanner._daily_label(30.0, 35.0, 10.0, 4.0) == "bullish"
    assert PairScanner._daily_label(15.0, 10.0, 35.0, -4.0) == "neutral"
    assert PairScanner._daily_label(30.0, 10.0, 35.0, 2.0) == "neutral"
    assert PairScanner._daily_label(None, 10.0, 35.0, -4.0) == "neutral"


async def test_trend_alignment_rule_and_daily_columns_reach_the_screener() -> None:
    ranked = _ranked()
    ranked[0].daily_trend = "bearish"
    ranked[0].features.update(daily_adx=31.0, daily_plus_di=10.0, daily_minus_di=33.0,
                              daily_vs_sma20_pct=-6.5, daily_change_7d_pct=-14.2)
    aligned = _selector(json.dumps({"pairs": [], "deep_analyze": []}))
    await aligned.select(ranked, 2, 50, 0.8, 0.6, volatility_sizing=True, trend_aligned=True)
    call = aligned.model_manager.send_prompt.call_args
    assert "Trend alignment is mandatory" in call.kwargs["system_message"]
    assert "BEARISH | 31.0 | 10.0 | 33.0 | -6.50 | -14.20" in call.args[0]
    plain = _selector(json.dumps({"pairs": [], "deep_analyze": []}))
    await plain.select(ranked, 2, 50, 0.8, 0.6)
    assert "Trend alignment is mandatory" not in plain.model_manager.send_prompt.call_args.kwargs["system_message"]
