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
q("[name=password]").value = "backtesting-local-test-token-123456789";
submit(q("#login-form"));
await until(() => !q("#workspace").hidden);

q('[data-page="control"]').click();
await until(() => q('#paper-execution-panel'));
const token = "backtesting-local-test-token-123456789";
const report = await fetch("http://127.0.0.1:8766/api/terminal/paper-worker/report", {
  method: "POST", headers: { "Authorization": "Bearer " + token, "Content-Type": "application/json" },
  body: JSON.stringify({ id: randomUUID(), configuration_version: 0,
    status: "manual_review", detail: "Disposable fixture: rejected paper exit needs review",
    observed_at: new Date().toISOString() })
});
assert.equal(report.status, 200);
q('#refresh').click();
await until(() => q('#message').textContent.includes('Loaded the latest saved settings.'));
await until(() => q('#paper-execution-panel')?.textContent.includes('rejected paper exit'));
assert.match(q('#paper-execution-panel').textContent, /not independently verified broker state/);
assert.match(q('#paper-execution-panel').textContent, /Configuration acknowledgement: none/);
assert.doesNotMatch(q('#content').textContent, /Worker disconnected/);
q('[data-page="overview"]').click();
await until(() => q('#paper-home-status'));
assert.match(q('#paper-home-status').textContent, /worker report received/i);
assert.equal(errors.length, 0, errors.join("\n"));
console.log("Paper pilot DOM: Controls report, rejection reason, unverified source, version mismatch and Home status passed.");
dom.window.close();
