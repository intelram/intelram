import { ReactNode, useState } from "react";
import { Candle, Check, Ev, Research, State, Trade, useLive, usePoll } from "./api";
import { EquityChart, PriceChart } from "./charts";

const cad = (v?: number, sign = false) =>
  v === undefined ? "–" : `${v < -0.004999 ? "−" : sign && v > 0.004999 ? "+" : ""}$${Math.abs(v).toFixed(2)}`;
const px = (v?: number | null) => (v == null ? "–" : v.toLocaleString("en-CA", { maximumSignificantDigits: 7 }));
const pct = (v?: number | null, d = 1) => (v == null ? "–" : `${v > 0 ? "+" : ""}${v.toFixed(d)}%`);
const when = (t: number) => new Date(t * 1000).toLocaleString("en-CA", { dateStyle: "medium", timeStyle: "short" });
const tone = (v?: number) => (v === undefined || Math.abs(v) < 0.005 ? "" : v > 0 ? "up" : "down");
const words = (s: string) => s.replace(/_/g, " ");

function Tile({ label, value, note, cls = "" }: { label: string; value: string; note?: string; cls?: string }) {
  return <div className="tile"><span>{label}</span><strong className={cls}>{value}</strong>{note && <small>{note}</small>}</div>;
}
function Panel({ title, note, children, wide }: { title: string; note?: ReactNode; children: ReactNode; wide?: boolean }) {
  return <section className={wide ? "panel wide" : "panel"}><header><h2>{title}</h2>{note && <div className="note">{note}</div>}</header>{children}</section>;
}

function StopControl({ s }: { s: State }) {
  const [open, setOpen] = useState(false);
  const [token, setToken] = useState("");
  const [msg, setMsg] = useState("");
  const send = async (flatten: boolean) => {
    const r = await fetch("/api/stop", { method: "POST", headers: { "Content-Type": "application/json", "X-Control-Token": token }, body: JSON.stringify({ flatten }) })
      .catch(() => null);
    setMsg(r?.ok ? "Stop sent. Use the CLI to resume." : r?.status === 403 ? "That control token is wrong." : "The bot did not answer. Run: python -m bot stop");
    if (r?.ok) setToken("");
  };
  if (!open) return <button className="danger" onClick={() => setOpen(true)}>Emergency stop</button>;
  return (
    <div className="stop">
      <input type="password" autoComplete="off" placeholder="Control token" aria-label="Control token" value={token} onChange={(e) => setToken(e.target.value)} />
      <button className="danger" disabled={!token} onClick={() => send(false)}>Stop new trades</button>
      <button className="danger" disabled={!token || !s.position} onClick={() => send(true)}>Stop and sell position</button>
      <button onClick={() => { setOpen(false); setToken(""); setMsg(""); }}>Cancel</button>
      {msg && <p role="status">{msg}</p>}
    </div>
  );
}

function Signals({ s, pick, active }: { s: State; pick: (p: string) => void; active: string }) {
  const rows = Object.keys(s.signals).length ? Object.entries(s.signals) : [];
  if (!rows.length) return <p className="empty">Waiting for the first analysis.</p>;
  return (
    <div className="scroll"><table>
      <thead><tr><th>Market</th><th className="n">Price</th><th>Signal</th><th>Why</th><th>Conditions</th></tr></thead>
      <tbody>{rows.map(([p, x]) => {
        const q = s.quotes[p];
        return (
          <tr key={p} className={p === active ? "on" : ""}>
            <td><button className="link" onClick={() => pick(p)}>{p.split("-")[0]}</button></td>
            <td className="n">{px(q ? (q.bid + q.ask) / 2 : x.price)}</td>
            <td><b className={`sig ${x.action.replace(" ", "")}`}>{x.action}</b><small>{x.signal_strength}</small></td>
            <td>{x.reasons[0]}{x.blockers.length > 0 && <small>Blocked: {x.blockers.map(words).join(", ")}</small>}
              <details><summary>Full reasoning</summary><ul>{x.reasons.slice(1).map((r) => <li key={r}>{r}</li>)}
                {Object.entries(x.confirmations ?? {}).map(([k, v]) => <li key={k}>{v ? "✓" : "✗"} {k}</li>)}</ul></details></td>
            <td>{x.conditions.map(words).join(", ") || "none"}</td>
          </tr>);
      })}</tbody>
    </table></div>
  );
}

function PositionPanel({ s }: { s: State }) {
  const p = s.position;
  if (!p) return <p className="empty">No open position. The bot is holding cash.</p>;
  const pending = p.phase === "entry", entry = p.entry_px ?? p.plan.entry;
  return (
    <dl>
      <dt>Market</dt><dd>{p.product}</dd>
      <dt>Status</dt><dd>{pending ? "Bid placed, not filled" : p.phase}</dd>
      <dt>Entry</dt><dd>{px(entry)}</dd>
      <dt>Stop</dt><dd>{px(p.stop ?? p.plan.stop)}</dd>
      <dt>Target</dt><dd>{px(p.target ?? p.plan.target)}</dd>
      <dt>Size</dt><dd>{(p.cost ?? p.plan.notional).toFixed(2)} USDC</dd>
      <dt>Planned loss at stop</dt><dd>{cad(-p.plan.max_loss * (s.usdc_cad ?? 0))}</dd>
      <dt>Planned gain at target</dt><dd>{cad(p.plan.net_profit * (s.usdc_cad ?? 0), true)}</dd>
      <dt>Estimated gain now</dt><dd className={tone(s.unrealized_cad)}>{pending ? "–" : cad(s.unrealized_cad, true)}</dd>
    </dl>
  );
}

function Validation() {
  const r = usePoll<Research>("research", 600000), g = usePoll<Check[]>("gate", 60000);
  return (
    <>
      {r && <table>
        <thead><tr><th>Test</th><th className="n">Return</th><th className="n">Worst drop</th><th className="n">Trades</th></tr></thead>
        <tbody>
          {([["Tuning data, 2018–2022", r.in_sample], ["Unseen data, 2023 on", r.holdout], ["Walk-forward, 2020 on", r.walk_forward]] as const).map(([n, m]) =>
            <tr key={n}><td>{n}</td><td className="n">{pct(m.return_pct)}</td><td className="n">{pct(m.max_drawdown_pct)}</td><td className="n">{m.trades}</td></tr>)}
          <tr><td>Holding BTC, 2023 on</td><td className="n">{pct(r.buy_and_hold_holdout["BTC-USD"].return_pct)}</td><td className="n">{pct(r.buy_and_hold_holdout["BTC-USD"].max_drawdown_pct)}</td><td className="n">1</td></tr>
        </tbody>
      </table>}
      <h3>Before live trading</h3>
      <ul className="checks">{g?.map((c) => <li key={c.check}><b className={c.ok ? "up" : c.waived ? "warn" : "down"}>{c.ok ? "✓ Pass" : c.waived ? "! Waived by you" : "✗ Fail"}</b> {c.check}<small>{words(c.detail)}</small></li>)}</ul>
    </>
  );
}

export default function App() {
  const { state: s, connected } = useLive();
  const [product, pick] = useState("BTC-USDC");
  const candles = usePoll<Candle[]>(`candles?product=${product}`, 300000);
  const equity = usePoll<{ time: number; value: number }[]>("equity", 60000);
  const trades = usePoll<Trade[]>("trades", 15000);
  const events = usePoll<Ev[]>("events?limit=12", 10000);
  if (!s) return <main><p className="empty">Connecting to the bot. If this does not clear, start it with: python -m bot serve</p></main>;
  const q = s.quotes[product], c = s.context, perf = s.performance;
  const stale = !connected || !s.ts || Date.now() / 1000 - s.ts > 60;
  return (
    <main>
      <header className="top">
        <h1>Crypto bot</h1>
        <span className={`badge ${s.mode}`}>{s.mode === "live" ? "Live: real money" : "Paper: simulated money"}</span>
        <span className="status">{stale ? "✗ Not updating" : `✓ ${words(s.status)}`}, prices {s.ws_connected ? "streaming" : "on REST fallback"}</span>
        <StopControl s={s} />
      </header>
      {stale && <p className="alert">These numbers may be out of date. Last update: {s.ts ? when(s.ts) : "none yet"}.</p>}
      {Object.entries(s.halts).map(([k, h]) => <p className="alert" key={k}>Trading halted, {words(k)}: {h.why}</p>)}
      {s.mode === "live" && s.waived.length > 0 && <p className="alert">Real money on an unproven strategy. You waived: {s.waived.join("; ")}.</p>}
      {s.locked && <p className="alert">Daily loss limit reached. No new trades until 00:00 UTC.</p>}

      <div className="tiles">
        <Tile label="Portfolio value" value={cad(s.equity_cad)} note={`${cad(s.contributed_cad)} CAD invested by you`} />
        <Tile label="Net profit after all costs" value={cad(s.net_cad, true)} cls={tone(s.net_cad)} note="Fees, spread and currency included" />
        <Tile label="Realized profit" value={cad(s.realized_cad, true)} cls={tone(s.realized_cad)} note="Closed trades only" />
        <Tile label="Unrealized gain" value={cad(s.unrealized_cad, true)} cls={tone(s.unrealized_cad)} note="Estimate, not banked" />
        <Tile label="Today" value={cad(s.day_pnl_cad, true)} cls={tone(s.day_pnl_cad)} note={`Locks at −${cad(s.limits.daily_loss_cad)}`} />
        <Tile label="Available cash" value={cad(s.cash_cad)} note={`${(s.cash_usdc ?? 0).toFixed(2)} USDC, shown in CAD`} />
        <Tile label="In the market" value={cad(s.invested_cad)} />
        <Tile label="Worst drop" value={pct(s.max_drawdown_pct)} note="From peak value" />
      </div>

      <div className="grid">
        <Panel wide title={`${product.split("-")[0]} price in USDC`} note={<>{q && <>bid {px(q.bid)}, ask {px(q.ask)}. </>}<i className="key sma" />200-day average <i className="key upk" />up <i className="key dnk" />down</>}>
          <PriceChart data={candles} last={q && (q.bid + q.ask) / 2} position={s.position?.product === product ? s.position : null} />
        </Panel>
        <Panel title="Position"><PositionPanel s={s} /></Panel>
        <Panel wide title="Signals" note="Rechecked every 6 hours. Confirmations measure agreement between indicators, not the chance of profit."><Signals s={s} pick={pick} active={product} /></Panel>
        <Panel title="Market backdrop">
          <dl>
            <dt>Fear and Greed</dt><dd>{c.fear_greed ? `${c.fear_greed.value} (${c.fear_greed.label})` : "–"}</dd>
            <dt>BTC dominance</dt><dd>{c.global ? `${c.global.btc_dominance.toFixed(1)}%` : "–"}</dd>
            <dt>Total market, 24 h</dt><dd>{pct(c.global?.market_cap_change_24h)}</dd>
            <dt>Stablecoin supply, 7 d</dt><dd>{pct(c.stablecoins?.change_7d_pct, 2)}</dd>
            <dt>Headline tone</dt><dd>{c.news ? `${c.news.score} from ${c.news.scored}` : "–"}</dd>
          </dl>
          <ul className="news">{c.news?.latest.slice(0, 4).map((n) => <li key={n.title}>{n.title}<small>{n.source}</small></li>)}</ul>
          <p className="note">Market data in part from CoinGecko. Headlines can block a trade but never trigger one.</p>
        </Panel>
        <Panel wide title="Portfolio value in CAD"><EquityChart data={equity} capital={s.contributed_cad ?? 50} /></Panel>
        <Panel title="Strategy evidence" note={s.strategy.version}><Validation /></Panel>
        <Panel wide title="Closed trades" note={perf.trades ? `${perf.wins} wins, ${perf.losses} losses, ${perf.win_rate_pct?.toFixed(0)}% won` : undefined}>
          {trades?.length ? <div className="scroll"><table>
            <thead><tr><th>Closed</th><th>Market</th><th className="n">Entry</th><th className="n">Exit</th><th className="n">Fees (USDC)</th><th className="n">Net (CAD)</th><th className="n">Risk multiple</th><th>Exit reason</th></tr></thead>
            <tbody>{trades.map((t) => <tr key={t.id}><td>{when(t.closed)}</td><td>{t.product.split("-")[0]}</td><td className="n">{px(t.entry)}</td><td className="n">{px(t.exit)}</td>
              <td className="n">{t.fees.toFixed(3)}</td><td className={`n ${tone(t.pnl_cad)}`}>{cad(t.pnl_cad, true)}</td><td className="n">{t.r.toFixed(2)}</td><td>{t.reason}<small>{t.review.notes.join("; ")}</small></td></tr>)}</tbody>
          </table></div> : <p className="empty">No closed trades yet. This strategy averages about 8 a year.</p>}
          {perf.weaknesses.map((w) => <p className="alert" key={w}>Weakness: {w}</p>)}
        </Panel>
        <Panel title="Connections and activity">
          <ul className="checks">{Object.entries(s.providers).map(([h, v]) => <li key={h}><b className={v.ok ? "up" : "down"}>{v.ok ? "✓" : "✗"}</b> {h}{!v.ok && <small>{v.error}</small>}</li>)}</ul>
          <h3>Recent activity</h3>
          <ul className="news">{events?.map((e) => <li key={e.id}>{e.message}<small>{when(e.ts)}</small></li>)}</ul>
        </Panel>
      </div>
    </main>
  );
}
