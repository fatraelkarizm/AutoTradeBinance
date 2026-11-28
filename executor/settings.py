from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
VALID_MODES = ("testnet", "demo", "live")
VALID_MARKETS = ("spot", "futures")
LIVE_CONFIRM_PHRASE = "I_ACCEPT_REAL_MONEY_RISK"


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return default if value is None or value.strip() == "" else value.strip()


def _env_float(name: str, default: float) -> float:
    return float(_env(name, str(default)))


@dataclass(frozen=True)
class ExecutorSettings:
    api_key: str
    api_secret: str
    mode: str
    market_type: str
    host: str
    port: int
    verdict_path: Path
    exit_path: Path
    state_path: Path
    max_position_usdc: float
    max_quote_balance_fraction: float
    default_leverage: int
    margin_mode: str
    margin_per_trade_usdt: float
    take_profit_usd: float
    max_loss_usd: float
    taker_fee_pct: float
    max_trades_per_day: int
    max_open_positions: int
    max_stop_pct: float
    backstop_multiplier: float
    backstop_min_pct: float
    stop_limit_slippage_pct: float
    fill_divergence_max_pct: float
    reference_window_seconds: float
    monitor_interval_seconds: float

    @classmethod
    def load(cls) -> ExecutorSettings:
        load_dotenv(ROOT / "keys.env", override=False)
        mode = _env("BINANCE_MODE", "testnet").lower()
        market_type = _env("BINANCE_MARKET_TYPE", "spot").lower()
        if mode not in VALID_MODES:
            raise ValueError(f"BINANCE_MODE must be one of {VALID_MODES}, got {mode!r}")
        if market_type not in VALID_MARKETS:
            raise ValueError(f"BINANCE_MARKET_TYPE must be one of {VALID_MARKETS}, got {market_type!r}")
        if mode == "testnet" and market_type == "futures":
            raise ValueError("Binance retired the futures testnet; use BINANCE_MODE=demo for futures")
        if mode == "live" and _env("BINANCE_LIVE_CONFIRM", "") != LIVE_CONFIRM_PHRASE:
            raise ValueError(
                f"BINANCE_MODE=live trades REAL funds. Set BINANCE_LIVE_CONFIRM={LIVE_CONFIRM_PHRASE} to allow it"
            )
        api_key = _env("BINANCE_API_KEY", "")
        api_secret = _env("BINANCE_API_SECRET", "")
        if not api_key or not api_secret:
            raise ValueError("BINANCE_API_KEY and BINANCE_API_SECRET must be set (keys.env or environment)")
        window = _env_float("REFERENCE_WINDOW_SECONDS", 60.0)
        if not 0 < window <= 120:
            raise ValueError("REFERENCE_WINDOW_SECONDS must be in (0, 120]")
        return cls(
            api_key=api_key,
            api_secret=api_secret,
            mode=mode,
            market_type=market_type,
            host=_env("EXECUTOR_HOST", "127.0.0.1"),
            port=int(_env("EXECUTOR_PORT", "9199")),
            verdict_path=ROOT / _env("LLM_TRADER_VERDICT_PATH", "data/trading/executor_verdicts.jsonl"),
            exit_path=ROOT / _env("LLM_TRADER_EXIT_PATH", "data/trading/executor_exits.jsonl"),
            state_path=ROOT / _env("EXECUTOR_STATE_PATH", "data/executor/state.json"),
            max_position_usdc=_env_float("MAX_POSITION_SIZE_USDC", 100.0),
            max_quote_balance_fraction=_env_float("MAX_QUOTE_BALANCE_FRACTION", 0.95),
            default_leverage=int(_env("FUTURES_LEVERAGE", "1")),
            margin_mode=_env("FUTURES_MARGIN_MODE", "isolated").lower(),
            margin_per_trade_usdt=_env_float("MARGIN_PER_TRADE_USDT", 0.0),
            take_profit_usd=_env_float("TAKE_PROFIT_USD", 0.0),
            max_loss_usd=_env_float("MAX_LOSS_USD", 0.0),
            taker_fee_pct=_env_float("TAKER_FEE_PCT", 0.05),
            max_trades_per_day=int(_env("MAX_TRADES_PER_DAY", "0")),
            max_open_positions=int(_env("MAX_OPEN_POSITIONS", "1")),
            max_stop_pct=_env_float("MAX_STOP_PCT", 8.0),
            backstop_multiplier=_env_float("PROTECTION_BACKSTOP_MULTIPLIER", 1.0),
            backstop_min_pct=_env_float("PROTECTION_BACKSTOP_MIN_PCT", 0.0),
            stop_limit_slippage_pct=_env_float("STOP_LIMIT_SLIPPAGE_PCT", 0.5),
            fill_divergence_max_pct=_env_float("FILL_DIVERGENCE_MAX_PCT", 0.5),
            reference_window_seconds=window,
            monitor_interval_seconds=_env_float("EXECUTOR_MONITOR_SECONDS", 10.0),
        )
