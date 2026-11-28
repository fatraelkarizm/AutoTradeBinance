from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import numpy as np

from src.analyzer.data_fetcher import DataFetcher
from src.indicators.momentum.momentum_indicators import rsi_numba
from src.indicators.overlap.overlap_indicators import sma_numba
from src.indicators.trend.trend_indicators import adx_numba
from src.indicators.volatility.volatility_indicators import atr_numba
from src.utils.timeframe_validator import TimeframeValidator

SCAN_CANDLES = 200
VOLUME_LOOKBACK = 20
MOMENTUM_LOOKBACK = 4
HOUR_MINUTES = 60
SHORT_HORIZON_HOURS = 1
MID_HORIZON_HOURS = 4
DAY_HOURS = 24
DAILY_CANDLES = 61
DAILY_MIN_CANDLES = 25
DAILY_ADX_TREND = 20.0


@dataclass(slots=True)
class PairScore:
    symbol: str
    score: float
    adx: float | None
    atr_pct: float | None
    volume_ratio: float | None
    momentum_pct: float | None
    price: float | None
    error: str | None = None
    features: dict[str, float | None] = field(default_factory=dict)
    ai_bias: str | None = None
    ai_quality: float | None = None
    ai_reason: str | None = None
    ai_pick: bool = False
    universe: str = "core"
    daily_trend: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "score": round(self.score, 2),
            "adx": PairScore._round(self.adx, 2),
            "atr_pct": PairScore._round(self.atr_pct, 3),
            "volume_ratio": PairScore._round(self.volume_ratio, 2),
            "momentum_pct": PairScore._round(self.momentum_pct, 3),
            "price": self.price,
            "error": self.error,
            "features": {key: PairScore._round(value, 4) for key, value in self.features.items()},
            "ai_bias": self.ai_bias,
            "ai_quality": self.ai_quality,
            "ai_reason": self.ai_reason,
            "ai_pick": self.ai_pick,
            "universe": self.universe,
            "daily_trend": self.daily_trend,
        }

    @staticmethod
    def _round(value: float | None, digits: int) -> float | None:
        return None if value is None or not math.isfinite(value) else round(value, digits)


class PairScanner:
    def __init__(self, exchange_manager: Any, logger: Any, timeframe: str) -> None:
        self.exchange_manager = exchange_manager
        self.logger = logger
        self.timeframe = timeframe
        minutes = TimeframeValidator.to_minutes(timeframe)
        self.bars_short = max(1, round(SHORT_HORIZON_HOURS * HOUR_MINUTES / minutes))
        self.bars_mid = max(1, round(MID_HORIZON_HOURS * HOUR_MINUTES / minutes))
        self.bars_day = max(2, round(DAY_HOURS * HOUR_MINUTES / minutes))
        self.last_scan: list[PairScore] = []
        self.last_scan_at: datetime | None = None
        self.last_selection: dict[str, Any] | None = None

    async def discover_gainers(self, min_pct: float, min_volume_usd: float, max_pairs: int,
                               exclude: list[str]) -> list[str]:
        exchange = await self.exchange_manager.get_futures_exchange()
        if exchange is None:
            return []
        try:
            tickers = await exchange.fetch_tickers()
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("Gainers discovery failed: %s", exc)
            return []
        skip = set(exclude)
        found: list[tuple[float, str]] = []
        for symbol, ticker in tickers.items():
            market = exchange.markets.get(symbol)
            if not market or not market.get("swap") or not market.get("linear") or not market.get("active"):
                continue
            info = market.get("info") or {}
            if market.get("quote") != "USDT" or info.get("underlyingType") != "COIN":
                continue
            if info.get("contractType") != "PERPETUAL" or symbol in skip:
                continue
            change = ticker.get("percentage")
            volume = ticker.get("quoteVolume") or 0.0
            if change is None or change < min_pct or volume < min_volume_usd:
                continue
            found.append((float(change), symbol))
        found.sort(reverse=True)
        gainers = [symbol for _, symbol in found[:max_pairs]]
        if gainers:
            self.logger.info("Top gainers: %s", ", ".join(f"{s} +{c:.1f}%" for c, s in found[:max_pairs]))
        return gainers

    async def rank(self, pairs: list[str], gainers: list[str] | None = None) -> list[PairScore]:
        universe = [*pairs, *(gainers or [])]
        scores = await asyncio.gather(*(self._score(pair) for pair in universe), return_exceptions=True)
        ranked: list[PairScore] = []
        gainer_set = set(gainers or [])
        for pair, result in zip(universe, scores, strict=True):
            if isinstance(result, BaseException):
                self.logger.warning("Pair scan failed for %s: %s", pair, result)
                ranked.append(PairScore(pair, -1.0, None, None, None, None, None, error=str(result)))
            else:
                ranked.append(result)
            ranked[-1].universe = "gainer" if pair in gainer_set else "core"
        ranked.sort(key=lambda item: item.score, reverse=True)
        self.last_scan = ranked
        self.last_scan_at = datetime.now(timezone.utc)
        self.last_selection = None
        self.logger.info(
            "Pair scan: %s",
            " | ".join(
                f"{item.symbol} {item.score:.1f} (ADX {self._fmt(item.adx)}, vol x{self._fmt(item.volume_ratio)}, "
                f"ATR {self._fmt(item.atr_pct)}%)"
                for item in ranked
            ),
        )
        return ranked

    def snapshot(self) -> dict[str, Any]:
        return {
            "scanned_at": self.last_scan_at.isoformat() if self.last_scan_at else None,
            "timeframe": self.timeframe,
            "selection": self.last_selection,
            "pairs": [item.to_dict() for item in self.last_scan],
        }

    async def _score(self, pair: str) -> PairScore:
        exchange, _ = await self.exchange_manager.find_symbol_exchange(pair)
        if exchange is None:
            return PairScore(pair, -1.0, None, None, None, None, None, error="not listed")
        candles = await exchange.fetch_ohlcv(pair, self.timeframe, limit=SCAN_CANDLES + 1)
        data = np.asarray(candles[:-1], dtype=np.float64)
        if data.ndim != 2 or len(data) < max(VOLUME_LOOKBACK, self.bars_mid) + 15:
            return PairScore(pair, -1.0, None, None, None, None, None, error="not enough candles")
        high, low, close, volume = data[:, 2], data[:, 3], data[:, 4], data[:, 5]
        adx_line, plus_di, minus_di = adx_numba(high, low, close, 14)
        adx = self._last_finite(adx_line)
        atr_pct = self._last_finite(atr_numba(high, low, close, 14, "rma", True))
        baseline = float(np.mean(volume[-VOLUME_LOOKBACK - 1:-1]))
        volume_ratio = float(volume[-1] / baseline) if baseline > 0 else None
        momentum = float(abs(close[-1] / close[-1 - MOMENTUM_LOOKBACK] - 1.0) * 100.0)
        last = float(close[-1])
        day_window = min(self.bars_day, len(close))
        day_high = float(np.max(high[-day_window:]))
        day_low = float(np.min(low[-day_window:]))
        sma20 = self._last_finite(sma_numba(close, 20))
        sma50 = self._last_finite(sma_numba(close, 50))
        features = {
            "change_short_pct": self._change(close, self.bars_short),
            "change_mid_pct": self._change(close, self.bars_mid),
            "change_day_pct": self._change(close, day_window - 1),
            "rsi": self._last_finite(rsi_numba(close, 14)),
            "plus_di": self._last_finite(plus_di),
            "minus_di": self._last_finite(minus_di),
            "vs_sma20_pct": (last / sma20 - 1.0) * 100.0 if sma20 else None,
            "vs_sma50_pct": (last / sma50 - 1.0) * 100.0 if sma50 else None,
            "day_range_position": (last - day_low) / (day_high - day_low) if day_high > day_low else None,
        }
        daily_trend = await self._daily_context(exchange, pair, features)
        score = self._combine(adx, atr_pct, volume_ratio, momentum)
        return PairScore(
            pair, score, adx, atr_pct, volume_ratio, momentum, last, features=features, daily_trend=daily_trend
        )

    async def _daily_context(self, exchange: Any, pair: str, features: dict[str, float | None]) -> str | None:
        for key in ("daily_adx", "daily_plus_di", "daily_minus_di", "daily_vs_sma20_pct", "daily_change_7d_pct"):
            features[key] = None
        try:
            candles = await exchange.fetch_ohlcv(pair, DataFetcher.TREND_TIMEFRAME, limit=DAILY_CANDLES)
        except Exception as exc:  # noqa: BLE001
            self.logger.debug("Daily context unavailable for %s: %s", pair, exc)
            return None
        data = np.asarray(candles, dtype=np.float64)
        if data.ndim != 2 or len(data) < DAILY_MIN_CANDLES:
            return None
        high, low, close = data[:, 2], data[:, 3], data[:, 4]
        adx_line, plus_di, minus_di = adx_numba(high, low, close, 14)
        adx = self._last_finite(adx_line)
        plus = self._last_finite(plus_di)
        minus = self._last_finite(minus_di)
        sma20 = self._last_finite(sma_numba(close, 20))
        vs_sma = (float(close[-1]) / sma20 - 1.0) * 100.0 if sma20 else None
        features["daily_adx"] = adx
        features["daily_plus_di"] = plus
        features["daily_minus_di"] = minus
        features["daily_vs_sma20_pct"] = vs_sma
        features["daily_change_7d_pct"] = self._change(close, 7)
        return self._daily_label(adx, plus, minus, vs_sma)

    @staticmethod
    def _daily_label(adx: float | None, plus: float | None, minus: float | None, vs_sma: float | None) -> str:
        if adx is None or plus is None or minus is None or vs_sma is None:
            return "neutral"
        if adx >= DAILY_ADX_TREND and minus > plus and vs_sma < 0:
            return "bearish"
        if adx >= DAILY_ADX_TREND and plus > minus and vs_sma > 0:
            return "bullish"
        return "neutral"

    @staticmethod
    def _change(close: np.ndarray, bars: int) -> float | None:
        if bars < 1 or len(close) <= bars or close[-1 - bars] <= 0:
            return None
        return float((close[-1] / close[-1 - bars] - 1.0) * 100.0)

    @staticmethod
    def _combine(adx: float | None, atr_pct: float | None, volume_ratio: float | None,
                 momentum: float | None) -> float:
        trend = min((adx or 0.0) / 40.0, 1.0) * 40.0
        participation = min((volume_ratio or 0.0) / 2.0, 1.0) * 25.0
        movement = min((atr_pct or 0.0) / 0.6, 1.0) * 20.0
        impulse = min((momentum or 0.0) / 1.5, 1.0) * 15.0
        return trend + participation + movement + impulse

    @staticmethod
    def _last_finite(values: np.ndarray) -> float | None:
        finite = values[np.isfinite(values)]
        return float(finite[-1]) if len(finite) else None

    @staticmethod
    def _fmt(value: float | None) -> str:
        return "-" if value is None or not math.isfinite(value) else f"{value:.2f}"
