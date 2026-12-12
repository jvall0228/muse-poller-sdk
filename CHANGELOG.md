# Changelog

## 1.8.1 — 2026-12-11

401 diagnostics for the generic gateway transport. Lone absorbed 401s
persist after session reuse (~1-2/day; per-HTTP-request rate ~2-3e-4
in both the login-churn and session-reuse eras, and one 401 landed on
the first call seconds after a successful initialize), so the
rejection is per-request auth, not session expiry — but the log line
carried only "HTTP 401", which cannot say which layer rejected the
request. The daemon already logged `SourceError.www_authenticate` /
`body` redacted; nothing upstream populated them.

### Added

- **HTTP error diagnostics in the gateway client.** On an HTTP error,
  `gateway_client.py` captures allowlisted response headers
  (WWW-Authenticate, cf-ray, server, content-type, retry-after, date;
  values capped and whitespace-collapsed) plus a 512-byte body
  snippet onto the `McpError`, and `serve()` carries them as optional
  `http_headers`/`http_body` fields on the not-ready line and
  per-request error responses. Capture is bounded and failure-proof:
  a body read that fails degrades to a missing field, never masks the
  original error. Request headers are never captured; the one-shot
  path and all message texts are unchanged.
- **Diagnostics in the adapter's 401.** `gateway_slack_adapter.py`
  populates `SourceError.www_authenticate` and folds the remaining
  headers into `body` as a compact prefix ahead of the snippet
  (cf-ray first, so it survives the daemon's truncation and can be
  correlated with gateway-side logs), shape-validating and re-capping
  the child's output at the boundary. The 401 message gains the tool
  name and session age (`initialize` at startup): a 401 seconds after
  initialize reads differently from one hours into a session. Auth
  classification is unchanged — status only.

Redeploy: same copy step as 1.8.0 (adapter + client), then restart;
this change alone alters nothing live. Stacked on the 1.8.0 PR.

## 1.8.0 — 2026-12-10

The gateway transport is generic and back in the public SDK. It first
lived in a private companion because the client named the gateway
hostname; the fix is configuration, not a private copy — the polling
target itself is now settings, so another fleet or service can point
the transport at its own gateway.

### Added

- **Generic gateway transport example (`local-subagent-poller/examples/gateway/`).**
  The Slack adapter, MCP client, and their tests return as an example
  (not a template: it is one transport shape, adopted when a source
  sits behind an MCP gateway exposing Slack read tools). Endpoint,
  auth, tool names, and the target's bot/channel ids come from a
  settings file — explicit path, else `$GATEWAY_SETTINGS`, else
  `gateway-settings.json` next to the module. The committed
  `gateway-settings.example.json` template uses a placeholder host;
  the operator's real settings file is gitignored and never committed.
  No default, example, doc, test, or commit message names a real
  gateway. Behavior is unchanged from the reviewed transport:
  persistent `serve` process, 401 drops the session, `thread_not_found`
  is the only 404, other transport errors drop-and-resend once,
  structured not-ready line, read-only serve tools, whole-fetch
  deadline.
- **Configurable auth.** `bearer` (token from an env var or file, read
  once at client startup; the adapter respawns the client on a 401, so
  a rotated token is picked up by the retry), `surrogate` (a local
  credential helper module attaches a surrogate for a named provider,
  restricted to the endpoint host — imported lazily, only in this
  mode), or `none`. Settings and credential errors are fixed strings
  that never echo a settings value or helper text.
- **Target channel guard.** When the settings list target channels,
  the adapter refuses a channel outside the list before any gateway
  call, so a poller-config typo cannot poll an undeclared channel.
- **Tests in `tests/daemon/`** (adapter, serve loop, settings/auth), so
  the existing CI pytest step runs them with no workflow change. The
  surrogate helper's lazy import removes the old off-VM collection
  problem: no stub module is needed anywhere.

### Changed

- **Placement.** The private companion copy of the transport is
  removed in its own PR in that repo; this repo's example is the
  single reviewed home. Redeploy after merge: copy
  `examples/gateway/gateway_slack_adapter.py`,
  `gateway_client.py`, and `gateway_settings.py` to the poller, write
  the local `gateway-settings.json` (real endpoint/auth/target ids,
  gitignored), point `adapter_options.settings` at it, restart the
  daemon from the registry command, verify polling.
- **Docs.** ADR-24's placement text, the verification and review
  guides, and the skill's refresh_auth row now point at the generic
  example; the stale 1.7.0 placement/redeploy lines below carry
  correction notes.

## 1.7.0 — 2026-12-08

Token reuse: a 401 retry re-fetches the credential first instead of replaying the same dead token (ADR-24). The measurement behind it: the gateway client presents the same `hsurr:*` surrogate on every call (three consecutive authd lookups returned byte-identical values), so no per-call token refresh happens client-side — but the daemon still logged in fresh five times a minute (one `client.py` subprocess per channel read, ~3.9s per call, ~14s polls), and the 401s sped up as restarts piled on logins. The fix removes the login churn: one session, reused until a 401 drops it.

### Added

- **Optional `Source.refresh_auth()` (ADR-24).** After a 401 (seed or poll) and after the backoff sleep, just before the retry attempt, the daemon calls the adapter's `refresh_auth()` when it defines one, so the 1.6.0 retry is a fresh-auth attempt, not a replay with the same dead token. The refresh runs after the sleep (not before it): a token that rotated mid-sleep is picked up by the retry, and no log line lands between the 401's `poll_failed` and the sleep — the watchdog reads only the last log line, and requires `poll_failed`, to tell backing-off from hung. An adapter without it retries exactly as before. A failed refresh is logged (`auth_refresh_failed`, warn, redacted — including bare `hsurr:` surrogates, `xox?-` Slack tokens and `xapp-` app-level tokens) and never breaks the ladder — the exit still comes after `max_consecutive_auth_failures` consecutive 401s, and no refresh runs on the exiting 401 or on a good poll. A Python `async def refresh_auth` (or any other awaitable) is a contract violation: it is logged as a failed refresh instead of silently never running, and a coroutine is closed. Both daemons mirrored, as in 1.5.0/1.6.0.
- **Example Slack adapters: token cached once, refreshed on 401.** The token is read once at construction and reused for every call; `refresh_auth()` re-reads it from the token source — a `token_file` when set (the realistic rotation path, since an env var cannot change under a running process), else the env var. A refresh that yields no token raises `SourceError(401)` with no token value in the message. The `token_file` docs say to write it atomically (temp file, then rename): a refresh that reads an empty or partial file replaces the cached token and costs a ladder rung. No new config keys.
- **Fleet gateway adapter: one `client.py serve` process per daemon run.** [Placement corrected in 1.8.0: the transport is now the generic example in `local-subagent-poller/examples/gateway/`; see that entry.] `client.py` gains a `serve` subcommand (one JSON object per line on stdin/stdout, `{"ready": true}` after a single initialize; `call-tool` unchanged). The fleet adapter holds one serve process for the adapter's lifetime: every poll's channel reads plus the sweep's reads share one MCP session, and a 401 drops the session at once so the retry is a fresh login. A process that dies mid-call is retried once on a fresh process (all calls through the adapter are reads); a timeout is not retried. stdin EOF exits the child, so a dead daemon leaves no orphaned client behind. Measured live against the gateway (read-only): first fetch 2.48s (spawn + initialize + read), second fetch on the same session 0.69s, fetch after `refresh_auth` 2.97s. The adapter and client at first lived in a private tooling repo, not here, because `client.py` named the gateway hostname, which stays private (owner decision, Dec 2026). [Corrected in 1.8.0: the transport is generic and settings-driven in this repo; the hostname lives only in a local gitignored settings file.] **Review round 2 (Duet, Dec 8):** transport errors are typed at the serve boundary — only a tool-level `thread_not_found` maps to 404; a transport HTTP error other than 401 (an expired Mcp-Session-Id answers 404; a gateway fault answers 500) drops the session and resends the read once on a fresh session, then surfaces generic, so the daemon never drops a parent for an expired session. A 401 at initialize (cold start, or the login after `refresh_auth` dropped the session) is reported by serve() on stdout as a structured not-ready line (`{"ready": false, "http_status": 401}`) and mapped by the adapter — parsing the startup line before checking whether the child has exited, so a fast exit cannot discard the typed 401 as a generic startup failure — so the daemon's auth ladder owns the retry and a dead token still exits as `error.json` kind `auth`. serve() answers reads only (SERVE_TOOLS); a failed request is answered `ok: false` and never kills the loop; a thread fetch is bounded by one call timeout in total, not per page. The same deadline was applied to the example Slack adapters, whose fetch_thread had the identical wrong comment and the same unbounded behavior (found by the whole-repo stale-statement grep). No credential-bearing external text reaches the daemon log through the child's stderr: serve() reports failures on stdout with fixed strings only.
- **Tests.** 10 new Python daemon tests and 10 new TS tests (refresh after the backoff sleep before the retry, each retry but not on exit, adapter without refresh retries unchanged, failing refresh logged with the ladder continuing, seed 401 refreshes, the last log line during a failed-refresh backoff is still `poll_failed`, the retry presents a token rotated during the backoff, a bare token in a refresh error is redacted; Python only: an async `refresh_auth` is closed and logged as a failed refresh instead of silently never running, and any other awaitable is logged the same way; TS only: a rejecting-promise `refreshAuth` is logged and the ladder continues, plus a `redactAuthValue` unit test); 3 new example-adapter tests per language (token reused across calls, rotation picked up only by refresh, empty refresh raises 401) plus 1 per language for the round-2 whole-fetch deadline; 23 fleet-adapter tests against a fake serve-mode client (7 rewritten for the persistent transport, 8 new: one process serves many calls, 401 drops and respawns, refresh drops, dead-process respawn, dying twice raises, dying after a response respawns, timeout kills, no-ready startup fails; 8 round-2 tests: a transport 404 resends once and succeeds, a repeated transport 404 surfaces generic, a transport 500 resends once, a startup 401 maps to 401, a startup 401 still maps after the child exits, a startup 500 stays generic, a startup 401 exits as auth through the daemon's ladder, a thread fetch is bounded by one call timeout) plus 9 serve-loop tests against a stubbed Client (read-only rejection of write tools, the exact read-only tool set, a non-McpError answer keeps the session alive, non-object and unhashable-tool request lines answered, malformed JSON answered, initialize 401 and credential-error not-ready lines with fixed strings, a tool-error result reported not as success). Full suite: 91 Python tests, 77 TS tests, `tsc --noEmit` clean. New tests verified to fail without the code change (via `git stash` on the changed file, or run before the fix). Bare `xapp-` app-level tokens are redacted in daemon logs alongside `hsurr:` and `xox?-`.

### Open questions (for Duet)

- Merge order: #13 (thread-reply sweep, 1.5.0) first, then #14 (401 retry, 1.6.0), then this — this branch is stacked on #14, and the refresh hook only has meaning once the retry ladder exists.
- The literal refresh theory is not supported client-side: the surrogate is stable across calls, so nothing mints a fresh token per login from this VM. What the session reuse does test is the login churn itself (five fresh MCP sessions a minute → one per daemon run). If 401s persist at the same rate after the local run, the cause is gateway-side flapping, not login churn.
- Redeploy (after merge + review): copy the new SDK `daemon.py` + the reviewed adapter + the `serve`-capable client into the fleet poller, restart the daemon from the registry command, verify polling; the fleet config needs no change (no new keys). [Corrected in 1.8.0: the transport files now come from `examples/gateway/` in this repo, plus a local settings file; see that entry's redeploy mapping.] [Corrected: the "live daemon is untouched" line above is stale — the local 1.7.0 build was already installed Dec 8 ~15:50 UTC as the token-reuse experiment (backup at `~/workspace/fleet-queue-poller/backup-2026-12-08-pre-170/`). This round's fixes go into the next build; the live daemon keeps running the current 1.7.0 build during review.]
- Placement, resolved at the time (owner decision, Dec 2026): the gateway hostname stays private, so the fleet transport moved out of this public repo into a private companion, and this branch's history was rewritten so the hostname never lands on it before merge. [Superseded in 1.8.0: the transport is generic and back in this repo under `examples/gateway/`, with the hostname only in a local gitignored settings file; the companion copy is removed in its own PR. The pre-rewrite commits remain reachable on GitHub by SHA until garbage-collected — the owner's call is to wait for garbage collection.]

## 1.6.0 — 2026-12-08

A transient gateway 401 no longer kills the daemon on the first hit (ADR-23). The fleet-queue daemon exited on the first 401 by design while every other error type got backoff retries; in ~16 hours it took five 401s (Dec 7 22:09, Dec 8 02:00, 13:44, 14:12, 14:24 UTC) with the gaps collapsing (28 min, then 12 min), and after every one the credential verified live immediately — gateway-side flapping, not expiry. Restarts bought ~10 minutes of polling. The daemon re-authenticates fresh on every poll, so a retry is a meaningful fresh-auth attempt.

[Corrected in 1.7.0: the Dec 8 14:24 timestamp has no matching daemon-log line — the daemon's last 401 exit that day was 14:12:50 and it stayed dead until its 15:02:03 restart, so the 14:24 time was when the death was observed, not a fifth 401.]

### Added

- **401 retry (ADR-23).** A 401 is treated as transient: the daemon retries with a fresh auth attempt on the backoff ladder `auth_retry_backoff_secs` (default `[15, 60, 180]` seconds, slept as `max(poll_secs, step)`), and exits only after `max_consecutive_auth_failures` (default 3) consecutive 401s with no good poll between — a good poll resets the count, and a 401 interleaved with other errors still counts toward the auth budget (only a good poll resets it; non-401 failures keep their own separate `max_failures` budget). The seed retries under the same budget, and thread state is saved before the 3rd-401 exit, as before the 1st-401 exit. Each 401 logs `poll_failed` (warn, with numeric `backoff_secs` so the watchdog still reads a retrying daemon as backing off, not hung) with `status` 401, `www_authenticate` and `body` (redacted, truncated to 500 chars — the daemon redacts token-like values; a `Bearer` challenge stays readable), daemon uptime, seconds since the last good poll, the attempt number, and `phase` (`poll` or `seed`); a persistent 401 still exits 1 with `error.json` kind `auth`, so a truly dead token surfaces. `SourceError` gains optional `www_authenticate` / `body` fields; the example Slack adapters populate them (HTTP 401: header + body; `ok:false` 401: the raw JSON body). Both daemons are mirrored, as in 1.5.0.
- **Tests.** 7 new Python test functions and 6 new TS tests: single 401 then recovery (no exit), 3 in a row (exit, state saved), a good poll resets the count, 401 interleaved with other errors (exits on auth, not on the general give-up), log fields + redaction, auth config validation and defaults, seed 401 retries then succeeds; the thread-fetch and thread-seed 401 tests now expect the 3-attempt exit, and the example Slack adapters gain 2 stubbed-transport tests per language (HTTP 401 carries header + body; `ok:false` 401 carries the JSON body). Full suite: 77 Python tests, 63 TS tests, `tsc --noEmit` clean.
- **Config.** Two new keys (`auth_retry_backoff_secs`, `max_consecutive_auth_failures`) in both daemon templates, both example configs, and the skill's config table; the example Slack adapters' auth-error doc lines now describe retry-then-exit.

### Open questions (for Duet)

- The ladder has three rungs but the exit comes on the 3rd 401, so at defaults the daemon sleeps 15s, 60s, then exits — the 180s rung applies only if the max is raised to 4. Was the 180s meant to be slept before the exit, or three retries (exit on the 4th)?
- Merge order vs #13 (thread-reply sweep, 1.5.0): this branch is stacked on it, so #13 first, then this. If the fleet urgency wants this on main first, it rebases onto main — but then the threads-save-before-401-exit interaction must be re-verified at #13's rebase time.
- Liveness: auth retries stretch the worst-case heartbeat gap to ~poll + 60 + 60 at fleet defaults, right at the 180s "Fresh" threshold — consider bumping `stale_secs` at redeploy.
- Follow-up, not in this release: Duet's earlier `poll_slow` threshold suggestion (raise to 20s).

## 1.5.0 — 2026-12-06

The daemon sweeps thread replies into the queue (ADR-22). A reply inside a task's thread was invisible to the worker until the owner flagged it — Slack channel history never returns thread replies, so the daemon only queued top-level messages.

### Added

- **Thread-reply sweep (ADR-22).** The daemon tracks every parent it sees in `threads.json` and, after the channel loop in each poll, fetches a bounded number of tracked threads (`thread_sweep_per_poll`, default 3 per cycle across all channels, least-recently-checked first) and queues new replies as queue items (same shape as top-level items, `thread_ts` set). The adapter gains one optional method, `fetch_thread(channel, parent_cursor, since)` (every reply newer than `since`, newest-first, parent excluded, paging internally); an adapter without it behaves exactly as before — no sweep, no `threads.json`, no extra calls. On upgrade, when `threads.json` is missing or unreadable, the daemon seeds once per channel with `fetch(ch, None)` so threads open before the upgrade are tracked (they baseline).
- **Sweep rules.** Every fetched item is registered as a parent (a parent with no replies yet can gain its first one at any time, and once it passes the channel cursor the daemon never sees it again). Only history or seeded parents baseline on their first sweep (records the newest reply cursor, queues nothing); the worker reads the thread when it handles the parent, so those replies are already visible to it. A parent from a live fetch starts at `last_reply = parent cursor` and queues every reply on its first sweep — duplicates beat misses in a task queue. Later fetches queue replies where `is_new` passes, oldest-first, through the same locked append; `last_reply` advances only after the append succeeds, and thread state is saved after every successful poll and before every non-zero exit — so a reply is queued at least once, never lost silently. The bot's own replies are filtered. A `thread_broadcast` echo is never a top-level item or a parent: `fetch` drops it from history and `is_new` accepts it, so the sweep delivers it once as a reply of its real parent. A failed thread fetch is skipped with a warning and does not fail the poll; a 404 drops the parent (it was deleted); a 401 re-raises so the daemon exits, after saving thread state. Tracked threads are bounded (`thread_retention_days`, default 7; `max_tracked_threads`, default 100, oldest-quiet first); each prune logs a warn with counts.
- **New config keys** (`thread_sweep_per_poll`, `thread_retention_days`, `max_tracked_threads`) in both daemon templates, both example configs, and the skill's config table; the skill's Source interface table gains the optional `fetch_thread` row; the usage skill's state-files table gains `threads.json`.
- **Tests.** 18 Python test functions (25 cases) and 18 TS tests: reply queued with `thread_ts`, baseline queues nothing, bot replies filtered, parent gaining its first reply late, opt-out adapter behavior, thread 500 skipped, thread 401 exits, config validation (including NaN/Infinity rejected), retention + cap pruning, sweep budget round-robin, parent returned by `fetch_thread` skipped (including on the baseline fetch), corrupt thread state starts empty and never re-queues, failing thread rotates instead of wedging the budget, removed channel dropped at once, poison reply skips the thread not the poll, TS all-channels-failed cycle skips the sweep, TS dry-run skips the sweep. Full suite: 51 Python tests, 38 TS tests, `tsc --noEmit` clean.
- **Example Slack adapters.** New `example_slack_adapter.py` / `example-slack-adapter.ts` against the Slack Web API: history drops `thread_broadcast` echoes, `is_new` accepts them and rejects other subtypes, `fetch_thread` pages with `oldest=since` until the thread is exhausted and returns every newer reply newest-first, parent excluded, keeping only `thread_ts == parent`. Slack auth errors map to `SourceError` 401, a deleted parent or channel to 404. Stubbed-transport tests in both languages (6 per language).
- **Fleet adapter prepared (not deployed).** `~/workspace/fleet-queue-poller/slack_adapter.py` gains `fetch_thread` through the gateway (its read_thread tool, `oldest=since`, paging until a short page), the same broadcast rules, and boundary error mapping (gateway `MCP returned HTTP 401` stderr → 401, tool-result `thread_not_found` → 404). Verified read-only against the live gateway: the thread that carried the original missed brief returns its 4 replies newest-first, parent excluded. The live daemon is untouched; redeploy copies the new daemon + this adapter and restarts it, and applies `thread_retention_days: 30` in the fleet config (the fleet runs quiet long-running tasks — the 7-day default drops replies on them).

### Changed

- **`is_new` / `isNew` now filters by the `since` cursor** in both example adapters and both fake adapters. The sweep relies on it: `fetch_thread` returns every reply newer than `since`, so a reply already queued must not count as new. (The channel loop is unaffected — `fetch` already filters by `since` there.)
- **Review round (Duet, Dec 7).** Two blockers, four fixes, two nice-to-haves. (1) A real `fetch_thread` now exists: the example Slack adapters (both languages) and the prepared fleet adapter (above). (2) Upgrade seed: when `threads.json` is missing or unreadable the daemon seeds once per channel with `fetch(ch, None)` — threads open at upgrade are tracked instead of never seen. (3) Live parents queue replies on their first sweep (`last_reply = parent cursor`); only history or seeded parents baseline. (4) `fetch_thread` takes `since` and pages until the thread is exhausted. (5) Prunes log a warn with counts; the fleet config runs 30-day retention at redeploy (SDK default stays 7). (6) ADR-22 now says at least once, not at most once, and thread state is saved before the 401 and give-up exits. Nice-to-have (a) checked, not done: the gateway does not expose Slack's `latest_reply` on history items (verified live), so the blind round-robin stays. Nice-to-have (b) done: a 404 from `fetch_thread` drops the parent. Delivery is at-least-once throughout — a crash between append and save re-queues, and the worker skips what it already handled (read-thread-first plus one claim per task; it does not dedupe mechanically on (channel_id, id)).
- **Review round (adversarial verifier, Dec 6).** Baseline excludes the parent before taking the newest cursor; a failed thread fetch stamps the check so it rotates to the back instead of wedging the budget; candidates are filtered to configured channels before slicing and prune drops removed channels at once; the TS daemon skips the sweep on an all-channels-failed cycle (a failed cycle saves no thread state, so replies queued there would re-queue); per-thread post-fetch processing is guarded so a poison reply skips the thread, not the poll; baseline counts as activity; `_number` rejects NaN/Infinity; `_iso_to_epoch` converts offsets instead of overwriting them. ADR-22's no-overlap sentence is corrected to the sequential-loop argument plus the cadence caveat.

## 1.4.0 — 2026-11-14

The Shape B orchestrator is corrected to what it was always meant to be — a pure router that delegates thinking to a warm reply worker — plus the reply-loop refinements measured on a live session the same day. Docs, skill, and templates only; no daemon, hook, or watchdog code changed.

### Added

- **ADR-18 lands in the top-level `docs/decisions.md`.** The side-chat-agent pattern (the Shape A worker is a side chat agent; the hook hands off to main) existed only in the skill's copy — the known doc gap is closed. The top-level copy genericizes the instance names per ADR-7; ADR-19/20/21 are identical in both files.
- **ADR-19: the Shape B orchestrator delegates thinking to a warm reply worker.** The side chat agent is a pure router (wait, ack when the worker is busy, route, interrupt — never thinks, never writes the cursor); the worker advances the cursor; all thinking goes to one warm reply worker subagent at a time. A subagent completes when idle, so the worker stays alive on a blocking keep-alive wait and is interrupted per batch (`subagent.send` with interrupt). The orchestrator's active turn is a few tool calls and a few seconds.
- **ADR-20: the reply loop settles, then the worker owns the shape.** Debounce (one interrupt per burst after a ~5s quiet window, against the orchestrator's in-memory dispatched-through position), dynamic reply shape (worker decides direct reply vs ack-then-think per batch), ack-when-busy (orchestrator acks only when the worker's busy marker exists), jump-the-line (the worker decides; a quick ask mid-draft is answered first).
- **ADR-21: state, diagnostics, and side effects around the reply loop.** Context snapshot (worker writes state after each reply, reads it first next time), local-first reads (fastest local copy, remote only when missing or known stale), worker introspection (per-step timing log + one-line summary appended to the timings log), detached side effects (fire-and-forget after the reply is posted), and the long-poll source (daemon uses a server-side wait when the source offers one; wait timeout < call timeout < client bound; loop = call-wait-re-call, no sleep).
- **New templates: `orchestrator-brief.md` and `reply-worker-brief.md`.** The Shape B2 briefs — the side-chat orchestrator (pure router) and the warm reply worker (keep-alive, snapshot-first, local-first lookups, dynamic reply shape, detached side effects, timing log). Added to the skill's pieces table and the Shape B2 workflow.
- **Measured warm-reply latencies.** Reply-posted times from the live session: ~2s for a no-lookup reaction, ~11s for a quick ask, ~36s for a lookup-heavy batch; local-first reads cut a notes-heavy batch from 57.9s to 40.2s.

### Changed

- **Shape B is two variants (B1 router + slice workers, B2 side-chat orchestrator + warm reply worker).** The skill's Shape B description, Shape B workflow, operating rules, and output contract now cover both. The README's side-chat-agent section and its Shape B diagram are corrected: the orchestrator no longer "does all orchestrator work itself" — it routes, and the reply worker thinks.
- **Safety fixes in the B2 design.** Worker-owned cursor (a dead worker's batch is re-sent, not lost); debounce against an in-memory dispatched-through position, with the `{{WAIT_COMMAND}}` contract documented; busy marker (`{{BUSY_PATH}}`) for ack-when-busy; the worker stop file stops the reply worker; keep-alive shorter than the runtime's blocking-call limit with re-entry and an orchestrator respawn rule; lock released only by its holder; atomic snapshot and cursor writes.
- **The live-session instance in the skill is updated.** The Varisia chain is live as a Shape A daemon + hook + side-chat orchestrator (B2) + warm reply worker, with the measured latencies above.

### Deliberately excluded

- **The Narrator / Combat / Scribe slice-worker split** (pattern-changes item 10) is proposed, not decided — it is not in this release.

## 1.3.0 — 2026-11-14

The public skill copies catch up with the live pollers: native Muse skill format, the side-chat-agent worker shape (ADR-18), and the 1.1.0/1.2.1 work that had only lived locally — merged with the upstream flock/rotation discipline preserved, not overwritten.

### Added

- **Native Muse skill format for both poller skills.** `SKILL.md` no longer carries YAML frontmatter (it starts with `# Title` and stays under 250 lines), and each skill gains a `skill.yaml` (`name`, `title`, `description`, `category`, `include_in_prompt`, `availability`). Each skill's `README.md` gains an **Installation** section: copy the skill to `~/workspace/skills/` (the copy the harness loads) and mirror it to `~/workspace/custom-skills/`, keeping the two byte-identical. Prompt-only skills carry no `wisp.yaml`.
- **Side-chat-agent pattern (ADR-18).** The Shape A worker is a side chat agent living in the poller's dedicated side chat, not a fresh subagent spawned per wake. The hook (60s) hands off to main when new work exists — it does not spawn a subagent and does not act itself. Main wakes the side chat agent in the poller's side chat. The agent consumes the queue file itself (poll interval matching the daemon), acts on items under its brief, touches the alive file each iteration, exits after 10 minutes quiet, and reports as its final message in that chat. The worker brief lives in the chat as a message — the chat brief is the source of truth; a file copy of the brief is a superseded fallback. The same shape replaces the warm slice workers in Shape B: the side chat agent takes on the orchestrator role and does all orchestrator work itself (classify, dispatch, act). Proven live on fleet-queue, Discord mentions, and the Varisia table.
- **README architecture section.** The README now leads with diagrams (mermaid) of the system map, both shapes, the queue protocol, the watchdog, the stop-file split, the resolve gate, the state files, and the measured latencies — so the architecture is understandable from the README alone.

### Changed

- **Public skill copies synced to 1.1.0 and 1.2.1.** The 1.1.0 restructure (config-file daemons with source adapters, `lock-holder.sh` and `rotate-queue.sh`, JSON-lines logs) and the 1.2.1 stop-file split (worker stop `<poller>-worker-stop`, daemon stop `<poller>-stop`) are now in the public copies, which had lagged the local ones.
- **Upstream flock/rotation discipline preserved in the merge.** The sync was a two-way merge, not a verbatim copy: the hook reads line count and cursor under a non-blocking shared `flock` on `queue.lock`; every producer appends under `flock -x queue.lock`; `rotate-queue.sh` archives a fully consumed queue and resets the cursor to 0; `cursor > lines` (or a non-numeric cursor) means the queue was rotated and is treated as 0. The local copies gained the same discipline.

### Fixed

- **Public example configs and registry carried real deployment identifiers — replaced with generic placeholders.** The sync initially copied the local skills' real values into the public repo (Slack channel/bot IDs, Discord channel/bot IDs, internal ticket keys in the example configs, the example registry, `SKILL.md` and `references/instances.md`), which the leak check flags. The public copies now use the generic placeholders (`team-queue` / `bot-user-id` / `example-poller` / `example-mentions`); the local copies keep the real values by design (ADR-7). `scripts/check-leaks.sh` is clean on the public copy.
- **Hook tests failed on the synced example registry.** The synced `daemon-registry.example.json` carried the real fleet-queue and Discord entries, but the hook tests read `.daemons[0].pgrep` from the example registry and check it matches the generic `example-poller/daemon.py` pattern. Restored the generic example registry; hook tests pass 261/261.

## 1.2.1 — 2026-11-14

Template- and docs-only changes, like 1.0.2: pollers built from earlier versions need the same edits to benefit. No daemon, hook or watchdog code changed.

### Fixed

- **Worker and daemon stop files are different files (ADR-17).** Before 1.2.1 the skill, the design doc and the operator skill described one shared stop file for the daemon and the workers, so stopping a worker also stopped the daemon: on 2026-11-14 the fleet-queue worker was stopped by creating `~/hooks/state/fleet-queue-stop` and the daemon read the same path, logged `stop`, and exited with it (the watchdog correctly treated it as intentionally stopped until the file was removed, then restarted it). The worker's `{{STOP_FILE}}` is now `<state-dir>/<poller>-worker-stop` (stops workers only); the daemon's stop file (`<state_root>/<stop_file_name>`, the registry's `stop_file`, `<state-dir>/<poller>-stop`) is unchanged. Changed: the worker, router and slice-worker briefs, the watchdog worker brief, both skills, the design doc, the review guide and the instance inventory. Stopping everything means writing both files. Pollers built before 1.2.1 keep the shared path until their worker brief is re-filled with the `-worker-stop` path.

## 1.2.0 — 2026-11-13

One watchdog supervises all daemons, and transparency is a decision at the resolve gate.

### Added

- **Daemon supervision templates** (`daemon-watchdog.sh`, `watchdog-worker-brief.md`, `daemon-registry.example.json`): one hook (60s poll) reads a registry of daemons and wakes a worker only when a daemon is down — process alive (anchored `pgrep`) and heartbeat fresh (`polled_at`). It never restarts an intentionally stopped daemon, and wakes only once per cooldown per daemon; the worker re-checks the stop file and `pgrep` before starting so a restart that already happened is not duplicated. The watchdog replaces the recovery cron (ADR-15).
- **Transparency: the resolve gate.** Both worker briefs gain `{{RESOLVE_MODE}}` (`always` / `on-unexpected`, default) and a "Reporting (resolve)" section: the exit report ends in a verdict line (ACTED / UNEXPECTED / FAILED / ROUTINE). The hook prompt's load-bearing requirements are now six: the worker brief carries a RESOLVE instruction, and the spawner confirms it is there and resolves the verdict line. One persistent side chat per poller relays handoffs visibly (ADR-16).
- **Hook tests for the watchdog.** `tests/hook/run.sh` exercises the watchdog's eight dry-run states and its config-error, clock-skew, backoff and brief-reason edge cases against the stub runtime.

### Fixed (watchdog hardening)

- A flapping daemon (polls once, then dies) can no longer be woken forever: the wake count and cooldown reset only after the daemon has stayed healthy for a full cooldown since its last wake, so `MAX_CONSECUTIVE_WAKES` trips.
- `polled_at` validation is strict: an empty file, `null`/`false`/non-scalar values, epoch milliseconds and far-future timestamps are `unparseable`, not healthy; only a missing key is process-only. A leading-zero digit string no longer aborts the poll. A `.waking` value that is fractional, exponent-form or in the future no longer pins a daemon in cooldown.
- A live daemon backing off during a source outage is no longer killed. The registry gains `log_file`; the watchdog stays silent (and says "backing off") when the log ends in a recent `poll_failed`, and the worker brief tells the worker not to kill in that case.

### Changed

- **Recovery is a watchdog hook, not a cron.** The skill's Start-location rule, design.md's start-location rule and ADR-11 now say watchdog hook; the recovery cron is removed.
- **Requirements:** the watchdog script needs `pgrep(1)` and `jq` (checked at startup; a missing one ends the poll silently with the reason). It parses `polled_at` in `jq`, so GNU `date` is not required and it runs on stock macOS; the worker brief detaches a restart with a portable `python3` wrapper instead of `setsid`.
- The review guide's template-fidelity check now covers the watchdog templates and the resolve section.

## 1.1.0 — 2026-11-13

The daemons become tested modules, the worker lock and queue rotation become scripts, and the repo gains tests, a leak check and CI.

### Breaking (pollers built from 1.0.x)

- **A config file replaces the daemon placeholders.** `daemon.py` and `daemon.ts` no longer contain `{{...}}` placeholders. Timing, channels, backoff, `max_failures`, state names and the adapter are keys in a JSON config passed with `--config` or `POLLER_CONFIG`. Invalid config exits 2.
- **TS timing config is in seconds, not milliseconds.** All times in both configs are seconds.
- **`QUEUE_NAME` is removed from the TS daemon.** The queue is always `queue.jsonl`.
- **`last-seen.json` has one shape.** The Python daemon writes `{"channels": {"<id>": "<cursor>"}, "polled_at": ...}`, like the TS daemon. The old `{"ts", "polled_at"}` still loads. A channel's cursor moves only after that channel's whole batch is appended.
- **`{{SCRIPTS_DIR}}` in the briefs.** Worker, router and slice-worker briefs call `lock-holder.sh` and `rotate-queue.sh` through this new placeholder; copy the scripts next to the briefs.
- **Producers append under `flock -x queue.lock`.** Any custom producer (router, handoffs, other writers) must take the lock around every append, or a rotation can drop its line.
- **Logs are JSON lines on stderr** (`{"ts","level","event",...}`). Anything that matched the old prose log lines must match `event` names.

### Added

- **Source adapter interface** (`fetch`, `is_new`/`isNew`, `cursor_of`/`cursorOf`, `to_queue_item`/`toQueueItem`, `SourceError(msg, status)`; auth is status 401) with example HTTP adapters, example configs and a strict `tsconfig.json` for the TS daemon.
- **`templates/lock-holder.sh`** (`take`, `release`, `status`) replacing the inline lock one-liner in the worker brief.
- **`templates/rotate-queue.sh`**: archives a fully consumed queue under `queue.lock`, resets the cursor to 0, keeps the newest N archives.
- **Hook:** reads the line count and cursor under a non-blocking shared `flock` on `queue.lock` (silent "queue busy" if held) and treats `cursor > lines` or a non-numeric cursor as 0.
- **Tests:** `tests/daemon` (pytest and `bun test`) and `tests/hook/run.sh` (plain bash, stub runtime).
- **`scripts/check-leaks.sh`** and **`.github/workflows/ci.yml`** (shellcheck, ruff, pytest, tsc strict, bun test, hook tests, leak check), plus a `.gitignore`.
- **Requirements:** `flock(1)` is now also needed by the TS daemon (it spawns it for appends) and by rotation; Python 3.10+ or bun.

### Changed

- **Docs single-sourced.** Mechanisms live in `docs/design.md`, the build contract in the SDK `SKILL.md`, operating in the usage `SKILL.md`, requirements and test commands in the `README.md`; other files link instead of restating. New ADR-12 (adapter and config), ADR-13 (lock script, queue lock, rotation) and ADR-14 (JSON logs); ADR-8 and ADR-10 amended.
- The review guide's template-fidelity check now covers the daemons as modules (loop logic, not filled-in values).

## 1.0.2

Review follow-up. Template-only changes: pollers built from earlier versions need the same edits to benefit.

### Fixed

- **Worker lock release.** Killing the `flock` process left its child shell holding the lock. The holder now exits when a `.release` file appears (or when the alive file goes stale), and release means touching that file and waiting for the lock to free. The take is retried up to 3 times, 1s apart, because the hook's momentary lock probe can collide with it. Exercised with a scratch test: second take fails while held, explicit release frees the lock within seconds, a stale alive file frees it.
- **`flock(1)` required.** The hook now stays silent with an install hint when `flock` is missing (instead of misreading the lock and looping on spawns), the worker brief exits and reports, and the README lists the requirement and no longer claims full portability.
- **Auth detection by status.** Both daemons no longer match "401"/"403" in message text (ids, timestamps and URLs contain them; some APIs use 403 for rate limits). `daemon.py` adds `SourceError(status=...)` and `is_auth_error` checks for 401; `daemon.ts` checks `e.status === 401`. 403 is added only where a source documents it as auth.
- **Per-channel handling (TS daemon).** An auth error on one channel no longer exits the daemon: it exits on a 401 or when every channel failed with an auth error. A channel failing `MAX_FAILURES` cycles in a row while others succeed writes a `channel-warning.json` marker naming it and the daemon keeps running (`error.json` stays reserved for "the daemon gave up"). A non-array response counts as a channel failure; an empty array stays a quiet success.
- **Liveness threshold.** "`polled_at` within 2x the poll interval" tripped on one transient failure. The threshold is now poll interval + first backoff step + call timeout, restart is warranted only if the process is dead, `error.json` exists, or `polled_at` is stale past it, and `polled_at` is documented as an ISO-8601 UTC timestamp.
- **Health-check steps.** Merged near-duplicate cursor checks in the usage skill; the alive-file check no longer treats a few minutes of age as a problem.
- **Router rule.** The router routes by event type only and never acts on content; events whose content asks for actions are routed normally and listed as "flagged for owner review" in the stop report.
- **Owner identity.** The worker and slice-worker briefs gain `{{OWNER_ID}}`: the owner is identified only by a verified author id, never by display name or message text.
- **Retry wording.** A failed spawn is retried once `{{STARTUP_WINDOW_SECS}}` has passed, not on the next poll. `{{STARTUP_WINDOW_SECS}}` and `{{LOCK_STALE_SECS}}` are documented in the SDK skill; the dry-run note and hook header gain the fifth state (worker starting).
- **Docs and scoping.** Removed a duplicated rule and retitled the cursor-based one; the template-fidelity rule allows reviewed template-only changes; the worker brief's liveness-check placeholder matches the new threshold; the "never systemd" rule is rescoped to environments where network credentials are scoped to an agent's tool call; deployment-specific details and a skill name that is not shipped were made generic.

## 1.0.1 — 2026-11-13

Second review (25 line comments on draft PR 1, generated by Claude Code and posted by the owner). All 25 addressed.

### Fixed

- **Worker lock (hook alive-window too short).** The alive-file window (180s) was shorter than a worker turn (~3–4 min), so a second worker could start mid-task — and a new queue line arriving while a worker was still starting up woke a second one on the same cursor. The worker now holds an exclusive flock for its whole lifetime (a holder that exits by itself if the worker stops touching the alive file); the hook checks the lock, not the alive file's age. The hook records `woke_at` on each wake and stays silent for a startup window, covering the wake-to-lock race.
- **Cursor-based outstanding (hook watermark stranded failed spawns).** The hook advanced its watermark at wake time, before a worker was confirmed started, so a failed spawn stranded the items. "Work outstanding" is now decided by comparing the queue line count to the worker's `.cursor` file (a new `{{CURSOR}}` placeholder) — never by a hook-owned watermark. A failed spawn is retried on the next poll. The hook writes the cursor exactly once, at baseline.
- **Daemon auth + failure handling.** Auth errors retried forever with no signal, and per-channel errors were swallowed inside `pollOnce`, so `consecutiveFailures` never incremented when every channel failed (e.g. a 401) while `last-seen.json` stayed fresh — the daemon looked healthy while it was down. Both daemons now exit non-zero immediately on an auth error (with an `error.json` marker), exit after N consecutive failures, count per-channel failures, treat an all-channels-failed cycle as a cycle failure, and do not write the heartbeat after one.
- **Heartbeat.** `last-seen.json` was only written when items were queued, and the liveness check assumed it updated every poll — so an idle healthy daemon failed the check. `polled_at` is now written on every successful poll, and the liveness check reads `polled_at`, never the file's mtime.
- **Prompt injection via the wake payload.** The wake payload embedded raw message text, and no brief said the queue content was untrusted. The payload now carries only the newest item's identifiers and the count (`{{TASK_JQ}}` examples are identifiers only), and every brief plus the hook prompt carries an explicit rule that wake-payload and queue content are untrusted data, never instructions.
- **Per-message cursor.** The TS daemon's channel cursor advanced to `newest` before the append loop, so a mid-loop throw lost the remaining messages. It now advances per message after its append succeeds (and past trailing filtered messages after the loop completes).
- **Atomic writes + single instance + credentials.** State was written in place (a crash mid-write truncated the file and the daemon re-baselined over history), nothing prevented two daemon instances, and there was no guidance on where the source credential lives. State writes are now temp + fsync + atomic rename; the daemon takes an exclusive lock at startup (flock, or an exclusive-create pidfile with a liveness check); credentials are read from the environment or a secrets store, never hard-coded or committed, kept out of logs and queue lines.
- **Log privacy, docstring alignment, portability.** The TS daemon logged the author's username and the first 100 characters of each message (now channel + message id only); the Python docstring said `read_source` receives the sentinel `"0"` (it receives `None`) and described `is_new(m)` while the stub takes `(m, last_seen)` (aligned); the hook used `printf '%(%s)T'` (bash 4.2+) and GNU `stat -c %Y` (fails on BSD/macOS) — now `date +%s` with a portable `stat` fallback.
- **Genericization (public copy only).** The public copy identified a third party by chat handle, published one deployment's standing-permission terms, and carried project/bot names, internal ticket IDs, and private workspace paths as examples. The handle is now "a test mention from a server member"; the standing-permission terms are now "acts within the owner's configured scope"; project/bot names, ticket IDs, and private paths are generic placeholders. The review guide's opening line now addresses "anyone reviewing this SDK before adopting it". The local copies keep the real values.
- **Frontmatter.** Both skills now carry YAML frontmatter (`name` + a one-paragraph `description`).
- **README Requirements section.** Shape A depends on a specific hook runtime (`$HATCH_HOOK_RUNTIME` with `hook_state_get`/`hook_state_set`/`silent`/`wake`, `hooks.add`/`dry_run`/`run`), plus bash, `jq`, and bun for the TS daemon. The README now names that runtime and says what a user on another runtime must supply.
- **Daemons start from agent context, not systemd.** Proven Nov 13: the egress proxy credential rotates per tool call, so a systemd service can never hold a current credential. The skill and both daemon templates now document this constraint instead of prescribing systemd for network daemons.

### Verified

- Filled `daemon.py` and `daemon.ts` compile/build and their empty-first-poll, baseline, queueing, heartbeat, auth-exit, and single-instance paths were exercised live.
- Filled `hook-watch.sh` passes `bash -n`; all four states exercised against a stubbed hook runtime (no-file, file-appears → WAKE with an identifiers-only payload, worker-starting, worker-alive, baseline, re-wake after a stale `woke_at`).
- The worker lock holder was exercised (held while the alive file is fresh, second take fails at once, self-releases on staleness).
- The public copy was verified free of deployment-specific references (grep clean). See `docs/verification.md` for the full second-review record.

### Known gaps (updated)

- Shape B is proven by one instance. A second orchestrator-style build is what would confirm the generalization.
- The Discord cold start is unmeasured (owner's two test mentions pending).
- The production watchers' fixes (B1 + N3, and the 1.0.1 template fixes) apply on their next restart — the 1.0.1 fixes are template-only until the production files are updated.
- The team-queue brief's liveness check is unexercised until the next worker spawn.

## 1.0.0 — 2026-11-13

The first public release. Extracted from three live implementations (a live game session, chat mentions, a team chat queue).

### Added

- **The SDK skill** (`local-subagent-poller/`): two shapes on one core — Shape A two-tier poller and Shape B orchestrator — with the pieces, the workflow, the operating rules, the measured latencies, and the output contract.
- **Seven templates**: `daemon.py`, `daemon.ts`, `hook-watch.sh`, `hook-prompt.md`, `worker-brief.md`, `router-brief.md`, `slice-worker-brief.md`.
- **The operator's skill** (`local-subagent-poller-usage/`): start, health-check, stop/resume, troubleshoot a built poller.
- **Documentation for review** (`docs/`): `design.md` (why each rule exists), `verification.md` (adversarial review + fixes + live tests), `review-guide.md` (what to check, known gaps, open questions), `decisions.md` (ADRs).
- **Instances inventory** (`local-subagent-poller/references/instances.md`): the three live implementations and the rate-limit numbers per source.

### Fixed (adversarial review, same day)

- **B1 — Empty-first-poll baseline bug.** The daemon template (and a production team-queue watcher) marked itself baselined even when the first poll returned zero messages, which would have queued the whole recent history as new work. Now it stays unbaselined until its first poll actually sees messages.
- **B2 — Untestable dry-run state.** The skill prescribed dry-running the "file appears → WAKE" hook state, which is unreachable by dry-run alone on a fresh hook. The skill now documents the state-seeding maneuver and the live-run alternative.
- **B3 — Missing hook-prompt template.** Added `templates/hook-prompt.md`, templating the wake-time spawner instruction verbatim from production (including spawn verification).
- **M1–M8 + N1–N8.** Matched-poll reframed as "fastest producer"; stale-item lesson added; `is_new` made a TODO stub; `queue_item` defaults to the fuller shape; Discord daemon template added; canary ordering guarded; daemon-health liveness check made required; daemon start commands added; hook template fully parameterized; timeout rule corrected; backoff off-by-one fixed (template + production team-queue watcher); wake-latency bound corrected; overclaim softened; placeholder ergonomics fixed; stop-file + hook interaction documented; Discord backoff reachability documented; dead imports removed.

### Measured

- Shape A cold start (team chat queue, clean run): post → reply 4m 35s; wake → reply 3m 42s.
- Shape A warm reply (Discord): ~23s end-to-end.
- Shape B (live game session 2): 6 tasks routed, no errors.
- Scratch live test of the templates: canary → hook wake (live) → worker consumed → cursor advanced → no double-wake.

### Known gaps

- Shape B is proven by one instance (a live game session). A second orchestrator-style build is what would confirm the generalization.
- The Discord cold start is unmeasured (owner's two test mentions pending).
- The production team-queue watcher's B1 + N3 fixes apply on its next restart.
- The team-queue brief's liveness check is unexercised until the next worker spawn.
