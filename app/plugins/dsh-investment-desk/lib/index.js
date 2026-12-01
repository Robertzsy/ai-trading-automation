import { randomUUID } from "node:crypto";
import { defineTool } from "@deepseek-ai/dsh-tools";
import { DeskClient, jsonOutput } from "./client.js";

export const name = "@ai-trading-automation/dsh-investment-desk";
export const inject = ["tools"];

export function apply(ctx, config) {
  const client = new DeskClient(config);
  ctx.tools.register(defineTool({
    name: "investment_desk_run",
    description: "启动后台分析台，立即返回轮次号。每轮分析同一市场的 1–8 只明确标的，结果在分析中心查看。",
    parameters: {
      market: { type: "string", required: true, enum: ["cn", "hk", "us", "etf"], description: "市场" },
      symbols: { type: "array", required: true, items: { type: "string" }, description: "证券代码" },
      cycle_id: { type: "string", description: "已知的幂等轮次号，重试提交时沿用" },
      as_of: { type: "string", description: "可选的历史市场日期 YYYY-MM-DD" },
      label: { type: "string", description: "报告标签" },
      execution_mode: { type: "string", enum: ["task_sessions", "lead_session", "serial_lead"],
        description: "lead_session 使用常驻 Lead 并行研究，serial_lead 串行推进并按需派出子代理（试用）" },
    },
    output: jsonOutput,
    async execute(args, exec) {
      const cycle_id = args.cycle_id || "cyc-manual-" + randomUUID();
      try {
        return await client.request("run", { body: { ...args, cycle_id }, signal: exec?.signal });
      } catch (error) {
        throw new Error(`分析台请求 ${cycle_id} · ${error.message}`);
      }
    },
  }));
  ctx.tools.register(defineTool({
    name: "investment_desk_status",
    description: "读取指定分析台轮次的状态、工件数和分析进度。",
    parameters: { cycle_id: { type: "string", required: true, description: "轮次号" } },
    output: jsonOutput,
    execute: (args, exec) => client.request("status?cycle_id=" + encodeURIComponent(args.cycle_id), { signal: exec?.signal }),
  }));
}
