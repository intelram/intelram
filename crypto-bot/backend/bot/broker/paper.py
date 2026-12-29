"""Paper broker: real quotes, simulated fills, same interface and state machine as live.

A resting bid fills only when the ask trades down *through* it, so queue position is never assumed.
"""
from __future__ import annotations

import dataclasses

from ..costs import CostModel
from ..db import DB
from .base import BrokerError, Order, Spec

KEY = "paper_orders"


class PaperBroker:
    def __init__(self, db: DB, quote, costs: CostModel = CostModel()):
        self.db, self.quote, self.c = db, quote, costs

    async def costs(self) -> CostModel:
        return self.c

    async def balances(self) -> dict[str, float]:
        """Paper balances mirror the ledger, so reconciliation has something real to check."""
        b = {"USDC": self.db.get("acct:paper", {}).get("cash", 0.0)}
        for o in self.db.get(KEY, {}).values():
            b[o["base"]] = b.get(o["base"], 0.0) + (1 if o["side"] == "BUY" else -1) * o["filled_qty"]
        return b

    def _put(self, o: dict) -> Order:
        d = self.db.get(KEY, {})
        d[o["id"]] = o
        self.db.put(KEY, d)
        return self._view(o)

    @staticmethod
    def _view(o: dict) -> Order:
        return Order(**{f.name: o[f.name] for f in dataclasses.fields(Order)})

    async def _new(self, cid, spec, side, kind, qty, **kw) -> Order:
        d = self.db.get(KEY, {})
        if cid in d:                                 # idempotent, like client_order_id on Coinbase
            return self._view(d[cid])
        return self._put(dict(id=cid, client_id=cid, status="OPEN", filled_qty=0.0, avg_price=0.0, fees=0.0,
                              product=spec.product, base=spec.product.split("-")[0], side=side, kind=kind, qty=float(qty), **kw))

    async def buy_limit(self, client_id, spec, qty, price) -> Order:
        q = await self.quote(spec.product)
        if float(price) >= q.ask:
            raise BrokerError("post-only order would cross the book")
        return await self._new(client_id, spec, "BUY", "limit", qty, price=float(price))

    async def sell_bracket(self, client_id, spec, qty, stop, target) -> Order:
        return await self._new(client_id, spec, "SELL", "bracket", qty, stop=float(stop), target=float(target))

    async def sell_market(self, client_id, spec, qty) -> Order:
        q = await self.quote(spec.product)
        await self._new(client_id, spec, "SELL", "market", qty)
        return self._fill(self.db.get(KEY)[client_id], q.bid * (1 - self.c.slippage), self.c.taker)

    def _fill(self, o: dict, px: float, fee: float) -> Order:
        if o["status"] != "OPEN":
            return self._view(o)
        return self._put(o | dict(status="FILLED", filled_qty=o["qty"], avg_price=px, fees=o["qty"] * px * fee))

    async def cancel(self, order_id) -> None:
        o = self.db.get(KEY, {}).get(order_id)
        if o and o["status"] == "OPEN":
            self._put(o | dict(status="CANCELLED"))

    async def get(self, order_id) -> Order:
        o = self.db.get(KEY, {}).get(order_id)
        if o is None:
            raise BrokerError("unknown order")
        if o["status"] == "OPEN":
            q = await self.quote(o["product"])
            if o["kind"] == "limit" and q.ask < o["price"]:
                return self._fill(o, o["price"], self.c.maker)
            if o["kind"] == "bracket" and q.bid <= o["stop"]:
                return self._fill(o, q.bid * (1 - self.c.slippage), self.c.taker)
            if o["kind"] == "bracket" and q.bid >= o["target"]:
                return self._fill(o, o["target"], self.c.taker)
        return self._view(o)

    async def find(self, client_id, product) -> Order | None:
        o = self.db.get(KEY, {}).get(client_id)
        return self._view(o) if o else None
