import http from 'node:http';
import https from 'node:https';
import net from 'node:net';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { randomBytes, createHash } from 'node:crypto';
import { readFile, readdir, unlink, writeFile } from 'node:fs/promises';

const exec = promisify(execFile);
const here = path.dirname(fileURLToPath(import.meta.url));

async function runLease(action, id, stateRoot) {
  const ps = path.join(process.env.SystemRoot, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe');
  // Never interpolate a visitor identifier or a directory into PowerShell source.
  await exec(ps, ['-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
    '-File', path.join(here, 'lease.ps1'), '-Action', action, '-Visit', id, '-StateRoot', stateRoot],
  { windowsHide:true, timeout:90_000, maxBuffer:65536,
    env: {SystemRoot:process.env.SystemRoot, WINDIR:process.env.SystemRoot, SystemDrive:process.env.SystemDrive,
      USERPROFILE:process.env.USERPROFILE, TEMP:process.env.TEMP, TMP:process.env.TMP,
      COMPUTERNAME:process.env.COMPUTERNAME, ProgramData:process.env.ProgramData,
      ProgramFiles:process.env.ProgramFiles, PATH:path.join(process.env.SystemRoot,'System32')} });
}

function listen(server, ...args) {
  return new Promise((resolve, reject) => {
    const fail = error => reject(error);
    server.once('error', fail);
    server.listen(...args, () => { server.off('error', fail); resolve(); });
  });
}
const closeServer = server => new Promise(resolve => server.close(resolve));

async function freePort(taken) {
  for (;;) {
    const reserve = net.createServer();
    await listen(reserve, 0, '127.0.0.1');
    const port = reserve.address().port;
    await closeServer(reserve);
    if (!taken.has(port)) { taken.add(port); return port; }
  }
}

async function body(req, max) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > max) throw new Error('Request too large');
    chunks.push(chunk);
  }
  return Buffer.concat(chunks);
}

// Guests receive only a visit-scoped relay credential. The operator's model
// key is never passed to a scheduled task, a visitor profile or the browser.
// `policy` comes from site.json so the operator can tighten the spend ceiling
// without editing code: models[], budgets.maxOutputTokens / requestsPerVisit /
// requestsPerHour / inFlightPerVisit.
export function modelRelay(providerKey, fetchProvider = https.request, policy = {}) {
  const allowed = Array.isArray(policy.models) && policy.models.length
    ? policy.models.filter(id => typeof id === 'string' && /^[\w.-]{1,64}$/.test(id))
    : ['deepseek-flash', 'deepseek-v4-flash', 'deepseek-v4-pro'];
  const models = new Set(allowed);
  const limit = (value, fallback, min) => (Number.isSafeInteger(value) && value >= min ? value : fallback);
  const maxOutput = limit(policy.budgets?.maxOutputTokens, 16384, 256);
  const perVisit = limit(policy.budgets?.requestsPerVisit, 32, 1);
  const perHour = limit(policy.budgets?.requestsPerHour, 64, 1);
  const inFlight = limit(policy.budgets?.inFlightPerVisit, 4, 1);
  let requests = [];
  return async function relay(req, res, visit) {
    const end = code => { res.writeHead(code, { 'cache-control':'no-store' }); res.end(); };
    if (!providerKey) return end(503);
    if (req.method === 'GET' && req.url === '/models') {
      res.writeHead(200, {'content-type':'application/json'});
      res.end(JSON.stringify({object:'list', data:[...models].map(id=>({id,object:'model'}))}));
      return;
    }
    if (req.method !== 'POST' || req.url !== '/anthropic/v1/messages') return end(404);
    const input = await body(req, 1_000_000);
    let payload;
    try { payload = JSON.parse(input.toString('utf8')); } catch { return end(400); }
    if (!payload || !models.has(payload.model) || !Number.isSafeInteger(payload.max_tokens) ||
        payload.max_tokens < 1 || !Array.isArray(payload.messages)) return end(400);
    // References to provider-side files/containers must never cross visits.
    const remoteRefs = (item) => item && typeof item === 'object' &&
      Object.entries(item).some(([key,value]) => ['file_id','container','container_id','mcp_servers'].includes(key) || remoteRefs(value));
    if (remoteRefs(payload)) return end(400);
    const now = Date.now();
    requests = requests.filter(t => now - t < 3600_000);
    if (requests.length >= perHour || visit.requests >= perVisit || visit.inFlight >= inFlight) return end(429);
    requests.push(now);
    visit.requests++;
    visit.inFlight++;
    // The shipped native client requests up to 256,000 output tokens by default.
    payload.max_tokens = Math.min(payload.max_tokens, maxOutput);
    if (typeof payload.thinking?.budget_tokens === 'number') {
      payload.thinking.budget_tokens = Math.min(payload.thinking.budget_tokens, payload.max_tokens - 1);
    }
    const output = Buffer.from(JSON.stringify(payload));
    const headers = {'content-type':'application/json', 'content-length':output.length,
      accept:payload.stream ? 'text/event-stream' : 'application/json',
      'anthropic-version':'2023-06-01', 'x-api-key':providerKey, authorization:'Bearer '+providerKey};
    if ((req.headers['anthropic-beta'] ?? '').split(',').includes('mid-conversation-tool-changes-2026-07-01')) {
      headers['anthropic-beta'] = 'mid-conversation-tool-changes-2026-07-01';
    }
    const upstream = fetchProvider({hostname:'api.deepseek.com', path:'/anthropic/v1/messages',
      method:'POST', headers, signal:visit.abort.signal}, response => {
      res.writeHead(response.statusCode, { 'content-type':response.headers['content-type'] ?? 'application/json',
        'cache-control':'no-store' });
      response.once('error', () => res.destroy());
      response.pipe(res);
    });
    upstream.setTimeout(120_000, () => upstream.destroy());
    upstream.once('close', () => { visit.inFlight--; });
    upstream.once('error', () => res.headersSent ? res.destroy() : end(502));
    res.once('close', () => upstream.destroy());
    upstream.end(output);
  };
}

/** The optional launch function is a test seam. The public service always
 * provisions Windows identities through the fixed operator-owned lease.ps1. */
export async function windowsRunner({appRoot, stateRoot, publicHost, legacyRoot, providerKey, models, budgets,
  launch = runLease, fetchProvider}) {
  const active = new Map();
  const tickets = new Map();
  const ports = new Set();
  const relay = modelRelay(providerKey, fetchProvider, {models, budgets});
  const server = http.createServer(async (req, res) => {
    const auth = req.headers.authorization ?? '';
    const control = req.url === '/ready' || req.url === '/failed';
    const credential = auth.startsWith('Bearer ') ? auth.slice(7) : (!control && req.headers['x-api-key']);
    const visit = tickets.get(credential);
    const end = code => { res.writeHead(code,{'cache-control':'no-store'}); res.end(); };
    if (!visit || visit.abort.signal.aborted) return end(401);
    try {
      if (req.url === '/failed' && req.method === 'POST') {
        visit.ready(null); visit.closed(); end(204);
      } else if (req.url === '/ready' && req.method === 'POST') {
        if (visit.signedIn) return end(409);
        const value = JSON.parse((await body(req, 4096)).toString()).cookie;
        if (typeof value !== 'string' || !/^[\w.-]+=[\w.-]+$/.test(value)) return end(400);
        visit.signedIn = true;
        visit.ready(value);
        end(204);
      } else await relay(req, res, visit);
    } catch { if (!res.headersSent) end(400); else res.destroy(); }
  });
  // Bind the pool-wide single-instance guard before recovering expired task
  // records. A second gateway must not retire the first gateway's workspaces.
  const guard = net.createServer(socket => socket.destroy());
  const suffix = createHash('sha256').update(path.resolve(stateRoot).toLowerCase()).digest('hex').slice(0,20);
  await listen(guard, {path:'\\\\.\\pipe\\ATA-Visitor-'+suffix, readableAll:false, writableAll:false});
  async function retire(id) {
    if (!/^[a-f0-9]{32}$/.test(id)) throw new Error('Invalid visit id');
    const record = active.get(id);
    if (record) { record.abort.abort(); tickets.delete(record.ticket); }
    const prefix = path.join(stateRoot, id);
    let exists = true;
    try { await readFile(prefix+'.json'); } catch (e) { if (e.code === 'ENOENT') exists=false; else throw e; }
    if (exists) {
      await launch('Retire', id, stateRoot);
      for (const ext of ['.pem','.key','.json']) {
        try { await unlink(prefix+ext); } catch(e) { if(e.code!=='ENOENT') throw e; }
      }
    }
    if (record) { ports.delete(record.webPort); ports.delete(record.enginePort); active.delete(id); }
  }
  try {
    for (const file of await readdir(stateRoot)) {
      if (/^[a-f0-9]{32}\.json$/.test(file)) await retire(file.slice(0,32));
    }
    await listen(server,0,'127.0.0.1');
  } catch(error) { await closeServer(guard); throw error; }
  return {
    async open(id, signal) {
      if (!/^[a-f0-9]{32}$/.test(id) || active.has(id)) throw new Error('Invalid visit');
      const record = {abort:new AbortController(),requests:0,inFlight:0,ticket:randomBytes(32).toString('base64url')};
      active.set(id, record);
      const ready = new Promise(resolve => { record.ready = resolve; });
      const closed = new Promise(resolve => { record.closed = resolve; });
      const prefix = path.join(stateRoot, id);
      record.webPort = await freePort(ports);
      record.enginePort = await freePort(ports);
      const desc = {id, appRoot, publicHost, legacyRoot, certPrefix:prefix, ticket:record.ticket,
        webPort:record.webPort, enginePort:record.enginePort, controlPort:server.address().port, modelRelay:Boolean(providerKey)};
      await writeFile(prefix+'.json', JSON.stringify(desc), {flag:'wx'});
      tickets.set(record.ticket, record);
      signal.throwIfAborted();
      await launch('Start', id, stateRoot);
      let timer, aborted;
      try {
        const stopped = new Promise((_,reject) => {
          aborted = () => reject(new Error('Visit closed'));
          signal.addEventListener('abort',aborted,{once:true});
          if (signal.aborted) aborted();
          timer = setTimeout(() => reject(new Error('Visit startup timed out')),185_000);
        });
        const cookie = await Promise.race([ready,stopped]);
        if (!cookie) throw new Error('Native visitor host failed to start');
        return {port:record.webPort, cookie, ca:await readFile(prefix+'.pem'), closed};
      } finally { clearTimeout(timer); signal.removeEventListener('abort',aborted); }
    },
    close:retire,
    async shutdown() {
      for (const id of active.keys()) await retire(id);
      server.closeAllConnections();
      await closeServer(server);
      await closeServer(guard);
    },
  };
}
