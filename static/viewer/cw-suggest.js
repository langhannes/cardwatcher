/*
 * Card search shared by the header search box (live suggestions on every page
 * that has it) and the ledger editor's card picker.
 *
 * window.CWCardSearch.match(query) -> Promise<{hits, total}>: every tracked
 * card (active + archived, from /api/manifest) whose name contains all words,
 * best first: card-name matches before set-only matches, active before
 * archived, then by name. CamelCase names match split or joined, so "luffy",
 * "monkey d luffy" and "monkeydluffy" all find "MonkeyDLuffy".
 */
(function () {
  "use strict";

  let cards = null, loading = null;

  const split = (t) => t.replace(/([a-z])([A-Z])/g, "$1 $2").replace(/([A-Z])([A-Z][a-z])/g, "$1 $2")
    .replace(/[-_]/g, " ").toLowerCase();

  function label(c) {
    const p = c.split("_");
    return {
      name: (p.slice(4).join(" ") || p[p.length - 1] || c).replace(/-/g, " "),
      set: (p[3] || "").replace(/-/g, " "),
      game: p[0],
    };
  }

  function entry(x, archived) {
    const c = typeof x === "string" ? x : (x.canonical || x.name || "");
    if (!c) return null;
    const name = c.split("_").slice(4).join(" ");
    return {
      c, archived,
      hay: c.toLowerCase().replace(/[-_]/g, " ") + " " + split(c),
      nameHay: name.toLowerCase().replace(/-/g, " ") + " " + split(name),
    };
  }

  function load() {
    if (cards) return Promise.resolve(cards);
    if (!loading) {
      loading = fetch("/api/manifest").then((r) => r.json()).then((d) => {
        cards = (d.cards || []).map((x) => entry(x, false))
          .concat((d.archived || []).map((x) => entry(x, true))).filter(Boolean);
        return cards;
      }).catch(() => { loading = null; return []; });
    }
    return loading;
  }

  async function match(query, limit) {
    const words = String(query || "").toLowerCase().split(/\s+/).filter(Boolean);
    if (!words.length) return { hits: [], total: 0 };
    const all = (await load()).filter((x) => words.every((w) => x.hay.indexOf(w) >= 0));
    const rank = (x) => (words.every((w) => x.nameHay.indexOf(w) >= 0) ? 0 : 2) + (x.archived ? 1 : 0);
    all.sort((a, b) => rank(a) - rank(b) || (a.nameHay < b.nameHay ? -1 : a.nameHay > b.nameHay ? 1 : 0));
    return { hits: all.slice(0, limit || 100), total: all.length };
  }

  const cardUrl = (c) => "/?name=" + encodeURIComponent(c + ".json");
  const imgUrl = (c) => "/data/images/" + encodeURIComponent(c) + ".jpg";
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (ch) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[ch]);

  window.CWCardSearch = { match, load, label, cardUrl, imgUrl };

  // ---------------------------------------------------------------- header box
  const GAMES = { Pokemon: "Pokémon", OnePiece: "One Piece", Magic: "Magic", YuGiOh: "Yu-Gi-Oh!",
    UnionArena: "Union Arena", WeissSchwarz: "Weiß Schwarz", Lorcana: "Lorcana" };
  const SHOW = 10;

  function css() {
    if (document.getElementById("cwSuggestCss")) return;
    const s = document.createElement("style");
    s.id = "cwSuggestCss";
    s.textContent =
      ".cw-sug{position:absolute;left:0;right:0;top:100%;z-index:2000;margin-top:4px;background:#fff;color:#1a1a1a;" +
      "border:1px solid #d6dae0;border-radius:10px;box-shadow:0 10px 30px rgba(0,0,0,.18);max-height:70vh;overflow-y:auto;padding:4px;text-align:left}" +
      ".cw-sug a{display:flex;align-items:center;gap:10px;padding:5px 8px;border-radius:7px;color:inherit;text-decoration:none;font-size:.9rem}" +
      ".cw-sug a.on,.cw-sug a:hover{background:#eef2f8}" +
      ".cw-sug img{width:30px;height:42px;object-fit:cover;border-radius:3px;background:#eceff3;flex:0 0 auto}" +
      ".cw-sug .n{font-weight:700;line-height:1.2}.cw-sug .s{font-size:.75rem;color:#7a828c}" +
      ".cw-sug .all{justify-content:center;font-size:.82rem;color:#012169;font-weight:600}" +
      ".cw-sug .none{padding:8px 10px;font-size:.85rem;color:#7a828c}" +
      "html.dark .cw-sug{background:#1f242a;color:#e3e6ea;border-color:#333a42}" +
      "html.dark .cw-sug a.on,html.dark .cw-sug a:hover{background:#2a3138}" +
      "html.dark .cw-sug img{background:#2a3138}html.dark .cw-sug .all{color:#6ea8fe}";
    document.head.appendChild(s);
  }

  function attach(input) {
    css();
    const host = input.parentElement;
    if (getComputedStyle(host).position === "static") host.style.position = "relative";
    const box = document.createElement("div");
    box.className = "cw-sug";
    box.style.display = "none";
    box.setAttribute("role", "listbox");
    host.appendChild(box);
    input.setAttribute("autocomplete", "off");

    let active = -1, timer = null, seq = 0;
    const items = () => [...box.querySelectorAll("a")];
    const close = () => { box.style.display = "none"; active = -1; };
    const highlight = (i) => {
      const it = items();
      active = Math.max(-1, Math.min(i, it.length - 1));
      it.forEach((a, k) => a.classList.toggle("on", k === active));
      if (active >= 0) it[active].scrollIntoView({ block: "nearest" });
    };

    async function update() {
      const q = input.value.trim(), mine = ++seq;
      if (!q) { close(); return; }
      const { hits, total } = await match(q, SHOW);
      if (mine !== seq) return;            // a newer keystroke won
      box.innerHTML = hits.length ? hits.map((x) => {
        const l = label(x.c);
        return '<a role="option" href="' + esc(cardUrl(x.c)) + '"><img loading="lazy" src="' + esc(imgUrl(x.c)) +
          '" alt="" onerror="this.style.visibility=\'hidden\'"><span><div class="n">' + esc(l.name) + '</div><div class="s">' +
          esc(l.set) + " · " + esc(GAMES[l.game] || l.game) + (x.archived ? " · archived" : "") + "</div></span></a>";
      }).join("") + (total > hits.length ? '<a class="all" href="/?searchString=' + encodeURIComponent(q) + '">Show all ' + total + " results</a>" : "")
        : '<div class="none">No tracked card matches.</div>';
      box.style.display = "";
      active = -1;
    }

    input.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(update, 60); });
    input.addEventListener("focus", () => { load(); if (input.value.trim()) update(); });
    input.addEventListener("keydown", (ev) => {
      if (box.style.display === "none") return;
      if (ev.key === "ArrowDown") { ev.preventDefault(); highlight(active + 1); }
      else if (ev.key === "ArrowUp") { ev.preventDefault(); highlight(active - 1); }
      else if (ev.key === "Escape") { close(); }
      else if (ev.key === "Enter" && active >= 0) { ev.preventDefault(); location.href = items()[active].href; }
      // Enter with nothing highlighted: the form submits the normal search.
    });
    document.addEventListener("mousedown", (ev) => { if (!host.contains(ev.target)) close(); });
  }

  function init() {
    const input = document.getElementById("ProductSearchInput");
    if (input) attach(input);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
