"""Rule-based long/flat strategies. Each returns entry/exit booleans per bar."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class Params:
    name: str = "breakout"       # breakout | ema_trend | mean_reversion | confluence
    stop_atr: float = 2.5        # initial stop, in daily ATRs
    target_atr: float = 10.0     # take-profit, in daily ATRs
    trail_atr: float = 0.0       # chandelier trail in daily ATRs; 0 disables
    regime: bool = True          # own market above its 200-day average
    btc_filter: bool = True      # BTC above its 200-day average
    fng_max: float = 101.0       # block entries when Fear & Greed is above this

    @property
    def version(self) -> str:
        h = hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()[:8]
        return f"{self.name}-{h}"


def votes(x: pd.DataFrame) -> pd.DataFrame:
    """Independent technical confirmations used by `confluence` and by explanations."""
    return pd.DataFrame({
        "ema9>ema21": x.ema9 > x.ema21,
        "sma50>sma200": x.sma50 > x.sma200,
        "macd>signal": x.macd_hist > 0,
        "price>vwap": x.close > x.vwap,
        "rsi 50-75": x.rsi_fast.between(50, 75),
        "volume rising": x.vol_ratio > 1,
        "20d breakout": x.close > x.res20,
        "above mid-Bollinger": x.close > x.bb_mid,
    })


def signals(x: pd.DataFrame, p: Params, btc_ok: pd.Series | None = None,
            fng: pd.Series | None = None) -> pd.DataFrame:
    if p.name == "breakout":
        entry, exit_ = x.close > x.res20, x.close < x.sup10
        score = x.ret30 / x.vol_base
    elif p.name == "ema_trend":
        up = (x.ema9 > x.ema21) & (x.macd_hist > 0)
        entry, exit_ = up & ~up.shift(fill_value=False), x.ema9 < x.ema21
        score = x.ret30 / x.vol_base
    elif p.name == "mean_reversion":
        entry, exit_ = (x.close < x.bb_low) & (x.rsi_fast < 30), x.close > x.bb_mid
        score = -x.rsi_fast
    elif p.name == "confluence":
        n = votes(x).sum(axis=1)
        entry, exit_ = (n >= 7) & (n.shift() < 7), n <= 2
        score = n + x.ret30 / x.vol_base / 100
    else:
        raise ValueError(f"unknown strategy {p.name}")
    ready = x.sma200.notna() & x.atr_d.notna()
    allow = ready & (x.vol_now < 2.5 * x.vol_base)          # abnormal-volatility guard
    if p.regime:
        allow &= x.close > x.sma200
    if p.btc_filter and btc_ok is not None:
        allow &= btc_ok.astype(float).reindex(x.index, method="ffill") == 1
    if p.fng_max <= 100:
        # Missing sentiment blocks entries: absence of data is not a green light.
        f = fng.reindex(x.index, method="ffill") if fng is not None else pd.Series(np.nan, x.index)
        allow &= f <= p.fng_max
    return pd.DataFrame({"entry": entry & allow, "exit": exit_ & ready, "score": score}, index=x.index)
