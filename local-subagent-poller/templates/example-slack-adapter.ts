// Example source adapter: Slack, via the Slack Web API.
//
// Config (`adapter_options`):
//   token_env  - name of the environment variable holding the bot token
//   token_file - path to a file holding the bot token (takes precedence over
//                token_env; re-read on refresh — the rotation path, since an
//                env var cannot change under a running process). Write it
//                atomically (temp file, then rename): a refresh that reads
//                an empty or partial file replaces the cached token and
//                costs a ladder rung.
//   self_id    - the bot's own user id (its lines are never queued)
//
// Token reuse: the token is read once at construction and reused for every
// call; it is re-read only in `refreshAuth`, which the daemon calls after a
// 401 before retrying — so the retry is a fresh-auth attempt, not a replay
// with the same dead token.
//
// Expected API: conversations.history / conversations.replies. History is
// newest first; thread replies come back oldest first and are reversed here,
// so the daemon always sees newest first.
//
// Select it with `"adapter": "./example-slack-adapter.ts"` in the poller config.
//
// Thread handling (the sweep contract - see `Source.fetchThread`):
// - `fetch` drops `thread_broadcast` echoes from history. A broadcast reply
//   is a thread reply that Slack echoes to the channel; if history returned
//   it, the daemon would queue it as a top-level item AND register it as its
//   own parent, and its replies would queue twice. The sweep delivers it
//   once, as a reply of its real parent - so `isNew` accepts
//   `thread_broadcast` (it is a genuine reply) and rejects every other
//   subtype. The two rules are a pair: drop the echo in `fetch`, accept it
//   in `isNew`. If `fetch` stopped dropping echoes, a broadcast would queue
//   twice (history + sweep).
// - `fetchThread(channel, parent, since)` returns every reply newer than
//   `since`, newest first, parent excluded. It pages with `oldest=since`
//   until the thread is exhausted: one page stops delivering once a thread
//   passes a page, and the daemon advances `last_reply` past everything
//   returned, so a partial page would lose replies. Only messages whose
//   `thread_ts` is the parent are kept - a resolver returning the wrong
//   thread must not leak its replies in here.
// - Errors are typed, never matched on message text by the daemon: Slack
//   auth failures (`invalid_auth`, `token_revoked`, `account_inactive`)
//   raise `SourceError(status=401)` so the daemon retries them as transient
//   (exiting only after 3 consecutive 401s); a deleted parent
//   (`thread_not_found`) or channel (`channel_not_found`) raises
//   `SourceError(status=404)` so the daemon drops the parent.
//   On a 401 the error also carries the `www-authenticate` header and the
//   response body, which the daemon logs (redacted) as the auth diagnostic.
import { readFileSync } from "node:fs";
import { SourceError } from "./daemon.ts";
import type { Channel, Config, Item, Source } from "./daemon.ts";

const API = "https://slack.com/api";
const PAGE = 200; // conversations.replies max per page

export function makeSource(config: Config): Source {
  const opts = config.adapterOptions;
  const tokenEnv = String(opts.token_env ?? "");
  const tokenFile = opts.token_file ? String(opts.token_file) : "";
  function readToken(): string {
    // The token from its source: the file when `token_file` is set, else
    // the env var. Empty when the source is absent (a missing file, an
    // unset var) — callers, not this helper, decide that an empty token
    // after a refresh is an error.
    if (tokenFile) {
      try {
        return readFileSync(tokenFile, "utf8").trim();
      } catch {
        return "";
      }
    }
    return process.env[tokenEnv] ?? "";
  }
  let token = readToken();
  const selfId = opts.self_id;
  const timeoutMs = config.callTimeoutSecs * 1000;

  async function api(method: string, params: Record<string, string>,
                     timeoutMsOverride?: number): Promise<Record<string, unknown>> {
    const url = `${API}/${method}?${new URLSearchParams(params)}`;
    let res: Response;
    try {
      res = await fetch(url, {
        headers: { Authorization: `Bearer ${token}` },
        signal: AbortSignal.timeout(timeoutMsOverride ?? timeoutMs),
      });
    } catch (e) {
      throw new SourceError(`slack request failed: ${(e as Error).message}`);
    }
    // Attach the HTTP status: the daemon decides auth on it, never on text.
    // On a 401 the daemon also logs the WWW-Authenticate header and the
    // response body (redacted there) — a flapping gateway's challenge is
    // the diagnostic that tells a transient 401 from a dead token.
    if (!res.ok) {
      const bodyText = await res.text();
      throw new SourceError(`slack HTTP ${res.status}`, res.status,
        res.headers.get("www-authenticate") ?? undefined, bodyText || undefined);
    }
    const body: unknown = await res.json();
    if (!body || typeof body !== "object") throw new SourceError("slack: unexpected non-object response");
    const b = body as Record<string, unknown>;
    if (b.ok !== true) {
      // Slack reports API errors as HTTP 200 with ok:false; translate the
      // error field to a typed status here, at the boundary, so the daemon
      // still decides on status alone.
      const err = String(b.error ?? "unknown_error");
      let status: number | undefined;
      if (err === "invalid_auth" || err === "token_revoked" || err === "account_inactive") status = 401;
      else if (err === "thread_not_found" || err === "channel_not_found") status = 404;
      else if (err === "ratelimited") status = 429;
      // On a 401, carry the raw JSON body: the daemon logs it (redacted)
      // as the auth diagnostic. No headers exist on this path — Slack
      // answers API errors as HTTP 200.
      throw new SourceError(`slack ${method}: ${err}`, status,
        undefined, status === 401 ? JSON.stringify(b) : undefined);
    }
    return b;
  }

  return {
    refreshAuth(): void {
      // Re-fetch the token so the daemon's 401 retry is a fresh-auth
      // attempt. Throws SourceError(401) when the refresh yields no token
      // (the daemon logs it as auth_refresh_failed and keeps counting the
      // original 401s). Never includes the token in the message.
      token = readToken();
      if (!token) throw new SourceError("slack token unavailable after refresh", 401);
    },
    async fetch(channel: Channel, since: string | undefined): Promise<Item[]> {
      const params: Record<string, string> = { channel: channel.id, limit: "25" };
      if (since) params.oldest = since;
      const body = await api("conversations.history", params);
      const messages = body.messages;
      if (!Array.isArray(messages)) throw new SourceError("slack: messages is not a list");
      // Thread_broadcast echoes are thread replies, not top-level items:
      // dropping them here keeps them out of the queue and out of the
      // parent registry. The sweep delivers them as replies.
      return (messages as Item[]).filter((m) => m.subtype !== "thread_broadcast");
    },
    // The thread sweep relies on this filtering by `since`: fetchThread
    // returns every reply newer than `since`, so a reply already queued
    // must not count as new. (The channel loop is unaffected — fetch
    // already filters by `since` there.)
    // Cursor comparison is lexicographic: correct for fixed-width cursors
    // like Slack ts; adapt it to your source's cursor ordering
    // (variable-length numeric ids do not order lexicographically).
    // A thread_broadcast IS a genuine reply (the sweep must deliver it);
    // any other subtype is a system message, never new work.
    isNew: (item, since) =>
      (since === undefined || String(item.ts ?? "0") > since) &&
      (item.subtype === undefined || item.subtype === "thread_broadcast") &&
      item.user !== selfId,
    cursorOf: (item) => String(item.ts ?? "0"),
    toQueueItem: (channel, item) => ({
      ts: item.ts,
      thread_ts: item.thread_ts,
      user: item.user,
      text: item.text ?? "",
      reply_count: item.reply_count ?? 0,
      channel: channel.id,
    }),
    async fetchThread(channel: Channel, parentCursor: string, since: string): Promise<Item[]> {
      // Slack returns thread replies oldest first; page with oldest=since
      // until exhausted, then reverse. The daemon advances last_reply past
      // everything returned, so returning one page would lose replies on a
      // thread past a page. The cursor guard stops a buggy next_cursor
      // from looping forever. One call timeout bounds the whole fetch:
      // each page gets the time left on that deadline, so a long thread
      // takes at most one timeout, not pages x timeout.
      const deadline = Date.now() + timeoutMs;
      const out: Item[] = [];
      let cursor: string | undefined;
      for (;;) {
        const remaining = deadline - Date.now();
        if (remaining <= 0) throw new SourceError("thread fetch deadline exceeded");
        const params: Record<string, string> = { channel: channel.id, ts: parentCursor,
          oldest: since, limit: String(PAGE) };
        if (cursor) params.cursor = cursor;
        const body = await api("conversations.replies", params, remaining);
        const messages = body.messages;
        if (!Array.isArray(messages)) throw new SourceError("slack: messages is not a list");
        out.push(...(messages as Item[]));
        const next = (body.response_metadata as Record<string, unknown> | undefined)?.next_cursor;
        if (typeof next !== "string" || !next || next === cursor) break;
        cursor = next;
      }
      // Drop the parent itself (replies includes it) and keep only true
      // thread replies; then newest first, as the daemon requires.
      return out.filter((m) => String(m.ts ?? "") !== parentCursor && m.thread_ts === parentCursor).reverse();
    },
  };
}
