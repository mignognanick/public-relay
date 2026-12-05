"""Explicit persistent development worker. No scheduler service is required."""
import argparse
import asyncio
import os
from urllib.parse import urlparse
from uuid import uuid4
import httpx
from quant_engine.relay.control import digest
from quant_engine.relay.execution import RelayJournal, Runner, PaperSettings, legacy
from quant_engine.relay.models import Configuration


class Dashboard:
    def __init__(self,base,token,worker_id,client=None,email=None,password=None):
        parsed=urlparse(base)
        if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ('','/'):
            raise ValueError('Dashboard origin required')
        if parsed.scheme!='https' and not (parsed.scheme=='http' and parsed.hostname in ('localhost','127.0.0.1')):
            raise ValueError('HTTPS or loopback required')
        if not token and not (email and password):
            raise ValueError('Development dashboard session required')
        self.base,self.worker_id=base.rstrip('/'),worker_id
        self.client=client or httpx.Client(timeout=15,follow_redirects=False)
        self.headers={'Authorization':'Bearer '+token}
        self.email,self.password=email,password

    def call(self,path,body=None):
        response=self.client.request('POST' if body is not None else 'GET',self.base+'/api/core'+path,
            headers=self.headers,json=body)
        if response.status_code==401 and self.email and self.password:
            login=self.client.post(self.base+'/api/login',json={'email':self.email,'password':self.password})
            login.raise_for_status()
            self.headers={'Authorization':'Bearer '+login.json()['access_token']}
            response=self.client.request('POST' if body is not None else 'GET',self.base+'/api/core'+path,
                headers=self.headers,json=body)
        response.raise_for_status()
        return response.json()

    def context(self,event):
        # Claim endpoint re-evaluates every queued entry against current configuration.
        claim=self.call('/worker/claim/'+digest(event.event_id),{'worker_id':self.worker_id})
        current=self.call('/state')
        if event.intent=='entry' and claim['assessment']['configuration_version']!=current['version']:
            claim['assessment']={'allowed':False,'reason':'Configuration changed during review; signal blocked'}
        return {**claim,'configuration':current['configuration']}


async def cycle(runner,dashboard):
    # Always protect/reconcile known positions before asking the control plane for new work.
    reconciled=await runner.reconcile()
    try:
        jobs=dashboard.call('/worker/pending')
        outcomes=[]
        for job in jobs:
            claim=dashboard.call('/worker/claim/'+job['id'],{'worker_id':dashboard.worker_id})
            await runner.reconcile()
            result=await runner.process(claim['event'])
            dashboard.call('/worker/result/'+job['id'],{'worker_id':dashboard.worker_id,**result})
            outcomes.append(result['status'])
        dashboard.call('/worker/heartbeat',dict(worker_id=dashboard.worker_id,status='connected',
            reason='Paper-only existing relay worker',details={'reconciliation':reconciled,'outcomes':outcomes,'risk':runner.risk.status()}))
    except (httpx.HTTPError,ValueError,KeyError,legacy.Reject):
        runner.journal.event('control_plane_unavailable',{'reason':'Entries blocked; known positions remain under reconciliation'})


def main():
    parser=argparse.ArgumentParser(description='Paper-only TradingView relay worker')
    parser.add_argument('--base-url',default='http://127.0.0.1:8765')
    parser.add_argument('--directory',required=True)
    parser.add_argument('--week-start-equity',help='Verified current-week starting equity; required on first activation and each new week')
    parser.add_argument('--once',action='store_true')
    args=parser.parse_args()
    if os.environ.get('QE_CORE_PAPER_ENABLED')!='true':
        parser.exit(1,'Worker not enabled. Review the paper-only setup instructions first.\n')
    journal=RelayJournal(args.directory)
    with journal.locked():
        worker_id=journal.meta('core_worker_id') or digest(str(uuid4()))
        journal.meta('core_worker_id',worker_id)
        dashboard=Dashboard(args.base_url,os.environ.get('QE_CORE_TOKEN',''),worker_id,
            email=os.environ.get('QE_CORE_EMAIL'),password=os.environ.get('QE_CORE_PASSWORD'))
        dashboard.call('/worker/bind',{'worker_id':worker_id})
        conf=Configuration.model_validate(dashboard.call('/state')['configuration'])
        # Explicit constructor: never inherit MODE=LIVE or production relay environment settings.
        settings=PaperSettings(mode='PAPER',requested_mode='PAPER',alpaca_base_url=legacy.PAPER_BASE_URL,
            alpaca_key_id=os.environ.get('ALPACA_PAPER_KEY_ID',''),alpaca_secret_key=os.environ.get('ALPACA_PAPER_SECRET_KEY',''),
            public_secret=os.environ.get('PUBLIC_READONLY_SECRET',''),allowlist={i.symbol for i in conf.instruments},
            take_profit=False,order_qty=5,max_qty=5)
        if not settings.alpaca_key_id or not settings.alpaca_secret_key or not settings.public_secret:
            parser.exit(1,'Private development paper credentials and Public read-only data access are required.\n')
        runner=Runner(journal,settings,legacy.PublicClient(settings),legacy.AlpacaClient(settings),dashboard.context)
        async def loop():
            if args.week_start_equity:
                await runner.activate(args.week_start_equity)
            while True:
                await cycle(runner,dashboard)
                if args.once:
                    return
                await asyncio.sleep(5)
        try:
            asyncio.run(loop())
        except (KeyboardInterrupt,httpx.HTTPError,ValueError,legacy.Reject):
            parser.exit(1,'Worker stopped. Broker-held stops remain; review local journal before restarting.\n')


if __name__=='__main__':
    main()
