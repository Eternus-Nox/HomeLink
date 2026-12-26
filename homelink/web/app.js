"use strict";
// Everything on the page is built from text nodes, never from HTML strings, so data can't turn into code.
const $ = (id) => document.getElementById(id);
const WORDS = { ok: "Working", warning: "Needs a look", error: "Not working", needs_setup: "Needs setup", starting: "Starting", disabled: "Off" };
let info = null, tab = location.hash.slice(1) || "overview", timer = 0, drawing = 0, moving = false, shown = {};

function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else if (k in el && typeof v !== "string") el[k] = v;
    else el.setAttribute(k, v);
  }
  for (const kid of kids.flat(9)) if (kid !== null && kid !== undefined && kid !== false) el.append(kid instanceof Node ? kid : String(kid));
  return el;
}

async function api(path, body) {
  const options = body === undefined ? {} : { method: "POST", body: JSON.stringify(body), headers: { "Content-Type": "application/json", "X-HomeLink-CSRF": info.csrf } };
  let reply, data;
  try { reply = await fetch("api/" + path, options); } catch { throw new Error("HomeLink doesn't answer. It may be restarting."); }
  try { data = await reply.json(); } catch { throw new Error("HomeLink doesn't answer. It may be restarting."); }
  if (!reply.ok) throw new Error(data.error || "Something went wrong");
  return data;
}

// Times arrive in UTC and are shown in your own time zone.
const TIME = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
function say(value) {
  if (value === null || value === undefined) return "—";
  if (typeof value !== "object") return value;
  if (value.dot) return h("span", { class: "mark-" + value.dot }, h("span", { class: "dot " + value.dot, "aria-hidden": "true" }), h("strong", { class: "t-" + value.dot }, value.text));
  const at = new Date(value.time);
  return isNaN(at) ? "—" : h("time", { datetime: value.time, title: value.time }, TIME.format(at));
}

let toastTimer = 0;
function toast(text) {
  // An open pop-up covers the whole page, so the message has to be inside it.
  if ($("dialog").open) {
    const old = $("dialog").querySelector(".said"), line = old || h("p", { class: "said t-error", role: "alert" });
    line.textContent = text; if (!old) $("dialog").append(line);
    return line.scrollIntoView({ block: "nearest" });
  }
  $("toast").textContent = text; $("toast").classList.add("show");
  clearTimeout(toastTimer); toastTimer = setTimeout(() => $("toast").classList.remove("show"), 6000);
}

async function busy(button, work) {
  if (button) button.disabled = true;
  try { return await work(); } catch (err) { toast(err.message); } finally { if (button) button.disabled = false; }
}

// Pop-ups ---------------------------------------------------------------
function popup(title, ...kids) {
  const box = $("dialog");
  box.replaceChildren(h("h2", { id: "dialog-title" }, title), ...kids.flat().filter(Boolean));
  box.setAttribute("aria-labelledby", "dialog-title");
  if (!box.open) box.showModal();
  return box;
}
const close = () => $("dialog").close();
const closeButton = (label = "Close") => h("button", { type: "button", class: "btn", onclick: close }, label);

function show(title, result) {
  if (result.view) return watch(result);
  const simple = !result.stay && !result.table && !result.secret && !result.text && !result.audio && !result.file && !result.qr && (result.message || "").length < 160;
  if (simple) { close(); return toast(result.message || "Done"); }
  const save = result.file && h("button", { type: "button", class: "btn main", onclick: () => {
    const link = h("a", { href: URL.createObjectURL(new Blob([result.file.text], { type: result.file.type || "application/json" })), download: result.file.name });
    link.click(); setTimeout(() => URL.revokeObjectURL(link.href), 5000);
  } }, "Save file");
  popup(title, h("p", { class: "text" }, result.message), result.qr && drawCode(result.qr),
    result.secret && h("code", { class: "secret" }, result.secret), result.link && h("code", { class: "secret" }, result.link),
    result.text && h("pre", { class: "log" }, result.text), result.table && tableBox(result.table),
    result.audio && h("audio", { controls: true, autoplay: true, src: "data:audio/wav;base64," + result.audio }),
    result.hidden && h("details", {}, h("summary", {}, "Show it as text"), h("pre", { class: "log" }, result.hidden)),
    h("div", { class: "btns" }, save, closeButton()));
}

// A QR code: black on white in every theme, with the empty edge that cameras need.
function drawCode(rows) {
  const edge = 4, dot = 6, size = (rows.length + 2 * edge) * dot, box = h("canvas", { class: "code", role: "img", "aria-label": "QR code with the profile" });
  box.width = box.height = size;
  const pen = box.getContext("2d");
  pen.fillStyle = "#fff"; pen.fillRect(0, 0, size, size); pen.fillStyle = "#000";
  rows.forEach((row, y) => [...row].forEach((on, x) => { if (on === "1") pen.fillRect((x + edge) * dot, (y + edge) * dot, dot, dot); }));
  return box;
}

async function watch(result) {
  const video = h("video", { autoplay: true, playsInline: true, controls: true, muted: true });
  const line = h("p", { class: "quiet", role: "status" }, "Connecting…");
  const pc = new RTCPeerConnection({ iceServers: result.ice });
  popup(result.view, video, line, h("div", { class: "btns" }, closeButton()));
  $("dialog").addEventListener("close", () => pc.close(), { once: true });
  pc.addTransceiver("video", { direction: "recvonly" }); pc.addTransceiver("audio", { direction: "recvonly" });
  const stream = new MediaStream(); video.srcObject = stream;
  pc.ontrack = (e) => { stream.addTrack(e.track); };
  pc.onconnectionstatechange = () => { line.textContent = { connected: "Live", failed: "No connection. Away from home this needs a TURN server or a VPN.", disconnected: "The connection was lost" }[pc.connectionState] || "Connecting…"; };
  try {
    await pc.setLocalDescription(await pc.createOffer());
    await new Promise((done) => { if (pc.iceGatheringState === "complete") done(); pc.onicegatheringstatechange = () => pc.iceGatheringState === "complete" && done(); setTimeout(done, 3000); });
    const answer = await api("cameras/webrtc", { stream: result.view, sdp: pc.localDescription.sdp });
    await pc.setRemoteDescription({ type: "answer", sdp: answer.sdp });
  } catch (err) { line.textContent = err.message; }
}

// The bell ----------------------------------------------------------------
function inbox(list) {
  const change = (button, what, id) => busy(button, async () => { inbox((await api("inbox/" + what, id ? { id } : {})).messages); count(); });
  const clear = h("button", { type: "button", class: "btn", onclick: () => change(clear, "clear") }, "Clear all");
  const line = (m) => {
    const off = h("button", { type: "button", class: "off", "aria-label": `Remove: ${m.title}`, onclick: () => change(off, "clear", m.id) }, "×");
    return h("li", {}, h("span", { class: "dot " + ({ open: m.level, solved: "ok" }[m.state] || "news"), "aria-hidden": "true" }),
      h("div", {}, h("p", { class: m.new && "new" }, m.title), m.text && h("p", {}, m.text),
        h("p", { class: "quiet" }, { open: "Since ", solved: "Works again since " }[m.state] || "", say({ time: m.time }), m.count > 1 && ` · happened ${m.count} times`),
        m.tab && m.state !== "solved" && h("div", { class: "btns" }, h("button", { type: "button", class: "btn small", onclick: () => { close(); go(m.tab); } }, "Take a look"))), off);
  };
  popup("Notifications", list.length ? h("ul", { class: "inbox" }, list.map(line)) : h("p", { class: "quiet" }, "Nothing here. HomeLink tells you when something needs your attention."),
    h("div", { class: "btns" }, list.length > 0 && clear, closeButton()));
}
const openInbox = () => busy($("bell"), async () => { inbox((await api("inbox")).messages); await api("inbox/seen", {}); info.unread = 0; count(); });
function count() {
  $("unread").textContent = info.unread > 99 ? "99+" : info.unread; $("unread").hidden = !info.unread;
  $("bell").setAttribute("aria-label", info.unread ? `Notifications, ${info.unread} new` : "Notifications");
}

// Forms -------------------------------------------------------------------
let ids = 0;
function field(f, module) {
  const id = "f" + ++ids, help = f.help && h("small", { id: id + "h" }, f.help), base = { id, name: f.key, "aria-describedby": f.help ? id + "h" : null };
  if (f.type === "bool") return h("div", { class: "field" }, h("label", { class: "switch" }, h("input", { ...base, type: "checkbox", checked: !!f.value }), f.label), help);
  let input;
  if (f.type === "select") input = h("select", base, f.options.map(([v, label]) => h("option", { value: v, selected: v === f.value }, label)));
  else if (f.type === "list") input = h("textarea", { ...base, autocapitalize: "off", spellcheck: "false" }, (f.value || []).join("\n"));
  else if (f.type === "file") input = h("input", { ...base, type: "file", accept: ".json,application/json" });
  else if (f.type === "secret") input = h("input", { ...base, type: "password", autocomplete: "new-password", placeholder: f.saved ? "Saved. Type to replace it." : "" });
  else input = h("input", { ...base, type: { int: "number", time: "time" }[f.type] || "text", value: String(f.value ?? ""), min: f.min === null ? null : String(f.min), max: f.max === null ? null : String(f.max), autocapitalize: "off", spellcheck: "false" });
  if (f.type === "choice") offer(input, f, module, base);
  const forget = f.type === "secret" && f.saved && h("label", { class: "quiet" }, h("input", { type: "checkbox", name: f.key + "__forget" }), " Forget the saved one");
  return h("div", { class: "field" }, h("label", { for: id }, f.label), input, help, forget);
}

// A list that comes from another service, such as the voices of Piper. Until it is there, or if it never comes, you can type.
async function offer(input, f, module, base) {
  input.placeholder = "Loading the list…";
  let list = [];
  try { list = (await api(`modules/${module.id}/choices/${f.key}`)).choices; } catch (err) { console.info("HomeLink:", err.message); }
  input.placeholder = "";
  if (!list.length || !input.isConnected) return;
  const now = input.value, option = (c) => h("option", { value: c.value, selected: c.value === now }, c.label), groups = new Map();
  for (const c of list) groups.set(c.group, [...(groups.get(c.group) || []), c]);
  input.replaceWith(h("select", base, h("option", { value: "", selected: !now }, "The engine's own voice"),
    now && !list.some((c) => c.value === now) && h("option", { value: now, selected: true }, `${now} (not in the list)`),
    [...groups].map(([code, items]) => code ? h("optgroup", { label: language(code) }, items.map(option)) : items.map(option))));
}
function language(code) {
  try { return new Intl.DisplayNames(undefined, { type: "language" }).of(code); } catch { return code; }
}

async function readForm(form, fields) {
  const values = {}, secrets = {};
  for (const f of fields) {
    const el = form.elements[f.key];
    if (f.type === "secret") {
      if (form.elements[f.key + "__forget"]?.checked) secrets[f.key] = ""; else if (el.value) secrets[f.key] = el.value;
    } else if (f.type === "bool") values[f.key] = el.checked;
    else if (f.type === "int") values[f.key] = el.value === "" ? null : Number(el.value);
    else if (f.type === "list") values[f.key] = el.value.split("\n");
    else if (f.type === "file") { if (!el.files[0]) throw new Error("Choose a file"); values[f.key] = await el.files[0].text(); }
    else values[f.key] = el.value;
  }
  return { values, secrets };
}

// Actions --------------------------------------------------------------------
function start(module, action, params, button, ask) {
  const open = action.fields.filter((f) => !(f.key in params));
  if (open.length > 0 && (!action.row || ask)) {
    const form = h("form", { onsubmit: (e) => { e.preventDefault(); busy(go, async () => send(module, action, { ...params, ...(await readForm(form, open)).values }, go)); } }, open.map((f) => field(f, module)));
    const go = h("button", { type: "submit", class: "btn main" }, action.confirm ? "Continue" : action.label);
    form.append(h("div", { class: "btns" }, closeButton("Cancel"), go));
    popup(action.label, action.help && h("p", { class: "quiet" }, action.help), form);
  } else busy(button, () => send(module, action, params, button));
}

async function send(module, action, params, button, confirm) {
  const result = await api(`modules/${module.id}/actions/${action.id}`, { params, confirm });
  if (result.confirm) {
    const yes = h("button", { type: "button", class: "btn main" + (result.danger ? " danger" : ""), onclick: () => busy(yes, () => send(module, action, params, yes, result.confirm)) }, result.label);
    popup(`${result.label}?`, h("p", { class: "text" }, result.summary), h("div", { class: "btns" }, closeButton("Cancel"), yes));
    return;
  }
  show(action.label, result);
  refresh();
}

// Pieces of a module -----------------------------------------------------------
function tableBox(t, module) {
  const acts = module && t.rows.some((r) => r.actions?.length);
  if (!t.rows.length) return h("div", { class: "tablebox" }, h("h3", {}, t.title), h("p", { class: "quiet" }, t.empty));
  return h("div", { class: "tablebox" }, h("h3", {}, t.title), h("div", { class: "scroll", tabindex: "0", role: "region", "aria-label": t.title }, h("table", {},
    h("thead", {}, h("tr", {}, t.columns.map((c) => h("th", { scope: "col" }, c)), acts && h("th", {}, ""))),
    h("tbody", {}, t.rows.map((r) => h("tr", {}, r.cells.map((c, i) => h("td", { "data-label": t.columns[i] }, say(c))),
      acts && h("td", {}, h("div", { class: "rowact" }, (r.actions || []).map((a) => {
        const action = module.actions.find((x) => x.id === a.id);
        const b = h("button", { type: "button", class: "btn small" + (action.danger ? " danger" : ""), "aria-label": `${a.label}: ${r.cells[0]}`, onclick: () => start(module, action, a.params, b, a.ask) }, a.label);
        return b;
      })))))))));
}

function details(module) {
  const d = module.details || {};
  return [d.error && h("p", { class: "t-error" }, d.error),
    d.progress && h("div", { class: "tablebox" }, h("p", {}, d.progress.label, d.progress.stage ? ` (${d.progress.stage})` : ""), h("progress", { max: 100, value: Number(d.progress.progress) || 0 })),
    !!d.facts?.length && h("dl", { class: "facts" }, d.facts.map(([k, v]) => [h("dt", {}, k), h("dd", {}, say(v))])),
    (d.tables || []).map((t) => tableBox(t, module)),
    !!d.notes?.length && h("ul", { class: "notes" }, d.notes.map((n) => h("li", {}, n))),
    !!d.log?.length && h("details", {}, h("summary", {}, "Log"), h("pre", { class: "log", tabindex: "0" }, d.log.join("\n")))];
}

function stateLine(m) {
  return h("p", { class: "state" }, h("span", { class: "dot " + m.state, "aria-hidden": "true" }), h("span", {}, h("strong", { class: "t-" + m.state }, WORDS[m.state] || m.state), m.message && m.state !== "disabled" ? ` · ${m.message}` : ""));
}

function card(m) {
  const result = h("div", {}), state = h("div", { "data-state": m.id }, stateLine(m)), live = h("div", { class: "live", "data-live": m.id }, m.running && h("p", { class: "quiet" }, "Loading…"));
  const test = h("button", { type: "button", class: "btn", onclick: () => busy(test, async () => {
    result.replaceChildren(h("p", { class: "quiet" }, "Testing…"));
    try {
      const { steps } = await api(`modules/${m.id}/test`, {});
      result.replaceChildren(h("ul", { class: "steps" }, steps.map((s) => h("li", {}, h("strong", { class: s.ok === true ? "t-ok" : s.ok === false ? "t-error" : "t-disabled" }, s.ok === true ? "Works" : s.ok === false ? "Problem" : "Can't tell"), h("span", {}, s.name), s.detail && h("span", { class: "detail" }, s.detail)))));
    } catch (err) { result.replaceChildren(); throw err; }
  }) }, "Test");
  const form = m.fields.length > 0 && h("form", { onsubmit: (e) => { e.preventDefault(); busy(save, async () => {
    const { values, secrets } = await readForm(form, m.fields);
    toast((await api(`modules/${m.id}/settings`, { values, secrets })).message);
    await redraw(m.id);
  }); }, oninput: () => { form.dataset.dirty = "1"; } }, m.fields.map((f) => field(f, m)));
  const save = h("button", { type: "submit", class: "btn main" }, "Save");
  if (form) form.append(h("div", { class: "btns" }, save));
  const flip = h("input", { type: "checkbox", role: "switch", checked: m.on, "aria-label": `Turn ${m.name} on or off`, onchange: () => busy(flip, async () => {
    try {
      const dirty = form && form.dataset.dirty ? await readForm(form, m.fields) : { values: {}, secrets: {} };
      await api(`modules/${m.id}/settings`, { ...dirty, enabled: flip.checked });
      await redraw(m.id);
    } catch (err) { flip.checked = !flip.checked; throw err; }
  }) });
  const buttons = m.actions.filter((a) => !a.row).map((a) => {
    const b = h("button", { type: "button", class: "btn" + (a.danger ? " danger" : ""), disabled: a.needs_enabled && (!m.on || m.state === "needs_setup"), "data-needs": a.needs_enabled ? "1" : null, onclick: () => start(m, a, {}, b) }, a.label);
    return b;
  });
  return h("section", { class: "card", "aria-label": m.name, "data-card": m.id },
    h("div", { class: "head" }, h("div", {}, h("h2", {}, m.name), h("p", { class: "quiet" }, m.about)), !m.locked && h("label", { class: "switch" }, flip)),
    state, h("div", { class: "btns" }, test, buttons), result, live,
    form && h("details", { open: m.on && m.state === "needs_setup" || null }, h("summary", {}, "Settings"), form),
    h("details", {}, h("summary", {}, "How to undo this"), h("p", { class: "quiet" }, m.rollback)));
}

// The page ------------------------------------------------------------------------
function worst(list) {
  const on = list.filter((m) => m.on).map((m) => m.state);
  return ["error", "warning", "needs_setup", "starting", "ok"].find((s) => on.includes(s)) || "disabled";
}

// A section is on when anything in it is on. One way to make backups or one AI is enough.
function sections() {
  return info.tabs.filter((t) => t.id !== "overview").map((t) => {
    const parts = info.modules.filter((m) => m.tab === t.id), on = parts.filter((m) => m.on), state = worst(parts), first = on.find((m) => m.state === state);
    const calm = ["ok", "starting"].includes(state);
    return { id: t.id, name: t.name, locked: parts.every((m) => m.locked), on: on.length > 0, state,
      message: !on.length ? "" : on.length === 1 && parts.length === 1 ? first.message : calm && on.length > 1 ? on.map((m) => m.name).join(", ") : first.message.startsWith(first.name) ? first.message : `${first.name}: ${first.message}` };
  });
}

function frame() {
  count();
  const all = sections(), mine = all.filter((s) => !s.locked), bad = all.filter((s) => ["error", "warning", "needs_setup"].includes(s.state)).length;
  $("summary").textContent = `${mine.filter((s) => s.on).length} of ${mine.length} sections on` + (bad ? `, ${bad} need${bad === 1 ? "s" : ""} a look` : "");
  $("where").textContent = info.tabs.find((t) => t.id === tab)?.name || "Overview";
  $("nav").replaceChildren(...info.tabs.map((t) => h("button", { type: "button", "aria-current": t.id === tab ? "page" : null, onclick: () => go(t.id) }, t.name,
    t.id !== "overview" && h("span", { class: "dot " + worst(info.modules.filter((m) => m.tab === t.id)), role: "img", "aria-label": WORDS[worst(info.modules.filter((m) => m.tab === t.id))] }))));
}

function go(id) {
  tab = id; history.replaceState(null, "", "#" + id);
  $("nav").classList.remove("open"); $("menu").setAttribute("aria-expanded", "false");
  draw(); $("main").focus({ preventScroll: true }); scrollTo(0, 0);
}

async function draw() {
  const turn = ++drawing;
  try {
    info = await api("overview");
    if (!info.tabs.some((t) => t.id === tab)) tab = "overview";
    const mine = info.modules.filter((m) => m.tab === tab);
    const full = await Promise.all(mine.map((m) => api("modules/" + m.id)));
    if (turn !== drawing) return;
    frame();
    const title = info.tabs.find((t) => t.id === tab).name;
    if (tab === "overview") {
      const line = (s) => h("li", {}, h("button", { type: "button", onclick: () => go(s.id) },
        h("span", { class: "dot " + s.state, "aria-hidden": "true" }), h("span", { class: "name" }, s.name), h("span", { class: "msg" }, h("span", { class: "t-" + s.state }, WORDS[s.state]), s.message && ` · ${s.message}`), h("span", { class: "arrow", "aria-hidden": "true" }, "›")));
      const all = sections();
      $("main").replaceChildren(h("h1", {}, title), h("ul", { class: "overview" }, all.filter((s) => !s.locked).map(line)),
        h("h2", { class: "quiet" }, "Always on"), h("ul", { class: "overview" }, all.filter((s) => s.locked).map(line)));
    } else {
      $("main").replaceChildren(h("h1", {}, title), ...full.map(card));
      moving = false;
      shown = Object.fromEntries(full.map((m) => [m.id, m]));
      full.forEach((m) => m.running && fill(m));
    }
  } catch (err) {
    if (turn === drawing) $("main").replaceChildren(h("section", { class: "card" }, h("h1", {}, "HomeLink can't be shown"), h("p", {}, err.message), h("div", { class: "btns" }, h("button", { type: "button", class: "btn main", onclick: draw }, "Try again"))));
  }
  clearTimeout(timer); timer = setTimeout(tick, 3000);
}

// The tables come after the card itself, so a service that doesn't answer never holds up the page.
async function fill(m) {
  const turn = drawing;
  let full;
  try { full = { ...m, ...(await api(`modules/${m.id}/details`)) }; } catch (err) { full = { ...m, details: { error: err.message } }; }
  const box = document.querySelector(`[data-live="${m.id}"]`);
  if (turn !== drawing || !box) return;
  if (full.details.progress) moving = true;
  document.querySelector(`[data-state="${m.id}"]`)?.replaceChildren(stateLine(full));
  const focus = box.contains(document.activeElement) ? document.activeElement : null, label = (b) => b.getAttribute("aria-label") || b.textContent;
  if (box.querySelector("details[open]") || (focus && !focus.matches("button"))) return;  // you're reading or scrolling here
  box.replaceChildren(...details(full).flat(9).filter(Boolean));
  if (focus) [...box.querySelectorAll("button")].find((b) => label(b) === label(focus))?.focus({ preventScroll: true });
}

// After a change only this one card is drawn again. Text you typed in another card stays.
async function redraw(id) {
  const turn = drawing;
  info = await api("overview");
  const full = await api("modules/" + id), old = document.querySelector(`[data-card="${id}"]`);
  if (turn !== drawing || !old) return;
  shown[id] = full; frame(); old.replaceWith(card(full));
  if (full.running) fill(full);
  refresh(id);
}

// Quiet updates: only the live parts change, so a half-filled form is never lost.
async function refresh(except) {
  const turn = drawing;
  try {
    info = await api("overview"); if (turn !== drawing) return;
    frame();
    if (tab === "overview") return draw();
    moving = false;
    await Promise.all(info.modules.filter((x) => x.tab === tab && x.id !== except).map(async (m) => {
      const card_ = document.querySelector(`[data-card="${m.id}"]`);
      card_?.querySelectorAll("[data-needs]").forEach((b) => { b.disabled = !m.on || m.state === "needs_setup"; });
      if (shown[m.id]) await fill({ ...shown[m.id], ...m });
    }));
  } catch (err) { console.info("HomeLink:", err.message); }  // the next round tries again
}
async function tick() { if (!document.hidden && !$("dialog").open) await refresh(); clearTimeout(timer); timer = setTimeout(tick, moving ? 2000 : 10000); }

$("menu").addEventListener("click", () => { const open = $("nav").classList.toggle("open"); $("menu").setAttribute("aria-expanded", String(open)); });
$("bell").addEventListener("click", openInbox);
$("dialog").addEventListener("click", (e) => { if (e.target === $("dialog")) close(); });
$("dialog").addEventListener("close", () => $("dialog").replaceChildren());  // keys that were shown don't stay in the page
addEventListener("hashchange", () => { const id = location.hash.slice(1); if (id && id !== tab) go(id); });
draw();
