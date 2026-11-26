/* Market section of the dashboard: price and supply per card game.
 *
 * Renders changes/market.json (built by app/market.py); computes nothing but
 * period slices of it. Charts are hand-rolled inline SVG like the dashboard's
 * sparklines -- no chart library in the exe.
 *
 * The price figure is a chain-linked index, not an average price: an average
 * moves whenever a card is added to tracking, the index doesn't. See the
 * module docstring of app/market.py.
 */
(function () {
  "use strict";
  const { escapeHtml, fetchJSON } = window.CW;

  // Colour follows the game, never its rank: a fixed slot per game.
  const GAME_ORDER = ["Pokemon", "OnePiece", "YuGiOh", "Magic", "Lorcana",
    "FleshAndBlood", "DigimonCardGame", "DragonBallSuper"];
  const PERIODS = [
    { key: "4w", label: "4 weeks", weeks: 4 },
    { key: "13w", label: "3 months", weeks: 13 },
    { key: "26w", label: "6 months", weeks: 26 },
  ];
  const FEW_PRODUCTS = 5;
  const STORE = "cw.market";

  let data = null;
  const state = Object.assign({ game: "all", period: "13w" },
    (function () { try { return JSON.parse(localStorage.getItem(STORE)) || {}; } catch (e) { return {}; } })());

  // ------------------------------------------------------------ formatting
  const nf0 = new Intl.NumberFormat("en-GB", { maximumFractionDigits: 0 });
  const nf1 = new Intl.NumberFormat("en-GB", { maximumFractionDigits: 1, minimumFractionDigits: 1 });
  const fmtInt = (v) => (v == null ? "—" : nf0.format(v));
  const fmtPct = (v, signed) => (v == null || !isFinite(v) ? "—" :
    (signed && v > 0 ? "+" : "") + nf1.format(v) + " %");
  function fmtEur(v) {
    if (v == null) return "—";
    if (v >= 1e6) return nf1.format(v / 1e6) + " M€";
    if (v >= 1e4) return nf0.format(v / 1e3) + " k€";
    return nf0.format(v) + " €";
  }
  function fmtDate(iso) {
    const [y, m, d] = iso.split("-");
    return d + "." + m + ".";
  }
  function fmtAgo(iso) {
    const s = (Date.now() - new Date(iso).getTime()) / 1000;
    if (s < 5400) return Math.max(1, Math.round(s / 60)) + " min ago";
    if (s < 129600) return Math.round(s / 3600) + " h ago";
    return Math.round(s / 86400) + " days ago";
  }

  // ------------------------------------------------------------ data helpers
  const period = () => PERIODS.find((p) => p.key === state.period) || PERIODS[1];
  const points = (arr, w) => arr.slice(-(w + 1));   // w steps = w+1 points
  const steps = (arr, w) => arr.slice(-w);
  const sum = (a) => a.reduce((s, v) => s + (v || 0), 0);

  function firstValue(arr) {
    for (const v of arr) if (v != null) return v;
    return null;
  }
  function change(arr) {                             // % from first to last value
    const a = firstValue(arr), b = arr[arr.length - 1];
    return a && b != null ? (b / a - 1) * 100 : null;
  }
  function rebase(arr) {                             // 100 at the period's first value
    const a = firstValue(arr);
    return arr.map((v) => (v == null || !a ? null : v / a * 100));
  }
  function gamesInOrder() {
    const keys = Object.keys(data.games);
    return keys.sort((a, b) => {
      const ia = GAME_ORDER.indexOf(a), ib = GAME_ORDER.indexOf(b);
      return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib) || a.localeCompare(b);
    });
  }
  const slotOf = (game) => {
    const i = gamesInOrder().indexOf(game);
    return "var(--mk-s" + ((i % 8) + 1) + ")";
  };
  const selected = () => (state.game !== "all" && data.games[state.game]) || data.all;

  // ------------------------------------------------------------ charts
  function niceTicks(lo, hi, n) {
    if (lo === hi) { lo -= 1; hi += 1; }
    const raw = (hi - lo) / n, mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw);
    // Cover [lo, hi] completely: the top tick is the first one at or above hi.
    const start = Math.floor(lo / step) * step, out = [];
    let v = start;
    do { out.push(Math.round(v * 1000) / 1000); v += step; } while (out[out.length - 1] < hi - 1e-9);
    return out;
  }

  // series: [{label, color, values, strong, dash}]; labels: ISO dates
  function lineChart(el, labels, series, opts) {
    const W = Math.max(280, el.clientWidth || 480), H = 220;
    const pad = { l: 38, r: 92, t: 10, b: 22 };
    const pw = W - pad.l - pad.r, ph = H - pad.t - pad.b;
    const all = series.flatMap((s) => s.values.filter((v) => v != null));
    if (!all.length) { el.innerHTML = '<div class="dash-empty">Not enough history yet.</div>'; return; }
    const ticks = niceTicks(Math.min(...all), Math.max(...all), 4);
    const lo = ticks[0], hi = ticks[ticks.length - 1];
    const x = (i) => pad.l + (labels.length < 2 ? pw / 2 : i / (labels.length - 1) * pw);
    const y = (v) => pad.t + ph - (v - lo) / (hi - lo) * ph;

    let svg = '<svg class="mk-svg" width="' + W + '" height="' + H + '" viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="' + escapeHtml(opts.title) + '">';
    for (const t of ticks) {
      svg += '<line class="mk-grid' + (t === opts.base ? " mk-base" : "") + '" x1="' + pad.l + '" x2="' + (pad.l + pw) + '" y1="' + y(t) + '" y2="' + y(t) + '"/>' +
        '<text class="mk-axis" x="' + (pad.l - 6) + '" y="' + (y(t) + 3) + '" text-anchor="end">' + t + "</text>";
    }
    const xl = labels.length > 1 ? [0, Math.floor((labels.length - 1) / 2), labels.length - 1] : [0];
    for (const i of xl) {
      svg += '<text class="mk-axis" x="' + x(i) + '" y="' + (H - 6) + '" text-anchor="' + (i === 0 ? "start" : i === labels.length - 1 ? "end" : "middle") + '">' + fmtDate(labels[i]) + "</text>";
    }
    // Lines; draw the highlighted one last so it sits on top.
    const ends = [];
    const ordered = series.slice().sort((a, b) => (a.strong ? 1 : 0) - (b.strong ? 1 : 0));
    for (const s of ordered) {
      let d = "", pen = false, last = null;
      s.values.forEach((v, i) => {
        if (v == null) { pen = false; return; }
        d += (pen ? "L" : "M") + x(i).toFixed(1) + " " + y(v).toFixed(1);
        pen = true; last = [i, v];
      });
      if (!d) continue;
      svg += '<path d="' + d + '" fill="none" stroke="' + s.color + '" stroke-width="' + (s.strong ? 2.5 : 2) + '"' +
        (s.dash ? ' stroke-dasharray="5 4"' : "") + ' stroke-linejoin="round" stroke-linecap="round"' +
        (s.dim ? ' opacity="0.45"' : "") + "/>";
      if (last) ends.push({ s, x: x(last[0]), y: y(last[1]), v: last[1] });
    }
    // Direct end labels, nudged apart so they never overlap.
    ends.sort((a, b) => a.y - b.y);
    for (let i = 0; i < ends.length; i++) {
      ends[i].ly = i ? Math.max(ends[i].y, ends[i - 1].ly + 13) : ends[i].y;
    }
    for (const e of ends) {
      const ly = e.ly || e.y;
      svg += '<circle cx="' + e.x + '" cy="' + e.y + '" r="4" fill="' + e.s.color + '" stroke="var(--mk-surface)" stroke-width="2"' + (e.s.dim ? ' opacity="0.45"' : "") + "/>" +
        '<text class="mk-end' + (e.s.strong ? " mk-strong" : "") + '" x="' + (e.x + 8) + '" y="' + (ly + 4) + '">' +
        escapeHtml(e.s.label) + " " + Math.round(e.v) + "</text>";
    }
    svg += '<line class="mk-cross" x1="0" x2="0" y1="' + pad.t + '" y2="' + (pad.t + ph) + '" style="display:none"/>' +
      '<rect class="mk-hit" x="' + pad.l + '" y="' + pad.t + '" width="' + pw + '" height="' + ph + '"/></svg>';
    el.innerHTML = '<div class="mk-plot">' + svg + '<div class="mk-tip"></div></div>';

    const plot = el.firstChild, hit = plot.querySelector(".mk-hit"),
      cross = plot.querySelector(".mk-cross"), tip = plot.querySelector(".mk-tip");
    hit.addEventListener("mousemove", (ev) => {
      const r = plot.getBoundingClientRect();
      const px = ev.clientX - r.left;
      const i = Math.max(0, Math.min(labels.length - 1, Math.round((px - pad.l) / pw * (labels.length - 1))));
      cross.setAttribute("x1", x(i)); cross.setAttribute("x2", x(i)); cross.style.display = "";
      const rows = series.filter((s) => s.values[i] != null)
        .sort((a, b) => b.values[i] - a.values[i])
        .map((s) => '<div><span class="mk-key" style="background:' + s.color + '"></span>' +
          escapeHtml(s.label) + " <b>" + opts.fmt(s.values[i]) + "</b></div>").join("");
      tip.innerHTML = "<div class=\"mk-tip-h\">Week to " + fmtDate(labels[i]) + "</div>" + (rows || "no data");
      tip.style.display = "block";
      let tx = x(i) + 12;
      if (tx + tip.offsetWidth > r.width) tx = x(i) - tip.offsetWidth - 12;
      tip.style.left = tx + "px"; tip.style.top = pad.t + "px";
    });
    hit.addEventListener("mouseleave", () => { cross.style.display = "none"; tip.style.display = "none"; });
  }

  function barChart(el, labels, values, opts) {
    const W = Math.max(280, el.clientWidth || 480), H = 220;
    const pad = { l: 46, r: 8, t: 10, b: 22 };
    const pw = W - pad.l - pad.r, ph = H - pad.t - pad.b;
    const max = Math.max(1, ...values);
    const ticks = niceTicks(0, max, 4), hi = ticks[ticks.length - 1];
    const slot = pw / values.length, bw = Math.max(3, Math.min(28, slot - 2));
    const y = (v) => pad.t + ph - v / hi * ph;
    let svg = '<svg class="mk-svg" width="' + W + '" height="' + H + '" viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="' + escapeHtml(opts.title) + '">';
    for (const t of ticks) {
      svg += '<line class="mk-grid" x1="' + pad.l + '" x2="' + (pad.l + pw) + '" y1="' + y(t) + '" y2="' + y(t) + '"/>' +
        '<text class="mk-axis" x="' + (pad.l - 6) + '" y="' + (y(t) + 3) + '" text-anchor="end">' + fmtInt(t) + "</text>";
    }
    values.forEach((v, i) => {
      const bx = pad.l + i * slot + (slot - bw) / 2, h = y(0) - y(v);
      if (v > 0) {
        const r = Math.min(4, bw / 2, h);
        svg += '<path class="mk-bar" data-i="' + i + '" d="M' + bx + "," + y(0) + "V" + (y(0) - h + r) +
          "q0,-" + r + " " + r + ",-" + r + "H" + (bx + bw - r) + "q" + r + ",0 " + r + "," + r + "V" + y(0) + 'Z"/>';
      }
      if (i === 0 || i === values.length - 1 || i === Math.floor((values.length - 1) / 2)) {
        svg += '<text class="mk-axis" x="' + (bx + bw / 2) + '" y="' + (H - 6) + '" text-anchor="middle">' + fmtDate(labels[i]) + "</text>";
      }
      svg += '<rect class="mk-hit" data-i="' + i + '" x="' + (pad.l + i * slot) + '" y="' + pad.t + '" width="' + slot + '" height="' + ph + '"/>';
    });
    el.innerHTML = '<div class="mk-plot">' + svg + '</svg><div class="mk-tip"></div></div>';
    const plot = el.firstChild, tip = plot.querySelector(".mk-tip");
    plot.querySelectorAll(".mk-hit").forEach((h) => {
      h.addEventListener("mouseenter", () => {
        const i = +h.dataset.i;
        plot.querySelectorAll(".mk-bar").forEach((b) => b.classList.toggle("mk-hl", +b.dataset.i === i));
        tip.innerHTML = opts.tip(i);
        tip.style.display = "block";
        const r = plot.getBoundingClientRect(), cx = pad.l + (i + 0.5) * slot;
        let tx = cx + 12;
        if (tx + tip.offsetWidth > r.width) tx = cx - tip.offsetWidth - 12;
        tip.style.left = tx + "px"; tip.style.top = pad.t + "px";
      });
      h.addEventListener("mouseleave", () => {
        tip.style.display = "none";
        plot.querySelectorAll(".mk-hl").forEach((b) => b.classList.remove("mk-hl"));
      });
    });
  }

  // ------------------------------------------------------------ rendering
  function tile(value, label, sub, tone) {
    return '<div class="mk-tile"><div class="mk-v' + (tone ? " mk-" + tone : "") + '">' + value + "</div>" +
      '<div class="mk-k">' + label + "</div>" + (sub ? '<div class="mk-sub">' + sub + "</div>" : "") + "</div>";
  }
  const tone = (v) => (v == null ? "" : v > 0.5 ? "up" : v < -0.5 ? "down" : "");

  function controls() {
    const chip = (kind, key, label, on, color) =>
      '<button type="button" class="mk-chip' + (on ? " mk-on" : "") + '" data-' + kind + '="' + key + '">' +
      (color ? '<span class="mk-key" style="background:' + color + '"></span>' : "") + escapeHtml(label) + "</button>";
    let html = '<div class="mk-controls"><div class="mk-group" role="group" aria-label="Card game">' +
      chip("game", "all", "All games", state.game === "all");
    for (const g of gamesInOrder()) {
      html += chip("game", g, data.games[g].label + " (" + data.games[g].products + ")", state.game === g, slotOf(g));
    }
    html += '</div><div class="mk-group" role="group" aria-label="Period">';
    for (const p of PERIODS) html += chip("period", p.key, p.label, state.period === p.key);
    return html + "</div></div>";
  }

  function tiles(sel, w) {
    const idxChange = change(points(sel.index, w));
    const stockChange = change(points(sel.stock_index, w));
    const n = sel.matched[sel.matched.length - 1] || 0;
    const up = sel.up[sel.up.length - 1] || 0, down = sel.down[sel.down.length - 1] || 0;
    const removed4 = sum(steps(sel.removed, 4)), added4 = sum(steps(sel.added, 4));
    const stockNow = sel.stock[sel.stock.length - 1];
    const stock4 = sel.stock[sel.stock.length - 5];
    const days = removed4 ? stockNow / (removed4 / 28) : null;
    const through = removed4 && (stock4 + added4) ? removed4 / (stock4 + added4) * 100 : null;
    const svf = sel.now.sold_vs_floor;
    return '<div class="mk-tiles">' +
      tile(fmtPct(idxChange, true), "Price index, " + period().label,
        "floor prices of " + fmtInt(n) + " products, like for like", tone(idxChange)) +
      tile(n ? Math.round(up / n * 100) + " % ↑ · " + Math.round(down / n * 100) + " % ↓" : "—",
        "Breadth, last week", "products whose floor rose / fell by more than 2 %") +
      tile(fmtPct(stockChange, true), "Supply, " + period().label,
        fmtInt(stockNow) + " items on offer now") +
      tile(fmtInt(Math.round(removed4 / 4)), "Sold or delisted per week",
        "last 4 weeks · " + fmtInt(Math.round(added4 / 4)) + " newly listed per week") +
      tile(days == null ? "—" : fmtInt(days) + " days", "Days of supply",
        "stock ÷ sold per day, last 4 weeks") +
      tile(fmtPct(through), "Sell-through, 4 weeks", "share of the stock that sold or was delisted") +
      tile(fmtPct(svf, true), "Sales vs floor",
        "median sale price against the cheapest ask (" + fmtInt(sel.now.sold_vs_floor_n) + " products)", tone(svf)) +
      tile(fmtInt(sel.products), "Products tracked",
        "≈ " + fmtEur(sel.now.stock_value) + " stock at floor · median floor " + fmtEur(sel.now.median_floor)) +
      "</div>";
  }

  function table(sel, w) {
    const rows = state.game === "all"
      ? gamesInOrder().map((g) => ({ g: data.games[g], color: slotOf(g) }))
      : Object.values(sel.types || {}).map((g) => ({ g }));
    let html = '<table class="mk-table"><thead><tr><th>' + (state.game === "all" ? "Game" : "Product type") +
      "</th><th>Products</th><th>Price, " + period().label + "</th><th>Supply, " + period().label +
      "</th><th>Sold / week</th><th>Median floor</th><th>Sales vs floor</th></tr></thead><tbody>";
    for (const { g, color } of rows) {
      const p = change(points(g.index, w)), s = change(points(g.stock_index, w));
      html += "<tr><td>" + (color ? '<span class="mk-key" style="background:' + color + '"></span>' : "") +
        escapeHtml(g.label) + (g.products < FEW_PRODUCTS ? ' <span class="mk-few" title="Few products: the figures are noisy">few</span>' : "") +
        "</td><td>" + g.products + '</td><td class="mk-' + tone(p) + '">' + fmtPct(p, true) +
        "</td><td>" + fmtPct(s, true) + "</td><td>" + fmtInt(Math.round(sum(steps(g.removed, w)) / w)) +
        "</td><td>" + fmtEur(g.now.median_floor) + "</td><td>" + fmtPct(g.now.sold_vs_floor, true) + "</td></tr>";
    }
    return html + "</tbody></table>";
  }

  function render() {
    const root = document.getElementById("marketPanel");
    if (!data) return;
    const sel = selected(), w = period().weeks;
    const labels = points(data.weeks, w);
    root.innerHTML = controls() +
      (sel.products < FEW_PRODUCTS ? '<div class="mk-note">Only ' + sel.products + " product" + (sel.products === 1 ? "" : "s") + " tracked for this game, so its figures move with single cards.</div>" : "") +
      tiles(sel, w) +
      '<div class="mk-charts">' +
        '<div class="mk-chart"><h3 class="dash-subhead">Price index by game</h3><div class="mk-cap">Floor prices, like for like, 100 at the start of the period</div><div id="mkPrice"></div></div>' +
        '<div class="mk-chart"><h3 class="dash-subhead">Supply by game</h3><div class="mk-cap">Items on offer among products already tracked, 100 at the start</div><div id="mkSupply"></div></div>' +
        '<div class="mk-chart"><h3 class="dash-subhead">Sold or delisted per week' + (state.game === "all" ? "" : ", " + escapeHtml(sel.label)) + '</h3><div class="mk-cap">Items whose listing ended that week. A week with few downloads shows few.</div><div id="mkFlow"></div></div>' +
      "</div>" + table(sel, w) +
      '<div class="mk-foot">Updated ' + fmtAgo(data.generated) + ". Hover a chart for values per week.</div>";

    root.querySelectorAll("[data-game]").forEach((b) => b.addEventListener("click", () => set({ game: b.dataset.game })));
    root.querySelectorAll("[data-period]").forEach((b) => b.addEventListener("click", () => set({ period: b.dataset.period })));

    const multi = (key) => {
      const s = gamesInOrder().map((g) => ({
        label: data.games[g].label, color: slotOf(g),
        values: rebase(points(data.games[g][key], w)),
        strong: state.game === g, dim: state.game !== "all" && state.game !== g,
      }));
      s.push({ label: "All", color: "var(--mk-neutral)", dash: true,
        values: rebase(points(data.all[key], w)), strong: state.game === "all" });
      return s;
    };
    const fmtIdx = (v) => nf1.format(v);
    lineChart(document.getElementById("mkPrice"), labels, multi("index"), { title: "Price index by game", fmt: fmtIdx, base: 100 });
    lineChart(document.getElementById("mkSupply"), labels, multi("stock_index"), { title: "Supply by game", fmt: fmtIdx, base: 100 });
    const removed = steps(sel.removed, w), added = steps(sel.added, w), wl = labels.slice(1);
    barChart(document.getElementById("mkFlow"), wl, removed, {
      title: "Items sold or delisted per week",
      tip: (i) => '<div class="mk-tip-h">Week to ' + fmtDate(wl[i]) + "</div>" +
        "Sold or delisted <b>" + fmtInt(removed[i]) + "</b><br>Newly listed <b>" + fmtInt(added[i]) + "</b>",
    });
  }

  function set(patch) {
    Object.assign(state, patch);
    try { localStorage.setItem(STORE, JSON.stringify({ game: state.game, period: state.period })); } catch (e) { /* private mode */ }
    render();
  }

  async function main() {
    const root = document.getElementById("marketPanel");
    if (!root) return;
    try {
      data = await fetchJSON(CW.cfg().marketUrl);
    } catch (e) {
      root.innerHTML = '<div class="dash-empty">Market statistics aren\'t available yet. They are built during the next import.</div>';
      return;
    }
    if (state.game !== "all" && !data.games[state.game]) state.game = "all";
    render();
    let t = null;
    window.addEventListener("resize", () => { clearTimeout(t); t = setTimeout(render, 150); });
  }

  document.addEventListener("DOMContentLoaded", main);
})();
