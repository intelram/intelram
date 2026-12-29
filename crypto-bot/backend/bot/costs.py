"""Pre-trade economics: every order must pass `plan_trade` before it can exist."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CostModel:
    maker: float = 0.0060      # conservative entry-tier fallbacks; live mode reads the
    taker: float = 0.0120      # account's real tier from /transaction_summary
    slippage: float = 0.0010   # per market-style fill


@dataclass(frozen=True)
class TradePlan:
    ok: bool
    reason: str
    entry: float
    stop: float
    target: float
    notional: float = 0.0      # quote currency
    qty: float = 0.0
    fees: float = 0.0          # entry + exit at target
    spread_cost: float = 0.0
    slippage_cost: float = 0.0
    max_loss: float = 0.0      # at the stop, all costs included
    net_profit: float = 0.0    # at the target, all costs included
    rr: float = 0.0


def plan_trade(*, entry: float, stop: float, target: float, spread: float, equity: float, cash: float,
               risk_pct: float, costs: CostModel, min_notional: float, min_rr: float) -> TradePlan:
    """Size from the stop distance *plus* round-trip costs, then test net reward vs risk.

    Entry is a resting maker order; both exits are costed as taker with slippage.
    """
    def no(reason: str, **kw) -> TradePlan:
        return TradePlan(False, reason, entry, stop, target, **kw)

    if not (0 < stop < entry < target) or equity <= 0 or cash <= 0 or spread < 0:
        return no("invalid_prices_or_balance")
    exit_cost = costs.taker + costs.slippage + spread / 2
    loss = 1 - stop / entry * (1 - exit_cost) + costs.maker     # per unit of notional
    gain = target / entry * (1 - exit_cost) - 1 - costs.maker
    rr = gain / loss
    notional = min(equity * risk_pct / loss, cash / (1 + costs.maker) * 0.995)
    kw = dict(notional=notional, qty=notional / entry, rr=rr, max_loss=notional * loss,
              net_profit=notional * gain, spread_cost=notional * spread / 2,
              slippage_cost=notional * costs.slippage,
              fees=notional * (costs.maker + target / entry * costs.taker))
    if notional < min_notional:
        return no("exchange_minimum_would_exceed_risk_limit", **kw)
    if gain <= 0:
        return no("costs_exceed_expected_gain", **kw)
    if rr < min_rr:
        return no("net_reward_to_risk_too_low", **kw)
    return TradePlan(True, "ok", entry, stop, target, **kw)
