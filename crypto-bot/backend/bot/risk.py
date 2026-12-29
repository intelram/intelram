"""Independent risk gate. Returns every reason to refuse; an empty list is required to trade."""
from __future__ import annotations

import time
from datetime import datetime, timezone

from .config import MAX_CONTRIBUTED_CAD, MAX_DRAWDOWN_HALT, MAX_ENTRIES_PER_DAY, Settings
from .db import DB


def day_start(now: float | None = None) -> float:
    d = datetime.fromtimestamp(now or time.time(), timezone.utc)
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


class Risk:
    def __init__(self, db: DB, s: Settings):
        self.db, self.s = db, s

    # --- halts persist across restarts ---
    def halt(self, kind: str, why: str) -> None:
        h = self.db.get("halts", {})
        if kind not in h:
            h[kind] = dict(why=why[:300], ts=time.time())
            self.db.put("halts", h)
            self.db.event("critical", "halt", f"{kind}: {why}")

    def clear(self, kind: str | None = None) -> None:
        h = self.db.get("halts", {})
        h = {} if kind is None else {k: v for k, v in h.items() if k != kind}
        self.db.put("halts", h)

    def halts(self) -> dict:
        return self.db.get("halts", {})

    def failure(self, ok: bool, what: str = "") -> None:
        """Three consecutive execution-API failures halt trading until an operator resumes."""
        n = 0 if ok else self.db.get("api_failures", 0) + 1
        self.db.put("api_failures", n)
        if n >= 3:
            self.halt("api_failure", what)

    def observe(self, equity_cad: float, now: float | None = None) -> dict:
        """Update the day baseline and peak, and trip loss limits. Called on every tick."""
        now = now or time.time()
        day = self.db.get(f"day:{self.s.mode}")
        if not day or day["start"] != day_start(now):
            day = dict(start=day_start(now), equity=equity_cad, locked=False)
        pnl = equity_cad - day["equity"]
        if pnl <= -self.s.daily_loss_cad and not day["locked"]:
            day["locked"] = True
            self.db.event("warning", "daily_loss", f"Day P/L {pnl:.2f} CAD hit the limit; no entries until 00:00 UTC")
        self.db.put(f"day:{self.s.mode}", day)
        peak = max(self.db.get(f"peak:{self.s.mode}", equity_cad), equity_cad)
        self.db.put(f"peak:{self.s.mode}", peak)
        dd = 100 * (equity_cad / peak - 1)
        if dd < self.db.get(f"max_dd:{self.s.mode}", 0.0):
            self.db.put(f"max_dd:{self.s.mode}", dd)
        if equity_cad < peak * (1 - MAX_DRAWDOWN_HALT):
            self.halt("max_drawdown", f"equity {equity_cad:.2f} CAD is over {MAX_DRAWDOWN_HALT:.0%} below its {peak:.2f} peak")
        return dict(day_pnl_cad=pnl, locked=day["locked"], peak_cad=peak)

    def blocks(self, *, ledger: dict, open_position: bool, notional_cad: float = 0.0, max_loss_cad: float = 0.0,
               equity_cad: float = 0.0, now: float | None = None) -> list[str]:
        now = now or time.time()
        out = [f"halted:{k}" for k in self.halts()]
        day = self.db.get(f"day:{self.s.mode}")
        if not day or day["start"] != day_start(now):
            out.append("no_daily_baseline")
        elif day["locked"]:
            out.append("daily_loss_lockout")
        elif max_loss_cad > self.s.daily_loss_cad + (equity_cad - day["equity"]):
            out.append("trade_could_breach_daily_loss_limit")
        if open_position:
            out.append("position_already_open")
        if ledger["contributed_cad"] > MAX_CONTRIBUTED_CAD + 1e-9:
            out.append("contributed_capital_over_cap")
        if notional_cad > MAX_CONTRIBUTED_CAD:
            out.append("position_over_capital_cap")
        if max_loss_cad > equity_cad * self.s.risk_pct * 1.001 and max_loss_cad:
            out.append("risk_per_trade_exceeded")
        n = self.db.x("SELECT COUNT(*) n FROM orders WHERE mode=? AND kind='entry' AND created>=?", self.s.mode, day_start(now))[0]["n"]
        if n >= MAX_ENTRIES_PER_DAY:
            out.append("daily_entry_limit")
        return out
