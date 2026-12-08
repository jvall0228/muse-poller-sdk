"""Tests for the SDK example Slack adapter (raw Slack Web API).

urllib is stubbed: no live Slack calls.
"""
import io
import json
import time
import urllib.error
import urllib.request

import pytest
from daemon import Channel, SourceError, parse_config
from example_slack_adapter import SlackSource

CH = Channel("C1", "general")


def make_config(**over):
    raw = {
        "name": "test", "state_dir_name": "s", "stop_file_name": "stop",
        "poll_secs": 60, "poll_jitter_secs": 0, "backoff_steps_secs": [60],
        "slow_call_secs": 10, "call_timeout_secs": 30, "max_failures": 3,
        "channels": [{"id": "C1", "name": "general"}],
        "adapter": "example_slack_adapter",
        "adapter_options": {"token_env": "SLACK_TEST_TOKEN", "self_id": "BOT"},
        "state_root": "/tmp", "queue_lock_wait_secs": 5,
    }
    raw.update(over)
    return parse_config(raw)


class FakeResponse:
    def __init__(self, body):
        self._body = json.dumps(body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._body


def stub_urlopen(monkeypatch, handler):
    """handler(url) -> body dict | raises HTTPError/URLError."""
    calls = []

    def fake(req, timeout=None):
        calls.append(req.full_url)
        body = handler(req.full_url)
        resp = FakeResponse(body)
        # json.load needs a file-like object; FakeResponse.read works, but
        # json.load calls .read() — FakeResponse supports it.
        return resp

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    return calls


def test_fetch_drops_thread_broadcast_echoes(monkeypatch):
    def handler(url):
        assert "conversations.history" in url
        return {"ok": True, "messages": [
            {"ts": "1796500003.000003", "user": "U1", "text": "top"},
            {"ts": "1796500002.000002", "user": "U1", "text": "echo",
             "subtype": "thread_broadcast", "thread_ts": "1796500001.000001"},
            {"ts": "1796500001.000001", "user": "U1", "text": "parent"},
        ]}
    stub_urlopen(monkeypatch, handler)
    msgs = SlackSource(make_config()).fetch(CH, None)
    assert [m["ts"] for m in msgs] == ["1796500003.000003", "1796500001.000001"]


def test_is_new_accepts_broadcast_rejects_other_subtypes():
    src = SlackSource(make_config())
    echo = {"ts": "1796500002.000002", "user": "U1",
            "subtype": "thread_broadcast", "thread_ts": "1796500001.000001"}
    assert src.is_new(echo, "1796500001.000001") is True
    assert src.is_new({"ts": "1796500002.000002", "user": "U1",
                       "subtype": "channel_join"}, "1796500001.000001") is False
    assert src.is_new({"ts": "1796500002.000002", "user": "BOT"},
                      "1796500001.000001") is False


def test_fetch_thread_pages_to_newest_reply(monkeypatch):
    parent = "1796500000.000000"
    replies = [{"ts": f"1796500000.{i:06d}", "user": "U1", "text": f"r{i}",
                "thread_ts": parent} for i in range(1, 250)]
    # Page 1: the parent + the first 199 replies (oldest first).
    page1 = [{"ts": parent, "user": "U1", "text": "parent", "thread_ts": parent}]
    page1 += replies[:199]
    # Page 2: the last 50 replies + one stray from another thread.
    page2 = replies[199:] + [{"ts": "1796500000.999999", "user": "U1",
                              "text": "stray", "thread_ts": "other"}]

    def handler(url):
        assert "conversations.replies" in url
        assert f"oldest={parent}" in url or "oldest=1796500000.000199" in url
        if "cursor=" not in url:
            return {"ok": True, "messages": page1,
                    "response_metadata": {"next_cursor": "page2"}}
        return {"ok": True, "messages": page2,
                "response_metadata": {"next_cursor": ""}}

    calls = stub_urlopen(monkeypatch, handler)
    out = SlackSource(make_config()).fetch_thread(CH, parent, parent)
    assert [m["ts"] for m in out] == [r["ts"] for r in reversed(replies)]
    assert all(m["thread_ts"] == parent for m in out)
    assert len(calls) == 2
    assert "oldest=1796500000.000000" in calls[0]


def test_fetch_thread_thread_not_found_maps_to_404(monkeypatch):
    def handler(url):
        return {"ok": False, "error": "thread_not_found"}
    stub_urlopen(monkeypatch, handler)
    with pytest.raises(SourceError) as ei:
        SlackSource(make_config()).fetch_thread(CH, "1796500000.000000",
                                                "1796500000.000000")
    assert ei.value.status == 404


def test_fetch_invalid_auth_maps_to_401(monkeypatch):
    def handler(url):
        return {"ok": False, "error": "invalid_auth"}
    stub_urlopen(monkeypatch, handler)
    with pytest.raises(SourceError) as ei:
        SlackSource(make_config()).fetch(CH, None)
    assert ei.value.status == 401


def test_fetch_http_error_carries_status(monkeypatch):
    def handler(url):
        raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, io.BytesIO(b""))
    stub_urlopen(monkeypatch, handler)
    with pytest.raises(SourceError) as ei:
        SlackSource(make_config()).fetch(CH, None)
    assert ei.value.status == 429


def test_fetch_http_401_carries_www_authenticate_and_body(monkeypatch):
    # Spec point 2: the daemon logs the challenge + body on a 401, so the
    # adapter must carry them on the error.
    def handler(url):
        raise urllib.error.HTTPError(
            url, 401, "Unauthorized",
            {"WWW-Authenticate": 'Bearer realm="slack", error="invalid_token"'},
            io.BytesIO(b'{"error": "invalid_auth"}'))
    stub_urlopen(monkeypatch, handler)
    with pytest.raises(SourceError) as ei:
        SlackSource(make_config()).fetch(CH, None)
    assert ei.value.status == 401
    assert ei.value.www_authenticate == 'Bearer realm="slack", error="invalid_token"'
    assert ei.value.body == '{"error": "invalid_auth"}'


def test_fetch_invalid_auth_body_attached(monkeypatch):
    # ok:false 401s have no HTTP headers to carry; the raw JSON body is
    # the diagnostic.
    def handler(url):
        return {"ok": False, "error": "invalid_auth"}
    stub_urlopen(monkeypatch, handler)
    with pytest.raises(SourceError) as ei:
        SlackSource(make_config()).fetch(CH, None)
    assert ei.value.status == 401
    assert ei.value.body == '{"ok": false, "error": "invalid_auth"}'
    assert ei.value.www_authenticate is None


def stub_urlopen_headers(monkeypatch, handler):
    """Like stub_urlopen but records the Authorization header per call."""
    calls = []

    def fake(req, timeout=None):
        calls.append(req.get_header("Authorization"))
        return FakeResponse(handler(req.full_url))

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    return calls


def ok_history(url):
    assert "conversations.history" in url
    return {"ok": True, "messages": [{"ts": "1", "user": "U1", "text": "hi"}]}


def test_token_reused_across_calls_and_refreshed_from_file(tmp_path, monkeypatch):
    # Token reuse: the file is read once at construction; later fetches
    # keep the old token even after the file rotates, until refresh_auth
    # re-reads it.
    token_file = tmp_path / "token.txt"
    token_file.write_text("xoxb-old-token\n")
    cfg = make_config(
        adapter_options={
            "token_env": "SLACK_TEST_TOKEN",
            "token_file": str(token_file),
            "self_id": "BOT",
        }
    )
    src = SlackSource(cfg)
    auth = stub_urlopen_headers(monkeypatch, ok_history)
    src.fetch(CH, None)
    src.fetch(CH, None)
    token_file.write_text("xoxb-new-token\n")  # rotate the token mid-run
    src.fetch(CH, None)  # still the old token: no re-read on success
    assert auth == ["Bearer xoxb-old-token"] * 3
    src.refresh_auth()
    src.fetch(CH, None)
    assert auth == ["Bearer xoxb-old-token"] * 3 + ["Bearer xoxb-new-token"]


def test_token_refreshed_from_env(monkeypatch):
    # Same contract for the env source: rotation is picked up only by
    # refresh_auth, never by a fetch.
    monkeypatch.setenv("SLACK_TEST_TOKEN", "xoxb-old-token")
    src = SlackSource(make_config())
    auth = stub_urlopen_headers(monkeypatch, ok_history)
    src.fetch(CH, None)
    monkeypatch.setenv("SLACK_TEST_TOKEN", "xoxb-new-token")
    src.fetch(CH, None)
    assert auth == ["Bearer xoxb-old-token"] * 2
    src.refresh_auth()
    src.fetch(CH, None)
    assert auth == ["Bearer xoxb-old-token"] * 2 + ["Bearer xoxb-new-token"]


def test_refresh_auth_empty_token_raises_401(tmp_path, monkeypatch):
    # A refresh that yields no token is a failed refresh: 401, and the
    # message never carries a token value.
    token_file = tmp_path / "token.txt"
    token_file.write_text("xoxb-old-token\n")
    cfg = make_config(
        adapter_options={
            "token_env": "SLACK_TEST_TOKEN",
            "token_file": str(token_file),
            "self_id": "BOT",
        }
    )
    src = SlackSource(cfg)
    token_file.unlink()  # the rotation deleted the token file
    with pytest.raises(SourceError) as ei:
        src.refresh_auth()
    assert ei.value.status == 401
    assert "xoxb-" not in str(ei.value)


def test_fetch_thread_deadline_bounds_whole_fetch(monkeypatch):
    # Nit 5b, extended to the example adapter: one call timeout bounds the
    # whole fetch, not one per page. Each stubbed page takes 1.2s against a
    # 1s timeout, so the deadline is spent after the first page and the
    # fetch raises instead of paging on. The stub ignores the per-call
    # timeout (it cannot enforce it), so the deadline check is what fires.
    parent = "1796500000.000000"
    replies = [{"ts": f"1796500000.{i:06d}", "user": "U1", "text": f"r{i}",
                "thread_ts": parent} for i in range(1, 250)]
    page1 = [{"ts": parent, "user": "U1", "text": "parent", "thread_ts": parent}]
    page1 += replies[:199]
    page2 = replies[199:]

    def handler(url):
        time.sleep(1.2)
        if "cursor=" not in url:
            return {"ok": True, "messages": page1,
                    "response_metadata": {"next_cursor": "page2"}}
        return {"ok": True, "messages": page2,
                "response_metadata": {"next_cursor": ""}}

    stub_urlopen(monkeypatch, handler)
    with pytest.raises(SourceError) as ei:
        SlackSource(make_config(call_timeout_secs=1)).fetch_thread(CH, parent, parent)
    assert "deadline" in str(ei.value)
