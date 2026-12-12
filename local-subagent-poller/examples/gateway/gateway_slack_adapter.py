"""Slack source adapter over a generic MCP gateway transport.

The polling target is configuration, not code: endpoint, auth, tool
names, and the target's bot/channel ids come from a gateway settings
file (see gateway_settings.py and gateway-settings.example.json), so
another fleet or service can point this adapter at its own gateway by
writing its own settings. Nothing here names a real gateway, channel,
or bot.

Behavior:
- Channels come from the poller config's `channels` list; every poll
  passes ``oldest=<last-seen ts>`` so most polls return zero messages.
  A channel with no cursor yet is baselined by the daemon (newest
  message becomes the cursor, nothing queued) — so adding a channel
  never floods the queue with history. When the settings list target
  channels, a channel outside that list is refused, so a config typo
  cannot poll a channel the target never declared.
- Queue item shape: ``ts``, ``thread_ts``, ``user``, ``text``,
  ``reply_count``, ``channel`` (the channel id the item came from —
  the worker uses it for all gateway reads/replies instead of a
  hardcoded channel).
- ``is_new``: ``ts`` newer than the cursor, no ``subtype`` (skips
  channel_join/system messages), and never the bot's own messages
  (bot id from settings `target.bot_id`, overridable in
  `adapter_options`) — except ``thread_broadcast``, which is a
  genuine reply (see below).
- ``fetch`` returns messages newest-first, as the gateway returns
  them; the daemon reverses them so the queue stays oldest-first.
- Thread replies (SDK 1.5.0): ``fetch_thread`` reads a thread through
  the settings' read_thread tool (oldest first from the gateway) and
  returns every reply newer than ``since``, newest first, parent
  excluded, paging with ``oldest=`` until the thread is exhausted.
  The daemon advances ``last_reply`` past everything returned, so
  returning one page would lose replies on a thread past a page.
- ``thread_broadcast`` echoes: a broadcast reply is a thread reply
  that Slack echoes to the channel. ``fetch`` drops those echoes from
  history (they are thread replies, not top-level items, and must
  never be registered as their own parent), and ``is_new`` accepts
  them (the sweep delivers them once, as replies of their real
  parent). The two rules are a pair: if ``fetch`` stopped dropping
  echoes, a broadcast would queue twice (history + sweep).
- Errors are typed, never matched on message text by the daemon. This
  adapter translates transport errors at the boundary: an HTTP 401
  becomes ``SourceError(status=401)`` (the daemon exits after 3
  consecutive 401s) carrying the response's diagnostic detail
  (WWW-Authenticate, edge request id, capped body snippet — the
  daemon logs them redacted, so a 401 log line can say which layer
  rejected the request), and a ``thread_not_found`` tool error becomes
  ``SourceError(status=404)`` (the daemon drops the parent). A
  transport HTTP error other than 401 (an expired Mcp-Session-Id
  answers 404; a gateway fault answers 500) says nothing about the
  thread: the session is dropped and the read is resent once on a
  fresh session, and if that fails too the error surfaces generic
  (status None), so the daemon backs off instead of dropping a
  parent. Any other failure is a generic ``SourceError``.
- Session reuse (SDK 1.7.0): one ``gateway_client.py serve`` process
  per adapter lifetime, initialized once. Every poll's channel reads
  (plus the thread sweep's reads) share that one MCP session. The
  process is spawned on first use and respawned whenever it dies; a
  401 drops it at once (see ``refresh_auth``), so the retry is a fresh
  login. stdin EOF exits the child, so a dead daemon leaves no
  orphaned client behind.

Config (``adapter_options``):
  settings - path to the gateway settings file (``~`` expanded;
             default: $GATEWAY_SETTINGS, else gateway-settings.json
             next to this module)
  client   - path to the gateway client (``~`` expanded; default:
             gateway_client.py next to this module)
  bot_id   - override for settings `target.bot_id`
  limit    - messages per poll (default 10)
Channels come from the poller config's ``channels`` list, not from here.
"""
import json
import os
import select
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from daemon import Channel, Config, ConfigError, SourceError
from gateway_settings import SettingsError, load_settings

_THREAD_PAGE = 100  # gateway read_thread limit (max)

# Response headers the client may report as 401 diagnostics (the same
# allowlist gateway_client.py captures; repeated here because the
# adapter treats the client as an external process and validates its
# output at the boundary instead of importing it).
_DIAGNOSTIC_HEADERS = ("www-authenticate", "cf-ray", "server",
                       "content-type", "retry-after", "date")


def _auth_diagnostics(payload: dict[str, Any]) -> dict[str, str]:
    """SourceError diagnostic kwargs from a serve error payload.

    The client reports an HTTP error's allowlisted response headers
    and a capped body snippet; the daemon logs www_authenticate and
    body redacted. The remaining headers (cf-ray for gateway-side log
    correlation, what answered) fold into the body as a compact
    prefix, first so they survive the daemon's truncation. Shapes are
    validated and values re-capped here: a malformed payload degrades
    to missing fields, never a crash or an unbounded log line."""
    headers: dict[str, str] = {}
    raw_headers = payload.get("http_headers")
    if isinstance(raw_headers, dict):
        for name in _DIAGNOSTIC_HEADERS:
            value = raw_headers.get(name)
            if isinstance(value, str) and value:
                headers[name] = " ".join(value.split())[:200]
    www_authenticate = headers.pop("www-authenticate", None)
    snippet = payload.get("http_body")
    snippet = snippet[:512] if isinstance(snippet, str) and snippet else None
    # Strip brackets from prefix values: a header value must not
    # forge the prefix's structure. (www-authenticate keeps its own
    # field verbatim; the daemon redacts it.)
    prefix = " ".join(
        f"{name}={headers[name].replace('[', '').replace(']', '')}"
        for name in _DIAGNOSTIC_HEADERS if name in headers)
    body = None
    if prefix and snippet:
        body = f"[{prefix}] {snippet}"
    elif prefix:
        body = f"[{prefix}]"
    elif snippet:
        body = snippet
    fields: dict[str, str] = {}
    if www_authenticate:
        fields["www_authenticate"] = www_authenticate
    if body:
        fields["body"] = body
    return fields


class _ProcessDied(Exception):
    """The client process died mid-call (EOF or a broken pipe). The adapter
    retries such a call once on a fresh process; it is not a SourceError
    because the daemon must not count a dead process as a failed poll."""


class SlackSource:
    def __init__(self, config: Config):
        opts = config.adapter_options
        # Settings load at construction: a missing/invalid target config
        # fails fast at startup (ConfigError, daemon exit 2), not as a
        # failed poll every cycle.
        try:
            self.settings = load_settings(
                str(opts["settings"]) if opts.get("settings") else None)
        except SettingsError as e:
            raise ConfigError(str(e)) from None
        self.bot_id = str(opts.get("bot_id") or self.settings.target.bot_id)
        if not self.bot_id:
            raise ConfigError(
                "gateway adapter: bot_id is required "
                "(adapter_options.bot_id or settings target.bot_id)")
        # The poller config's channels are known here, so a channel
        # outside the settings target list is a config error at
        # startup (exit 2), not a per-cycle poll failure. The per-call
        # _check_channel stays as a backstop.
        allowed = self.settings.target.channel_ids
        if allowed:
            off_list = [c.id for c in config.channels
                        if c.id not in allowed]
            if off_list:
                raise ConfigError(
                    "gateway adapter: poller config channel(s) not in "
                    "the settings target channel list: "
                    + ", ".join(off_list))
        here = Path(__file__).resolve().parent
        self.client = os.path.expanduser(
            str(opts.get("client") or here / "gateway_client.py"))
        self.limit = int(opts.get("limit", 10))
        self.timeout = config.call_timeout_secs
        self._proc: subprocess.Popen | None = None
        self._spawned_at: float | None = None  # monotonic, for session age
        self._next_id = 0
        self._buf = b""  # leftover bytes of the next stdout line, if any

    def _check_channel(self, channel: Channel) -> None:
        allowed = self.settings.target.channel_ids
        if allowed and channel.id not in allowed:
            raise SourceError(
                "gateway adapter: channel is not in the settings "
                "target channel list")

    def _spawn(self) -> None:
        """Start the persistent gateway client (``serve`` mode) and wait
        for its ``{"ready": true}`` line, bounded by the call timeout.
        A failed initialize is reported by serve() on stdout as a
        structured not-ready line (``{"ready": false, "http_status":
        N}``); a 401 there maps to SourceError(status=401) so the
        daemon's auth ladder owns the retry, instead of a generic
        failure the watchdog would restart. The child's stderr is
        inherited, but serve() reports failures on stdout with fixed
        strings only, so stderr carries tracebacks and fixed strings,
        never credential-bearing text."""
        self._buf = b""
        try:
            proc = subprocess.Popen(
                [sys.executable, self.client,
                 "--settings", self.settings.path, "serve"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                bufsize=1,
            )
        except OSError as e:
            raise SourceError(f"gateway client failed to start: {e}") from e
        self._proc = proc
        try:
            line = self._read_line(proc, self.timeout)
        except _ProcessDied as e:
            self._drop_proc()
            raise SourceError(f"gateway client failed to start: {e}") from e
        except SourceError:
            self._drop_proc()
            raise
        # Parse the startup line first: serve() prints its not-ready line
        # and exits at once, so a child that has already exited by the
        # time we look must not discard a typed 401 as a generic startup
        # failure. No poll() check is needed here — a child that exits
        # without printing is caught by _read_line's EOF, garbage by the
        # unparsable branch below, and a ready child that dies at once by
        # the mid-call retry.
        try:
            ready = json.loads(line)
        except ValueError as e:
            self._drop_proc()
            raise SourceError(f"gateway client startup unparsable: {e}") from e
        if not isinstance(ready, dict):
            self._drop_proc()
            raise SourceError(f"gateway client startup unexpected: {line[:200]}")
        if ready.get("ready") is False:
            # A structured startup failure. A 401 at initialize (cold
            # start, or the login after refresh_auth dropped the
            # session) is an auth error: the daemon must exit after 3
            # consecutive 401s, not climb the generic ladder. Anything
            # else is a generic startup failure.
            self._drop_proc()
            status = ready.get("http_status")
            # The error text comes from serve()'s not-ready line, which
            # carries fixed strings only — but cap it anyway; the daemon
            # redacts the message again at log time.
            err = str(ready.get("error") or "gateway client failed to start")[:200]
            if status == 401:
                raise SourceError(
                    f"gateway client failed to start (initialize): {err}",
                    status=401, **_auth_diagnostics(ready))
            raise SourceError(f"gateway client failed to start: {err}")
        if ready.get("ready") is not True:
            self._drop_proc()
            raise SourceError(f"gateway client startup unexpected: {line[:200]}")
        self._spawned_at = time.monotonic()

    def _read_line(self, proc: subprocess.Popen, timeout: float) -> str:
        """One stdout line from the client, bounded by ``timeout`` seconds.
        Reads with a deadline (a bare readline after select could block
        forever on a partial line). A timeout kills the process and raises
        SourceError — the daemon backs off, and the next call respawns. An
        EOF raises _ProcessDied — the caller retries once on a fresh
        process, since the request may never have been answered."""
        deadline = time.monotonic() + timeout
        fd = proc.stdout.fileno() if proc.stdout is not None else -1
        while b"\n" not in self._buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._drop_proc()
                raise SourceError("gateway client timed out")
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                self._drop_proc()
                raise SourceError("gateway client timed out")
            try:
                chunk = os.read(fd, 65536)
            except OSError as e:
                self._drop_proc()
                raise SourceError(f"gateway client read failed: {e}") from e
            if not chunk:
                self._drop_proc()
                raise _ProcessDied("gateway client closed the connection")
            self._buf += chunk
        line, _, rest = self._buf.partition(b"\n")
        self._buf = rest
        return line.decode("utf-8", "replace")

    def _drop_proc(self) -> None:
        """Kill the client process, if any, and forget it. Idempotent:
        a second call after a death or a timeout is a no-op."""
        proc, self._proc = self._proc, None
        self._spawned_at = None
        self._buf = b""
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
        except OSError:
            pass
        for stream in (proc.stdout, proc.stdin):
            if stream is not None:
                with suppress(Exception):  # teardown must not raise
                    stream.close()

    def _ensure_proc(self) -> subprocess.Popen:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            self._drop_proc()
            self._spawn()
            proc = self._proc
            assert proc is not None  # _spawn raises or sets it
        return proc

    def refresh_auth(self) -> None:
        """Drop the gateway session so the next call starts a fresh login.
        The daemon calls this after a 401, after the backoff sleep and
        just before the retry attempt — the retry is then a fresh-auth
        attempt, not a replay of the same dead session. Idempotent when
        the process is already gone."""
        self._drop_proc()

    def _call_gateway(self, tool: str, args: dict[str, Any],
                      timeout: float | None = None) -> dict[str, Any]:
        """One gateway tool call through the persistent client process.

        Raises SourceError, typed where the transport allows it: 401 from
        the serve response (the session is dropped here, so the daemon's
        refresh and the next call start a fresh login), 404 only when the
        tool result says the thread was not found. A transport HTTP error
        other than 401 (an expired Mcp-Session-Id answers 404; a gateway
        fault answers 500) says nothing about the thread: the session is
        dropped and the read is resent once on a fresh session, and if
        that fails too the error surfaces generic (status None), so the
        daemon backs off instead of dropping a parent. The daemon decides
        on the status alone; this translation lives here, at the boundary.

        A process that dies mid-call (EOF, broken pipe) is retried once on
        a fresh process: every call through this adapter is a read, so the
        resend is idempotent. A timeout is not retried — it already spent
        the call timeout, and the daemon's backoff owns the next attempt.
        """
        last_error: SourceError | None = None
        for _attempt in range(2):
            proc = self._ensure_proc()
            self._next_id += 1
            req_id = self._next_id
            try:
                assert proc.stdin is not None
                proc.stdin.write(json.dumps(
                    {"id": req_id, "tool": tool, "arguments": args}) + "\n")
                proc.stdin.flush()
            except (BrokenPipeError, OSError) as e:
                self._drop_proc()
                last_error = SourceError(f"gateway client write failed: {e}")
                continue
            try:
                line = self._read_line(
                    proc, self.timeout if timeout is None else timeout)
            except _ProcessDied as e:
                self._drop_proc()
                last_error = SourceError(str(e))
                continue
            try:
                resp = json.loads(line)
            except ValueError as e:
                self._drop_proc()
                raise SourceError(f"gateway response unparsable: {e}") from e
            if not isinstance(resp, dict) or resp.get("id") != req_id:
                self._drop_proc()
                raise SourceError("gateway response: wrong id or shape")
            if not resp.get("ok", False):
                # The tool result itself (when present) carries the source
                # error. Prefer the tool error: a thread_not_found is a 404
                # even though the transport is fine.
                err = str(resp.get("error", "gateway call failed"))
                if "thread_not_found" in err:
                    raise SourceError(f"gateway {tool}: thread_not_found", status=404)
                status = resp.get("http_status")
                if status == 401:
                    # The session is dead: drop it now, so the daemon's
                    # refresh and the next call start a fresh login instead
                    # of replaying the same session. Tool and session age
                    # ride in the message: a 401 seconds after initialize
                    # is per-request auth rejection, one hours into a
                    # session reads differently.
                    age = (time.monotonic() - self._spawned_at
                           if self._spawned_at is not None else None)
                    age_text = f"{age:.0f}s" if age is not None else "unknown"
                    self._drop_proc()
                    raise SourceError(
                        f"gateway call failed ({tool}, "
                        f"session_age={age_text}): {err[:200]}",
                        status=401, **_auth_diagnostics(resp))
                if isinstance(status, int):
                    # A transport HTTP error (an expired Mcp-Session-Id
                    # answers 404; a gateway fault answers 500): it says
                    # nothing about the thread, so it must never become a
                    # daemon-level status. Drop the session and resend
                    # once on a fresh one — the call is a read, so the
                    # resend is idempotent. If the resend fails the same
                    # way, the loop raises the generic error below.
                    self._drop_proc()
                    last_error = SourceError(f"gateway call failed: {err[:200]}")
                    continue
                raise SourceError(f"gateway call failed: {err[:200]}")
            text = self._tool_text(json.dumps(resp.get("result")))
            if text is None:
                raise SourceError("gateway response unparsable: no tool text")
            try:
                body = json.loads(text)
            except ValueError as e:
                raise SourceError(f"gateway response unparsable: {e}") from e
            if not isinstance(body, dict):
                raise SourceError("gateway response: body is not an object")
            return body
        assert last_error is not None  # both attempts died mid-call
        raise last_error

    @staticmethod
    def _tool_text(stdout: str) -> str | None:
        """The MCP tool result's text content, or None if unparseable."""
        try:
            outer = json.loads(stdout)
            return outer["content"][0]["text"]
        except (KeyError, IndexError, ValueError, AttributeError, TypeError):
            return None

    def fetch(self, channel: Channel, since: str | None) -> list[dict[str, Any]]:
        self._check_channel(channel)
        args: dict[str, Any] = {"channel": channel.id, "limit": self.limit}
        if since:
            args["oldest"] = since
        body = self._call_gateway(self.settings.tools.read_channel, args)
        messages = body.get("messages", [])
        if not isinstance(messages, list):
            raise SourceError("gateway response: messages is not a list")
        # Thread_broadcast echoes are thread replies, not top-level items:
        # dropping them here keeps them out of the queue and out of the
        # parent registry. The sweep delivers them as replies.
        return [m for m in messages if m.get("subtype") != "thread_broadcast"]

    def is_new(self, item: dict[str, Any], since: str | None) -> bool:
        if since is not None and str(item.get("ts", "0")) <= str(since):
            return False
        # A thread_broadcast IS a genuine reply (the sweep must deliver it);
        # any other subtype is a system message, never new work.
        sub = item.get("subtype")
        if sub is not None and sub != "thread_broadcast":
            return False
        return item.get("user") != self.bot_id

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
        self._check_channel(channel)
        # The gateway returns a thread oldest first, parent included, and
        # defaults to 20 messages a page. Page with oldest=since until a
        # short page: the daemon advances last_reply past everything
        # returned, so one page would lose replies on a thread past a page.
        # The oldest guard stops a buggy page from looping forever. One
        # call timeout bounds the whole fetch: each page gets the time
        # left on that deadline, so a long thread takes at most one
        # timeout, not pages x timeout.
        deadline = time.monotonic() + self.timeout
        out: list[dict[str, Any]] = []
        oldest = since
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SourceError("thread fetch deadline exceeded")
            body = self._call_gateway(self.settings.tools.read_thread, {
                "channel": channel.id, "thread_ts": parent_cursor,
                "oldest": oldest, "limit": _THREAD_PAGE,
            }, timeout=remaining)
            messages = body.get("messages", [])
            if not isinstance(messages, list):
                raise SourceError("gateway response: messages is not a list")
            out.extend(messages)
            if len(messages) < _THREAD_PAGE:
                break
            nxt = str(messages[-1].get("ts", oldest))
            if nxt <= oldest:
                break
            oldest = nxt
        # Drop the parent itself (read_thread includes it) and keep only
        # true thread replies; then newest first, as the daemon requires.
        replies = [m for m in out
                   if str(m.get("ts", "")) != parent_cursor
                   and m.get("thread_ts") == parent_cursor]
        replies.reverse()
        return replies


def make_source(config: Config) -> SlackSource:
    return SlackSource(config)
