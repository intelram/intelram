"""Central market-data engine: WebSocket first, REST fallback, cross-checked before use."""
from __future__ import annotations

import asyncio
import json
import statistics
import time

import websockets

from ..config import FX_PRODUCT, PRODUCTS, Settings
from ..strategy.sentiment import analyse
from . import providers as P
from .http import Http, ProviderDown

WS_URL = "wss://advanced-trade-ws.coinbase.com"


class MarketData:
    def __init__(self, s: Settings, http: Http | None = None):
        self.s, self.h = s, http or Http()
        self.quotes: dict[str, P.Quote] = {}
        self.context: dict = {}
        self.ws_ok = False
        self.ws_last = 0.0

    # --- streaming ---
    def on_message(self, raw: str) -> None:
        m = json.loads(raw)
        self.ws_last = time.time()
        if m.get("channel") != "ticker":
            return
        ts = P.pd.Timestamp(m["timestamp"]).timestamp()
        for e in m.get("events", []):
            for t in e.get("tickers", []):
                pid = t["product_id"]
                # Coinbase reports the aliased USD book name for USDC subscriptions
                pid = pid if pid == FX_PRODUCT else pid.replace("-USDC", "-USD").replace("-USD", "-USDC")
                bid, ask = P.num(t["best_bid"]), P.num(t["best_ask"])
                if pid in (*PRODUCTS, FX_PRODUCT) and bid < ask:
                    self.quotes[pid] = P.Quote(pid, bid, ask, ts)

    async def stream(self) -> None:
        delay = 1
        while True:
            try:
                async with websockets.connect(WS_URL, max_size=2 ** 20, open_timeout=10) as w:
                    for ch in ("ticker", "heartbeats"):
                        await w.send(json.dumps({"type": "subscribe", "product_ids": [*PRODUCTS, FX_PRODUCT], "channel": ch}))
                    while True:
                        self.on_message(await asyncio.wait_for(w.recv(), 15))
                        self.ws_ok, delay = True, 1
            except asyncio.CancelledError:
                raise
            except Exception:  # any stream fault means reconnect; REST covers the gap
                self.ws_ok = False
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    # --- quotes ---
    async def quote(self, product: str) -> P.Quote:
        """Latest quote no older than max_quote_age, or ProviderDown."""
        q = self.quotes.get(product)
        # A quiet market sends no ticks; heartbeats prove the stream (and so the quote) is current
        if q and self.ws_ok and time.time() - self.ws_last < 5 and time.time() - q.ts < 60:
            return q
        q = await P.coinbase_book(self.h, product)
        if abs(time.time() - q.ts) > self.s.max_quote_age:
            raise ProviderDown(f"{product}: quote is {time.time() - q.ts:.0f}s old")
        self.quotes[product] = q
        return q

    async def references(self, product: str) -> dict[str, float]:
        out, now = {}, time.time()

        async def add(name, coro, pick):
            try:
                v = pick(await coro)
                if v:
                    out[name] = v
            except ProviderDown:
                pass
        jobs = [add("kraken", P.kraken_prices(self.h), lambda d: d.get(product)),
                add("coingecko", P.gecko_prices(self.h),
                    lambda d: d[product]["price"] if product in d and now - d[product]["ts"] < 600 else None)]
        if self.s.enable_binance:
            jobs.append(add("binance", P.binance_price(self.h, product), lambda v: v))
        await asyncio.gather(*jobs)
        return out

    async def verify(self, product: str) -> tuple[P.Quote | None, list[str]]:
        """Fresh full-book quote plus every reason it must not be traded on."""
        try:
            q = await P.coinbase_book(self.h, product)
        except ProviderDown as e:
            return None, [f"coinbase_unavailable: {e}"]
        bad = []
        if abs(time.time() - q.ts) > self.s.max_quote_age:
            bad.append("stale_quote")
        if q.spread > self.s.max_spread:
            bad.append(f"spread_too_wide_{q.spread:.2%}")
        if min(q.bid_depth, q.ask_depth) < self.s.min_depth:
            bad.append("liquidity_too_thin")
        refs = await self.references(product)
        if not refs:
            bad.append("no_independent_price")
        elif abs(q.mid / statistics.median(refs.values()) - 1) > self.s.max_divergence:
            bad.append("price_sources_disagree")
        peg = await self.references("USDC-USD")
        if not peg or any(abs(v - 1) > .01 for v in peg.values()):
            bad.append("usdc_peg_unverified")
        return q, bad

    async def refresh_context(self) -> dict:
        """Slow-moving context for display, explanations and the news veto."""
        names = {"global": P.gecko_global(self.h), "fear_greed": P.fear_greed(self.h), "stablecoins": P.stablecoin_flow(self.h),
                 "market_caps": P.gecko_prices(self.h), "btc_cad_blockchain": P.blockchain_btc_cad(self.h),
                 "boc_usdcad": P.boc_usdcad(self.h), **{f"rss:{s}": P.headlines(self.h, s) for s in P.RSS}}
        res = dict(zip(names, await asyncio.gather(*names.values(), return_exceptions=True)))
        good = {k: v for k, v in res.items() if not isinstance(v, BaseException)}
        news = [i for k, v in good.items() if k.startswith("rss:") for i in v]
        crypto_feeds = sum(k.startswith("rss:") and "federal" not in k for k in good)
        self.context = {k: v for k, v in good.items() if not k.startswith("rss:")} | {
            "news": analyse(news) | {"available": crypto_feeds > 0}, "updated": time.time()}
        return self.context
