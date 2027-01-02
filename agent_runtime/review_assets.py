"""Loopback review assets. Dynamic content is always inserted as text."""

PAGE = '''<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Run review · Horistum</title><link rel="stylesheet" href="/style.css">
</head><body>
<header><div class="bar">
  <div class="brand"><svg aria-hidden="true" width="32" height="32" viewBox="0 0 32 32" fill="none"
    stroke="currentColor" stroke-width="2.5"><path d="M8 8v16M24 8c0 10-16 4-16 16"/>
    <circle cx="8" cy="6" r="3"/><circle cx="24" cy="6" r="3"/><circle cx="8" cy="26" r="3"/></svg>
    <div>Horistum<small>GitOps Agent Control Plane</small></div></div>
  <div id="session" hidden><button id="refresh" type="button">Refresh run</button>
    <button id="disconnect" class="quiet" type="button">Disconnect</button></div>
</div></header>
<main>
<section id="login" class="panel">
  <div class="eyebrow">Local owner review</div>
  <h1>Review a run</h1>
  <p>Inspect a proposed change, check the test results and decide whether the controller may proceed.</p>
  <label for="token">Local review token</label>
  <input id="token" type="password" autocomplete="off" spellcheck="false" maxlength="512">
  <button id="load" class="primary" type="button">Load run</button>
  <p class="muted">Use the token configured on the controller host. It stays in this page's memory until you disconnect or reload.</p>
</section>
<p id="message" role="status" tabindex="-1"></p>
<details id="request-error" hidden><summary>Request details</summary><pre></pre></details>
<div id="overview" hidden>
  <div class="heading">
    <div class="inline"><span id="status" class="tag"></span><span id="context" class="muted"></span></div>
    <h1 id="title"></h1><p id="run-summary"></p><p id="prior-rejection" class="warning"></p>
    <nav aria-label="Review sections"><a href="#changes">Changes</a><a href="#checks">Checks</a>
      <a href="#roles">Roles</a><a href="#result">Git result</a><a href="#history">History</a></nav>
  </div>
  <ul id="warnings" class="warning"></ul>
  <div class="layout">
    <aside aria-label="Owner decision">
      <section class="panel" id="decision">
        <h2 id="decision-title">Next step</h2>
        <p id="check-summary"></p>
        <div id="severe" class="warning"></div>
        <p id="next-description"></p><p id="next-condition" class="muted"></p>
        <div id="primary-actions"></div>
        <div id="terminal" hidden>
          <p>Run this in a second terminal, then refresh this page.</p>
          <pre id="next-command"></pre><button id="copy" type="button">Copy command</button>
        </div>
        <ul id="guidance"></ul>
        <details id="other-actions"><summary>Other owner actions</summary>
          <label for="reason">Optional reason for actions below</label>
          <input id="reason" maxlength="1000" autocomplete="off">
          <div id="actions"></div>
        </details>
      </section>
      <section class="panel" id="result">
        <h2>Git result</h2><dl id="commits"></dl><p id="product-note" class="muted"></p>
        <details id="revisions"><summary>Exact revisions and paths</summary><dl id="product"></dl></details>
      </section>
      <section class="panel">
        <h2>Run details</h2><dl id="health"></dl>
        <details><summary>Decision identity</summary><dl id="identity"></dl></details>
        <details><summary>Model usage</summary><dl id="usage"></dl>
          <p class="muted">Reservations can include uncertain outcomes. Token counts are provider reports, not billing records.</p>
        </details>
      </section>
    </aside>
    <div class="content">
      <section id="diagnostic-panel" class="panel" hidden>
        <h2>Why it stopped</h2><p id="diagnostic-message"></p>
        <details><summary id="diagnostic-meta"></summary><pre id="diagnostic-details"></pre></details>
      </section>
      <section class="panel" id="changes">
        <div class="inline"><h2 id="change-title">Proposed changes</h2><span class="muted" id="range"></span></div>
        <p id="description"></p><div id="work-plan"></div>
        <pre id="diff" aria-label="Exact Git diff" tabindex="0"></pre>
      </section>
      <section class="panel" id="checks"><h2>Verification</h2><div id="evidence"></div></section>
      <section class="panel" id="roles"><h2>Role reports</h2><div id="findings"></div></section>
      <section class="panel" id="history">
        <h2>Run history</h2><div id="attempts"></div>
        <details><summary>Owner decisions</summary><ol id="owner-history"></ol></details>
        <details><summary>Workflow and recent transitions</summary>
          <p id="workflow-modifiers"></p><ol id="workflow" class="route"></ol><p id="workflow-note"></p>
          <p id="timeline-note" class="muted"></p><ol id="timeline"></ol></details>
        <details><summary>Diagnostic history</summary>
          <p class="muted">These events may already be resolved.</p><div id="diagnostic-history"></div></details>
        <details id="raw"><summary>Complete decision JSON</summary><pre id="document"></pre></details>
        <p id="observation-note" class="muted"></p>
      </section>
    </div>
  </div>
</div>
</main><script src="/app.js"></script>
</body></html>'''.encode()


SCRIPT = r'''"use strict";
const el = id => document.getElementById(id);
const replay = document.body.hasAttribute("data-replay");
const text = value => value == null ? "—" : typeof value === "object" ? JSON.stringify(value) : String(value);
const short = sha => sha && sha.slice(0, 10);
const readable = key => key.replaceAll("_", " ").replace(/^./, c => c.toUpperCase());
let generation = 0, shown = null, writing = false;

function node(tag, value, className) {
  const part = document.createElement(tag);
  part.textContent = text(value);
  if (className) part.className = className;
  return part;
}
function facts(id, rows) {
  const target = el(id);
  target.replaceChildren();
  for (const [label, value] of rows) {
    const field = document.createElement("dd");
    field.append(value instanceof Node ? value : text(value));
    target.append(node("dt", label), field);
  }
}
function list(id, rows) {
  const target = el(id);
  target.replaceChildren(...rows.map(value => node("li", value)));
  target.hidden = !rows.length;
}
function details(target, title, value) {
  const box = document.createElement("details");
  box.append(node("summary", title));
  // Large reports are available on demand, without repeated serialization on every refresh.
  box.addEventListener("toggle", () => {
    if (box.open) box.append(node("pre", JSON.stringify(value, null, 2)));
  }, {once: true});
  target.append(box);
}
function revision(sha) {
  if (!sha) return "—";
  const link = node("a", short(sha));
  link.title = sha;
  link.href = "#revisions";
  link.addEventListener("click", () => { el("revisions").open = true; });
  return link;
}
function renderResult(report) {
  const {decision: d, status: s, usage: u} = report, p = s.product;
  const merge = d.merge_sha || s.merge_sha;
  const mergeLabel = !d.merge_sha && s.merge_sha ? "Last merge" : "Merge";
  facts("commits", [["Base", revision(d.base)], ["Candidate", revision(d.head)],
    [mergeLabel, revision(merge)], [p.base_ref, revision(p.base_ref_sha)]]);
  facts("product", [["Source checkout", p.source_checkout], ["Run repository", p.repository],
    ["Base", d.base], ["Candidate", d.head], [mergeLabel, merge], ["Observed branch tip", p.base_ref_sha],
    ...(p.inspection_error ? [["Inspection unavailable", p.inspection_error]] : [])]);
  el("product-note").textContent = p.note;
  facts("health", [["Phase", report.phase_label], ["Risk", d.risk], ["Attempt", d.attempt],
    ["Revision", s.revision], ["Run", s.run_id], ["Updated", s.updated_at]]);
  facts("identity", [["Purpose", d.approval_purpose], ["Binding", d.binding], ["Decision hash", d.decision_hash]]);
  facts("usage", [["Reserved calls", u.reserved_calls], ["Recorded calls", u.recorded_calls],
    ["Not dispatched", u.not_dispatched], ["Unknown outcomes", u.unknown_outcomes],
    ["Without usage", u.calls_without_usage], ["Input bytes", u.recorded_input_bytes], ["CI wait (s)", u.ci_wait_seconds],
    ["Input tokens", u.calls_without_usage === u.recorded_calls ? null : u.reported_tokens?.input_tokens],
    ["Output tokens", u.calls_without_usage === u.recorded_calls ? null : u.reported_tokens?.output_tokens]]);
}
function renderHistory(report) {
  const route = report.workflow;
  el("workflow-modifiers").textContent = route.phases.length ?
    "Risk " + route.risk + " · Graph " + route.level + " · Adaptive " + route.adaptive +
    " · Critical " + route.critical + " · Challenge " + route.challenge +
    (route.risk_gate_return ? " · After risk review " + route.risk_gate_return : "") : "No active item.";
  el("workflow").replaceChildren();
  for (const phase of route.phases) {
    const row = node("li", phase.label + (phase.current ? " · Current" : phase.resume ? " · Resume here" : ""));
    if (phase.current || phase.resume) row.className = "current";
    if (phase.current) row.setAttribute("aria-current", "step");
    el("workflow").append(row);
  }
  el("workflow-note").textContent = route.note;
  el("timeline-note").textContent = report.timeline_note;
  list("timeline", report.timeline.map(row => row.phase + " → " + row.next + " · " + row.status +
    (row.diagnostic_id ? " · " + row.diagnostic_id : "")));
  const history = el("attempts");
  history.replaceChildren();
  for (const item of report.attempts || []) {
    const title = [item.item, "Attempt " + item.attempt, item.status, short(item.merge_sha || item.head)];
    if (item.tests_passed != null) title.push(item.tests_passed + " tests passed");
    details(history, title.filter(Boolean).join(" · "), item);
  }
  if (!history.childElementCount) history.append(node("p", "No archived attempts yet.", "muted"));
  const owners = report.recent_actions.map(row => row.at + " · " + row.action + (row.reason ? " · " + row.reason : ""));
  list("owner-history", owners.length ? owners : ["No owner decisions recorded."]);
  el("diagnostic-history").replaceChildren();
  for (const event of report.diagnostics.events) {
    details(el("diagnostic-history"), [event.at, event.code, event.message].join(" · "), event);
  }
  if (!report.diagnostics.events.length) el("diagnostic-history").append(node("p", "No diagnostic events recorded."));
  el("observation-note").textContent = report.observation_note;
}
function renderRoles(reviews) {
  const target = el("findings");
  target.replaceChildren();
  for (const [role, review] of Object.entries(reviews)) {
    const card = document.createElement("article");
    const heading = node("h3", readable(role));
    heading.append(node("span", review.verdict, "tag"));
    card.append(heading, node("p", review.summary));
    for (const item of review.findings || []) {
      card.append(node("p", [item.severity, item.kind, item.description].join(" · "), "warning"));
    }
    details(card, "Role data", review);
    target.append(card);
  }
  if (!target.childElementCount) target.append(node("p", "No reports for this decision yet.", "muted"));
}
const stages = new Map([
  ["baseline", "Original tests"], ["independent_baseline", "Original code with independent tests"],
  ["candidate_evidence", "Candidate"], ["ci_evidence", "CI checks"],
  ["integration_evidence", "Integration"], ["postmerge_evidence", "Merged revision"],
  ["goal_evidence", "Goal verification"]
]);
function renderChecks(report) {
  const d = report.decision, evidence = d.evidence, target = el("evidence");
  const proof = d.archived ? evidence.postmerge_evidence : evidence.candidate_evidence;
  const summary = el("check-summary");
  summary.replaceChildren();
  if (proof?.passed === true && proof.head && proof.head === (d.archived ? d.merge_sha : d.head)) {
    const tests = proof.junit?.executed_identities?.length;
    const cases = Object.values(proof.cli || {});
    const labels = [];
    if (tests) labels.push(tests + (tests === 1 ? " test passed" : " tests passed"));
    if (cases.length && cases.every(row => row.passed === true)) {
      labels.push(cases.length + (cases.length === 1 ? " CLI check passed" : " CLI checks passed"));
    }
    if (labels.length) {
      const link = node("a", labels.join(" · "));
      link.href = "#checks";
      summary.append(link);
    }
  }
  target.replaceChildren();
  for (const [name, title] of stages) {
    const proof = evidence[name];
    if (!proof) continue;
    const card = document.createElement("article");
    const control = name === "independent_baseline";
    const label = control ? "Control" : proof.passed === true ? "Passed" : proof.passed === false ? "Failed" : "Recorded";
    const heading = node("h3", title);
    heading.append(node("span", label, "tag " + label.toLowerCase()));
    card.append(heading);
    if (proof.head) card.append(node("code", proof.head, "muted"));
    const suite = proof.junit;
    if (suite) {
      const counts = ["executed", "failed", "error", "skipped"].map(k =>
        text(suite[k + "_identities"]?.length) + " " + (k === "error" ? "errors" : k));
      card.append(node("p", counts.join(" · ")));
      for (const test of [...(suite.failed_identities || []), ...(suite.error_identities || [])].slice(0, 10)) {
        card.append(node("code", test, "warning"));
      }
    }
    if (control) card.append(node("p", report.evidence_summaries[name], "muted"));
    const cases = Object.entries(proof.cli || {});
    if (cases.length) {
      const row = node("div", "CLI", "inline");
      for (const [key, result] of cases.slice(0, 20)) {
        row.append(node("span", key + (result.passed ? " passed" : " failed"), result.passed ? "passed" : "failed"));
      }
      card.append(row);
    }
    details(card, "Exact observations", proof);
    target.append(card);
  }
  for (const [key, proof] of Object.entries(evidence)) {
    if (!stages.has(key)) details(target, readable(key) + " · " + report.evidence_summaries[key], proof);
  }
  if (!target.childElementCount) target.append(node("p", "No verification recorded for this decision yet.", "muted"));
}
function renderChanges(d, diff) {
  const plan = d.approval_purpose === "work-plan";
  el("change-title").textContent = d.archived ? "Archived candidate" : plan ? "Work plan" : "Proposed changes";
  el("description").textContent = d.item?.description || "";
  el("range").textContent = d.base && d.head ? short(d.base) + " → " + short(d.head) : "";
  el("work-plan").replaceChildren();
  if (plan) el("work-plan").append(node("pre", JSON.stringify(d.work_plan, null, 2)));
  const target = el("diff");
  target.hidden = plan && !diff;
  target.replaceChildren();
  if (!diff) {
    target.textContent = "No committed difference from the base revision.";
    return;
  }
  // Keep the entire diff readable even when line-by-line decoration would create too many nodes.
  const rows = diff.length <= 500000 ? diff.split("\n", 5001) : null;
  if (!rows || rows.length > 5000) {
    target.textContent = diff;
    return;
  }
  const lines = document.createDocumentFragment();
  for (const [index, line] of rows.entries()) {
    const style = /^(diff --git |@@ )/.test(line) ? "hunk" :
      line.startsWith("+") ? "add" : line.startsWith("-") ? "remove" : "";
    lines.append(node("span", index + 1 === rows.length ? line : line + "\n", style));
  }
  target.append(lines);
}
function renderActions(report) {
  const d = report.decision, next = report.next_action, terminal = ["CANCELLED", "COMPLETED"].includes(d.status);
  const primary = el("primary-actions"), others = el("actions");
  primary.replaceChildren();
  others.replaceChildren();
  el("severe").replaceChildren();
  if (d.approval_findings.length) {
    details(el("severe"), "Severe findings recorded for this item", d.approval_findings);
  }
  el("decision-title").textContent = terminal ? "Run closed" : d.approvable ? "Your decision" : "Next step";
  const repair = replay && !d.paused && d.status === "BLOCKED_POLICY" &&
    report.actions.some(row => row.id === "replan" && row.enabled);
  let description = next?.description || (terminal ? "No further action is required." : "Check the cause before choosing an action.");
  let condition = next?.condition || "";
  if (repair) {
    description = "Replan to send the rejection back to the recorded developer.";
    condition = "The pilot will test a revised proposal. Nothing merges without your approval.";
  } else if (report.resume_command) {
    description = "Resume the controller to advance to the next stop.";
    condition = "This can run tests, publish changes and reserve model calls within the authorized budget.";
  } else if (d.approvable) {
    description = d.approval_purpose === "work-plan" ?
      "Review the plan and scope. Authorizing work still requires a separate merge decision." :
      "Review the diff, tests and role reports for candidate " + short(d.head) + ".";
    condition = d.paused ? "The run is paused. Approval records your decision without resuming the controller." :
      replay ? "Approval runs the local merge and its checks. Declining keeps the original branch unchanged." :
        "Approval records your decision. The controller applies it when the run advances.";
  }
  el("next-description").textContent = description;
  el("next-condition").textContent = condition;
  const command = report.resume_command || (next && !d.approvable ? next.command : "");
  el("terminal").hidden = !command;
  el("next-command").textContent = command;
  el("copy").textContent = "Copy command";
  list("guidance", d.approvable ? [] : report.guidance);
  for (const action of report.actions) {
    const approval = action.id === "approve" || action.id === "approve-work";
    const decline = action.id === "cancel" && d.approvable;
    const replan = repair && action.id === "replan";
    if (approval ? !d.approvable || d.approval_action !== action.id : !d.actions.includes(action.id)) continue;
    const label = approval ? (action.id === "approve-work" ? "Authorize work plan" : "Approve candidate") :
      decline ? "Decline and cancel run" : readable(action.id);
    const button = node("button", label, approval || replan ? "primary" : action.id === "cancel" ? "danger" : "");
    button.type = "button";
    button.id = approval ? "approve" : action.id;
    button.disabled = !action.enabled;
    button.addEventListener("click", () => submit(d, action, others.contains(button) ? el("reason").value : ""));
    if (approval || decline || replan) {
      if (approval) primary.prepend(button);
      else primary.append(button);
    } else {
      const row = document.createElement("article");
      row.append(button, node("p", action.description), node("p", action.condition, "muted"),
                 node("code", action.command));
      others.append(row);
    }
  }
  el("other-actions").hidden = !others.childElementCount;
  el("other-actions").open = !terminal && (d.paused || (!d.approvable && !command && !repair));
  el("other-actions").querySelector("summary").textContent = terminal ? "Maintenance" : "Other owner actions";
}
function render(report, diff) {
  const d = report.decision, s = report.status, diagnostic = report.diagnostic;
  el("title").textContent = d.item?.id || "Run overview";
  el("status").textContent = s.status + (s.paused ? " · PAUSED" : "");
  el("status").className = "tag " + s.status.toLowerCase();
  el("context").textContent = [replay ? "Recorded pilot · Local Git" : s.product.publication === "local" ? "Local Git" : "GitHub",
    "Revision " + s.revision, d.archived ? "Latest completed item" : report.phase_label].join(" · ");
  el("run-summary").textContent = report.summary;
  const refusal = d.feedback.find(row => row.kind === "previous_edit_rejected");
  el("prior-rejection").textContent = refusal ?
    "An earlier attempt was rejected in full for editing " + refusal.path + "." : "";
  list("warnings", report.warnings);
  el("diagnostic-panel").hidden = !diagnostic || diagnostic.code === "APPROVAL_REQUIRED";
  el("diagnostic-message").textContent = diagnostic?.message || "";
  el("diagnostic-meta").textContent = diagnostic ? [diagnostic.code, diagnostic.phase, diagnostic.id].join(" · ") : "";
  el("diagnostic-details").textContent = diagnostic ? JSON.stringify(diagnostic, null, 2) : "";
  el("reason").value = "";
  el("document").textContent = "";
  el("raw").open = false;
  renderResult(report);
  renderHistory(report);
  renderChanges(d, diff);
  renderChecks(report);
  renderRoles(d.reviews);
  renderActions(report);
  shown = d;
  el("login").hidden = true;
  el("session").hidden = false;
  el("overview").hidden = false;
}

// A token edit, refresh or write invalidates every earlier read, including the Git diff.
function invalidate() {
  generation += 1;
  shown = null;
  el("overview").hidden = true;
  el("request-error").hidden = true;
  el("request-error").querySelector("pre").textContent = "";
  el("overview").querySelectorAll("button").forEach(button => { button.disabled = true; });
  return generation;
}
function message(value, error = false) {
  el("message").textContent = value;
  el("message").className = error ? "failed" : "muted";
}
function showError(error, prefix = "") {
  invalidate();
  message(prefix + error.message + " Reload the run before acting.", true);
  if (error.diagnostic) {
    el("request-error").hidden = false;
    el("request-error").querySelector("pre").textContent = JSON.stringify(error.diagnostic, null, 2);
  }
  el("message").focus();
}
async function api(path, options = {}) {
  const response = await fetch(path, {...options, cache: "no-store", credentials: "omit",
    headers: {"Authorization": "Bearer " + el("token").value, "Content-Type": "application/json"}});
  const result = await response.json();
  if (!response.ok) {
    const error = new Error(result.reason || "Request failed");
    error.diagnostic = result.diagnostic;
    throw error;
  }
  return result;
}
async function load(note = "") {
  if (writing) return;
  const request = invalidate();
  message("Loading this run…");
  try {
    const report = await api("/api/explain");
    if (request !== generation) return;
    const d = report.decision;
    let diff = "";
    if (d.head && d.base && d.head !== d.base) {
      const result = await api("/api/diff/" + d.decision_hash);
      if (request !== generation) return;
      if (result.decision_hash !== d.decision_hash || result.base !== d.base || result.head !== d.head ||
          typeof result.diff !== "string") {
        throw new Error("The displayed change no longer matches this decision.");
      }
      diff = result.diff;
    }
    render(report, diff);
    el("copy").disabled = false;
    message(note);
    if (note) el("message").focus();
  } catch (error) {
    if (request === generation) showError(error, note ? note + " " : "");
  }
}
async function submit(d, action, reason) {
  if (writing || shown !== d || !action.enabled) return;
  const name = action.id, approval = d.approvable && name === d.approval_action;
  if (name === "retry-effect" && !window.confirm("The previous model call may already have been charged. Authorize another call?")) return;
  if (name === "cancel" && !window.confirm("Cancel this run and retire unmerged work? A published pull request may close. Existing merges remain.")) return;
  if (name === "replan" && !window.confirm("Retire the current attempt and replan within the remaining budget?")) return;
  if (approval && !window.confirm(name === "approve-work" ?
      "Authorize the displayed work plan and scope? A merge requires a separate decision." :
      "Authorize the merge of the reviewed candidate " + d.head + "?")) return;
  const body = JSON.stringify(approval ? {binding: d.binding, decision_hash: d.decision_hash} : {
    action: name, binding: name === "reverify" ? d.reverification_binding : d.pending_effect,
    decision_hash: d.decision_hash, reason,
    accept_duplicate_cost: name === "retry-effect"});
  if (new TextEncoder().encode(body).length > 2048) {
    message("Shorten the reason to fit this request.", true);
    el("reason").focus();
    return;
  }
  const request = invalidate();
  writing = true;
  el("refresh").disabled = true;
  message("Sending the decision…");
  try {
    await api("/api/" + (approval ? name : "action"), {method: "POST", body});
  } catch (error) {
    if (request === generation) showError(error, "Could not confirm the action. ");
    return;
  } finally {
    writing = false;
    el("refresh").disabled = false;
  }
  if (request === generation) await load("Recorded owner action · " + name);
}
el("token").value = "";
el("token").addEventListener("input", () => { invalidate(); message(""); });
el("token").addEventListener("keydown", event => { if (event.key === "Enter") load(); });
el("load").addEventListener("click", () => load());
el("refresh").addEventListener("click", () => load());
el("disconnect").addEventListener("click", () => {
  invalidate();
  el("token").value = "";
  location.reload();
});
el("raw").addEventListener("toggle", () => {
  el("document").textContent = shown && el("raw").open ? JSON.stringify(shown, null, 2) : "";
});
el("copy").addEventListener("click", async () => {
  const request = generation;
  if (!shown) return;
  try {
    await navigator.clipboard.writeText(el("next-command").textContent);
    if (request === generation) el("copy").textContent = "Copied";
  } catch {
    if (request === generation) el("copy").textContent = "Select the command to copy it";
  }
});'''.encode()


STYLE = '''*{box-sizing:border-box}
:root{color-scheme:dark;--bg:#0e151e;--panel:#16212d;--line:#30404f;--muted:#afc0d0;--accent:#85e6c6;
  --mono:ui-monospace,"Cascadia Mono",Consolas,monospace}
body{margin:0;background:var(--bg);color:#eaf1fa;font:15px/1.55 system-ui,sans-serif;overflow-wrap:anywhere}
header{background:#121c27;border-bottom:1px solid var(--line)}
.bar,main{max-width:1260px;margin:auto;padding:0 32px}
.bar,.brand,#session,.inline,h3,nav{display:flex;align-items:center;gap:12px}
.bar{justify-content:space-between;padding-block:16px}
.brand{font-size:18px;font-weight:650;line-height:1.35}
.brand small{display:block;color:var(--muted);font-size:12px;font-weight:450}
.brand svg,a,.eyebrow,.current,.passed{color:var(--accent)}
.panel{padding:22px;border-radius:12px;border:1px solid var(--line);background:var(--panel)}
#login{max-width:465px;margin:12vh auto 0;padding:32px}
#login button{width:100%;margin:16px 0 8px}
#login~#message{text-align:center}
.eyebrow,.tag{font-weight:650;letter-spacing:.08em;font-size:12px;text-transform:uppercase}
h1,h2,h3,p,dl,ol,ul,pre{margin:0}
h1{font-size:clamp(26px,3vw,34px);line-height:1.25;letter-spacing:-.03em;margin:8px 0}
h2{font-size:19px;letter-spacing:-.015em}
h3{font-size:15px;justify-content:space-between}
p:not(:empty),dl,ol,ul,pre{margin-top:10px}
ol,ul{padding-left:20px}
li+li{margin-top:6px}
.heading{padding:28px 0 20px}
#run-summary{font-size:17px}
nav{margin-top:16px;gap:20px;font-size:14px}
a{text-decoration:none}a:hover{text-decoration:underline}
.muted,#guidance{color:var(--muted);font-size:14px}
.inline,nav{flex-wrap:wrap}
.tag{background:#293c4e;border-radius:6px;padding:4px 9px;display:inline-block}
.tag.passed,.tag.completed{background:#153d36;color:var(--accent)}
.tag.needs_decision,.tag.control,.tag.waiting_external{background:#453928;color:#ffd48a}
.tag.blocked_policy,.tag.failed{background:#482a34;color:#ffb5b9}
.warning{color:#ffd48a}
#severe summary{color:inherit}
#warnings{margin:0 0 18px}
.failed,.danger{color:#ffb5b9}
.layout{display:grid;grid-template-columns:minmax(0,1.95fr) minmax(320px,1fr);gap:20px;margin-bottom:42px}
aside,.content{display:grid;align-content:start;gap:18px;min-width:0;grid-template-columns:minmax(0,1fr)}
aside{grid-column:2;grid-row:1}
.content{grid-column:1;grid-row:1}
#decision{border-top:3px solid var(--accent)}
#diagnostic-panel{border-color:#b78845}
label{display:block;font-weight:550;margin-top:18px}
input,button{padding:10px 14px;border:1px solid #536a80;border-radius:7px;line-height:1.35;font:inherit}
input{display:block;margin-top:6px;background:#0d1620;color:white;width:100%}
button{color:inherit;background:#203143;cursor:pointer;font-size:14px;font-weight:600;min-height:44px}
button:hover{border-color:var(--accent)}
button:disabled{opacity:.5;cursor:default}
.primary{background:var(--accent);border-color:transparent;color:#0c2925}
.primary:hover{background:#a2f6d8}
.quiet{border-color:transparent;background:transparent}
.danger{color:#ffb5b9;border-color:#805262;background:#352631}
#primary-actions{display:grid;gap:8px;margin-top:16px}
#primary-actions:empty{display:none}
#copy{margin-top:10px}
#message:empty{display:none}
article,details{border-top:1px solid var(--line);margin-top:14px;padding-top:14px}
summary{cursor:pointer;color:#c5d6e5;font-size:14px}
summary:hover{color:var(--accent)}
code,pre,dd a,#range{font:13px/1.65 var(--mono)}
code{display:block;white-space:pre-wrap;margin:8px 0}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#0d161f;border-radius:8px;max-height:450px;overflow:auto;padding:12px}
#diff{padding:12px 0;margin-top:18px;tab-size:4;max-height:515px}
#diff span{display:block;padding:0 14px}
#diff .add{background:#143932;color:#a6f1ce}
#diff .remove{background:#432632;color:#ffbac6}
#diff .hunk{color:#9bcfff;background:#1a3043}
dt{color:var(--muted);font-size:13px}
dd{margin:0;font:13px/1.55 var(--mono)}
dl{display:grid;grid-template-columns:minmax(90px,38%) minmax(0,1fr);gap:9px 14px}
details dl{display:block}
details dd{margin-bottom:10px}
:focus-visible{outline:3px solid #facc7d;outline-offset:3px}
[hidden]{display:none!important}
:target{scroll-margin:16px}
@media(max-width:900px){
  .layout{display:flex;flex-direction:column;gap:14px}
  aside,.content{display:contents}
  #decision{order:-2}#diagnostic-panel{order:-3}#result{order:1}#history{order:2}aside section:last-child{order:3}
  .bar,main{padding-inline:16px}.panel{padding:16px}#login{padding:22px}
}
@media(max-width:560px){
  .bar{flex-wrap:wrap;gap:10px}.brand{font-size:16px}#session{width:100%}#session button{flex:1}
  nav{gap:8px 14px}.heading{padding:18px 0 14px}#run-summary{font-size:15px}
  .inline{gap:8px}#diff span{padding:0 8px}#diff{font-size:12px}
}'''.encode()
