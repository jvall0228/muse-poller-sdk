// In-memory source adapter for the daemon tests.
import { SourceError } from "../../local-subagent-poller/templates/daemon.ts";
import type { Channel, Config, Item, Source } from "../../local-subagent-poller/templates/daemon.ts";

export class FakeSource implements Source {
  items: Record<string, Item[]> = {}; // oldest first
  errors: Record<string, Error> = {}; // persistent until recovered
  errorSeqs: Record<string, Error[]> = {}; // one per fetch, in order
  calls: Array<[string, string | undefined]> = [];
  threads: Record<string, Item[]> = {}; // parent id -> replies, oldest first
  threadErrors: Record<string, Error> = {}; // persistent until recovered
  threadCalls: Array<[string, string]> = [];
  refreshCalls: string[] = [];
  refreshError: Error | null = null;
  refreshAuth: (() => void | Promise<void>) | undefined;
  private seq = 0;
  constructor(public selfId = "bot", withRefresh = true) {
    if (withRefresh) {
      // Re-fetch the credential (test seam): count the call, optionally fail.
      this.refreshAuth = () => {
        this.refreshCalls.push("refresh");
        if (this.refreshError) throw this.refreshError;
      };
    }
    // Without refreshAuth the daemon must behave exactly as before (retry
    // with the same credential): the property stays undefined.
  }

  push(channelId: string, text: string, author = "alice"): Item {
    const item: Item = { id: String(++this.seq), author_id: author, text };
    (this.items[channelId] ??= []).push(item);
    return item;
  }
  pushReply(parentId: string, text: string, author = "alice", threadTs?: string): Item {
    const reply: Item = { id: String(++this.seq), author_id: author, text,
      thread_ts: threadTs ?? parentId };
    (this.threads[parentId] ??= []).push(reply);
    return reply;
  }
  pushBroadcast(channelId: string, parentId: string, text: string, author = "alice"): Item {
    // A thread_broadcast echo: the same message in the channel's history
    // AND in the parent's thread (Slack echoes a broadcast reply to the
    // channel). One object in both lists, like the real thing.
    const msg: Item = { id: String(++this.seq), author_id: author, text,
      thread_ts: parentId, subtype: "thread_broadcast" };
    (this.items[channelId] ??= []).push(msg);
    (this.threads[parentId] ??= []).push(msg);
    return msg;
  }
  fail(channelId: string, status: number | undefined, message = "boom",
    detail?: { wwwAuthenticate?: string; body?: string }): void {
    this.errors[channelId] = new SourceError(message, status, detail?.wwwAuthenticate, detail?.body);
  }
  recover(channelId: string): void {
    delete this.errors[channelId];
  }
  failSeq(channelId: string, statuses: Array<[number | undefined, string]>): void {
    // Fail the next len(statuses) fetches of this channel with these
    // (status, message) pairs, in order, then behave normally. For
    // interleaved-error tests: a 401, then a 500, then a 401, ...
    this.errorSeqs[channelId] = statuses.map(([s, m]) => new SourceError(m, s));
  }
  failThread(parentId: string, status: number | undefined, message = "boom",
    detail?: { wwwAuthenticate?: string; body?: string }): void {
    this.threadErrors[parentId] = new SourceError(message, status, detail?.wwwAuthenticate, detail?.body);
  }
  recoverThread(parentId: string): void {
    delete this.threadErrors[parentId];
  }

  async fetch(channel: Channel, since: string | undefined): Promise<Item[]> {
    this.calls.push([channel.id, since]);
    const seq = this.errorSeqs[channel.id];
    if (seq && seq.length > 0) throw seq.shift()!;
    const err = this.errors[channel.id];
    if (err) throw err;
    let items = this.items[channel.id] ?? [];
    // A thread_broadcast echo is a thread reply, not a top-level item:
    // history drops it, so it is never queued top-level or registered as
    // its own parent. The sweep delivers it as a reply of its parent.
    items = items.filter((i) => i.subtype !== "thread_broadcast");
    items = since === undefined ? items.slice(-10) : items.filter((i) => Number(i.id) > Number(since));
    return [...items].reverse();
  }
  isNew(item: Item, since: string | undefined): boolean {
    // The sweep relies on this filtering by `since`: fetchThread returns
    // every reply newer than `since`, so a reply already queued must not count as new.
    if (since !== undefined && Number(item.id) <= Number(since)) return false;
    // A thread_broadcast IS a genuine reply (the sweep must deliver it);
    // any other subtype is a system message, never new work.
    if (item.subtype !== undefined && item.subtype !== "thread_broadcast") return false;
    return item.author_id !== this.selfId;
  }
  cursorOf(item: Item): string {
    return String(item.id);
  }
  toQueueItem(channel: Channel, item: Item): Item {
    const q: Item = { id: item.id, channel_id: channel.id, channel_name: channel.name,
      author_id: item.author_id, text: item.text };
    if ("thread_ts" in item) q.thread_ts = item.thread_ts;
    return q;
  }
  async fetchThread(channel: Channel, parentCursor: string, since: string): Promise<Item[]> {
    this.threadCalls.push([parentCursor, since]);
    const err = this.threadErrors[parentCursor];
    if (err) throw err;
    // All replies newer than `since`, newest-first, parent excluded (the
    // contract). Keep only true thread replies: a reply whose thread_ts is
    // not this parent belongs to another thread.
    const out = (this.threads[parentCursor] ?? []).filter((r) =>
      (r.thread_ts ?? parentCursor) === parentCursor && Number(r.id) > Number(since));
    return [...out].reverse();
  }
}

export function makeSource(config: Config): Source {
  return new FakeSource(String(config.adapterOptions.self_id ?? "bot"));
}
