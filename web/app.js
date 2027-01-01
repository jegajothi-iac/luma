"use strict";
const $ = (id) => document.getElementById(id);
let conversation = null, inGemini = false, usualModel = "", images = [], features = [], recorder = null;

// ---------- small helpers ----------
function make(tag, options = {}, ...children) {
  const node = Object.assign(document.createElement(tag), options);
  node.append(...children);            // strings become text, never HTML
  return node;
}

async function api(path, options = {}) {
  if (options.json) {
    options = { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(options.json) };
  }
  const reply = await fetch(path, options);
  if (reply.status === 401 && path !== "/api/login") showLogin();
  if (!reply.ok) throw new Error((await reply.json().catch(() => ({}))).detail || `Error ${reply.status}`);
  return reply;
}
const get = async (path) => (await api(path)).json();

// ---------- sign in ----------
function showLogin() { $("login").hidden = false; $("app").hidden = true; $("token").focus(); }

$("login").onsubmit = async (event) => {
  event.preventDefault();
  try {
    await api("/api/login", { json: { token: $("token").value } });
    $("token").value = $("login-error").textContent = "";
    start();
  } catch (error) { $("login-error").textContent = error.message; }
};
$("sign-out").onclick = async () => { await api("/api/logout", { method: "POST" }); showLogin(); };

// ---------- conversations ----------
async function listChats() {
  const chats = await get("/api/conversations");
  $("chats").replaceChildren(...chats.map((chat) => make("li", {}, make("button", {
    textContent: chat.title,
    className: `${chat.unread ? "unread" : ""} ${chat.id === conversation ? "current" : ""}`,
    onclick: () => openChat(chat),
  }))));
  return chats;
}

function showChat() { $("panel").hidden = true; $("log").hidden = false; $("app").classList.remove("menu"); }

// Gemini chats are kept apart, so that nothing private gets into one. The server checks this too.
const gemini = () => $("model").value === "gemini";
$("model").onchange = () => { if (conversation && gemini() !== inGemini) $("new-chat").click(); };

async function openChat(chat) {
  conversation = chat.id;
  inGemini = !!chat.public;
  if (gemini() !== inGemini) $("model").value = inGemini ? "gemini" : usualModel;
  showChat();
  const messages = await get(`/api/conversations/${chat.id}`);
  $("log").replaceChildren(...messages.map((m) => bubble(m.role, m.text)));
  $("log").scrollTop = $("log").scrollHeight;
  listChats();
}
$("new-chat").onclick = () => { conversation = null; showChat(); $("log").replaceChildren(); listChats(); $("text").focus(); };
$("menu").onclick = () => $("app").classList.toggle("menu");

const bubble = (role, text) => make("div", { className: `message ${role}`, textContent: text });

function add(node) {
  const log = $("log");
  const atEnd = log.scrollHeight - log.scrollTop - log.clientHeight < 80;
  log.append(node);
  if (atEnd) log.scrollTop = log.scrollHeight;
  return node;
}

// ---------- sending a message and reading the stream ----------
$("composer").onsubmit = async (event) => {
  event.preventDefault();
  const text = $("text").value.trim();
  if (!text || !$("stop").hidden) return;
  showChat();
  add(bubble("user", text));
  const body = { text, conversation_id: conversation, images, provider: $("model").value };
  $("text").value = ""; images = []; $("thumbs").replaceChildren();
  $("stop").hidden = false; $("send").disabled = true;

  let answer = null, spoken = "";
  const handle = (e) => {
    if (e.type === "start") { conversation = e.conversation_id; inGemini = body.provider === "gemini"; listChats(); }
    if (e.type === "text") {
      answer ??= add(bubble("assistant", ""));
      answer.textContent += e.text; spoken += e.text;
      $("log").scrollTop = $("log").scrollHeight;
    }
    if (e.type === "tool") { add(make("div", { className: "step", textContent: `Used ${e.name}` })); answer = null; }
    if (e.type === "approval") showApproval(e);
    if (e.type === "error") add(bubble("error", e.text));
  };
  try {
    const reply = await api("/api/chat", { json: body });
    const reader = reply.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += value;
      const lines = buffer.split("\n");
      buffer = lines.pop();            // the last piece may be half a line
      lines.filter(Boolean).forEach((line) => handle(JSON.parse(line)));
    }
    if ($("aloud").checked && spoken) speechSynthesis.speak(new SpeechSynthesisUtterance(spoken));
  } catch (error) { add(bubble("error", error.message)); }
  $("stop").hidden = true; $("send").disabled = false;
};
$("stop").onclick = () => api(`/api/conversations/${conversation}/stop`, { method: "POST" });
$("text").onkeydown = (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("composer").requestSubmit(); }
};

// ---------- approvals ----------
function showApproval(a) {
  if (document.querySelector(`[data-approval="${a.id}"]`)) return;
  const answer = (value) => async () => {
    try { await api(`/api/approvals/${a.id}`, { json: { answer: value } }); } catch { /* already answered */ }
    card.remove();
  };
  const card = make("div", { className: "approval" },
    make("strong", { textContent: `Allow ${a.tool}?` }),
    make("pre", { textContent: JSON.stringify(JSON.parse(a.args), null, 2) }),
    make("div", { className: "row" },
      make("button", { textContent: "Allow once", onclick: answer("allow") }),
      ...(a.always ? [make("button", { textContent: "Always allow this site", onclick: answer("always") })] : []),
      make("button", { textContent: "Don't allow", onclick: answer("deny") })));
  card.dataset.approval = a.id;
  $("approvals").append(card);
}

// ---------- side panels: every one is a list of {id, title, detail} ----------
const PANELS = {
  rag: ["Documents", "/api/documents"], memory: ["Memory", "/api/memories"],
  jobs: ["Jobs", "/api/jobs"], policy: ["Activity", "/api/audit"],
};

async function openPanel(name) {
  const [title, path] = PANELS[name];
  const items = await get(path);
  $("log").hidden = true; $("panel").hidden = false; $("app").classList.remove("menu");
  const act = (url, method) => async () => {
    try { await api(url, { method }); openPanel(name); } catch (error) { $("panel").prepend(bubble("error", error.message)); }
  };
  $("panel").replaceChildren(make("h2", { textContent: title }));
  if (name === "rag") {
    const status = make("p");
    const picker = make("input", { type: "file", accept: ".pdf,.txt,.md", onchange: async () => {
      const form = new FormData();
      form.append("file", picker.files[0]);
      status.textContent = "Reading the file…";
      try { await api(path, { method: "POST", body: form }); openPanel(name); }
      catch (error) { status.textContent = error.message; }
    } });
    $("panel").append(picker, status);
  }
  if (!items.length) $("panel").append(make("p", { textContent: "Nothing here yet." }));
  $("panel").append(...items.map((item) => make("div", { className: "item" },
    make("div", {}, make("div", { textContent: item.title }), make("small", { textContent: item.detail })),
    make("div", { className: "row" },
      ...(name === "jobs" ? jobButtons(item, act) : []),
      ...(name === "policy" ? [] : [make("button", { textContent: "Delete", onclick: act(`${path}/${item.id}`, "DELETE") })])))));
}

function jobButtons(job, act) {
  const button = (textContent, action) => make("button", { textContent, onclick: act(`/api/jobs/${job.id}/${action}`, "POST") });
  const buttons = [button("Run now", "run")];
  if (job.status === "active") buttons.push(button("Pause", "pause"));
  if (job.status === "paused") buttons.push(button("Resume", "resume"));
  if (job.webhook) buttons.push(make("button", { textContent: "New key", onclick: async () => {
    const { path, key } = await (await api(`/api/jobs/${job.id}/key`, { method: "POST" })).json();
    $("key")?.remove();
    $("panel").querySelector("h2").after(make("pre", { id: "key", textContent:
      `Shown once. Any program that has this key can start the job:\n\ncurl -H "Authorization: Bearer ${key}" -d "what happened" ${location.origin}${path}` }));
  } }));
  return buttons;
}

// ---------- images and voice ----------
$("image").onchange = async () => {
  for (const file of [...$("image").files].slice(0, 4 - images.length)) {
    const url = await new Promise((done) => {
      const reader = new FileReader(); reader.onload = () => done(reader.result); reader.readAsDataURL(file);
    });
    images.push(url);
    $("thumbs").append(make("img", { src: url, alt: file.name }));
  }
  $("image").value = "";
};

$("mic").onclick = async () => {
  if (recorder) { recorder.stop(); return; }
  let stream;
  try { stream = await navigator.mediaDevices.getUserMedia({ audio: true }); }
  catch { add(bubble("error", "The microphone needs your permission, and HTTPS or localhost.")); return; }
  const parts = [];
  recorder = new MediaRecorder(stream);
  recorder.ondataavailable = (e) => parts.push(e.data);
  recorder.onstop = async () => {
    stream.getTracks().forEach((track) => track.stop());
    const form = new FormData();
    form.append("file", new Blob(parts, { type: recorder.mimeType }), "speech");
    recorder = null; $("mic").textContent = "Speak";
    try { $("text").value += (await (await api("/api/transcribe", { method: "POST", body: form })).json()).text; }
    catch (error) { add(bubble("error", error.message)); }
  };
  recorder.start(); $("mic").textContent = "Stop recording";
};

// ---------- checking for background news ----------
let seen = new Set();
async function poll() {
  if ($("app").hidden) return;
  try {
    const cards = features.includes("policy") ? await get("/api/approvals") : [];
    cards.forEach(showApproval);
    const chats = (await listChats()).filter((chat) => chat.unread);
    const news = [...cards.map((card) => ({ key: `card ${card.id}`, title: `Allow ${card.tool}?` })),
      ...chats.map((chat) => ({ key: chat.id, title: chat.title }))];
    for (const item of news) {
      if (seen.has(item.key) || window.Notification?.permission !== "granted") continue;
      new Notification(item.title, { body: "Open Nodestra to read it." });
    }
    seen = new Set(news.map((item) => item.key));
  } catch { /* the server may be restarting; try again next time */ }
}
setInterval(poll, 15000);

async function start() {
  let info;
  try { info = await get("/api/features"); } catch { return; }
  $("login").hidden = true; $("app").hidden = false;
  features = info.features;
  $("model").replaceChildren(...info.models.map((m) => make("option", { value: m.id, textContent: m.label })));
  $("model").value = usualModel = info.default;
  $("mic").hidden = $("aloud-label").hidden = !features.includes("voice");
  $("panel-buttons").replaceChildren(...Object.keys(PANELS).filter((name) => features.includes(name))
    .map((name) => make("button", { textContent: PANELS[name][0], onclick: () => openPanel(name) })));
  if (features.includes("jobs") && window.Notification?.permission === "default") {
    $("app").addEventListener("click", () => Notification.requestPermission(), { once: true });
  }
  poll();
}
start();
