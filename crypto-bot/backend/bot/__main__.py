"""Operator CLI: python -m bot <command>"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import time
from pathlib import Path

from .config import AUTH_PHRASE, FX_PRODUCT, MAX_CONTRIBUTED_CAD, WAIVER_PHRASE, Settings
from .db import DB
from .evaluate import Registry, performance
from .gate import authorized, checklist, require_live

SECRET = re.compile(r"-----BEGIN[\s\S]*?-----END[^-]*-----|eyJ[\w-]+\.[\w-]+\.[\w-]+|organizations/[\w-]+/apiKeys/[\w-]+")


class Redact(logging.Filter):
    def filter(self, rec):
        rec.msg, rec.args = SECRET.sub("[redacted]", rec.getMessage()), ()
        return True


def single_instance(path: Path):
    """Two engines on one account would double orders, so hold an OS lock for the process lifetime."""
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("Another bot instance is already running on this data directory.")
    return f


def live_broker(s: Settings):
    from .broker.base import BrokerError
    from .broker.coinbase import CoinbaseBroker, load_client
    try:
        return CoinbaseBroker(load_client(s.key_file))
    except Exception as e:  # never print a traceback that could quote key material
        sys.exit(f"Coinbase key not usable: {e if isinstance(e, BrokerError) else type(e).__name__}")


def serve(db, s, reg, a):
    import uvicorn

    from .api import create_app
    from .broker.paper import PaperBroker
    from .data.aggregator import MarketData
    from .engine import Engine
    lock = single_instance(s.data_dir / f"{s.mode}.lock")
    md = MarketData(s)
    if s.mode == "live":
        broker = live_broker(s)
        try:
            asyncio.run(require_live(db, s, reg, broker))
        except PermissionError as e:
            sys.exit(str(e))
    else:
        broker = PaperBroker(db, md.quote)
    app = create_app(db, s, reg, Engine(db, s, md, broker, reg))
    logging.warning("Dashboard http://127.0.0.1:%s  mode=%s  control token file: %s", a.port, s.mode, s.data_dir / "control_token")
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning")
    lock.close()


async def fund(db, s, reg, amount: float | None, adopt: bool, b=None, q=None) -> str:
    """One-time funding of the live ledger, never above 50 CAD. Uses money already on Coinbase."""
    from .broker.base import BrokerError
    from .data.aggregator import MarketData
    if db.get("acct:live"):
        raise SystemExit("The live ledger is already funded. Contributions are one-time by design.")
    if not adopt and db.x("SELECT 1 FROM orders WHERE kind='fund' AND status NOT IN ('CANCELLED','EXPIRED','FAILED','REJECTED')"):
        raise SystemExit("An earlier conversion may have gone through. Check Coinbase, then use: fund --adopt-usdc")
    b = b or live_broker(s)
    try:
        await require_live(db, s, reg, b)
    except PermissionError as e:
        raise SystemExit(str(e))
    bal, fees, spec = await b.balances(), await b.costs(), await b.spec(FX_PRODUCT)
    q = q or await MarketData(s).quote(FX_PRODUCT)
    if adopt:
        usdc = min(bal.get("USDC", 0), s.capital_cad / q.ask)
        cad = usdc * q.ask
    else:
        cad = min(amount or 0, s.capital_cad)
        if not 0 < cad <= bal.get("CAD", 0):
            raise SystemExit(f"CAD balance {bal.get('CAD', 0):.2f} does not cover {cad:.2f}")
        cid = f"fund-{int(time.time())}"
        db.save_order(cid, "live", FX_PRODUCT, "fund", "INTENT")
        limit = q.ask * 1.002
        try:
            o = await b.buy_ioc(cid, spec, spec.qty(cad / limit / (1 + fees.taker)), spec.price(limit))
        except BrokerError as e:
            if not getattr(e, "ambiguous", False):
                db.save_order(cid, "live", FX_PRODUCT, "fund", "REJECTED", detail={"error": str(e)})
            raise SystemExit(f"Conversion failed: {e}")
        for _ in range(20):
            o = await b.get(o.id)
            if o.done:
                break
            await asyncio.sleep(1)
        db.save_order(cid, "live", FX_PRODUCT, "fund", o.status, o.id, dict(filled=o.filled_qty, price=o.avg_price, fees=o.fees))
        if not o.done or not o.filled_qty:
            raise SystemExit(f"Conversion ended {o.status} with nothing booked. Check Coinbase before retrying.")
        usdc, cad = o.filled_qty, o.filled_qty * o.avg_price + o.fees
    if usdc <= 0 or cad > MAX_CONTRIBUTED_CAD + .01:
        raise SystemExit("Nothing to fund, or the amount exceeds the cap")
    db.put("acct:live", dict(contributed_cad=cad, cash=usdc, realized_cad=0.0, pos=None, opened=time.time()))
    return f"Live ledger funded: {cad:.2f} CAD -> {usdc:.2f} USDC"


def show(items):
    for c in items:
        print(f"[{'PASS' if c['ok'] else 'WAIVED' if c['waived'] else 'FAIL'}] {c['check']}: {c['detail']}")


def ask(phrase: str) -> None:
    if input(f"Type exactly: {phrase}\n> ").strip() != phrase:
        sys.exit("Not authorized.")


def authorize(db, s, reg, accept_unproven=False):
    items = asyncio.run(checklist(db, s, reg, live_broker(s) if s.key_file else None))
    show(items)
    failed = [c for c in items if not c["ok"]]
    if any(not c["waivable"] for c in failed):
        sys.exit("\nLive trading cannot be authorized. These account and safety checks cannot be waived: "
                 + "; ".join(c["check"] for c in failed if not c["waivable"]))
    if failed and not accept_unproven:
        sys.exit("\nThe strategy is unproven. To trade it anyway at your own risk, add --accept-unproven.")
    if not sys.stdin.isatty():
        sys.exit("Authorization needs an interactive terminal.")
    print("\nReal money can be lost, including all of it. Past results do not predict future results.")
    waive = [c["check"] for c in failed]
    v, rep = reg.active()
    v = v.version
    if waive:
        h = rep.get("holdout", {})
        print(f"You are waiving: {'; '.join(waive)}.")
        print(f"On unseen data this strategy returned {h.get('return_pct', '?')}% over {h.get('trades', '?')} trades, which could be luck.\n")
        ask(WAIVER_PHRASE)
    ask(AUTH_PHRASE)
    db.put("live_authorization", dict(phrase=AUTH_PHRASE, strategy=v, cap_cad=MAX_CONTRIBUTED_CAD, ts=time.time(),
                                      **(dict(waiver=WAIVER_PHRASE, waived=waive) if waive else {})))
    db.event("critical", "authorization", f"Owner authorized live trading for {v}" + (f", waiving: {'; '.join(waive)}" if waive else ""))
    print(f"Authorized {v}. Next: python -m bot fund --cad 50, then start with BOT_MODE=live.")


def main() -> None:
    ap = argparse.ArgumentParser(prog="bot")
    sp = ap.add_subparsers(dest="cmd", required=True)
    x = sp.add_parser("serve", help="run the engine and dashboard")
    x.add_argument("--host", default="127.0.0.1")
    x.add_argument("--port", type=int, default=8000)
    x = sp.add_parser("research", help="re-run validation; registers a candidate, never deploys it")
    x.add_argument("--refresh", action="store_true")
    sp.add_parser("status")
    sp.add_parser("gate", help="show the live-trading checklist")
    x = sp.add_parser("authorize-live", help="approve real-money trading for the active strategy version")
    x.add_argument("--accept-unproven", action="store_true", help="waive the backtest and paper-trading checks")
    sp.add_parser("revoke-live")
    x = sp.add_parser("stop", help="emergency stop")
    x.add_argument("--flatten", action="store_true", help="also sell any open position at market")
    sp.add_parser("resume", help="clear halts after investigating")
    x = sp.add_parser("fund")
    g = x.add_mutually_exclusive_group(required=True)
    g.add_argument("--cad", type=float)
    g.add_argument("--adopt-usdc", action="store_true")
    sp.add_parser("strategies")
    x = sp.add_parser("activate", help="promote or roll back a strategy version")
    x.add_argument("version")
    a = ap.parse_args()

    h = logging.StreamHandler()
    h.addFilter(Redact())
    logging.basicConfig(level=logging.WARNING, handlers=[h], format="%(asctime)s %(levelname)s %(message)s")
    s = Settings()
    if a.cmd == "research":
        from .research import main as run
        rep = run(out=s.data_dir / "research_report.json", refresh=a.refresh)
        reg = Registry(DB(s.data_dir / "bot.db"))
        v = reg.add(rep)
        print(json.dumps({k: rep[k] for k in ("strategy", "in_sample", "holdout", "walk_forward", "gate", "gate_passed")}, indent=1, default=float))
        print(f"{v} is already active; its report was updated." if v == reg.active()[0].version
              else f"Registered {v}. It is NOT active: use 'activate {v}' to paper trade it.")
        return
    db = DB(s.data_dir / "bot.db")
    reg = Registry(db)
    if a.cmd == "serve":
        serve(db, s, reg, a)
    elif a.cmd == "status":
        print(json.dumps(dict(mode=s.mode, account=db.get(f"acct:{s.mode}"), halts=db.get("halts", {}), strategy=reg.active()[0].version,
                              live_authorized=authorized(db, reg.active()[0].version), performance=performance(db, s.mode)), indent=1))
    elif a.cmd == "gate":
        show(asyncio.run(checklist(db, s, reg, live_broker(s) if s.key_file else None)))
    elif a.cmd == "authorize-live":
        authorize(db, s, reg, a.accept_unproven)
    elif a.cmd == "revoke-live":
        db.put("live_authorization", None)
        print("Live authorization revoked. A running bot opens no new positions; existing exits stay in place.")
    elif a.cmd == "stop":
        from .risk import Risk
        db.event("critical", "emergency_stop", "flatten" if a.flatten else "halt entries")
        Risk(db, s).halt("emergency_stop", "operator request")
        if a.flatten:
            db.put("flatten", True)
        print("Stopped. The running engine acts on its next tick (about 5 seconds).")
    elif a.cmd == "resume":
        from .risk import Risk
        print("Cleared:", ", ".join(Risk(db, s).halts()) or "nothing")
        Risk(db, s).clear()
        db.put("api_failures", 0)
    elif a.cmd == "fund":
        print(asyncio.run(fund(db, s, reg, a.cad, a.adopt_usdc)))
    elif a.cmd == "strategies":
        for r in db.x("SELECT version,status,created FROM strategies"):
            print(r["version"], r["status"])
    elif a.cmd == "activate":
        reg.activate(a.version)
        print(f"{a.version} is active. Live authorization was cleared; restart the bot.")


if __name__ == "__main__":
    main()
