export class DeskClient {
  constructor(config) {
    this.url = process.env.INVESTMENT_ENGINE_URL || config?.engineUrl || "http://127.0.0.1:8790";
    this.token = process.env.ATA_ACCESS_TOKEN || process.env.IA_ACCESS_TOKEN || config?.token || "";
  }

  async request(path, { body, signal } = {}) {
    const timeout = AbortSignal.timeout(12000);
    const response = await fetch(new URL("/api/desk/" + path, this.url), {
      method: body === undefined ? "GET" : "POST",
      headers: { "Content-Type": "application/json", "X-ATA-Token": this.token },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
      redirect: "error",
    });
    const result = await response.json();
    if (!response.ok || result.ok === false) {
      throw Object.assign(new Error(result.error || "Desk HTTP " + response.status), { status: response.status });
    }
    return result;
  }
}

export const jsonOutput = {
  schema: { type: "object", additionalProperties: true },
  render: (_args, value) => [{ type: "text", text: JSON.stringify(value) }],
};
