/* Ledger page: dashboard, charts, entry table and editor.
 *
 * Fetches /api/ledger (entries already enriched by app/ledger.py) and does all
 * filtering and aggregation client-side, so tiles/charts/tables always reflect
 * the active filters. Aggregation mirrors ledger.summarize(). Charts are
 * hand-rolled inline SVG like market.js.
 */
(function () {
  "use strict";
  const CFG = window.LEDGER_CFG;
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  // ------------------------------------------------------------ formatting
  const eurFmt = new Intl.NumberFormat("de-DE", { style: "currency", currency: "EUR" });
  const fmt = (v) => (v == null || !isFinite(v) ? "—" : eurFmt.format(v));
  const nfInt = new Intl.NumberFormat("de-DE", { maximumFractionDigits: 0 });
  function fmtShort(v) {
    const a = Math.abs(v);
    if (a >= 10000) return nfInt.format(Math.round(v / 1000)) + "k";
    if (a >= 1000) return (v / 1000).toFixed(1).replace(".", ",") + "k";
    return nfInt.format(Math.round(v));
  }
  const MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const fmtMonth = (m) => MON[parseInt(m.slice(5, 7), 10) - 1] + " " + m.slice(0, 4);
  const fmtMonthShort = (m) => MON[parseInt(m.slice(5, 7), 10) - 1] + " " + m.slice(2, 4);
  const fmtDate = (d) => (d ? d.slice(8, 10) + "." + d.slice(5, 7) + "." + d.slice(0, 4) : "");
  const signed = (v) => (v > 0 ? "+" : "") + fmt(v);
  const cls = (v) => (v > 0.004 ? "lg-up" : v < -0.004 ? "lg-down" : "");
  const gameLabel = (g) => (g ? CFG.games[g] || g : "(unset)");
  const productLabel = (p) => (p ? CFG.products[p] || p : "(unset)");
  const fmtGrade = (e) => (e.grade_company ? e.grade_company + (e.grade != null ? " " + String(e.grade).replace(/\.0$/, "") : "") : "");
  const cardHref = (c) => "/?name=" + encodeURIComponent(c + ".json");
  const countsAsStock = (e) => e.kind === "purchase" && e.product !== "service";

  function cardLabel(c) {
    const p = c.split("_");
    return { name: (p.slice(4).join(" ") || p[p.length - 1] || c).replace(/-/g, " "),
      set: (p[3] || "").replace(/-/g, " "), game: p[0] };
  }

  // "2 opened, 1 traded away"
  function removalSummary(e) {
    const by = {};
    for (const r of e.removals || []) by[r.reason] = (by[r.reason] || 0) + r.quantity;
    return Object.keys(by).map((k) => by[k] + " " + ((CFG.removalReasons || {})[k] || k).toLowerCase()).join(", ");
  }
  function cardTitle(c) { const l = cardLabel(c); return l.name + (l.set ? " (" + l.set + ")" : ""); }

  // ------------------------------------------------------------ state
  let ALL = [];
  const F = { q: "", year: "", month: "", kind: "", game: "", product: "", platform: "", status: "", card: "", min: "", max: "" };
  const UNSET = "*unset*";
  const view = { period: "all" };
  const FKEYS = Object.keys(F);

  function loadFiltersFromUrl() {
    const p = new URLSearchParams(location.search);
    for (const k of FKEYS) if (p.get(k)) F[k] = p.get(k);
  }
  function saveFiltersToUrl() {
    const p = new URLSearchParams();
    for (const k of FKEYS) if (F[k]) p.set(k, F[k]);
    const qs = p.toString();
    history.replaceState(null, "", location.pathname + (qs ? "?" + qs : ""));
  }

  // ------------------------------------------------------------ data
  async function load() {
    const r = await fetch("/api/ledger");
    const d = await r.json();
    ALL = d.entries || [];
    populateSelects();
    render();
  }
  async function post(url, body) {
    const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
    let d;
    try { d = await r.json(); } catch (e) { d = { success: false, message: "Server error (" + r.status + ")" }; }
    return d;
  }

  // "12,50" or "12.5" -> 12.5; blank or junk -> null (no bound)
  function amountBound(v) {
    if (v == null || String(v).trim() === "") return null;
    const n = Number(String(v).trim().replace(/\s|€/g, "").replace(/\.(?=\d{3}(\D|$))/g, "").replace(",", "."));
    return isFinite(n) ? n : null;
  }

  function filtered() {
    const words = F.q.toLowerCase().split(/\s+/).filter(Boolean);
    const minAmt = amountBound(F.min), maxAmt = amountBound(F.max);
    return ALL.filter((e) => {
      if (F.month && e.month !== F.month) return false;
      if (!F.month && F.year && e.month.slice(0, 4) !== F.year) return false;
      if (F.kind && e.kind !== F.kind) return false;
      if (F.game && (F.game === UNSET ? e.game : e.game !== F.game)) return false;
      if (F.product && (F.product === UNSET ? e.product : e.product !== F.product)) return false;
      if (F.platform && (F.platform === UNSET ? e.platform : e.platform !== F.platform)) return false;
      if (F.card && e.canonical_name !== F.card) return false;
      if (minAmt !== null && e.amount < minAmt) return false;
      if (maxAmt !== null && e.amount > maxAmt) return false;
      switch (F.status) {
        case "unpaid": if (e.paid) return false; break;
        case "notreceived": if (e.received) return false; break;
        case "instock": if (!(countsAsStock(e) && e.remaining > 0)) return false; break;
        case "gone": if (!(e.kind === "purchase" && e.gone)) return false; break;
        case "linked": if (!e.canonical_name) return false; break;
        case "unlinkedsales": if (!(e.kind === "sale" && !(e.links && e.links.length))) return false; break;
      }
      if (words.length) {
        const hay = (e.description + " " + e.contact + " " + e.note + " " + e.platform + " " + e.canonical_name).toLowerCase();
        for (const w of words) if (hay.indexOf(w) < 0) return false;
      }
      return true;
    });
  }

  // ------------------------------------------------------------ aggregation (mirrors ledger.summarize)
  const bucket = () => ({ spent: 0, received: 0, net: 0, purchases: 0, sales: 0, cost: 0, profit: 0 });
  function addTo(b, e) {
    if (e.kind === "purchase") { b.spent += e.amount; b.purchases++; }
    else {
      b.received += e.amount; b.sales++;
      b.cost += e.cost_basis || 0;
      b.profit += e.profit != null ? e.profit : e.amount;
    }
    b.net = b.received - b.spent;
  }
  function summarize(entries) {
    const months = {}, years = {}, byGame = {}, byProduct = {}, byPlatform = {}, tot = bucket();
    for (const e of entries) {
      addTo(months[e.month] || (months[e.month] = bucket()), e);
      addTo(years[e.month.slice(0, 4)] || (years[e.month.slice(0, 4)] = bucket()), e);
      addTo(byGame[e.game] || (byGame[e.game] = bucket()), e);
      addTo(byProduct[e.product] || (byProduct[e.product] = bucket()), e);
      addTo(byPlatform[e.platform] || (byPlatform[e.platform] = bucket()), e);
      addTo(tot, e);
    }
    const keys = Object.keys(months).sort(), monthRows = [];
    if (keys.length) {
      let [y, m] = keys[0].split("-").map(Number);
      const last = keys[keys.length - 1];
      for (;;) {
        const k = y + "-" + String(m).padStart(2, "0");
        monthRows.push(Object.assign({ month: k }, months[k] || bucket()));
        if (k >= last) break;
        if (++m === 13) { y++; m = 1; }
      }
    }
    const rows = (d, key) => Object.keys(d).map((k) => Object.assign({ [key]: k }, d[k]))
      .sort((a, b) => (b.spent + b.received) - (a.spent + a.received));
    const stock = entries.filter((e) => countsAsStock(e) && e.remaining > 0);
    Object.assign(tot, {
      stock_items: stock.reduce((s, e) => s + e.remaining, 0),
      stock_cost: stock.reduce((s, e) => s + e.stock_cost, 0),
      stock_market_value: stock.reduce((s, e) => s + (e.market_value || 0), 0),
      stock_priced_cost: stock.reduce((s, e) => s + (e.market_value ? e.stock_cost : 0), 0),
      unpaid: entries.filter((e) => !e.paid).length,
      not_received: entries.filter((e) => !e.received).length,
    });
    return {
      months: monthRows,
      years: Object.keys(years).sort().map((k) => Object.assign({ year: k }, years[k])),
      by_game: rows(byGame, "game"), by_product: rows(byProduct, "product"),
      by_platform: rows(byPlatform, "platform"), totals: tot,
    };
  }

  // ------------------------------------------------------------ tooltip
  const tipEl = $("lgTip");
  document.addEventListener("mousemove", (ev) => {
    const t = ev.target.closest ? ev.target.closest("[data-tip]") : null;
    if (!t) { tipEl.style.display = "none"; return; }
    tipEl.innerHTML = t.getAttribute("data-tip");
    tipEl.style.display = "block";
    const w = tipEl.offsetWidth, h = tipEl.offsetHeight;
    let x = ev.clientX + 14, y = ev.clientY + 14;
    if (x + w > innerWidth - 8) x = ev.clientX - w - 14;
    if (y + h > innerHeight - 8) y = ev.clientY - h - 14;
    tipEl.style.left = Math.max(4, x) + "px"; tipEl.style.top = Math.max(4, y) + "px";
  });
  const tipRow = (color, label, v, sign) => '<div><i class="mk-key" style="background:' + color + '"></i>' + esc(label) + ": <b>" + (sign ? signed(v) : fmt(v)) + "</b></div>";

  // ------------------------------------------------------------ charts
  function niceTicks(lo, hi, n) {
    if (lo === hi) { lo -= 1; hi += 1; }
    const raw = (hi - lo) / n, mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw);
    const out = [];
    let v = Math.floor(lo / step) * step;
    do { out.push(Math.round(v * 1000) / 1000); v += step; } while (out[out.length - 1] < hi - 1e-9);
    return out;
  }
  const COLOR = { spent: "var(--mk-down)", received: "var(--mk-up)", net: "var(--mk-s1)" };
  const NAME = { spent: "Spent", received: "Received", net: "Net" };

  // groups: [{label, spent, received, net, extra?, month?, year?}]; bars: keys; line: key|null
  function groupedChart(el, groups, bars, line, opts) {
    if (!groups.length) { el.innerHTML = '<div class="lg-empty">No data.</div>'; return; }
    const W = Math.max(300, el.clientWidth || 600), H = opts.height || 250;
    const pad = { l: 46, r: 10, t: 10, b: 26 };
    const pw = W - pad.l - pad.r, ph = H - pad.t - pad.b, n = groups.length;
    const vals = groups.flatMap((g) => bars.concat(line ? [line] : []).map((k) => g[k]));
    const ticks = niceTicks(Math.min(0, ...vals), Math.max(0, ...vals), 5);
    const lo = ticks[0], hi = ticks[ticks.length - 1];
    const y = (v) => pad.t + ph - (v - lo) / (hi - lo) * ph;
    const gw = pw / n, bw = Math.max(2, Math.min(opts.maxBar || 18, gw * 0.8 / bars.length - 1));
    let s = '<svg class="lg-svg" width="' + W + '" height="' + H + '" viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="' + esc(opts.title) + '">';
    for (const t of ticks) {
      s += '<line class="' + (t === 0 ? "lg-zero" : "lg-grid") + '" x1="' + pad.l + '" x2="' + (pad.l + pw) + '" y1="' + y(t) + '" y2="' + y(t) + '"/>' +
        '<text class="lg-axis" x="' + (pad.l - 6) + '" y="' + (y(t) + 3) + '" text-anchor="end">' + fmtShort(t) + "</text>";
    }
    const every = Math.max(1, Math.ceil(n / Math.max(2, Math.floor(pw / 56))));
    groups.forEach((g, i) => {
      const cx = pad.l + gw * (i + 0.5), x0 = cx - bw * bars.length / 2;
      bars.forEach((k, j) => {
        const v = g[k], top = y(Math.max(v, 0)), bot = y(Math.min(v, 0));
        if (Math.abs(bot - top) < 0.5) return;
        s += '<rect x="' + (x0 + j * bw + (j ? 1 : 0)).toFixed(1) + '" y="' + top.toFixed(1) + '" width="' + Math.max(1, bw - 1).toFixed(1) + '" height="' + (bot - top).toFixed(1) + '" rx="2" fill="' + COLOR[k] + '"/>';
      });
      if (i % every === 0 || i === n - 1 && n < 12) {
        s += '<text class="lg-axis" x="' + cx + '" y="' + (H - 8) + '" text-anchor="middle">' + esc(g.label) + "</text>";
      }
    });
    if (line) {
      const pts = groups.map((g, i) => (pad.l + gw * (i + 0.5)).toFixed(1) + "," + y(g[line]).toFixed(1));
      s += '<polyline points="' + pts.join(" ") + '" fill="none" stroke="' + COLOR[line] + '" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>';
      if (n <= 30) groups.forEach((g, i) => {
        s += '<circle cx="' + (pad.l + gw * (i + 0.5)).toFixed(1) + '" cy="' + y(g[line]).toFixed(1) + '" r="3" fill="' + COLOR[line] + '" stroke="var(--mk-surface)" stroke-width="2"/>';
      });
    }
    groups.forEach((g, i) => {
      let tip = '<div class="lg-tip-h">' + esc(g.tipLabel || g.label) + "</div>" +
        tipRow(COLOR.spent, "Spent", g.spent) + tipRow(COLOR.received, "Received", g.received) + tipRow(COLOR.net, "Net", g.net, true);
      if (g.cum != null) tip += '<div class="lg-sub">Cumulative net: ' + signed(g.cum) + "</div>";
      if (g.profit != null) tip += '<div class="lg-sub">Realized profit: ' + signed(g.profit) + "</div>";
      s += '<rect class="lg-hit" x="' + (pad.l + gw * i).toFixed(1) + '" y="' + pad.t + '" width="' + gw.toFixed(1) + '" height="' + ph + '"' +
        (g.month ? ' data-month="' + g.month + '"' : "") + (g.year ? ' data-year="' + g.year + '"' : "") + ' data-tip="' + esc(tip) + '"/>';
    });
    el.innerHTML = s + "</svg>";
  }

  // rows: [{label, spent, received}] -> horizontal paired bars
  function hBars(el, rows, title) {
    if (!rows.length) { el.innerHTML = '<div class="lg-empty">No data.</div>'; return; }
    const W = Math.max(300, el.clientWidth || 400), rh = 34, labW = 120, valW = 52;
    const H = rows.length * rh + 4, bw = W - labW - valW;
    const max = Math.max(1, ...rows.map((r) => Math.max(r.spent, r.received)));
    let s = '<svg class="lg-svg" width="' + W + '" height="' + H + '" viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="' + esc(title) + '">';
    rows.forEach((r, i) => {
      const y0 = i * rh + 2, ws = r.spent / max * bw, wr = r.received / max * bw;
      const lab = r.label.length > 18 ? r.label.slice(0, 17) + "…" : r.label;
      s += '<text class="lg-lbl" x="' + (labW - 8) + '" y="' + (y0 + 19) + '" text-anchor="end">' + esc(lab) + "</text>" +
        '<rect x="' + labW + '" y="' + (y0 + 4) + '" width="' + Math.max(ws, r.spent ? 2 : 0).toFixed(1) + '" height="11" rx="3" fill="var(--mk-down)"/>' +
        '<rect x="' + labW + '" y="' + (y0 + 17) + '" width="' + Math.max(wr, r.received ? 2 : 0).toFixed(1) + '" height="11" rx="3" fill="var(--mk-up)"/>' +
        '<text class="lg-val" x="' + (labW + ws + 5) + '" y="' + (y0 + 13) + '">' + (r.spent ? fmtShort(r.spent) : "") + "</text>" +
        '<text class="lg-val" x="' + (labW + wr + 5) + '" y="' + (y0 + 26) + '">' + (r.received ? fmtShort(r.received) : "") + "</text>";
      const tip = '<div class="lg-tip-h">' + esc(r.label) + "</div>" + tipRow(COLOR.spent, "Spent", r.spent) + tipRow(COLOR.received, "Received", r.received) +
        tipRow(COLOR.net, "Net", r.received - r.spent, true) + '<div class="lg-sub">' + r.purchases + " purchases, " + r.sales + " sales</div>";
      s += '<rect class="lg-hit" x="0" y="' + y0 + '" width="' + W + '" height="' + (rh - 2) + '" data-f="' + r.fkey + '" data-v="' + esc(r.fval) + '" data-tip="' + esc(tip) + '"/>';
    });
    el.innerHTML = s + "</svg>";
  }

  // ------------------------------------------------------------ rendering
  function tile(label, value, sub, klass, attrs) {
    return '<div class="mk-tile"><div class="mk-v ' + (klass || "") + '">' + value + '</div><div class="mk-k">' + label + '</div><div class="mk-sub">' + (sub || "&nbsp;") + "</div></div>";
  }

  function renderTiles(sm) {
    const t = sm.totals;
    const pricedOf = t.stock_priced_cost
      ? fmt(t.stock_priced_cost) + " of " + fmt(t.stock_cost) + " cost priced" : "no linked cards priced";
    $("lgTiles").innerHTML =
      tile("Spent", fmt(t.spent), t.purchases + " purchases", "mk-down") +
      tile("Received", fmt(t.received), t.sales + " sales", "mk-up") +
      tile("Net cash flow", signed(t.net), "received minus spent", t.net >= 0 ? "mk-up" : "mk-down") +
      tile("Realized profit", signed(t.profit), "sales minus linked cost basis; unlinked sales count as cost 0", t.profit >= 0 ? "mk-up" : "mk-down") +
      tile("Stock at cost", fmt(t.stock_cost), nfInt.format(t.stock_items) + " copies in stock") +
      tile("Stock market value", t.stock_priced_cost ? fmt(t.stock_market_value) : "—", pricedOf) +
      tile("Open", '<span style="font-size:1.2rem">' + t.unpaid + " / " + t.not_received + "</span>",
        '<a data-status="unpaid"' + (F.status === "unpaid" ? ' class="on" title="Click again to show all"' : ' title="Show only unpaid entries"') + ">unpaid</a> / " +
        '<a data-status="notreceived"' + (F.status === "notreceived" ? ' class="on" title="Click again to show all"' : ' title="Show only entries not received / shipped"') + ">not received</a>");
  }

  function renderPeriodToggle(sm) {
    const years = sm.years.map((y) => y.year);
    const opts = [["all", "All"], ["12", "Last 12 months"]].concat(years.map((y) => [y, y]));
    if (!opts.some((o) => o[0] === view.period)) view.period = "all";
    $("lgPeriod").innerHTML = opts.map((o) =>
      '<button type="button" class="mk-chip' + (o[0] === view.period ? " mk-on" : "") + '" data-period="' + o[0] + '">' + esc(o[1]) + "</button>").join("");
  }

  function renderCharts(sm) {
    renderPeriodToggle(sm);
    let cum = 0;
    const monthsAll = sm.months.map((m) => { cum += m.net; return Object.assign({}, m, { cum, label: fmtMonthShort(m.month), tipLabel: fmtMonth(m.month) }); });
    let months = monthsAll;
    if (view.period === "12") months = monthsAll.slice(-12);
    else if (view.period !== "all") months = monthsAll.filter((m) => m.month.slice(0, 4) === view.period);
    groupedChart($("chMonthly"), months, ["spent", "received"], "net", { title: "Spent and received per month", maxBar: 22 });
    groupedChart($("chYearly"), sm.years.map((y) => Object.assign({}, y, { label: y.year })), ["spent", "received", "net"], null, { title: "Per year", maxBar: 40, height: 220 });
    const mk = (arr, key, labelFn, top) => arr.slice(0, top || 99).map((r) =>
      Object.assign({}, r, { label: labelFn(r[key]), fkey: key, fval: r[key] === "" ? UNSET : r[key] }));
    hBars($("chGame"), mk(sm.by_game, "game", gameLabel), "Spend by game");
    hBars($("chProduct"), mk(sm.by_product, "product", productLabel), "Spend by product type");
    hBars($("chPlatform"), mk(sm.by_platform, "platform", (p) => p || "(unset)", 8), "Spend by platform");
  }

  // Backlinks between a purchase and the sales its copies went to. Each line
  // opens the other entry's editor.
  const when = (x) => (x.date ? fmtDate(x.date) : fmtMonth(x.month));
  function refLine(id, text, title) {
    return '<a class="lg-ref" data-open="' + id + '" title="' + esc(title) + '">' + text + "</a>";
  }
  function soldToHtml(list) {
    const shown = list.slice(0, 3).map((r) => refLine(r.sale_id,
      "→ sold " + r.quantity + "× · " + esc(when(r)) + ' · <span class="' + cls(r.profit) + '">' + fmt(r.revenue) + "</span>",
      "Open sale #" + r.sale_id + (r.platform ? " (" + r.platform + ")" : "") + ": " + fmt(r.revenue) + " for " + r.quantity +
        (r.quantity === 1 ? " copy" : " copies") + ", profit " + signed(r.profit)));
    if (list.length > 3) shown.push('<span class="lg-sub">+ ' + (list.length - 3) + " more sales</span>");
    return '<div class="lg-refs">' + shown.join("") + "</div>";
  }
  function fromHtml(links) {
    const shown = links.slice(0, 3).map((l) => {
      const p = ALL.find((x) => x.id === l.purchase_id);
      const name = p ? (p.description || "#" + p.id) : "#" + l.purchase_id;
      return refLine(l.purchase_id, "← " + l.quantity + "× from " + esc(name.length > 28 ? name.slice(0, 27) + "…" : name) + (p ? " · " + esc(when(p)) : ""),
        "Open purchase #" + l.purchase_id + (p ? ": " + name + ", unit cost " + fmt(p.unit_cost) : ""));
    });
    if (links.length > 3) shown.push('<span class="lg-sub">+ ' + (links.length - 3) + " more</span>");
    return '<div class="lg-refs">' + shown.join("") + "</div>";
  }

  function entryRow(e) {
    const isP = e.kind === "purchase";
    const grade = fmtGrade(e);
    // Linked card: a small thumbnail (same image as the editor's card search)
    // that opens the card page; it grows on hover so the art is recognisable.
    const card = e.canonical_name ? '<a class="lg-thumb" href="' + esc(cardHref(e.canonical_name)) + '" title="Open card page: ' + esc(cardTitle(e.canonical_name)) + '">' +
      '<img loading="lazy" src="/data/images/' + esc(encodeURIComponent(e.canonical_name)) + '.jpg" alt="" onerror="this.parentNode.classList.add(\'noimg\')"></a>' : "";
    const tog = (field, on, title) => '<button type="button" class="lg-tog ' + (on ? "on" : "off") + '" data-act="' + field + '" title="' + esc(title) + '">' + (on ? "✓" : "✗") + "</button>";
    let info;
    if (isP) {
      if (!countsAsStock(e)) info = '<span class="lg-muted">—</span>';
      else if (e.gone) info = '<span class="lg-muted" title="No longer held (opened, traded, sold before the ledger…)">gone</span>' +
        (e.sold_quantity ? '<div class="lg-sub">' + e.sold_quantity + " sold</div>" : "");
      else info = (e.remaining > 0 ? "in stock " + e.remaining + "/" + e.quantity : '<span class="lg-muted">' + (e.removed_quantity && !e.sold_quantity ? "none left" : "sold out") + "</span>") +
        (e.remaining > 0 ? '<button type="button" class="lg-quick" data-quick="remove" title="Take copies out of stock (opened, traded, …)">− remove</button>' : "") +
        (e.removed_quantity ? '<div class="lg-sub">' + esc(removalSummary(e)) + "</div>" : "") +
        (e.market_value != null ? '<div class="lg-sub">≈ ' + fmt(e.market_value) + "</div>" : "");
      if (e.sold_to && e.sold_to.length) info += soldToHtml(e.sold_to);
    } else {
      info = '<span class="' + cls(e.profit) + '">' + signed(e.profit) + "</span>" +
        (e.cost_assumed_zero ? '<div class="lg-sub">cost 0 assumed</div>' : '<div class="lg-sub">cost ' + fmt(e.cost_basis) + "</div>");
      if (e.links && e.links.length) info += fromHtml(e.links);
      if (e.market_at_sale != null) {
        const when = e.market_at_sale_approx ? "end of " + fmtMonth(e.month) + " (no sale date)" : fmtDate(e.date);
        const tip = "Estimated market price on " + when + ": " + fmt(e.market_at_sale_unit) + (e.quantity > 1 ? " × " + e.quantity : "") +
          ". Cheapest comparable listing that day, from the tracked history. Your sale amount is after fees.";
        info += '<div class="lg-sub" title="' + esc(tip) + '">market then ' + (e.market_at_sale_approx ? "~" : "≈ ") + fmt(e.market_at_sale) + "</div>";
      } else if (e.sale_card) {
        info += '<div class="lg-sub lg-muted" title="The linked card had no comparable listing (same grade, language) on the sale date, or wasn\'t tracked yet.">no market data then</div>';
      }
    }
    return '<tr class="lg-row" data-id="' + e.id + '"><td class="l" style="white-space:nowrap">' + (e.date ? fmtDate(e.date) : '<span class="lg-muted">–</span>') + "</td>" +
      '<td class="l"><span class="lg-badge ' + (isP ? "lg-b-p" : "lg-b-s") + '">' + (isP ? "Purchase" : "Sale") + "</span></td>" +
      '<td class="l"><div class="lg-desc">' + card + "<span>" + esc(e.description || "(no description)") + "</span>" +
      (grade ? ' <span class="lg-badge lg-b-g">' + esc(grade) + "</span>" : "") + "</div></td>" +
      '<td class="l">' + esc(e.game ? gameLabel(e.game) : "") + '</td><td class="l">' + esc(e.product ? productLabel(e.product) : "") + '</td><td class="l">' + esc(e.platform) + "</td>" +
      "<td>" + e.quantity + '</td><td class="' + (isP ? "lg-down" : "lg-up") + '" style="white-space:nowrap">' + (isP ? "−" : "+") + fmt(e.amount) + "</td>" +
      '<td class="c">' + tog("paid", e.paid, isP ? (e.paid ? "Paid" : "Not paid yet") : (e.paid ? "Payment received" : "Payment not received")) + "</td>" +
      '<td class="c">' + tog("received", e.received, isP ? (e.received ? "Arrived" : "Not arrived yet") : (e.received ? "Shipped" : "Not shipped yet")) + "</td>" +
      '<td class="l"><span class="lg-ell">' + esc(e.contact) + '</span></td><td class="l"><span class="lg-ell" title="' + esc(e.note) + '">' + esc(e.note) + "</span></td>" +
      '<td class="l" style="white-space:nowrap">' + info + "</td></tr>";
  }

  function renderEntries(list) {
    const head = "<thead><tr><th class='l'>Date</th><th class='l'>Type</th><th class='l'>Description</th><th class='l'>Game</th><th class='l'>Product</th><th class='l'>Platform</th><th>Qty</th><th>Amount</th><th>Paid</th><th>Received</th><th class='l'>Contact</th><th class='l'>Note</th><th class='l'>Stock / profit</th></tr></thead>";
    if (!list.length) { $("lgEntries").innerHTML = head + '<tbody><tr><td colspan="13" class="lg-empty">No entries match.</td></tr></tbody>'; return; }
    const byMonth = new Map();
    for (const e of list) { if (!byMonth.has(e.month)) byMonth.set(e.month, []); byMonth.get(e.month).push(e); }
    const months = Array.from(byMonth.keys()).sort().reverse();
    const out = [];
    for (const m of months) {
      const es = byMonth.get(m).sort((a, b) => ((b.date || "") < (a.date || "") ? -1 : (b.date || "") > (a.date || "") ? 1 : b.id - a.id));
      const b = bucket(); es.forEach((e) => addTo(b, e));
      out.push('<tr class="lg-mrow"><td colspan="13">' + fmtMonth(m) + '<span class="lg-sub">Spent <b class="lg-down">' + fmt(b.spent) + '</b> · Received <b class="lg-up">' + fmt(b.received) +
        '</b> · Net <b class="' + cls(b.net) + '">' + signed(b.net) + "</b> · " + es.length + " entries</span></td></tr>");
      for (const e of es) out.push(entryRow(e));
    }
    $("lgEntries").innerHTML = head + "<tbody>" + out.join("") + "</tbody>";
  }

  // Every active filter as [key, label]; the key is what a chip's × clears.
  function activeFilters() {
    const out = [], opt = (id, v) => { const o = [...$(id).options].find((x) => x.value === v); return o ? o.textContent : v; };
    if (F.q) out.push(["q", "Search: " + F.q]);
    if (F.month) out.push(["month", "Month: " + fmtMonth(F.month)]);
    else if (F.year) out.push(["year", "Year: " + F.year]);
    if (F.kind) out.push(["kind", F.kind === "purchase" ? "Purchases" : "Sales"]);
    if (F.game) out.push(["game", "Game: " + (F.game === UNSET ? "(unset)" : gameLabel(F.game))]);
    if (F.product) out.push(["product", "Product: " + (F.product === UNSET ? "(unset)" : productLabel(F.product))]);
    if (F.platform) out.push(["platform", "Platform: " + (F.platform === UNSET ? "(unset)" : F.platform)]);
    if (F.status) out.push(["status", "Status: " + opt("f-status", F.status)]);
    if (F.min || F.max) out.push(["range", "Amount: " + (F.min && F.max ? F.min + " – " + F.max + " €" : F.min ? "≥ " + F.min + " €" : "≤ " + F.max + " €")]);
    if (F.card) { const l = cardLabel(F.card); out.push(["card", "Card: " + l.name + (l.set ? " (" + l.set + ")" : "")]); }
    return out;
  }
  const chipHtml = (c) => '<span class="mk-chip mk-on" data-chip="' + c[0] + '" title="Remove this filter">' + esc(c[1]) + " &times;</span>";
  function clearFilter(key) {
    if (key === "range") { F.min = ""; F.max = ""; }
    else if (key === "year") { F.year = ""; F.month = ""; }
    else F[key] = "";
  }
  function renderChips(shown) {
    const chips = activeFilters();
    $("f-chips").innerHTML = chips.map(chipHtml).join("");
    // Same filters above the tiles: they and the charts follow the filters
    // too, and the list's controls are far down the page.
    const bar = $("lgActive");
    bar.style.display = chips.length ? "" : "none";
    if (chips.length)
      bar.innerHTML = '<span class="lg-active-l">Filtered · ' + shown + " of " + ALL.length + " entries</span>" + chips.map(chipHtml).join("") +
        '<button type="button" class="btn btn-sm btn-primary" data-reset="1">Reset filters</button>';
  }

  function syncControls(shown) {
    $("f-q").value = F.q; $("f-year").value = F.year; $("f-kind").value = F.kind; $("f-game").value = F.game;
    $("f-product").value = F.product; $("f-platform").value = F.platform; $("f-status").value = F.status;
    if (document.activeElement !== $("f-min")) $("f-min").value = F.min;
    if (document.activeElement !== $("f-max")) $("f-max").value = F.max;
    $("f-count").textContent = shown + " of " + ALL.length + " entries";
    const active = FKEYS.filter((k) => F[k]).length, btn = $("f-clear");
    btn.disabled = !active;
    btn.textContent = active ? "Reset filters (" + active + ")" : "No filters active";
    btn.classList.toggle("btn-primary", !!active);
    btn.classList.toggle("btn-outline-primary", !active);
  }

  function render() {
    const list = filtered(), sm = summarize(list);
    renderTiles(sm); renderCharts(sm); renderEntries(list); renderChips(list.length); syncControls(list.length);
    saveFiltersToUrl();
  }

  function populateSelects() {
    const opt = (v, l) => '<option value="' + esc(v) + '">' + esc(l) + "</option>";
    const uniq = (f) => Array.from(new Set(ALL.map(f)));
    const years = uniq((e) => e.month.slice(0, 4)).sort().reverse();
    $("f-year").innerHTML = opt("", "All years") + years.map((y) => opt(y, y)).join("");
    const withUnset = (vals, lab) => vals.filter(Boolean).sort((a, b) => lab(a).localeCompare(lab(b))).map((v) => opt(v, lab(v))).join("") + (vals.indexOf("") >= 0 ? opt(UNSET, "(unset)") : "");
    $("f-game").innerHTML = opt("", "All games") + withUnset(uniq((e) => e.game), gameLabel);
    $("f-product").innerHTML = opt("", "All products") + withUnset(uniq((e) => e.product), productLabel);
    const platforms = uniq((e) => e.platform);
    $("f-platform").innerHTML = opt("", "All platforms") + withUnset(platforms, (p) => p);
    $("dl-platform").innerHTML = platforms.filter(Boolean).sort().map((p) => '<option value="' + esc(p) + '">').join("");
    $("dl-contact").innerHTML = uniq((e) => e.contact).filter(Boolean).sort().map((p) => '<option value="' + esc(p) + '">').join("");
  }

  // ------------------------------------------------------------ page events
  function bindFilter(id, key, ev) {
    $(id).addEventListener(ev, () => { F[key] = $(id).value; if (key === "year") F.month = ""; render(); });
  }
  bindFilter("f-q", "q", "input"); bindFilter("f-year", "year", "change"); bindFilter("f-kind", "kind", "change");
  bindFilter("f-game", "game", "change"); bindFilter("f-product", "product", "change");
  bindFilter("f-platform", "platform", "change"); bindFilter("f-status", "status", "change");
  bindFilter("f-min", "min", "input"); bindFilter("f-max", "max", "input");
  $("f-clear").addEventListener("click", () => { for (const k of FKEYS) F[k] = ""; render(); });

  // Bulk "gone": the imported history has hundreds of purchases that are long
  // opened or sold, and without this every one of them would count as stock.
  function bulkTargets() { return filtered().filter((e) => e.kind === "purchase" && !e.gone && countsAsStock(e) && e.remaining > 0); }
  $("f-gone").addEventListener("click", () => {
    const n = bulkTargets().length;
    if (!n) { $("f-gone-msg").textContent = "No purchases in stock among the filtered entries."; $("f-gone-msg").style.display = "inline"; return; }
    $("f-gone-msg").textContent = "Mark " + n + " filtered purchase" + (n === 1 ? "" : "s") + " as no longer held?";
    $("f-gone-msg").style.display = "inline";
    $("f-gone-yes").style.display = $("f-gone-no").style.display = "inline-block";
  });
  function hideBulk() { $("f-gone-msg").style.display = $("f-gone-yes").style.display = $("f-gone-no").style.display = "none"; }
  $("f-gone-no").addEventListener("click", hideBulk);
  $("f-gone-yes").addEventListener("click", async () => {
    const ids = bulkTargets().map((e) => e.id);
    hideBulk();
    const r = await post("/api/ledger/bulk", { ids, fields: { gone: true } });
    if (!r.success) { $("f-gone-msg").textContent = r.message || "Could not update."; $("f-gone-msg").style.display = "inline"; return; }
    await load();
  });
  for (const id of ["f-chips", "lgActive"]) $(id).addEventListener("click", (ev) => {
    if (ev.target.closest("[data-reset]")) { for (const k of FKEYS) F[k] = ""; render(); return; }
    const c = ev.target.closest("[data-chip]"); if (!c) return;
    clearFilter(c.dataset.chip); render();
  });
  $("lgTiles").addEventListener("click", (ev) => {
    const a = ev.target.closest("[data-status]"); if (!a) return;
    // A second click on the active one switches it off again.
    const on = F.status !== a.dataset.status;
    F.status = on ? a.dataset.status : ""; render();
    if (on) $("lgEntries").scrollIntoView({ behavior: "smooth", block: "start" });
  });
  $("lgPeriod").addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-period]"); if (!b) return;
    view.period = b.dataset.period; render();
  });
  document.addEventListener("click", (ev) => {
    const h = ev.target.closest && ev.target.closest(".lg-hit"); if (!h) return;
    if (h.dataset.month) F.month = h.dataset.month;
    else if (h.dataset.year) { F.year = h.dataset.year; F.month = ""; }
    else if (h.dataset.f) F[h.dataset.f] = h.dataset.v;
    else return;
    render();
  });
  $("lgEntries").addEventListener("click", async (ev) => {
    const tr = ev.target.closest("tr.lg-row"); if (!tr) return;
    const id = Number(tr.dataset.id), e = ALL.find((x) => x.id === id);
    const tog = ev.target.closest("[data-act]");
    if (tog && e) {
      const field = tog.dataset.act;
      e[field] = !e[field]; render();                       // optimistic
      const r = await post("/api/ledger/entry/" + id, { [field]: e[field] });
      if (!r.success) alert_(r.message);
      load();
      return;
    }
    const ref = ev.target.closest("[data-open]");
    if (ref) { const other = ALL.find((x) => x.id === Number(ref.dataset.open)); if (other) openEditor(other); return; }
    if (ev.target.closest("a")) return;
    if (e && ev.target.closest("[data-quick='remove']")) { openEditor(e, { focus: "removal" }); return; }
    if (e) openEditor(e);
  });
  function alert_(msg) { console.error("Ledger:", msg); }

  let rz;
  window.addEventListener("resize", () => { clearTimeout(rz); rz = setTimeout(() => { renderCharts(summarize(filtered())); }, 150); });

  // ------------------------------------------------------------ editor
  const ed = { id: null, links: [], origLinks: [], canonical: "", removals: [] };
  let manifest = null;
  const isSale = () => $("ed-kind").value === "sale";

  function initEditorSelects() {
    const opt = (v, l) => '<option value="' + esc(v) + '">' + esc(l) + "</option>";
    $("ed-game").innerHTML = opt("", "(unset)") + Object.keys(CFG.games).map((k) => opt(k, CFG.games[k])).join("");
    $("ed-product").innerHTML = opt("", "(unset)") + Object.keys(CFG.products).map((k) => opt(k, CFG.products[k])).join("");
    $("ed-cond").innerHTML = opt("", "(unset)") + CFG.conditions.map((c) => opt(c, c)).join("");
    $("ed-gc").innerHTML = opt("", "Raw (ungraded)") + CFG.gradingCompanies.map((c) => opt(c[0], c[1])).join("");
    let g = opt("", "—");
    for (let v = 10; v >= 1; v -= 0.5) g += opt(String(v), String(v).replace(".", ","));
    $("ed-grade").innerHTML = g;
  }

  function monthOf(d) { return d ? d.slice(0, 7) : ""; }
  function today() { const d = new Date(); return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0"); }

  function setLabels() {
    const s = isSale();
    $("ed-paid-l").textContent = s ? "Payment received" : "Paid";
    $("ed-recv-l").textContent = s ? "Shipped" : "Arrived";
    $("ed-links-sec").style.display = s ? "" : "none";
    $("ed-gone-w").style.display = s ? "none" : "";
    $("ed-rem-sec").style.display = s ? "none" : "";
  }

  function openEditor(entry, opts) {
    opts = opts || {};
    const e = entry || {};
    ed.id = opts.asNew ? null : (e.id || null);
    ed.links = opts.asNew ? [] : (e.links || []).map((l) => ({ purchase_id: l.purchase_id, quantity: l.quantity }));
    ed.origLinks = opts.asNew ? [] : (e.links || []).map((l) => ({ purchase_id: l.purchase_id, quantity: l.quantity }));
    ed.canonical = e.canonical_name || "";
    ed.removals = opts.asNew ? [] : (e.removals || []).map((r) => Object.assign({}, r));
    ed.sold = opts.asNew ? 0 : (e.sold_quantity || 0);
    $("ed-rem-date").value = today(); $("ed-rem-note").value = "";
    $("edTitle").textContent = ed.id ? "Edit entry #" + ed.id : "New " + (e.kind || "purchase");
    $("ed-kind").value = e.kind || "purchase";
    $("ed-date").value = e.date !== undefined ? (e.date || "") : today();
    $("ed-month").value = e.month || monthOf(e.date !== undefined ? e.date : today());
    $("ed-desc").value = e.description || "";
    $("ed-platform").value = e.platform || "";
    $("ed-contact").value = e.contact || "";
    $("ed-qty").value = e.quantity || 1;
    $("ed-amount").value = e.amount != null ? String(e.amount).replace(".", ",") : "";
    $("ed-formula").value = e.amount_formula || "";
    $("ed-paid").checked = e.paid !== undefined ? !!e.paid : true;
    $("ed-recv").checked = e.received !== undefined ? !!e.received : true;
    $("ed-gone").checked = !!e.gone;
    $("ed-game").value = e.game || "";
    $("ed-product").value = e.product || "";
    $("ed-cond").value = e.condition !== undefined ? e.condition : (CFG.defaultCondition || "");
    // Keep a value typed before this was a dropdown, even if it isn't listed.
    const lang = e.language || "", sel = $("ed-lang");
    if (lang && ![...sel.options].some((o) => o.value === lang)) sel.add(new Option(lang, lang));
    sel.value = lang;
    $("ed-gc").value = e.grade_company || "";
    $("ed-grade").value = e.grade != null ? String(e.grade) : "";
    $("ed-note").value = e.note || "";
    $("ed-card-search").value = ""; $("ed-card-results").innerHTML = "";
    $("ed-pick-search").value = ""; $("ed-pick-results").innerHTML = "";
    $("ed-err").style.display = "none";
    $("ed-confirm").style.display = "none"; $("ed-del").style.display = ed.id ? "" : "none";
    $("ed-dup").style.display = ed.id ? "" : "none";
    setLabels(); renderCardSel(); renderLinks(); renderPicker(); renderRemovals(); updateCalc();
    defaultRemovalQty();
    $("edOv").classList.add("open");
    document.body.style.overflow = "hidden";
    $("edOv").scrollTop = 0;
    if (opts.focus === "removal") setTimeout(() => { $("ed-rem-sec").scrollIntoView({ block: "center" }); $("ed-rem-qty").focus(); $("ed-rem-qty").select(); }, 30);
    else setTimeout(() => $("ed-desc").focus(), 30);
  }
  function closeEditor() { $("edOv").classList.remove("open"); document.body.style.overflow = ""; }

  const purchaseById = (id) => ALL.find((x) => x.id === id && x.kind === "purchase");
  const origQty = (pid) => { const l = ed.origLinks.find((x) => x.purchase_id === pid); return l ? l.quantity : 0; };
  // Copies still free to link: a "gone" purchase is out of stock but can still
  // be the source of a sale entered later.
  const availFor = (p) => (p.linkable != null ? p.linkable : p.remaining) + origQty(p.id);

  function renderCardSel() {
    const el = $("ed-card-sel");
    if (!ed.canonical) { el.innerHTML = '<span class="lg-sub">No card linked.</span>'; return; }
    const l = cardLabel(ed.canonical);
    el.innerHTML = '<img src="/data/images/' + esc(encodeURIComponent(ed.canonical)) + '.jpg" alt="" onerror="this.style.visibility=\'hidden\'">' +
      "<div><b>" + esc(l.name) + '</b><div class="lg-sub">' + esc(l.set) + " · " + esc(l.game) + "</div></div>" +
      '<button type="button" class="btn btn-sm btn-outline-primary" data-card="unlink">Unlink</button>' +
      '<a class="btn btn-sm btn-outline-primary" target="_blank" rel="noopener" href="' + esc(cardHref(ed.canonical)) + '">Open card page</a>';
  }

  async function ensureManifest() {
    if (manifest) return manifest;
    try {
      const d = await (await fetch("/api/manifest")).json();
      // hay: the whole canonical name, with CamelCase split ("MonkeyDLuffy" ->
      // "monkey d luffy") and kept joined, so either spelling matches.
      // name: just the card-name segment, for ranking.
      const words = (t) => t.replace(/([a-z])([A-Z])/g, "$1 $2").replace(/([A-Z])([A-Z][a-z])/g, "$1 $2").replace(/[-_]/g, " ").toLowerCase();
      const mk = (x, archived) => {
        const c = typeof x === "string" ? x : (x.canonical || x.name || "");
        if (!c) return null;
        const name = c.split("_").slice(4).join(" ");
        return { c, archived, hay: c.toLowerCase().replace(/[-_]/g, " ") + " " + words(c), name: name.toLowerCase().replace(/-/g, " ") + " " + words(name) };
      };
      manifest = (d.cards || []).map((x) => mk(x, false)).concat((d.archived || []).map((x) => mk(x, true))).filter(Boolean);
    } catch (e) { manifest = []; }
    return manifest;
  }
  $("ed-card-search").addEventListener("input", async () => {
    const words = $("ed-card-search").value.toLowerCase().split(/\s+/).filter(Boolean);
    const box = $("ed-card-results");
    if (!words.length) { box.innerHTML = ""; return; }
    const m = await ensureManifest();
    // Every match, best first: all words in the card's name before matches
    // that need the set, active before archived, then by name. (This used to
    // stop at the first 15 in file order, which hid e.g. an English promo
    // behind 15 Japanese ones.)
    const rank = (x) => (words.every((w) => x.name.indexOf(w) >= 0) ? 0 : 2) + (x.archived ? 1 : 0);
    const all = m.filter((x) => words.every((w) => x.hay.indexOf(w) >= 0))
      .sort((a, b) => rank(a) - rank(b) || (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
    const LIMIT = 100, hits = all.slice(0, LIMIT);
    box.innerHTML = hits.length ? hits.map((x) => {
      const l = cardLabel(x.c);
      return '<div class="it" data-c="' + esc(x.c) + '"><img loading="lazy" src="/data/images/' + esc(encodeURIComponent(x.c)) + '.jpg" alt="" onerror="this.style.visibility=\'hidden\'">' +
        "<div><b>" + esc(l.name) + '</b><div class="lg-sub">' + esc(l.set) + " · " + esc(l.game) + (x.archived ? " · archived" : "") + "</div></div></div>";
    }).join("") + (all.length > LIMIT ? '<div class="lg-sub p-2">' + (all.length - LIMIT) + " more — add a word (set, number, language…) to narrow it down.</div>" : "")
      : '<div class="lg-sub p-2">No tracked card matches.</div>';
  });
  $("ed-card-results").addEventListener("click", (ev) => {
    const it = ev.target.closest(".it[data-c]"); if (!it) return;
    ed.canonical = it.dataset.c;
    const l = cardLabel(ed.canonical);
    if (!$("ed-game").value && CFG.games[l.game]) $("ed-game").value = l.game;
    if (!$("ed-desc").value.trim()) $("ed-desc").value = l.name;
    $("ed-card-results").innerHTML = ""; $("ed-card-search").value = "";
    renderCardSel();
  });
  $("ed-card-sel").addEventListener("click", (ev) => {
    if (ev.target.closest("[data-card=unlink]")) { ed.canonical = ""; renderCardSel(); }
  });

  // ---- stock removals (purchases)
  const removedQty = () => ed.removals.reduce((s, r) => s + r.quantity, 0);
  const removable = () => Math.max(0, (Number($("ed-qty").value) || 0) - ed.sold - removedQty());
  function renderRemovals() {
    const reasons = CFG.removalReasons || {};
    if (!$("ed-rem-reason").options.length)
      $("ed-rem-reason").innerHTML = Object.keys(reasons).map((k) => '<option value="' + esc(k) + '">' + esc(reasons[k]) + "</option>").join("");
    $("ed-rems").innerHTML = ed.removals.length ? ed.removals.map((r, i) =>
      '<div class="lg-linkrow"><span><b>' + r.quantity + "× " + esc(reasons[r.reason] || r.reason) + "</b>" +
      ' <span class="lg-sub">' + esc(r.date ? fmtDate(r.date) : "") + (r.note ? " · " + esc(r.note) : "") + "</span></span>" +
      '<button type="button" class="btn btn-sm btn-outline-danger" data-rrm="' + i + '">Undo</button></div>').join("")
      : '<div class="lg-sub">Nothing removed.</div>';
    const left = removable();
    $("ed-rem-left").textContent = left + " cop" + (left === 1 ? "y" : "ies") + " left to remove" + (ed.sold ? " (" + ed.sold + " sold)" : "") + " · saved with the entry";
    $("ed-rem-qty").max = Math.max(left, 1);
    $("ed-rem-add").disabled = left < 1;
  }
  // Removing defaults to everything still in stock (opening the whole lot is
  // the common case); lower it for a partial removal.
  function defaultRemovalQty() { $("ed-rem-qty").value = Math.max(removable(), 1); }
  $("ed-rems").addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-rrm]"); if (!b) return;
    ed.removals.splice(Number(b.dataset.rrm), 1); renderRemovals(); defaultRemovalQty();
  });
  $("ed-rem-add").addEventListener("click", () => {
    const q = Math.floor(Number($("ed-rem-qty").value)) || 0, left = removable();
    if (q < 1 || q > left) { showErr("You can remove 1 to " + left + " copies."); return; }
    $("ed-err").style.display = "none";
    ed.removals.push({ quantity: q, reason: $("ed-rem-reason").value, date: $("ed-rem-date").value || null, note: $("ed-rem-note").value });
    $("ed-rem-note").value = "";
    defaultRemovalQty();
    renderRemovals();
  });

  function renderLinks() {
    const el = $("ed-links");
    if (!ed.links.length) { el.innerHTML = '<div class="lg-sub">No purchase linked.</div>'; return; }
    el.innerHTML = ed.links.map((l, i) => {
      const p = purchaseById(l.purchase_id);
      if (!p) return '<div class="lg-linkrow">#' + l.purchase_id + " (missing) <button type=\"button\" class=\"btn btn-sm btn-outline-danger\" data-rm=\"" + i + "\">Remove</button></div>";
      return '<div class="lg-linkrow"><span><b>' + esc(p.description || "#" + p.id) + '</b> <span class="lg-sub">' + esc(p.date ? fmtDate(p.date) : fmtMonth(p.month)) +
        " · unit cost " + fmt(p.unit_cost) + '</span></span><input type="number" class="form-control form-control-sm" min="1" max="' + availFor(p) + '" value="' + l.quantity + '" data-lq="' + i + '"> ' +
        '<span class="lg-sub">of ' + availFor(p) + ' available</span><button type="button" class="btn btn-sm btn-outline-danger" data-rm="' + i + '">Remove</button></div>';
    }).join("");
  }
  $("ed-links").addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-rm]"); if (!b) return;
    ed.links.splice(Number(b.dataset.rm), 1); renderLinks(); renderPicker(); updateCalc();
  });
  $("ed-links").addEventListener("change", (ev) => {
    const i = ev.target.dataset && ev.target.dataset.lq; if (i == null) return;
    const l = ed.links[Number(i)], p = purchaseById(l.purchase_id);
    let q = Math.floor(Number(ev.target.value)) || 1;
    q = Math.max(1, Math.min(q, p ? availFor(p) : q));
    l.quantity = q; ev.target.value = q; updateCalc();
  });

  function renderPicker() {
    const box = $("ed-pick-results");
    if (!isSale()) { box.innerHTML = ""; return; }
    const words = $("ed-pick-search").value.toLowerCase().split(/\s+/).filter(Boolean);
    const linked = new Set(ed.links.map((l) => l.purchase_id));
    const cand = ALL.filter((p) => p.kind === "purchase" && !linked.has(p.id) && availFor(p) > 0 &&
      (!words.length || words.every((w) => (p.description + " " + p.contact + " " + p.month + " " + p.platform + " " + p.canonical_name).toLowerCase().indexOf(w) >= 0)));
    // Same card first when the sale is already linked to one
    cand.sort((a, b) => ((b.canonical_name === ed.canonical && ed.canonical ? 1 : 0) - (a.canonical_name === ed.canonical && ed.canonical ? 1 : 0)) || (b.month < a.month ? -1 : b.month > a.month ? 1 : b.id - a.id));
    const saleQty = Math.max(1, Math.floor(Number($("ed-qty").value)) || 1);
    // Unfiltered: the 20 most relevant. Searching: every match, up to 100.
    const limit = words.length ? 100 : 20, more = cand.length - limit;
    box.innerHTML = cand.slice(0, limit).map((p) => {
      const a = availFor(p);
      return '<div class="it static"><div style="flex:1"><b>' + esc(p.description || "#" + p.id) + '</b><div class="lg-sub">' + esc(p.date ? fmtDate(p.date) : fmtMonth(p.month)) +
        " · " + a + " of " + p.quantity + " left · unit " + fmt(p.unit_cost) + (p.contact ? " · " + esc(p.contact) : "") + '</div></div>' +
        '<input type="number" class="form-control form-control-sm" min="1" max="' + a + '" value="' + Math.min(a, saleQty) + '" data-pq="' + p.id + '">' +
        '<button type="button" class="btn btn-sm btn-outline-primary" data-add="' + p.id + '">Add</button></div>';
    }).join("") + (more > 0 ? '<div class="lg-sub p-1">' + more + " more — " + (words.length ? "add a word to narrow it down" : "search to find older purchases") + ".</div>" : "") +
      (!cand.length ? '<div class="lg-sub p-1">No purchase with copies left.</div>' : "");
  }
  $("ed-pick-search").addEventListener("input", renderPicker);
  $("ed-pick-results").addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-add]"); if (!b) return;
    const pid = Number(b.dataset.add), p = purchaseById(pid);
    const inp = $("ed-pick-results").querySelector('[data-pq="' + pid + '"]');
    const q = Math.max(1, Math.min(Math.floor(Number(inp.value)) || 1, availFor(p)));
    ed.links.push({ purchase_id: pid, quantity: q });
    renderLinks(); renderPicker(); updateCalc();
  });

  function parseAmount(v) {
    v = String(v).replace(/[€\s]/g, "");
    if (v.indexOf(",") >= 0 && v.indexOf(".") < 0) v = v.replace(",", ".");
    else v = v.replace(/,/g, "");
    return v === "" ? 0 : Number(v);
  }
  function updateCalc() {
    const amt = parseAmount($("ed-amount").value), q = Math.max(1, Number($("ed-qty").value) || 1);
    let h = "";
    if (isSale()) {
      let cost = 0;
      for (const l of ed.links) { const p = purchaseById(l.purchase_id); if (p) cost += p.unit_cost * l.quantity; }
      const linkedQ = ed.links.reduce((s, l) => s + l.quantity, 0);
      const profit = (isFinite(amt) ? amt : 0) - cost;
      h = "Cost basis: <b>" + fmt(cost) + "</b>" + (ed.links.length ? " (" + linkedQ + " of " + q + " copies linked)" : ' <span class="lg-muted">(unlinked: cost 0 assumed)</span>') +
        " · Profit: <b class=\"" + cls(profit) + '">' + signed(profit) + "</b>";
    } else if (isFinite(amt)) {
      h = "Unit cost: <b>" + fmt(amt / q) + "</b>";
    }
    $("ed-calc").innerHTML = h;
  }
  ["ed-amount", "ed-qty"].forEach((id) => $(id).addEventListener("input", () => { updateCalc(); if (id === "ed-qty") { renderPicker(); renderRemovals(); } }));
  $("ed-kind").addEventListener("change", () => { setLabels(); renderPicker(); updateCalc(); });
  $("ed-date").addEventListener("change", () => { if ($("ed-date").value) $("ed-month").value = monthOf($("ed-date").value); });

  function collect() {
    const gc = $("ed-gc").value, kind = $("ed-kind").value;
    return {
      kind, date: $("ed-date").value || null, month: $("ed-month").value,
      description: $("ed-desc").value, platform: $("ed-platform").value, contact: $("ed-contact").value,
      quantity: $("ed-qty").value, amount: parseAmount($("ed-amount").value), amount_formula: $("ed-formula").value,
      paid: $("ed-paid").checked, received: $("ed-recv").checked,
      gone: kind === "purchase" && $("ed-gone").checked,
      removals: kind === "purchase" ? ed.removals : [],
      game: $("ed-game").value, product: $("ed-product").value, condition: $("ed-cond").value, language: $("ed-lang").value,
      grade_company: gc, grade: gc && $("ed-grade").value ? Number($("ed-grade").value) : null,
      canonical_name: ed.canonical, note: $("ed-note").value,
      links: kind === "sale" ? ed.links : [],
    };
  }
  function showErr(msg) { const el = $("ed-err"); el.textContent = msg; el.style.display = "block"; }

  $("ed-save").addEventListener("click", async () => {
    const body = collect();
    if (!body.month) { showErr("Month is required."); return; }
    if (!isFinite(body.amount)) { showErr("Amount must be a number."); return; }
    $("ed-save").disabled = true;
    const r = await post(ed.id ? "/api/ledger/entry/" + ed.id : "/api/ledger/entry", body);
    $("ed-save").disabled = false;
    if (!r.success) { showErr(r.message || "Could not save."); return; }
    closeEditor(); await load();
  });
  $("ed-cancel").addEventListener("click", closeEditor);
  $("ed-dup").addEventListener("click", () => {
    const body = collect();
    body.links = [];
    openEditor(body, { asNew: true });
  });
  $("ed-del").addEventListener("click", () => { $("ed-confirm").style.display = "inline-flex"; $("ed-del").style.display = "none"; });
  $("ed-del-no").addEventListener("click", () => { $("ed-confirm").style.display = "none"; $("ed-del").style.display = ""; });
  $("ed-del-yes").addEventListener("click", async () => {
    const r = await post("/api/ledger/entry/" + ed.id + "/delete");
    if (!r.success) { showErr(r.message || "Could not delete."); return; }
    closeEditor(); await load();
  });
  document.addEventListener("keydown", (ev) => { if (ev.key === "Escape" && $("edOv").classList.contains("open")) closeEditor(); });
  // Click on the dimmed backdrop closes without saving. Only when the press
  // also started there: drag-selecting text in a field and releasing outside
  // the dialog must not throw the edits away.
  let downOnBackdrop = false;
  $("edOv").addEventListener("mousedown", (ev) => { downOnBackdrop = ev.target === $("edOv"); });
  $("edOv").addEventListener("click", (ev) => { if (downOnBackdrop && ev.target === $("edOv")) closeEditor(); downOnBackdrop = false; });
  $("btnNewPurchase").addEventListener("click", () => openEditor({ kind: "purchase" }, { asNew: true }));
  $("btnNewSale").addEventListener("click", () => openEditor({ kind: "sale" }, { asNew: true }));

  // The site header is fixed; the sticky filter bar sits right below it.
  function syncHeaderHeight() {
    const h = document.querySelector("header");
    if (h) document.documentElement.style.setProperty("--lg-header-h", Math.round(h.getBoundingClientRect().bottom) + "px");
  }
  syncHeaderHeight(); window.addEventListener("resize", syncHeaderHeight);

  // ------------------------------------------------------------ boot
  initEditorSelects();
  loadFiltersFromUrl();
  const editId = Number(new URLSearchParams(location.search).get("edit"));
  load().then(() => {
    const id = editId;
    if (id) { const e = ALL.find((x) => x.id === id); if (e) openEditor(e); }
  }).catch((err) => { $("lgTiles").innerHTML = '<div class="lg-empty">Could not load the ledger: ' + esc(err.message) + "</div>"; });
})();
