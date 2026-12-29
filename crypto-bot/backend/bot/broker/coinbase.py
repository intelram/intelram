"""Coinbase Advanced Trade adapter (official SDK). Only spot orders and reads are exposed:
there is deliberately no transfer, withdrawal, deposit, margin, convert or futures call here."""
from __future__ import annotations

import asyncio
import json
import os
import stat
import time

import requests
from coinbase.rest import RESTClient

from ..costs import CostModel
from .base import BrokerError, Order, Spec


def in_container_secret(path: str) -> bool:
    return os.path.dirname(os.path.realpath(path)) == "/run/secrets" and os.path.exists("/.dockerenv")


def load_client(key_file: str) -> RESTClient:
    """Key material is read from a private file, never from argv, the database or the API."""
    if not key_file or not os.path.isfile(key_file):
        raise BrokerError("COINBASE_KEY_FILE is not set or does not exist")
    # Compose secrets sit in a single-user container, and Docker Desktop cannot carry over Windows
    # permissions (they show as 777), so the mode is only meaningful outside that mount.
    if os.name == "posix" and not in_container_secret(key_file) and os.stat(key_file).st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise BrokerError("key file must be private: chmod 600")
    with open(key_file) as f:
        k = json.load(f)
    name = k.get("name") or k.get("id")               # ECDSA files use "name", Ed25519 files "id"
    if not name or not k.get("privateKey"):
        raise BrokerError("key file must contain name (or id) and privateKey")
    return RESTClient(api_key=name, api_secret=k["privateKey"], timeout=10)


class CoinbaseBroker:
    def __init__(self, client: RESTClient):
        self.c = client

    async def _call(self, fn, *a, **k) -> dict:
        try:
            r = await asyncio.to_thread(fn, *a, **k)
        except requests.HTTPError as e:
            code = e.response.status_code if e.response is not None else 0
            err = BrokerError(f"HTTP {code}")
            err.ambiguous = code >= 500 or code in (0, 408, 429)
            raise err from None          # drop the chained request, which carries the bearer token
        except requests.RequestException as e:
            err = BrokerError(type(e).__name__)
            err.ambiguous = True
            raise err from None
        return r.to_dict() if hasattr(r, "to_dict") else r

    # --- reads ---
    async def permissions(self) -> dict:
        return await self._call(self.c.get_api_key_permissions)

    async def costs(self) -> CostModel:
        t = (await self._call(self.c.get_transaction_summary))["fee_tier"]
        m, k = float(t["maker_fee_rate"]), float(t["taker_fee_rate"])
        if not (0 <= m < .05 and 0 < k < .05):
            raise BrokerError("implausible fee tier")
        return CostModel(maker=m, taker=k)

    async def balances(self) -> dict[str, float]:
        out, cur = {}, None
        for _ in range(20):
            r = await self._call(self.c.get_accounts, limit=250, **({"cursor": cur} if cur else {}))
            for a in r["accounts"]:
                v = float(a["available_balance"]["value"]) + float((a.get("hold") or {}).get("value", 0))
                out[a["currency"]] = out.get(a["currency"], 0.0) + v
            cur = r.get("cursor")
            if not r.get("has_next") or not cur:
                return out
        raise BrokerError("too many account pages")

    async def spec(self, product: str) -> Spec:
        return Spec.parse(await self._call(self.c.get_product, product))

    @staticmethod
    def _order(o: dict) -> Order:
        return Order(o["order_id"], o.get("client_order_id", ""), o["status"], float(o.get("filled_size") or 0),
                     float(o.get("average_filled_price") or 0), float(o.get("total_fees") or 0))

    async def get(self, order_id) -> Order:
        return self._order((await self._call(self.c.get_order, order_id))["order"])

    async def find(self, client_id, product) -> Order | None:
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3 * 86400))
        r = await self._call(self.c.list_orders, product_ids=[product], start_date=since, limit=250)
        return next((self._order(o) for o in r.get("orders", []) if o.get("client_order_id") == client_id), None)

    # --- writes ---
    async def _place(self, fn, cid, spec: Spec, *a, **k) -> Order:
        try:
            r = await self._call(fn, cid, spec.product, *a, **k)
        except BrokerError as e:
            if not getattr(e, "ambiguous", False):
                raise
            # The order may exist. Never resend: look it up by client id instead.
            await asyncio.sleep(2)
            o = await self.find(cid, spec.product)
            if o:
                return o
            raise
        if not r.get("success"):
            e = r.get("error_response") or {}
            raise BrokerError(f"rejected: {e.get('error') or e.get('preview_failure_reason') or 'unknown'}"[:200])
        oid = (r.get("success_response") or {}).get("order_id") or r.get("order_id")
        return Order(oid, cid, "PENDING")

    async def buy_limit(self, client_id, spec, qty, price) -> Order:
        return await self._place(self.c.limit_order_gtc_buy, client_id, spec, qty, price, post_only=True)

    async def buy_ioc(self, client_id, spec, qty, price) -> Order:
        return await self._place(self.c.limit_order_ioc_buy, client_id, spec, qty, price)

    async def sell_bracket(self, client_id, spec, qty, stop, target) -> Order:
        """Take-profit and stop live on the exchange, so protection survives a bot outage."""
        return await self._place(self.c.trigger_bracket_order_gtc_sell, client_id, spec, qty, target, stop)

    async def sell_market(self, client_id, spec, qty) -> Order:
        return await self._place(self.c.market_order_sell, client_id, spec, base_size=qty)

    async def cancel(self, order_id) -> None:
        await self._call(self.c.cancel_orders, [order_id])   # success is confirmed by polling get()
