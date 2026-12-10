// Tests for the SDK example Slack adapter (raw Slack Web API).
// Global fetch is stubbed: no live Slack calls.
import { afterEach, expect, test } from "bun:test";
import * as daemon from "../../local-subagent-poller/templates/daemon.ts";
import { makeSource } from "../../local-subagent-poller/templates/example-slack-adapter.ts";

const CH: daemon.Channel = { id: "C1", name: "general" };
const origFetch = globalThis.fetch;

function cfg(): daemon.Config {
  return daemon.parseConfig({
    name: "test", state_dir_name: "s", stop_file_name: "stop",
    poll_secs: 60, poll_jitter_secs: 0, backoff_steps_secs: [60],
    slow_call_secs: 10, call_timeout_secs: 30, max_failures: 3,
    channels: [{ id: "C1", name: "general" }],
    adapter: "./example-slack-adapter.ts",
    adapter_options: { token_env: "SLACK_TEST_TOKEN", self_id: "BOT" },
    state_root: "/tmp", queue_lock_wait_secs: 5,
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
