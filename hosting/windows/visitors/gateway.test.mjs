import assert from 'node:assert/strict';
import { once } from 'node:events';
import http from 'node:http';
import { test } from 'node:test';
import { createGateway } from './gateway.mjs';
import { modelRelay } from './runner.mjs';

const site = 'demo.example.test';
const origin = 'https://' + site;
async function listen(server) {
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  return server.address().port;
}
function call(port, route, {method = 'GET', headers = {}, data} = {}) {
  return new Promise((resolve, reject) => {
    const req = http.request({hostname:'127.0.0.1', port, path:route, method,
      headers:{host:site, origin, ...headers}, agent:false}, res => {
      const chunks = [];
      res.on('data', chunk => chunks.push(chunk));
      res.on('end', () => resolve({status:res.statusCode, headers:res.headers, text:Buffer.concat(chunks).toString()}));
    });
    req.once('error',reject);
    req.end(data && JSON.stringify(data));
  });
}

test('idle expiry and hard deadline keep an unconfirmed cleanup out of the free pool', async () => {
  let at = 100, finish;
  const retained = new Set();
  const runner = {
    async open(id) { retained.add(id); return {port:80, ca:'test', cookie:'native=test'}; },
    async close(id) { await new Promise(resolve => { finish=resolve; }); retained.delete(id); },
  };
  const gateway = createGateway({publicHost:site, runner, capacity:1, idleMs:30, lifetimeMs:120, now:()=>at});
  const port = await listen(gateway.server);
  const start = () => call(port,'/_visit/start',{method:'POST'});
  const first = await start();
  const cookie = first.headers['set-cookie'][0].split(';')[0];
  assert.match(first.headers['set-cookie'][0], /; Secure; HttpOnly; SameSite=Lax/);
  assert.match(first.headers['cache-control'], /no-store/);
  try {
    assert.equal((await call(port,'/_visit',{headers:{cookie}})).status,200);
    assert.equal((await call(port,'/api/investment/config')).status,401);
    assert.equal((await call(port,'/_visit/start',{method:'POST',headers:{origin:'https://foreign.example'}})).status,403);
    at += 31;
    gateway.expire();
    assert.equal((await call(port,'/api/investment/config',{headers:{cookie}})).status,401);
    assert.equal((await start()).status,429);
    finish();
    await new Promise(resolve => setImmediate(resolve));
    const next = await start();
    assert.equal(next.status,303);
    assert.notEqual(next.headers['set-cookie'][0].split(';')[0],cookie);
    at += 125;
    gateway.expire();
    assert.equal((await start()).status,429);
    finish();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(retained.size,0);
  } finally { finish?.(); await gateway.close(); }
});

test('a refused cleanup holds its slot, then is retried without a restart', async () => {
  let failures = 1;
  const opened = new Set();
  const runner = {
    async open(id) { opened.add(id); return {port:80, ca:'test', cookie:'native=test'}; },
    async close(id) {
      if (failures > 0) { failures--; throw new Error('cleanup refused'); }
      opened.delete(id);
    },
  };
  const errors = [];
  const gateway = createGateway({publicHost:site, runner, capacity:1, idleMs:5_000, lifetimeMs:60_000,
    retryMs:1_000, onError:message => errors.push(message)});
  const port = await listen(gateway.server);
  const start = () => call(port,'/_visit/start',{method:'POST'});
  try {
    const first = await start();
    assert.equal(first.status,303);
    const cookie = first.headers['set-cookie'][0].split(';')[0];
    assert.equal((await call(port,'/_visit',{headers:{cookie}})).status,200);
    // Ending the visit asks the runner to retire it; that request is refused.
    assert.equal((await call(port,'/_visit/end',{method:'POST',headers:{cookie}})).status,303);
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(gateway.status().quarantined,1);
    assert.equal(errors.length,1);
    // The unconfirmed workspace still owns the only slot.
    assert.equal((await start()).status,429);
    // The scheduled retry eventually completes the same cleanup.
    for (let n=0; n<80 && gateway.status().quarantined; n++) await new Promise(resolve => setTimeout(resolve,50));
    assert.equal(gateway.status().quarantined,0);
    assert.equal(opened.size,0);
    assert.equal((await start()).status,303);
  } finally { await gateway.close(); }
});

test('relay honours the operator model allowlist and budgets', async () => {
  let captured;
  const upstream = http.createServer(async (req,res) => {
    const chunks=[];
    for await (const chunk of req) chunks.push(chunk);
    captured = JSON.parse(Buffer.concat(chunks));
    res.setHeader('content-type','application/json'); res.end('{"ok":true}');
  });
  const dest = await listen(upstream);
  const relay = modelRelay('offline-provider', (options, callback) => http.request({...options,hostname:'127.0.0.1',port:dest},callback),
    {models:['deepseek-flash'], budgets:{maxOutputTokens:512, requestsPerVisit:1, requestsPerHour:10, inFlightPerVisit:1}});
  const visit = {requests:0, inFlight:0, abort:new AbortController()};
  const control = http.createServer((req,res) => relay(req,res,visit));
  const port = await listen(control);
  const send = model => call(port,'/anthropic/v1/messages',{method:'POST',
    data:{model,max_tokens:256000,messages:[{role:'user',content:'local fixture'}]}});
  try {
    // A model outside the operator allowlist is refused before the provider is called.
    assert.equal((await send('deepseek-v4-pro')).status,400);
    assert.equal(captured,undefined);
    assert.equal((await send('deepseek-flash')).status,200);
    assert.equal(captured.max_tokens,512);
    // The configured per-visit request budget then closes the relay for this visit.
    assert.equal((await send('deepseek-flash')).status,429);
  } finally { control.close(); upstream.close(); }
});

test('relay accepts the native request size, limits output, and replaces credentials', async () => {
  let captured;
  const upstream = http.createServer(async (req,res) => {
    const chunks=[];
    for await (const chunk of req) chunks.push(chunk);
    captured={body:JSON.parse(Buffer.concat(chunks)), host:req.headers.host, auth:req.headers.authorization};
    res.setHeader('content-type','application/json'); res.end('{"ok":true}');
  });
  const dest = await listen(upstream);
  const relay = modelRelay('offline-provider', (options, callback) => {
    assert.equal(options.hostname,'api.deepseek.com');
    assert.equal(options.path,'/anthropic/v1/messages');
    return http.request({...options,hostname:'127.0.0.1',port:dest},callback);
  });
  const visit={requests:0,inFlight:0,abort:new AbortController()};
  const control = http.createServer((req,res)=>relay(req,res,visit));
  const port=await listen(control);
  try {
    const payload={model:'deepseek-v4-pro',max_tokens:256000,messages:[{role:'user',content:'local fixture'}]};
    const result=await call(port,'/anthropic/v1/messages',{method:'POST',data:payload});
    assert.equal(result.status,200);
    assert.equal(captured.body.max_tokens,16384);
    assert.equal(captured.auth,'Bearer offline-provider');
    assert.equal((await call(port,'/anthropic/v1/files')).status,404);
    assert.equal((await call(port,'/anthropic/v1/messages',{method:'POST',data:{...payload,container:'foreign'}})).status,400);
    visit.requests=32;
    assert.equal((await call(port,'/anthropic/v1/messages',{method:'POST',data:payload})).status,429);
  } finally { control.close(); upstream.close(); }
});
