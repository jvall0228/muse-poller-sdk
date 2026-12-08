import fcntl
import json
import os
import threading

import daemon
import pytest
from daemon import Config, ConfigError, SourceError, parse_config, run
from fake_adapter import FakeSource


def make_config(tmp_path, **over):
    raw = {
        "name": "test watcher", "state_dir_name": "s", "stop_file_name": "stop",
        "poll_secs": 60, "poll_jitter_secs": 0, "backoff_steps_secs": [60, 120, 300],
        "slow_call_secs": 10, "call_timeout_secs": 30, "max_failures": 3,
        "channels": [{"id": "c1", "name": "team-queue"}],
        "adapter": "fake_adapter", "adapter_options": {"self_id": "bot"},
        "state_root": str(tmp_path), "queue_lock_wait_secs": 5,
    }
    raw.update(over)
    return parse_config(raw)


def read_json(path):
    with open(path) as f:
        return json.load(f)


def queue_lines(cfg):
    p = os.path.join(cfg.state_dir, "queue.jsonl")
    if not os.path.exists(p):
        return []
    with open(p) as f:
        return [json.loads(line) for line in f]


def test_baseline_then_new_items_queued(tmp_path, capsys):
    cfg = make_config(tmp_path)
    src = FakeSource()
    src.push("c1", "old")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    assert queue_lines(cfg) == []  # baseline queues nothing
    src.push("c1", "hello")
    src.push("c1", "from bot", author="bot")  # own line filtered
    src.push("c1", "second")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    lines = queue_lines(cfg)
    assert [x["text"] for x in lines] == ["hello", "second"]  # oldest first
    assert lines[0] == {"id": "2", "channel_id": "c1", "channel_name": "team-queue",
                        "author_id": "alice", "text": "hello"}
    ls = read_json(os.path.join(cfg.state_dir, "last-seen.json"))
    assert ls["channels"] == {"c1": "4"}  # advanced past the filtered tail too


def test_empty_poll_heartbeat_and_unbaselined(tmp_path):
    cfg = make_config(tmp_path)
    src = FakeSource()
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    ls = read_json(os.path.join(cfg.state_dir, "last-seen.json"))
    assert ls["channels"] == {}  # empty first poll stays unbaselined
    assert "polled_at" in ls
    first = ls["polled_at"]
    src.push("c1", "x")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    assert queue_lines(cfg) == []  # still baselines, not queued
    # quiet poll: cursor unchanged, heartbeat written
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    ls2 = read_json(os.path.join(cfg.state_dir, "last-seen.json"))
    assert ls2["channels"] == {"c1": "1"} and ls2["polled_at"] >= first


def test_backoff_then_give_up(tmp_path, capsys):
    cfg = make_config(tmp_path)
    src = FakeSource()
    src.fail("c1", 500)
    sleeps = []
    with pytest.raises(SystemExit) as ei:
        run(cfg, src, sleep=sleeps.append)
    assert ei.value.code == 1
    assert sleeps == [60, 120]  # first failure sleeps step 0; no sleep after giving up
    err = read_json(os.path.join(cfg.state_dir, "error.json"))
    assert err["kind"] == "consecutive_failures"
    assert not os.path.exists(os.path.join(cfg.state_dir, "last-seen.json"))
    events = [json.loads(x) for x in capsys.readouterr().err.splitlines()]
    failed = [e for e in events if e["event"] == "poll_failed"]
    assert [e["attempt"] for e in failed] == [1, 2, 3]
    assert failed[0]["backoff_secs"] == 60
    assert events[-1]["event"] == "give_up"


def test_backoff_caps_and_resets(tmp_path):
    cfg = make_config(tmp_path, max_failures=10, backoff_steps_secs=[10, 20], poll_secs=5,
                      call_timeout_secs=5)
    src = FakeSource()
    src.fail("c1", 503)
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        if len(sleeps) == 4:
            src.recover("c1")

    run(cfg, src, max_polls=6, sleep=sleep)
    assert sleeps == [10, 20, 20, 20, 5]  # capped, then poll interval after recovery


def test_401_retries_then_exits_after_three(tmp_path, capsys):
    # Spec (Dec 8): a 401 is transient until proven otherwise — retry with
    # a fresh auth attempt, exit only after 3 consecutive 401s. Sweep off so
    # the 401s hit the poll loop, not the upgrade seed.
    cfg = make_config(tmp_path, max_failures=5, thread_sweep_per_poll=0)
    src = FakeSource()
    src.fail("c1", 401, "token 401 expired")
    sleeps = []
    with pytest.raises(SystemExit) as ei:
        run(cfg, src, sleep=sleeps.append)
    assert ei.value.code == 1
    assert read_json(os.path.join(cfg.state_dir, "error.json"))["kind"] == "auth"
    assert len(src.calls) == 3  # initial + 2 retries, then exit
    assert sleeps == [60, 60]  # max(poll 60, step 15), max(poll 60, step 60)
    assert not os.path.exists(os.path.join(cfg.state_dir, "last-seen.json"))
    events = [json.loads(x) for x in capsys.readouterr().err.splitlines()]
    failed = [e for e in events if e["event"] == "poll_failed"]
    assert [e["attempt"] for e in failed] == [1, 2, 3]
    assert [e["backoff_secs"] for e in failed] == [15, 60, 180]
    assert all(e["failure_kind"] == "auth" and e["phase"] == "poll" for e in failed)
    assert all(e["status"] == 401 for e in failed)
    assert events[-1]["event"] == "auth_error"


def test_401_then_recovery_no_exit(tmp_path, capsys):
    # A single 401 followed by a good poll: no exit, no error marker, and
    # the 15s first backoff is what the daemon slept (poll_secs 5, so the
    # poll floor does not hide the step). Sweep off so the 401 hits the
    # poll loop, not the upgrade seed.
    cfg = make_config(tmp_path, max_failures=5, poll_secs=5, call_timeout_secs=5,
                      backoff_steps_secs=[10, 20], thread_sweep_per_poll=0)
    src = FakeSource()
    src.fail("c1", 401, "token expired")
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        src.recover("c1")  # the retry's fresh auth attempt succeeds

    run(cfg, src, max_polls=2, sleep=sleep)
    assert sleeps == [15]
    assert len(src.calls) == 2
    assert not os.path.exists(os.path.join(cfg.state_dir, "error.json"))
    assert "polled_at" in read_json(os.path.join(cfg.state_dir, "last-seen.json"))
    events = [json.loads(x) for x in capsys.readouterr().err.splitlines()]
    failed = [e for e in events if e["event"] == "poll_failed"]
    assert len(failed) == 1
    assert failed[0]["attempt"] == 1 and failed[0]["backoff_secs"] == 15
    assert failed[0]["failure_kind"] == "auth" and failed[0]["phase"] == "poll"
    assert failed[0]["uptime_secs"] is not None
    assert failed[0]["secs_since_last_good_poll"] is None  # no good poll yet
    assert any(e["event"] == "poll_ok" for e in events)


def test_401_good_poll_resets_count(tmp_path):
    # "Any good poll resets the count": 401, good poll, 401, good poll —
    # the daemon never reaches 3 consecutive 401s and never exits. Sweep
    # off so the 401s hit the poll loop, not the upgrade seed.
    cfg = make_config(tmp_path, max_failures=10, poll_secs=5, call_timeout_secs=5,
                      backoff_steps_secs=[10, 20], thread_sweep_per_poll=0)
    src = FakeSource()
    src.fail("c1", 401, "token expired")
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        if len(sleeps) == 1:
            src.recover("c1")  # retry succeeds
        elif len(sleeps) == 2:
            src.fail("c1", 401, "token expired again")  # fail again after the good poll
        elif len(sleeps) == 3:
            src.recover("c1")

    run(cfg, src, max_polls=4, sleep=sleep)
    assert sleeps == [15, 5, 15]  # auth backoff, poll interval, auth backoff
    assert len(src.calls) == 4
    assert not os.path.exists(os.path.join(cfg.state_dir, "error.json"))


def test_401_interleaved_with_other_errors(tmp_path, capsys):
    # 401, 500, 401, 500, 401: no good poll between the 401s, so the auth
    # count reaches 3 and the daemon exits on auth — not on the general
    # give-up (only 2 non-auth failures, max_failures is 5). Sweep off so
    # the upgrade seed cannot consume sequence entries first.
    cfg = make_config(tmp_path, max_failures=5, thread_sweep_per_poll=0)
    src = FakeSource()
    src.fail_seq("c1", [(401, "token expired"), (500, "boom"), (401, "token expired"),
                        (500, "boom"), (401, "token expired")])
    sleeps = []
    with pytest.raises(SystemExit) as ei:
        run(cfg, src, sleep=sleeps.append)
    assert ei.value.code == 1
    assert read_json(os.path.join(cfg.state_dir, "error.json"))["kind"] == "auth"
    assert len(src.calls) == 5
    assert sleeps == [60, 60, 60, 120]  # auth 15->60, general 60, auth 60->60, general 120
    events = [json.loads(x) for x in capsys.readouterr().err.splitlines()]
    failed = [e for e in events if e["event"] == "poll_failed"]
    assert [e.get("failure_kind") for e in failed] == ["auth", None, "auth", None, "auth"]
    assert events[-1]["event"] == "auth_error"


def test_401_log_fields_and_redaction(tmp_path, capsys):
    # Spec point 2: each 401 logs status, WWW-Authenticate, body (no token
    # values), uptime, and seconds since the last good poll. One process:
    # poll 1 baselines (the last good poll), poll 2 401s, poll 3 recovers.
    cfg = make_config(tmp_path, max_failures=5, poll_secs=5, call_timeout_secs=5,
                      backoff_steps_secs=[10, 20])
    src = FakeSource()
    src.push("c1", "seed")
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        if len(sleeps) == 1:
            src.fail("c1", 401, "token expired",
                     www_authenticate='Bearer realm="api", error="invalid_token"',
                     body='{"error": "invalid_auth", "token": "sk-live-0123456789abcdef"}')
        elif len(sleeps) == 2:
            src.recover("c1")

    run(cfg, src, max_polls=3, sleep=sleep)
    assert sleeps == [5, 15]  # poll interval, then the first auth backoff
    err = capsys.readouterr().err
    assert "sk-live-0123456789abcdef" not in err  # the token never reaches the log
    events = [json.loads(x) for x in err.splitlines()]
    failed = [e for e in events if e["event"] == "poll_failed"]
    assert len(failed) == 1
    f = failed[0]
    assert f["status"] == 401
    assert f["www_authenticate"] == 'Bearer realm="api", error="invalid_token"'
    assert f["body"] == '{"error": "invalid_auth", "token": "<redacted>"}'
    assert f["uptime_secs"] is not None and f["uptime_secs"] >= 0
    assert f["secs_since_last_good_poll"] is not None and f["secs_since_last_good_poll"] >= 0
    assert f["failure_kind"] == "auth" and f["phase"] == "poll"


def test_redact_auth_value():
    from daemon import _redact_auth_value
    assert _redact_auth_value(None) is None
    # A long Bearer token is masked; a Bearer challenge stays readable.
    assert _redact_auth_value("Bearer xoxb-123456789012-1234567890123-AbCdEfGh") == \
        "Bearer <redacted>"
    assert _redact_auth_value('Bearer realm="api", error="invalid_token"') == \
        'Bearer realm="api", error="invalid_token"'
    # Credential keys redact their value, quoted (JSON) or bare; the error
    # name `invalid_token` is a value, not a key, and stays.
    assert _redact_auth_value('{"token": "sk-live-0123456789abcdef"}') == \
        '{"token": "<redacted>"}'
    assert _redact_auth_value("api-key: hunter2hunter2") == "api-key: <redacted>"
    assert _redact_auth_value("slack: invalid_auth") == "slack: invalid_auth"
    assert _redact_auth_value("token 401 expired") == "token 401 expired"
    # A bare surrogate or Slack token with no label is masked too: a
    # refresh error echoing client stderr can carry one unlabelled.
    assert _redact_auth_value("surrogate hsurr:AbCdEfGh0123456789abcdefg expired") == \
        "surrogate <redacted> expired"
    assert _redact_auth_value("token xoxb-123456789012-1234567890123-AbCdEfGh failed") == \
        "token <redacted> failed"
    assert _redact_auth_value("token xoxp-123456789012-1234567890123-AbCdEfGh failed") == \
        "token <redacted> failed"
    assert _redact_auth_value("token xoxe-123456789012-1234567890123-AbCdEfGh failed") == \
        "token <redacted> failed"
    assert _redact_auth_value("app xapp-1-A09B1C2D3E4F5G6H7I8J9K0L failed") == \
        "app <redacted> failed"
    assert len(_redact_auth_value("x" * 600)) == 500  # truncated


def test_auth_config_validation_and_defaults(tmp_path):
    cfg = make_config(tmp_path)
    assert cfg.auth_retry_backoff_secs == [15.0, 60.0, 180.0]
    assert cfg.max_consecutive_auth_failures == 3
    cfg2 = make_config(tmp_path, auth_retry_backoff_secs=[5, 10],
                       max_consecutive_auth_failures=2)
    assert cfg2.auth_retry_backoff_secs == [5.0, 10.0]
    assert cfg2.max_consecutive_auth_failures == 2
    for patch in [{"auth_retry_backoff_secs": []}, {"auth_retry_backoff_secs": [0]},
                  {"auth_retry_backoff_secs": ["15"]},
                  {"auth_retry_backoff_secs": [float("nan")]},
                  {"auth_retry_backoff_secs": [float("inf")]},
                  {"max_consecutive_auth_failures": 0},
                  {"max_consecutive_auth_failures": 1.5}]:
        with pytest.raises(ConfigError):
            make_config(tmp_path, **patch)


def test_401_refresh_called_before_retry(tmp_path):
    # The retry must be a fresh-auth attempt: after the 401 the daemon
    # asks the adapter to re-fetch its credential, after the backoff
    # sleep and before the retry attempt. A good poll refreshes nothing.
    cfg = make_config(tmp_path, max_failures=5, poll_secs=5, call_timeout_secs=5,
                      backoff_steps_secs=[10, 20], thread_sweep_per_poll=0)
    src = FakeSource()
    src.fail("c1", 401, "token expired")
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        src.recover("c1")  # the retry's fresh auth attempt succeeds

    run(cfg, src, max_polls=2, sleep=sleep)
    assert sleeps == [15]
    assert len(src.calls) == 2
    assert src.refresh_calls == ["refresh"]  # once, after the 401 — never on success
    assert not os.path.exists(os.path.join(cfg.state_dir, "error.json"))


def test_401_refresh_called_each_retry_not_on_exit(tmp_path):
    # Three consecutive 401s: the daemon refreshes after the 1st and 2nd
    # (both are retried) but not after the 3rd — it exits instead.
    cfg = make_config(tmp_path, max_failures=5, thread_sweep_per_poll=0)
    src = FakeSource()
    src.fail("c1", 401, "token expired")
    sleeps = []
    with pytest.raises(SystemExit) as ei:
        run(cfg, src, sleep=sleeps.append)
    assert ei.value.code == 1
    assert read_json(os.path.join(cfg.state_dir, "error.json"))["kind"] == "auth"
    assert len(src.calls) == 3
    assert src.refresh_calls == ["refresh", "refresh"]
    assert sleeps == [60, 60]


def test_401_without_refresh_auth_retries_unchanged(tmp_path):
    # An adapter without refresh_auth: the daemon retries with the same
    # credential, exactly as before — no crash, no extra log event.
    cfg = make_config(tmp_path, max_failures=5, poll_secs=5, call_timeout_secs=5,
                      backoff_steps_secs=[10, 20], thread_sweep_per_poll=0)
    src = FakeSource(with_refresh=False)
    src.fail("c1", 401, "token expired")
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        src.recover("c1")

    run(cfg, src, max_polls=2, sleep=sleep)
    assert sleeps == [15]
    assert len(src.calls) == 2
    assert not os.path.exists(os.path.join(cfg.state_dir, "error.json"))


def test_401_refresh_failure_logged_and_ladder_continues(tmp_path, capsys):
    # Hostile input: the refresh itself fails with a 401 of its own. The
    # daemon must log it and keep counting the fetch 401s — the refresh
    # failure is not a second auth failure, and the ladder still exits
    # after 3.
    cfg = make_config(tmp_path, max_failures=5, thread_sweep_per_poll=0)
    src = FakeSource()
    src.fail("c1", 401, "token expired")
    src.refresh_error = SourceError("refresh exploded", status=401)
    sleeps = []
    with pytest.raises(SystemExit) as ei:
        run(cfg, src, sleep=sleeps.append)
    assert ei.value.code == 1
    assert read_json(os.path.join(cfg.state_dir, "error.json"))["kind"] == "auth"
    assert len(src.calls) == 3
    assert src.refresh_calls == ["refresh", "refresh"]
    assert sleeps == [60, 60]
    events = [json.loads(x) for x in capsys.readouterr().err.splitlines()]
    failed_refresh = [e for e in events if e["event"] == "auth_refresh_failed"]
    assert len(failed_refresh) == 2
    assert all(e["error"] == "refresh exploded" for e in failed_refresh)
    assert events[-1]["event"] == "auth_error"


def test_401_async_refresh_is_logged_not_awaited(tmp_path, capsys):
    # A refresh_auth that returns a coroutine is a contract violation:
    # the daemon has no event loop, so it closes the coroutine and logs
    # the refresh as failed instead of silently never refreshing (and no
    # "coroutine was never awaited" warning leaks).
    cfg = make_config(tmp_path, max_failures=5, poll_secs=5, call_timeout_secs=5,
                      backoff_steps_secs=[10, 20], thread_sweep_per_poll=0)
    src = FakeSource()
    src.fail("c1", 401, "token expired")

    async def refresh():
        src.refresh_calls.append("refresh")

    src.refresh_auth = refresh  # type: ignore[method-assign]
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        src.recover("c1")

    run(cfg, src, max_polls=2, sleep=sleep)
    assert sleeps == [15]
    assert len(src.calls) == 2
    assert src.refresh_calls == []  # the coroutine body never ran
    err = capsys.readouterr().err
    assert "coroutine was never awaited" not in err
    events = [json.loads(x) for x in err.splitlines()]
    failed_refresh = [e for e in events if e["event"] == "auth_refresh_failed"]
    assert len(failed_refresh) == 1
    assert "must be synchronous" in failed_refresh[0]["error"]


def test_401_failed_refresh_keeps_poll_failed_last_during_backoff(tmp_path, monkeypatch):
    # Duet review (PR #15): the watchdog's log_backoff() reads only the
    # last log line and requires poll_failed — a failed refresh logging
    # auth_refresh_failed after poll_failed makes a backing-off daemon
    # read as hung, and the watchdog kills it once the heartbeat goes
    # stale. The refresh runs after the backoff sleep now, so during the
    # sleep the last line is still poll_failed. (The fleet registry entry
    # currently has no heartbeat file, so the watchdog treats fleet as
    # process-only — but the discord/varisia pollers do, and the
    # invariant is the template's, not one instance's.)
    cfg = make_config(tmp_path, max_failures=5, thread_sweep_per_poll=0)
    src = FakeSource()
    src.fail("c1", 401, "token expired")
    src.refresh_error = SourceError("refresh exploded", status=401)
    events = []
    orig_log = daemon.log

    def spy(level, event, **fields):
        events.append(event)
        return orig_log(level, event, **fields)

    monkeypatch.setattr(daemon, "log", spy)
    last_at_sleep = []

    def sleep(s):
        # Snapshot the last log line at the moment the backoff sleep
        # starts: that is the line the watchdog reads during the sleep.
        last_at_sleep.append(events[-1] if events else None)
        if len(last_at_sleep) == 2:
            src.recover("c1")

    run(cfg, src, max_polls=3, sleep=sleep)
    assert last_at_sleep == ["poll_failed", "poll_failed"]
    # The refresh did fail (twice) — it just never gets the last word
    # during a backoff.
    assert events.count("auth_refresh_failed") == 2
    assert src.refresh_calls == ["refresh", "refresh"]


class _RotatingTokenSource:
    """Minimal source whose credential lives in a mutable holder, so the
    test can rotate it mid-sleep and see which value the retry presents.
    `fetch` returns no items (only the presented token matters)."""

    def __init__(self, holder):
        self.holder = holder
        self.current = holder["token"]
        self.presented = []
        self.fail_next = True

    def refresh_auth(self):
        self.current = self.holder["token"]

    def fetch(self, channel, since):
        self.presented.append(self.current)
        if self.fail_next:
            raise SourceError("token expired", status=401)
        return []

    def is_new(self, item, since):
        return False

    def cursor_of(self, item):
        return "0"

    def to_queue_item(self, channel, item):
        return {}


def test_401_retry_uses_token_rotated_during_backoff(tmp_path):
    # Duet review (PR #15): the refresh ran before the backoff sleep, so
    # the retry presented a credential read up to 60s earlier — a token
    # that rotated mid-sleep was missed until the next 401. The refresh
    # now runs after the sleep, so the retry presents the newest token.
    cfg = make_config(tmp_path, max_failures=5, poll_secs=5, call_timeout_secs=5,
                      backoff_steps_secs=[10, 20], thread_sweep_per_poll=0)
    holder = {"token": "old-token"}
    src = _RotatingTokenSource(holder)

    def sleep(s):
        holder["token"] = "new-token"  # rotation lands during the backoff
        src.fail_next = False

    run(cfg, src, max_polls=2, sleep=sleep)
    assert src.presented == ["old-token", "new-token"]


def test_401_failed_refresh_with_bare_token_is_redacted(tmp_path, capsys):
    # Duet review (PR #15): a refresh error echoing client stderr can
    # carry a bare hsurr: surrogate or xoxb- token; neither may reach
    # the log.
    cfg = make_config(tmp_path, max_failures=5, thread_sweep_per_poll=0)
    src = FakeSource()
    src.fail("c1", 401, "token expired")
    src.refresh_error = SourceError(
        "gateway stderr: surrogate hsurr:AbCdEfGh0123456789abcdefg "
        "and xoxb-123456789012-1234567890123-AbCdEfGh", status=401)
    with pytest.raises(SystemExit):
        run(cfg, src, sleep=lambda s: None)
    err = capsys.readouterr().err
    assert "hsurr:AbCdEfGh0123456789abcdefg" not in err
    assert "xoxb-123456789012-1234567890123-AbCdEfGh" not in err
    events = [json.loads(x) for x in err.splitlines()]
    failed_refresh = [e for e in events if e["event"] == "auth_refresh_failed"]
    assert len(failed_refresh) == 2
    assert all("<redacted>" in e["error"] for e in failed_refresh)


def test_401_awaitable_refresh_is_logged_not_dropped(tmp_path, capsys):
    # Duet review (PR #15): inspect.iscoroutine misses other awaitables
    # (a Future, a Task, a custom __await__) — the old check silently
    # dropped them as a successful refresh. Any awaitable is a contract
    # violation, logged as a failed refresh; only a coroutine is closed.
    cfg = make_config(tmp_path, max_failures=5, poll_secs=5, call_timeout_secs=5,
                      backoff_steps_secs=[10, 20], thread_sweep_per_poll=0)
    src = FakeSource()
    src.fail("c1", 401, "token expired")

    class _Awaitable:
        def __await__(self):
            yield from ()

    src.refresh_auth = lambda: _Awaitable()  # type: ignore[method-assign]
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        src.recover("c1")

    run(cfg, src, max_polls=2, sleep=sleep)
    assert sleeps == [15]
    assert len(src.calls) == 2
    events = [json.loads(x) for x in capsys.readouterr().err.splitlines()]
    failed_refresh = [e for e in events if e["event"] == "auth_refresh_failed"]
    assert len(failed_refresh) == 1
    assert "must be synchronous" in failed_refresh[0]["error"]


def test_message_text_401_is_not_auth(tmp_path):
    cfg = make_config(tmp_path, max_failures=2)
    src = FakeSource()
    src.fail("c1", 500, "id 401 failed")
    with pytest.raises(SystemExit):
        run(cfg, src, sleep=lambda s: None)
    assert read_json(os.path.join(cfg.state_dir, "error.json"))["kind"] == "consecutive_failures"


def test_second_instance_refused(tmp_path, capsys):
    cfg = make_config(tmp_path)
    os.makedirs(cfg.state_dir)
    fd = os.open(os.path.join(cfg.state_dir, "daemon.lock"), os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with pytest.raises(SystemExit) as ei:
            run(cfg, FakeSource(), max_polls=1, sleep=lambda s: None)
        assert ei.value.code == 1
        assert "already_running" in capsys.readouterr().err
    finally:
        os.close(fd)
    run(cfg, FakeSource(), max_polls=1, sleep=lambda s: None)  # lock released by run


def test_stop_file_ends_loop_cleanly(tmp_path, capsys):
    cfg = make_config(tmp_path)
    src = FakeSource()
    calls = []

    def sleep(s):
        calls.append(s)
        open(cfg.stop_file, "w").close()

    run(cfg, src, sleep=sleep)  # returns, does not raise
    assert len(calls) == 1
    assert '"event": "stop"' in capsys.readouterr().err


def test_start_clears_old_error_marker(tmp_path):
    cfg = make_config(tmp_path)
    os.makedirs(cfg.state_dir)
    with open(os.path.join(cfg.state_dir, "error.json"), "w") as f:
        f.write("{}")
    run(cfg, FakeSource(), max_polls=1, sleep=lambda s: None)
    assert not os.path.exists(os.path.join(cfg.state_dir, "error.json"))


def test_append_waits_for_queue_lock(tmp_path):
    cfg = make_config(tmp_path)
    os.makedirs(cfg.state_dir)
    lock_fd = os.open(os.path.join(cfg.state_dir, "queue.lock"), os.O_RDWR | os.O_CREAT)
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    done = threading.Event()

    def appender():
        daemon.append_queue(cfg, ['{"a": 1}'])
        done.set()

    t = threading.Thread(target=appender)
    t.start()
    assert not done.wait(0.4)  # blocked while we hold the lock
    assert queue_lines(cfg) == []
    fcntl.flock(lock_fd, fcntl.LOCK_UN)
    os.close(lock_fd)
    assert done.wait(5)
    t.join()
    assert queue_lines(cfg) == [{"a": 1}]


def test_append_reopens_after_rename(tmp_path):
    cfg = make_config(tmp_path)
    daemon.append_queue(cfg, ['{"n": 1}'])
    q = os.path.join(cfg.state_dir, "queue.jsonl")
    os.rename(q, q + ".archive")  # what the rotator does under the lock
    daemon.append_queue(cfg, ['{"n": 2}'])
    assert queue_lines(cfg) == [{"n": 2}]


def test_append_lock_timeout_counts_as_failure(tmp_path):
    cfg = make_config(tmp_path, queue_lock_wait_secs=0.1, max_failures=1)
    src = FakeSource()
    src.push("c1", "a")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # baseline
    src.push("c1", "b")
    lock_fd = os.open(os.path.join(cfg.state_dir, "queue.lock"), os.O_RDWR | os.O_CREAT)
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    try:
        with pytest.raises(SystemExit):
            run(cfg, src, sleep=lambda s: None)
    finally:
        os.close(lock_fd)
    # cursor was not advanced past the unqueued item
    assert read_json(os.path.join(cfg.state_dir, "last-seen.json"))["channels"] == {"c1": "1"}


def test_slow_poll_logged(tmp_path, capsys):
    cfg = make_config(tmp_path)
    # Ticks: started_at, cycle start, last_good_poll, elapsed.
    ticks = iter([0.0, 0.0, 12.0, 12.0])
    run(cfg, FakeSource(), max_polls=1, sleep=lambda s: None, clock=lambda: next(ticks))
    events = [json.loads(x) for x in capsys.readouterr().err.splitlines()]
    assert any(e["event"] == "poll_slow" and e["level"] == "warn" for e in events)


def test_logs_are_json_lines(tmp_path, capsys):
    cfg = make_config(tmp_path)
    src = FakeSource()
    src.push("c1", "secret text")
    run(cfg, src, max_polls=2, sleep=lambda s: None)
    err = capsys.readouterr().err
    for line in err.splitlines():
        rec = json.loads(line)
        assert rec["level"] in ("info", "warn", "error")
        assert rec["event"] and rec["ts"].endswith("+00:00")
    assert {json.loads(x)["event"] for x in err.splitlines()} >= {"start", "baseline", "poll_ok"}
    assert "secret text" not in err


def test_legacy_last_seen_ts_is_honoured(tmp_path):
    cfg = make_config(tmp_path)
    os.makedirs(cfg.state_dir)
    with open(os.path.join(cfg.state_dir, "last-seen.json"), "w") as f:
        json.dump({"ts": "1", "polled_at": "x"}, f)
    src = FakeSource()
    src.push("c1", "a")
    src.push("c1", "b")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    assert [x["text"] for x in queue_lines(cfg)] == ["b"]


@pytest.mark.parametrize("patch", [
    {"poll_secs": 0}, {"call_timeout_secs": 90}, {"backoff_steps_secs": []},
    {"max_failures": 0}, {"channels": []}, {"adapter": ""}, {"state_dir_name": "a/b"},
    {"channels": [{"id": "x", "name": "a"}, {"id": "x", "name": "b"}]},
])
def test_config_validation_fails_fast(tmp_path, patch):
    with pytest.raises(ConfigError):
        make_config(tmp_path, **patch)


def test_load_source_from_file_path_and_missing_make_source(tmp_path):
    here = os.path.dirname(os.path.abspath(__file__))
    cfg = make_config(tmp_path, adapter=os.path.join(here, "fake_adapter.py"))
    assert type(daemon.load_source(cfg)).__name__ == "FakeSource"
    (tmp_path / "bad.py").write_text("x = 1\n")
    with pytest.raises(ConfigError):
        daemon.load_source(make_config(tmp_path, adapter=str(tmp_path / "bad.py")))
    with pytest.raises(ConfigError):
        daemon.load_source(make_config(tmp_path, adapter="no_such_module_xyz"))


def test_example_config_parses():
    here = os.path.dirname(os.path.abspath(__file__))
    cfg = daemon.load_config(os.path.join(here, "..", "..", "local-subagent-poller", "templates",
                                          "poller.config.example.json"))
    assert isinstance(cfg, Config) and cfg.adapter == "example_http_adapter"
    assert hasattr(daemon.load_source(cfg), "fetch")


def test_cli_exit_codes(tmp_path):
    import subprocess
    import sys
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..",
                          "local-subagent-poller", "templates", "daemon.py")
    r = subprocess.run([sys.executable, script, "--config", str(tmp_path / "nope.json")],
                       capture_output=True, text=True, timeout=30, check=False)
    assert r.returncode == 2
    assert json.loads(r.stderr.splitlines()[-1])["event"] == "config_error"


# --- thread-reply sweep ---

class NoThreadSource(FakeSource):
    """Same as FakeSource but without thread methods (opt-out path)."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.fetch_thread = None


def threads_state(cfg):
    p = os.path.join(cfg.state_dir, "threads.json")
    return read_json(p)["channels"] if os.path.exists(p) else None


def test_thread_reply_queued_with_thread_ts(tmp_path):
    cfg = make_config(tmp_path)
    src = FakeSource()
    src.push("c1", "seed")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # baseline
    parent = src.push("c1", "task")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # parent queued + registered
    assert [x["text"] for x in queue_lines(cfg)] == ["task"]
    src.push_reply(parent["id"], "follow-up")
    src.push_reply(parent["id"], "second reply", author="bob")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    lines = queue_lines(cfg)
    assert [x["text"] for x in lines] == ["task", "follow-up", "second reply"]
    assert lines[1]["thread_ts"] == parent["id"]
    assert lines[2]["thread_ts"] == parent["id"]
    assert threads_state(cfg)["c1"][parent["id"]]["last_reply"] == "4"
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # no duplicates on re-poll
    assert len(queue_lines(cfg)) == 3


def test_thread_baseline_queues_nothing(tmp_path):
    cfg = make_config(tmp_path)
    src = FakeSource()
    parent = src.push("c1", "task")
    src.push_reply(parent["id"], "already here")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # baseline: both are history
    assert queue_lines(cfg) == []
    src.push_reply(parent["id"], "new reply")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    assert [x["text"] for x in queue_lines(cfg)] == ["new reply"]


def test_thread_bot_replies_filtered(tmp_path):
    cfg = make_config(tmp_path)
    src = FakeSource()
    src.push("c1", "seed")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    parent = src.push("c1", "task")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    src.push_reply(parent["id"], "from bot", author="bot")
    src.push_reply(parent["id"], "from alice")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    assert [x["text"] for x in queue_lines(cfg)] == ["task", "from alice"]


def test_thread_parent_gaining_first_reply_late(tmp_path):
    # The registration rule: a parent with no replies when first seen must
    # still be tracked, or its first reply (after it passes the cursor)
    # is missed forever.
    cfg = make_config(tmp_path)
    src = FakeSource()
    src.push("c1", "seed")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    parent = src.push("c1", "task")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # queued, no replies yet
    src.push("c1", "other")  # parent passes out of the fetch window
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    src.push_reply(parent["id"], "late first reply")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    assert [x["text"] for x in queue_lines(cfg)] == ["task", "other", "late first reply"]


def test_no_thread_support_behaves_as_before(tmp_path):
    cfg = make_config(tmp_path)
    src = NoThreadSource()
    src.push("c1", "seed")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    parent = src.push("c1", "task")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    src.push_reply(parent["id"], "never seen")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    assert [x["text"] for x in queue_lines(cfg)] == ["task"]
    assert threads_state(cfg) is None  # no threads.json, no extra calls
    assert src.thread_calls == []


def test_thread_fetch_failure_skipped_poll_succeeds(tmp_path):
    cfg = make_config(tmp_path)
    src = FakeSource()
    src.push("c1", "seed")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    parent = src.push("c1", "task")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    src.push_reply(parent["id"], "reply")
    src.fail_thread(parent["id"], 500)
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # skipped, poll still ok
    assert [x["text"] for x in queue_lines(cfg)] == ["task"]
    assert not os.path.exists(os.path.join(cfg.state_dir, "error.json"))
    assert "polled_at" in read_json(os.path.join(cfg.state_dir, "last-seen.json"))
    src.recover_thread(parent["id"])
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    assert [x["text"] for x in queue_lines(cfg)] == ["task", "reply"]


def test_thread_fetch_401_retries_then_exits(tmp_path):
    # A 401 from the sweep retries like a channel 401: 3 thread fetches,
    # then the exit.
    cfg = make_config(tmp_path)
    src = FakeSource()
    src.push("c1", "seed")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    parent = src.push("c1", "task")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    src.push_reply(parent["id"], "reply")
    src.fail_thread(parent["id"], 401, "token expired")
    before = len(src.thread_calls)
    with pytest.raises(SystemExit) as ei:
        run(cfg, src, sleep=lambda s: None)
    assert ei.value.code == 1
    assert read_json(os.path.join(cfg.state_dir, "error.json"))["kind"] == "auth"
    # The failing parent is fetched once per retry cycle (3 times); the
    # healthy parent is also swept once on the first cycle before the 401.
    assert len([c for c in src.thread_calls[before:] if c[0] == parent["id"]]) == 3


@pytest.mark.parametrize("patch", [
    {"thread_sweep_per_poll": -1}, {"thread_sweep_per_poll": "3"},
    {"thread_retention_days": 0}, {"thread_retention_days": "7"},
    {"thread_retention_days": float("nan")},
    {"thread_retention_days": float("inf")},
    {"poll_secs": float("nan")},
    {"max_tracked_threads": 0},
])
def test_thread_config_validation(tmp_path, patch):
    with pytest.raises(ConfigError):
        make_config(tmp_path, **patch)


def test_thread_pruning_by_retention(tmp_path):
    from datetime import datetime, timedelta, timezone
    cfg = make_config(tmp_path)
    os.makedirs(cfg.state_dir)
    old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    now = datetime.now(timezone.utc).isoformat()
    with open(os.path.join(cfg.state_dir, "threads.json"), "w") as f:
        json.dump({"channels": {"c1": {
            "1": {"last_reply": "1", "last_checked": old, "last_activity": old},
            "2": {"last_reply": "2", "last_checked": now, "last_activity": now},
        }}}, f)
    run(cfg, FakeSource(), max_polls=1, sleep=lambda s: None)
    assert set(threads_state(cfg)["c1"]) == {"2"}


def test_thread_pruning_by_cap(tmp_path):
    cfg = make_config(tmp_path, max_tracked_threads=2)
    src = FakeSource()
    src.push("c1", "seed")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    src.push("c1", "a")
    src.push("c1", "b")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    kept = threads_state(cfg)["c1"]
    assert len(kept) == 2 and "1" not in kept  # oldest (seed) evicted


def test_thread_sweep_budget_round_robin(tmp_path):
    cfg = make_config(tmp_path, thread_sweep_per_poll=1)
    src = FakeSource()
    src.push("c1", "seed")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    a = src.push("c1", "a")
    b = src.push("c1", "b")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # both queued; one thread swept
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # the other swept
    src.push_reply(a["id"], "reply a")
    src.push_reply(b["id"], "reply b")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # budget 1: the quiet seed thread
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # budget 1: one reply
    assert [x["text"] for x in queue_lines(cfg)] == ["a", "b", "reply b"]
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # the other next poll
    assert [x["text"] for x in queue_lines(cfg)] == ["a", "b", "reply b", "reply a"]


class ParentLeakingSource(FakeSource):
    """Hostile adapter: fetch_thread returns the parent itself (violating
    the contract). The daemon must skip it, not queue the parent again."""

    def fetch_thread(self, channel, parent_cursor, since):
        parent = next(i for i in self.items[channel.id] if i["id"] == parent_cursor)
        return [parent] + super().fetch_thread(channel, parent_cursor, since)


def test_thread_parent_returned_by_fetch_is_skipped(tmp_path):
    cfg = make_config(tmp_path)
    src = ParentLeakingSource()
    src.push("c1", "seed")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    parent = src.push("c1", "task")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # parent queued + registered
    src.push_reply(parent["id"], "follow-up")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    # The parent itself must not be re-queued; only the reply lands.
    assert [x["text"] for x in queue_lines(cfg)] == ["task", "follow-up"]


def test_thread_corrupt_state_starts_empty_never_requeues(tmp_path):
    cfg = make_config(tmp_path)
    src = FakeSource()
    src.push("c1", "seed")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    parent = src.push("c1", "task")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    src.push_reply(parent["id"], "follow-up")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # reply queued
    assert [x["text"] for x in queue_lines(cfg)] == ["task", "follow-up"]
    # Corrupt the thread state on disk, then poll again: the daemon must
    # keep polling and must not re-queue the history it forgot.
    with open(os.path.join(cfg.state_dir, "threads.json"), "w") as f:
        f.write("{not json")
    src.push("c1", "later")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    assert [x["text"] for x in queue_lines(cfg)] == ["task", "follow-up", "later"]


def test_thread_baseline_excludes_parent_leaked_by_fetch(tmp_path):
    # Review B1: the baseline must exclude the parent first. An adapter
    # that returns the parent (Slack's conversations.replies does) would
    # otherwise baseline to the parent's cursor and re-queue history.
    cfg = make_config(tmp_path)
    src = ParentLeakingSource()
    parent = src.push("c1", "task")
    src.push_reply(parent["id"], "already here")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # baseline: both are history
    assert queue_lines(cfg) == []
    src.push_reply(parent["id"], "new reply")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    assert [x["text"] for x in queue_lines(cfg)] == ["new reply"]


def test_thread_failing_thread_does_not_wedge_sweep(tmp_path):
    # Review S1: a permanently failing thread must rotate to the back of
    # the round-robin instead of consuming the budget every poll.
    cfg = make_config(tmp_path, thread_sweep_per_poll=1)
    src = FakeSource()
    src.push("c1", "seed")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    a = src.push("c1", "a")
    b = src.push("c1", "b")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # both queued; one swept
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # the other swept
    # Fail whichever of a/b was checked least recently (the one the sweep
    # would fetch first) and put the reply on the other.
    state = threads_state(cfg)["c1"]
    failing = a if state[a["id"]]["last_checked"] < state[b["id"]]["last_checked"] else b
    healthy = b if failing is a else a
    src.fail_thread(failing["id"], 500)
    src.push_reply(healthy["id"], "reply healthy")
    for _ in range(6):
        run(cfg, src, max_polls=1, sleep=lambda s: None)
        if "reply healthy" in [x["text"] for x in queue_lines(cfg)]:
            break
    assert "reply healthy" in [x["text"] for x in queue_lines(cfg)]


def test_thread_removed_channel_does_not_wedge_sweep(tmp_path):
    # Review S2: entries for a channel that left the config must not
    # consume the budget, and prune must drop them at once.
    cfg = make_config(tmp_path, channels=[{"id": "c1", "name": "team-queue"},
                                          {"id": "c2", "name": "other"}],
                      thread_sweep_per_poll=1)
    src = FakeSource()
    src.push("c1", "seed1")
    src.push("c2", "seed2")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # baseline both
    src.push("c1", "a")
    b = src.push("c2", "b")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # both queued + registered
    # b registers live (last_reply is set at registration), so a reply
    # pushed before its first sweep fetch queues instead of baselining away.
    for _ in range(6):
        if threads_state(cfg)["c2"].get(b["id"], {}).get("last_reply") is not None:
            break
        run(cfg, src, max_polls=1, sleep=lambda s: None)
    assert threads_state(cfg)["c2"][b["id"]]["last_reply"] is not None
    cfg2 = make_config(tmp_path, channels=[{"id": "c2", "name": "other"}],
                       thread_sweep_per_poll=1)
    src.push_reply(b["id"], "reply b")
    for _ in range(6):
        run(cfg2, src, max_polls=1, sleep=lambda s: None)
        if "reply b" in [x["text"] for x in queue_lines(cfg2)]:
            break
    assert "reply b" in [x["text"] for x in queue_lines(cfg2)]
    assert "c1" not in (threads_state(cfg2) or {})


class PoisonIsNewSource(FakeSource):
    """Adapter whose is_new raises on one reply: the sweep must skip that
    thread with a warn, not fail the poll (review S4)."""

    def is_new(self, item, since):
        if item.get("text") == "bad":
            raise ValueError("poison reply")
        return super().is_new(item, since)


def test_thread_poison_reply_skips_thread_not_poll(tmp_path):
    cfg = make_config(tmp_path)
    src = PoisonIsNewSource()
    src.push("c1", "seed")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    parent = src.push("c1", "task")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    src.push_reply(parent["id"], "bad")
    src.push_reply(parent["id"], "good")
    src.push("c1", "later")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # poll must succeed
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # no duplicates either
    assert [x["text"] for x in queue_lines(cfg)] == ["task", "later"]


def test_iso_to_epoch_converts_offsets():
    from daemon import _iso_to_epoch
    assert _iso_to_epoch("2026-12-06T16:02:34+05:00") == \
        _iso_to_epoch("2026-12-06T11:02:34+00:00")
    assert _iso_to_epoch("not a date") == 0.0


# --- Duet review round (PR #13, Dec 7) ---

def test_thread_upgrade_seed_tracks_pre_upgrade_parents(tmp_path):
    # Duet #2 (blocker): sweep off, post parent, upgrade with sweep on
    # (threads.json missing), push a reply, 20 polls: the reply must queue.
    cfg_off = make_config(tmp_path, thread_sweep_per_poll=0)
    cfg_on = make_config(tmp_path)
    src = FakeSource()
    src.push("c1", "seed")
    run(cfg_off, src, max_polls=1, sleep=lambda s: None)  # baseline, sweep off
    parent = src.push("c1", "pre-upgrade task")
    run(cfg_off, src, max_polls=1, sleep=lambda s: None)  # queued, no threads.json
    assert not os.path.exists(os.path.join(cfg_on.state_dir, "threads.json"))
    run(cfg_on, src, max_polls=1, sleep=lambda s: None)  # upgrade: seed runs
    assert os.path.exists(os.path.join(cfg_on.state_dir, "threads.json"))
    src.push_reply(parent["id"], "upgrade-era reply")
    for _ in range(20):
        run(cfg_on, src, max_polls=1, sleep=lambda s: None)
    assert "upgrade-era reply" in [x["text"] for x in queue_lines(cfg_on)]


def test_thread_live_parent_queues_reply_waiting_a_poll(tmp_path):
    # Duet #3: 4 parents in one poll (budget 3); the oldest waits a poll,
    # and a reply landing before its first sweep must still queue.
    cfg = make_config(tmp_path, thread_sweep_per_poll=3)
    src = FakeSource()
    src.push("c1", "seed")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    parents = [src.push("c1", f"task {i}") for i in range(4)]
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    src.push_reply(parents[0]["id"], "reply to oldest")
    for _ in range(3):
        run(cfg, src, max_polls=1, sleep=lambda s: None)
    assert "reply to oldest" in [x["text"] for x in queue_lines(cfg)]


def test_thread_fetch_receives_since(tmp_path):
    # Duet #4: fetch_thread takes since (= last_reply); the daemon passes
    # the parent cursor for a live parent and the advanced cursor after.
    cfg = make_config(tmp_path)
    src = FakeSource()
    src.push("c1", "seed")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    parent = src.push("c1", "task")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # registered live
    assert (parent["id"], parent["id"]) in src.thread_calls
    first = src.push_reply(parent["id"], "first")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    assert [x["text"] for x in queue_lines(cfg)] == ["task", "first"]
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # nothing new, no duplicate
    assert len(queue_lines(cfg)) == 2
    # The next sweep asks from the new last_reply, not from the beginning.
    assert (parent["id"], first["id"]) in src.thread_calls


def test_thread_pruning_warns_with_counts(tmp_path, capsys):
    # Duet #5: a prune must be visible, with counts, not silent.
    from datetime import datetime, timedelta, timezone
    cfg = make_config(tmp_path)
    os.makedirs(cfg.state_dir)
    old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    now = datetime.now(timezone.utc).isoformat()
    with open(os.path.join(cfg.state_dir, "threads.json"), "w") as f:
        json.dump({"channels": {"c1": {
            "1": {"last_reply": "1", "last_checked": old, "last_activity": old},
            "2": {"last_reply": "2", "last_checked": now, "last_activity": now},
        }}}, f)
    run(cfg, FakeSource(), max_polls=1, sleep=lambda s: None)
    assert set(threads_state(cfg)["c1"]) == {"2"}
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.strip()]
    pruned = [e for e in events if e.get("event") == "threads_pruned"]
    assert len(pruned) == 1
    assert pruned[0]["retention"] == 1 and pruned[0]["remaining"] == 1


def test_thread_401_exit_saves_threads_no_duplicate(tmp_path):
    # Duet #6: threads.json is saved before the 401 exit, so a reply
    # appended in that poll is not re-queued after the restart. Now the
    # exit comes after 3 consecutive 401s, not the first one: the reply
    # queues on the first (retrying) poll and stays queued once.
    cfg = make_config(tmp_path, thread_sweep_per_poll=3)
    src = FakeSource()
    src.push("c1", "seed")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    a = src.push("c1", "task A")
    b = src.push("c1", "task B")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # both queued + tracked
    reply = src.push_reply(a["id"], "reply A")
    src.fail_thread(b["id"], 401, "token expired")
    # Order the sweep so A is fetched before B raises: stamp A least-recently-checked.
    p = os.path.join(cfg.state_dir, "threads.json")
    state = read_json(p)
    state["channels"]["c1"][a["id"]]["last_checked"] = "2026-01-01T00:00:00+00:00"
    with open(p, "w") as f:
        json.dump(state, f)
    with pytest.raises(SystemExit) as ei:
        run(cfg, src, sleep=lambda s: None)
    assert ei.value.code == 1
    assert read_json(os.path.join(cfg.state_dir, "error.json"))["kind"] == "auth"
    assert [x["text"] for x in queue_lines(cfg)] == ["task A", "task B", "reply A"]
    assert threads_state(cfg)["c1"][a["id"]]["last_reply"] == reply["id"]
    src.recover_thread(b["id"])
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    assert [x["text"] for x in queue_lines(cfg)] == ["task A", "task B", "reply A"]


def test_thread_fetch_404_drops_parent(tmp_path, capsys):
    # Nice-to-have (b): a deleted parent is dropped on not-found instead of
    # warning on every rotation until retention prunes it.
    cfg = make_config(tmp_path)
    src = FakeSource()
    src.push("c1", "seed")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    parent = src.push("c1", "task")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    src.push_reply(parent["id"], "reply")
    src.fail_thread(parent["id"], 404, "thread_not_found")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # poll succeeds; parent dropped
    assert [x["text"] for x in queue_lines(cfg)] == ["task"]
    assert parent["id"] not in (threads_state(cfg) or {}).get("c1", {})
    assert not os.path.exists(os.path.join(cfg.state_dir, "error.json"))
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert any(e.get("event") == "thread_parent_gone" for e in events)
    assert not any(e.get("event") == "thread_failed" for e in events)
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # no warn loop, nothing re-queued
    assert [x["text"] for x in queue_lines(cfg)] == ["task"]


def test_thread_broadcast_echo_queued_once(tmp_path):
    # Duet #1: a thread_broadcast echo shows in history and in the thread;
    # it must queue exactly once (via the sweep), never as a top-level item
    # and never as its own parent.
    cfg = make_config(tmp_path)
    src = FakeSource()
    src.push("c1", "seed")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    parent = src.push("c1", "task")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # task queued + registered
    echo = src.push_broadcast("c1", parent["id"], "broadcast reply")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    assert [x["text"] for x in queue_lines(cfg)] == ["task", "broadcast reply"]
    assert all(p != echo["id"] for p, _ in src.thread_calls)
    assert threads_state(cfg)["c1"].get(echo["id"]) is None
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # no duplicate
    assert [x["text"] for x in queue_lines(cfg)] == ["task", "broadcast reply"]


def test_thread_stray_reply_not_queued(tmp_path):
    # Duet #1: fetch_thread keeps only true thread replies (thread_ts is
    # the parent); a reply belonging to another thread never queues.
    cfg = make_config(tmp_path)
    src = FakeSource()
    src.push("c1", "seed")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    parent = src.push("c1", "task")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    src.push_reply(parent["id"], "stray", thread_ts="999")
    src.push_reply(parent["id"], "genuine")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    assert [x["text"] for x in queue_lines(cfg)] == ["task", "genuine"]


def test_thread_seed_on_corrupt_state_re_registers(tmp_path):
    # Duet #2, corrupt variant: unreadable threads.json seeds anew, so a
    # reply landing after the corrupt poll still queues.
    cfg = make_config(tmp_path)
    src = FakeSource()
    src.push("c1", "seed")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    parent = src.push("c1", "task")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # task queued + tracked
    with open(os.path.join(cfg.state_dir, "threads.json"), "w") as f:
        f.write("{not json")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # corrupt state seeds anew
    src.push_reply(parent["id"], "after corruption")
    run(cfg, src, max_polls=1, sleep=lambda s: None)
    assert [x["text"] for x in queue_lines(cfg)] == ["task", "after corruption"]


def test_thread_seed_failure_does_not_create_state(tmp_path, capsys):
    # Duet #2, hostile input: a failed seed must not create threads.json,
    # or the next start would never re-seed.
    cfg = make_config(tmp_path)
    src = FakeSource()
    src.push("c1", "seed")
    src.fail("c1", 500)
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # seed fails, poll fails, no exit
    assert not os.path.exists(os.path.join(cfg.state_dir, "threads.json"))
    assert not os.path.exists(os.path.join(cfg.state_dir, "error.json"))
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert any(e.get("event") == "thread_seed_failed" for e in events)
    src.recover("c1")
    src.push("c1", "task")
    run(cfg, src, max_polls=1, sleep=lambda s: None)  # next start re-seeds
    assert os.path.exists(os.path.join(cfg.state_dir, "threads.json"))


def test_thread_seed_401_retries_then_exits(tmp_path, capsys):
    # Duet #2, auth: a 401 during the seed retries under the same budget as
    # a poll 401 — and still before any poll runs, so no poll_ok is logged.
    cfg = make_config(tmp_path)
    src = FakeSource()
    src.push("c1", "seed")
    src.fail("c1", 401, "token expired")
    sleeps = []
    with pytest.raises(SystemExit) as ei:
        run(cfg, src, sleep=sleeps.append)
    assert ei.value.code == 1
    assert read_json(os.path.join(cfg.state_dir, "error.json"))["kind"] == "auth"
    assert len(src.calls) == 3  # 3 seed attempts
    assert sleeps == [60, 60]
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.strip()]
    failed = [e for e in events if e["event"] == "poll_failed"]
    assert [e["attempt"] for e in failed] == [1, 2, 3]
    assert all(e["phase"] == "seed" for e in failed)
    assert not any(e["event"] == "poll_ok" for e in events)


def test_thread_seed_401_retries_then_succeeds(tmp_path):
    # A gateway flap at startup: the seed 401s once, the retry's fresh auth
    # attempt succeeds, the daemon starts normally.
    cfg = make_config(tmp_path)
    src = FakeSource()
    src.push("c1", "seed")
    src.fail("c1", 401, "token expired")
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        src.recover("c1")

    run(cfg, src, max_polls=1, sleep=sleep)
    assert sleeps == [60]
    # Failed seed + retry seed + the baseline poll's fetch.
    assert len(src.calls) == 3
    assert os.path.exists(os.path.join(cfg.state_dir, "threads.json"))
    assert not os.path.exists(os.path.join(cfg.state_dir, "error.json"))


def test_thread_seed_401_refresh_called(tmp_path):
    # The seed 401 retries under the same budget — and the retry is a
    # fresh-auth attempt too: refresh runs after the seed 401, once.
    cfg = make_config(tmp_path)
    src = FakeSource()
    src.push("c1", "seed")
    src.fail("c1", 401, "token expired")
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        src.recover("c1")

    run(cfg, src, max_polls=1, sleep=sleep)
    assert sleeps == [60]
    assert src.refresh_calls == ["refresh"]
    assert os.path.exists(os.path.join(cfg.state_dir, "threads.json"))
