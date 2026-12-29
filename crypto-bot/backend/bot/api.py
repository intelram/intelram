"""Local dashboard API. Read-only except for the emergency stop.

Nothing here can enable live trading, resume after a halt, change limits or show credentials;
those actions need shell access through the CLI.
"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .config import MAX_ENTRIES_PER_DAY, PRODUCTS, Settings
from .data import providers as P
from .data.http import ProviderDown
from .db import DB
from .engine import Engine
from .evaluate import Registry, performance
from .gate import authorized, checklist, waived

CSP = "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"


def control_token(data_dir: Path) -> str:
    f = data_dir / "control_token"
    if not f.exists():
        data_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as h:
            h.write(secrets.token_urlsafe(32))
    return f.read_text().strip()


class Stop(BaseModel):
    flatten: bool = False


def create_app(db: DB, s: Settings, reg: Registry, eng: Engine, run_engine=True, hosts=("localhost", "127.0.0.1")) -> FastAPI:
    token = control_token(s.data_dir)

    @asynccontextmanager
    async def life(_):
        task = asyncio.create_task(eng.run()) if run_engine else None
        yield
        if task:
            task.cancel()

    app = FastAPI(title="Crypto bot", lifespan=life, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(hosts))      # blocks DNS rebinding

    @app.middleware("http")
    async def headers(req, nxt):
        r = await nxt(req)
        r.headers.update({"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                          "Cache-Control": "no-store"})
        return r

    def state() -> dict:
        p, rep = reg.active()
        q = {k: dict(bid=v.bid, ask=v.ask, ts=v.ts) for k, v in eng.md.quotes.items()}
        dd = db.get(f"max_dd:{s.mode}", 0.0)
        return dict(eng.state, quotes=q, signals=eng.signals, halts=eng.risk.halts(), context=eng.md.context, ws_connected=eng.md.ws_ok,
                    providers={h: dict(ok=v["ok"], last_ok=v["last_ok"], error=v["error"]) for h, v in eng.md.h.health.items() if v["ok"] is not None},
                    performance=performance(db, s.mode), max_drawdown_pct=dd,
                    fees=dict(maker=eng.fees.maker, taker=eng.fees.taker), live_authorized=authorized(db, p.version), waived=sorted(waived(db, p.version)),
                    limits=dict(capital_cad=s.capital_cad, risk_pct=s.risk_pct, daily_loss_cad=s.daily_loss_cad, entries_per_day=MAX_ENTRIES_PER_DAY),
                    strategy=dict(version=p.version, params=p.__dict__, gate_passed=rep.get("gate_passed", False)))

    @app.get("/api/state")
    def get_state():
        return state()

    @app.websocket("/api/ws")
    async def ws(w: WebSocket):
        # Browsers always send Origin on WebSockets; refuse cross-site pages
        origin, host = w.headers.get("origin"), w.headers.get("host")
        if origin and origin.split("://", 1)[-1] != host:
            await w.close(1008)
            return
        await w.accept()
        try:
            while True:
                await w.send_text(json.dumps(state(), default=str))
                await asyncio.sleep(2)
        except (WebSocketDisconnect, RuntimeError):
            pass

    @app.get("/api/trades")
    def trades(limit: int = Query(100, ge=1, le=1000)):
        return [t | {"context": json.loads(t["context"]), "review": json.loads(t["review"])}
                for t in db.x("SELECT * FROM trades WHERE mode=? ORDER BY closed DESC LIMIT ?", s.mode, limit)]

    @app.get("/api/decisions")
    def decisions(limit: int = Query(60, ge=1, le=1000)):
        return [d | {"detail": json.loads(d["detail"])} for d in
                db.x("SELECT * FROM decisions WHERE mode=? ORDER BY id DESC LIMIT ?", s.mode, limit)]

    @app.get("/api/events")
    def events(limit: int = Query(50, ge=1, le=500)):
        return db.x("SELECT * FROM events ORDER BY id DESC LIMIT ?", limit)

    @app.get("/api/equity")
    def equity():
        # one point per hour keeps years of history light
        return db.x("""SELECT CAST(ts/3600 AS INT)*3600 AS time, equity_cad AS value FROM equity
                       WHERE rowid IN (SELECT MAX(rowid) FROM equity WHERE mode=? GROUP BY CAST(ts/3600 AS INT)) ORDER BY ts""", s.mode)

    @app.get("/api/candles")
    async def candles(product: str = Query("BTC-USDC")):
        if product not in PRODUCTS:
            raise HTTPException(404)
        try:
            df = await P.coinbase_candles(eng.md.h, product)
        except ProviderDown as e:
            raise HTTPException(503, "candles unavailable") from e
        sma = df.close.rolling(800).mean()
        return [dict(time=int(t.timestamp()), open=r.open, high=r.high, low=r.low, close=r.close, volume=r.volume,
                     sma200=None if sma[t] != sma[t] else sma[t]) for t, r in df.tail(400).iterrows()]

    @app.get("/api/research")
    def research():
        return reg.active()[1]

    @app.get("/api/gate")
    async def gate():
        return await checklist(db, s, reg, eng.b if s.mode == "live" else None)

    @app.post("/api/stop")
    def stop(body: Stop, x_control_token: str = Header("")):
        if not secrets.compare_digest(x_control_token.encode(), token.encode()):
            raise HTTPException(403, "bad control token")
        eng.emergency_stop(body.flatten)
        return dict(ok=True)

    static = Path(os.getenv("BOT_STATIC", Path(__file__).parents[2] / "frontend" / "dist"))
    if static.is_dir():
        app.mount("/", StaticFiles(directory=static, html=True))
    return app
