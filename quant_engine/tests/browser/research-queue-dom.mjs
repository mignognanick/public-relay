import { JSDOM, VirtualConsole } from "jsdom";
import { readFileSync } from "node:fs";
import { randomUUID } from "node:crypto";
import { Script } from "node:vm";
import assert from "node:assert/strict";
const errors = [],
  vc = new VirtualConsole();
vc.on("jsdomError", (e) => errors.push(e.message));
const dom = new JSDOM(
  readFileSync("quant_engine/dashboard/static/index.html", "utf8"),
  {
    url: "http://127.0.0.1:8766",
    runScripts: "outside-only",
    virtualConsole: vc,
  },
);
const w = dom.window;
w.fetch = (path, opts) => fetch(new URL(path, "http://127.0.0.1:8766"), opts);
w.crypto.randomUUID = randomUUID;
w.HTMLDialogElement.prototype.showModal = function () {
  this.setAttribute("open", "");
};
w.HTMLDialogElement.prototype.close = function () {
  this.removeAttribute("open");
};
for (const asset of ["app.js", "research.js", "alpha.js", "terminal.js"])
  new Script(
    readFileSync("quant_engine/dashboard/static/" + asset, "utf8"),
  ).runInContext(dom.getInternalVMContext());
const q = (s) => w.document.querySelector(s),
  submit = (f, b) =>
    f.dispatchEvent(
      new w.SubmitEvent("submit", {
        bubbles: true,
        cancelable: true,
        submitter: b || f.querySelector("button"),
      }),
    );
async function until(p) {
  for (let i = 0; i < 250; i++) {
    if (p()) return;
    await new Promise((r) => setTimeout(r, 20));
  }
  throw Error(
    q("#content").textContent.slice(-600) +
      " " +
      q("#review-dialog").textContent.slice(-600),
  );
}

const headers = {
  Authorization: "Bearer backtesting-local-test-token-123456789",
  "Content-Type": "application/json",
};
async function request(path, body) {
  const r = await fetch("http://127.0.0.1:8766" + path, {
    headers,
    method: body ? "POST" : "GET",
    body: body ? JSON.stringify(body) : undefined,
  });
  assert.equal(r.status, 200, await r.clone().text());
  return r.json();
}
const dataset = await request("/api/research/demo", {});
const initial = await request("/api/state");
q("[name=password]").value = "backtesting-local-test-token-123456789";
submit(q("#login-form"));
await until(() => !q("#workspace").hidden);
q('[data-page="lab"]').click();
await until(() => q('[data-terminal="research-queue"]'));
let form = q('[data-terminal="research-queue"]');
const lookbackSelect = form.elements.lookback_days;
assert.ok(lookbackSelect, "Lookback selector should render in Data, AI & research limits");
assert.deepEqual(
  [...lookbackSelect.options].map((o) => o.value),
  ["30", "60", "90", "120", "180"],
);
assert.equal(lookbackSelect.value, "60");
assert.equal(
  form.querySelector("[data-research-lookback-label]")?.textContent,
  "60",
);
form.elements.text.value = "Test bullish SPY ORB";
form.elements.dataset_id.value = dataset.id;
const firstButton = form.querySelector("button");
submit(form);
const jobId = form.dataset.requestId;
await until(() =>
  q('[data-job-id="' + jobId + '"]')?.textContent.includes(
    "Synthetic data is not research qualification evidence",
  ),
);
await until(() => !firstButton.disabled);
const firstJob = await request("/api/research-queue/jobs/" + jobId);
assert.equal(firstJob.lookback_days, 60);
assert.equal(firstJob.plan.lookback_days, 60);
const state = await request("/api/state");
assert.equal(
  state.state.strategies.length,
  initial.state.strategies.length + 1,
);
const added = state.state.strategies.find(
  (s) => !initial.state.strategies.some((x) => x.id === s.id),
);
assert.equal(added.stage, "specified");
assert.equal(added.enabled, false);
assert.equal(added.approved_by, null);
assert.ok(q("[data-chart-run]"));
form = q('[data-terminal="research-queue"]');
form.elements.lookback_days.value = "180";
form.elements.lookback_days.dispatchEvent(new w.Event("change", { bubbles: true }));
assert.equal(
  form.querySelector("[data-research-lookback-label]")?.textContent,
  "180",
);
assert.equal(form.dataset.requestId, undefined);
form.elements.text.value = "Test bearish SPY VWAP pullback";
form.elements.dataset_id.value = dataset.id;
const lookbackButton = form.querySelector("button");
submit(form);
const lookbackJobId = form.dataset.requestId;
await until(() =>
  q('[data-job-id="' + lookbackJobId + '"]')?.textContent.includes(
    "Synthetic data is not research qualification evidence",
  ),
);
await until(() => !lookbackButton.disabled);
const lookbackJob = await request("/api/research-queue/jobs/" + lookbackJobId);
assert.equal(lookbackJob.lookback_days, 180);
assert.equal(lookbackJob.plan.lookback_days, 180);
const stateAfterLookback = await request("/api/state");
form = q('[data-terminal="research-queue"]');
form.elements.text.value = "Backtest https://example.com/strategy";
const secondButton = form.querySelector("button");
submit(form);
const blockedId = form.dataset.requestId;
await until(() =>
  q('[data-job-id="' + blockedId + '"]')?.textContent.includes(
    "Links and strategy code",
  ),
);
assert.equal(
  (await request("/api/state")).state.strategies.length,
  stateAfterLookback.state.strategies.length,
);
await until(() => !secondButton.disabled);
// Verify AI allowance label renders configured limit and remaining count
new Script(`
  terminal.queue = { ...terminal.queue, ai_configured: true, ai_daily_limit: 5, ai_attempts_used: 3, ai_attempts_remaining: 2 };
  render();
`).runInContext(dom.getInternalVMContext());
assert.match(
  q('[data-terminal="research-queue"]').textContent,
  /2 of 5 AI attempts left today \(UTC\)/,
);
assert.doesNotMatch(
  q('[data-terminal="research-queue"]').textContent,
  /one AI attempt per UTC day/i,
);
assert.equal(errors.length, 0, errors.join("\n"));
console.log(
  "Automatic research DOM: single idea input, automatic job/registration/backtest, synthetic evidence gate, chart action and unsupported-input failure passed.",
);
dom.window.close();
