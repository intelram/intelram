"""Download and cache historical candles from Coinbase Exchange public data.

USDC books on Coinbase are aliases of the USD books (`BTC-USDC.alias == BTC-USD`), so
USD history is the correct history for the USDC pairs the bot trades.
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pandas as pd

URL = "https://api.exchange.coinbase.com/products/{pid}/candles"
MAX_BARS = 300
COLS = ["time", "low", "high", "open", "close", "volume"]


def _page(client: httpx.Client, pid: str, gran: int, start: int) -> list:
    params = {"granularity": gran, "start": start, "end": start + gran * (MAX_BARS - 1)}
    for attempt in range(5):
        try:
            r = client.get(URL.format(pid=pid), params=params)
            if r.status_code == 200:
                return r.json()
            if r.status_code not in (429, 500, 502, 503, 504):
                r.raise_for_status()
        except httpx.TransportError:
            if attempt == 4:
                raise
        time.sleep(1.5 ** attempt)
    raise RuntimeError(f"Coinbase history unavailable for {pid}")


def download(pid: str, gran: int, start: str) -> pd.DataFrame:
    t0, now = int(pd.Timestamp(start, tz="UTC").timestamp()), int(time.time())
    starts = range(t0 - t0 % gran, now, gran * MAX_BARS)
    with httpx.Client(timeout=20) as c, ThreadPoolExecutor(3) as ex:
        rows = [r for page in ex.map(lambda s: _page(c, pid, gran, s), starts) for r in page]
    df = pd.DataFrame(rows, columns=COLS).drop_duplicates("time").sort_values("time")
    df = df[df["time"] + gran <= now]  # only completed bars
    df.index = pd.to_datetime(df.pop("time"), unit="s", utc=True)
    return df[["open", "high", "low", "close", "volume"]].astype(float)


def load(pid: str, gran: int, start: str = "2018-01-01", cache: Path = Path("data/history"),
         refresh: bool = False) -> pd.DataFrame:
    """Load candles from the CSV cache, downloading on a miss. `pid` may be a -USDC pair."""
    pid = pid.replace("-USDC", "-USD")
    path = cache / f"{pid}_{gran}.csv"
    if refresh or not path.exists():
        cache.mkdir(parents=True, exist_ok=True)
        download(pid, gran, start).to_csv(path)
    return pd.read_csv(path, index_col=0, parse_dates=True)
