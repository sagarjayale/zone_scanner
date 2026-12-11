// GTF EYE page: stocks whose price is approaching, in or reacting from an HTF demand or supply zone of the chosen mode.
// The server sends every stock once per mode; the buttons filter on the page, so nothing waits on a click.
(function () {
  const $ = (id) => document.getElementById(id);
  const KEY = "zoneScanner.eye";
  const DEFAULTS = { crit: ["approaching"], side: "demand", kind: "standard", mode: "DAILY", score: "0", ltf: "0", search: "" };
  let prefs = loadPrefs(KEY, DEFAULTS);
  if (!Array.isArray(prefs.crit)) prefs.crit = prefs.criteria === "inzone" ? ["in_zone", "reacting"] : ["approaching"];   // the old single choice
  delete prefs.criteria;
  if (!EYE_MODES.includes(prefs.mode)) prefs.mode = "DAILY";
  let data = null;

  // the three yellow toggles
  function toggle(id, field) {
    const box = $(id);
    const press = () => box.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.v === prefs[field])));
    box.addEventListener("click", (e) => {
      const b = e.target.closest("button");
      if (!b) return;
      prefs[field] = b.dataset.v; press(); savePrefs(KEY, prefs); render();
    });
    return press;
  }
  // criteria: Approaching, In zone, Reacting, one or more (the last one on stays on)
  function multi(id) {
    const box = $(id);
    const press = () => box.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", String(prefs.crit.includes(b.dataset.v))));
    box.addEventListener("click", (e) => {
      const b = e.target.closest("button");
      if (!b) return;
      const on = new Set(prefs.crit);
      if (on.has(b.dataset.v)) { if (on.size > 1) on.delete(b.dataset.v); } else on.add(b.dataset.v);
      prefs.crit = ["approaching", "in_zone", "reacting"].filter((v) => on.has(v)); press(); savePrefs(KEY, prefs); render();
    });
    return press;
  }
  const presses = [multi("t-criteria"), toggle("t-side", "side"), toggle("t-kind", "kind")];
  buildFreshnessSelect($("f-fresh"), () => { data = null; render(); loader.load(prefs.mode); });

  // Daily ... Yearly
  const tfBox = $("t-mode");
  for (const m of EYE_MODES) tfBox.append(el("button", { "data-v": m }, MODE_LABEL[m]));
  const pressMode = () => tfBox.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.v === prefs.mode)));
  tfBox.addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b || b.dataset.v === prefs.mode) return;
    prefs.mode = b.dataset.v; pressMode(); savePrefs(KEY, prefs);
    data = null; render(); loader.load(prefs.mode);
  });

  buildGroupSelect($("f-group"));
  $("f-group").onchange = () => { saveGroup($("f-group").value); render(); };
  $("f-score").value = prefs.score;
  $("f-score").onchange = () => { prefs.score = $("f-score").value; savePrefs(KEY, prefs); render(); };
  $("f-ltf").value = prefs.ltf || "0";
  $("f-ltf").onchange = () => { prefs.ltf = $("f-ltf").value; savePrefs(KEY, prefs); render(); };
  $("f-search").value = prefs.search;
  $("f-search").oninput = () => { prefs.search = $("f-search").value; savePrefs(KEY, prefs); render(); };
  $("f-reset").onclick = () => {
    const modeChanged = prefs.mode !== DEFAULTS.mode;
    prefs = { ...DEFAULTS, crit: [...DEFAULTS.crit] }; savePrefs(KEY, prefs);
    $("f-score").value = prefs.score; $("f-ltf").value = prefs.ltf; $("f-search").value = ""; presses.forEach((p) => p()); pressMode();
    const freshChanged = loadFreshness() !== "fresh";
    saveFreshness("fresh"); $("f-fresh").value = "fresh";
    if (modeChanged || freshChanged) { data = null; loader.load(prefs.mode); }
    render();
  };

  function wanted(r) {
    const z = r[prefs.side];
    if (!z || !z.state) return null;
    if (!prefs.crit.includes(z.state)) return null;
    if (z.score < Number(prefs.score)) return null;                              // HTF: the zone on the card
    if (Number(prefs.ltf || 0) && !(r.ltf_score != null && r.ltf_score >= Number(prefs.ltf))) return null;   // LTF: the mode's entry zone
    if (prefs.kind === "gtf" && r.signal !== (prefs.side === "demand" ? "BUY" : "SELL")) return null;
    const s = prefs.search.trim().toUpperCase();
    if (s && !r.symbol.toUpperCase().includes(s)) return null;
    return z;
  }

  function extraLine(r, z) {
    if (z.state === "in_zone") return "in zone";
    if (z.state === "reacting") return `reacting, ${z.distance_pct}% away (${z.reaction_r}× zone)${z.touched_ago ? `, touched ${z.touched_ago === 1 ? "on the last candle" : `${z.touched_ago} candles ago`}` : ""}`;
    return `${z.distance_pct}% ${z.side === "demand" ? "above" : "below"} the zone`;
  }

  function render() {
    const cards = $("cards");
    const label = MODE_LABEL[prefs.mode];
    if (!data) { $("s-line").textContent = `Loading ${label} zones`; cards.replaceChildren(); return; }
    const rows = inGroup(data, $("f-group").value);
    const shown = [];
    for (const r of rows) { const z = wanted(r); if (z) shown.push([r, z]); }
    const ORDER = { in_zone: 0, reacting: 1, approaching: 2 };
    shown.sort((a, b) => ORDER[a[1].state] - ORDER[b[1].state] || a[1].distance_pct - b[1].distance_pct);
    cards.replaceChildren(...shown.map(([r, z]) => stockCard(r, prefs.mode, z, `${extraLine(r, z)} · ${scorePair(z.score, r.ltf_score)}`)));
    const WORD = { approaching: "approaching", in_zone: "in", reacting: "reacting from" };
    const crit = prefs.crit.map((c) => WORD[c]).join(", ").replace(/, ([^,]*)$/, " or $1");
    const fresh = { fresh: "fresh ", tested: "fresh or once-tested ", all: "" }[data.freshness] ?? "";
    $("s-line").textContent = `${shown.length} of ${rows.length} stocks ${crit} a ${fresh}${label.toLowerCase()} ${prefs.side} zone` +
      (prefs.kind === "gtf" ? `, with a GTF ${prefs.side === "demand" ? "long" : "short"} signal` : "") + ". Click a stock to open its chart." + waitingText(data);
    if (!shown.length) cards.append(el("p", { class: "lede" }, "No stock matches these filters right now."));
    const tf = TF_LABEL[data.frames[0]].toLowerCase();
    $("help").textContent = `Approaching: the price is within ${data.approach_pct}% of the proximal line of the nearest ${tf} zone (Settings, approach %). ` +
      `In zone: the price is between the proximal and distal lines. Reacting: one of the last ${data.react_candles} closed ${tf} candles touched the zone and the price is back outside it, not yet more than ${data.react_max_r} zone heights away. ` +
      `${FRESH_HELP[data.freshness] || ""} ` +
      `Standard mode: the ${tf} zone only. GTF mode: only stocks whose full GTF chain (curve, ITF trend, LTF zone) gives the same side, as on the Dashboard.`;
  }

  const loader = eyeLoader((d) => { if (d.mode === prefs.mode) { data = d; render(); } },
    (e) => { $("s-line").textContent = `Could not load the zones: ${e.message}`; });
  presses.forEach((p) => p()); pressMode(); render();
  loader.load(prefs.mode);
  loader.every(() => prefs.mode);
  showToken($("token"));
  setInterval(() => showToken($("token")), 30000);
})();
