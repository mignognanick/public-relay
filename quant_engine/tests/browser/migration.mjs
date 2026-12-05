// Run with the test-only npm dependencies documented in docs/DASHBOARD.md.
import { PGlite } from "@electric-sql/pglite";
import { readFileSync } from "node:fs";
import assert from "node:assert/strict";
const db = new PGlite();
await db.exec(`create role anon; create role authenticated; create schema auth;
create table auth.users(id uuid primary key);
create function auth.uid() returns uuid language sql stable as $$ select nullif(current_setting('request.jwt.claim.sub',true),'')::uuid $$;
create function auth.jwt() returns jsonb language sql stable as $$ select coalesce(nullif(current_setting('request.jwt.claims',true),''),'{}')::jsonb $$;
grant usage on schema auth to authenticated, anon;
grant execute on all functions in schema auth to authenticated, anon;
insert into auth.users values ('00000000-0000-0000-0000-000000000001'), ('00000000-0000-0000-0000-000000000002');`);
await db.exec(
  readFileSync(
    "supabase/migrations/20261125042357_quant_dashboard_versions.sql",
    "utf8",
  ),
);
const owner = "00000000-0000-0000-0000-000000000001";
await db.exec(`set role authenticated; set request.jwt.claim.sub='${owner}';`);
async function insert(
  version = 1,
  actor = owner,
  state = { execution: "PAPER" },
) {
  return db.query(
    "insert into public.qe_versions(owner,version,state,reason) values ($1,$2,$3,$4)",
    [actor, version, JSON.stringify(state), "test change"],
  );
}
await insert();
assert.equal((await db.query("select * from qe_versions")).rows.length, 1);
await assert.rejects(() => insert(), /conflict/i);
await assert.rejects(() => insert(3), /conflict/i);
await assert.rejects(
  () => insert(2, owner, { execution: "LIVE" }),
  /check constraint/i,
);
await assert.rejects(() => insert(2, owner, {}), /check constraint/i);
await assert.rejects(
  () => insert(2, "00000000-0000-0000-0000-000000000002"),
  /Owner mismatch/i,
);
await assert.rejects(
  () => db.exec("delete from qe_versions"),
  /permission denied/i,
);
await assert.rejects(
  () => db.exec("update qe_versions set reason='tampered'"),
  /permission denied/i,
);
await insert(2);
await db.exec(
  "set request.jwt.claim.sub='00000000-0000-0000-0000-000000000002'",
);
assert.equal((await db.query("select * from qe_versions")).rows.length, 0);
await db.exec(
  `set request.jwt.claim.sub='${owner}'; set request.jwt.claims='{"is_anonymous":true}';`,
);
await assert.rejects(() => insert(3), /row-level security/i);
await db.exec("reset role; set role anon");
await assert.rejects(
  () => db.exec("select * from qe_versions"),
  /permission denied/i,
);
await db.exec("reset role; set request.jwt.claims='{}';");
await db.exec(
  readFileSync(
    "supabase/migrations/20261125184016_quant_backtesting_records.sql",
    "utf8",
  ),
);
await db.exec(`set role authenticated; set request.jwt.claim.sub='${owner}';`);
async function researchInsert(actor = owner, kind = "trial", id = "test") {
  return db.query(
    "insert into qe_research_records(owner,kind,id,payload) values ($1,$2,$3,$4)",
    [actor, kind, id, JSON.stringify({ test: true })],
  );
}
await researchInsert();
assert.equal(
  (await db.query("select * from qe_research_records")).rows.length,
  1,
);
await assert.rejects(() => researchInsert(), /duplicate/i);
await assert.rejects(
  () => researchInsert(owner, "invalid", "bad"),
  /check constraint/i,
);
await assert.rejects(
  () => researchInsert("00000000-0000-0000-0000-000000000002"),
  /row-level security/i,
);
await assert.rejects(
  () => db.exec("update qe_research_records set payload='{}'"),
  /permission denied/i,
);
await assert.rejects(
  () => db.exec("delete from qe_research_records"),
  /permission denied/i,
);
await db.exec(
  "set request.jwt.claim.sub='00000000-0000-0000-0000-000000000002'",
);
assert.equal(
  (await db.query("select * from qe_research_records")).rows.length,
  0,
);
await db.exec(
  `set request.jwt.claim.sub='${owner}'; set request.jwt.claims='{"is_anonymous":true}';`,
);
await assert.rejects(
  () => researchInsert(owner, "result", "anonymous"),
  /row-level security/i,
);
await db.exec("reset role; set role anon");
await assert.rejects(
  () => db.exec("select * from qe_research_records"),
  /permission denied/i,
);
console.log(
  "Research migration: ownership, immutable records, duplicate rejection, kind validation and anonymous denial passed.",
);
await db.exec("reset role; set request.jwt.claims='{}';");
await db.exec(
  readFileSync(
    "supabase/migrations/20261126230000_quant_alpha_research.sql",
    "utf8",
  ),
);
await db.exec(`set role authenticated; set request.jwt.claim.sub='${owner}';`);
await db.query(
  "insert into public.qe_academic_sources(owner,source_id,title,authors,publication_year,primary_url,secondary_url,section,equation_numbers,formula_summary,adaptations) values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)",
  [
    owner,
    "ks_8_1_hp_filter",
    "151 Trading Strategies",
    JSON.stringify(["Zura Kakushadze", "Juan Andrés Serur"]),
    2018,
    "https://papers.ssrn.com/abstract=3247865",
    "https://arxiv.org/pdf/1912.04492",
    "8.1",
    JSON.stringify(["437", "438", "439"]),
    "HP trend filter",
    JSON.stringify(["US equities causal filter"]),
  ],
);
await db.query(
  "insert into public.qe_research_hypotheses(owner,hypothesis_id,source_id,title,thesis,portfolio,strategy_key,status) values ($1,$2,$3,$4,$5,$6,$7,$8)",
  [
    owner,
    "hyp-hp",
    "ks_8_1_hp_filter",
    "HP Trend",
    "Causal HP trend",
    "swing",
    "hp_trend_filter",
    "queued",
  ],
);
await db.query(
  "insert into public.qe_alpha_definitions(owner,alpha_id,version,strategy_key,source_id,portfolio,deployment_status,spec_hash) values ($1,$2,$3,$4,$5,$6,$7,$8)",
  [
    owner,
    "hp_spy",
    1,
    "hp_trend_filter",
    "ks_8_1_hp_filter",
    "swing",
    "research",
    "a".repeat(64),
  ],
);
await assert.rejects(
  () =>
    db.query(
      "insert into public.qe_alpha_definitions(owner,alpha_id,version,strategy_key,source_id,portfolio,execution,deployment_status,spec_hash) values ($1,$2,$3,$4,$5,$6,$7,$8,$9)",
      [
        owner,
        "hp_live",
        1,
        "hp_trend_filter",
        "ks_8_1_hp_filter",
        "swing",
        "LIVE",
        "research",
        "b".repeat(64),
      ],
    ),
  /check constraint/i,
);
await db.query(
  "insert into public.qe_experiment_results(owner,experiment_id,hypothesis_id,alpha_id,alpha_version,dataset_id,dataset_kind,status,trial_count) values ($1,$2,$3,$4,$5,$6,$7,$8,$9)",
  [owner, "exp-1", "hyp-hp", "hp_spy", 1, "ds-1", "synthetic", "rejected", 3],
);
await db.query(
  "insert into public.qe_daily_alpha_returns(owner,alpha_id,alpha_version,trade_date,gross_return,net_return,turnover,regime) values ($1,$2,$3,$4,$5,$6,$7,$8)",
  [owner, "hp_spy", 1, "2024-02-05", 0.002, 0.0018, 0.1, "bull"],
);
await db.query(
  "insert into public.qe_correlation_matrices(owner,matrix_id,as_of_date,window_days,alpha_ids,correlation_matrix,covariance_matrix,shrinkage) values ($1,$2,$3,$4,$5,$6,$7,$8)",
  [
    owner,
    "corr-1",
    "2024-02-05",
    20,
    JSON.stringify(["hp_spy"]),
    JSON.stringify([[1]]),
    JSON.stringify([[0.0001]]),
    0.25,
  ],
);
await db.query(
  "insert into public.qe_allocation_history(owner,allocation_id,model,as_of_date,weights,reason) values ($1,$2,$3,$4,$5,$6)",
  [
    owner,
    "alloc-1",
    "v1",
    "2024-02-05",
    JSON.stringify({ hp_spy: "1.0" }),
    "Initial equal risk test",
  ],
);
await assert.rejects(
  () =>
    db.query(
      "insert into public.qe_validation_approvals(owner,approval_id,alpha_id,alpha_version,experiment_id,validation_status,paper_approved,approved_by,held_out_trades,reason) values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)",
      [
        owner,
        "appr-bad",
        "hp_spy",
        1,
        "exp-1",
        "paper_approved",
        true,
        "nick",
        10,
        "Too few trades",
      ],
    ),
  /check constraint/i,
);
await db.query(
  "insert into public.qe_validation_approvals(owner,approval_id,alpha_id,alpha_version,experiment_id,validation_status,paper_approved,approved_by,held_out_trades,reason) values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)",
  [
    owner,
    "appr-1",
    "hp_spy",
    1,
    "exp-1",
    "rejected",
    false,
    null,
    10,
    "Synthetic dataset rejected",
  ],
);
await assert.rejects(
  () => db.exec("delete from public.qe_validation_approvals"),
  /permission denied/i,
);
await assert.rejects(
  () =>
    db.exec(
      "update public.qe_alpha_definitions set deployment_status='retired'",
    ),
  /permission denied/i,
);
await db.exec(
  "set request.jwt.claim.sub='00000000-0000-0000-0000-000000000002'",
);
assert.equal(
  (await db.query("select * from public.qe_alpha_definitions")).rows.length,
  0,
);
assert.equal(
  (await db.query("select * from public.qe_experiment_results")).rows.length,
  0,
);
await db.exec("reset role; set role anon");
await assert.rejects(
  () => db.exec("select * from public.qe_alpha_definitions"),
  /permission denied/i,
);
console.log(
  "Alpha research migration: all 8 tables, RLS isolation, append-only grants, PAPER constraint and approval guards passed.",
);

await db.exec("reset role; set request.jwt.claims='{}';");
await db.exec(
  readFileSync(
    "supabase/migrations/20261128051647_recommendation_terminal.sql",
    "utf8",
  ),
);
await db.exec(`set role authenticated; set request.jwt.claim.sub='${owner}';`);
const beforeVersion = Number(
  (await db.query("select max(version) as v from qe_versions")).rows[0].v,
);
const rows = JSON.stringify([
  { kind: "receipt", id: "approve-once", payload: { test: true } },
]);
await db.query("select qe_terminal_commit($1,$2,$3,$4)", [
  beforeVersion,
  JSON.stringify({ execution: "PAPER" }),
  "Review test",
  rows,
]);
await assert.rejects(
  () =>
    db.query("select qe_terminal_commit($1,$2,$3,$4)", [
      beforeVersion,
      JSON.stringify({ execution: "PAPER" }),
      "Stale test",
      rows,
    ]),
  /conflict/i,
);
await assert.rejects(
  () =>
    db.query("select qe_terminal_commit($1,$2,$3,$4)", [
      beforeVersion + 1,
      JSON.stringify({ execution: "PAPER" }),
      "Duplicate receipt",
      rows,
    ]),
  /duplicate/i,
);
assert.equal(
  Number(
    (await db.query("select max(version) as v from qe_versions")).rows[0].v,
  ),
  beforeVersion + 1,
);
await assert.rejects(
  () => db.exec("update qe_terminal_records set payload='{}'"),
  /permission denied/i,
);
await assert.rejects(
  () => db.exec("delete from qe_terminal_records"),
  /permission denied/i,
);
await db.exec(
  "set request.jwt.claim.sub='00000000-0000-0000-0000-000000000002'",
);
assert.equal(
  (await db.query("select * from qe_terminal_records")).rows.length,
  0,
);
await db.exec(
  `set request.jwt.claim.sub='${owner}'; set request.jwt.claims='{"is_anonymous":true}';`,
);
await assert.rejects(
  () =>
    db.query("select qe_terminal_commit(null,null,$1,$2)", [
      "Anonymous test",
      rows,
    ]),
  /Registered owner/i,
);
await db.exec("reset role; set role anon");
await assert.rejects(
  () => db.exec("select * from qe_terminal_records"),
  /permission denied/i,
);
console.log(
  "Terminal migration: atomic config and receipt, rollback, stale versions, ownership and immutable audit passed.",
);

await db.exec("reset role");
await db.exec(
  readFileSync(
    "supabase/migrations/20261129200008_shadow_observation_records.sql",
    "utf8",
  ),
);
await db.exec(
  `set role authenticated; set request.jwt.claim.sub='${owner}'; set request.jwt.claims='{}';`,
);
for (const kind of ["shadow_claim", "shadow_run"]) {
  await db.query(
    "insert into qe_terminal_records(owner,kind,id,payload) values ($1,$2,$3,$4)",
    [owner, kind, "shadow-test", {}],
  );
  await assert.rejects(
    () =>
      db.query(
        "insert into qe_terminal_records(owner,kind,id,payload) values ($1,$2,$3,$4)",
        [owner, kind, "shadow-test", {}],
      ),
    /duplicate/i,
  );
}
await db.exec(
  "set request.jwt.claim.sub='00000000-0000-0000-0000-000000000002'",
);
assert.equal(
  (
    await db.query(
      "select * from qe_terminal_records where kind like 'shadow_%'",
    )
  ).rows.length,
  0,
);
await assert.rejects(
  () =>
    db.query(
      "insert into qe_terminal_records(owner,kind,id,payload) values ($1,$2,$3,$4)",
      [owner, "shadow_run", "other", {}],
    ),
  /row-level security/i,
);
console.log(
  "Shadow migration: immutable claims/results, duplicate prevention and owner isolation passed.",
);

await db.exec("reset role");
await db.exec(
  readFileSync(
    "supabase/migrations/20261129203534_automated_research_queue.sql",
    "utf8",
  ),
);
await db.exec(
  `set role authenticated; set request.jwt.claim.sub='${owner}'; set request.jwt.claims='{}';`,
);
for (const id of ["pending-job", "finished-job"]) {
  await db.query("select qe_terminal_commit(null,null,$1,$2)", [
    "Test queue",
    JSON.stringify([
      { kind: "research_job", id, payload: { text: "test idea" } },
    ]),
  ]);
}
await db.query("select qe_terminal_commit(null,null,$1,$2)", [
  "Finish queue",
  JSON.stringify([
    {
      kind: "research_job_result",
      id: "finished-job",
      payload: { status: "completed" },
    },
  ]),
]);
assert.deepEqual(
  (await db.query("select id from qe_research_pending()")).rows.map(
    (r) => r.id,
  ),
  ["pending-job"],
);
await assert.rejects(
  () =>
    db.exec(
      "update qe_terminal_records set payload='{}' where kind='research_job'",
    ),
  /permission denied/i,
);
await db.exec(
  "set request.jwt.claim.sub='00000000-0000-0000-0000-000000000002'",
);
assert.equal(
  (await db.query("select * from qe_research_pending()")).rows.length,
  0,
);
await db.exec(
  `set request.jwt.claim.sub='${owner}'; set request.jwt.claims='{"is_anonymous":true}';`,
);
assert.equal(
  (await db.query("select * from qe_research_pending()")).rows.length,
  0,
);
await db.exec("reset role; set role anon");
await assert.rejects(
  () => db.query("select * from qe_research_pending()"),
  /permission denied/i,
);
console.log(
  "Research queue migration: pending jobs, owner isolation, immutable records and anonymous denial passed.",
);

await db.exec("reset role");
await db.exec(
  readFileSync(
    "supabase/migrations/20261130050000_alpha_center_schema_alignment.sql",
    "utf8",
  ),
);
await db.exec(
  `set role authenticated; set request.jwt.claim.sub='${owner}'; set request.jwt.claims='{}';`,
);
await db.query(
  "insert into public.qe_research_hypotheses(owner,hypothesis_id,source_id,title,thesis,portfolio,strategy_key,status,param_grid,formula_verified,causality_verified,experiment_id,step_log) values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)",
  [
    owner,
    "hyp-aligned-1",
    "ks_8_1_hp_filter",
    "Aligned HP Trend",
    "Schema aligned hypothesis",
    "swing",
    "hp_trend_filter",
    "rejected",
    JSON.stringify([{ lamb: 1600 }]),
    true,
    true,
    "exp-aligned-1",
    JSON.stringify(["1. Selected", "2. Verified"]),
  ],
);
await db.query(
  "insert into public.qe_alpha_definitions(owner,alpha_id,version,name,strategy_key,source_id,portfolio,deployment_status,spec_hash,approved_by) values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)",
  [
    owner,
    "hp_spy",
    2,
    "Hodrick-Prescott Trend Filter",
    "hp_trend_filter",
    "ks_8_1_hp_filter",
    "swing",
    "rejected",
    "c".repeat(64),
    null,
  ],
);
await db.query(
  "insert into public.qe_experiment_results(owner,experiment_id,hypothesis_id,alpha_id,alpha_version,strategy_key,source_id,dataset_id,dataset_kind,dataset_source,status,trial_count,selected_params,trials_tested,verdict,compute_seconds,error) values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17)",
  [
    owner,
    "exp-failed-early",
    "hyp-aligned-1",
    "hp_spy",
    null,
    "hp_trend_filter",
    "ks_8_1_hp_filter",
    "ds-2",
    "historical",
    "Alpaca historical IEX daily bars",
    "failed",
    1,
    JSON.stringify({}),
    JSON.stringify([]),
    null,
    0.25,
    "Insufficient sessions",
  ],
);
await db.query(
  "insert into public.qe_alpha_state_snapshots(owner,snapshot_id,kind,payload) values ($1,$2,$3,$4)",
  [owner, "budget-test-1", "budget", JSON.stringify({ max_experiments: 5 })],
);
await assert.rejects(
  () =>
    db.query(
      "insert into public.qe_alpha_state_snapshots(owner,snapshot_id,kind,payload) values ($1,$2,$3,$4)",
      [owner, "bad-kind-1", "unknown_kind", JSON.stringify({})],
    ),
  /check constraint/i,
);
await assert.rejects(
  () => db.exec("update public.qe_alpha_state_snapshots set payload='{}'"),
  /permission denied/i,
);
await assert.rejects(
  () => db.exec("delete from public.qe_alpha_state_snapshots"),
  /permission denied/i,
);
await db.exec(
  "set request.jwt.claim.sub='00000000-0000-0000-0000-000000000002'",
);
assert.equal(
  (await db.query("select * from public.qe_alpha_state_snapshots")).rows.length,
  0,
);
await db.exec(
  `set request.jwt.claim.sub='${owner}'; set request.jwt.claims='{"is_anonymous":true}';`,
);
await assert.rejects(
  () =>
    db.query(
      "insert into public.qe_alpha_state_snapshots(owner,snapshot_id,kind,payload) values ($1,$2,$3,$4)",
      [owner, "anon-snap", "budget", JSON.stringify({})],
    ),
  /row-level security/i,
);
await db.exec("reset role; set role anon");
await assert.rejects(
  () => db.exec("select * from public.qe_alpha_state_snapshots"),
  /permission denied/i,
);
console.log(
  "Alpha schema alignment migration: new columns, nullable failed alpha_version, snapshot RLS and append-only grants passed.",
);

await db.exec("reset role");
await db.exec(
  readFileSync(
    "supabase/migrations/20261130180000_cio_daily_attempts.sql",
    "utf8",
  ),
);
await db.exec(
  `set role authenticated; set request.jwt.claim.sub='${owner}'; set request.jwt.claims='{}';`,
);
const initialUsage = (await db.query("select qe_cio_usage(2, 120) as u")).rows[0].u;
assert.equal(initialUsage.limit, 2);
assert.equal(initialUsage.used, 0);
assert.equal(initialUsage.pending, 0);
assert.equal(initialUsage.remaining, 2);

const res1 = (
  await db.query("select qe_cio_reserve($1,$2,$3,$4,$5) as r", [
    "att-1",
    "shadow",
    "run-1",
    2,
    120,
  ])
).rows[0].r;
assert.equal(res1.allowed, true);
assert.equal(res1.pending, 1);
assert.equal(res1.remaining, 1);

const resFail = (
  await db.query("select qe_cio_reserve($1,$2,$3,$4,$5) as r", [
    "att-fail",
    "research",
    "job-1",
    2,
    120,
  ])
).rows[0].r;
assert.equal(resFail.allowed, true);
assert.equal(resFail.remaining, 0);

// Third concurrent reservation must be denied while 2 are pending
const resBlocked = (
  await db.query("select qe_cio_reserve($1,$2,$3,$4,$5) as r", [
    "att-blocked",
    "shadow",
    "run-2",
    2,
    120,
  ])
).rows[0].r;
assert.equal(resBlocked.allowed, false);
assert.equal(resBlocked.remaining, 0);

// Releasing a failed attempt frees its slot without consuming daily allowance
const compFail = (
  await db.query("select qe_cio_complete($1,$2) as c", ["att-fail", "failed"])
).rows[0].c;
assert.equal(compFail.updated, true);

const compOk1 = (
  await db.query("select qe_cio_complete($1,$2) as c", ["att-1", "succeeded"])
).rows[0].c;
assert.equal(compOk1.updated, true);

// Now 1 succeeded, 0 pending -> 1 left of 2
const midUsage = (await db.query("select qe_cio_usage(2, 120) as u")).rows[0].u;
assert.equal(midUsage.used, 1);
assert.equal(midUsage.pending, 0);
assert.equal(midUsage.remaining, 1);

// Reserve a 2nd attempt with 1s TTL, leave it pending, wait >1s to verify stale TTL expiry
const resStale = (
  await db.query("select qe_cio_reserve($1,$2,$3,$4,$5) as r", [
    "att-stale",
    "shadow",
    "run-stale",
    2,
    1,
  ])
).rows[0].r;
assert.equal(resStale.allowed, true);
await new Promise((r) => setTimeout(r, 1100));
const afterTtlUsage = (await db.query("select qe_cio_usage(2, 1) as u")).rows[0].u;
assert.equal(afterTtlUsage.used, 1);
assert.equal(afterTtlUsage.pending, 0);
assert.equal(afterTtlUsage.remaining, 1);

// Now reserve and succeed the 2nd attempt
const res2 = (
  await db.query("select qe_cio_reserve($1,$2,$3,$4,$5) as r", [
    "att-2",
    "research",
    "job-2",
    2,
    1,
  ])
).rows[0].r;
assert.equal(res2.allowed, true);
await db.query("select qe_cio_complete($1,$2)", ["att-2", "succeeded"]);
const fullUsage = (await db.query("select qe_cio_usage(2, 120) as u")).rows[0].u;
assert.equal(fullUsage.used, 2);
assert.equal(fullUsage.remaining, 0);

// Succeeded attempt cannot be reverted or deleted
const compAgain = (
  await db.query("select qe_cio_complete($1,$2) as c", ["att-1", "failed"])
).rows[0].c;
assert.equal(compAgain.updated, false);
await assert.rejects(
  () => db.exec("delete from public.qe_cio_attempts"),
  /permission denied/i,
);
await db.query(
  "update public.qe_cio_attempts set status='failed' where attempt_id='att-1'",
);
assert.equal(
  (
    await db.query(
      "select status from public.qe_cio_attempts where attempt_id='att-1'",
    )
  ).rows[0].status,
  "succeeded",
);
// Updating immutable fields on a pending row must be rejected by trigger
await assert.rejects(
  () =>
    db.query(
      "update public.qe_cio_attempts set utc_day='2020-01-01', status='failed' where attempt_id='att-stale'",
    ),
  /Immutable AI attempt fields/i,
);

// Owner isolation: second user has full quota and sees zero rows
await db.exec(
  "set request.jwt.claim.sub='00000000-0000-0000-0000-000000000002'",
);
assert.equal(
  (await db.query("select * from public.qe_cio_attempts")).rows.length,
  0,
);
const otherUsage = (await db.query("select qe_cio_usage(2, 120) as u")).rows[0].u;
assert.equal(otherUsage.used, 0);
assert.equal(otherUsage.remaining, 2);

// Anonymous users and anon role are rejected
await db.exec(
  `set request.jwt.claim.sub='${owner}'; set request.jwt.claims='{"is_anonymous":true}';`,
);
await assert.rejects(
  () => db.query("select qe_cio_usage(2, 120)"),
  /Registered owner/i,
);
await assert.rejects(
  () =>
    db.query("select qe_cio_reserve($1,$2,$3,$4,$5)", [
      "anon-att",
      "shadow",
      "run-a",
      2,
      120,
    ]),
  /Registered owner/i,
);
await db.exec("reset role; set role anon");
await assert.rejects(
  () => db.exec("select * from public.qe_cio_attempts"),
  /permission denied/i,
);
await assert.rejects(
  () => db.query("select qe_cio_usage(2, 120)"),
  /permission denied/i,
);
console.log(
  "CIO daily attempts migration: reservations, failure release, TTL expiry, immutability, RLS and anonymous denial passed.",
);


await db.exec("reset role");
await db.exec(readFileSync("supabase/migrations/20261205080209_core_webhook_relay.sql","utf8"));
await db.exec(`set role authenticated; set request.jwt.claim.sub='${owner}'; set request.jwt.claims='{"is_anonymous":false}';`);
const coreRows=[
 {kind:'core_signal',id:'entry-test',payload:{event:{intent:'entry'}}},
 {kind:'core_signal',id:'exit-test',payload:{event:{intent:'exit'}}},
];
await db.query("select qe_terminal_commit(null,null,$1,$2)",['Core test',JSON.stringify(coreRows)]);
let pending=(await db.query("select * from qe_core_pending()")).rows;
assert.equal(pending.length,2);
assert.equal(pending[0].id,'exit-test');
await assert.rejects(()=>db.query("select qe_terminal_commit(null,null,$1,$2)",['Duplicate',JSON.stringify(coreRows)]),/duplicate|conflict/i);
await db.query("select qe_terminal_commit(null,null,$1,$2)",['Complete',JSON.stringify([{kind:'core_result',id:'exit-test',payload:{status:'submitted'}}])]);
assert.equal((await db.query("select * from qe_core_pending()")).rows.length,1);
await db.exec("set request.jwt.claim.sub='00000000-0000-0000-0000-000000000002'");
assert.equal((await db.query("select * from qe_core_pending()")).rows.length,0);
await db.exec(`set request.jwt.claim.sub='${owner}'; set request.jwt.claims='{"is_anonymous":true}';`);
assert.equal((await db.query("select * from qe_core_pending()")).rows.length,0);
assert.equal((await db.query("select * from qe_terminal_records where kind like 'core_%'")).rows.length,0);
await assert.rejects(()=>db.query("select qe_terminal_commit(null,null,$1,$2)",['Anonymous',JSON.stringify([{kind:'core_config',id:'x',payload:{}}])]),/Registered|anonymous|permission/i);
await db.exec("reset role; set role anon");
await assert.rejects(()=>db.query("select * from qe_core_pending()"),/permission/i);
console.log("Core relay migration: queue ordering, deduplication, owner isolation, anonymous denial and completion passed.");
await db.close();
console.log(
  "Migration: ownership, RLS, append-only audit, version conflicts, anonymous denial and PAPER constraint passed.",
);
