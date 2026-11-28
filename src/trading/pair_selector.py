from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from src.trading.pair_scanner import PairScore

VALID_BIASES = frozenset({"LONG", "SHORT", "NONE"})
REASON_MAX_CHARS = 220
JSON_OBJECT = re.compile(r"\{.*\}", re.DOTALL)

SYSTEM_PROMPT = (
    "You are the screening desk of a crypto futures trading system. You see a compact snapshot of "
    "several USDT perpetual pairs at the close of the same candle and decide which ones deserve a full, "
    "expensive analysis (chart, news, memory) this candle. A full analysis may open ONE leveraged "
    "position with a fixed dollar take-profit (about {tp_pct:.2f}% price move) and a capped dollar "
    "stop (about {sl_pct:.2f}% price move), so prefer pairs where a directional move of that size is "
    "plausible soon: clear trend (ADX above ~20 with one dominant DI), expanding volume, enough ATR, "
    "and price not already stretched at the extreme of its day range against the trade. Rank honestly "
    "and compare the pairs against each other; skip everything if nothing has a clean setup. Reply "
    "with ONE JSON object and nothing else. Pairs tagged GAINER are perpetuals pumping over the last 24h "
    "(momentum scalping candidates). Judge them honestly: continuation needs expanding volume, a rising "
    "ADX and price still holding above SMA20 without a parabolic, vertical last stretch; a pump that is "
    "stalling, printing upper wicks or already extended far above SMA20 is more likely to reverse, so a "
    "SHORT bias on an exhausted pump is allowed but needs clear rejection evidence. {stop_rule}"
)

TREND_ALIGNED_RULE = (
    " Trend alignment is mandatory in this mode: the daily trend label decides which side a pair may be traded. "
    "A BEARISH daily label allows only a SHORT bias, or NONE; never LONG. A BULLISH daily label allows only a "
    "LONG bias, or NONE; never SHORT. A NEUTRAL label allows either side. A fade of a stretched pump is a SHORT "
    "and therefore needs a bearish or neutral daily label; a fade of a stretched dump is a LONG and needs a bullish "
    "or neutral one. Mention the daily label in the reason."
)

FIXED_STOP_RULE = (
    "If a pair's ATR% per candle is larger than the stop distance, the stop would be hit by noise: give "
    "it a low setup_quality."
)
RISK_STOP_RULE = (
    "Position size is volatility-adjusted in this mode: the stop is placed about one to two ATR away and "
    "the size shrinks so the dollar risk stays the same, so a high ATR% is NOT a reason to reject a pair. "
    "Reject instead on exhaustion (parabolic, far above SMA20, upper wicks), thin or fading volume, a weak "
    "or falling ADX, or a choppy range with no clean edge; reward a strong ADX with one dominant DI and "
    "expanding volume."
)

USER_TEMPLATE = """Candle: {timeframe}. Columns: pair, price, change over the last hour / 4 hours / 24 hours (%),
RSI14, ADX14, +DI, -DI, ATR% of price, last-candle volume vs 20-candle average (x), price vs SMA20 / SMA50 (%),
position inside the 24h range (0 = low, 1 = high), deterministic scan score (0-100), group
(CORE = watchlist pair, GAINER = 24h top gainer), daily trend label (bullish / bearish / neutral from the
daily ADX, DI and SMA20), daily ADX, daily +DI, daily -DI, price vs daily SMA20 (%), 7-day change (%).

{table}

Return exactly:
{{"pairs": [{{"symbol": "<pair>", "bias": "LONG|SHORT|NONE", "setup_quality": <0-100>, "reason": "<max 25 words>"}}],
 "deep_analyze": ["<pair>", ...]}}
Rules: one entry in "pairs" for EVERY pair above; "deep_analyze" lists at most {max_picks} pairs in priority order,
only pairs whose bias is LONG or SHORT and setup_quality >= {min_quality}; it may be empty."""


@dataclass(slots=True)
class PairSelection:
    picks: list[str]
    used_ai: bool
    summary: str


class PairSelector:
    def __init__(self, model_manager: Any, logger: Any, config: Any) -> None:
        self.model_manager = model_manager
        self.logger = logger
        self.config = config

    async def select(self, ranked: list[PairScore], max_picks: int, min_quality: float,
                     tp_pct: float, sl_pct: float, volatility_sizing: bool = False,
                     trend_aligned: bool = False) -> PairSelection:
        usable = [item for item in ranked if item.score >= 0]
        fallback = [item.symbol for item in usable[:max_picks]]
        if not usable:
            return PairSelection([], False, "no pair could be scanned")
        prompt = USER_TEMPLATE.format(
            timeframe=self.config.TIMEFRAME,
            table=self._table(usable),
            max_picks=max_picks,
            min_quality=int(min_quality),
        )
        system = SYSTEM_PROMPT.format(
            tp_pct=tp_pct, sl_pct=sl_pct, stop_rule=RISK_STOP_RULE if volatility_sizing else FIXED_STOP_RULE
        ) + (TREND_ALIGNED_RULE if trend_aligned else "")
        try:
            reply = await self.model_manager.send_prompt(prompt, system_message=system)
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("AI pair screener failed (%s) — falling back to the scan score order", exc)
            return PairSelection(fallback, False, f"screener unavailable: {type(exc).__name__}")
        parsed = self._parse(reply)
        if parsed is None:
            self.logger.warning("AI pair screener returned no usable JSON — falling back to the scan score order")
            return PairSelection(fallback, False, "screener reply unusable")
        by_symbol = {item.symbol: item for item in usable}
        for row in parsed.get("pairs") or []:
            if not isinstance(row, dict):
                continue
            item = by_symbol.get(str(row.get("symbol") or "").upper())
            if item is None:
                continue
            bias = str(row.get("bias") or "NONE").upper()
            item.ai_bias = bias if bias in VALID_BIASES else "NONE"
            item.ai_quality = self._quality(row.get("setup_quality"))
            item.ai_reason = str(row.get("reason") or "")[:REASON_MAX_CHARS]
        picks: list[str] = []
        for symbol in parsed.get("deep_analyze") or []:
            item = by_symbol.get(str(symbol).upper())
            if (item is None or item.symbol in picks or item.ai_bias not in {"LONG", "SHORT"}
                    or (item.ai_quality or 0) < min_quality):
                continue
            item.ai_pick = True
            picks.append(item.symbol)
            if len(picks) >= max_picks:
                break
        summary = (
            "AI picked " + ", ".join(f"{s} ({by_symbol[s].ai_bias} {by_symbol[s].ai_quality:.0f})" for s in picks)
            if picks else "AI found no setup worth a full analysis"
        )
        self.logger.info("AI pair screener: %s", summary)
        return PairSelection(picks, True, summary)

    @staticmethod
    def _table(items: list[PairScore]) -> str:
        lines = []
        for item in items:
            f = item.features
            cells = [
                item.symbol,
                PairSelector._num(item.price, 6),
                PairSelector._num(f.get("change_short_pct"), 2),
                PairSelector._num(f.get("change_mid_pct"), 2),
                PairSelector._num(f.get("change_day_pct"), 2),
                PairSelector._num(f.get("rsi"), 1),
                PairSelector._num(item.adx, 1),
                PairSelector._num(f.get("plus_di"), 1),
                PairSelector._num(f.get("minus_di"), 1),
                PairSelector._num(item.atr_pct, 3),
                PairSelector._num(item.volume_ratio, 2),
                PairSelector._num(f.get("vs_sma20_pct"), 2),
                PairSelector._num(f.get("vs_sma50_pct"), 2),
                PairSelector._num(f.get("day_range_position"), 2),
                f"{item.score:.0f}",
                item.universe.upper(),
                (item.daily_trend or "n/a").upper(),
                PairSelector._num(f.get("daily_adx"), 1),
                PairSelector._num(f.get("daily_plus_di"), 1),
                PairSelector._num(f.get("daily_minus_di"), 1),
                PairSelector._num(f.get("daily_vs_sma20_pct"), 2),
                PairSelector._num(f.get("daily_change_7d_pct"), 2),
            ]
            lines.append(" | ".join(cells))
        return "\n".join(lines)

    @staticmethod
    def _num(value: float | None, digits: int) -> str:
        return "n/a" if value is None else f"{value:.{digits}f}"

    @staticmethod
    def _quality(value: Any) -> float | None:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return max(0.0, min(100.0, number))

    @staticmethod
    def _parse(reply: Any) -> dict[str, Any] | None:
        text = str(reply or "")
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
        fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
        bare = JSON_OBJECT.search(text)
        candidate = fenced.group(1) if fenced else (bare.group(0) if bare else "")
        try:
            data = json.loads(candidate)
        except (json.JSONDecodeError, TypeError):
            return None
        return data if isinstance(data, dict) and isinstance(data.get("pairs"), list) else None
