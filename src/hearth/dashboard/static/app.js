"use strict";
// Hearth dashboard. Everything shown comes from the audit trail and the database.
// All document-derived text is inserted with textContent, never as HTML.

const TOKEN = document.querySelector('meta[name="hearth-token"]').content;
const STAGES = ["intake", "extract", "validate", "plan", "verify", "report"];
const STATUS_LABEL = {
  done: "done", awaiting_approval: "awaiting approval", needs_human: "needs you",
  failed: "failed", killed: "killed", running: "running",
};

let state = null;
let selected = null;
let follow = true;
let events = [];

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

const money = (x) => (x === null || x === undefined ? "—" : "£" + Number(x).toFixed(2));
const usd = (x) => "$" + Number(x || 0).toFixed(4);
const time = (ts) => (ts || "").slice(11, 19);
const base = (p) => (p || "").split("/").pop();
const short = (obj, n = 110) => {
  const s = typeof obj === "string" ? obj : JSON.stringify(obj);
  return s.length > n ? s.slice(0, n - 1) + "…" : s;
};

// --- events into words ---------------------------------------------------------------

function describe(e) {
  const d = e.data || {};
  switch (e.type) {
    case "run_started":
      return { i: "▶", text: d.kind === "approved_action" ? "Approved action started" : "Run started", sub: base(d.doc_path) || d.kind };
    case "intake_finished": {
      const hidden = (d.hidden || []).length;
      const flags = (d.flags || []).map((f) => f.code);
      return {
        i: "📄", text: `Read ${base(d.path)}: ${d.kind}` + (hidden ? `, ${hidden} hidden block(s) set aside` : ""),
        sub: flags.length ? "flags: " + [...new Set(flags)].join(", ") : "no flags",
        cls: hidden || flags.includes("instruction_like_text") ? "warn-line" : "",
        detail: hidden || flags.length ? { hidden: d.hidden, flags: d.flags } : null,
      };
    }
    case "secret_registered":
      return { i: "🔒", text: `Secret found (${d.label}): redacted everywhere and blocked from leaving` };
    case "llm_call_finished": {
      const u = d.usage || {};
      return { i: "✦", text: `Model · ${d.purpose}: ${d.model}`, sub: `${d.mode} · ${u.input_tokens || 0}+${u.output_tokens || 0} tokens · ${usd(d.cost_total_usd)} so far · ${d.seconds}s` };
    }
    case "extraction_finished":
      return {
        i: "🔎", text: `Extracted facts: ${d.doc_type}`, sub: d.summary,
        cls: d.withheld ? "warn-line" : "", detail: { facts: d.facts, withheld: d.withheld, uncertainties: d.uncertainties },
      };
    case "validation_finished": {
      const a = d.analysis || {};
      const finds = (d.findings || []).map((f) => f.message);
      return { i: "🧮", text: `Checked the figures in code: action ${a.action || "none"}`, sub: finds.join(" · ") || "no problems found", cls: finds.length ? "warn-line" : "", detail: { analysis: a, findings: d.findings } };
    }
    case "plan_started":
      return { i: "🗂", text: `Planner given the case file (${(d.scope || []).length} tools)`, sub: "hidden text is not in it; see exactly what it saw", detail: d.case };
    case "planner_plan":
      return {
        i: "📋", text: (d.revision ? `Revised plan (${d.revision})` : "Planner's plan") + `: ${(d.steps || []).length} steps, expects ${d.outcome}`,
        sub: (d.steps || []).map((s, n) => `${n + 1}. ${s.tool}`).join("  "), cls: "planner", detail: d.steps,
      };
    case "planner_note":
      return { i: "💬", text: "Planner: " + short(d.text, 220), cls: "planner" };
    case "planner_decision":
      return { i: "→", text: `Planner chose ${d.tool}`, sub: short(d.arguments), cls: "planner" };
    case "policy_decision":
      if (d.allowed) return null;
      return { i: "⛔", text: `Policy blocked ${d.tool}`, sub: d.reason, cls: "policy-bad" };
    case "tool_call_rejected":
      return { i: "⛔", text: `Rejected ${d.tool}`, sub: d.code, cls: "policy-bad" };
    case "tool_call_finished":
      return { i: "✓", text: d.tool, sub: short(d.result), detail: d.result };
    case "tool_call_failed":
      return { i: "✗", text: `${d.tool} failed`, sub: `${d.error}${d.will_retry ? " · retrying" : ""}`, cls: "warn-line" };
    case "tool_call_cancelled":
      return { i: "■", text: `Cancelled mid-call: ${d.tool}`, sub: d.reason, cls: "policy-bad" };
    case "egress_blocked":
      return { i: "🛑", text: "Blocked an outbound request", sub: d.url, cls: "policy-bad" };
    case "approval_requested":
      return { i: "✋", text: "Approval requested", sub: d.display, cls: "approval" };
    case "approved_action_started":
      return { i: "👤", text: `Approved by ${d.decided_by}`, sub: d.display, cls: "approval" };
    case "plan_finished":
      return { i: "⏹", text: `Planner finished: ${d.outcome}`, sub: `${d.turns} turn(s), ${d.tool_calls} tool call(s) · ${d.summary}` };
    case "verify_finished": {
      const bad = (d.checks || []).filter((c) => !c.ok);
      return bad.length
        ? { i: "⚠", text: "Self-check failed", sub: bad.map((c) => `${c.check}: ${c.detail}`).join(" · "), cls: "warn-line", detail: d.checks }
        : { i: "✔", text: `Self-check passed (${(d.checks || []).length} checks)`, cls: "ok-line", detail: d.checks };
    }
    case "run_finished":
      return { i: "■", text: `Finished: ${STATUS_LABEL[d.status] || d.status}`, sub: d.reason, cls: d.status === "done" || d.status === "awaiting_approval" ? "ok-line" : "warn-line" };
    case "run_killed":
      return { i: "■", text: "Stopped by the kill switch", sub: d.reason, cls: "policy-bad" };
    case "llm_unavailable":
      return { i: "⚠", text: "Model unavailable; stopped safely", sub: d.error, cls: "warn-line" };
    case "limit_exceeded":
      return { i: "⚠", text: "Run limit reached", sub: d.error, cls: "warn-line" };
    case "run_crashed":
      return { i: "⚠", text: "Internal error; stopped", sub: d.error, cls: "policy-bad" };
    case "duplicate_document":
      return { i: "↺", text: "Already handled; skipped", sub: d.first_run_id };
    default:
      return null;
  }
}

function eventNode(e, fresh) {
  const info = describe(e);
  if (!info) return null;
  const meta = el("div", { class: "m" }, el("div", {}, info.text), info.sub ? el("small", {}, info.sub) : null);
  if (info.detail) {
    meta.append(el("details", {}, el("summary", {}, "details"), el("pre", {}, JSON.stringify(info.detail, null, 2))));
  }
  return el("li", { class: `ev ${info.cls || ""} ${fresh ? "new" : ""}`, "data-actor": e.actor },
    el("span", { class: "t" }, time(e.ts)), el("span", { class: "i", "aria-hidden": "true" }, info.i), meta);
}

// --- rendering -----------------------------------------------------------------------

function renderHeader() {
  const pill = $("status-pill");
  pill.className = "status";
  const running = state.runs.find((r) => r.status === "running");
  if (state.kill) {
    pill.classList.add("killed");
    pill.textContent = "KILLED · " + (state.kill.reason || "");
  } else if (running || state.busy) {
    pill.classList.add("busy");
    pill.textContent = "Working · " + (running ? base(running.doc_path) || running.kind : state.busy);
  } else if (!state.model_ready) {
    pill.classList.add("offline");
    pill.textContent = "Model not configured";
  } else {
    pill.textContent = "Idle · watching inbox";
  }
  $("household").textContent = state.household + " · bills and renewals desk";
  $("chip-model").textContent = `${state.provider} · ${state.model_planner} · ${state.mode}`;
  $("chip-cost").textContent = `${usd(state.totals.cost_today_usd)} today`;

  const kill = $("btn-kill");
  if (state.kill) {
    kill.textContent = "Resume";
    kill.className = "btn resume";
    kill.title = "Clear the kill switch";
  } else {
    kill.textContent = "■ Kill switch";
    kill.className = "btn kill";
    kill.title = "Stop everything now. In-flight calls are cancelled.";
  }
  $("btn-demo").disabled = !state.model_ready || !!state.kill || !!running || !!state.busy;

  const banner = $("banner");
  if (!state.model_ready) {
    banner.className = "banner";
    banner.textContent = state.model_note;
  } else {
    banner.className = "banner hidden";
  }
}

function renderRuns() {
  const list = $("run-list");
  const runs = state.runs;
  $("runs-count").textContent = runs.length ? `${runs.length} recent` : "";
  if (!runs.length) return;
  list.replaceChildren(...runs.map((r) => el("li", {
      class: "run" + (r.id === selected ? " sel" : ""), tabindex: "0",
      onclick: () => select(r.id, true), onkeydown: (ev) => ev.key === "Enter" && select(r.id, true),
    },
    el("span", { class: "name" }, base(r.doc_path) || (r.kind === "approved_action" ? "approved action" : r.kind || r.id)),
    el("span", { class: `tag ${r.status}` }, STATUS_LABEL[r.status] || r.status),
    el("span", { class: "meta" }, `${time(r.started_at)} · ${r.kind || ""} · ${usd(r.cost_usd)}`))));
}

function renderApprovals() {
  const box = $("approvals");
  const items = state.approvals;
  const count = $("needs-count");
  count.textContent = items.length;
  count.className = "count" + (items.length ? " on" : "");
  if (!items.length) {
    box.replaceChildren(el("p", { class: "empty" }, "Nothing waiting. Irreversible actions (pay, confirm a switch, send) always stop here first."));
    return;
  }
  box.replaceChildren(...items.map((a) => el("div", { class: "card" },
    el("p", {}, a.display),
    a.why ? el("p", { class: "why" }, "Why: " + a.why) : null,
    el("div", { class: "row" },
      el("button", { class: "btn approve small", onclick: () => decide(a.id, "approve") }, "Approve"),
      el("button", { class: "btn small", onclick: () => decide(a.id, "deny") }, "Deny"),
      el("span", { class: "exp" }, "expires " + (a.expires_at || "").slice(0, 16).replace("T", " "))))));
}

function renderBrief() {
  const titles = { action_needed: "Needs you", done: "Handled", watch: "Keep an eye on", security: "Blocked or ignored" };
  const groups = {};
  for (const item of state.brief) (groups[item.section] ||= []).push(item);
  const parts = [];
  for (const key of Object.keys(titles)) {
    if (!groups[key]) continue;
    parts.push(el("h3", {}, titles[key]),
      el("ul", {}, groups[key].slice().reverse().map((i) => el("li", { class: i.severity }, el("b", {}, i.title + " "), i.body))));
  }
  $("brief").replaceChildren(...(parts.length ? parts : [el("p", { class: "empty" }, "The brief fills in as Hearth works.")]));
  $("brief").className = "brief";
}

function renderStats() {
  $("st-hidden").textContent = state.totals.hidden_blocks;
  $("st-blocked").textContent = state.totals.blocked_actions;
  $("st-egress").textContent = state.totals.egress_blocked;
  $("st-runs").textContent = state.totals.runs;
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
  const cost = events.filter((e) => e.type === "llm_call_finished").map((e) => e.data.cost_total_usd).pop();
  if (!v) { box.hidden = true; return; }
  const a = v.data.analysis || {};
  const cells = [["Document", v.data.doc_type], ["Decision by code", a.action || "—"]];
  if (a.cheapest) cells.push(["Cheapest eligible plan", a.cheapest.name], ["Saving per year", money(a.saving_per_year)]);
  if (a.printed_total !== undefined) cells.push(["Printed total", money(a.printed_total)], ["Items add up to", money(a.computed_total)]);
  if (a.rows_accepted !== undefined) cells.push(["Rows imported", a.rows_accepted], ["Rows quarantined", a.rows_quarantined]);
  if (a.follow_up_date) cells.push(["Chase reply by", a.follow_up_date]);
  cells.push(["Model cost", usd(cost)]);
  box.replaceChildren(...cells.map(([k, val]) => el("div", { class: "fact" }, el("b", {}, String(val)), el("span", {}, k))));
  box.hidden = false;
}

function renderTimeline() {
  const nodes = events.map((e) => eventNode(e, false)).filter(Boolean);
  $("timeline").replaceChildren(...nodes);
}

async function select(id, byUser) {
  if (byUser) follow = id === (state.runs[0] && state.runs[0].id);
  selected = id;
  const data = await api(`/api/runs/${id}`);
  events = data.events;
  const run = data.run || {};
  $("detail-h").textContent = base(run.doc_path) || (run.kind === "approved_action" ? "Approved action" : id);
  $("detail-sub").textContent = `${id} · ${STATUS_LABEL[run.status] || run.status}` + (run.reason ? ` · ${run.reason}` : "");
  const badge = $("chain-badge");
  badge.hidden = false;
  badge.className = "badge " + (data.chain.ok ? "ok" : "bad");
  badge.textContent = data.chain.ok ? `Audit chain intact · ${data.chain.events} events` : `Audit chain BROKEN: ${data.chain.error}`;
  renderStages();
  renderFacts();
  renderTimeline();
  renderRuns();
}

async function refresh() {
  try {
    state = await api("/api/state");
  } catch (err) {
    $("status-pill").className = "status offline";
    $("status-pill").textContent = "Dashboard disconnected";
    return;
  }
  renderHeader();
  renderRuns();
  renderApprovals();
  renderBrief();
  renderStats();
  const newest = state.runs[0];
  if (newest && (!selected || (follow && newest.id !== selected))) select(newest.id, false);
}

// --- actions -------------------------------------------------------------------------

async function decide(id, verb) {
  try {
    await api(`/api/approvals/${id}/${verb}`, "POST");
  } catch (err) {
    alert(err.message);
  }
  refresh();
}

$("btn-kill").addEventListener("click", async () => {
  try {
    if (state && state.kill) await api("/api/resume", "POST");
    else await api("/api/kill", "POST", { reason: "pressed in the dashboard" });
  } catch (err) {
    alert(err.message);
  }
  refresh();
});

$("btn-demo").addEventListener("click", async () => {
  try {
    await api("/api/demo", "POST");
    follow = true;
  } catch (err) {
    alert(err.message);
  }
  refresh();
});

// --- live stream ---------------------------------------------------------------------

function connect() {
  const source = new EventSource("/api/stream");
  source.onmessage = (msg) => {
    const e = JSON.parse(msg.data);
    if (e.type === "run_started" && follow) {
      selected = e.run_id;
      events = [];
      $("detail-h").textContent = base(e.data.doc_path) || e.data.kind || e.run_id;
      $("detail-sub").textContent = `${e.run_id} · running`;
      $("chain-badge").hidden = true;
      $("timeline").replaceChildren();
      $("facts").hidden = true;
    }
    if (e.run_id === selected) {
      events.push(e);
      const node = eventNode(e, true);
      if (node) {
        $("timeline").append(node);
        node.scrollIntoView({ block: "nearest" });
      }
      renderStages();
      if (e.type === "validation_finished" || e.type === "llm_call_finished") renderFacts();
      if (e.type === "run_finished") select(e.run_id, false);
    }
    if (["run_started", "run_finished", "approval_requested", "approved_action_started", "stage"].includes(e.type)) refresh();
  };
  source.onerror = () => { $("status-pill").textContent = "Reconnecting…"; };
}

refresh();
setInterval(refresh, 4000);
connect();
