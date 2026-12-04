/* Rose's mind, live: her linked memory layers (rose/mind.py) drawn like Obsidian's graph view.
 *
 * Four layers sit in their own regions (working, episodes, knowledge, recipes) and the links between them cross
 * over. Memories that fire light up and fade: "recall" (pulled as context before Rose replies) in the accent
 * colour, "action" (touched by something Rose just did) in the layer colour. Hover a node to see its links; click
 * one for its note. Drag to pan, scroll to zoom, drag a node to move it. Window: roseMind (used by app.js). */
"use strict";

window.roseMind = (() => {
  const LAYER = {
    working: { label: "Working", color: "#f2668b", anchor: [0, -1] },
    episodic: { label: "Episodes", color: "#5b9cf2", anchor: [-1.15, 0.15] },
    semantic: { label: "Knowledge", color: "#4cc9a0", anchor: [0.35, 0.1] },
    procedural: { label: "Recipes", color: "#b07cf2", anchor: [-0.2, 1.05] },
  };
  const TYPE = { person: "#f2a65a", project: "#e8d45c", client: "#8fa3b8", tool: "#46b5c9", topic: "#4cc9a0", fact: "#7fd6b8" };
  const FADE = 120;  // seconds a lit memory takes to fade out (rose/mind.py ACTIVE_FOR)

  let cv, ctx, call, els = {};
  let nodes = [], edges = [], byId = new Map(), adj = new Map(), hidden = new Set();
  let active = {}, clock = 0, since = 0, sel = null, hover = null, query = "";
  let view = { x: 0, y: 0, k: 1 }, heat = 0, raf = 0, W = 0, H = 0, dpr = 1, grouped = true, fitted = false;
  let liveTimer = 0, graphAt = 0;

  const css = (v, d) => getComputedStyle(document.documentElement).getPropertyValue(v).trim() || d;
  const color = (n) => (n.layer === "semantic" && TYPE[n.type]) || LAYER[n.layer]?.color || "#999";
  const radius = (n) => 3.5 + Math.min(13, Math.sqrt(n.uses || 1) * 1.5);
  const visible = (n) => !hidden.has(n.layer);
  const lit = (n) => { const a = active[n.id]; if (!a) return 0; const age = clock - a[0]; return age < FADE ? 1 - age / FADE : 0; };
  const mk = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };

  function size() {
    dpr = window.devicePixelRatio || 1;
    const r = cv.parentElement.getBoundingClientRect();
    W = Math.max(200, r.width); H = Math.max(200, r.height);
    cv.width = W * dpr; cv.height = H * dpr; cv.style.width = W + "px"; cv.style.height = H + "px";
  }

  // ---------------- data ----------------
  async function loadGraph() {
    let g;
    try { g = await call("mind_graph", { limit: 400 }); }
    catch (e) { els.info.textContent = e.message; return; }
    graphAt = Date.now();
    const old = byId, spread = Math.min(W, H) * 0.35;
    nodes = g.nodes.map((n) => {
      const o = old.get(n.id), a = LAYER[n.layer]?.anchor || [0, 0];
      return { ...n, x: o ? o.x : a[0] * spread + (Math.random() - .5) * 120, y: o ? o.y : a[1] * spread + (Math.random() - .5) * 120, vx: 0, vy: 0 };
    });
    byId = new Map(nodes.map((n) => [n.id, n]));
    edges = g.edges.filter((e) => byId.has(e.a) && byId.has(e.b)).map((e) => ({ a: byId.get(e.a), b: byId.get(e.b), w: e.w }));
    adj = new Map();
    for (const e of edges) for (const [p, q] of [[e.a, e.b], [e.b, e.a]]) { if (!adj.has(p.id)) adj.set(p.id, []); adj.get(p.id).push({ n: q, w: e.w }); }
    const cross = edges.filter((e) => e.a.layer !== e.b.layer).length;
    els.info.textContent = `${nodes.length} memories · ${edges.length} links (${cross} across layers)`;
    els.empty.hidden = nodes.length > 0;
    chips(g.layers || {});
    applyLive(g, true);
    if (sel) sel = byId.get(sel.id) || null;
    heat = Math.max(heat, fitted ? .35 : 1);
    if (!fitted) { for (let i = 0; i < 260; i++) step(); fit(); fitted = true; }
    kick();
  }

  function applyLive(d, initial = false) {
    clock = d.now || Date.now() / 1000;
    Object.assign(active, d.active || {});
    for (const ev of d.events || []) {
      if (ev.ts <= since) continue;
      since = Math.max(since, ev.ts);
      if (!initial || clock - ev.ts < FADE) feed(ev);
      if (ev.ids.some((i) => !byId.has(i)) && Date.now() - graphAt > 4000) loadGraph();  // new memories appeared
    }
    kick();
  }

  async function poll() {
    if (!cv.isConnected || document.hidden || cv.offsetParent === null) return;
    try { applyLive(await call("mind_live", { since })); } catch { /* backend busy: next tick */ }
    if (Date.now() - graphAt > 60000) loadGraph();
  }

  function feed(ev) {
    const li = mk("li", "mind-ev " + ev.why);
    const t = new Date(ev.ts * 1000).toTimeString().slice(0, 8);
    li.append(mk("span", "mind-ev-t", t), mk("b", "", ev.why === "recall" ? "Recalled for a reply" : `Action: ${ev.what}`));
    if (ev.why === "recall") li.append(mk("div", "mind-ev-q", `“${ev.what}”`));
    const tags = mk("div", "mind-ev-tags");
    for (const [i, title] of (ev.titles || []).entries()) {
      const b = mk("button", "mind-tag", title); b.type = "button";
      const n = byId.get(ev.ids[i]);
      if (n) { b.style.borderColor = color(n); b.onclick = () => focus(n); }
      tags.append(b);
    }
    li.append(tags);
    els.feed.prepend(li);
    while (els.feed.children.length > 25) els.feed.lastChild.remove();
    els.feedEmpty.hidden = true;
  }

  function chips(counts) {
    els.layers.replaceChildren(...Object.entries(LAYER).map(([k, l]) => {
      const b = mk("button", "mind-chip" + (hidden.has(k) ? " off" : "")); b.type = "button";
      const dot = mk("i"); dot.style.background = l.color;
      b.append(dot, mk("span", "", `${l.label} ${counts[k] ?? 0}`));
      b.onclick = () => { hidden.has(k) ? hidden.delete(k) : hidden.add(k); chips(counts); heat = Math.max(heat, .3); kick(); };
      return b;
    }));
  }

  // ---------------- layout: repulsion, springs on links, each layer pulled to its own region ----------------
  function step() {
    const vis = nodes.filter(visible), spread = Math.min(W, H) * 0.42;
    for (let i = 0; i < vis.length; i++) {
      const a = vis[i];
      for (let j = i + 1; j < vis.length; j++) {
        const b = vis[j];
        let dx = a.x - b.x, dy = a.y - b.y; const d2 = dx * dx + dy * dy + .01;
        if (d2 > 90000) continue;
        const f = 700 / d2, d = Math.sqrt(d2); dx /= d; dy /= d;
        a.vx += dx * f; a.vy += dy * f; b.vx -= dx * f; b.vy -= dy * f;
      }
    }
    for (const e of edges) {
      if (!visible(e.a) || !visible(e.b)) continue;
      const dx = e.b.x - e.a.x, dy = e.b.y - e.a.y, d = Math.sqrt(dx * dx + dy * dy) + .01;
      const same = e.a.layer === e.b.layer, want = (same ? 45 : 90) + 50 / (1 + e.w);
      const f = (d - want) * (same ? .012 : .004) * Math.min(2, .5 + e.w / 4);
      e.a.vx += dx / d * f; e.a.vy += dy / d * f; e.b.vx -= dx / d * f; e.b.vy -= dy / d * f;
    }
    for (const n of vis) {
      if (n === drag.node) { n.vx = n.vy = 0; continue; }
      const a = grouped ? LAYER[n.layer]?.anchor || [0, 0] : [0, 0], g = grouped ? .006 : .002;
      n.vx += (a[0] * spread - n.x) * g; n.vy += (a[1] * spread - n.y) * g;
      n.x += Math.max(-18, Math.min(18, n.vx * heat)); n.y += Math.max(-18, Math.min(18, n.vy * heat));
      n.vx *= .6; n.vy *= .6;
    }
    heat *= .985;
  }

  // ---------------- drawing ----------------
  function draw() {
    const t = performance.now() / 1000;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);
    ctx.translate(W / 2 + view.x, H / 2 + view.y);
    ctx.scale(view.k, view.k);
    const fg = css("--fg", "#eee"), muted = css("--muted", "#999"), accent = css("--accent", "#d97757");
    const focusN = hover || sel;
    const near = focusN ? new Set([focusN.id, ...(adj.get(focusN.id) || []).map((x) => x.n.id)]) : null;
    const q = query.toLowerCase();
    const match = (n) => !q || n.title.toLowerCase().includes(q);

    if (grouped) {  // faint layer names in their regions
      const spread = Math.min(W, H) * 0.42;
      ctx.font = `600 ${15 / view.k}px system-ui, sans-serif`; ctx.textAlign = "center";
      for (const [k, l] of Object.entries(LAYER)) {
        if (hidden.has(k)) continue;
        ctx.globalAlpha = .18; ctx.fillStyle = l.color;
        ctx.fillText(l.label.toUpperCase(), l.anchor[0] * spread, l.anchor[1] * spread - 70);
      }
    }
    for (const e of edges) {
      if (!visible(e.a) || !visible(e.b)) continue;
      const hot = Math.min(lit(e.a), lit(e.b)), on = near && near.has(e.a.id) && near.has(e.b.id) && (e.a === focusN || e.b === focusN);
      ctx.globalAlpha = on ? .9 : hot > 0 ? .25 + .6 * hot : near || q ? .05 : Math.min(.45, .1 + e.w / 10);
      ctx.strokeStyle = on ? color(focusN) : hot > 0 ? accent : muted;
      ctx.lineWidth = ((on || hot > 0) ? 1.6 : .6 + Math.min(2, e.w / 5)) / view.k;
      ctx.beginPath(); ctx.moveTo(e.a.x, e.a.y); ctx.lineTo(e.b.x, e.b.y); ctx.stroke();
    }
    let anyLit = false;
    for (const n of nodes) {
      if (!visible(n)) continue;
      const r = radius(n), L = lit(n), dim = (near && !near.has(n.id)) || (q && !match(n));
      if (L > 0) {  // glow + pulse ring while the memory is active
        anyLit = true;
        const why = active[n.id]?.[1], c = why === "recall" ? accent : color(n);
        ctx.globalAlpha = .35 * L; ctx.fillStyle = c;
        ctx.beginPath(); ctx.arc(n.x, n.y, r + 10 / view.k * (1 + .35 * Math.sin(t * 4)), 0, Math.PI * 2); ctx.fill();
        ctx.globalAlpha = .9 * L; ctx.strokeStyle = c; ctx.lineWidth = 2 / view.k;
        ctx.beginPath(); ctx.arc(n.x, n.y, r + (4 + 10 * ((t * .8) % 1)) / view.k, 0, Math.PI * 2); ctx.stroke();
      }
      ctx.globalAlpha = dim ? .12 : 1;
      ctx.fillStyle = color(n);
      ctx.beginPath();
      if (n.layer === "procedural") { ctx.moveTo(n.x, n.y - r); ctx.lineTo(n.x + r, n.y); ctx.lineTo(n.x, n.y + r); ctx.lineTo(n.x - r, n.y); ctx.closePath(); }
      else if (n.layer === "episodic") ctx.rect(n.x - r * .85, n.y - r * .85, r * 1.7, r * 1.7);
      else ctx.arc(n.x, n.y, r, 0, Math.PI * 2);
      ctx.fill();
      if (n === sel) { ctx.lineWidth = 2.5 / view.k; ctx.strokeStyle = fg; ctx.stroke(); }
      const showLabel = !dim && (L > 0 || n === focusN || (near && near.has(n.id)) || (q && match(n)) || r * view.k > 10 || view.k > 1.7);
      if (showLabel) {
        ctx.globalAlpha = dim ? .3 : 1; ctx.fillStyle = fg; ctx.font = `${(n === focusN ? 13 : 11.5) / view.k}px system-ui, sans-serif`; ctx.textAlign = "center";
        ctx.fillText(n.title.length > 30 ? n.title.slice(0, 29) + "…" : n.title, n.x, n.y + r + 13 / view.k);
      }
    }
    ctx.globalAlpha = 1;
    return anyLit;
  }

  let lastFrame = 0;
  function frame(ts) {
    raf = 0;
    if (!cv.isConnected || cv.offsetParent === null) return;
    if (lastFrame) clock += (ts - lastFrame) / 1000;
    lastFrame = ts;
    if (heat > .02) step();
    const anyLit = draw();
    if (heat > .02 || drag.node || anyLit) kick(); else lastFrame = 0;
  }
  const kick = () => { if (!raf && cv) raf = requestAnimationFrame(frame); };

  function fit() {
    const vis = nodes.filter(visible);
    if (!vis.length) return;
    const xs = vis.map((n) => n.x), ys = vis.map((n) => n.y);
    const w = Math.max(...xs) - Math.min(...xs) + 120, h = Math.max(...ys) - Math.min(...ys) + 120;
    view.k = Math.max(.2, Math.min(2.2, Math.min(W / w, H / h)));
    view.x = -((Math.max(...xs) + Math.min(...xs)) / 2) * view.k; view.y = -((Math.max(...ys) + Math.min(...ys)) / 2) * view.k;
    kick();
  }
  function focus(n) { select(n); view.x = -n.x * view.k; view.y = -n.y * view.k; kick(); }

  // ---------------- input ----------------
  const toWorld = (cx, cy) => { const r = cv.getBoundingClientRect(); return { x: (cx - r.left - W / 2 - view.x) / view.k, y: (cy - r.top - H / 2 - view.y) / view.k }; };
  const hit = (p) => { let best = null, bd = Infinity; for (const n of nodes) { if (!visible(n)) continue; const d = Math.hypot(n.x - p.x, n.y - p.y); if (d < radius(n) + 6 / view.k && d < bd) { best = n; bd = d; } } return best; };
  const drag = { node: null, moved: false, down: null, last: null };

  function bindInput() {
    cv.addEventListener("pointerdown", (e) => {
      cv.setPointerCapture(e.pointerId);
      drag.down = drag.last = { x: e.clientX, y: e.clientY }; drag.moved = false;
      drag.node = hit(toWorld(e.clientX, e.clientY));
      cv.style.cursor = "grabbing";
    });
    cv.addEventListener("pointermove", (e) => {
      if (!drag.down) {
        const h = hit(toWorld(e.clientX, e.clientY));
        if (h !== hover) { hover = h; cv.style.cursor = h ? "pointer" : "grab"; kick(); }
        return;
      }
      if (Math.hypot(e.clientX - drag.down.x, e.clientY - drag.down.y) > 4) drag.moved = true;
      if (drag.node) { const p = toWorld(e.clientX, e.clientY); drag.node.x = p.x; drag.node.y = p.y; heat = Math.max(heat, .2); }
      else { view.x += e.clientX - drag.last.x; view.y += e.clientY - drag.last.y; }
      drag.last = { x: e.clientX, y: e.clientY };
      kick();
    });
    const up = (e) => {
      if (drag.down && !drag.moved) select(hit(toWorld(e.clientX, e.clientY)));
      drag.down = null; drag.node = null; cv.style.cursor = "grab"; kick();
    };
    cv.addEventListener("pointerup", up); cv.addEventListener("pointercancel", up);
    cv.addEventListener("pointerleave", () => { if (hover) { hover = null; kick(); } });
    cv.addEventListener("wheel", (e) => {
      e.preventDefault();
      const r = cv.getBoundingClientRect(), k = Math.max(.15, Math.min(5, view.k * Math.exp(-e.deltaY / 500))), f = k / view.k;
      const mx = e.clientX - r.left - W / 2, my = e.clientY - r.top - H / 2;
      view.x = mx - (mx - view.x) * f; view.y = my - (my - view.y) * f; view.k = k; kick();
    }, { passive: false });
  }

  async function select(n) {
    sel = n; kick();
    els.detail.hidden = !n;
    if (!n) return;
    els.dName.textContent = n.title;
    els.dName.style.color = color(n);
    els.dMeta.textContent = `${LAYER[n.layer]?.label || n.layer} · ${n.type} · used ${n.uses}× · last ${n.last}`;
    const links = (adj.get(n.id) || []).slice().sort((a, b) => b.w - a.w).slice(0, 24);
    els.dLinks.replaceChildren(...links.map(({ n: o, w }) => {
      const b = mk("button", "mind-tag", o.title); b.type = "button"; b.title = `${LAYER[o.layer]?.label} · link strength ${w}`;
      b.style.borderColor = color(o); b.onclick = () => focus(o);
      return b;
    }));
    els.dText.textContent = "";
    if (n.layer === "working") { els.dText.textContent = "What this client is doing right now (ends after 30 min of quiet)."; return; }
    try {
      const r = await call("mind_note", { id: n.id });
      if (sel === n) els.dText.textContent = (r.text || "").replace(/^---[\s\S]*?---\n/, "").replace(/\[\[[^\]|]*\|([^\]]*)\]\]/g, "$1").trim();
    } catch (e) { if (sel === n) els.dText.textContent = e.message; }
  }

  return {
    /** Mount once: ids of the card's parts, and api(method, params) for backend calls. */
    mount(api) {
      if (cv) return;
      call = api;
      cv = document.getElementById("mindCanvas"); ctx = cv.getContext("2d");
      for (const k of ["info", "layers", "empty", "feed", "feedEmpty", "detail", "dName", "dMeta", "dLinks", "dText", "search", "group", "fit"])
        els[k] = document.getElementById("mind" + k[0].toUpperCase() + k.slice(1));
      bindInput();
      els.fit.onclick = fit;
      els.group.onclick = () => { grouped = !grouped; els.group.setAttribute("aria-pressed", String(grouped)); heat = 1; kick(); };
      els.search.oninput = () => { query = els.search.value.trim(); kick(); };
      els.search.onkeydown = (e) => {
        if (e.key !== "Enter" || !query) return;
        const n = nodes.find((x) => visible(x) && x.title.toLowerCase().includes(query.toLowerCase()));
        if (n) focus(n);
      };
      document.getElementById("mindDetailClose").onclick = () => select(null);
      new ResizeObserver(() => { size(); kick(); }).observe(cv.parentElement);
    },
    /** The Activity page opened: (re)load and start watching for activations. */
    async show() {
      size();
      await loadGraph();
      clearInterval(liveTimer);
      liveTimer = setInterval(poll, 2000);
    },
  };
})();
