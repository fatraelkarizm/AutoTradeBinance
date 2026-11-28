from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MODE_NORMAL = "normal"
MODE_AGGRESSIVE = "aggressive"
VALID_MODES = (MODE_NORMAL, MODE_AGGRESSIVE)


@dataclass(frozen=True, slots=True)
class ScanSettings:
    mode: str
    gainers: bool
    min_quality: float
    candidates: int


class TradingMode:
    def __init__(self, path: str | Path, logger: Any, config: Any) -> None:
        self.path = Path(path)
        self.logger = logger
        self.config = config
        self._listeners: list[Callable[[str], None]] = []
        self._mode = self._normalise(config.TRADING_MODE_DEFAULT)
        self._changed_at: str | None = None
        self._load()

    @property
    def mode(self) -> str:
        return self._mode

    def subscribe(self, listener: Callable[[str], None]) -> None:
        self._listeners.append(listener)

    def set_mode(self, mode: str) -> bool:
        wanted = self._normalise(mode, strict=True)
        if wanted == self._mode:
            return False
        self._mode = wanted
        self._changed_at = datetime.now(timezone.utc).isoformat()
        self._save()
        self.logger.warning("Trading mode switched to %s", wanted.upper())
        for listener in self._listeners:
            listener(wanted)
        return True

    def scan_settings(self) -> ScanSettings:
        if self._mode == MODE_AGGRESSIVE:
            return ScanSettings(
                mode=self._mode,
                gainers=True,
                min_quality=self.config.SCAN_AGGRESSIVE_MIN_QUALITY,
                candidates=self.config.SCAN_AGGRESSIVE_CANDIDATES,
            )
        return ScanSettings(
            mode=self._mode,
            gainers=self.config.SCAN_GAINERS_ENABLED,
            min_quality=self.config.SCAN_MIN_SETUP_QUALITY,
            candidates=self.config.SCAN_LLM_CANDIDATES,
        )

    def snapshot(self) -> dict[str, Any]:
        settings = self.scan_settings()
        return {
            "mode": self._mode,
            "changed_at": self._changed_at,
            "gainers": settings.gainers,
            "min_quality": settings.min_quality,
            "candidates": settings.candidates,
            "gainers_min_pct": self.config.SCAN_GAINERS_MIN_PCT,
            "gainers_max_pairs": self.config.SCAN_GAINERS_MAX_PAIRS,
        }

    @staticmethod
    def _normalise(mode: Any, strict: bool = False) -> str:
        text = str(mode or "").strip().lower()
        if text in VALID_MODES:
            return text
        if strict:
            raise ValueError(f"mode must be one of {VALID_MODES}, got {mode!r}")
        return MODE_NORMAL

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            self.logger.warning("Ignoring unreadable trading mode file %s (%s)", self.path, exc)
            return
        self._mode = self._normalise(data.get("mode"))
        self._changed_at = data.get("changed_at")
        self.logger.info("Trading mode restored: %s", self._mode.upper())

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".mode-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"mode": self._mode, "changed_at": self._changed_at}, handle)
        os.replace(tmp, self.path)
