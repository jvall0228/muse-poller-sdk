import { afterEach, beforeEach, expect, test } from "bun:test";
import { spawn, spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, renameSync, rmSync, writeFileSync, mkdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import * as daemon from "../../local-subagent-poller/templates/daemon.ts";
import { FakeSource } from "./fake-adapter.ts";

const TEMPLATES = join(import.meta.dir, "../../local-subagent-poller/templates");
let root: string;
const realWrite = process.stderr.write.bind(process.stderr);
beforeEach(() => {
  root = mkdtempSync(join(tmpdir(), "poller-ts-"));
  (process.stderr as any).write = () => true; // keep test output quiet; withLogs captures when needed
});
afterEach(() => {
  process.stderr.write = realWrite;
  rmSync(root, { recursive: true, force: true });
});

function cfg(over: Record<string, unknown> = {}): daemon.Config {
  return daemon.parseConfig({
    name: "test watcher", state_dir_name: "s", stop_file_name: "stop",
    poll_secs: 60, poll_jitter_secs: 0, backoff_steps_secs: [60, 120, 300],
    slow_call_secs: 10, call_timeout_secs: 30, max_failures: 3,
    channels: [{ id: "c1", name: "team-queue" }, { id: "c2", name: "other" }],
    adapter: "./fake-adapter.ts", adapter_options: { self_id: "bot" },
    state_root: root, queue_lock_wait_secs: 5, ...over,
  }, import.meta.dir);
}
const sd = (c: daemon.Config) => join(c.stateRoot, c.stateDirName);
const readJson = (p: string) => JSON.parse(readFileSync(p, "utf8"));
const queue = (c: daemon.Config) => {
  const p = join(sd(c), "queue.jsonl");
  return existsSync(p) ? readFileSync(p, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l)) : [];
};
const noSleep = async () => {};

// Capture JSON log lines written to stderr during fn.
async function withLogs<T>(fn: () => Promise<T>): Promise<{ result: T; logs: Record<string, any>[] }> {
  const orig = process.stderr.write.bind(process.stderr);
  const chunks: string[] = [];
  (process.stderr as any).write = (s: string | Uint8Array) => { chunks.push(String(s)); return true; };
  try {
    const result = await fn();
    return { result, logs: chunks.join("").split("\n").filter(Boolean).map((l) => JSON.parse(l)) };
  } finally {
    process.stderr.write = orig;
  }
}

test("baseline, then new items queued oldest first with the right shape", async () => {
  const c = cfg();
  const src = new FakeSource();
  src.push("c1", "old");
  await run1(c, src);
  expect(queue(c)).toEqual([]);
  src.push("c1", "hello");
  src.push("c1", "from bot", "bot");
  src.push("c1", "second");
  await run1(c, src);
  expect(queue(c)).toEqual([
    { id: "2", channel_id: "c1", channel_name: "team-queue", author_id: "alice", text: "hello" },
    { id: "4", channel_id: "c1", channel_name: "team-queue", author_id: "alice", text: "second" },
  ]);
  expect(readJson(join(sd(c), "last-seen.json")).channels.c1).toBe("4");
});
const run1 = (c: daemon.Config, s: FakeSource) => daemon.run(c, s, { maxPolls: 1, sleep: noSleep });

test("empty poll writes the heartbeat and stays unbaselined", async () => {
  const c = cfg();
  const src = new FakeSource();
  expect(await run1(c, src)).toBe(0);
  const ls = readJson(join(sd(c), "last-seen.json"));
  expect(ls.channels).toEqual({});
  expect(typeof ls.polled_at).toBe("string");
  src.push("c1", "x");
  await run1(c, src);
  expect(queue(c)).toEqual([]);
  await run1(c, src); // quiet poll: cursor unchanged, heartbeat refreshed
  const ls2 = readJson(join(sd(c), "last-seen.json"));
  expect(ls2.channels).toEqual({ c1: "1" });
  expect(ls2.polled_at >= ls.polled_at).toBe(true);
});

test("all channels failing: backoff, then error.json and exit 1; no heartbeat", async () => {
  const c = cfg();
  const src = new FakeSource();
  src.fail("c1", 500);
  src.fail("c2", 502);
  const sleeps: number[] = [];
  const { result: code, logs } = await withLogs(() =>
    daemon.run(c, src, { sleep: async (ms) => { sleeps.push(ms); } }));
  expect(code).toBe(1);
  expect(sleeps).toEqual([60000, 120000]);
  expect(readJson(join(sd(c), "error.json")).kind).toBe("consecutive_failures");
  expect(existsSync(join(sd(c), "last-seen.json"))).toBe(false);
  const failed = logs.filter((l) => l.event === "poll_failed");
  expect(failed.map((l) => l.attempt)).toEqual([1, 2, 3]);
  expect(failed[0].backoff_secs).toBe(60);
  expect(logs.at(-1)!.event).toBe("give_up");
});

test("backoff caps and resets after recovery", async () => {
  const c = cfg({ max_failures: 10, backoff_steps_secs: [10, 20], poll_secs: 5, call_timeout_secs: 5 });
  const src = new FakeSource();
  src.fail("c1", 503);
  src.fail("c2", 503);
  const sleeps: number[] = [];
  await daemon.run(c, src, { maxPolls: 6, sleep: async (ms) => {
    sleeps.push(ms);
    if (sleeps.length === 4) { src.recover("c1"); src.recover("c2"); }
  } });
  expect(sleeps).toEqual([10000, 20000, 20000, 20000, 5000]);
});

test("a 401 retries, then exits after 3 consecutive; message text is ignored", async () => {
  // Spec (Dec 8): a 401 is transient until proven otherwise — retry with
  // a fresh auth attempt, exit only after 3 consecutive 401s. Sweep off so
  // the 401s hit the poll loop, not the upgrade seed.
  const c = cfg({ max_failures: 5, thread_sweep_per_poll: 0 });
  const src = new FakeSource();
  src.fail("c1", 401, "expired");
  const sleeps: number[] = [];
  const { result, logs } = await withLogs(() =>
    daemon.run(c, src, { sleep: async (ms) => { sleeps.push(ms); } }));
  expect(result).toBe(1);
  expect(readJson(join(sd(c), "error.json")).kind).toBe("auth");
  expect(src.calls.filter(([id]) => id === "c1")).toHaveLength(3); // initial + 2 retries
  expect(sleeps).toEqual([60000, 60000]); // max(poll 60, step 15), max(poll 60, step 60)
  expect(existsSync(join(sd(c), "last-seen.json"))).toBe(false);
  const failed = logs.filter((l) => l.event === "poll_failed");
  expect(failed.map((l) => l.attempt)).toEqual([1, 2, 3]);
  expect(failed.map((l) => l.backoff_secs)).toEqual([15, 60, 180]);
  expect(failed.every((l) => l.failure_kind === "auth" && l.phase === "poll")).toBe(true);
  expect(logs.some((l) => l.event === "auth_error")).toBe(true);

  const c2 = cfg({ state_dir_name: "s2", max_failures: 2 });
  const src2 = new FakeSource();
  src2.fail("c1", 500, "id 401 failed");
  src2.fail("c2", 500, "id 401 failed");
  await withLogs(() => daemon.run(c2, src2, { sleep: noSleep }));
  expect(readJson(join(sd(c2), "error.json")).kind).toBe("consecutive_failures");
});

test("a single 401 then recovery: no exit, first backoff slept", async () => {
  // Sweep off so the 401 hits the poll loop, not the upgrade seed.
  const c = cfg({ max_failures: 5, poll_secs: 5, call_timeout_secs: 5, backoff_steps_secs: [10, 20],
    thread_sweep_per_poll: 0, channels: [{ id: "c1", name: "team-queue" }] });
  const src = new FakeSource();
  src.fail("c1", 401, "expired");
  const sleeps: number[] = [];
  const { result, logs } = await withLogs(() => daemon.run(c, src, { maxPolls: 2, sleep: async (ms) => {
    sleeps.push(ms);
    src.recover("c1"); // the retry's fresh auth attempt succeeds
  } }));
  expect(result).toBe(0);
  expect(sleeps).toEqual([15000]); // the 15s first step (poll floor is 5s)
  expect(src.calls).toHaveLength(2);
  expect(existsSync(join(sd(c), "error.json"))).toBe(false);
  expect(typeof readJson(join(sd(c), "last-seen.json")).polled_at).toBe("string");
  const failed = logs.filter((l) => l.event === "poll_failed");
  expect(failed).toHaveLength(1);
  expect(failed[0].attempt).toBe(1);
  expect(failed[0].backoff_secs).toBe(15);
  expect(failed[0].failure_kind).toBe("auth");
  expect(failed[0].phase).toBe("poll");
  expect(failed[0].secs_since_last_good_poll).toBeNull(); // no good cycle yet
  expect(logs.some((l) => l.event === "poll_ok")).toBe(true);
});

test("a good cycle resets the 401 count", async () => {
  // 401, good cycle, 401, good cycle — never 3 consecutive, never exits.
  // Sweep off so the 401s hit the poll loop, not the upgrade seed.
  const c = cfg({ max_failures: 10, poll_secs: 5, call_timeout_secs: 5, backoff_steps_secs: [10, 20],
    thread_sweep_per_poll: 0, channels: [{ id: "c1", name: "team-queue" }] });
  const src = new FakeSource();
  src.fail("c1", 401, "expired");
  const sleeps: number[] = [];
  const { result } = await withLogs(() => daemon.run(c, src, { maxPolls: 4, sleep: async (ms) => {
    sleeps.push(ms);
    if (sleeps.length === 1) src.recover("c1"); // retry succeeds
    else if (sleeps.length === 2) src.fail("c1", 401, "expired again"); // fail after the good cycle
    else if (sleeps.length === 3) src.recover("c1");
  } }));
  expect(result).toBe(0);
  expect(sleeps).toEqual([15000, 5000, 15000]); // auth backoff, poll interval, auth backoff
  expect(src.calls).toHaveLength(4);
  expect(existsSync(join(sd(c), "error.json"))).toBe(false);
});

test("401 interleaved with other errors exits on auth", async () => {
  // 401, 500, 401, 500, 401: no good cycle between the 401s, so the auth
  // count reaches 3 — not the general give-up (only 2 non-auth failures).
  // Sweep off so the upgrade seed cannot consume sequence entries first.
  const c = cfg({ max_failures: 5, thread_sweep_per_poll: 0,
    channels: [{ id: "c1", name: "team-queue" }] });
  const src = new FakeSource();
  src.failSeq("c1", [[401, "expired"], [500, "boom"], [401, "expired"], [500, "boom"], [401, "expired"]]);
  const sleeps: number[] = [];
  const { result, logs } = await withLogs(() =>
    daemon.run(c, src, { sleep: async (ms) => { sleeps.push(ms); } }));
  expect(result).toBe(1);
  expect(readJson(join(sd(c), "error.json")).kind).toBe("auth");
  expect(src.calls).toHaveLength(5);
  expect(sleeps).toEqual([60000, 60000, 60000, 120000]);
  const failed = logs.filter((l) => l.event === "poll_failed");
  expect(failed.map((l) => l.failure_kind ?? null)).toEqual(["auth", null, "auth", null, "auth"]);
  expect(logs.at(-1)!.event).toBe("auth_error");
});

test("401 log fields and redaction", async () => {
  // Spec point 2: each 401 logs status, WWW-Authenticate, body (no token
  // values), uptime, and seconds since the last good cycle. One run:
  // cycle 1 baselines (the last good cycle), cycle 2 401s, cycle 3 recovers.
  const c = cfg({ max_failures: 5, poll_secs: 5, call_timeout_secs: 5, backoff_steps_secs: [10, 20],
    channels: [{ id: "c1", name: "team-queue" }] });
  const src = new FakeSource();
  src.push("c1", "seed");
  const sleeps: number[] = [];
  const { result, logs } = await withLogs(() => daemon.run(c, src, { maxPolls: 3, sleep: async (ms) => {
    sleeps.push(ms);
    if (sleeps.length === 1) {
      src.fail("c1", 401, "expired",
        { wwwAuthenticate: 'Bearer realm="api", error="invalid_token"',
          body: '{"error": "invalid_auth", "token": "sk-live-0123456789abcdef", "detail": "hsurr:AbCdEfGh0123456789abcdefg xoxb-123456789012-1234567890123-AbCdEfGh"}' });
    } else if (sleeps.length === 2) src.recover("c1");
  } }));
  expect(result).toBe(0);
  expect(sleeps).toEqual([5000, 15000]); // poll interval, then the first auth backoff
  expect(JSON.stringify(logs)).not.toContain("sk-live-0123456789abcdef");
  expect(JSON.stringify(logs)).not.toContain("hsurr:AbCdEfGh0123456789abcdefg");
  expect(JSON.stringify(logs)).not.toContain("xoxb-123456789012-1234567890123-AbCdEfGh");
  const failed = logs.filter((l) => l.event === "poll_failed");
  expect(failed).toHaveLength(1);
  const f = failed[0];
  expect(f.status).toBe(401);
  expect(f.www_authenticate).toBe('Bearer realm="api", error="invalid_token"');
  expect(f.body).toBe('{"error": "invalid_auth", "token": "<redacted>", "detail": "<redacted> <redacted>"}');
  expect(typeof f.uptime_secs).toBe("number");
  expect(f.uptime_secs).toBeGreaterThanOrEqual(0);
  expect(typeof f.secs_since_last_good_poll).toBe("number");
  expect(f.secs_since_last_good_poll).toBeGreaterThanOrEqual(0);
  expect(f.failure_kind).toBe("auth");
  expect(f.phase).toBe("poll");
});

test("auth config validation and defaults", () => {
  const c = cfg();
  expect(c.authRetryBackoffSecs).toEqual([15, 60, 180]);
  expect(c.maxConsecutiveAuthFailures).toBe(3);
  const c2 = cfg({ auth_retry_backoff_secs: [5, 10], max_consecutive_auth_failures: 2 });
  expect(c2.authRetryBackoffSecs).toEqual([5, 10]);
  expect(c2.maxConsecutiveAuthFailures).toBe(2);
  const bad: Array<Record<string, unknown>> = [
    { auth_retry_backoff_secs: [] }, { auth_retry_backoff_secs: [0] },
    { auth_retry_backoff_secs: ["15"] }, { auth_retry_backoff_secs: [Number.NaN] },
    { auth_retry_backoff_secs: [Number.POSITIVE_INFINITY] },
    { max_consecutive_auth_failures: 0 }, { max_consecutive_auth_failures: 1.5 },
  ];
  for (const over of bad) expect(() => cfg(over)).toThrow(daemon.ConfigError);
});

test("a 401 refreshes the credential before the retry", async () => {
  // The retry must be a fresh-auth attempt: after the 401 the daemon asks
  // the adapter to re-fetch its credential, after the backoff sleep and
  // before the retry attempt. A good cycle refreshes nothing.
  const c = cfg({ max_failures: 5, poll_secs: 5, call_timeout_secs: 5, backoff_steps_secs: [10, 20],
    thread_sweep_per_poll: 0, channels: [{ id: "c1", name: "team-queue" }] });
  const src = new FakeSource();
  src.fail("c1", 401, "expired");
  const sleeps: number[] = [];
  const { result } = await withLogs(() => daemon.run(c, src, { maxPolls: 2, sleep: async (ms) => {
    sleeps.push(ms);
    src.recover("c1"); // the retry's fresh auth attempt succeeds
  } }));
  expect(result).toBe(0);
  expect(sleeps).toEqual([15000]);
  expect(src.calls).toHaveLength(2);
  expect(src.refreshCalls).toEqual(["refresh"]); // once, after the 401 — never on success
  expect(existsSync(join(sd(c), "error.json"))).toBe(false);
});

test("three consecutive 401s refresh after the 1st and 2nd, not on exit", async () => {
  const c = cfg({ max_failures: 5, thread_sweep_per_poll: 0,
    channels: [{ id: "c1", name: "team-queue" }] });
  const src = new FakeSource();
  src.fail("c1", 401, "expired");
  const sleeps: number[] = [];
  const { result } = await withLogs(() =>
    daemon.run(c, src, { sleep: async (ms) => { sleeps.push(ms); } }));
  expect(result).toBe(1);
  expect(readJson(join(sd(c), "error.json")).kind).toBe("auth");
  expect(src.calls).toHaveLength(3);
  expect(src.refreshCalls).toEqual(["refresh", "refresh"]);
  expect(sleeps).toEqual([60000, 60000]);
});

test("a 401 without refreshAuth retries unchanged", async () => {
  // An adapter without refreshAuth: the daemon retries with the same
  // credential, exactly as before — no crash, no extra log event.
  const c = cfg({ max_failures: 5, poll_secs: 5, call_timeout_secs: 5, backoff_steps_secs: [10, 20],
    thread_sweep_per_poll: 0, channels: [{ id: "c1", name: "team-queue" }] });
  const src = new FakeSource("bot", false);
  src.fail("c1", 401, "expired");
  const sleeps: number[] = [];
  const { result } = await withLogs(() => daemon.run(c, src, { maxPolls: 2, sleep: async (ms) => {
    sleeps.push(ms);
    src.recover("c1");
  } }));
  expect(result).toBe(0);
  expect(sleeps).toEqual([15000]);
  expect(src.calls).toHaveLength(2);
  expect(existsSync(join(sd(c), "error.json"))).toBe(false);
});

test("a failing refresh is logged and the 401 ladder continues", async () => {
  // Hostile input: the refresh itself fails with a 401 of its own. The
  // daemon must log it and keep counting the fetch 401s — the refresh
  // failure is not a second auth failure, and the ladder still exits
  // after 3.
  const c = cfg({ max_failures: 5, thread_sweep_per_poll: 0,
    channels: [{ id: "c1", name: "team-queue" }] });
  const src = new FakeSource();
  src.fail("c1", 401, "expired");
  src.refreshError = new daemon.SourceError("refresh exploded", 401);
  const sleeps: number[] = [];
  const { result, logs } = await withLogs(() =>
    daemon.run(c, src, { sleep: async (ms) => { sleeps.push(ms); } }));
  expect(result).toBe(1);
  expect(readJson(join(sd(c), "error.json")).kind).toBe("auth");
  expect(src.calls).toHaveLength(3);
  expect(src.refreshCalls).toEqual(["refresh", "refresh"]);
  expect(sleeps).toEqual([60000, 60000]);
  const failedRefresh = logs.filter((l) => l.event === "auth_refresh_failed");
  expect(failedRefresh).toHaveLength(2);
  expect(failedRefresh.every((l) => l.error === "refresh exploded")).toBe(true);
  expect(logs.at(-1)!.event).toBe("auth_error");
});

test("a failed refresh keeps poll_failed as the last line during the backoff", async () => {
  // Duet review (PR #15): the watchdog's log_backoff() reads only the
  // last log line and requires poll_failed — a failed refresh logging
  // auth_refresh_failed after poll_failed makes a backing-off daemon
  // read as hung, and the watchdog kills it once the heartbeat goes
  // stale. The refresh runs after the backoff sleep now, so during the
  // sleep the last line is still poll_failed. (withLogs only returns the
  // lines after the run, so this test intercepts stderr live and
  // snapshots the last event at each sleep.)
  const c = cfg({ max_failures: 5, thread_sweep_per_poll: 0,
    channels: [{ id: "c1", name: "team-queue" }] });
  const src = new FakeSource();
  src.fail("c1", 401, "expired");
  src.refreshError = new daemon.SourceError("refresh exploded", 401);
  const seen: string[] = [];
  const orig = process.stderr.write.bind(process.stderr);
  (process.stderr as any).write = (s: string | Uint8Array) => {
    for (const line of String(s).split("\n").filter(Boolean)) {
      try { seen.push(JSON.parse(line).event); } catch { /* non-JSON line */ }
    }
    return true;
  };
  const lastAtSleep: (string | undefined)[] = [];
  try {
    await daemon.run(c, src, { maxPolls: 3, sleep: async () => {
      lastAtSleep.push(seen.at(-1));
      if (lastAtSleep.length === 2) src.recover("c1");
    } });
  } finally {
    (process.stderr as any).write = orig;
  }
  expect(lastAtSleep).toEqual(["poll_failed", "poll_failed"]);
  // The refresh did fail (twice) — it just never gets the last word
  // during a backoff.
  expect(seen.filter((e) => e === "auth_refresh_failed")).toHaveLength(2);
  expect(src.refreshCalls).toEqual(["refresh", "refresh"]);
});

/** Minimal source whose credential lives in a mutable holder, so the
 *  test can rotate it mid-sleep and see which value the retry presents. */
class RotatingTokenSource implements daemon.Source {
  current: string;
  presented: string[] = [];
  failNext = true;
  constructor(private holder: { token: string }) {
    this.current = holder.token;
  }
  refreshAuth(): void {
    this.current = this.holder.token;
  }
  async fetch(): Promise<daemon.Item[]> {
    this.presented.push(this.current);
    if (this.failNext) throw new daemon.SourceError("token expired", 401);
    return [];
  }
  isNew(): boolean { return false; }
  cursorOf(): string { return "0"; }
  toQueueItem(_channel: daemon.Channel, item: daemon.Item): daemon.Item { return item; }
}

test("a 401 retry uses the token rotated during the backoff", async () => {
  // Duet review (PR #15): the refresh ran before the backoff sleep, so
  // the retry presented a credential read up to 60s earlier — a token
  // that rotated mid-sleep was missed until the next 401. The refresh
  // now runs after the sleep, so the retry presents the newest token.
  const c = cfg({ max_failures: 5, poll_secs: 5, call_timeout_secs: 5, backoff_steps_secs: [10, 20],
    thread_sweep_per_poll: 0, channels: [{ id: "c1", name: "team-queue" }] });
  const holder = { token: "old-token" };
  const src = new RotatingTokenSource(holder);
  const result = await daemon.run(c, src, { maxPolls: 2, sleep: async () => {
    holder.token = "new-token"; // rotation lands during the backoff
    src.failNext = false;
  } });
  expect(result).toBe(0);
  expect(src.presented).toEqual(["old-token", "new-token"]);
});

test("a failed refresh carrying a bare token is redacted in the log", async () => {
  // Duet review (PR #15): a refresh error echoing client stderr can
  // carry a bare hsurr: surrogate or xoxb- token; neither may reach
  // the log.
  const c = cfg({ max_failures: 5, thread_sweep_per_poll: 0,
    channels: [{ id: "c1", name: "team-queue" }] });
  const src = new FakeSource();
  src.fail("c1", 401, "expired");
  src.refreshError = new daemon.SourceError(
    "gateway stderr: surrogate hsurr:AbCdEfGh0123456789abcdefg "
    + "and xoxb-123456789012-1234567890123-AbCdEfGh", 401);
  const { result, logs } = await withLogs(() =>
    daemon.run(c, src, { sleep: async () => {} }));
  expect(result).toBe(1);
  expect(JSON.stringify(logs)).not.toContain("hsurr:AbCdEfGh0123456789abcdefg");
  expect(JSON.stringify(logs)).not.toContain("xoxb-123456789012-1234567890123-AbCdEfGh");
  const failedRefresh = logs.filter((l) => l.event === "auth_refresh_failed");
  expect(failedRefresh).toHaveLength(2);
  expect(failedRefresh.every((l) => String(l.error).includes("<redacted>"))).toBe(true);
});

test("a refreshAuth that returns a rejecting promise is logged and the ladder continues", async () => {
  // Duet review (PR #15): the sync throw is covered; a rejecting promise
  // takes the same path through refreshSourceAuth (TS awaits it). No
  // behavior change — this is coverage for the path the fleet adapter
  // would take in TS.
  const c = cfg({ max_failures: 5, poll_secs: 5, call_timeout_secs: 5, backoff_steps_secs: [10, 20],
    thread_sweep_per_poll: 0, channels: [{ id: "c1", name: "team-queue" }] });
  const src = new FakeSource();
  src.fail("c1", 401, "expired");
  src.refreshAuth = async () => {
    src.refreshCalls.push("refresh");
    throw new daemon.SourceError("refresh exploded", 401);
  };
  const sleeps: number[] = [];
  const { result, logs } = await withLogs(() => daemon.run(c, src, { maxPolls: 2, sleep: async (ms) => {
    sleeps.push(ms);
    src.recover("c1"); // the retry's fresh auth attempt succeeds
  } }));
  expect(result).toBe(0);
  expect(sleeps).toEqual([15000]);
  expect(src.calls).toHaveLength(2);
  expect(src.refreshCalls).toEqual(["refresh"]);
  const failedRefresh = logs.filter((l) => l.event === "auth_refresh_failed");
  expect(failedRefresh).toHaveLength(1);
  expect(failedRefresh[0].error).toBe("refresh exploded");
});

test("redactAuthValue masks bare surrogates and Slack tokens", () => {
  // Duet review (PR #15): a bare token with no label must not reach the
  // log. Mirrors the Python unit test; the labeled cases stay covered
  // by "401 log fields and redaction".
  expect(daemon.redactAuthValue(null)).toBe(undefined);
  expect(daemon.redactAuthValue("Bearer xoxb-123456789012-1234567890123-AbCdEfGh")).toBe("Bearer <redacted>");
  expect(daemon.redactAuthValue('Bearer realm="api", error="invalid_token"')).toBe('Bearer realm="api", error="invalid_token"');
  expect(daemon.redactAuthValue('{"token": "sk-live-0123456789abcdef"}')).toBe('{"token": "<redacted>"}');
  expect(daemon.redactAuthValue("surrogate hsurr:AbCdEfGh0123456789abcdefg expired")).toBe("surrogate <redacted> expired");
  expect(daemon.redactAuthValue("token xoxb-123456789012-1234567890123-AbCdEfGh failed")).toBe("token <redacted> failed");
  expect(daemon.redactAuthValue("token xoxp-123456789012-1234567890123-AbCdEfGh failed")).toBe("token <redacted> failed");
  expect(daemon.redactAuthValue("token xoxe-123456789012-1234567890123-AbCdEfGh failed")).toBe("token <redacted> failed");
  expect(daemon.redactAuthValue("app xapp-1-A09B1C2D3E4F5G6H7I8J9K0L failed")).toBe("app <redacted> failed");
  expect(daemon.redactAuthValue("x".repeat(600))!.length).toBe(500);
});

test("a second instance is refused; a stale pidfile is replaced", async () => {
  const c = cfg();
  const release = daemon.takeDaemonLock(c);
  try {
    await expect(daemon.run(c, new FakeSource(), { maxPolls: 1, sleep: noSleep })).rejects.toBeInstanceOf(daemon.LockError);
  } finally {
    release();
  }
  expect(existsSync(join(sd(c), "daemon.pid"))).toBe(false);
  writeFileSync(join(sd(c), "daemon.pid"), "2147483646"); // dead pid
  expect(await run1(c, new FakeSource())).toBe(0);
  expect(existsSync(join(sd(c), "daemon.pid"))).toBe(false);
});

test("stop file ends the loop cleanly", async () => {
  const c = cfg();
  const { result, logs } = await withLogs(() =>
    daemon.run(c, new FakeSource(), { sleep: async () => { writeFileSync(join(root, "stop"), ""); } }));
  expect(result).toBe(0);
  expect(logs.at(-1)!.event).toBe("stop");
});

test("channel-warning.json written at the threshold and removed on recovery", async () => {
  const c = cfg({ max_failures: 3 });
  const src = new FakeSource();
  src.push("c1", "a");
  src.push("c2", "b");
  src.fail("c2", 500);
  const warn = join(sd(c), "channel-warning.json");
  const seen: boolean[] = [];
  const { result, logs } = await withLogs(() => daemon.run(c, src, { maxPolls: 5, sleep: async () => {
    seen.push(existsSync(warn));
    if (seen.length === 4) src.recover("c2");
  } }));
  expect(result).toBe(0);
  // after polls 1,2: absent; poll 3 hits the threshold; stays through 4; recovered after 5
  expect(seen).toEqual([false, false, true, true]);
  expect(existsSync(warn)).toBe(false);
  expect(logs.some((l) => l.event === "channel_warning" && l.channel === "other")).toBe(true);
  expect(logs.some((l) => l.event === "channel_recovered")).toBe(true);
  expect(existsSync(join(sd(c), "error.json"))).toBe(false);
  expect(existsSync(join(sd(c), "last-seen.json"))).toBe(true); // heartbeat kept while c1 healthy
});

test("channel-warning content names the failing channel", async () => {
  const c = cfg({ max_failures: 2 });
  const src = new FakeSource();
  src.push("c1", "a");
  src.fail("c2", 500);
  await withLogs(() => daemon.run(c, src, { maxPolls: 2, sleep: noSleep }));
  const w = readJson(join(sd(c), "channel-warning.json"));
  expect(w.kind).toBe("channel_failing");
  expect(w.channels).toEqual(["other"]);
});

test("appends wait for queue.lock and go through it", async () => {
  const c = cfg();
  mkdirSync(sd(c), { recursive: true });
  const holder = spawn("flock", [join(sd(c), "queue.lock"), "sleep", "1"]);
  await Bun.sleep(200); // let flock take the lock
  const t0 = Date.now();
  const child = spawn("bun", ["-e", `
    import { parseConfig, appendQueue } from ${JSON.stringify(join(TEMPLATES, "daemon.ts"))};
    const c = parseConfig(${JSON.stringify({
      name: "t", state_dir_name: "s", stop_file_name: "stop", poll_secs: 60, poll_jitter_secs: 0,
      backoff_steps_secs: [60], slow_call_secs: 10, call_timeout_secs: 30, max_failures: 3,
      channels: [{ id: "c1", name: "n" }], adapter: "x", state_root: root, queue_lock_wait_secs: 10,
    })});
    appendQueue(c, ['{"a":1}']);
  `]);
  const exited = new Promise<number | null>((r) => child.on("exit", r));
  await Bun.sleep(300);
  expect(queue(c)).toEqual([]); // still blocked by the held lock
  expect(await exited).toBe(0);
  expect(Date.now() - t0).toBeGreaterThan(600);
  expect(queue(c)).toEqual([{ a: 1 }]);
  holder.kill();
});

test("append reopens the queue by path after a rename", () => {
  const c = cfg();
  daemon.appendQueue(c, ['{"n":1}']);
  const q = join(sd(c), "queue.jsonl");
  renameSync(q, q + ".archive"); // what the rotator does under the lock
  daemon.appendQueue(c, ['{"n":2}']);
  expect(queue(c)).toEqual([{ n: 2 }]);
  expect(existsSync(join(sd(c), "queue.lock"))).toBe(true);
});

test("append lock timeout counts as a failure and does not advance the cursor", async () => {
  const c = cfg({ queue_lock_wait_secs: 1, max_failures: 1, channels: [{ id: "c1", name: "team-queue" }] });
  const src = new FakeSource();
  src.push("c1", "a");
  await run1(c, src);
  src.push("c1", "b");
  const holder = spawn("flock", [join(sd(c), "queue.lock"), "sleep", "3"]);
  await Bun.sleep(200);
  const { result } = await withLogs(() => daemon.run(c, src, { sleep: noSleep }));
  holder.kill();
  expect(result).toBe(1); // the only channel failed every cycle
  expect(readJson(join(sd(c), "last-seen.json")).channels).toEqual({ c1: "1" });
});

test("slow cycle is logged", async () => {
  const c = cfg();
  let t = 0;
  // Ticks: startedAt, cycle start, lastGoodPoll, cycle end.
  const ticks = [0, 0, 12000, 12000];
  const { logs } = await withLogs(() => daemon.run(c, new FakeSource(), {
    maxPolls: 1, sleep: noSleep, now: () => ticks[Math.min(t++, ticks.length - 1)] }));
  expect(logs.some((l) => l.event === "poll_slow" && l.level === "warn")).toBe(true);
});

test("logs are JSON lines and never carry message text", async () => {
  const c = cfg();
  const src = new FakeSource();
  src.push("c1", "secret text");
  const { logs } = await withLogs(async () => { await daemon.run(c, src, { maxPolls: 2, sleep: noSleep }); });
  for (const l of logs) {
    expect(["info", "warn", "error"]).toContain(l.level);
    expect(typeof l.event).toBe("string");
    expect(Number.isNaN(Date.parse(l.ts))).toBe(false);
    expect(l.ts.endsWith("Z")).toBe(true);
  }
  expect(new Set(logs.map((l) => l.event))).toContainEqual("start");
  expect(JSON.stringify(logs)).not.toContain("secret text");
});

test("old plain-map last-seen format is honoured", async () => {
  const c = cfg();
  mkdirSync(sd(c), { recursive: true });
  writeFileSync(join(sd(c), "last-seen.json"), JSON.stringify({ c1: "1", c2: "0" }));
  const src = new FakeSource();
  src.push("c1", "a");
  src.push("c1", "b");
  await run1(c, src);
  expect(queue(c).map((q) => q.text)).toEqual(["b"]);
});

test("dry run writes nothing", async () => {
  const c = cfg();
  const src = new FakeSource();
  src.push("c1", "a");
  await run1(c, src);
  src.push("c1", "b");
  const before = readFileSync(join(sd(c), "last-seen.json"), "utf8");
  await daemon.run(c, src, { dryRun: true });
  expect(queue(c)).toEqual([]);
  expect(readFileSync(join(sd(c), "last-seen.json"), "utf8")).toBe(before);
});

test("config validation fails fast", () => {
  const bad: Array<Record<string, unknown>> = [
    { poll_secs: 0 }, { call_timeout_secs: 90 }, { backoff_steps_secs: [] }, { max_failures: 0 },
    { channels: [] }, { adapter: "" }, { state_dir_name: "a/b" },
    { channels: [{ id: "x", name: "a" }, { id: "x", name: "b" }] },
  ];
  for (const over of bad) expect(() => cfg(over)).toThrow(daemon.ConfigError);
});

test("adapter loading: relative path, missing export, missing module", async () => {
  expect(await daemon.loadSource(cfg())).toBeDefined();
  writeFileSync(join(root, "bad.ts"), "export const x = 1;\n");
  await expect(daemon.loadSource(cfg({ adapter: join(root, "bad.ts") }))).rejects.toBeInstanceOf(daemon.ConfigError);
  await expect(daemon.loadSource(cfg({ adapter: "./nope.ts" }))).rejects.toBeInstanceOf(daemon.ConfigError);
});

test("example config parses and example adapter loads", async () => {
  const c = daemon.loadConfig(join(TEMPLATES, "poller.config.example.ts.json"));
  const src = await daemon.loadSource(c);
  expect(typeof src.fetch).toBe("function");
});

test("CLI: missing config exits 2 with a JSON error", () => {
  const r = spawnSync("bun", [join(TEMPLATES, "daemon.ts"), "--config", join(root, "nope.json")], { encoding: "utf8" });
  expect(r.status).toBe(2);
  expect(JSON.parse(r.stderr.trim().split("\n").at(-1)!).event).toBe("config_error");
});

// --- thread-reply sweep ---

// Adapter without thread support: hides the inherited fetchThread.
class NoThreadSource extends FakeSource {
  override fetchThread = undefined as unknown as FakeSource["fetchThread"];
}
const threadsState = (c: daemon.Config) => {
  const p = join(sd(c), "threads.json");
  return existsSync(p) ? readJson(p).channels : null;
};
const oneChannel = () => cfg({ channels: [{ id: "c1", name: "team-queue" }] });

test("thread reply queued with thread_ts, no duplicates on re-poll", async () => {
  const c = oneChannel();
  const src = new FakeSource();
  src.push("c1", "seed");
  await run1(c, src); // baseline
  const parent = src.push("c1", "task");
  await run1(c, src); // parent queued + registered
  expect(queue(c).map((q) => q.text)).toEqual(["task"]);
  src.pushReply(parent.id as string, "follow-up");
  src.pushReply(parent.id as string, "second reply", "bob");
  await run1(c, src);
  const lines = queue(c);
  expect(lines.map((q) => q.text)).toEqual(["task", "follow-up", "second reply"]);
  expect(lines[1].thread_ts).toBe(parent.id);
  expect(lines[2].thread_ts).toBe(parent.id);
  expect(threadsState(c).c1[parent.id as string].last_reply).toBe("4");
  await run1(c, src); // no duplicates on re-poll
  expect(queue(c)).toHaveLength(3);
});

test("thread baseline queues nothing", async () => {
  const c = oneChannel();
  const src = new FakeSource();
  const parent = src.push("c1", "task");
  src.pushReply(parent.id as string, "already here");
  await run1(c, src); // baseline: both are history
  expect(queue(c)).toEqual([]);
  src.pushReply(parent.id as string, "new reply");
  await run1(c, src);
  expect(queue(c).map((q) => q.text)).toEqual(["new reply"]);
});

test("thread bot replies filtered", async () => {
  const c = oneChannel();
  const src = new FakeSource();
  src.push("c1", "seed");
  await run1(c, src);
  const parent = src.push("c1", "task");
  await run1(c, src);
  src.pushReply(parent.id as string, "from bot", "bot");
  src.pushReply(parent.id as string, "from alice");
  await run1(c, src);
  expect(queue(c).map((q) => q.text)).toEqual(["task", "from alice"]);
});

test("thread parent gaining its first reply late", async () => {
  // The registration rule: a parent with no replies when first seen must
  // still be tracked, or its first reply (after it passes the cursor)
  // is missed forever.
  const c = oneChannel();
  const src = new FakeSource();
  src.push("c1", "seed");
  await run1(c, src);
  const parent = src.push("c1", "task");
  await run1(c, src); // queued, no replies yet
  src.push("c1", "other"); // parent passes out of the fetch window
  await run1(c, src);
  src.pushReply(parent.id as string, "late first reply");
  await run1(c, src);
  expect(queue(c).map((q) => q.text)).toEqual(["task", "other", "late first reply"]);
});

test("adapter without thread support behaves as before", async () => {
  const c = oneChannel();
  const src = new NoThreadSource();
  src.push("c1", "seed");
  await run1(c, src);
  const parent = src.push("c1", "task");
  await run1(c, src);
  src.pushReply(parent.id as string, "never seen");
  await run1(c, src);
  expect(queue(c).map((q) => q.text)).toEqual(["task"]);
  expect(threadsState(c)).toBeNull(); // no threads.json, no extra calls
  expect(src.threadCalls).toEqual([]);
});

test("thread fetch failure skipped, cycle succeeds", async () => {
  const c = oneChannel();
  const src = new FakeSource();
  src.push("c1", "seed");
  await run1(c, src);
  const parent = src.push("c1", "task");
  await run1(c, src);
  src.pushReply(parent.id as string, "reply");
  src.failThread(parent.id as string, 500);
  expect(await run1(c, src)).toBe(0); // skipped, cycle still ok
  expect(queue(c).map((q) => q.text)).toEqual(["task"]);
  expect(existsSync(join(sd(c), "error.json"))).toBe(false);
  expect(typeof readJson(join(sd(c), "last-seen.json")).polled_at).toBe("string");
  src.recoverThread(parent.id as string);
  await run1(c, src);
  expect(queue(c).map((q) => q.text)).toEqual(["task", "reply"]);
});

test("thread fetch 401 retries, then exits with an auth marker", async () => {
  const c = oneChannel();
  const src = new FakeSource();
  src.push("c1", "seed");
  await run1(c, src);
  const parent = src.push("c1", "task");
  await run1(c, src);
  src.pushReply(parent.id as string, "reply");
  src.failThread(parent.id as string, 401, "token expired");
  const before = src.threadCalls.length;
  expect(await daemon.run(c, src, { sleep: noSleep })).toBe(1);
  expect(readJson(join(sd(c), "error.json")).kind).toBe("auth");
  // The failing parent is fetched once per retry cycle (3 times); the
  // healthy parent is also swept once on the first cycle before the 401.
  expect(src.threadCalls.slice(before).filter(([id]) => id === parent.id)).toHaveLength(3);
});

test("thread config validation fails fast", () => {
  const bad: Array<Record<string, unknown>> = [
    { thread_sweep_per_poll: -1 }, { thread_sweep_per_poll: 1.5 },
    { thread_retention_days: 0 }, { thread_retention_days: Number.NaN },
    { thread_retention_days: Number.POSITIVE_INFINITY },
    { max_tracked_threads: 0 },
  ];
  for (const over of bad) expect(() => cfg(over)).toThrow(daemon.ConfigError);
});

test("thread pruning by retention", async () => {
  const c = oneChannel();
  mkdirSync(sd(c), { recursive: true });
  const old = new Date(Date.now() - 30 * 86400 * 1000).toISOString();
  const now = new Date().toISOString();
  writeFileSync(join(sd(c), "threads.json"), JSON.stringify({ channels: { c1: {
    "1": { last_reply: "1", last_checked: old, last_activity: old },
    "2": { last_reply: "2", last_checked: now, last_activity: now },
  } } }));
  await run1(c, new FakeSource());
  expect(Object.keys(threadsState(c).c1)).toEqual(["2"]);
});

test("thread sweep budget round-robin", async () => {
  const c = cfg({ channels: [{ id: "c1", name: "team-queue" }], thread_sweep_per_poll: 1 });
  const src = new FakeSource();
  src.push("c1", "seed");
  await run1(c, src);
  const a = src.push("c1", "a");
  const b = src.push("c1", "b");
  await run1(c, src); // both queued; one thread swept
  await run1(c, src); // the other swept
  src.pushReply(a.id as string, "reply a");
  src.pushReply(b.id as string, "reply b");
  // Budget 1: at most one reply per poll, and both arrive within a few
  // polls. The exact order depends on millisecond timestamp ties between
  // back-to-back test polls (production polls are seconds apart, so ties
  // don't occur there), so the test asserts the budget and eventual
  // delivery, not which reply lands first.
  const before = queue(c).length;
  for (let polls = 0; polls < 8 && queue(c).length < before + 2; polls++) {
    const n = queue(c).length;
    await run1(c, src);
    expect(queue(c).length - n).toBeLessThanOrEqual(1); // budget respected
  }
  expect(queue(c).map((q) => q.text).sort()).toEqual(["a", "b", "reply a", "reply b"]);
});

class ParentLeakingSource extends FakeSource {
  // Hostile adapter: fetchThread returns the parent itself (violating the
  // contract). The daemon must skip it, not queue the parent again.
  override async fetchThread(channel: daemon.Channel, parentCursor: string, since: string): Promise<daemon.Item[]> {
    const parent = (this.items[channel.id] ?? []).find((i) => String(i.id) === parentCursor)!;
    return [parent, ...(await super.fetchThread(channel, parentCursor, since))];
  }
}

test("thread parent returned by fetch is skipped", async () => {
  const c = cfg({ channels: [{ id: "c1", name: "team-queue" }] });
  const src = new ParentLeakingSource();
  src.push("c1", "seed");
  await run1(c, src);
  const parent = src.push("c1", "task");
  await run1(c, src); // parent queued + registered
  src.pushReply(parent.id as string, "follow-up");
  await run1(c, src);
  // The parent itself must not be re-queued; only the reply lands.
  expect(queue(c).map((q) => q.text)).toEqual(["task", "follow-up"]);
});

test("thread corrupt state starts empty, never re-queues", async () => {
  const c = cfg({ channels: [{ id: "c1", name: "team-queue" }] });
  const src = new FakeSource();
  src.push("c1", "seed");
  await run1(c, src);
  const parent = src.push("c1", "task");
  await run1(c, src);
  src.pushReply(parent.id as string, "follow-up");
  await run1(c, src); // reply queued
  expect(queue(c).map((q) => q.text)).toEqual(["task", "follow-up"]);
  // Corrupt the thread state on disk, then poll again: the daemon must
  // keep polling and must not re-queue the history it forgot.
  writeFileSync(join(sd(c), "threads.json"), "{not json");
  src.push("c1", "later");
  await run1(c, src);
  expect(queue(c).map((q) => q.text)).toEqual(["task", "follow-up", "later"]);
});

class ParentLeakingSourceTS extends FakeSource {
  // Hostile adapter: fetchThread returns the parent itself (violating the
  // contract). The daemon must skip it, not queue the parent again.
  override async fetchThread(channel: daemon.Channel, parentCursor: string, since: string): Promise<daemon.Item[]> {
    const parent = (this.items[channel.id] ?? []).find((i) => String(i.id) === parentCursor)!;
    return [parent, ...(await super.fetchThread(channel, parentCursor, since))];
  }
}

test("thread baseline excludes parent leaked by fetch", async () => {
  // Review B1: the baseline must exclude the parent first, or history
  // re-queues as new work.
  const c = oneChannel();
  const src = new ParentLeakingSourceTS();
  const parent = src.push("c1", "task");
  src.pushReply(parent.id as string, "already here");
  await run1(c, src); // baseline: both are history
  expect(queue(c)).toEqual([]);
  src.pushReply(parent.id as string, "new reply");
  await run1(c, src);
  expect(queue(c).map((q) => q.text)).toEqual(["new reply"]);
});

test("thread failing thread does not wedge sweep", async () => {
  // Review S1: a permanently failing thread must rotate to the back of
  // the round-robin instead of consuming the budget every poll.
  const c = cfg({ channels: [{ id: "c1", name: "team-queue" }], thread_sweep_per_poll: 1 });
  const src = new FakeSource();
  src.push("c1", "seed");
  await run1(c, src);
  const a = src.push("c1", "a");
  const b = src.push("c1", "b");
  await run1(c, src); // both queued; one swept
  await run1(c, src); // the other swept
  // Fail whichever of a/b was checked least recently (the one the sweep
  // would fetch first) and put the reply on the other.
  const state = threadsState(c).c1;
  const failing = state[a.id as string].last_checked < state[b.id as string].last_checked ? a : b;
  const healthy = failing === a ? b : a;
  src.failThread(failing.id as string, 500);
  src.pushReply(healthy.id as string, "reply healthy");
  for (let i = 0; i < 6; i++) {
    await run1(c, src);
    if (queue(c).some((q) => q.text === "reply healthy")) break;
  }
  expect(queue(c).some((q) => q.text === "reply healthy")).toBe(true);
});

test("thread removed channel does not wedge sweep", async () => {
  // Review S2: entries for a channel that left the config must not
  // consume the budget, and prune must drop them at once.
  const c = cfg({ channels: [{ id: "c1", name: "team-queue" }, { id: "c2", name: "other" }], thread_sweep_per_poll: 1 });
  const src = new FakeSource();
  src.push("c1", "seed1");
  src.push("c2", "seed2");
  await run1(c, src); // baseline both
  src.push("c1", "a");
  const b = src.push("c2", "b");
  await run1(c, src); // both queued + registered
  // b registers live (last_reply is set at registration), so a reply
  // pushed before its first sweep fetch queues instead of baselining away.
  for (let i = 0; i < 6; i++) {
    if (threadsState(c).c2?.[b.id as string]?.last_reply != null) break;
    await run1(c, src);
  }
  expect(threadsState(c).c2[b.id as string].last_reply).not.toBeNull();
  const c2 = cfg({ channels: [{ id: "c2", name: "other" }], thread_sweep_per_poll: 1 });
  src.pushReply(b.id as string, "reply b");
  for (let i = 0; i < 6; i++) {
    await run1(c2, src);
    if (queue(c2).some((q) => q.text === "reply b")) break;
  }
  expect(queue(c2).some((q) => q.text === "reply b")).toBe(true);
  expect(threadsState(c2)).not.toHaveProperty("c1");
});

test("thread sweep skipped on all-channels-failed cycle", async () => {
  // Review S3: a failed cycle saves no thread state, so replies queued
  // by the sweep during it would re-queue on the next poll.
  const c = oneChannel();
  const src = new FakeSource();
  src.push("c1", "seed");
  await run1(c, src);
  const parent = src.push("c1", "task");
  await run1(c, src); // task queued + registered
  src.pushReply(parent.id as string, "reply");
  src.fail("c1", 500);
  await run1(c, src); // channel fails; sweep must not run
  await run1(c, src); // still failing; still nothing
  expect(queue(c).map((q) => q.text)).toEqual(["task"]);
  src.recover("c1");
  await run1(c, src); // reply queued once
  await run1(c, src); // no duplicate
  expect(queue(c).map((q) => q.text)).toEqual(["task", "reply"]);
});

class PoisonIsNewSourceTS extends FakeSource {
  // Adapter whose isNew throws on one reply: the sweep must skip that
  // thread with a warn, not fail the poll (review S4).
  override isNew(item: daemon.Item, since: string | undefined): boolean {
    if (item.text === "bad") throw new Error("poison reply");
    return super.isNew(item, since);
  }
}

test("thread poison reply skips thread not poll", async () => {
  const c = oneChannel();
  const src = new PoisonIsNewSourceTS();
  src.push("c1", "seed");
  await run1(c, src);
  const parent = src.push("c1", "task");
  await run1(c, src);
  src.pushReply(parent.id as string, "bad");
  src.pushReply(parent.id as string, "good");
  src.push("c1", "later");
  await run1(c, src); // poll must succeed
  await run1(c, src); // no duplicates either
  expect(queue(c).map((q) => q.text)).toEqual(["task", "later"]);
});

test("dry run skips thread sweep", async () => {
  // Review N2: a dry run writes no thread state and makes no thread calls.
  const c = oneChannel();
  const src = new FakeSource();
  src.push("c1", "seed");
  await run1(c, src);
  const parent = src.push("c1", "task");
  await run1(c, src);
  src.pushReply(parent.id as string, "reply");
  const callsBefore = src.threadCalls.length;
  const threadsBefore = readFileSync(join(sd(c), "threads.json"), "utf8");
  await daemon.run(c, src, { dryRun: true });
  expect(src.threadCalls.length).toBe(callsBefore);
  expect(readFileSync(join(sd(c), "threads.json"), "utf8")).toBe(threadsBefore);
  expect(queue(c).map((q) => q.text)).toEqual(["task"]);
});

// --- Duet review round (PR #13, Dec 7) ---

test("thread upgrade seed tracks pre-upgrade parents", async () => {
  // Duet #2 (blocker): sweep off, post parent, upgrade with sweep on
  // (threads.json missing), push a reply, 20 polls: the reply must queue.
  const off = cfg({ channels: [{ id: "c1", name: "team-queue" }], thread_sweep_per_poll: 0 });
  const on = oneChannel();
  const src = new FakeSource();
  src.push("c1", "seed");
  await run1(off, src); // baseline, sweep off
  const parent = src.push("c1", "pre-upgrade task");
  await run1(off, src); // queued, no threads.json
  expect(existsSync(join(sd(on), "threads.json"))).toBe(false);
  await run1(on, src); // upgrade: seed runs
  expect(existsSync(join(sd(on), "threads.json"))).toBe(true);
  src.pushReply(parent.id as string, "upgrade-era reply");
  for (let i = 0; i < 20; i++) await run1(on, src);
  expect(queue(on).map((q) => q.text)).toContain("upgrade-era reply");
});

test("thread live parent queues reply waiting a poll", async () => {
  // Duet #3: 4 parents in one poll (budget 3); the oldest waits a poll,
  // and a reply landing before its first sweep must still queue.
  const c = cfg({ channels: [{ id: "c1", name: "team-queue" }], thread_sweep_per_poll: 3 });
  const src = new FakeSource();
  src.push("c1", "seed");
  await run1(c, src);
  const parents = [0, 1, 2, 3].map((i) => src.push("c1", `task ${i}`));
  await run1(c, src);
  src.pushReply(parents[0].id as string, "reply to oldest");
  for (let i = 0; i < 3; i++) await run1(c, src);
  expect(queue(c).map((q) => q.text)).toContain("reply to oldest");
});

test("thread fetch receives since", async () => {
  // Duet #4: fetchThread takes since (= last_reply); the daemon passes
  // the parent cursor for a live parent and the advanced cursor after.
  const c = oneChannel();
  const src = new FakeSource();
  src.push("c1", "seed");
  await run1(c, src);
  const parent = src.push("c1", "task");
  await run1(c, src); // registered live
  expect(src.threadCalls).toContainEqual([String(parent.id), String(parent.id)]);
  const first = src.pushReply(parent.id as string, "first");
  await run1(c, src);
  expect(queue(c).map((q) => q.text)).toEqual(["task", "first"]);
  await run1(c, src); // nothing new, no duplicate
  expect(queue(c)).toHaveLength(2);
  // The next sweep asks from the new last_reply, not from the beginning.
  expect(src.threadCalls).toContainEqual([String(parent.id), String(first.id)]);
});

test("thread pruning warns with counts", async () => {
  // Duet #5: a prune must be visible, with counts, not silent.
  const c = oneChannel();
  mkdirSync(sd(c), { recursive: true });
  const old = new Date(Date.now() - 30 * 86400 * 1000).toISOString();
  const now = new Date().toISOString();
  writeFileSync(join(sd(c), "threads.json"), JSON.stringify({ channels: { c1: {
    "1": { last_reply: "1", last_checked: old, last_activity: old },
    "2": { last_reply: "2", last_checked: now, last_activity: now },
  } } }));
  const { logs } = await withLogs(() => run1(c, new FakeSource()));
  expect(Object.keys(threadsState(c).c1)).toEqual(["2"]);
  const pruned = logs.filter((l) => l.event === "threads_pruned");
  expect(pruned).toHaveLength(1);
  expect(pruned[0].retention).toBe(1);
  expect(pruned[0].remaining).toBe(1);
});

test("thread 401 exit saves threads, no duplicate", async () => {
  // Duet #6: threads.json is saved before the 401 exit, so a reply
  // appended in that poll is not re-queued after the restart. Now the
  // exit comes after 3 consecutive 401s, not the first one: the reply
  // queues on the first (retrying) cycle and stays queued once.
  const c = cfg({ channels: [{ id: "c1", name: "team-queue" }], thread_sweep_per_poll: 3 });
  const src = new FakeSource();
  src.push("c1", "seed");
  await run1(c, src);
  const a = src.push("c1", "task A");
  const b = src.push("c1", "task B");
  await run1(c, src); // both queued + tracked
  const reply = src.pushReply(a.id as string, "reply A");
  src.failThread(b.id as string, 401, "token expired");
  // Order the sweep so A is fetched before B raises: stamp A least-recently-checked.
  const p = join(sd(c), "threads.json");
  const state = readJson(p);
  state.channels.c1[a.id as string].last_checked = "2026-01-01T00:00:00+00:00";
  writeFileSync(p, JSON.stringify(state));
  expect(await daemon.run(c, src, { sleep: noSleep })).toBe(1);
  expect(readJson(join(sd(c), "error.json")).kind).toBe("auth");
  expect(queue(c).map((q) => q.text)).toEqual(["task A", "task B", "reply A"]);
  expect(threadsState(c).c1[a.id as string].last_reply).toBe(reply.id);
  src.recoverThread(b.id as string);
  await run1(c, src);
  expect(queue(c).map((q) => q.text)).toEqual(["task A", "task B", "reply A"]);
});

test("thread fetch 404 drops parent", async () => {
  // Nice-to-have (b): a deleted parent is dropped on not-found instead of
  // warning on every rotation until retention prunes it.
  const c = oneChannel();
  const src = new FakeSource();
  src.push("c1", "seed");
  await run1(c, src);
  const parent = src.push("c1", "task");
  await run1(c, src);
  src.pushReply(parent.id as string, "reply");
  src.failThread(parent.id as string, 404, "thread_not_found");
  const { logs } = await withLogs(() => run1(c, src)); // poll succeeds; parent dropped
  expect(queue(c).map((q) => q.text)).toEqual(["task"]);
  expect(threadsState(c).c1 ?? {}).not.toHaveProperty(parent.id as string);
  expect(existsSync(join(sd(c), "error.json"))).toBe(false);
  expect(logs.some((l) => l.event === "thread_parent_gone")).toBe(true);
  expect(logs.some((l) => l.event === "thread_failed")).toBe(false);
  await run1(c, src); // no warn loop, nothing re-queued
  expect(queue(c).map((q) => q.text)).toEqual(["task"]);
});

test("thread broadcast echo queued once", async () => {
  // Duet #1: a thread_broadcast echo shows in history and in the thread;
  // it must queue exactly once (via the sweep), never as a top-level item
  // and never as its own parent.
  const c = oneChannel();
  const src = new FakeSource();
  src.push("c1", "seed");
  await run1(c, src);
  const parent = src.push("c1", "task");
  await run1(c, src); // task queued + registered
  const echo = src.pushBroadcast("c1", parent.id as string, "broadcast reply");
  await run1(c, src);
  expect(queue(c).map((q) => q.text)).toEqual(["task", "broadcast reply"]);
  expect(src.threadCalls.some(([p]) => p === echo.id)).toBe(false);
  expect(threadsState(c).c1[echo.id as string]).toBeUndefined();
  await run1(c, src); // no duplicate
  expect(queue(c).map((q) => q.text)).toEqual(["task", "broadcast reply"]);
});

test("thread stray reply not queued", async () => {
  // Duet #1: fetchThread keeps only true thread replies (thread_ts is
  // the parent); a reply belonging to another thread never queues.
  const c = oneChannel();
  const src = new FakeSource();
  src.push("c1", "seed");
  await run1(c, src);
  const parent = src.push("c1", "task");
  await run1(c, src);
  src.pushReply(parent.id as string, "stray", "alice", "999");
  src.pushReply(parent.id as string, "genuine");
  await run1(c, src);
  expect(queue(c).map((q) => q.text)).toEqual(["task", "genuine"]);
});

test("thread seed on corrupt state re-registers", async () => {
  // Duet #2, corrupt variant: unreadable threads.json seeds anew, so a
  // reply landing after the corrupt poll still queues.
  const c = oneChannel();
  const src = new FakeSource();
  src.push("c1", "seed");
  await run1(c, src);
  const parent = src.push("c1", "task");
  await run1(c, src); // task queued + tracked
  writeFileSync(join(sd(c), "threads.json"), "{not json");
  await run1(c, src); // corrupt state seeds anew
  src.pushReply(parent.id as string, "after corruption");
  await run1(c, src);
  expect(queue(c).map((q) => q.text)).toEqual(["task", "after corruption"]);
});

test("thread seed failure does not create state", async () => {
  // Duet #2, hostile input: a failed seed must not create threads.json,
  // or the next start would never re-seed.
  const c = oneChannel();
  const src = new FakeSource();
  src.push("c1", "seed");
  src.fail("c1", 500);
  const { logs } = await withLogs(() => run1(c, src)); // seed fails, poll fails, no exit
  expect(existsSync(join(sd(c), "threads.json"))).toBe(false);
  expect(existsSync(join(sd(c), "error.json"))).toBe(false);
  expect(logs.some((l) => l.event === "thread_seed_failed")).toBe(true);
  src.recover("c1");
  src.push("c1", "task");
  await run1(c, src); // next start re-seeds
  expect(existsSync(join(sd(c), "threads.json"))).toBe(true);
});

test("thread seed 401 retries, then exits", async () => {
  // Duet #2, auth: a 401 during the seed retries under the same budget as
  // a cycle 401 — and still before any cycle runs, so no poll_ok is logged.
  const c = oneChannel();
  const src = new FakeSource();
  src.push("c1", "seed");
  src.fail("c1", 401, "token expired");
  const sleeps: number[] = [];
  const { result, logs } = await withLogs(() =>
    daemon.run(c, src, { sleep: async (ms) => { sleeps.push(ms); } }));
  expect(result).toBe(1);
  expect(readJson(join(sd(c), "error.json")).kind).toBe("auth");
  expect(src.calls).toHaveLength(3); // 3 seed attempts
  expect(sleeps).toEqual([60000, 60000]);
  const failed = logs.filter((l) => l.event === "poll_failed");
  expect(failed.map((l) => l.attempt)).toEqual([1, 2, 3]);
  expect(failed.every((l) => l.phase === "seed")).toBe(true);
  expect(logs.some((l) => l.event === "poll_ok")).toBe(false);
});

test("thread seed 401 retries, then succeeds", async () => {
  // A gateway flap at startup: the seed 401s once, the retry's fresh auth
  // attempt succeeds, the daemon starts normally.
  const c = oneChannel();
  const src = new FakeSource();
  src.push("c1", "seed");
  src.fail("c1", 401, "token expired");
  const sleeps: number[] = [];
  const { result } = await withLogs(() => daemon.run(c, src, { maxPolls: 1, sleep: async (ms) => {
    sleeps.push(ms);
    src.recover("c1");
  } }));
  expect(result).toBe(0);
  expect(sleeps).toEqual([60000]);
  // Failed seed + retry seed + the baseline cycle's fetch.
  expect(src.calls).toHaveLength(3);
  expect(existsSync(join(sd(c), "threads.json"))).toBe(true);
  expect(existsSync(join(sd(c), "error.json"))).toBe(false);
});

test("thread seed 401 refreshes the credential", async () => {
  // The seed 401 retries under the same budget — and the retry is a
  // fresh-auth attempt too: refresh runs after the seed 401, once.
  const c = oneChannel();
  const src = new FakeSource();
  src.push("c1", "seed");
  src.fail("c1", 401, "token expired");
  const sleeps: number[] = [];
  const { result } = await withLogs(() => daemon.run(c, src, { maxPolls: 1, sleep: async (ms) => {
    sleeps.push(ms);
    src.recover("c1");
  } }));
  expect(result).toBe(0);
  expect(sleeps).toEqual([60000]);
  expect(src.refreshCalls).toEqual(["refresh"]);
  expect(existsSync(join(sd(c), "threads.json"))).toBe(true);
});
