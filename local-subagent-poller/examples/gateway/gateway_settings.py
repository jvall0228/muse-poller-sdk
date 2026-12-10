"""Settings for the generic gateway transport (client + Slack adapter).

The polling target is configuration, not code: endpoint, auth, tool
names, and the target's bot/channel ids all come from a settings file
(or the environment), so another fleet or service can point this
transport at its own gateway by writing its own settings. No default
names any real gateway; the committed `gateway-settings.example.json`
template uses a placeholder host, and the operator's real settings
file is gitignored and never committed.

Resolution order for the settings file:
  1. an explicit path (adapter_options `settings`, or `--settings`);
  2. the `GATEWAY_SETTINGS` environment variable;
  3. `gateway-settings.json` next to this module.

Settings shape (see the example template):
  endpoint  - MCP endpoint URL. HTTPS anywhere; HTTP only on loopback
              (a local dev gateway). No userinfo, query, or fragment.
  auth      - {"mode": "bearer", "token_env": "NAME"} or
              {"mode": "bearer", "token_file": "~/path"} (generic path),
              {"mode": "surrogate", "provider": "custom.name",
               "module_path": "/dir"} (a local credential helper module
              named `dynamic_credentials` exposing
              `add_surrogate_to_request`; `module_path` optional), or
              {"mode": "none"}.
  tools     - {"read_channel": ..., "read_thread": ...} (required),
              optional "extra_read_tools" (also answerable in serve
              mode) and "extra_tools" (one-shot path only; serve mode
              stays read-only).
  target    - optional {"bot_id": ..., "channels": [{"id", "name"}]}:
              the polling target's own ids. The daemon's config still
              decides which channels are polled; when target channels
              are listed, the adapter refuses channels outside the list.
  request_timeout_secs - optional per-request HTTP timeout (default 45).

Error messages are fixed strings: they never echo settings values, so
an endpoint or credential name cannot leak into a log through them.
"""
import json
import os
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

SETTINGS_ENV = "GATEWAY_SETTINGS"
DEFAULT_SETTINGS_NAME = "gateway-settings.json"
DEFAULT_REQUEST_TIMEOUT_SECS = 45.0
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


class SettingsError(ValueError):
    """The settings file is missing or invalid. Fixed-string messages."""


@dataclass(frozen=True)
class AuthSettings:
    mode: str  # "bearer" | "surrogate" | "none"
    token_env: str = ""
    token_file: str = ""
    provider: str = ""
    module_path: str = ""


@dataclass(frozen=True)
class ToolSettings:
    read_channel: str
    read_thread: str
    extra_read_tools: tuple[str, ...] = ()
    extra_tools: tuple[str, ...] = ()

    @property
    def serve_tools(self) -> frozenset[str]:
        """Tools serve() may answer: reads only. The adapter resends a
        call once when the child dies mid-call, which is safe only for
        reads — a write resent after the gateway acted would post
        twice. The one-shot path keeps the full allowed set."""
        return frozenset(
            (self.read_channel, self.read_thread, *self.extra_read_tools))

    @property
    def allowed_tools(self) -> frozenset[str]:
        return self.serve_tools | frozenset(self.extra_tools)


@dataclass(frozen=True)
class TargetSettings:
    bot_id: str = ""
    channel_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class Settings:
    endpoint: str
    host: str
    auth: AuthSettings
    tools: ToolSettings
    target: TargetSettings = field(default_factory=TargetSettings)
    request_timeout_secs: float = DEFAULT_REQUEST_TIMEOUT_SECS
    path: str = ""  # resolved settings file, for passing to the client


def resolve_settings_path(explicit: str | None = None) -> Path:
    """Explicit path, else $GATEWAY_SETTINGS, else next to this module."""
    raw = explicit or os.environ.get(SETTINGS_ENV) or ""
    if raw:
        return Path(os.path.expanduser(raw))
    return Path(__file__).resolve().parent / DEFAULT_SETTINGS_NAME


def _require_str(obj: dict, key: str, where: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise SettingsError(f"gateway settings: {where}.{key} is required")
    return value


def _optional_str(obj: dict, key: str, where: str) -> str:
    value = obj.get(key, "")
    if not isinstance(value, str):
        raise SettingsError(f"gateway settings: {where}.{key} must be a string")
    return value


def _str_tuple(obj: dict, key: str, where: str) -> tuple[str, ...]:
    value = obj.get(key, [])
    if not isinstance(value, list) or not all(
            isinstance(v, str) and v.strip() for v in value):
        raise SettingsError(
            f"gateway settings: {where}.{key} must be a list of strings")
    return tuple(value)


def _parse_endpoint(raw: object) -> tuple[str, str]:
    if not isinstance(raw, str) or not raw.strip():
        raise SettingsError("gateway settings: endpoint is required")
    parts = urllib.parse.urlsplit(raw)
    if (
        not parts.hostname
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or not (parts.scheme == "https"
                or (parts.scheme == "http"
                    and parts.hostname in _LOOPBACK_HOSTS))
    ):
        raise SettingsError(
            "gateway settings: endpoint must be an HTTPS URL "
            "(HTTP only on loopback) with no userinfo, query, or fragment")
    return raw, parts.hostname


def _parse_auth(raw: object) -> AuthSettings:
    if raw is None:
        return AuthSettings(mode="none")
    if not isinstance(raw, dict):
        raise SettingsError("gateway settings: auth must be an object")
    mode = raw.get("mode", "none")
    if mode == "none":
        return AuthSettings(mode="none")
    if mode == "bearer":
        auth = AuthSettings(
            mode="bearer",
            token_env=_optional_str(raw, "token_env", "auth"),
            token_file=_optional_str(raw, "token_file", "auth"),
        )
        if not auth.token_env and not auth.token_file:
            raise SettingsError(
                "gateway settings: auth.token_env or auth.token_file "
                "is required for bearer auth")
        return auth
    if mode == "surrogate":
        return AuthSettings(
            mode="surrogate",
            provider=_require_str(raw, "provider", "auth"),
            module_path=_optional_str(raw, "module_path", "auth"),
        )
    raise SettingsError(
        "gateway settings: auth.mode must be bearer, surrogate, or none")


def _parse_tools(raw: object) -> ToolSettings:
    if not isinstance(raw, dict):
        raise SettingsError("gateway settings: tools must be an object")
    return ToolSettings(
        read_channel=_require_str(raw, "read_channel", "tools"),
        read_thread=_require_str(raw, "read_thread", "tools"),
        extra_read_tools=_str_tuple(raw, "extra_read_tools", "tools"),
        extra_tools=_str_tuple(raw, "extra_tools", "tools"),
    )


def _parse_target(raw: object) -> TargetSettings:
    if raw is None:
        return TargetSettings()
    if not isinstance(raw, dict):
        raise SettingsError("gateway settings: target must be an object")
    channels = raw.get("channels", [])
    if not isinstance(channels, list):
        raise SettingsError("gateway settings: target.channels must be a list")
    ids = []
    for entry in channels:
        if isinstance(entry, str) and entry.strip():
            ids.append(entry)
        elif isinstance(entry, dict):
            ids.append(_require_str(entry, "id", "target.channels"))
        else:
            raise SettingsError(
                "gateway settings: target.channels entries need an id")
    return TargetSettings(
        bot_id=_optional_str(raw, "bot_id", "target"),
        channel_ids=tuple(ids),
    )


def load_settings(explicit_path: str | None = None) -> Settings:
    """Load and validate the settings file. Raises SettingsError with a
    fixed-string message (never echoing a settings value) when the file
    is missing, unparsable, or invalid."""
    path = resolve_settings_path(explicit_path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        raise SettingsError(
            "gateway settings: settings file not found "
            "(copy gateway-settings.example.json and fill it in, "
            "or set GATEWAY_SETTINGS)") from None
    except ValueError:
        raise SettingsError(
            "gateway settings: settings file is not valid JSON") from None
    if not isinstance(raw, dict):
        raise SettingsError("gateway settings: settings must be a JSON object")
    endpoint, host = _parse_endpoint(raw.get("endpoint"))
    timeout = raw.get("request_timeout_secs", DEFAULT_REQUEST_TIMEOUT_SECS)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) \
            or timeout <= 0:
        raise SettingsError(
            "gateway settings: request_timeout_secs must be positive")
    return Settings(
        endpoint=endpoint,
        host=host,
        auth=_parse_auth(raw.get("auth")),
        tools=_parse_tools(raw.get("tools")),
        target=_parse_target(raw.get("target")),
        request_timeout_secs=float(timeout),
        path=str(path),
    )
