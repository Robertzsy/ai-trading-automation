/** Read-only DSH credential provider for the Linux Web host. */

import { randomUUID } from "node:crypto";
import { link, readFile, rename, rm, writeFile } from "node:fs/promises";

export const name = "ata-environment-credentials";

const BROWSER_SESSION = "client-connection/browser-session";

async function readBrowserRecord(file) {
  try {
    return JSON.parse(await readFile(file, "utf8"));
  } catch (error) {
    if (error.code !== "ENOENT") throw error;
  }
}

async function storeBrowserRecord(file, current, next) {
  const draft = `${file}.${randomUUID()}.tmp`;
  try {
    await writeFile(draft, JSON.stringify(next), { mode: 0o600, flag: "wx", flush: true });
    if (current !== undefined) {
      await rename(draft, file);
      return next;
    }
    try {
      // If two Web processes start together, both must use the first signer.
      await link(draft, file);
      return next;
    } catch (error) {
      if (error.code !== "EEXIST") throw error;
      return readBrowserRecord(file);
    }
  } finally {
    await rm(draft, { force: true });
  }
}

export function apply(ctx) {
  const apiKey = process.env.DEEPSEEK_API_KEY?.trim();
  const browserRecordFile = process.env.ATA_WEB_BROWSER_SESSION_FILE;
  const available = (ref) => ref === "DEEPSEEK_API_KEY" && Boolean(apiKey);
  let browserRecord;
  let browserWrites = Promise.resolve();
  const readBrowserSession = () => browserRecordFile
    ? readBrowserRecord(browserRecordFile)
    : structuredClone(browserRecord);
  const readOnly = async () => {
    throw new Error("Credentials are managed by the server administrator");
  };
  ctx.provide("credentials", {
    async resolve(ref) {
      if (available(ref)) return { value: apiKey, source: "env" };
    },
    async describe(ref) {
      return available(ref)
        ? { configured: true, source: "env", writable: false }
        : { configured: false, writable: false };
    },
    set: readOnly,
    unset: readOnly,
    async readRecord(key) {
      if (key === BROWSER_SESSION) return readBrowserSession();
    },
    async describeRecord() { return { configured: false, writable: false }; },
    async listRecords() { return []; },
    modifyRecord(key, mutate) {
      if (key !== BROWSER_SESSION) return readOnly();
      const write = browserWrites.then(async () => {
        const current = await readBrowserSession();
        const next = await mutate(structuredClone(current));
        if (next === undefined) return current;
        if (browserRecordFile) return storeBrowserRecord(browserRecordFile, current, next);
        browserRecord = structuredClone(next);
        return structuredClone(browserRecord);
      });
      browserWrites = write.catch(() => {});
      return write;
    },
    deleteRecord: readOnly,
  });
}
