import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { readFile, appendFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { parseEnv } from 'node:util';
import { createGateway } from './gateway.mjs';
import { windowsRunner } from './runner.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
const install = path.dirname(here);
const stateRoot = path.join(install, 'state');
const config = JSON.parse((await readFile(path.join(stateRoot, 'site.json'), 'utf8')).replace(/^\uFEFF/, ''));
const publicMode = process.argv[2] === 'public';
const drain = process.argv[2] === 'drain';
if (!publicMode && !drain && process.argv[2] !== 'canary') throw new Error('Select public, canary or drain');
const appRoot = path.join(install, 'AiTradingAutomation-Windows-v2.4.0');
let providerKey;
if (publicMode) {
  const data = await readFile(path.join(config.legacyRoot, 'data', '.env'), 'utf8');
  providerKey = parseEnv(data).DEEPSEEK_API_KEY;
  if (!providerKey) throw new Error('The hosted model credential is unavailable');
}
const runner = await windowsRunner({appRoot, stateRoot, publicHost:config.publicHost,
  legacyRoot:config.legacyRoot, providerKey,
  models:config.models, budgets:config.budgets});
if (drain) { await runner.shutdown(); process.exit(0); }
const log = message => { void appendFile(path.join(stateRoot,'events.log'), new Date().toISOString()+' '+message+'\n').catch(()=>{}); };
const gateway = createGateway({publicHost:config.publicHost, runner, capacity:config.capacity,
  canStart: pending => os.freemem() > (384 + (1 + pending) * 384) * 1024 ** 2,
  onError: log});
// A workspace whose cleanup keeps failing still owns its slot; surface it so the
// operator sees the capacity loss instead of only a stream of 429s.
setInterval(() => {
  const status = gateway.status();
  if (status.quarantined) log(`Visitor capacity held by ${status.quarantined} unconfirmed cleanup(s)`);
}, 60_000).unref();

// Both existing tunnel routes feed the exact same session map, including
// upgrade requests and assets fetched after the landing-page redirect.
const primary = publicMode ? 4566 : 4580;
const peers = new Set();
const alias = net.createServer(socket => {
  const peer = net.connect(primary, '127.0.0.1');
  for (const connection of [socket, peer]) {
    peers.add(connection);
    connection.once('error', () => connection.destroy());
    connection.once('close', () => { peers.delete(connection); socket.destroy(); peer.destroy(); });
  }
  socket.pipe(peer).pipe(socket);
});
function listen(server, port) {
  return new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, '127.0.0.1', () => { server.off('error', reject); resolve(); });
  });
}
let stopping;
function stop() {
  return stopping ??= (async () => {
    if (alias.listening) alias.close();
    for (const peer of peers) peer.destroy();
    try { await gateway.close(); } finally { await runner.shutdown(); }
  })();
}
try {
  if (publicMode) await listen(alias, 4567);
  await listen(gateway.server, primary);
  process.on('SIGINT', stop);
  process.on('SIGTERM', stop);
} catch (error) { await stop(); throw error; }
