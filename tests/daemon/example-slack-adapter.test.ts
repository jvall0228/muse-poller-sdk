// Tests for the SDK example Slack adapter (raw Slack Web API).
// Global fetch is stubbed: no live Slack calls.
import { afterEach, expect, test } from "bun:test";
import { mkdtempSync, rmSync, unlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import * as daemon from "../../local-subagent-poller/templates/daemon.ts";
import { makeSource } from "../../local-subagent-poller/templates/example-slack-adapter.ts";

const CH: daemon.Channel = { id: "C1", name: "general" };
const origFetch = globalThis.fetch;

function cfg(over: Record<string, unknown> = {}): daemon.Config {
  return daemon.parseConfig({
    name: "test", state_dir_name: "s", stop_file_name: "stop",
    poll_secs: 60, poll_jitter_secs: 0, backoff_steps_secs: [60],
    slow_call_secs: 10, call_timeout_secs: 30, max_failures: 3,
    channels: [{ id: "C1", name: "general" }],
    adapter: "./example-slack-adapter.ts",
    adapter_options: { token_env: "SLACK_TEST_TOKEN", self_id: "BOT" },
    state_root: "/tmp", queue_lock_wait_secs: 5, ...over,
  }, import.meta.dir);
}

function stubFetch(handler: (url: string) => unknown): string[] {
  const calls: string[] = [];
  globalThis.fetch = (async (url: unknown) => {
    calls.push(String(url));
    const body = handler(String(url));
    if (body instanceof Response) return body;
    return new Response(JSON.stringify(body), { status: 200 });
  }) as typeof fetch;
  return calls;
}

afterEach(() => {
  globalThis.fetch = origFetch;
});

test("fetch drops thread_broadcast echoes", async () => {
  stubFetch((url) => {
    expect(url).toContain("conversations.history");
    return { ok: true, messages: [
      { ts: "1796500003.000003", user: "U1", text: "top" },
      { ts: "1796500002.000002", user: "U1", text: "echo",
        subtype: "thread_broadcast", thread_ts: "1796500001.000001" },
      { ts: "1796500001.000001", user: "U1", text: "parent" },
    ] };
  });
  const msgs = await makeSource(cfg()).fetch(CH, undefined);
  expect(msgs.map((m) => m.ts)).toEqual(["1796500003.000003", "1796500001.000001"]);
});

test("isNew accepts broadcast, rejects other subtypes", () => {
  const src = makeSource(cfg());
  const echo = { ts: "1796500002.000002", user: "U1",
    subtype: "thread_broadcast", thread_ts: "1796500001.000001" };
  expect(src.isNew(echo, "1796500001.000001")).toBe(true);
  expect(src.isNew({ ts: "1796500002.000002", user: "U1", subtype: "channel_join" },
    "1796500001.000001")).toBe(false);
  expect(src.isNew({ ts: "1796500002.000002", user: "BOT" }, "1796500001.000001")).toBe(false);
});

test("fetchThread pages to the newest reply", async () => {
  const parent = "1796500000.000000";
  const replies = Array.from({ length: 249 }, (_, k) => ({
    ts: `1796500000.${String(k + 1).padStart(6, "0")}`, user: "U1",
    text: `r${k + 1}`, thread_ts: parent,
  }));
  const page1 = [{ ts: parent, user: "U1", text: "parent", thread_ts: parent },
    ...replies.slice(0, 199)];
  const page2 = [...replies.slice(199),
    { ts: "1796500000.999999", user: "U1", text: "stray", thread_ts: "other" }];
  const calls = stubFetch((url) => {
    expect(url).toContain("conversations.replies");
    if (!url.includes("cursor=")) {
      return { ok: true, messages: page1, response_metadata: { next_cursor: "page2" } };
    }
    return { ok: true, messages: page2, response_metadata: { next_cursor: "" } };
  });
  const out = await makeSource(cfg()).fetchThread!(CH, parent, parent);
  expect(out.map((m) => m.ts)).toEqual(replies.map((r) => r.ts).reverse());
  expect(out.every((m) => m.thread_ts === parent)).toBe(true);
  expect(calls).toHaveLength(2);
  expect(calls[0]).toContain("oldest=1796500000.000000");
});

test("fetchThread thread_not_found maps to 404", async () => {
  stubFetch(() => ({ ok: false, error: "thread_not_found" }));
  const err = await makeSource(cfg()).fetchThread!(CH, "1796500000.000000", "1796500000.000000")
    .then(() => null, (e) => e);
  expect((err as daemon.SourceError).status).toBe(404);
});

test("fetch invalid_auth maps to 401", async () => {
  stubFetch(() => ({ ok: false, error: "invalid_auth" }));
  const err = await makeSource(cfg()).fetch(CH, undefined).then(() => null, (e) => e);
  expect((err as daemon.SourceError).status).toBe(401);
});

test("fetch HTTP error carries status", async () => {
  stubFetch(() => new Response("slow down", { status: 429 }));
  const err = await makeSource(cfg()).fetch(CH, undefined).then(() => null, (e) => e);
  expect((err as daemon.SourceError).status).toBe(429);
});

test("fetch HTTP 401 carries www-authenticate and body", async () => {
  // Spec point 2: the daemon logs the challenge + body on a 401, so the
  // adapter must carry them on the error.
  stubFetch(() => new Response('{"error": "invalid_auth"}', { status: 401,
    headers: { "www-authenticate": 'Bearer realm="slack", error="invalid_token"' } }));
  const err = await makeSource(cfg()).fetch(CH, undefined).then(() => null, (e) => e);
  expect((err as daemon.SourceError).status).toBe(401);
  expect((err as daemon.SourceError).wwwAuthenticate)
    .toBe('Bearer realm="slack", error="invalid_token"');
  expect((err as daemon.SourceError).body).toBe('{"error": "invalid_auth"}');
});

test("fetch invalid_auth body attached", async () => {
  // ok:false 401s have no HTTP headers to carry; the raw JSON body is
  // the diagnostic.
  stubFetch(() => ({ ok: false, error: "invalid_auth" }));
  const err = await makeSource(cfg()).fetch(CH, undefined).then(() => null, (e) => e);
  expect((err as daemon.SourceError).status).toBe(401);
  expect((err as daemon.SourceError).body).toBe('{"ok":false,"error":"invalid_auth"}');
  expect((err as daemon.SourceError).wwwAuthenticate).toBeUndefined();
});

function stubFetchHeaders(handler: (url: string) => unknown): string[] {
  const auth: string[] = [];
  globalThis.fetch = (async (url: unknown, init?: { headers?: Record<string, string> }) => {
    auth.push(init?.headers?.Authorization ?? "");
    const body = handler(String(url));
    if (body instanceof Response) return body;
    return new Response(JSON.stringify(body), { status: 200 });
  }) as typeof fetch;
  return auth;
}

const okHistory = (url: string) => {
  expect(url).toContain("conversations.history");
  return { ok: true, messages: [{ ts: "1", user: "U1", text: "hi" }] };
};

test("token is reused across calls and refreshed from a file", async () => {
  // Token reuse: the file is read once at construction; later fetches
  // keep the old token even after the file rotates, until refreshAuth
  // re-reads it.
  const dir = mkdtempSync(join(tmpdir(), "slack-adapter-"));
  try {
    const tokenFile = join(dir, "token.txt");
    writeFileSync(tokenFile, "xoxb-old-token\n");
    const c = cfg({ adapter_options: { token_env: "SLACK_TEST_TOKEN",
      token_file: tokenFile, self_id: "BOT" } });
    const src = makeSource(c);
    const auth = stubFetchHeaders(okHistory);
    await src.fetch(CH, undefined);
    await src.fetch(CH, undefined);
    writeFileSync(tokenFile, "xoxb-new-token\n"); // rotate the token mid-run
    await src.fetch(CH, undefined); // still the old token: no re-read on success
    expect(auth).toEqual(["Bearer xoxb-old-token", "Bearer xoxb-old-token", "Bearer xoxb-old-token"]);
    await src.refreshAuth!();
    await src.fetch(CH, undefined);
    expect(auth).toEqual(["Bearer xoxb-old-token", "Bearer xoxb-old-token",
      "Bearer xoxb-old-token", "Bearer xoxb-new-token"]);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("token is refreshed from env", async () => {
  // Same contract for the env source: rotation is picked up only by
  // refreshAuth, never by a fetch.
  const prev = process.env.SLACK_TEST_TOKEN;
  try {
    process.env.SLACK_TEST_TOKEN = "xoxb-old-token";
    const src = makeSource(cfg());
    const auth = stubFetchHeaders(okHistory);
    await src.fetch(CH, undefined);
    process.env.SLACK_TEST_TOKEN = "xoxb-new-token";
    await src.fetch(CH, undefined);
    expect(auth).toEqual(["Bearer xoxb-old-token", "Bearer xoxb-old-token"]);
    await src.refreshAuth!();
    await src.fetch(CH, undefined);
    expect(auth).toEqual(["Bearer xoxb-old-token", "Bearer xoxb-old-token", "Bearer xoxb-new-token"]);
  } finally {
    if (prev === undefined) delete process.env.SLACK_TEST_TOKEN;
    else process.env.SLACK_TEST_TOKEN = prev;
  }
});

test("refreshAuth with no token throws 401", async () => {
  // A refresh that yields no token is a failed refresh: 401, and the
  // message never carries a token value.
  const dir = mkdtempSync(join(tmpdir(), "slack-adapter-"));
  try {
    const tokenFile = join(dir, "token.txt");
    writeFileSync(tokenFile, "xoxb-old-token\n");
    const c = cfg({ adapter_options: { token_env: "SLACK_TEST_TOKEN",
      token_file: tokenFile, self_id: "BOT" } });
    const src = makeSource(c);
    unlinkSync(tokenFile); // the rotation deleted the token file
    let err: unknown = null;
    try {
      await src.refreshAuth!();
    } catch (e) {
      err = e;
    }
    expect((err as daemon.SourceError).status).toBe(401);
    expect(String((err as Error).message)).not.toContain("xoxb-");
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("fetchThread is bounded by one call timeout", async () => {
  // Nit 5b, extended to the example adapter: one call timeout bounds the
  // whole fetch, not one per page. Each stubbed page takes 1.2s against a
  // 1s timeout, so the deadline is spent after the first page and the
  // fetch throws instead of paging on. The stub ignores the per-call
  // AbortSignal, so the deadline check is what fires.
  const parent = "1796500000.000000";
  const replies = Array.from({ length: 249 }, (_, k) => ({
    ts: `1796500000.${String(k + 1).padStart(6, "0")}`, user: "U1",
    text: `r${k + 1}`, thread_ts: parent,
  }));
  const page1 = [{ ts: parent, user: "U1", text: "parent", thread_ts: parent },
    ...replies.slice(0, 199)];
  const page2 = replies.slice(199);
  globalThis.fetch = (async (url: unknown) => {
    await new Promise((r) => setTimeout(r, 1200));
    const u = String(url);
    const body = !u.includes("cursor=")
      ? { ok: true, messages: page1, response_metadata: { next_cursor: "page2" } }
      : { ok: true, messages: page2, response_metadata: { next_cursor: "" } };
    return new Response(JSON.stringify(body), { status: 200 });
  }) as typeof fetch;
  const err = await makeSource(cfg({ call_timeout_secs: 1 }))
    .fetchThread!(CH, parent, parent).then(() => null, (e) => e);
  expect(err).toBeInstanceOf(daemon.SourceError);
  expect((err as Error).message).toContain("deadline");
});
