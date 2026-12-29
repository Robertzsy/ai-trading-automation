/**
 * AI Trading Automation product shell — node half.
 *
 * 1. Ensures the single fixed AI Trading Automation workspace exists (the product
 *    has no workspace UI; sessions live in one workspace rooted at the
 *    harness home / user data directory).
 * 2. Serves the investment data proxy the Dashboard and settings pages use:
 *    /api/investment/summary   — aggregated engine state (Dashboard)
 *    /api/investment/config    — GET/POST engine configuration
 *    /api/investment/command   — POST engine command dispatch
 *    The engine loopback URL and access token stay on the host side; they
 *    never reach browser JavaScript.
 */
import { homedir } from "node:os";
import { join } from "node:path";
import { mkdirSync, readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { createHistoryHandler, createQuoteHandler } from "./market-history.js";

export const name = "@ai-trading-automation/dsh-product-shell";
export const inject = ["webServer", "workspaceRegistry", "connection"];

const engineBase = () =>
  (process.env.INVESTMENT_ENGINE_URL ?? "http://127.0.0.1:8790").replace(/\/+$/, "");
const engineToken = () => process.env.ATA_ACCESS_TOKEN ?? "";

async function engineFetch(path, { method = "GET", body, signal } = {}) {
  const response = await fetch(engineBase() + path, {
    method,
    ...(signal ? { signal } : {}),
    headers: {
      "Content-Type": "application/json",
      ...(engineToken() ? { "X-ATA-Token": engineToken() } : {}),
    },
    ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(`engine ${path} -> HTTP ${response.status}: ${payload?.error ?? ""}`);
  }
  return payload;
}

function sendJson(res, status, payload) {
  const body = JSON.stringify(payload);
  res.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": Buffer.byteLength(body),
  });
  res.end(body);
}

async function readBody(req, limit = 1_000_000) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > limit) throw new Error("request body too large");
    chunks.push(chunk);
  }
  const text = Buffer.concat(chunks).toString("utf-8");
  return text ? JSON.parse(text) : {};
}

export function apply(ctx) {
  const serverMode = process.env.ATA_SERVER_MODE === "1";
  const require = createRequire(import.meta.url);
  const dshEntry = require.resolve("@deepseek-ai/dsh/package.json");
  const runtime = {dsh:JSON.parse(readFileSync(dshEntry,"utf8")).version};
  try { runtime.sourceCommit = JSON.parse(readFileSync(join(process.env.AI_TRADING_AUTOMATION_ROOT ?? process.cwd(), "release-source.json"), "utf8")).commit; }
  catch { runtime.sourceCommit = "development"; }
  // Fixed product workspace (idempotent by path; the record survives reboots).
  const home = process.env.DSH_HOME || join(homedir(), ".dsh");
  ctx.effect(() => {
    mkdirSync(home, { recursive: true });
    ctx.workspaceRegistry
      .create(home, "AI Trading Automation")
      .catch((error) => ctx.logger.warn("investment workspace create failed: %s", error.message));
  }, "ai-trading-automation: fixed workspace");

  // Long-running conversation turns (a fixed analysis round takes minutes)
  // must never be killed by Node's default 5-minute requestTimeout. The
  // server instance is created asynchronously by the webserver service;
  // disarm the timeout as soon as it exists. Analysis rounds themselves are
  // asynchronous engine jobs, so no request should actually hold that long —
  // this removes the last transport-level failure mode behind the observed
  // "fetch failed at ~5 minutes, backend kept running" retry storms.
  ctx.effect(() => {
    let stopped = false;
    const timer = setInterval(() => {
      if (stopped) return;
      const server = ctx.webServer.server;
      if (server === undefined || server === null) return;
      try {
        if (server.requestTimeout > 0) {
          server.requestTimeout = 0;
          ctx.logger.info("ai-trading-automation: web server requestTimeout disabled (async rounds own their deadlines)");
        }
      } catch {
        // Non-configurable or already destroyed; nothing to do.
      }
      clearInterval(timer);
    }, 250);
    return () => {
      stopped = true;
      clearInterval(timer);
    };
  }, "ai-trading-automation: request-timeout hardening");

  ctx.effect(() => {
    // These routes mount directly on webServer, outside the Connection RPC
    // handler. Apply the same browser admission checks on the Linux host.
    const register = (route) => ctx.webServer.register(serverMode ? {
      ...route,
      handler(req, res) {
        const admission = ctx.connection.admit(req);
        const rejection = "rejection" in admission ? admission.rejection :
          admission.peer.principal.kind === "owner" ? undefined : 403;
        if (rejection !== undefined) {
          req.resume();
          sendJson(res, rejection, { ok: false, error: "Browser request not authorized" });
          return;
        }
        return route.handler(req, res);
      },
    } : route);
    const historyRoute = register({
      kind: "exact",
      path: "/api/investment/history",
      handler: createHistoryHandler(engineFetch, sendJson),
    });
    const quoteRoute = register({
      kind: "exact",
      path: "/api/investment/quote",
      handler: createQuoteHandler(engineFetch, sendJson),
    });
    const summary = register({
      kind: "exact",
      path: "/api/investment/summary",
      handler: async (req, res) => {
        if (req.method !== "GET" && req.method !== "HEAD") {
          sendJson(res, 405, { ok: false, error: "method not allowed" });
          return;
        }
        try {
          const [status, reports, macro, analysisRuns] = await Promise.all([
            engineFetch("/api/status").catch((error) => ({ error: error.message })),
            engineFetch("/api/reports?limit=12").catch((error) => ({ error: error.message })),
            engineFetch("/api/macro/latest").catch((error) => ({ error: error.message })),
            engineFetch("/api/analysis/runs?limit=8&view=summary").catch((error) => ({ error: error.message })),
          ]);
          const portfolios = {};
          for (const market of ["cn", "hk", "us", "etf"]) {
            portfolios[market] = await engineFetch(`/api/portfolio/${market}`).catch((error) => ({ error: error.message }));
          }
          sendJson(res, 200, {
            ok: true,
            status,
            portfolios,
            reports,
            macro,
            analysis: analysisRuns?.runs?.[0] ?? null,
            analysisRuns: analysisRuns?.runs ?? [],
            engine: engineBase(),
            runtime,
            health: await engineFetch("/api/health").catch(()=>({})),
          });
        } catch (error) {
          sendJson(res, 500, { ok: false, error: String(error?.message ?? error) });
        }
      },
    });
    const configRoute = register({
      kind: "exact",
      path: "/api/investment/config",
      handler: async (req, res) => {
        try {
          if (req.method === "GET") {
            const payload = await engineFetch("/api/config");
            if (serverMode) {
              payload.server = { modelKeyConfigured: Boolean(process.env.DEEPSEEK_API_KEY?.trim()) };
            }
            sendJson(res, 200, payload);
          } else if (req.method === "POST") {
            const body = await readBody(req);
            sendJson(res, 200, await engineFetch("/api/config/update", { method: "POST", body }));
          } else {
            sendJson(res, 405, { ok: false, error: "method not allowed" });
          }
        } catch (error) {
          sendJson(res, 400, { ok: false, error: String(error?.message ?? error) });
        }
      },
    });
    const webhookRoute = register({
      kind: "exact",
      path: "/api/investment/webhook",
      handler: async (req, res) => {
        try {
          if (serverMode) {
            if (req.method === "GET") {
              sendJson(res, 200, { ok: true, managed: true, configured: Boolean(process.env.NOTIFY_WEBHOOK_URL?.trim()) });
            } else {
              req.resume();
              sendJson(res, 403, { ok: false, error: "Credentials are managed by the server administrator" });
            }
            return;
          }
          if (req.method === "GET") {
            // Never leak the stored value back to the browser: only report
            // whether a webhook is configured.
            const resolved = await engineFetch("/api/credentials/resolve?ref=NOTIFY_WEBHOOK_URL");
            sendJson(res, 200, { ok: true, configured: Boolean(resolved.configured), value: "" });
          } else if (req.method === "POST") {
            const body = await readBody(req);
            const value = String(body.value ?? "").trim();
            if (value !== "" && !/^https?:\/\//i.test(value)) {
              sendJson(res, 400, { ok: false, error: "webhook 地址必须以 http(s):// 开头" });
              return;
            }
            const result = await engineFetch("/api/credentials/set", {
              method: "POST",
              body: { ref: "NOTIFY_WEBHOOK_URL", value },
            });
            sendJson(res, 200, { ok: true, configured: Boolean(result.configured) });
          } else {
            sendJson(res, 405, { ok: false, error: "method not allowed" });
          }
        } catch (error) {
          sendJson(res, 400, { ok: false, error: String(error?.message ?? error) });
        }
      },
    });
    const commandRoute = register({
      kind: "exact",
      path: "/api/investment/command",
      handler: async (req, res) => {
        try {
          if (req.method !== "POST") {
            sendJson(res, 405, { ok: false, error: "method not allowed" });
            return;
          }
          const body = await readBody(req);
          const result = await engineFetch("/api/commands/issue", {
            method: "POST",
            body: { command: body.command, payload: body.payload ?? {}, requested_by: "product-settings" },
          });
          sendJson(res, 200, result);
        } catch (error) {
          sendJson(res, 400, { ok: false, error: String(error?.message ?? error) });
        }
      },
    });

    // ── analysis centre: manual start / progress / reports ────────────────────
    //
    // The browser must never see the engine loopback URL or ATA_ACCESS_TOKEN
    // (see the header comment), so every analysis call goes through these
    // proxy routes. Analysis rounds are asynchronous engine jobs, so none of
    // these requests stays open for the duration of a round.

    const analysisRoute = register({
      kind: "exact",
      path: "/api/investment/analysis",
      handler: async (req, res) => {
        try {
          const url = new URL(req.url ?? "", "http://127.0.0.1");
          const action = (url.searchParams.get("action") ?? "").trim();

          if (req.method === "GET") {
            if (action === "securities") {
              const query = new URLSearchParams({market: url.searchParams.get("market") ?? "", q: url.searchParams.get("q") ?? "", limit: "8"});
              sendJson(res, 200, await engineFetch(`/api/securities/search?${query}`));
              return;
            }
            if (action === "evidence") {
              const query = new URLSearchParams({cycle_id: url.searchParams.get("cycle_id") ?? "", stage: url.searchParams.get("stage") ?? ""});
              sendJson(res, 200, await engineFetch(`/api/analysis/evidence?${query}`));
              return;
            }
            if (action === "run") {
              const cycleId = (url.searchParams.get("cycle_id") ?? "").trim();
              if (!cycleId) {
                sendJson(res, 400, { ok: false, error: "missing cycle_id" });
                return;
              }
              sendJson(res, 200, await engineFetch(`/api/analysis/run?cycle_id=${encodeURIComponent(cycleId)}`));
              return;
            }
            if (action === "runs") {
              const limit = (url.searchParams.get("limit") ?? "20").trim();
              const market = (url.searchParams.get("market") ?? "").trim();
              const query = `limit=${encodeURIComponent(limit)}${market ? `&market=${encodeURIComponent(market)}` : ""}`;
              sendJson(res, 200, await engineFetch(`/api/analysis/runs?view=summary&${query}`));
              return;
            }
            if (action === "latest") {
              const market = (url.searchParams.get("market") ?? "").trim();
              const query = market ? `?market=${encodeURIComponent(market)}` : "";
              sendJson(res, 200, await engineFetch(`/api/analysis/latest${query}`));
              return;
            }
            if (action === "active") {
              sendJson(res, 200, await engineFetch("/api/analysis/rounds/active"));
              return;
            }
            if (action === "screening") {
              // Previous screening results can populate the listed-securities form.
              const market = (url.searchParams.get("market") ?? "").trim().toLowerCase();
              if (!["cn", "hk", "us", "etf"].includes(market)) {
                sendJson(res, 400, { ok: false, error: "market 必须是 cn、hk、us 或 etf" });
                return;
              }
              sendJson(res, 200, await engineFetch(`/api/screening/${encodeURIComponent(market)}`));
              return;
            }
            if (action === "screen") {
              // One-click screening. Long-running (tens of seconds: it loads the
              // whole market universe), so the engine call is awaited rather than
              // fire-and-forget -- the UI shows a spinner and needs the result to
              // fill the symbol list.
              const market = (url.searchParams.get("market") ?? "").trim().toLowerCase();
              if (!["cn", "hk", "us", "etf"].includes(market)) {
                sendJson(res, 400, { ok: false, error: "market 必须是 cn、hk、us 或 etf" });
                return;
              }
              sendJson(res, 200, await engineFetch(`/api/screening/run?market=${encodeURIComponent(market)}`));
              return;
            }
            sendJson(res, 400, { ok: false, error: "unknown action" });
            return;
          }

          if (req.method === "POST") {
            const body = await readBody(req);
            if (action === "refresh-securities") {
              sendJson(res, 200, await engineFetch("/api/securities/refresh", {method: "POST", body: {market: body.market}}));
              return;
            }
            if (action === "start") {
              const symbolsSource = String(body.symbols_source ?? "").trim().toLowerCase();
              const symbols = body.symbols === undefined ? [] : body.symbols;
              if (!Array.isArray(symbols)) {
                sendJson(res, 400, { ok: false, error: "symbols 必须是数组" });
                return;
              }
              if (!symbols.length && symbolsSource !== "screening") {
                sendJson(res, 400, {
                  ok: false,
                  error: "手动分析必须提供 symbols：请先运行选股得到标准化候选列表（或直接传入用户点名的股票）",
                });
                return;
              }
              const market = String(body.market ?? "").trim().toLowerCase();
              if (!["cn", "hk", "us", "etf"].includes(market)) {
                sendJson(res, 400, { ok: false, error: "market 必须是 cn、hk、us 或 etf" });
                return;
              }
              sendJson(res, 200, await engineFetch("/api/analysis/rounds/start", {
                method: "POST",
                body: {
                  cycle_id: body.cycle_id,
                  market,
                  symbols,
                  symbols_source: symbolsSource,
                  label: body.label,
                  goal_id: body.goal_id,
                  retry: body.retry === true,
                },
              }));
              return;
            }
            if (action === "stop") {
              const cycleId = String(body.cycle_id ?? "").trim();
              if (!cycleId) {
                sendJson(res, 400, { ok: false, error: "missing cycle_id" });
                return;
              }
              sendJson(res, 200, await engineFetch("/api/analysis/rounds/stop", {
                method: "POST",
                body: { cycle_id: cycleId, reason: body.reason },
              }));
              return;
            }
            sendJson(res, 400, { ok: false, error: "unknown action" });
            return;
          }

          sendJson(res, 405, { ok: false, error: "method not allowed" });
        } catch (error) {
          sendJson(res, 400, { ok: false, error: String(error?.message ?? error) });
        }
      },
    });

    const reportsRoute = register({
      kind: "exact",
      path: "/api/investment/reports",
      handler: async (req, res) => {
        try {
          if (req.method !== "GET") {
            sendJson(res, 405, { ok: false, error: "method not allowed" });
            return;
          }
          const url = new URL(req.url ?? "", "http://127.0.0.1");
          const action = (url.searchParams.get("action") ?? "index").trim();
          if (action === "content") {
            const cycleId = (url.searchParams.get("cycle_id") ?? "").trim();
            const file = (url.searchParams.get("file") ?? "").trim();
            const query = cycleId
              ? `cycle_id=${encodeURIComponent(cycleId)}`
              : `file=${encodeURIComponent(file)}`;
            sendJson(res, 200, await engineFetch(`/api/reports/content?${query}`));
            return;
          }
          const limit = (url.searchParams.get("limit") ?? "50").trim();
          const market = (url.searchParams.get("market") ?? "").trim();
          const status = (url.searchParams.get("status") ?? "").trim();
          const query = [
            `limit=${encodeURIComponent(limit)}`,
            market ? `market=${encodeURIComponent(market)}` : "",
            status ? `status=${encodeURIComponent(status)}` : "",
          ].filter(Boolean).join("&");
          sendJson(res, 200, await engineFetch(`/api/reports/index?${query}`));
        } catch (error) {
          sendJson(res, 400, { ok: false, error: String(error?.message ?? error) });
        }
      },
    });

    const deskRoute = register({
      kind: "prefix",
      path: "/api/investment/desk",
      handler: async (req, res) => {
        try {
          const url = new URL(req.url ?? "", "http://127.0.0.1");
          const suffix = url.pathname.slice("/api/investment/desk".length) || "";
          const method = req.method ?? "GET";
          const query = method === "GET" && ["/cycles", "/status", "/artifacts", "/evidence", "/data",
            "/events", "/usage", "/rules", "/report"].includes(suffix);
          const command = method === "POST" && ["/run", "/cancel", "/resume", "/rules/reload"].includes(suffix);
          if (!query && !command) {
            sendJson(res, 404, { ok: false, error: "Unknown desk route" });
            return;
          }
          const target = "/api/desk" + suffix + (url.search || "");
          const body = method === "GET" || method === "HEAD" ? undefined : await readBody(req);
          sendJson(res, 200, await engineFetch(target, { method, body }));
        } catch (error) {
          sendJson(res, 400, { ok: false, error: String(error?.message ?? error) });
        }
      },
    });

    return () => {
      historyRoute();
      quoteRoute();
      summary();
      configRoute();
      webhookRoute();
      commandRoute();
      analysisRoute();
      reportsRoute();
      deskRoute();
    };
  }, "ai-trading-automation: investment data proxy");
}
