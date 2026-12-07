# Paper worker Supabase token renewal

The paper execution pilot (`quant_engine/paper/worker.py`) calls the hosted Quant Engine dashboard API (`QE_AUTH_MODE=supabase`) using a Supabase user access token (JWT). Supabase access tokens expire after ~1 hour. Without renewal, the worker can no longer fetch `paper-context` after the first hour and stops evaluating new entries.

This guide covers automatic token renewal for the PAPER pilot worker. Execution remains strictly `PAPER` on the dedicated Alpaca paper account, and the production relay (`api/index.py`) is unaffected.

## Environment variables

Set these privately on the **worker host** (never in browser code or a committed file):

| Variable | Required | Purpose |
| --- | --- | --- |
| `QE_SUPABASE_URL` | When renewing | HTTPS development Supabase project origin (same value used by the dashboard) |
| `QE_SUPABASE_PUBLISHABLE_KEY` | When renewing | Development Supabase publishable/anon key (same value used by the dashboard; **never** a service-role key) |
| `QE_PAPER_REFRESH_TOKEN` | Optional seed | Initial Supabase refresh token seed. Ignored once `<directory>/refresh_token` exists on disk |
| `QE_PAPER_TOKEN` | Static mode only | Initial access token. Optional when refresh renewal is configured; setting only `QE_PAPER_TOKEN` keeps the original static behavior (including local mode) |
| `QE_PAPER_OWNER_EMAIL` | Optional fallback | Owner's Supabase email; used only if refresh fails **and** `QE_PAPER_OWNER_PASSWORD` is also set |
| `QE_PAPER_OWNER_PASSWORD` | Optional fallback | Owner's Supabase password; used only if refresh fails **and** `QE_PAPER_OWNER_EMAIL` is also set |

Existing `ALPACA_PAPER_KEY_ID`, `ALPACA_PAPER_SECRET_KEY`, and `QE_PAPER_ENABLED=true` requirements are unchanged.

## How renewal works

1. **Preferred mode (refresh-token rotation):** calls `POST {QE_SUPABASE_URL}/auth/v1/token?grant_type=refresh_token` with the `apikey: {QE_SUPABASE_PUBLISHABLE_KEY}` header.
2. **Proactive refresh + 401 retry:** decodes the JWT `exp` claim locally (without signature verification) and refreshes proactively 5 minutes before expiry. If the dashboard returns HTTP `401` earlier (e.g., clock skew or early revocation), the worker refreshes once and retries the request once.
3. **Atomic persistence (mode `0600`):** because Supabase refresh tokens are single-use, every rotated refresh token is written atomically via temp file + `chmod 600` + `fsync` + `os.replace` into `<directory>/refresh_token` (serialized with `<directory>/refresh_token.lock`). On worker restart, `<directory>/refresh_token` is always preferred over `QE_PAPER_REFRESH_TOKEN`.
4. **Same-user pinning:** dashboard state is scoped to the owner's Supabase user ID. Every renewed token is verified to be non-anonymous and for the same owner ID (bound in the journal or initial token); any mismatch fails closed without overwriting `<directory>/refresh_token`.
5. **Optional password fallback:** if refresh fails and both `QE_PAPER_OWNER_EMAIL` and `QE_PAPER_OWNER_PASSWORD` are set, the worker falls back to `grant_type=password` against Supabase and persists the newly issued `refresh_token` so subsequent refreshes return to refresh-token rotation.
6. **Fail-closed safety:** if renewal fails, new entries are blocked with a clear `blocked` reason (`Dashboard token renewal failed; new entries blocked`). Existing broker-held stop/target bracket legs are untouched, and local reconciliation / protective session-end flattening continue without needing dashboard access.
7. **Sanitized logging:** logs only non-sensitive events such as `token refreshed, expires 16:00 UTC`. Access tokens, refresh tokens, emails, passwords, publishable keys, and raw auth responses are never logged or written to journal events.
8. **Vercel Deployment Protection isolation:** operator launchers that add `x-vercel-protection-bypass` to dashboard-host requests continue to work unchanged. The token provider uses a separate `httpx.Client` talking only to `QE_SUPABASE_URL`, and never sends `x-vercel-protection-bypass` to Supabase or Alpaca.

## Seeding the initial refresh token

### Method 1 (Recommended — simplest and safest): `seed-token` on the worker host

Run this once on the persistent worker host using the same `--directory` you use for `prepare` and `run`:

```sh
export QE_SUPABASE_URL='https://YOUR-DEV-PROJECT.supabase.co'
export QE_SUPABASE_PUBLISHABLE_KEY='YOUR-DEV-PUBLISHABLE-KEY'
python -m quant_engine.paper.worker seed-token --directory var/paper-execution
```

The command prompts for your Supabase owner email and password (password is hidden via `getpass`), authenticates once directly against Supabase, verifies the account matches any existing journal owner binding, and writes `<directory>/refresh_token` atomically with mode `0600`. No token is printed to stdout, stored in shell history, or sent through Vercel.

After seeding, start the worker with `QE_SUPABASE_URL` and `QE_SUPABASE_PUBLISHABLE_KEY` set (you do not need `QE_PAPER_TOKEN` or `QE_PAPER_REFRESH_TOKEN` in the environment once `<directory>/refresh_token` is present).

### Method 2 (Alternative): owner-only dashboard endpoint

If you prefer to mint a seed refresh token through the hosted dashboard API (for example, to pass via `QE_PAPER_REFRESH_TOKEN`), call `POST /api/paper-worker/refresh-token` with both:

- `Authorization: Bearer <CURRENT_OWNER_ACCESS_TOKEN>` (plus `x-vercel-protection-bypass` if your deployment uses Vercel Deployment Protection)
- JSON body `{"email": "...", "password": "..."}` for the **same** signed-in owner account

The endpoint is available only in `QE_AUTH_MODE=supabase`, verifies the Bearer session via `/auth/v1/user`, confirms the credentials belong to the exact same owner (and `QE_RELAY_OWNER_ID` when configured), and returns `Cache-Control: no-store` and `Pragma: no-cache`. Normal browser `POST /api/login` is unchanged and still never returns a `refresh_token`.

Then export the returned value as `QE_PAPER_REFRESH_TOKEN` alongside `QE_SUPABASE_URL` and `QE_SUPABASE_PUBLISHABLE_KEY` on first start; after the first rotation, `<directory>/refresh_token` takes over across restarts.

### Re-seeding after revocation or long downtime

If Supabase invalidates the persisted refresh token (for example after an explicit sign-out everywhere or inactivity expiration) and password fallback is not set:

1. Run `python -m quant_engine.paper.worker seed-token --directory var/paper-execution` again (it atomically replaces `<directory>/refresh_token`), **or**
2. Delete `<directory>/refresh_token` and provide a fresh `QE_PAPER_REFRESH_TOKEN` before restarting.

## Security tradeoffs

- **Persisted refresh token on disk (`<directory>/refresh_token`, mode `0600`):** anyone who can read files owned by the worker's OS user can mint access tokens for that development Supabase user until rotation or revocation. Keep the worker on a single private host (`umask 077`), and do not sync or back up `var/paper-execution/` to shared storage.
- **Single-use rotation across hosts:** never copy `<directory>/refresh_token` to a second machine or run two workers with the same refresh token. Supabase detects refresh-token reuse and revokes the token family.
- **Optional password fallback (`QE_PAPER_OWNER_EMAIL` + `QE_PAPER_OWNER_PASSWORD`):** enables unattended recovery if a refresh token expires or is revoked, but requires storing the development owner's password in the worker host's private environment. Leave these unset unless you explicitly want automatic password fallback, and use a dedicated non-production Supabase account.
- **Dashboard endpoint vs. direct `seed-token`:** `POST /api/paper-worker/refresh-token` is owner-only and never cached, but credentials and the initial refresh token traverse the Vercel dashboard hop (and you still need `QE_SUPABASE_URL` and `QE_SUPABASE_PUBLISHABLE_KEY` on the worker host for ongoing refreshes). Prefer `seed-token` directly on the worker host so tokens never transit the dashboard or a terminal copy-paste buffer.
