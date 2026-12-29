"""Event-driven portfolio backtest: one position at a time, same cost and sizing code as live.

Conservative conventions: decide on a bar close, rest a maker bid for the next bar only, fill
only if price trades *through* it, assume the stop is hit before the target when one bar spans
both, and fill gapped stops at the open.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from .costs import CostModel, plan_trade
from .strategy.technical import Params, signals

BARS_PER_YEAR = 365 * 4


@dataclass
class Result:
    equity: pd.Series
    trades: pd.DataFrame
    metrics: dict = field(default_factory=dict)


def summarize(equity: pd.Series, trades: pd.DataFrame) -> dict:
    r = equity.pct_change().dropna()
    dd = float((equity / equity.cummax() - 1).min())
    n = len(trades)
    R = trades["r"] if n else pd.Series(dtype=float)
    wins, losses = R[R > 0].sum(), -R[R <= 0].sum()
    return {
        "return_pct": round(100 * (equity.iloc[-1] / equity.iloc[0] - 1), 2),
        "max_drawdown_pct": round(100 * dd, 2),
        "sharpe": round(float(r.mean() / r.std() * np.sqrt(BARS_PER_YEAR)), 2) if r.std() > 0 else 0.0,
        "trades": n,
        "win_rate_pct": round(100 * float((R > 0).mean()), 1) if n else 0.0,
        "expectancy_r": round(float(R.mean()), 3) if n else 0.0,
        "expectancy_t": round(float(R.mean() / R.std(ddof=1) * np.sqrt(n)), 2) if n > 2 and R.std() > 0 else 0.0,
        "profit_factor": round(float(wins / losses), 2) if losses > 0 else None,
        "fees": round(float(trades["fees"].sum()), 2) if n else 0.0,
    }


def run(feats: dict[str, pd.DataFrame], p: Params, *, start=None, end=None, capital: float = 50.0,
        risk_pct: float = 0.01, costs: CostModel = CostModel(), spread: float = 0.0005,
        min_notional: float = 1.5, min_rr: float = 1.5, fng: pd.Series | None = None,
        sig: dict[str, pd.DataFrame] | None = None) -> Result:
    btc = feats["BTC-USD"]
    btc_ok = btc.close > btc.sma200
    idx = btc.index
    if start is not None:
        idx = idx[idx >= start]
    if end is not None:
        idx = idx[idx < end]
    names, A = list(feats), {}
    for k, x in feats.items():
        s = (sig or {}).get(k)
        s = signals(x, p, btc_ok, fng) if s is None else s
        A[k] = pd.concat([x[["open", "high", "low", "close", "atr_d"]], s], axis=1).reindex(idx)
    col = {c: np.column_stack([A[k][c].to_numpy(float) for k in names])
           for c in ("open", "high", "low", "close", "atr_d", "entry", "exit", "score")}
    cash, pos, order, eq, trades = capital, None, None, np.empty(len(idx)), []
    out = costs.taker + costs.slippage + spread / 2

    for i in range(len(idx)):
        O, H, L, C = (col[c][i] for c in ("open", "high", "low", "close"))
        if order is not None:                                   # bid placed at the prior close
            j, plan = order
            order = None
            if L[j] < plan.entry * 0.9999:
                px = min(plan.entry, O[j])
                cost = plan.qty * px
                cash -= cost * (1 + costs.maker)
                pos = dict(j=j, qty=plan.qty, entry=px, stop=plan.stop, target=plan.target, peak=px, i=i,
                           risk=plan.max_loss, spent=cost * (1 + costs.maker), fee=cost * costs.maker, new=True)
        if pos is not None and not np.isnan(C[pos["j"]]):
            j, px, why = pos["j"], None, ""
            if L[j] <= pos["stop"]:
                # On the fill bar the open may predate the fill, so gaps only apply afterwards
                px, why = (pos["stop"] if pos["new"] else min(pos["stop"], O[j])), "stop"
            elif H[j] >= pos["target"] and not pos["new"]:
                px, why = pos["target"], "target"
            elif col["exit"][i][j] == 1:
                px, why = C[j], "signal"
            pos["new"] = False
            if px is not None:
                net = pos["qty"] * px * (1 - out)
                cash += net
                pnl = net - pos["spent"]
                trades.append(dict(product=names[j], entry_time=idx[pos["i"]], exit_time=idx[i], entry=pos["entry"],
                                   exit=px, qty=pos["qty"], pnl=pnl, r=pnl / pos["risk"], reason=why,
                                   fees=pos["fee"] + pos["qty"] * px * costs.taker))
                pos = None
            elif p.trail_atr:
                pos["peak"] = max(pos["peak"], C[j])
                pos["stop"] = max(pos["stop"], pos["peak"] - p.trail_atr * col["atr_d"][i][j])
        eq[i] = cash + (pos["qty"] * C[pos["j"]] * (1 - out) if pos else 0.0)
        if pos is None:
            cand = np.flatnonzero(col["entry"][i] == 1)
            for j in sorted(cand, key=lambda j: -col["score"][i][j]):
                bid = C[j] * (1 - spread / 2)
                a = col["atr_d"][i][j]
                plan = plan_trade(entry=bid, stop=bid - p.stop_atr * a, target=bid + p.target_atr * a, spread=spread,
                                  equity=eq[i], cash=cash, risk_pct=risk_pct, costs=costs,
                                  min_notional=min_notional, min_rr=min_rr)
                if plan.ok:
                    order = (j, plan)
                    break
    equity = pd.Series(eq, idx).ffill()
    tdf = pd.DataFrame(trades)
    return Result(equity, tdf, summarize(equity, tdf))


def buy_and_hold(x: pd.DataFrame, start, end, capital=50.0, costs=CostModel()) -> dict:
    c = x.close[(x.index >= start) & (x.index < end)]
    eq = capital * (1 - costs.taker) * c / c.iloc[0]
    m = summarize(eq, pd.DataFrame())
    return {k: m[k] for k in ("return_pct", "max_drawdown_pct", "sharpe")}
