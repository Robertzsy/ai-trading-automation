import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync,mkdtempSync,rmSync} from 'node:fs';
import {createServer} from 'node:http';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {Readable} from 'node:stream';
import vm from 'node:vm';
import {apply} from '../lib/index.js';

test('stock names require candidate confirmation, and codes keep their selected market',()=>{
  const client=readFileSync(new URL('../lib/client.js',import.meta.url),'utf8');
  const code=client.slice(client.indexOf('function parseAnalysisSymbols('),client.indexOf('function readPendingAnalysis('));
  const context=vm.createContext({Date,Math,crypto:{randomUUID:()=> 'test-id'}});
  vm.runInContext(code+'this.parse=normalizeAnalysisSymbols;',context);
  assert.equal(JSON.stringify(context.parse('700, HK00700, 00700.HK','hk')),JSON.stringify({symbols:['00700'],invalid:[]}));
  assert.equal(JSON.stringify(context.parse('腾讯, 09988','hk')),JSON.stringify({symbols:['09988'],invalid:['腾讯']}));
  assert.equal(JSON.stringify(context.parse('HK00700, AAPL','us')),JSON.stringify({symbols:['AAPL'],invalid:['HK00700']}));
  assert.equal(JSON.stringify(context.parse('aapl AAPL brk.b','us')),JSON.stringify({symbols:['AAPL','BRK.B'],invalid:[]}));
});

test("full workflow launches screening in the background independently of the manual list", async () => {
  const client = readFileSync(new URL("../lib/client.js", import.meta.url), "utf8");
  const parse = client.slice(client.indexOf("function parseAnalysisSymbols("), client.indexOf("function readPendingAnalysis("));
  const actions = client.slice(client.indexOf("const handleStart ="), client.indexOf("const handleStop ="));
  const starts = [], requests = [];
  const context = vm.createContext({
    MAX_ANALYSIS_SYMBOLS: 8, canStart: false, symbols: [], source: "user", market: "us",
    label: "verify", goalId: "goal-1", invalidSymbols: [], symbolOverflow: false, submitting: false,
    quickBusy: "", killSwitch: false, hasRunningRound: false, engineReachable: true,
    canRetry: true, pending: null, run: null,
    setQuickBusy() {}, refreshAll() {}, setNotice() {},
    setSymbolsText: value => { context.screenedText = value; },
    setSource: value => { context.source = value; },
    submitStart: payload => starts.push(JSON.parse(JSON.stringify(payload))),
    jsonFetch: url => {
      requests.push(url);
      return { screening: { selected_symbols: ["aapl", "AAPL", "MSFT"] } };
    },
    tr: key => key,
  });
  vm.runInContext(parse + actions + "this.full = handleFullPipeline; this.start = handleStart; this.screen = handleScreen; this.retry = handleRetry;", context);
  await context.start();
  assert.equal(starts.length, 0);
  const assertFullRequest = (start) => {
    assert.deepEqual(start.symbols, []);
    assert.equal(start.symbolsSource, "screening");
    assert.equal(start.market, "us");
    assert.equal(start.label, "verify");
    assert.equal(start.goalId, "goal-1");
  };
  await context.full();
  assertFullRequest(starts[0]);
  context.symbols = ["BRK.B"];
  context.invalidSymbols = ["Unknown name"];
  context.symbolOverflow = true;
  await context.full();
  assertFullRequest(starts[1]);
  assert.deepEqual(requests, []);

  context.pending = { cycle_id: starts[0].cycleId, market: "us", label: "verify", symbols: [], symbols_source: "screening", goal_id: "goal-1" };
  context.retry();
  assertFullRequest(starts[2]);
  assert.equal(starts[2].cycleId, starts[0].cycleId);
  assert.equal(starts[2].retry, true);

  context.canStart = true;
  await context.start();
  assert.deepEqual(starts[3].symbols, ["BRK.B"]);
  assert.equal(starts[3].symbolsSource, "user");

  await context.screen();
  assert.equal(starts.length, 4);
  assert.equal(context.screenedText, "AAPL,MSFT");
  assert.deepEqual(requests, ["/api/investment/analysis?action=screen&market=us"]);
});

test("Linux requires an authenticated owner for investment routes", async (t) => {
  const previous = process.env.ATA_SERVER_MODE;
  process.env.ATA_SERVER_MODE = "1";
  t.after(() => {
    if (previous === undefined) delete process.env.ATA_SERVER_MODE;
    else process.env.ATA_SERVER_MODE = previous;
  });
  const routes = [];
  let admission = { rejection: 401 };
  apply({
    effect(fn, label) {
      if (label === "ai-trading-automation: investment data proxy") fn();
    },
    connection: { admit: () => admission },
    webServer: { register: (route) => routes.push(route) },
  });
  assert.equal(routes.length, 9);
  assert.ok(routes.some(route => route.path === "/api/investment/quote"));
  for (const [peer, expected] of [[{ rejection: 401 }, 401],
                                  [{ peer: { principal: { kind: "guest" } } }, 403]]) {
    admission = peer;
    for (const { handler, path } of routes) {
      const statuses = [];
      await handler({ url: path, method: "POST", resume() {} }, {
        writeHead: (status) => statuses.push(status),
        end() {},
      });
      assert.deepEqual(statuses, [expected], path);
    }
  }
});

test("analysis proxy forwards an empty shortlist only for screening", async (t) => {
  const routes = new Map();
  apply({
    effect(fn, label) {
      if (label === "ai-trading-automation: investment data proxy") fn();
    },
    connection: { admit: () => ({ peer: { principal: { kind: "owner" } } }) },
    webServer: { register: route => routes.set(route.path, route.handler) },
  });
  const upstream = t.mock.method(globalThis, "fetch", async () => Response.json({ ok: true, started: true }));
  const handler = routes.get("/api/investment/analysis");
  const request = async (fields) => {
    const req = Readable.from([Buffer.from(JSON.stringify({ cycle_id: "full-hk", market: "HK", ...fields }))]);
    req.method = "POST";
    req.url = "/api/investment/analysis?action=start";
    let status;
    await handler(req, { writeHead: value => { status = value; }, end() {} });
    return status;
  };

  assert.equal(await request({ symbols: [], symbols_source: "screening" }), 200);
  assert.equal(await request({ symbols_source: " SCREENING " }), 200);
  assert.equal(await request({ symbols: ["00700"], symbols_source: "user" }), 200);
  assert.equal(await request({ symbols: [], symbols_source: "user" }), 400);
  assert.equal(await request({ symbols: "00700", symbols_source: "screening" }), 400);
  assert.equal(upstream.mock.callCount(), 3);
  const [[url, options], [, omittedOptions], [, listedOptions]] = upstream.mock.calls.map(call => call.arguments);
  assert.equal(new URL(url).pathname, "/api/analysis/rounds/start");
  assert.equal(options.method, "POST");
  assert.deepEqual(JSON.parse(options.body), { cycle_id: "full-hk", market: "hk", symbols: [], symbols_source: "screening", retry: false });
  assert.deepEqual(JSON.parse(omittedOptions.body), JSON.parse(options.body));
  assert.deepEqual(JSON.parse(listedOptions.body).symbols, ["00700"]);
});

test('stock lookup proxy stays read only; refresh is a separate explicit POST',async()=>{
  const oldHome=process.env.DSH_HOME,oldEngine=process.env.INVESTMENT_ENGINE_URL;
  const home=mkdtempSync(join(tmpdir(),'ata-stock-search-')),routes=new Map(),effects=[],received=[];
  const upstream=createServer(async(req,res)=>{let body='';for await(const chunk of req)body+=chunk;received.push({method:req.method,url:req.url,body});res.setHeader('Content-Type','application/json');res.end(JSON.stringify({ok:true,local_only:req.method==='GET',results:[{symbol:'00700',name:'腾讯控股',market:'hk'}]}));});
  await new Promise(resolve=>upstream.listen(0,'127.0.0.1',resolve));
  process.env.DSH_HOME=home;process.env.INVESTMENT_ENGINE_URL='http://127.0.0.1:'+upstream.address().port;
  try{
    apply({effect(fn){effects.push(fn());},workspaceRegistry:{async create(){}},logger:{warn(){},info(){}},webServer:{requestTimeout:0,headersTimeout:0,keepAliveTimeout:0,register(route){routes.set(route.path,route.handler);return ()=>{};}}});
    const web=createServer((req,res)=>routes.get('/api/investment/analysis')(req,res));
    await new Promise(resolve=>web.listen(0,'127.0.0.1',resolve));
    try{
      const base='http://127.0.0.1:'+web.address().port;
      const result=await (await fetch(base+'/api/investment/analysis?action=securities&market=hk&q='+encodeURIComponent('腾讯 & name'))).json();
      assert.equal(result.local_only,true);assert.equal(result.results[0].symbol,'00700');
      const query=new URL(received[0].url,'http://localhost');
      assert.equal(query.pathname,'/api/securities/search');assert.equal(query.searchParams.get('q'),'腾讯 & name');assert.equal(query.searchParams.get('market'),'hk');
      assert.equal(received.length,1);assert.equal(received[0].method,'GET');
      await fetch(base+'/api/investment/analysis?action=refresh-securities',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({market:'hk'})});
      assert.equal(received[1].method,'POST');assert.equal(received[1].url,'/api/securities/refresh');assert.deepEqual(JSON.parse(received[1].body),{market:'hk'});
    }finally{await new Promise(resolve=>web.close(resolve));}
  }finally{
    effects.reverse().forEach(dispose=>dispose?.());await new Promise(resolve=>upstream.close(resolve));
    if(oldHome===undefined)delete process.env.DSH_HOME;else process.env.DSH_HOME=oldHome;
    if(oldEngine===undefined)delete process.env.INVESTMENT_ENGINE_URL;else process.env.INVESTMENT_ENGINE_URL=oldEngine;
    rmSync(home,{recursive:true,force:true});
  }
});
