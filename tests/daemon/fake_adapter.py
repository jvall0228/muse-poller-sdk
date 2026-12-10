"""In-memory source adapter for the daemon tests."""
from __future__ import annotations

from typing import Any

from daemon import Channel, Config, SourceError


class FakeSource:
    def __init__(self, self_id: str = "bot", with_refresh: bool = True) -> None:
        self.self_id = self_id
        self.items: dict[str, list[dict[str, Any]]] = {}  # oldest first
        self.errors: dict[str, Exception] = {}  # persistent until cleared
        self.error_seqs: dict[str, list[Exception]] = {}  # one per fetch, in order
        self.calls: list[tuple[str, str | None]] = []
        self.threads: dict[str, list[dict[str, Any]]] = {}  # parent id -> replies, oldest first
        self.thread_errors: dict[str, Exception] = {}  # persistent until cleared
        self.thread_calls: list[str] = []
        self.refresh_calls: list[str] = []
        self.refresh_error: Exception | None = None
        if not with_refresh:
            # No refresh_auth at all: the daemon must behave exactly as
            # before (retry with the same credential).
            self.refresh_auth = None  # type: ignore[assignment]
        self._seq = 0

    def refresh_auth(self) -> None:
        """Re-fetch the credential (test seam): count the call, optionally fail."""
        self.refresh_calls.append("refresh")
        if self.refresh_error is not None:
            raise self.refresh_error

    def push(self, channel_id: str, text: str, author: str = "alice") -> dict[str, Any]:
        self._seq += 1
        item = {"id": str(self._seq), "author_id": author, "text": text}
        self.items.setdefault(channel_id, []).append(item)
        return item

    def push_reply(self, parent_id: str, text: str, author: str = "alice",
                   thread_ts: str | None = None) -> dict[str, Any]:
        self._seq += 1
        reply = {"id": str(self._seq), "author_id": author, "text": text,
                 "thread_ts": parent_id if thread_ts is None else thread_ts}
        self.threads.setdefault(parent_id, []).append(reply)
        return reply

    def push_broadcast(self, channel_id: str, parent_id: str, text: str,
                       author: str = "alice") -> dict[str, Any]:
        """A thread_broadcast echo: the same message in the channel's
        history AND in the parent's thread (Slack echoes a broadcast reply
        to the channel). One dict object in both lists, like the real thing."""
        self._seq += 1
        msg = {"id": str(self._seq), "author_id": author, "text": text,
               "thread_ts": parent_id, "subtype": "thread_broadcast"}
        self.items.setdefault(channel_id, []).append(msg)
        self.threads.setdefault(parent_id, []).append(msg)
        return msg

    def fail(self, channel_id: str, status: int | None, message: str = "boom",
             www_authenticate: str | None = None, body: str | None = None) -> None:
        self.errors[channel_id] = SourceError(
            message, status=status, www_authenticate=www_authenticate, body=body)

    def recover(self, channel_id: str) -> None:
        self.errors.pop(channel_id, None)

    def fail_seq(self, channel_id: str, statuses: list[tuple[int | None, str]]) -> None:
        """Fail the next len(statuses) fetches of this channel with these
        (status, message) pairs, in order, then behave normally. For
        interleaved-error tests: a 401, then a 500, then a 401, ..."""
        self.error_seqs[channel_id] = [SourceError(msg, status=s) for s, msg in statuses]

    def fail_thread(self, parent_id: str, status: int | None, message: str = "boom",
                    www_authenticate: str | None = None, body: str | None = None) -> None:
        self.thread_errors[parent_id] = SourceError(
            message, status=status, www_authenticate=www_authenticate, body=body)

    def recover_thread(self, parent_id: str) -> None:
        self.thread_errors.pop(parent_id, None)

    # --- Source interface ---
    def fetch(self, channel: Channel, since: str | None) -> list[dict[str, Any]]:
        self.calls.append((channel.id, since))
        seq = self.error_seqs.get(channel.id)
        if seq:
            raise seq.pop(0)
        if channel.id in self.errors:
            raise self.errors[channel.id]
        items = self.items.get(channel.id, [])
        # A thread_broadcast echo is a thread reply, not a top-level item:
        # history drops it, so it is never queued top-level or registered
        # as its own parent. The sweep delivers it as a reply of its parent.
        items = [i for i in items if i.get("subtype") != "thread_broadcast"]
        if since is not None:
            items = [i for i in items if int(i["id"]) > int(since)]
        else:
            items = items[-10:]
        return list(reversed(items))

    def is_new(self, item: dict[str, Any], since: str | None) -> bool:
        # The sweep relies on this filtering by `since`: fetch_thread returns
        # every reply newer than `since`, so a reply already queued must not count as new.
        if since is not None and int(item["id"]) <= int(since):
            return False
        # A thread_broadcast IS a genuine reply (the sweep must deliver it);
        # any other subtype is a system message, never new work.
        sub = item.get("subtype")
        if sub is not None and sub != "thread_broadcast":
            return False
        return item["author_id"] != self.self_id

    def cursor_of(self, item: dict[str, Any]) -> str:
        return item["id"]

    def to_queue_item(self, channel: Channel, item: dict[str, Any]) -> dict[str, Any]:
        q = {"id": item["id"], "channel_id": channel.id, "channel_name": channel.name,
             "author_id": item["author_id"], "text": item["text"]}
        if "thread_ts" in item:
            q["thread_ts"] = item["thread_ts"]
        return q

    def fetch_thread(self, channel: Channel, parent_cursor: str,
                     since: str | None) -> list[dict[str, Any]]:
        self.thread_calls.append((parent_cursor, since))
        if parent_cursor in self.thread_errors:
            raise self.thread_errors[parent_cursor]
        # All replies newer than `since`, newest-first, parent excluded
        # (the contract). Keep only true thread replies: a reply whose
        # thread_ts is not this parent belongs to another thread.
        out = [r for r in self.threads.get(parent_cursor, [])
               if r.get("thread_ts", parent_cursor) == parent_cursor
               and int(r["id"]) > int(since)]
        return list(reversed(out))


def make_source(config: Config) -> FakeSource:
    return FakeSource(str(config.adapter_options.get("self_id", "bot")))
