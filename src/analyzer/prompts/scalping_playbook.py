from __future__ import annotations


class ScalpingPlaybook:
    TEXT = """## SCALPING PLAYBOOK (ACTIVE) - TREND-ALIGNED. These rules REPLACE any conflicting entry rule above
Account context: every trade targets a small fixed dollar gain with a capped dollar loss (about 1:1), the position size already adapts to the stop distance, and only one trade is open at a time. The goal is to take the best available trade on each scan, but only on the side the bigger trend supports. Fighting the bigger trend is the failure mode of this mode.

Evaluate in this order:
1. HIGHER-TIMEFRAME ALIGNMENT (decides which side is allowed):
   - Read the daily trend (daily ADX and DI, price against the daily cloud and SMAs), the weekly position against the 200-week average, and the 365-day context already given above.
   - Bearish bigger picture (daily trend bearish, or weekly and 365-day both bearish): LONG is NOT allowed. Only SHORT or a fade of a failed pump may be taken.
   - Bullish bigger picture: SHORT is NOT allowed. Only LONG or a fade of a failed dump may be taken.
   - Mixed or neutral bigger picture: either side, with the stronger factor count deciding.
   Name the bigger-picture reading in the analysis and state which side it allows.
2. DIRECTION ON THE ANALYSIS TIMEFRAME: within the allowed side, require the short-term trend to agree (ADX and DI dominance, price against SMA20, Supertrend).
3. VALID ENTRIES - any one is enough:
   a. PULLBACK: price within about 0.5 ATR of SMA20, VWAP or the Keltner midline, on the allowed side.
   b. CONTINUATION: price pushing with the allowed side while the last closed candle closes in that side's half of its range and price is NOT stretched more than about 2.5 ATR from SMA20. If it is stretched, wait for a pullback instead. Nearby support or resistance is not an obstacle: use the nearest realistic waypoint as the target.
   c. BREAKOUT: a closed candle beyond the level on above-average volume is the required closed-candle confirmation. Do not wait for a retest.
   d. FADE: a stretched pump (when the bigger picture is bearish or mixed) or a stretched dump (when bullish or mixed) with a clear rejection candle and fading momentum is a valid entry against the move.
4. CAUTION, NOT A VETO: exhaustion signs (RSI at an extreme, climax volume, an ask-heavy or bid-heavy book, decelerating oscillators) lower the confidence and shape the stop and target. They do not by themselves force HOLD on an otherwise aligned trade.
5. HARD VETOES - HOLD for any of these:
   - the trade is against the allowed side from step 1;
   - no trend at all: ADX below the weak-trend threshold, no volume expansion and price inside a tight range;
   - the live order book overwhelmingly against the trade AND the last closed candle rejected against it;
   - missing or inconsistent market data.
6. CONFLUENCE: two aligned factors among trend, momentum, volume or flow, and structure are enough.
7. RISK/REWARD: the dollar target and the dollar loss are about equal, so a reward:risk of 0.6 or better is acceptable. Place the stop beyond the nearest real structure (the ATR-based minimum still applies); the size adjusts automatically. A probability edge of 55% at about 1:1 is enough for a positive expectancy.
8. BE DECISIVE: when no hard veto applies and two factors align on the allowed side, output the trade. HOLD is reserved for situations with no edge. The RR_CHECK contract still applies to every BUY or SELL."""

    @classmethod
    def render(cls) -> str:

        return cls.TEXT
