// Splice the maintainable desk views source into the DSH client factory,
// mirroring generate-dashboard.mjs (the DSH client loader has no bundler).
import { readFileSync, writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

const root = join(dirname(fileURLToPath(import.meta.url)), '..');
const clientPath = join(root, 'lib/client.js');
const before = readFileSync(clientPath, 'utf8');
const newline = before.includes('\r\n') ? '\r\n' : '\n';
const start = '/* DESK:START */';
const end = '/* DESK:END */';
const source = readFileSync(join(root, 'src/desk.js'), 'utf8').replace(/\r\n/g, '\n').trimEnd();
const block = '\t\t' + start + '\n' + source.split('\n').map(line => line ? '\t\t' + line : '').join('\n') + '\n\t\t' + end;
const from = before.indexOf('\t\t' + start);
const to = before.indexOf(end);
if (from < 0 || to < from) throw new Error('Desk markers missing');
const after = before.slice(0, from) + block.replace(/\n/g, newline) + before.slice(to + end.length);
if (process.argv.includes('--check')) {
  if (before !== after) {
    console.error('Desk views are stale: run generate-desk.mjs');
    process.exitCode = 1;
  } else {
    console.log('Generated Desk views are current');
  }
} else {
  writeFileSync(clientPath, after, 'utf8');
  console.log('Generated Desk views');
}
