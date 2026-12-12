/* Detail drawer: on the Vehicles, Lines, Towns, Industries and Stations tabs the detail card floats over the table
   from the right instead of holding columns of the grid. It slides in when a row is clicked and closes with its X or
   Escape; the row stays selected. Its left edge resizes it at any time.
   Two layouts per tab (layout.js): "<tab>:free" = the grid without the detail (what is seen all the time, the table
   can take the full width) and "<tab>" = the grid with the detail docked beside the table (the pin; the layout of
   before). The drawer's own state { tab: { docked, w } } is part of the layout presets (exportState / importState)
   and of localStorage "tf3.drawer"; every change is recorded into the active preset (Layout.changed).
   In layout edit mode a switch in the bottom bar shows either state: "Nothing selected" (edit the grid) or "Item
   selected" (the detail as it shows: floating with its resize edge, or docked in the grid; the pin toggles it). */
(function () {
  "use strict";
  const $ = (s, el = document) => el.querySelector(s);
  const KEY = "tf3.drawer", MIN_W = 320;
  const TABS = { vehicles: "veh-detail", lines: "line-detail", towns: "town-detail", industries: "ind-detail", stations: "st-detail" };
  const PARAM = { vehicles: "veh", lines: "line", towns: "town", industries: "ind", stations: "st" };
  const tr = (k) => (window.__t ? window.__t(k) : k);
  const load = () => { try { return JSON.parse(localStorage.getItem(KEY) || "{}") || {}; } catch (e) { return {}; } };
  let store = load();
  let view = "free";  // layout edit mode: which state is shown ("free" | "sel")
  const save = () => localStorage.setItem(KEY, JSON.stringify(store));
  const pref = (tab) => (store[tab] = store[tab] || {});
  const ICON = (n) => `<i class="ico sm" style="--ico:url(icons/${n}.png)"></i>`;
  const editing = () => !!(window.Layout && window.Layout.isEditing());
  const container = (tab) => $(`.panels[data-layout="${tab}"]`);
  const card = (tab) => { const c = container(tab); return c && $(`:scope > .card[data-panel="${TABS[tab]}"]`, c); };
  const floating = (tab) => !pref(tab).docked;
  const resized = (el) => { if (window.Charts) window.Charts.resizeAll(el); };
  const recorded = (tab) => { save(); if (window.Layout && window.Layout.changed) window.Layout.changed(container(tab)); };

  function geom(tab, c) {
    const w = Math.max(MIN_W, Math.min(window.innerWidth - 120, pref(tab).w || Math.round(window.innerWidth * 0.42)));
    c.style.setProperty("--drawer-w", w + "px");
    const t = $("#tabs"); c.style.setProperty("--drawer-top", (t ? Math.max(0, t.getBoundingClientRect().bottom) : 0) + "px");
  }
  function open(tab) {
    const c = card(tab); if (!c || !floating(tab)) return;
    geom(tab, c);
    if (!c.classList.contains("drawer-open")) { c.classList.add("drawer-open"); setTimeout(() => resized(c), 220); }
  }
  function close(tab) { const c = card(tab); if (c && !(editing() && view === "sel")) c.classList.remove("drawer-open"); }

  // pin / close buttons and the resize edge, re-added after every render of the card (the renderers set innerHTML)
  function tools(tab) {
    const c = card(tab); if (!c) return;
    let bar = $(":scope > .drawer-tools", c);
    if (!bar) {
      bar = document.createElement("div"); bar.className = "drawer-tools";
      c.insertBefore(bar, c.firstChild);
      bar.addEventListener("click", e => {
        const b = e.target.closest("button"); if (!b) return;
        if (b.dataset.act === "close") close(tab);
        else if (b.dataset.act === "dock") { pref(tab).docked = !pref(tab).docked; mode(tab); recorded(tab); }
      });
    }
    const fl = floating(tab);
    // close, then the lock: open = floating over the table, closed = docked beside it (a click toggles)
    const html = (fl && !editing() ? `<button class="sbtn" data-act="close" title="${tr("drawer_close")}">${ICON("close")}</button>` : "")
      + `<button class="sbtn" data-act="dock" title="${tr(fl ? "drawer_dock" : "drawer_float")}">${ICON(fl ? "unlock" : "lock")}</button>`;
    if (bar.innerHTML !== html) bar.innerHTML = html;
    if (!$(":scope > .drawer-edge", c)) {
      const edge = document.createElement("div"); edge.className = "drawer-edge"; edge.title = tr("drawer_resize");
      c.appendChild(edge);
      edge.addEventListener("mousedown", e => {
        e.preventDefault(); e.stopPropagation();
        const move = ev => { pref(tab).w = Math.round(window.innerWidth - ev.clientX); geom(tab, c); };
        const up = () => { window.removeEventListener("mousemove", move); window.removeEventListener("mouseup", up); recorded(tab); resized(c); };
        window.addEventListener("mousemove", move); window.addEventListener("mouseup", up);
      });
    }
  }
  /** Float or dock the detail of a tab, as its preference and the edit view say; the grid is placed again. */
  function mode(tab) {
    const cn = container(tab), c = card(tab); if (!cn || !c) return;
    const ed = editing(), fl = floating(tab);
    // edit mode, "Nothing selected": the free grid, detail out of sight; "Item selected" docked: the docked grid
    const drawer = ed ? (view === "free" || fl) : fl;
    const was = cn.classList.contains("drawer-mode");
    cn.classList.toggle("drawer-mode", drawer);
    cn.classList.toggle("drawer-sel", ed && view === "sel" && fl);
    if (drawer && ed && view === "sel") { geom(tab, c); c.classList.add("drawer-open"); }
    else if (drawer && ed) c.classList.remove("drawer-open");
    else if (!drawer) c.classList.remove("drawer-open");
    // the detail leaves or joins the grid: drop the layout tools it got while it was a grid card
    if (drawer) Array.from(c.querySelectorAll(":scope > .panel-tools, :scope > .rz, :scope > .rz-ghost")).forEach(x => x.remove());
    if (drawer) { c.style.gridColumn = ""; c.style.gridRow = ""; }
    tools(tab);
    if (window.Layout && (was !== drawer || ed)) window.Layout.recards(cn);
    resized(cn);
  }
  const modeAll = () => Object.keys(TABS).forEach(mode);

  // the switch in the layout bar (edit mode only)
  function renderSwitch() {
    const box = $("#drawer-edit"); if (!box) return;
    const tab = (document.querySelector(".tab.active") || {}).id;
    const name = tab && tab.replace(/^tab-/, "");
    if (!editing() || !TABS[name]) { box.innerHTML = ""; return; }
    box.innerHTML = `<span class="seg" title="${tr("drawer_view_tip")}"><button data-v="free" class="${view === "free" ? "active" : ""}">${tr("drawer_view_free")}</button><button data-v="sel" class="${view === "sel" ? "active" : ""}">${tr("drawer_view_sel")}</button></span>`
      + (view === "sel" ? `<label><input type="checkbox" ${floating(name) ? "" : "checked"}> ${tr("drawer_dock")}</label>` : "");
    box.querySelectorAll("button[data-v]").forEach(b => b.addEventListener("click", () => { view = b.dataset.v; modeAll(); renderSwitch(); }));
    const cb = box.querySelector("input"); if (cb) cb.addEventListener("change", () => { pref(name).docked = cb.checked; mode(name); recorded(name); renderSwitch(); });
  }

  function exportState() { return JSON.parse(JSON.stringify(store)); }
  function importState(s) {
    store = s && typeof s === "object" ? Object.fromEntries(Object.entries(s).filter(([k, v]) => TABS[k] && v && typeof v === "object").map(([k, v]) => [k, { docked: !!v.docked, w: Number.isFinite(+v.w) && v.w ? +v.w : undefined }])) : {};
    save(); modeAll();
  }

  function init() {
    Object.keys(TABS).forEach(tab => {
      const c = card(tab); if (!c) return;
      mode(tab);
      new MutationObserver(() => tools(tab)).observe(c, { childList: true });
      // a click on a row of the tab's tables opens the drawer (the table's own handler renders the detail)
      container(tab).addEventListener("click", e => {
        const row = e.target.closest("table.data tbody tr.clickable");
        if (!row || c.contains(row) || e.target.closest("button, a, input, select") || editing()) return;
        open(tab);
      });
      const p = new URLSearchParams(location.search);
      if (p.get(PARAM[tab]) && (p.get("tab") || "") === tab) setTimeout(() => open(tab), 400);
    });
    // entering / leaving edit mode, changing tab: show the right state
    let wasEditing = editing();
    new MutationObserver(() => { const ed = editing(); if (ed === wasEditing) return; wasEditing = ed; view = "free"; modeAll(); renderSwitch(); }).observe(document.body, { attributes: true, attributeFilter: ["class"] });
    document.querySelectorAll(".tab").forEach(tb => new MutationObserver(renderSwitch).observe(tb, { attributes: true, attributeFilter: ["class"] }));
    window.addEventListener("keydown", e => {
      if (e.key !== "Escape" || document.querySelector("dialog[open]") || editing()) return;
      Object.keys(TABS).forEach(close);
    });
    window.addEventListener("resize", () => Object.keys(TABS).forEach(tab => { const c = card(tab); if (c && c.classList.contains("drawer-open")) geom(tab, c); }));
  }
  window.Drawer = { open, close, init, exportState, importState };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init); else init();
})();
