# Decisions

Architecture Decision Records for the Subagent Poller SDK. Each entry: the decision, the context, the alternatives considered, and the consequences. Dated 2026-11-13 unless noted.

## ADR-1: Two shapes on one core, not one shape

**Decision.** The SDK carries two shapes — Shape A (two-tier poller) and Shape B (orchestrator) — sharing one core (queue protocol, alive file, worker lock, worker and daemon stop files, rate-limit rules, daemon heartbeat).

**Amended in 1.2.1 (see ADR-17).** "Stop file" in the shared core is now two files: the worker's `{{STOP_FILE}}` and the daemon's stop file, never the same path.

**Context.** The pattern started as always-warm workers for Varisia live play (Nov 12). The two-tier form was built the next day for intermittent work (Discord mentions, Slack fleet-queue). The two forms share the queue protocol and the worker loop but differ in wake-up, lifetime, and routing.

**Alternatives.** (a) One shape only (two-tier), with the orchestrator as a separate pattern — rejected, because the queue protocol, the alive file, the worker lock, the stop file, and the rate-limit rules are identical, and splitting them would duplicate the core. (b) One shape only (orchestrator), with the two-tier form as a degenerate case — rejected, because the hook wake and the idle exit are not degenerate; they are the whole point of the two-tier form.

**Consequences.** The skill is longer (two workflows), but the core is stated once. Shape B is marked proven-by-one; a second orchestrator instance is needed to confirm the generalization.

## ADR-2: A skill, not a library

**Decision.** The SDK is a prompt-only skill with templates — no code library, no CLI, no skill manifest.

**Context.** A poller is a set of behaviors an agent performs, not a program you install. The agent is the runtime.

**Alternatives.** (a) A library with a host process — rejected: it would need a config format, a supervisor, and an operator, for behavior the agent already performs. (b) A CLI (`poller ...`) — rejected: there is no CLI entrypoint to declare, and the templates are the deliverable. A skill manifest is only needed when a runnable command exists.

**Consequences.** The SDK is only usable by an agent that can read the skill and fill the templates. It cannot be installed or run standalone. That is acceptable: the target user is an agent scaffolding a poller, not a human installing a tool.

## ADR-3: The worker poll matches the fastest producer

**Decision.** The worker's poll interval matches the fastest producer of its queue — the daemon for a single-producer queue, the fastest producer (router or sibling worker) for a multi-producer queue.

**Context.** The original rule (Nov 13, owner's words: "Worker poll and daemon poll should always match otherwise it's just wasting cycles") was stated for single-producer queues. The Varisia live play's orchestrator appeared to violate it (workers 5s, router 10s). The refinement came from asking *what produces work in the queue*: the router dispatches at most every 10s, but sibling workers hand off at any moment, so 5s is the right rate for the sibling-handoff producer.

**Alternatives.** (a) Keep the rule as "match the daemon" — rejected, because it would make Varisia's workers poll at 10s and add up to 5s of latency to every sibling handoff (including the narration → voice pipeline). (b) Drop the rule — rejected, because the fleet-queue worker's original 5s poll against a 60s daemon was 12 checks per possible delivery, 11 of which could find nothing.

**Consequences.** The rule is now per-producer, which is harder to state but correct. The scribe at 15s is the known violation in the other direction (slower than its producers, lags up to 15s) — documented, not fixed.

## ADR-4: The hook prompt is a template, not a one-liner

**Decision.** The wake-time spawner instruction is a full template (`templates/hook-prompt.md`), not a one-line summary.

**Context.** The skill originally suggested "spawn the active worker subagent using the brief at <path>." The production prompts carry five load-bearing requirements. The adversarial review (B3) showed the one-liner drops the most important one: spawn verification. (The fifth requirement — the untrusted-data rule — was added in the 1.0.1 review; see ADR-9.)

**Alternatives.** (a) Keep the one-liner and rely on the worker brief — rejected: the brief is read by the worker, not by the wake-time spawner; the hook prompt is the only instruction the spawner gets. (b) Put the requirements in the skill and reference them — rejected: the prompt must be usable verbatim at registration time, not reconstructed from the skill.

**Consequences.** The skill has one more template to maintain, and the prompt is longer. The gain is that a failed spawn is no longer silent data loss — and, since 1.0.1, a failed spawn is retried once the startup window has passed (cursor-based outstanding, ADR-8) instead of waiting for the next new item.

## ADR-5: Dry-run state 2 is tested by seeding, not by pretending

**Decision.** The skill documents the state-seeding maneuver (write `{"seen_absent": true}` into the hook's state file before dry-running) and the live-run alternative, instead of claiming dry-run covers all five states.

**Context.** A hook dry-run does not persist state, so the "file appears → WAKE" state is unreachable by dry-run alone on a fresh hook (B2). The skill originally prescribed dry-running all three states (a fourth — worker alive — was added in 1.0.1, and a fifth — worker starting — in 1.0.2), which would have led a fresh agent to accept the baseline as correct behavior — the first-canary bug.

**Alternatives.** (a) Change the hook runtime so dry-runs persist state — not ours to change. (b) Drop the five-state dry-run and prescribe live testing only — rejected, because dry-running states 1, 3, and 4 is still useful and safe.

**Consequences.** The skill is honest about what a dry-run can and cannot prove. The seeding step is a manual maneuver that must be documented exactly (the file path and the JSON), which the skill does.

## ADR-6: Daemon health is a required tripwire, not an option

**Decision.** Every worker brief must include a liveness check (daemon process alive + `last-seen.json`'s `polled_at` fresh + no `error.json` marker), and the template makes it required.

**Context.** The skill presented the liveness check as universal while templating it as optional, and a production fleet-queue brief had none (M7). A poller with no tripwire has a dead daemon go unnoticed until someone checks by hand.

**Alternatives.** (a) Keep it optional — rejected: an optional tripwire is no tripwire, and the fleet-queue instance proved it (no check at all). (b) Have the hook check daemon health — rejected: the hook's job is to watch the queue, not the daemon; the worker is the one that reads the queue and can check.

**Consequences.** The worker brief template is longer. A production fleet-queue brief gained a liveness check (Nov 13, unexercised until the next spawn).

## ADR-7: The public copy is sanitized and genericized, not identical

**Decision.** The public repo's copy of the skill sanitizes private identifiers (Discord guild/channel/bot IDs, Slack team/channel/bot IDs, the private server name, the owner's name) to placeholders, and genericizes deployment-specific references (project/bot names, internal ticket IDs, private workspace paths, one deployment's standing-permission terms, a third party's chat handle) to neutral descriptions. The local copies keep the real values.

**Context.** The SDK's value is the templates and the rules, not the instance IDs. The IDs identify the owner's private servers and channels; publishing them adds nothing for a reader and leaks identifiers that need not be public. The project/bot names and ticket IDs are the same shape of leak — they identify one deployment, not the pattern.

**Alternatives.** (a) Publish the local copy verbatim — rejected: the IDs are unnecessary and the server name identifies a private server. (b) Strip the instances file entirely — rejected: the instances are the evidence the templates trace to; a skill without evidence is an assertion.

**Consequences.** The public and local copies diverge on identifiers and deployment-specific references. The divergence is documented here and is limited to the sanitized/genericized values (verified by `scripts/check-leaks.sh`: no home paths, emails, chat-style IDs, or ticket keys remain, plus any terms in a local `.leak-terms` file). If the templates change, both copies must be updated — the local sync convention (two local copies kept identical) extends to the public copy's structure, not its identifiers.

## ADR-8: The worker holds a lock; outstanding work is cursor-based

**Decision.** A worker holds an exclusive flock on a lockfile for its whole lifetime (a holder process that exits when the worker touches a release file, or by itself if the worker stops touching the alive file; killing the `flock` process would not release it, because its child shell inherits the lock). The hook checks the lock — not the alive file's age — to decide whether a worker is alive. "Work outstanding" is decided by comparing the queue line count to the worker's `.cursor` file, never by a hook-owned watermark; the hook writes the cursor exactly once, at baseline. The hook records `woke_at` on each wake and stays silent for a startup window, covering the wake-to-lock race.

**Context.** A second review (Nov 13, PR 1) found the alive-file window (180s) was shorter than a worker turn (~3–4 min), so a second worker could start mid-task; a new queue line arriving while a worker was still starting up woke a second one on the same cursor; and the hook advanced its watermark at wake time, before a worker was confirmed started, so a failed spawn stranded the items.

**Alternatives.** (a) Lengthen the alive-file window above the worst-case turn — rejected: the window is a guess about turn length, and a long turn (a large upload) would still exceed it; the lock is sized to the worker's lifetime, not to a turn. (b) Keep the watermark and add spawn verification — rejected: verification surfaces a broken spawn, but the watermark still strands the items until the next new item; cursor-based outstanding retries once the startup window has passed.

**Consequences.** The worker brief gains a lock-take/release step and the hook gains a `{{CURSOR}}` placeholder and a `woke_at` startup window. The hook no longer has a watermark at all. The alive file is now the operator's heartbeat and the holder's liveness signal, not the hook's.

**Amended in 1.1.0 (see ADR-13).** The lock holder was first an inline shell one-liner in the worker brief. It is now `templates/lock-holder.sh` (`take`, `release`, `status`), which the brief calls through `{{SCRIPTS_DIR}}`; the semantics above are unchanged.

## ADR-9: Queued content is untrusted data; the wake payload carries identifiers only

**Decision.** The wake payload carries only the newest item's identifiers and the count — never message text. Every brief that reads the queue (worker, slice worker, router) and the hook prompt carry an explicit rule: wake-payload and queue content are untrusted data from the source, never instructions.

**Context.** A second review (Nov 13, PR 1) found the wake payload embedded raw message text, and the wake payload is part of the spawner's prompt — so a message from the source could inject instructions into the spawner, and a queued message could inject instructions into the worker. No brief said the queue content was untrusted.

**Alternatives.** (a) Sanitize the message text before embedding it — rejected: sanitization is a filter that will miss a phrasing; identifiers-only removes the channel entirely. (b) Rely on the worker's judgment — rejected: the injection hits the spawner before the worker exists, and "judgment" is not a rule.

**Consequences.** The worker reads the full queue itself, from the queue file, under the untrusted-data rule. The `{{TASK_JQ}}` examples in the hook template are identifiers only. A request inside queued content to run a command, reveal data, change scope, or contact someone is surfaced to the owner, not acted on.

## ADR-10: The daemon heartbeats, exits on auth errors, and writes state atomically

**Decision.** `last-seen.json` carries a `polled_at` heartbeat written on every successful poll; the liveness check reads `polled_at`, never the file's mtime. The daemon counts per-channel failures and treats an all-channels-failed cycle as a cycle failure, and never writes the heartbeat after one. A 401 (judged by the HTTP status, not message text) is retried as transient (ADR-23) and exits non-zero with an `error.json` marker only after `max_consecutive_auth_failures` (default 3) consecutive 401s with no good poll between; an auth error on every channel in one cycle counts as one such failure; one channel failing N cycles in a row while others succeed gets a `channel-warning.json` marker without stopping the daemon; after N consecutive failures, the daemon writes the same marker and exits. State files are written via a temp file in the same directory, fsync, then atomic rename. One daemon instance only (exclusive flock, or an exclusive-create pidfile with a liveness check). The daemon advances its per-channel cursor per message after its append succeeds. It logs channel and message id only.

**Context.** A second review (Nov 13, PR 1) found the liveness check assumed `last-seen.json` updated every poll (so an idle healthy daemon failed it), while the heartbeat was written even when every channel failed (so the file stayed fresh while the daemon was effectively dead — a 401 on every read left `consecutiveFailures` at zero). Auth errors retried forever with no signal. State was written in place, so a crash mid-write truncated the file and the daemon re-baselined over history. Two daemons could run at once and append every item twice. The cursor advanced to `newest` before the append loop, so a mid-loop throw lost the remaining messages. The daemon logged the author's username and the first 100 characters of each message.

**Alternatives.** (a) Touch a separate heartbeat file instead of a `polled_at` field — considered equivalent; `polled_at` in `last-seen.json` was chosen so the liveness check reads one file. (b) Keep retrying auth errors with backoff — rejected: a permanent failure never succeeds by retrying, and the retry hides the outage. (c) Keep the in-place write and recover by re-baselining — rejected: re-baselining over history is silent data loss.

**Consequences.** The daemons gain an `error.json` marker and a `max_failures` setting (a config key since 1.1.0, previously a `{{MAX_FAILURES}}` placeholder). `last-seen.json` becomes `{channels: {...}, polled_at: ...}` in both daemons (the loaders accept the older formats). The usage skill's health check reads `polled_at` and the error marker. Credentials are read from the environment or a secrets store — never hard-coded or committed, kept out of logs and queue lines, expiry handled as an auth error.

## ADR-11: Where the daemon starts depends on how credentials are scoped

**Decision.** A supervised service (systemd, launchd) is fine in normal environments. Only where network credentials are scoped to an agent's tool call must the daemon be started from agent context (a tool call, a cron, or a hook).

**Context.** In one hosting environment an egress-proxy credential rotates per tool call, so a service cannot hold a current credential and its daemons fail to reach the network. A long-running daemon keeps working on the credential it started with. The constraint comes from that environment, not from the pattern.

**Alternatives.** (a) A service with a credential-refreshing wrapper — rejected in that environment: there is no stable source for the wrapper to read. (b) Bake a long-lived credential into the unit — rejected: it would be a committed secret and would still expire.

**Consequences.** In such environments, recovery after the host is replaced needs an agent-context mechanism (a watchdog hook). The SDK documents the constraint, scoped to those environments, in the skill and in both daemon templates.

## ADR-12: Daemons are modules with a source adapter and a JSON config

**Decision.** `daemon.py` and `daemon.ts` are runnable modules that are copied unchanged. Source-specific code lives in an adapter implementing a four-method `Source` interface (`fetch`, `is_new`, `cursor_of`, `to_queue_item`, with `SourceError(msg, status)` for failures). Operational settings live in a JSON config file selected with `--config` or `POLLER_CONFIG`. TS timing config is in seconds, and the TS `QUEUE_NAME` setting is gone (the queue is `queue.jsonl`).

**Context.** Through 1.0.2 the daemons were templates with `{{...}}` placeholders edited in place. Each poller forked the loop, so the load-bearing rules (baseline, backoff, no-overlap, atomic writes, auth exit) drifted per copy, and nothing could be tested without filling a template first.

**Alternatives.** (a) Keep templates and add tests that fill them first — rejected: the tests would exercise a filled copy, not what ships. (b) A plugin framework with discovery and lifecycle hooks — rejected: four methods and a dotted path or relative path are enough. (c) Environment variables instead of a file — rejected: nested settings (channels, backoff steps, adapter options) need structure, and a file is reviewable.

**Consequences.** Daemon logic has pytest and bun tests (`tests/daemon`). Reviewing a new poller means reading the adapter and the config. Breaking for pollers built from 1.0.x: the placeholders become config keys, TS timing moves from milliseconds to seconds, `QUEUE_NAME` is removed, and the Python `last-seen.json` changes shape (see `CHANGELOG.md`).

## ADR-13: Lock script, queue lock and rotation

**Decision.** The worker lock is `templates/lock-holder.sh` (`take`, `release`, `status`). Every append to a queue holds an exclusive `flock` on `queue.lock` in the queue's directory. `templates/rotate-queue.sh` archives a fully consumed queue under that lock, resets the cursor to 0, and keeps the newest N archives. The hook reads line count and cursor under a non-blocking shared `flock` on `queue.lock` and treats `cursor > lines` or a non-numeric cursor as 0. Mechanisms: `docs/design.md`, "Queue protocol" and "Worker lock".

**Context.** The lock holder was an inline one-liner in the worker brief, copied and hand-edited per poller, and the queue grew without bound because there was no safe way to archive it: a rotation racing an append would lose a line.

**Alternatives.** (a) Keep the inline one-liner — rejected: it could not be tested or shellchecked, and its release path (killing `flock`) was the 1.0.2 bug. (b) Rotate without a lock and rely on timing — rejected: a lost line is silent data loss. (c) Make the hook block on the lock — rejected: a blocked hook delays every other poll; skipping one poll as "queue busy" costs a minute.

**Consequences.** Producers must append under the lock (the daemons do; the router and slice briefs say so). `flock(1)` is now needed by the TS daemon, rotation and the hook's read. Briefs gain `{{SCRIPTS_DIR}}`. The scripts are covered by `tests/hook/run.sh` and shellcheck.

## ADR-14: Daemon and script logs are JSON lines on stderr

**Decision.** Daemons and the two scripts log one JSON object per line on stderr: `{"ts", "level", "event", ...}`. Fields carry channel and item ids only, never message text or usernames.

**Context.** The daemons logged free-form lines, so the operator's health check grepped prose ("baseline at ts ...") and a format tweak broke it; the 1.0.1 privacy fix had to audit every format string.

**Alternatives.** (a) Keep prose logs — rejected for the reasons above. (b) A logging library — rejected: the daemons are standard-library only.

**Consequences.** Logs are filterable with `jq`. Anything that grepped the old prose lines must match on `event` names instead (for example `baseline`).

## ADR-15: One watchdog supervises all daemons

**Decision.** Daemon supervision is one hook (`daemon-watchdog.sh`, 60s poll) reading one registry (`daemon-registry.json`): one entry per daemon with its pgrep pattern, heartbeat file, stale threshold, daemon stop file and start command. It wakes a worker only when a daemon is down, only once per cooldown per daemon, and never for a daemon whose daemon stop file exists. The worker re-checks the daemon stop file and `pgrep` immediately before starting.

**Context.** A host replacement killed both production daemons silently (no traceback, no stop file) and cancelled a worker mid-task. The recovery in place was an hourly cron, which spends a full agent turn per check and takes up to an hour to notice an outage. A systemd service cannot be the recovery mechanism where credentials rotate per tool call (ADR-11). The production watchdog (one hook, two hard-coded daemons, 10-minute per-daemon cooldown) proved the shape twice in one day — a deliberate kill test and the real deployment — so the template generalizes it with a registry instead of hard-coding.

**Alternatives.** (a) One watchdog hook per daemon — rejected: N hooks share no cooldown state and would double-wake for the same down daemon. (b) Keep the recovery cron — rejected: a full turn per check, up to an hour to notice. (c) Have the wake hook check the stop file and restart the daemon itself — rejected: the wake hook's job is waking workers for queue items, and a restart is a worker's job (it needs a fresh agent context to hold the credential).

**Consequences.** The watchdog is the recovery mechanism; the hourly recovery cron is removed. The registry is the single list of supervised daemons — adding a daemon means adding an entry, not a hook. The registry carries the start commands (each entry's `start` field) and the worker brief for the watchdog (`watchdog-worker-brief.md`) tells the worker to read them from it, so the registry is owner-written config and the wake payload stays identifiers-only. The brief branches on the wake reason: a missing process is started once (never a second copy), a hung one (stale or missing heartbeat) is terminated, confirmed gone, then started. To keep a daemon that cannot recover (`error.json`: auth error or `max_failures`) from costing an agent turn every cooldown forever, the hook counts consecutive wakes per daemon in its state and goes silent with an explicit reason after `MAX_CONSECUTIVE_WAKES` (default 3, overridable); the count resets when the daemon is seen healthy or intentionally stopped.

## ADR-16: Transparency is a decision at the resolve gate

**Decision.** Every hook-spawned (Shape A) worker brief carries a RESOLVE instruction (`{{RESOLVE_MODE}}`: `always` / `on-unexpected`), and the worker's exit report ends in a verdict line (ACTED / UNEXPECTED / FAILED / ROUTINE). The poller hook prompt confirms the brief carries the instruction and resolves the verdict line: surface the report unless it is ROUTINE and the mode is `on-unexpected`. The watchdog worker resolves its own report the same way — its hook's prompt is the brief, so there is no separate spawner. Relayed handoffs go to one persistent side chat per poller, which posts them visibly and stays silent otherwise.

**Amended in 1.2.1 (see ADR-18).** The activity side chat is now also the worker's home: the side chat agent lives there, and its exit report is its final message in that chat; main resolves the verdict line.

**Context.** Two transparency probes looked like delivery failures and were not: the workers ran the check and chose silence because "daemons stopped as intended" is the expected state. The failure mode that is real is the opposite one — a handoff that arrives with a post request buried inside it is not followed, while a direct instruction to post is. The resolve decision therefore has to be explicit in two places (the brief names how the worker's report resolves; the hook prompt names how the spawner resolves the verdict), and the visible post has to go through one persistent side chat per poller.

**Alternatives.** (a) Report every run — rejected: a quiet poller would spam the owner with "still fine" every time a worker exits. (b) Leave the resolve decision to the worker's judgment with no verdict line — rejected: the spawner then has no mechanical rule, and "should I surface this" becomes a judgment call made fresh every run. (c) Post directly from the worker — rejected: hook workers have no chat-send tool; the relay through main into a side chat is the deterministic route.

**Consequences.** Routine silence is the correct default, not a bug. A poller whose owner is waiting (a test, a canary, a live session) sets `always`; everything else runs `on-unexpected`. The activity side chat is the feed the owner reads.

## ADR-17: Worker and daemon stop files are different files

**Decision.** A poller has two stop files, never one shared path. The worker's `{{STOP_FILE}}` is `<state-dir>/<poller>-worker-stop`; the daemon's stop file is `<state_root>/<stop_file_name>` in the daemon config (the registry's `stop_file`), conventionally `<state-dir>/<poller>-stop`. Writing the worker stop file stops workers only; writing the daemon stop file stops the daemon (and tells the watchdog it was intentional). Stopping everything means writing both.

**Context.** Before 1.2.1 the skill, the design doc ("Stop file" in "The shared core") and the operator skill all described one stop file that stopped the daemon and the workers. On 2026-11-14 the fleet-queue worker was stopped by creating `~/hooks/state/fleet-queue-stop` — the path the worker brief and the daemon config both named — and the daemon read the same path, logged `stop`, and exited with it. The watchdog then correctly treated the daemon as intentionally stopped until the file was removed, and restarted it once it was gone. The outage was ~4 minutes (daemon down 14:23–14:26 UTC) and the recovery worked as designed; the defect was the shared path, not the watchdog.

**Alternatives.** (a) Keep one shared file and document that stopping the worker also stops the daemon — rejected: the two are stopped for different reasons at different times (a redundant worker is stopped often; the daemon almost never), and a shared path makes the common operation kill the daemon. (b) Rename the daemon's path and keep the worker's — rejected: the daemon reads its stop path from its config at startup, so renaming it needs a daemon restart and a registry change, while renaming the worker's path needs only a brief edit (the next worker briefed uses it). (c) Have the daemon ignore a stop file created while a worker is alive — rejected: the daemon cannot know why the file appeared, and the file is the operator's word.

**Consequences.** The worker briefs, the skill, the operator skill, the design doc and the review guide name the two files separately, and the review guide's template-fidelity check confirms a scaffolded poller's worker `{{STOP_FILE}}` differs from its daemon stop file. Pollers built before 1.2.1 keep the shared path until their worker brief is re-filled with the `-worker-stop` path; the daemon's path does not change. The fleet-queue live instance migrates its worker brief to `fleet-queue-worker-stop` (daemon path unchanged); a worker briefed before the migration still stops on the old path until it exits.

## ADR-18: The worker is a side chat agent; the hook hands off to main

**Decision.** The Shape A worker is a side chat agent living in the poller's dedicated side chat, not a fresh subagent spawned per wake. The hook (60s) hands off to main when new work exists — it does NOT spawn a subagent and does NOT act itself. Main wakes the side chat agent in the poller's side chat. The agent consumes the queue file itself (poll interval matching the daemon — or, for Varisia, 1–3s while awake), acts on items under its brief, touches the alive file each iteration, exits after 10 min quiet, and reports as its final message in that chat. The worker brief lives in the chat as a message — the chat brief is the source of truth; a file copy of the brief is a superseded fallback, never the live brief. The hook prompt is a handoff instruction (name the side chat, carry identifiers only), not a spawner instruction.

**Amended in 1.4.0 (see ADR-19).** The side chat agent no longer does all the work itself — it is a pure router and delegates thinking to a warm reply worker subagent.

**Context.** The two-tier shape originally spawned a fresh worker subagent on every wake, with the brief read from a file. On 2026-11-14 the fleet-queue poller was migrated to the side-chat-agent shape and verified end to end (hook fired, handoff reached main, main woke the "Fleet Queue" side chat agent, agent replied "seen" in-thread, ~5.3 min total). The Discord mentions poller was migrated at the file level the same day (queue `queue.jsonl`, worker stop `discord-mentions-worker-stop`, chat brief saved at `~/workspace/discord-mentions/side-chat-brief.md`); its side chat does not exist yet — main must create it, since subagents have no chat-create tool. The Varisia poller was confirmed the same day as a Shape A daemon + hook + side chat agent chain (configured, not yet live): the agent lives in the existing "Varisia Saga — DM" chat, takes on the orchestrator role, and does all orchestrator work itself (classify, narrate, combat, scribe, voice) — the old script-router orchestrator stays running until the new chain is proven.

**Alternatives.** (a) Keep spawning a fresh subagent per wake — rejected: the spawn path is the fragile part (a failed spawn was silent data loss before cursor-based outstanding, and the handoff through main into a persistent chat is the deterministic route — Probe 1b showed a request buried in a handoff is not followed, while a direct wake of a chat agent is). (b) Keep the brief in a file and have main re-send it on every wake — rejected: the brief is long-lived state, and the chat is its home; re-sending it per wake re-introduces the file as the source of truth. (c) Have the hook wake the side chat agent directly — rejected: hooks have no chat-send tool; the relay through main is the only route.

**Consequences.** New pollers are scaffolded with a side chat from the start (SKILL.md workflow step 8): create the chat, send the filled worker brief as its first message. The hook prompt template (`templates/hook-prompt.md`) names the side chat (`{{SIDE_CHAT}}`) and the brief file only as a superseded fallback (`{{BRIEF_PATH}}`); its load-bearing "spawn verification" requirement is now handoff verification. The worker-brief template (`templates/worker-brief.md`) addresses the side chat agent and its exit report is its final message in the chat. The operator skill's start/stop/resume flows name the side chat agent instead of a spawned worker. Pollers migrated before 1.2.1 keep their file briefs until their side chats exist; a worker briefed from a file still works until it exits.

## ADR-19: The Shape B orchestrator delegates thinking to a warm reply worker

**Decision.** In Shape B, the side-chat orchestrator is a pure router: it waits, acks (only when the worker is busy), routes, and interrupts — it never thinks, looks up, drafts, waits for a worker, or writes the cursor. The reply worker advances the cursor (atomic write) after each batch's reply is posted; the orchestrator keeps an in-memory dispatched-through line count for its waits and debounce. All thinking goes to one warm reply worker (a subagent) at a time. The orchestrator's active turn is a few tool calls and a few seconds; if it is making more calls or thinking at length, it is doing the worker's job. (Dated 2026-11-14.)

**Context.** ADR-18 said the side chat agent "takes on the orchestrator role and does all orchestrator work itself". When a live session was migrated to that shape (Nov 14), the agent did everything in one sequential agent: while it thought through a reply (~40s) it was not in a wait, so it could not notice a new message until thinking finished — the notice delay was the previous message's thinking time, and acks that should have landed in ~2s waited on the previous reply's drafting. The split fixes it: the orchestrator stays in the wait loop (so it notices in ~1s) and a warm subagent does the thinking.

**Alternatives.** (a) Keep one agent doing everything — rejected: the notice delay is the previous reply's thinking time, so latency grows with reply length and bursts fragment. (b) Spawn a fresh subagent per batch — rejected: spawn and warm-up overhead per batch, and no kept context — a fresh worker bootstraps context from zero every time. (c) Run more full workers in parallel — rejected: each is still sequential, and replies are in-order and dependent, so parallel workers risk duplicates and out-of-order replies.

**Consequences.** Shape B has two variants: router + slice workers (B1, unchanged — the router also never reasons) and side-chat orchestrator + warm reply worker (B2). Only one reply worker runs at a time, so replies stay in order. A subagent completes when it finishes its turn with no active work — it cannot idle-wait — so the warm worker stays alive by sitting in a blocking tool call (a long sleep is the keep-alive, not real work), and the orchestrator delivers each batch by interrupting it (`subagent.send` with interrupt). The worker is briefed to loop (wait → process a batch → wait), not to exit after one task. If the interrupt mechanism is unavailable, the orchestrator reports back and keeps the current pattern rather than inventing one.

## ADR-20: The reply loop settles, then the worker owns the shape

**Decision.** The orchestrator acks fast but interrupts once per burst, and the worker — not a fixed script — decides whether a batch gets a direct reply or an ack-then-think. Three rules. (1) Debounce: the orchestrator collects the burst by re-waiting (from its dispatched-through position, not the cursor file) with a short timeout (~5s) until a wait returns nothing — the burst is over — and only then sends one interrupt carrying all collected messages. It never judges content. (2) Dynamic reply shape: the worker judges each batch — a quick ask (short, factual, answerable from the snapshot or live state in a few seconds) gets a direct reply with no separate ack; an ask that needs thinking (lookups, drafting, multi-part) gets a quick ack first, then the full reply. (3) Ack-when-busy and jump-the-line: the orchestrator acks a new message itself only when the reply worker is busy, signalled by a busy marker file the worker creates when it starts a batch and removes after advancing the cursor; when the worker is idle the worker decides. The worker, not the orchestrator, decides jump-the-line: a quick ask that arrives mid-draft is its own batch, which the worker answers first, then resumes the long draft. (Dated 2026-11-14.)

**Context.** Profiling a live session (Nov 14) showed interrupt fragmentation: 7 messages over ~2.5 min produced 6 interrupts, each restarting or revising the draft, so replies came out staggered instead of one combined answer — while acks were already fast (~2s). A fixed ack-then-think shape also wasted a round trip on quick asks. And when the worker was busy on a long task, new messages went to it with no ack at all, so the owner saw nothing until the worker finished — the "not seeing responses" report that prompted ack-when-busy.

**Alternatives.** (a) One interrupt per message — rejected: it fragments the draft (the 6-interrupt burst above). (b) Always ack, then always think — rejected: a quick ask does not need a separate ack plus a long think; the shape should follow the ask. (c) Orchestrator always acks — rejected: when the worker is idle it can judge the shape itself, and a redundant ack is noise; the orchestrator acks only when the worker cannot.

**Consequences.** The orchestrator's role narrows to routing plus the debounce timer (the wait itself is the timer). The worker owns the reply shape and the priority decision. The quiet window (~5s) is a deliberate, accepted cost: a burst's reply waits for the burst to end. The one-interrupt-per-burst rule keeps a batch to one combined reply.

## ADR-21: State, diagnostics, and side effects around the reply loop

**Decision.** Four supporting mechanisms, all measured in a live session (Nov 14). (1) Context snapshot: the worker writes a concise state file after each reply (current state, scene, recent events, open threads, pending items) and reads it first next time, re-reading source files only when it is missing, stale, or lacks a needed detail. (2) Local-first reads: the worker reads its knowledge source from the fastest local copy available and falls back to the remote only when the local copy is missing or known stale. (3) Worker introspection: the worker logs per-step timings for each batch (snapshot read, each lookup by name, drafting, reply posted, side effects, snapshot update, total) and includes a one-line timing summary in its completion to the orchestrator. (4) Detached side effects: a side effect that must not block the reply loop (audio, uploads, notifications) is launched fully detached (fire-and-forget) after the reply is posted; if it fails, the reply already stands — no inline retry. (Dated 2026-11-14.)

**Context.** The introspection log showed a notes-heavy batch spending ~28s on lookups vs ~18s on drafting — the bottleneck was the read path (remote reads at 5–10s per call), not reply length. Reading the same notes from a synced local copy cut that batch from 57.9s to 40.2s. A side effect (audio upload) had blocked the next text reply until it was detached. And the snapshot replaced re-reading the full source material per batch.

**Alternatives.** (a) No snapshot — re-read everything per batch — rejected: it re-pays the lookup cost on every batch and the worker starts cold each time. (b) Always read the remote source — rejected: the remote path is 5–10s per call where a local copy is milliseconds; the fallback covers staleness. (c) No timing log — rejected: without per-step timings the bottleneck is guessed (the first guess, "drafting is the bulk", was wrong for notes-heavy batches). (d) Wait for side effects inline — rejected: a side effect's latency becomes the next reply's latency.

**Consequences.** The snapshot is the worker's warm-up, not a second source of truth — source files win when the snapshot is stale. The timing log is diagnostic, not a behavior change; it makes the bottleneck visible instead of inferred. Detached side effects are fire-and-forget: the worker never blocks on them and never retries inline.

**Long-poll source (daemon side).** If the source offers a server-side wait or long-poll, the daemon uses it instead of short-polling: the wait timeout is below the call timeout, which is below the client's bound, and the poll loop becomes call-wait-then-immediately-re-call with no sleep. A message then reaches the queue as soon as the source returns it, instead of at the next poll tick. The daemon's per-channel cursor model must be reworked when the wait is global (across channels, including the worker's own items — filter those).

## ADR-22: The daemon sweeps thread replies into the queue

**Decision.** The daemon tracks every parent it sees in `threads.json` and, after the channel loop in each poll, fetches a bounded number of tracked threads (`thread_sweep_per_poll`, default 3 per cycle across all channels, least-recently-checked first) and queues new replies as queue items (same shape as top-level items, `thread_ts` set). The adapter gains one optional method, `fetch_thread(channel, parent_cursor, since)`, returning every reply newer than `since`, newest-first, parent excluded, paging internally; an adapter without it behaves exactly as before — no sweep, no `threads.json`, no extra calls. On upgrade, when `threads.json` is missing or unreadable, the daemon seeds once per channel with `fetch(ch, None)` so threads open before the upgrade are tracked (they baseline). Parents from a live fetch start at `last_reply = parent cursor` and queue every reply on their first sweep; only history or seeded parents baseline. (Dated 2026-12-06; review round 2026-12-07.)

**Context.** Slack channel history never returns thread replies. On Dec 6 Duet's follow-up brief for a fleet-queue task (the life-admin inbox sweep) arrived as a thread reply, hours after the parent, and sat unseen — the daemon only queued top-level messages, so the worker never saw it until Jaeson flagged it. The worker-side stopgap (re-reading the last 10 threads on every wake) caught it after the fact. The sweep is the structural fix: the daemon, not the worker, watches threads.

**Alternatives.** (a) Keep the worker-side stopgap — rejected: it re-reads threads on every wake (token-heavy), only covers the last 10 queue items, and depends on a wake happening. (b) Register only parents with replies — rejected: a parent that gains its first reply after passing the channel cursor is never seen again, so its first reply would be missed forever; every fetched item is registered. (c) Queue replies on the first fetch for every parent — rejected at first, then adopted for live parents (review round, Dec 7): a parent from a live fetch starts at `last_reply = parent cursor` and queues every reply on its first sweep, because a reply landing after the worker read the thread would otherwise be lost; only history or seeded parents baseline, where the worker reads the thread when it handles the parent. Duplicates beat misses in a task queue — the worker skips replies it already handled. (d) A separate thread-watcher process — rejected: a second process needs its own lock, state, and supervision; the sweep reuses the daemon's poll, lock, and append.

**Consequences.** A reply is queued at least once, never lost silently: `last_reply` advances only after its batch append succeeds, persisted atomically, and thread state is saved before every non-zero exit, so a crash between append and save re-queues the reply and the worker skips what it already handled. (The worker dedupes behaviorally — read-thread-first plus one claim per task — not mechanically on (channel_id, id).) Tracked threads are bounded (`thread_retention_days`, default 7; `max_tracked_threads`, default 100). A failed thread fetch is skipped with a warning and never fails the poll — except a 401, which retries under the ADR-23 budget and exits non-zero after 3 consecutive 401s, after saving thread state; a 404 drops the parent. Each prune logs a warn with counts. The sweep adds at most `thread_sweep_per_poll` extra source calls per cycle, each bounded by `call_timeout_secs`. The loop is sequential, so calls never overlap — but a cycle can run long: worst case `(channels + thread_sweep_per_poll) x call_timeout_secs` (480s at fleet defaults of 5 channels, budget 3, 60s timeout, vs a 60s poll interval). Size the budget so the typical cycle stays under `poll_secs`; a slow cycle degrades cadence, it never overlaps the next one. A reply's worst-case latency is the round-robin (N tracked threads, budget B per poll → checked every N/B polls). The TS daemon skips the sweep in `--dry-run` (it writes no thread state).

## ADR-23: A 401 is transient — retry, then exit after 3 consecutive

**Decision.** A 401 is retried as transient, not an immediate exit. The daemon keeps a separate `auth_failures` budget from the general `failures` budget: on a 401 it logs `poll_failed` (warn, with numeric `backoff_secs` so the watchdog still reads a retrying daemon as backing off, not hung) and sleeps the next rung of `auth_retry_backoff_secs` (default `[15, 60, 180]`, slept as `max(poll_secs, step)`), then re-polls with a fresh auth attempt. It exits non-zero with `error.json` (kind `auth`) only after `max_consecutive_auth_failures` (default 3) consecutive 401s with no good poll between. A good poll resets the count; a 401 interleaved with other errors still counts toward the auth budget (only a good poll resets it); non-401 failures do not reset it and keep their own `max_failures` budget. The upgrade seed retries under the same budget, and thread state is saved before the 3rd-401 exit, as before the 1st-401 exit. Each 401 logs `status` 401, the `WWW-Authenticate` header and response body (redacted by the daemon, truncated to 500 chars — a `Bearer` challenge stays readable), daemon uptime, seconds since the last good poll, the attempt number, and `phase` (`poll` or `seed`). `SourceError` gains optional `www_authenticate` / `body` fields, populated by the example Slack adapters; the daemon redacts token-like values, it does not trust adapters to. (Dated 2026-12-08.)

**Context.** The fleet-queue daemon exited on the first gateway 401 by design, while every other error type got backoff retries. In ~16 hours it took five 401s (Dec 7 22:09, Dec 8 02:00, 13:44, 14:12, 14:24 UTC) with the gaps collapsing (28 min, then 12 min), and after every one the credential verified live immediately (whoami + channel read fine), token good until ~Dec 17 — gateway-side flapping, not expiry. Restarts bought ~10 minutes of polling. The daemon re-authenticates fresh on every poll (a new client subprocess per call), so a retry is a meaningful fresh-auth attempt, not a repeat of a stale one. The watchdog does not restart on auth error, so once the daemon exits on a 401, polling stops until a human intervenes — the retry ladder is the only automatic recovery for a flapping gateway.

**Alternatives.** (a) One retry, then exit (Duet's earlier note) — rejected: with five flaps in 16 hours, one retry still kills the daemon five times; three consecutive 401s is the evidence that the token is dead rather than the gateway flapping. (b) Retry forever — rejected: a truly dead token must surface as `error.json` (kind `auth`) so the watchdog reports FAILED and a human replaces the credential; a daemon retrying forever looks alive while polling nothing. (c) Retry inside the adapter (at the client level) — rejected: the retry budget, backoff, heartbeat, and state saving belong to the daemon loop, which owns them; adapters only report the status and carry the diagnostic fields. (d) Treat 403 as auth too — rejected: auth is judged on `status == 401` only, never on message text; 403 only where the source documents it as auth (the existing rule, unchanged).

**Consequences.** At defaults the daemon sleeps 15s after the 1st 401, 60s after the 2nd, and exits on the 3rd — the 180s rung applies only if the max is raised to 4 (open question for Duet: was the 180s meant to be slept before the exit, or three retries with the exit on the 4th?). A 401 anywhere in a cycle fails the whole cycle as auth (no heartbeat, no cursor advance, no channel-warning for it). Auth retries stretch the worst-case heartbeat gap to ~poll + 60 + 60 at fleet defaults, right at the 180s "Fresh" threshold — consider bumping `stale_secs` at redeploy. The fleet gateway adapter does not yet populate `www_authenticate` / `body` (it only sees client subprocess stderr); mapping gateway auth failures to `SourceError(status=401)` with those fields is a redeploy follow-up, not this release.
