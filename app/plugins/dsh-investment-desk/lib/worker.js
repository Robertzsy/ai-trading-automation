/** DSH profile entrypoint. Only the engine supplies work and task identities. */
import { createHash, randomUUID } from "node:crypto";
import { readFile, rename, writeFile } from "node:fs/promises";
import { setTimeout as delay } from "node:timers/promises";
import { installModelSelection } from "@deepseek-ai/dsh-agent";
import { createUserMessage } from "@deepseek-ai/dsh-llm";
import { defineTool } from "@deepseek-ai/dsh-tools";
import { DeskClient, jsonOutput } from "./client.js";

export const name = "investment-desk-worker";
export const inject = ["agents", "agentDefaultModel", "tools", "sessions", "web"];

function dshSchema(schema) {
  // The DSH SDK validates a JSON Schema subset. The engine enforces the full
  // contract, including lengths, counts and bounds, before accepting an artifact.
  const { minimum, maximum, minLength, maxLength, minItems, maxItems, ...supported } = schema;
  const limits = [
    supported.description,
    minItems > 0 ? "至少 " + minItems + " 项。" : "",
    maxItems !== undefined ? "最多 " + maxItems + " 项。" : "",
    maxLength !== undefined ? "最多 " + maxLength + " 个字符。" : "",
  ].filter(Boolean);
  if (limits.length) supported.description = limits.join(" ");
  if (supported.properties) supported.properties = Object.fromEntries(
    Object.entries(supported.properties).map(([key, value]) => [key, dshSchema(value)]));
  if (supported.items) supported.items = dshSchema(supported.items);
  if (supported.oneOf) supported.oneOf = supported.oneOf.map(dshSchema);
  return supported;
}

function submissionSchema(task) {
  const { properties = {}, required = [], ...schema } = task.schema;
  const modelFields = Object.fromEntries(Object.entries(properties).filter(([key]) => !(key in task.metadata)));
  return { ...schema, properties: modelFields, required: required.filter(key => key in modelFields) };
}

function scopedTools(agentCtx, ctx, initialTask, current) {
  agentCtx.tools.restrict({ allow: [] });
  const lead = initialTask.session_key === "lead";
  agentCtx.tools.register({
    name: "desk_submit_artifact",
    description: "提交本任务的正式工件。若返回校验错误，依据错误修正后重新提交。",
    parameters: lead ? {
      type: "object", additionalProperties: false, required: ["artifact"],
      properties: { artifact: { type: "object", additionalProperties: true } },
    } : dshSchema(submissionSchema(initialTask)),
    output: jsonOutput,
    async execute(args, exec) {
      const { send, task, status } = current();
      const fields = lead ? args.artifact : args;
      const receipt = await send("artifact", { artifact: { ...fields, ...task.metadata } }, exec.signal);
      if (receipt.accepted) {
        status.accepted = true;
        exec.concludeTurn();
      } else {
        status.rejection = JSON.stringify(receipt.errors || receipt).slice(0, 1000);
      }
      return receipt;
    },
  });
  agentCtx.tools.register(defineTool({
    name: "desk_evidence_register",
    description: "登记需要单独追溯的新推导，返回证据 ID。既有事实可直接引用；source_ids 使用已登记的证据号。",
    parameters: {
      title: { type: "string", required: true },
      claim: { type: "string", required: true },
      category: { type: "string", required: true },
      source_ids: { type: "array", items: { type: "string" }, required: true },
    },
    output: jsonOutput,
    async execute(evidence, exec) {
      const response = await current().send("evidence", { evidence }, exec.signal);
      return { ok: response.ok, evidence: { id: response.evidence.id } };
    },
  }));
  if (initialTask.read_sources) {
    agentCtx.tools.register(defineTool({
      name: "desk_read",
      description: "按 ID 读取缺少的证据、工件原文或冻结数据。回读 DATA 时可选一个数据部分。",
      parameters: {
        id: { type: "string", required: true },
        section: { type: "string", enum: ["quote", "bars", "indicators", "fundamentals"],
          description: "仅对 DATA ID 使用。省略可读取完整快照。" },
      },
      output: jsonOutput,
      execute: (request, exec) => current().send("read", request, exec.signal),
    }));
  }
  if (initialTask.search_budget > 0 || initialTask.shared_search) {
    const web = ctx.web;
    agentCtx.tools.register(defineTool({
      name: "desk_search",
      description: "补查当前标的公开资料。已登记结果提供证据 ID，未达时间要求的来源不进入本轮证据。",
      parameters: { query: { type: "string", required: true } },
      output: jsonOutput,
      async execute({ query }, exec) {
        const { task, send, meter: usage, status: { searches } } = current();
        if (searches.length >= task.search_budget) throw new Error("This task exhausted its search budget");
        const search = { outcome: "unavailable", metered: false };
        searches.push(search);
        const ordinal = searches.length;
        let result;
        try {
          result = await web.search({ query: task.market + " " + task.symbol + " " + query, maxResults: 8 }, exec.signal);
        } catch (error) {
          if (error.searchUsage) {
            search.metered = true;
            usage("search:" + ordinal, error.searchUsage, "search");
          }
          exec.signal?.throwIfAborted();
          search.outcome = /UNAVAILABLE|CREDENTIAL_MISSING|CONFIGURED_MISSING/.test(error.code || "")
            ? "unavailable" : "failed";
          search.reason = error.code || "SEARCH_FAILED";
          return { status: search.outcome, reason: search.reason, evidence: [] };
        }
        if (result.usage && typeof result.usage === "object") {
          search.metered = true;
          usage("search:" + ordinal, result.usage, "search");
        }
        const evidence = [];
        for (const source of result.sources) {
          if (!source.publishedAt || !source.snippet) continue;
          try {
            const response = await send("evidence", { kind: "search_excerpt", evidence: {
              title: source.title || source.url, claim: source.snippet, category: "event",
              url: source.url, published_at: source.publishedAt,
            } }, exec.signal);
            evidence.push(response.evidence);
          } catch (error) {
            if (exec.signal?.aborted || error.status !== 400) {
              search.outcome = "failed";
              throw error;
            }
            // A future or undated source cannot be evidence for this task.
          }
        }
        search.outcome = evidence.length ? "found" : "empty";
        return { status: search.outcome, evidence, excluded: result.sources.length - evidence.length };
      },
    }));
  }
}

async function openSession(ctx, cycleId, task) {
  const defaults = ctx.agentDefaultModel.currentSelection();
  const selection = { ...defaults, provider: task.model.provider || defaults.provider,
    model: task.model.model || defaults.model, reasoningEffort: task.model.reasoning || defaults.reasoningEffort };
  const key = task.session_key;
  const id = key
    ? "desk-shared-" + createHash("sha256").update(JSON.stringify([cycleId, key])).digest("hex").slice(0, 32)
    : "desk-role-" + randomUUID();
  const session = { active: null };
  const options = {
    agentOptions: { provider: selection.provider, model: selection.model },
    setup(agentCtx) {
      installModelSelection(agentCtx, { current: selection, assembled: undefined });
      scopedTools(agentCtx, ctx, task, () => {
        if (!session.active) throw new Error("No assigned desk task");
        return session.active;
      });
    },
  };
  const saved = key && await ctx.get("sessionPersistence")?.stat(id);
  session.handle = saved
    ? await ctx.agents.resume({ ...options, resumeSessionId: id })
    : await ctx.agents.create({ ...options, sessionId: id,
      meta: { cwd: key ? process.env.DSH_HOME : process.cwd() } });
  return session;
}

export async function runTask(ctx, client, cycleId, task, sessions = new Map()) {
  const key = task.session_key;
  let session = key ? sessions.get(key) : undefined;
  if (!session) {
    session = await openSession(ctx, cycleId, task);
    if (key) sessions.set(key, session);
  }
  const { handle } = session;
  const agent = handle.agent;
  const session_id = agent.session.id;
  const body = { cycle_id: cycleId, task_id: task.task_id, attempt_id: task.attempt_id };
  const send = (path, fields, signal) => client.request(path, { body: { ...body, ...fields }, signal });
  const telemetry = [];
  const meter = (request_id, usage, channel) => {
    telemetry.push(send("usage", { request_id, usage, channel, session_id }).catch(() => false));
  };
  const status = { accepted: false, rejection: "", nudged: false, searches: [] };
  session.active = { task, send, meter, status };
  let agentError = "";
  let malformedResponse = false;
  const stopErrors = ctx.on("agent/error", event => {
    if (event.agent !== agent) return;
    const code = String(event.error?.code || event.error?.cause?.code || "");
    malformedResponse = code === "MALFORMED_RESPONSE";
    agentError = /credential/i.test(code)
      ? "Model credentials unavailable or invalid. Configure the Desk credential source."
      : "Model request failed" + (/^[A-Z0-9_]+$/.test(code) ? " (" + code + ")" : "");
  });
  const stopEvents = ctx.on("session/event", (session, event) => {
    if (session !== agent.session || !["assistant/attempt", "assistant/message"].includes(event.type)) return;
    const usage = event.data.usage ?? event.data.stream?.findLast(chunk => chunk.type === "usage")?.usage;
    if (usage) meter("model:" + event.seq, usage, "model");
  });
  try {
    await agent.whenIdle();
    const prompt = key === "lead"
      ? task.prompt + "\n\nLead 继续本轮分析。此前回合仅作背景，以本消息的标的、任务和已收工件为准。"
        + "调用 desk_submit_artifact 时，把下列契约的字段放在 artifact 对象内。\n"
        + JSON.stringify(submissionSchema(task))
      : task.prompt;
    agent.followup(createUserMessage({ source: { kind: "user" }, content: [{ type: "text", text: prompt }] }));
    await agent.whenIdle();
    if (!status.accepted && (!agentError || malformedResponse)) {
      const { rejection } = status;
      status.nudged = true;
      const text = malformedResponse
        ? "上次工具参数无法解析。请用合法 JSON 重新提交本任务工件；字符串内引用短语时使用中文引号「」。"
        : rejection
          ? "上次工件未通过校验。按以下字段和原因修正原工件，再调用 desk_submit_artifact：" + rejection
          : "请用 desk_submit_artifact 提交你刚完成的结论，按工具字段提交完整工件。";
      agent.followup(createUserMessage({
        source: { kind: "user" },
        content: [{ type: "text", text }],
      }));
      await agent.whenIdle();
    }
    return { ...status, session_id,
      error: status.accepted ? "" : agentError || status.rejection || "role never called desk_submit_artifact" };
  } finally {
    stopEvents();
    stopErrors();
    session.active = null;
    try {
      if (!key) await handle.dispose();
    } finally {
      await Promise.all(telemetry);
    }
  }
}

export async function runBatch(ctx, client, bundle, sessions = new Map()) {
  return Promise.allSettled(bundle.tasks.map(task => runTask(ctx, client, bundle.cycle_id, task, sessions)));
}

export function apply(ctx) {
  const exit = ctx.get("appExit");
  const taskFile = process.env.ATA_DESK_TASK_FILE;
  if (!taskFile || typeof exit !== "function") {
    throw new Error("desk-worker: task file and headless launcher are required");
  }
  void (async () => {
    try {
      await ctx.get("loader")?.await();
      process.stdin.once("end", () => exit(0));
      process.stdin.resume();
      const client = new DeskClient();
      const sessions = new Map();
      await writeFile(taskFile + ".ready", "");
      for (;;) {
        try {
          await rename(taskFile + ".next", taskFile);
        } catch (error) {
          if (error.code !== "ENOENT") throw error;
          await delay(40);
          continue;
        }
        const bundle = JSON.parse(await readFile(taskFile, "utf8"));
        if (!Array.isArray(bundle.tasks) || bundle.tasks.length < 1 || bundle.tasks.length > 8) {
          throw new Error("invalid role batch size");
        }
        const result = await runBatch(ctx, client, bundle, sessions);
        if (bundle.tasks.some(task => task.session_key)) await ctx.get("sessionPersistence")?.flush();
        const rows = result.map((row, index) => ({
          task_id: bundle.tasks[index].task_id,
          ...(row.status === "fulfilled" ? row.value : { error: "DSH role session failed" }),
        }));
        await writeFile(taskFile + ".reply.tmp", JSON.stringify(rows));
        await rename(taskFile + ".reply.tmp", taskFile + ".reply");
      }
    } catch {
      process.stderr.write("desk-worker: role host failed\n");
      exit(1);
    }
  })();
}
