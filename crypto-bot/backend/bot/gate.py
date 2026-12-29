"""Live-trading gate, enforced in code before a real order can be sent.

The owner may waive the two evidence checks (backtest, paper trading) by typing an explicit
acceptance. Account, key-permission, halt and emergency-stop checks can never be waived.
"""
from __future__ import annotations

import time

from .broker.base import BrokerError
from .config import AUTH_PHRASE, MAX_CONTRIBUTED_CAD, PRODUCTS, WAIVER_PHRASE, Settings
from .data.http import ProviderDown
from .db import DB
from .evaluate import Registry, performance

MIN_PAPER_DAYS, MIN_PAPER_TRADES = 30, 3
BACKTEST = "Backtest shows positive net expectancy out of sample"
PAPER = "Paper trading completed"
WAIVABLE = (BACKTEST, PAPER)


def authorized(db: DB, version: str) -> bool:
    a = db.get("live_authorization") or {}
    return a.get("phrase") == AUTH_PHRASE and a.get("strategy") == version and a.get("cap_cad") == MAX_CONTRIBUTED_CAD


def waived(db: DB, version: str) -> set[str]:
    """Evidence checks the owner waived, valid only for the exact strategy version authorized."""
    a = db.get("live_authorization") or {}
    if not authorized(db, version) or a.get("waiver") != WAIVER_PHRASE:
        return set()
    return set(a.get("waived", [])) & set(WAIVABLE)


async def checklist(db: DB, s: Settings, reg: Registry, broker=None) -> list[dict]:
    out = []

    p, rep = reg.active()
    skip = waived(db, p.version)

    def add(name, ok, detail=""):
        out.append(dict(check=name, ok=bool(ok), waivable=name in WAIVABLE, waived=not ok and name in skip, detail=str(detail)[:300]))
    failed = [k for k, v in rep.get("gate", {"no report": False}).items() if not v]
    add(BACKTEST, rep.get("gate_passed"),
        "passed" if rep.get("gate_passed") else "failed: " + ", ".join(failed))
    days = db.x("SELECT COUNT(DISTINCT CAST(ts/86400 AS INT)) n FROM equity WHERE mode='paper'")[0]["n"]
    pf = performance(db, "paper", p.version)
    add(PAPER, days >= MIN_PAPER_DAYS and pf["trades"] >= MIN_PAPER_TRADES,
        f"{days}/{MIN_PAPER_DAYS} days, {pf['trades']}/{MIN_PAPER_TRADES} closed trades")
    t = db.x("SELECT MAX(ts) t FROM events WHERE kind='emergency_stop'")[0]["t"]
    add("Emergency stop exercised in the last 90 days", t and time.time() - t < 90 * 86400, "tested" if t else "never tested")
    h = db.get("halts", {})
    add("No active halts", not h, ", ".join(h) or "clear")
    if broker is None:
        add("Coinbase account checks", False, "COINBASE_KEY_FILE not configured")
        return out
    try:
        k = await broker.permissions()
        add("API key can view and trade", k.get("can_view") and k.get("can_trade"), "")
        add("API key cannot transfer or withdraw", k.get("can_transfer") is False, "transfer must be disabled")
        c = await broker.costs()
        add("Actual fees within tested assumptions", c.maker <= .0060 and c.taker <= .0120, f"maker {c.maker:.2%}, taker {c.taker:.2%}")
        specs = [await broker.spec(x) for x in PRODUCTS]
        add("Trading pairs open to this account", all(x.tradable for x in specs), ", ".join(x.product for x in specs if not x.tradable) or "all open")
        add("Exchange minimum fits the risk limit", all(x.min_quote <= s.min_notional for x in specs), f"minimum {max(x.min_quote for x in specs)} USDC")
        b = await broker.balances()
        add("Account funded", b.get("CAD", 0) >= 1 or b.get("USDC", 0) >= 1, "CAD or USDC balance found" if b.get("CAD", 0) >= 1 or b.get("USDC", 0) >= 1 else "no CAD or USDC")
    except (BrokerError, ProviderDown, KeyError, ValueError) as e:
        add("Coinbase account checks", False, f"{type(e).__name__}: {e}")
    return out


async def require_live(db: DB, s: Settings, reg: Registry, broker) -> None:
    bad = [c["check"] for c in await checklist(db, s, reg, broker) if not c["ok"] and not c["waived"]]
    if not authorized(db, reg.active()[0].version):
        bad.append("Explicit owner authorization for this exact strategy version")
    if bad:
        raise PermissionError("Live trading refused: " + "; ".join(bad))
