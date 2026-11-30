import http from 'node:http';
import https from 'node:https';
import { randomBytes } from 'node:crypto';

const cookieName = '__Host-ata-visit';
const startPath = '/_visit/start';
const endPath = '/_visit/end';
const hop = new Set(['connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
  'te', 'trailer', 'transfer-encoding', 'upgrade']);
const localOnly = new Set(['cookie', 'authorization', 'host', 'forwarded', 'x-real-ip', 'x-ata-token', 'x-ia-token']);
const privateHeaders = {
  'cache-control': 'private, no-store',
  'cdn-cache-control': 'no-store',
  'referrer-policy': 'no-referrer',
  'x-content-type-options': 'nosniff',
  'vary': 'Cookie',
};

function liveCookie(header) {
  const matches = (header ?? '').split(';').map(s => s.trim()).filter(s => s.startsWith(cookieName + '='));
  if (matches.length !== 1) return null;
  const value = matches[0].slice(cookieName.length + 1);
  return /^[A-Za-z0-9_-]{43}$/.test(value) ? value : null;
}

function reply(res, status, body = '', extra = {}) {
  res.writeHead(status, { ...privateHeaders, 'content-type': 'text/plain; charset=utf-8', ...extra });
  res.end(body);
}

function entryPage(req, res, state) {
  const zh = /^zh/i.test(req.headers['accept-language'] ?? '');
  const text = zh ? {
    title: '私人演示空间', enter: '进入演示',
    intro: '会话、研究记录和模拟账户仅在当前浏览器的临时空间内使用。',
    busy: '演示空间暂时已满。请稍后重试。',
    wait: '正在打开你的空间，本页会自动刷新。',
    failed: '这个空间已关闭。你可以重新进入演示。',
    active: '这个浏览器已有演示空间。退出后，临时聊天、设置和模拟账户会一起清空。',
    resume: '继续使用', leave: '退出并清空空间',
    guide: '进去之后可以这样用',
    steps: [
      '总览：两个市场各一个模拟账户，右边可切换 A股 / 港股 / 美股 / ETF。',
      '投资研究：已经放好两轮真实分析（2026-10-11 美股、港股），点进去能读到完整报告。',
      '投资助手：用中文直接问，也可以点它给的三条示例问题。',
    ],
    examples: ['帮我看看美股账户', '分析一下 00700 腾讯', '2026-10-11 那轮美股研究结论'],
    limit: '每个空间最多 32 次模型请求，一次把问题说完整更划算。纯模拟交易，不构成投资建议。',
  } : {
    title: 'Private demo workspace', enter: 'Enter demo',
    intro: 'Your chats, research and paper portfolio stay in a temporary workspace for this browser.',
    busy: 'The demo is at capacity. Please try again shortly.',
    wait: 'Your workspace is starting. This page will refresh automatically.',
    failed: 'This workspace has closed. You can start a new visit.',
    active: 'This browser has an active demo workspace. Ending this visit clears its chats, settings and paper portfolio.',
    resume: 'Return to workspace', leave: 'End visit and clear workspace',
    guide: 'What to try once you are in',
    steps: [
      'Overview: one paper account per market; switch A-share / Hong Kong / U.S. / ETF on the right.',
      'Research: two real analysis rounds are already loaded (2026-10-11, U.S. and Hong Kong) with full reports.',
      'Assistant: just ask in plain language, or use one of the three example questions it offers.',
    ],
    examples: ['How is my U.S. portfolio doing?', 'Analyse 00700 Tencent', 'Conclusions from the 2026-10-11 U.S. round'],
    limit: '32 model requests per workspace, so ask once and ask fully. Paper trading only, not investment advice.',
  };
  const wait = state === 'wait';
  const action = state === 'active'
    ? `<p><a href="/">${text.resume}</a></p><form method="post" action="${endPath}"><button>${text.leave}</button></form>`
    : `<form method="post" action="${startPath}"><button>${text.enter}</button></form>`;
  const guide = state === 'busy' ? '' : `<h2>${text.guide}</h2><ol>${text.steps.map(s => `<li>${s}</li>`).join('')}</ol>`
    + `<p class="eg">${text.examples.map(e => `<code>${e}</code>`).join('')}</p><p class="lim">${text.limit}</p>`;
  const content = `<!doctype html><html lang="${zh ? 'zh-CN' : 'en'}"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">${wait ? '<meta http-equiv="refresh" content="4;url=/">' : ''}<title>${text.title} · AI Trading Automation</title><style>body{margin:0;background:#f5f7fb;color:#18283e;font:17px/1.55 system-ui,sans-serif}main{max-width:38rem;margin:10vh auto;padding:2rem}h1{font-size:2rem;margin-bottom:.4rem}h2{font-size:1.05rem;margin:1.6rem 0 .6rem;color:#3b4c63}ol{padding-left:1.2rem;margin:0}li{margin:.35rem 0}button{padding:.7rem 1.25rem;border:0;border-radius:.5rem;background:#184fae;color:white;font:inherit;cursor:pointer}.eg{display:flex;flex-wrap:wrap;gap:.5rem;margin:.9rem 0}.eg code{background:#e8eefb;border:1px solid #c9d8f2;border-radius:.4rem;padding:.25rem .5rem;font-size:.85rem}.lim{color:#66788f;font-size:.85rem;border-top:1px solid #dde5ef;padding-top:.8rem}</style><main><p>AI Trading Automation</p><h1>${text.title}</h1><p>${text[state]}</p>${wait ? '' : action}${guide}</main></html>`;
  reply(res, state === 'busy' ? 429 : (wait ? 202 : 200), content, {
    'content-type': 'text/html; charset=utf-8',
    'content-security-policy': "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    ...(state === 'busy' ? { 'retry-after': '15' } : {}),
  });
}

function cleanHeaders(headers, request) {
  const connection = new Set((headers.connection ?? '').toLowerCase().split(',').map(v => v.trim()));
  const filtered = Object.create(null);
  for (const [key, value] of Object.entries(headers)) {
    if (key === '__proto__' || hop.has(key) || connection.has(key)) continue;
    if (request && (localOnly.has(key) || key.startsWith('x-forwarded-') || key.startsWith('cf-'))) continue;
    if (!request && ['set-cookie', 'clear-site-data', 'vary', 'cache-control', 'cdn-cache-control'].includes(key)) continue;
    filtered[key] = value;
  }
  return filtered;
}

/** The runner owns creation and disposal of a fresh private workspace per visit.
 * open() resolves only after real upstream authentication. close() must finish
 * retiring that workspace before the capacity slot can be used again. */
export function createGateway({ publicHost, runner, capacity = 3, idleMs = 5 * 60_000,
  lifetimeMs = 45 * 60_000, retryMs = 30_000, now = Date.now, canStart = () => true, onError = () => {} }) {
  if (!/^(?:[a-z0-9-]+\.)+[a-z0-9-]+$/.test(publicHost) || !Number.isInteger(capacity) || capacity < 1 ||
      capacity > 5 || !(idleMs > 0 && lifetimeMs >= idleMs) || !(retryMs >= 1_000)) {
    throw new Error('Invalid visitor gateway configuration');
  }
  const origin = 'https://' + publicHost;
  const leases = new Map();
  let starts = [];
  let shuttingDown = false;

  // A cleanup that could not be confirmed keeps its slot, but it is retried so a
  // single transient failure does not wedge the demo until the service restarts.
  function retryCleanup(lease) {
    if (lease.retryTimer || shuttingDown) return;
    lease.retryTimer = setTimeout(() => {
      lease.retryTimer = null;
      if (lease.state !== 'quarantined') return;
      lease.retirement = null;
      void retire(lease);
    }, retryMs);
    lease.retryTimer.unref?.();
  }

  function retire(lease) {
    if (lease.retirement) return lease.retirement;
    lease.state = 'closing';
    lease.abort.abort();
    for (const resource of lease.streams) resource.destroy();
    lease.retirement = (async () => {
      // The worker can finish starting after the visitor has already gone.
      await lease.start.catch(() => {});
      await runner.close(lease.id);
      leases.delete(lease.key);
      lease.state = 'closed';
      if (lease.retryTimer) { clearTimeout(lease.retryTimer); lease.retryTimer = null; }
    })().catch(() => {
      // An unconfirmed cleanup still owns its capacity slot; keep retrying it.
      lease.state = 'quarantined';
      onError('Visitor workspace cleanup requires attention');
      retryCleanup(lease);
    });
    return lease.retirement;
  }

  function expire() {
    const at = now();
    for (const lease of leases.values()) {
      if (lease.retirement) continue;
      if (at >= lease.until || (!lease.streams.size && at - lease.last >= idleMs)) void retire(lease);
    }
  }

  function reserve() {
    const key = randomBytes(32).toString('base64url');
    const lease = { key, id: randomBytes(16).toString('hex'), state: 'starting', streams: new Set(),
      abort: new AbortController(), last: now(), until: now() + lifetimeMs };
    leases.set(key, lease);
    lease.start = Promise.resolve().then(() => runner.open(lease.id, lease.abort.signal)).then(target => {
      if (!Number.isInteger(target.port) || target.port < 1 || target.port > 65535 ||
          !target.ca || typeof target.cookie !== 'string' || !/^[\w.-]+=[\w.-]+$/.test(target.cookie)) {
        throw new Error('Invalid private upstream');
      }
      lease.target = target;
      if (!lease.abort.signal.aborted) lease.state = 'ready';
      target.closed?.then(() => retire(lease));
    }).catch(() => {
      if (!lease.abort.signal.aborted) {
        onError('Visitor workspace did not start');
        void retire(lease);
      }
    });
    return lease;
  }

  function parse(req) {
    if (req.headers.host?.toLowerCase() !== publicHost || !req.url?.startsWith('/') ||
        /^\/[/\\]/.test(req.url) || req.url.includes('\\')) return null;
    try { return new URL(req.url, origin); } catch { return null; }
  }

  function lookup(req) {
    expire();
    const lease = leases.get(liveCookie(req.headers.cookie));
    return lease && !lease.retirement ? lease : null;
  }

  function upstreamHeaders(req, lease) {
    return { ...cleanHeaders(req.headers, true), host: publicHost, cookie: lease.target.cookie };
  }

  function backendRequest(lease, options, callback) {
    return https.request({ host: '127.0.0.1', port: lease.target.port, servername: publicHost,
      ca: lease.target.ca, rejectUnauthorized: true, agent: false, ...options }, callback);
  }

  function track(lease, resource) {
    lease.streams.add(resource);
    lease.last = now();
    resource.once('close', () => { lease.streams.delete(resource); lease.last = now(); });
  }

  const cookie = (key, seconds) => `${cookieName}=${key}; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=${seconds}`;
  const server = http.createServer((req, res) => {
    const url = parse(req);
    if (!url) return reply(res, 400);
    if (shuttingDown) return reply(res, 503);
    const write = !['GET', 'HEAD'].includes(req.method);
    if ((req.headers.origin && req.headers.origin !== origin) ||
        (write && req.headers.origin !== origin)) return reply(res, 403);
    if (url.searchParams.has('token') || url.pathname === '/connect' || req.headers['service-worker']) return reply(res, 403);
    let lease = lookup(req);
    if (url.pathname === startPath && req.method === 'POST') {
      const fresh = !lease;
      if (fresh) {
        starts = starts.filter(time => now() - time < 300_000);
        const pending = [...leases.values()].filter(item => item.state === 'starting').length;
        if (leases.size >= capacity || starts.length >= 12 || !canStart(pending)) {
          return entryPage(req, res, 'busy');
        }
        starts.push(now());
        lease = reserve();
      }
      return reply(res, 303, '', { location: '/', ...(fresh ? {
        'set-cookie': cookie(lease.key, Math.ceil(lifetimeMs / 1000)),
        'clear-site-data': '"cache", "storage"',
      } : {}) });
    }
    if (url.pathname === endPath && req.method === 'POST') {
      if (lease) void retire(lease);
      return reply(res, 303, '', { location: '/', 'set-cookie': cookie('', 0), 'clear-site-data': '"cache", "storage"' });
    }
    const entry = req.method === 'GET' && ['/', '/enter', '/_visit'].includes(url.pathname);
    if (!lease) return entry ? entryPage(req, res, liveCookie(req.headers.cookie) ? 'failed' : 'intro') : reply(res, 401);
    if (entry && url.pathname === '/_visit') return entryPage(req, res, 'active');
    if (lease.state !== 'ready') return entry ? entryPage(req, res, 'wait') : reply(res, 503, '', {'retry-after':'4'});
    if (url.pathname === '/enter' && req.method === 'GET') return reply(res, 303, '', {location:'/'});
    const upstream = backendRequest(lease, { path: req.url,
      method: req.method, headers: upstreamHeaders(req, lease) }, response => {
      res.writeHead(response.statusCode, { ...cleanHeaders(response.headers, false), ...privateHeaders });
      response.on('error', () => res.destroy());
      response.pipe(res);
    });
    track(lease, upstream);
    upstream.on('error', () => res.headersSent ? res.destroy() : reply(res, 502));
    res.on('close', () => upstream.destroy());
    req.on('error', () => upstream.destroy());
    req.pipe(upstream);
  });

  server.on('upgrade', (req, socket, head) => {
    const url = parse(req);
    const lease = url && lookup(req);
    const reject = code => socket.end(`HTTP/1.1 ${code} Rejected\r\nConnection: close\r\n\r\n`);
    if (shuttingDown || !lease || lease.state !== 'ready') return reject(401);
    if (req.method !== 'GET' || url.pathname !== '/api/remote.mux' || url.searchParams.has('token') ||
        req.headers.origin !== origin || req.headers.upgrade?.toLowerCase() !== 'websocket') return reject(403);
    const upstream = backendRequest(lease, { path:req.url,
      headers: { ...upstreamHeaders(req, lease), connection:'Upgrade', upgrade:'websocket' } });
    track(lease, socket);
    socket.on('error', () => socket.destroy());
    socket.once('close', () => upstream.destroy());
    upstream.on('error', () => socket.destroy());
    upstream.on('response', response => { response.resume(); reject(502); });
    upstream.on('upgrade', (response, peer, first) => {
      if (socket.destroyed || lease.abort.signal.aborted) { peer.destroy(); return; }
      const headers = Object.entries(cleanHeaders(response.headers, false)).map(([k,v]) => `${k}: ${v}\r\n`).join('');
      socket.write(`HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n${headers}\r\n`);
      if (head.length) peer.write(head);
      if (first.length) socket.write(first);
      peer.on('error', () => socket.destroy());
      peer.once('close', () => socket.destroy());
      socket.once('close', () => peer.destroy());
      peer.pipe(socket).pipe(peer);
    });
    upstream.end();
  });
  const timer = setInterval(expire, Math.min(idleMs, 5000)).unref();
  return {
    server,
    expire,
    /** Capacity accounting for operator logs: ready/starting/closing/quarantined. */
    status() {
      const states = { starting: 0, ready: 0, closing: 0, quarantined: 0, closed: 0 };
      for (const lease of leases.values()) states[lease.state] = (states[lease.state] ?? 0) + 1;
      return { capacity, leases: leases.size, quarantined: states.quarantined ?? 0, states };
    },
    async close() {
      shuttingDown = true;
      clearInterval(timer);
      for (const lease of leases.values()) if (lease.retryTimer) { clearTimeout(lease.retryTimer); lease.retryTimer = null; }
      const closed = server.listening ? new Promise(resolve => server.close(resolve)) : Promise.resolve();
      await Promise.all([...leases.values()].map(retire));
      server.closeAllConnections();
      await closed;
    },
  };
}
