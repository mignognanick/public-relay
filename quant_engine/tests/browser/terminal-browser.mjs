import { chromium, webkit, devices, expect } from "@playwright/test";
import { mkdirSync, writeFileSync } from "node:fs";
const output = "outputs/terminal-verification";
mkdirSync(output, { recursive: true });
const capture = process.env.QE_CAPTURE_SCREENSHOTS === '1';
const screenshot = (page, options) => capture ? page.screenshot({ ...options, fullPage: false }) : Promise.resolve();
const results = [];
for (const mode of ["desktop", "iphone"]) {
  const browser = await (mode === "iphone" ? webkit : chromium).launch({
    headless: true,
  });
  const context = await browser.newContext(
    mode === "iphone"
      ? { ...devices["iPhone 13"] }
      : { viewport: { width: 1440, height: 1100 } },
  );
  const page = await context.newPage();
  const errors = [],
    violations = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.addInitScript(() =>
    document.addEventListener("securitypolicyviolation", (e) => {
      window.cspViolations = (window.cspViolations || []).concat(
        e.violatedDirective + ":" + e.blockedURI,
      );
    }),
  );
  try {
    await page.goto("http://127.0.0.1:8766/advanced");
    await page
      .locator("[name=password]")
      .fill("backtesting-local-test-token-123456789");
    await page.getByRole("button", { name: "Open workspace" }).click();
    await expect(page.locator("#workspace")).toBeVisible();
    await expect(page.locator("#nav button")).toHaveCount(5);
    await expect(page.locator("#page-title")).toHaveText("Home");
    await expect(
      page.getByText("No fresh market-agent assessment is connected."),
    ).toBeVisible();
    await expect(page.locator("body")).not.toHaveText(/NaN|undefined/);
    const noOverflow = async () =>
      expect(
        await page.evaluate(
          () => document.documentElement.scrollWidth <= window.innerWidth + 1,
        ),
      ).toBeTruthy();
    await noOverflow();
    await screenshot(page, {
      path: `${output}/${mode}-home-dark.png`,
      fullPage: true,
    });
    await page.locator("#theme-toggle").click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    await screenshot(page, {
      path: `${output}/${mode}-home-light.png`,
      fullPage: true,
    });
    await page.locator("#theme-toggle").click();
    await page.locator("#idea-input").fill("Switch to a bearish playbook");
    await page
      .locator("[data-terminal=command]")
      .getByRole("button", { name: "Recommend" })
      .click();
    await expect(page.locator("#review-dialog")).toBeVisible();
    await expect(page.locator("#review-dialog")).toContainText(
      "configuration change",
    );
    await page.locator("#review-dialog [name=confirmed]").check();
    await page
      .getByRole("button", { name: "Go · approve", exact: true })
      .click();
    await expect(page.locator("#review-dialog")).toContainText(
      "configuration saved worker disconnected",
    );
    await screenshot(page, {
      path: `${output}/${mode}-recommendation.png`,
      fullPage: true,
    });
    await page.getByRole("button", { name: "Close review" }).click();
    await page
      .locator("#nav")
      .getByRole("button", { name: "Research", exact: false })
      .click();
    await page.locator(".advanced-tools > summary").click();
    await page.getByRole("button", { name: "Open backtest workbench" }).click();
    await page
      .getByRole("button", { name: "Load synthetic demo dataset" })
      .click();
    await expect(page.locator("#message")).toContainText("Synthetic demo saved.");
    const run = page.locator("[data-research=run]");
    await expect(run.locator("[name=dataset_id] option")).not.toHaveCount(0);
    await run.locator("[name=split_date]").fill("2024-02-12");
    await run.locator("[type=checkbox]").check();
    await run
      .getByRole("button", { name: "Run backtest", exact: true })
      .click();
    await expect(
      page.getByRole("button", { name: "Download full report" }),
    ).toBeVisible();
    await expect(page.locator("#content")).toContainText("SYNTHETIC DEMO");
    await page
      .getByRole("button", { name: "View Chart", exact: true })
      .last()
      .click();
    await expect(page.locator("#chart-kind")).toContainText("SIMULATED");
    await expect(page.locator("#chart-canvas canvas").first()).toBeVisible();
    await expect(page.locator('#chart-dialog a[href="https://www.tradingview.com/"]')).toBeVisible();
    await expect(page.locator('#chart-dialog a[href="/static/vendor/NOTICE-lightweight-charts"]')).toBeVisible();
    await page.getByRole("button", { name: "Start", exact: true }).click();
    await expect(page.locator("#chart-asof")).toContainText(
      "2024-02-05T09:35:00",
    );
    await expect(page.locator("#chart-events")).toContainText(
      "No recorded events",
    );
    await page.getByRole("button", { name: "Next bar", exact: true }).click();
    await expect(page.locator("#chart-asof")).toContainText(
      "2024-02-05T14:40:00",
    );
    await page
      .getByRole("button", { name: "Full history", exact: true })
      .click();
    await expect(page.locator("#chart-events")).toContainText(
      "simulated entry",
    );
    await noOverflow();
    await screenshot(page, {
      path: `${output}/${mode}-chart-replay.png`,
      fullPage: true,
    });
    await page.getByRole("button", { name: "Close chart" }).click();
    await page
      .getByRole("button", {
        name: "Alpha Center & quantitative library",
        exact: true,
      })
      .click();
    await expect(page.locator("#content")).toContainText(
      "151 Trading Strategies",
    );
    for (const name of ["Portfolios", "Tax", "Controls", "Home"]) {
      await page
        .locator("#nav")
        .getByRole("button", { name, exact: false })
        .click();
      await expect(page.locator("#page-title")).toHaveText(name);
      await noOverflow();
    }
    await page.getByRole("button", { name: "Sign out" }).click();
    await expect(page.locator("#workspace")).toBeHidden();
    await expect(page.locator("#content")).toBeEmpty();
    violations.push(...(await page.evaluate(() => window.cspViolations || [])));
    expect(errors).toEqual([]);
    if (!capture) expect(violations).toEqual([]);
    results.push({
      mode,
      status: "passed",
      page_errors: errors,
      csp_violations: violations,
    });
  } catch (error) {
    await screenshot(page, {
      path: `${output}/${mode}-failure.png`,
      fullPage: false,
    }).catch(() => {});
    results.push({
      mode,
      status: "failed",
      error: String(error),
      page_errors: errors,
      csp_violations: await page.evaluate(() => window.cspViolations || []),
    });
    throw error;
  } finally {
    writeFileSync(`${output}/${capture ? 'screenshots-results' : 'results'}.json`, JSON.stringify(results, null, 2));
    await browser.close();
  }
}
console.log(
  "Chromium desktop and WebKit iPhone: navigation, themes, recommendation approval, backtests, charts, causal replay, Alpha Center, overflow, CSP and logout passed.",
);
