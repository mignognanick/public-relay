// HTTP semantics through the real ASGI application, without listening sockets.
import { spawn } from 'node:child_process';
import { createInterface } from 'node:readline';
const python=spawn('.venv/bin/python',['-u','-m','quant_engine.tests.browser.api_bridge'],{
  env:{...process.env,RELAY_NO_AUTOAPP:'1'},stdio:['pipe','pipe','inherit']
});
const pending=new Map();let next=0;
const ref=()=>{python.ref();python.stdout.ref();python.stdin.ref();};
const unref=()=>{python.unref();python.stdout.unref();python.stdin.unref();};
createInterface({input:python.stdout}).on('line',line=>{
  const r=JSON.parse(line),p=pending.get(r.id);pending.delete(r.id);
  p.resolve(new Response(r.body,{status:r.status,headers:r.headers}));
  if(!pending.size)unref();
});
python.on('exit',()=>{for(const p of pending.values())p.reject(Error('ASGI bridge exited'));});
process.on('exit',()=>python.kill());
const original=globalThis.fetch;
globalThis.fetch=(input,options={})=>{
  const url=new URL(input);
  if(url.origin!=='http://127.0.0.1:8766')return original(input,options);
  ref();const id=++next;
  return new Promise((resolve,reject)=>{
    pending.set(id,{resolve,reject});
    python.stdin.write(JSON.stringify({id,path:url.pathname+url.search,method:options.method||'GET',
      headers:Object.fromEntries(new Headers(options.headers)),body:options.body??null})+'\n');
  });
};
unref();
