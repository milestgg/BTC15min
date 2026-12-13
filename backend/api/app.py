"""FastAPI application: REST + WebSocket facade over the Engine (see docs/ARCHITECTURE.md section 3.7)."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import Body, FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from backend.api.engine import ConfigError, Engine, NotReady
from backend.core.config import ROOT_DIR, Secrets, Settings, load_secrets, load_settings
from backend.core.models import to_jsonable

log = logging.getLogger(__name__)

FRONTEND_DIST = ROOT_DIR / "frontend" / "dist"


class ScenarioIn(BaseModel):
    btc_price: float
    horizon_s: float = 0.0


def create_app(
    settings: Optional[Settings] = None,
    secrets: Optional[Secrets] = None,
    engine: Optional[Engine] = None,
    frontend_dist: Optional[Path] = None,
) -> FastAPI:
    """Build the app. `engine` may be injected (tests); otherwise one is created in the lifespan."""
    cfg = settings or (engine.settings if engine is not None else load_settings())
    dist = frontend_dist if frontend_dist is not None else FRONTEND_DIST

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        eng = engine or Engine.create(cfg, secrets if secrets is not None else load_secrets())
        app.state.engine = eng
        await eng.start()
        try:
            yield
        finally:
            await eng.stop()

    app = FastAPI(title="BTC Edge Engine", version="0.1.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(cfg.app.cors_origins),
        allow_methods=["*"],
        allow_headers=["*"],
    )

    def eng_() -> Engine:
        e = getattr(app.state, "engine", None)
        if e is None:
            raise HTTPException(503, "engine not started")
        return e

    # ------------------------------------------------------------------ REST
    @app.get("/api/health")
    async def health() -> dict:
        return eng_().health()

    @app.get("/api/state")
    async def state() -> dict:
        return eng_().state()

    @app.get("/api/candles")
    async def candles(
        tf: int = Query(60), limit: int = Query(500, ge=1, le=5000), source: str = Query("brti", pattern="^(brti|coinbase)$")
    ) -> dict:
        try:
            return eng_().candles(tf, limit, source)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/config")
    async def get_config() -> dict:
        return eng_().get_config()

    @app.put("/api/config")
    async def put_config(body: Any = Body(...)):
        try:
            return eng_().apply_config(body)
        except ConfigError as e:
            return JSONResponse(status_code=422, content={"detail": e.errors})

    @app.get("/api/signals")
    async def signals(limit: int = Query(200, ge=1, le=5000)) -> list:
        return eng_().list_signals(limit)

    @app.get("/api/exit_alerts")
    async def exit_alerts(limit: int = Query(200, ge=1, le=5000)) -> list:
        return eng_().list_exit_alerts(limit)

    @app.get("/api/paper/trades")
    async def paper_trades(limit: Optional[int] = Query(None, ge=1, le=100000), policy: Optional[str] = Query(None)) -> list:
        return to_jsonable(eng_().list_paper_trades(limit, policy))

    @app.get("/api/paper/compare")
    async def paper_compare() -> list:
        return eng_().compare()

    @app.get("/api/paper/metrics")
    async def paper_metrics() -> dict:
        return eng_().metrics()

    @app.post("/api/scenario")
    async def scenario(body: ScenarioIn) -> dict:
        try:
            return to_jsonable(eng_().scenario(body.btc_price, body.horizon_s))
        except NotReady as e:
            raise HTTPException(503, str(e))

    # ------------------------------------------------------------------ WebSocket
    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        await ws.accept()
        e = getattr(app.state, "engine", None)
        if e is None:
            await ws.close(code=1013)
            return
        q = e.subscribe()
        try:
            import json

            await ws.send_text(json.dumps({"type": "state", "data": e.state()}, separators=(",", ":")))

            async def reader() -> None:  # detect disconnects; ignore client messages
                while True:
                    await ws.receive_text()

            rtask = asyncio.create_task(reader())
            try:
                while True:
                    getter = asyncio.create_task(q.get())
                    done, _ = await asyncio.wait({getter, rtask}, return_when=asyncio.FIRST_COMPLETED)
                    if rtask in done:
                        getter.cancel()
                        break
                    await ws.send_text(getter.result())
            finally:
                rtask.cancel()
        except (WebSocketDisconnect, RuntimeError):
            pass
        except Exception:  # noqa: BLE001
            log.exception("websocket handler error")
        finally:
            e.unsubscribe(q)

    # ------------------------------------------------------------------ static frontend (registered last)
    index = dist / "index.html"
    if index.exists():
        dist_root = dist.resolve()

        @app.get("/{full_path:path}", include_in_schema=False)
        async def spa(full_path: str):
            if full_path.startswith("api/") or full_path == "api" or full_path.startswith("ws"):
                raise HTTPException(404, "not found")
            if full_path:
                f = (dist / full_path).resolve()
                if f.is_file() and dist_root in f.parents:
                    return FileResponse(f)
            return FileResponse(index)

    return app


app = create_app()
