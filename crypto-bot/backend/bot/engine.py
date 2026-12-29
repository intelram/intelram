"""Trading engine: one state machine for paper and live.

`acct` (cash, position, contributed capital) is a single database row, so every fill updates cash
and position atomically. Order ids are saved before sending, so a crash never causes a resend.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid

import pandas as pd

from .broker.base import BrokerError, Order, Spec
from .config import BAR, FX_PRODUCT, PRODUCTS, Settings
from .costs import CostModel, plan_trade
from .data import providers as P
from .data.aggregator import MarketData
from .data.http import ProviderDown
from .db import DB
from .evaluate import Registry, review
from .gate import authorized
from .indicators import compute, detect
from .risk import Risk
from .strategy.technical import signals, votes

ENTRY_WINDOW = 1800       # seconds after a bar closes during which its signal may be traded
NS = uuid.UUID("6f1d0c1e-7f7c-4c0e-9c55-0f7a7f0e4b11")


class Engine:
    def __init__(self, db: DB, s: Settings, md: MarketData, broker, reg: Registry):
        self.db, self.s, self.md, self.b, self.reg = db, s, md, broker, reg
        self.risk = Risk(db, s)
        self.state: dict = {"mode": s.mode, "status": "starting"}
        self.signals: dict = {}
        self.specs: dict[str, Spec] = {}
        self.fees = CostModel()
        self.fx = 0.0
        self._t = dict.fromkeys(("ctx", "slow", "rec", "eq"), 0.0)
        self._mismatch = 0
        self._ctx: asyncio.Task | None = None

    # --- account ---
    @property
    def acct(self) -> dict | None:
        return self.db.get(f"acct:{self.s.mode}")

    def save(self, a: dict) -> None:
        self.db.put(f"acct:{self.s.mode}", a)

    def cid(self, *parts) -> str:
        return str(uuid.uuid5(NS, ":".join(map(str, (self.s.mode, *parts)))))

    async def open_paper_account(self) -> None:
        """Paper capital pays the same one-off CAD to USDC conversion a real account would."""
        q = await self.md.quote(FX_PRODUCT)
        cad = self.s.capital_cad
        self.save(dict(contributed_cad=cad, cash=cad / q.ask / (1 + self.fees.maker), realized_cad=0.0, pos=None, opened=time.time()))
        self.db.event("info", "account", f"Paper account opened with {cad:.2f} CAD at {q.ask} CAD/USDC")

    # --- main loop ---
    async def run(self) -> None:
        stream = asyncio.create_task(self.md.stream())
        try:
            while True:
                t = time.monotonic()
                try:
                    await self.tick()
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    # Unknown fault: exchange-side protection stays in place, new entries stop.
                    self.db.event("error", "tick", f"{type(e).__name__}: {e}")
                    self.state["status"] = "degraded"
                    if not isinstance(e, (ProviderDown, BrokerError)):
                        self.risk.halt("internal_error", f"{type(e).__name__}: {e}")
                await asyncio.sleep(max(0.2, self.s.tick_seconds - (time.monotonic() - t)))
        finally:
            stream.cancel()

    async def tick(self) -> None:
        now = time.time()
        if now - self._t["slow"] > 3600 or not self.specs:
            try:
                self.fees = await self.b.costs()
                allp = await P.coinbase_products(self.md.h)
                self.specs = {p: Spec.parse(allp[p]) for p in PRODUCTS if p in allp}
                self._t["slow"] = now
            except (ProviderDown, BrokerError):
                if not self.specs:                            # cached specs are enough to manage a position
                    raise
        if now - self._t["ctx"] > 300 and (self._ctx is None or self._ctx.done()):
            self._t["ctx"] = now
            self._ctx = asyncio.create_task(self.md.refresh_context())   # slow feeds never delay order management
        if self.acct is None:
            if self.s.mode != "paper":
                self.state["status"] = "awaiting_funding"
                return
            await self.open_paper_account()
        await self.manage()
        await self.mark(now)
        if self.s.mode == "live" and now - self._t["rec"] > 60:
            self._t["rec"] = now
            await self.reconcile()
        await self.on_bar(now)
        self.state["status"] = "halted" if self.risk.halts() else "running"

    # --- valuation ---
    async def mark(self, now: float) -> None:
        q = await self.md.quote(FX_PRODUCT)
        self.fx = q.mid
        a = self.acct
        pos, unreal, value = a["pos"], 0.0, 0.0
        if pos and pos["phase"] != "entry":
            left, bid = pos["qty"] - pos["sold"], (await self.md.quote(pos["product"])).bid
            value = left * bid * (1 - self.fees.taker)
            unreal = value + pos["proceeds"] - pos["cost"]
        eq = (a["cash"] + value) * self.fx
        day = self.risk.observe(eq, now)
        self.state.update(ts=now, equity_cad=eq, cash_usdc=a["cash"], cash_cad=a["cash"] * self.fx, invested_cad=value * self.fx,
                          contributed_cad=a["contributed_cad"], realized_cad=a["realized_cad"], unrealized_cad=unreal * self.fx,
                          net_cad=eq - a["contributed_cad"], usdc_cad=self.fx, position=pos, **day)
        if now - self._t["eq"] > 300:
            self._t["eq"] = now
            self.db.x("INSERT INTO equity VALUES(?,?,?,?,?)", now, self.s.mode, eq, a["realized_cad"], unreal * self.fx)

    async def reconcile(self) -> None:
        a, bal = self.acct, await self._api(self.b.balances())
        pos, bad = a["pos"], []
        if bal.get("USDC", 0) < a["cash"] * .999 - .01 and not (pos and pos["phase"] == "entry"):
            bad.append("USDC balance is below the bot ledger")
        if pos and pos["phase"] == "open" and bal.get(pos["product"].split("-")[0], 0) < (pos["qty"] - pos["sold"]) * .999:
            bad.append("position is smaller than the bot ledger")
        self._mismatch = self._mismatch + 1 if bad else 0
        if self._mismatch >= 3:      # tolerate settlement lag
            self.risk.halt("reconciliation", "; ".join(bad))

    async def _api(self, coro):
        try:
            r = await coro
        except BrokerError as e:
            self.risk.failure(False, str(e))
            raise
        self.risk.failure(True)
        return r

    # --- order lifecycle ---
    async def _send(self, cid: str, product: str, kind: str, call, detail=None) -> Order:
        """Record intent, look for an existing order with this id, and only then send."""
        known = self.db.x("SELECT 1 FROM orders WHERE client_id=?", cid)
        if known:
            o = await self._api(self.b.find(cid, product))
            if o:
                return o
        self.db.save_order(cid, self.s.mode, product, kind, "INTENT", detail=detail)
        try:
            o = await self._api(call())
        except BrokerError as e:
            self.db.save_order(cid, self.s.mode, product, kind, "ERROR", detail={"error": str(e)[:200]})
            raise
        self.db.save_order(cid, self.s.mode, product, kind, o.status, o.id, detail)
        return o

    async def _poll(self, oid: str, cid: str, product: str, kind: str) -> Order:
        o = await self._api(self.b.get(oid))
        self.db.save_order(cid, self.s.mode, product, kind, o.status, oid, dict(filled=o.filled_qty, price=o.avg_price, fees=o.fees))
        return o

    async def manage(self) -> None:
        a = self.acct
        pos = a["pos"]
        if not pos:
            if self.db.get("flatten"):
                self.db.put("flatten", False)
            return
        if pos["phase"] == "entry":
            await self._manage_entry(a, pos)
            a = self.acct
            pos = a["pos"]
        if pos and pos["phase"] == "open" and self.db.get("flatten"):
            pos.update(phase="exiting", reason="emergency")
            self.save(a)
        if pos and pos["phase"] == "open":
            await self._manage_open(a, pos)
            a = self.acct
            pos = a["pos"]
        if pos and pos["phase"] == "exiting":
            await self._manage_exit(a, pos)

    async def _manage_entry(self, a, pos) -> None:
        now, prod = time.time(), pos["product"]
        if not pos["order_id"]:                              # crashed or timed out while sending
            o = await self._api(self.b.find(pos["cid"], prod))
            if o is None:
                if now - pos["placed"] > 120:
                    a["pos"] = None
                    self.save(a)
                return
            pos["order_id"] = o.id
            self.save(a)
        o = await self._poll(pos["order_id"], pos["cid"], prod, "entry")
        if o.filled_qty and not pos.get("first_fill"):
            pos["first_fill"] = now
            self.save(a)
        partial_wait = o.filled_qty * o.avg_price > self.specs[prod].min_quote * 1.2 and now - pos.get("first_fill", now) > 60
        if not o.done:
            if now > pos["expires"] or partial_wait or self.risk.halts() or self.db.get("flatten"):
                await self._api(self.b.cancel(o.id))         # outcome is read back on the next tick
            return
        if o.filled_qty <= 0:
            a["pos"] = None
            self.save(a)
            self.db.event("info", "entry", f"{prod} bid ended {o.status} without a fill")
            return
        cost = o.filled_qty * o.avg_price + o.fees
        a["cash"] -= cost
        pos.update(phase="open", qty=o.filled_qty, entry_px=o.avg_price, cost=cost, fees=o.fees, opened=now, sold=0.0, proceeds=0.0,
                   exit_value=0.0, stop=pos["plan"]["stop"], target=pos["plan"]["target"], peak=o.avg_price, seq=0, protect_id="", tries=0,
                   risk=pos["plan"]["max_loss"] * o.filled_qty / pos["plan"]["qty"])
        self.save(a)
        self.db.event("info", "entry", f"Bought {o.filled_qty} {prod} at {o.avg_price}")

    def _book_exit(self, a, pos, o: Order) -> None:
        """Credit a finished exit order exactly once (caller clears its id in the same save)."""
        if o.filled_qty:
            net = o.filled_qty * o.avg_price - o.fees
            a["cash"] += net
            pos["sold"] += o.filled_qty
            pos["proceeds"] += net
            pos["exit_value"] += o.filled_qty * o.avg_price
            pos["fees"] += o.fees

    def _left(self, pos) -> tuple[str, bool]:
        spec = self.specs[pos["product"]]
        q = spec.qty(pos["qty"] - pos["sold"])
        last = pos["entry_px"]
        return q, float(q) <= 0 or float(q) * last < spec.min_quote * 1.02 or float(q) < spec.min_base

    async def _manage_open(self, a, pos) -> None:
        prod, spec = pos["product"], self.specs[pos["product"]]
        qty, dust = self._left(pos)
        if dust:
            return self._close(a, pos)
        if not pos["protect_id"]:
            cid = self.cid(pos["cid"], "protect", pos["seq"], pos["tries"])
            try:
                o = await self._send(cid, prod, "protect", lambda: self.b.sell_bracket(cid, spec, qty, spec.price(pos["stop"]), spec.price(pos["target"])))
            except BrokerError as e:
                if not getattr(e, "ambiguous", False):        # ambiguous: retry the same id, never a second order
                    pos["tries"] += 1
                if pos["tries"] >= 3:                         # never hold an unprotected position
                    pos.update(phase="exiting", reason="unprotected")
                self.save(a)
                self.db.event("error", "protect", f"{prod}: {e}")
                return
            pos.update(protect_id=o.id, protect_cid=cid, tries=0)
            self.save(a)
        o = await self._poll(pos["protect_id"], pos["protect_cid"], prod, "protect")
        if o.done:
            pos["protect_id"] = ""
            pos["seq"] += 1
            if o.filled_qty:
                pos["reason"] = "target" if o.avg_price > pos["entry_px"] and o.avg_price >= pos["target"] * .995 else "stop"
            self._book_exit(a, pos, o)
            self.save(a)
            if self._left(pos)[1]:
                self._close(a, pos)
            return
        q = await self.md.quote(prod)
        if q.bid < pos["stop"] * .99:                         # exchange stop should have fired: act ourselves
            pos.update(phase="exiting", reason="stop")
            self.save(a)
            return
        trail = pos["trail_atr"] * pos["atr_d"]
        if trail:
            pos["peak"] = max(pos["peak"], q.bid)
            new = pos["peak"] - trail
            if new > pos["stop"] * 1.005:                     # cancel, confirm, then replace higher
                pos["stop"] = new
                self.save(a)
                await self._api(self.b.cancel(o.id))
            else:
                self.save(a)

    async def _manage_exit(self, a, pos) -> None:
        prod, spec = pos["product"], self.specs[pos["product"]]
        if pos["protect_id"]:
            o = await self._poll(pos["protect_id"], pos["protect_cid"], prod, "protect")
            if not o.done:
                await self._api(self.b.cancel(o.id))
                o = await self._poll(pos["protect_id"], pos["protect_cid"], prod, "protect")
                if not o.done:
                    return
            pos["protect_id"] = ""
            pos["seq"] += 1
            self._book_exit(a, pos, o)
            self.save(a)
        if pos.get("exit_id"):
            o = await self._poll(pos["exit_id"], pos["exit_cid"], prod, "exit")
            if not o.done:
                return
            pos["exit_id"] = ""
            pos["seq"] += 1
            self._book_exit(a, pos, o)
            self.save(a)
        qty, dust = self._left(pos)
        if dust:
            return self._close(a, pos)
        cid = self.cid(pos["cid"], "exit", pos["seq"], pos["tries"])
        try:
            o = await self._send(cid, prod, "exit", lambda: self.b.sell_market(cid, spec, qty))
        except BrokerError as e:
            if not getattr(e, "ambiguous", False):
                pos["tries"] += 1
            self.save(a)
            raise
        pos.update(exit_id=o.id, exit_cid=cid, tries=0)
        self.save(a)
        await self._manage_exit(a, pos) if o.done else None

    def _close(self, a, pos) -> None:
        if pos["sold"] <= 0:                                  # nothing sellable was ever held
            exit_px = 0.0
        else:
            exit_px = pos["exit_value"] / pos["sold"]
        pnl = pos["proceeds"] - pos["cost"]
        fx = self.fx or 1.0
        r = pnl / pos["risk"]
        reason = pos.get("reason") or "dust"
        a["realized_cad"] += pnl * fx
        a["pos"] = None
        with self.db.lock:
            self.db.x("BEGIN")
            self.db.x("""INSERT INTO trades(mode,strategy,product,opened,closed,qty,entry,exit,fees,pnl_usdc,pnl_cad,r,reason,context,review)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", self.s.mode, pos["strategy"], pos["product"], pos["opened"], time.time(),
                      pos["qty"], pos["entry_px"], exit_px, pos["fees"], pnl, pnl * fx, r, reason,
                      json.dumps(pos["context"]), json.dumps(review(pos, exit_px, pnl, r, reason)))
            self.save(a)
            self.db.x("COMMIT")
        self.db.event("info", "exit", f"Closed {pos['product']} ({reason}): {pnl * fx:+.2f} CAD, {r:+.2f}R")

    # --- decisions ---
    async def on_bar(self, now: float) -> None:
        bar = int(now) // BAR * BAR
        key = f"last_bar:{self.s.mode}"
        if (self.db.get(key) == bar and self.signals) or now - bar < 20:
            return
        done = self.db.get(key) == bar                        # restarted mid-bar: display only
        p, _ = self.reg.active()
        feats, errors = {}, {}
        for prod in PRODUCTS:
            try:
                feats[prod] = compute(await P.coinbase_candles(self.md.h, prod))
            except ProviderDown as e:
                errors[prod] = str(e)
        if "BTC-USDC" not in feats or (errors and now - bar < 300):
            return                                            # retry; BTC drives the market filter
        btc = feats["BTC-USDC"]
        btc_ok = btc.close > btc.sma200
        a, cands, rows = self.acct, [], {}
        held = a["pos"]["product"] if a["pos"] and a["pos"]["phase"] != "entry" else None
        for prod, x in feats.items():
            sg, last, v = signals(x, p, btc_ok).iloc[-1], x.iloc[-1], votes(x).iloc[-1]
            if x.index[-1].timestamp() + BAR != bar:
                errors[prod] = "latest bar missing"
                continue
            row = dict(price=float(last.close), action="NO TRADE", conditions=detect(last), score=float(sg.score) if pd.notna(sg.score) else 0.0,
                       signal_strength=f"{int(v.sum())}/{len(v)} technical confirmations", confirmations={k: bool(b) for k, b in v.items()},
                       reasons=self.explain(last, btc.iloc[-1], sg, p), blockers=[], atr_d=float(last.atr_d),
                       rsi=float(last.rsi_fast), strategy=p.version)
            if prod == held:
                row["action"] = "SELL" if sg.exit else "HOLD"
            elif sg.entry:
                cands.append(prod)
            rows[prod] = row
        for prod, e in errors.items():
            rows[prod] = dict(action="NO TRADE", reasons=[f"No reliable data: {e}"], blockers=["bad_data"], conditions=[], price=None, strategy=p.version)
        if held and rows.get(held, {}).get("action") == "SELL" and not done and a["pos"]["phase"] == "open":
            a["pos"].update(phase="exiting", reason="signal")
            self.save(a)
        for prod in sorted(cands, key=lambda k: -rows[k]["score"]):
            row = rows[prod]
            if done or now - bar > ENTRY_WINDOW:
                row["blockers"] = ["signal_expired"]
            else:
                await self.try_enter(prod, row, p, bar)
            if row["action"] == "BUY":
                break
        self.signals = rows
        for prod, row in rows.items():
            if not done:
                self.db.x("INSERT INTO decisions(ts,mode,product,action,detail) VALUES(?,?,?,?,?)", now, self.s.mode, prod, row["action"], json.dumps(row))
        self.db.put(key, bar)

    @staticmethod
    def explain(x, btc, sg, p) -> list[str]:
        out = [f"Price {x.close:.6g} is {'above' if x.close > x.sma200 else 'below'} its 200-day average {x.sma200:.6g}",
               f"BTC is {'above' if btc.close > btc.sma200 else 'below'} its 200-day average ({btc.close / btc.sma200 - 1:+.1%})"]
        if p.name == "breakout":
            out.append(f"Price {'broke' if x.close > x.res20 else 'has not broken'} the 20-day high {x.res20:.6g}")
            out.append(f"Exit level (10-day low) is {x.sup10:.6g}")
        if not x.vol_now < 2.5 * x.vol_base:
            out.append("Volatility is abnormal, so entries are blocked")
        out.append("All entry rules met" if sg.entry else "Entry rules not met")
        return out

    async def try_enter(self, prod: str, row: dict, p, bar: int) -> None:
        a, spec = self.acct, self.specs.get(prod)
        q, bad = await self.md.verify(prod)
        news = self.md.context.get("news", {})
        if news.get("veto"):
            bad.append("news_veto")
        if self.s.mode == "live" and not authorized(self.db, p.version):
            bad.append("live_authorization_missing")          # revoked, or the strategy changed while running
        if spec is None or not spec.tradable:
            bad.append("product_not_tradable")
        if q is None or spec is None:
            row["blockers"] = bad
            return
        entry = float(spec.price(min(q.bid, row["price"])))
        plan = plan_trade(entry=entry, stop=entry - p.stop_atr * row["atr_d"], target=entry + p.target_atr * row["atr_d"], spread=q.spread,
                          equity=self.state["equity_cad"] / self.fx, cash=a["cash"], risk_pct=self.s.risk_pct, costs=self.fees,
                          min_notional=max(self.s.min_notional, spec.min_quote * 1.5), min_rr=self.s.min_rr)
        if not plan.ok:
            bad.append(plan.reason)
        bad += self.risk.blocks(ledger=a, open_position=a["pos"] is not None, notional_cad=plan.notional * self.fx,
                                max_loss_cad=plan.max_loss * self.fx, equity_cad=self.state["equity_cad"])
        try:                                                  # validate the real balance immediately before ordering
            if (await self._api(self.b.balances())).get("USDC", 0) < plan.notional * (1 + self.fees.maker):
                bad.append("insufficient_usdc")
        except BrokerError:
            bad.append("balance_unavailable")
        cid = self.cid(prod, bar, "entry")
        if self.db.x("SELECT 1 FROM orders WHERE client_id=?", cid):
            bad.append("duplicate_order")
        row["plan"], row["blockers"] = plan.__dict__, bad
        if bad:
            return
        a["pos"] = dict(phase="entry", product=prod, cid=cid, order_id="", placed=time.time(), expires=bar + BAR, plan=plan.__dict__,
                        strategy=p.version, trail_atr=p.trail_atr, atr_d=row["atr_d"],
                        context=dict(conditions=row["conditions"], reasons=row["reasons"], confirmations=row["confirmations"], rsi=row["rsi"],
                                     fear_greed=self.md.context.get("fear_greed"), market=self.md.context.get("global"), news_score=news.get("score")))
        self.save(a)
        try:
            o = await self._send(cid, prod, "entry", lambda: self.b.buy_limit(cid, spec, spec.qty(plan.qty), spec.price(plan.entry)), plan.__dict__)
        except BrokerError as e:
            if not getattr(e, "ambiguous", False):            # definite rejection: nothing exists to manage
                a["pos"] = None
                self.save(a)
            row["blockers"] = [f"order_failed: {e}"]
            return
        a["pos"]["order_id"] = o.id
        self.save(a)
        row["action"] = "BUY"
        self.db.event("info", "entry", f"Bid {plan.notional:.2f} USDC of {prod} at {plan.entry}")

    # --- operator controls ---
    def emergency_stop(self, flatten: bool) -> None:
        self.db.event("critical", "emergency_stop", "flatten" if flatten else "halt entries")
        self.risk.halt("emergency_stop", "operator request")
        if flatten:
            self.db.put("flatten", True)
