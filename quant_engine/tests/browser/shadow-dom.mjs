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
const state = await request("/api/state");
const strategy = state.state.strategies.find(
  (s) => s.name === "Bullish Opening Range Breakout (ORB)",
);
assert.ok(strategy);
const dataset = await request("/api/research/demo", {});
const runId = randomUUID();
await request("/api/research/runs", {
  request_id: runId,
  strategy_id: strategy.id,
  dataset_id: dataset.id,
  template: "orb_bull",
  split_date: "2024-02-12",
});
q("[name=password]").value = "backtesting-local-test-token-123456789";
submit(q("#login-form"));
await until(() => !q("#workspace").hidden);
q('[data-page="control"]').click();
await until(() => q("#shadow-panel"));
assert.match(q("#shadow-panel").textContent, /AI summary disabled/);
const form = q('[data-terminal="shadow"]');
form.elements.run_id.value = runId;
submit(form);
await until(() =>
  q("#shadow-panel").textContent.includes("Market: unavailable"),
);
assert.match(q("#shadow-panel").textContent, /Synthetic|synthetic/);
assert.match(q("#shadow-panel").textContent, /Shadow mode does not place orders/);
assert.match(q("#shadow-panel").textContent, /Reconciled account/);
const first = await request("/api/shadow/status");
const version = (await request("/api/state")).version;
await request("/api/shadow/cycles", {
  run_id: runId,
  configuration_version: version,
  ai_summary: false,
});
assert.equal(
  (await request("/api/shadow/status")).history.length,
  first.history.length,
);
assert.equal((await request("/api/state")).version, state.version);
// Verify AI allowance label renders configured limit and remaining count
new Script(`
  terminal.shadow = { ...terminal.shadow, ai_configured: true, ai_daily_limit: 5, ai_attempts_used: 3, ai_attempts_remaining: 2 };
  render();
`).runInContext(dom.getInternalVMContext());
assert.match(q("#shadow-panel").textContent, /2 of 5 AI attempts left today \(UTC\)/);
assert.doesNotMatch(q("#shadow-panel").textContent, /one attempt per UTC day/i);
assert.equal(errors.length, 0, errors.join("\n"));
console.log(
  "Shadow DOM: completed-run selection, disabled paid AI, missing-provider evidence, configuration acknowledgement, no execution and duplicate prevention passed.",
);
dom.window.close();
