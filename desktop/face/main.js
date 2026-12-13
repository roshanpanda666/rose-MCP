// Rose's desktop face (Electron). Started by `rose face` (rose/face_electron.py), which stays our parent:
// it sends events on our stdin (screen mood, Claude Code/CI state, hotkey, wake word, push-to-talk) and reads
// our commands from stdout (lines starting with "\x1eROSE "). If that pipe closes, we quit.
//
// Two windows:
//   face  transparent, frameless, always on top, never focused. X shape cut to her silhouette (+ speech bubble),
//         so the desktop around her still gets its clicks. Live SVG rig, 60 fps.
//   chat  a frameless rounded chat card that docks beside her: history of the shared thread, markdown, tool
//         cards, approvals in the chat, stop, mic, speak/caveman toggles. Talks to rose-phone (/api/chat ...)
//         through this process, so the app token never reaches a page.
const { app, BrowserWindow, ipcMain, screen, shell, Menu, nativeImage } = require("electron");
const { spawn } = require("child_process");
const path = require("path");
const os = require("os");
const fs = require("fs");
const readline = require("readline");

app.commandLine.appendSwitch("enable-transparent-visuals");


// The app token only ever goes to a loopback backend or over https (never plain http to another host).
function safeBase(url) {
  try {
    const u = new URL(url);
    if (u.protocol === "https:" || (u.protocol === "http:" && ["127.0.0.1", "localhost", "[::1]"].includes(u.hostname))) return url;
  } catch {}
  console.error(`Refusing backend URL ${url}: use http://127.0.0.1 or https`);
  return "http://127.0.0.1:8790";
}
// API paths from the renderer: fixed prefix, no dot segments or encoded tricks that fetch would normalise away.
function safePath(p, prefix) {
  return typeof p === "string" && p.startsWith(prefix) && !/(^|\/)\.\.?(\/|$)|%2e|%2f|%5c|\\/i.test(p);
}
const BASE = safeBase((process.env.ROSE_FACE_URL || "http://127.0.0.1:8790").replace(/\/+$/, ""));
const ENV_FILE = (process.env.ROSE_FACE_ENV || "~/0x/projects/rose-phone-app/backend/.env").replace(/^~/, os.homedir());
const ASSETS = path.join(__dirname, "..", "..", "rose", "assets");
const DESKTOP_APP = path.join(__dirname, "..", "rose-desktop");
const ICON = path.join(__dirname, "..", "renderer", "icon.png");
const MARK = "\x1eROSE ";
const STATE_FILE = (process.env.ROSE_FACE_STATE || "~/rose/companion.json").replace(/^~/, os.homedir());
let FW = 352, FH = 96;                    // face window = the widget card (340x84) + 6 px margin round it                   // face window (Rose + room for her speech bubble above); grows with her size
const CHAT_SIZES = { normal: [400, 600], tall: [460, 800] };

let face = null, chat = null;
let settings = { speak: false, mute: false, caveman: true, wake: false, wake_available: false, wheel: true, wheel_button: true, barge: true, hotkey: "" };
let saved = {};                           // companion.json values the host gave us (positions, chat size)
let convId = null, fresh = false;         // the conversation this chat continues (null = the shared thread)
let turn = null;                          // { ctrl } while Rose answers
// Auto-approve for one chat: the chat's ⚡ button (or "Approve all in this chat" on a waiting card) turns it on
// for the conversation on screen only. Rose's calls that wait for an OK are then approved as soon as the turn
// ends. A new chat, or the chat switching to another conversation, turns it off. Only the user's click sets it.
const AUTO_NEXT = "\u0000next";              // turned on before the new chat has an id: claim the next one
let autoFor = null, autoCall = null;       // the conversation auto-approved; the waiting call to approve
let faceTalking = false;                   // her voice is playing (the face reports it on change only)
let chatSize = "normal";
const lastHost = {};
let look = {};                            // companion.json "look" (dashboard Rose tab): size, animation, colours, voice
let lookKey = "";
let hidden = false;                       // closed to the background: windows away, the host keeps listening

// ---------------- host (rose face) ----------------
function toHost(cmd, extra = {}) {
  try { process.stdout.write(MARK + JSON.stringify({ cmd, ...extra }) + "\n"); } catch { /* host gone */ }
}

function fromHost(msg) {
  const ev = msg.ev;
  if (ev === "quit") { app.exit(0); return; }
  if (ev === "background") { goBackground(); return; }   // closed: hide, keep listening
  if (ev === "show") { comeBack(); return; }             // "Hey Rose", the hotkey or `rose face` again
  if (ev === "summon") { showChat(false); jump(); return; }   // double clap: open the chat, don't listen
  if (ev === "init") {
    saved = msg.state || {};
    Object.assign(settings, { speak: !!msg.speak, mute: !!msg.mute, caveman: !!msg.caveman, wake: !!msg.wake, wake_available: !!msg.wake_available,
      wheel: !!msg.wheel, wheel_button: !!msg.wheel_button, barge: msg.barge !== false, hotkey: msg.hotkey || "" });
    fresh = !!saved.fresh;
    if (saved.chat_size && CHAT_SIZES[saved.chat_size]) chatSize = saved.chat_size;
    if (face && Array.isArray(saved.face_pos)) placeFace(saved.face_pos[0], saved.face_pos[1]);
    broadcast("settings", settings);
    pullCaveman();   // the phone may have changed it while the face was off
    return;
  }
  if (["ctx", "sys", "hue"].includes(ev)) lastHost[ev] = msg;   // replayed to a page that loads later
  if (ev === "ptt") {
    if (msg.state === "listening") hostListening = true;
    if (msg.state === "cancelled") { hostListening = false; if (live) liveSet(false, "Live voice ended."); }  // mic pressed again
  }
  if (ev === "ptt" && msg.open) showChat(false);          // hotkey: open the chat; it shows "Listening…"
  if (ev === "ptt" && msg.state === "listening") jump();
  if (ev === "wake") showChat(false);
  if (ev === "voice_begin") { voiceBegin(msg.id, msg.source); return; }
  if (ev === "voice_pcm") { voiceChunk(msg.id, msg.pcm); return; }
  if (ev === "voice_end") { hostListening = false; voiceEnd(msg.id, !!msg.cancelled, msg.error || ""); return; }
  broadcast("host", msg);
}

if (!process.stdin.isTTY) {
  const rl = readline.createInterface({ input: process.stdin });
  rl.on("line", (line) => { try { fromHost(JSON.parse(line)); } catch { /* not ours */ } });
  rl.on("close", () => app.exit(0));     // `rose face` is gone: so are we
}

function replay(win) { for (const m of Object.values(lastHost)) win.webContents.send("host", m); }

function broadcast(channel, payload) {
  for (const w of [face, chat]) if (w && !w.isDestroyed()) w.webContents.send(channel, payload);
}

// ---------------- rose-phone API ----------------
function token() {
  try {
    for (const line of fs.readFileSync(ENV_FILE, "utf8").split("\n")) {
      if (line.startsWith("APP_TOKEN=")) return line.slice(10).trim().replace(/^["']|["']$/g, "");
    }
  } catch { /* no env file: requests get 401 and the page says so */ }
  return "";
}

async function api(p, opts = {}) {
  if (typeof p !== "string" || !p.startsWith("/api/")) return { ok: false, status: 400, error: "bad path" };
  try {
    const res = await fetch(BASE + p, {
      method: opts.method || "GET",
      headers: { "Content-Type": "application/json", Authorization: "Bearer " + token() },
      body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
      signal: AbortSignal.timeout(opts.timeoutMs || 30000),
    });
    if (opts.binary) {
      if (!res.ok) return { ok: false, status: res.status, error: `HTTP ${res.status}` };
      const type = res.headers.get("content-type") || "application/octet-stream";
      return { ok: true, data: `data:${type};base64,${Buffer.from(await res.arrayBuffer()).toString("base64")}` };
    }
    let data = null;
    try { data = await res.json(); } catch { /* not JSON */ }
    if (res.status === 401) return { ok: false, status: 401, error: "Wrong or missing app token (rose-phone .env APP_TOKEN)." };
    if (!res.ok) return { ok: false, status: res.status, error: (data && (data.detail || data.error)) || `Server error ${res.status}` };
    return { ok: true, data };
  } catch (err) {
    return { ok: false, status: 0, error: `Can't reach Rose at ${BASE} (${err.name === "TimeoutError" ? "timed out" : err.message}). Is rose-phone running?` };
  }
}

/** A chat event from rose-phone: remember the conversation it started, then pass it to both windows. */
function chatEvent(ev) {
  if (ev.type === "start" && ev.conversation_id) {
    convId = ev.conversation_id;
    if (autoFor === AUTO_NEXT) autoFor = convId;
    if (fresh) { fresh = false; toHost("save", { values: { fresh: false } }); }
    sendAuto();
  }
  if (ev.type === "tool_pending" && autoOn() && ev.id != null) { autoCall = String(ev.id); ev = { ...ev, auto: true }; }
  broadcast("chat-ev", ev);
}

const autoOn = () => !!autoFor && autoFor === convId;
function sendAuto() { broadcast("auto", { on: autoOn() || (autoFor === AUTO_NEXT && !convId) }); }
function setAuto(on) {
  autoFor = on ? (convId || AUTO_NEXT) : null;
  if (!on) autoCall = null;
  sendAuto();
  return autoOn() || autoFor === AUTO_NEXT;
}
/** After a turn: approve the call it left waiting, if this chat is auto-approved (a new turn, so after this one). */
function runAutoApprove() {
  const id = autoCall;
  autoCall = null;
  if (id == null || !autoOn()) return;
  setTimeout(() => {
    if (!autoOn()) return;
    streamTurn("/api/approve", { conversation_id: convId, call_id: id, approve: true });
  }, 0);
}

async function httpError(res) {
  let detail = "";
  try { detail = (await res.json()).detail; } catch { /* not JSON */ }
  return res.status === 401 ? "Wrong or missing app token (rose-phone .env APP_TOKEN)."
    : res.status === 409 ? "That conversation is still answering somewhere else (phone?). Try again in a moment."
    : `Rose said ${res.status}${detail ? ": " + detail : ""}`;
}

/** Read an SSE response, one emit(event) per "data:" line. */
async function readSSE(res, emit) {
  const reader = res.body.getReader(), dec = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf("\n")) >= 0) {
      const line = buf.slice(0, i).trim();
      buf = buf.slice(i + 1);
      if (!line.startsWith("data:")) continue;
      let ev;
      try { ev = JSON.parse(line.slice(5)); } catch { continue; /* keep-alive or partial */ }
      emit(ev);
    }
  }
}

// ---------------- caveman mode: ONE switch with the phone (rose-phone keeps it: /api/caveman) ----------------
// Desktop changes (this chat's button, the tray menu, the dashboard's Rose tab, the classic face) go through
// companion.json, and the host posts them. Phone changes arrive here as "caveman" events and are saved to
// companion.json with synced=true, so they are not posted back.
function applyCaveman(on) {
  if (settings.caveman === on) return;
  settings.caveman = on;
  toHost("save", { values: { caveman: on }, synced: true });
  broadcast("settings", settings);
}
async function pullCaveman() {
  const r = await api("/api/caveman", { timeoutMs: 5000 });
  if (!r.ok || !r.data) return;
  if (typeof r.data.on === "boolean") applyCaveman(r.data.on);
  else api("/api/caveman", { method: "POST", body: { on: settings.caveman, client: "desktop" } });  // first to sync
}
async function followEvents() {
  for (;;) {
    try {
      const res = await fetch(BASE + "/api/events", { headers: { Authorization: "Bearer " + token() } });
      if (res.ok) {
        await readSSE(res, (ev) => {
          if (ev.type === "caveman" && ev.client !== "desktop" && typeof ev.on === "boolean") applyCaveman(ev.on);
        });
      }
    } catch { /* rose-phone down: retry */ }
    await new Promise((r) => setTimeout(r, 5000));
    pullCaveman();   // catch up on what the dropped stream missed
  }
}

function turnBusy(b) {
  broadcast("turn", { busy: b });
  toHost("state", { busy: b, talking: faceTalking });
}
let turnIdle = [];   // resolvers waiting for the current turn to end
function endTurn() {
  turn = null;
  for (const r of turnIdle.splice(0)) r();
  runAutoApprove();
}
const whenIdle = () => (turn ? new Promise((r) => turnIdle.push(r)) : Promise.resolve());

/** POST a chat/approve turn and pass every SSE event to both windows. Resolves when the turn ends. */
async function streamTurn(p, body) {
  if (turn) return { ok: false, error: "Rose is still answering." };
  const ctrl = new AbortController();
  turn = { ctrl };
  turnBusy(true);
  let sawDone = false;
  const emit = (ev) => { if (ev.type === "done") sawDone = true; chatEvent(ev); };
  try {
    const res = await fetch(BASE + p, {
      method: "POST", signal: ctrl.signal,
      headers: { "Content-Type": "application/json", Authorization: "Bearer " + token() },
      body: JSON.stringify(body),
    });
    if (!res.ok) emit({ type: "error", message: await httpError(res) });
    else await readSSE(res, emit);
  } catch (err) {
    if (err.name === "AbortError") emit({ type: "stopped" });
    else emit({ type: "error", message: `Can't reach Rose (${err.message}). Is rose-phone running?` });
  } finally {
    if (!sawDone) broadcast("chat-ev", { type: "done" });
    endTurn();
    turnBusy(false);
  }
  return { ok: true };
}

// ---------------- voice turns: what the user says in, Rose's reply out, in one request ----------------
// The host records (push-to-talk, "Hey Rose", talking over her) and streams the 16 kHz PCM here while the
// user is still talking. It goes straight on to rose-phone's /api/voice, which transcribes and answers in the
// same request (SSE): no separate /api/transcribe round trip, and the upload is done when they stop. The
// face's own echo-cancelled mic sends its recording whole. Servers without /api/voice: transcribe, then chat.
// While she is still answering, the words are only transcribed: talking over her drops that reply and sends
// them; push-to-talk puts them in the chat box (as before).
const RATE = 16000;
const GHOST = /^[\s.,!?]*(thank you|thanks for watching|you)?[\s.,!?]*$/i;
const stripWake = (t) => t.trim().replace(/^\W*(hey|hi|okay|ok)\W+(a\s*)?(rose|rosa|rosie)\b\W*/i, "").trim();
let voice = null;   // the recording coming in: { id, source, pcm: Buffer[], ctrl, push, close, res }

function voicePath(source) {
  // caveman: left out, so rose-phone's shared switch decides (the phone's chip and widget use the same one)
  const q = new URLSearchParams({ rate: String(RATE), client: "desktop" });
  if (convId) q.set("conversation_id", convId);
  else if (fresh) q.set("new", "true");
  if (source === "wake") q.set("wake", "true");
  return "/api/voice?" + q;
}

function voiceUpload(v, body, type) {
  v.res = fetch(BASE + voicePath(v.source), {
    method: "POST", signal: v.ctrl.signal, duplex: "half", body,
    headers: { "Content-Type": type, Authorization: "Bearer " + token() },
  });
  v.res.catch(() => { /* read (or dropped) in voiceReply */ });
}

function voiceBegin(id, source) {
  if (voice) voice.ctrl.abort();
  const v = { id, source: String(source || "ptt"), pcm: [], ctrl: new AbortController(), push: null, close: null, res: null };
  voice = v;
  api("/api/voice/warm", { timeoutMs: 5000 });   // the server refreshes its Groq connection while they talk
  if (turn) return;                              // she is still answering: keep the audio, decide at the end
  const stream = new ReadableStream({
    start(c) {
      v.push = (b) => { try { c.enqueue(new Uint8Array(b)); } catch { /* closed */ } };
      v.close = () => { try { c.close(); } catch { /* closed */ } };
    },
  });
  voiceUpload(v, stream, `audio/l16; rate=${RATE}`);
}

function voiceChunk(id, b64) {
  const v = voice;
  if (!v || v.id !== id || typeof b64 !== "string") return;
  const b = Buffer.from(b64, "base64");
  v.pcm.push(b);
  v.push?.(b);
}

function voiceEnd(id, cancelled, error) {
  const v = voice;
  if (!v || v.id !== id) return;
  voice = null;
  v.close?.();
  if (cancelled) { v.ctrl.abort(); return; }
  if (error) { v.ctrl.abort(); heard(v.source, "", { error }); return; }
  if (!v.pcm.length) { v.ctrl.abort(); heard(v.source, ""); return; }
  voiceFinish(v, wavOf(Buffer.concat(v.pcm), RATE)).catch((e) => process.stderr.write(`[voice] ${e.stack || e}\n`));
}

/** The face's own mic heard the user over her: one whole WAV. */
function voiceFromFace(wav) {
  const v = { id: -1, source: "barge", pcm: [], ctrl: new AbortController(), res: null };
  voiceFinish(v, wav).catch((e) => process.stderr.write(`[voice] ${e.stack || e}\n`));
}

async function voiceFinish(v, wav) {
  broadcast("host", { ev: v.source === "barge" ? "barge" : "ptt", state: "transcribing" });
  if (!turn) {
    if (!v.res) voiceUpload(v, wav, "audio/wav");
    if (await voiceReply(v)) return;
  } else {
    v.ctrl.abort();
  }
  // she is still answering, or the server has no /api/voice: transcribe only, then decide
  const r = await transcribe(wav);
  let text = r.text || "";
  if (v.source === "wake") text = stripWake(text);
  if (r.error || !text) { heard(v.source, "", { error: r.error }); return; }
  if (turn && v.source === "barge") { turn.ctrl.abort(); await whenIdle(); }
  if (turn) { heard(v.source, text, { busy: true }); return; }   // the chat puts it in the box
  heard(v.source, text);
  broadcast("user-msg", { text, voice: true });
  streamTurn("/api/chat", { message: text, conversation_id: convId, continue_current: !convId && !fresh,
    client: "desktop" });
}

/** Rose's reply to a voice turn (SSE from /api/voice). False = this server has no /api/voice (use the old way). */
async function voiceReply(v) {
  if (turn) return false;
  turn = { ctrl: v.ctrl };
  let started = false, sawDone = false, said = false;
  const begin = () => { if (!started) { started = true; turnBusy(true); } };
  const emit = (ev) => {
    if (ev.type === "heard") {
      const text = String(ev.text || "").trim();
      said = true;
      heard(v.source, text, { stop: !!ev.stop });
      if (text && !ev.stop) { broadcast("user-msg", { text, voice: true }); begin(); }
      return;
    }
    if (ev.type === "done") { sawDone = true; if (!started) return; }
    begin();
    chatEvent(ev);
  };
  try {
    const res = await v.res;
    if ([404, 405, 415].includes(res.status)) { endTurn(); return false; }
    if (!res.ok) { const msg = await httpError(res); endTurn(); heard(v.source, "", { error: msg }); return true; }
    await readSSE(res, emit);
  } catch (err) {
    if (err.name === "AbortError") { if (started) emit({ type: "stopped" }); else if (!said) heard(v.source, "", { cancelled: true }); }
    else if (started) emit({ type: "error", message: `Can't reach Rose (${err.message}). Is rose-phone running?` });
    else heard(v.source, "", { error: `Can't reach Rose (${err.message}). Is rose-phone running?` });
  } finally {
    if (started && !sawDone) broadcast("chat-ev", { type: "done" });
    if (turn && turn.ctrl === v.ctrl) endTurn();
    if (started) turnBusy(false);
  }
  return true;
}

/** What was heard in a voice turn: both windows update (and the host's barge-in listens again if needed). */
function heard(source, text, { error = "", stop = false, busy = false, cancelled = false } = {}) {
  if (source === "barge") broadcast("host", { ev: "barge", state: text && !error ? "stop" : "resume" });
  if (stop) face?.webContents.send("hush");
  broadcast("host", { ev: "voice_heard", source, text, error, stop, busy, cancelled, live: !!live });
  toHost("voice_done", { source, heard: !!text });
  liveHeard(text, { error, stop, cancelled });
}

// ---------------- live voice: back-and-forth talk, like a call ----------------
// The chat's Live button (or the menu). Each turn is an ordinary voice turn (push-to-talk streamed to
// /api/voice), and once Rose has answered and stopped talking she listens again by herself. Talking over her
// uses the existing barge-in ("Stop talking when I talk"), switched on for the session; so is her voice (mute
// off). Both go back to how they were afterwards. Ends on Live again, the mic button while she listens,
// "bye Rose" / "that's all", or three turns in a row with nothing heard.
let live = null;            // { empty, timer, restore: {mute, barge} }
let hostListening = false;  // the host's push-to-talk is recording
function liveSet(on, note) {
  if (!!live === !!on) return;
  if (on) {
    live = { empty: 0, timer: 0, restore: { mute: settings.mute, barge: settings.barge } };
    if (settings.mute) toggleMute();
    if (!settings.barge) { settings.barge = true; toHost("barge", { on: true }); broadcast("settings", settings); }
    broadcast("live", { on: true });
    showChat(false);
    liveNext(0);
    return;
  }
  const l = live;
  live = null;
  clearTimeout(l.timer);
  if (hostListening) toHost("ptt");   // stop the recording that was waiting for them
  if (l.restore.mute && !settings.mute) toggleMute();
  if (!l.restore.barge && settings.barge) { settings.barge = false; toHost("barge", { on: false }); broadcast("settings", settings); }
  broadcast("live", { on: false, note: note || "" });
}
/** Listen again once she has finished: no turn, not talking, no recording, for 1 s in a row. */
function liveNext(settle = 1000) {
  if (!live) return;
  clearTimeout(live.timer);
  let idleSince = 0;
  const check = () => {
    if (!live) return;
    const idle = !turn && !faceTalking && !voice && !hostListening;
    const now = Date.now();
    if (!idle) idleSince = 0;
    else if (!idleSince) idleSince = now;
    if (idle && now - idleSince >= settle) { toHost("ptt"); return; }
    live.timer = setTimeout(check, 150);
  };
  check();
}
function liveHeard(text, { error, stop, cancelled }) {
  if (!live || cancelled) return;
  if (stop) { liveSet(false, "Live voice ended."); return; }
  if (error || !text) {
    if (++live.empty >= 3) { liveSet(false, error || "Live voice ended: I didn't hear anything."); return; }
  } else live.empty = 0;
  liveNext();
}

async function transcribe(wav) {
  try {
    const res = await fetch(BASE + "/api/transcribe", {
      method: "POST", body: wav, signal: AbortSignal.timeout(60000),
      headers: { "Content-Type": "audio/wav", Authorization: "Bearer " + token() },
    });
    if (!res.ok) return { error: res.status === 401 ? await httpError(res) : "Couldn't reach Whisper for that one." };
    const text = String((await res.json()).text || "").trim();
    return { text: GHOST.test(text) ? "" : text };
  } catch {
    return { error: "Couldn't reach Whisper for that one. Is rose-phone running?" };
  }
}

function wavOf(pcm, rate) {
  const h = Buffer.alloc(44);
  h.write("RIFF", 0); h.writeUInt32LE(36 + pcm.length, 4); h.write("WAVEfmt ", 8); h.writeUInt32LE(16, 16);
  h.writeUInt16LE(1, 20); h.writeUInt16LE(1, 22); h.writeUInt32LE(rate, 24); h.writeUInt32LE(rate * 2, 28);
  h.writeUInt16LE(2, 32); h.writeUInt16LE(16, 34); h.write("data", 36); h.writeUInt32LE(pcm.length, 40);
  return Buffer.concat([h, pcm]);
}

// ---------------- face window ----------------
function workAreaAt(x, y) { return screen.getDisplayNearestPoint({ x: Math.round(x), y: Math.round(y) }).workArea; }

function placeFace(x, y) {
  if (!face) return;
  const wa = workAreaAt(x + FW / 2, y + FH / 2);
  x = Math.min(Math.max(wa.x - 6, Math.round(x)), wa.x + wa.width - FW + 6);
  y = Math.min(Math.max(wa.y - 6, Math.round(y)), wa.y + wa.height - FH + 6);
  face.setPosition(x, y);
  if (chat && chat.isVisible()) dockChat();
}

function createFace() {
  const wa = screen.getPrimaryDisplay().workArea;
  face = new BrowserWindow({
    x: wa.x + wa.width - FW - 10, y: wa.y + wa.height - FH, width: FW, height: FH,
    transparent: true, frame: false, resizable: false, hasShadow: false, alwaysOnTop: true, skipTaskbar: true,
    focusable: false, show: false, title: "Rose", backgroundColor: "#00000000",
    webPreferences: { preload: path.join(__dirname, "preload.js"), contextIsolation: true, nodeIntegration: false,
      sandbox: true, autoplayPolicy: "no-user-gesture-required", backgroundThrottling: false },
  });
  face.setShape([{ x: 0, y: 0, width: 1, height: 1 }]);   // nothing clickable until her outline is known
  face.setAlwaysOnTop(true, "screen-saver");
  face.setVisibleOnAllWorkspaces(true);
  face.loadFile(path.join(__dirname, "face.html"));
  face.webContents.on("will-navigate", (e) => e.preventDefault());
  face.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  face.webContents.on("console-message", (e) => {
    if (e.level === "warning" || e.level === "error") process.stderr.write(`[face] ${e.level}: ${e.message}\n`);
  });
  face.on("close", (e) => { e.preventDefault(); closedByUser(); });   // closing her = background, not quit
  face.webContents.on("did-finish-load", () => {
    if (Array.isArray(saved.face_pos)) placeFace(saved.face_pos[0], saved.face_pos[1]);
    lookKey = ""; readState();
    face.showInactive();
    face.webContents.send("settings", settings);
    replay(face);
  });
  // her eyes follow the pointer anywhere on the desktop
  setInterval(() => {
    if (!face || face.isDestroyed() || !face.isVisible()) return;
    const p = screen.getCursorScreenPoint(), b = face.getBounds();
    face.webContents.send("cursor", { x: p.x - b.x, y: p.y - b.y });
  }, 33);
  // frameless always-on-top windows can drop behind newly raised apps
  setInterval(() => { if (face && !face.isDestroyed()) face.moveTop(); }, 4000);
}

function jump() { face?.webContents.send("jump"); }

// ---------------- chat window ----------------
function createChat() {
  const [w, h] = CHAT_SIZES[chatSize];
  chat = new BrowserWindow({
    width: w, height: h, transparent: true, frame: false, resizable: false, hasShadow: false, alwaysOnTop: true,
    skipTaskbar: true, show: false, title: "Rose", backgroundColor: "#00000000", icon: fs.existsSync(ICON) ? ICON : undefined,
    // hidden to the background, the chat stays a live window: Chromium must not throttle its timers, or a
    // turn that lands while she is away (a wake word, the phone) would trickle in.
    webPreferences: { preload: path.join(__dirname, "preload.js"), contextIsolation: true, nodeIntegration: false,
      sandbox: true, backgroundThrottling: false },
  });
  chat.loadFile(path.join(__dirname, "chat.html"));
  chat.webContents.on("will-navigate", (e) => e.preventDefault());
  chat.webContents.setWindowOpenHandler(({ url }) => { if (/^https?:\/\//.test(url)) shell.openExternal(url); return { action: "deny" }; });
  chat.webContents.on("console-message", (e) => {
    if (e.level === "warning" || e.level === "error") process.stderr.write(`[chat] ${e.level}: ${e.message}\n`);
  });
  chat.webContents.on("did-finish-load", () => { chat.webContents.send("settings", settings); replay(chat); });
  chat.on("close", (e) => { e.preventDefault(); chat.hide(); });   // the chat card only hides
  chat.on("show", () => broadcast("chat-visible", true));
  chat.on("hide", () => broadcast("chat-visible", false));
  chat.on("blur", () => chat.webContents.send("blur"));
}

/** Beside Rose: left of her if it fits, else right; bottoms lined up; always inside the work area. */
function dockChat() {
  if (!chat || !face) return;
  const f = face.getBounds(), c = chat.getBounds();
  const wa = workAreaAt(f.x + f.width / 2, f.y + f.height / 2);
  // the chat sits above the card, right edges lined up; below it when there's no room above
  let x = f.x + f.width - 6 - c.width;
  x = Math.min(Math.max(wa.x + 4, x), wa.x + wa.width - c.width - 4);
  let y = f.y - c.height + 2;
  if (y < wa.y + 4) y = f.y + f.height - 2;
  y = Math.min(Math.max(wa.y + 4, y), wa.y + wa.height - c.height - 4);
  chat.setPosition(Math.round(x), Math.round(y));
}

function showChat(focus = true) {
  if (!chat) return;
  comeBack();                      // chatting with her brings her back if she was closed away
  if (!chat.isVisible()) dockChat();
  chat.show();
  if (focus) chat.focus();
  chat.webContents.send("focus-input");
}

function toggleChat() {
  if (!chat) return;
  if (chat.isVisible() && chat.isFocused()) chat.hide();
  else showChat(true);
}

// ---------------- background mode ----------------
// Closing Rose puts her away, it never quits: both windows hide and the host (`rose face`) keeps the wake
// word and the hotkey running, so "Hey Rose", push-to-talk or `rose face` bring her straight back.
function goBackground() {
  hidden = true;
  if (chat && !chat.isDestroyed()) chat.hide();
  if (face && !face.isDestroyed()) face.hide();
}

function comeBack() {
  if (!hidden) return;
  hidden = false;
  toHost("show");                  // the host brings the menu wheel back with her
  if (face && !face.isDestroyed()) { face.showInactive(); face.moveTop(); }
}

/** The window was closed (WM close, Ctrl+W): tell the host, then hide. */
function closedByUser() {
  toHost("hide");
  goBackground();
}

// ---------------- live settings: companion.json (the dashboard's Rose tab writes it) ----------------
const VIEW_DIMS = { face: [96, 138], bust: [108, 156], full: [110, 256] };
const dims = () => VIEW_DIMS[look.view] || VIEW_DIMS.bust;
function faceSize() { return { w: 352, h: 96 }; }   // the card has one size (her look only colours the avatar)

function readState() {
  let st;
  try { st = JSON.parse(fs.readFileSync(STATE_FILE, "utf8")); } catch { return; }
  const changed = ["speak", "caveman"].filter((k) => k in st && !!st[k] !== settings[k]);
  for (const k of changed) settings[k] = !!st[k];
  if (changed.length) broadcast("settings", settings);
  const next = st.look || {};
  const key = JSON.stringify(next);
  if (key === lookKey) return;
  lookKey = key; look = next;
  if (!face || face.isDestroyed()) return;
  const { w, h } = faceSize(Number(look.size) || 1);
  if (w !== FW || h !== FH) {   // keep her feet where they were: anchor bottom-centre
    const b = face.getBounds();
    const x = Math.round(b.x + b.width / 2 - w / 2), y = b.y + b.height - h;
    FW = w; FH = h;
    face.setResizable(true); face.setBounds({ x, y, width: w, height: h }); face.setResizable(false);
  }
  face.webContents.send("look", { look, win: { w: FW, h: FH } });
  if (chat?.isVisible()) dockChat();
}
fs.watchFile(STATE_FILE, { interval: 500 }, readState);

// ---------------- IPC: face ----------------
ipcMain.handle("face:assets", () => ({
  avatar: fs.readFileSync(path.join(ASSETS, "rose_avatar.svg"), "utf8"),
  props: fs.readFileSync(path.join(ASSETS, "rose_props.svg"), "utf8"),
  body: fs.existsSync(path.join(ASSETS, "rose_body.svg")) ? fs.readFileSync(path.join(ASSETS, "rose_body.svg"), "utf8") : "",
}));

ipcMain.on("face:shape", (_e, rects) => {
  if (!face || !Array.isArray(rects) || !rects.length) return;
  face.setShape(rects.slice(0, 200).map((r) => ({
    x: Math.max(0, Math.round(r.x)), y: Math.max(0, Math.round(r.y)),
    width: Math.max(1, Math.round(r.width)), height: Math.max(1, Math.round(r.height)),
  })));
});

let drag = null;
ipcMain.on("face:drag", (_e, phase, sx, sy) => {
  if (!face) return;
  if (phase === "start") { const b = face.getBounds(); drag = { dx: sx - b.x, dy: sy - b.y }; return; }
  if (!drag) return;
  if (phase === "move") { face.setPosition(Math.round(sx - drag.dx), Math.round(sy - drag.dy)); if (chat?.isVisible()) dockChat(); }
  if (phase === "end") {
    const b = face.getBounds();
    placeFace(b.x, b.y);
    const nb = face.getBounds();
    toHost("save", { values: { face_pos: [nb.x, nb.y] } });
    drag = null;
  }
});

ipcMain.on("face:click", () => toggleChat());
ipcMain.on("face:state", (_e, s) => {
  faceTalking = !!(s && s.talking);
  toHost("state", { busy: !!turn, talking: faceTalking });
});
// the face's own mic (echo-cancelled) heard the user talking over her: the host transcribes it
ipcMain.on("face:ears", (_e, m) => {
  if (!m || typeof m !== "object") return;
  if (m.phase === "open") toHost("ears", { on: true });
  else if (m.phase === "error") toHost("ears", { on: false, error: String(m.error || "").slice(0, 300) });
  else if (m.phase === "start") toHost("barge_start");
  else if (m.phase === "audio" && m.wav instanceof Uint8Array) voiceFromFace(Buffer.from(m.wav));
});
function popupMenu(win) {
  const set = (k, v, cmd) => {
    settings[k] = v;
    if (cmd) toHost(cmd, { on: v }); else toHost("save", { values: { [k]: v } });
    broadcast("settings", settings);
  };
  const menu = Menu.buildFromTemplate([
    { label: "Chat with Rose", click: () => showChat(true) },
    { label: "Talk to Rose" + (settings.hotkey ? `   (${settings.hotkey})` : ""), click: () => toHost("ptt") },
    { label: "Live voice (talk back and forth)", type: "checkbox", checked: !!live, click: (i) => liveSet(i.checked) },
    { type: "separator" },
    { label: "Send clipboard file to phone", click: () => toHost("send_files", { source: "clipboard" }) },
    { label: "Send latest download to phone", click: () => toHost("send_files", { source: "download" }) },
    { type: "separator" },
    { label: "Mute Rose (no voice at all)", type: "checkbox", checked: settings.mute, click: () => toggleMute() },
    { label: "Mic on (hands-free listening)", type: "checkbox", checked: settings.wake || settings.barge, click: () => toggleMic() },
    { label: "Speak replies", type: "checkbox", checked: settings.speak, click: (i) => set("speak", i.checked) },
    { label: "Caveman mode (short replies)", type: "checkbox", checked: settings.caveman, click: (i) => set("caveman", i.checked) },
    { label: 'Listen for "Hey Rose" (offline)', type: "checkbox", checked: settings.wake, enabled: settings.wake_available,
      click: (i) => set("wake", i.checked, "wake") },
    { label: "Stop talking when I talk", type: "checkbox", checked: settings.barge, click: (i) => set("barge", i.checked, "barge") },
    { label: "Menu wheel", type: "checkbox", checked: settings.wheel, click: (i) => set("wheel", i.checked, "wheel") },
    { label: "Wheel button (Super+C opens the wheel)", type: "checkbox", checked: settings.wheel_button,
      click: (i) => set("wheel_button", i.checked, "wheel_button") },
    { label: "New conversation", click: () => newChat() },
    { type: "separator" },
    { label: "Open ROSE Desktop", enabled: fs.existsSync(DESKTOP_APP), click: () => spawn(DESKTOP_APP, [], { detached: true, stdio: "ignore" }).unref() },
    { label: "Use classic face", click: () => toHost("classic") },
    { label: "Restart Rose", click: () => toHost("restart") },
    { label: "Hide Rose (keeps listening)", click: () => closedByUser() },
    { label: "Quit Rose (stops listening)", click: () => { toHost("quit"); setTimeout(() => app.exit(0), 2500); } },
  ]);
  menu.popup({ window: win });
}
ipcMain.on("face:menu", () => popupMenu(face));

// The buttons beside her (close: see face:toggle). Mute: no voice at all (voice turns too). Mic: her hands-free ears, i.e. "Hey Rose"
// (when the offline model is there) and talking over her; off = she only listens when you press talk.
function toggleMute() {
  settings.mute = !settings.mute;
  toHost("save", { values: { mute: settings.mute } });
  broadcast("settings", settings);
}
function toggleMic() {
  const on = !(settings.wake || settings.barge);
  settings.barge = on;
  toHost("barge", { on });
  if (settings.wake_available || !on) { settings.wake = on && settings.wake_available; toHost("wake", { on: settings.wake }); }
  broadcast("settings", settings);
}
ipcMain.on("face:toggle", (_e, what) => {
  if (what === "mute") toggleMute();
  else if (what === "mic") toggleMic();
  else if (what === "close") closedByUser();   // same as "Hide Rose": windows away, still listening
});

ipcMain.handle("face:tts", async (_e, text) => {
  if (typeof text !== "string" || !text.trim()) return { ok: false };
  const body = { text: text.slice(0, 1000), rate: look.rate || 1 };
  if (look.voice) body.voice = look.voice;
  return api("/api/tts", { method: "POST", body, binary: true, timeoutMs: 60000 });
});

// ---------------- IPC: chat ----------------
function newChat() {
  convId = null; fresh = true;
  autoFor = null; autoCall = null;
  sendAuto();
  toHost("save", { values: { fresh: true, conversation_id: null } });
  broadcast("new-chat");
  showChat(true);
}

const MEDIA_NAME = /^[\w-]{16,40}\.(?:jpg|png|webp|gif)$/;
ipcMain.handle("chat:send", (_e, text, voice, images) => {
  text = String(text || "").trim().slice(0, 8000);
  const names = (Array.isArray(images) ? images : []).filter((n) => typeof n === "string" && MEDIA_NAME.test(n)).slice(0, 4);
  if (!text && !names.length) return { ok: false };
  if (turn) return { ok: false, error: "Rose is still answering. Stop her first, or wait a moment." };
  broadcast("user-msg", { text, voice: !!voice, images: names.map((n) => "/api/media/" + n) });
  const body = { message: text, images: names, conversation_id: convId, continue_current: !convId && !fresh, client: "desktop" };
  return streamTurn("/api/chat", body);
});

ipcMain.handle("chat:approve", (_e, callId, approve) => {
  if (!convId) return { ok: false, error: "No conversation." };
  return streamTurn("/api/approve", { conversation_id: convId, call_id: String(callId), approve: !!approve });
});

ipcMain.handle("chat:stop", () => { turn?.ctrl.abort(); return true; });
ipcMain.handle("chat:auto", (_e, on) => setAuto(!!on));
ipcMain.handle("chat:auto-state", () => autoOn() || (autoFor === AUTO_NEXT && !convId));

/** The conversation this chat shows: ours, else the shared thread (whatever the phone used last). */
ipcMain.handle("chat:history", async () => {
  if (fresh) return { ok: true, data: { id: null, items: [] } };
  let id = convId;
  if (!id) {
    const t = await api("/api/rose/thread");
    if (!t.ok) return t;
    id = t.data && t.data.id;
  }
  if (!id) return { ok: true, data: { id: null, items: [] } };
  const c = await api(`/api/conversations/${encodeURIComponent(id)}`);
  if (c.ok && convId !== id) { convId = id; sendAuto(); }
  return c;
});

/** Camera button: a photo (JPEG bytes, shrunk in the chat window) for the next message. */
ipcMain.handle("phone:unlock", async (_e, pin) => {  // the PIN box: straight to rose-phone, never logged
  if (typeof pin !== "string" || !pin || pin.length > 32) return { ok: false, message: "Type the phone PIN." };
  try {
    const res = await fetch(BASE + "/api/phone/unlock", {
      method: "POST", body: JSON.stringify({ pin }),
      headers: { "Content-Type": "application/json", Authorization: "Bearer " + token() },
      signal: AbortSignal.timeout(30000),
    });
    const data = await res.json().catch(() => ({}));
    return { ok: res.ok && !!data.ok, message: data.message || data.detail || `Server error ${res.status}` };
  } catch (err) {
    return { ok: false, message: "Couldn't reach the Rose server." };
  }
});
ipcMain.handle("chat:image", async (_e, bytes) => {
  if (!(bytes instanceof Uint8Array) || !bytes.length || bytes.length > 8 * 1024 * 1024) return { ok: false, error: "Photo too big (max 8 MB)." };
  try {
    const res = await fetch(BASE + "/api/chat/image", {
      method: "POST", body: Buffer.from(bytes),
      headers: { "Content-Type": "image/jpeg", Authorization: "Bearer " + token() },
      signal: AbortSignal.timeout(30000),
    });
    let data = null;
    try { data = await res.json(); } catch { /* not JSON */ }
    if (!res.ok) return { ok: false, error: (data && (data.detail || data.error)) || `Server error ${res.status}` };
    return { ok: true, data };
  } catch (err) {
    return { ok: false, error: `Can't reach Rose at ${BASE} (${err.message}).` };
  }
});
ipcMain.handle("chat:media", (_e, p) => (safePath(p, "/api/media/") ? api(p, { binary: true }) : { ok: false }));
ipcMain.handle("chat:theme", () => api("/api/rose/theme"));
ipcMain.handle("chat:new", () => { newChat(); return true; });
ipcMain.handle("chat:hide", () => { chat?.hide(); return true; });
ipcMain.handle("chat:ptt", () => { toHost("ptt"); return true; });
ipcMain.handle("chat:live", (_e, on) => { liveSet(on === undefined ? !live : !!on); return !!live; });
ipcMain.handle("chat:speak", (_e, text) => { face?.webContents.send("speak", String(text || "")); return true; });
ipcMain.handle("chat:hush", () => { face?.webContents.send("hush"); return true; });
// {local: true}: a ROSE approval link, opened on ROSE's own laptop server instead of the public (ngrok) address.
function roseLocalBase() {
  try {
    const m = fs.readFileSync(path.join(os.homedir(), ".config/rose/config.toml"), "utf8").match(/^\s*http_port\s*=\s*(\d+)/m);
    return `http://127.0.0.1:${m ? m[1] : 8765}`;
  } catch { return "http://127.0.0.1:8765"; }
}
ipcMain.handle("chat:open", (_e, url, opts) => {
  if (typeof url !== "string" || !/^https?:\/\//.test(url)) return false;
  if (opts && opts.local) {
    const u = new URL(url);
    if (u.pathname !== "/rose/approve") return false;
    url = roseLocalBase() + u.pathname + u.search;
  }
  shell.openExternal(url);
  return true;
});
ipcMain.handle("chat:typing", (_e, on) => { face?.webContents.send("typing", !!on); return true; });
ipcMain.handle("chat:set", (_e, key, value) => {
  if (!["speak", "caveman"].includes(key)) return false;
  settings[key] = !!value;
  toHost("save", { values: { [key]: !!value } });
  broadcast("settings", settings);
  return true;
});
ipcMain.handle("chat:size", () => {
  chatSize = chatSize === "normal" ? "tall" : "normal";
  const [w, h] = CHAT_SIZES[chatSize];
  chat.setResizable(true); chat.setSize(w, h); chat.setResizable(false);
  dockChat();
  toHost("save", { values: { chat_size: chatSize } });
  return chatSize;
});
ipcMain.handle("chat:menu", () => { popupMenu(chat); return true; });
ipcMain.handle("chat:files", (_e, source) => { toHost("send_files", { source: source === "clipboard" ? "clipboard" : "download" }); return true; });

// ---------------- app ----------------
if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on("second-instance", () => { comeBack(); showChat(true); });
  app.whenReady().then(() => {
  // Pages here are local files, but deny every permission they do not need (defence in depth).
  const { session } = require("electron");
  const ALLOWED_PERMS = ["media", "clipboard-sanitized-write"];
  session.defaultSession.setPermissionRequestHandler((_wc, perm, cb) => cb(ALLOWED_PERMS.includes(perm)));
  session.defaultSession.setPermissionCheckHandler((_wc, perm) => ALLOWED_PERMS.includes(perm));
    if (fs.existsSync(ICON)) app.dock?.setIcon?.(nativeImage.createFromPath(ICON));
    createFace();
    createChat();
    followEvents();
    for (const ev of ["display-added", "display-removed", "display-metrics-changed"]) {
      screen.on(ev, () => { const b = face.getBounds(); placeFace(b.x, b.y); });
    }
  });
  for (const sig of ["SIGTERM", "SIGINT", "SIGHUP"]) process.on(sig, () => app.exit(0));
  app.on("window-all-closed", () => { /* closing her windows never quits: she waits in the background */ });
}
