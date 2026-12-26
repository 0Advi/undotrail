// The dashboard. No framework and no build step: this file is what runs.
// Text from actions only ever gets in through text nodes, never as HTML.

const $ = id => document.getElementById(id);
const SVG = "http://www.w3.org/2000/svg";
const token = location.hash.length > 20 && !location.hash.startsWith("#/") ? location.hash.slice(1) : sessionStorage.token || "";
if (token && !location.hash.startsWith("#/")) { sessionStorage.token = token; history.replaceState(null, "", "#/"); }

/** h("p", {class: "dim"}, "text", node): an element. Attributes that are functions are listeners. */
function h(tag, attrs, ...children) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (typeof v === "function") e.addEventListener(k, v); else e.setAttribute(k, v === true ? "" : v);
  }
  e.append(...children.flat().filter(c => c != null && c !== false));
  return e;
}
function use(id, cls) {
  const s = document.createElementNS(SVG, "svg"), u = document.createElementNS(SVG, "use");
  s.setAttribute("class", cls); s.setAttribute("aria-hidden", "true"); u.setAttribute("href", `#${id}`); s.append(u);
  return s;
}
const icon = name => use(`i-${name}`, "icon");

async function api(path, body) {
  const r = await fetch(path, body === undefined ? { headers: { "X-Token": token } }
    : { method: "POST", headers: { "X-Token": token, "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(data.error || r.statusText), { status: r.status });
  return data;
}

// -- state ----------------------------------------------------------------------------------------------------

const actions = new Map();          // id -> action, as last heard
let sessions = [], about = null, seq = 0, tools = null;
let route = { page: "actions" }, selected = null, detail = null, preview = null, undoing = null;
let armed = null;                   // a decision that waits for Enter: approve, deny, undo
let answer = null, failure = null, reason = "", asJson = false, settledAt = 0;
let filter = "", offline = false, held = new Set();

const needsYou = a => (a.state === "waiting" && !a.expired) || a.state === "unknown";
const STATE = {
  waiting: a => a.expired ? "Too old to approve" : "Waiting for you",
  approved: () => "Approved, not run yet", denied: () => "Denied", failed: () => "No effect", undone: () => "Undone",
  sending: a => a.tries > 1 ? `Sending, try ${a.tries}` : "Sending", unknown: () => "Unclear",
  done: a => a.undone_by && !["done", "failed", "denied"].includes(a.undone_by.state) ? "Done, undo is " + { unknown: "unclear", waiting: "waiting", approved: "waiting", sending: "running" }[a.undone_by.state] : "Done",
};
const say = text => { $("say").textContent = ""; setTimeout(() => { $("say").textContent = text; }, 50); };

// -- words ----------------------------------------------------------------------------------------------------

const clock = (t, ms) => new Date(t * 1000).toLocaleTimeString("en-GB") + (ms ? "." + String(Math.floor(t * 1000) % 1000).padStart(3, "0") : "");
function day(t) {
  const d = new Date(t * 1000), days = Math.round((new Date().setHours(0, 0, 0, 0) - new Date(d).setHours(0, 0, 0, 0)) / 864e5);
  return days === 0 ? "Today" : days === 1 ? "Yesterday" : d.toLocaleDateString(undefined, { weekday: "short", day: "numeric", month: "short", year: days > 300 ? "numeric" : undefined });
}
const span = s => `${day(s.first)}, ${clock(s.first).slice(0, 5)}` + (clock(s.first).slice(0, 5) === clock(s.last).slice(0, 5) ? "" : ` to ${clock(s.last).slice(0, 5)}`);
function ago(t) { const m = Math.max(0, Math.round((Date.now() / 1000 - t) / 60)); return m < 1 ? "just now" : m < 60 ? `${m} min` : m < 1440 ? `${Math.floor(m / 60)} h` : `${Math.floor(m / 1440)} d`; }
function lasting(s) { const n = (x, u) => `${x} ${u}${x === 1 ? "" : "s"}`; return s >= 172800 && s % 86400 === 0 ? n(s / 86400, "day") : s >= 3600 ? n(Math.round(s / 3600), "hour") : s >= 60 ? n(Math.round(s / 60), "minute") : n(s, "second"); }
const count = (n, one, many) => `${n} ${n === 1 ? one : many || one + "s"}`;

/** Text as it is, with characters that can't be seen or that turn the direction shown as codes. */
const UNSEEN = /[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff\ud800-\udfff]/u;
function text(s) {
  const out = document.createElement("bdi"); let plain = "";
  for (const c of String(s)) {
    if (!UNSEEN.test(c)) { plain += c; continue; }
    if (plain) out.append(plain); plain = "";
    out.append(h("span", { class: "uni" }, "U+" + c.codePointAt(0).toString(16).toUpperCase().padStart(4, "0")));
  }
  if (plain) out.append(plain);
  out.translate = false;
  return out;
}
const flat = v => typeof v === "string" ? v : JSON.stringify(v);
const looksLikeText = v => typeof v === "string" && /\s/.test(v);

// -- the trail ------------------------------------------------------------------------------------------------

/** For each row, which lines run through it. Rows are given newest first, as they are shown. */
function lines(rows) {
  const middle = r => !r.undoes && ["done", "sending", "unknown", "undone"].includes(r.state);
  const touches = rows.map(r => middle(r) || (!r.undoes && ["waiting", "approved"].includes(r.state)));
  const top = touches.indexOf(true), end = touches.lastIndexOf(true), out = rows.map(() => ({}));
  const at = new Map(rows.map((r, i) => [r.id, i]));
  rows.forEach((r, i) => {
    const o = out[i], gap = r.state === "unknown" && !r.undoes ? " gap" : "";
    if (i > top && i <= end) o.up = "t up" + gap;
    if (i >= top && i < end) o.down = "t down" + gap;
    if (!r.undoes && ["waiting", "approved"].includes(r.state)) o.stub = true;
  });
  rows.forEach((r, i) => {                         // the way back: from each undo down to what it reversed
    const j = r.undoes && r.state === "done" ? at.get(r.undoes) : undefined;
    if (j === undefined || j <= i) return;
    out[i].bdown = true; out[j].bup = true; out[j].in = true;
    for (let k = i + 1; k < j; k++) out[k].bup = out[k].bdown = true;
  });
  return out;
}
function markOf(a) {
  const asks = needsYou(a) ? " asks" : "";
  const id = a.state === "done" ? (a.undoes || a.undo?.possible || ["undo", "not_reached"].includes(a.plan) || a.undone_by ? "m-done" : "m-fixed") : `m-${a.state}`;
  const lane = a.undoes ? " l3" : ["waiting", "approved", "denied", "failed"].includes(a.state) ? " l1" : "";
  const soft = ["approved", "denied", "failed", "undone"].includes(a.state) ? " soft" : "";
  return use(id, `mark${lane}${soft}${asks} ${a.state}`);
}
function rail(a, l, planned) {
  const r = h("span", { class: "rail", "aria-hidden": "true" });
  const i = cls => r.append(h("i", { class: cls }));
  if (l.up) i(l.up); if (l.down) i(l.down); if (l.stub) i("stub");
  if (l.bup) i(`b up${planned ? " plan" : " solid"}`); if (l.bdown) i(`b down${planned ? " plan" : " solid"}`);
  if (l.in) i("in"); if (l.bar) i("bar"); if (l.turn) i("turn");
  r.append(markOf(a));
  return r;
}
function shortArgs(a) {
  const keys = Object.keys(a.args), first = (a.first || []).map(k => k.split(".")[0]).filter(k => k in a.args);
  const e = h("span", { class: "args" });
  for (const k of [...new Set([...first, ...keys])].slice(0, 4)) {
    const v = flat(a.args[k]).slice(0, 90);
    e.append(h("span", { class: "k" }, k), " ", h("span", { class: "v" + (looksLikeText(a.args[k]) ? "" : " mono") }, a.hidden?.includes(k) ? "hidden" : text(v)));
  }
  return e;
}
function row(a, l) {
  const undoOf = a.undoes && actions.get(a.undoes);
  const act = a.undoes ? `undo of ${undoOf ? clock(undoOf.created).slice(0, 5) : a.undoes.slice(0, 6)}`
    : a.undo.possible ? h("button", { class: "back", "data-undo": a.id }, "Undo")
    : a.state === "done" ? "Can’t be undone" : a.asked > 1 && a.state !== "waiting" ? "" : "";
  return h("li", { class: `row ${a.state}`, "data-id": a.id, "aria-current": a.id === selected ? "true" : null },
    rail(a, l), h("time", {}, clock(a.created)), h("a", { class: "name", href: `#/a/${a.id}`, translate: "no" }, a.tool),
    shortArgs(a), h("span", { class: `state${needsYou(a) ? " ask" : ""}` }, STATE[a.state](a), a.asked > 1 && a.state === "done" && !a.undoes ? h("span", { class: "dim" }, `, asked ${a.asked}×`) : null),
    h("span", { class: "act" }, act));
}
const needRow = a => h("li", { class: `row ${a.state}`, "data-id": a.id, "aria-current": a.id === selected ? "true" : null },
  h("span", { class: "rail", "aria-hidden": "true" }, markOf(a)), h("time", {}, ago(a.created)), h("a", { class: "name", href: `#/a/${a.id}`, translate: "no" }, a.tool),
  shortArgs(a), h("span", { class: "state ask" }, a.state === "unknown" ? "Did it happen?" : "Waiting for you"), h("span", { class: "act" }));

/** Put these elements into a parent, keeping the ones that haven't changed. So focus and scrolling stay. */
function patch(parent, wanted) {
  const old = new Map([...parent.children].map(e => [e.dataset.key, e]));
  let here = parent.firstElementChild;
  for (const [key, mark, build] of wanted) {
    let e = old.get(key);
    if (!e || e.dataset.mark !== mark) {
      const focus = e?.contains(document.activeElement) && document.activeElement.className;
      const fresh = build(); fresh.dataset.key = key; fresh.dataset.mark = mark;
      if (e) { if (here === e) here = fresh; e.replaceWith(fresh); } e = fresh;
      if (!old.has(key)) parent.insertBefore(e, here);
      if (focus) (e.querySelector(`.${focus.split(" ")[0]}`) || e.querySelector("a"))?.focus({ preventScroll: true });
    } else if (e !== here) parent.insertBefore(e, here);
    if (e === here) here = here.nextElementSibling;
    old.delete(key);
  }
  for (const e of old.values()) e.remove();
}

const byNew = (a, b) => b.created - a.created;
function found(a) {
  if (!filter) return true;
  return `${a.tool} ${a.id} ut-${a.id} ${STATE[a.state](a)} ${JSON.stringify(a.args)}`.toLowerCase().includes(filter);
}

function drawTrail() {
  const main = $("main");
  if (!main.querySelector(".feed")) main.replaceChildren(h("div", { class: "new", hidden: true }), h("section", { class: "needs", hidden: true }, h("h2", {}, "Needs you"), h("ol")), h("div", { class: "feed" }));
  const all = [...actions.values()].filter(a => !held.has(a.id)), shown = all.filter(found);
  const needs = shown.filter(needsYou).sort((a, b) => a.created - b.created);
  const box = main.querySelector(".needs"); box.hidden = !needs.length;
  patch(box.lastChild, needs.map(a => [a.id, JSON.stringify([a.state, ago(a.created), a.id === selected]), () => needRow(a)]));
  const fresh = main.querySelector(".new"); fresh.hidden = !held.size;
  if (held.size) fresh.replaceChildren(h("button", { click: release }, icon("arrow-up"), count(held.size, "new action")));

  const feed = main.querySelector(".feed");
  if (!all.length) return feed.replaceChildren(firstRun());
  if (!shown.length) return feed.replaceChildren(h("p", { class: "empty" }, `No action matches “${filter}”. `, h("button", { click: () => { $("find").value = filter = ""; draw(); } }, "Clear")));
  const groups = new Map(); for (const a of shown.sort(byNew)) groups.set(a.run, [...(groups.get(a.run) || []), a]);
  const order = [...groups.keys()].sort((x, y) => byNew(groups.get(x)[0], groups.get(y)[0]));
  feed.querySelector(".empty")?.remove();
  patch(feed, order.map(run => [run, "s", () => h("section", { class: "session" }, h("header"), h("ol"))]));
  for (const run of order) {
    const box = [...feed.children].find(e => e.dataset.key === run), rows = groups.get(run), s = sessions.find(s => s.id === run);
    const can = rows.some(a => a.undo.possible), first = s || { first: rows.at(-1).created, last: rows[0].updated };
    const head = JSON.stringify([span(first), s?.client, s?.connected, can, rows.length]);
    if (box.dataset.head !== head) {
      box.dataset.head = head;
      box.firstChild.replaceChildren(h("h2", { title: s?.folder }, span(first)), s?.client ? h("span", { class: "dim", translate: "no" }, s.client) : "",
        s?.connected ? h("span", { class: "dim live" }, "connected") : "", can ? h("a", { class: "button back", href: `#/undo/${run}` }, "Undo session…") : "");
      box.firstChild.lastElementChild.matches?.(".button") && box.firstChild.lastElementChild.classList.add("end");
    }
    const l = lines(rows);
    patch(box.lastChild, rows.map((a, i) => [a.id, JSON.stringify([a.state, a.tries, a.asked, a.expired, a.undo, a.undone_by?.state, l[i], a.id === selected]), () => row(a, l[i])]));
  }
}
function release() { held.clear(); draw(); $("main").scrollTo({ top: 0 }); }

function copyable(value) {
  const b = h("button", { class: "plain", "aria-label": `Copy ${value.slice(0, 40)}`, click: async () => { await navigator.clipboard.writeText(value); b.replaceChildren(icon("check")); say("Copied"); setTimeout(() => b.replaceChildren(icon("copy")), 1500); } }, icon("copy"));
  return h("div", { class: "copy" }, h("code", { translate: "no" }, value), b);
}
function firstRun() {
  const cmd = `claude mcp add undotrail -- undotrail -c "${about?.config}" run`;
  return h("div", { class: "empty" }, h("h2", {}, "Nothing has been changed yet"),
    h("p", {}, "When your agent changes something through undotrail, it shows up here, and you can undo it here."),
    h("ol", { class: "steps" }, h("li", {}, h("div", {}, "Connect your agent. For Claude Code:", copyable(cmd))), h("li", {}, h("div", {}, "Ask it to change something small, such as a test comment."))),
    h("p", { class: "dim" }, `Guarding ${about?.servers.join(", ")}. `, h("a", { href: "#/protection" }, "See what is protected")));
}

// -- one action -----------------------------------------------------------------------------------------------

const settled = f => () => { if (performance.now() - settledAt > 400) f(); };   // no second press on something unread
const key = k => h("kbd", { "aria-hidden": "true" }, k);

function values(obj, hits = [], hidden = []) {
  const dl = h("dl", { class: "values" });
  for (const [k, v] of Object.entries(obj)) {
    const s = typeof v === "object" && v !== null ? JSON.stringify(v, null, 2) : String(v), long = s.length > 700 || s.split("\n").length > 12;
    const body = h("div", { class: `${looksLikeText(v) ? "" : "mono"}${long ? " long" : ""}` }, hidden.includes(k) ? h("span", { class: "dim" }, "Hidden by your rule") : text(s));
    const dd = h("dd", {}, body);
    if (long) dd.append(h("button", { click: e => { body.classList.remove("long"); e.target.remove(); $("shortened")?.remove(); } }, `Show all ${s.length.toLocaleString()} characters`));
    dl.append(h("div", { class: hits.includes(k) ? "hit" : null }, h("dt", { translate: "no" }, k), dd));
  }
  return dl;
}
const isLong = a => Object.values(a.args).some(v => { const s = flat(v); return s.length > 700 || s.split("\n").length > 12; });

const EVENT = { waiting: "Written down. Asked you", approved: "Approved", denied: "Denied", sending: "Written down", done: "Done", failed: "No effect", unknown: "Unclear", undone: "Undone" };
function story(events) {
  return events.map((e, i) => {
    let t = e.note;
    if (e.note === "sending") t = `Sent, try ${events.slice(0, i + 1).filter(x => x.note === "sending").length}`;
    else if (e.note === "asked again") t = "Your agent asked for the same again. It didn’t run twice";
    else if (e.note.startsWith("a person said: ")) t = { approve: "You approved it", deny: "You said no", withdraw: "You took your approval back", happened: "You said that it happened", nothing: "You said that it didn’t happen" }[e.note.slice(15).split(":")[0]] + (e.note.split(": ")[2] ? `: ${e.note.split(": ").slice(2).join(": ")}` : "");
    else if (e.state === "undone") t = "Undone";
    else t = EVENT[e.state] + (e.note ? `: ${e.note}` : "");
    return h("li", {}, h("time", {}, clock(e.at, true)), h("span", {}, text(t)));
  });
}
const history_ = d => [h("h3", {}, "History"), h("ol", { class: "history" }, story(d.events))];

function pane(d) {
  const [server] = d.tool.split("."), hits = d.why_asked.map(w => w.arg.split(".")[0]), body = [], foot = [];
  const said = failure ? h("p", { class: "error", role: "alert" }, failure) : null;
  let cls = "";
  if (d.state === "waiting") {
    body.push(h("p", {}, d.asks_always ? "Your rule asks every time." : d.why_asked.length ? `Your rule asks because ${d.why_asked.map(w => w.text).join(" and ")}.` : "Your rule asks about this."),
      values(d.args, hits, d.hidden));
    if (d.expired) body.push(h("p", {}, "This is too old to approve. If your agent asks again, you’ll be asked again."));
    else {
      const what = `${d.tool}${hits[0] ? `, ${hits[0]} ${flat(d.args[hits[0]]).slice(0, 40)}` : ""}`;
      foot.push(h("p", { class: "dim" }, d.approval_wait ? "Nothing has been sent. Your agent may be waiting; if you approve in time, it runs right away." : "Nothing has been sent. If you approve, it runs when your agent makes this call again."),
        isLong(d) ? h("p", { id: "shortened", class: "ask" }, "One value is shortened above.") : null, said);
      if (armed === "approve") foot.push(h("p", {}, h("b", {}, `Approve ${what}?`)), h("div", { class: "buttons" }, h("button", { class: "main", "data-go": true, click: settled(() => decide("approve")) }, "Approve", key("Enter")), h("button", { click: () => arm(null) }, "Go back", key("Esc"))));
      else if (armed === "deny") foot.push(h("label", { for: "why" }, "Tell the agent why, if you like"), h("input", { id: "why", type: "text", maxlength: 300, value: reason, input: e => { reason = e.target.value; }, keydown: e => { if (e.key === "Enter") decide("deny"); } }),
        h("p", { class: "dim" }, `Your agent is told no. The same call stays blocked for ${lasting(d.window)}.`), h("div", { class: "buttons" }, h("button", { class: "main", click: settled(() => decide("deny")) }, "Deny", key("Enter")), h("button", { click: () => arm(null) }, "Go back", key("Esc"))));
      else foot.push(h("div", { class: "buttons pair" }, h("button", { class: "main", click: settled(() => decide("approve")) }, "Approve", key("A")), h("button", { click: () => arm("deny") }, "Deny…", key("D"))));
    }
  } else if (d.state === "unknown") {
    const pick = (v, title, more) => h("label", { class: "choice" }, h("input", { type: "radio", name: "answer", value: v, checked: answer === v, change: () => { answer = v; drawDetail(); } }), h("b", {}, title), h("span", {}, more));
    body.push(h("p", {}, h("b", {}, "Did this happen?")), h("p", {}, `The answer got lost: ${d.note || "no reason given"}. `, d.looks_with ? `undotrail looked with ${d.looks_with} and couldn’t settle it.` : "There is no verify rule for this tool, so undotrail can’t look."),
      d.marker ? h("div", {}, h("p", {}, `To check, look in ${server} for this text:`), copyable(d.marker)) : null, values(d.args, [], d.hidden));
    foot.push(said, pick("happened", "It happened", "Recorded as done. It won’t run again."), pick("nothing", "It didn’t happen", "If your agent asks again, it runs. If it did happen after all, that makes it twice."),
      h("div", { class: "buttons" }, h("button", { class: answer ? "main" : null, disabled: !answer, "data-go": true, click: settled(() => decide(answer)) }, !answer ? "Choose an answer" : answer === "happened" ? "Record that it happened" : "Record that it didn’t happen")));
  } else {
    const about = { done: d.undoes ? "This reversed an earlier action." : d.undo.possible ? "Can be undone." : `Can’t be undone: ${d.undo.reason}.`, failed: `It changed nothing: ${d.note}.`, denied: `${d.note.startsWith("a person said: deny: ") ? `You said no: ${d.note.slice(21)}.` : "You said no."} Nothing was sent.`,
      undone: "It was undone.", approved: "You approved it. It runs when your agent asks again.", sending: "It is on its way." }[d.state];
    body.push(h("p", {}, `${clock(d.created)}, ${count(d.tries, "try", "tries")}. ${about}`));
    if (d.state === "done" && d.note) body.push(h("p", { class: "dim" }, text(d.note.includes("it is there") ? `The answer got lost, so undotrail looked: ${d.note}.` : d.note)));
    if (d.asked > 1) body.push(h("p", {}, h("b", {}, `Your agent asked for this ${d.asked} times. It ran once.`)));
    if (d.undoes || d.undone_by) { const id = d.undoes || d.undone_by.id; body.push(h("p", {}, h("a", { href: `#/a/${id}` }, d.undoes ? "Show what this reversed" : `Show the undo${d.undone_by.state === "done" ? "" : ` (${STATE[d.undone_by.state]({ tries: 0 }).toLowerCase()})`}`))); }
    body.push(values(d.args, [], d.hidden));
    if (d.result != null && d.state !== "failed") body.push(h("h3", {}, "Answer"), typeof d.result === "object" && !Array.isArray(d.result) && Object.keys(d.result).length ? values(d.result) : h("pre", { class: "json" }, text(flat(d.result))));
    if (d.state === "approved") foot.push(said, h("div", { class: "buttons" }, h("button", { click: () => decide("withdraw") }, "Take the approval back")));
    if (d.undo_call) {
      if (armed === "undo") {
        cls = " undoing";
        foot.push(h("p", {}, h("b", { translate: "no" }, `Undo runs ${d.undo_call.tool}`), Object.keys(d.undo_call.args).length ? ` with ${Object.entries(d.undo_call.args).map(([k, v]) => `${k} ${flat(v)}`).join(", ")}.` : "."), h("p", {}, "An undo can’t itself be undone here."), said,
          h("div", { class: "buttons" }, h("button", { class: "go-back", "data-go": true, click: settled(() => undoOne()) }, "Undo this action", key("Enter")), h("button", { click: () => arm(null) }, "Keep it", key("Esc"))));
      } else foot.push(said, h("div", { class: "buttons" }, h("button", { class: "back", click: () => arm("undo") }, icon("arrow-u-right-down"), "Undo", key("U"))));
    }
  }
  const raw = { id: d.id, tool: d.tool, args: d.args, state: d.state, result: d.result, note: d.note };
  body.push(...history_(d), h("p", {}, h("button", { class: "plain", click: () => { asJson = !asJson; drawDetail(); } }, asJson ? "Hide JSON" : "Show as JSON")));
  if (asJson) body.push(h("pre", { class: "json" }, text(JSON.stringify(raw, null, 2))));
  return [h("div", { class: "pane" }, h("a", { class: "close", href: "#/" }, icon("arrow-left"), "Actions"), h("header", {}, h("h2", { tabindex: -1, id: "title", translate: "no" }, d.tool), h("span", { class: needsYou(d) ? "ask" : "dim" }, STATE[d.state](d))), body),
    foot.some(Boolean) ? h("div", { class: `bottom${cls}` }, foot) : ""];
}

function drawDetail() {
  const side = $("detail"), open = route.page === "actions" && !!selected && !!detail;
  side.hidden = !open; $("app").classList.toggle("split", open);
  if (!open) return;
  const at = side.scrollTop, focus = side.contains(document.activeElement) ? document.activeElement : null, was = focus && [focus.id, focus.value, focus.dataset.go != null];
  side.replaceChildren(...pane(detail).filter(Boolean)); side.scrollTop = at;
  if (was) (was[0] && $(was[0]) || (was[1] && side.querySelector(`input[value="${CSS.escape(was[1])}"]`)) || side.querySelector("[data-go]") || $("title"))?.focus({ preventScroll: true });
}
function arm(what) { armed = what; failure = null; drawDetail(); ($("detail").querySelector(what === "deny" ? "#why" : "[data-go]") || $("title"))?.focus(); }

async function open(id, focus) {
  if (selected !== id) { armed = answer = failure = null; reason = ""; asJson = false; }
  selected = id;
  try { const d = await api(`/api/actions/${id}`); if (selected !== id) return; detail = d; settledAt = performance.now(); } catch (e) { detail = null; trouble(e); }
  draw(); if (focus) $("title")?.focus();
}
async function decide(verb) {
  const id = selected, before = detail;
  try {
    detail = await api(`/api/actions/${id}/${verb}`, { reason }); armed = answer = failure = null; reason = "";
    say({ approve: "Approved", deny: "Denied", withdraw: "Approval taken back", happened: "Recorded as done", nothing: "Recorded as not happened" }[verb]);
    await poll();
    const next = [...actions.values()].filter(needsYou).sort((a, b) => a.created - b.created)[0];
    if (next && needsYou(before) && innerWidth > 860) go(`#/a/${next.id}`); else draw();
  } catch (e) { failure = e.message; armed = null; await open(id); failure = e.message; drawDetail(); }
}
async function undoOne() {
  const id = selected; $("detail").querySelectorAll("button").forEach(b => { b.disabled = true; }); say("Undoing");
  try { detail = await api(`/api/actions/${id}/undo`, {}); armed = failure = null; say("Undone"); } catch (e) { armed = null; await open(id); failure = e.message; }
  await poll(); draw();
}

// -- undoing a session ----------------------------------------------------------------------------------------

function planLines(steps) {
  const l = lines(steps.map(s => ({ ...s }))), ends = steps.findLastIndex(s => s.plan === "undo" || s.plan === "stops"), first = steps.findIndex(s => s.plan !== "nothing");
  if (!steps.some(s => s.plan === "undo")) return l;
  steps.forEach((s, i) => {
    if (ends < 0 || i < first || i > ends) return;
    if (i === first) l[i].turn = true;
    l[i].bup = true; if (i < ends) l[i].bdown = true;
    if (s.plan === "undo") l[i].in = true; if (s.plan === "stops") l[i].bar = true;
  });
  return l;
}
async function openPlan(run) { try { preview = await api(`/api/sessions/${run}/undo`); preview.stale = false; } catch (e) { trouble(e); } draw(); }

function drawPlan() {
  const main = $("main"); if (!preview) return main.replaceChildren();
  const mine = undoing?.run === route.run ? undoing : null, steps = preview.steps.filter(s => s.plan !== "nothing"), n = k => steps.filter(s => s.plan === k).length;
  const todo = n("undo"), stop = steps.find(s => s.plan === "stops"), s = sessions.find(s => s.id === route.run);
  const live = id => actions.get(id), l = planLines(steps);
  const words = { undo: x => live(x.id)?.state === "undone" ? "Undone" : "Will be undone", cannot: () => "Can’t be undone", stops: x => ({ unknown: "Unclear, stops here", sending: "Still running, stops here", approved: "Approved, stops here" })[x.state], not_reached: () => "Not reached" };
  const report = new Map((mine?.report || []).map(r => [r.id, r.outcome])), isDone = x => live(x.id)?.state === "undone";
  const undone = steps.filter(isDone).length;
  const lead = mine && !mine.running ? `${mine.error ? `The undo stopped: ${mine.error}. ` : ""}${count(undone, "action")} undone. ${steps.length - undone ? `${steps.length - undone} ${steps.length - undone === 1 ? "stays" : "stay"} as ${steps.length - undone === 1 ? "it is" : "they are"}.` : "Nothing is left."}`
    : [!steps.length ? "This session changed nothing that is still in place." : !todo ? "Nothing can be undone right now." : `${todo} of ${count(steps.length, "change")} will be undone, newest first.`, n("cannot") ? `${n("cannot")} can’t be undone.` : "", stop ? `One is ${stop.state === "unknown" ? "unclear" : stop.state} and stops the undo${n("not_reached") ? `, so ${n("not_reached")} ${n("not_reached") === 1 ? "is" : "are"} not reached` : ""}.` : ""].filter(Boolean).join(" ");
  const rows = steps.map((x, i) => {
    const now = { ...x, state: isDone(x) ? "undone" : x.state }, out = report.get(x.id);
    const more = out && out !== "undone" ? text(out) : x.plan === "undo" ? [h("span", { translate: "no" }, x.undo_tool), " ", shortArgs({ args: x.undo_args })] : x.plan === "stops" ? h("a", { href: `#/a/${x.id}` }, "Settle this first") : x.plan === "cannot" ? `${x.reason[0].toUpperCase()}${x.reason.slice(1)}` : "";
    return h("li", { class: `row ${x.plan}`, "data-key": x.id }, rail(now, l[i], !isDone(x)), h("time", {}, clock(x.created)), h("span", { class: "name", translate: "no" }, h("b", {}, x.tool)), shortArgs(x), h("span", { class: `state${x.plan === "stops" ? " ask" : ""}` }, words[x.plan](x)), h("span", { class: "act" }, more));
  });
  const asks = [...new Set(steps.filter(x => x.asks).map(x => x.undo_tool))];
  const foot = mine?.running ? h("div", { class: "bottom" }, h("p", { role: "status" }, h("b", {}, `Undoing ${Math.min(undone + 1, mine.total)} of ${mine.total}`)))
    : mine ? h("div", { class: "bottom" }, h("div", { class: "buttons" }, h("a", { class: "button", href: "#/" }, "Back to the actions")))
    : todo ? h("div", { class: "bottom" }, preview.stale ? h("p", { class: "ask" }, "This session changed after you opened the preview. Here is the new one. Nothing was undone.") : null, asks.length ? h("p", { class: "dim" }, `${asks.join(" and ")} normally ${asks.length === 1 ? "asks" : "ask"} you. Undoing here counts as your yes.`) : null,
      h("div", { class: "buttons" }, h("button", { class: "go-back", click: runPlan }, `Undo ${count(todo, "action")}`), h("a", { class: "button", href: "#/" }, "Leave as it is"))) : null;
  main.replaceChildren(h("div", { class: "page" }, h("a", { class: "up", href: "#/" }, icon("arrow-left"), "Actions"), h("h1", {}, mine && !mine.running ? "Undo finished" : todo ? "Undo this session?" : "This session can’t be undone yet"), h("p", { class: "lead" }, s ? h("span", { class: "dim" }, `${span(s)}. `) : "", lead), h("ol", { class: "plan" }, rows), foot || ""));
}
async function runPlan() {
  try { undoing = await api(`/api/sessions/${route.run}/undo`, { plan: preview.plan }); }
  catch (e) { if (e.status === 412) { await openPlan(route.run); preview.stale = true; } else trouble(e); return draw(); }
  draw();
  while (undoing.running) { await new Promise(r => setTimeout(r, 250)); try { undoing = await api("/api/undo"); await poll(); } catch (e) { trouble(e); } draw(); }
  say("Undo finished");
}

// -- protection -----------------------------------------------------------------------------------------------

function starter(t) { const [, name] = t.tool.split("."); return `  ${t.tool}:\n    # How to see whether it worked: a tool that only reads, and what to look for.\n    verify:\n      tool: \n      args: {}\n      match: {}\n    # The call that reverses ${name}, with values from its answer.\n    undo:\n      tool: \n      args: { id: "{{result.id}}" }\n`; }
function drawProtection() {
  const main = $("main");
  if (!tools) return main.replaceChildren(h("div", { class: "page" }, h("h1", {}, "Protection"), h("p", { class: "lead" }, "Asking your servers for their tools…")));
  const all = tools.servers.flatMap(s => s.tools).filter(t => t.writes), open = all.filter(t => !t.resend && !(t.looks_with && t.look_works !== false)).length;
  const lost = t => t.resend ? "Safe to send again" : !t.looks_with ? "You decide" : t.look_works === true ? `Looks with ${t.looks_with}` : t.look_works === false ? h("span", { class: "error" }, `${t.looks_with} doesn’t find it. You decide until the rule is fixed`) : `Will look with ${t.looks_with}, once a first call has shown that this works`;
  const cell = (label, ...c) => h("td", { "data-label": label }, ...c);
  main.replaceChildren(h("div", { class: "page" }, h("h1", {}, "Protection"),
    h("p", { class: "lead" }, `${count(all.length, "tool changes", "tools change")} things. `, open ? `${open} ${open === 1 ? "leaves" : "leave"} a lost answer to you. ` : all.length ? "None leaves a lost answer to you. " : "", h("span", { class: "dim" }, "Read from ", h("code", {}, tools.config))),
    tools.servers.map(s => {
      const w = s.tools.filter(t => t.writes), r = s.tools.filter(t => !t.writes);
      return h("section", {}, h("h2", { translate: "no" }, s.server), s.error ? h("p", {}, h("span", { class: "error" }, "Not reachable: "), `${s.error}. Its tools are missing here. `, h("button", { click: loadTools }, "Try again")) : null,
        w.length ? h("table", { class: "tools" }, h("thead", {}, h("tr", {}, ["Tool", "Runs once", "If the answer is lost", "Undo", "Asks you", ""].map(t => h("th", {}, t)))), h("tbody", {}, w.map(t => h("tr", {},
          h("td", { translate: "no" }, t.tool, t.when.length ? h("span", { class: "when" }, `when ${t.when.join(" and ")}`) : null), cell("Runs once", `Within ${lasting(t.window)}`), cell("If the answer is lost", lost(t)), cell("Undo", t.undo || "No undo rule"), cell("Asks you", t.asks === "always" ? "Every time" : t.asks.length ? t.asks.join(" or ") : "No"),
          h("td", {}, !t.looks_with && !t.resend ? h("button", { click: async e => { await navigator.clipboard.writeText(starter(t)); e.target.textContent = "Copied"; } }, "Copy a rule") : ""))))) : null,
        r.length ? h("details", {}, h("summary", {}, `${count(r.length, "tool only reads", "tools only read")}`), h("p", { class: "dim", translate: "no" }, r.map(t => t.tool.split(".")[1]).join(", "))) : null);
    })));
}
async function loadTools() { tools = null; draw(); try { tools = await api("/api/tools"); } catch (e) { trouble(e); } draw(); }

// -- frame ----------------------------------------------------------------------------------------------------

function trouble(e) {
  offline = !e.status;
  const box = $("trouble"); box.hidden = false;
  box.replaceChildren(...(e.status === 403 ? [h("b", {}, "This page needs its key. "), "Open the address that ", h("code", {}, "undotrail ui"), " printed in your terminal."]
    : offline ? [h("b", {}, "Can’t reach undotrail. "), "You see an older state. Is ", h("code", {}, "undotrail ui"), " still running?"] : [h("b", {}, e.message)]));
}
function draw() {
  const n = [...actions.values()].filter(needsYou).length, need = $("need");
  need.hidden = !n; need.textContent = n === 1 ? "1 needs you" : `${n} need you`;
  const oldest = [...actions.values()].filter(needsYou).sort((a, b) => a.created - b.created)[0]; if (oldest) need.href = `#/a/${oldest.id}`;
  document.title = n ? `(${n}) undotrail` : "undotrail";
  document.querySelectorAll("[data-page]").forEach(a => a.toggleAttribute("aria-current", a.dataset.page === (route.page === "undo" ? "actions" : route.page)));
  if (route.page === "actions") drawTrail(); else if (route.page === "undo") drawPlan(); else drawProtection();
  drawDetail();
}
function go(hash) { if (location.hash === hash) follow(); else location.hash = hash; }
function follow() {
  const [, page, id] = location.hash.split("/"), before = route.page;
  route = page === "undo" ? { page: "undo", run: id } : page === "protection" ? { page: "protection" } : { page: "actions" };
  if (before !== route.page) $("main").replaceChildren();
  if (route.page === "undo") { preview = null; if (!undoing?.running) undoing = null; selected = detail = null; openPlan(id); }
  else if (route.page === "protection") { selected = detail = null; if (!tools) loadTools(); }
  if (page === "a") open(id, true); else { selected = detail = null; draw(); }
}
async function poll() {
  const first = !seq, d = await api(`/api/actions?after=${seq}`);
  seq = d.seq; sessions = d.sessions; about = d.about;
  const away = !first && route.page === "actions" && ($("main").scrollTop > 40 || $("main").querySelector(".feed:hover"));
  let changed = first;
  for (const a of d.actions) {
    const old = actions.get(a.id);
    if (!old && needsYou(a) && !first) say(`${a.tool} ${a.state === "unknown" ? "is unclear" : "is waiting for you"}`);
    if (!old && away) held.add(a.id);
    actions.set(a.id, a); changed = true;
    if (a.id === selected && detail && a.updated !== detail.updated && !armed && !answer) open(a.id);
  }
  if (!$("trouble").hidden) { $("trouble").hidden = true; offline = false; changed = true; }
  return changed;
}
async function loop() {
  try { if (await poll()) draw(); } catch (e) { trouble(e); if (e.status === 403) return; }
  setTimeout(loop, document.hidden ? 10000 : 1500);
}
setInterval(() => { if (route.page === "actions" && !document.hidden) drawTrail(); }, 30000);   // "4 min"

function help() {
  const keys = [["J  K", "Next and previous action"], ["Enter", "Open its details"], ["Esc", "Go back"], ["A  D", "Approve or deny"], ["Y  N", "It happened, or it didn’t"], ["U", "Undo this action"], ["Shift U", "Undo its session"], ["/", "Find"], ["?", "This list"]];
  const legend = [["m-waiting", "l1 asks", "Waiting for you"], ["m-approved", "l1 soft", "Approved, not run yet"], ["m-denied", "l1 soft", "Denied"], ["m-failed", "l1 soft", "No effect"], ["m-sending", "", "Sending"], ["m-done", "", "Done, and can be undone"], ["m-fixed", "", "Done, and can’t be undone"], ["m-unknown", "asks", "Unclear: the trail is broken here"], ["m-undone", "soft", "Undone"], ["m-done", "back", "An undo"]];
  $("sheet").replaceChildren(h("header", {}, h("h2", { id: "sheet-title" }, "Shortcuts and marks"), h("button", { class: "plain", "aria-label": "Close", click: () => $("sheet").close() }, icon("x"))),
    h("div", { class: "cols" }, h("section", {}, h("h3", {}, "Keys"), h("dl", { class: "keys" }, keys.map(([k, t]) => h("div", {}, h("dt", {}, k), h("dd", {}, t)))), h("p", { class: "dim" }, "No single key changes anything. Enter confirms.")),
      h("section", {}, h("h3", {}, "Marks"), h("ul", { class: "legend" }, legend.map(([id, cls, t]) => h("li", {}, use(id, `mark ${cls}`), t))), h("p", { class: "dim" }, "Left: changed nothing. Middle: changed something. Right: the way back."))),
    h("label", {}, h("input", { type: "checkbox", checked: localStorage.keys !== "off", change: e => { localStorage.keys = e.target.checked ? "on" : "off"; } }), "Use single-key shortcuts"),
    h("p", { class: "dim" }, `undotrail ${about?.version || ""}. Record: ${about?.journal || ""}`));
  $("sheet").showModal();
}

document.addEventListener("click", e => {
  const undo = e.target.closest("[data-undo]"), line = e.target.closest(".session .row, .needs .row");
  if (undo) { e.preventDefault(); const id = undo.dataset.undo; location.hash = `#/a/${id}`; const wait = setInterval(() => { if (detail?.id === id) { clearInterval(wait); arm("undo"); } }, 30); setTimeout(() => clearInterval(wait), 5000); }
  else if (line && !e.target.closest("a") && !getSelection().toString()) go(`#/a/${line.dataset.id}`);
});
document.addEventListener("keydown", e => {
  if (e.ctrlKey || e.metaKey || e.altKey || e.repeat && !"jkArrowDownArrowUp".includes(e.key) || $("sheet").open) return;
  const typing = e.target.matches("input:not([type=radio]), textarea");
  if (e.key === "Escape") {
    if (typing && e.target.id === "find") { e.target.value = filter = ""; e.target.blur(); return draw(); }
    if (armed) return arm(null);
    if (selected) { const id = selected; go("#/"); return setTimeout(() => document.querySelector(`.session [data-id="${id}"] a`)?.focus(), 60); }
    if (route.page !== "actions") return go("#/");
  }
  if (typing || localStorage.keys === "off") return;
  const k = e.key, press = f => { e.preventDefault(); f(); };
  if (k === "/") return press(() => $("find").focus());
  if (k === "?") return press(help);
  if (route.page !== "actions") return;
  if (["j", "k", "ArrowDown", "ArrowUp"].includes(k)) {
    const ids = [...document.querySelectorAll(".session .row")].map(r => r.dataset.id), i = ids.indexOf(selected), next = ids[i < 0 ? 0 : i + (k === "j" || k === "ArrowDown" ? 1 : -1)];
    if (next) press(() => { go(`#/a/${next}`); document.querySelector(`.session [data-id="${next}"]`)?.scrollIntoView({ block: "nearest" }); });
    return;
  }
  if (!detail || detail.id !== selected) return;
  if (k === "a" && detail.state === "waiting" && !detail.expired) press(() => arm("approve"));
  else if (k === "d" && detail.state === "waiting" && !detail.expired) press(() => arm("deny"));
  else if ((k === "y" || k === "n") && detail.state === "unknown") press(() => { answer = k === "y" ? "happened" : "nothing"; drawDetail(); $("detail").querySelector("[data-go]")?.focus(); });
  else if (k === "u" && detail.undo_call) press(() => arm("undo"));
  else if (k === "U") press(() => go(`#/undo/${detail.run}`));
});
$("find").addEventListener("input", e => { filter = e.target.value.trim().toLowerCase(); if (route.page !== "actions") go("#/"); else drawTrail(); });
$("help").addEventListener("click", help);
addEventListener("hashchange", follow);

loop().then(() => { if (matchMedia("(min-width: 861px)").matches && location.hash.length < 3) { const next = [...actions.values()].filter(needsYou).sort((a, b) => a.created - b.created)[0]; if (next) return go(`#/a/${next.id}`); } follow(); });
