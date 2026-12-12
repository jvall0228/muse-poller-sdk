"""Tests for the generic gateway Slack adapter (persistent client).

The gateway client is a fake serve-mode script written to tmp_path: no live
Slack calls. The fake speaks the line protocol from a behavior file; its
per-tool call counts persist in a counts file, so behaviors that fire once
(error401_times, die_without_response_times) fire once across respawns.

Behavior file shape: {"no_ready": bool, "not_ready": {"http_status": N,
"error": str, "http_headers": {...}, "http_body": str} | bool,
"actions": {tool: action}}.
An action: {"body": {...}} (default {"messages": []}), {"results": [...]},
{"is_error": bool} (the result's text becomes the call error),
{"error401_times": N} (with optional "http_headers"/"http_body"
diagnostics passed through on the 401 line),
{"http_status": N, "http_status_times": M}
(a transport HTTP error other than 401),
{"die_without_response_times": N},
{"die_after_response": N}, {"sleep": secs}.

The target (endpoint, auth, tool names, bot/channel ids) comes from a
settings file the fixture writes to tmp_path with placeholder values.
"""
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from daemon import Channel, Config, SourceError, parse_config, run
from gateway_slack_adapter import SlackSource

BOT = "bot-user-id"  # placeholder: the real bot id lives in local settings
CH = Channel("chan-queue", "queue")  # placeholder channel id

FAKE_CLIENT = r'''#!/usr/bin/env python3
"""Fake serve-mode gateway client: speaks the line protocol from a behavior file."""
import json
import os
import sys
import time

behavior_path = os.environ["FAKE_BEHAVIOR_PATH"]
spawns_path = os.environ["FAKE_SPAWNS_PATH"]
counts_path = behavior_path + ".counts"
with open(spawns_path, "a") as f:
    f.write("spawn\n")
with open(behavior_path) as f:
    behavior = json.load(f)
if behavior.get("no_ready"):
    sys.exit(1)
nr = behavior.get("not_ready")
if nr:
    # A startup failure reported as a structured not-ready line (the
    # round-2 protocol): {"ready": false, "error": ..., "http_status": N}.
    if isinstance(nr, dict):
        line = {"ready": False, "error": nr.get("error", "startup failed"),
                "http_status": nr.get("http_status")}
        for key in ("http_headers", "http_body"):
            if key in nr:
                line[key] = nr[key]
        print(json.dumps(line), flush=True)
    else:
        print(json.dumps({"ready": False, "error": "startup failed",
                          "http_status": None}), flush=True)
    sys.exit(1)
print(json.dumps({"ready": True}), flush=True)


def load_counts():
    try:
        with open(counts_path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_counts(counts):
    with open(counts_path, "w") as f:
        json.dump(counts, f)


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    tool = req.get("tool")
    action = behavior.get("actions", {}).get(tool, {})
    counts = load_counts()
    n = counts.get(tool, 0)
    counts[tool] = n + 1
    save_counts(counts)
    if action.get("sleep"):
        time.sleep(action["sleep"])
    if n < action.get("die_without_response_times", 0):
        sys.exit(0)
    if n < action.get("error401_times", 0):
        line = {"id": req["id"], "ok": False,
                "error": "MCP returned HTTP 401; the operation was not replayed",
                "http_status": 401}
        for key in ("http_headers", "http_body"):
            if key in action:
                line[key] = action[key]
        print(json.dumps(line), flush=True)
        continue
    hs = action.get("http_status")
    if hs and n < action.get("http_status_times", 0):
        # A transport HTTP error other than 401 (e.g. an expired
        # Mcp-Session-Id answering 404, or a 500): the real serve
        # passes the status through on the response line.
        print(json.dumps({"id": req["id"], "ok": False,
                          "error": f"MCP returned HTTP {hs}; the operation was not replayed",
                          "http_status": hs}), flush=True)
        continue
    results = action.get("results")
    if results is not None:
        result = results[min(n, len(results) - 1)]
    else:
        result = {"content": [{"type": "text",
                               "text": json.dumps(action.get("body", {"messages": []}))}]}
    if action.get("is_error"):
        print(json.dumps({"id": req["id"], "ok": False,
                          "error": result["content"][0]["text"]}), flush=True)
        continue
    print(json.dumps({"id": req["id"], "ok": True, "result": result}), flush=True)
    if action.get("die_after_response") is not None and n + 1 >= action["die_after_response"]:
        sys.exit(0)
'''


@pytest.fixture
def fake_client(tmp_path, monkeypatch):
    """Write the fake client; set its behavior BEFORE the first call (the
    fake reads the behavior file once, at startup)."""
    client_path = tmp_path / "fake_client.py"
    client_path.write_text(FAKE_CLIENT)
    behavior_path = tmp_path / "behavior.json"
    spawns_path = tmp_path / "spawns.log"
    behavior_path.write_text("{}")
    spawns_path.write_text("")
    monkeypatch.setenv("FAKE_BEHAVIOR_PATH", str(behavior_path))
    monkeypatch.setenv("FAKE_SPAWNS_PATH", str(spawns_path))
    settings_path = tmp_path / "gateway-settings.json"
    settings_path.write_text(json.dumps({
        "endpoint": "https://gateway.example.com/mcp",
        "auth": {"mode": "none"},
        "tools": {"read_channel": "chat_read_channel",
                  "read_thread": "chat_read_thread"},
        "target": {"bot_id": BOT,
                   "channels": [{"id": "chan-queue", "name": "queue"}]},
    }))

    class Fake:
        def __init__(self):
            self.client_path = client_path
            self.settings_path = settings_path

        def set_behavior(self, behavior):
            behavior_path.write_text(json.dumps(behavior))

        def spawns(self):
            return len(spawns_path.read_text().splitlines())

        def daemon_config(self, tmp_path, timeout=30):
            """A daemon config wired to this fake client, mirroring the
            SDK daemon tests (sweep off so 401s hit the poll loop)."""
            raw = {
                "name": "queue", "state_dir_name": "queue",
                "stop_file_name": "queue-stop", "poll_secs": 60,
                "poll_jitter_secs": 0, "backoff_steps_secs": [60, 120, 300],
                "slow_call_secs": 10, "call_timeout_secs": timeout,
                "max_failures": 5,
                "channels": [{"id": "chan-queue", "name": "queue"}],
                "adapter": "gateway_slack_adapter",
                "adapter_options": {"settings": str(settings_path),
                                    "client": str(client_path), "limit": 10},
                "state_root": str(tmp_path), "queue_lock_wait_secs": 5,
                "thread_sweep_per_poll": 0,
            }
            return parse_config(raw)

        def source(self, timeout=60):
            raw = {
                "name": "queue", "state_dir_name": "queue",
                "stop_file_name": "queue-stop", "poll_secs": 60,
                "poll_jitter_secs": 5, "backoff_steps_secs": [60, 120, 300],
                "slow_call_secs": 10, "call_timeout_secs": timeout, "max_failures": 5,
                "channels": [CH], "adapter": "gateway_slack_adapter",
                "adapter_options": {"settings": str(settings_path),
                                    "client": str(client_path), "limit": 10},
            }
            return SlackSource(Config(**raw))

    return Fake()


def test_fetch_drops_thread_broadcast_echoes(fake_client):
    fake_client.set_behavior({"actions": {"chat_read_channel": {"body": {"messages": [
        {"ts": "1796500003.000003", "user": "U1", "text": "top",
         "thread_ts": "1796500003.000003"},
        {"ts": "1796500002.000002", "user": "U1", "text": "echo",
         "subtype": "thread_broadcast", "thread_ts": "1796500001.000001"},
        {"ts": "1796500001.000001", "user": "U1", "text": "parent",
         "thread_ts": "1796500001.000001"},
    ]}}}})
    msgs = fake_client.source().fetch(CH, None)
    assert [m["ts"] for m in msgs] == ["1796500003.000003", "1796500001.000001"]
    assert fake_client.spawns() == 1  # one process served the call


def test_is_new_accepts_broadcast_rejects_other_subtypes(fake_client):
    src = fake_client.source()
    echo = {"ts": "1796500002.000002", "user": "U1",
            "subtype": "thread_broadcast", "thread_ts": "1796500001.000001"}
    assert src.is_new(echo, "1796500001.000001") is True
    join = {"ts": "1796500002.000002", "user": "U1", "subtype": "channel_join"}
    assert src.is_new(join, "1796500001.000001") is False
    own = {"ts": "1796500002.000002", "user": BOT}
    assert src.is_new(own, "1796500001.000001") is False
    old = {"ts": "1796500001.000001", "user": "U1"}
    assert src.is_new(old, "1796500001.000001") is False


def test_one_process_serves_many_calls(fake_client):
    fake_client.set_behavior({"actions": {
        "chat_read_channel": {"body": {"messages": [
            {"ts": "1796500001.000001", "user": "U1", "text": "hi"}]}},
        "chat_read_thread": {"body": {"messages": [
            {"ts": "1796500000.000000", "user": "U1", "text": "parent",
             "thread_ts": "1796500000.000000"},
            {"ts": "1796500000.000001", "user": "U1", "text": "r1",
             "thread_ts": "1796500000.000000"}]}},
    }})
    src = fake_client.source()
    assert [m["ts"] for m in src.fetch(CH, None)] == ["1796500001.000001"]
    assert [m["ts"] for m in src.fetch(CH, None)] == ["1796500001.000001"]
    assert [m["text"] for m in src.fetch_thread(CH, "1796500000.000000",
                                                 "1796500000.000000")] == ["r1"]
    assert fake_client.spawns() == 1  # one initialize for three calls


def test_fetch_thread_pages_to_newest_reply(fake_client):
    parent = "1796500000.000000"
    replies = [{"ts": f"1796500000.{i:06d}", "user": "U1", "text": f"r{i}",
                "thread_ts": parent} for i in range(1, 105)]
    # Page 1 (oldest=parent): the parent + the first 99 replies, oldest first.
    page1 = [{"ts": parent, "user": "U1", "text": "parent", "thread_ts": parent}]
    page1 += replies[:99]
    # Page 2: the last 5 replies + one stray from another thread.
    page2 = replies[99:] + [{"ts": "1796500000.999999", "user": "U1",
                             "text": "stray", "thread_ts": "other"}]
    fake_client.set_behavior({"actions": {"chat_read_thread": {"results": [
        {"content": [{"type": "text", "text": json.dumps({"messages": page1})}]},
        {"content": [{"type": "text", "text": json.dumps({"messages": page2})}]},
    ]}}})
    out = fake_client.source().fetch_thread(CH, parent, parent)
    assert [m["ts"] for m in out] == [r["ts"] for r in reversed(replies)]
    assert all(m["thread_ts"] == parent for m in out)
    assert fake_client.spawns() == 1


def test_fetch_thread_single_short_page_calls_once(fake_client):
    parent = "1796500000.000000"
    fake_client.set_behavior({"actions": {"chat_read_thread": {"body": {"messages": [
        {"ts": parent, "user": "U1", "text": "parent", "thread_ts": parent},
        {"ts": "1796500000.000001", "user": "U1", "text": "r1",
         "thread_ts": parent},
    ]}}}})
    out = fake_client.source().fetch_thread(CH, parent, parent)
    assert [m["text"] for m in out] == ["r1"]


def test_fetch_thread_not_found_maps_to_404(fake_client):
    body = {"error": {"code": "not_found",
                      "message": "conversations.replies: thread_not_found"}}
    fake_client.set_behavior({"actions": {"chat_read_thread": {
        "is_error": True,
        "results": [{"content": [{"type": "text", "text": json.dumps(body)}]}],
    }}})
    with pytest.raises(SourceError) as ei:
        fake_client.source().fetch_thread(CH, "1796500000.000000", "1796500000.000000")
    assert ei.value.status == 404


def test_gateway_http_401_maps_to_401(fake_client):
    fake_client.set_behavior({"actions": {
        "chat_read_channel": {"error401_times": 1}}})
    with pytest.raises(SourceError) as ei:
        fake_client.source().fetch(CH, None)
    assert ei.value.status == 401


def test_gateway_http_401_carries_diagnostics(fake_client):
    # The 401's diagnostic detail reaches the SourceError the daemon
    # logs: WWW-Authenticate in its own field, cf-ray/server folded
    # into the body prefix ahead of the snippet, tool + session age
    # in the message. Non-allowlisted headers are dropped here too.
    fake_client.set_behavior({"actions": {"chat_read_channel": {
        "error401_times": 1,
        "http_headers": {
            "www-authenticate": 'Bearer realm="gateway", error="invalid_token"',
            "cf-ray": "0123456789abcdef-ORD",
            "server": "cloudflare",
            "content-type": "application/json",
            "set-cookie": "session=SECRET-COOKIE",
        },
        "http_body": '{"error": "unauthorized"}',
    }}})
    with pytest.raises(SourceError) as ei:
        fake_client.source().fetch(CH, None)
    err = ei.value
    assert err.status == 401
    assert err.www_authenticate == \
        'Bearer realm="gateway", error="invalid_token"'
    assert err.body.startswith(
        "[cf-ray=0123456789abcdef-ORD server=cloudflare "
        "content-type=application/json] ")
    assert err.body.endswith('{"error": "unauthorized"}')
    assert "SECRET-COOKIE" not in err.body
    assert "chat_read_channel" in str(err)
    assert "session_age=" in str(err)


def test_gateway_http_401_header_value_cannot_forge_prefix(fake_client):
    fake_client.set_behavior({"actions": {"chat_read_channel": {
        "error401_times": 1,
        "http_headers": {"cf-ray": "abc] [cf-ray=forged"},
        "http_body": "unauthorized",
    }}})
    with pytest.raises(SourceError) as ei:
        fake_client.source().fetch(CH, None)
    assert ei.value.body == "[cf-ray=abc cf-ray=forged] unauthorized"


def test_gateway_http_401_without_diagnostics_omits_fields(fake_client):
    fake_client.set_behavior({"actions": {
        "chat_read_channel": {"error401_times": 1}}})
    with pytest.raises(SourceError) as ei:
        fake_client.source().fetch(CH, None)
    assert ei.value.status == 401
    assert ei.value.www_authenticate is None
    assert ei.value.body is None


def test_gateway_http_401_malformed_diagnostics_degrade(fake_client):
    # Wrong shapes from the child must not crash the adapter or reach
    # the log unbounded: fields degrade to absent, status stays 401.
    fake_client.set_behavior({"actions": {"chat_read_channel": {
        "error401_times": 1,
        "http_headers": ["cf-ray", "abc-ORD"],
        "http_body": {"error": "unauthorized"},
    }}})
    with pytest.raises(SourceError) as ei:
        fake_client.source().fetch(CH, None)
    assert ei.value.status == 401
    assert ei.value.www_authenticate is None
    assert ei.value.body is None


def test_gateway_http_401_diagnostic_values_capped(fake_client):
    fake_client.set_behavior({"actions": {"chat_read_channel": {
        "error401_times": 1,
        "http_headers": {"cf-ray": "a" * 500},
        "http_body": "x" * 5000,
    }}})
    with pytest.raises(SourceError) as ei:
        fake_client.source().fetch(CH, None)
    assert ei.value.body is not None
    # Prefix (capped value) + capped snippet, nothing unbounded.
    assert len(ei.value.body) <= 512 + 220
    assert "a" * 201 not in ei.value.body


def test_401_body_surrogate_redacted_in_daemon_log_fields(fake_client):
    # End to end: a gateway error body echoing a surrogate reaches the
    # adapter raw (SourceError contract) and the daemon's log fields
    # redacted — the credential never reaches the log line.
    from daemon import auth_log_fields
    fake_client.set_behavior({"actions": {"chat_read_channel": {
        "error401_times": 1,
        "http_headers": {"cf-ray": "abc-ORD"},
        "http_body": "rejected hsurr:SECRET-SURROGATE for this request",
    }}})
    with pytest.raises(SourceError) as ei:
        fake_client.source().fetch(CH, None)
    fields = auth_log_fields(
        ei.value, phase="poll", attempt=1, max_attempts=3,
        backoff_secs=15.0, started_at=0.0, last_good_poll=None,
        clock=lambda: 100.0)
    assert "SECRET-SURROGATE" not in fields["body"]
    assert "<redacted>" in fields["body"]
    assert "cf-ray=abc-ORD" in fields["body"]


def test_fetch_thread_401_maps_to_401(fake_client):
    fake_client.set_behavior({"actions": {
        "chat_read_thread": {"error401_times": 1}}})
    with pytest.raises(SourceError) as ei:
        fake_client.source().fetch_thread(CH, "1796500000.000000", "1796500000.000000")
    assert ei.value.status == 401


def test_401_drops_session_and_respawns(fake_client):
    # The 401 fires once; the adapter drops the session, so the next call
    # is a fresh login (second spawn) and succeeds.
    fake_client.set_behavior({"actions": {"chat_read_channel": {
        "error401_times": 1,
        "body": {"messages": [{"ts": "1", "user": "U1", "text": "hi"}]},
    }}})

    src = fake_client.source()
    with pytest.raises(SourceError) as ei:
        src.fetch(CH, None)
    assert ei.value.status == 401
    assert fake_client.spawns() == 1
    assert [m["text"] for m in src.fetch(CH, None)] == ["hi"]
    assert fake_client.spawns() == 2


def test_refresh_auth_drops_session(fake_client):
    fake_client.set_behavior({"actions": {"chat_read_channel": {
        "body": {"messages": [{"ts": "1", "user": "U1", "text": "hi"}]}}}})
    src = fake_client.source()
    assert [m["text"] for m in src.fetch(CH, None)] == ["hi"]
    assert fake_client.spawns() == 1
    src.refresh_auth()  # the daemon calls this after a 401, before retrying
    assert [m["text"] for m in src.fetch(CH, None)] == ["hi"]
    assert fake_client.spawns() == 2
    src.refresh_auth()  # idempotent when the process is already gone
    src.refresh_auth()


def test_dead_process_respawns(fake_client):
    # The process dies without answering the first call (EOF): the adapter
    # retries once on a fresh process (reads are idempotent), so the fetch
    # succeeds and the spawn count shows the respawn.
    fake_client.set_behavior({"actions": {"chat_read_channel": {
        "die_without_response_times": 1,
        "body": {"messages": [{"ts": "1", "user": "U1", "text": "hi"}]},
    }}})

    src = fake_client.source()
    assert [m["text"] for m in src.fetch(CH, None)] == ["hi"]
    assert fake_client.spawns() == 2


def test_process_dying_twice_raises(fake_client):
    # Both attempts die mid-call: the adapter gives up with no status (the
    # daemon backs off; the next poll respawns).
    fake_client.set_behavior({"actions": {"chat_read_channel": {
        "die_without_response_times": 2,
        "body": {"messages": [{"ts": "1", "user": "U1", "text": "hi"}]},
    }}})

    src = fake_client.source()
    with pytest.raises(SourceError) as ei:
        src.fetch(CH, None)
    assert ei.value.status is None
    assert fake_client.spawns() == 2


def test_process_dying_after_a_response_respawns(fake_client):
    fake_client.set_behavior({"actions": {"chat_read_channel": {
        "die_after_response": 1,
        "body": {"messages": [{"ts": "1", "user": "U1", "text": "hi"}]},
    }}})

    src = fake_client.source()
    assert [m["text"] for m in src.fetch(CH, None)] == ["hi"]
    assert [m["text"] for m in src.fetch(CH, None)] == ["hi"]  # respawned, no error
    assert fake_client.spawns() == 2


def test_timeout_kills_hung_process(fake_client):
    # The client sleeps past the call timeout: the adapter kills it, and
    # the next call spawns a fresh one (which also hangs — the spawn count
    # proves the hung process was killed, not reused).
    fake_client.set_behavior({"actions": {"chat_read_channel": {
        "sleep": 5,
        "body": {"messages": []}}}})
    src = fake_client.source(timeout=1)
    with pytest.raises(SourceError) as ei:
        src.fetch(CH, None)
    assert ei.value.status is None
    assert fake_client.spawns() == 1
    with pytest.raises(SourceError):
        src.fetch(CH, None)
    assert fake_client.spawns() == 2


def test_no_ready_startup_fails(fake_client):
    fake_client.set_behavior({"no_ready": True})
    with pytest.raises(SourceError):
        fake_client.source().fetch(CH, None)
    assert fake_client.spawns() == 1


# --- Round 2: transport errors are typed at the serve boundary ---

def test_transport_404_on_thread_resends_once_and_succeeds(fake_client):
    # An expired Mcp-Session-Id answers HTTP 404. That is a transport
    # failure, not "thread deleted": the adapter must drop the session,
    # resend once on a fresh one, and return the replies.
    parent = "1796500000.000000"
    fake_client.set_behavior({"actions": {"chat_read_thread": {
        "http_status": 404, "http_status_times": 1,
        "body": {"messages": [
            {"ts": parent, "user": "U1", "text": "parent",
             "thread_ts": parent},
            {"ts": "1796500000.000001", "user": "U1", "text": "r1",
             "thread_ts": parent},
        ]}}}})
    out = fake_client.source().fetch_thread(CH, parent, parent)
    assert [m["text"] for m in out] == ["r1"]
    assert fake_client.spawns() == 2  # dropped + respawned once


def test_transport_404_twice_is_generic_not_404(fake_client):
    # Both attempts 404: the adapter must NOT surface a daemon-level
    # 404 (the daemon would drop the parent). It surfaces generic, so
    # the daemon backs off and the next poll respawns.
    fake_client.set_behavior({"actions": {"chat_read_thread": {
        "http_status": 404, "http_status_times": 2,
        "body": {"messages": []}}}})
    with pytest.raises(SourceError) as ei:
        fake_client.source().fetch_thread(CH, "1796500000.000000", "1796500000.000000")
    assert ei.value.status is None


def test_transport_500_resends_once_and_succeeds(fake_client):
    # The resend rule covers any transport HTTP error other than 401,
    # not just 404.
    fake_client.set_behavior({"actions": {"chat_read_channel": {
        "http_status": 500, "http_status_times": 1,
        "body": {"messages": [{"ts": "1", "user": "U1", "text": "hi"}]},
    }}})
    assert [m["text"] for m in fake_client.source().fetch(CH, None)] == ["hi"]
    assert fake_client.spawns() == 2


def test_startup_401_maps_to_401(fake_client):
    # A 401 at initialize() (cold start, or after refresh_auth dropped
    # the session) must surface as an auth error, not a generic one.
    fake_client.set_behavior({"not_ready": {
        "http_status": 401,
        "error": "MCP returned HTTP 401; the operation was not replayed"}})
    with pytest.raises(SourceError) as ei:
        fake_client.source().fetch(CH, None)
    assert ei.value.status == 401


def test_startup_401_carries_diagnostics(fake_client):
    # A 401 at initialize carries the same diagnostics, and the
    # message says initialize (no session age exists yet).
    fake_client.set_behavior({"not_ready": {
        "http_status": 401,
        "error": "MCP returned HTTP 401; the operation was not replayed",
        "http_headers": {
            "www-authenticate": 'Bearer realm="gateway"',
            "cf-ray": "abc-ORD",
        },
        "http_body": "unauthorized",
    }})
    with pytest.raises(SourceError) as ei:
        fake_client.source().fetch(CH, None)
    err = ei.value
    assert err.status == 401
    assert err.www_authenticate == 'Bearer realm="gateway"'
    assert err.body == "[cf-ray=abc-ORD] unauthorized"
    assert "(initialize)" in str(err)


def test_startup_401_maps_to_401_even_after_child_exits(fake_client, monkeypatch):
    # Self-review catch (full-diff read): _spawn checked proc.poll()
    # before parsing the startup line. serve() prints the not-ready line
    # and exits at once, so a child that exits before the check discards
    # the typed 401 as a generic startup failure — the exact failure
    # Duet's must-fix 2 was about. The line must be parsed first; the
    # child having exited already must not lose it. Forced
    # deterministically by delaying the read's return past the child's
    # exit (the fake exits immediately after printing not-ready).
    fake_client.set_behavior({"not_ready": {
        "http_status": 401,
        "error": "MCP returned HTTP 401; the operation was not replayed"}})
    src = fake_client.source()
    orig_read_line = src._read_line

    def slow_read_line(proc, timeout):
        line = orig_read_line(proc, timeout)
        time.sleep(0.5)  # let the child exit before _spawn looks at it
        return line

    monkeypatch.setattr(src, "_read_line", slow_read_line)
    with pytest.raises(SourceError) as ei:
        src.fetch(CH, None)
    assert ei.value.status == 401


def test_startup_non401_is_generic(fake_client):
    # A 500 at initialize is a transient startup failure, not an auth
    # error: it must surface generic so the daemon backs off instead of
    # exiting on the auth ladder.
    fake_client.set_behavior({"not_ready": {
        "http_status": 500,
        "error": "MCP returned HTTP 500; the operation was not replayed"}})
    with pytest.raises(SourceError) as ei:
        fake_client.source().fetch(CH, None)
    assert ei.value.status is None


def test_startup_401_exits_as_auth_through_daemon_ladder(fake_client, tmp_path):
    # The daemon's ladder on a startup 401: three consecutive 401s, then
    # an auth exit (error.json kind "auth") — not a generic
    # consecutive_failures exit that the watchdog would restart.
    fake_client.set_behavior({"not_ready": {
        "http_status": 401,
        "error": "MCP returned HTTP 401; the operation was not replayed"}})
    src = fake_client.source()
    cfg = fake_client.daemon_config(tmp_path)
    sleeps = []
    with pytest.raises(SystemExit) as ei:
        run(cfg, src, sleep=sleeps.append)
    assert ei.value.code == 1
    with open(os.path.join(cfg.state_dir, "error.json")) as f:
        assert json.load(f)["kind"] == "auth"
    assert fake_client.spawns() == 3  # initial + 2 retries, then exit


def test_fetch_thread_deadline_bounds_whole_fetch(fake_client):
    # Two pages at 0.6s each fit one 1.0s call timeout individually, but
    # the whole fetch must stay inside one timeout: the second page's
    # remaining time is ~0.4s, so the fetch raises instead of taking
    # pages x timeout. Timing margins: 0.6s sleep vs 1.0s timeout leaves
    # 0.4s of overhead slack for the first page.
    parent = "1796500000.000000"
    replies = [{"ts": f"1796500000.{i:06d}", "user": "U1", "text": f"r{i}",
                "thread_ts": parent} for i in range(1, 105)]
    page1 = [{"ts": parent, "user": "U1", "text": "parent", "thread_ts": parent}]
    page1 += replies[:99]
    page2 = replies[99:]
    fake_client.set_behavior({"actions": {"chat_read_thread": {
        "sleep": 0.6,
        "results": [
            {"content": [{"type": "text", "text": json.dumps({"messages": page1})}]},
            {"content": [{"type": "text", "text": json.dumps({"messages": page2})}]},
        ]}}})
    with pytest.raises(SourceError):
        fake_client.source(timeout=1).fetch_thread(CH, parent, parent)


def test_channel_outside_target_list_is_refused(fake_client):
    # The settings declare the polling target's channels; polling a
    # channel outside that list is refused before any gateway call.
    src = fake_client.source()
    with pytest.raises(SourceError):
        src.fetch(Channel("chan-other", "other"), None)
    assert fake_client.spawns() == 0


def test_off_list_poller_channel_fails_fast_as_config_error(fake_client):
    # The poller config's channels are known at construction, so an
    # off-list channel is a ConfigError at startup (daemon exit 2),
    # not a per-cycle poll failure.
    from daemon import ConfigError
    raw = {
        "name": "queue", "state_dir_name": "queue",
        "stop_file_name": "queue-stop", "poll_secs": 60,
        "poll_jitter_secs": 5, "backoff_steps_secs": [60],
        "slow_call_secs": 10, "call_timeout_secs": 30, "max_failures": 5,
        "channels": [CH, Channel("chan-other", "other")],
        "adapter": "gateway_slack_adapter",
        "adapter_options": {"settings": str(fake_client.settings_path),
                            "client": str(fake_client.client_path)},
    }
    with pytest.raises(ConfigError, match="chan-other"):
        SlackSource(Config(**raw))
    assert fake_client.spawns() == 0


def test_bot_id_comes_from_settings_target(fake_client):
    src = fake_client.source()
    assert src.bot_id == BOT
    assert src.is_new({"ts": "2", "user": BOT}, "1") is False


def test_missing_settings_fails_fast_as_config_error(fake_client, tmp_path):
    from daemon import ConfigError
    raw = {
        "name": "queue", "state_dir_name": "queue",
        "stop_file_name": "queue-stop", "poll_secs": 60,
        "poll_jitter_secs": 5, "backoff_steps_secs": [60],
        "slow_call_secs": 10, "call_timeout_secs": 30, "max_failures": 5,
        "channels": [CH], "adapter": "gateway_slack_adapter",
        "adapter_options": {"settings": str(tmp_path / "nope.json"),
                            "client": str(fake_client.client_path)},
    }
    with pytest.raises(ConfigError):
        SlackSource(Config(**raw))
