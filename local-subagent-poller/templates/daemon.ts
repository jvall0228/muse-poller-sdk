#!/usr/bin/env bun
// Tier 1 poller daemon (bun/TypeScript) - a runnable module, not a snippet.
//
// Use this for a REST-polling source with per-channel cursors (a chat-style
// API). For a Python/CLI source use templates/daemon.py. Copy this file,
// poller.config.example.ts.json and an adapter into the new poller's
// directory, edit the config, write (or adapt) the adapter, run:
//
//   bun daemon.ts --config poller.config.json      # or POLLER_CONFIG=...
//   bun daemon.ts --config poller.config.json --dry-run   # one cycle, writes nothing
//
// Everything source-specific lives in the adapter; everything operational
// (timing, backoff, state files, locks, logs) lives here. The baseline,
// per-channel cursor, no-overlap and slow-cycle rules are load-bearing.
//
// Config (JSON; all times in seconds):
//   name                 display name used in the start log
//   state_dir_name       state dir name under <state_root>/
//   stop_file_name       stop file name under <state_root>/
//   poll_secs            poll interval (10 fast API, 60 slow/quiet API)
//   poll_jitter_secs     jitter on the sleep
//   backoff_steps_secs   e.g. [10, 30, 60, 300]; capped, reset on success;
//                        the first failure sleeps backoff_steps_secs[0]
//   slow_call_secs       slow-cycle log threshold
//   call_timeout_secs    timeout for one source call; must be <= poll_secs.
//                        The adapter enforces it (it receives the config).
//   max_failures         consecutive failed cycles before giving up
//                        (error.json, exit non-zero). A 401 exits at once.
//                        One channel failing this many cycles in a row while
//                        others succeed writes channel-warning.json but does
//                        not exit.
//   channels             [{"id": ..., "name": ...}, ...] - at least one
//   adapter              path (./relative to the config file, or absolute) or
//                        module specifier; must export makeSource(config)
//   adapter_options      optional object, free-form, read by the adapter
//   state_root           optional, default ~/hooks/state (env
//                        POLLER_STATE_ROOT overrides the default)
//   queue_lock_wait_secs optional, default 30: how long an append waits for
//                        queue.lock before the cycle counts as failed
//   thread_sweep_per_poll optional, default 3: max thread reads per poll
//                        cycle across all channels (0 disables the sweep).
//                        A thread read is one source call, bounded by
//                        call_timeout_secs, so the worst case a cycle grows
//                        is thread_sweep_per_poll * call_timeout_secs -
//                        size the budget so the typical cycle stays under
//                        poll_secs.
//   thread_retention_days optional, default 7: a tracked thread with no new
//                        replies for this long is forgotten (pruned); a prune
//                        logs a warn with counts, so a too-short retention is
//                        visible instead of discovered from a missed reply.
//   max_tracked_threads optional, default 100: cap on tracked parents
//                        across all channels; the oldest-quiet threads go
//                        first.
//
// Notes:
// - Per-channel errors are caught inside pollOnce so one bad channel does
//   not stall the others - but they are COUNTED, not swallowed. If every
//   channel fails in one cycle (e.g. a 401 on every read) that cycle counts
//   as a failure: the heartbeat is not written, and after max_failures such
//   cycles in a row the daemon writes error.json and exits non-zero. A 401
//   (credential-wide) exits immediately; an auth error on every channel in
//   one cycle does too. A channel failing max_failures cycles in a row while
//   others succeed gets channel-warning.json and the daemon keeps running.
//   This is deliberately NOT error.json: error.json means the daemon gave up
//   and must be restarted.
// - Adapters throw SourceError(message, status). isAuthError reads
//   `status`, never the message text. Rate-limit retry lives in the adapter.
// - First sight of a channel baselines its high-water mark and queues
//   nothing. An empty first poll stays unbaselined for that channel.
// - Logs are JSON lines on stderr and carry channel and item id only -
//   never a username or message text. Queue lines hold the content.
// - Queue appends hold an exclusive flock on <state_dir>/queue.lock and open
//   queue.jsonl by path for each batch. Bun has no flock, so each batch is
//   appended by flock(1) (util-linux), which interoperates with a bash
//   rotator: `flock queue.lock sh -c 'cat >> "$1"' _ queue.jsonl`.
//
// Credentials: read the source token from the environment or a secrets store
// inside the adapter - never hard-code it, never commit it, keep it out of
// logs and queue lines. An expired or revoked credential is a 401
// SourceError; the daemon exits non-zero rather than retrying forever.
//
// Starting the daemon: a supervised service (systemd, launchd) is fine in
// normal environments. Only where network credentials are scoped to an
// agent's tool call (for example an egress-proxy credential that rotates per
// call) must the daemon be started from agent context (a tool call, a cron,
// or a hook), because a service cannot hold a current credential there. A
// long-running daemon keeps working on the credential it started with; in
// such environments, recovery after the host is replaced needs an
// agent-context mechanism.

import { spawnSync } from "node:child_process";
import {
  closeSync, existsSync, fsyncSync, mkdirSync, openSync, readFileSync,
  renameSync, unlinkSync, writeFileSync,
} from "node:fs";
import { homedir } from "node:os";
import { dirname, isAbsolute, join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

export type Item = Record<string, unknown>;
export type Channel = { id: string; name: string };

export class SourceError extends Error {
  status?: number;
  constructor(message: string, status?: number) {
    super(message);
    this.name = "SourceError";
    this.status = status;
  }
}

export class ConfigError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "ConfigError";
  }
}

export class LockError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "LockError";
  }
}

export type Config = {
  name: string;
  stateDirName: string;
  stopFileName: string;
  pollSecs: number;
  pollJitterSecs: number;
  backoffStepsSecs: number[];
  slowCallSecs: number;
  callTimeoutSecs: number;
  maxFailures: number;
  channels: Channel[];
  adapter: string;
  adapterOptions: Record<string, unknown>;
  stateRoot: string;
  queueLockWaitSecs: number;
  threadSweepPerPoll: number;
  threadRetentionDays: number;
  maxTrackedThreads: number;
  baseDir: string;
};

/** The source adapter. Items are opaque to the daemon. */
export interface Source {
  /** Recent items, newest first. `since` is the channel cursor, or undefined
   *  when there is none yet (return recent items unfiltered - the daemon
   *  baselines from them and queues none). Throw SourceError on failure. */
  fetch(channel: Channel, since: string | undefined): Promise<Item[]>;
  /** Which items count as queue items. Filter the bot's own items and any
   *  system items, and filter by `since` (the thread sweep relies on it:
   *  `fetchThread` returns every reply newer than `since`, so a reply
   *  already queued must not count as new). */
  isNew(item: Item, since: string | undefined): boolean;
  /** The cursor value that marks this item as seen. */
  cursorOf(item: Item): string;
  /** The JSONL line per item. Include every field the worker's decision
   *  rules need (who it is for, channel, author, timestamp). */
  toQueueItem(channel: Channel, item: Item): Item;
  /** All replies to one parent newer than `since`, newest first, parent
   *  excluded (the adapter strips it - e.g. Slack conversations.replies
   *  returns the parent too; drop the message whose cursor is the parent
   *  cursor). `since` is always a cursor: the parent's `last_reply` — the
   *  parent cursor itself for a live parent (registered from a live
   *  fetch) or a parent not yet baselined. The adapter
   *  pages internally (e.g. `oldest=since`) until it has every reply
   *  newer than `since`: one page stops delivering once a thread passes
   *  a page, and the daemon advances `last_reply` past everything
   *  returned, so a partial page would lose replies. Newest-first order
   *  and `since` filtering are load-bearing: the baseline takes
   *  replies[0] as the newest cursor, and the sweep re-queues history
   *  if `since` is ignored. Keep only true thread replies (whose
   *  thread cursor is the parent) - a `thread_broadcast` echo must never
   *  be registered as its own parent, and its replies must not queue
   *  twice. Optional: the daemon only calls this when the adapter defines
   *  it. Throw SourceError on failure (auth as status 401, a deleted
   *  parent as status 404 - the daemon drops it); the daemon skips a
   *  failed thread and treats a 401 as a credential-wide failure, so it
   *  exits. */
  fetchThread?(channel: Channel, parentCursor: string, since: string): Promise<Item[]>;
}

// --------------------------------------------------------------------------
// Config

function num(o: Record<string, unknown>, key: string, min = 0, allowEqual = false): number {
  const v = o[key];
  if (typeof v !== "number" || !Number.isFinite(v)) throw new ConfigError(`config: ${key} must be a number`);
  if (v < min || (v === min && !allowEqual)) {
    throw new ConfigError(`config: ${key} must be ${allowEqual ? ">=" : ">"} ${min}`);
  }
  return v;
}

function plainName(o: Record<string, unknown>, key: string): string {
  const v = o[key];
  if (typeof v !== "string" || !v || v.includes("/") || v === "." || v === "..") {
    throw new ConfigError(`config: ${key} must be a non-empty name without slashes`);
  }
  return v;
}

function intNum(o: Record<string, unknown>, key: string, min: number): number {
  const v = o[key];
  if (typeof v !== "number" || !Number.isInteger(v)) throw new ConfigError(`config: ${key} must be an integer`);
  if (v < min) throw new ConfigError(`config: ${key} must be >= ${min}`);
  return v;
}

export function parseConfig(raw: unknown, baseDir = "."): Config {
  if (typeof raw !== "object" || raw === null || Array.isArray(raw)) {
    throw new ConfigError("config: top level must be a JSON object");
  }
  const o = raw as Record<string, unknown>;
  if (typeof o.name !== "string" || !o.name) throw new ConfigError("config: name must be a non-empty string");
  const pollSecs = num(o, "poll_secs");
  const pollJitterSecs = num(o, "poll_jitter_secs", 0, true);
  const slowCallSecs = num(o, "slow_call_secs");
  const callTimeoutSecs = num(o, "call_timeout_secs");
  if (callTimeoutSecs > pollSecs) {
    throw new ConfigError("config: call_timeout_secs must be <= poll_secs (a call must not overlap the next cycle)");
  }
  const steps = o.backoff_steps_secs;
  if (!Array.isArray(steps) || steps.length === 0 || steps.some((s) => typeof s !== "number" || !(s > 0))) {
    throw new ConfigError("config: backoff_steps_secs must be a non-empty list of positive numbers");
  }
  const maxFailures = o.max_failures;
  if (typeof maxFailures !== "number" || !Number.isInteger(maxFailures) || maxFailures < 1) {
    throw new ConfigError("config: max_failures must be an integer >= 1");
  }
  const chans = o.channels;
  if (!Array.isArray(chans) || chans.length === 0) {
    throw new ConfigError("config: channels must be a non-empty list of {id, name}");
  }
  const channels: Channel[] = chans.map((c: unknown) => {
    const ch = c as Record<string, unknown> | null;
    if (!ch || typeof ch.id !== "string" || !ch.id || typeof ch.name !== "string" || !ch.name) {
      throw new ConfigError("config: each channel needs a non-empty string id and name");
    }
    return { id: ch.id, name: ch.name };
  });
  if (new Set(channels.map((c) => c.id)).size !== channels.length) {
    throw new ConfigError("config: channel ids must be unique");
  }
  if (typeof o.adapter !== "string" || !o.adapter) throw new ConfigError("config: adapter must be a module path string");
  const options = o.adapter_options ?? {};
  if (typeof options !== "object" || options === null || Array.isArray(options)) {
    throw new ConfigError("config: adapter_options must be an object");
  }
  if (o.state_root !== undefined && (typeof o.state_root !== "string" || !o.state_root)) {
    throw new ConfigError("config: state_root must be a non-empty string");
  }
  let root = (o.state_root as string | undefined) ?? process.env.POLLER_STATE_ROOT ?? "~/hooks/state";
  if (root === "~" || root.startsWith("~/")) root = join(homedir(), root.slice(1));
  return {
    name: o.name,
    stateDirName: plainName(o, "state_dir_name"),
    stopFileName: plainName(o, "stop_file_name"),
    pollSecs,
    pollJitterSecs,
    backoffStepsSecs: steps as number[],
    slowCallSecs,
    callTimeoutSecs,
    maxFailures,
    channels,
    adapter: o.adapter,
    adapterOptions: options as Record<string, unknown>,
    stateRoot: root,
    queueLockWaitSecs: "queue_lock_wait_secs" in o ? num(o, "queue_lock_wait_secs") : 30,
    threadSweepPerPoll: "thread_sweep_per_poll" in o ? intNum(o, "thread_sweep_per_poll", 0) : 3,
    threadRetentionDays: "thread_retention_days" in o ? num(o, "thread_retention_days", 0) : 7,
    maxTrackedThreads: "max_tracked_threads" in o ? intNum(o, "max_tracked_threads", 1) : 100,
    baseDir,
  };
}

export function loadConfig(path: string): Config {
  let text: string;
  try {
    text = readFileSync(path, "utf8");
  } catch {
    throw new ConfigError(`config: file not found: ${path}`);
  }
  let raw: unknown;
  try {
    raw = JSON.parse(text);
  } catch (e) {
    throw new ConfigError(`config: invalid JSON in ${path}: ${(e as Error).message}`);
  }
  return parseConfig(raw, dirname(resolve(path)));
}

export async function loadSource(config: Config): Promise<Source> {
  const spec = config.adapter;
  const target = spec.startsWith(".") || isAbsolute(spec)
    ? pathToFileURL(resolve(config.baseDir, spec)).href
    : spec;
  let mod: { makeSource?: unknown };
  try {
    mod = await import(target);
  } catch (e) {
    throw new ConfigError(`config: cannot import adapter ${JSON.stringify(spec)}: ${(e as Error).message}`);
  }
  if (typeof mod.makeSource !== "function") {
    throw new ConfigError(`config: adapter ${JSON.stringify(spec)} does not export makeSource(config)`);
  }
  return await (mod.makeSource as (c: Config) => Source | Promise<Source>)(config);
}

// --------------------------------------------------------------------------
// Paths, logging, state files, locks

const stateDir = (c: Config) => join(c.stateRoot, c.stateDirName);
const stopFile = (c: Config) => join(c.stateRoot, c.stopFileName);

export type LogLevel = "info" | "warn" | "error";
export function log(level: LogLevel, event: string, fields: Record<string, unknown> = {}): void {
  process.stderr.write(JSON.stringify({ ts: new Date().toISOString(), level, event, ...fields }) + "\n");
}

function atomicWriteJson(path: string, obj: unknown): void {
  // Temp file in the same directory, fsync, then rename - so a crash or kill
  // mid-write never leaves a truncated state file.
  const tmp = `${path}.tmp.${process.pid}`;
  writeFileSync(tmp, JSON.stringify(obj, null, 2));
  const fd = openSync(tmp, "r+");
  fsyncSync(fd);
  closeSync(fd);
  renameSync(tmp, path);
}

type LastSeen = Record<string, string>; // channelId -> newest item cursor

function loadLastSeen(c: Config): LastSeen {
  try {
    const path = join(stateDir(c), "last-seen.json");
    if (existsSync(path)) {
      const parsed = JSON.parse(readFileSync(path, "utf8"));
      // Current format: {channels: {...}, polled_at}. Accept the old plain
      // map too, so applying this over an existing state file does not
      // re-baseline.
      if (parsed && typeof parsed === "object" && parsed.channels && typeof parsed.channels === "object") {
        return parsed.channels as LastSeen;
      }
      if (parsed && typeof parsed === "object") {
        const { polled_at: _ignored, ...rest } = parsed as Record<string, unknown>;
        return rest as LastSeen;
      }
    }
  } catch {
    // unreadable state: start unbaselined
  }
  return {};
}

function saveLastSeen(c: Config, ls: LastSeen): void {
  // Heartbeat: written on EVERY successful cycle, not only when items were
  // queued. The worker's liveness check reads `polled_at`. Never call this
  // after an all-channels-failed cycle: that would keep polled_at fresh
  // while the daemon is effectively dead.
  mkdirSync(stateDir(c), { recursive: true });
  atomicWriteJson(join(stateDir(c), "last-seen.json"), { channels: ls, polled_at: new Date().toISOString() });
}

function writeError(c: Config, kind: string, detail: unknown): void {
  // Error marker the worker's liveness check reads. Written when the daemon
  // gives up before it exits non-zero. Removed on the next start.
  mkdirSync(stateDir(c), { recursive: true });
  atomicWriteJson(join(stateDir(c), "error.json"), {
    kind,
    detail: String(detail instanceof Error ? detail.message : detail).slice(0, 500),
    at: new Date().toISOString(),
  });
}

/** Single-instance lock: exclusive-create pidfile with a liveness check.
 *  Returns a release function. Throws LockError if another live instance
 *  holds it. */
export function takeDaemonLock(c: Config): () => void {
  const pidFile = join(stateDir(c), "daemon.pid");
  mkdirSync(stateDir(c), { recursive: true });
  const writePid = () => {
    const fd = openSync(pidFile, "wx");
    writeFileSync(fd, String(process.pid));
    closeSync(fd);
  };
  try {
    writePid();
  } catch (e) {
    if ((e as NodeJS.ErrnoException).code !== "EEXIST") throw e;
    let stale = true;
    try {
      const pid = parseInt(readFileSync(pidFile, "utf8").trim(), 10);
      if (Number.isFinite(pid)) {
        try {
          process.kill(pid, 0);
          stale = false; // pid is alive
        } catch {
          stale = true; // pid is dead
        }
      }
    } catch {
      stale = true;
    }
    if (!stale) throw new LockError("daemon pidfile held - another instance is running");
    // Stale pidfile from a crashed daemon: remove and retry once.
    try { unlinkSync(pidFile); } catch { /* already gone */ }
    writePid();
  }
  return () => { try { unlinkSync(pidFile); } catch { /* already gone */ } };
}

/** Append one batch of JSON lines to queue.jsonl under queue.lock.
 *  Opened by path per batch (via flock(1)) so a rotator's rename is picked
 *  up; synced before the lock is released. */
export function appendQueue(c: Config, lines: string[]): void {
  mkdirSync(stateDir(c), { recursive: true });
  const script = 'cat >> "$1" && { sync -d "$1" 2>/dev/null || sync; }';
  const r = spawnSync(
    "flock",
    ["-w", String(c.queueLockWaitSecs), join(stateDir(c), "queue.lock"), "sh", "-c", script, "_",
      join(stateDir(c), "queue.jsonl")],
    { input: lines.map((l) => l + "\n").join(""), encoding: "utf8" },
  );
  if (r.error) throw new Error(`queue append failed: ${r.error.message}`);
  if (r.status !== 0) {
    throw new Error(`queue append failed (flock exit ${r.status}): ${String(r.stderr).trim().slice(0, 200)}`);
  }
}

// Credential-wide failure: a 401 means the credential itself is expired or
// revoked, whichever channel hit it. Decide on the status, never on
// substrings of the message (ids, timestamps and URLs contain "401").
function isCredentialError(e: unknown): boolean {
  return (e as { status?: unknown } | null)?.status === 401;
}

// A deleted thread parent: the adapter maps its source's not-found signal
// to status 404 (Slack `thread_not_found`, the gateway's `thread_not_found`
// tool error). The daemon drops the parent instead of warning about it on
// every rotation until retention prunes it.
function isNotFoundError(e: unknown): boolean {
  return (e as { status?: unknown } | null)?.status === 404;
}

export function isAuthError(e: unknown): boolean {
  // Add 403 only where the source documents it as an auth failure; many APIs
  // use 403 for rate limits or for missing access to one channel, which must
  // not take the daemon down.
  return isCredentialError(e);
}

const errMsg = (e: unknown) => (e instanceof Error ? e.message : String(e));
const errStatus = (e: unknown) => (e as { status?: unknown } | null)?.status ?? null;

// --------------------------------------------------------------------------
// Thread-reply sweep

// threads.json: {"channels": {channelId: {parentCursor:
//   {"last_reply": cursor | null, "last_checked": ISO, "last_activity": ISO}}}}
// last_reply null means registered but not yet baselined: the first sweep
// fetch records the newest reply cursor and queues nothing.
export type ThreadEntry = { last_reply: string | null; last_checked: string; last_activity: string };
export type Threads = Record<string, Record<string, ThreadEntry>>;
const THREADS_FILE = "threads.json";

function threadCapable(source: Source): boolean {
  return typeof source.fetchThread === "function";
}

function isoToEpoch(s: unknown): number {
  const t = Date.parse(String(s));
  return Number.isFinite(t) ? t : 0; // unparseable: treat as ancient, so pruning drops it
}

function loadThreads(c: Config): { threads: Threads; needsSeed: boolean } {
  try {
    const path = join(stateDir(c), THREADS_FILE);
    if (!existsSync(path)) return { threads: {}, needsSeed: true };
    const parsed = JSON.parse(readFileSync(path, "utf8"));
    if (!parsed || typeof parsed !== "object") {
      log("warn", "threads_state_unreadable",
        { detail: "thread state has the wrong shape; starting empty" });
      return { threads: {}, needsSeed: true };
    }
    const chans = (parsed as Record<string, unknown>).channels;
    if (!chans || typeof chans !== "object") {
      log("warn", "threads_state_unreadable",
        { detail: "thread state has the wrong shape; starting empty" });
      return { threads: {}, needsSeed: true };
    }
    const out: Threads = {};
    for (const [chId, parents] of Object.entries(chans as Record<string, unknown>)) {
      if (!parents || typeof parents !== "object") continue;
      const entries: Record<string, ThreadEntry> = {};
      for (const [parent, e] of Object.entries(parents as Record<string, unknown>)) {
        if (e && typeof e === "object" && "last_reply" in (e as Record<string, unknown>)) {
          const en = e as Record<string, unknown>;
          entries[parent] = {
            last_reply: (en.last_reply as string | null) ?? null,
            last_checked: String(en.last_checked ?? ""),
            last_activity: String(en.last_activity ?? ""),
          };
        }
      }
      if (Object.keys(entries).length > 0) out[chId] = entries;
    }
    return { threads: out, needsSeed: false };
  } catch {
    // Corrupt state is logged, not silently re-baselined: starting empty
    // forgets the tracked threads (their later replies are missed until the
    // parent is seen in a channel fetch again), it never re-queues. The
    // seed (run separately) re-registers the recent parents, so the loss
    // is bounded to threads older than the seed's fetch window.
    log("warn", "threads_state_unreadable",
      { detail: "starting with empty thread state; tracked threads are forgotten" });
    return { threads: {}, needsSeed: true };
  }
}

function saveThreads(c: Config, threads: Threads): void {
  mkdirSync(stateDir(c), { recursive: true });
  atomicWriteJson(join(stateDir(c), THREADS_FILE), { channels: threads });
}

function saveThreadsBestEffort(c: Config, threads: Threads): void {
  // The exit paths call this before giving up: thread state holds replies
  // already appended to the queue, and losing it re-queues them. A failed
  // save must not mask the exit, so it warns instead of throwing.
  try {
    saveThreads(c, threads);
  } catch (e) {
    log("warn", "thread_save_failed", { error: errMsg(e).slice(0, 500) });
  }
}

async function seedThreads(c: Config, source: Source, threads: Threads): Promise<number> {
  // One-time upgrade seed, run when `threads.json` was missing or
  // unreadable. Fetches each channel's recent history (`since` undefined)
  // and registers those parents in baseline mode (`last_reply` null):
  // their existing replies are history, not new work - the parent itself
  // is already past the channel cursor, so the worker would never see them
  // otherwise. Returns parents registered. Best-effort per channel: a
  // non-auth failure warns and moves on (the poll loop still runs); a 401
  // propagates so run() exits cleanly instead of polling on a dead
  // credential.
  let seeded = 0;
  for (const ch of c.channels) {
    let items: Item[];
    try {
      items = await source.fetch(ch, undefined);
    } catch (e) {
      if (isCredentialError(e)) throw e;
      log("warn", "thread_seed_failed", { channel: ch.name, error: errMsg(e).slice(0, 500), status: errStatus(e) });
      continue;
    }
    if (!Array.isArray(items)) {
      log("warn", "thread_seed_failed", { channel: ch.name, error: "unexpected non-array response" });
      continue;
    }
    const before = Object.keys(threads[ch.id] ?? {}).length;
    registerParents(source, ch, items, threads, false);
    seeded += Object.keys(threads[ch.id] ?? {}).length - before;
  }
  log("info", "thread_seed", { seeded });
  return seeded;
}

function registerParents(source: Source, channel: Channel, items: Item[], threads: Threads, live: boolean): void {
  // Every fetched item becomes a tracked thread parent - a parent that has
  // no replies yet can gain its first one at any time, and the daemon never
  // sees it again once it passes the channel cursor, so "has replies now"
  // cannot be the registration test. Registration is idempotent, so a poll
  // that fails before the state is saved simply re-registers the same
  // parents next poll.
  //
  // `live` is true when the items came from a live fetch (`since` set):
  // the parent starts at its own cursor, so its first sweep queues every
  // reply - duplicates beat misses, and the worker reads the thread first
  // and skips work already handled. `live` is false for history (a
  // baseline poll, `since` undefined) and for the upgrade seed: the parent
  // baselines (`last_reply` null), so its first sweep records the newest
  // reply cursor and queues nothing.
  const now = new Date().toISOString();
  const chan = (threads[channel.id] ??= {});
  for (const item of items) {
    const parent = source.cursorOf(item);
    if (!(parent in chan)) {
      chan[parent] = { last_reply: live ? parent : null, last_checked: "", last_activity: now };
    }
  }
}

function pruneThreads(c: Config, threads: Threads): void {
  const now = Date.now();
  const retentionMs = c.threadRetentionDays * 86400 * 1000;
  const known = new Set(c.channels.map((ch) => ch.id));
  let prunedRetention = 0;
  let prunedCap = 0;
  let droppedChannels = 0;
  for (const chId of Object.keys(threads)) {
    if (!known.has(chId)) {
      // Channel left the config: its threads are dead, not merely quiet —
      // drop them now instead of waiting out retention.
      droppedChannels++;
      delete threads[chId];
      continue;
    }
    const parents = threads[chId];
    for (const parent of Object.keys(parents)) {
      if (now - isoToEpoch(parents[parent].last_activity) > retentionMs) {
        prunedRetention++;
        delete parents[parent];
      }
    }
    if (Object.keys(parents).length === 0) delete threads[chId];
  }
  const total = Object.values(threads).reduce((n, ps) => n + Object.keys(ps).length, 0);
  if (total > c.maxTrackedThreads) {
    const flat = Object.entries(threads).flatMap(([chId, ps]) =>
      Object.entries(ps).map(([parent, e]) => [e.last_activity, chId, parent] as [string, string, string]));
    flat.sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
    for (const [, chId, parent] of flat.slice(0, total - c.maxTrackedThreads)) {
      prunedCap++;
      delete threads[chId][parent];
      if (Object.keys(threads[chId]).length === 0) delete threads[chId];
    }
  }
  if (prunedRetention > 0 || prunedCap > 0 || droppedChannels > 0) {
    // A prune is silent data loss if nobody notices: a quiet thread that
    // gains a reply after this is never queued. Say so, with counts, so a
    // too-short retention (or a wrongly removed channel) is visible in the
    // logs instead of discovered from a missed reply.
    log("warn", "threads_pruned", { retention: prunedRetention, cap: prunedCap,
      removed_channels: droppedChannels,
      remaining: Object.values(threads).reduce((n, ps) => n + Object.keys(ps).length, 0) });
  }
}

async function sweepThreads(c: Config, source: Source, threads: Threads, dryRun: boolean):
    Promise<{ queued: number; credentialError: unknown }> {
  const budget = c.threadSweepPerPoll;
  if (budget <= 0 || !threadCapable(source)) return { queued: 0, credentialError: null };
  if (dryRun) {
    // A dry run writes no thread state: skip the sweep, say so once.
    log("info", "thread_sweep_skipped", { detail: "dry run writes no thread state" });
    return { queued: 0, credentialError: null };
  }
  const channels = new Map(c.channels.map((ch) => [ch.id, ch]));
  // Only configured channels are candidates: entries for a channel that
  // left the config never succeed, so slicing before this filter would
  // let them wedge the budget forever (they sort first and never move).
  const candidates = Object.entries(threads).flatMap(([chId, ps]) =>
    channels.has(chId)
      ? Object.entries(ps).map(([parent, e]) => [e.last_checked, chId, parent] as [string, string, string])
      : []);
  candidates.sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
  let queued = 0;
  const now = new Date().toISOString();
  for (const [, chId, parent] of candidates.slice(0, budget)) {
    const ch = channels.get(chId)!;
    const entry = threads[chId][parent];
    // `since` is the last reply already queued, or the parent cursor for
    // a parent not yet baselined: the adapter returns every reply newer
    // than it (paging internally), so a thread past one page still
    // delivers its newest reply.
    const since = entry.last_reply ?? parent;
    let replies: Item[];
    try {
      replies = await source.fetchThread!(ch, parent, since);
    } catch (e) {
      if (isCredentialError(e)) return { queued, credentialError: e };
      if (isNotFoundError(e)) {
        // The parent was deleted: drop it now instead of warning about
        // it on every rotation until retention prunes it.
        delete threads[chId][parent];
        if (Object.keys(threads[chId]).length === 0) delete threads[chId];
        log("info", "thread_parent_gone", { channel: ch.name, parent });
        continue;
      }
      // Stamp the check so a permanently failing thread rotates to the
      // back instead of wedging the budget forever.
      entry.last_checked = now;
      log("warn", "thread_failed", { channel: ch.name, parent, error: errMsg(e).slice(0, 500), status: errStatus(e) });
      continue;
    }
    if (!Array.isArray(replies)) {
      entry.last_checked = now;
      log("warn", "thread_failed", { channel: ch.name, parent, error: "unexpected non-array response" });
      continue;
    }
    entry.last_checked = now;
    try {
      const lastReply = entry.last_reply;
      if (lastReply === null) {
        // First fetch baselines - history or seeded parents only: live
        // parents start at their own cursor, so they never reach this
        // branch. Record the newest reply cursor, queue nothing. The
        // parent itself is excluded first: an adapter that returns it
        // (Slack's conversations.replies does) would otherwise baseline
        // to the parent's cursor and re-queue the thread's history as
        // new work.
        const nonParent = replies.filter((r) => source.cursorOf(r) !== parent);
        entry.last_reply = nonParent.length > 0 ? source.cursorOf(nonParent[0]) : parent;
        // Baseline counts as activity, so the thread is not pruned/evicted
        // in the same poll it was first observed.
        entry.last_activity = now;
        log("info", "thread_baseline", { channel: ch.name, parent, seen: replies.length });
        continue;
      }
      // Source returns newest-first; queue oldest-first.
      const fresh = replies.filter((r) => source.cursorOf(r) !== parent && source.isNew(r, lastReply)).reverse();
      if (fresh.length > 0) {
        appendQueue(c, fresh.map((i) => JSON.stringify(source.toQueueItem(ch, i))));
        queued += fresh.length;
        entry.last_reply = source.cursorOf(fresh[fresh.length - 1]);
        entry.last_activity = now;
        log("info", "thread_queued", { channel: ch.name, parent, count: fresh.length });
      }
    } catch (e) { // a poison reply or stuck queue must not kill the poll
      if (isCredentialError(e)) return { queued, credentialError: e };
      log("warn", "thread_failed", { channel: ch.name, parent, error: errMsg(e).slice(0, 500), status: errStatus(e) });
      continue;
    }
  }
  pruneThreads(c, threads);
  return { queued, credentialError: null };
}

// --------------------------------------------------------------------------
// Polling

// --------------------------------------------------------------------------
// Polling

type PollResult = {
  next: LastSeen;
  queued: number;
  failedChannels: number;
  failedIds: Set<string>;
  authError: unknown;
  credentialError: unknown;
};

async function pollOnce(c: Config, source: Source, lastSeen: LastSeen, dryRun: boolean,
    threads?: Threads): Promise<PollResult> {
  const next: LastSeen = { ...lastSeen };
  let queued = 0;
  let failedChannels = 0;
  const failedIds = new Set<string>();
  let authError: unknown = null;
  let credentialError: unknown = null;
  const sweepOn = threads !== undefined && c.threadSweepPerPoll > 0 && threadCapable(source);
  for (const ch of c.channels) {
    try {
      const after = lastSeen[ch.id];
      const items = await source.fetch(ch, after);
      // A non-array body is a failure for this channel, not an empty success.
      if (!Array.isArray(items)) {
        throw new SourceError("unexpected non-array response");
      }
      if (items.length === 0) {
        if (after === undefined) log("info", "baseline_empty", { channel: ch.name });
        continue;
      }
      const newest = source.cursorOf(items[0]);
      if (sweepOn && !dryRun) registerParents(source, ch, items, threads, after !== undefined);
      if (after === undefined) {
        // First sight of this channel: baseline only, queue nothing.
        if (!dryRun) next[ch.id] = newest;
        log("info", "baseline", { channel: ch.name, cursor: newest, seen: items.length, queued: 0 });
        continue;
      }
      // Source returns newest-first; queue oldest-first.
      const fresh = items.filter((i) => source.isNew(i, after)).reverse();
      if (fresh.length > 0) {
        if (dryRun) {
          log("info", "would_queue", { channel: ch.name, count: fresh.length });
        } else {
          appendQueue(c, fresh.map((i) => JSON.stringify(source.toQueueItem(ch, i))));
          queued += fresh.length;
          log("info", "queued", { channel: ch.name, count: fresh.length, cursor: newest });
        }
      }
      // Advance only after the batch append succeeded (a throw above leaves
      // the cursor where it was); also moves past trailing filtered items.
      if (!dryRun) next[ch.id] = newest;
    } catch (e) {
      // Counted, not swallowed: the caller treats an all-channels-failed
      // cycle as a cycle failure.
      failedChannels++;
      failedIds.add(ch.id);
      if (isAuthError(e)) authError = e;
      if (isCredentialError(e)) credentialError = e;
      log("warn", "channel_failed", { channel: ch.name, error: errMsg(e).slice(0, 500), status: errStatus(e) });
    }
  }
  if (sweepOn && failedChannels < c.channels.length) {
    // Skip the sweep on an all-channels-failed cycle: the cycle saves no
    // state, so replies queued here would re-queue on the next poll.
    // (Python aborts poll_once on the first channel failure, so it never
    // reaches the sweep on such a cycle either.)
    const swept = await sweepThreads(c, source, threads!, dryRun);
    queued += swept.queued;
    if (swept.credentialError) credentialError = swept.credentialError;
  }
  return { next, queued, failedChannels, failedIds, authError, credentialError };
}

export type RunOptions = {
  maxPolls?: number;
  dryRun?: boolean;
  sleep?: (ms: number) => Promise<void>;
  now?: () => number;
  random?: () => number;
};

/** The daemon loop. Resolves with the process exit code (0 = clean stop or
 *  max polls reached, 1 = gave up or auth error). Throws LockError if
 *  another instance holds the pidfile. */
export async function run(c: Config, source: Source, opts: RunOptions = {}): Promise<number> {
  const sleep = opts.sleep ?? ((ms: number) => new Promise<void>((r) => setTimeout(r, ms)));
  const now = opts.now ?? Date.now;
  const random = opts.random ?? Math.random;
  mkdirSync(stateDir(c), { recursive: true });
  if (opts.dryRun) {
    log("info", "dry_run", { detail: "one cycle, writing nothing" });
    const sweepOn = c.threadSweepPerPoll > 0 && threadCapable(source);
    await pollOnce(c, source, loadLastSeen(c), true, sweepOn ? loadThreads(c).threads : undefined);
    log("info", "dry_run_done");
    return 0;
  }
  const release = takeDaemonLock(c);
  try {
    const errorFile = join(stateDir(c), "error.json");
    const warnFile = join(stateDir(c), "channel-warning.json"); // a channel keeps failing; daemon still running
    if (existsSync(errorFile)) unlinkSync(errorFile); // a fresh start clears the old marker
    log("info", "start", { name: c.name, poll_secs: c.pollSecs, jitter_secs: c.pollJitterSecs,
      stop_file: c.stopFileName, channels: c.channels.map((ch) => ch.name) });
    let lastSeen = loadLastSeen(c);
    const sweepOn = c.threadSweepPerPoll > 0 && threadCapable(source);
    let threads: Threads = {};
    let needsSeed = false;
    if (sweepOn) ({ threads, needsSeed } = loadThreads(c));
    if (sweepOn && needsSeed) {
      // Upgrade seed: threads.json was missing or unreadable, so parents
      // posted before the sweep existed are invisible to the channel
      // cursor. A failed seed must not create the file (the next start
      // re-seeds), so save only if a parent registered.
      try {
        if (await seedThreads(c, source, threads) > 0) saveThreads(c, threads);
      } catch (e) {
        if (isCredentialError(e)) {
          writeError(c, "auth", e);
          log("error", "auth_error", { detail: "exiting - check the credential" });
          return 1;
        }
        log("warn", "thread_seed_failed", { error: errMsg(e).slice(0, 500), status: errStatus(e) });
      }
    }
    let failures = 0;
    let polls = 0;
    const channelFailures: Record<string, number> = {};
    while (true) {
      if (existsSync(stopFile(c))) {
        log("info", "stop", { detail: "stop file present" });
        return 0;
      }
      const start = now();
      let backoffSecs: number | null = null;
      const stepFor = (n: number) => c.backoffStepsSecs[Math.min(n - 1, c.backoffStepsSecs.length - 1)];
      try {
        const res = await pollOnce(c, source, lastSeen, false, sweepOn ? threads : undefined);
        // Exit at once only for a credential-wide failure (a 401 on any
        // channel) or when an auth error hit every channel in the cycle.
        if (res.credentialError || (res.authError && res.failedChannels === c.channels.length)) {
          // Exiting with replies already appended but thread state still
          // in memory: persist it first, or the restart re-queues them
          // (at-least-once delivery means a duplicate, not a loss - but a
          // clean exit need not pay it).
          if (sweepOn) saveThreadsBestEffort(c, threads);
          writeError(c, "auth", res.credentialError ?? res.authError);
          log("error", "auth_error", { detail: "exiting - check the credential" });
          return 1;
        }
        // Per-channel consecutive failures: a channel that keeps failing
        // while others succeed is flagged but does not stop the daemon.
        for (const ch of c.channels) {
          channelFailures[ch.id] = res.failedIds.has(ch.id) ? (channelFailures[ch.id] ?? 0) + 1 : 0;
          if (channelFailures[ch.id] === c.maxFailures && res.failedChannels < c.channels.length) {
            log("warn", "channel_warning", { channel: ch.name, failures: c.maxFailures,
              detail: "channel-warning.json written, daemon keeps running" });
          }
        }
        const failing = c.channels.filter((ch) => (channelFailures[ch.id] ?? 0) >= c.maxFailures).map((ch) => ch.name);
        if (failing.length > 0 && res.failedChannels < c.channels.length) {
          atomicWriteJson(warnFile, { kind: "channel_failing", channels: failing, at: new Date().toISOString() });
        } else if (failing.length === 0 && existsSync(warnFile)) {
          try { unlinkSync(warnFile); } catch { /* already gone */ }
          log("info", "channel_recovered", { detail: "channel-warning.json removed" });
        }
        if (res.failedChannels === c.channels.length) {
          // Every channel failed: the daemon is effectively dead, so this
          // counts as a cycle failure. No heartbeat.
          failures++;
          backoffSecs = stepFor(failures);
          log("warn", "poll_failed", { attempt: failures, max_failures: c.maxFailures, backoff_secs: backoffSecs,
            error: `all ${c.channels.length} channel(s) failed` });
          if (failures >= c.maxFailures) {
            if (sweepOn) saveThreadsBestEffort(c, threads);
            writeError(c, "consecutive_failures", "all channels failed");
            log("error", "give_up", { failures });
            return 1;
          }
        } else {
          lastSeen = res.next;
          // Heartbeat on every successful cycle, even a quiet one.
          saveLastSeen(c, lastSeen);
          if (sweepOn) saveThreads(c, threads);
          failures = 0;
          log("info", "poll_ok", { queued: res.queued, failed_channels: res.failedChannels,
            duration_ms: now() - start });
        }
      } catch (e) {
        failures++;
        backoffSecs = stepFor(failures);
        log("warn", "poll_failed", { attempt: failures, max_failures: c.maxFailures, backoff_secs: backoffSecs,
          error: errMsg(e).slice(0, 500), status: errStatus(e) });
        if (isAuthError(e)) {
          if (sweepOn) saveThreadsBestEffort(c, threads);
          writeError(c, "auth", e);
          log("error", "auth_error", { detail: "exiting - check the credential" });
          return 1;
        }
        if (failures >= c.maxFailures) {
          if (sweepOn) saveThreadsBestEffort(c, threads);
          writeError(c, "consecutive_failures", e);
          log("error", "give_up", { failures });
          return 1;
        }
      }
      const cycleMs = now() - start;
      if (cycleMs > c.slowCallSecs * 1000) {
        log("warn", "poll_slow", { duration_ms: cycleMs, threshold_secs: c.slowCallSecs });
      }
      polls++;
      if (opts.maxPolls !== undefined && polls >= opts.maxPolls) return 0;
      // Jittered sleep, stretched by backoff after failures. The first
      // failure sleeps backoff_steps[0] (not the last step).
      let sleepMs = (backoffSecs === null ? c.pollSecs : Math.max(c.pollSecs, backoffSecs)) * 1000;
      sleepMs += (random() * 2 - 1) * c.pollJitterSecs * 1000;
      await sleep(Math.max(1000, sleepMs));
    }
  } finally {
    release();
  }
}

export async function main(argv: string[] = process.argv.slice(2)): Promise<number> {
  let path = process.env.POLLER_CONFIG;
  const i = argv.indexOf("--config");
  if (i >= 0) path = argv[i + 1];
  let config: Config;
  let source: Source;
  try {
    if (!path) throw new ConfigError("config: pass --config PATH or set POLLER_CONFIG");
    config = loadConfig(path);
    source = await loadSource(config);
  } catch (e) {
    log("error", "config_error", { detail: errMsg(e) });
    return 2;
  }
  process.on("SIGINT", () => process.exit(0));
  process.on("SIGTERM", () => process.exit(0));
  try {
    return await run(config, source, { dryRun: argv.includes("--dry-run") });
  } catch (e) {
    log("error", e instanceof LockError ? "already_running" : "fatal", { detail: errMsg(e) });
    return 1;
  }
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  process.exit(await main());
}
