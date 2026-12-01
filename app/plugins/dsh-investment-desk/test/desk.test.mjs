import { test } from "node:test";
import assert from "node:assert/strict";
import { apply } from "../lib/index.js";

function harness() {
  const tools = new Map();
  apply({ tools: { register(tool) { tools.set(tool.name, tool); } } },
    { engineUrl: "http://127.0.0.1:1" });
  return tools;
}

test("the chat profile only registers launch and status", () => {
  assert.deepEqual([...harness().keys()].sort(), ["investment_desk_run", "investment_desk_status"]);
});

test("launch returns the engine response with a retryable request identity", async t => {
  const launch = harness().get("investment_desk_run");
  let written;
  t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.match(String(url), /\/api\/desk\/run$/);
    written = JSON.parse(options.body);
    return Response.json({ ok: true, cycle_id: written.cycle_id, cycle: { status: "queued" } });
  });
  const result = await launch.execute({ market: "hk", symbols: ["00700", "00005"] }, {});
  assert.deepEqual(written.symbols, ["00700", "00005"]);
  assert.equal(result.cycle.status, "queued");
  assert.match(result.cycle_id, /^cyc-manual-/);
  await launch.execute({ ...written }, {});
  assert.equal(written.cycle_id, result.cycle_id);
});

test("a failed launch preserves the request identity in the error", async t => {
  const launch = harness().get("investment_desk_run");
  t.mock.method(globalThis, "fetch", async () => Response.json({ error: "connection lost" }, { status: 503 }));
  await assert.rejects(launch.execute({ market: "hk", symbols: ["00700"], cycle_id: "cyc-retry" }, {}),
    /cyc-retry.*connection lost/);
});
