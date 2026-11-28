from __future__ import annotations

import logging
import sys

import uvicorn

from .server import build_app
from .settings import ROOT, ExecutorSettings


def main() -> int:
    log_dir = ROOT / "logs" / "executor"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(log_dir / "executor.log", encoding="utf-8")],
    )
    try:
        settings = ExecutorSettings.load()
    except ValueError as exc:
        logging.getLogger("executor").error("Configuration error: %s", exc)
        return 2
    if settings.host not in {"127.0.0.1", "localhost"}:
        logging.getLogger("executor").warning("Executor bound to %s — it has no authentication", settings.host)
    uvicorn.run(build_app(settings), host=settings.host, port=settings.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
