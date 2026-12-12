# Generic gateway transport (example)

A Slack source adapter plus MCP gateway client for the poller daemon,
with the polling target as configuration instead of code: endpoint,
auth, tool names, and the target's bot/channel ids all come from a
settings file, so another fleet or service can point this transport at
its own gateway by writing its own settings. Nothing here names a real
gateway, channel, or bot; the example template uses a placeholder host.

This lives under `examples/`, not `templates/`: the templates are the
copy-into-every-poller pieces (daemon, example adapters), while this is
one transport shape — an MCP gateway exposing Slack read tools — that a
deployment adopts when its source sits behind such a gateway.

## Files

- `gateway_settings.py` — settings loading and validation. Resolution:
  explicit path, else `$GATEWAY_SETTINGS`, else `gateway-settings.json`
  next to the module. Error messages are fixed strings and never echo
  settings values.
- `gateway-settings.example.json` — the committed template (placeholder
  host). Copy it to `gateway-settings.json`, fill in your target, and
  keep the real file out of version control (it is gitignored here).
- `gateway_client.py` — the MCP client: one-shot `call-tool` /
  `list-tools` plus the `serve` subcommand (one JSON object per line on
  stdin/stdout, `{"ready": true}` after a single initialize, or
  `{"ready": false, "error": ..., "http_status": N}` when initialize
  fails, then exit 1; stdin EOF exits 0, so a dead daemon leaves no
  orphaned client behind). serve() answers reads only (the settings'
  read tools); a failed request is answered `ok: false` and never kills
  the loop; startup and per-request failures are reported with fixed
  strings only, so no credential-bearing text reaches the daemon log
  through the child's stderr. An HTTP error additionally carries
  diagnostics on its response line (`http_headers`: allowlisted
  response headers — WWW-Authenticate, cf-ray, server, content-type,
  retry-after, date; `http_body`: a 512-byte body snippet), omitted
  when the gateway did not answer with an HTTP error.
- `gateway_slack_adapter.py` — the Slack source adapter: one
  `gateway_client.py serve` process per adapter lifetime, initialized
  once; every poll's channel reads plus the sweep's reads share one MCP
  session; a 401 drops the session at once, `refresh_auth()` drops it
  for the daemon's retry; a process that dies mid-call is retried once
  on a fresh process (all calls are reads); a timeout is not retried.
  Transport errors are typed at this boundary: only a tool-level
  `thread_not_found` maps to 404 — a transport HTTP error other than
  401 (an expired Mcp-Session-Id answers 404) drops the session and
  resends the read once, then surfaces generic, so the daemon never
  drops a parent for an expired session. A 401 (at initialize or
  mid-session) carries the diagnostics into the daemon's auth log —
  WWW-Authenticate in its own field, the remaining headers folded
  into the body field as a prefix ahead of the snippet, all redacted
  by the daemon — plus the tool name and session age in the message,
  so a 401 log line can say which layer rejected the request. A 401
  at initialize is reported by serve() as a structured not-ready line
  and mapped to an auth error; the adapter parses the startup line
  before checking whether the child has exited, so a fast exit
  cannot discard the typed 401 as a generic startup failure. A
  thread fetch is bounded by one call timeout in total.

## Settings

```json
{
  "endpoint": "https://gateway.example.com/mcp",
  "auth": {"mode": "bearer", "token_env": "GATEWAY_TOKEN"},
  "tools": {
    "read_channel": "chat_read_channel",
    "read_thread": "chat_read_thread",
    "extra_read_tools": ["chat_whoami"],
    "extra_tools": ["chat_post_message"]
  },
  "target": {
    "bot_id": "bot-user-id",
    "channels": [{"id": "chan-queue", "name": "queue"}]
  }
}
```

- `endpoint` — HTTPS anywhere; HTTP only on loopback. No userinfo,
  query, or fragment. Redirects are refused.
- `auth.mode` — `bearer` (token from `token_env` or `token_file`, read
  once at client startup; the adapter respawns the client on a 401, so
  a rotated token is picked up by the retry), `surrogate` (a local
  credential helper module named `dynamic_credentials`, found via
  `auth.module_path` else the import path, attaches a surrogate for
  `auth.provider` restricted to the endpoint host), or `none`.
- `tools.read_channel` / `tools.read_thread` — the gateway's read tool
  names (required). `extra_read_tools` are also answerable in serve
  mode; `extra_tools` are one-shot only (serve stays read-only, because
  the adapter's resend-on-death is safe only for reads).
- `target.bot_id` — the bot's own user id (its lines are never queued);
  `adapter_options.bot_id` overrides it.
- `target.channels` — the target's channel ids. The poller config still
  decides which channels are polled; when this list is present, the
  adapter refuses a channel outside it, so a config typo cannot poll a
  channel the target never declared.
- `request_timeout_secs` — optional per-request HTTP timeout
  (default 45).

## Wiring a poller to it

Point the poller config's adapter at this module and pass the settings
path (the client defaults to the sibling `gateway_client.py`):

```json
{
  "adapter": "path/to/gateway_slack_adapter.py",
  "adapter_options": {"settings": "~/gateway-settings.json", "limit": 10},
  "channels": [{"id": "chan-queue", "name": "queue"}]
}
```

## Tests

In `tests/daemon/` (so the existing CI pytest step runs them):
`test_gateway_slack_adapter.py` (fake serve-mode client),
`test_gateway_client_serve.py` (stubbed client), and
`test_gateway_settings.py` (settings validation + auth modes). No live
calls; placeholder values throughout. The surrogate helper is imported
lazily, only in surrogate mode, so the tests collect and run anywhere.
