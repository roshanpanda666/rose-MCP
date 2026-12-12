/* ROSE neuron view: tool calls drawn as a firing neuron on a canvas. Shared by the /neuron page (rose/neuron.py),
 * ROSE Desktop (desktop/renderer, below "Rose's mind") and the phone app (a copy in rose-phone-app/frontend).
 *
 *   const view = RoseNeuron.mount(container, { compact: true });
 *   view.push(event, replay)   // events from rose/pulse.py: {type: "fire"|"settle", id, tool, group, caller, ok, ms, t}
 *   view.status(text, live)    // connection line
 *   view.grow(tally)           // lifetime tally {since, total, tools: {tool: {group, calls}}} (rose/pulse.growth)
 *
 * Each tool group is a dendrite; each tool that has been called grows a synapse on it. A call that starts sends a
 * spike into the soma; enough spikes close together fire an action potential. A call that ends sends a pulse down
 * the axon: teal when it worked, red when it failed. The neuron grows with use: a group's lifetime calls lengthen
 * its dendrite and sprout side branches, a tool's calls lengthen and thicken its synapse, and a tool used for the
 * first time sprouts a new one. Growth eases in, so new length is seen growing. No innerHTML and no style attributes in markup (works under
 * strict style-src CSPs); drawing pauses while the container is hidden. */
"use strict";

window.RoseNeuron = (() => {
  const GROUPS = [["core", "#c9a7ff"], ["screen", "#7fb8ff"], ["web", "#5fd3f2"], ["files", "#f2d16b"],
    ["dev", "#8cf28c"], ["memory", "#ff9ad5"], ["phone", "#ffad6b"], ["bridge", "#b0f2e8"]];
  const COLOR = Object.fromEntries(GROUPS), OK = "#5ff2c2", ERR = "#ff5468", BG = "#07060c";

  function hash(s) { let h = 2166136261; for (const c of s) { h ^= c.charCodeAt(0); h = Math.imul(h, 16777619); } return h >>> 0; }
  function rng(seed) {
    let a = seed;
    return () => { a |= 0; a = a + 0x6D2B79F5 | 0; let t = Math.imul(a ^ a >>> 15, 1 | a);
      t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t; return ((t ^ t >>> 14) >>> 0) / 4294967296; };
  }
  function walk(x, y, ang, len, steps, curl, r) {
    const p = [[x, y]]; let a = ang; const st = len / steps;
    for (let i = 0; i < steps; i++) { a += (r() - .5) * curl; x += Math.cos(a) * st; y += Math.sin(a) * st; p.push([x, y]); }
    return p;
  }
  function lengths(p) { const L = [0]; for (let i = 1; i < p.length; i++) L.push(L[i - 1] + Math.hypot(p[i][0] - p[i - 1][0], p[i][1] - p[i - 1][1])); return L; }
  function wob(p, i, t, amp) { const k = i * .9 + p.length; return [p[i][0] + Math.sin(t * .7 + k) * amp, p[i][1] + Math.cos(t * .6 + k * 1.3) * amp]; }
  function at(p, L, s) {
    const d = s * L[L.length - 1]; let i = 1; while (i < L.length - 1 && L[i] < d) i++;
    const f = (d - L[i - 1]) / ((L[i] - L[i - 1]) || 1);
    return [p[i - 1][0] + (p[i][0] - p[i - 1][0]) * f, p[i - 1][1] + (p[i][1] - p[i - 1][1]) * f];
  }
  // Growth curves (log scale: the first calls show most, heavy use keeps growing slowly).
  const DEND_FULL = 20000, TWIG_FULL = 2000, MAX_SUBS = 7;
  const dendGrowth = (n) => .28 + .72 * Math.min(1, Math.log1p(n) / Math.log1p(DEND_FULL));
  const subsFor = (n) => Math.min(MAX_SUBS, Math.floor(Math.log2(1 + n / 10)));
  const twigGrowth = (n) => .3 + .7 * Math.min(1, Math.log1p(n) / Math.log1p(TWIG_FULL));
  function mk(tag, css, text) {
    const e = document.createElement(tag); Object.assign(e.style, css || {}); if (text != null) e.textContent = text; return e;
  }

  function mount(root, opts = {}) {
    const compact = !!opts.compact, FS = compact ? 10.5 : 11, LOG_ROWS = compact ? 5 : 9;
    if (getComputedStyle(root).position === "static") root.style.position = "relative";
    Object.assign(root.style, { overflow: "hidden", background: BG, color: "#e8e6f0",
      font: `${compact ? 12 : 13}px/1.4 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif` });
    const cv = mk("canvas", { position: "absolute", inset: "0", width: "100%", height: "100%", display: "block" });
    cv.setAttribute("aria-label", "Live tool activity, drawn as a firing neuron");
    const ctx = cv.getContext("2d");
    const hud = (css) => mk("div", { position: "absolute", pointerEvents: "none", fontVariantNumeric: "tabular-nums", ...css });
    const pad = compact ? "10px" : "18px", padX = compact ? "12px" : "22px";
    const top = hud({ top: pad, left: padX });
    const conn = mk("div", { color: "#8a86a0", fontSize: "12px" });
    const dot = mk("span", { display: "inline-block", width: "7px", height: "7px", borderRadius: "50%", background: "#555", marginRight: "6px" });
    const connTxt = mk("span", null, "connecting…");
    conn.append(dot, connTxt);
    const ageEl = mk("div", { color: "#6f6b86", fontSize: "11px", marginTop: "2px" });
    if (!compact) top.append(mk("div", { fontSize: "15px", letterSpacing: ".18em", fontWeight: "600" }, "ROSE"));
    top.append(conn, ageEl);
    const stats = hud({ top: pad, right: padX, display: "flex", gap: compact ? "16px" : "26px", textAlign: "right" });
    const stat = (label) => {
      const b = mk("b", { display: "block", fontSize: compact ? "16px" : "20px", fontWeight: "600" }, "0");
      const d = mk("div"); d.append(mk("span", { color: "#8a86a0", fontSize: "10px", letterSpacing: ".06em", textTransform: "uppercase" }, label), b);
      stats.append(d); return b;
    };
    const rateEl = stat("calls/min"), flightEl = stat("in flight"), apsEl = stat(compact ? "fired" : "action potentials");
    const logEl = hud({ bottom: pad, right: padX, width: compact ? "min(260px,55%)" : "320px", display: "flex", flexDirection: "column", gap: "2px" });
    const legend = hud({ ...(compact ? { top: "44px" } : { bottom: pad }), left: padX, display: "flex", flexWrap: "wrap", gap: "2px 12px", maxWidth: compact ? "34%" : "46%", color: "#8a86a0", fontSize: compact ? "11px" : "12px" });
    for (const [g, c] of GROUPS) {
      const s = mk("span"); s.append(mk("i", { display: "inline-block", width: "7px", height: "7px", borderRadius: "50%", marginRight: "5px", background: c }), g);
      legend.append(s);
    }
    root.append(cv, top, stats, logEl, legend);

    let W = 0, H = 0, soma = { x: 0, y: 0, r: 30 }, axon = [], axonLen = [], axonTerms = [], dend = {}, syn = {};
    // Lifetime growth per group (kept across re-layouts): total calls, eased current length, shown side branches.
    const growth = Object.fromEntries(GROUPS.map(([g]) => [g, { total: 0, cur: dendGrowth(0), subs: 0 }]));
    let grown = false, since = 0, lifetime = 0;
    let spikes = [], rings = [], motes = [], v = 0, flash = 0, errFlash = 0, apCount = 0, lastEvent = 0, raf = 0, idle = 0, prev = 0, dead = false;
    const inflight = new Map(), rows = new Map(), t0 = performance.now(), now = () => (performance.now() - t0) / 1000;
    let times = [];
    for (let i = 0; i < (compact ? 50 : 90); i++) motes.push({ x: Math.random(), y: Math.random(), z: Math.random(), s: Math.random() * 7 });

    function layout() {
      const r = root.getBoundingClientRect(), dpr = Math.min(2, window.devicePixelRatio || 1);
      if (r.width < 10 || r.height < 10) return false;
      if (Math.abs(r.width - W) < 1 && Math.abs(r.height - H) < 1) return true;
      W = r.width; H = r.height; cv.width = W * dpr; cv.height = H * dpr; ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      const S = Math.min(W, H);
      soma = { x: W * (W < 600 ? .46 : .40), y: H * .54, r: Math.max(compact ? 14 : 22, S * .05) };
      axon = walk(soma.x + soma.r * .9, soma.y, 0.08, W * .46, 36, .22, rng(7)); axonLen = lengths(axon);
      const end = axon[axon.length - 1]; axonTerms = [];
      for (let k = 0; k < 5; k++) { const p = walk(end[0], end[1], (k - 2) * .38, S * .07, 6, .5, rng(30 + k)); axonTerms.push({ p, L: lengths(p) }); }
      dend = {};
      GROUPS.forEach(([g], i) => {
        const r = rng(hash(g)), a = Math.PI * .27 + i * (Math.PI * 1.46 / (GROUPS.length - 1));  // left side; the axon owns the right
        const len = Math.min(S * (.34 + r() * .07), W * .36);
        const p = walk(soma.x + Math.cos(a) * soma.r * .85, soma.y + Math.sin(a) * soma.r * .85, a, len, 24, .35, r);
        const subs = [];  // side branches, sprouted one by one as the group's calls add up (nearest the soma first)
        for (let k = 0; k < MAX_SUBS; k++) {
          const j = 4 + Math.floor(r() * 19);
          subs.push({ j, p: walk(p[j][0], p[j][1], a + (r() - .5) * 1.6, S * (.04 + r() * .07), 10, .6, r), cur: 0 });
        }
        subs.sort((x, y) => x.j - y.j);
        dend[g] = { full: p.slice().reverse(), subs, a, color: COLOR[g], k: -1, p: [], L: [0] };
        extend(g);
      });
      legend.style.display = compact && W < 600 ? "none" : "flex";  // narrow: the branch labels say it
      ctx.fillStyle = BG; ctx.fillRect(0, 0, W, H);
      return true;
    }

    function extend(g) {
      // Show the part of the dendrite its growth has reached (from the soma out); re-seat its synapses on it.
      const d = dend[g], n = d.full.length, k = Math.max(3, Math.round(growth[g].cur * (n - 1)));
      if (k === d.k) return;
      d.k = k; d.p = d.full.slice(n - 1 - k); d.L = lengths(d.p);
      for (const t in syn) if (syn[t].group === g) place(syn[t]);
    }
    function place(s) {
      const d = dend[s.group], r = rng(hash(s.tool)), n = d.p.length;
      const j = Math.min(n - 2, Math.floor(n * .05 + r() * n * .55)), base = d.p[j], side = r() < .5 ? -1 : 1;
      s.full = walk(base[0], base[1], d.a + side * (.6 + r() * .7), Math.min(W, H) * (.05 + r() * .06), 12, .5, r);
      s.j = j; s.tk = -1; shape(s);
    }
    function shape(s) {
      // The synapse's twig, as long as its calls have grown it (cur eases toward its target, from 0 for a new one).
      const tk = Math.max(1, Math.round(s.cur * (s.full.length - 1)));
      if (tk === s.tk || !s.full) return;
      const d = dend[s.group]; s.tk = tk;
      s.twig = s.full.slice(0, tk + 1); s.path = s.twig.slice().reverse().concat(d.p.slice(s.j + 1)); s.L = lengths(s.path);
      s.tip = s.twig[s.twig.length - 1];
    }
    function synapse(tool, group) {
      if (!syn[tool]) {
        syn[tool] = { tool, group: COLOR[group] ? group : "core", glow: 0, hits: 0, last: -99, err: 0, cur: 0 };
        if (W) place(syn[tool]);
      }
      return syn[tool];
    }
    function grow(tally) {
      // Lifetime counts from ROSE: set every synapse's hits and every group's total; live calls add to them after.
      if (!tally || typeof tally.tools !== "object") return;
      for (const g in growth) growth[g].total = 0;
      for (const [tool, x] of Object.entries(tally.tools)) {
        const n = Math.max(0, Number(x && x.calls) || 0); if (!n) continue;
        const s = synapse(tool, x.group); s.hits = Math.max(s.hits, n); growth[s.group].total += n;
      }
      lifetime = Math.max(lifetime, Number(tally.total) || 0);
      if (tally.since) since = Number(tally.since) || 0;
      grown = true; ageLine();
    }
    function ageLine() {
      if (!lifetime) { ageEl.textContent = ""; return; }
      const d = since ? new Date(since * 1e3) : null;
      ageEl.textContent = `${lifetime.toLocaleString()} calls` + (d ? ` · growing since ${d.getDate()} ${d.toLocaleString("en", { month: "short" })}` : "");
    }

    function depolarize(dv, c) {
      v += dv; rings.push({ x: soma.x, y: soma.y, r: soma.r, a: .35, c, max: soma.r * 2.2 });
      if (v < 1) return;
      v = -.35; flash = 1; apCount++; apsEl.textContent = apCount;
      rings.push({ x: soma.x, y: soma.y, r: soma.r, a: 1, c: "#ffffff", max: Math.min(W, H) * .5, w: 2.5 });
      spikes.push({ path: axon, L: axonLen, s: 0, speed: 1.6, color: "#fff3c4", size: compact ? 4 : 5, arrive: () => {
        for (const T of axonTerms) spikes.push({ path: T.p, L: T.L, s: 0, speed: 2.6, color: "#fff3c4", size: 3, arrive: () => {} });
      } });
    }

    function onFire(e, replay) {
      const s = synapse(e.tool, e.group); s.glow = replay ? .5 : 1; if (!replay) s.last = now();
      if (!replay || !grown) { s.hits++; growth[s.group].total++; if (!replay) { lifetime++; ageLine(); } }
      if (!replay) { inflight.set(e.id, s); times.push(Date.now()); lastEvent = now(); log(e, null); }
      if (!s.path) return;
      spikes.push({ path: s.path, L: s.L, s: 0, speed: replay ? 1.2 : .55 + Math.random() * .2, color: COLOR[s.group], size: replay ? 2 : 3.2,
        arrive: () => depolarize(replay ? .12 : .34, COLOR[s.group]) });
    }
    function onSettle(e, replay) {
      const s = inflight.get(e.id) || synapse(e.tool, e.group); inflight.delete(e.id);
      const c = e.ok ? OK : ERR; if (!e.ok) { s.err = 1; errFlash = 1; }
      if (replay || !axon.length) return;
      spikes.push({ path: axon, L: axonLen, s: 0, speed: Math.max(.35, Math.min(1.1, 900 / ((e.ms || 0) + 600))), color: c, size: 3.6,
        arrive: () => {
          const T = axonTerms[Math.floor(Math.random() * axonTerms.length)];
          spikes.push({ path: T.p, L: T.L, s: 0, speed: 2.2, color: c, size: 2.6, arrive: () => {
            const q = T.p[T.p.length - 1]; rings.push({ x: q[0], y: q[1], r: 2, a: .9, c, max: 26 });
          } });
        } });
      log(e, e);
    }

    function log(e, done) {
      const two = (x) => String(x).padStart(2, "0");
      let row = rows.get(e.id);
      if (!row) {
        const tm = new Date((e.t || Date.now() / 1e3) * 1e3);
        row = { el: mk("div", { display: "flex", gap: "8px", whiteSpace: "nowrap", overflow: "hidden", opacity: ".9" }) };
        row.n = mk("span", { flex: "1", overflow: "hidden", textOverflow: "ellipsis", color: COLOR[e.group] || "" },
          e.tool + (e.caller && e.caller !== "?" && !compact ? "  · " + e.caller : ""));
        row.m = mk("span", { color: "#8a86a0" }, "…");
        row.el.append(mk("span", { color: "#8a86a0", width: compact ? "54px" : "62px" }, `${two(tm.getHours())}:${two(tm.getMinutes())}:${two(tm.getSeconds())}`), row.n, row.m);
        rows.set(e.id, row); logEl.append(row.el);
        while (logEl.children.length > LOG_ROWS) { const first = logEl.firstChild; for (const [k, r] of rows) if (r.el === first) rows.delete(k); first.remove(); }
      }
      if (done) { row.m.textContent = done.ok ? `${done.ms} ms` : "failed"; if (!done.ok) row.n.style.color = ERR; }
    }

    function stroke(p, t, amp, w, col, alpha) {
      ctx.beginPath();
      for (let i = 0; i < p.length; i++) { const q = wob(p, i, t, amp); i ? ctx.lineTo(q[0], q[1]) : ctx.moveTo(q[0], q[1]); }
      ctx.lineWidth = w; ctx.strokeStyle = col; ctx.globalAlpha = alpha; ctx.stroke(); ctx.globalAlpha = 1;
    }
    function glow(x, y, r, col, a) {
      const g = ctx.createRadialGradient(x, y, 0, x, y, r); g.addColorStop(0, col); g.addColorStop(1, "transparent");
      ctx.globalAlpha = a; ctx.fillStyle = g; ctx.beginPath(); ctx.arc(x, y, r, 0, 7); ctx.fill(); ctx.globalAlpha = 1;
    }
    function label(text, x, y, alpha, color) {
      ctx.globalAlpha = alpha; ctx.fillStyle = color; ctx.font = `${FS}px ui-sans-serif,system-ui,sans-serif`;
      const left = x < soma.x; ctx.textAlign = left ? "right" : "left"; ctx.fillText(text, x + (left ? -8 : 8), y); ctx.globalAlpha = 1;
    }

    function draw(t, dt) {
      ctx.globalCompositeOperation = "source-over"; ctx.fillStyle = "rgba(7,6,12,0.32)"; ctx.fillRect(0, 0, W, H);
      ctx.globalCompositeOperation = "lighter";
      for (const m of motes) {
        m.y -= dt * .004 * (1 + m.z); if (m.y < 0) m.y = 1;
        glow(m.x * W + Math.sin(t * .2 + m.s) * 12, m.y * H, 1.5 + m.z * 2, "#9a8cff", .05 + .12 * (.5 + .5 * Math.sin(t * .8 + m.s)));
      }
      const groupGlow = {};
      for (const k in syn) { const s = syn[k]; groupGlow[s.group] = Math.max(groupGlow[s.group] || 0, s.glow); }
      for (const g in dend) {
        const d = dend[g], act = groupGlow[g] || 0, G = growth[g];
        G.cur += (dendGrowth(G.total) - G.cur) * Math.min(1, dt * .6); extend(g);  // eases toward its earned length
        G.subs = subsFor(G.total);
        const thick = Math.min(1.6, Math.log1p(G.total) / 6);
        stroke(d.p, t, 1.4, (compact ? 1.4 : 1.8) + thick * .6 + act * 1.5, d.color, .22 + act * .4);
        d.subs.forEach((q, i) => {
          q.cur += (((i < G.subs && q.j <= d.k) ? 1 : 0) - q.cur) * Math.min(1, dt * .5);
          const m = Math.round(q.cur * (q.p.length - 1)); if (m < 1) return;
          const part = q.p.slice(0, m + 1); stroke(part, t, 1.6, 1.1, d.color, .13 + act * .2);
          if (q.cur < .97) glow(part[m][0], part[m][1], 5, d.color, .5 * (1 - q.cur));  // growth cone while sprouting
        });
        label(g, d.p[0][0], d.p[0][1] + 4, .4 + act * .5, d.color);
      }
      const pending = new Set(inflight.values());
      for (const k in syn) {
        const s = syn[k], c = COLOR[s.group]; if (!s.full) continue;
        s.cur += (twigGrowth(s.hits) - s.cur) * Math.min(1, dt * .8); shape(s);
        s.glow = Math.max(0, s.glow - dt * .5); s.err = Math.max(0, s.err - dt * .6);
        stroke(s.twig, t, 1.2, 1.2, c, .25 + s.glow * .6);
        const [x, y] = s.tip, busy = pending.has(s), br = busy ? .6 + .4 * Math.sin(t * 6) : 0;
        glow(x, y, 8 + s.glow * 14 + br * 6, s.err > .05 ? ERR : c, .35 + s.glow * .6 + br * .3);
        ctx.fillStyle = c; ctx.globalAlpha = .9; ctx.beginPath(); ctx.arc(x, y, 1.6 + Math.min(4, Math.log2(1 + s.hits) * .42), 0, 7); ctx.fill(); ctx.globalAlpha = 1;
        const age = t - s.last; if (age < 12 || busy) label(s.tool, x, y - 6, Math.max(.15, 1 - age / 12), c);
      }
      stroke(axon, t, .8, compact ? 2.4 : 3, "#d8cfff", .28);
      for (let i = 3; i < axon.length - 1; i += 4) { const q = wob(axon, i, t, .8); glow(q[0], q[1], 5, "#d8cfff", .25); }
      for (const T of axonTerms) { stroke(T.p, t, 1, 1.4, "#d8cfff", .22); const e = T.p[T.p.length - 1]; glow(e[0], e[1], 7, "#d8cfff", .35); }
      v += (0 - v) * dt * .9; flash = Math.max(0, flash - dt * 1.6); errFlash = Math.max(0, errFlash - dt * 1.4);
      const pot = Math.max(0, v), R = soma.r * (1 + .06 * Math.sin(t * 1.7) + pot * .18 + flash * .25);
      glow(soma.x, soma.y, R * 4.5, flash > .01 ? "#fff3c4" : "#a58cff", .18 + pot * .25 + flash * .6);
      if (errFlash > .01) glow(soma.x, soma.y, R * 3, ERR, errFlash * .5);
      ctx.beginPath();
      for (let i = 0, N = 48; i <= N; i++) {
        const a = i / N * Math.PI * 2, rr = R * (1 + .07 * Math.sin(a * 3 + t * 1.3) + .05 * Math.sin(a * 5 - t * 2.1) + pot * .06 * Math.sin(a * 7 + t * 9));
        const x = soma.x + Math.cos(a) * rr, y = soma.y + Math.sin(a) * rr; i ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
      }
      const sg = ctx.createRadialGradient(soma.x - R * .3, soma.y - R * .3, R * .1, soma.x, soma.y, R * 1.1);
      sg.addColorStop(0, flash > .01 ? "#fffbe8" : "#e9defc"); sg.addColorStop(.5, "#8b6cff"); sg.addColorStop(1, "rgba(60,30,140,0.2)");
      ctx.fillStyle = sg; ctx.globalAlpha = .55 + pot * .3 + flash * .4; ctx.fill(); ctx.globalAlpha = 1;
      glow(soma.x, soma.y, R * .35, "#ffffff", .5 + flash * .5);
      for (let i = rings.length - 1; i >= 0; i--) {
        const r = rings[i]; r.r += dt * (r.max - r.r) * 2.2 + dt * 20; r.a -= dt * 1.1;
        if (r.a <= 0) { rings.splice(i, 1); continue; }
        ctx.beginPath(); ctx.arc(r.x, r.y, r.r, 0, 7); ctx.strokeStyle = r.c; ctx.lineWidth = r.w || 1.4; ctx.globalAlpha = r.a * .7; ctx.stroke(); ctx.globalAlpha = 1;
      }
      for (let i = spikes.length - 1; i >= 0; i--) {
        const k = spikes[i]; k.s += dt * k.speed * (380 / k.L[k.L.length - 1]);
        if (k.s >= 1) { spikes.splice(i, 1); k.arrive(); continue; }
        for (let j = 0; j < 7; j++) { const s = k.s - j * .012; if (s < 0) break; const [x, y] = at(k.path, k.L, s); glow(x, y, k.size * (3.4 - j * .4), k.color, (1 - j / 7) * .55); }
        const [x, y] = at(k.path, k.L, k.s); ctx.fillStyle = "#fff"; ctx.beginPath(); ctx.arc(x, y, k.size * .55, 0, 7); ctx.fill();
      }
      if (t - lastEvent > 2.5 && Math.random() < dt * .5) {  // spontaneous activity when quiet: faint, not logged
        const ks = Object.keys(syn).filter((k) => syn[k].path), gs = Object.keys(dend);
        const s = ks.length && Math.random() < .6 ? syn[ks[Math.floor(Math.random() * ks.length)]] : null;
        const d = s ? { path: s.path, L: s.L, c: COLOR[s.group] } : (({ p, L, color }) => ({ path: p, L, c: color }))(dend[gs[Math.floor(Math.random() * gs.length)]]);
        spikes.push({ path: d.path, L: d.L, s: 0, speed: .4, color: d.c, size: 1.4, arrive: () => depolarize(.04, d.c) });
      }
      ctx.globalCompositeOperation = "source-over";
    }

    function frame() {
      raf = 0;
      if (dead || !root.isConnected) return;
      const t = now(), dt = Math.min(.05, t - prev); prev = t;
      const shown = !document.hidden && root.offsetParent !== null && layout();
      if (shown) draw(t, dt);
      else if (spikes.length > 200) spikes = spikes.slice(-50);  // hidden: don't pile up work for later
      if (shown) raf = requestAnimationFrame(frame);
      else idle = setTimeout(frame, 400);  // hidden: check again soon, draw nothing
    }

    const tick = setInterval(() => {
      const cut = Date.now() - 60000; times = times.filter((x) => x > cut);
      rateEl.textContent = times.length; flightEl.textContent = inflight.size;
      for (const [id, s] of inflight) if (now() - s.last > 600) inflight.delete(id);
    }, 500);

    let backlog = [];
    function push(e, replay) {
      if (!e || !e.type) return;
      if (e.type === "growth") { grow(e); return; }
      if (replay) {  // stagger history so it plays as a short burst, not one frame
        backlog.push(e);
        if (backlog.length === 1) setTimeout(function drain() {
          const x = backlog.shift(); if (!x) return; x.type === "fire" ? onFire(x, true) : onSettle(x, true);
          if (backlog.length) setTimeout(drain, 45);
        }, 45);
        return;
      }
      e.type === "fire" ? onFire(e, false) : onSettle(e, false);
    }
    function status(text, live) { connTxt.textContent = text; dot.style.background = live ? OK : "#555"; dot.style.boxShadow = live ? `0 0 8px ${OK}` : "none"; }

    prev = now(); frame();
    const shown = () => !dead && !document.hidden && root.offsetParent !== null;
    return { push, status, shown, grow, destroy() { dead = true; clearInterval(tick); cancelAnimationFrame(raf); clearTimeout(idle); root.replaceChildren(); } };
  }

  /* Poll an endpoint that answers {seq, events} (rose/pulse.poll) and feed a view. fetchJson(since) -> Promise. */
  function follow(view, fetchJson, everyMs = 350) {
    let since = 0, first = true, stopped = false, fails = 0;
    async function loop() {
      if (stopped) return;
      let wait = everyMs;
      if (!view.shown()) { wait = 1500; first = true; }  // hidden: don't poll; catch up quietly when shown again
      else {
        try {
          const d = await fetchJson(since);
          if (d && typeof d.seq === "number") {
            if (d.seq < since) since = 0;  // ROSE restarted: its counter began again
            if (d.growth && view.grow) view.grow(d.growth);  // lifetime tally: comes with every fresh start
            for (const e of d.events || []) view.push(e, first);
            since = d.seq; first = false; fails = 0;
            view.status("live", true);
          }
        } catch (err) {
          fails++; wait = Math.min(10000, everyMs * 2 ** Math.min(fails, 5));
          view.status(fails > 1 ? "ROSE not reachable" : "reconnecting…", false);
        }
      }
      setTimeout(loop, wait);
    }
    loop();
    return () => { stopped = true; };
  }

  return { mount, follow, GROUPS };
})();
