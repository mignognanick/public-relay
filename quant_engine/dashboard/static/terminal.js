"use strict";
let terminal = {
  recommendations: [],
  agents: [],
  execution: { status: "disconnected" },
  error: "",
};
let selectedPortfolio = "day";
let reviewId = null;
let terminalSession = 0;
let paperStatusTimer = null;
const mainSections = {
  overview: "Home",
  portfolios: "Portfolios",
  lab: "Research",
  tax: "Tax",
  control: "Controls",
};
function clearTerminal() {
  terminalSession++;
  clearTimeout(researchQueueTimer);
  clearTimeout(paperStatusTimer);
  terminal = {
    recommendations: [],
    agents: [],
    execution: { status: "disconnected" },
    error: "",
  };
  reviewId = null;
  document.querySelectorAll("dialog[open]").forEach((d) => d.close());
  if (typeof closeChart === "function") closeChart();
}
async function loadTerminal() {
  const session = terminalSession;
  try {
    const [result, shadow, shadowRuns, queue] = await Promise.all([
      api("/api/terminal/overview"),
      api("/api/shadow/status"),
      api("/api/research/runs"),
      api("/api/research-queue/jobs").catch((e) => ({
        jobs: [],
        error: e.message,
      })),
    ]);
    if (session === terminalSession && accessToken)
      terminal = { ...result, shadow, shadowRuns, queue, error: "" };
  } catch (e) {
    if (session === terminalSession) terminal.error = e.message;
  }
}
function statusPill(value) {
  return `<span class="status-pill status-${escapeHTML(value)}">${escapeHTML(pretty(value))}</span>`;
}
function contextLabel() {
  return '<span class="eyebrow">REVIEW. GO. ADJUST.</span>';
}
function terminalHome() {
  const pending = terminal.recommendations.filter(
    (r) => r.status === "pending",
  );
  const actionable = pending.find((r) => !r.blocked_reason);
  const connected = (accounts.accounts || []).filter((a) => a.connected);
  return `${contextLabel()}<div class="hero"><div><h2>Your next move,<br><span>with the full picture.</span></h2><p>${actionable ? escapeHTML(actionable.title) : "Build a plan. Review the evidence. Stay in control."}</p><button class="primary-go" ${actionable ? `data-review="${escapeHTML(actionable.id)}"` : "data-focus-command"}>Go <span aria-hidden="true">↗</span></button><small>${actionable ? "Review before approval" : "Start with a recommendation"} · Paper workspace</small></div><div class="plan-state"><span class="eyebrow">DAILY PLAN</span><h3>${actionable ? "Ready for review" : "Awaiting evidence"}</h3><p>${actionable ? escapeHTML(actionable.summary) : "No fresh market-agent assessment is connected."}</p><div class="state-line"><span>Execution worker</span><span id="paper-home-status">${statusPill(terminal.execution.status)}</span></div><div class="state-line"><span>New-entry preference</span>${statusPill(data.state.paused ? "paused" : "pending")}</div><button class="secondary" data-pause ${data.state.paused ? "disabled" : ""}>${data.state.paused ? "New entries paused" : "Pause new entries"}</button></div></div><div class="metric-strip"><div><span>Portfolio performance</span><strong>${connected.length ? "Account snapshots available" : "—"}</strong><small>No verified performance history</small></div><div><span>Market regime</span><strong>Unconfirmed</strong><small>Day preference: ${escapeHTML(pretty(data.state.portfolios[0].regime))}</small></div><div><span>To review</span><strong>${pending.length.toString().padStart(2, "0")}</strong><small>Across your investment committee</small></div></div><div class="home-grid"><section class="card"><div class="row"><h2>Recommendation inbox</h2><span class="badge">AI CIO</span></div><p class="muted">${terminal.model_connected ? "Connected committee" : "Deterministic agents · optional AI CIO"}</p>${inbox()}<details><summary>Agent health & transparency</summary>${terminal.agents.map((a) => `<div class="state-line"><span>${pretty(a.id)}</span>${statusPill(a.status)}</div>`).join("")}<p class="muted">A recent cycle or memo is evidence of observation, not an execution acknowledgement.</p></details></section><section class="card command-card"><span class="eyebrow">COMMAND CENTER</span><h2>What would you like to do?</h2>${commandForm()}<div class="suggestions"><button class="text-button" data-prompt="Recommend today’s trading plan">Today’s plan ↗</button><button class="text-button" data-prompt="Explain why no trades were taken">Explain inactivity ↗</button><button class="text-button" data-prompt="Switch to a bearish playbook">Bearish playbook ↗</button><button class="text-button" data-prompt="Find tax harvesting opportunities">Tax opportunities ↗</button><button class="text-button" data-prompt="Reduce correlated strategy exposure">Review exposure ↗</button></div></section></div>${terminal.error ? `<p role="alert" class="error">Recommendations unavailable: ${escapeHTML(terminal.error)}</p>` : ""}`;
}
function commandForm(researchOnly = false) {
  return `<form data-terminal="command"><label class="sr-only" for="idea-input">${researchOnly ? "Trading idea, TradingView link, paper or strategy code" : "Request a recommendation"}</label><textarea id="idea-input" name="text" required minlength="3" maxlength="12000" rows="${researchOnly ? 4 : 3}" placeholder="${researchOnly ? "Paste an idea, TradingView link, research paper or strategy code…" : "Ask for a plan, an explanation, or a change…"}"></textarea>${researchOnly ? '<input type="hidden" name="research_only" value="true">' : '<details><summary>Portfolio context</summary><label>Portfolio<select name="portfolio"><option value="day">Day Trading</option><option value="swing">Swing Trading</option><option value="long_term">Long-Term Investing</option></select></label></details>'}<button class="${researchOnly ? "primary-go" : "secondary"}" type="submit">${researchOnly ? "Propose research plan" : "Recommend"} ↗</button><p class="muted">Commands use explicit rules. Optional AI summaries are available in Controls when configured.</p></form>`;
}
function inbox(filter) {
  const list = terminal.recommendations.filter(
    (r) => !filter || r.agent === filter,
  );
  return list.length
    ? `<div class="inbox">${list.map((r) => `<article class="recommendation"><div><div class="row"><span class="eyebrow">${escapeHTML(r.agent)}</span>${statusPill(r.status)}</div><h3>${escapeHTML(r.title)}</h3><p>${escapeHTML(r.summary)}</p><small>${r.estimated_cost_usd === null ? "Cost unknown" : money(r.estimated_cost_usd) + " estimated incremental cost"} · ${pretty(r.approval_level)}</small></div><button class="secondary" data-review="${escapeHTML(r.id)}">Review <span aria-hidden="true">↗</span></button></article>`).join("")}</div>`
    : '<div class="empty-state"><span aria-hidden="true">◇</span><h3>No recommendations yet</h3><p>Ask the assistant or connect a verified source of agent memos.</p></div>';
}
function terminalResearch() {
  return `${contextLabel()}<div class="research-intro"><span class="eyebrow">FROM IDEA TO EVIDENCE</span><h2>Start with a hypothesis.</h2><p>Describe an idea. We register it, run a bounded backtest, and record the evidence.</p>${automaticResearchForm()}</div><div class="subnav"><button class="active" data-page="lab">Strategy Lab</button><button data-page="alpha">Alpha Center & quantitative library</button></div>${researchQueuePanel()}<details class="card"><summary>Research recommendations</summary>${inbox("research")}</details><details class="card advanced-tools"><summary>Advanced research workbench · imports, backtests & registry</summary>${lab()}</details><details class="card"><summary>VectorBT research adapter</summary><p>The existing offline VectorBT adapter remains available in the repository. It supports daily SMA crossover and momentum research; it is not a hosted execution worker.</p><code>research.vectorbt_adapter.run_experiment(...)</code><p>Install optional research dependencies in an isolated environment. No automatic promotion.</p></details>`;
}
function terminalPortfolios() {
  return `${contextLabel()}<div class="subnav">${data.state.portfolios.map((p) => `<button data-portfolio="${p.id}" class="${selectedPortfolio === p.id ? "active" : ""}">${p.name}</button>`).join("")}</div><div class="card"><div class="row"><h2>${data.state.portfolios.find((p) => p.id === selectedPortfolio).name}</h2>${statusPill("paper_only")}</div><p>Holdings attribution and performance history are not connected to this portfolio.</p>${registry(selectedPortfolio)}<button class="secondary" data-chart-symbol="SPY">View Chart</button></div><details class="card"><summary>Portfolio configuration</summary>${portfolio(selectedPortfolio)}</details><details class="card"><summary>Broker snapshots · read only</summary>${accountsPanel()}</details>`;
}
function terminalRender() {
  const openSections = new Set(
    [...$("content").querySelectorAll("details[open] > summary")].map(
      (s) => s.textContent,
    ),
  );
  const group = ["alpha"].includes(page)
    ? "lab"
    : ["day", "swing", "long_term"].includes(page)
      ? "portfolios"
      : page;
  $("page-title").textContent = mainSections[group] || "Home";
  $("version").textContent = "Saved v" + data.version;
  $("nav").innerHTML = Object.entries(mainSections)
    .map(
      ([id, title]) =>
        `<button data-page="${id}" class="${group === id ? "active" : ""}" ${group === id ? 'aria-current="page"' : ""}><span class="nav-icon" aria-hidden="true">${{ overview: "◈", portfolios: "▤", lab: "◌", tax: "▧", control: "⊙" }[id]}</span>${title}</button>`,
    )
    .join("");
  if (["day", "swing", "long_term"].includes(page)) selectedPortfolio = page;
  $("content").innerHTML =
    page === "overview"
      ? terminalHome()
      : group === "portfolios"
        ? terminalPortfolios()
        : page === "lab"
          ? terminalResearch()
          : page === "alpha"
            ? `<div class="subnav"><button data-page="lab">Strategy Lab</button><button class="active" data-page="alpha">Alpha Center & quantitative library</button></div>${alphaPanel()}`
            : page === "tax"
              ? `${contextLabel()}<div class="card"><h2>Tax planning</h2><p>Federal carryforward: <strong>${money(data.state.tax.carryforward)}</strong> · unverified</p><button class="primary-go" data-prompt="Find tax harvesting opportunities">Review opportunities ↗</button></div>${inbox("tax")}<details class="card"><summary>Tax scenarios & assumptions</summary>${tax()}</details>`
              : `${contextLabel()}${shadowPanel()}<div class="card"><div class="row"><div><h2>Execution stays under your control.</h2><p>Dashboard pause blocks new entries. Broker-held exits remain in place.</p></div><button class="primary-go" data-pause ${data.state.paused ? "disabled" : ""}>${data.state.paused ? "Entries paused" : "Pause new entries"}</button></div></div><details class="card"><summary>Configuration, portfolio controls & audit history</summary>${control()}</details>`;
  for (const summary of $("content").querySelectorAll("details > summary"))
    if (openSections.has(summary.textContent))
      summary.parentElement.open = true;
  if (page === "alpha") ensureAlphaLoaded();
  if (page === "lab") scheduleResearchQueue();
  schedulePaperStatus();
}
async function showReview(id) {
  const session = terminalSession;
  const result = await api(
    "/api/terminal/recommendations/" + encodeURIComponent(id),
  );
  if (session !== terminalSession || !accessToken) return;
  reviewId = id;
  const r = result.recommendation;
  const dialog = $("review-dialog");
  dialog.innerHTML = `<div class="dialog-top"><span class="eyebrow">RECOMMENDATION REVIEW</span><button class="icon-button" data-close-review aria-label="Close review">×</button></div><h2>${escapeHTML(r.title)}</h2><p>${escapeHTML(r.summary)}</p><div class="row">${statusPill(r.status)}${statusPill(r.execution_status)}</div>${r.blocked_reason ? `<p class="warning">${escapeHTML(r.blocked_reason)}</p>` : ""}<dl class="review-facts"><div><dt>Approval required</dt><dd>${pretty(r.approval_level)}</dd></div><div><dt>Estimated cost</dt><dd>${r.estimated_cost_usd === null ? "Unknown" : money(r.estimated_cost_usd)}</dd></div><div><dt>Configuration</dt><dd>v${r.configuration_version} · current v${data.version}</dd></div><div><dt>Expires</dt><dd>${escapeHTML(new Date(r.expires_at).toLocaleString())}</dd></div></dl><details open><summary>Evidence & risks</summary><ul>${r.evidence.map((e) => `<li>${escapeHTML(e)}</li>`).join("")}</ul><h3>Risks</h3><ul>${r.risks.map((e) => `<li>${escapeHTML(e)}</li>`).join("")}</ul><p>${escapeHTML(r.cost_basis)}</p><p>Affected strategies: ${r.affected_strategies.length ? r.affected_strategies.map((id) => escapeHTML(data.state.strategies.find((s) => s.id === id)?.name || id)).join(", ") : "None"}</p></details><details><summary>Proposed configuration</summary><pre>${escapeHTML(JSON.stringify(r.action, null, 2))}</pre></details>${r.research_run_id ? `<button class="secondary" data-chart-run="${escapeHTML(r.research_run_id)}">View research chart</button>` : ""}${r.action.type === "research" ? `<button class="secondary" data-chart-dataset="${escapeHTML(r.action.request.dataset_id)}">View Chart</button>` : '<button class="secondary" data-chart-symbol="SPY">View Chart</button>'}${["pending", "snoozed"].includes(r.status) ? `<form data-terminal="decision" data-id="${r.id}" data-revision="${r.revision}"><label>Review note<input name="reason" required minlength="3" maxlength="500" value="Reviewed evidence and limitations"></label><label class="check-label"><input name="confirmed" type="checkbox">I approve the specific action above. No brokerage orders will be sent.</label><div class="action-row"><button class="primary-go" name="decision" value="approve" ${r.blocked_reason || r.status === "snoozed" ? "disabled" : ""}>Go · approve${r.action.type === "research" ? " & run" : ""}</button><button class="secondary" name="decision" value="dismiss">Dismiss</button><button class="secondary" name="decision" value="snooze">Snooze 1 hour</button></div></form>${r.action.type === "research" ? `<details><summary>Adjust research configuration</summary><form data-terminal="adjust" data-id="${r.id}" data-revision="${r.revision}"><label>Last development date<input type="date" name="split_date" value="${r.action.request.split_date}" required></label><label>Stop distance (%)<input type="number" min="0.05" max="2" step="0.01" name="stop_pct" value="${r.action.request.parameters.stop_pct}" required></label><label>Reason<input name="reason" minlength="3" required></label><button class="secondary">Save adjustments for review</button></form></details>` : ""}` : ""}${r.status === "approved" && r.action.type === "research" ? `<button class="secondary" data-run-approved="${r.id}">${r.execution_status === "completed" ? "Open saved run" : "Run / retrieve approved research"}</button><button class="secondary" data-chart-run="${r.id}">View research chart</button>` : ""}<details><summary>Audit history (${result.history.length})</summary>${result.history.map((e) => `<p>${escapeHTML(e.created_at)} · ${escapeHTML(e.payload.actor)} · ${escapeHTML(e.payload.action)} · ${escapeHTML(e.payload.reason)}</p>`).join("") || "<p>No review decisions yet.</p>"}</details><p class="muted">${escapeHTML(r.source)} · approval does not acknowledge execution</p><p id="review-error" role="alert"></p>`;
  if (
    r.status === "pending" &&
    r.action.type === "config" &&
    r.action.commands[0].action === "portfolio" &&
    r.action.commands[0].values.regime
  ) {
    const command = r.action.commands[0];
    dialog.insertAdjacentHTML(
      "beforeend",
      `<details><summary>Adjust playbook</summary><form data-terminal="adjust-config" data-id="${r.id}" data-revision="${r.revision}"><label>Portfolio<select name="portfolio">${options(["day", "swing", "long_term"], command.target)}</select></label><label>Regime<select name="regime">${options(regimes, command.values.regime)}</select></label><label>Reason<input name="reason" required minlength="3"></label><button class="secondary">Save adjustment for review</button></form></details>`,
    );
  }
  if (!dialog.open) dialog.showModal();
}
async function submitIntent(text, portfolio = "day") {
  const session = terminalSession;
  const rec = await api("/api/terminal/command", { text, portfolio });
  if (session !== terminalSession || !accessToken) return;
  await loadTerminal();
  render();
  await showReview(rec.id);
}
async function runApproved(id) {
  const result = await api(
    "/api/terminal/recommendations/" + encodeURIComponent(id) + "/run",
    {},
  );
  await loadTerminal();
  if (typeof loadResearch === "function") await loadResearch();
  notify(
    result.payload.status === "completed"
      ? "Research complete. Results saved; strategy approval unchanged."
      : "Research failed. Inspect the saved result.",
    result.payload.status !== "completed",
  );
  await showReview(id);
}
document.addEventListener("click", async (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  try {
    if (b.hasAttribute("data-close-review")) $("review-dialog").close();
    if (b.dataset.review) await showReview(b.dataset.review);
    if (b.dataset.runApproved) await runApproved(b.dataset.runApproved);
    if (b.dataset.portfolio) {
      selectedPortfolio = b.dataset.portfolio;
      page = "portfolios";
      render();
    }
    if (b.hasAttribute("data-focus-command")) {
      $("idea-input")?.focus();
      $("idea-input")?.scrollIntoView({ block: "center", behavior: "smooth" });
    }
    if (b.dataset.prompt) {
      b.disabled = true;
      await submitIntent(b.dataset.prompt, selectedPortfolio);
    }
    if (b.hasAttribute("data-pause")) {
      b.disabled = true;
      await change(
        "global_pause",
        "",
        { paused: true },
        "User paused new-entry preference",
      );
      await loadTerminal();
      render();
    }
    if (b.id === "theme-toggle") {
      document.documentElement.dataset.theme =
        document.documentElement.dataset.theme === "light" ? "dark" : "light";
      localStorage.setItem("qe-theme", document.documentElement.dataset.theme);
      b.setAttribute(
        "aria-label",
        "Switch to " +
          (document.documentElement.dataset.theme === "light"
            ? "dark"
            : "light") +
          " mode",
      );
    }
  } catch (error) {
    notify(error.message, true);
    if ($("review-error")) $("review-error").textContent = error.message;
  } finally {
    b.disabled = false;
  }
});
document.addEventListener("submit", async (e) => {
  const f = e.target;
  if (!f.dataset.terminal) return;
  e.preventDefault();
  const values = Object.fromEntries(new FormData(f));
  const button = e.submitter || f.querySelector("button");
  button.disabled = true;
  try {
    if (f.dataset.terminal === "command")
      await submitIntent(
        values.research_only
          ? "Backtest this idea: " + values.text
          : values.text,
        values.portfolio || "day",
      );
    else if (f.dataset.terminal === "research-queue") {
      const session = terminalSession;
      const request = {
        request_id: f.dataset.requestId || crypto.randomUUID(),
        text: values.text,
        dataset_id: values.dataset_id || null,
        lookback_days: Number(values.lookback_days || 60),
        use_ai: !!f.elements.use_ai?.checked,
        allow_import: !!f.elements.allow_import?.checked,
      };
      f.dataset.requestId = request.request_id;
      const job = await api("/api/research-queue/jobs", request);
      if (session !== terminalSession || !accessToken) return;
      await loadTerminal();
      render();
      scheduleResearchQueue();
      const processed = await api(
        "/api/research-queue/jobs/" + encodeURIComponent(job.id) + "/process",
        {},
      );
      if (session !== terminalSession || !accessToken) return;
      await refresh();
      if (typeof loadResearch === "function") await loadResearch();
      notify(
        processed.status === "completed"
          ? "Research evidence saved. Paper promotion remains manual."
          : "Research " +
              processed.status +
              ": " +
              (processed.result?.reason || "Progress is saved in the queue."),
        processed.status === "blocked",
      );
    } else if (f.dataset.terminal === "shadow") {
      const result = await api("/api/shadow/cycles", {
        run_id: values.run_id,
        configuration_version: data.version,
        ai_summary: !!f.elements.ai_summary?.checked,
      });
      await refresh();
      notify(
        "Shadow check: " + pretty(result.status) + ". No orders submitted.",
      );
    } else {
      const rec = terminal.recommendations.find((r) => r.id === f.dataset.id);
      const action = ["adjust", "adjust-config"].includes(f.dataset.terminal)
        ? "adjust"
        : e.submitter?.value || "approve";
      const body = {
        request_id: f.dataset.requestId || crypto.randomUUID(),
        revision: Number(f.dataset.revision),
        action,
        reason: values.reason,
        confirmed: !!f.elements.confirmed?.checked,
      };
      f.dataset.requestId = body.request_id;
      if (action === "snooze")
        body.snooze_until = new Date(Date.now() + 3600000).toISOString();
      if (f.dataset.terminal === "adjust")
        body.adjustments = {
          split_date: values.split_date,
          parameters: {
            ...rec.action.request.parameters,
            stop_pct: values.stop_pct,
          },
        };
      if (f.dataset.terminal === "adjust-config")
        body.adjustments = {
          regime: values.regime,
          portfolio: values.portfolio,
        };
      await api(
        "/api/terminal/recommendations/" + f.dataset.id + "/decision",
        body,
      );
      await refresh();
      if (action === "approve" && rec.action.type === "research")
        await runApproved(f.dataset.id);
      else await showReview(f.dataset.id);
    }
  } catch (error) {
    if ($("review-error")) $("review-error").textContent = error.message;
    notify(error.message, true);
  } finally {
    button.disabled = false;
  }
});
try {
  document.documentElement.dataset.theme =
    localStorage.getItem("qe-theme") || "dark";
} catch {
  document.documentElement.dataset.theme = "dark";
}

function paperExecutionPanel() {
  const status = terminal.execution || { status: "disconnected" };
  return `<section class="card" id="paper-execution-panel"><div class="row"><h2>Paper execution pilot</h2>${statusPill(status.status)}</div><p>One approved strategy. One share. Dedicated paper account.</p>${status.reported_status ? `<p>Worker reports: ${escapeHTML(status.reported_status)} · ${escapeHTML(status.last_seen)}</p><p>${escapeHTML(status.detail || "")}</p><p class="muted">${escapeHTML(status.verification)}. Configuration acknowledgement: ${status.acknowledged_version == null ? "none" : "v" + status.acknowledged_version}.</p>` : '<p>No worker report received. Activation requires a reviewed local plan.</p>'}<details><summary>Activation and stopping</summary><p>Follow docs/PAPER_EXECUTION.md in the development branch. Prepare and approve a plan, then start the separate worker on a persistent host. Dashboard pauses block new entries; existing broker stops and targets remain.</p><p>To request a close, use the worker’s stop command and keep it running until the paper account is confirmed flat. Closing this browser does not stop the worker.</p></details></section>`;
}

function aiAllowanceText(source) {
  const limit = Number(source?.ai_daily_limit ?? 5);
  const remaining = Number(source?.ai_attempts_remaining ?? limit);
  const unit = limit === 1 ? "AI attempt" : "AI attempts";
  return `${remaining} of ${limit} ${unit} left today (UTC)`;
}

function shadowPanel() {
  const status = terminal.shadow;
  if (!status)
    return '<section class="card"><h2>Agent shadow mode</h2><p>Shadow status unavailable. Refresh to retry.</p></section>';
  const runs = (terminal.shadowRuns || []).filter(
    (r) =>
      r.status === "completed" &&
      data.state.strategies.some(
        (s) =>
          s.id === r.request.strategy_id &&
          s.stage !== "archived" &&
          s.portfolio === "day",
      ),
  );
  const latest = status.latest;
  return `${paperExecutionPanel()}<section class="card" id="shadow-panel"><div class="row"><h2>Agent shadow mode</h2>${statusPill(status.status)}</div><p>Observe signals. Review evidence. No orders.</p><form data-terminal="shadow"><label>Research configuration<select name="run_id" required>${runs.map((r) => `<option value="${escapeHTML(r.id)}">${escapeHTML(r.request.template + " · " + r.dataset.symbol + " · " + r.dataset.kind + " · " + r.id.slice(0, 8))}</option>`).join("")}</select></label>${!runs.length ? "<p>Complete an ORB or VWAP backtest in Research first.</p>" : ""}${status.ai_configured ? `<label class="check-label"><input type="checkbox" name="ai_summary">Request optional paid AI summary (cost unknown; ${escapeHTML(aiAllowanceText(status))})</label>` : '<p class="muted">AI summary disabled. Deterministic agents do not make paid model calls.</p>'}<button class="primary-go" ${runs.length ? "" : "disabled"}>Run shadow check</button></form><p class="muted">Shadow configuration acknowledgement: ${status.shadow_acknowledged_version == null ? "none" : "v" + status.shadow_acknowledged_version}. Shadow mode does not place orders.</p>${latest ? `<details open><summary>Latest agent evidence · ${escapeHTML(latest.status)}</summary><p>${escapeHTML(latest.finished_at)}</p>${latest.market ? `<p>Market: ${escapeHTML(latest.market.status)} · ${escapeHTML(latest.market.detail)}</p><p>Research: ${latest.research.held_out_trades} held-out trades · ${escapeHTML(latest.research.dataset_kind)}</p><p>Risk: ${escapeHTML(latest.risk.status)}</p><ul>${latest.risk.reasons.map((r) => `<li>${escapeHTML(r)}</li>`).join("")}</ul><p>${escapeHTML(latest.cio.text)}</p><button class="secondary" type="button" data-shadow-chart="${escapeHTML(latest.symbol)}">View shadow chart</button>` : `<p>${escapeHTML(latest.error || "")}</p>`}<details><summary>Complete cycle record</summary><pre>${escapeHTML(JSON.stringify(latest, null, 2))}</pre></details></details>` : ""}<details><summary>Continuous observation setup</summary><p>Run the authenticated shadow worker on your development machine. It checks once per minute; the server records at most one cycle per strategy/configuration every five minutes. Session expiry stops the worker. No worker starts automatically from this screen.</p><code>python -m quant_engine.shadow.worker --run-id RESEARCH_RUN_ID</code></details></section>`;
}
document.addEventListener("click", async (e) => {
  const button = e.target.closest("[data-shadow-chart]");
  if (!button) return;
  try {
    await openChart({ symbol: button.dataset.shadowChart, live: true });
  } catch (error) {
    notify(error.message, true);
  }
});

let researchQueueTimer;
function automaticResearchForm() {
  const datasets = terminal.queue?.datasets || [];
  const lookbackChoices = terminal.queue?.allowed_lookback_days?.length
    ? terminal.queue.allowed_lookback_days
    : [30, 60, 90, 120, 180];
  const defaultLookback = Number(terminal.queue?.default_lookback_days ?? 60);
  return `<form data-terminal="research-queue"><label for="research-idea">Trading idea</label><textarea id="research-idea" name="text" required minlength="3" maxlength="4000" rows="3" placeholder="Test a bullish SPY opening range breakout"></textarea><button class="primary-go">Research this idea ↗</button><p class="muted">One fixed-default ORB/VWAP trial. Evidence and research stages update automatically. No paper promotion or orders.</p><details><summary>Data, AI & research limits</summary><label>Dataset<select name="dataset_id"><option value="">Automatic · latest owned historical data</option>${datasets.map((d) => `<option value="${escapeHTML(d.id)}">${escapeHTML(d.symbol + " · " + d.kind + " · " + d.start + " to " + d.end)}</option>`).join("")}</select></label><label>Import lookback (calendar days)<select name="lookback_days">${lookbackChoices.map((days) => `<option value="${escapeHTML(days)}"${Number(days) === defaultLookback ? " selected" : ""}>${escapeHTML(days)} days${Number(days) === defaultLookback ? " (default)" : ""}</option>`).join("")}</select></label><label class="check-label"><input type="checkbox" name="allow_import" checked>Import <span data-research-lookback-label>${escapeHTML(defaultLookback)}</span> days using existing IEX access if no saved historical dataset covers that lookback</label>${terminal.queue?.ai_configured ? `<label class="check-label"><input type="checkbox" name="use_ai">Send this idea to OpenAI for optional paid template interpretation (cost unknown; <span id="research-ai-allowance">${escapeHTML(aiAllowanceText(terminal.queue))}</span>)</label>` : "<p>Optional AI interpretation is not configured. Supported ideas use explicit template rules.</p>"}<p>12 jobs per UTC day; one trial per job; no parameter search. Up to 180 calendar days (25,000 bars / 3 MB cap). Unsupported ideas stop with an explanation. Synthetic datasets never qualify research.</p></details></form>`;
}
function researchQueuePanel() {
  return `<section class="card"><div class="row"><h2>Research progress</h2><button class="secondary" type="button" data-queue-refresh>Refresh progress</button></div><div id="research-queue-list">${researchQueueRows()}</div><p id="research-queue-error" role="alert"></p><details><summary>Background worker setup</summary><p>The page starts your submitted job automatically. A persistent worker recovers interrupted jobs and processes queued work when the browser is closed. Worker: ${escapeHTML(terminal.queue?.worker_status || "not observed")}.</p><code>python -m quant_engine.research_queue.worker</code><p>For short local runs, set QE_RESEARCH_TOKEN privately to your development owner session. For unattended hosted development, seed a refresh token once with <code>python -m quant_engine.research_queue.worker seed-token --directory var/research-queue</code> (separate from the paper worker directory). Paper promotion remains a separate human approval.</p></details></section>`;
}
function researchQueueRows() {
  if (terminal.queue?.error)
    return `<p role="alert">Research queue unavailable: ${escapeHTML(terminal.queue.error)}</p>`;
  const jobs = terminal.queue?.jobs || [];
  return jobs.length
    ? jobs
        .map(
          (j) =>
            `<article class="recommendation" data-job-id="${escapeHTML(j.id)}"><div><div class="row">${statusPill(j.status)}${j.result?.stage ? statusPill(j.result.stage) : ""}</div><h3>${escapeHTML(j.input)}</h3><p>${escapeHTML(j.result?.reason || (j.status === "queued" ? "Saved and waiting for a worker." : j.status === "running" ? "Preparing data, running the test and checking evidence." : j.result ? "Evidence recorded; paper approval unchanged." : "Interrupted check can recover after its lease."))}</p>${j.result?.validation_reasons?.length ? `<details><summary>${j.result.validation_reasons.length} validation checks need attention</summary><ul>${j.result.validation_reasons.map((r) => `<li>${escapeHTML(r)}</li>`).join("")}</ul></details>` : ""}${j.plan ? `<details><summary>Specification & provenance</summary><pre>${escapeHTML(JSON.stringify(j.plan, null, 2))}</pre></details>` : ""}${j.result?.metrics ? `<details><summary>Development & held-out metrics</summary><pre>${escapeHTML(JSON.stringify(j.result.metrics, null, 2))}</pre></details>` : ""}</div>${j.result?.run_id ? `<button class="secondary" data-chart-run="${escapeHTML(j.result.run_id)}">View Chart</button>` : ""}${["queued", "recoverable"].includes(j.status) ? `<button class="secondary" data-queue-process="${escapeHTML(j.id)}">Resume research</button>` : ""}</article>`,
        )
        .join("")
    : "<p>No research jobs yet. Start with an idea above.</p>";
}
function scheduleResearchQueue() {
  clearTimeout(researchQueueTimer);
  if (
    !accessToken ||
    page !== "lab" ||
    !(terminal.queue?.jobs || []).some((j) =>
      ["queued", "running", "recoverable"].includes(j.status),
    )
  )
    return;
  researchQueueTimer = setTimeout(refreshResearchQueue, 3000);
}
async function refreshResearchQueue() {
  const session = terminalSession;
  try {
    const queue = await api("/api/research-queue/jobs");
    if (session !== terminalSession || !accessToken) return;
    const finished = queue.jobs.some(
      (j) =>
        j.result &&
        !(terminal.queue?.jobs || []).find((old) => old.id === j.id)?.result,
    );
    if (finished) {
      const [state, log, overview, runs] = await Promise.all([
        api("/api/state"),
        api("/api/history"),
        api("/api/terminal/overview"),
        api("/api/research/runs"),
      ]);
      if (session !== terminalSession || !accessToken) return;
      data = state;
      history = log;
      terminal = { ...terminal, ...overview, shadowRuns: runs };
      if ($("version")) $("version").textContent = "Saved v" + data.version;
    }
    terminal.queue = queue;
    if ($("research-queue-list"))
      $("research-queue-list").innerHTML = researchQueueRows();
    if ($("research-ai-allowance"))
      $("research-ai-allowance").textContent = aiAllowanceText(queue);
    if ($("research-queue-error")) $("research-queue-error").textContent = "";
  } catch (error) {
    if (session === terminalSession && $("research-queue-error"))
      $("research-queue-error").textContent = error.message;
  }
  scheduleResearchQueue();
}
document.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-queue-refresh],[data-queue-process]");
  if (!b) return;
  b.disabled = true;
  try {
    if (b.dataset.queueProcess)
      await api(
        "/api/research-queue/jobs/" +
          encodeURIComponent(b.dataset.queueProcess) +
          "/process",
        {},
      );
    await refreshResearchQueue();
  } catch (error) {
    notify(error.message, true);
  } finally {
    b.disabled = false;
  }
});
document.addEventListener("input", (e) => {
  const form = e.target.closest('[data-terminal="research-queue"]');
  if (form) delete form.dataset.requestId;
});
document.addEventListener("change", (e) => {
  const form = e.target.closest('[data-terminal="research-queue"]');
  if (!form) return;
  delete form.dataset.requestId;
  if (e.target.name === "lookback_days") {
    const labelEl = form.querySelector("[data-research-lookback-label]");
    if (labelEl) labelEl.textContent = e.target.value;
  }
});

function schedulePaperStatus() {
  clearTimeout(paperStatusTimer);
  if (!accessToken || !["control", "overview"].includes(page)) return;
  const session = terminalSession;
  paperStatusTimer = setTimeout(async () => {
    try {
      const result = await api("/api/terminal/overview");
      if (session !== terminalSession || !accessToken) return;
      terminal.execution = result.execution;
      const panel = document.getElementById("paper-execution-panel");
      if (panel) {
        const expanded = !!panel.querySelector("details[open]");
        panel.outerHTML = paperExecutionPanel();
        if (expanded) document.querySelector("#paper-execution-panel details").open = true;
      }
      const home = document.getElementById("paper-home-status");
      if (home) home.innerHTML = statusPill(terminal.execution.status);
    } catch (_) {
      terminal.execution = { status: "status_unavailable" };
      const panel = document.getElementById("paper-execution-panel");
      if (panel) panel.outerHTML = paperExecutionPanel();
      const home = document.getElementById("paper-home-status");
      if (home) home.innerHTML = statusPill("status_unavailable");
    }
    if (session === terminalSession) schedulePaperStatus();
  }, 15000);
}
