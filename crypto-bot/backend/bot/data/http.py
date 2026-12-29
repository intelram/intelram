"""Shared async HTTP client: host allowlist, throttling, TTL cache, circuit breaker."""
from __future__ import annotations

import asyncio
import time
from urllib.parse import urlsplit

import httpx

# Minimum seconds between requests per host; set well inside published free limits.
HOSTS = {
    "api.coinbase.com": 0.15, "api.exchange.coinbase.com": 0.2, "api.kraken.com": 1.0, "api.coingecko.com": 12.0,
    "api.alternative.me": 2.0, "stablecoins.llama.fi": 2.0, "blockchain.info": 10.0, "www.bankofcanada.ca": 2.0,
    "data-api.binance.vision": 0.5, "cointelegraph.com": 5.0, "www.coindesk.com": 5.0, "decrypt.co": 5.0,
    "www.federalreserve.gov": 5.0,
}
MAX_BYTES = 8_000_000


class ProviderDown(Exception):
    pass


class Http:
    def __init__(self, client: httpx.AsyncClient | None = None):
        self.c = client or httpx.AsyncClient(timeout=10, follow_redirects=False,
                                             headers={"User-Agent": "crypto-bot/1.0", "Cache-Control": "no-cache"})
        self.cache: dict = {}
        self.locks = {h: asyncio.Lock() for h in HOSTS}
        self.last = dict.fromkeys(HOSTS, 0.0)
        self.health = {h: dict(ok=None, fails=0, until=0.0, last_ok=0.0, error="") for h in HOSTS}

    async def get(self, url: str, params: dict | None = None, ttl: float = 0, text=False):
        u = urlsplit(url)
        host = u.hostname or ""
        if u.scheme != "https" or host not in HOSTS:
            raise ProviderDown(f"host not allowed: {host}")
        key = (url, tuple(sorted((params or {}).items())))
        hit = self.cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        h = self.health[host]
        async with self.locks[host]:
            hit = self.cache.get(key)
            if hit and time.time() - hit[0] < ttl:
                return hit[1]
            if time.time() < h["until"]:
                raise ProviderDown(f"{host} circuit open: {h['error']}")
            await asyncio.sleep(max(0.0, self.last[host] + HOSTS[host] - time.monotonic()))
            self.last[host] = time.monotonic()
            try:
                async with self.c.stream("GET", url, params=params) as r:
                    if r.status_code != 200:
                        raise ProviderDown(f"HTTP {r.status_code}")
                    body = bytearray()
                    async for chunk in r.aiter_bytes():
                        body += chunk
                        if len(body) > MAX_BYTES:
                            raise ProviderDown("response too large")
                import json
                out = bytes(body) if text else json.loads(body)
            except (httpx.HTTPError, ProviderDown, ValueError) as e:
                h["fails"] += 1
                h.update(ok=False, error=f"{type(e).__name__}: {e}"[:160],
                         until=time.time() + min(600, 5 * 2 ** min(h["fails"], 7)) if h["fails"] >= 3 else 0)
                raise ProviderDown(f"{host}: {e}") from e
            h.update(ok=True, fails=0, until=0.0, last_ok=time.time(), error="")
        if ttl:
            if len(self.cache) > 500:
                self.cache.clear()
            self.cache[key] = (time.time(), out)
        return out
