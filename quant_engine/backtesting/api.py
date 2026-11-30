"""Authenticated research API; registration never promotes or activates a strategy."""

from fastapi import APIRouter, Depends, HTTPException, Response

from quant_engine.backtesting.alpaca import DataUnavailable, import_alpaca
from quant_engine.backtesting.data import dataset_payload, demo_csv
from quant_engine.backtesting.engine import ENGINE_VERSION, RULES, TEMPLATES
from quant_engine.backtesting.execution import execute_run
from quant_engine.backtesting.models import (
    ALLOWED_RESEARCH_LOOKBACK_DAYS,
    DEFAULT_RESEARCH_LOOKBACK_DAYS,
    MAX_RESEARCH_LOOKBACK_DAYS,
    AlpacaImport,
    RunRequest,
    Upload,
)
from quant_engine.backtesting.store import ResearchStore
from quant_engine.backtesting.symbols import SUPPORTED_RESEARCH_SYMBOLS
from quant_engine.dashboard.store import Conflict


def router(database, identity, config, history_client=None):
    api = APIRouter(prefix='/api/research')
    store = ResearchStore(database) if database is not None else None

    def save_dataset(who, record_id, payload):
        existing = store.get(*who, 'dataset', record_id)
        if existing is None:
            try:
                store.append(*who, 'dataset', record_id, payload)
            except Conflict:
                if store.get(*who, 'dataset', record_id) is None:
                    raise
        return {'id':record_id, **payload['meta']}

    @api.get('/catalog')
    def catalog(who=Depends(identity)):
        return {
            'templates': TEMPLATES,
            'rules': RULES,
            'engine_version': ENGINE_VERSION,
            'symbols': list(SUPPORTED_RESEARCH_SYMBOLS),
            'allowed_lookback_days': list(ALLOWED_RESEARCH_LOOKBACK_DAYS),
            'default_lookback_days': DEFAULT_RESEARCH_LOOKBACK_DAYS,
            'max_lookback_days': MAX_RESEARCH_LOOKBACK_DAYS,
        }

    @api.get('/datasets')
    def datasets(who=Depends(identity)):
        return [{'id':r['id'],'created_at':r['created_at'],**r['payload']['meta']} for r in store.list(*who,'dataset')]

    @api.post('/datasets')
    def upload(body: Upload, who=Depends(identity)):
        try:
            record_id, payload = dataset_payload(body.csv, body.symbol, body.source, body.kind)
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from None
        return save_dataset(who, record_id, payload)

    @api.post('/demo')
    def demo(who=Depends(identity)):
        record_id, payload = dataset_payload(demo_csv(),'SPY','Manufactured deterministic demo; not historical market data','synthetic')
        return save_dataset(who,record_id,payload)

    @api.post('/alpaca')
    def alpaca(body: AlpacaImport, who=Depends(identity)):
        try:
            record_id, payload = import_alpaca(body,config,client=history_client)
        except DataUnavailable as exc:
            raise HTTPException(503,str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from None
        return save_dataset(who,record_id,payload)

    @api.get('/datasets/{record_id}/csv')
    def export_data(record_id: str, who=Depends(identity)):
        record = store.get(*who,'dataset',record_id)
        if record is None:
            raise HTTPException(404,'Dataset not found')
        return Response(record['payload']['csv'],media_type='text/csv',headers={'Content-Disposition':'attachment; filename="dataset.csv"'})

    @api.get('/runs')
    def runs(who=Depends(identity)):
        # Intent records remain visible if a serverless invocation ends before saving its result.
        trials = store.list(*who,'trial')
        results = {r['id']:r for r in store.list(*who,'result')}
        return [{'id':t['id'],'created_at':t['created_at'],**t['payload'],
                 'status':results[t['id']]['payload']['status'] if t['id'] in results else 'incomplete',
                 'metrics':results[t['id']]['payload'].get('metrics') if t['id'] in results else None} for t in trials]

    @api.get('/runs/{record_id}')
    def result(record_id: str, who=Depends(identity)):
        record = store.get(*who,'result',record_id)
        if record is None:
            raise HTTPException(404,'Result not found; trial may be incomplete')
        return record

    @api.get('/runs/{record_id}/paper-context')
    def paper_context(record_id: str, who=Depends(identity)):
        trial = store.get(*who, 'trial', record_id)
        result = store.get(*who, 'result', record_id)
        if not trial or not result:
            raise HTTPException(404, 'Completed owned research run required')
        state, version = database.read(*who)
        return {'owner': who[0], 'version': version,
                'state': state.model_dump(mode='json'), 'trial': trial, 'result': result}

    @api.post('/runs')
    def run(body: RunRequest, who=Depends(identity)):
        return execute_run(database, store, body, who)

    return api
