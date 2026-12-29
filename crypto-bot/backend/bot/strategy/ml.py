"""Machine-learning research. Models must beat the rule-based baseline out of sample to ship.

Label: would a trade opened at this bar with the strategy's own stop/target geometry have
closed at a net profit within 30 days? The output is a score, NOT a probability of profit.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier, RandomForestClassifier
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.metrics import brier_score_loss, roc_auc_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from ..costs import CostModel
from .technical import Params

HORIZON = 120  # bars (30 days)
MODELS = {
    "logistic": lambda: make_pipeline(StandardScaler(), LogisticRegression(max_iter=500)),
    "random_forest": lambda: RandomForestClassifier(200, max_depth=5, min_samples_leaf=50, n_jobs=4, random_state=0),
    "gradient_boosting": lambda: HistGradientBoostingClassifier(max_depth=3, learning_rate=0.03, max_iter=150,
                                                                min_samples_leaf=100, l2_regularization=5, random_state=0),
}


def features(x: pd.DataFrame, btc: pd.DataFrame, fng: pd.Series | None) -> pd.DataFrame:
    b = btc.reindex(x.index)
    f = pd.DataFrame({
        "ret1": x.ret1, "ret7": x.ret7, "ret30": x.ret30, "rsi": x.rsi, "rsi_fast": x.rsi_fast,
        "ema_gap": x.ema9 / x.ema21 - 1, "sma_gap": x.sma50 / x.sma200 - 1, "px_sma200": x.close / x.sma200 - 1,
        "macd": x.macd_hist / x.atr_d, "bb": (x.close - x.bb_mid) / (x.bb_up - x.bb_low),
        "vwap": x.close / x.vwap - 1, "vol_ratio": x.vol_ratio, "vol_now": x.vol_now / x.vol_base,
        "atr": x.atr_d / x.close, "res_gap": x.close / x.res20 - 1,
        "btc_ret7": b.ret7, "btc_ret30": b.ret30, "btc_sma": b.close / b.sma200 - 1,
    })
    if fng is not None:
        f["fng"] = fng.reindex(x.index, method="ffill")
    return f


def labels(x: pd.DataFrame, p: Params, costs: CostModel = CostModel(), spread: float = 0.0005) -> pd.Series:
    """1 if the hypothetical trade nets a profit, 0 if not, NaN while the outcome is unknown."""
    h, l, c, a = (x[k].to_numpy() for k in ("high", "low", "close", "atr_d"))
    hurdle = costs.maker + costs.taker + costs.slippage + spread
    y = np.full(len(x), np.nan)
    for i in range(len(x) - HORIZON):
        if np.isnan(a[i]):
            continue
        s, t = c[i] - p.stop_atr * a[i], c[i] + p.target_atr * a[i]
        w = slice(i + 1, i + 1 + HORIZON)
        hs, ht = l[w] <= s, h[w] >= t
        si, ti = (int(np.argmax(z)) if z.any() else HORIZON for z in (hs, ht))
        if si == ti == HORIZON:
            y[i] = c[i + HORIZON] / c[i] - 1 > hurdle
        else:
            y[i] = ti < si
    return pd.Series(y, x.index)


def walk_forward(feats: dict[str, pd.DataFrame], p: Params, fng: pd.Series | None,
                 years=range(2020, 2027)) -> tuple[pd.DataFrame, dict[str, dict[str, pd.Series]]]:
    """Yearly refits with a purge gap of one label horizon. Returns metrics and OOS scores."""
    btc = feats["BTC-USD"]
    X = pd.concat({k: features(x, btc, fng).iloc[::4] for k, x in feats.items()}).dropna()
    y = pd.concat({k: labels(x, p) for k, x in feats.items()}).reindex(X.index)
    fwd = pd.concat({k: x.close.shift(-28) / x.close - 1 for k, x in feats.items()}).reindex(X.index)
    t = X.index.get_level_values(1)
    purge = pd.Timedelta(hours=6 * HORIZON)
    rows, scores = [], {m: {} for m in MODELS}
    for yr in years:
        a, b = pd.Timestamp(f"{yr}-01-01", tz="UTC"), pd.Timestamp(f"{yr + 1}-01-01", tz="UTC")
        tr = (t < a - purge) & y.notna().to_numpy()
        te = (t >= a) & (t < b)
        lab = te & y.notna().to_numpy()
        if tr.sum() < 500 or lab.sum() < 100:
            continue
        base = float(y[tr].mean())
        for m, make in MODELS.items():
            clf = make().fit(X[tr], y[tr])
            s = pd.Series(clf.predict_proba(X[te])[:, 1], X.index[te])
            for k in s.index.get_level_values(0).unique():
                scores[m].setdefault(k, []).append(s.loc[k] - base)
            pr = s[y[te].notna().to_numpy()]
            rows.append(dict(model=m, year=yr, auc=roc_auc_score(y[lab], pr),
                             brier_skill=1 - brier_score_loss(y[lab], pr) / brier_score_loss(y[lab], np.full(lab.sum(), base))))
        ok = te & fwd.notna().to_numpy()
        rg = make_pipeline(StandardScaler(), Ridge(100)).fit(X[tr], fwd[tr].clip(-.5, .5))
        ic = np.corrcoef(pd.Series(rg.predict(X[ok])).rank(), fwd[ok].rank())[0, 1]
        rows.append(dict(model="ridge_7d_forecast", year=yr, ic=ic))
    return pd.DataFrame(rows), {m: {k: pd.concat(v) for k, v in d.items()} for m, d in scores.items()}
