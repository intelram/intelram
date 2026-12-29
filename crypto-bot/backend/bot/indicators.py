"""Causal technical indicators. Row t only uses data up to and including bar t."""
from __future__ import annotations

import numpy as np
import pandas as pd

BARS_PER_DAY = 4  # the bot runs on 6-hour bars


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False, min_periods=n).mean()


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    out = 100 - 100 / (1 + up / dn.replace(0, np.nan))
    return out.mask((dn == 0) & (up > 0), 100.0).mask((dn == 0) & (up == 0), 50.0)


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    pc = df["close"].shift()
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False, min_periods=n).mean()


def vwap(df: pd.DataFrame, n: int) -> pd.Series:
    tp = (df["high"] + df["low"] + df["close"]) / 3
    return (tp * df["volume"]).rolling(n).sum() / df["volume"].rolling(n).sum().replace(0, np.nan)


def compute(df: pd.DataFrame) -> pd.DataFrame:
    """All indicators. Windows quoted in days are scaled to 6-hour bars."""
    d, c = BARS_PER_DAY, df["close"]
    o = df.copy()
    o["ema9"], o["ema21"] = ema(c, 9 * d), ema(c, 21 * d)
    o["sma50"], o["sma200"] = c.rolling(50 * d).mean(), c.rolling(200 * d).mean()
    o["macd"] = ema(c, 12 * d) - ema(c, 26 * d)
    o["macd_signal"] = ema(o["macd"].dropna(), 9 * d).reindex(o.index)
    o["macd_hist"] = o["macd"] - o["macd_signal"]
    o["rsi"], o["rsi_fast"] = rsi(c, 14 * d), rsi(c, 14)
    mid, sd = c.rolling(20 * d).mean(), c.rolling(20 * d).std(ddof=0)
    o["bb_mid"], o["bb_up"], o["bb_low"] = mid, mid + 2 * sd, mid - 2 * sd
    o["atr"] = atr(df, 14)                       # one 6-hour bar's range
    o["atr_d"] = o["atr"] * np.sqrt(d)           # scaled to one day
    o["vwap"] = vwap(df, 20 * d)
    o["vol_ratio"] = df["volume"].rolling(d).mean() / df["volume"].rolling(20 * d).mean().replace(0, np.nan)
    # Support/resistance: prior extremes, shifted so the current bar can break them
    o["res20"], o["res55"] = (df["high"].rolling(n * d).max().shift() for n in (20, 55))
    o["sup10"], o["sup20"] = (df["low"].rolling(n * d).min().shift() for n in (10, 20))
    r = np.log(c).diff()
    o["vol_now"] = r.rolling(2 * d).std() * np.sqrt(365 * d)
    o["vol_base"] = r.rolling(60 * d).std() * np.sqrt(365 * d)
    o["ret1"], o["ret7"], o["ret30"] = (c.pct_change(n * d) for n in (1, 7, 30))
    return o


def detect(row: pd.Series) -> list[str]:
    """Human-readable market conditions for the latest bar."""
    out = []
    if row.close > row.sma200 and row.ema9 > row.ema21:
        out.append("bullish_trend")
    if row.close < row.sma200 and row.ema9 < row.ema21:
        out.append("bearish_trend")
    if row.close > row.res20:
        out.append("breakout")
    if row.close < row.sup20:
        out.append("breakdown")
    if (row.close > row.sma200) != (row.ema9 > row.ema21):
        out.append("possible_reversal")
    if abs(row.ret1) > 3 * row.vol_base / np.sqrt(365):
        out.append("sudden_move")
    if row.vol_ratio > 2:
        out.append("unusual_volume")
    if row.vol_now > 2.5 * row.vol_base:
        out.append("abnormal_volatility")
    return out
