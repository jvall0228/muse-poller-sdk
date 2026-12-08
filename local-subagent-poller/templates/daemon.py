#!/usr/bin/env python3
"""Tier 1 poller daemon (Python) - a runnable module, not a snippet.

Copy this file, `poller.config.example.json` and an adapter module into the
new poller's directory, edit the config, write (or adapt) the adapter, run:

    python3 daemon.py --config poller.config.json      # or POLLER_CONFIG=...

Everything source-specific lives in the adapter; everything operational
(timing, backoff, state files, locks, logs) lives here. The baseline,
backoff, no-overlap and slow-call rules are load-bearing - do not weaken
them when adapting.

Config (JSON; all times in seconds):
  name                 display name used in the start log
  state_dir_name       state dir name under <state_root>/, e.g. "team-queue"
  stop_file_name       stop file name under <state_root>/
  poll_secs            poll interval (10 fast API, 60 slow/quiet API). The
                       worker's poll must match this.
  poll_jitter_secs     jitter on the sleep
  backoff_steps_secs   e.g. [60, 120, 300]; capped, reset on success; the
                       first failure sleeps backoff_steps_secs[0]
  slow_call_secs       slow-call log threshold
  call_timeout_secs    timeout for one source call; must be <= poll_secs so a
                       call can never overlap the next cycle. The adapter
                       enforces it (it receives the config).
  max_failures         consecutive failed polls before giving up (error.json,
                       exit non-zero). A 401 is retried first: see
                       auth_retry_backoff_secs / max_consecutive_auth_failures.
  auth_retry_backoff_secs optional, default [15, 60, 180]: sleeps between
                       consecutive 401 retries (floored by poll_secs, like
                       the general backoff); the first 401 sleeps step 0.
                       Before each retry the daemon asks the adapter to
                       re-fetch its credential (`Source.refresh_auth`,
                       when the adapter defines it), so the retry is a
                       fresh-auth attempt, not a replay with the same dead
                       token; an adapter without it retries with the same
                       credential.
  max_consecutive_auth_failures optional, default 3: consecutive 401s with
                       no good poll between them before the daemon gives up
                       (error.json kind "auth", exit non-zero). A good poll
                       resets the count; other errors neither reset it nor
                       count toward it (they have their own max_failures
                       budget). A truly dead credential still surfaces —
                       it just gets 3 fresh attempts first.
  channels             [{"id": ..., "name": ...}, ...] - at least one; each
                       has its own cursor
  adapter              dotted module path (imported), or a path ending in
                       ".py" (relative to the config file); must define
                       make_source(config) -> Source
  adapter_options      optional object, free-form, read by the adapter
  state_root           optional, default ~/hooks/state (env POLLER_STATE_ROOT
                       overrides the default)
  queue_lock_wait_secs optional, default 30: how long an append waits for
                       queue.lock before the poll counts as failed
  thread_sweep_per_poll optional, default 3: max thread reads per poll cycle
                       across all channels (0 disables the sweep). A thread
                       read is one source call, bounded by call_timeout_secs,
                       so the worst case a cycle grows is
                       thread_sweep_per_poll * call_timeout_secs - size the
                       budget so the typical cycle stays under poll_secs.
  thread_retention_days optional, default 7: a tracked thread with no new
                       replies for this long is forgotten (pruned); a prune
                       logs a warn with counts, so a too-short retention is
                       visible instead of discovered from a missed reply.
  max_tracked_threads optional, default 100: cap on tracked parents across
                       all channels; the oldest-quiet threads go first.

Adapter contract (see `Source`): fetch(channel, since) returns items newest
first; `since` is the channel cursor, or None when there is none yet (return
recent items unfiltered - the daemon baselines from them and queues none).
Raise SourceError(msg, status=...) on failure; rate-limit retry (prompt,
`retry_after` seconds) lives in the adapter, failure backoff (minutes) lives
here. Auth is judged on `status == 401` only, never on message text (ids,
timestamps and URLs contain "401"). Extend is_auth_error with 403 only where
the source documents it as an auth failure.

Thread-reply sweep (optional): a source whose items have threads implements
`fetch_thread(channel, parent_cursor, since)`; the daemon tracks every parent
it sees in `threads.json` and, each poll, fetches a bounded number of them and
queues new replies as queue items (same shape as top-level items, `thread_ts`
set). An adapter without the method behaves exactly as before - no sweep, no
`threads.json`, no extra calls. The sweep is why a reply inside a task's
thread reaches the worker: channel history never returns thread replies, so
without it a reply is invisible until someone flags it. `is_new` must filter
by the `since` cursor, or the sweep re-queues replies it already queued.
Delivery is at-least-once, not at-most-once: a parent from a live fetch
starts at `last_reply = parent cursor`, so its first sweep queues every
reply (duplicates beat misses — the worker reads the thread first and skips
work already handled); only history or upgrade-seeded parents baseline.
A crash between a queue append and the thread-state save re-queues the
reply on the next poll, and the daemon persists thread state before every
non-zero exit so a 401 does not lose an advance it already made.

Credentials: read the source token from the environment or a secrets store
inside the adapter - never hard-code it, never commit it, keep it out of
logs and queue lines. Fetch the token once and reuse it across calls;
re-fetch only on a 401 (via `Source.refresh_auth`) or when the token
expires. An expired or revoked credential raises a 401
SourceError; the daemon asks the adapter to re-fetch its credential and
retries with a fresh auth attempt (backoff `auth_retry_backoff_secs`) and
exits non-zero after
`max_consecutive_auth_failures` consecutive 401s, so a dead credential
still surfaces instead of retrying forever. A 401 is transient more often
than it is fatal (a gateway flap, a token mid-rotation): the retry exists
because the first 401 is usually not the credential's fault.

Logs: one JSON object per line on stderr:
  {"ts": ISO-8601 UTC, "level": "info|warn|error", "event": "...", ...}
Never put message text or usernames in log fields; queue lines hold content.

Queue appends: every append to queue.jsonl happens while holding an
exclusive flock on <state_dir>/queue.lock, and opens the queue by path for
each batch (open, append, fsync, close) so a rename by a rotator is picked
up on the next batch.

Starting the daemon: a supervised service (systemd, launchd) is fine in
normal environments. Only where network credentials are scoped to an
agent's tool call (for example an egress-proxy credential that rotates per
call) must the daemon be started from agent context (a tool call, a cron,
or a hook), because a service cannot hold a current credential there. A
long-running daemon keeps working on the credential it started with; in
such environments, recovery after the host is replaced needs an
agent-context mechanism.
"""
from __future__ import annotations

import argparse
import fcntl
import importlib
import importlib.util
import inspect
import json
import math
import os
import random
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol

Item = dict[str, Any]

# The 401 retry ladder (Duet spec, Dec 8): sleeps between consecutive 401
# retries, floored by poll_secs. With the default max of 3 the daemon
# sleeps 15s after the 1st 401, 60s after the 2nd, and exits on the 3rd —
# the 180s rung applies only if max_consecutive_auth_failures is raised.
# One place: parse_config defaults and the Config defaults below both read
# these, and the docstring states them by name, not by value.
DEFAULT_AUTH_RETRY_BACKOFF_SECS: list[float] = [15.0, 60.0, 180.0]
DEFAULT_MAX_CONSECUTIVE_AUTH_FAILURES: int = 3


class SourceError(Exception):
    """Raised by an adapter on a failed call. `status` is the HTTP-like
    status (or None) so auth is decided on the status, not on message text.
    `www_authenticate` and `body` carry the 401's diagnostic detail when the
    adapter has it (the response's WWW-Authenticate header and body); the
    daemon logs them redacted, so an adapter may pass the raw values here
    but must never put a raw credential anywhere else."""

    def __init__(self, message: str, status: int | None = None,
                 www_authenticate: str | None = None, body: str | None = None):
        super().__init__(message)
        self.status = status
        self.www_authenticate = www_authenticate
        self.body = body


class ConfigError(Exception):
    """The config file is missing, malformed or invalid."""


@dataclass(frozen=True)
class Channel:
    id: str
    name: str


@dataclass(frozen=True)
class Config:
    name: str
    state_dir_name: str
    stop_file_name: str
    poll_secs: float
    poll_jitter_secs: float
    backoff_steps_secs: list[float]
    slow_call_secs: float
    call_timeout_secs: float
    max_failures: int
    channels: list[Channel]
    adapter: str
    adapter_options: dict[str, Any] = field(default_factory=dict)
    state_root: str = ""
    queue_lock_wait_secs: float = 30.0
    thread_sweep_per_poll: int = 3
    thread_retention_days: float = 7.0
    max_tracked_threads: int = 100
    auth_retry_backoff_secs: list[float] = field(
        default_factory=lambda: list(DEFAULT_AUTH_RETRY_BACKOFF_SECS))
    max_consecutive_auth_failures: int = DEFAULT_MAX_CONSECUTIVE_AUTH_FAILURES
    base_dir: str = "."

    @property
    def state_dir(self) -> str:
        return os.path.join(self.state_root, self.state_dir_name)

    @property
    def stop_file(self) -> str:
        return os.path.join(self.state_root, self.stop_file_name)


class Source(Protocol):
    """The source adapter. Items are dicts; the daemon never looks inside
    them except through these methods."""

    def fetch(self, channel: Channel, since: str | None) -> list[Item]:
        """Return recent items, newest first. `since` is the channel cursor
        (None = no cursor yet: return recent items unfiltered). Raise
        SourceError on failure."""
        ...

    def is_new(self, item: Item, since: str | None) -> bool:
        """Which items count as queue items. Filter the bot's own items and
        any system items, and filter by `since` (the thread sweep relies
        on it: `fetch_thread` returns every reply newer than `since`, so a reply already
        queued must not count as new). `ts > since` alone is unsafe: it
        queues the bot's own replies as new work."""
        ...

    def cursor_of(self, item: Item) -> str:
        """The cursor value that marks this item as seen."""
        ...

    def to_queue_item(self, channel: Channel, item: Item) -> Item:
        """The JSONL line per item. Include every field the worker's
        decision rules need (who it is for, channel, author, timestamp,
        thread state) - a minimal shape forces a re-fetch per item."""
        ...

    def fetch_thread(self, channel: Channel, parent_cursor: str, since: str) -> list[Item]:
        """All replies to one parent newer than `since`, newest first, parent
        excluded (the adapter strips it - e.g. Slack conversations.replies
        returns the parent too; drop the message whose cursor is the parent
        cursor). `since` is always a cursor: the parent's `last_reply` — the
        parent cursor itself for a live parent (registered from a live
        fetch) or a parent not yet baselined. The adapter
        pages internally (e.g. `oldest=since`) until it has every reply
        newer than `since`: one page stops delivering once a thread passes
        a page, and the daemon advances `last_reply` past everything
        returned, so a partial page would lose replies. Newest-first order
        and `since` filtering are load-bearing: the baseline takes
        replies[0] as the newest cursor, and the sweep re-queues history
        if `since` is ignored. Keep only true thread replies (whose
        thread cursor is the parent) - a `thread_broadcast` echo must never
        be registered as its own parent, and its replies must not queue
        twice. Optional: the daemon only calls this when the adapter
        defines it. Raise SourceError on failure (auth as status 401, a
        deleted parent as status 404 - the daemon drops it); the daemon
        skips a failed thread and re-raises a 401 so the daemon retries it
        (exiting only after `max_consecutive_auth_failures` consecutive
        401s). Attach the response's WWW-Authenticate header and body to
        the SourceError when you have them — the daemon logs them redacted
        so the next 401 can be diagnosed from the log alone."""
        ...

    def refresh_auth(self) -> None:
        """Re-fetch the credential after a 401 (re-read a rotated token
        file, re-login, drop and re-create a session), so the daemon's
        retry is a fresh-auth attempt instead of a replay with the same
        dead token. Optional: the daemon only calls this when the adapter
        defines it; without it the retry reuses the same credential.
        The daemon calls this after the backoff sleep, just before the
        retry attempt — so the retry gets the newest credential, and so
        no log line lands between the 401's `poll_failed` and the sleep.
        Fetch the token once and reuse it across calls — refresh only on
        a 401 (this method) or on expiry. Must be synchronous — the daemon
        calls it directly and never awaits it (an async refresh is logged
        as a failed refresh instead of silently never running). Raise
        SourceError on failure; never include a credential value in the
        message (the daemon logs it, redacted)."""
        ...


# --------------------------------------------------------------------------
# Config

def _number(d: dict[str, Any], key: str, minimum: float = 0.0, allow_equal: bool = False) -> float:
    v = d.get(key)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise ConfigError(f"config: {key} must be a finite number")
    if v < minimum or (v == minimum and not allow_equal):
        raise ConfigError(f"config: {key} must be {'>=' if allow_equal else '>'} {minimum}")
    return float(v)


def _int(d: dict[str, Any], key: str, minimum: int) -> int:
    v = d.get(key)
    if isinstance(v, bool) or not isinstance(v, int):
        raise ConfigError(f"config: {key} must be an integer")
    if v < minimum:
        raise ConfigError(f"config: {key} must be >= {minimum}")
    return v


def _plain_name(d: dict[str, Any], key: str) -> str:
    v = d.get(key)
    if not isinstance(v, str) or not v or "/" in v or v in (".", ".."):
        raise ConfigError(f"config: {key} must be a non-empty name without slashes")
    return v


def parse_config(raw: Any, base_dir: str = ".") -> Config:
    if not isinstance(raw, dict):
        raise ConfigError("config: top level must be a JSON object")
    name = raw.get("name")
    if not isinstance(name, str) or not name:
        raise ConfigError("config: name must be a non-empty string")
    poll = _number(raw, "poll_secs")
    jitter = _number(raw, "poll_jitter_secs", 0.0, allow_equal=True)
    slow = _number(raw, "slow_call_secs")
    timeout = _number(raw, "call_timeout_secs")
    if timeout > poll:
        raise ConfigError(
            "config: call_timeout_secs must be <= poll_secs (a call must not overlap the next cycle)")
    steps = raw.get("backoff_steps_secs")
    if (not isinstance(steps, list) or not steps
            or any(isinstance(s, bool) or not isinstance(s, (int, float)) or s <= 0 for s in steps)):
        raise ConfigError("config: backoff_steps_secs must be a non-empty list of positive numbers")
    max_failures = raw.get("max_failures")
    if isinstance(max_failures, bool) or not isinstance(max_failures, int) or max_failures < 1:
        raise ConfigError("config: max_failures must be an integer >= 1")
    chans = raw.get("channels")
    if not isinstance(chans, list) or not chans:
        raise ConfigError("config: channels must be a non-empty list of {id, name}")
    channels: list[Channel] = []
    for c in chans:
        if (not isinstance(c, dict) or not isinstance(c.get("id"), str) or not c["id"]
                or not isinstance(c.get("name"), str) or not c["name"]):
            raise ConfigError("config: each channel needs a non-empty string id and name")
        channels.append(Channel(c["id"], c["name"]))
    if len({c.id for c in channels}) != len(channels):
        raise ConfigError("config: channel ids must be unique")
    adapter = raw.get("adapter")
    if not isinstance(adapter, str) or not adapter:
        raise ConfigError("config: adapter must be a module path string")
    options = raw.get("adapter_options", {})
    if not isinstance(options, dict):
        raise ConfigError("config: adapter_options must be an object")
    root = raw.get("state_root")
    if root is not None and (not isinstance(root, str) or not root):
        raise ConfigError("config: state_root must be a non-empty string")
    if root is None:
        root = os.environ.get("POLLER_STATE_ROOT") or "~/hooks/state"
    wait = _number(raw, "queue_lock_wait_secs") if "queue_lock_wait_secs" in raw else 30.0
    sweep = _int(raw, "thread_sweep_per_poll", 0) if "thread_sweep_per_poll" in raw else 3
    retention = _number(raw, "thread_retention_days", 0.0) if "thread_retention_days" in raw else 7.0
    max_threads = _int(raw, "max_tracked_threads", 1) if "max_tracked_threads" in raw else 100
    auth_steps = raw.get("auth_retry_backoff_secs", list(DEFAULT_AUTH_RETRY_BACKOFF_SECS))
    if (not isinstance(auth_steps, list) or not auth_steps
            or any(isinstance(s, bool) or not isinstance(s, (int, float))
                   or not math.isfinite(s) or s <= 0 for s in auth_steps)):
        raise ConfigError("config: auth_retry_backoff_secs must be a non-empty list of "
                          "positive finite numbers")
    auth_max = raw.get("max_consecutive_auth_failures", DEFAULT_MAX_CONSECUTIVE_AUTH_FAILURES)
    if isinstance(auth_max, bool) or not isinstance(auth_max, int) or auth_max < 1:
        raise ConfigError("config: max_consecutive_auth_failures must be an integer >= 1")
    return Config(
        name=name,
        state_dir_name=_plain_name(raw, "state_dir_name"),
        stop_file_name=_plain_name(raw, "stop_file_name"),
        poll_secs=poll,
        poll_jitter_secs=jitter,
        backoff_steps_secs=[float(s) for s in steps],
        slow_call_secs=slow,
        call_timeout_secs=timeout,
        max_failures=max_failures,
        channels=channels,
        adapter=adapter,
        adapter_options=options,
        state_root=os.path.expanduser(root),
        queue_lock_wait_secs=wait,
        thread_sweep_per_poll=sweep,
        thread_retention_days=retention,
        max_tracked_threads=max_threads,
        auth_retry_backoff_secs=[float(s) for s in auth_steps],
        max_consecutive_auth_failures=auth_max,
        base_dir=base_dir,
    )


def load_config(path: str) -> Config:
    try:
        with open(path) as f:
            raw = json.load(f)
    except FileNotFoundError:
        raise ConfigError(f"config: file not found: {path}") from None
    except json.JSONDecodeError as e:
        raise ConfigError(f"config: invalid JSON in {path}: {e}") from None
    return parse_config(raw, os.path.dirname(os.path.abspath(path)))


def load_source(config: Config) -> Source:
    name = config.adapter
    try:
        if name.endswith(".py"):
            path = name if os.path.isabs(name) else os.path.join(config.base_dir, name)
            spec = importlib.util.spec_from_file_location("poller_adapter", path)
            if spec is None or spec.loader is None:
                raise ImportError(f"cannot load {path}")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        else:
            if config.base_dir not in sys.path:
                sys.path.insert(0, config.base_dir)
            mod = importlib.import_module(name)
    except (ImportError, OSError) as e:
        raise ConfigError(f"config: cannot import adapter {name!r}: {e}") from None
    factory = getattr(mod, "make_source", None)
    if not callable(factory):
        raise ConfigError(f"config: adapter {name!r} does not define make_source(config)")
    return factory(config)  # type: ignore[no-any-return]


# --------------------------------------------------------------------------
# Logging, state files, locks

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(level: str, event: str, **fields: Any) -> None:
    rec = {"ts": _now(), "level": level, "event": event, **fields}
    print(json.dumps(rec, default=str), file=sys.stderr, flush=True)


def atomic_write_json(path: str, obj: Any) -> None:
    # Temp file in the same directory, fsync, then replace - so a crash or
    # kill mid-write never leaves a truncated state file.
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(obj, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def load_last_seen(path: str, first_channel_id: str) -> dict[str, str]:
    try:
        with open(path) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    chans = data.get("channels")
    if isinstance(chans, dict):
        return {str(k): str(v) for k, v in chans.items()}
    legacy = data.get("ts")  # old single-cursor format
    if legacy and legacy != "0":
        return {first_channel_id: str(legacy)}
    return {}


def save_last_seen(config: Config, cursors: dict[str, str]) -> None:
    # Heartbeat: written on EVERY successful poll, not only when items were
    # queued. The worker's liveness check reads `polled_at` - stale past the
    # worker's threshold (poll interval + first backoff step + call timeout)
    # means the daemon is dead, even on a quiet source. Never call this
    # after a failed poll.
    os.makedirs(config.state_dir, exist_ok=True)
    atomic_write_json(os.path.join(config.state_dir, "last-seen.json"),
                      {"channels": cursors, "polled_at": _now()})


def write_error(config: Config, kind: str, detail: Any) -> None:
    # Error marker the worker's liveness check reads. Written when the
    # daemon gives up before it exits non-zero; removed on the next start.
    os.makedirs(config.state_dir, exist_ok=True)
    atomic_write_json(os.path.join(config.state_dir, "error.json"),
                      {"kind": kind, "detail": str(detail)[:500], "at": _now()})


def take_daemon_lock(config: Config) -> int:
    # Only one daemon instance may run: two share the cursors and append
    # every item twice. Exclusive flock held for the daemon's lifetime
    # (released automatically if the process dies).
    os.makedirs(config.state_dir, exist_ok=True)
    fd = os.open(os.path.join(config.state_dir, "daemon.lock"), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        log("error", "already_running", detail="daemon lock held - another instance is running")
        raise SystemExit(1) from None
    return fd


def append_queue(config: Config, lines: list[str]) -> None:
    """Append one batch of JSON lines to queue.jsonl under queue.lock.

    The queue is opened by path for every batch so that a rotator which
    renames queue.jsonl while holding the same lock is picked up."""
    os.makedirs(config.state_dir, exist_ok=True)
    data = "".join(line + "\n" for line in lines).encode()
    lock_fd = os.open(os.path.join(config.state_dir, "queue.lock"), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        deadline = time.monotonic() + config.queue_lock_wait_secs
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("queue.lock held too long") from None
                time.sleep(0.02)
        try:
            fd = os.open(os.path.join(config.state_dir, "queue.jsonl"),
                         os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view):]
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


def is_auth_error(e: BaseException) -> bool:
    # Decide on the status, never on substrings of the message.
    return getattr(e, "status", None) == 401


def _redact_auth_value(value: Any) -> str | None:
    """Scrub a 401 diagnostic value before it reaches the log: mask labeled
    credentials (`Bearer <token>`, `token=<...>`, `api-key: <...>`) and
    bare `hsurr:` surrogates, `xox?-` Slack tokens and `xapp-` app-level
    tokens, and truncate.
    This is redaction, not classification — auth is still decided
    on status alone. Any other bare credential shape still cannot be
    recognized here; adapters must not put raw credentials in the body
    field (the SourceError docstring says so). Returns None for a
    missing value, so callers can omit the field instead of logging
    null."""
    if value is None:
        return None
    s = str(value)
    # A Bearer credential is a long token (JWTs, API keys); a Bearer
    # *challenge* (`Bearer realm="...", error="invalid_token"`) has only
    # short words after it and must stay readable — it is the diagnosis.
    s = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-~+/=]{16,}", r"\1<redacted>", s)
    # A credential key (quoted or not, JSON or `k=v`) redacts its value
    # whatever its length; the word boundary keeps `invalid_token` (a
    # value, not a key) untouched.
    s = re.sub(r"(?i)\b((?:api[-_]?key|access[_-]?token|token|secret)[\"']?\s*[:=]\s*[\"']?)[^\s\"',;}]+",
               r"\1<redacted>", s)
    # A bare surrogate or Slack token with no label: a refresh error
    # echoing client stderr can carry one (an `hsurr:` surrogate from
    # the gateway client, an `xox?-` token from Slack), and no label
    # precedes it for the patterns above to catch. The xox set covers
    # bot (b), user (p), app (a), refresh (r), session (s) and
    # enterprise (e) tokens. Slack app-level tokens are `xapp-...`.
    s = re.sub(r"hsurr:\S+", "<redacted>", s)
    s = re.sub(r"\bxox[abprse]-[A-Za-z0-9-]+", "<redacted>", s)
    s = re.sub(r"\bxapp-[A-Za-z0-9-]+", "<redacted>", s)
    return s[:500]


def auth_log_fields(e: BaseException, *, phase: str, attempt: int, max_attempts: int,
                    backoff_secs: float, started_at: float, last_good_poll: float | None,
                    clock: Callable[[], float]) -> dict[str, Any]:
    """The fields every 401 log line carries (spec, Dec 8): status, the
    WWW-Authenticate header and response body when the adapter supplied
    them (redacted), daemon uptime, and seconds since the last good poll.
    `phase` is "poll" or "seed" so a startup 401 does not read as a poll
    failure. The caller logs these on the `poll_failed` event — that event
    name is load-bearing: the watchdog treats a daemon as backing off
    (not hung) only when its last log line is a `poll_failed`."""
    fields: dict[str, Any] = {
        "attempt": attempt,
        "max_failures": max_attempts,
        "backoff_secs": backoff_secs,
        "error": _redact_auth_value(str(e)),
        "status": getattr(e, "status", None),
        "failure_kind": "auth",
        "phase": phase,
        "uptime_secs": round(clock() - started_at, 1),
        "secs_since_last_good_poll": (
            round(clock() - last_good_poll, 1) if last_good_poll is not None else None),
    }
    for key in ("www_authenticate", "body"):
        value = _redact_auth_value(getattr(e, key, None))
        if value is not None:
            fields[key] = value
    return fields


def _refresh_auth(source: Source) -> None:
    """Re-fetch the credential after a 401, when the adapter supports it,
    so the retry is a fresh-auth attempt instead of a replay with the same
    dead token. Adapters without `refresh_auth` retry with the same
    credential, as before. A failed refresh is logged, never raised: the
    401 it follows is the failure the ladder counts, and the retry still
    happens — the next 401 (or a success) decides the outcome. Callers
    defer this until after the backoff sleep (a `refresh_pending` flag
    consumed at the top of the next pass), so the retry gets the newest
    credential and no log line lands between the 401's `poll_failed` and
    the sleep — the watchdog reads only the last log line, and requires
    `poll_failed`, to tell backing-off from hung."""
    refresh = getattr(source, "refresh_auth", None)
    if not callable(refresh):
        return
    try:
        result = refresh()
    except Exception as e:  # noqa: BLE001 - a failed refresh must not mask the 401
        log("warn", "auth_refresh_failed", error=_redact_auth_value(str(e)),
            status=getattr(e, "status", None))
        return
    if inspect.isawaitable(result):
        # An async refresh is a contract violation, not a refresh: the
        # daemon has no event loop, so the awaitable would be dropped
        # unawaited and the retry would replay the dead token. Close it
        # when it is a coroutine (only coroutines can be closed) and log
        # it as a failed refresh — the ladder still counts the original
        # 401. inspect.iscoroutine alone would miss a Future, a Task, or
        # a custom __await__, which would be silently dropped as a
        # successful refresh.
        if inspect.iscoroutine(result):
            result.close()
            detail = "a coroutine"
        else:
            detail = "an awaitable"
        log("warn", "auth_refresh_failed",
            error=f"refresh_auth must be synchronous (returned {detail})")


def is_not_found_error(e: BaseException) -> bool:
    # A deleted thread parent: the adapter maps its source's not-found
    # signal to status 404 (Slack `thread_not_found`, the gateway's
    # `thread_not_found` tool error). The daemon drops the parent instead
    # of warning about it on every rotation until retention prunes it.
    return getattr(e, "status", None) == 404


# --------------------------------------------------------------------------
# Thread-reply sweep

# threads.json: {"channels": {channel_id: {parent_cursor:
#   {"last_reply": cursor | None, "last_checked": ISO, "last_activity": ISO}}}}
# last_reply None means registered but not yet baselined: the first sweep
# fetch records the newest reply cursor and queues nothing.
ThreadEntry = dict[str, Any]
Threads = dict[str, dict[str, ThreadEntry]]
THREADS_FILE = "threads.json"


def _thread_capable(source: Source) -> bool:
    return callable(getattr(source, "fetch_thread", None))


def _iso_to_epoch(s: Any) -> float:
    try:
        dt = datetime.fromisoformat(str(s))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        # Convert, don't overwrite: .replace(tzinfo=...) on an aware value
        # keeps the wall time and shifts the instant by the offset.
        return dt.astimezone(timezone.utc).timestamp()
    except (ValueError, TypeError):
        return 0.0  # unparseable: treat as ancient, so pruning drops it


def _now_us() -> str:
    # Microsecond ISO timestamps: the sweep orders threads by last_checked,
    # and second-resolution stamps tie when polls run inside one second
    # (notably in tests), collapsing the round-robin to insertion order.
    return datetime.now(timezone.utc).isoformat()


def load_threads(path: str) -> tuple[Threads, bool]:
    """Load `threads.json`. Returns (threads, needs_seed): needs_seed is
    True when the file was missing or unreadable, so run() seeds once from
    channel history (parents posted before the sweep existed). A file that
    parses but has a wrong shape also seeds - it carries no usable state.
    A file that loads partially (some channels malformed) does NOT seed:
    the surviving state is still state, and the channel loop re-registers
    live parents going forward."""
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}, True
    except (json.JSONDecodeError, OSError):
        # Corrupt state is logged, not silently re-baselined: starting empty
        # forgets the tracked threads (their later replies are missed until
        # the parent is seen in a channel fetch again), it never re-queues.
        # The seed (run separately) re-registers the recent parents, so the
        # loss is bounded to threads older than the seed's fetch window.
        log("warn", "threads_state_unreadable",
            detail="starting with empty thread state; tracked threads are forgotten")
        return {}, True
    if not isinstance(data, dict):
        log("warn", "threads_state_unreadable",
            detail="thread state has the wrong shape; starting empty")
        return {}, True
    chans = data.get("channels")
    if not isinstance(chans, dict):
        log("warn", "threads_state_unreadable",
            detail="thread state has the wrong shape; starting empty")
        return {}, True
    out: Threads = {}
    for ch_id, parents in chans.items():
        if not isinstance(parents, dict):
            continue
        entries: dict[str, ThreadEntry] = {}
        for parent, e in parents.items():
            if isinstance(e, dict) and "last_reply" in e:
                entries[str(parent)] = {
                    "last_reply": e.get("last_reply"),
                    "last_checked": str(e.get("last_checked", "")),
                    "last_activity": str(e.get("last_activity", "")),
                }
        if entries:
            out[str(ch_id)] = entries
    return out, False


def save_threads(config: Config, threads: Threads) -> None:
    os.makedirs(config.state_dir, exist_ok=True)
    atomic_write_json(os.path.join(config.state_dir, THREADS_FILE),
                      {"channels": threads})


def _save_threads_best_effort(config: Config, threads: Threads) -> None:
    # The exit paths call this before giving up: thread state holds replies
    # already appended to the queue, and losing it re-queues them. A failed
    # save must not mask the exit, so it warns instead of raising.
    try:
        save_threads(config, threads)
    except Exception as e:  # noqa: BLE001 - exit must proceed either way
        log("warn", "thread_save_failed", error=str(e)[:500])


def seed_threads(config: Config, source: Source, threads: Threads) -> int:
    """One-time upgrade seed, run when `threads.json` was missing or
    unreadable. Fetches each channel's recent history (`since=None`) and
    registers those parents in baseline mode (`last_reply=None`): their
    existing replies are history, not new work - the parent itself is
    already past the channel cursor, so the worker would never see them
    otherwise. Returns parents registered. Best-effort per channel: a
    non-auth failure warns and moves on (the poll loop still runs); a 401
    propagates so run() retries it under the auth budget instead of polling
    on a dead credential."""
    seeded = 0
    for ch in config.channels:
        try:
            items = source.fetch(ch, None)
        except Exception as e:  # one bad channel must not block the seed
            if is_auth_error(e):
                raise
            log("warn", "thread_seed_failed", channel=ch.name,
                error=str(e)[:500], status=getattr(e, "status", None))
            continue
        if not isinstance(items, list):
            log("warn", "thread_seed_failed", channel=ch.name,
                error="unexpected non-list response")
            continue
        before = len(threads.get(ch.id, {}))
        _register_parents(source, ch, items, threads, live=False)
        seeded += len(threads.get(ch.id, {})) - before
    log("info", "thread_seed", seeded=seeded)
    return seeded


def _register_parents(source: Source, channel: Channel, items: list[Item],
                      threads: Threads, *, live: bool) -> None:
    # Every fetched item becomes a tracked thread parent - a parent that has
    # no replies yet can gain its first one at any time, and the daemon never
    # sees it again once it passes the channel cursor, so "has replies now"
    # cannot be the registration test. Registration is idempotent, so a poll
    # that fails before the state is saved simply re-registers the same
    # parents next poll.
    #
    # `live` is True when the items came from a live fetch (`since` set):
    # the parent starts at its own cursor, so its first sweep queues every
    # reply - duplicates beat misses, and the worker reads the thread first
    # and skips work already handled. `live` is False for history (a
    # baseline poll, `since` None) and for the upgrade seed: the parent
    # baselines (`last_reply` None), so its first sweep records the newest
    # reply cursor and queues nothing.
    now = _now_us()
    chan = threads.setdefault(channel.id, {})
    for item in items:
        parent = source.cursor_of(item)
        if parent not in chan:
            chan[parent] = {"last_reply": parent if live else None,
                            "last_checked": "", "last_activity": now}


def _prune_threads(config: Config, threads: Threads) -> None:
    now = time.time()
    retention_secs = config.thread_retention_days * 86400
    known = {ch.id for ch in config.channels}
    pruned_retention = 0
    pruned_cap = 0
    dropped_channels = 0
    for ch_id in list(threads):
        if ch_id not in known:
            # Channel left the config: its threads are dead, not merely
            # quiet — drop them now instead of waiting out retention.
            dropped_channels += 1
            del threads[ch_id]
            continue
        parents = threads[ch_id]
        for parent in list(parents):
            if now - _iso_to_epoch(parents[parent].get("last_activity")) > retention_secs:
                pruned_retention += 1
                del parents[parent]
        if not parents:
            del threads[ch_id]
    total = sum(len(p) for p in threads.values())
    if total > config.max_tracked_threads:
        flat = sorted(
            ((e.get("last_activity", ""), ch_id, parent)
             for ch_id, ps in threads.items() for parent, e in ps.items()),
            key=lambda t: t[0])
        for _, ch_id, parent in flat[:total - config.max_tracked_threads]:
            pruned_cap += 1
            del threads[ch_id][parent]
            if not threads[ch_id]:
                del threads[ch_id]
    if pruned_retention or pruned_cap or dropped_channels:
        # A prune is silent data loss if nobody notices: a quiet thread
        # that gains a reply after this is never queued. Say so, with
        # counts, so a too-short retention (or a wrongly removed channel)
        # is visible in the logs instead of discovered from a missed reply.
        log("warn", "threads_pruned", retention=pruned_retention, cap=pruned_cap,
            removed_channels=dropped_channels,
            remaining=sum(len(p) for p in threads.values()))


def _sweep_threads(config: Config, source: Source, threads: Threads) -> int:
    """One sweep round: fetch up to thread_sweep_per_poll tracked threads and
    queue their new replies. Returns replies queued. A failed thread fetch is
    skipped (warn) and does not fail the poll; a 401 re-raises so the daemon
    retries it (exiting only after `max_consecutive_auth_failures`
    consecutive 401s); a 404 drops the parent (it was deleted - warning about it on
    every rotation until retention prunes it helps nobody). Delivery is
    at-least-once: a parent from a live fetch starts at its own cursor, so
    its first sweep queues every reply; only history or seeded parents
    baseline. A parent's last_reply advances only after its batch append
    succeeds, so a mid-sweep failure re-queues instead of losing replies."""
    budget = config.thread_sweep_per_poll
    if budget <= 0:
        return 0
    channels = {ch.id: ch for ch in config.channels}
    # Only configured channels are candidates: entries for a channel that
    # left the config never succeed, so slicing before this filter would
    # let them wedge the budget forever (they sort first and never move).
    candidates = sorted(
        ((e.get("last_checked", ""), ch_id, parent)
         for ch_id, ps in threads.items() if ch_id in channels
         for parent, e in ps.items()),
        key=lambda t: t[0])
    queued = 0
    now = _now_us()
    for _, ch_id, parent in candidates[:budget]:
        ch = channels[ch_id]
        entry = threads[ch_id][parent]
        # `since` is the last reply already queued, or the parent cursor
        # for a parent not yet baselined: the adapter returns every reply
        # newer than it (paging internally), so a thread past one page
        # still delivers its newest reply.
        since = entry["last_reply"] if entry["last_reply"] is not None else parent
        try:
            replies = source.fetch_thread(ch, parent, since)
        except Exception as e:  # one bad thread must not stall the poll
            if is_auth_error(e):
                raise
            if is_not_found_error(e):
                # The parent was deleted: drop it now instead of warning
                # about it on every rotation until retention prunes it.
                del threads[ch_id][parent]
                if not threads[ch_id]:
                    del threads[ch_id]
                log("info", "thread_parent_gone", channel=ch.name, parent=parent)
                continue
            # Stamp the check so a permanently failing thread rotates to
            # the back instead of wedging the budget forever.
            entry["last_checked"] = now
            log("warn", "thread_failed", channel=ch.name, parent=parent,
                error=str(e)[:500], status=getattr(e, "status", None))
            continue
        if not isinstance(replies, list):
            entry["last_checked"] = now
            log("warn", "thread_failed", channel=ch.name, parent=parent,
                error="unexpected non-list response")
            continue
        entry["last_checked"] = now
        try:
            if entry.get("last_reply") is None:
                # First fetch baselines - history or seeded parents only:
                # live parents start at their own cursor, so they never
                # reach this branch. Record the newest reply cursor, queue
                # nothing. The parent itself is excluded first: an adapter
                # that returns it (Slack's conversations.replies does)
                # would otherwise baseline to the parent's cursor and
                # re-queue the thread's history as new work.
                non_parent = [r for r in replies if source.cursor_of(r) != parent]
                entry["last_reply"] = (source.cursor_of(non_parent[0])
                                       if non_parent else parent)
                # Baseline counts as activity, so the thread is not
                # pruned/evicted in the same poll it was first observed.
                entry["last_activity"] = now
                log("info", "thread_baseline", channel=ch.name, parent=parent,
                    seen=len(replies))
                continue
            new = [r for r in replies
                   if source.cursor_of(r) != parent and source.is_new(r, entry["last_reply"])]
            new.reverse()  # newest-first from the source; queue oldest first
            if new:
                append_queue(config, [json.dumps(source.to_queue_item(ch, r)) for r in new])
                queued += len(new)
                entry["last_reply"] = source.cursor_of(new[-1])
                entry["last_activity"] = now
                log("info", "thread_queued", channel=ch.name, parent=parent, count=len(new))
        except Exception as e:  # a poison reply or stuck queue must not kill the poll
            if is_auth_error(e):
                raise
            log("warn", "thread_failed", channel=ch.name, parent=parent,
                error=str(e)[:500], status=getattr(e, "status", None))
            continue
    _prune_threads(config, threads)
    return queued


# --------------------------------------------------------------------------
# Polling loop

def poll_once(config: Config, source: Source, cursors: dict[str, str],
              threads: Threads | None = None) -> int:
    """One pass over all channels. Mutates `cursors` (and `threads` when the
    sweep runs); returns items queued. Any adapter exception aborts the pass
    (the caller counts it as a failure); cursors already advanced for earlier
    channels stay advanced. `threads` None means no sweep (a direct caller
    that passes no thread state gets exactly the old behavior)."""
    queued = 0
    sweep_on = (threads is not None and config.thread_sweep_per_poll > 0
                and _thread_capable(source))
    for ch in config.channels:
        since = cursors.get(ch.id)
        items = source.fetch(ch, since)
        if not items:
            if since is None:
                # An empty first poll must NOT baseline: the next poll
                # would treat the whole recent history as new work.
                log("info", "baseline_empty", channel=ch.name)
            continue
        newest = source.cursor_of(items[0])
        if sweep_on:
            assert threads is not None
            _register_parents(source, ch, items, threads, live=(since is not None))
        if since is None:
            cursors[ch.id] = newest
            log("info", "baseline", channel=ch.name, cursor=newest, seen=len(items), queued=0)
            continue
        new = [i for i in items if source.is_new(i, since)]
        new.reverse()  # newest-first from the source; queue oldest first
        if new:
            append_queue(config, [json.dumps(source.to_queue_item(ch, i)) for i in new])
            queued += len(new)
            log("info", "queued", channel=ch.name, count=len(new), cursor=newest)
        # Advance only after the batch append succeeded; also moves past
        # trailing filtered items so they are not re-fetched every poll.
        cursors[ch.id] = newest
    if sweep_on:
        assert threads is not None
        queued += _sweep_threads(config, source, threads)
    return queued


def run(
    config: Config,
    source: Source,
    *,
    max_polls: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
    uniform: Callable[[float, float], float] = random.uniform,
) -> None:
    """The daemon loop. Returns on stop file or after max_polls; raises
    SystemExit(1) on persistent auth error (3 consecutive 401s by default),
    give-up or a held daemon lock."""
    lock_fd = take_daemon_lock(config)
    try:
        error_file = os.path.join(config.state_dir, "error.json")
        if os.path.exists(error_file):  # a fresh start clears the old marker
            os.unlink(error_file)
        log("info", "start", name=config.name, poll_secs=config.poll_secs,
            jitter_secs=config.poll_jitter_secs, stop_file=config.stop_file_name,
            channels=[c.name for c in config.channels])
        cursors = load_last_seen(os.path.join(config.state_dir, "last-seen.json"),
                                 config.channels[0].id)
        sweep_on = config.thread_sweep_per_poll > 0 and _thread_capable(source)
        threads: Threads = {}
        needs_seed = False
        if sweep_on:
            threads, needs_seed = load_threads(os.path.join(config.state_dir, THREADS_FILE))
        failures = 0
        # Consecutive 401s with no good poll between them. A 401 is retried
        # with a fresh auth attempt each time: the daemon asks the adapter
        # to re-fetch its credential (refresh_auth, when it has one) AFTER
        # the backoff sleep, just before the retry attempt — so the retry
        # gets the newest credential (a token that rotated mid-sleep is
        # picked up) and so no log line lands between the 401's
        # poll_failed and the sleep (the watchdog reads only the last log
        # line, and requires poll_failed, to tell backing-off from hung).
        # A refresh pending when the daemon stops is dropped: the
        # credential is discarded with the process. Only a run of
        # max_consecutive_auth_failures gives up.
        # Separate from `failures`: other errors neither reset this count
        # nor count toward it.
        auth_failures = 0
        refresh_pending = False
        polls = 0
        started_at = clock()
        last_good_poll: float | None = None
        if sweep_on and needs_seed:
            # Upgrade seed: threads.json was missing or unreadable, so
            # parents posted before the sweep existed are invisible to the
            # channel cursor. A failed seed must not create the file (the
            # next start re-seeds), so save only if a parent registered.
            # A 401 here retries under the same budget as a poll 401: a
            # gateway flap at startup is the same flap mid-run.
            while True:
                if refresh_pending:
                    # The previous seed 401's refresh, deferred past the
                    # backoff sleep so the retry is a fresh-auth attempt.
                    _refresh_auth(source)
                    refresh_pending = False
                try:
                    if seed_threads(config, source, threads) > 0:
                        save_threads(config, threads)
                    auth_failures = 0  # a clean seed proves the credential works
                    break
                except Exception as e:  # noqa: BLE001 - seed auth retries, anything else warns
                    if is_auth_error(e):
                        auth_failures += 1
                        step = config.auth_retry_backoff_secs[
                            min(auth_failures - 1, len(config.auth_retry_backoff_secs) - 1)]
                        log("warn", "poll_failed", **auth_log_fields(
                            e, phase="seed", attempt=auth_failures,
                            max_attempts=config.max_consecutive_auth_failures,
                            backoff_secs=step, started_at=started_at,
                            last_good_poll=last_good_poll, clock=clock))
                        if auth_failures >= config.max_consecutive_auth_failures:
                            write_error(config, "auth", _redact_auth_value(str(e)))
                            log("error", "auth_error", detail="exiting - check the credential")
                            raise SystemExit(1) from None
                        refresh_pending = True
                        sleep(max(config.poll_secs, step))
                        continue
                    log("warn", "thread_seed_failed", error=str(e)[:500],
                        status=getattr(e, "status", None))
                    break
        while True:
            if os.path.exists(config.stop_file):
                log("info", "stop", detail="stop file present")
                return
            if refresh_pending:
                # The previous pass's 401 refresh, deferred past the
                # backoff sleep so this retry is a fresh-auth attempt.
                # Runs before start = clock() so the refresh does not
                # inflate the poll duration (a slow refresh would
                # otherwise log a poll_slow for a fast poll).
                _refresh_auth(source)
                refresh_pending = False
            start = clock()
            backoff: float | None = None
            try:
                queued = poll_once(config, source, cursors, threads if sweep_on else None)
                # Heartbeat on every successful poll, even a quiet one.
                save_last_seen(config, cursors)
                if sweep_on:
                    save_threads(config, threads)
                failures = 0
                auth_failures = 0
                last_good_poll = clock()
                elapsed = clock() - start
                log("info", "poll_ok", queued=queued, duration_ms=round(elapsed * 1000))
            except Exception as e:  # noqa: BLE001 - every adapter failure is handled here
                elapsed = clock() - start
                if is_auth_error(e):
                    # Transient until proven otherwise: a gateway flap or a
                    # token mid-rotation 401s once and recovers. Retry with
                    # a fresh auth attempt: the adapter re-fetches its
                    # credential after the backoff sleep, just before the
                    # retry attempt (refresh_pending, consumed at the top
                    # of the next pass); exit only after
                    # max_consecutive_auth_failures in a row, so a truly
                    # dead credential still surfaces.
                    # A 401 does not touch the general `failures` budget.
                    auth_failures += 1
                    # First 401 sleeps auth_retry_backoff_secs[0], not the cap.
                    backoff = config.auth_retry_backoff_secs[
                        min(auth_failures - 1, len(config.auth_retry_backoff_secs) - 1)]
                    log("warn", "poll_failed", **auth_log_fields(
                        e, phase="poll", attempt=auth_failures,
                        max_attempts=config.max_consecutive_auth_failures,
                        backoff_secs=backoff, started_at=started_at,
                        last_good_poll=last_good_poll, clock=clock))
                    if sweep_on:
                        # Exiting — or retrying — with replies already
                        # appended but thread state still in memory: persist
                        # it first, or the restart re-queues them
                        # (at-least-once delivery means a duplicate, not a
                        # loss - but a clean exit need not pay it). A failed
                        # save warns and the exit proceeds.
                        _save_threads_best_effort(config, threads)
                    if auth_failures >= config.max_consecutive_auth_failures:
                        write_error(config, "auth", _redact_auth_value(str(e)))
                        log("error", "auth_error", detail="exiting - check the credential")
                        raise SystemExit(1) from None
                    refresh_pending = True
                else:
                    failures += 1
                    # First failure sleeps backoff_steps[0], not the cap.
                    backoff = config.backoff_steps_secs[min(failures - 1, len(config.backoff_steps_secs) - 1)]
                    log("warn", "poll_failed", attempt=failures, max_failures=config.max_failures,
                        backoff_secs=backoff, error=str(e)[:500], status=getattr(e, "status", None))
                    if sweep_on and failures >= config.max_failures:
                        # Exiting with replies already appended but thread
                        # state still in memory: persist it first, or the
                        # restart re-queues them (at-least-once delivery
                        # means a duplicate, not a loss - but a clean exit
                        # need not pay it). A failed save warns and the
                        # exit proceeds.
                        _save_threads_best_effort(config, threads)
                    if failures >= config.max_failures:
                        write_error(config, "consecutive_failures", e)
                        log("error", "give_up", failures=failures)
                        raise SystemExit(1) from None
            if elapsed > config.slow_call_secs:
                log("warn", "poll_slow", duration_ms=round(elapsed * 1000),
                    threshold_secs=config.slow_call_secs)
            polls += 1
            if max_polls is not None and polls >= max_polls:
                return
            sleep_s = config.poll_secs if backoff is None else max(config.poll_secs, backoff)
            sleep_s += uniform(-1, 1) * config.poll_jitter_secs
            sleep(max(5.0, sleep_s))
    finally:
        os.close(lock_fd)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Tier 1 poller daemon")
    ap.add_argument("--config", default=os.environ.get("POLLER_CONFIG"),
                    help="path to the JSON config (or set POLLER_CONFIG)")
    args = ap.parse_args(argv)
    try:
        if not args.config:
            raise ConfigError("config: pass --config PATH or set POLLER_CONFIG")
        config = load_config(args.config)
        source = load_source(config)
    except ConfigError as e:
        log("error", "config_error", detail=str(e))
        raise SystemExit(2) from None
    run(config, source)


if __name__ == "__main__":
    main()
