// Existing control-plane regression flow, adapted to five-section navigation.
import { chromium, expect } from "@playwright/test";
import { mkdirSync } from "node:fs";
const browser = await chromium.launch({ headless: true });
const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
const errors = [];
page.on("pageerror", (e) => errors.push(e.message));
await page.goto("http://127.0.0.1:8766/advanced");
await page
  .locator("[name=password]")
  .fill("backtesting-local-test-token-123456789");
await page.getByRole("button", { name: "Open workspace" }).click();
await expect(page.locator("#workspace")).toBeVisible();
async function nav(name) {
  await page
    .locator("#nav")
    .getByRole("button", { name, exact: false })
    .click();
  await expect(page.locator("#page-title")).toHaveText(name);
}
async function open(summary) {
  const s = page.getByText(summary, { exact: true });
  if (!(await s.evaluate((e) => e.parentElement.open))) await s.click();
}
async function save(form, name) {
  const before = await page.locator("#version").textContent();
  await form.getByRole("button", { name, exact: true }).click();
  await expect(page.locator("#version")).not.toHaveText(before);
}
for (const name of ["Home", "Portfolios", "Research", "Tax", "Controls"])
  await nav(name);
await nav("Portfolios");
await open("Portfolio configuration");
const pf = page.locator("form[data-action=portfolio]");
await pf.locator("[name=mode]").selectOption("manual");
await pf.locator("[name=regime]").selectOption("bull");
await pf.locator("[name=reason]").fill("Review bullish paper regime");
await save(pf, "Save portfolio settings");
await page.locator("[data-portfolio=swing]").click();
await open("Portfolio configuration");
await expect(pf.locator("[name=regime]")).toHaveValue("chop");
await nav("Research");
await open("Advanced research workbench · imports, backtests & registry");
const create = page.locator("form[data-action=create_strategy]");
await create
  .locator("[name=name]")
  .fill("<img src=x onerror=alert(1)> research");
await create
  .locator("[name=thesis]")
  .fill("Closed-bar signals with independent risk sizing.");
await create.locator("[name=reason]").fill("Register regression hypothesis");
await save(create, "Add research idea");
await expect(page.locator("#content img")).toHaveCount(0);
const research = page.locator("form[data-action=strategy]").last();
await research.locator("[name=stage]").selectOption("specified");
await research.locator("[name=reason]").fill("Rules reviewed");
await save(research, "Save research review");
await research.locator("[name=stage]").selectOption("backtested");
await research
  .locator("[name=evidence]")
  .fill(
    "TEST ONLY: fixture, revision abc, chronological held-out data and fees.",
  );
await research.locator("[name=held_out_trades]").fill("35");
await research.locator("[name=trials]").fill("4");
await research.locator("[name=costs_modeled]").check();
await research.locator("[name=reason]").fill("Test manual evidence review");
await save(research, "Save research review");
for (const stage of ["validated", "paper"]) {
  await research.locator("[name=stage]").selectOption(stage);
  await research
    .locator("[name=reason]")
    .fill("Explicit human test review of " + stage);
  if (stage === "paper") await research.locator("[name=enabled]").check();
  await save(research, "Save research review");
}
await nav("Tax");
await open("Tax scenarios & assumptions");
const tax = page.locator("form[data-action=tax]");
await tax.locator("[name=short_term_net]").fill("20000");
await tax.locator("[name=sufficient_income]").check();
await tax.locator("[name=reason]").fill("Explore test federal scenario");
await save(tax, "Save and calculate scenario");
await expect(page.locator("#content")).toContainText("$12,000.00");
await nav("Controls");
await open("Configuration, portfolio controls & audit history");
await expect(page.locator("#content")).toContainText("local-operator");
mkdirSync("outputs/terminal-verification", { recursive: true });
await page.screenshot({
  path: "outputs/terminal-verification/desktop-controls.png",
  fullPage: true,
});
await nav("Home");
await page.getByRole("button", { name: "Refresh", exact: true }).click();
await expect(page.locator("#message")).toContainText("Loaded the latest");
await page.setViewportSize({ width: 390, height: 844 });
await expect
  .poll(() =>
    page.evaluate(
      () => document.documentElement.scrollWidth <= window.innerWidth + 1,
    ),
  )
  .toBeTruthy();
await page.getByRole("button", { name: "Sign out" }).click();
await expect(page.locator("#content")).toBeEmpty();
expect(
  await page.evaluate(
    () =>
      Object.keys(localStorage).every((k) => k === "qe-theme") &&
      sessionStorage.length === 0,
  ),
).toBeTruthy();
expect(errors).toEqual([]);
await browser.close();
console.log(
  "Existing dashboard regressions: portfolio isolation, manual lifecycle, escaping, tax scenarios, audit, mobile width and logout passed.",
);
