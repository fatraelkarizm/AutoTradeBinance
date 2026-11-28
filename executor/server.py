from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Body, FastAPI, HTTPException, Query

from .service import DecisionRejected, ExecutorService

SMOKE_CONFIRM = "I_ACCEPT_TEST_ORDER"
SMOKE_MAX_NOTIONAL = 20.0
SMOKE_MAX_HOLD = 120.0
from .settings import ExecutorSettings


def build_app(settings: ExecutorSettings) -> FastAPI:
    service = ExecutorService(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await service.start()
        try:
            yield
        finally:
            await service.stop()

    app = FastAPI(title="Binance executor for LLM_trader", lifespan=lifespan)

    @app.post("/decision")
    async def decision(payload: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
        if not payload.get("symbol") or not payload.get("signal"):
            raise HTTPException(status_code=422, detail="symbol and signal are required")
        return {"status": service.submit(payload), "order_id": payload.get("order_id")}

    @app.get("/position")
    async def position(symbol: str | None = Query(default=None)) -> dict[str, Any]:
        return service.position_report(symbol)

    @app.post("/test-trade")
    async def test_trade(body: Annotated[dict[str, Any], Body()]) -> dict[str, Any]:
        if body.get("confirm") != SMOKE_CONFIRM:
            raise HTTPException(status_code=403, detail=f"set confirm to {SMOKE_CONFIRM}")
        symbol = str(body.get("symbol") or "")
        notional = float(body.get("notional") or 0)
        hold = float(body.get("hold_seconds") or 0)
        if not symbol or not 0 < notional <= SMOKE_MAX_NOTIONAL or not 0 <= hold <= SMOKE_MAX_HOLD:
            raise HTTPException(
                status_code=422,
                detail=f"symbol required, 0 < notional <= {SMOKE_MAX_NOTIONAL}, 0 <= hold_seconds <= {SMOKE_MAX_HOLD}",
            )
        try:
            return await service.smoke_run(symbol, notional, hold)
        except DecisionRejected as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/activity")
    async def activity(limit: int = Query(default=50, ge=1, le=500)) -> dict[str, Any]:
        return await service.activity(limit)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "mode": settings.mode,
            "market_type": settings.market_type,
            "queued": service.queue.qsize(),
            "positions": list(service.state["positions"]),
        }

    return app
