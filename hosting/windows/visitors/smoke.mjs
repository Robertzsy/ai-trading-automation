// Offline integration against the installed 2.4.0 Windows product. Run with
// node smoke.mjs <clean application tree> <bundled python.exe> <scratch parent>.
// The injected launcher uses synthetic private homes under the current user.
// OS account/ACL provisioning must also be tested on the deployment host.
import assert from 'node:assert/strict';
import http from 'node:http';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { access, mkdtemp, mkdir, readFile, writeFile } from 'node:fs/promises';
import { spawn, execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { createGateway } from './gateway.mjs';
import { windowsRunner } from './runner.mjs';

const here=path.dirname(fileURLToPath(import.meta.url));
const argv=process.argv.slice(2);
const canary=argv[0]==='--canary';
const [appRoot,python,scratch]=canary ? [] : argv.map(p=>path.resolve(p));
if (!canary && (!appRoot || !python || !scratch)) throw new Error('Pass the application, bundled Python and scratch directory');
const dir=canary ? null : await mkdtemp(path.join(scratch,'visitor-check-'));
const site=canary ? argv[1] : 'demo.example.test';
const capacity=canary ? Number(argv[2] ?? 3) : 3;
if (![2,3].includes(capacity)) throw new Error('Use the configured capacity of 2 or 3');
const children=new Map(), visits=new Set();
const pause=ms=>new Promise(resolve=>setTimeout(resolve,ms));
const ps=path.join(process.env.SystemRoot,'System32/WindowsPowerShell/v1.0/powershell.exe');
async function launch(action,id,state) {
  if (action==='Retire') {
    const proc=children.get(id);
    if (proc && proc.exitCode===null && proc.signalCode===null) {
      await promisify(execFile)('taskkill.exe',['/pid',String(proc.pid),'/t','/f'],{windowsHide:true}).catch(()=>{});
      if (proc.exitCode===null && proc.signalCode===null) await new Promise(resolve=>proc.once('exit',resolve));
    }
    children.delete(id);
    return;
  }
  const prefix=path.join(state,id);
  await promisify(execFile)(ps,['-NoProfile','-NonInteractive','-ExecutionPolicy','Bypass','-File',
    path.join(here,'certificate.ps1'),'-HostName',site,'-OutputPrefix',prefix],{windowsHide:true});
  const env={};
  for (const name of ['SystemRoot','WINDIR','SystemDrive','COMSPEC','PATHEXT','PATH','ProgramData','ProgramFiles','ProgramFiles(x86)','PROCESSOR_ARCHITECTURE','COMPUTERNAME','USERNAME','USERDOMAIN']) {
    if(process.env[name]) env[name]=process.env[name];
  }
  const home=path.join(dir,'fake-profile-'+id);
  for(const key of ['USERPROFILE','APPDATA','LOCALAPPDATA','TEMP','TMP']) {
    env[key]=path.join(home,key);
    await mkdir(env[key],{recursive:true});
  }
  const script="import sys,json,pathlib;sys.path.insert(0,sys.argv[1]);from guest import run;sys.exit(run(json.loads(pathlib.Path(sys.argv[2]).read_text()),pathlib.Path(sys.argv[3])))";
  const proc=spawn(python,['-s','-B','-u','-c',script,here,prefix+'.json',path.join(home,'data')],{windowsHide:true,env,stdio:['ignore','ignore','pipe']});
  let failure='';
  proc.stderr.on('data',b=>{ failure=(failure+b).slice(-450); });
  proc.on('exit',code=>{ if(code && !children.get(id)?.killed && failure) console.error('Synthetic worker exit',code,failure.replace(/token=\S+/gi,'[redacted]')); });
  children.set(id,proc);
}
const replyText='Offline reply for the isolated visitor';
const promptText='Visitor acceptance message using the local fixture';
let receivedPrompt=false;
const fake=http.createServer(async (req,res)=>{
  const chunks=[];
  for await (const chunk of req) chunks.push(chunk);
  const body=JSON.parse(Buffer.concat(chunks));
  if (JSON.stringify(body.messages).includes(promptText)) receivedPrompt=true;
  const message={id:'msg_local_fixture',type:'message',role:'assistant',model:body.model,
    content:[],stop_reason:null,stop_sequence:null,usage:{input_tokens:5,output_tokens:0}};
  if (!body.stream) {
    res.writeHead(200,{'content-type':'application/json'});
    return res.end(JSON.stringify({...message,content:[{type:'text',text:replyText}],stop_reason:'end_turn'}));
  }
  res.writeHead(200,{'content-type':'text/event-stream'});
  const events=[{type:'message_start',message},
    {type:'content_block_start',index:0,content_block:{type:'text',text:''}},
    {type:'content_block_delta',index:0,delta:{type:'text_delta',text:replyText}},
    {type:'content_block_stop',index:0},
    {type:'message_delta',delta:{stop_reason:'end_turn',stop_sequence:null},usage:{output_tokens:7}},
    {type:'message_stop'}];
  for(const entry of events) res.write('event: '+entry.type+'\ndata: '+JSON.stringify(entry)+'\n\n');
  res.end();
});
if (!canary) await new Promise(resolve=>fake.listen(0,'127.0.0.1',resolve));
const runner=canary ? null : await windowsRunner({appRoot,stateRoot:dir,publicHost:site,launch,
  providerKey:'local-fake-provider',fetchProvider:(opts,cb)=>http.request({...opts,hostname:'127.0.0.1',port:fake.address().port},cb)});
let clockAdvance=0;
const gateway=canary ? null : createGateway({publicHost:site,runner,capacity,now:()=>Date.now()+clockAdvance,onError:console.error});
if (gateway) await new Promise(resolve=>gateway.server.listen(0,'127.0.0.1',resolve));
const port=canary ? 4580 : gateway.server.address().port;
async function request(route,method='GET',cookie='',data) {
  return new Promise((resolve,reject)=>{
    const req=http.request({hostname:'127.0.0.1',port,path:route,method,agent:false,
      headers:{host:site,origin:'https://'+site,cookie,'content-type':'application/json'}},res=>{
      const chunks=[];res.on('data',b=>chunks.push(b));res.on('end',()=>resolve({code:res.statusCode,headers:res.headers,text:Buffer.concat(chunks).toString()}));
    }); req.on('error',reject);req.end(data && JSON.stringify(data));
  });
}
async function start(retry=false) {
  let r=await request('/_visit/start','POST');
  const deadline=Date.now()+90_000;
  while (retry && r.code===429 && Date.now()<deadline) {
    await pause(500);
    r=await request('/_visit/start','POST');
  }
  assert.equal(r.code,303);assert.match(r.headers['set-cookie'][0],/HttpOnly/);
  const cookie=r.headers['set-cookie'][0].split(';')[0];
  visits.add(cookie);
  return cookie;
}
async function ready(cookie) {
  const limit=Date.now()+195000;
  while(Date.now()<limit) {
    const r=await request('/api/investment/config','GET',cookie);
    if(r.code===200 && JSON.parse(r.text).config) return;
    assert.equal(r.code,503,'worker status '+r.code);
    await pause(600);
  }
  throw new Error('Native workspace startup timed out');
}
const config=async c=>JSON.parse((await request('/api/investment/config','GET',c)).text).config;
let rpcId=0;
async function rpc(cookie, method, payload={}) {
  const id='visitor-test-'+(++rpcId);
  const endpoint='session/'+method;
  const args=method==='list' ? {_request:payload} : {request:payload};
  const result=await request('/api/'+endpoint,'POST',cookie,{type:'client-request',rpcId:id,method:endpoint,payload:{args}});
  assert.equal(result.code,200,'RPC '+method+' HTTP '+result.code);
  const envelope=JSON.parse(result.text);
  assert.equal(envelope.rpcId,id);
  return envelope.result;
}
async function hasChat(cookie, sessionId) {
  const list=await rpc(cookie,'list');
  assert.equal(list.ok,true,list.error?.message);
  return list.value.items.some(item=>item.sessionId===sessionId);
}
async function ws(cookie,keep=false) {
  return new Promise((resolve,reject)=>{
    const request=http.request({host:'127.0.0.1',port,path:'/api/remote.mux',headers:{host:site,origin:'https://'+site,cookie,
      upgrade:'websocket',connection:'Upgrade','sec-websocket-key':Buffer.alloc(16,3).toString('base64'),'sec-websocket-version':'13'}});
    request.once('upgrade',(res,socket)=>{
      if (keep) resolve(socket);
      else {socket.destroy();resolve(res.statusCode);}
    });
    request.once('response',res=>{res.resume();resolve(res.statusCode);});
    request.once('error',reject);request.end();
  });
}
try {
  assert.equal((await request('/api/investment/config')).code,401);
  assert.equal((await request('/')).code,200);
  const cookies=await Promise.all(Array.from({length:capacity},()=>start()));
  const [a,b]=cookies;
  assert.equal(new Set(cookies).size,capacity);
  assert.equal((await request('/_visit/start','POST')).code,429);
  await Promise.all(cookies.map(ready));
  assert.equal((await request('/','GET',a)).code,200);
  assert.equal(await ws(a),101);
  assert.equal(await ws(b),101);
  const chat=await rpc(a,'create');
  assert.equal(chat.ok,true);
  const sessionId=chat.value.sessionId;
  assert.ok(sessionId);
  assert.equal((await rpc(a,'rename',{sessionId,title:'Private smoke conversation'})).ok,true);
  assert.deepEqual(await Promise.all(cookies.map(cookie=>hasChat(cookie,sessionId))),cookies.map(cookie=>cookie===a));
  const own=await rpc(a,'projections',{sessionId});
  assert.equal(own.ok,true);
  assert.match(JSON.stringify(own.value),/Private smoke conversation/);
  const other=await rpc(b,'projections',{sessionId});
  assert.ok(!other.ok || other.value===null);
  if (!canary) {
    const prompt=await rpc(a,'prompt',{sessionId,requestId:crypto.randomUUID(),mode:'queue',
      content:[{type:'text',text:promptText}]});
    assert.equal(prompt.ok,true,prompt.error?.message);
    let replyVisible=false;
    for(let i=0;i<100 && !replyVisible;i++) {
      await pause(250);
      const result=await rpc(a,'projections',{sessionId});
      replyVisible=result.ok && JSON.stringify(result.value).includes(replyText);
    }
    assert.equal(receivedPrompt,true,'The native chat must reach the loopback model fixture');
    assert.ok(replyVisible,'Expected assistant reply in the native conversation');
    const isolated=await rpc(b,'projections',{sessionId});
    assert.ok(!isolated.ok || isolated.value===null);
    // Insert controlled research and paper-position fixtures only in the
    // synthetic home whose native session journal was just created.
    let owner;
    for (const id of children.keys()) {
      const data=path.join(dir,'fake-profile-'+id,'data');
      const file=path.join(data,'storages','session_projcache','sessions',sessionId+'.json');
      try { await access(file); owner=data; break; } catch (error) { if (error.code!=='ENOENT') throw error; }
    }
    assert.ok(owner,'Expected the owning synthetic home');
    const reports=path.join(owner,'runtime','reports');
    const index=path.join(reports,'index.json');
    const rows=JSON.parse(await readFile(index,'utf8'));
    const cycle='visitor-fixture-report';
    rows.push({cycle_id:cycle,market:'us',label:'Owner research fixture',report_file:cycle+'.md',status:'completed'});
    await writeFile(path.join(reports,cycle+'.md'),'# Research visible to visitor A');
    await writeFile(index,JSON.stringify(rows));
    const paperFile=path.join(owner,'runtime','data','portfolio.json');
    const paper=JSON.parse(await readFile(paperFile,'utf8'));
    paper.accounts.us.holdings[0].name='Visitor A paper position';
    await writeFile(paperFile,JSON.stringify(paper));
    for (const cookie of cookies) {
      const report=await request('/api/investment/reports?action=content&cycle_id='+cycle,'GET',cookie);
      assert.equal(report.text.includes('Research visible to visitor A'),cookie===a);
      const summary=JSON.parse((await request('/api/investment/summary','GET',cookie)).text);
      assert.equal(JSON.stringify(summary.portfolios.us).includes('Visitor A paper position'),cookie===a);
    }
  } else {
    for (const cycle of ['20261011-us-manual-639b9f8c','20261011-hk-ui-test-20261011-7d2f5265']) {
      const report=await request('/api/investment/reports?action=content&cycle_id='+cycle,'GET',a);
      assert.equal(report.code,200);
      assert.ok(JSON.parse(report.text).content?.length>0,'Published report missing');
    }
  }
  const changed=await request('/api/investment/config','POST',a,{changes:{'ui.language':'zh'}});
  assert.equal(JSON.parse(changed.text).ok,true);
  assert.deepEqual(await Promise.all(cookies.map(async v=>(await config(v)).ui.language)),cookies.map(v=>v===a?'zh':'en'));
  assert.equal((await request('/_visit/end','POST',a)).code,303);
  assert.equal((await request('/api/investment/config','GET',a)).code,401);
  assert.equal(await ws(a),401);
  const d=await start(true); await ready(d);
  assert.equal(await hasChat(d,sessionId),false);
  assert.equal((await config(d)).ui.language,'en');
  assert.equal((await config(b)).ui.language,'en');
  assert.equal((await request('/api/investment/config','GET',a)).code,401);
  if (!canary) {
    const attached=await ws(d,true);
    try {
      clockAdvance+=6*60_000;
      gateway.expire();
      assert.equal((await request('/api/investment/config','GET',b)).code,401);
      assert.equal((await config(d)).ui.language,'en');
      clockAdvance+=40*60_000;
      gateway.expire();
      assert.equal((await request('/api/investment/config','GET',d)).code,401);
    } finally { attached.destroy(); }
    console.log('PASS offline assistant reply, private reports and portfolio, disconnected idle expiry, active WebSocket and hard expiry.');
  }
  console.log('PASS native product:',capacity,'simultaneous workspaces; additional visitor refused; WebSockets; private chats, settings and refresh; clean reassignment.');
} finally {
  await Promise.allSettled([...visits].map(cookie=>request('/_visit/end','POST',cookie)));
  if (gateway) await gateway.close();
  if (runner) await runner.shutdown();
  if (fake.listening) fake.close();
}
