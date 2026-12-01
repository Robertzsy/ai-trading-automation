import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const client = readFileSync(join(root, "lib/client.js"), "utf8");
const server = readFileSync(join(root, "lib/index.js"), "utf8");

test("generated desk views are current", () => {
  execFileSync(process.execPath, [join(root, "scripts/generate-desk.mjs"), "--check"], { stdio: "pipe" });
});

test("research page exposes the desk tab and renders the desk panel", () => {
  assert.match(client, /\["desk", tr\("ui\.desk"\)\]/);
  assert.match(client, /tab === "desk" \? h\(DeskPanel/);
  assert.match(client, /function DeskPanel\(/);
  assert.match(client, /function DeskSection\(/);
  assert.match(client, /value: "serial_lead"/);
  assert.match(client, /report\.snapshot_facts/);
  assert.match(client, /report\.independent_reviews/);
  assert.match(client, /Number\.isFinite\(row\.max_buy_price\)/);
});

test("settings registers the desk rules section", () => {
  assert.match(client, /section\("desk", 55, "ui\.desk\.rules", DeskSection\)/);
});

test("product shell proxies /api/investment/desk to the engine", () => {
  assert.match(server, /path: "\/api\/investment\/desk"/);
  assert.match(server, /kind: "prefix"/);
  assert.match(server, /\/api\/desk" \+ suffix/);
});

test("desk dictionaries define the view labels", () => {
  for (const key of ["ui.desk", "ui.desk.timeline", "ui.desk.artifacts", "ui.desk.usage", "ui.desk.rules",
    "ui.desk.mode.serial.lead", "ui.desk.snapshot.daily.close", "ui.desk.independent.review", "ui.desk.max.buy.price"]) {
    const matches = client.split('"' + key + '":').length - 1;
    assert.ok(matches >= 2, `${key} must exist in both dictionaries (found ${matches})`);
  }
});
