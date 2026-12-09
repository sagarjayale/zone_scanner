// Option chart: the traded option's own real candles (Upstox), with the buy and sell prices, the live price, the
// option's guessed price at the stock's stop and target, and volume underneath. The last candle moves with every
// live price (about every 5 s), like a broker's chart.
const OptionChart = (() => {
  const cssVar = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  const C = { demand: cssVar("--demand"), supply: cssVar("--supply"), brass: cssVar("--brass"), muted: cssVar("--muted"), line: cssVar("--line"), text: cssVar("--text") };
  let chart = null, series = null, volume = null, markerLayer = null, lines = [], bars = [], sec = 300, box = null;

  function init(el) {
    box = el;
    chart = LightweightCharts.createChart(el, {
      autoSize: true, layout: { background: { color: cssVar("--ink") }, textColor: C.muted, fontFamily: cssVar("--font") },
      grid: { vertLines: { color: "#1c2b3d" }, horzLines: { color: "#1c2b3d" } }, rightPriceScale: { borderColor: C.line, scaleMargins: { top: 0.08, bottom: 0.22 } },
      timeScale: { borderColor: C.line, timeVisible: true, secondsVisible: false, rightOffset: 6 }, localization: { locale: "en-IN", priceFormatter: (p) => fmtPrice(p) },
      crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
    });
    series = chart.addSeries(LightweightCharts.CandlestickSeries, { upColor: C.demand, borderUpColor: C.demand, wickUpColor: C.demand,
      downColor: C.supply, borderDownColor: C.supply, wickDownColor: C.supply, priceLineVisible: true, priceLineColor: C.text, priceLineStyle: 2, lastValueVisible: true });
    volume = chart.addSeries(LightweightCharts.HistogramSeries, { priceScaleId: "vol", priceFormat: { type: "volume" }, lastValueVisible: false, priceLineVisible: false });
    chart.priceScale("vol").applyOptions({ scaleMargins: { top: 0.82, bottom: 0 } });
    markerLayer = LightweightCharts.createSeriesMarkers(series, []);
  }

  // Candle start for a time (IST wall clock as epoch, the way toEpoch reads it): counted from the 09:15 open.
  function bucket(t) {
    const open = Math.floor(t / 86400) * 86400 + 9 * 3600 + 15 * 60;
    return t < open ? open : open + Math.floor((t - open) / sec) * sec;
  }
  function snap(t) {
    if (!bars.length || t == null) return null;
    let best = bars[0].time;
    for (const b of bars) { if (b.time <= t) best = b.time; else break; }
    return best;
  }
  const volBar = (b) => ({ time: b.time, value: b.volume || 0, color: b.close >= b.open ? "rgba(47,165,139,0.45)" : "rgba(208,89,107,0.45)" });

  // trade: an option paper trade view; data: the /candles answer.
  function show(el, trade, data, keepView = false) {
    if (!chart || box !== el) { if (chart) chart.remove(); init(el); }
    sec = data.seconds || 300;
    bars = (data.candles || []).map((c) => ({ time: toEpoch(c.ts), open: c.open, high: c.high, low: c.low, close: c.close, volume: c.volume || 0 }));
    const range = keepView ? chart.timeScale().getVisibleLogicalRange() : null;
    series.setData(bars);
    volume.setData(bars.map(volBar));
    for (const l of lines) series.removePriceLine(l);
    lines = [];
    const add = (price, color, title, style = 0, width = 2) => { if (price == null || !(price > 0)) return; lines.push(series.createPriceLine({ price, color, title, lineStyle: style, lineWidth: width, axisLabelVisible: true })); };
    if (trade.fill_premium != null) add(trade.fill_premium, C.brass, `BUY ${fmtPrice(trade.fill_premium)}`, 0, 2);
    else add(trade.est_entry_now ?? trade.est_entry, C.brass, "entry guess", 2, 1);
    if (trade.exit_premium != null) add(trade.exit_premium, (trade.pnl || 0) >= 0 ? C.demand : C.supply, `SELL ${fmtPrice(trade.exit_premium)}`, 0, 2);
    else {
      add(trade.est_stop_now ?? trade.est_stop, C.supply, `stop guess (stock ${fmtPrice(trade.stop)})`, 2, 1);
      add(trade.est_target_now ?? trade.est_target, C.demand, `target guess (stock ${fmtPrice(trade.target)})`, 2, 1);
    }
    const marks = [];
    if (trade.fill_ts) marks.push({ time: snap(toEpoch(trade.fill_ts)), position: "belowBar", shape: "arrowUp", color: C.brass, text: `Buy ${fmtPrice(trade.fill_premium)}` });
    if (trade.exit_ts) marks.push({ time: snap(toEpoch(trade.exit_ts)), position: "aboveBar", shape: "arrowDown", color: (trade.pnl || 0) >= 0 ? C.demand : C.supply, text: `Sell ${fmtPrice(trade.exit_premium)}` });
    if (!trade.fill_ts && trade.created_at) marks.push({ time: snap(toEpoch(trade.created_at)), position: "aboveBar", shape: "circle", color: C.muted, text: "Order placed" });
    markerLayer.setMarkers(marks.filter((m) => m.time != null).sort((a, b) => a.time - b.time));
    if (range) chart.timeScale().setVisibleLogicalRange(range);
    else {
      const from = trade.fill_ts ? toEpoch(trade.fill_ts) : trade.created_at ? toEpoch(trade.created_at) : null;
      const i0 = from == null ? Math.max(bars.length - 120, 0) : Math.max(bars.findIndex((b) => b.time >= from), 0);
      const i1 = trade.exit_ts ? Math.max(bars.findIndex((b) => b.time >= toEpoch(trade.exit_ts)), i0) : bars.length;
      const span = Math.max(i1 - i0, 30);
      chart.timeScale().setVisibleLogicalRange({ from: i0 - span * 0.5, to: i1 + Math.max(span * 0.25, 8) });
    }
    return bars.length;
  }

  // One live price: the last candle grows, or a new candle starts. `t` is the round's IST time as epoch.
  function tick(price, t) {
    if (!chart || !(price > 0)) return;
    const start = bucket(t);
    const last = bars[bars.length - 1];
    if (last && start < last.time) return;
    let b;
    if (last && last.time === start) { b = last; b.high = Math.max(b.high, price); b.low = Math.min(b.low, price); b.close = price; }
    else {
      const sameDay = last && Math.floor(last.time / 86400) === Math.floor(start / 86400);
      const o = sameDay ? last.close : price;
      b = { time: start, open: o, high: Math.max(price, o), low: Math.min(price, o), close: price, volume: 0 }; bars.push(b);
    }
    series.update({ time: b.time, open: b.open, high: b.high, low: b.low, close: b.close });
    volume.update(volBar(b));
  }
  return { show, tick, count: () => bars.length };
})();
