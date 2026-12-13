// Rose's chat card: the shared conversation (phone + laptop), streamed replies with markdown, tool cards with
// details/screenshots, approvals right in the chat, stop, push-to-talk, speak and caveman toggles.
"use strict";

const $ = (id) => document.getElementById(id);
const log = $("log"), input = $("input"), sendBtn = $("sendBtn"), micBtn = $("micBtn"), statusEl = $("status"), ava = $("ava");
const SHOW_LAST = 80;
const SUGGEST = ["What's on my screen?", "Give me my standup", "What did I work on today?", "Play some music", "Open the rose project"];

let busy = false, settings = {}, cur = null, tools = new Map(), lastSent = "", lastSig = "", ctxStatus = "", toolNow = "";
let photos = []; // camera button: {name|null, url, busy} waiting to be sent (refreshSend reads it)
let pttState = null, autoApprove = false;

const hhmm = () => new Date().toTimeString().slice(0, 5);
const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };

// ---------------- theme (shared with the phone app and ROSE Desktop) ----------------
async function applyTheme() {
  const r = await window.rose.theme();
  if (!r || !r.ok || !r.data) return;
  const d = r.data;
  try { if (d.tod) localStorage.setItem("rose.todThemes", JSON.stringify(d.tod)); } catch { /* fine */ }
  window.roseApplyTheme(d.theme || "dark", d.hue == null ? "" : d.hue);
}

// ---------------- scrolling ----------------
const nearBottom = () => log.scrollHeight - log.scrollTop - log.clientHeight < 80;
function stick(force = false) { if (force || nearBottom()) { log.scrollTop = log.scrollHeight; } updateJump(); }
function updateJump() { $("jumpBtn").hidden = nearBottom(); }
log.addEventListener("scroll", updateJump);
$("jumpBtn").addEventListener("click", () => stick(true));

// ---------------- building blocks ----------------
function emptyState() {
  const box = el("div", "empty");
  box.append(el("div", "big", "Hii! 👋"), el("div", "sub", "Ask me anything, or tell me what to do on the laptop or your phone."));
  const chips = el("div", "chips");
  for (const s of SUGGEST) { const c = el("button", "chip", s); c.addEventListener("click", () => send(s)); chips.append(c); }
  box.append(chips);
  log.replaceChildren(box);
}
function clearEmpty() { log.querySelector(".empty")?.remove(); }

function copyText(text, btn) {
  navigator.clipboard.writeText(text).then(() => { if (btn) { const t = btn.textContent; btn.textContent = "Copied"; setTimeout(() => { btn.textContent = t; }, 1200); } });
}

function addUser(text, opts = {}) {
  clearEmpty();
  const m = el("div", "msg user"), b = el("div", "bub", text), meta = el("div", "meta");
  if (opts.images && opts.images.length) {
    const box = el("div", "u-imgs");
    m.append(box);
    for (const src of opts.images.slice(0, 4)) {
      window.rose.media(src).then((r) => {
        if (!r || !r.ok) return;
        const im = el("img"); im.src = r.data; im.alt = "photo you sent";
        im.addEventListener("click", () => view(r.data));
        box.append(im); stick();
      });
    }
  }
  if (!text) b.hidden = true;
  if (opts.voice) meta.append(el("span", "voice-tag", "🎙️"));
  if (opts.time) meta.append(el("span", "", opts.time));
  m.append(b, meta); log.append(m); stick(true);
  return m;
}

function addRose(text = "", opts = {}) {
  clearEmpty();
  const m = el("div", "msg rose" + (opts.err ? " err" : "")), b = el("div", "bub"), meta = el("div", "meta");
  m._text = text;
  b.innerHTML = window.renderMarkdown(text);
  if (opts.time) meta.append(el("span", "", opts.time));
  if (!opts.err) {
    const cp = el("button", "act", "Copy"); cp.addEventListener("click", () => copyText(m._text, cp));
    const sp = el("button", "act", "Speak"); sp.addEventListener("click", () => window.rose.speak(m._text));
    meta.append(cp, sp);
  }
  m.append(b, meta); log.append(m); stick();
  return m;
}

function addNote(text, cls = "") { clearEmpty(); const n = el("div", "note " + cls, text); log.append(n); stick(); return n; }

function typingEl() { const m = el("div", "msg rose"), b = el("div", "bub typing"); b.innerHTML = "<i></i><i></i><i></i>"; m.append(b); return m; }

function shortArgs(args) {
  try { const o = JSON.parse(args || "{}"); return Object.entries(o).filter(([k]) => k !== "confirm").map(([k, v]) => `${k}: ${typeof v === "string" ? v : JSON.stringify(v)}`).join(" · "); }
  catch { return String(args || ""); }
}

function toolCard(t) {
  clearEmpty();
  const card = el("div", "tool run"), row = el("div", "tool-row");
  const ic = el("span", "t-ic"), name = el("span", "t-name", t.name), sum = el("span", "t-sum", shortArgs(t.args)), ms = el("span", "t-ms");
  const detail = el("pre", "t-detail", t.args ? `${t.name}(${t.args})` : t.name);
  row.append(ic, name, sum, ms);
  row.addEventListener("click", () => { card.classList.toggle("open"); });
  card.append(row, detail);
  card._p = { ic, sum, ms, detail };
  log.append(card); stick();
  return card;
}

function finishTool(card, ev) {
  const p = card._p;
  card.classList.remove("run");
  const ok = ev.ok !== false;
  card.classList.add(ok ? "ok" : "bad");
  p.ic.textContent = ok ? "✓" : "✕";
  if (ev.summary) p.sum.textContent = ev.summary;
  if (ev.ms != null) p.ms.textContent = ev.ms >= 1000 ? (ev.ms / 1000).toFixed(1) + " s" : ev.ms + " ms";
  if (ev.detail) p.detail.textContent = ev.detail;
  if (ev.images && ev.images.length) {
    const imgs = el("div", "t-imgs");
    card.append(imgs);
    for (const src of ev.images.slice(0, 3)) {
      window.rose.media(src).then((r) => {
        if (!r || !r.ok) return;
        const im = el("img"); im.src = r.data; im.alt = "tool image";
        im.addEventListener("click", () => view(r.data));
        imgs.append(im); stick();
      });
    }
  }
  if (ev.approval_url) {
    // Approvals are made on the phone (fingerprint; ROSE pushed it there). The public link opens ngrok's warning
    // page in a desktop browser (blank under Brave Shields), so the laptop button opens ROSE's own local page,
    // whose "Phone dead or lost?" passphrase fallback works on the laptop.
    const box = el("div", "t-approve"), note = el("span", "t-approve-note", "📱 Approve on your phone (fingerprint).");
    const b = el("button", "btn ghost", "No phone? Approve on laptop ↗");
    b.addEventListener("click", () => window.rose.open(ev.approval_url, { local: true }));
    box.append(note, b); card.append(box);
    card.classList.add("pending");
  }
  stick();
}

// The phone is locked: a private PIN box. The PIN goes to rose-phone /api/phone/unlock (typed on the phone over
// ADB, never stored), not into the chat; Rose never sees it. After it unlocks, Rose carries on.
function pinCard(card) {
  const box = el("form", "t-approve pin-box"), input = el("input", "pin-input");
  Object.assign(input, { type: "password", inputMode: "numeric", autocomplete: "off", maxLength: 32, placeholder: "Phone PIN" });
  const b = el("button", "btn primary", "Unlock"), msg = el("span", "t-approve-note", "Never saved; Rose doesn't see it.");
  b.type = "submit";
  box.append(input, b, msg);
  card.append(box);
  setTimeout(() => input.focus(), 50);
  box.addEventListener("submit", async (e) => {
    e.preventDefault();
    const pin = input.value;
    if (!pin) return;
    b.disabled = true; msg.textContent = "Unlocking…";
    const r = await window.rose.unlockPhone(pin);
    input.value = "";
    b.disabled = false;
    if (!r || !r.ok) { msg.textContent = (r && r.message) || "Couldn't unlock."; return; }
    box.remove();
    addNote("📱 " + (r.message || "Phone unlocked."));
    for (let i = 0; i < 100 && busy; i++) await new Promise((res) => setTimeout(res, 300));
    send("The phone is unlocked now, carry on.");
  });
}

function pendingCard(ev) {
  clearEmpty();
  const card = el("div", "tool pending"), row = el("div", "tool-row");
  row.append(el("span", "t-ic", ev.auto ? "⚡" : "?"), el("span", "t-name", ev.name),
             el("span", "t-sum", ev.auto ? "auto-approved" : "waiting for your OK"));
  card.append(row, el("div", "pend-why", ev.reason || "Rose wants to run this."));
  if (ev.args) card.append(el("pre", "pend-args", shortArgs(ev.args) || ev.args));
  if (ev.auto) { log.append(card); stick(true); return; }  // the main process approves it when the turn ends
  const btns = el("div", "pend-btns"), yes = el("button", "btn primary", "Approve"), no = el("button", "btn ghost", "Deny");
  const all = el("button", "btn auto", "⚡ Auto-approve this chat");
  all.title = "Approve this, and everything Rose asks for in this chat, until you turn it off or start a new chat";
  const decide = async (ok) => {
    yes.disabled = no.disabled = all.disabled = true;
    card.querySelector(".t-sum").textContent = ok ? "approved" : "denied";
    const r = await window.rose.approve(ev.id, ok);
    if (r && r.ok === false && r.error) addRose(r.error, { err: true });
  };
  yes.addEventListener("click", () => decide(true)); no.addEventListener("click", () => decide(false));
  all.addEventListener("click", async () => { await window.rose.setAuto(true); decide(true); });
  btns.append(yes, all, no); card.append(btns);
  log.append(card); stick(true);
}

function showAuto(on) {
  const was = autoApprove;
  autoApprove = !!on;
  $("autoBtn").setAttribute("aria-pressed", String(autoApprove));
  $("autoBtn").title = autoApprove ? "Auto-approve ON for this chat: click to turn off"
    : "Auto-approve off: Rose asks before risky actions. Click to approve everything in this chat";
  $("autoBar").hidden = !autoApprove;
  if (was !== autoApprove && log.querySelector(".msg, .tool")) addNote(autoApprove ? "Auto-approve on for this chat." : "Auto-approve off.", "sep");
}
window.rose.onAuto(({ on }) => showAuto(on));
$("autoBtn").addEventListener("click", () => window.rose.setAuto(!autoApprove));
$("autoOff").addEventListener("click", () => window.rose.setAuto(false));

function view(src) {
  const v = el("div", "viewer"), im = el("img"); im.src = src; v.append(im);
  v.addEventListener("click", () => v.remove());
  document.body.append(v);
}

log.addEventListener("click", (e) => {
  const a = e.target.closest("a");
  if (a) { e.preventDefault(); window.rose.open(a.href); return; }
  const cb = e.target.closest(".cb-copy");
  if (cb) copyText(cb.closest(".codeblock").querySelector("code").textContent, cb);
});

// ---------------- history (the shared thread) ----------------
async function loadHistory(force = false) {
  if (busy) return;
  const r = await window.rose.history();
  if (!r || !r.ok) {
    ava.classList.add("off");
    if (force) { emptyState(); addNote(r?.error || "Can't reach Rose."); }
    return;
  }
  ava.classList.remove("off");
  const d = r.data || {}, items = d.items || [];
  const sig = (d.id || "") + ":" + items.length;
  if (!force && sig === lastSig) return;
  lastSig = sig;
  if (!items.length) { emptyState(); return; }
  log.replaceChildren();
  tools.clear();
  const shown = items.slice(-SHOW_LAST);
  if (items.length > shown.length) addNote(`${items.length - shown.length} earlier messages`, "sep");
  for (const it of shown) {
    if (it.type === "user") addUser(it.text, { images: it.images });
    else if (it.type === "assistant") addRose(it.text);
    else if (it.type === "tool") { const c = toolCard({ name: it.name, args: it.args }); finishTool(c, { ...it, approval_url: it.ok == null ? it.approval_url : null }); }
  }
  if (d.pending_call) {
    const pc = d.pending_call;
    pendingCard({ id: pc.id, name: pc.name, args: pc.args, reason: "Still waiting for your OK.", auto: autoApprove });
    if (autoApprove) window.rose.approve(pc.id, true);
  }
  stick(true);
}

// ---------------- a turn ----------------
function setBusy(b) {
  busy = b;
  ava.classList.toggle("busy", b);
  sendBtn.classList.toggle("stop", b);
  sendBtn.title = b ? "Stop" : "Send (Enter)";
  refreshSend();
  updateStatus();
}
function refreshSend() { sendBtn.disabled = !busy && !input.value.trim() && !photos.some((p) => p.name); }

function updateStatus() {
  let s = ctxStatus || "here with you";
  if (pttState === "listening") s = "listening…";
  else if (pttState === "transcribing") s = "transcribing…";
  else if (busy) s = toolNow ? `using ${toolNow}…` : "thinking…";
  statusEl.textContent = s;
}

function ensureRose() {
  if (cur.typing) { cur.typing.remove(); cur.typing = null; }
  if (!cur.msg) { cur.msg = addRose("", { time: hhmm() }); cur.text = ""; cur.msg.querySelector(".bub").classList.add("cursor"); }
  return cur.msg;
}
let renderQueued = false;
function renderCur() {
  if (renderQueued) return;
  renderQueued = true;
  requestAnimationFrame(() => {
    renderQueued = false;
    if (!cur || !cur.msg) return;
    cur.msg._text = cur.text;
    cur.msg.querySelector(".bub").innerHTML = window.renderMarkdown(cur.text);
    cur.msg.querySelector(".bub").classList.add("cursor");
    stick();
  });
}
function closeText() {
  if (cur && cur.msg) {
    // Render now: a reply that arrives in one piece right before the turn ends would otherwise be dropped,
    // because the queued animation frame finds cur.msg already cleared and leaves the bubble empty.
    const bub = cur.msg.querySelector(".bub");
    cur.msg._text = cur.text;
    bub.innerHTML = window.renderMarkdown(cur.text);
    bub.classList.remove("cursor");
    cur.msg = null;
    stick();
  }
}

window.rose.onUserMsg(({ text, voice, images }) => { addUser(text, { voice, images, time: hhmm() }); });
window.rose.onTurn(({ busy: b }) => {
  if (b) {
    cur = { msg: null, text: "", typing: typingEl() };
    clearEmpty(); log.append(cur.typing); stick(true);
  } else if (cur) {
    if (cur.typing) cur.typing.remove();
    closeText();
    cur = null; toolNow = "";
    setTimeout(async () => { const r = await window.rose.history(); if (r && r.ok && r.data) lastSig = (r.data.id || "") + ":" + (r.data.items || []).length; }, 400);
  }
  setBusy(b);
});
window.rose.onChatEv((ev) => {
  if (!cur) cur = { msg: null, text: "", typing: null };
  switch (ev.type) {
    case "text": ensureRose(); cur.text += ev.delta || ""; renderCur(); break;
    case "tool_call": {
      if (cur.typing) { cur.typing.remove(); cur.typing = null; }
      closeText();
      toolNow = ev.name; updateStatus();
      tools.set(ev.id, toolCard(ev));
      break;
    }
    case "tool_result": {
      const c = tools.get(ev.id) || toolCard(ev);
      finishTool(c, ev);
      if (ev.ok && ev.ui && ev.ui.action === "phone_pin") pinCard(c);
      toolNow = ""; updateStatus();
      break;
    }
    case "tool_pending": closeText(); pendingCard(ev); break;
    case "status": if (ev.message) addNote(ev.message); break;
    case "error": if (cur.typing) { cur.typing.remove(); cur.typing = null; } closeText(); addRose(ev.message || "Something went wrong.", { err: true }); break;
    case "stopped": closeText(); addNote("Stopped."); break;
    default: break;
  }
});

// ---------------- photos (camera button, paste, drop) ----------------
// Shrunk here (max 1600 px JPEG), uploaded at once through main (which holds the token); sent by name.
const MAX_PHOTOS = 4;
const attachStrip = document.getElementById("attachStrip");
const photoInput = document.getElementById("photoInput");
async function shrinkPhoto(file, maxSide = 1600) {
  const bmp = await createImageBitmap(file);
  const k = Math.min(1, maxSide / Math.max(bmp.width, bmp.height));
  const c = document.createElement("canvas");
  c.width = Math.round(bmp.width * k); c.height = Math.round(bmp.height * k);
  c.getContext("2d").drawImage(bmp, 0, 0, c.width, c.height);
  return await new Promise((ok, bad) => c.toBlob((b) => (b ? ok(b) : bad(new Error("Couldn't read that image."))), "image/jpeg", 0.85));
}
function drawPhotos() {
  attachStrip.replaceChildren();
  attachStrip.hidden = !photos.length;
  for (const p of photos) {
    const t = el("div", "a-thumb" + (p.busy ? " busy" : "")), im = el("img"), x = el("button", "a-x", "✕");
    im.src = p.url; im.alt = "photo to send"; x.title = "Remove";
    x.addEventListener("click", () => { photos = photos.filter((o) => o !== p); URL.revokeObjectURL(p.url); drawPhotos(); });
    t.append(im, x); attachStrip.append(t);
  }
  refreshSend();
}
async function addPhotos(files) {
  const list = [...files].filter((f) => f.type.startsWith("image/"));
  if (photos.length + list.length > MAX_PHOTOS) addNote(`Up to ${MAX_PHOTOS} photos per message.`);
  for (const f of list.slice(0, MAX_PHOTOS - photos.length)) {
    let blob;
    try { blob = await shrinkPhoto(f); } catch (e) { addRose(e.message, { err: true }); continue; }
    const p = { name: null, url: URL.createObjectURL(blob), busy: true };
    photos.push(p); drawPhotos();
    const r = await window.rose.uploadImage(new Uint8Array(await blob.arrayBuffer()));
    if (r && r.ok && r.data && r.data.name) p.name = r.data.name;
    else { photos = photos.filter((o) => o !== p); addRose("Photo upload failed: " + ((r && r.error) || "unknown error"), { err: true }); }
    p.busy = false; drawPhotos();
  }
}
document.getElementById("camBtn").addEventListener("click", () => {
  if (photos.length >= MAX_PHOTOS) addNote(`Up to ${MAX_PHOTOS} photos per message.`); else photoInput.click();
});
photoInput.addEventListener("change", () => { const f = [...photoInput.files]; photoInput.value = ""; if (f.length) addPhotos(f); });
input.addEventListener("paste", (e) => {
  const files = [...(e.clipboardData?.files || [])].filter((f) => f.type.startsWith("image/"));
  if (files.length) { e.preventDefault(); addPhotos(files); }
});
document.addEventListener("dragover", (e) => { if ([...(e.dataTransfer?.types || [])].includes("Files")) e.preventDefault(); });
document.addEventListener("drop", (e) => {
  const files = [...(e.dataTransfer?.files || [])].filter((f) => f.type.startsWith("image/"));
  if (files.length) { e.preventDefault(); addPhotos(files); }
});

// ---------------- sending ----------------
async function send(text, voice = false) {
  text = String(text ?? input.value).trim();
  if (photos.some((p) => p.busy)) { addNote("The photo is still uploading…"); return; }
  const names = photos.filter((p) => p.name).map((p) => p.name);
  if ((!text && !names.length) || busy) return;
  if (text) lastSent = text;
  if (text === input.value.trim()) { input.value = ""; autosize(); }
  photos.forEach((p) => URL.revokeObjectURL(p.url));
  photos = []; drawPhotos();
  refreshSend();
  window.rose.typing(false);
  const r = await window.rose.send(text, voice, names);
  if (r && r.ok === false && r.error) addRose(r.error, { err: true });
}

sendBtn.addEventListener("click", () => { if (busy) window.rose.stop(); else send(); });
function autosize() { input.style.height = "auto"; input.style.height = Math.min(132, input.scrollHeight) + "px"; }
let typingTimer = 0;
input.addEventListener("input", () => {
  autosize(); refreshSend();
  window.rose.typing(!!input.value.trim());
  clearTimeout(typingTimer); typingTimer = setTimeout(() => window.rose.typing(false), 4000);
});
input.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); send(); }
  else if (e.key === "ArrowUp" && !input.value && lastSent) { e.preventDefault(); input.value = lastSent; autosize(); refreshSend(); }
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") { if (document.querySelector(".viewer")) document.querySelector(".viewer").remove(); else window.rose.hide(); }
  else if (e.ctrlKey && e.key.toLowerCase() === "n") { e.preventDefault(); window.rose.newChat(); }
  else if (e.ctrlKey && e.key.toLowerCase() === "l") { e.preventDefault(); input.focus(); }
});

// ---------------- header buttons ----------------
$("closeBtn").addEventListener("click", () => window.rose.hide());
$("newBtn").addEventListener("click", () => window.rose.newChat());
$("sizeBtn").addEventListener("click", () => window.rose.size());
$("moreBtn").addEventListener("click", () => window.rose.chatMenu());
$("speakBtn").addEventListener("click", () => {
  const on = $("speakBtn").getAttribute("aria-pressed") !== "true";
  window.rose.set("speak", on);
  if (!on) window.rose.hush();
});
$("caveBtn").addEventListener("click", () => window.rose.set("caveman", $("caveBtn").getAttribute("aria-pressed") !== "true"));
micBtn.addEventListener("click", () => window.rose.ptt());
// Live voice (main.js liveSet): she listens again after every answer until you end it.
let liveOn = false;
$("liveBtn").addEventListener("click", () => window.rose.live(!liveOn));
window.rose.onLive(({ on, note }) => {
  liveOn = !!on;
  $("liveBtn").setAttribute("aria-pressed", String(liveOn));
  $("liveBtn").classList.toggle("on", liveOn);
  $("liveBtn").title = liveOn ? "Live voice on: tap to end" : "Live voice: talk back and forth (talk over her to interrupt)";
  if (on) addNote("Live voice on: just talk. Talk over me to interrupt; say \"bye Rose\" or tap the waveform to end.");
  else if (note) addNote(note);
});
$("pttCancel").addEventListener("click", () => window.rose.ptt());

window.rose.onSettings((s) => {
  settings = s;
  $("speakBtn").setAttribute("aria-pressed", String(!!s.speak));
  $("caveBtn").setAttribute("aria-pressed", String(!!s.caveman));
  $("caveBtn").title = s.caveman ? "Caveman mode on: short replies" : "Caveman mode off: full replies";
  micBtn.title = "Talk" + (s.hotkey ? ` (${s.hotkey})` : "");
});
window.rose.onNewChat(() => { lastSig = ""; tools.clear(); emptyState(); addNote("New conversation", "sep"); input.focus(); });
window.rose.onFocusInput(() => { setTimeout(() => input.focus(), 30); loadHistory(); applyTheme(); });

// ---------------- from `rose face`: mood line, push-to-talk, wake word, notices ----------------
function ptt(state, text) {
  pttState = state;
  const box = $("ptt");
  box.hidden = !state;
  box.classList.toggle("busy", state === "transcribing");
  micBtn.classList.toggle("on", state === "listening");
  if (text) $("pttText").textContent = text;
  updateStatus();
}
window.rose.onHost((msg) => {
  switch (msg.ev) {
    case "ctx": ctxStatus = msg.status || ""; updateStatus(); break;
    case "ptt":
      if (msg.state === "listening") ptt("listening", liveOn ? "Live · listening… (pause to send)" : "Listening… " + (msg.hint ? `(${msg.hint})` : ""));
      else if (msg.state === "transcribing") ptt("transcribing", "Got it, transcribing…");
      else if (msg.state === "cancelled") ptt(null);
      else if (msg.state === "text") {
        ptt(null);
        if (msg.text) {
          if (busy) { input.value = msg.text; autosize(); refreshSend(); addNote("Still on the last one: your words are in the box. Press Enter when I'm done."); }
          else send(msg.text, true);
        } else addNote(msg.text === "" ? "I didn't catch anything. Try again?" : "Couldn't reach Whisper for that one. Is rose-phone running?");
      }
      break;
    case "wake": ptt("listening", "Hey! I'm listening…"); break;
    case "barge":  // the user talked over her
      if (msg.state === "paused") ptt("listening", "Listening… (I paused)");
      else if (msg.state === "transcribing") ptt("transcribing", "Got it, transcribing…");
      else if (msg.state === "resume") ptt(null);
      break;
    case "voice_heard":  // a voice turn (push-to-talk, "Hey Rose", talking over her): what Whisper heard
      ptt(null);
      if (msg.cancelled) break;
      if (msg.error) { if (msg.source !== "barge") addNote(msg.error); break; }
      if (msg.stop) { if (!msg.live) addNote("Okay, I'll stop."); break; }
      if (!msg.text) {
        if (msg.live) break;  // live voice just listens again
        if (msg.source === "ptt") addNote("I didn't catch anything. Try again?");
        else if (msg.source === "wake") addNote("Yes? I didn't catch that. Say \"Hey Rose\" again.");
        break;
      }
      if (msg.busy) { input.value = msg.text; autosize(); refreshSend(); addNote("Still on the last one: your words are in the box. Press Enter when I'm done."); }
      break;
    case "voice_cmd":
      ptt(null);
      if (msg.text) send(msg.text, true);
      else addNote(msg.text === "" ? "Yes? I didn't catch that. Say \"Hey Rose\" again." : "Couldn't reach Whisper for that one.");
      break;
    case "notice": addNote(msg.text); break;
    default: break;
  }
});

// her face in the header: the avatar SVG cropped to her head
async function headerAvatar() {
  try {
    const { avatar } = await window.rose.assets();
    const svgText = avatar.replace(/viewBox="[^"]*"/, 'viewBox="112 60 196 196"').replace(/<g id="mouth-(talk1|talk2|talk3|o|hmm|wavy|grin|small)"/g, '<g style="display:none" id="mouth-$1"')
      .replace(/<g id="(closed|happy)-(L|R)"/g, '<g style="display:none" id="$1-$2"');
    const img = $("avaImg");
    img.src = URL.createObjectURL(new Blob([svgText], { type: "image/svg+xml" }));
    img.onload = () => { img.hidden = false; ava.classList.add("has-img"); };
  } catch { /* the "R" stays */ }
}

// ---------------- start ----------------
headerAvatar();
emptyState();
applyTheme();
loadHistory(true);
window.rose.autoState().then((on) => showAuto(on));
setInterval(() => { if (document.visibilityState === "visible") loadHistory(); }, 15000);  // the phone may have added to the thread
setInterval(applyTheme, 60000);
