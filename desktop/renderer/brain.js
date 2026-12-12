/* Rose's brain in 3D (the Brain page): her linked memory layers (rose/mind.py) mapped onto a brain with three.js.
 *
 * Each layer lives in a lobe: working memory in the frontal lobe, episodes in the temporal lobes (where the
 * hippocampus sits), knowledge in the parietal lobe and recipes (procedures) in the cerebellum. Every memory is a
 * glowing point at a fixed place in its lobe (seeded by its id, so it stays put between visits); links run as curved
 * fibre tracts. Memories that fire (mind_live: recalled before a reply, or touched by an action) flare up and send
 * sparks down their links. Drag to turn, scroll to zoom, hover a memory for its name, click it for its note.
 *
 * A memory that is new since the page loaded is born large and glowing with its name showing, then shrinks to its
 * normal size over GROW_FOR seconds. The camera flies inside the brain to each new memory in turn (the shell fades
 * and the near clip moves in), holds there FLY_HOLD seconds among its links, then pulls back out to the overview.
 * A drag or scroll takes the camera back. Memories that fire (recalled or acted on) show their name while they glow.
 *
 * Window: roseBrain = { mount(call), show() } (used by app.js). Loaded as a module; fires "rose-brain-ready". */
import * as THREE from "./vendor/three/three.module.js";

const LAYER = {
  working: { label: "Working · frontal lobe", color: "#f2668b", c: [0, 0.16, 0.5], r: [0.42, 0.26, 0.24] },
  semantic: { label: "Knowledge · parietal lobe", color: "#4cc9a0", c: [0, 0.32, -0.16], r: [0.46, 0.17, 0.3] },
  episodic: { label: "Episodes · temporal lobes", color: "#5b9cf2", c: [0.47, -0.17, 0.1], r: [0.15, 0.13, 0.3], mirror: true },
  procedural: { label: "Recipes · cerebellum", color: "#b07cf2", c: [0, -0.43, -0.56], r: [0.34, 0.12, 0.19] },
};
const TYPE = { person: "#f2a65a", project: "#e8d45c", client: "#8fa3b8", tool: "#46b5c9", topic: "#4cc9a0", fact: "#7fd6b8" };
const FADE = 120;              // seconds a lit memory takes to fade (rose/mind.py ACTIVE_FOR)
const BG = 0x07060c, MAX_SPARKS = 320, CURVE_SEG = 8;
const GROW_FOR = 60;          // seconds a new memory takes to shrink back to its normal size
const BIRTH_BOOST = 3.5;      // a new memory is born this many times larger (plus its normal size)
const FLY_HOLD = 4;           // seconds the camera holds inside the brain at each new memory
const FLY_MAX = 7;            // ...but never more than this per memory, arrived or not
const FLY_DIST = 0.3, HOME_DIST = 2.6, HOME_LOOK = [0, -0.05, 0];
const NEAR_OUT = 0.05, NEAR_IN = 0.14;  // near clip: moved in front of the camera inside, so close points don't pop
const NEW_FOR = 15 * 60;      // a memory created longer ago than this is not "new", only newly shown

function hash(s) { let h = 2166136261; for (const ch of s) { h ^= ch.charCodeAt(0); h = Math.imul(h, 16777619); } return h >>> 0; }
function rng(seed) {
  let a = seed;
  return () => { a |= 0; a = a + 0x6D2B79F5 | 0; let t = Math.imul(a ^ a >>> 15, 1 | a);
    t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t; return ((t ^ t >>> 14) >>> 0) / 4294967296; };
}
const colorOf = (n) => (n.layer === "semantic" && TYPE[n.type]) || LAYER[n.layer]?.color || "#9a95b0";
const mk = (tag, css, text) => { const e = document.createElement(tag); Object.assign(e.style, css || {}); if (text != null) e.textContent = text; return e; };

/* ---------------- the brain's surface: a folded point cloud ---------------- */
function gyri(x, y, z) {  // -1..1 ridges and grooves
  return Math.sin(x * 17 + Math.sin(y * 9) * 2) * Math.sin(y * 15 + Math.sin(z * 11) * 2) * Math.sin(z * 13 + Math.sin(x * 7) * 2);
}
function cortexPoint(r) {
  for (;;) {
    let x = r() * 2 - 1, y = r() * 2 - 1, z = r() * 2 - 1; const d = Math.hypot(x, y, z);
    if (d > 1 || d < 0.05) continue;
    x /= d; y /= d; z /= d;
    const g = gyri(x, y, z);
    if (r() > Math.pow((g + 1) / 2, 1.4) + 0.12) continue;           // dense on the ridges, so the folds show
    let px = x * 0.7, py = y * 0.58, pz = z * 0.86;
    py += 0.05 * Math.max(0, z) * (1 - Math.abs(x));                  // frontal dome
    if (py < -0.22) py = -0.22 + (py + 0.22) * 0.45;                   // flatter base
    if (py < 0 && Math.abs(px) > 0.35 && pz > -0.3) py -= 0.06;         // temporal lobes hang down
    const k = 1 + 0.035 * g;
    px *= k; py *= k; pz *= k;
    if (py > -0.1) px += Math.sign(px || 1) * 0.045 * Math.exp(-(px * px) / 0.006); // the fissure between hemispheres
    return [px, py, pz];
  }
}
function cerebellumPoint(r) {
  for (;;) {
    let x = r() * 2 - 1, y = r() * 2 - 1, z = r() * 2 - 1; const d = Math.hypot(x, y, z);
    if (d > 1 || d < 0.05) continue;
    x /= d; y /= d; z /= d;
    const folia = Math.sin(y * 38 + x * 3);
    if (r() > (folia + 1) / 2 + 0.15) continue;
    const k = 1 + 0.03 * folia;
    return [x * 0.42 * k, -0.45 + y * 0.17 * k, -0.55 + z * 0.25 * k];
  }
}
function stemPoint(r) {
  const t = r(), a = r() * Math.PI * 2, rad = 0.075 + 0.02 * (1 - t);
  return [Math.cos(a) * rad, -0.3 - t * 0.5, -0.22 - t * 0.12 + Math.sin(a) * rad];
}
function regionWeight(p, L) {
  const cs = L.mirror ? [L.c, [-L.c[0], L.c[1], L.c[2]]] : [L.c];
  let best = 0;
  for (const c of cs) {
    const q = Math.hypot((p[0] - c[0]) / (L.r[0] * 1.5), (p[1] - c[1]) / (L.r[1] * 1.6), (p[2] - c[2]) / (L.r[2] * 1.4));
    best = Math.max(best, Math.max(0, 1 - q));
  }
  return best;
}
function buildShell() {
  const r = rng(7), N = 18000, pos = new Float32Array(N * 3), col = new Float32Array(N * 3);
  const base = new THREE.Color("#5f5690"), tint = new THREE.Color(), out = new THREE.Color();
  for (let i = 0; i < N; i++) {
    const p = i < N * 0.8 ? cortexPoint(r) : i < N * 0.96 ? cerebellumPoint(r) : stemPoint(r);
    pos.set(p, i * 3);
    out.copy(base);
    for (const L of Object.values(LAYER)) {
      const w = regionWeight(p, L);
      if (w > 0) out.lerp(tint.set(L.color), Math.min(0.7, w * 1.2));
    }
    out.multiplyScalar(0.6 + 0.5 * r());
    col.set([out.r, out.g, out.b], i * 3);
  }
  const g = new THREE.BufferGeometry();
  g.setAttribute("position", new THREE.BufferAttribute(pos, 3));
  g.setAttribute("color", new THREE.BufferAttribute(col, 3));
  return new THREE.Points(g, new THREE.PointsMaterial({ size: 0.013, vertexColors: true, transparent: true, opacity: 0.66,
    depthWrite: false, blending: THREE.AdditiveBlending, sizeAttenuation: true }));
}

/* ---------------- glowing points (memories and sparks) ---------------- */
function glowMaterial() {
  return new THREE.ShaderMaterial({
    uniforms: { uScale: { value: 400 } },
    vertexShader: `
      attribute float aSize; attribute vec3 aColor; attribute float aGlow;
      uniform float uScale; varying vec3 vColor; varying float vGlow;
      void main() {
        vColor = aColor; vGlow = aGlow;
        vec4 mv = modelViewMatrix * vec4(position, 1.0);
        gl_PointSize = aSize * (1.0 + aGlow * 1.8) * uScale / -mv.z;
        gl_Position = projectionMatrix * mv;
      }`,
    fragmentShader: `
      varying vec3 vColor; varying float vGlow;
      void main() {
        float d = length(gl_PointCoord - 0.5);
        if (d > 0.5) discard;
        float core = smoothstep(0.2, 0.0, d), halo = smoothstep(0.5, 0.0, d) * (0.45 + vGlow * 0.4);
        vec3 c = vColor * (halo + core) + vec3(1.0) * core * (0.2 + vGlow * 0.7);
        gl_FragColor = vec4(c, halo + core);
      }`,
    transparent: true, depthWrite: false, blending: THREE.AdditiveBlending,
  });
}
function glowPoints(n, mat) {
  const g = new THREE.BufferGeometry();
  g.setAttribute("position", new THREE.BufferAttribute(new Float32Array(n * 3), 3));
  g.setAttribute("aColor", new THREE.BufferAttribute(new Float32Array(n * 3), 3));
  g.setAttribute("aSize", new THREE.BufferAttribute(new Float32Array(n), 1));
  g.setAttribute("aGlow", new THREE.BufferAttribute(new Float32Array(n), 1));
  const p = new THREE.Points(g, mat); p.frustumCulled = false; return p;
}

/* Where a memory sits: a fixed spot inside its lobe, seeded by its id. */
function place(n) {
  const L = LAYER[n.layer], r = rng(hash(n.id));
  if (!L) return new THREE.Vector3((r() - .5) * .3, (r() - .5) * .2, (r() - .5) * .3);
  if (n.type === "session") return new THREE.Vector3((r() - .5) * .3, L.c[1] + .12, L.c[2] + .12);
  let x, y, z;
  do { x = r() * 2 - 1; y = r() * 2 - 1; z = r() * 2 - 1; } while (x * x + y * y + z * z > 1);
  const side = L.mirror && r() < .5 ? -1 : 1;
  return new THREE.Vector3(L.c[0] * side + x * L.r[0], L.c[1] + y * L.r[1], L.c[2] + z * L.r[2]);
}
/* A link bends toward the brain's middle, like a fibre tract. */
function tract(a, b) {
  const mid = a.clone().add(b).multiplyScalar(.5), far = a.distanceTo(b);
  const ctl = mid.clone().multiplyScalar(far > .35 ? .45 : .85);
  return new THREE.QuadraticBezierCurve3(a, ctl, b);
}

/* ---------------- the view ---------------- */
let call = null, root = null, ready = false;
let renderer, scene, camera, brain, shell, memPts, sparkPts, edgeLines, raf = 0;
let nodes = [], byId = new Map(), edges = [], adj = new Map(), active = {}, clock = 0, since = 0, seenLit = {};
let sparks = [], graphAt = 0, pollT = 0, labels = [], els = {};
let cam = { theta: 0.9, phi: 1.2, dist: 2.6 }, spin = true, lastTouch = 0, drag = null, hover = null, sel = null;
let lastT = performance.now(), scaleUniform = 400;
// new memories: id -> birth time (s, performance clock); the camera's fly queue; their name labels
let everSeen = new Set(), graphLoaded = false, births = new Map(), birthLabels = new Map(), reloadT = 0;
let flyQueue = [], fly = null, homing = false;
let litLabels = new Map();    // fired memories (recalled or acted on): name label while they glow
const MAX_LIT_LABELS = 14;
const camLook = new THREE.Vector3(...HOME_LOOK);
const secs = () => performance.now() / 1000;
const smooth = (k) => k * k * (3 - 2 * k);
function birth(n) {  // 1 at birth, easing to 0 over GROW_FOR
  const b = births.get(n.id); if (b == null) return 0;
  return smooth(Math.max(0, 1 - (secs() - b) / GROW_FOR));
}

const lit = (n) => { const a = active[n.id]; if (!a) return 0; const age = clock - a[0]; return age < FADE ? 1 - age / FADE : 0; };
const visible = () => root && root.isConnected && root.offsetParent !== null && !document.hidden;

function build() {
  root.replaceChildren();
  Object.assign(root.style, { position: "relative", overflow: "hidden", background: "#07060c", color: "#e8e6f0" });
  renderer = new THREE.WebGLRenderer({ antialias: true, alpha: false });
  renderer.setPixelRatio(Math.min(2, window.devicePixelRatio || 1));
  renderer.setClearColor(BG, 1);
  const cv = renderer.domElement;
  Object.assign(cv.style, { display: "block", width: "100%", height: "100%", cursor: "grab" });
  cv.setAttribute("aria-label", "Rose's memories mapped onto a 3D brain");
  root.append(cv);

  scene = new THREE.Scene();
  scene.fog = new THREE.FogExp2(BG, 0.12);
  camera = new THREE.PerspectiveCamera(42, 1, 0.05, 50);
  brain = new THREE.Group(); scene.add(brain);
  shell = buildShell(); brain.add(shell);
  const mat = glowMaterial();
  sparkPts = glowPoints(MAX_SPARKS, mat); brain.add(sparkPts);

  const hud = (css) => mk("div", { position: "absolute", pointerEvents: "none", fontSize: "12px", ...css });
  els.info = hud({ top: "10px", left: "12px", color: "#8a86a0" }); els.info.textContent = "loading…";
  els.tip = hud({ padding: "4px 8px", borderRadius: "6px", background: "rgba(20,18,32,.92)", border: "1px solid #2e2a44",
    whiteSpace: "nowrap", display: "none", zIndex: 2 });
  els.empty = hud({ inset: "auto 0 45% 0", textAlign: "center", color: "#8a86a0", display: "none" },);
  els.empty.textContent = "No memories yet. They grow by themselves every time you use Rose.";
  els.note = mk("div", { position: "absolute", top: "10px", right: "10px", bottom: "10px", width: "min(320px,40%)", overflow: "auto",
    padding: "10px 12px", borderRadius: "10px", background: "rgba(16,14,26,.94)", border: "1px solid #2e2a44", display: "none", zIndex: 3 });
  root.append(els.info, els.tip, els.empty, els.note);
  labels = Object.entries(LAYER).map(([k, L]) => {
    const e = hud({ color: L.color, fontSize: "11px", letterSpacing: ".04em", padding: "1px 7px", borderRadius: "999px", background: "rgba(7,6,12,.72)", transform: "translate(-50%,-50%)", whiteSpace: "nowrap" });
    root.append(e); return { k, L, e };
  });

  new ResizeObserver(resize).observe(root);
  resize();
  cv.addEventListener("pointerdown", (e) => { stopFlying(); drag = { x: e.clientX, y: e.clientY, moved: 0 }; cv.setPointerCapture(e.pointerId); cv.style.cursor = "grabbing"; });
  cv.addEventListener("pointermove", (e) => {
    if (drag) {
      const dx = e.clientX - drag.x, dy = e.clientY - drag.y; drag.x = e.clientX; drag.y = e.clientY; drag.moved += Math.abs(dx) + Math.abs(dy);
      cam.theta -= dx * 0.008; cam.phi = Math.min(2.9, Math.max(0.25, cam.phi - dy * 0.008)); lastTouch = performance.now();
    }
    pick(e);
  });
  cv.addEventListener("pointerup", (e) => {
    cv.style.cursor = "grab";
    if (drag && drag.moved < 5) { pick(e); hover ? openNote(hover) : closeNote(); }
    drag = null;
  });
  cv.addEventListener("pointerleave", () => { hover = null; els.tip.style.display = "none"; });
  cv.addEventListener("wheel", (e) => { e.preventDefault(); stopFlying(); cam.dist = Math.min(5, Math.max(1.2, cam.dist * Math.exp(e.deltaY * 0.001))); lastTouch = performance.now(); }, { passive: false });
  cv.addEventListener("dblclick", reset);
}

function resize() {
  const w = Math.max(200, root.clientWidth), h = Math.max(200, root.clientHeight);
  renderer.setSize(w, h, false);
  camera.aspect = w / h; camera.updateProjectionMatrix();
  scaleUniform = h * renderer.getPixelRatio() / (2 * Math.tan(THREE.MathUtils.degToRad(camera.fov / 2)));
  for (const p of [memPts, sparkPts]) if (p) p.material.uniforms.uScale.value = scaleUniform;
}

function reset() { cam = { theta: 0.9, phi: 1.2, dist: HOME_DIST }; lastTouch = 0; stopFlying(); camLook.set(...HOME_LOOK); }
function stopFlying() { flyQueue = []; fly = null; homing = false; }

/* ---------------- data ---------------- */
async function loadGraph() {
  let g;
  try { g = await call("mind_graph", { limit: 400 }); }
  catch (e) { els.info.textContent = e.message; return; }
  graphAt = Date.now();
  nodes = g.nodes.map((n) => ({ ...n, p: place(n), size: 0.022 + Math.min(0.05, Math.sqrt(n.uses || 1) * 0.006), col: new THREE.Color(colorOf(n)) }));
  byId = new Map(nodes.map((n) => [n.id, n]));
  const nowS = Date.now() / 1000;
  for (const n of nodes) {
    if (graphLoaded && !everSeen.has(n.id) && !(n.created && nowS - n.created > NEW_FOR)) {
      births.set(n.id, secs());
      flyQueue.push(n.id);
    }
    everSeen.add(n.id);
  }
  flyQueue = flyQueue.slice(-6);  // a burst of new memories: visit the latest few
  graphLoaded = true;
  edges = g.edges.filter((e) => byId.has(e.a) && byId.has(e.b)).map((e) => {
    const a = byId.get(e.a), b = byId.get(e.b); return { a, b, w: e.w, curve: tract(a.p, b.p) };
  });
  adj = new Map();
  for (const e of edges) for (const [p, q] of [[e.a, e], [e.b, e]]) { if (!adj.has(p.id)) adj.set(p.id, []); adj.get(p.id).push(q); }
  const counts = g.layers || {};
  for (const l of labels) l.e.textContent = `${l.L.label} · ${counts[l.k] ?? 0}`;
  els.info.textContent = `${nodes.length} memories · ${edges.length} links`;
  els.empty.style.display = nodes.length ? "none" : "block";

  if (memPts) { brain.remove(memPts); memPts.geometry.dispose(); }
  memPts = glowPoints(Math.max(1, nodes.length), sparkPts.material);
  const pos = memPts.geometry.attributes.position, col = memPts.geometry.attributes.aColor, siz = memPts.geometry.attributes.aSize;
  nodes.forEach((n, i) => { pos.setXYZ(i, n.p.x, n.p.y, n.p.z); col.setXYZ(i, n.col.r, n.col.g, n.col.b); siz.setX(i, n.size); });
  memPts.geometry.setDrawRange(0, nodes.length);
  brain.add(memPts);

  if (edgeLines) { brain.remove(edgeLines); edgeLines.geometry.dispose(); }
  const ep = new Float32Array(edges.length * CURVE_SEG * 6), ec = new Float32Array(edges.length * CURVE_SEG * 6);
  edges.forEach((e, i) => {
    const pts = e.curve.getPoints(CURVE_SEG);
    for (let s = 0; s < CURVE_SEG; s++) { ep.set([pts[s].x, pts[s].y, pts[s].z, pts[s + 1].x, pts[s + 1].y, pts[s + 1].z], (i * CURVE_SEG + s) * 6); }
  });
  const eg = new THREE.BufferGeometry();
  eg.setAttribute("position", new THREE.BufferAttribute(ep, 3));
  eg.setAttribute("color", new THREE.BufferAttribute(ec, 3));
  edgeLines = new THREE.LineSegments(eg, new THREE.LineBasicMaterial({ vertexColors: true, transparent: true, opacity: 0.55,
    depthWrite: false, blending: THREE.AdditiveBlending }));
  edgeLines.frustumCulled = false;
  brain.add(edgeLines);
  applyLive(g, true);
  paintEdges();
}

function applyLive(d, initial = false) {
  clock = d.now || Date.now() / 1000;
  Object.assign(active, d.active || {});
  for (const [id, v] of Object.entries(d.active || {})) {
    const n = byId.get(id);
    if (n && v[0] > (seenLit[id] || 0)) { seenLit[id] = v[0]; if (!initial || clock - v[0] < 8) fire(n); }
  }
  for (const ev of d.events || []) {
    since = Math.max(since, ev.ts);
    if (ev.ids.some((i) => !byId.has(i))) reloadSoon();  // new memories appeared
  }
}

function reloadSoon() {
  if (reloadT) return;
  const wait = Math.max(0, 4000 - (Date.now() - graphAt));
  reloadT = setTimeout(() => { reloadT = 0; loadGraph(); }, wait);
}

function fire(n) {  // a lit memory sends sparks down its strongest links
  const links = (adj.get(n.id) || []).slice().sort((x, y) => y.w - x.w).slice(0, 10);
  for (const e of links) {
    if (sparks.length >= MAX_SPARKS) sparks.shift();
    sparks.push({ curve: e.curve, back: e.b === n, t: 0, dur: 0.9 + Math.random() * 0.8, col: n.col });
  }
}

async function poll() {
  clearTimeout(pollT);
  if (visible()) {
    try { applyLive(await call("mind_live", { since })); } catch { /* backend busy: next tick */ }
    if (Date.now() - graphAt > 60000) loadGraph();
  }
  pollT = setTimeout(poll, visible() ? 1500 : 4000);
}

/* ---------------- interaction ---------------- */
const ray = new THREE.Raycaster(), mouse = new THREE.Vector2();
function pick(e) {
  if (!memPts || !nodes.length) return;
  const r = renderer.domElement.getBoundingClientRect();
  mouse.set(((e.clientX - r.left) / r.width) * 2 - 1, -((e.clientY - r.top) / r.height) * 2 + 1);
  ray.params.Points.threshold = 0.035;
  ray.setFromCamera(mouse, camera);
  const hit = ray.intersectObject(memPts).filter((h) => h.index < nodes.length).sort((a, b) => a.distanceToRay - b.distanceToRay)[0];
  hover = hit ? nodes[hit.index] : null;
  if (!hover) { els.tip.style.display = "none"; return; }
  els.tip.replaceChildren(mk("b", { color: colorOf(hover) }, hover.title),
    mk("span", { color: "#8a86a0", marginLeft: "8px" }, `${hover.layer} · ${hover.uses || 0} uses${hover.last ? " · " + hover.last : ""}`));
  Object.assign(els.tip.style, { display: "block", left: `${e.clientX - r.left + 14}px`, top: `${e.clientY - r.top + 10}px` });
}

async function openNote(n) {
  sel = n; fire(n);
  const close = mk("button", { float: "right", background: "none", border: "0", color: "#8a86a0", cursor: "pointer", font: "inherit" }, "✕");
  close.type = "button"; close.title = "Close"; close.onclick = closeNote;
  const text = mk("pre", { whiteSpace: "pre-wrap", font: "12px/1.45 ui-monospace,monospace", color: "#a7a3bd", margin: "8px 0 0" }, "loading…");
  const links = (adj.get(n.id) || []).map((e) => (e.a === n ? e.b : e.a).title).slice(0, 12);
  els.note.replaceChildren(close, mk("b", { color: colorOf(n) }, n.title),
    mk("div", { color: "#8a86a0", fontSize: "11.5px", marginTop: "2px" }, `${LAYER[n.layer]?.label || n.layer} · ${n.uses || 0} uses`),
    mk("div", { color: "#8a86a0", fontSize: "11.5px", marginTop: "4px" }, links.length ? `Linked: ${links.join(", ")}` : "No links yet"), text);
  els.note.style.display = "block";
  try { const r = await call("mind_note", { id: n.id }); if (sel === n) text.textContent = r.text || "(empty)"; }
  catch (e) { text.textContent = e.message; }
}
function closeNote() { sel = null; els.note.style.display = "none"; }

/* ---------------- drawing ---------------- */
function paintEdges() {
  if (!edgeLines) return;
  const c = edgeLines.geometry.attributes.color, tmp = new THREE.Color();
  edges.forEach((e, i) => {
    const glow = Math.max(lit(e.a), lit(e.b), birth(e.a) * 0.8, birth(e.b) * 0.8, sel && (e.a === sel || e.b === sel) ? 0.8 : 0);
    const k = 0.1 + Math.min(0.35, e.w * 0.12) + glow * 0.6;
    for (let s = 0; s < CURVE_SEG; s++) {
      tmp.copy(e.a.col).lerp(e.b.col, (s + 0.5) / CURVE_SEG).multiplyScalar(k);
      for (const v of [0, 1]) c.setXYZ((i * CURVE_SEG + s) * 2 + v, tmp.r, tmp.g, tmp.b);
    }
  });
  c.needsUpdate = true;
}

/* The camera: autospin at rest; flies inside to each new memory (holds FLY_HOLD s there), then eases back home. */
const HOME = new THREE.Vector3(...HOME_LOOK);
function steerCamera(dt, now) {
  if (!fly && flyQueue.length && !drag) {
    const n = byId.get(flyQueue.shift());
    if (n) fly = { n, start: secs(), held: 0 };
  }
  if (fly) {  // hold FLY_HOLD s once arrived (close to it), never longer than FLY_MAX in all
    const there = Math.abs(cam.dist - FLY_DIST) < 0.04 && camLook.distanceTo(fly.n.p) < 0.02;
    if (there && !fly.held) fly.held = secs();
    if ((fly.held && secs() - fly.held > FLY_HOLD) || secs() - fly.start > FLY_MAX) {
      fly = null; if (!flyQueue.length) homing = true;
    }
  }
  const a = 1 - Math.exp(-dt * 1.6);  // smooth approach, frame-rate independent
  const toDist = (d) => { cam.dist = Math.exp(Math.log(cam.dist) + (Math.log(d) - Math.log(cam.dist)) * a); };
  if (fly) {
    const p = fly.n.p, r = p.length();
    if (r > 0.08) {  // sit on its inner side, turned a little: inside the shell, among its links
      const theta = Math.atan2(-p.x, -p.z) + 0.9, phi = Math.min(2.5, Math.max(0.6, Math.acos(Math.max(-1, Math.min(1, -p.y / r)))));
      let d = theta - cam.theta; d = Math.atan2(Math.sin(d), Math.cos(d));  // shortest way round
      cam.theta += d * a; cam.phi += (phi - cam.phi) * a;
    }
    toDist(FLY_DIST);
    camLook.lerp(p, a);
    return;
  }
  camLook.lerp(HOME, a);
  if (homing) {
    toDist(HOME_DIST);
    if (Math.abs(cam.dist - HOME_DIST) < 0.01 && camLook.distanceTo(HOME) < 0.005) homing = false;
  }
  if (spin && !drag && now - lastTouch > 3000) cam.theta += dt * 0.12;
}

let frame = 0;
function draw(now) {
  raf = requestAnimationFrame(draw);
  const dt = Math.min(0.1, (now - lastT) / 1000); lastT = now;
  if (!visible()) return;
  clock += dt; frame++;
  steerCamera(dt, now);
  const sp = Math.sin(cam.phi);
  camera.position.set(camLook.x + cam.dist * sp * Math.sin(cam.theta), camLook.y + cam.dist * Math.cos(cam.phi),
    camLook.z + cam.dist * sp * Math.cos(cam.theta));
  camera.lookAt(camLook);
  // inside the shell: fade it (its points would crowd the view) and move the near clip in
  const c = camera.position, q = Math.hypot(c.x / 0.72, (c.y + 0.05) / 0.62, c.z / 0.88);
  const inside = smooth(Math.min(1, Math.max(0, (1.15 - q) / 0.4)));
  shell.material.opacity = (0.6 + Math.sin(now / 1400) * 0.07) * (1 - 0.96 * inside);  // breathing
  shell.material.size = 0.013 * (1 - 0.75 * inside);  // close-up shell points would show as big squares
  const near = NEAR_OUT + (NEAR_IN - NEAR_OUT) * inside;
  if (Math.abs(camera.near - near) > 0.002) { camera.near = near; camera.updateProjectionMatrix(); }
  for (const l of labels) l.e.style.opacity = String(1 - inside);

  if (memPts) {
    const g = memPts.geometry.attributes.aGlow, sz = memPts.geometry.attributes.aSize;
    nodes.forEach((n, i) => {
      const b = births.has(n.id) ? birth(n) : 0;
      g.setX(i, Math.max(lit(n), b, n === hover || n === sel ? 0.7 : 0));
      if (births.has(n.id)) sz.setX(i, n.size * (1 + BIRTH_BOOST * b));
    });
    g.needsUpdate = true;
    if (births.size) sz.needsUpdate = true;
  }
  if (frame % 8 === 0) paintEdges();

  const pos = sparkPts.geometry.attributes.position, col = sparkPts.geometry.attributes.aColor;
  const siz = sparkPts.geometry.attributes.aSize, glo = sparkPts.geometry.attributes.aGlow, v = new THREE.Vector3();
  sparks = sparks.filter((s) => (s.t += dt / s.dur) < 1);
  sparks.forEach((s, i) => {
    s.curve.getPoint(s.back ? 1 - s.t : s.t, v);
    pos.setXYZ(i, v.x, v.y, v.z); col.setXYZ(i, s.col.r, s.col.g, s.col.b);
    siz.setX(i, 0.03 * Math.sin(Math.PI * s.t) + 0.01); glo.setX(i, 1);
  });
  sparkPts.geometry.setDrawRange(0, sparks.length);
  for (const a of [pos, col, siz, glo]) a.needsUpdate = true;

  const w = root.clientWidth, h = root.clientHeight;
  for (const l of labels) {
    const below = l.k === "procedural" ? -1 : 1;
    v.set(l.L.c[0], l.L.c[1] + below * (l.L.r[1] + 0.08), l.L.c[2]).project(camera);
    const front = v.z < 1;
    Object.assign(l.e.style, { left: `${(v.x + 1) / 2 * w}px`, top: `${(1 - v.y) / 2 * h}px`, display: front ? "block" : "none" });
  }
  for (const [id, t0] of births) {  // new memories: name label until they have shrunk back
    const n = byId.get(id), b = n ? birth(n) : 0;
    let e = birthLabels.get(id);
    if (!n || secs() - t0 >= GROW_FOR) {
      births.delete(id); e?.remove(); birthLabels.delete(id);
      const i = nodes.indexOf(n);
      if (i >= 0 && memPts) { memPts.geometry.attributes.aSize.setX(i, n.size); memPts.geometry.attributes.aSize.needsUpdate = true; }
      continue;
    }
    if (!e) {
      e = mk("div", { position: "absolute", pointerEvents: "none", transform: "translate(-50%,-100%)", whiteSpace: "nowrap",
        padding: "2px 9px", borderRadius: "999px", background: "rgba(7,6,12,.8)", border: `1px solid ${colorOf(n)}`,
        color: "#fff", fontSize: "12px", fontWeight: "600", zIndex: 1 });
      e.append(mk("span", { color: colorOf(n), marginRight: "6px", fontWeight: "400" }, "new"), document.createTextNode(n.title));
      root.append(e); birthLabels.set(id, e);
    }
    v.copy(n.p).project(camera);
    const lift = 14 + 22 * b;
    Object.assign(e.style, { left: `${(v.x + 1) / 2 * w}px`, top: `${(1 - v.y) / 2 * h - lift}px`,
      display: v.z < 1 ? "block" : "none", opacity: String(Math.min(1, 0.25 + b * 1.5)) });
  }
  const fired = Object.keys(active).map((id) => byId.get(id)).filter((n) => n && !births.has(n.id) && lit(n) > 0.05)
    .sort((x, y) => lit(y) + (y.type === "person") * 0.02 - lit(x) - (x.type === "person") * 0.02).slice(0, MAX_LIT_LABELS);
  const showing = new Set(fired.map((n) => n.id));
  for (const [id, e] of litLabels) if (!showing.has(id)) { e.remove(); litLabels.delete(id); }
  for (const n of fired) {
    let e = litLabels.get(n.id);
    if (!e) {
      e = mk("div", { position: "absolute", pointerEvents: "none", transform: "translate(-50%,-100%)", whiteSpace: "nowrap",
        padding: "1px 7px", borderRadius: "999px", background: "rgba(7,6,12,.75)", border: `1px solid ${colorOf(n)}`,
        color: "#e8e6f0", fontSize: "11px", zIndex: 1 });
      e.textContent = n.title;
      root.append(e); litLabels.set(n.id, e);
    }
    v.copy(n.p).project(camera);
    Object.assign(e.style, { left: `${(v.x + 1) / 2 * w}px`, top: `${(1 - v.y) / 2 * h - 12}px`,
      display: v.z < 1 ? "block" : "none", opacity: String(Math.min(1, 0.3 + lit(n))) });
  }
  renderer.render(scene, camera);
}

window.roseBrain = {
  mount(callFn) {
    call = callFn;
    root = document.getElementById("brainStage");
    if (ready || !root) return;
    ready = true;
    build();
    loadGraph().then(poll);
    raf = requestAnimationFrame(draw);
    const spinBtn = document.getElementById("brainSpin");
    if (spinBtn) spinBtn.onclick = () => { spin = !spin; spinBtn.setAttribute("aria-pressed", String(spin)); };
    const resetBtn = document.getElementById("brainReset");
    if (resetBtn) resetBtn.onclick = reset;
  },
  show() { if (ready) { resize(); if (Date.now() - graphAt > 60000) loadGraph(); } },
};
window.dispatchEvent(new Event("rose-brain-ready"));
