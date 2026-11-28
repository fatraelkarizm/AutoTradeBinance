import json
import os
import tempfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class BotControl:
    def __init__(self, path: str | Path, logger: Any) -> None:
        self.path = Path(path)
        self.logger = logger
        self._listeners: list[Callable[[bool], None]] = []
        self._paused = False
        self._changed_at: str | None = None
        self._load()

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def changed_at(self) -> str | None:
        return self._changed_at

    def subscribe(self, listener: Callable[[bool], None]) -> None:
        self._listeners.append(listener)

    def set_paused(self, paused: bool) -> bool:
        if paused == self._paused:
            return False
        self._paused = paused
        self._changed_at = datetime.now(timezone.utc).isoformat()
        self._save()
        self.logger.warning("Trading %s from remote control", "PAUSED" if paused else "RESUMED")
        for listener in self._listeners:
            listener(paused)
        return True

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            self.logger.warning("Ignoring unreadable bot control file %s (%s)", self.path, exc)
            return
        self._paused = bool(data.get("paused", False))
        self._changed_at = data.get("changed_at")
        self.logger.info("Bot control restored: %s", "PAUSED" if self._paused else "RUNNING")

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".control-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"paused": self._paused, "changed_at": self._changed_at}, handle)
        os.replace(tmp, self.path)
