"""Separate ASGI entrypoint. Never imports the production relay or broker clients."""
import hmac
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from quant_engine.relay.api import router as core_router
from quant_engine.backtesting.api import router as research_router
from quant_engine.dashboard.alpha_api import router as alpha_router
from quant_engine.terminal.api import router as terminal_router
from quant_engine.shadow.api import router as shadow_router
from quant_engine.research_queue.api import router as queue_router
from quant_engine.dashboard.domain import Command, transition, view
from quant_engine.brokers.readonly import accounts_snapshot
from quant_engine.dashboard.store import Conflict, SQLiteStore, SupabaseStore, Unavailable

STATIC = Path(__file__).parent / 'static'


class Login(BaseModel):
    email: str = Field(default='', max_length=320)
    password: str = Field(min_length=1, max_length=1024)


def create_app(store=None, env=None, client=None, brokers_client=None, history_client=None, cio_client=None):
    keys = ('QE_RELAY_OWNER_EMAIL', 'QE_RELAY_OWNER_PASSWORD', 'QE_RELAY_WEBHOOK_SECRET', 'QE_RELAY_STORAGE_TOKEN', 'QE_RELAY_OWNER_ID', 'QE_AUTH_MODE', 'QE_LOCAL_TOKEN', 'QE_SUPABASE_URL', 'QE_SUPABASE_PUBLISHABLE_KEY', 'QE_SQLITE_PATH', 'VERCEL', 'ALPACA_PAPER_KEY_ID', 'ALPACA_PAPER_SECRET_KEY', 'PUBLIC_READONLY_SECRET', 'PUBLIC_ACCOUNT_ID', 'QE_CIO_ENABLED', 'QE_CIO_API_KEY', 'QE_CIO_MODEL', 'QE_CIO_DAILY_LIMIT')
    config = {key: os.environ[key] for key in keys if key in os.environ} if env is None else dict(env)
    auth_mode = config.get('QE_AUTH_MODE', 'local')
    token = config.get('QE_LOCAL_TOKEN', '')
    url = config.get('QE_SUPABASE_URL', '').rstrip('/')
    public_key = config.get('QE_SUPABASE_PUBLISHABLE_KEY', '')
    transport = client or httpx.Client(timeout=10)
    if auth_mode not in ('local', 'supabase'):
        raise RuntimeError('QE_AUTH_MODE must be local or supabase')
    if auth_mode == 'local' and config.get('VERCEL'):
        raise RuntimeError('Local authentication/storage is forbidden on Vercel')
    if auth_mode == 'supabase' and (urlparse(url).scheme != 'https' or not public_key):
        raise RuntimeError('Supabase mode requires an HTTPS project URL and publishable key')
    database = store
    if database is None and auth_mode == 'supabase':
        database = SupabaseStore(url, public_key, transport)
    if database is None and len(token) >= 32:
        database = SQLiteStore(config.get('QE_SQLITE_PATH', 'var/quant-dashboard.sqlite3'))
    app = FastAPI(title='Quant Engine — paper control plane', docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware('http')
    async def security(request: Request, call_next):
        response = await call_next(request)
        response.headers.update({'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
                                 'Referrer-Policy': 'no-referrer', 'X-Frame-Options': 'DENY',
                                 'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"})
        return response

    def identity(request: Request):
        bearer = request.headers.get('Authorization', '')
        if not bearer.startswith('Bearer ') or len(bearer) > 8192:
            raise HTTPException(401, 'Sign in required')
        supplied = bearer[7:]
        if auth_mode == 'local':
            if len(token) < 32 or database is None:
                raise HTTPException(503, 'Configure QE_LOCAL_TOKEN with at least 32 characters')
            if not hmac.compare_digest(supplied.encode(), token.encode()):
                raise HTTPException(401, 'Invalid credentials')
            return ('local-operator', supplied)
        try:
            response = transport.get(url + '/auth/v1/user', headers={'apikey': public_key, 'Authorization': bearer})
        except httpx.HTTPError:
            raise HTTPException(503, 'Authentication service unavailable') from None
        if response.status_code != 200:
            raise HTTPException(401, 'Session expired or invalid')
        user = response.json()
        if not user.get('id') or user.get('is_anonymous'):
            raise HTTPException(403, 'A registered account is required')
        return (user['id'], supplied)

    @app.exception_handler(Conflict)
    async def conflict(request, exc):
        return JSONResponse({'detail': 'Settings changed in another session. Refresh and review before saving.'}, status_code=409)

    @app.exception_handler(Unavailable)
    @app.exception_handler(sqlite3.Error)
    async def unavailable(request, exc):
        return JSONResponse({'detail': 'Configuration storage unavailable; no change confirmed.'}, status_code=503)

    @app.get('/')
    def shell():
        return FileResponse(STATIC / 'core.html')

    @app.get('/advanced')
    def advanced_shell():
        return FileResponse(STATIC / 'index.html')

    @app.get('/api/session')
    def session():
        return {'auth_mode': auth_mode}

    @app.post('/api/login')
    def login(body: Login):
        if auth_mode == 'local':
            if len(token) < 32:
                raise HTTPException(503, 'Local access is not configured')
            if not hmac.compare_digest(body.password.encode(), token.encode()):
                raise HTTPException(401, 'Invalid credentials')
            return {'access_token': token}
        try:
            response = transport.post(url + '/auth/v1/token?grant_type=password',
                                      headers={'apikey': public_key}, json=body.model_dump())
        except httpx.HTTPError:
            raise HTTPException(503, 'Authentication service unavailable') from None
        if response.status_code != 200:
            raise HTTPException(401, 'Sign-in failed')
        return {'access_token': response.json()['access_token']}

    @app.post('/api/paper-worker/refresh-token')
    def paper_worker_refresh_token(body: Login, who=Depends(identity)):
        if auth_mode != 'supabase':
            raise HTTPException(400, 'Refresh tokens are only used in Supabase authentication mode')
        relay_owner = config.get('QE_RELAY_OWNER_ID')
        if relay_owner and who[0] != relay_owner:
            raise HTTPException(403, 'Owner account required')
        try:
            response = transport.post(url + '/auth/v1/token?grant_type=password',
                                      headers={'apikey': public_key}, json=body.model_dump())
        except httpx.HTTPError:
            raise HTTPException(503, 'Authentication service unavailable') from None
        if response.status_code != 200:
            raise HTTPException(401, 'Sign-in failed')
        try:
            data = response.json()
        except ValueError:
            raise HTTPException(503, 'Authentication service returned an invalid response') from None
        user = data.get('user') if isinstance(data, dict) else None
        if not isinstance(user, dict) or user.get('is_anonymous') or user.get('id') != who[0]:
            raise HTTPException(403, 'Credentials must match the signed-in owner')
        access = data.get('access_token')
        refresh = data.get('refresh_token')
        if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh:
            raise HTTPException(503, 'Authentication service returned an incomplete session')
        return JSONResponse(
            {'access_token': access, 'refresh_token': refresh, 'expires_in': data.get('expires_in')},
            headers={'Cache-Control': 'no-store', 'Pragma': 'no-cache'},
        )

    @app.get('/api/state')
    def state(who=Depends(identity)):
        try:
            current, version = database.read(*who)
            return view(current, version)
        except ValidationError:
            raise HTTPException(503, 'Stored configuration is invalid; entries unavailable') from None

    @app.get('/api/history')
    def history(who=Depends(identity)):
        return database.history(*who)

    @app.get('/api/accounts')
    def accounts(who=Depends(identity)):
        # Read-only snapshots. Missing keys are "not connected"; never fail the page.
        snapshot = accounts_snapshot(config, client=brokers_client)
        snapshot['execution_active'] = False
        return snapshot

    @app.post('/api/commands')
    def command(body: Command, who=Depends(identity)):
        try:
            current, version = database.read(*who)
        except ValidationError:
            raise HTTPException(503, 'Stored configuration is invalid') from None
        if version != body.version:
            raise Conflict()
        try:
            updated = transition(current, body, who[0], datetime.now(timezone.utc))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        version = database.save(*who, version, updated, body.action + ': ' + body.reason)
        return view(updated, version)

    app.include_router(core_router(database, identity, config))
    research_routes = research_router(database, identity, config, history_client)
    app.include_router(research_routes)
    run_research = next(route.endpoint for route in research_routes.routes if route.path == "/api/research/runs" and "POST" in route.methods)
    app.include_router(terminal_router(database, identity, config, run_research, history_client))
    app.include_router(alpha_router(database, identity, config=config, history_client=history_client))
    app.include_router(shadow_router(database, identity, config, history_client, cio_client))
    app.include_router(queue_router(database, identity, config, history_client, cio_client))

    app.mount('/static', StaticFiles(directory=STATIC), name='static')
    return app


app = create_app()
