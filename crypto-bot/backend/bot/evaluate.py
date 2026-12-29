"""Post-trade review and strategy registry. Learns by measuring, never by self-deploying."""
from __future__ import annotations

import json
import time
from pathlib import Path

from .db import DB
from .strategy.technical import Params

BUNDLED = Path(__file__).parent / "strategies"


def review(pos: dict, exit_px: float, pnl: float, r: float, reason: str) -> dict:
    slip = (pos["entry_px"] / pos["plan"]["entry"] - 1) * 100
    exp_exit = {"stop": pos["plan"]["stop"], "target": pos["plan"]["target"]}.get(reason)
    notes = []
    if pnl <= 0:
        notes.append({"stop": "price reversed to the stop", "signal": "trend faded before the target"}.get(reason, "closed at a loss"))
        gross = pos["qty"] * (exit_px - pos["entry_px"])
        if gross > 0:
            notes.append("direction was right but costs consumed the gain")
    if r < -1.1:
        notes.append("lost more than planned: exit slippage or a gap")
    return dict(signal_correct=exit_px > pos["entry_px"], profitable_after_costs=pnl > 0, r=round(r, 3),
                entry_slippage_pct=round(slip, 4), notes=notes,
                exit_slippage_pct=round((exit_px / exp_exit - 1) * 100, 4) if exp_exit else None)


def performance(db: DB, mode: str, strategy: str | None = None) -> dict:
    t = db.x("SELECT * FROM trades WHERE mode=? AND (? IS NULL OR strategy=?) ORDER BY closed", mode, strategy, strategy)
    r = [x["r"] for x in t]
    wins = [v for v in r if v > 0]
    by = {}
    for x in t:
        for k in (x["product"], f"exit:{x['reason']}"):
            by.setdefault(k, []).append(x["r"])
    out = dict(trades=len(t), wins=len(wins), losses=len(t) - len(wins), win_rate_pct=100 * len(wins) / len(t) if t else None,
               expectancy_r=sum(r) / len(r) if r else None, fees_usdc=sum(x["fees"] for x in t),
               realized_cad=sum(x["pnl_cad"] for x in t),
               breakdown={k: dict(trades=len(v), avg_r=round(sum(v) / len(v), 3)) for k, v in by.items()})
    out["weaknesses"] = [f"{k}: {v['avg_r']}R average over {v['trades']} trades" for k, v in out["breakdown"].items()
                         if v["trades"] >= 5 and v["avg_r"] < 0]
    # Is live behaviour consistent with what validation promised?
    if strategy and len(r) >= 10:
        rep = db.x("SELECT report FROM strategies WHERE version=?", strategy)
        ci = json.loads(rep[0]["report"]).get("walk_forward", {}).get("expectancy_r_90ci") if rep else None
        if ci and out["expectancy_r"] < ci[0]:
            out["weaknesses"].append("expectancy is below the validated range: review or roll back")
    return out


class Registry:
    def __init__(self, db: DB):
        self.db = db
        for f in sorted(BUNDLED.glob("*.json")):
            rep = json.loads(f.read_text())
            self.add(rep)
            if not db.get("active_strategy"):
                db.put("active_strategy", rep["strategy"])
                db.x("UPDATE strategies SET status='active' WHERE version=?", rep["strategy"])

    def add(self, report: dict) -> str:
        p = Params(**report["params"])
        if p.version != report["strategy"]:
            raise ValueError("report does not match its parameters")
        self.db.x("""INSERT INTO strategies VALUES(?,?,?,?,?) ON CONFLICT(version) DO UPDATE SET report=excluded.report""",
                  p.version, json.dumps(report["params"]), "candidate", json.dumps(report), time.time())
        return p.version

    def active(self) -> tuple[Params, dict]:
        r = self.db.x("SELECT * FROM strategies WHERE version=?", self.db.get("active_strategy"))[0]
        return Params(**json.loads(r["params"])), json.loads(r["report"])

    def activate(self, version: str) -> None:
        """Promotion and rollback. Any change voids live authorization, which is version-bound."""
        if not self.db.x("SELECT 1 FROM strategies WHERE version=?", version):
            raise ValueError("unknown strategy version")
        old = self.db.get("active_strategy")
        self.db.x("UPDATE strategies SET status='retired' WHERE version=?", old)
        self.db.x("UPDATE strategies SET status='active' WHERE version=?", version)
        self.db.put("active_strategy", version)
        self.db.put("live_authorization", None)
        self.db.event("warning", "strategy", f"{old} -> {version}; live authorization cleared")
