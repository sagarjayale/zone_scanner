// Trade chart: the candles around one trade or pending order, with its zone, entry, stop loss and target, and
// vertical lines where it was entered and where it ended. A pending order has no entry yet; an open trade no exit.
const TradeChart = (() => {
  const cssVar = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  const C = { demand: cssVar("--demand"), supply: cssVar("--supply"), brass: cssVar("--brass"), muted: cssVar("--muted"), line: cssVar("--line"), text: cssVar("--text") };
  const BAR = { "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "2h": 7200, "4h": 14400, "1d": 86400, "1w": 604800, "1mo": 2678400, "3mo": 8035200, "6mo": 16070400, "1y": 31622400 };
  let chart = null, series = null, markerLayer = null, overlay = null, lines = [], bars = [];

  function snap(t) {      // nearest loaded candle at or after a time
    if (!bars.length) return null;
    if (t <= bars[0].time) return bars[0].time;
    if (t >= bars[bars.length - 1].time) return bars[bars.length - 1].time;
    let lo = 0, hi = bars.length - 1;
    while (lo < hi) { const mid = (lo + hi) >> 1; if (bars[mid].time < t) lo = mid + 1; else hi = mid; }
    return bars[lo].time;
  }

  class Overlay {
    constructor() { this.t = null; }
    attached(p) { this.chart = p.chart; this.series = p.series; this.requestUpdate = p.requestUpdate; }
    detached() { this.chart = null; }
    set(t) { this.t = t; if (this.requestUpdate) this.requestUpdate(); }
    paneViews() {
      return [{ zOrder: () => "bottom", renderer: () => ({ draw: (target) => this.boxes(target) }) },
              { zOrder: () => "top", renderer: () => ({ draw: (target) => this.marks(target) }) }];
    }
    x(time) { const s = snap(time); return s == null ? null : this.chart.timeScale().timeToCoordinate(s); }
    boxes(target) {
      const t = this.t;
      if (!this.chart || !t) return;
      target.useMediaCoordinateSpace(({ context: ctx, mediaSize }) => {
        const y = (p) => this.series.priceToCoordinate(p);
        const xz = this.x(t.formed) ?? 0, xe = t.entered == null ? null : this.x(t.entered), xx = t.exited == null ? mediaSize.width : (this.x(t.exited) ?? mediaSize.width);
        const yp = y(t.proximal), yd = y(t.distal);
        if (yp != null && yd != null) {      // the zone, from the candle that formed it to the exit
          ctx.fillStyle = (t.side === "demand" ? "rgba(47,165,139," : "rgba(208,89,107,") + "0.16)";
          ctx.fillRect(xz, Math.min(yp, yd), Math.max(xx - xz, 0), Math.abs(yd - yp));
        }
        const yE = y(t.entry), yS = y(t.stop), yT = y(t.target);
        if (xe != null && yE != null && yS != null) { ctx.fillStyle = "rgba(208,89,107,0.26)"; ctx.fillRect(xe, Math.min(yE, yS), Math.max(xx - xe, 2), Math.abs(yS - yE)); }
        if (xe != null && yE != null && yT != null) { ctx.fillStyle = "rgba(47,165,139,0.15)"; ctx.fillRect(xe, Math.min(yE, yT), Math.max(xx - xe, 2), Math.abs(yT - yE)); }
      });
    }
    marks(target) {
      const t = this.t;
      if (!this.chart || !t) return;
      target.useMediaCoordinateSpace(({ context: ctx, mediaSize }) => {
        const font = cssVar("--font");
        const vertical = (time, color, label, row, dash) => {
          const x = this.x(time);
          if (x == null) return;
          ctx.strokeStyle = color; ctx.lineWidth = 1.5; ctx.setLineDash(dash);
          ctx.beginPath(); ctx.moveTo(x, 0); ctx.lineTo(x, mediaSize.height); ctx.stroke(); ctx.setLineDash([]);
          ctx.font = `600 11px ${font}`; ctx.textBaseline = "middle";
          const w = ctx.measureText(label).width + 10, left = Math.min(Math.max(x + 4, 4), mediaSize.width - w - 4), top = 6 + row * 22;
          ctx.fillStyle = color; ctx.fillRect(left, top, w, 18);
          ctx.fillStyle = "#101a26"; ctx.fillText(label, left + 5, top + 10);
        };
        const level = (price, color, width, dash, label) => {
          const y = this.series.priceToCoordinate(price);
          if (y == null) return;
          const x1 = (t.entered == null ? this.x(t.formed) : this.x(t.entered)) ?? 0, x2 = t.exited == null ? mediaSize.width : (this.x(t.exited) ?? mediaSize.width);
          ctx.strokeStyle = color; ctx.lineWidth = width; ctx.setLineDash(dash);
          ctx.beginPath(); ctx.moveTo(Math.max(x1 - 40, 0), y); ctx.lineTo(Math.min(x2 + 40, mediaSize.width), y); ctx.stroke(); ctx.setLineDash([]);
          ctx.font = `600 12px ${font}`; ctx.textBaseline = "middle";
          const text = `${label} ${fmtPrice(price)}`, w = ctx.measureText(text).width + 12, left = Math.max(x1 - 46 - w, 4);
          ctx.fillStyle = color; ctx.fillRect(left, y - 10, w, 20);
          ctx.fillStyle = "#101a26"; ctx.fillText(text, left + 6, y + 1);
        };
        level(t.target, C.demand, 1.5, [6, 4], "Target");
        level(t.stop, C.supply, 3, [], "Stop loss");
        level(t.entry, C.brass, 3, [], t.entered == null ? "Entry (waiting)" : "Entry");
        if (t.entered != null) vertical(t.entered, C.brass, `Entry ${fmtTime(t.entered)}`, 0, []);
        if (t.exited != null) vertical(t.exited, t.result === "win" ? C.demand : t.result === "loss" ? C.supply : C.muted, `Exit ${fmtTime(t.exited)}`, 1, []);
        if (t.rangeEnd != null && bars.length && t.rangeEnd >= bars[0].time && t.rangeEnd <= bars[bars.length - 1].time + BAR[t.tf])
          vertical(t.rangeEnd, C.text, `Backtest end ${fmtTime(t.rangeEnd, false)}`, 2, [5, 4]);
      });
    }
  }

  function init(box) {
    chart = LightweightCharts.createChart(box, {
      autoSize: true, layout: { background: { color: cssVar("--ink") }, textColor: C.muted, fontFamily: cssVar("--font") },
      grid: { vertLines: { color: "#1c2b3d" }, horzLines: { color: "#1c2b3d" } }, rightPriceScale: { borderColor: C.line },
      timeScale: { borderColor: C.line, timeVisible: true, secondsVisible: false }, localization: { locale: "en-IN" },
    });
    series = chart.addSeries(LightweightCharts.CandlestickSeries, { upColor: "#c9d3dd", borderUpColor: "#c9d3dd", wickUpColor: "#c9d3dd",
      downColor: "#4f647b", borderDownColor: "#4f647b", wickDownColor: "#4f647b", priceLineVisible: false });
    markerLayer = LightweightCharts.createSeriesMarkers(series, []);
    overlay = new Overlay();
    series.attachPrimitive(overlay);
  }

  // trade: a row from the backtest; rangeEnd: the run's "To" date as an epoch, or null.
  async function show(box, trade, rangeEnd) {
    if (!chart) init(box);
    const tf = trade.timeframe, bar = BAR[tf] || 86400, intraday = bar < 86400;
    tfNow = tf;
    const entered = trade.entry_ts ? toEpoch(trade.entry_ts) : null, exited = trade.exit_ts ? toEpoch(trade.exit_ts) : null;
    const formed = trade.zone_created_ts ? toEpoch(trade.zone_created_ts) : (entered ?? Date.now() / 1000);
    const pad = bar * (intraday ? 240 : 45);        // intraday bars only fill a quarter of the day, so the padding is wider
    const iso = (t) => new Date(t * 1000).toISOString().slice(0, 19);
    const end = exited == null ? "" : `&end=${iso(exited + pad)}`;
    const rows = await api(`/api/candles/${encodeURIComponent(trade.instrument_key)}?tf=${tf}&start=${iso(formed - pad)}${end}&limit=4000`);
    bars = rows.map((c) => ({ time: toEpoch(c.ts), open: c.open, high: c.high, low: c.low, close: c.close }));
    series.setData(bars);
    forming = null;
    if (exited == null) {         // a live trade or order: the running candle too, drawn faded (never used for zones)
      try {
        const f = (await api(`/api/forming/${encodeURIComponent(trade.instrument_key)}?tf=${tf}`)).candle;
        const ft = f ? toEpoch(f.ts) : null;
        if (f && (!bars.length || ft > bars[bars.length - 1].time)) {
          forming = { time: ft, open: f.open, high: f.high, low: f.low, close: f.close };
          bars.push(forming);
          series.update(faded(forming));
        }
      } catch (e) { /* the chart works without it */ }
    }
    for (const l of lines) series.removePriceLine(l);
    const add = (price, color) => series.createPriceLine({ price, title: "", color, lineVisible: false, axisLabelVisible: true });
    lines = [add(trade.entry, C.brass), add(trade.stop, C.supply), add(trade.target, C.demand)];
    const buy = trade.side === "demand";
    const marks = entered == null ? [] : [{ time: snap(entered), position: buy ? "belowBar" : "aboveBar", shape: buy ? "arrowUp" : "arrowDown", color: C.brass, text: buy ? "Buy" : "Sell" }];
    if (trade.exit_ts) marks.push({ time: snap(exited), position: buy ? "aboveBar" : "belowBar", shape: "circle", color: trade.result === "win" ? C.demand : trade.result === "loss" ? C.supply : C.muted, text: trade.result === "win" ? "Target" : trade.result === "loss" ? "Stopped" : "Open" });
    markerLayer.setMarkers(marks.filter((m) => m.time != null).sort((a, b) => a.time - b.time));
    overlay.set({ side: trade.side, tf, proximal: trade.zone_proximal ?? trade.entry, distal: trade.zone_distal ?? trade.stop, entry: trade.entry,
      stop: trade.stop, target: trade.target, formed, entered, exited, result: trade.result, rangeEnd });
    const i0 = bars.findIndex((b) => b.time >= formed), i1 = exited == null ? -1 : bars.findIndex((b) => b.time >= exited);
    const span = Math.max((i1 < 0 ? bars.length : i1) - Math.max(i0, 0), 10);
    chart.timeScale().setVisibleLogicalRange({ from: Math.max(i0, 0) - Math.max(span * 0.6, 20), to: (i1 < 0 ? bars.length : i1) + Math.max(span * 0.6, 20) });
    return bars.length;
  }
  // One live price on the stock chart: the running candle grows, or the next one starts. A closed candle is never
  // changed. For a week or longer the running candle comes from the server (show), and ticks only move it.
  // `t` is the round's IST time as epoch, as toEpoch reads it.
  let tfNow = null, forming = null;
  const faded = (b) => ({ ...b, color: "rgba(160,174,192,0.45)", wickColor: "rgba(160,174,192,0.8)", borderColor: "rgba(160,174,192,0.9)" });
  function tick(price, t) {
    if (!chart || !bars.length || !(price > 0) || !tfNow) return;
    const sec = BAR[tfNow] || 86400, last = bars[bars.length - 1];
    let start;
    if (sec < 86400) { const open = Math.floor(t / 86400) * 86400 + 9 * 3600 + 15 * 60; start = t < open ? null : open + Math.floor((t - open) / sec) * sec; }
    else if (sec === 86400) start = Math.floor(t / 86400) * 86400;
    else start = forming ? forming.time : null;
    if (start == null || start < last.time) return;
    if (start === last.time) {
      if (last !== forming) return;                        // a closed candle: left as it is
      last.high = Math.max(last.high, price); last.low = Math.min(last.low, price); last.close = price;
    } else {
      forming = { time: start, open: price, high: price, low: price, close: price };
      bars.push(forming);
    }
    series.update(faded(forming));
  }
  return { show, tick, setTf: (tf) => { tfNow = tf; } };
})();
