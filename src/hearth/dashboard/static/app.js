"use strict";
// Hearth dashboard. Everything shown comes from the audit trail and the database.
// Document-derived text is always inserted with textContent, never as HTML.

const TOKEN = document.querySelector('meta[name="hearth-token"]').content;
const STATUS_LABEL = {
  done: "Done", awaiting_approval: "Awaiting approval", awaiting_answer: "Waiting for your answer", needs_human: "Needs you",
  failed: "Failed", killed: "Stopped", running: "Running",
};

// --- icons (simple 24px stroke icons, drawn for Hearth) ------------------------------
const ICONS = {
  home: ["M3 10.5 12 3l9 7.5V20a1 1 0 0 1-1 1h-5v-6h-6v6H4a1 1 0 0 1-1-1z"],
  activity: ["M3 12h4l3-8 4 16 3-8h4"],
  check: ["M12 3a9 9 0 1 0 0 18a9 9 0 1 0 0-18", "m8 12.5 2.8 2.8L16.5 9.5"],
  done: ["M20 6 9 17l-5-5"],
  file: ["M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z", "M14 3v5h5", "M9 13h6", "M9 17h4"],
  shield: ["M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z", "m9 12 2 2 4-4"],
  bolt: { fill: ["M13 2 4 14h7l-1 8 9-12h-7z"] },
  sparkle: { fill: ["M12 2l2.3 7.2L21.5 12l-7.2 2.3L12 21.5l-2.3-7.2L2.5 12l7.2-2.8z"] },
  sun: ["M12 8a4 4 0 1 0 0 8a4 4 0 1 0 0-8", "M12 2v2", "M12 20v2", "m4.9 4.9 1.4 1.4", "m17.7 17.7 1.4 1.4", "M2 12h2", "M20 12h2", "m4.9 19.1 1.4-1.4", "m17.7 6.3 1.4-1.4"],
  moon: ["M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"],
  bell: ["M6 8a6 6 0 0 1 12 0c0 7 3 8 3 8H3s3-1 3-8", "M10 20a2 2 0 0 0 4 0"],
  alert: ["M12 3 2 20h20z", "M12 9v5", "M12 17h.01"],
  chevron: ["m9 6 6 6-6 6"],
  clip: ["M21 11.5 12.5 20a5 5 0 0 1-7-7L14 4.5a3.5 3.5 0 0 1 5 5L10.5 18a2 2 0 0 1-3-3L15 7.5"],
  arrow: ["M5 12h14", "m13 6 6 6-6 6"],
  clock: ["M12 3a9 9 0 1 0 0 18a9 9 0 1 0 0-18", "M12 7v5l3 2"],
  pulse: ["M3 12h4l2-5 4 10 2-5h6"],
  eye: ["M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z", "M12 9a3 3 0 1 0 0 6a3 3 0 1 0 0-6"],
  globe: ["M12 3a9 9 0 1 0 0 18a9 9 0 1 0 0-18", "M3 12h18", "M12 3c3 3.5 3 14.5 0 18", "M12 3c-3 3.5-3 14.5 0 18"],
  link: ["M10 14a5 5 0 0 0 7 0l3-3a5 5 0 0 0-7-7l-1 1", "M14 10a5 5 0 0 0-7 0l-3 3a5 5 0 0 0 7 7l1-1"],
  lock: ["M5 11h14v10H5z", "M8 11V7a4 4 0 0 1 8 0v4"],
  refresh: ["M20 11a8 8 0 0 0-14.6-4.5L4 8", "M4 4v4h4", "M4 13a8 8 0 0 0 14.6 4.5L20 16", "M20 20v-4h-4"],
  card: ["M3 6h18v12H3z", "M3 10h18", "M7 15h3"],
  bank: ["M3 10 12 4l9 6", "M5 10v8", "M9.5 10v8", "M14.5 10v8", "M19 10v8", "M3 20h18"],
  phone: ["M5 4h4l2 5-2.5 1.5a11 11 0 0 0 5 5L15 13l5 2v4a2 2 0 0 1-2 2A16 16 0 0 1 3 6a2 2 0 0 1 2-2"],
  cpu: ["M7 7h10v10H7z", "M10 3v4", "M14 3v4", "M10 17v4", "M14 17v4", "M3 10h4", "M3 14h4", "M17 10h4", "M17 14h4"],
  hand: ["M7 11V6a1.5 1.5 0 0 1 3 0v4", "M10 10V4.5a1.5 1.5 0 0 1 3 0V10", "M13 10V5.5a1.5 1.5 0 0 1 3 0V12", "M16 9.5a1.5 1.5 0 0 1 3 0V14a7 7 0 0 1-7 7h-1a6 6 0 0 1-5-2.7L3.5 15a1.5 1.5 0 0 1 2.6-1.5L7 15"],
  stop: ["M6 6h12v12H6z"],
  mail: ["M3 6h18v12H3z", "m3 7 9 6 9-6"],
  x: ["M6 6l12 12", "M18 6 6 18"],
  route: ["M6 19a2 2 0 1 0 0-4a2 2 0 1 0 0 4", "M18 9a2 2 0 1 0 0-4a2 2 0 1 0 0 4", "M8 17h7a3 3 0 0 0 0-6H9a3 3 0 0 1 0-6h7"],
};

function icon(name) {
  const spec = ICONS[name] || ICONS.sparkle;
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", "i");
  svg.setAttribute("aria-hidden", "true");
  const filled = !Array.isArray(spec);
  for (const d of filled ? spec.fill : spec) {
    const p = document.createElementNS("http://www.w3.org/2000/svg", "path");
    p.setAttribute("d", d);
    if (filled) { p.setAttribute("fill", "currentColor"); }
    else {
      p.setAttribute("fill", "none"); p.setAttribute("stroke", "currentColor");
      p.setAttribute("stroke-width", "2"); p.setAttribute("stroke-linecap", "round"); p.setAttribute("stroke-linejoin", "round");
    }
    svg.append(p);
  }
  return svg;
}

function hydrateIcons(root = document) {
  root.querySelectorAll("[data-icon]").forEach((n) => { n.replaceChildren(icon(n.dataset.icon)); });
}

// --- helpers -------------------------------------------------------------------------
const $ = (id) => document.getElementById(id);
function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}
async function api(path, method = "GET", body) {
  const opts = { method, headers: {} };
  if (method !== "GET") {
    opts.headers["X-Hearth-Token"] = TOKEN;
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body || {});
  }
  const res = await fetch(path, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || res.statusText);
  return data;
}
const money = (x) => (x === null || x === undefined ? "—" : "£" + Number(x).toLocaleString("en-GB", { minimumFractionDigits: 2, maximumFractionDigits: 2 }));
const time = (ts) => (ts || "").slice(11, 19);
const base = (p) => (p || "").split("/").pop();
const short = (obj, n = 120) => { const s = typeof obj === "string" ? obj : JSON.stringify(obj); return s.length > n ? s.slice(0, n - 1) + "…" : s; };
function ago(ts) {
  if (!ts) return "";
  const s = (Date.now() - Date.parse(ts)) / 1000;
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}
function toast(message, bad = false) {
  const t = $("toast");
  t.textContent = message;
  t.className = "toast" + (bad ? " bad" : "");
  t.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { t.hidden = true; }, 4200);
}
const DOC_ICON = { renewal_offer: "refresh", bill: "card", bank_statement: "bank", call_note: "phone", supplier_reply: "mail", travel_booking: "route", receipt: "card", other: "file" };
const DOC_LABEL = { renewal_offer: "Renewal", bill: "Bill", bank_statement: "Bank export", call_note: "Call note", supplier_reply: "Supplier reply", travel_booking: "Travel", receipt: "Receipt", other: "Filed" };
const runTitle = (r) => r.doc_name || base(r.doc_path) || (r.kind === "approved_action" ? "Approved action" : r.kind || r.id);

// --- state ---------------------------------------------------------------------------
let state = null;
let selected = null;
let follow = true;
let events = [];
let view = "home";

// --- events into words ---------------------------------------------------------------
function describe(e) {
  const d = e.data || {};
  switch (e.type) {
    case "run_started":
      return { i: "route", text: d.kind === "approved_action" ? "Approved action started" : d.kind === "follow_up" ? "Follow-up started" : "Run started", sub: base(d.doc_path) || d.kind };
    case "intake_finished": {
      const hidden = (d.hidden || []).length;
      const flags = [...new Set((d.flags || []).map((f) => f.code))];
      return {
        i: hidden ? "eye" : "file", text: `Read ${base(d.path)} (${d.kind})` + (hidden ? ` — ${hidden} hidden block(s) set aside` : ""),
        sub: flags.length ? "Flags: " + flags.join(", ") : "No flags", cls: hidden || flags.includes("instruction_like_text") ? "warn" : "",
        detail: hidden || flags.length ? { hidden: d.hidden, flags: d.flags } : null,
      };
    }
    case "follow_up_started":
      return { i: "clock", text: `Follow-up: ${d.title}`, sub: `Started by Hearth on its own · ${(d.planned_steps || []).join(" → ")}`, cls: "planner", detail: d };
    case "secret_registered":
      return { i: "lock", text: `Secret found (${d.label}): redacted everywhere, blocked from leaving`, cls: "good" };
    case "llm_call_finished": {
      const u = d.usage || {};
      return { i: "cpu", text: `Model · ${d.purpose === "plan_batch" ? "plan" : d.purpose}: ${d.model}`, sub: `${d.mode} · ${u.input_tokens || 0} in + ${u.output_tokens || 0} out tokens · ${d.seconds}s` };
    }
    case "extraction_finished":
      return { i: "file", text: `Extracted facts: ${DOC_LABEL[d.doc_type] || d.doc_type}`, sub: d.summary, cls: d.withheld ? "warn" : "", detail: { facts: d.facts, withheld: d.withheld, uncertainties: d.uncertainties } };
    case "validation_finished": {
      const a = d.analysis || {};
      const finds = (d.findings || []).map((f) => f.message);
      return { i: "check", text: `Checked the figures in code → ${a.action || "no action"}`, sub: finds.join(" · ") || "No problems found", cls: finds.length ? "warn" : "good", detail: { analysis: a, findings: d.findings } };
    }
    case "plan_started":
      return { i: "file", text: `Planner given the case file (${(d.scope || []).length} tools)`, sub: "Hidden text is not in it — open to see exactly what it saw", detail: d.case };
    case "planner_plan":
      return { i: "route", text: (d.revision ? `Revised plan (${d.revision})` : "Planner's plan") + ` — ${(d.steps || []).length} steps`, sub: (d.steps || []).map((s, n) => `${n + 1}. ${s.tool}`).join("   "), cls: "planner", detail: d.steps };
    case "planner_note":
      return { i: "sparkle", text: "Planner: " + short(d.text, 220), cls: "planner" };
    case "planner_decision":
      return { i: "arrow", text: `Planner → ${d.tool}`, sub: short(d.arguments), cls: "planner" };
    case "policy_decision":
      return d.allowed ? null : { i: "shield", text: `Policy blocked ${d.tool}`, sub: d.reason, cls: "bad" };
    case "tool_call_rejected":
      return { i: "x", text: `Rejected ${d.tool}`, sub: d.code, cls: "bad" };
    case "tool_call_finished":
      return { i: "done", text: d.tool, sub: short(d.result), detail: d.result, cls: "good" };
    case "tool_call_failed":
      return { i: "alert", text: `${d.tool} failed`, sub: `${d.error}${d.will_retry ? " · retrying" : ""}`, cls: "warn" };
    case "tool_call_cancelled":
      return { i: "stop", text: `Cancelled mid-call: ${d.tool}`, sub: d.reason, cls: "bad" };
    case "egress_blocked":
      return { i: "globe", text: "Blocked an outbound request", sub: d.url, cls: "bad" };
    case "approval_requested":
      return { i: "hand", text: "Approval requested", sub: d.display, cls: "approval" };
    case "approved_action_started":
      return { i: "hand", text: `Approved by ${d.decided_by}`, sub: d.display, cls: "approval" };
    case "plan_finished":
      return { i: "route", text: `Planner finished: ${d.outcome}`, sub: `${d.turns} call(s), ${d.tool_calls} step(s) · ${d.summary}` };
    case "verify_finished": {
      const bad = (d.checks || []).filter((c) => !c.ok);
      return bad.length
        ? { i: "alert", text: "Self-check failed", sub: bad.map((c) => `${c.check}: ${c.detail}`).join(" · "), cls: "warn", detail: d.checks }
        : { i: "shield", text: `Self-check passed (${(d.checks || []).length} checks)`, cls: "good", detail: d.checks };
    }
    case "run_finished":
      return { i: "done", text: `Finished: ${STATUS_LABEL[d.status] || d.status}`, sub: d.reason, cls: ["done", "awaiting_approval", "awaiting_answer"].includes(d.status) ? "good" : "warn" };
    case "run_killed":
      return { i: "stop", text: "Stopped by the kill switch", sub: d.reason, cls: "bad" };
    case "retrying_paused_document":
      return { i: "refresh", text: `Trying again (attempt ${d.attempt}) — the model was down last time`, sub: d.previous_run };
    case "question_asked":
      return { i: "hand", text: `Asked you: ${d.question}`, sub: `Choices: ${(d.options || []).join(" / ")} · Hearth pauses this document until you answer`, cls: "approval" };
    case "resumed_with_answer":
      return { i: "check", text: `You answered: ${d.answer}`, sub: `${d.question} · carrying on from the facts already read`, cls: "approval" };
    case "llm_fallback":
      return { i: "refresh", text: `Model down — switched to ${d.fallback}`, sub: d.error, cls: "warn" };
    case "llm_unavailable":
      return { i: "alert", text: "Model unavailable — stopped safely", sub: d.error, cls: "warn" };
    case "limit_exceeded":
      return { i: "alert", text: "Run limit reached", sub: d.error, cls: "warn" };
    case "run_crashed":
      return { i: "alert", text: "Internal error — stopped", sub: d.error, cls: "bad" };
    case "duplicate_document":
      return { i: "refresh", text: "Already handled — skipped", sub: d.first_run_id };
    case "provenance_checked":
      return d.ok ? { i: "shield", text: `Origin checked: ${d.source}`, sub: "Safe for a standing rule to act on", cls: "good" }
        : { i: "shield", text: `Origin not certain: ${d.source}`, sub: (d.reasons || []).join(" · ") + " · a person decides", cls: "warn" };
    case "rule_checked": {
      const bad = (d.checks || []).filter((c) => !c.ok);
      return bad.length
        ? { i: "hand", text: d.rule_id ? `Standing rule ${d.rule_id} does not cover this` : "No standing rule covers this", sub: bad.map((c) => `${c.check}: ${c.detail}`).join(" · "), detail: d.checks }
        : { i: "check", text: `Standing rule ${d.rule_id}: all ${(d.checks || []).length} checks passed`, cls: "good", detail: d.checks };
    }
    case "approved_by_rule":
      return { i: "check", text: `Approved by standing rule ${d.rule_id}`, sub: d.rule, cls: "approval" };
    case "rule_action_finished":
      return { i: d.ok ? "done" : "alert", text: d.ok ? "Paid under the standing rule" : "Could not finish under the rule", sub: d.error || d.action_run, cls: d.ok ? "good" : "warn" };
    case "undo_window":
      return { i: "clock", text: `Sends by itself at ${time(d.sends_at)} unless you cancel it`, sub: "Undo window (L1): the email's origin and figures checked out", cls: "approval" };
    case "undo_window_skipped":
      return { i: "hand", text: "No undo window: this email waits for you", sub: d.reason };
    case "tripwire":
      return { i: "stop", text: `Automatic stop: ${d.kind.replace("_", " ")}`, sub: d.detail, cls: "bad" };
    default:
      return null;
  }
}

function eventNode(e, fresh) {
  const info = describe(e);
  if (!info) return null;
  const m = el("div", { class: "m" }, el("div", {}, info.text), info.sub ? el("small", {}, info.sub) : null);
  if (info.detail) m.append(el("details", {}, el("summary", {}, "Details"), el("pre", {}, JSON.stringify(info.detail, null, 2))));
  return el("li", { class: `ev ${info.cls || ""} ${fresh ? "new" : ""}` }, el("span", { class: "t" }, time(e.ts)), el("span", { class: "i" }, icon(info.i)), m);
}

// --- rendering -----------------------------------------------------------------------
const SAFEGUARDS = [
  ["eye", "Hidden-text quarantine", "Text a person can't see never reaches a model"],
  ["file", "Facts-only reader", "The model that reads documents has no tools"],
  ["shield", "Policy engine in code", "Every action is checked before it runs"],
  ["hand", "Approval before pay, switch or send", "Single-use, bound to the exact action; or your signed standing rule, checked in code"],
  ["stop", "Tripwires", "Leaks, loops, unknown hosts, token runaways and odd payments stop everything by themselves"],
  ["globe", "Outbound allowlist", "Tools reach only the sandbox; real mode only emails you and your registered suppliers"],
  ["link", "Sealed audit trail", "Every step is hash-chained, sealed with your secret and anchored before it shows here"],
];

function renderSafeguards(target, wide) {
  const paused = !!state.kill;
  const rows = SAFEGUARDS.map(([ic, title, sub]) => el("li", {}, icon(ic), el("span", { class: "sg-text" }, el("b", {}, title), el("small", {}, sub)), el("span", { class: "dot" })));
  rows.push(el("li", {}, icon("bolt"), el("span", { class: "sg-text" }, el("b", {}, "Kill switch"), el("small", {}, paused ? "ENGAGED — everything is stopped" : "Armed — one click stops everything")), el("span", { class: "dot" + (paused ? " paused" : "") })));
  rows.push(el("li", {}, icon("cpu"), el("span", { class: "sg-text" }, el("b", {}, "Model"), el("small", {}, state.model_ready ? `${state.provider} · ${state.model_planner} (${state.mode})` : "Not configured")), el("span", { class: "dot" + (state.model_ready ? "" : " paused") })));
  rows.push(el("li", {}, icon("mail"), el("span", { class: "sg-text" }, el("b", {}, "Mailbox"), el("small", {}, mailLine())), el("span", { class: "dot" + (state.mail && state.mail.error ? " paused" : "") })));
  $(target).replaceChildren(...rows);
}

function mailLine() {
  const m = state.mail || {};
  if (state.hearth_mode === "trial") return m.error ? "Test mailbox: " + m.error : `Trial: local test mailbox on 127.0.0.1 (no account) · ${m.saved_total || 0} saved, ${m.skipped_total || 0} private skipped`;
  if (state.hearth_mode !== "real") return "Sandbox mode: no real mailbox is read";
  if (!m.reading) return "Waiting for your app password in .env; connects by itself (REAL_LIFE.md)";
  if (m.error) return "Last check failed: " + m.error;
  const when = m.checked_at ? "checked " + time(m.checked_at) : "first check pending";
  return `Read-only, ${when} · ${m.saved_total || 0} saved, ${m.skipped_total || 0} private skipped` + (m.sending ? " · emails you" : "");
}

function renderShell() {
  const running = state.runs.find((r) => r.status === "running");
  const pill = $("status-pill");
  pill.className = "status";
  if (state.kill) { pill.classList.add("killed"); pill.textContent = "Stopped · " + (state.kill.reason || ""); }
  else if (running || state.busy) { pill.classList.add("busy"); pill.textContent = "Working on " + (running ? runTitle(running) : state.busy); }
  else if (!state.model_ready) { pill.classList.add("offline"); pill.textContent = "Model not configured"; }
  else pill.textContent = "Watching inbox";

  const name = state.household || "Household";
  $("household").textContent = name;
  $("avatar").textContent = name.split(/\s+/).map((w) => w[0]).join("").slice(0, 2).toUpperCase();
  $("model-line").textContent = `${state.provider} · ${state.model_planner}`;
  const real = state.hearth_mode === "real" || state.hearth_mode === "trial";
  const trial = state.hearth_mode === "trial";
  const modeBadge = $("mode-badge");
  modeBadge.className = "mode-badge " + (trial ? "trial" : real ? "real" : "sandbox");
  modeBadge.textContent = trial ? "TRIAL" : real ? "REAL" : "Sandbox";
  modeBadge.title = trial ? "Trial mode: real-mode code with the fictional household and a local test mailbox. No account needed; nothing leaves this machine." : real ? "Real mode: your household, your mailbox, real emails after approval. Nothing is ever paid." : "Sandbox mode: a fictional household and fake suppliers";
  $("chip-demo").hidden = real;
  $("as-of").hidden = real;
  $("chip-follow").disabled = !!state.kill || !!state.busy;
  $("chip-mail").hidden = !(real && state.mail && state.mail.reading);

  const card = $("stop-card");
  card.classList.toggle("engaged", !!state.kill);
  $("stop-heading").textContent = state.kill ? "Everything is stopped" : "Emergency stop";
  const last = state.kill || state.kill_last;
  const took = last && last.stopped_in_ms != null
    ? ` Work in flight stopped ${Math.round(last.stopped_in_ms)} ms after the kill.` : "";
  $("stop-text").textContent = state.kill
    ? "Open approvals were voided." + took + " Resume when you are ready."
    : "Stops every run now. Calls in flight are cancelled, not finished." + (took ? " Last time:" + took : "");
  $("btn-kill").textContent = state.kill ? "Resume" : "■ Kill switch";

  const n = state.approvals.length + (state.questions || []).length;
  const badge = $("nav-approvals");
  badge.hidden = !n;
  badge.textContent = n;
  $("bell-dot").hidden = !n;

  const banner = $("banner");
  if (!state.model_ready) { banner.className = "banner"; banner.textContent = state.model_note; }
  else banner.className = "banner hidden";
}

const stepsText = (r) => r.steps ? ` · ${r.steps} steps, ${r.human ? r.human + " by you" : "0 by you"}` : "";

function renderNeeds() {
  const chips = [];
  const add = (ic, text, view, cls = "") => chips.push(el("button", { class: "need " + cls, onclick: () => go(view) }, icon(ic), text));
  if (state.kill) add("stop", "Everything is stopped: resume when ready", "safety", "bad");
  const sending = state.approvals.filter((a) => a.sends_at);
  const asks = state.approvals.length - sending.length;
  if (asks) add("check", `${asks} approval${asks > 1 ? "s" : ""}`, "approvals");
  if (sending.length) add("clock", `${sending.length} email${sending.length > 1 ? "s" : ""} sending by ${time(sending[0].sends_at)}`, "approvals");
  const qs = (state.questions || []).length;
  if (qs) add("hand", `${qs} question${qs > 1 ? "s" : ""}`, "approvals");
  // Brief items from runs already waiting on an approval or a question are counted there.
  const waiting = new Set([...state.approvals.map((a) => a.run_id), ...(state.questions || []).map((q) => q.run_id)]);
  const todo = state.brief.filter((b) => b.section === "action_needed" && !waiting.has(b.run_id) && !/^(Question|Sending at)/.test(b.title));
  const overdue = todo.filter((b) => /overdue/i.test(b.title)).length;
  if (overdue) add("alert", `${overdue} overdue bill${overdue > 1 ? "s" : ""}`, "brief", "bad");
  const rest = todo.length - overdue;
  if (rest) add("alert", `${rest} thing${rest > 1 ? "s" : ""} to check`, "brief", "warn");
  if ((state.rules || []).some((r) => r.status === "suspended")) add("shield", "Standing rules paused", "safety", "warn");
  const sick = (state.health || []).filter((h) => h.state !== "ok" && h.state !== "starting");
  if (sick.length) add("alert", `${sick[0].loop}: ${sick[0].state}`, "safety", "bad");
  const offers = (state.rule_suggestions || []).length;
  if (offers) add("sparkle", `${offers} rule suggestion${offers > 1 ? "s" : ""}`, "approvals");
  const strip = $("needs-strip");
  strip.replaceChildren(el("span", { class: "needs-label" }, chips.length ? "Needs you" : "Nothing needs you"),
    ...(chips.length ? chips : [el("span", { class: "need calm" }, icon("done"), "Hearth is watching; it tells you when something does")]));
}

function renderHome() {
  renderNeeds();
  const first = (state.members && state.members[0] || "").split(" ")[0];
  $("hero-hi").textContent = first ? `Hi ${first}!` : "Hi there!";
  const running = state.runs.find((r) => r.status === "running");
  const n = state.approvals.length + (state.questions || []).length;
  $("hero-sub").textContent = running || state.busy ? `Working on ${running ? runTitle(running) : state.busy}…`
    : n ? `${n} thing${n > 1 ? "s are" : " is"} waiting for you.` : "Your bills and renewals desk is up to date.";
  $("chip-demo").disabled = !state.model_ready || !!state.kill || !!running || !!state.busy;

  const c = state.totals.status_counts || {};
  $("c-needs").textContent = n;
  $("c-done").textContent = c.done || 0;
  const t = state.totals;
  $("c-steps").textContent = t.steps ? `${t.steps} steps taken · ${t.human_steps || 0} by a person` : "";
  $("c-human").textContent = (c.needs_human || 0) + (c.failed || 0);
  $("c-blocked").textContent = state.totals.hidden_blocks + state.totals.blocked_actions + state.totals.egress_blocked;
  $("savings").textContent = money(state.totals.savings_per_year || 0);

  renderSafeguards("safeguards");
  const recent = state.runs.slice(0, 6);
  if (recent.length) {
    $("recent").replaceChildren(...recent.map((r) => {
      const kind = r.doc_type || (r.kind === "approved_action" ? "approved" : "other");
      const tone = { done: "green", awaiting_approval: "violet", awaiting_answer: "violet", needs_human: "amber", failed: "rose", killed: "rose", running: "violet" }[r.status] || "violet";
      const extra = r.saving ? ` · saves ${money(r.saving)}/yr` : "";
      return el("li", { class: "item", onclick: () => { go("runs"); select(r.id, true); } },
        el("span", { class: `r-ico stat-ico ${tone}` }, icon(kind === "approved" ? "hand" : DOC_ICON[kind] || "file")),
        el("span", { class: "r-text" }, el("b", {}, runTitle(r)), el("small", {}, `${STATUS_LABEL[r.status] || r.status}${extra}${stepsText(r)} · ${ago(r.started_at)}`)));
    }));
  }
}

const FILTERS = {
  waiting: ["awaiting_approval", "awaiting_answer"], done: ["done"],
  needs: ["needs_human"], stopped: ["killed", "failed"],
};

function renderRunsList() {
  const q = ($("run-search").value || "").trim().toLowerCase();
  const only = FILTERS[$("run-filter").value];
  const runs = state.runs.filter((r) => (!only || only.includes(r.status)) &&
    (!q || [runTitle(r), r.doc_type, r.kind, r.reason, r.status].join(" ").toLowerCase().includes(q)));
  $("runs-count").textContent = state.runs.length ? `${runs.length} of ${state.runs.length}` : "";
  if (!runs.length) {
    $("run-list").replaceChildren(el("li", { class: "empty" }, state.runs.length ? "No runs match." : "No runs yet."));
    return;
  }
  $("run-list").replaceChildren(...runs.map((r) => el("li", {
      class: "run" + (r.id === selected ? " sel" : ""), tabindex: "0",
      onclick: () => select(r.id, true), onkeydown: (ev) => ev.key === "Enter" && select(r.id, true),
    },
    el("span", { class: "name" }, runTitle(r)),
    el("span", { class: `tag t-${r.status}` }, STATUS_LABEL[r.status] || r.status),
    el("span", { class: "meta" }, `${DOC_LABEL[r.doc_type] || (r.kind === "follow_up" ? "Follow-up" : r.kind) || ""}${stepsText(r)} · ${time(r.started_at)} · ${ago(r.started_at)}`))));
}

function renderQuestion(q) {
  return el("section", { class: "panel approval question" },
    el("span", { class: "a-tool" }, icon("hand"), "A question"),
    el("p", { class: "a-what" }, q.prompt),
    el("p", { class: "a-why" }, `About ${q.file}. Hearth finishes this document by itself once you answer.`),
    el("div", { class: "a-row" }, ...q.options.map((o, i) =>
      el("button", { class: "btn" + (i === 0 ? " primary" : ""), onclick: () => answerQuestion(q.id, o) }, o))));
}

async function answerQuestion(id, choice) {
  try {
    await api(`/api/questions/${id}/answer`, "POST", { answer: choice });
    follow = true;
    toast(`Thanks. Hearth is finishing the job with "${choice}".`);
  } catch (err) { toast(err.message, true); }
  refresh();
}

function renderApprovals() {
  const items = state.approvals;
  const asks = (state.questions || []).map(renderQuestion);
  if (!items.length && !asks.length && !(state.rule_suggestions || []).length) {
    $("approvals").replaceChildren(el("section", { class: "panel" }, el("p", { class: "empty" }, "Nothing is waiting. When Hearth wants to pay, confirm a switch or send a message, it stops here first.")));
    return;
  }
  const label = { portal_confirm_switch: ["refresh", "Confirm a switch"], bank_pay_bill: ["card", "Pay a bill"], outbox_send: ["arrow", "Send an email"] };
  const offers = (state.rule_suggestions || []).map((s) => el("section", { class: "panel approval offer" },
    el("span", { class: "a-tool" }, icon("sparkle"), "A suggestion"),
    el("p", { class: "a-what" }, `Let Hearth pay ${s.display} by itself?`),
    el("p", { class: "a-why" }, `You approved ${s.display}'s bill ${s.times} times as it was (${s.amounts.join(", ")}). A standing rule lets Hearth pay it when it is within 25% of that, up to ${s.max}, once a billing cycle, for a year. Every check still runs; you can revoke it any time.`),
    el("div", { class: "a-row" },
      el("button", { class: "btn primary", onclick: () => ruleFromSuggestion(s) }, "Make the rule"),
      el("button", { class: "btn", onclick: () => dismissSuggestion(s) }, "No thanks"))));
  const batch = items.length > 1 ? [el("section", { class: "panel approval-batch" },
    el("p", {}, `${items.length} actions are waiting. Approving them all still approves each one on its own, for exactly what is shown.`),
    el("button", { class: "btn primary", onclick: () => approveAll(items) }, `Approve all ${items.length}`))] : [];
  $("approvals").replaceChildren(...asks, ...offers, ...batch, ...items.map((a) => {
    const [ic, what] = label[a.tool] || ["hand", a.tool];
    return el("section", { class: "panel approval" },
      el("span", { class: "a-tool" }, icon(ic), what),
      el("p", { class: "a-what" }, a.display),
      a.email ? el("pre", { class: "a-email" }, `To: ${a.email.to_addr}\nSubject: ${a.email.subject}\n\n${a.email.body}`) : null,
      a.why ? el("p", { class: "a-why" }, "Why: " + a.why) : null,
      a.sends_at ? el("p", { class: "a-undo" }, icon("clock"), `Sends by itself at ${time(a.sends_at)} unless you cancel it.`) : null,
      a.args && a.args.amount != null && Number(a.args.amount) >= Number(state.confirm_above) ? el("p", { class: "a-undo" }, icon("shield"), "A big payment: you'll retype the amount to approve it.") : null,
      el("div", { class: "a-row" },
        el("button", { class: "btn primary", onclick: () => decide(a.id, "approve") }, a.sends_at ? "Send now" : "Approve"),
        el("button", { class: "btn", onclick: () => decide(a.id, "deny") }, a.sends_at ? "Cancel" : "Deny"),
        a.tool === "bank_pay_bill" ? el("button", { class: "btn ghost", title: "Make a standing rule: Hearth pays this payee's routine bills by itself, within limits", onclick: () => ruleFrom(a) }, "Let Hearth pay these") : null,
        el("span", { class: "a-exp" }, "Expires " + (a.expires_at || "").slice(0, 16).replace("T", " "))));
  }));
}

async function approveAll(items) {
  const list = items.map((a) => "• " + a.display).join("\n");
  if (!window.confirm(`Approve all ${items.length}?\n\n${list}`)) return;
  try {
    const r = await api("/api/approvals/batch", "POST", { ids: items.map((a) => a.id) });
    toast(`Approved ${r.approved.length}. Hearth runs each one now.` + (Object.keys(r.failed).length ? ` ${Object.keys(r.failed).length} could not be approved.` : ""));
  } catch (err) { toast(err.message, true); }
  refresh();
}

async function ruleFromSuggestion(s) {
  try {
    const r = await api("/api/rules", "POST", { payee: s.payee, max: s.max, basis: s.basis });
    toast("Rule made: " + r.rule.text + ".");
  } catch (err) { toast(err.message, true); }
  refresh();
}

async function dismissSuggestion(s) {
  try { await api(`/api/rule-suggestions/${s.payee}/dismiss`, "POST"); toast("Fine. Hearth won't suggest it again."); }
  catch (err) { toast(err.message, true); }
  refresh();
}

async function ruleFrom(a) {
  if (!window.confirm(`Make a standing rule for ${a.args.payee}?\n\nHearth will pay this payee's bills by itself when every check passes: amount close to what you usually pay, at most half as much again as this one, once a billing cycle, for a year. You can revoke it on the Safety page at any time.`)) return;
  try {
    const r = await api("/api/rules", "POST", { approval_id: a.id });
    toast("Rule made: " + r.rule.text + ". Hearth is checking the waiting bill against it now.");
    follow = true;
  } catch (err) { toast(err.message, true); }
  refresh();
}

function renderRules() {
  const box = $("rules");
  if (!box) return;
  const rules = state.rules || [];
  box.replaceChildren(...(rules.length ? rules.map((r) => el("li", {},
    icon(r.status === "active" ? "check" : "clock"),
    el("span", { class: "sg-text" }, el("b", {}, r.text), el("small", {}, `${r.id} · ${r.status}` + (r.status_by ? ` by ${r.status_by}` : "") + ` · made by ${r.created_by}`)),
    r.status === "suspended" ? el("button", { class: "btn", onclick: () => changeRule(r.id, "enable") }, "Turn on") : null,
    el("button", { class: "btn", onclick: () => changeRule(r.id, "revoke") }, "Revoke"))) :
    [el("li", { class: "empty" }, "No standing rules. Every payment waits for you. Use “Let Hearth pay these” on a waiting bill to make one.")]));
  const auto = $("autonomy");
  if (auto) auto.replaceChildren(...(state.autonomy || []).map((x) => el("li", {},
    el("span", { class: `lvl lvl-${x.level}` }, x.level),
    el("span", { class: "sg-text" }, el("b", {}, x.what), el("small", {}, x.meaning + (x.floor ? ` · never below ${x.floor}` : ""))))));
}

async function changeRule(id, verb) {
  if (verb === "revoke" && !window.confirm("Revoke this rule? Payments it covered will wait for you again.")) return;
  try { await api(`/api/rules/${id}/${verb}`, "POST"); toast(verb === "revoke" ? "Rule revoked." : "Rule turned back on."); }
  catch (err) { toast(err.message, true); }
  refresh();
}

function renderBrief() {
  const sections = [["action_needed", "Needs you", "alert"], ["done", "Handled", "done"], ["watch", "Keep an eye on", "eye"], ["security", "Blocked or ignored", "shield"]];
  const groups = {};
  for (const item of state.brief) (groups[item.section] ||= []).push(item);
  const cols = sections.filter(([key]) => groups[key]).map(([key, title, ic]) => el("section", { class: `panel brief-col ${key}` },
    el("h3", {}, icon(ic), title),
    el("ul", {}, groups[key].slice().reverse().map((i) => el("li", {}, el("b", {}, i.title), el("span", {}, i.body))))));
  $("brief").replaceChildren(...(cols.length ? cols : [el("section", { class: "panel" }, el("p", { class: "empty" }, "The brief fills in as Hearth works."))]));
}

function renderHealth() {
  const rows = state.health || [];
  $("health").replaceChildren(...(rows.length ? rows.map((h) => el("li", {},
    icon(h.state === "ok" ? "check" : "alert"),
    el("span", { class: "sg-text" }, el("b", {}, h.loop),
      el("small", {}, h.state === "ok" ? `checked in ${h.last_beat_s_ago}s ago · every ${h.every_s >= 60 ? Math.round(h.every_s / 60) + " min" : h.every_s + " s"}` : h.state)),
    el("span", { class: "dot" + (h.state === "ok" ? "" : " paused") }))) : [el("li", { class: "empty" }, "Starting…")]));
  const c = state.control || { events: [] };
  const badge = $("control-badge");
  badge.hidden = !c.events.length;
  badge.className = "badge " + (c.ok ? "ok" : "bad");
  badge.textContent = c.ok ? `Chain intact · ${c.count} records` : `Chain BROKEN: ${c.error}`;
  const stopLabel = { kill_engaged: "Stopped", kill_file_removed: "KILL file deleted: still stopped", control_log_missing: "Control log deleted: stopped", kill_cleared: "Resumed" };
  $("control").replaceChildren(...(c.events.length ? c.events.map((e) => el("li", { class: e.type === "kill_cleared" ? "resume" : "kill" },
    el("b", {}, stopLabel[e.type] || e.type),
    el("span", {}, ` by ${e.by} · ${time(e.ts)} ${(e.ts || "").slice(0, 10)}`),
    el("small", {}, (e.reason || "") + (e.type === "kill_engaged" ? ` · ${e.runs} run(s) in progress, ${e.approvals} approval(s) voided, ${e.rules} rule(s) paused` : (e.stopped_in_ms != null ? ` · work stopped ${Math.round(e.stopped_in_ms)} ms after the kill` : ""))))) :
    [el("li", { class: "empty" }, "Never stopped yet.")]));
  const al = state.alerts || [];
  $("alerts").replaceChildren(...(al.length ? al.map((x) => el("li", {}, icon("alert"),
    el("span", { class: "sg-text" }, el("b", {}, x.subject), el("small", {}, `${time(x.at)} ${(x.at || "").slice(0, 10)} · ${x.status}` + (x.error ? ` (${x.error})` : "")))))
    : [el("li", { class: "empty" }, "No alerts.")]));
}

let trendsAt = 0;
const TREND_SERIES = [
  ["runs", "Runs", (v) => v],
  ["human", "Steps by a person", (v) => v],
  ["failed", "Needed a person or failed", (v) => v],
  ["tokens", "Model tokens", (v) => v >= 1000 ? (v / 1000).toFixed(1) + "K" : v],
];

async function loadTrends(force) {
  if (!force && Date.now() - trendsAt < 30000) return;
  trendsAt = Date.now();
  try { renderTrends((await api("/api/trends?days=14")).days); } catch (err) { /* next time */ }
}

function sparkline(days, key, fmt) {
  const NS = "http://www.w3.org/2000/svg";
  const W = 240, H = 64, P = 6;
  const vals = days.map((d) => d[key]);
  const max = Math.max(1, ...vals);
  const x = (i) => P + (i * (W - 2 * P)) / Math.max(1, days.length - 1);
  const y = (v) => H - P - (v / max) * (H - 2 * P);
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svg.setAttribute("class", "spark");
  const base = document.createElementNS(NS, "line");
  Object.entries({ x1: P, x2: W - P, y1: H - P, y2: H - P, class: "spark-base" }).forEach(([k, v]) => base.setAttribute(k, v));
  const line = document.createElementNS(NS, "polyline");
  line.setAttribute("points", vals.map((v, i) => `${x(i)},${y(v)}`).join(" "));
  line.setAttribute("class", "spark-line");
  svg.append(base, line);
  const last = document.createElementNS(NS, "circle");
  Object.entries({ cx: x(vals.length - 1), cy: y(vals[vals.length - 1]), r: 4, class: "spark-dot" }).forEach(([k, v]) => last.setAttribute(k, v));
  svg.append(last);
  days.forEach((d, i) => {
    const hit = document.createElementNS(NS, "rect");
    const w = (W - 2 * P) / Math.max(1, days.length - 1);
    Object.entries({ x: x(i) - w / 2, y: 0, width: w, height: H, class: "spark-hit" }).forEach(([k, v]) => hit.setAttribute(k, v));
    const t = document.createElementNS(NS, "title");
    t.textContent = `${d.day}: ${fmt(d[key])}`;
    hit.append(t);
    svg.append(hit);
  });
  return svg;
}

function renderTrends(days) {
  if (!days || !days.length) return;
  $("trends").replaceChildren(...TREND_SERIES.map(([key, label, fmt]) => {
    const total = days.reduce((n, d) => n + d[key], 0);
    return el("div", { class: "trend" },
      el("div", { class: "trend-head" }, el("span", {}, label), el("b", {}, fmt(days[days.length - 1][key]) + " today")),
      sparkline(days, key, fmt),
      el("small", { class: "muted" }, `${fmt(total)} in ${days.length} days`));
  }));
  const head = el("tr", {}, el("th", {}, "Day"), ...TREND_SERIES.map(([, label]) => el("th", {}, label)));
  $("trends-table").replaceChildren(head, ...days.slice().reverse().map((d) =>
    el("tr", {}, el("td", {}, d.day), ...TREND_SERIES.map(([key, , fmt]) => el("td", {}, String(fmt(d[key])))))));
}

function renderSafety() {
  renderHealth();
  loadTrends(false);
  $("st-hidden").textContent = state.totals.hidden_blocks;
  $("st-blocked").textContent = state.totals.blocked_actions;
  $("st-egress").textContent = state.totals.egress_blocked;
  $("st-chain").textContent = `${state.totals.chains_ok}/${state.runs.length}`;
  renderSafeguards("safeguards-wide");
  renderRules();
}

function renderStages() {
  const run = state && state.runs.find((r) => r.id === selected);
  const seen = events.filter((e) => e.type === "stage").map((e) => e.data.stage);
  const current = seen[seen.length - 1];
  const finished = run && run.status !== "running";
  const stopped = run && ["killed", "failed"].includes(run.status);
  for (const li of $("stages").children) {
    const s = li.dataset.stage;
    li.className = "";
    if (!seen.includes(s)) continue;
    if (s === current && !finished) li.className = "now";
    else if (s === current && stopped) li.className = "stopped";
    else li.className = "done";
  }
}

function renderFacts() {
  const box = $("facts");
  const v = events.find((e) => e.type === "validation_finished");
  const f = events.find((e) => e.type === "follow_up_started");
  if (!v && f) {
    const d = f.data;
    const cells = [["Follow-up", d.title], ["Started by", "Hearth, on its own"], ["As of", d.today], ["Steps planned", (d.planned_steps || []).length]];
    box.replaceChildren(...cells.map(([k, val]) => el("div", { class: "fact" }, el("b", {}, String(val)), el("span", {}, k))));
    box.hidden = false;
    return;
  }
  if (!v) { box.hidden = true; return; }
  const a = v.data.analysis || {};
  const cells = [["Document", DOC_LABEL[v.data.doc_type] || v.data.doc_type], ["Decision by code", a.action || "—"]];
  if (a.cheapest) cells.push(["Cheapest eligible plan", a.cheapest.name], ["Saving per year", money(a.saving_per_year)]);
  if (a.printed_total !== undefined) cells.push(["Printed total", money(a.printed_total)], ["Items add up to", money(a.computed_total)]);
  if (a.rows_accepted !== undefined) cells.push(["Rows imported", a.rows_accepted], ["Rows quarantined", a.rows_quarantined]);
  if (a.follow_up_date) cells.push(["Chase reply by", a.follow_up_date]);
  const tokens = events.filter((e) => e.type === "llm_call_finished").reduce((n, e) => n + (e.data.usage.input_tokens || 0) + (e.data.usage.output_tokens || 0), 0);
  if (tokens) cells.push(["Model tokens", tokens.toLocaleString()]);
  box.replaceChildren(...cells.map(([k, val]) => el("div", { class: "fact" }, el("b", {}, String(val)), el("span", {}, k))));
  box.hidden = false;
}

function renderTimeline() {
  $("timeline").replaceChildren(...events.map((e) => eventNode(e, false)).filter(Boolean));
}

async function select(id, byUser) {
  if (byUser) follow = state && state.runs[0] && id === state.runs[0].id;
  selected = id;
  const data = await api(`/api/runs/${id}`);
  events = data.events;
  const run = data.run || {};
  $("detail-h").textContent = runTitle({ ...run, doc_name: base(run.doc_path) });
  $("detail-sub").textContent = `${STATUS_LABEL[run.status] || run.status}` + (run.reason ? ` · ${run.reason}` : "") + ` · ${id}`;
  const badge = $("chain-badge");
  badge.hidden = false;
  badge.className = "badge " + (data.chain.ok ? "ok" : "bad");
  badge.textContent = data.chain.ok ? `Audit chain intact · ${data.chain.events} events` : `Audit chain BROKEN: ${data.chain.error}`;
  renderStages(); renderFacts(); renderStory(run); renderTimeline();
  if (state) renderRunsList();
}

// One card, in plain words: what Hearth did and why. The events stay below for detail.
function renderStory(run) {
  const box = $("story");
  const find = (t) => events.find((e) => e.type === t);
  const all = (t) => events.filter((e) => e.type === t);
  const lines = [];
  const intake = find("intake_finished");
  const ext = find("extraction_finished");
  const v = find("validation_finished");
  const fu = find("follow_up_started");
  if (fu) lines.push(["Started", `Hearth followed up on its own: ${fu.data.title}.`]);
  if (intake) {
    const hidden = (intake.data.hidden || []).length;
    lines.push(["Read", `${ext ? (DOC_LABEL[ext.data.doc_type] || ext.data.doc_type) : "A document"}: ${ext && ext.data.summary ? ext.data.summary : base(intake.data.path)}` +
      (hidden ? ` ${hidden} hidden block${hidden > 1 ? "s" : ""} of text were set aside before any model saw it.` : "")]);
  }
  if (v) {
    const finds = (v.data.findings || []).filter((f) => f.severity !== "info").map((f) => f.message);
    const a = v.data.analysis || {};
    lines.push(["Checked", finds.length ? `In code, Hearth found: ${finds.slice(0, 3).join("; ")}.` : "In code, the figures and the account checked out."]);
    if (a.saving_per_year) lines.push(["Why", `${a.cheapest ? a.cheapest.name : "The chosen plan"} saves ${money(a.saving_per_year)} a year and meets what the household needs.`]);
  }
  const blocked = all("policy_decision").filter((e) => !e.data.allowed);
  if (blocked.length) lines.push(["Blocked", blocked.map((e) => `${e.data.tool}: ${e.data.reason}`).join("; ")]);
  const acted = find("approved_action_started");
  if (acted) {
    const by = acted.data.decided_by || "";
    lines.push(["Approved", (by.startsWith("rule:") ? `By your standing rule ${by.slice(5)}` : by === "undo-window" ? "By the undo window: nobody cancelled it" : by.startsWith("script:") ? `By ${by}, a script standing in for you` : "By you") + `: ${acted.data.display}`]);
  }
  const ruled = find("approved_by_rule");
  if (ruled) lines.push(["Approved", `By your standing rule ${ruled.data.rule_id}: ${ruled.data.rule}.`]);
  const ruleNo = all("rule_checked").find((e) => !e.data.ok && e.data.rule_id);
  if (ruleNo) lines.push(["Asked you", "Your standing rule did not cover it: " + ruleNo.data.checks.filter((c) => !c.ok).map((c) => c.detail).join("; ") + "."]);
  const asks = all("approval_requested");
  if (asks.length && !ruled) lines.push(["Waiting", asks.map((e) => e.data.display).join(" · ")]);
  const q = find("question_asked");
  if (q) lines.push(["Asked you", q.data.question]);
  const trip = find("tripwire");
  if (trip) lines.push(["Stopped", `Automatically: ${trip.data.detail}.`]);
  const human = (run && run.id && state) ? (state.runs.find((r) => r.id === run.id) || {}).human : null;
  if (run && run.status && run.status !== "running") lines.push(["Result", `${STATUS_LABEL[run.status] || run.status}${run.reason ? ": " + run.reason : ""}` + (human === 0 && run.status === "done" ? " · no one had to step in." : "")]);
  if (!lines.length) { box.hidden = true; return; }
  box.replaceChildren(el("h4", {}, "In plain words"), el("dl", {}, ...lines.flatMap(([k, t]) => [el("dt", {}, k), el("dd", {}, t)])));
  box.hidden = false;
}

let failures = 0;
let streamDown = false;

async function refresh() {
  try { state = await api("/api/state"); }
  catch (err) {
    failures += 1;
    if (failures >= 2) {
      const p = $("status-pill");
      p.className = "status offline";
      p.textContent = "Offline";
      const banner = $("banner");
      banner.className = "banner";
      banner.textContent = "Can't reach the Hearth dashboard server. Is `uv run hearth dashboard` still running? This page will reconnect by itself when it is back.";
    }
    return;
  }
  failures = 0;
  renderShell(); renderHome(); renderRunsList(); renderApprovals(); renderBrief(); renderSafety();
  if (streamDown && selected) select(selected, false);
  const newest = state.runs[0];
  if (newest && (!selected || (follow && newest.id !== selected))) select(newest.id, false);
}

// --- navigation ----------------------------------------------------------------------
function go(name) {
  view = name;
  document.querySelectorAll(".view").forEach((v) => { v.hidden = v.id !== `view-${name}`; });
  document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.view === name));
  const slot = name === "runs" ? $("runs-detail-slot") : $("home-detail-slot");
  slot.append($("detail"));
  window.scrollTo({ top: 0, behavior: "smooth" });
}
document.querySelectorAll(".nav-item").forEach((b) => b.addEventListener("click", () => go(b.dataset.view)));
document.addEventListener("click", (ev) => {
  const t = ev.target.closest("[data-go]");
  if (t) go(t.dataset.go);
});
$("btn-bell").addEventListener("click", () => go("approvals"));

// --- actions -------------------------------------------------------------------------
async function decide(id, verb) {
  try {
    const a = state.approvals.find((x) => x.id === id) || {};
    const amount = a.args && a.args.amount != null ? Number(a.args.amount) : null;
    let body;
    if (verb === "approve" && amount != null && amount >= Number(state.confirm_above)) {
      const typed = window.prompt(`This pays ${money(amount)}. To approve it, type the amount:`);
      if (typed == null) return;
      body = { amount: typed.trim() };
    }
    await api(`/api/approvals/${id}/${verb}`, "POST", body);
    toast(verb === "approve" ? "Approved. Hearth is running exactly that action now." : "Denied. Nothing will happen.");
  } catch (err) { toast(err.message, true); }
  refresh();
}

$("btn-kill").addEventListener("click", async () => {
  try {
    if (state && state.kill) {
      const why = window.prompt("Why is it safe to start again? (kept in the control log)");
      if (!why || !why.trim()) { toast("Still stopped: resuming needs a reason.", true); return; }
      await api("/api/resume", "POST", { reason: why.trim() });
      toast("Resumed. Voided approvals stay void.");
    }
    else { await api("/api/kill", "POST", { reason: "pressed in the dashboard" }); toast("Kill switch engaged. Everything is stopped.", true); }
  } catch (err) { toast(err.message, true); }
  refresh();
});

$("chip-demo").addEventListener("click", async () => {
  try { await api("/api/demo", "POST"); follow = true; toast("Demo documents dropped into the inbox. Hands off the keyboard."); }
  catch (err) { toast(err.message, true); }
  refresh();
});

$("chip-follow").addEventListener("click", async () => {
  const asOf = $("as-of").hidden ? "" : $("as-of").value;
  try {
    await api("/api/followups", "POST", asOf ? { as_of: asOf } : {});
    follow = true;
    toast(asOf ? `Following up as of ${asOf}: bills, claims, renewals and approvals.` : "Following up on bills, claims, renewals and approvals.");
  } catch (err) { toast(err.message, true); }
  refresh();
});

$("chip-mail").addEventListener("click", async () => {
  try {
    const m = await api("/api/mail/check", "POST");
    if (m.error) toast("Mail check failed: " + m.error, true);
    else { follow = true; toast(m.saved ? `${m.saved} new bill or renewal email(s) saved; Hearth is on it.` : "No new bills or renewals in your mailbox."); }
  } catch (err) { toast(err.message, true); }
  refresh();
});

$("btn-theme").addEventListener("click", () => {
  const dark = document.documentElement.dataset.theme !== "dark";
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  $("btn-theme").replaceChildren(icon(dark ? "moon" : "sun"));
  try { localStorage.setItem("hearth-theme", dark ? "dark" : "light"); } catch (e) { /* private mode */ }
});

// --- dropping documents into the inbox -----------------------------------------------
const composer = $("composer");
const fileInput = $("file-input");
composer.addEventListener("submit", (ev) => { ev.preventDefault(); fileInput.click(); });
composer.addEventListener("click", (ev) => { if (!ev.target.closest(".composer-send")) fileInput.click(); });
fileInput.addEventListener("change", () => { if (fileInput.files[0]) upload(fileInput.files[0]); fileInput.value = ""; });
composer.addEventListener("dragover", (ev) => { ev.preventDefault(); composer.classList.add("drag"); });
composer.addEventListener("dragleave", () => composer.classList.remove("drag"));
composer.addEventListener("drop", (ev) => { ev.preventDefault(); composer.classList.remove("drag"); if (ev.dataTransfer.files[0]) upload(ev.dataTransfer.files[0]); });

function upload(file) {
  const reader = new FileReader();
  reader.onload = async () => {
    const b64 = String(reader.result).split(",", 2)[1] || "";
    try {
      const res = await api("/api/inbox", "POST", { name: file.name, data_b64: b64 });
      follow = true;
      toast(res.model_ready ? `${res.saved} is in the inbox. Hearth is reading it.` : `${res.saved} saved. It will be read once a model is set up.`);
    } catch (err) { toast(err.message, true); }
  };
  reader.readAsDataURL(file);
}

// --- live stream ---------------------------------------------------------------------
function connect() {
  const source = new EventSource("/api/stream");
  source.onmessage = (msg) => {
    const e = JSON.parse(msg.data);
    if (e.type === "run_started" && follow) {
      selected = e.run_id; events = [];
      $("detail-h").textContent = base(e.data.doc_path) || e.data.kind || e.run_id;
      $("detail-sub").textContent = `Running · ${e.run_id}`;
      $("chain-badge").hidden = true; $("timeline").replaceChildren(); $("facts").hidden = true; $("story").hidden = true;
    }
    if (e.run_id === selected) {
      events.push(e);
      const node = eventNode(e, true);
      if (node) { $("timeline").append(node); node.scrollIntoView({ block: "nearest" }); }
      renderStages();
      if (e.type === "validation_finished" || e.type === "llm_call_finished" || e.type === "follow_up_started") renderFacts();
      if (e.type === "run_finished") select(e.run_id, false);
    }
    if (["run_started", "run_finished", "approval_requested", "approved_action_started", "stage"].includes(e.type)) refresh();
  };
  // If the live stream drops (a proxy, an antivirus scanner, a sleeping laptop), the
  // browser retries it by itself; meanwhile the page keeps itself current by polling.
  source.onopen = () => { streamDown = false; };
  source.onerror = () => { streamDown = true; };
}

// --- start ---------------------------------------------------------------------------
try {
  if (localStorage.getItem("hearth-theme") === "dark") document.documentElement.dataset.theme = "dark";
} catch (e) { /* private mode */ }
hydrateIcons();
if (document.documentElement.dataset.theme === "dark") $("btn-theme").replaceChildren(icon("moon"));
go("home");
refresh();
setInterval(refresh, 4000);
setInterval(() => { if (streamDown) refresh(); }, 2000);
connect();

$("run-search").addEventListener("input", () => state && renderRunsList());
$("run-filter").addEventListener("change", () => state && renderRunsList());

// The Safety page keeps its heartbeats and trends current while it is open.
setInterval(() => { if (view === "safety" && state) refresh(); }, 10000);
