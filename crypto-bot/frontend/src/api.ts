import { useEffect, useRef, useState } from "react";

export interface Signal {
  action: "BUY" | "SELL" | "HOLD" | "NO TRADE"; price: number | null; reasons: string[]; blockers: string[]; conditions: string[];
  signal_strength?: string; confirmations?: Record<string, boolean>;
}
export interface Position {
  phase: string; product: string; qty?: number; entry_px?: number; cost?: number; stop?: number; target?: number;
  plan: { entry: number; stop: number; target: number; notional: number; max_loss: number; net_profit: number; rr: number };
}
export interface State {
  mode: "paper" | "live"; status: string; ts?: number; equity_cad?: number; cash_cad?: number; cash_usdc?: number; invested_cad?: number;
  contributed_cad?: number; realized_cad?: number; unrealized_cad?: number; net_cad?: number; day_pnl_cad?: number; locked?: boolean;
  usdc_cad?: number; position?: Position | null; quotes: Record<string, { bid: number; ask: number; ts: number }>;
  signals: Record<string, Signal>; halts: Record<string, { why: string }>; ws_connected: boolean; max_drawdown_pct: number;
  live_authorized: boolean; waived: string[]; fees: { maker: number; taker: number };
  providers: Record<string, { ok: boolean; last_ok: number; error: string }>;
  limits: { capital_cad: number; risk_pct: number; daily_loss_cad: number };
  performance: { trades: number; wins: number; losses: number; win_rate_pct: number | null; expectancy_r: number | null; weaknesses: string[] };
  strategy: { version: string; gate_passed: boolean };
  context: {
    fear_greed?: { value: number; label: string }; global?: { btc_dominance: number; market_cap_change_24h: number };
    stablecoins?: { change_7d_pct: number }; market_caps?: Record<string, { market_cap: number }>;
    news?: { score: number; scored: number; veto: boolean; latest: { source: string; title: string; ts: number }[] };
  };
}
export interface Trade {
  id: number; product: string; opened: number; closed: number; entry: number; exit: number; fees: number; pnl_cad: number; r: number; reason: string;
  review: { notes: string[] };
}
export interface Candle { time: number; open: number; high: number; low: number; close: number; sma200: number | null }
export interface Metrics { return_pct: number; max_drawdown_pct: number; sharpe: number; trades: number; expectancy_r: number }
export interface Research {
  data_end: string; holdout: Metrics; walk_forward: Metrics; in_sample: Metrics; holdout_expectancy_r_90ci: number[];
  buy_and_hold_holdout: Record<string, { return_pct: number; max_drawdown_pct: number }>;
}
export interface Check { check: string; ok: boolean; waived: boolean; detail: string }
export interface Ev { id: number; ts: number; level: string; kind: string; message: string }

export const get = async <T,>(path: string): Promise<T> => {
  const r = await fetch(`/api/${path}`);
  if (!r.ok) throw new Error(`${path}: HTTP ${r.status}`);
  return r.json();
};

export function usePoll<T>(path: string, ms: number): T | undefined {
  const [v, set] = useState<T>();
  useEffect(() => {
    let live = true;
    const go = () => get<T>(path).then((x) => live && set(x)).catch(() => undefined);
    set(undefined);
    go();
    const t = setInterval(go, ms);
    return () => { live = false; clearInterval(t); };
  }, [path, ms]);
  return v;
}

/** State pushed over WebSocket. `connected` is false as soon as the link drops, so stale numbers are labelled. */
export function useLive(): { state?: State; connected: boolean } {
  const [state, set] = useState<State>();
  const [connected, setC] = useState(false);
  const stop = useRef(false);
  useEffect(() => {
    let ws: WebSocket, t: number;
    stop.current = false;
    const open = () => {
      ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/api/ws`);
      ws.onmessage = (e) => { set(JSON.parse(e.data)); setC(true); };
      ws.onclose = () => { setC(false); if (!stop.current) t = window.setTimeout(open, 2000); };
    };
    open();
    return () => { stop.current = true; clearTimeout(t); ws.close(); };
  }, []);
  return { state, connected };
}
