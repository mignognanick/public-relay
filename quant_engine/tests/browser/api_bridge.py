"""Disposable TestClient bridge for DOM tests in environments without local sockets."""
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

from quant_engine.backtesting.engine import TEMPLATES
from quant_engine.dashboard.app import create_app

TOKEN='backtesting-local-test-token-123456789'
with TemporaryDirectory(prefix='qe-dom-') as directory:
    app=create_app(env={'QE_LOCAL_TOKEN':TOKEN,'QE_RELAY_WEBHOOK_SECRET':TOKEN,
                        'QE_SQLITE_PATH':str(Path(directory)/'state.sqlite')})
    with TestClient(app) as client:
        for version,name in enumerate(TEMPLATES.values()):
            client.post('/api/commands',headers={'Authorization':'Bearer '+TOKEN},
                json={'version':version,'action':'create_strategy','reason':'Disposable UI fixture',
                      'values':{'name':name,'portfolio':'day','thesis':'Test only'}}).raise_for_status()
        for line in sys.stdin:
            request=json.loads(line)
            response=client.request(request['method'],request['path'],
                headers=request.get('headers',{}),content=request.get('body'))
            print(json.dumps({'id':request['id'],'status':response.status_code,
                              'headers':dict(response.headers),'body':response.text}),flush=True)
