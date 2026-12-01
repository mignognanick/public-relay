"""Authenticated research-only endpoints; no execution capability."""
from typing import Literal
from uuid import uuid4
import httpx
from quant_engine.backtesting.store import ResearchStore
from quant_engine.backtesting.data import parse_csv
from quant_engine.gex.comparison import compare
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from quant_engine.gex.service import GexService


class Settings(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: int = Field(ge=0)
    enabled: bool
    reason: str = Field(min_length=3, max_length=300)


class Collect(BaseModel):
    model_config = ConfigDict(extra='forbid')
    symbol: Literal['SPY', 'QQQ'] = 'SPY'
    scope: Literal['0dte', '0_30d'] = '0dte'


def router(database, identity, config, client=None):
    api = APIRouter(prefix='/api/gex')
    service = GexService(database, config, client)

    @api.get('/settings')
    def settings(who=Depends(identity)):
        return service.settings(who)

    @api.post('/settings')
    def configure(body: Settings, who=Depends(identity)):
        return service.configure(who, body.version, body.enabled, body.reason)

    @api.post('/collect')
    def collect(body: Collect, who=Depends(identity)):
        try:
            return service.collect(who, body.symbol, body.scope)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @api.post('/collector/tick')
    def tick(who=Depends(identity)):
        if not service.settings(who)['enabled']:
            return dict(status='disabled', snapshots=[])
        try:
            if not service.provider.session_open(service.clock()):
                return dict(status='outside_session', snapshots=[])
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return dict(status='calendar_unavailable', snapshots=[])
        return dict(status='completed', snapshots=[service.collect(who, symbol, scope)
            for symbol in ('SPY', 'QQQ') for scope in ('0dte', '0_30d')])

    @api.get('/latest')
    def latest(symbol: Literal['SPY', 'QQQ']='SPY', scope: Literal['0dte', '0_30d']='0dte', who=Depends(identity)):
        return service.context(who, symbol, scope)

    @api.get('/history')
    def history(symbol: Literal['SPY', 'QQQ']='SPY', scope: Literal['0dte', '0_30d']='0dte', offset: int=Query(default=0, ge=0, le=1000000), who=Depends(identity)):
        rows = service.history(who, symbol, scope, offset=offset)
        return dict(snapshots=rows, limit=500, possibly_truncated=len(rows)==500, next_offset=offset+len(rows) if len(rows)==500 else None)

    @api.get('/inputs/{part_id}')
    def inputs(part_id: str, who=Depends(identity)):
        row = service.store.get(*who, 'gex_inputs', part_id)
        if not row:
            raise HTTPException(404, 'Owned input part not found')
        return row

    @api.get('/audit')
    def audit(who=Depends(identity)):
        return service.store.list(*who, 'gex_settings')

    @api.post('/comparisons/{run_id}')
    def comparison(run_id: str, scope: Literal['0dte', '0_30d']='0dte', who=Depends(identity)):
        research = ResearchStore(database)
        trial = research.get(*who, 'trial', run_id)
        result = research.get(*who, 'result', run_id)
        if not trial or not result or result['payload'].get('status') != 'completed':
            raise HTTPException(404, 'Completed owned run not found')
        dataset = research.get(*who, 'dataset', trial['payload']['request']['dataset_id'])
        report = result['payload']['report']
        snapshots = service.history(who, report['dataset']['symbol'], scope, limit=30000)
        payload = compare(report, parse_csv(dataset['payload']['csv']), snapshots, scope, len(snapshots)==30000)
        payload.update(id=str(uuid4()), run_id=run_id)
        for split, summary in payload['splits'].items():
            evidence = summary.pop('evidence')
            parts = [dict(kind='gex_comparison_part', id=payload['id']+':'+split+':'+str(i//100),
                parent=payload['id'], payload={'evidence':evidence[i:i+100]}) for i in range(0,len(evidence),100)]
            for i in range(0,len(parts),10):
                service.store.commit(*who, parts[i:i+10])
            summary['evidence_parts'] = [p['id'] for p in parts]
        service.store.commit(*who, [dict(kind='gex_comparison', id=payload['id'], parent=run_id, payload=payload)])
        return payload

    @api.get('/comparison-parts/{part_id}')
    def comparison_part(part_id: str, who=Depends(identity)):
        row = service.store.get(*who, 'gex_comparison_part', part_id)
        if not row:
            raise HTTPException(404, 'Owned comparison evidence not found')
        return row

    @api.get('/comparisons')
    def comparisons(who=Depends(identity)):
        return service.store.list(*who, 'gex_comparison')

    return api
