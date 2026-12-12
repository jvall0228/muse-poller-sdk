#!/usr/bin/env python3
"""Generic MCP gateway client: one-shot calls plus a persistent serve mode.

The gateway is configuration, not code (see gateway_settings.py): the
endpoint, auth, and tool names come from a settings file — `--settings
<path>`, else $GATEWAY_SETTINGS, else `gateway-settings.json` next to
this file. Copy `gateway-settings.example.json`, fill in your target,
and keep the real file out of version control.

Auth modes (settings `auth.mode`):
  bearer    - `Authorization: Bearer <token>`, the token read once at
              startup from the env var or file the settings name.
  surrogate - a local credential helper module (`dynamic_credentials`,
              found via settings `auth.module_path`, else the import
              path) attaches a surrogate for settings `auth.provider`,
              restricted to the endpoint host.
  none      - no auth header (a local or already-authenticated gateway).
"""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gateway_settings import Settings, SettingsError, load_settings

PROTOCOLS = {"2025-11-25", "2025-06-18", "2025-03-26"}


class CredentialError(RuntimeError):
    """The credential could not be obtained. Its message is a fixed
    string: credential-helper errors are external text and can carry
    the credential itself, so they are never propagated."""


def _http_status_of(error: Exception) -> int | None:
    """The HTTP status carried by an McpError, if any: the structured
    attribute when send() captured one, else the message text (errors
    constructed without diagnostics still parse)."""
    status = getattr(error, "http_status", None)
    if isinstance(status, int):
        return status
    m = re.search(r"MCP returned HTTP (\d+)", str(error))
    return int(m.group(1)) if m else None


# Response headers worth carrying into a 401 diagnostic: the auth
# challenge, the edge request id (cf-ray, for correlating with
# gateway-side logs), and what answered (server/content-type).
# Allowlist only — request headers are never captured, and response
# headers outside this list (cookies, session ids) never leave the
# client.
_DIAGNOSTIC_HEADERS = ("www-authenticate", "cf-ray", "server",
                       "content-type", "retry-after", "date")
_DIAGNOSTIC_BODY_CAP = 512  # bytes of error body kept as a snippet
_DIAGNOSTIC_HEADER_CAP = 200  # chars per header value


def _http_diagnostics(
        error: urllib.error.HTTPError) -> tuple[dict[str, str], str | None]:
    """Allowlisted headers + a capped body snippet from an HTTP error.

    A bare "HTTP 401" cannot say which layer rejected the request —
    an edge auth challenge, the gateway itself, or the MCP session
    layer. The WWW-Authenticate challenge, the edge request id, and
    the error body are what distinguish them, so they travel with the
    McpError to the daemon's log (redacted there). Capture must never
    mask the original error: the body read is bounded and every
    failure here degrades to a missing field."""
    headers: dict[str, str] = {}
    try:
        raw_headers = error.headers
        if raw_headers is not None:
            for name in _DIAGNOSTIC_HEADERS:
                value = raw_headers.get(name)
                if value:
                    # Collapse whitespace/control chars: a header value
                    # must not be able to forge log structure.
                    headers[name] = " ".join(str(value).split())[
                        :_DIAGNOSTIC_HEADER_CAP]
    except Exception:  # noqa: BLE001 - diagnostics never mask the error
        headers = {}
    body = None
    try:
        raw = error.read(_DIAGNOSTIC_BODY_CAP)
        if raw:
            body = raw.decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - a failed body read is just absent
        body = None
    return headers, body


def _diagnostic_fields(error: Exception) -> dict:
    """The serve-protocol diagnostic fields for an McpError, omitting
    whatever was not captured."""
    fields = {}
    headers = getattr(error, "http_headers", None)
    if headers:
        fields["http_headers"] = headers
    body = getattr(error, "http_body", None)
    if body:
        fields["http_body"] = body
    return fields


def _answer(resp: dict) -> bool:
    """Print one response line; False when stdout is dead (caller exits).
    A failed write means the daemon is gone — there is nothing left to
    answer, so the child exits instead of looping on a broken pipe."""
    try:
        print(json.dumps(resp), flush=True)
        return True
    except (BrokenPipeError, OSError, ValueError):
        return False


class McpError(RuntimeError):
    """A transport or protocol failure with no automatic replay. An
    HTTP failure also carries structured diagnostics (status,
    allowlisted response headers, capped body snippet) for the
    daemon's auth log; the message text stays a fixed literal."""

    def __init__(self, message: str, *, http_status: int | None = None,
                 http_headers: dict[str, str] | None = None,
                 http_body: str | None = None):
        super().__init__(message)
        self.http_status = http_status
        self.http_headers = http_headers
        self.http_body = http_body


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise McpError("MCP endpoint redirected; verify the endpoint before continuing")


class Client:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.host = settings.host
        self.opener = urllib.request.build_opener(NoRedirect())
        self.session = None
        self.protocol = "2025-11-25"
        self.sequence = 0
        self._bearer_token = ""
        self._surrogate = None  # (add_surrogate_to_request, provider)
        if settings.auth.mode == "bearer":
            self._bearer_token = self._read_bearer_token()
            if not self._bearer_token:
                raise CredentialError("credential lookup failed")
        elif settings.auth.mode == "surrogate":
            self._surrogate = self._load_surrogate()

    def _read_bearer_token(self) -> str:
        auth = self.settings.auth
        if auth.token_file:
            try:
                return Path(os.path.expanduser(auth.token_file)) \
                    .read_text(encoding="utf-8").strip()
            except OSError:
                return ""
        return os.environ.get(auth.token_env, "").strip()

    def _load_surrogate(self):
        """Import the local credential helper lazily, only in surrogate
        mode, so bearer/none deployments never need the module. Any
        failure is a fixed-string CredentialError."""
        module_path = self.settings.auth.module_path
        if module_path:
            expanded = os.path.expanduser(module_path)
            if expanded not in sys.path:
                sys.path.insert(0, expanded)
        try:
            from dynamic_credentials import add_surrogate_to_request
        except Exception:  # noqa: BLE001 - any import failure is the same fact
            raise CredentialError("credential lookup failed") from None
        return add_surrogate_to_request, self.settings.auth.provider

    def _apply_auth(self, request: urllib.request.Request) -> None:
        mode = self.settings.auth.mode
        if mode == "bearer":
            request.add_header("Authorization", f"Bearer {self._bearer_token}")
        elif mode == "surrogate":
            assert self._surrogate is not None
            add_surrogate, provider = self._surrogate
            try:
                add_surrogate(request, provider, allowed_hosts=[self.host])
            except Exception:  # noqa: BLE001 - helper text is external; never print it
                raise CredentialError("credential lookup failed") from None

    def send(self, method, params, *, notification=False):
        self.sequence += 1
        request_id = None if notification else self.sequence
        body = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            body["id"] = request_id
        encoded = json.dumps(body).encode()
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": self.protocol,
            "User-Agent": "muse-mcp-client/0.1",
        }
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        request = urllib.request.Request(
            self.settings.endpoint, data=encoded, headers=headers,
            method="POST")
        self._apply_auth(request)
        try:
            with self.opener.open(
                    request,
                    timeout=self.settings.request_timeout_secs) as response:
                if session := response.headers.get("Mcp-Session-Id"):
                    if not all(33 <= ord(c) <= 126 for c in session):
                        raise McpError("MCP server returned an invalid session header")
                    self.session = session
                if notification and response.status == 202:
                    return None
                if notification:
                    raise McpError("MCP server did not accept the initialization notification")
                return self.read_result(response, request_id)
        except urllib.error.HTTPError as error:
            headers, body = _http_diagnostics(error)
            raise McpError(
                f"MCP returned HTTP {error.code}; the operation was not replayed",
                http_status=error.code,
                http_headers=headers or None,
                http_body=body) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise McpError("MCP request did not complete; check any write before retrying") from None

    @staticmethod
    def decode(payload, request_id):
        message = json.loads(payload)
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            raise McpError("MCP returned an invalid JSON-RPC message")
        if type(message.get("id")) is not int or message["id"] != request_id:
            return None
        if "error" in message:
            raise McpError("MCP returned a JSON-RPC error; the operation was not replayed")
        if not isinstance(message.get("result"), dict):
            raise McpError("MCP returned no result object")
        return message["result"]

    @classmethod
    def read_result(cls, response, request_id):
        content_type = response.headers.get_content_type()
        if content_type == "application/json":
            result = cls.decode(response.read(), request_id)
            if result is None:
                raise McpError("MCP returned the wrong request ID")
            return result
        if content_type != "text/event-stream":
            raise McpError("MCP returned an unsupported content type")
        data = []
        while True:
            line = response.readline()
            if not line:
                raise McpError("MCP event stream ended before the matching result")
            line = line.rstrip(b"\r\n")
            if line.startswith(b"data:"):
                data.append(line[5:].lstrip(b" "))
            elif not line and data:
                result = cls.decode(b"\n".join(data), request_id)
                data.clear()
                if result is not None:
                    return result

    def initialize(self):
        result = self.send("initialize", {
            "protocolVersion": self.protocol,
            "capabilities": {},
            "clientInfo": {"name": "muse-custom-connector", "version": "1"},
        })
        protocol = result.get("protocolVersion")
        capabilities = result.get("capabilities")
        if (
            not isinstance(protocol, str)
            or protocol not in PROTOCOLS
            or not isinstance(capabilities, dict)
            or not isinstance(capabilities.get("tools"), dict)
        ):
            raise McpError("MCP server did not negotiate a supported tool protocol")
        self.protocol = protocol
        self.send("notifications/initialized", {}, notification=True)


def serve(settings: Settings):
    """Persistent MCP client: initialize once, then serve tool calls from stdin.

    Protocol (one JSON object per line, stdin -> stdout):
      request:  {"id": <n>, "tool": "<name>", "arguments": {...}}
      response: {"id": <n>, "ok": true, "result": {...}}
                {"id": <n>, "ok": false, "error": "<msg>", "http_status": <n>?,
                 "http_headers": {...}?, "http_body": "<snippet>"?}
      ready:    {"ready": true} — printed once after initialize succeeds.
      not-ready: {"ready": false, "error": "<fixed msg>", "http_status": <n>|null,
                  "http_headers": {...}?, "http_body": "<snippet>"?}
                — printed instead of ready when initialize fails, then
                the process exits 1. The adapter maps http_status 401 to
                an auth error; anything else is a generic startup failure.
    http_headers/http_body are the HTTP error's diagnostics (allowlisted
    response headers, capped body snippet) when the gateway answered
    with an HTTP error; they are omitted otherwise. They exist so a 401
    log line can say which layer rejected the request.
    serve() answers reads only (settings tools.serve_tools): the adapter
    resends a call once when the child dies mid-call, which is safe only
    for reads. The same MCP session serves every call, so the gateway
    sees one login per process lifetime instead of one per call. A
    failed call is reported on its response line and never kills the
    loop; stdin EOF exits 0, so the process dies with its parent
    instead of lingering orphaned. Nothing credential-bearing reaches
    stderr: startup failures are reported on stdout with fixed strings,
    per-request failures are answered the same way, and only tracebacks
    — source lines, never values — can still land on stderr.
    """
    try:
        client = Client(settings)
        client.initialize()
    except McpError as e:
        # Every McpError message in this file is a fixed literal (the
        # only variable part is the HTTP code), so it is safe to print.
        _answer({"ready": False, "error": str(e),
                 "http_status": _http_status_of(e),
                 **_diagnostic_fields(e)})
        return 1
    except CredentialError:
        # Credential-helper text is external (it can carry the
        # credential): never print it. The adapter only needs to know
        # the login failed.
        _answer({"ready": False, "error": "credential lookup failed",
                 "http_status": None})
        return 1
    except Exception as e:  # noqa: BLE001 - startup must report, not crash
        _answer({"ready": False,
                 "error": f"startup failed: {type(e).__name__}",
                 "http_status": None})
        return 1
    if not _answer({"ready": True}):
        return 1
    serve_tools = settings.tools.serve_tools
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            if not _answer({"id": None, "ok": False,
                            "error": "invalid request line"}):
                return 1
            continue
        if not isinstance(req, dict):
            if not _answer({"id": None, "ok": False,
                            "error": "invalid request line"}):
                return 1
            continue
        req_id = req.get("id")
        tool = req.get("tool")
        args = req.get("arguments")
        if not isinstance(tool, str) or tool not in serve_tools \
                or not isinstance(args, dict):
            if not _answer({"id": req_id, "ok": False,
                            "error": f"unknown tool: {tool!r}"}):
                return 1
            continue
        try:
            result = client.send("tools/call", {"name": tool, "arguments": args})
        except McpError as e:
            resp = {"id": req_id, "ok": False, "error": str(e)}
            status = _http_status_of(e)
            if status is not None:
                resp["http_status"] = status
            resp.update(_diagnostic_fields(e))
            if not _answer(resp):
                return 1
            continue
        except Exception as e:  # noqa: BLE001 - a failed call must not kill the loop
            # The error text is external (a credential lookup can carry
            # the credential), so report only the class name; the session
            # stays alive for the next request.
            if not _answer({"id": req_id, "ok": False,
                            "error": f"serve request failed: {type(e).__name__}"}):
                return 1
            continue
        if isinstance(result, dict) and result.get("isError"):
            # The transport succeeded but the tool errored (e.g. a
            # thread_not_found): report it as a failed call so the caller
            # can type it, instead of returning an error result as success.
            text = None
            try:
                text = result["content"][0]["text"]
            except (KeyError, IndexError, TypeError, AttributeError):
                text = None
            if not _answer({"id": req_id, "ok": False,
                            "error": text if isinstance(text, str)
                            else json.dumps(result)[:500]}):
                return 1
            continue
        if not _answer({"id": req_id, "ok": True, "result": result}):
            return 1
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", metavar="PATH",
                        help="gateway settings file "
                             "(default: $GATEWAY_SETTINGS, else "
                             "gateway-settings.json next to this file)")
    subparsers = parser.add_subparsers(dest="command", required=True)
    listing = subparsers.add_parser("list-tools")
    listing.add_argument("--cursor")
    calling = subparsers.add_parser("call-tool")
    calling.add_argument("--name", required=True)
    calling.add_argument("--arguments-file", type=Path, required=True)
    subparsers.add_parser("serve")
    args = parser.parse_args()
    try:
        settings = load_settings(args.settings)
    except SettingsError as error:
        if args.command == "serve":
            # The adapter reads the startup line, not stderr: report
            # there, with the fixed-string settings message.
            _answer({"ready": False, "error": str(error),
                     "http_status": None})
            return 1
        print(f"error: {error}", file=sys.stderr)
        return 1
    if args.command == "serve":
        return serve(settings)
    if args.command == "call-tool":
        if args.name not in settings.tools.allowed_tools:
            parser.error("tool is not in the settings allowed set "
                         "(tools.extra_tools for one-shot writes)")
        arguments = json.loads(args.arguments_file.read_bytes())
        if not isinstance(arguments, dict):
            parser.error("arguments must be a JSON object")
    client = Client(settings)
    client.initialize()
    if args.command == "list-tools":
        result = client.send("tools/list", {"cursor": args.cursor} if args.cursor else {})
    else:
        result = client.send("tools/call", {"name": args.name, "arguments": arguments})
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result.get("isError") else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (McpError, CredentialError, ValueError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1)
