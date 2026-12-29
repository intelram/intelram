import { useEffect, useRef } from "react";
import {
  AreaSeries, CandlestickSeries, ColorType, createChart, IChartApi, ISeriesApi, LineSeries, LineStyle, UTCTimestamp,
} from "lightweight-charts";
import type { Candle, Position } from "./api";

const C = { up: "#3987e5", down: "#d95926", sma: "#b8b8b8", good: "#0ca30c", bad: "#d03b3b", grid: "#303030", text: "#a8a8a8", bg: "#191919" };
const base = {
  autoSize: true, layout: { background: { type: ColorType.Solid, color: C.bg }, textColor: C.text, attributionLogo: true },
  grid: { vertLines: { visible: false }, horzLines: { color: C.grid } }, rightPriceScale: { borderVisible: false },
  timeScale: { borderVisible: false, timeVisible: true },
};
const t = (n: number) => n as UTCTimestamp;

export function PriceChart({ data, last, position }: { data?: Candle[]; last?: number; position?: Position | null }) {
  const el = useRef<HTMLDivElement>(null);
  const api = useRef<{ chart: IChartApi; k: ISeriesApi<"Candlestick">; s: ISeriesApi<"Line"> } | null>(null);
  const bar = useRef<Candle | null>(null);
  useEffect(() => {
    const chart = createChart(el.current!, base);
    const k = chart.addSeries(CandlestickSeries, { upColor: C.up, downColor: C.down, wickUpColor: C.up, wickDownColor: C.down, borderVisible: false });
    const s = chart.addSeries(LineSeries, { color: C.sma, lineWidth: 2, priceLineVisible: false, lastValueVisible: false });
    api.current = { chart, k, s };
    return () => { chart.remove(); api.current = null; };
  }, []);
  useEffect(() => {
    if (!api.current) return;
    const d = data ?? [];
    const p = d.length ? d[d.length - 1].close : 1;
    const precision = p > 1000 ? 2 : p > 1 ? 3 : 5;
    api.current.k.applyOptions({ priceFormat: { type: "price", precision, minMove: 10 ** -precision } });
    api.current.k.setData(d.map((c) => ({ ...c, time: t(c.time) })));
    api.current.s.setData(d.filter((c) => c.sma200 !== null).map((c) => ({ time: t(c.time), value: c.sma200! })));
    api.current.chart.timeScale().setVisibleLogicalRange({ from: d.length - 160, to: d.length + 4 });
    bar.current = null;
  }, [data]);
  useEffect(() => {
    if (!api.current || !last || !data?.length) return;
    const start = Math.floor(Date.now() / 1000 / 21600) * 21600;
    if (start <= data[data.length - 1].time) return;
    const b = bar.current?.time === start ? bar.current : { time: start, open: last, high: last, low: last, close: last, sma200: null };
    bar.current = { ...b, high: Math.max(b.high, last), low: Math.min(b.low, last), close: last };
    api.current.k.update({ ...bar.current, time: t(start) });
  }, [last, data]);
  const p = position?.plan, stop = position?.stop ?? p?.stop, target = position?.target ?? p?.target, entry = position?.entry_px ?? p?.entry;
  useEffect(() => {
    const k = api.current?.k;
    if (!k || !stop || !target || !entry) return;
    const lines = ([["Stop", stop, C.bad], ["Entry", entry, C.text], ["Target", target, C.good]] as const).map(([title, price, color]) =>
      k.createPriceLine({ title, price, color, lineWidth: 1, lineStyle: LineStyle.Dashed, axisLabelVisible: true }));
    return () => { if (api.current) lines.forEach((l) => k.removePriceLine(l)); };
  }, [stop, target, entry]);
  return <div className="chart" ref={el} role="img" aria-label="Six-hour candles with 200-day average" />;
}

export function EquityChart({ data, capital }: { data?: { time: number; value: number }[]; capital: number }) {
  const el = useRef<HTMLDivElement>(null);
  const s = useRef<ISeriesApi<"Area"> | null>(null);
  const chart = useRef<IChartApi | null>(null);
  useEffect(() => {
    chart.current = createChart(el.current!, base);
    s.current = chart.current.addSeries(AreaSeries, {
      lineColor: C.up, topColor: "rgba(57,135,229,.18)", bottomColor: "rgba(57,135,229,0)", lineWidth: 2,
      autoscaleInfoProvider: (o: () => { priceRange: { minValue: number; maxValue: number } | null } | null) => {
        const r = o();
        if (r?.priceRange) r.priceRange = { minValue: Math.min(r.priceRange.minValue, capital - 1), maxValue: Math.max(r.priceRange.maxValue, capital + 1) };
        return r;
      },
    });
    s.current.createPriceLine({ price: capital, color: C.text, lineWidth: 1, lineStyle: LineStyle.Dashed, title: "Invested", axisLabelVisible: true });
    return () => { chart.current?.remove(); s.current = null; };
  }, [capital]);
  useEffect(() => {
    s.current?.setData((data ?? []).map((d) => ({ time: t(d.time), value: d.value })));
    chart.current?.timeScale().fitContent();
  }, [data, capital]);
  return <div className="chart small" ref={el} role="img" aria-label="Portfolio value in CAD" />;
}
