import { readFile } from "node:fs/promises";
import { randomUUID } from "node:crypto";
import { LlmAdapter } from "@deepseek-ai/dsh-llm";

export const name = "desk-offline-provider";
export const inject = ["llm", "web"];

function* toolCall(name, args) {
  const id = randomUUID();
  const serialized = JSON.stringify(args);
  yield { type: "block-start", index: 0, blockType: "tool-call" };
  yield { type: "tool-call-delta", index: 0, id, name, argumentsDelta: serialized };
  yield { type: "block-end", index: 0, block: { type: "tool-call", id, name, arguments: serialized } };
  yield { type: "usage", usage: { inputTokens: 3, cacheReadTokens: 7, outputTokens: 2 } };
  yield { type: "finish", reason: { kind: "tool-calls" } };
}

function* prose() {
  yield { type: "block-start", index: 0, blockType: "text" };
  yield { type: "text-delta", index: 0, text: "Fixture completed its analysis." };
  yield { type: "block-end", index: 0, block: { type: "text", text: "Fixture completed its analysis." } };
  yield { type: "usage", usage: { inputTokens: 3, cacheReadTokens: 7, outputTokens: 2 } };
  yield { type: "finish", reason: { kind: "stop" } };
}

class OfflineAdapter extends LlmAdapter {
  counts = new Map();
  schemas = new Map();
  async resolveModel(provider, model) {
    return { provider, id: model, name: model, reasoning: { efforts: [{ id: "high", name: "High" }] } };
  }

  async *stream(options) {
    const bundle = JSON.parse(await readFile(process.env.ATA_DESK_TASK_FILE, "utf8"));
    const prompt = options.messages.filter(message => message.role === "user")
      .flatMap(message => message.content).map(block => block.text ?? "").join("\n");
    const task = bundle.tasks.find(row => prompt.includes(row.prompt));
    if (!task) throw new Error("Offline DSH request did not contain an assigned task");
    const tools = (options.tools ?? []).map(tool => tool.name);
    if (!tools.includes("desk_submit_artifact") || tools.some(name => !name.startsWith("desk_"))) {
      throw new Error("The model has a tool outside its assigned desk scope");
    }
    const call = (this.counts.get(task.attempt_id) ?? 0) + 1;
    this.counts.set(task.attempt_id, call);
    const inputs = JSON.parse(task.prompt.split("\n\n任务资料\n", 2)[1].split("\n\n角色要求\n", 1)[0]);
    const spec = inputs.task;
    if (spec.name === "research_note" &&
        (!tools.includes("desk_evidence_register") || !tools.includes("desk_read") ||
         tools.includes("desk_search") !== (spec.role !== "technical_analyst"))) {
      throw new Error("A research role does not have its configured source tools");
    }
    if (task.session_key) {
      const schema = JSON.stringify(options.tools);
      if (this.schemas.has(task.session_key) && this.schemas.get(task.session_key) !== schema) {
        throw new Error("A continuing Desk session changed its tools");
      }
      this.schemas.set(task.session_key, schema);
      const prior = options.messages.filter(message => message.role === "user").length;
      if ((task.session_key === "lead" && spec.name !== "cycle_plan" || spec.round === 2) && prior < 2) {
        throw new Error("A continuing Desk session lost its conversation");
      }
    }
    if (process.env.ATA_DESK_FIXTURE_SERIAL_SEARCH === "1" && spec.name === "research_note" && call === 1) {
      yield* toolCall("desk_search", { query: "dated-result" });
      return;
    }
    if (process.env.ATA_DESK_FIXTURE_EXERCISE_TOOLS === "1") {
      if (spec.role === "technical_analyst" && spec.symbol === "00700") {
        const latestTool = () => JSON.parse(options.messages.filter(message => message.role === "tool").at(-1).content[0].text);
        if (call === 1) {
          yield* toolCall("desk_read", { id: "DATA:00700", section: "quote" });
          return;
        }
        if (call === 2) {
          const reply = latestTool();
          if (Object.keys(reply.data).join(",") !== "quote" || reply.data.quote.price !== 100) {
            throw new Error("A section read must return the requested source section");
          }
          yield* toolCall("desk_evidence_register", { title: "Fixture interpretation", claim: "Fixture interpretation",
            category: "technical", source_ids: ["EV-DATA-00700-QUOTE"] });
          return;
        }
        if (call === 3) {
          const receipt = latestTool();
          if (!receipt.ok || !receipt.evidence.id || Object.keys(receipt.evidence).join(",") !== "id") {
            throw new Error("Registration should return the ID without echoing the source");
          }
        }
      }
      if (spec.name === "cycle_plan" && call === 1) {
        yield* prose();
        return;
      }
      if (spec.name === "cycle_plan" && !prompt.includes("提交你刚完成的结论")) {
        throw new Error("Expected the plan to be nudged in the same conversation");
      }
      if (spec.role === "news_analyst" && spec.symbol === "00700" && call <= 2) {
        yield* toolCall("desk_search", { query: ["dated-result", "search-fault"][call - 1] });
        return;
      }
      if (spec.role === "news_analyst" && spec.symbol === "00005" && call === 1) {
        yield* toolCall("desk_search", { query: "late-result" });
        return;
      }
      if (spec.name === "final_decision" && call === 1) {
        const risk = inputs.upstream.find(row => row.name === "risk_review");
        yield* toolCall("desk_read", { id: risk.artifact_id });
        return;
      }
      if (spec.name === "final_decision" && call === 2) {
        const reply = options.messages.filter(message => message.role === "tool").at(-1);
        const risk = JSON.parse(reply.content[0].text).artifact;
        if (!risk.hard_vetoes.length || risk.constraints.length !== inputs.cycle.symbols.length ||
            risk.data_version !== inputs.cycle.data_version) {
          throw new Error("The full, accepted risk review must be available to the final manager");
        }
      }
      if (spec.name === "final_decision" && call === 3) {
        yield* prose();
        return;
      }
      if (spec.name === "final_decision" && call === 4 && !prompt.includes("上次工件未通过校验")) {
        throw new Error("Expected the rejected final decision to be nudged with specific errors");
      }
    }
    const reply = await fetch(process.env.INVESTMENT_ENGINE_URL + "/fixture/desk", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-ATA-Token": process.env.ATA_ACCESS_TOKEN },
      body: JSON.stringify({ cycle_id: bundle.cycle_id, task }),
      signal: options.signal,
    });
    if (!reply.ok) throw new Error("Offline model fixture HTTP " + reply.status);
    const artifact = await reply.json();
    for (const key of Object.keys(task.metadata)) delete artifact[key];
    if (process.env.ATA_DESK_FIXTURE_EXERCISE_TOOLS === "1" && spec.name === "final_decision" && call === 2) {
      Object.assign(artifact.decisions[0], { action: "BUY", target_weight: 0.99 });
    }
    yield* toolCall("desk_submit_artifact", task.session_key === "lead" ? { artifact } : artifact);
  }
}

export function apply(ctx) {
  const registration = ctx.llm.registerAdapter(["desk-offline"], new OfflineAdapter());
  ctx.web.registerSearchProvider({
    id: "deepseek-official",
    available: () => true,
    async search({ query }) {
      if (query.endsWith("search-fault")) {
        throw Object.assign(new Error("Offline search service fault"), { code: "WEB_PROVIDER_ERROR" });
      }
      return { sources: [{ title: "Fixture notice", url: "https://example.test/notice", snippet: "Dated release",
        publishedAt: query.endsWith("late-result") ? "2099-01-01" : "2026-01-01" }],
      usage: { input_tokens: 10, cache_read_tokens: 7, output_tokens: 2, native_searches: 1 } };
    },
  });
  ctx.on("agent/error", ({ error }) => process.stderr.write("desk-fixture: " + error.message + "\n"));
  ctx.on("tools/result", (exec, result) => {
    if (result.isError) process.stderr.write("desk-fixture: tool error " + exec.name + " " + JSON.stringify(result) + "\n");
  });
  return () => registration.dispose();
}
