"use strict";
function gexPanel() {
  return `<section class="card" id="gex-panel"><span class="eyebrow">OBSERVATIONAL RESEARCH</span><h2>Gamma exposure</h2><p>Free indicative estimates · SPY / QQQ · No execution changes</p><button type="button" data-gex="load">Open GEX research</button><div id="gex-content"></div><p id="gex-error" role="alert"></p></section>`;
}
function gexSnapshotHTML(context) {
  const s = context.snapshot;
  if (s && !s.available_at) return `<p role="status">${escapeHTML(s.status)} · ${escapeHTML(s.message || '')}</p>`;
  if (!s) return `<p role="status">${escapeHTML(context.status)} · No usable snapshot loaded.</p>`;
  return `<span class="badge">${escapeHTML(context.status)} · Indicative / delayed</span><p>Received ${escapeHTML(s.available_at)} · Snapshot ${escapeHTML(s.id.slice(0, 10))}</p><p>${escapeHTML(s.flags?.join(', ') || s.message || s.status)}</p><div class="table-wrap"><table><thead><tr><th>Strike</th><th>Estimated $ gamma / 1% move</th></tr></thead><tbody>${(s.selected_nodes || []).map(n => `<tr><td>${escapeHTML(n.strike)}</td><td>${escapeHTML(n.exposure)}</td></tr>`).join('')}</tbody></table></div><details><summary>Method, coverage & limitations</summary><p>${escapeHTML(JSON.stringify(s.coverage || {}))}</p>${(s.caveats || []).map(c => `<p>${escapeHTML(c)}</p>`).join('')}<p>Top three positive and negative nodes within 5% of spot. Sign alone does not establish support or resistance. 0–30 days is not the full chain.</p></details>`;
}
document.addEventListener('click', async event => {
  const button = event.target.closest('[data-gex]');
  if (!button) return;
  const session = accessToken;
  const panel = document.getElementById('gex-content');
  const error = document.getElementById('gex-error');
  const action = button.dataset.gex;
  button.disabled = true;
  error.textContent = '';
  try {
    if (action === 'load') {
      const [settings, runs] = await Promise.all([api('/api/gex/settings'), api('/api/research/runs')]);
      if (accessToken !== session || !panel.isConnected) return;
      panel.innerHTML = `<p>Collection ${settings.enabled ? 'enabled' : 'disabled'} · Settings revision ${settings.version}</p><button class="secondary" data-gex="toggle" data-version="${settings.version}" data-enabled="${!settings.enabled}">${settings.enabled ? 'Disable' : 'Enable'} observational collection</button><div class="grid two">${label('Symbol', '<select id="gex-symbol"><option>SPY</option><option>QQQ</option></select>')}${label('Expiration scope', '<select id="gex-scope"><option value="0dte">0DTE</option><option value="0_30d">0–30 calendar days</option></select>')}</div><div class="row"><button data-gex="collect" ${settings.enabled ? '' : 'disabled'}>Collect snapshot</button><button class="secondary" data-gex="latest">View latest</button><button class="secondary" data-gex="chart">View Chart</button></div><div id="gex-snapshot"></div><details><summary>Compare with a saved backtest</summary><p>Matched share trades, original stops and costs. At least 30 covered trades per split; no automatic promotion.</p>${label('Completed backtest', '<select id="gex-run">'+runs.filter(r=>r.status==='completed' && ['SPY','QQQ'].includes(r.dataset.symbol)).map(r=>'<option value="'+escapeHTML(r.id)+'">'+escapeHTML(r.dataset.symbol+' · '+r.strategy_snapshot.name+' · '+r.id.slice(0,8))+'</option>').join('')+'</select>')}<button class="secondary" data-gex="compare" ${runs.some(r=>r.status==='completed' && ['SPY','QQQ'].includes(r.dataset.symbol)) ? '' : 'disabled'}>Compare room to target</button><div id="gex-comparison"></div></details>`;
    } else if (action === 'toggle') {
      await api('/api/gex/settings', {version:Number(button.dataset.version), enabled:button.dataset.enabled==='true', reason:'User changed observational GEX collection'});
      if (accessToken === session && panel.isConnected) document.querySelector('[data-gex="load"]').click();
    } else {
      const symbol = document.getElementById('gex-symbol').value, scope = document.getElementById('gex-scope').value;
      if (action === 'chart') return await openChart({symbol, live:true, gex_scope:scope});
      if (action === 'compare') {
        const result = await api('/api/gex/comparisons/'+encodeURIComponent(document.getElementById('gex-run').value)+'?scope='+scope, {});
        if (accessToken === session && panel.isConnected) document.getElementById('gex-comparison').innerHTML = `<p role="status">${escapeHTML(result.status)} · Matched original share trades</p>${Object.entries(result.splits).map(([name,s])=>`<h3>${escapeHTML(name)}</h3><p>${s.matched_trades} covered trades · ${s.missing_snapshots} missing snapshots · ${s.skipped_winners} skipped winners / ${s.skipped_losses} skipped losses</p><div class="table-wrap"><table><thead><tr><th>Variant</th><th>Net P&amp;L</th><th>Expectancy</th><th>Realized drawdown</th></tr></thead><tbody>${['original','skip_flagged','target_at_node'].map(k=>`<tr><td>${escapeHTML(k)}</td><td>${escapeHTML(s[k].net_pnl)}</td><td>${escapeHTML(s[k].expectancy??'—')}</td><td>${escapeHTML(s[k].max_realized_drawdown_dollars)}</td></tr>`).join('')}</tbody></table></div>`).join('')}<details><summary>Comparison limits</summary>${result.limitations.map(t=>`<p>${escapeHTML(t)}</p>`).join('')}</details>`;
      } else {
        let result;
        if (action === 'collect') {
          const snapshot = await api('/api/gex/collect', {symbol,scope});
          result = {snapshot, status:snapshot.status};
        } else result = await api('/api/gex/latest?symbol='+symbol+'&scope='+scope);
        if (accessToken === session && panel.isConnected) document.getElementById('gex-snapshot').innerHTML = gexSnapshotHTML(result);
      }
    }
  } catch (e) { if (accessToken === session && error.isConnected) error.textContent = e.message; }
  finally { button.disabled = false; }
});

document.addEventListener('change', event => {
  if (['gex-symbol','gex-scope'].includes(event.target.id)) {
    document.getElementById('gex-snapshot').textContent='Selection changed. Collect or view the latest snapshot.';
    document.getElementById('gex-comparison').textContent='';
  }
});
