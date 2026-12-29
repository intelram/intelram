"""Strategy selection, walk-forward validation, holdout test and the backtest gate report.

Protocol (fixed before looking at the holdout):
  1. Pick the configuration with the best Sharpe on data before 2023-01-01.
  2. Score that one configuration on 2023-01-01 onward.
  3. Separately, re-select every year on past data only (anchored walk-forward).
"""
from __future__ import annotations

import itertools
import json
from pathlib import Path

import httpx
import numpy as np
import pandas as pd

from .backtest import buy_and_hold, run, summarize
from .costs import CostModel
from .data.history import load
from .indicators import compute
from .strategy import ml
from .strategy.technical import Params, signals

UNIVERSE = ("BTC-USD", "ETH-USD", "SOL-USD", "LINK-USD", "LTC-USD", "ADA-USD")
START, HOLDOUT = pd.Timestamp("2018-08-01", tz="UTC"), pd.Timestamp("2023-01-01", tz="UTC")
GRID = [Params(n, s, t, tr, r, r) for n, s, t, tr, r in itertools.product(
    ("breakout", "ema_trend", "mean_reversion", "confluence"), (2, 3), (6, 12), (0, 3), (True, False))]
MIN_TRADES = 8


def load_features(refresh=False) -> dict[str, pd.DataFrame]:
    return {p: compute(load(p, 21600, refresh=refresh)) for p in UNIVERSE}


def load_fng(cache=Path("data/history/fng.csv"), refresh=False) -> pd.Series:
    if refresh or not cache.exists():
        d = httpx.get("https://api.alternative.me/fng/", params={"limit": 0}, timeout=20).raise_for_status().json()["data"]
        s = pd.Series({pd.Timestamp(int(r["timestamp"]), unit="s", tz="UTC"): float(r["value"]) for r in d}).sort_index()
        cache.parent.mkdir(parents=True, exist_ok=True)
        s.to_csv(cache)
    s = pd.read_csv(cache, index_col=0, parse_dates=True).iloc[:, 0]
    s.index = s.index + pd.Timedelta(days=1)  # published value only usable the following day
    return s


def pick(feats, start, end) -> Params:
    scored = [(run(feats, p, start=start, end=end).metrics, p) for p in GRID]
    ok = [(m["sharpe"], i, p) for i, (m, p) in enumerate(scored) if m["trades"] >= MIN_TRADES]
    return max(ok, key=lambda z: (z[0], -z[1]))[2]


def bootstrap_expectancy(r: pd.Series, n=5000, seed=0) -> list[float]:
    g = np.random.default_rng(seed)
    means = g.choice(r.to_numpy(), (n, len(r))).mean(axis=1)
    return [round(float(q), 3) for q in np.quantile(means, (0.05, 0.95))]


def regime_table(equity: pd.Series, trades: pd.DataFrame, btc: pd.DataFrame) -> dict:
    m = btc.close.pct_change(360).reindex(equity.index)  # trailing 90 days
    reg = pd.Series(np.select([m > .15, m < -.15], ["bull", "bear"], "sideways"), equity.index)
    r = equity.pct_change().fillna(0)
    b = btc.close.pct_change().reindex(equity.index).fillna(0)
    te = reg.reindex(trades.entry_time).to_numpy() if len(trades) else np.array([])
    return {k: dict(share_of_time_pct=round(100 * float((reg == k).mean()), 1),
                    strategy_return_pct=round(100 * float((1 + r[reg == k]).prod() - 1), 2),
                    btc_return_pct=round(100 * float((1 + b[reg == k]).prod() - 1), 1),
                    trades=int((te == k).sum())) for k in ("bull", "bear", "sideways")}


def main(out=Path("data/research_report.json"), refresh=False) -> dict:
    F, fng = load_features(refresh), load_fng(refresh=refresh)
    end = F["BTC-USD"].index[-1] + pd.Timedelta("1s")
    chosen = pick(F, START, HOLDOUT)
    hold = run(F, chosen, start=HOLDOUT)
    full = run(F, chosen, start=START)
    rep = {
        "generated_at": pd.Timestamp.now("UTC").isoformat(), "data_end": str(F["BTC-USD"].index[-1]),
        "strategy": chosen.version, "params": chosen.__dict__,
        "in_sample": run(F, chosen, start=START, end=HOLDOUT).metrics,
        "holdout": hold.metrics,
        "holdout_expectancy_r_90ci": bootstrap_expectancy(hold.trades.r) if len(hold.trades) else None,
        "full": full.metrics,
        "by_year_pct": {str(y): round(100 * float(g.iloc[-1] / g.iloc[0] - 1), 2) for y, g in full.equity.groupby(full.equity.index.year)},
        "regimes": regime_table(full.equity, full.trades, F["BTC-USD"]),
        "buy_and_hold_holdout": {k: buy_and_hold(x, HOLDOUT, end) for k, x in F.items()},
        "cost_stress_holdout": {n: run(F, chosen, start=HOLDOUT, costs=c, spread=s).metrics for n, c, s in (
            ("sept_2026_tier_0.50/0.90", CostModel(.005, .009, .001), .0005),
            ("base_0.60/1.20", CostModel(), .0005),
            ("taker_entry_1.20/1.20", CostModel(.012, .012, .001), .0005),
            ("wide_spread_and_slippage", CostModel(.006, .012, .005), .003))},
        "grid_holdout_positive": f"{sum(run(F, p, start=HOLDOUT).metrics['return_pct'] > 0 for p in GRID)}/{len(GRID)} configs",
    }
    # Anchored walk-forward: each year uses whatever looked best on all earlier data
    parts, tr, picks, cap = [], [], {}, 50.0
    for y in range(2020, end.year + 1):
        a, b = pd.Timestamp(f"{y}-01-01", tz="UTC"), min(pd.Timestamp(f"{y + 1}-01-01", tz="UTC"), end)
        p = pick(F, START, a)
        r = run(F, p, start=a, end=b, capital=cap)
        cap = float(r.equity.iloc[-1])
        parts.append(r.equity); tr.append(r.trades); picks[str(y)] = p.version
    wf, wt = pd.concat(parts), pd.concat([t for t in tr if len(t)])
    rep["walk_forward"] = summarize(wf, wt) | {"picks": picks, "expectancy_r_90ci": bootstrap_expectancy(wt.r)}
    # Sentiment study: does blocking entries during extreme greed help on pre-holdout data?
    rep["fear_greed_filter_in_sample"] = {str(m): run(F, Params(**{**chosen.__dict__, "fng_max": m}), start=START, end=HOLDOUT, fng=fng).metrics
                                          for m in (70., 80., 90.)}
    # ML study: use scores to filter the same entries and compare with the unfiltered rules
    tab, scores = ml.walk_forward(F, chosen, fng)
    s0 = pd.Timestamp("2020-01-01", tz="UTC")
    btc_ok = F["BTC-USD"].close > F["BTC-USD"].sma200
    base = run(F, chosen, start=s0).metrics
    study = {"baseline_rules": base, "models": {}}
    for m, sc in scores.items():
        sig = {}
        for k, x in F.items():
            s = signals(x, chosen, btc_ok)
            q = sc[k].reindex(x.index, method="ffill", limit=4) if k in sc else pd.Series(np.nan, x.index)
            sig[k] = s.assign(entry=s.entry & (q > 0))
        met, g = run(F, chosen, start=s0, sig=sig).metrics, tab[tab.model == m]
        study["models"][m] = met | {"auc_mean": round(float(g.auc.mean()), 3), "auc_min": round(float(g.auc.min()), 3),
                                    "brier_skill_mean": round(float(g.brier_skill.mean()), 4)}
        study["models"][m]["adopt"] = bool(g.auc.mean() > .55 and g.brier_skill.mean() > 0 and met["sharpe"] > base["sharpe"] and met["trades"] >= 20)
    study["ridge_7d_forecast_ic_by_year"] = [round(float(v), 3) for v in tab[tab.model == "ridge_7d_forecast"].ic]
    rep["ml"] = study
    h, w = rep["holdout"], rep["walk_forward"]
    rep["gate"] = {
        "holdout_positive_expectancy": h["expectancy_r"] > 0,
        "holdout_min_20_trades": h["trades"] >= 20,
        "holdout_drawdown_under_15pct": h["max_drawdown_pct"] > -15,
        "walk_forward_positive_expectancy": w["expectancy_r"] > 0,
        "survives_taker_entry_costs": rep["cost_stress_holdout"]["taker_entry_1.20/1.20"]["expectancy_r"] > 0,
        "expectancy_90ci_above_zero": bool(rep["holdout_expectancy_r_90ci"] and rep["holdout_expectancy_r_90ci"][0] > 0),
    }
    rep["gate_passed"] = all(rep["gate"].values())
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rep, indent=1, default=float))
    full.trades.to_csv(out.with_name("backtest_trades.csv"), index=False)
    full.equity.resample("1D").last().round(4).to_csv(out.with_name("backtest_equity.csv"), header=["equity"])
    return rep


if __name__ == "__main__":
    print(json.dumps(main(), indent=1, default=float))
