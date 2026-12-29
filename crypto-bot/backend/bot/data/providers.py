"""Free public providers. Every response is parsed into validated numbers; no provider can trade."""
from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime

import pandas as pd
from defusedxml import ElementTree

from ..config import BAR
from .http import Http, ProviderDown

CB = "https://api.coinbase.com/api/v3/brokerage/market"
KRAKEN = {"BTC-USDC": ("XBTUSD", "XXBTZUSD"), "ETH-USDC": ("ETHUSD", "XETHZUSD"), "SOL-USDC": ("SOLUSD",) * 2,
          "LINK-USDC": ("LINKUSD",) * 2, "LTC-USDC": ("LTCUSD", "XLTCZUSD"), "ADA-USDC": ("ADAUSD",) * 2,
          "USDC-USD": ("USDCUSD",) * 2, "USDC-CAD": ("USDCCAD",) * 2}
GECKO = {"BTC-USDC": "bitcoin", "ETH-USDC": "ethereum", "SOL-USDC": "solana", "LINK-USDC": "chainlink",
         "LTC-USDC": "litecoin", "ADA-USDC": "cardano", "USDC-USD": "usd-coin"}
RSS = {"cointelegraph": "https://cointelegraph.com/rss", "decrypt": "https://decrypt.co/feed",
       "coindesk": "https://www.coindesk.com/arc/outboundfeeds/rss/",
       "federal_reserve": "https://www.federalreserve.gov/feeds/press_monetary.xml"}


def num(v, lo=0.0, hi=1e15) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError) as e:
        raise ProviderDown(f"not a number: {str(v)[:30]!r}") from e
    if not math.isfinite(f) or not lo < f < hi:
        raise ProviderDown(f"value out of range: {f}")
    return f


@dataclass(frozen=True)
class Quote:
    product: str
    bid: float
    ask: float
    ts: float
    bid_depth: float = 0.0   # quote currency resting within 0.5% of mid
    ask_depth: float = 0.0

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2

    @property
    def spread(self) -> float:
        return (self.ask - self.bid) / self.mid


def _guard(fn):
    async def wrapped(*a, **k):
        try:
            return await fn(*a, **k)
        except (KeyError, IndexError, TypeError, AttributeError, ValueError) as e:
            raise ProviderDown(f"{fn.__name__}: malformed response ({type(e).__name__})") from e
    wrapped.__name__ = fn.__name__
    return wrapped


@_guard
async def coinbase_book(h: Http, product: str) -> Quote:
    b = (await h.get(f"{CB}/product_book", {"product_id": product, "limit": 100}))["pricebook"]
    if b["product_id"] != product:
        raise ProviderDown("product mismatch")
    bids, asks = ([(num(r["price"]), num(r["size"])) for r in b[s]] for s in ("bids", "asks"))
    bid, ask = bids[0][0], asks[0][0]
    if bid >= ask:
        raise ProviderDown("crossed book")
    mid = (bid + ask) / 2
    return Quote(product, bid, ask, pd.Timestamp(b["time"]).timestamp(),
                 sum(p * s for p, s in bids if p > mid * .995), sum(p * s for p, s in asks if p < mid * 1.005))


@_guard
async def coinbase_products(h: Http) -> dict[str, dict]:
    d = await h.get(f"{CB}/products", {"product_type": "SPOT", "get_all_products": "true"}, ttl=3600)
    return {p["product_id"]: p for p in d["products"]}


@_guard
async def coinbase_candles(h: Http, product: str, bars: int = 1000) -> pd.DataFrame:
    """Completed 6-hour bars, validated for freshness and gaps."""
    pid, now, rows = product.replace("-USDC", "-USD"), int(time.time()), []
    cur = now - now % BAR
    for end in range(cur, cur - bars * BAR, -300 * BAR):
        rows += await h.get(f"https://api.exchange.coinbase.com/products/{pid}/candles",
                            {"granularity": BAR, "start": end - 300 * BAR, "end": end - BAR}, ttl=60)
    df = pd.DataFrame(rows, columns=["time", "low", "high", "open", "close", "volume"]).astype(float)
    df = df.drop_duplicates("time").sort_values("time")
    df = df[df.time + BAR <= now]
    if len(df) < bars * .9 or df.time.iloc[-1] < cur - BAR:
        raise ProviderDown(f"{product}: candles incomplete or stale")
    if not ((df.low > 0) & (df.high >= df[["open", "close"]].max(axis=1)) & (df.low <= df[["open", "close"]].min(axis=1))).all():
        raise ProviderDown(f"{product}: inconsistent candles")
    df.index = pd.to_datetime(df.pop("time"), unit="s", utc=True)
    return df[["open", "high", "low", "close", "volume"]]


@_guard
async def kraken_prices(h: Http) -> dict[str, float]:
    d = await h.get("https://api.kraken.com/0/public/Ticker", {"pair": ",".join(v[0] for v in KRAKEN.values())}, ttl=10)
    if d.get("error"):
        raise ProviderDown(str(d["error"])[:100])
    out = {}
    for ours, names in KRAKEN.items():
        r = next((d["result"][n] for n in reversed(names) if n in d["result"]), None)
        if r:
            out[ours] = (num(r["a"][0]) + num(r["b"][0])) / 2
    return out


@_guard
async def gecko_prices(h: Http) -> dict[str, dict]:
    d = await h.get("https://api.coingecko.com/api/v3/simple/price", {
        "ids": ",".join(GECKO.values()), "vs_currencies": "usd", "include_market_cap": "true", "include_last_updated_at": "true"}, ttl=120)
    return {k: dict(price=num(d[g]["usd"]), market_cap=num(d[g]["usd_market_cap"]), ts=num(d[g]["last_updated_at"]))
            for k, g in GECKO.items() if g in d}


@_guard
async def gecko_global(h: Http) -> dict:
    d = (await h.get("https://api.coingecko.com/api/v3/global", ttl=1800))["data"]
    return dict(btc_dominance=num(d["market_cap_percentage"]["btc"], 0, 100), total_market_cap_usd=num(d["total_market_cap"]["usd"]),
                market_cap_change_24h=num(d["market_cap_change_percentage_24h_usd"], -100, 1000))


@_guard
async def fear_greed(h: Http) -> dict:
    r = (await h.get("https://api.alternative.me/fng/", {"limit": 1}, ttl=1800))["data"][0]
    return dict(value=num(r["value"], -1, 101), label=re.sub(r"[^A-Za-z ]", "", r["value_classification"])[:20], ts=num(r["timestamp"]))


@_guard
async def stablecoin_flow(h: Http) -> dict:
    d = await h.get("https://stablecoins.llama.fi/stablecoincharts/all", ttl=21600)
    a, b = (num(d[i]["totalCirculatingUSD"]["peggedUSD"]) for i in (-1, -8))
    return dict(stablecoin_supply_usd=a, change_7d_pct=100 * (a / b - 1))


@_guard
async def blockchain_btc_cad(h: Http) -> float:
    return num((await h.get("https://blockchain.info/ticker", ttl=60))["CAD"]["last"])


@_guard
async def boc_usdcad(h: Http) -> float:
    d = await h.get("https://www.bankofcanada.ca/valet/observations/FXUSDCAD/json", {"recent": 1}, ttl=21600)
    return num(d["observations"][-1]["FXUSDCAD"]["v"], .5, 3)


@_guard
async def binance_price(h: Http, product: str) -> float:
    """Off by default: Binance does not serve Canada. Enable only if permitted where you are."""
    d = await h.get("https://data-api.binance.vision/api/v3/ticker/bookTicker", {"symbol": product.replace("-USDC", "USDC")}, ttl=10)
    return (num(d["bidPrice"]) + num(d["askPrice"])) / 2


@_guard
async def headlines(h: Http, source: str) -> list[dict]:
    raw = await h.get(RSS[source], ttl=900, text=True)
    try:
        root = ElementTree.fromstring(raw.lstrip(b"\xef\xbb\xbf \r\n"))
    except Exception as e:  # defusedxml raises several unrelated types for hostile XML
        raise ProviderDown(f"{source}: bad XML ({type(e).__name__})") from e
    out = []
    for it in root.iter("item"):
        try:
            ts = parsedate_to_datetime((it.findtext("pubDate") or "").strip()).timestamp()
        except (ValueError, TypeError):
            continue
        title = re.sub(r"<[^>]*>|[\x00-\x1f\x7f]", " ", it.findtext("title") or "").strip()[:200]
        if title:
            out.append(dict(source=source, title=title, ts=ts))
    return out[:60]
