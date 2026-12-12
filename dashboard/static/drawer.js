/* Detail drawer: on the Vehicles, Lines, Towns, Industries and Stations tabs the detail card floats over the table
   from the right instead of holding columns of the grid, so the table gets the full width. It slides in when a row
   is clicked and closes with its X or Escape; the row stays selected. Its left edge resizes it (width saved per tab).
   The pin docks it back into the grid beside the table (the layout of before, editable as ever); the choice is saved
   per tab in localStorage "tf3.drawer" = { tab: { docked, w } }. In layout edit mode every detail is docked. */
(function () {
  "use strict";
  const $ = (s, el = document) => el.querySelector(s);
  const KEY = "tf3.drawer", MIN_W = 320;
  const TABS = { vehicles: "veh-detail", lines: "line-detail", towns: "town-detail", industries: "ind-detail", stations: "st-detail" };
  const tr = (k) => (window.__t ? window.__t(k) : k);
  let store = (() => { try { return JSON.parse(localStorage.getItem(KEY) || "{}") || {}; } catch (e) { return {}; } })();
  const save = () => localStorage.setItem(KEY, JSON.stringify(store));
  const pref = (tab) => (store[tab] = store[tab] || {});
  const ICON = (n) => `<i class="ico sm" style="--ico:url(icons/${n}.png)"></i>`;

  function container(tab) { return $(`.panels[data-layout="${tab}"]`); }
  function card(tab) { const c = container(tab); return c && $(`:scope > .card[data-panel="${TABS[tab]}"]`, c); }
  function floating(tab) { return !pref(tab).docked; }
  function resized(c) { if (window.Charts) window.Charts.resizeAll(c); }

  function setWidth(tab, c) {
    const w = Math.max(MIN_W, Math.min(window.innerWidth - 120, pref(tab).w || Math.round(window.innerWidth * 0.42)));
    c.style.setProperty("--drawer-w", w + "px");
  }
  function setTop(c) {
    const t = $("#tabs"); const top = t ? Math.max(0, t.getBoundingClientRect().bottom) : 0;
    c.style.setProperty("--drawer-top", top + "px");
  }
  function open(tab) {
    const c = card(tab); if (!c || !floating(tab)) return;
    setTop(c); setWidth(tab, c);
    if (!c.classList.contains("drawer-open")) { c.classList.add("drawer-open"); setTimeout(() => resized(c), 220); }
  }
  function close(tab) { const c = card(tab); if (c) c.classList.remove("drawer-open"); }

  // tools (pin, close) and the resize edge are re-added after every render of the card (the renderers set innerHTML)
  function tools(tab) {
    const c = card(tab); if (!c) return;
    let bar = $(":scope > .drawer-tools", c);
    if (!bar) {
      bar = document.createElement("div"); bar.className = "drawer-tools";
      c.insertBefore(bar, c.firstChild);
      bar.addEventListener("click", e => {
        const b = e.target.closest("button"); if (!b) return;
        if (b.dataset.act === "close") close(tab);
        else if (b.dataset.act === "dock") { pref(tab).docked = !pref(tab).docked; save(); mode(tab); if (floating(tab)) open(tab); }
      });
    }
    const fl = floating(tab);
    const html = `<button class="sbtn" data-act="dock" title="${tr(fl ? "drawer_dock" : "drawer_float")}">${ICON(fl ? "lock" : "select")}</button>`
      + (fl ? `<button class="sbtn" data-act="close" title="${tr("drawer_close")}">${ICON("close")}</button>` : "");
    if (bar.innerHTML !== html) bar.innerHTML = html;
    if (!$(":scope > .drawer-edge", c)) {
      const edge = document.createElement("div"); edge.className = "drawer-edge"; edge.title = tr("drawer_resize");
      c.appendChild(edge);
      edge.addEventListener("mousedown", e => {
        e.preventDefault();
        const move = ev => { pref(tab).w = Math.round(window.innerWidth - ev.clientX); setWidth(tab, c); };
        const up = () => { window.removeEventListener("mousemove", move); window.removeEventListener("mouseup", up); save(); resized(c); };
        window.addEventListener("mousemove", move); window.addEventListener("mouseup", up);
      });
    }
  }
  function mode(tab) {
    const cn = container(tab), c = card(tab); if (!cn || !c) return;
    const fl = floating(tab);
    cn.classList.toggle("drawer-mode", fl);
    if (!fl) c.classList.remove("drawer-open");
    tools(tab);
    if (window.Layout) window.Layout.apply(cn);
    resized(cn);
  }

  function init() {
    Object.keys(TABS).forEach(tab => {
      const c = card(tab); if (!c) return;
      mode(tab);
      new MutationObserver(() => tools(tab)).observe(c, { childList: true });
      // a click on a row of the tab's tables opens the drawer (the table's own handler renders the detail)
      container(tab).addEventListener("click", e => {
        const row = e.target.closest("table.data tbody tr.clickable");
        if (!row || c.contains(row) || e.target.closest("button, a, input, select")) return;
        open(tab);
      });
      // opened from a link (?veh=, ?line=, ...): the detail is rendered without a click
      const p = new URLSearchParams(location.search);
      const param = { vehicles: "veh", lines: "line", towns: "town", industries: "ind", stations: "st" }[tab];
      if (p.get(param) && (p.get("tab") || "") === tab) setTimeout(() => open(tab), 400);
    });
    window.addEventListener("keydown", e => {
      if (e.key !== "Escape" || document.querySelector("dialog[open]") || (window.Layout && window.Layout.isEditing())) return;
      Object.keys(TABS).forEach(close);
    });
    window.addEventListener("resize", () => Object.keys(TABS).forEach(tab => { const c = card(tab); if (c && c.classList.contains("drawer-open")) { setTop(c); setWidth(tab, c); } }));
  }
  window.Drawer = { open, close, init };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init); else init();
})();
