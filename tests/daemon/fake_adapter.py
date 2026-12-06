"""In-memory source adapter for the daemon tests."""
from __future__ import annotations

from typing import Any

from daemon import Channel, Config, SourceError


class FakeSource:
    def __init__(self, self_id: str = "bot") -> None:
        self.self_id = self_id
        self.items: dict[str, list[dict[str, Any]]] = {}  # oldest first
        self.errors: dict[str, Exception] = {}  # persistent until cleared
        self.calls: list[tuple[str, str | None]] = []
        self.threads: dict[str, list[dict[str, Any]]] = {}  # parent id -> replies, oldest first
        self.thread_errors: dict[str, Exception] = {}  # persistent until cleared
        self.thread_calls: list[str] = []
        self._seq = 0

    def push(self, channel_id: str, text: str, author: str = "alice") -> dict[str, Any]:
        self._seq += 1
        item = {"id": str(self._seq), "author_id": author, "text": text}
        self.items.setdefault(channel_id, []).append(item)
        return item

    def push_reply(self, parent_id: str, text: str, author: str = "alice") -> dict[str, Any]:
        self._seq += 1
        reply = {"id": str(self._seq), "author_id": author, "text": text,
                 "thread_ts": parent_id}
        self.threads.setdefault(parent_id, []).append(reply)
        return reply

    def fail(self, channel_id: str, status: int | None, message: str = "boom") -> None:
        self.errors[channel_id] = SourceError(message, status=status)

    def recover(self, channel_id: str) -> None:
        self.errors.pop(channel_id, None)

    def fail_thread(self, parent_id: str, status: int | None, message: str = "boom") -> None:
        self.thread_errors[parent_id] = SourceError(message, status=status)

    def recover_thread(self, parent_id: str) -> None:
        self.thread_errors.pop(parent_id, None)

    # --- Source interface ---
    def fetch(self, channel: Channel, since: str | None) -> list[dict[str, Any]]:
        self.calls.append((channel.id, since))
        if channel.id in self.errors:
            raise self.errors[channel.id]
        items = self.items.get(channel.id, [])
        if since is not None:
            items = [i for i in items if int(i["id"]) > int(since)]
        else:
            items = items[-10:]
        return list(reversed(items))

    def is_new(self, item: dict[str, Any], since: str | None) -> bool:
        # The sweep relies on this filtering by `since`: fetch_thread returns
        # the whole thread, so a reply already queued must not count as new.
        if since is not None and int(item["id"]) <= int(since):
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

    def fetch_thread(self, channel: Channel, parent_cursor: str) -> list[dict[str, Any]]:
        self.thread_calls.append(parent_cursor)
        if parent_cursor in self.thread_errors:
            raise self.thread_errors[parent_cursor]
        # Replies newest-first, parent excluded (the contract).
        return list(reversed(self.threads.get(parent_cursor, [])))


def make_source(config: Config) -> FakeSource:
    return FakeSource(str(config.adapter_options.get("self_id", "bot")))
