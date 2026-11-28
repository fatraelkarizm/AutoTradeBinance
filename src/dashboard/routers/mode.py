from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from src.trading.trading_mode import VALID_MODES


class ModeUpdate(BaseModel):
    mode: str = Field(..., min_length=1, max_length=16)


class ModeRouter:
    def __init__(self, trading_mode, logger, is_local: Callable[[Request], bool]):
        self.router = APIRouter(prefix="/api/mode", tags=["mode"])
        self.trading_mode = trading_mode
        self.logger = logger
        self.is_local = is_local
        self.router.add_api_route("", self.get_mode, methods=["GET"], response_model=None)
        self.router.add_api_route("", self.set_mode, methods=["POST"], response_model=None)

    async def get_mode(self) -> dict[str, Any] | JSONResponse:

        if self.trading_mode is None:
            return JSONResponse(status_code=503, content={"error": "Trading mode is not available"})
        return {**self.trading_mode.snapshot(), "valid_modes": list(VALID_MODES)}

    async def set_mode(self, update: ModeUpdate, request: Request) -> dict[str, Any] | JSONResponse:

        if not self.is_local(request):
            return JSONResponse(
                status_code=403,
                content={"error": "The trading mode can only be changed from this machine (localhost)."},
            )
        if self.trading_mode is None:
            return JSONResponse(status_code=503, content={"error": "Trading mode is not available"})
        try:
            changed = self.trading_mode.set_mode(update.mode)
        except ValueError as exc:
            return JSONResponse(status_code=422, content={"error": str(exc)})
        self.logger.warning("Trading mode set from the dashboard: %s (changed=%s)", update.mode, changed)
        return {**self.trading_mode.snapshot(), "changed": changed}
