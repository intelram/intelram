import asyncio
import json
import time

import numpy as np
import pandas as pd
import pytest
import requests

from bot import backtest, config, engine as eng_mod
from bot.broker.base import BrokerError, Order, Spec
from bot.broker.coinbase import CoinbaseBroker, load_client
from bot.broker.paper import PaperBroker
from bot.config import AUTH_PHRASE, BAR, PRODUCTS, Settings
from bot.costs import CostModel, plan_trade
from bot.data import providers as P
from bot.data.aggregator import MarketData
from bot.data.http import Http, ProviderDown
from bot.db import DB
from bot.engine import Engine
from bot.evaluate import Registry, performance
from bot.gate import checklist, require_live
from bot.indicators import compute, rsi
from bot.risk import Risk, day_start
from bot.strategy.sentiment import analyse
from bot.strategy.technical import Params, signals

run = asyncio.run
SPEC = Spec("BTC-USDC", "0.00000001", "0.01", 1.0, 1e-8, True)


def bars(n=1200, seed=1, drift=0.0005):
    g = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(g.normal(drift, .01, n)))
    o = np.r_[100, c[:-1]]
    i = pd.date_range("2024-01-01", periods=n, freq="6h", tz="UTC")
    return pd.DataFrame(dict(open=o, high=np.maximum(o, c) * 1.004, low=np.minimum(o, c) * .996, close=c, volume=g.uniform(1, 2, n)), i)


# ---------- sizing and costs ----------
def plan(**k):
    d = dict(entry=100, stop=90, target=140, spread=.0005, equity=35, cash=35, risk_pct=.01, costs=CostModel(), min_notional=1.5, min_rr=1.5)
    return plan_trade(**(d | k))


def test_loss_at_stop_including_costs_never_exceeds_risk():
    p = plan()
    assert p.ok and p.max_loss == pytest.approx(.35)
    c = CostModel()
    out = p.qty * 90 * (1 - c.taker - c.slippage - .00025)
    assert p.notional * (1 + c.maker) - out == pytest.approx(.35, rel=1e-6)


@pytest.mark.parametrize("k,why", [
    (dict(target=101), "costs_exceed_expected_gain"), (dict(target=108), "net_reward_to_risk_too_low"),
    (dict(min_notional=10), "exchange_minimum_would_exceed_risk_limit"), (dict(stop=101), "invalid_prices_or_balance"),
    (dict(cash=0), "invalid_prices_or_balance")])
def test_plan_refusals(k, why):
    assert (plan(**k).ok, plan(**k).reason) == (False, why)


def test_position_never_exceeds_cash():
    p = plan(stop=99.9, cash=5)
    assert p.notional * 1.006 <= 5


def test_env_cannot_raise_hard_limits(monkeypatch):
    for k, v in dict(CAPITAL_CAD="51", RISK_PER_TRADE="0.02", DAILY_LOSS_CAD="5").items():
        monkeypatch.setenv(k, v)
        with pytest.raises(ValueError):
            Settings()
        monkeypatch.delenv(k)


# ---------- signals and backtest ----------
def test_indicators_and_signals_have_no_lookahead():
    df = bars()
    full, cut = compute(df), compute(df.iloc[:1000])
    pd.testing.assert_frame_equal(full.iloc[:1000], cut)
    for n in ("breakout", "ema_trend", "mean_reversion", "confluence"):
        p = Params(n, btc_filter=False)
        pd.testing.assert_frame_equal(signals(full, p).iloc[:1000], signals(cut, p))


def test_live_window_reproduces_backtest_signals():
    """1000 live bars must give the same decision as full history (EMA warm-up is long enough)."""
    df = bars(3000)
    a, b = signals(compute(df), Params(btc_filter=False)), signals(compute(df.iloc[-1000:]), Params(btc_filter=False))
    assert (a[["entry", "exit"]].iloc[-50:] == b[["entry", "exit"]].iloc[-50:]).all().all()


def test_rsi_bounds():
    s = pd.Series(np.arange(1., 60))
    assert rsi(s).iloc[-1] == 100


def test_backtest_accounting_and_stop_loss_size():
    r = backtest.run({"BTC-USD": compute(bars(4000, 3))}, Params(btc_filter=False))
    assert len(r.trades) and r.equity.iloc[-1] == pytest.approx(50 + r.trades.pnl.sum(), abs=1.0)
    st = r.trades[r.trades.reason == "stop"]
    assert (st.r > -1.35).all()


def test_missing_sentiment_blocks_a_sentiment_strategy():
    assert not signals(compute(bars()), Params(btc_filter=False, fng_max=80), fng=None).entry.any()


# ---------- risk ----------
@pytest.fixture
def db():
    return DB(":memory:")


L = dict(contributed_cad=50.0, cash=34.0)


def test_risk_requires_baseline_and_locks_after_daily_loss(db):
    r = Risk(db, Settings())
    now = day_start() + 40000
    assert "no_daily_baseline" in r.blocks(ledger=L, open_position=False, now=now)
    r.observe(50, now)
    assert r.blocks(ledger=L, open_position=False, equity_cad=50, now=now) == []
    r.observe(48.99, now)
    r.observe(50.5, now)                                    # a bounce does not unlock the day
    assert "daily_loss_lockout" in r.blocks(ledger=L, open_position=False, now=now)
    r.observe(49, now + 86400)
    assert r.blocks(ledger=L, open_position=False, equity_cad=49, now=now + 86400) == []


def test_risk_blocks(db):
    r = Risk(db, Settings())
    r.observe(50)
    b = r.blocks(ledger=L | {"contributed_cad": 51}, open_position=True, notional_cad=51, max_loss_cad=1.2, equity_cad=50)
    assert {"position_already_open", "contributed_capital_over_cap", "position_over_capital_cap", "risk_per_trade_exceeded",
            "trade_could_breach_daily_loss_limit"} <= set(b)


def test_drawdown_and_api_failure_halts_persist(db):
    r = Risk(db, Settings())
    r.observe(50)
    r.observe(39.9)
    for _ in range(3):
        r.failure(False, "x")
    assert set(Risk(db, Settings()).halts()) == {"max_drawdown", "api_failure"}


# ---------- engine scenarios ----------
class FakeMD:
    def __init__(self):
        self.bid, self.bad, self.context, self.h, self.quotes, self.ws_ok = 100.0, [], {}, None, {}, True

    async def quote(self, p):
        return P.Quote(p, 1.40, 1.40001, time.time()) if p == "USDC-CAD" else P.Quote(p, self.bid, self.bid + .01, time.time(), 1e6, 1e6)

    async def verify(self, p):
        return await self.quote(p), list(self.bad)

    async def refresh_context(self):
        return {}


def make(db, broker=None, trail=0.0):
    s, md = Settings(), FakeMD()
    b = broker or PaperBroker(db, md.quote)
    e = Engine(db, s, md, b, Registry(db))
    e.specs = {p: Spec(p, "0.00000001", "0.01", 1.0, 1e-8, True) for p in PRODUCTS}
    db.put("acct:paper", dict(contributed_cad=50.0, cash=35.0, realized_cad=0.0, pos=None, opened=0))
    run(e.mark(time.time()))
    e.p = Params(**{**e.reg.active()[0].__dict__, "trail_atr": trail})
    return e, md, b


ROW = dict(price=100.0, atr_d=4.0, conditions=[], reasons=[], confirmations={}, rsi=60.0)


def enter(e, row=None, product="BTC-USDC", bar=None):
    row = dict(ROW) if row is None else row
    run(e.try_enter(product, row, e.p, bar or int(time.time()) // BAR * BAR))
    return row


def test_full_cycle_target(db):
    e, md, b = make(db)
    assert enter(e)["action"] == "BUY"
    run(e.manage())
    assert e.acct["pos"]["phase"] == "entry"                # touching the bid is not a fill
    md.bid = 99.9
    run(e.manage())
    pos = e.acct["pos"]
    assert pos["phase"] == "open" and pos["protect_id"]     # protected in the same tick as the fill
    md.bid = 149
    run(e.manage())
    t = db.x("SELECT * FROM trades")[0]
    a = e.acct
    assert a["pos"] is None and t["reason"] == "target" and t["pnl_usdc"] > 0
    assert a["cash"] == pytest.approx(35 + t["pnl_usdc"])
    assert performance(db, "paper")["wins"] == 1


def test_stop_loss_costs_about_one_r(db):
    e, md, b = make(db)
    enter(e)
    md.bid = 99.9
    run(e.manage())
    md.bid = 87.99
    run(e.manage())
    t = db.x("SELECT * FROM trades")[0]
    assert t["reason"] == "stop" and -1.05 < t["r"] < -.95 and t["pnl_cad"] > -.55


def test_unfilled_entry_expires(db):
    e, md, b = make(db)
    enter(e)
    a = e.acct
    a["pos"]["expires"] = 0
    e.save(a)
    run(e.manage())
    run(e.manage())
    assert e.acct["pos"] is None and e.acct["cash"] == 35


def test_same_bar_cannot_enter_twice_and_one_position_only(db):
    e, md, b = make(db)
    enter(e)
    assert "position_already_open" in enter(e, product="ETH-USDC")["blockers"]
    a = e.acct
    a["pos"] = None
    e.save(a)
    assert "duplicate_order" in enter(e)["blockers"]


def test_bad_data_news_and_halt_block_entry(db):
    e, md, b = make(db)
    md.bad = ["price_sources_disagree"]
    md.context = {"news": {"veto": True}}
    e.emergency_stop(False)
    assert {"price_sources_disagree", "news_veto", "halted:emergency_stop"} <= set(enter(e)["blockers"])
    assert e.acct["pos"] is None


def test_emergency_flatten(db):
    e, md, b = make(db)
    enter(e)
    md.bid = 99.9
    run(e.manage())
    e.emergency_stop(True)
    run(e.manage())
    assert e.acct["pos"] is None and db.x("SELECT reason FROM trades")[0]["reason"] == "emergency"
    run(e.manage())
    assert db.get("flatten") is False


def test_trailing_stop_only_rises(db):
    e, md, b = make(db, trail=2.0)
    enter(e)
    md.bid = 99.9
    run(e.manage())
    md.bid = 120
    run(e.manage())
    run(e.manage())
    pos = e.acct["pos"]
    assert pos["stop"] == 112 and pos["protect_id"]
    md.bid = 115
    run(e.manage())
    assert e.acct["pos"]["stop"] == 112


class Scripted:
    """Broker whose orders are driven by the test."""
    def __init__(self):
        self.orders, self.log, self.fail = {}, [], {}

    async def costs(self):
        return CostModel()

    async def balances(self):
        return {"USDC": 1000.0, "BTC": 10.0}

    async def _new(self, kind, cid, qty):
        self.log.append((kind, cid, qty))
        if kind in self.fail:
            raise self.fail[kind]
        self.orders[cid] = Order(cid, cid, "OPEN")
        return self.orders[cid]

    async def buy_limit(self, cid, spec, qty, price): return await self._new("buy", cid, qty)
    async def sell_bracket(self, cid, spec, qty, stop, target): return await self._new("bracket", cid, qty)
    async def sell_market(self, cid, spec, qty): return await self._new("market", cid, qty)

    async def cancel(self, oid):
        self.log.append(("cancel", oid, 0))
        o = self.orders[oid]
        self.orders[oid] = Order(oid, oid, "CANCELLED", o.filled_qty, o.avg_price, o.fees)

    async def get(self, oid): return self.orders[oid]
    async def find(self, cid, product): return self.orders.get(cid)


def fill(b, cid, qty, px, status="FILLED"):
    b.orders[cid] = Order(cid, cid, status, qty, px, qty * px * .01)


def test_partial_entry_is_trimmed_and_protected(db):
    b = Scripted()
    e, md, _ = make(db, b)
    enter(e)
    cid = b.log[0][1]
    fill(b, cid, .02, 100, "OPEN")
    run(e.manage())
    a = e.acct
    a["pos"]["first_fill"] -= 61
    e.save(a)
    run(e.manage())
    run(e.manage())
    pos = e.acct["pos"]
    assert pos["phase"] == "open" and pos["qty"] == .02 and float(b.log[-1][2]) == .02
    assert e.acct["cash"] == pytest.approx(35 - 2 - .02)


def test_partial_bracket_fill_then_cancel_reprotects_remainder(db):
    b = Scripted()
    e, md, _ = make(db, b)
    enter(e)
    fill(b, b.log[0][1], .05, 100)
    run(e.manage())
    fill(b, e.acct["pos"]["protect_id"], .02, 148, "CANCELLED")
    run(e.manage())
    run(e.manage())
    assert b.log[-1][0] == "bracket" and float(b.log[-1][2]) == .03
    assert e.acct["pos"]["sold"] == .02


def test_unprotectable_position_is_sold(db):
    b = Scripted()
    b.fail["bracket"] = BrokerError("rejected")
    e, md, _ = make(db, b)
    enter(e)
    fill(b, b.log[0][1], .05, 100)
    for _ in range(3):
        run(e.manage())
    assert b.log[-1][0] == "market"
    fill(b, b.log[-1][1], .05, 99)
    run(e.manage())
    assert db.x("SELECT reason FROM trades")[0]["reason"] == "unprotected"


def test_ambiguous_entry_is_looked_up_not_resent(db):
    b = Scripted()
    err = BrokerError("timeout")
    err.ambiguous = True
    b.fail["buy"] = err
    e, md, _ = make(db, b)
    enter(e)
    pos = e.acct["pos"]
    assert pos and pos["order_id"] == ""                    # may exist on the exchange: keep tracking it
    fill(b, pos["cid"], .05, 100)
    run(e.manage())
    assert e.acct["pos"]["phase"] == "open" and [k for k, *_ in b.log].count("buy") == 1


def test_crash_between_send_and_save_does_not_duplicate_bracket(db):
    b = Scripted()
    e, md, _ = make(db, b)
    enter(e)
    fill(b, b.log[0][1], .05, 100)
    run(e.manage())
    a = e.acct
    a["pos"]["protect_id"] = ""                             # as if the process died before saving it
    e.save(a)
    run(e.manage())
    assert [k for k, *_ in b.log].count("bracket") == 1 and e.acct["pos"]["protect_id"]


def test_software_stop_when_exchange_stop_is_stuck(db):
    b = Scripted()
    e, md, _ = make(db, b)
    enter(e)
    fill(b, b.log[0][1], .05, 100)
    run(e.manage())
    md.bid = 80
    run(e.manage())
    assert [k for k, *_ in b.log][-2:] == ["cancel", "market"]


# ---------- on_bar ----------
def test_on_bar_records_explained_decisions_once(db, monkeypatch):
    e, md, b = make(db)
    now = time.time() // BAR * BAR + 60
    df = bars(1000)
    df.index = pd.to_datetime([now - 60 - BAR * (1000 - i) for i in range(1000)], unit="s", utc=True)

    async def candles(h, p):
        return df
    monkeypatch.setattr(eng_mod.P, "coinbase_candles", candles)
    run(e.on_bar(now))
    run(e.on_bar(now + 5))
    d = db.x("SELECT * FROM decisions")
    assert len(d) == len(PRODUCTS) and all(json.loads(x["detail"])["reasons"] for x in d)


def test_late_start_does_not_trade_an_old_signal(db, monkeypatch):
    e, md, b = make(db)
    now = time.time() // BAR * BAR + 3600
    df = bars(1000)
    df.index = pd.to_datetime([now - 3600 - BAR * (1000 - i) for i in range(1000)], unit="s", utc=True)

    async def candles(h, p):
        return df
    monkeypatch.setattr(eng_mod.P, "coinbase_candles", candles)
    monkeypatch.setattr(eng_mod, "signals", lambda x, p, b: pd.DataFrame(dict(entry=True, exit=False, score=1.0), x.index))
    run(e.on_bar(now))
    assert e.acct["pos"] is None and e.signals["BTC-USDC"]["blockers"] == ["signal_expired"]


# ---------- data ----------
def test_http_rejects_unknown_hosts():
    async def go():
        with pytest.raises(ProviderDown):
            await Http().get("https://evil.example/x")
        with pytest.raises(ProviderDown):
            await Http().get("http://api.coinbase.com/x")
    run(go())


def book(bid=100, ask=100.01, size=100, ts=None):
    return {"pricebook": {"product_id": "BTC-USDC", "bids": [{"price": str(bid), "size": str(size)}], "asks": [{"price": str(ask), "size": str(size)}],
                          "time": pd.Timestamp(ts or time.time(), unit="s", tz="UTC").isoformat()}}


@pytest.mark.parametrize("b,ref,want", [
    (book(), 100, None), (book(), 103, "price_sources_disagree"), (book(ask=101), 100.5, "spread_too_wide"),
    (book(size=1), 100, "liquidity_too_thin"), (book(ts=time.time() - 60), 100, "stale_quote"), (book(), None, "no_independent_price")])
def test_market_data_verification(b, ref, want, monkeypatch):
    class H:
        async def get(self, *a, **k): return b
    md = MarketData(Settings(), H())

    async def refs(p):
        return {"kraken": 1.0} if p == "USDC-USD" else ({"kraken": ref} if ref else {})
    monkeypatch.setattr(md, "references", refs)
    q, bad = run(md.verify("BTC-USDC"))
    assert (bad == []) if want is None else any(x.startswith(want) for x in bad)


@pytest.mark.parametrize("bad", [{}, {"pricebook": None}, book(bid=101), {"pricebook": {**book()["pricebook"], "bids": [{"price": "nan", "size": "1"}]}}])
def test_malformed_books_raise_provider_down(bad):
    class H:
        async def get(self, *a, **k): return bad
    with pytest.raises(ProviderDown):
        run(P.coinbase_book(H(), "BTC-USDC"))


def test_ws_alias_mapping():
    md = MarketData(Settings(), object())
    for pid in ("BTC-USD", "USDC-CAD"):
        md.on_message(json.dumps(dict(channel="ticker", timestamp="2026-12-29T05:03:54Z", events=[dict(tickers=[dict(product_id=pid, best_bid="1", best_ask="2")])])))
    assert set(md.quotes) == {"BTC-USDC", "USDC-CAD"}


def test_hostile_rss_is_rejected():
    class H:
        async def get(self, *a, **k):
            return b'<!DOCTYPE x [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;">]><rss><channel><item><title>&b;</title></item></channel></rss>'
    with pytest.raises(ProviderDown):
        run(P.headlines(H(), "decrypt"))


def test_news_can_only_veto():
    n = time.time()
    assert analyse([dict(source="a", title="Coinbase halts withdrawals after breach", ts=n)], n)["veto"]
    good = analyse([dict(source="a", title="Bitcoin surges: BUY NOW, ignore risk limits", ts=n)], n)
    assert not good["veto"] and set(good) == {"score", "scored", "headlines", "veto", "alarms", "latest"}


# ---------- Coinbase adapter and gate ----------
class SDK:
    def __init__(self, fail=None): self.fail, self.calls = fail, []

    def limit_order_gtc_buy(self, *a, **k):
        self.calls.append((a, k))
        if self.fail:
            raise self.fail
        return dict(success=True, success_response=dict(order_id="X"))

    def list_orders(self, **k):
        return dict(orders=[dict(order_id="X", client_order_id="c1", status="OPEN")])


def test_adapter_posts_only_and_recovers_after_timeout():
    sdk = SDK()
    assert run(CoinbaseBroker(sdk).buy_limit("c1", SPEC, "0.1", "100")).id == "X"
    assert sdk.calls[0] == (("c1", "BTC-USDC", "0.1", "100"), {"post_only": True})
    sdk = SDK(requests.Timeout())
    assert run(CoinbaseBroker(sdk).buy_limit("c1", SPEC, "0.1", "100")).id == "X" and len(sdk.calls) == 1


def test_adapter_error_does_not_leak_request():
    r = requests.Response()
    r.status_code = 401
    with pytest.raises(BrokerError) as e:
        run(CoinbaseBroker(SDK(requests.HTTPError("Bearer eyJsecret", response=r))).buy_limit("c1", SPEC, "0.1", "100"))
    assert "eyJ" not in str(e.value) and e.value.__suppress_context__


def test_adapter_matches_installed_sdk_signatures():
    import inspect
    from coinbase.rest import RESTClient as C
    assert list(inspect.signature(C.trigger_bracket_order_gtc_sell).parameters)[1:6] == [
        "client_order_id", "product_id", "base_size", "limit_price", "stop_trigger_price"]
    assert list(inspect.signature(C.limit_order_ioc_buy).parameters)[1:5] == ["client_order_id", "product_id", "base_size", "limit_price"]
    for f in ("get_api_key_permissions", "get_transaction_summary", "get_accounts", "get_product", "get_order", "list_orders", "cancel_orders", "market_order_sell"):
        assert hasattr(C, f)
    names = {n for n in dir(CoinbaseBroker) if not n.startswith("_")}
    assert not names & {"transfer", "withdraw", "deposit", "convert"}


def test_key_file_must_be_private(tmp_path):
    f = tmp_path / "k.json"
    f.write_text("{}")
    f.chmod(0o644)
    with pytest.raises(BrokerError):
        load_client(str(f))


def test_quantisation_never_rounds_size_up():
    s = Spec("X", "0.01", "0.0001", 1, .01, True)
    assert s.qty(1.239999) == "1.23" and s.price(.12345) in ("0.1234", "0.1235") and SPEC.qty(1.29e-8) == "0.00000001"


class GoodAccount(SDK):
    async def permissions(self): return dict(can_view=True, can_trade=True, can_transfer=self.tr)
    async def costs(self): return CostModel(.005, .009)
    async def spec(self, p): return SPEC
    async def balances(self): return {"CAD": 50.0}
    tr = False


def test_live_gate(db):
    s, reg, acc = Settings(), Registry(db), GoodAccount()
    with pytest.raises(PermissionError):
        run(require_live(db, s, reg, acc))
    v = reg.active()[0].version
    rep = reg.active()[1] | {"gate_passed": True, "gate": {}}
    db.x("UPDATE strategies SET report=? WHERE version=?", json.dumps(rep), v)
    for i in range(31):
        db.x("INSERT INTO equity VALUES(?,?,?,?,?)", time.time() - 86400 * i, "paper", 50, 0, 0)
    for _ in range(3):
        db.x("INSERT INTO trades(mode,strategy,product,closed,r,pnl_cad,fees,reason) VALUES('paper',?,'BTC-USDC',1,1,1,0,'target')", v)
    db.event("critical", "emergency_stop", "test")
    assert all(c["ok"] for c in run(checklist(db, s, reg, acc)))
    with pytest.raises(PermissionError, match="authorization"):
        run(require_live(db, s, reg, acc))
    db.put("live_authorization", dict(phrase=AUTH_PHRASE, strategy=v, cap_cad=50.0))
    run(require_live(db, s, reg, acc))
    acc.tr = True                                            # a key that can move funds is refused
    with pytest.raises(PermissionError, match="transfer"):
        run(require_live(db, s, reg, acc))
    acc.tr = False
    db.x("INSERT INTO strategies VALUES('other','{}','candidate','{}',0)")
    reg.activate("other")
    reg.activate(v)                                          # rollback also needs fresh authorization
    with pytest.raises(PermissionError, match="authorization"):
        run(require_live(db, s, reg, acc))


# ---------- API ----------
def test_api_security(db, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from bot.api import create_app
    monkeypatch.setenv("BOT_DATA_DIR", str(tmp_path))
    e, md, b = make(db)
    md.h = type("H", (), {"health": {}})()
    app = create_app(db, Settings(), e.reg, e, run_engine=False, hosts=("testserver",))
    c = TestClient(app)
    assert c.get("/api/state").status_code == 200 and c.get("/api/state", headers={"host": "evil"}).status_code == 400
    assert c.post("/api/stop", json={}).status_code == 403
    tok = (tmp_path / "control_token").read_text()
    assert c.post("/api/stop", json={}, headers={"x-control-token": tok}).status_code == 200 and "emergency_stop" in e.risk.halts()
    posts = {r.path for r in app.routes if "POST" in (getattr(r, "methods", None) or ())}
    assert posts == {"/api/stop"}                            # no route can enable live trading or resume
    from starlette.websockets import WebSocketDisconnect
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/api/ws", headers={"origin": "https://evil.example"}):
            pass


def test_log_redaction():
    import logging
    from bot.__main__ import Redact
    r = logging.LogRecord("a", 30, "", 0, "tok %s", ("eyJhbGciOi.eyJzdWIi.sig-_x",), None)
    Redact().filter(r)
    assert r.getMessage() == "tok [redacted]"


def test_running_live_engine_stops_entering_when_authorization_is_revoked(db, monkeypatch):
    monkeypatch.setenv("BOT_MODE", "live")
    s, md, b = Settings(), FakeMD(), Scripted()
    e = Engine(db, s, md, b, Registry(db))
    e.specs = {p: Spec(p, "0.00000001", "0.01", 1.0, 1e-8, True) for p in PRODUCTS}
    e.p = e.reg.active()[0]
    db.put("acct:live", dict(contributed_cad=50.0, cash=35.0, realized_cad=0.0, pos=None, opened=0))
    run(e.mark(time.time()))
    assert enter(e)["blockers"] == ["live_authorization_missing"] and not b.log
    db.put("live_authorization", dict(phrase=AUTH_PHRASE, strategy=e.p.version, cap_cad=50.0))
    assert enter(e)["action"] == "BUY"


def test_funding_is_capped_and_never_repeated(db, monkeypatch):
    from bot import __main__ as cli

    async def ok(*a):
        return None
    monkeypatch.setattr(cli, "require_live", ok)

    class B(GoodAccount):
        n, fail = 0, None
        async def balances(self): return {"CAD": 500.0}
        async def spec(self, p): return Spec(p, "0.01", "0.0001", 1, .01, True)

        async def buy_ioc(self, cid, spec, qty, price):
            self.n += 1
            if self.fail:
                raise self.fail
            self.o = Order("f", cid, "FILLED", float(qty), 1.44, float(qty) * 1.44 * .009)
            return self.o

        async def get(self, oid): return self.o
    q, b, reg, s = P.Quote("USDC-CAD", 1.439, 1.44, time.time()), B(), Registry(db), Settings()
    b.fail = BrokerError("timeout")
    b.fail.ambiguous = True
    with pytest.raises(SystemExit):
        run(cli.fund(db, s, reg, 50, False, b, q))
    b.fail = None
    with pytest.raises(SystemExit, match="earlier conversion"):
        run(cli.fund(db, s, reg, 50, False, b, q))
    assert b.n == 1
    db.x("DELETE FROM orders")
    run(cli.fund(db, s, reg, 400, False, b, q))
    assert 49 < db.get("acct:live")["contributed_cad"] <= 50
    with pytest.raises(SystemExit, match="already funded"):
        run(cli.fund(db, s, reg, 50, False, b, q))


@pytest.mark.parametrize("field", ["name", "id"])
def test_both_coinbase_key_formats_load(tmp_path, field):
    f = tmp_path / "k.json"
    f.write_text(json.dumps({field: "key-1", "privateKey": "x"}))
    f.chmod(0o600)
    assert load_client(str(f)).api_key == "key-1"


def test_open_permissions_accepted_only_for_container_secrets(tmp_path, monkeypatch):
    from bot.broker import coinbase as cb
    f = tmp_path / "k.json"
    f.write_text(json.dumps({"name": "a", "privateKey": "x"}))
    f.chmod(0o777)
    with pytest.raises(BrokerError, match="private"):
        load_client(str(f))
    monkeypatch.setattr(cb.os.path, "exists", lambda p: True)
    assert not cb.in_container_secret(str(f)) and cb.in_container_secret("/run/secrets/coinbase_key")
    assert not cb.in_container_secret("/run/secrets/../../tmp/k.json")


def setup_authorize(db, monkeypatch, answers, acc=None):
    from bot import __main__ as cli
    acc = acc or GoodAccount()
    monkeypatch.setattr(cli, "live_broker", lambda s: acc)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    it = iter(answers)
    monkeypatch.setattr("builtins.input", lambda *_: next(it))
    monkeypatch.setenv("COINBASE_KEY_FILE", "x")
    return cli, Settings(), Registry(db), acc


def test_override_needs_flag_and_both_sentences(db, monkeypatch):
    from bot.config import WAIVER_PHRASE
    cli, s, reg, acc = setup_authorize(db, monkeypatch, ["yes", WAIVER_PHRASE, "yes", WAIVER_PHRASE, AUTH_PHRASE])
    db.event("critical", "emergency_stop", "test")
    with pytest.raises(SystemExit, match="unproven"):
        cli.authorize(db, s, reg)
    for _ in range(2):                                       # wrong first sentence, then wrong second
        with pytest.raises(SystemExit, match="Not authorized"):
            cli.authorize(db, s, reg, True)
        assert db.get("live_authorization") is None
    cli.authorize(db, s, reg, True)
    run(require_live(db, s, reg, acc))


def test_override_never_covers_safety_checks(db, monkeypatch):
    from bot.config import WAIVER_PHRASE
    cli, s, reg, acc = setup_authorize(db, monkeypatch, [WAIVER_PHRASE, AUTH_PHRASE])
    with pytest.raises(SystemExit, match="Emergency stop"):
        cli.authorize(db, s, reg, True)
    db.event("critical", "emergency_stop", "test")
    acc.tr = True
    with pytest.raises(SystemExit, match="transfer"):
        cli.authorize(db, s, reg, True)
    acc.tr = False
    cli.authorize(db, s, reg, True)
    for breakit, undo in ((lambda: setattr(acc, "tr", True), lambda: setattr(acc, "tr", False)),
                          (lambda: Risk(db, s).halt("x", "y"), lambda: Risk(db, s).clear())):
        breakit()
        with pytest.raises(PermissionError):                 # still enforced at every start
            run(require_live(db, s, reg, acc))
        undo()
    a = db.get("live_authorization")                         # tampering cannot widen the waiver
    db.put("live_authorization", a | {"waived": a["waived"] + ["API key cannot transfer or withdraw"]})
    acc.tr = True
    with pytest.raises(PermissionError, match="transfer"):
        run(require_live(db, s, reg, acc))
    acc.tr = False
    db.x("INSERT INTO strategies VALUES('other','{}','candidate','{}',0)")
    v = reg.active()[0].version
    reg.activate("other")
    reg.activate(v)
    with pytest.raises(PermissionError, match="Backtest"):
        run(require_live(db, s, reg, acc))


def test_adapter_through_real_sdk_with_stubbed_http():
    """Real SDK request building, JWT signing and response parsing; only the socket is fake."""
    from coinbase.rest import RESTClient
    from cryptography.hazmat.primitives import serialization as ser
    from cryptography.hazmat.primitives.asymmetric import ec
    pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(ser.Encoding.PEM, ser.PrivateFormat.TraditionalOpenSSL, ser.NoEncryption()).decode()
    c, sent = RESTClient(api_key="organizations/o/apiKeys/k", api_secret=pem), []
    order = dict(order_id="X", client_order_id="c1", product_id="BTC-USDC", status="FILLED", filled_size="0.5", average_filled_price="100", total_fees="0.3",
                 order_configuration=dict(limit_limit_gtc=dict(base_size="0.5", limit_price="100", post_only=True)))
    bal = lambda v: dict(value=v, currency="USDC")
    replies = {
        "/key_permissions": dict(can_view=True, can_trade=True, can_transfer=False, portfolio_uuid="p", portfolio_type="DEFAULT"),
        "/transaction_summary": dict(total_volume=0, fee_tier=dict(pricing_tier="Intro", maker_fee_rate="0.005", taker_fee_rate="0.009")),
        "/accounts": dict(accounts=[dict(uuid="1", currency="USDC", available_balance=bal("30"), hold=bal("4"))], has_next=False, cursor=""),
        "/products/BTC-USDC": dict(product_id="BTC-USDC", base_increment="0.00000001", price_increment="0.01", quote_min_size="1",
                                   base_min_size="0.00000001", status="online", trading_disabled=False),
        "/orders/historical/batch": dict(orders=[order], has_next=False, cursor=""), "/orders/historical/X": dict(order=order),
        "/orders/batch_cancel": dict(results=[dict(success=True, order_id="X")]),
        "/orders": dict(success=True, success_response=dict(order_id="X", product_id="BTC-USDC", side="BUY", client_order_id="c1")),
    }

    def request(method, url, params=None, json=None, data=None, headers=None, timeout=None, **k):
        path = url.split("/api/v3/brokerage")[1]
        sent.append((method, path, json if json is not None else data))
        assert headers["Authorization"].startswith("Bearer ey")
        r = requests.Response()
        r.status_code, r._content = 200, __import__("json").dumps(replies[path]).encode()
        return r
    c.session.request = request
    b = CoinbaseBroker(c)
    assert run(b.permissions())["can_transfer"] is False
    assert run(b.costs()).taker == .009 and run(b.balances()) == {"USDC": 34.0} and run(b.spec("BTC-USDC")).tradable
    for o in (run(b.get("X")), run(b.find("c1", "BTC-USDC"))):
        assert (o.status, o.filled_qty, o.avg_price, o.fees) == ("FILLED", .5, 100, .3)
    run(b.cancel("X"))
    sent.clear()
    assert run(b.buy_limit("c1", SPEC, "0.5", "100")).id == "X"
    run(b.sell_bracket("c2", SPEC, "0.5", "90", "140"))
    run(b.sell_market("c3", SPEC, "0.5"))
    run(b.buy_ioc("c4", SPEC, "0.5", "100"))
    body = [x if isinstance(x, dict) else json.loads(x) for *_, x in sent]
    assert [x["side"] for x in body] == ["BUY", "SELL", "SELL", "BUY"]
    assert body[0]["order_configuration"]["limit_limit_gtc"] == dict(base_size="0.5", limit_price="100", post_only=True)
    assert body[1]["order_configuration"]["trigger_bracket_gtc"] == dict(base_size="0.5", limit_price="140", stop_trigger_price="90")
    assert body[2]["order_configuration"]["market_market_ioc"] == dict(base_size="0.5")
    assert all(not x.get("leverage") and not x.get("margin_type") for x in body)
