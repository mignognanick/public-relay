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
assert.equal(w.document.querySelectorAll("#nav button").length, 5);
assert.equal(q("#page-title").textContent, "Home");
q("#idea-input").value = "Switch to a bearish playbook";
submit(q("[data-terminal=command]"));
await until(() => q("#review-dialog").open);
assert.match(q("#review-dialog").textContent, /configuration change/);
const adjust = q("[data-terminal=adjust-config]");
adjust.elements.portfolio.value = "swing";
adjust.elements.regime.value = "strong_bear";
adjust.elements.reason.value = "Adjust paper preference";
submit(adjust);
await until(() => q("[data-terminal=decision]").dataset.revision === "1");
const decision = q("[data-terminal=decision]");
decision.elements.confirmed.checked = true;
submit(decision, decision.querySelector("[value=approve]"));
await until(() =>
  q("#review-dialog").textContent.includes(
    "configuration saved worker disconnected",
  ),
);
q("[data-close-review]").click();
q("#nav [data-page=lab]").click();
assert.match(q("#content").textContent, /Start with a hypothesis/);
q(".advanced-tools").open = true;
q("[data-research-action=load]").click();
await until(() => q("[data-research-action=demo]"));
assert.ok(
  q(".advanced-tools").open,
  "Progressive disclosure should survive refresh",
);
q("[data-page=alpha]").click();
await until(() => q("[data-alpha=run-cycle]"));
assert.match(q("#content").textContent, /151 Trading Strategies/);
q("#logout").click();
assert.equal(q("#content").textContent, "");
assert.equal(q("#workspace").hidden, true);
await new Promise((r) => setTimeout(r, 100));
assert.deepEqual(errors, []);
dom.window.close();
console.log(
  "Recommendation DOM workflow: five-section navigation, command, adjust, approve, audit status, research disclosure, Alpha Center and logout passed.",
);
