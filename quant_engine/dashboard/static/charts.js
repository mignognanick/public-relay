"use strict";
let chartContext = null,
  chartInstance = null,
  chartTimer = null,
  chartRequest = 0,
  chartLastResult = null;
function closeChart() {
  chartRequest++;
  if (chartTimer) clearTimeout(chartTimer);
  chartTimer = null;
  if (chartInstance) chartInstance.remove();
  chartInstance = null;
  chartContext = null;
  chartLastResult = null;
}
function chartQuery(context) {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(context))
    if (!k.startsWith("_") && v !== null && v !== undefined && v !== "")
      q.set(k, String(v));
  return "/api/terminal/chart?" + q;
}
async function openChart(context) {
  const dialog = $("chart-dialog");
  closeChart();
  chartContext = context;
  dialog.innerHTML =
    '<div class="dialog-top"><h2>Chart & decision replay</h2><button class="icon-button" data-close-chart aria-label="Close chart">×</button></div><p role="status">Loading owned market evidence…</p>';
  if (!dialog.open) dialog.showModal();
  await updateChart(true);
}
async function updateChart(shell = false) {
  const request = ++chartRequest,
    session = terminalSession;
  const context = { ...chartContext };
  try {
    const result = await api(chartQuery(context));
    if (
      request !== chartRequest ||
      session !== terminalSession ||
      !chartContext
    )
      return;
    const dialog = $("chart-dialog");
    if (shell || !$("chart-canvas")) {
      if (chartInstance) {
        chartInstance.remove();
        chartInstance = null;
      }
      dialog.innerHTML = `<div class="dialog-top"><div><span class="eyebrow">MARKET EVIDENCE</span><h2>${escapeHTML(result.symbol)} · Chart & replay</h2></div><button class="icon-button" data-close-chart aria-label="Close chart">×</button></div><div class="row"><span id="chart-kind" class="badge"></span><button class="secondary" data-chart-refresh>Refresh</button>${!context.run_id && !context.dataset_id ? `<button class="secondary" data-chart-live>${context.live ? "Stop updates" : "Connect IEX updates"}</button>` : ""}</div><p id="chart-source" class="muted"></p><div id="chart-canvas" class="chart-canvas" role="img" aria-label="Candlestick, volume and indicator chart"></div><div class="chart-legend"><span>VWAP · teal</span><span>EMA · violet</span><span>Volume · lower band</span></div><details><summary>Chart layers</summary><label class="check-label"><input type="checkbox" id="chart-session-levels">Opening range, prior-day and premarket levels</label><label class="check-label"><input type="checkbox" id="chart-marker-labels">Signal labels</label></details><div class="chart-tools"><label>Replay as of (UTC)<input id="replay-time" type="datetime-local" step="60" value="${context.as_of ? escapeHTML(new Date(context.as_of).toISOString().slice(0, 16)) : ""}"></label><button class="secondary" data-replay-apply>Replay</button><button class="secondary" data-replay-start>Start</button><button class="secondary" data-replay-step>Next bar</button><button class="secondary" data-replay-all>Full history</button></div><p id="chart-asof" class="muted"></p><details><summary>Missing overlays & data freshness</summary><p id="chart-missing"></p></details><details open><summary>Signals, risk decisions & execution evidence</summary><div id="chart-events" class="chart-events"></div></details><p class="muted">Charts use completed bars only. Broker-adapter events are owner supplied, not independently reconciled. No events are invented from positions.</p><p class="muted">TradingView Lightweight Charts™ · Copyright (с) 2025 TradingView, Inc. <a href="https://www.tradingview.com/" target="_blank" rel="noopener noreferrer">TradingView</a> · <a href="/static/vendor/NOTICE-lightweight-charts" target="_blank" rel="noopener">Notice</a></p><p id="chart-error" role="alert"></p>`;
    }
    $("replay-time").value = context.as_of ? new Date(context.as_of).toISOString().slice(0, 16) : "";
    chartContext = { ...context };
    chartContext._first = result.first_available_at;
    chartContext._last = result.last_available_at;
    $("chart-kind").textContent =
      result.data_kind.toUpperCase() +
      (result.streaming ? " · POLLING 30s" : "") +
      " · " +
      result.status.toUpperCase();
    $("chart-source").textContent = result.source;
    $("chart-asof").textContent =
      "Information available by " +
      result.as_of +
      " · bars plotted at completion";
    $("chart-missing").textContent =
      "Unavailable: " +
      result.unavailable_overlays.join(", ") +
      ". Last bar: " +
      (result.last_bar_at || "none") +
      ". Age: " +
      (result.freshness_seconds == null
        ? "unknown"
        : result.freshness_seconds + " seconds") +
      ".";
    $("chart-events").innerHTML = result.events.length
      ? result.events
          .map(
            (e) =>
              `<article><strong>${escapeHTML(pretty(e.kind))}</strong> ${statusPill(e.data_kind)}<p>${escapeHTML(e.timestamp)} · ${escapeHTML(e.reasoning)}</p><details><summary>Decision context</summary><pre>${escapeHTML(JSON.stringify({ strategy: e.strategy_id, version: e.strategy_version, regime: e.market_regime, indicators: e.indicators, risk: e.risk_decision, configuration: e.configuration_version, data_as_of: e.data_as_of, broker: e.broker_result }, null, 2))}</pre></details></article>`,
          )
          .join("")
      : "<p>No recorded events available by this timestamp.</p>";
    chartLastResult = result;
    drawChart(result);
    if (context.live && !context.as_of) {
      if (chartTimer) clearTimeout(chartTimer);
      chartTimer = setTimeout(() => updateChart(false), 30000);
    }
  } catch (e) {
    if (request !== chartRequest) return;
    if ($("chart-error")) $("chart-error").textContent = e.message;
    else
      $("chart-dialog").insertAdjacentHTML(
        "beforeend",
        `<p role="alert">${escapeHTML(e.message)}</p>`,
      );
  }
}
function drawChart(result) {
  const container = $("chart-canvas");
  if (chartInstance) {
    chartInstance.remove();
    chartInstance = null;
  }
  container.replaceChildren();
  if (!result.candles.length) {
    container.innerHTML =
      '<div class="chart-unavailable">No completed bars available at this time.<br>Import data or connect an existing provider.</div>';
    return;
  }
  const lc = window.LightweightCharts;
  if (!lc) {
    container.textContent = "Local chart dependency unavailable.";
    return;
  }
  const css = getComputedStyle(document.documentElement),
    color = (k) => css.getPropertyValue(k).trim();
  chartInstance = lc.createChart(container, {
    autoSize: true,
    layout: {
      // The dialog provides attribution; the built-in logo injects CSP-blocked CSS.
      attributionLogo: false,
      background: { color: color("--panel") },
      textColor: color("--muted"),
      attributionLogo: true,
    },
    grid: {
      vertLines: { color: color("--border") },
      horzLines: { color: color("--border") },
    },
    timeScale: { timeVisible: true, secondsVisible: false },
    rightPriceScale: { borderColor: color("--border") },
    handleScroll: { vertTouchDrag: false },
  });
  const candles = chartInstance.addSeries(lc.CandlestickSeries, {
    upColor: "#32b8a0",
    downColor: "#ef7180",
    wickUpColor: "#32b8a0",
    wickDownColor: "#ef7180",
    borderVisible: false,
  });
  candles.setData(
    result.candles.map((b) => ({
      ...b,
      open: Number(b.open),
      high: Number(b.high),
      low: Number(b.low),
      close: Number(b.close),
    })),
  );
  const volume = chartInstance.addSeries(lc.HistogramSeries, {
    priceFormat: { type: "volume" },
    priceScaleId: "volume",
  });
  volume.priceScale().applyOptions({ scaleMargins: { top: 0.85, bottom: 0 } });
  volume.setData(result.volume.map((v) => ({ ...v, value: Number(v.value) })));
  const colors = {
    vwap: "#55d2b3",
    ema: "#b6a3f5",
    opening_high: "#dfb972",
    opening_low: "#dfb972",
    previous_high: "#77a8e7",
    previous_low: "#77a8e7",
    premarket_high: "#7aa9ad",
    premarket_low: "#7aa9ad",
  };
  for (const [name, values] of Object.entries(result.overlays))
    if (
      values.length &&
      (["vwap", "ema"].includes(name) || $("chart-session-levels")?.checked)
    ) {
      const line = chartInstance.addSeries(lc.LineSeries, {
        color: colors[name] || "#8394ad",
        lineWidth: 1,
        lastValueVisible: false,
        priceLineVisible: false,
        title: name,
      });
      line.setData(values.map((p) => ({ ...p, value: Number(p.value) })));
    }
  const points = result.candles.map((c) => c.time);
  const markers = [];
  const levels = new Map();
  for (const event of result.events) {
    const eventTime = Math.floor(new Date(event.timestamp).getTime() / 1000);
    const markerTime = points.find((t) => t >= eventTime);
    if (markerTime)
      markers.push({
        time: markerTime,
        position: event.kind.includes("exit") ? "aboveBar" : "belowBar",
        color: event.kind === "rejected" ? "#ef7180" : "#9edfc9",
        shape:
          event.kind === "rejected"
            ? "circle"
            : event.kind.includes("exit")
              ? "arrowDown"
              : "arrowUp",
        text: $("chart-marker-labels")?.checked ? pretty(event.kind) : "",
      });
    for (const [name, value] of Object.entries(event.levels || {}))
      if (Number.isFinite(Number(value))) levels.set(name, Number(value));
    if (event.kind === "simulated_exit") {
      levels.delete("stop");
      levels.delete("target");
    }
    for (const [name, values] of Object.entries(event.trendlines || {}))
      if (values.length) {
        const line = chartInstance.addSeries(lc.LineSeries, {
          color: "#b6a3f5",
          lineWidth: 1,
          title: name,
        });
        const unique = new Map(
          values.map((p) => [
            Math.floor(new Date(p.time).getTime() / 1000),
            Number(p.value),
          ]),
        );
        line.setData(
          [...unique]
            .sort((a, b) => a[0] - b[0])
            .map(([time, value]) => ({ time, value })),
        );
      }
  }
  for (const [name, value] of levels)
    candles.createPriceLine({
      price: value,
      color: name.includes("stop")
        ? "#ef7180"
        : name.includes("gamma")
          ? "#b6a3f5"
          : "#dfb972",
      lineWidth: 1,
      lineStyle: 2,
      axisLabelVisible: true,
      title: name,
    });
  lc.createSeriesMarkers(
    candles,
    markers.sort((a, b) => a.time - b.time),
  );
  chartInstance
    .timeScale()
    .setVisibleLogicalRange({
      from: Math.max(0, result.candles.length - 78),
      to: result.candles.length + 2,
    });
}
document.addEventListener("click", async (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  try {
    if (b.hasAttribute("data-close-chart")) {
      $("chart-dialog").close();
      closeChart();
    }
    if (b.dataset.chartRun)
      await openChart({
        run_id: b.dataset.chartRun,
        as_of: b.dataset.chartTime || null,
      });
    if (b.dataset.chartDataset)
      await openChart({ dataset_id: b.dataset.chartDataset });
    if (b.dataset.chartSymbol)
      await openChart({ symbol: b.dataset.chartSymbol });
    if (b.hasAttribute("data-chart-refresh")) await updateChart();
    if (b.hasAttribute("data-chart-live"))
      await openChart({
        symbol: chartContext.symbol || "SPY",
        live: !chartContext.live,
      });
    if (b.hasAttribute("data-replay-apply")) {
      const value = $("replay-time").value;
      if (!value) throw new Error("Choose a replay timestamp");
      chartContext.as_of = new Date(value + "Z").toISOString();
      chartContext.live = false;
      await updateChart();
    }
    if (b.hasAttribute("data-replay-start")) {
      chartContext.as_of = chartContext._first;
      chartContext.live = false;
      await updateChart();
    }
    if (b.hasAttribute("data-replay-step")) {
      const from = chartContext.as_of || chartContext._first;
      if (!from) throw new Error("No historical bars loaded");
      chartContext.as_of = new Date(
        Math.min(
          new Date(from).getTime() + 300000,
          new Date(chartContext._last).getTime(),
        ),
      ).toISOString();
      chartContext.live = false;
      await updateChart();
    }
    if (b.hasAttribute("data-replay-all")) {
      delete chartContext.as_of;
      await updateChart();
    }
  } catch (error) {
    if ($("chart-error")) $("chart-error").textContent = error.message;
    notify(error.message, true);
  }
});
$("chart-dialog").addEventListener("close", closeChart);

document.addEventListener("change", (e) => {
  if (
    ["chart-session-levels", "chart-marker-labels"].includes(e.target.id) &&
    chartLastResult
  )
    drawChart(chartLastResult);
});
