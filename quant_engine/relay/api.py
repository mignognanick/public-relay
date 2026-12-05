"""Authenticated dashboard and bounded webhook intake. Never places broker orders."""
import hmac
import json
from uuid import uuid4
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field, ValidationError
from quant_engine.dashboard.store import Conflict
from quant_engine.relay.control import Control, effective
from quant_engine.relay.models import Model, Change, Configuration, Event
from quant_engine.risk.config import RiskConfig
from quant_engine.relay.session import OwnerSession


class Worker(Model):
    worker_id: str = Field(pattern=r'^[a-f0-9]{64}$')


class Report(Worker):
    status: str = Field(max_length=40)
    reason: str = Field(default='', max_length=1000)
    details: dict = Field(default_factory=dict)


def router(database, identity, config):
    api=APIRouter(prefix='/api/core')
    control=Control(database)
    session=OwnerSession(config, getattr(database, "client", None))

    def binding(who, worker_id):
        row=control.store.get(*who,'core_binding','worker')
        if not row or row['payload']['worker_id']!=worker_id:
            raise HTTPException(409,'Worker does not match the pinned execution journal')

    @api.get('/state')
    def state(who=Depends(identity)):
        settings=control.configuration(who)
        conf=Configuration.model_validate(settings['configuration'])
        regimes={i.symbol:effective(conf,i.symbol,control.regime(who,i.symbol),control.clock()) for i in conf.instruments}
        workers=control.store.list(*who,'core_worker',limit=1)
        worker=workers[0] if workers else None
        return dict(**settings,regimes=regimes,risk_limits=RiskConfig().public_view(),worker=worker,
            webhook_configured=len(config.get('QE_RELAY_WEBHOOK_SECRET',''))>=32,
            execution_mode='PAPER', public_execution=False)

    @api.post('/configuration')
    def configure(body:Change,who=Depends(identity)):
        try:
            return control.save(who,body)
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from None

    @api.get('/activity')
    def activity(who=Depends(identity)):
        rows=[]
        for kind in ('core_event','core_result','core_config','core_worker','core_error'):
            rows.extend(dict(kind=kind,**r) for r in control.store.list(*who,kind,limit=100))
        return sorted(rows,key=lambda r:r['created_at'],reverse=True)[:200]

    @api.get('/templates/{strategy_id}')
    def templates(strategy_id:str,who=Depends(identity)):
        conf=Configuration.model_validate(control.configuration(who)['configuration'])
        strategy=next((s for s in conf.strategies if s.id==strategy_id),None)
        if not strategy:
            raise HTTPException(404,'Strategy not found')
        base=dict(passphrase='YOUR_PRIVATE_WEBHOOK_SECRET',kind='signal',strategy_id=strategy.id,
            symbol=strategy.instruments[0],timestamp='{{timenow}}')
        return dict(url_path='/api/core/webhook',entry={**base,'event_id':'UNIQUE_ENTRY_ID','intent':'entry','direction':strategy.directions[0]},
            exit={**base,'event_id':'UNIQUE_EXIT_ID','intent':'exit','position_id':'SAME_UNIQUE_ENTRY_ID'},
            note='Use a unique ID per position and retain it for the exit. Entry BUY direction means long calls; short direction means long puts. Never use strategy order-action placeholders to infer exits.')

    @api.post('/webhook')
    async def webhook(request:Request):
        raw=await request.body()
        if len(raw)>16384:
            raise HTTPException(413,'Webhook exceeds 16 KB')
        try:
            payload=json.loads(raw)
        except (ValueError,UnicodeDecodeError):
            raise HTTPException(400,'JSON object required') from None
        if not isinstance(payload,dict):
            raise HTTPException(400,'JSON object required')
        secret=config.get('QE_RELAY_WEBHOOK_SECRET','')
        supplied=payload.pop('passphrase',None)
        if len(secret)<32 or not isinstance(supplied,str) or not hmac.compare_digest(secret.encode(),supplied.encode()):
            raise HTTPException(401,'Webhook authentication failed')
        # Resolve a dedicated registered owner's existing session; never trust payload ownership.
        token=config.get('QE_LOCAL_TOKEN','') if config.get('QE_AUTH_MODE','local')=='local' else session.token()
        scoped=Request({**request.scope,'headers':[(b'authorization',('Bearer '+token).encode())]})
        who=identity(scoped)
        if config.get('QE_AUTH_MODE','local')!='local' and who[0]!=config.get('QE_RELAY_OWNER_ID'):
            raise HTTPException(403,'Webhook owner is not configured')
        try:
            event=Event.model_validate(payload)
        except ValidationError:
            control.store.commit(*who,[dict(kind='core_error',id=str(uuid4()),payload={'status':'rejected','reason':'Invalid webhook schema'})])
            raise HTTPException(422,'Invalid webhook schema; use a generated template') from None
        return control.ingest(who,event)

    @api.post('/worker/bind')
    def bind(body:Worker,who=Depends(identity)):
        existing=control.store.get(*who,'core_binding','worker')
        if existing:
            binding(who,body.worker_id)
        else:
            control.store.commit(*who,[dict(kind='core_binding',id='worker',payload=body.model_dump())])
        return {'bound':True}

    @api.get('/worker/pending')
    def pending(who=Depends(identity)):
        return control.pending(who)

    @api.post('/worker/claim/{id}')
    def claim(id:str,body:Worker,who=Depends(identity)):
        binding(who,body.worker_id)
        row=control.store.get(*who,'core_signal',id)
        if not row:
            raise HTTPException(404,'Queued signal not found')
        old=control.store.get(*who,'core_claim',id)
        if not old:
            control.store.commit(*who,[dict(kind='core_claim',id=id,payload=body.model_dump())])
        elif old['payload']['worker_id']!=body.worker_id:
            raise Conflict()
        return dict(event=row['payload']['event'],assessment=control.assess(who,Event.model_validate(row['payload']['event'])))

    @api.post('/worker/result/{id}')
    def result(id:str,body:Report,who=Depends(identity)):
        binding(who,body.worker_id)
        if not control.store.get(*who,'core_claim',id):
            raise HTTPException(404,'Claim not found')
        if len(json.dumps(body.model_dump()).encode())>150000:
            raise HTTPException(413,'Report too large')
        return control.result(who,id,body.model_dump())

    @api.post('/worker/heartbeat')
    def heartbeat(body:Report,who=Depends(identity)):
        binding(who,body.worker_id)
        if len(json.dumps(body.model_dump()).encode())>150000:
            raise HTTPException(413,'Report too large')
        control.store.commit(*who,[dict(kind='core_worker',id=str(uuid4()),payload=body.model_dump())])
        return {'recorded':True}

    return api
