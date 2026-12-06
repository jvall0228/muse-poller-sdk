// In-memory source adapter for the daemon tests.
import { SourceError } from "../../local-subagent-poller/templates/daemon.ts";
import type { Channel, Config, Item, Source } from "../../local-subagent-poller/templates/daemon.ts";

export class FakeSource implements Source {
  items: Record<string, Item[]> = {}; // oldest first
  errors: Record<string, Error> = {}; // persistent until recovered
  calls: Array<[string, string | undefined]> = [];
  threads: Record<string, Item[]> = {}; // parent id -> replies, oldest first
  threadErrors: Record<string, Error> = {}; // persistent until recovered
  threadCalls: string[] = [];
  private seq = 0;
  constructor(public selfId = "bot") {}

  push(channelId: string, text: string, author = "alice"): Item {
    const item: Item = { id: String(++this.seq), author_id: author, text };
    (this.items[channelId] ??= []).push(item);
    return item;
  }
  pushReply(parentId: string, text: string, author = "alice"): Item {
    const reply: Item = { id: String(++this.seq), author_id: author, text, thread_ts: parentId };
    (this.threads[parentId] ??= []).push(reply);
    return reply;
  }
  fail(channelId: string, status: number | undefined, message = "boom"): void {
    this.errors[channelId] = new SourceError(message, status);
  }
  recover(channelId: string): void {
    delete this.errors[channelId];
  }
  failThread(parentId: string, status: number | undefined, message = "boom"): void {
    this.threadErrors[parentId] = new SourceError(message, status);
  }
  recoverThread(parentId: string): void {
    delete this.threadErrors[parentId];
  }

  async fetch(channel: Channel, since: string | undefined): Promise<Item[]> {
    this.calls.push([channel.id, since]);
    const err = this.errors[channel.id];
    if (err) throw err;
    let items = this.items[channel.id] ?? [];
    items = since === undefined ? items.slice(-10) : items.filter((i) => Number(i.id) > Number(since));
    return [...items].reverse();
  }
  isNew(item: Item, since: string | undefined): boolean {
    // The sweep relies on this filtering by `since`: fetchThread returns the
    // whole thread, so a reply already queued must not count as new.
    if (since !== undefined && Number(item.id) <= Number(since)) return false;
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
  async fetchThread(channel: Channel, parentCursor: string): Promise<Item[]> {
    this.threadCalls.push(parentCursor);
    const err = this.threadErrors[parentCursor];
    if (err) throw err;
    // Replies newest-first, parent excluded (the contract).
    return [...(this.threads[parentCursor] ?? [])].reverse();
  }
}

export function makeSource(config: Config): Source {
  return new FakeSource(String(config.adapterOptions.self_id ?? "bot"));
}
