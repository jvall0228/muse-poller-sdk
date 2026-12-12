"""Tests for gateway_client.py serve() — the persistent MCP loop.

The gateway Client is stubbed: no live calls. The stub records send()
calls and can raise McpError / CredentialError from initialize() or
send(), so the loop's error handling is exercised without a gateway.
Tool names come from a settings object with placeholder values. The
send() diagnostics tests use a real Client with a stubbed opener that
raises HTTPError, so header/body capture is exercised end to end.
"""
import email.message
import io
import json
import sys
import urllib.error

import gateway_client as client_mod
import pytest
from gateway_client import CredentialError, McpError
from gateway_settings import AuthSettings, Settings, ToolSettings

SETTINGS = Settings(
    endpoint="https://gateway.example.com/mcp",
    host="gateway.example.com",
    auth=AuthSettings(mode="none"),
    tools=ToolSettings(
        read_channel="chat_read_channel",
        read_thread="chat_read_thread",
        extra_read_tools=("chat_whoami", "chat_list_channels"),
        extra_tools=("chat_post_message", "chat_reply_in_thread",
                     "chat_add_reaction"),
    ),
)

class StubClient:
    """Stand-in for gateway_client.Client: initialize() and send() are scripted
    per test. send() records every call so a test can prove a request
    never reached the gateway."""

    def __init__(self):
        self.init_error = None
        self.send_error = None  # exception raised from every send()
        self.fail_error = None  # exception raised from the next N sends
        self.fail_times = 0
        self.send_results = {}  # tool name -> result dict
        self.calls = []
        self.init_calls = 0

    def initialize(self):
        self.init_calls += 1
        if self.init_error is not None:
            raise self.init_error

    def send(self, method, params, *, notification=False):
        self.calls.append((method, params))
        if self.fail_times > 0:
            self.fail_times -= 1
            raise self.fail_error
        if self.send_error is not None:
            raise self.send_error
        if method == "tools/call":
            tool = params.get("name")
            return self.send_results.get(
                tool, {"content": [{"type": "text", "text": "{}"}]})
        return {}


@pytest.fixture
def serve_run(monkeypatch):
    """Run serve() against a stub Client with scripted stdin; return the
    stub and a runner returning (exit code, [parsed stdout lines])."""
    stub = StubClient()
    monkeypatch.setattr(client_mod, "Client", lambda settings: stub)

    def run(lines):
        monkeypatch.setattr(
            sys, "stdin", io.StringIO("".join(l + "\n" for l in lines)))
        out = io.StringIO()
        monkeypatch.setattr(sys, "stdout", out)
        code = client_mod.serve(SETTINGS)
        return code, [json.loads(l) for l in out.getvalue().splitlines()
                      if l.strip()]

    return stub, run


def test_serve_read_succeeds_and_eof_exits_zero(serve_run):
    stub, run = serve_run
    stub.send_results["chat_read_channel"] = {
        "content": [{"type": "text", "text": '{"messages": []}'}]}
    code, lines = run([json.dumps({"id": 1, "tool": "chat_read_channel",
                                   "arguments": {"channel": "c"}})])
    assert code == 0  # stdin EOF exits 0
    assert lines[0] == {"ready": True}
    assert lines[1]["id"] == 1 and lines[1]["ok"] is True
    assert stub.init_calls == 1  # initialized once for the session


def test_serve_rejects_write_tools_before_any_gateway_call(serve_run):
    stub, run = serve_run
    for tool in ("chat_post_message", "chat_reply_in_thread",
                 "chat_add_reaction"):
        _code, lines = run([json.dumps({"id": 1, "tool": tool,
                                       "arguments": {}})])
        assert lines[1]["ok"] is False
        assert "unknown tool" in lines[1]["error"]
    assert stub.calls == []  # nothing reached the gateway


def test_serve_tools_are_read_only():
    # Serve answers the settings' read tools only; the one-shot extra
    # tools (writes) are allowed there but never in serve mode.
    assert SETTINGS.tools.serve_tools == {
        "chat_read_channel", "chat_read_thread",
        "chat_whoami", "chat_list_channels"}
    assert SETTINGS.tools.serve_tools.isdisjoint({
        "chat_post_message", "chat_reply_in_thread",
        "chat_add_reaction"})
    assert "chat_post_message" in SETTINGS.tools.allowed_tools


def test_serve_non_mcp_error_keeps_session_alive(serve_run):
    # A CredentialError from the credential lookup must not kill
    # the child: it is answered ok:false and the next request succeeds
    # on the same session (no re-initialize). Both requests run in one
    # serve() call, so one initialize serves both.
    stub, run = serve_run
    stub.fail_error = CredentialError(
        "authd refused hsurr:SECRET-SURROGATE")
    stub.fail_times = 1
    _code, lines = run([
        json.dumps({"id": 1, "tool": "chat_read_channel",
                    "arguments": {}}),
        json.dumps({"id": 2, "tool": "chat_read_channel",
                    "arguments": {}}),
    ])
    assert lines[1]["ok"] is False
    # The fixed error string never echoes the external text (no
    # surrogate in the response line).
    assert "hsurr" not in lines[1]["error"]
    assert "SECRET-SURROGATE" not in lines[1]["error"]
    assert lines[2]["ok"] is True
    assert stub.init_calls == 1  # same session, never re-initialized


def test_serve_non_object_request_line_is_answered(serve_run):
    stub, run = serve_run
    _code, lines = run([
        "[1, 2]",  # a JSON list, not an object — req.get would raise
        json.dumps({"id": 2, "tool": ["not", "a", "string"],
                    "arguments": {}}),  # unhashable tool — set lookup would raise
        json.dumps({"id": 3, "tool": "chat_read_channel",
                    "arguments": {}}),
    ])
    assert lines[1]["ok"] is False  # answered, not a dead child
    assert lines[2]["ok"] is False  # answered, not a dead child
    assert lines[3]["ok"] is True  # the loop survived
    assert stub.init_calls == 1


def test_serve_malformed_json_is_answered(serve_run):
    stub, run = serve_run
    _code, lines = run([
        "{bad json",
        json.dumps({"id": 2, "tool": "chat_read_channel",
                    "arguments": {}}),
    ])
    assert lines[1]["ok"] is False
    assert lines[2]["ok"] is True
    assert stub.init_calls == 1


def test_serve_initialize_401_prints_not_ready(serve_run):
    stub, run = serve_run
    stub.init_error = McpError(
        "MCP returned HTTP 401; the operation was not replayed")
    code, lines = run([])
    assert code == 1
    assert len(lines) == 1
    assert lines[0]["ready"] is False
    assert lines[0]["http_status"] == 401
    assert "401" in lines[0]["error"]


def test_serve_initialize_credential_error_uses_fixed_string(serve_run):
    # CredentialError text is external (it can carry the
    # surrogate): the not-ready line must carry a fixed string, never
    # the exception text.
    stub, run = serve_run
    stub.init_error = CredentialError(
        "authd refused hsurr:SECRET-SURROGATE")
    code, lines = run([])
    assert code == 1
    assert len(lines) == 1
    assert lines[0]["ready"] is False
    assert lines[0]["http_status"] is None
    assert "hsurr" not in lines[0]["error"]
    assert "SECRET-SURROGATE" not in lines[0]["error"]


def _http_error(code=401, headers=None, body=b""):
    hdrs = email.message.Message()
    for name, value in (headers or {}).items():
        hdrs[name] = value
    return urllib.error.HTTPError(
        "https://gateway.example.com/mcp", code, "error", hdrs,
        io.BytesIO(body) if body is not None else None)


def _client_raising(error):
    client = client_mod.Client(SETTINGS)

    class RaisingOpener:
        def open(self, request, timeout=None):
            raise error

    client.opener = RaisingOpener()
    return client


def test_send_http_401_captures_allowlisted_diagnostics():
    client = _client_raising(_http_error(headers={
        "WWW-Authenticate": 'Bearer realm="gateway", error="invalid_token"',
        "CF-Ray": "0123456789abcdef-ORD",
        "Server": "cloudflare",
        "Content-Type": "application/json",
        "Set-Cookie": "session=SECRET-COOKIE",
        "Mcp-Session-Id": "SECRET-SESSION",
    }, body=b'{"error": "unauthorized"}'))
    with pytest.raises(McpError) as ei:
        client.send("tools/call", {"name": "chat_read_channel",
                                   "arguments": {}})
    err = ei.value
    # Message text is unchanged; diagnostics ride as attributes.
    assert str(err) == "MCP returned HTTP 401; the operation was not replayed"
    assert err.http_status == 401
    assert err.http_headers == {
        "www-authenticate": 'Bearer realm="gateway", error="invalid_token"',
        "cf-ray": "0123456789abcdef-ORD",
        "server": "cloudflare",
        "content-type": "application/json",
    }
    # Non-allowlisted headers never leave the client.
    assert "SECRET-COOKIE" not in json.dumps(err.http_headers)
    assert "SECRET-SESSION" not in json.dumps(err.http_headers)
    assert err.http_body == '{"error": "unauthorized"}'


def test_send_http_error_body_capped_and_binary_safe():
    client = _client_raising(_http_error(body=b"\xff\xfe" + b"x" * 5000))
    with pytest.raises(McpError) as ei:
        client.send("tools/call", {"name": "chat_read_channel",
                                   "arguments": {}})
    assert ei.value.http_body is not None
    assert len(ei.value.http_body) <= 512


def test_send_http_error_without_headers_or_body():
    client = _client_raising(_http_error(headers={}, body=None))
    with pytest.raises(McpError) as ei:
        client.send("tools/call", {"name": "chat_read_channel",
                                   "arguments": {}})
    assert ei.value.http_status == 401
    assert ei.value.http_headers is None
    assert ei.value.http_body is None


def test_send_http_error_body_read_failure_is_suppressed():
    class ExplodingBody:
        def read(self, amt=-1):
            raise OSError("connection reset")

    error = _http_error(headers={"CF-Ray": "abc-ORD"}, body=b"")
    error.fp = ExplodingBody()
    client = _client_raising(error)
    with pytest.raises(McpError) as ei:
        client.send("tools/call", {"name": "chat_read_channel",
                                   "arguments": {}})
    # The original 401 surfaces; the failed body read is just absent.
    assert ei.value.http_status == 401
    assert ei.value.http_headers == {"cf-ray": "abc-ORD"}
    assert ei.value.http_body is None


def test_send_http_error_header_values_capped_and_collapsed():
    client = _client_raising(_http_error(headers={
        "WWW-Authenticate": "Bearer\n\trealm=" + "a" * 500,
    }, body=b"nope"))
    with pytest.raises(McpError) as ei:
        client.send("tools/call", {"name": "chat_read_channel",
                                   "arguments": {}})
    value = ei.value.http_headers["www-authenticate"]
    assert len(value) <= 200
    assert "\n" not in value and "\t" not in value


def test_serve_initialize_401_carries_diagnostics(serve_run):
    stub, run = serve_run
    stub.init_error = McpError(
        "MCP returned HTTP 401; the operation was not replayed",
        http_status=401,
        http_headers={"www-authenticate": 'Bearer realm="gateway"',
                      "cf-ray": "abc-ORD"},
        http_body='{"error": "unauthorized"}')
    code, lines = run([])
    assert code == 1
    assert lines[0]["http_status"] == 401
    assert lines[0]["http_headers"]["cf-ray"] == "abc-ORD"
    assert lines[0]["http_body"] == '{"error": "unauthorized"}'


def test_serve_call_401_carries_diagnostics(serve_run):
    stub, run = serve_run
    stub.fail_error = McpError(
        "MCP returned HTTP 401; the operation was not replayed",
        http_status=401,
        http_headers={"cf-ray": "abc-ORD"},
        http_body="unauthorized")
    stub.fail_times = 1
    _code, lines = run([json.dumps({"id": 1, "tool": "chat_read_channel",
                                    "arguments": {}})])
    assert lines[1]["ok"] is False
    assert lines[1]["http_status"] == 401
    assert lines[1]["http_headers"] == {"cf-ray": "abc-ORD"}
    assert lines[1]["http_body"] == "unauthorized"


def test_serve_error_without_diagnostics_omits_fields(serve_run):
    stub, run = serve_run
    stub.init_error = McpError(
        "MCP returned HTTP 401; the operation was not replayed")
    _code, lines = run([])
    assert lines[0]["http_status"] == 401  # parsed from the message
    assert "http_headers" not in lines[0]
    assert "http_body" not in lines[0]


def test_serve_tool_error_result_is_reported_not_success(serve_run):
    stub, run = serve_run
    stub.send_results["chat_read_thread"] = {
        "isError": True,
        "content": [{"type": "text", "text": "thread_not_found"}]}
    _code, lines = run([json.dumps({"id": 1, "tool": "chat_read_thread",
                                   "arguments": {}})])
    assert lines[1]["ok"] is False
    assert "thread_not_found" in lines[1]["error"]
