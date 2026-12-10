"""Tests for gateway settings loading and client auth modes.

The polling target is configuration: endpoint, auth, tool names, and
target ids come from the settings file. Placeholder values throughout;
no live calls (the HTTP opener is stubbed where a request is built).
"""
import json
import os
import sys

import gateway_client as client_mod
import pytest
from gateway_client import Client, CredentialError
from gateway_settings import SettingsError, load_settings

BASE = {
    "endpoint": "https://gateway.example.com/mcp",
    "auth": {"mode": "bearer", "token_env": "GATEWAY_TEST_TOKEN"},
    "tools": {"read_channel": "chat_read_channel",
              "read_thread": "chat_read_thread"},
    "target": {"bot_id": "bot-user-id",
               "channels": [{"id": "chan-queue", "name": "queue"}]},
}


def write_settings(tmp_path, raw):
    path = tmp_path / "gateway-settings.json"
    path.write_text(json.dumps(raw))
    return str(path)


def test_example_template_loads():
    here = os.path.dirname(os.path.abspath(__file__))
    example = os.path.join(
        here, "..", "..", "local-subagent-poller", "examples", "gateway",
        "gateway-settings.example.json")
    settings = load_settings(example)
    assert settings.host == "gateway.example.com"
    assert settings.tools.read_channel == "chat_read_channel"
    assert settings.target.channel_ids == ("chan-queue", "chan-results")


def test_env_var_resolution(tmp_path, monkeypatch):
    path = write_settings(tmp_path, BASE)
    monkeypatch.setenv("GATEWAY_SETTINGS", path)
    assert load_settings().path == path


def test_missing_file_is_fixed_string(tmp_path):
    with pytest.raises(SettingsError) as ei:
        load_settings(str(tmp_path / "nope.json"))
    assert "not found" in str(ei.value)


def test_http_endpoint_refused_off_loopback(tmp_path):
    raw = dict(BASE, endpoint="http://gateway.example.com/mcp")
    with pytest.raises(SettingsError):
        load_settings(write_settings(tmp_path, raw))


def test_http_loopback_endpoint_allowed(tmp_path):
    raw = dict(BASE, endpoint="http://127.0.0.1:8765/mcp")
    settings = load_settings(write_settings(tmp_path, raw))
    assert settings.host == "127.0.0.1"


def test_endpoint_with_userinfo_refused(tmp_path):
    raw = dict(BASE, endpoint="https://user:pass@gateway.example.com/mcp")
    with pytest.raises(SettingsError) as ei:
        load_settings(write_settings(tmp_path, raw))
    assert "pass" not in str(ei.value)  # values are never echoed


def test_bearer_requires_token_source(tmp_path):
    raw = dict(BASE, auth={"mode": "bearer"})
    with pytest.raises(SettingsError):
        load_settings(write_settings(tmp_path, raw))


def test_surrogate_requires_provider(tmp_path):
    raw = dict(BASE, auth={"mode": "surrogate"})
    with pytest.raises(SettingsError):
        load_settings(write_settings(tmp_path, raw))


def test_tools_are_required(tmp_path):
    raw = dict(BASE, tools={"read_channel": "chat_read_channel"})
    with pytest.raises(SettingsError):
        load_settings(write_settings(tmp_path, raw))


def test_bearer_token_from_env_applied(tmp_path, monkeypatch):
    monkeypatch.setenv("GATEWAY_TEST_TOKEN", "test-token-value")
    settings = load_settings(write_settings(tmp_path, BASE))
    client = Client(settings)
    captured = {}

    def fake_open(request, timeout=None):
        captured["auth"] = request.get_header("Authorization")
        captured["url"] = request.full_url
        raise client_mod.urllib.error.URLError("stop here")

    monkeypatch.setattr(client.opener, "open", fake_open)
    with pytest.raises(client_mod.McpError):
        client.send("tools/call", {"name": "chat_read_channel",
                                   "arguments": {}})
    assert captured["auth"] == "Bearer test-token-value"
    assert captured["url"] == "https://gateway.example.com/mcp"


def test_bearer_missing_token_is_credential_error(tmp_path, monkeypatch):
    monkeypatch.delenv("GATEWAY_TEST_TOKEN", raising=False)
    settings = load_settings(write_settings(tmp_path, BASE))
    with pytest.raises(CredentialError) as ei:
        Client(settings)
    assert str(ei.value) == "credential lookup failed"


def test_surrogate_helper_is_used(tmp_path, monkeypatch):
    monkeypatch.delitem(sys.modules, "dynamic_credentials", raising=False)
    # A local credential helper module (the surrogate mode): the client
    # imports it from the settings module_path and lets it attach the
    # credential, restricted to the endpoint host.
    helper_dir = tmp_path / "helper"
    helper_dir.mkdir()
    (helper_dir / "dynamic_credentials.py").write_text(
        "def add_surrogate_to_request(request, provider, *, allowed_hosts):\n"
        "    request.add_header('X-Surrogate-Provider', provider)\n"
        "    request.add_header('X-Surrogate-Hosts', ','.join(allowed_hosts))\n")
    raw = dict(BASE, auth={"mode": "surrogate",
                           "provider": "custom.example-gateway",
                           "module_path": str(helper_dir)})
    settings = load_settings(write_settings(tmp_path, raw))
    client = Client(settings)
    captured = {}

    def fake_open(request, timeout=None):
        captured["provider"] = request.get_header("X-surrogate-provider")
        captured["hosts"] = request.get_header("X-surrogate-hosts")
        raise client_mod.urllib.error.URLError("stop here")

    monkeypatch.setattr(client.opener, "open", fake_open)
    with pytest.raises(client_mod.McpError):
        client.send("tools/call", {"name": "chat_read_channel",
                                   "arguments": {}})
    assert captured["provider"] == "custom.example-gateway"
    assert captured["hosts"] == "gateway.example.com"


def test_surrogate_helper_failure_is_fixed_string(tmp_path, monkeypatch):
    monkeypatch.delitem(sys.modules, "dynamic_credentials", raising=False)
    helper_dir = tmp_path / "helper"
    helper_dir.mkdir()
    (helper_dir / "dynamic_credentials.py").write_text(
        "raise RuntimeError('secret-bearing import failure')\n")
    raw = dict(BASE, auth={"mode": "surrogate",
                           "provider": "custom.example-gateway",
                           "module_path": str(helper_dir)})
    settings = load_settings(write_settings(tmp_path, raw))
    with pytest.raises(CredentialError) as ei:
        Client(settings)
    assert str(ei.value) == "credential lookup failed"
    assert "secret" not in str(ei.value)


def test_none_auth_sends_no_header(tmp_path, monkeypatch):
    raw = dict(BASE, auth={"mode": "none"})
    settings = load_settings(write_settings(tmp_path, raw))
    client = Client(settings)
    captured = {}

    def fake_open(request, timeout=None):
        captured["auth"] = request.get_header("Authorization")
        raise client_mod.urllib.error.URLError("stop here")

    monkeypatch.setattr(client.opener, "open", fake_open)
    with pytest.raises(client_mod.McpError):
        client.send("tools/call", {"name": "chat_read_channel",
                                   "arguments": {}})
    assert captured["auth"] is None
