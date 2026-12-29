from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Protocol

from ..costs import CostModel

FINAL = {"FILLED", "CANCELLED", "EXPIRED", "FAILED"}


class BrokerError(Exception):
    """The request definitely had no effect, or its state could not be established."""


@dataclass(frozen=True)
class Spec:
    product: str
    base_increment: str
    price_increment: str
    min_quote: float
    min_base: float
    tradable: bool

    def qty(self, v: float) -> str:
        return self._q(v, self.base_increment, ROUND_DOWN)

    def price(self, v: float) -> str:
        return self._q(v, self.price_increment, ROUND_HALF_UP)

    @staticmethod
    def _q(v, inc, mode) -> str:
        i = Decimal(inc)
        return format((Decimal(repr(float(v))) / i).to_integral_value(mode) * i, "f")

    @classmethod
    def parse(cls, p: dict) -> "Spec":
        off = any(p.get(k) for k in ("is_disabled", "trading_disabled", "cancel_only", "view_only", "auction_mode"))
        return cls(p["product_id"], p["base_increment"], p["price_increment"], float(p["quote_min_size"]),
                   float(p["base_min_size"]), p.get("status") == "online" and not off)


@dataclass(frozen=True)
class Order:
    id: str
    client_id: str
    status: str                 # OPEN | FILLED | CANCELLED | EXPIRED | FAILED | PENDING ...
    filled_qty: float = 0.0
    avg_price: float = 0.0
    fees: float = 0.0           # quote currency

    @property
    def done(self) -> bool:
        return self.status in FINAL


class Broker(Protocol):
    async def costs(self) -> CostModel: ...
    async def balances(self) -> dict[str, float]: ...
    async def buy_limit(self, client_id: str, spec: Spec, qty: str, price: str) -> Order: ...
    async def sell_bracket(self, client_id: str, spec: Spec, qty: str, stop: str, target: str) -> Order: ...
    async def sell_market(self, client_id: str, spec: Spec, qty: str) -> Order: ...
    async def cancel(self, order_id: str) -> None: ...
    async def get(self, order_id: str) -> Order: ...
    async def find(self, client_id: str, product: str) -> Order | None: ...
