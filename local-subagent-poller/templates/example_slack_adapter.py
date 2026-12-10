"""Example source adapter: Slack, via the Slack Web API.

Config (`adapter_options`):
  token_env  - name of the environment variable holding the bot token
  token_file - path to a file holding the bot token (takes precedence over
               token_env; re-read on refresh — the rotation path, since an
               env var cannot change under a running process). Write it
               atomically (temp file, then rename): a refresh that reads
               an empty or partial file replaces the cached token and
               costs a ladder rung.
  self_id    - the bot's own user id (its lines are never queued)

Token reuse: the token is read once at construction and reused for every
call; it is re-read only in `refresh_auth`, which the daemon calls after a
401 before retrying — so the retry is a fresh-auth attempt, not a replay
with the same dead token.

Expected API: conversations.history / conversations.replies. History is
newest first; thread replies come back oldest first and are reversed here,
so the daemon always sees newest first.

Select it with `"adapter": "example_slack_adapter"` in the poller config.

Thread handling (the sweep contract - see `Source.fetch_thread`):
- `fetch` drops `thread_broadcast` echoes from history. A broadcast reply
  is a thread reply that Slack echoes to the channel; if history returned
  it, the daemon would queue it as a top-level item AND register it as its
  own parent, and its replies would queue twice. The sweep delivers it
  once, as a reply of its real parent - so `is_new` accepts
  `thread_broadcast` (it is a genuine reply) and rejects every other
  subtype. The two rules are a pair: drop the echo in `fetch`, accept it
  in `is_new`. If `fetch` stopped dropping echoes, a broadcast would queue
  twice (history + sweep).
- `fetch_thread(channel, parent, since)` returns every reply newer than
  `since`, newest first, parent excluded. It pages with `oldest=since`
  until the thread is exhausted: one page stops delivering once a thread
  passes a page, and the daemon advances `last_reply` past everything
  returned, so a partial page would lose replies. Only messages whose
  `thread_ts` is the parent are kept - a resolver returning the wrong
  thread must not leak its replies in here.
- Errors are typed, never matched on message text by the daemon: Slack
  auth failures (`invalid_auth`, `token_revoked`, `account_inactive`)
  raise `SourceError(status=401)` so the daemon retries them as transient
  (exiting only after 3 consecutive 401s); a deleted parent
  (`thread_not_found`) or channel (`channel_not_found`) raises
  `SourceError(status=404)` so the daemon drops the parent.
  On a 401 the error also carries the `WWW-Authenticate` header and the
  response body, which the daemon logs (redacted) as the auth diagnostic.
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from daemon import Channel, Config, SourceError

_API = "https://slack.com/api"
_PAGE = 200  # conversations.replies max per page


class SlackSource:
    def __init__(self, config: Config):
        opts = config.adapter_options
        self.token_env = str(opts.get("token_env", ""))
        self.token_file = str(opts.get("token_file", "") or "")
        self.self_id = opts.get("self_id")
        self.timeout = config.call_timeout_secs
        self.token = self._read_token()

    def _read_token(self) -> str:
        """The token from its source: the file when `token_file` is set,
        else the env var. Empty when the source is absent (a missing file,
        an unset var) — callers, not this helper, decide that an empty
        token after a refresh is an error."""
        if self.token_file:
            try:
                with open(self.token_file, encoding="utf-8") as f:
                    return f.read().strip()
            except OSError:
                return ""
        return os.environ.get(self.token_env, "")

    def refresh_auth(self) -> None:
        """Re-fetch the token so the daemon's 401 retry is a fresh-auth
        attempt. Raises SourceError(401) when the refresh yields no token
        (the daemon logs it as auth_refresh_failed and keeps counting the
        original 401s). Never includes the token in the message."""
        self.token = self._read_token()
        if not self.token:
            raise SourceError("slack token unavailable after refresh", status=401)

    def _api(self, method: str, params: dict[str, str],
             timeout: float | None = None) -> dict[str, Any]:
        url = f"{_API}/{method}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}"})
        try:
            with urllib.request.urlopen(
                    req, timeout=self.timeout if timeout is None else timeout) as resp:
                body = json.load(resp)
        except urllib.error.HTTPError as e:
            # Attach the HTTP status: the daemon decides auth on it, never on text.
            # On a 401 the daemon also logs the WWW-Authenticate header and
            # the response body (redacted there) — a flapping gateway's
            # challenge is the diagnostic that tells a transient 401 from a
            # dead token. Read the error body here; HTTPError is file-like.
            try:
                raw_body = e.read().decode("utf-8", "replace")
            except Exception:  # noqa: BLE001 - a failed error-body read must not mask the 401
                raw_body = ""
            www_auth = None
            if e.headers is not None:
                www_auth = e.headers.get("WWW-Authenticate")
            raise SourceError(f"slack HTTP {e.code}", status=e.code,
                              www_authenticate=www_auth or None,
                              body=raw_body or None) from e
        except (urllib.error.URLError, TimeoutError) as e:
            raise SourceError(f"slack request failed: {e}") from e
        if not isinstance(body, dict):
            raise SourceError("slack: unexpected non-object response")
        if not body.get("ok", False):
            # Slack reports API errors as HTTP 200 with ok:false; translate
            # the error field to a typed status here, at the boundary, so the
            # daemon still decides on status alone.
            err = str(body.get("error", "unknown_error"))
            status = None
            if err in ("invalid_auth", "token_revoked", "account_inactive"):
                status = 401
            elif err in ("thread_not_found", "channel_not_found"):
                status = 404
            elif err == "ratelimited":
                status = 429
            # On a 401, carry the raw JSON body: the daemon logs it (redacted)
            # as the auth diagnostic. No headers exist on this path — Slack
            # answers API errors as HTTP 200.
            detail = {"body": json.dumps(body)} if status == 401 else {}
            raise SourceError(f"slack {method}: {err}", status=status, **detail)
        return body

    def fetch(self, channel: Channel, since: str | None) -> list[dict[str, Any]]:
        params = {"channel": channel.id, "limit": "25"}
        if since:
            params["oldest"] = since
        body = self._api("conversations.history", params)
        messages = body.get("messages", [])
        if not isinstance(messages, list):
            raise SourceError("slack: messages is not a list")
        # Thread_broadcast echoes are thread replies, not top-level items:
        # dropping them here keeps them out of the queue and out of the
        # parent registry. The sweep delivers them as replies.
        return [m for m in messages if m.get("subtype") != "thread_broadcast"]

    def is_new(self, item: dict[str, Any], since: str | None) -> bool:
        # The thread sweep relies on this filtering by `since`: fetch_thread
        # returns every reply newer than `since`, so a reply already queued
        # must not count as new. (The channel loop is unaffected — fetch
        # already filters by `since` there.)
        # Cursor comparison is lexicographic: correct for fixed-width
        # cursors like Slack ts; adapt it to your source's cursor ordering
        # (variable-length numeric ids do not order lexicographically).
        if since is not None and str(item.get("ts", "0")) <= since:
            return False
        # A thread_broadcast IS a genuine reply (the sweep must deliver it);
        # any other subtype is a system message, never new work.
        sub = item.get("subtype")
        if sub is not None and sub != "thread_broadcast":
            return False
        return item.get("user") != self.self_id

    def cursor_of(self, item: dict[str, Any]) -> str:
        return str(item.get("ts", "0"))

    def to_queue_item(self, channel: Channel, item: dict[str, Any]) -> dict[str, Any]:
        return {
            "ts": item.get("ts"),
            "thread_ts": item.get("thread_ts"),
            "user": item.get("user"),
            "text": item.get("text", ""),
            "reply_count": item.get("reply_count", 0),
            "channel": channel.id,
        }

    def fetch_thread(self, channel: Channel, parent_cursor: str,
                     since: str) -> list[dict[str, Any]]:
        # Slack returns thread replies oldest first; page with oldest=since
        # until exhausted, then reverse. The daemon advances last_reply past
        # everything returned, so returning one page would lose replies on a
        # thread past a page. The cursor guard stops a buggy next_cursor
        # from looping forever. One call timeout bounds the whole fetch:
        # each page gets the time left on that deadline, so a long thread
        # takes at most one timeout, not pages x timeout.
        deadline = time.monotonic() + self.timeout
        out: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SourceError("thread fetch deadline exceeded")
            params = {"channel": channel.id, "ts": parent_cursor,
                      "oldest": since, "limit": str(_PAGE)}
            if cursor:
                params["cursor"] = cursor
            body = self._api("conversations.replies", params, timeout=remaining)
            messages = body.get("messages", [])
            if not isinstance(messages, list):
                raise SourceError("slack: messages is not a list")
            out.extend(messages)
            nxt = (body.get("response_metadata") or {}).get("next_cursor")
            if not nxt or nxt == cursor:
                break
            cursor = nxt
        # Drop the parent itself (replies includes it) and keep only true
        # thread replies; then newest first, as the daemon requires.
        replies = [m for m in out
                   if str(m.get("ts", "")) != parent_cursor
                   and m.get("thread_ts") == parent_cursor]
        replies.reverse()
        return replies


def make_source(config: Config) -> SlackSource:
    return SlackSource(config)
