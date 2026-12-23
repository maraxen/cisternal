---
title: Shared remote tool host on titanix behind Cloudflare Access, with a myxcel remote mode
description: One gateway on titanix, under its own unix account, serves an allowlisted subset of cisternal-plugin MCP tools (myxcel first) to claude.ai, Claude desktop and the Gemini web app through Cloudflare Access and a cloudflared tunnel; myxcel gains a remote mode that can never open an ssh login and tells agents when cluster auth is down.
status: draft
date: '261216'
task_id: 261216_remote-tool-host
artifact_url: https://claude.ai/artifact/RFBdUCZumDuW7r19JdrX1Q
---

# Spec: shared remote tool host on titanix

## Goal

Agents running in claude.ai, Claude desktop and the Gemini web app should be able to call a chosen
subset of cisternal-plugin MCP tools. myxcel's read-only cluster tools come first. The tools run on
titanix, the always-on lab workstation that already relays ssh to Engaging, under a new unix account
of their own. A single gateway process listens on a unix socket. A cloudflared tunnel that titanix
opens outbound reaches it, and a Cloudflare Access application with its own hostname guards the
tunnel. The gateway checks the Access identity on every request, shows only allowlisted tools with
checked arguments, and runs each plugin's MCP server as its own child process. myxcel gets a remote
mode for this host. In remote mode no ssh it starts can open a new login, it notices when cluster
auth is down (a dead or hung ControlMaster, the Monday session recycle, monthly maintenance), it
answers agents with a structured error that says when to come back, and it keeps an outage record
that the owner and agents can read. This work follows the praxia remote ledger deploy (Lane B and
Lane C in the praxia repo) and must not delay it.

## Non-goals

- No remote write to the cluster in phase 1: no `submit_job`, `cancel_job`, push, pull, sync, mount, rsync, warmify or snapshot tools. Preset submits are phase 2 (D8).
- No remote `reconnect`, ever. Duo approval and ControlMaster start-up stay with the owner in a terminal.
- No arbitrary shell, file read or file write tool on the gateway.
- No working copies or repo sync on titanix in phase 1 (see Deferred).
- No phone push for outages in phase 1 (D7). Phase 1 keeps an outage record that can be read.
- No Access service tokens for tool calls (D12), and no second login system: Access is the only authentication.
- No change to the praxia remote ledger server (`praxia-mcp-remote`), its Access application or its deploy plan.
- No multi-user tenancy. The allowlist of people is the owner's email address.
- No plugin other than myxcel is served in phase 1.

## Functional requirements

- FR-1: cisternal ships a gateway command, `cisternal-gateway serve`, that serves MCP over streamable HTTP on a unix socket.
  The socket lives in a 0700 directory owned by the gateway's account, and cloudflared's ingress points at it (A40). The socket is reset to 0600 right after uvicorn creates it, because uvicorn's own default is 0666 (r3.3). The MCP app runs stateless: no session id is issued, and every request carries its own Access JWT (S6, r3.3). If cloudflared cannot use a unix-socket origin, the gateway binds `127.0.0.1` instead and refuses any other address. Every route needs a valid Access JWT (FR-2) except `GET /health`, which is the one listed exception. The gateway module is imported lazily, so `import cisternal` stays FastMCP-free (`tests/test_registration_init.py:286`).
- FR-2: The gateway accepts a request only when it carries exactly one valid Cloudflare Access person JWT for an allowed email.
  The checks match `praxia-mcp-remote` (`praxia/crates/praxia-mcp-remote/src/auth/access.rs:139-189`, `:337-416`) one for one:
  - exactly one `Host` header, equal to the configured hostname, and exactly one `Cf-Access-Jwt-Assertion` header, which must not be empty (duplicates are refused);
  - `alg` RS256 only, a non-empty known `kid`, a signature that checks against the team JWKS (cached up to 1 hour, refetched at most once a minute);
  - required claims `exp`, `nbf`, `iat`, `iss`, `aud` and `sub`; `iss` and `aud` match; 60 s of skew on `exp`, `nbf` and `iat`; `exp` not before `iat`; time left on the token (`exp - now`) at most 3600 s plus the 60 s skew (`PERSON_MAX_REMAINING_SECS`); no limit on the age of `iat`;
  - exactly one identity claim: a token with both `email` and `common_name` is refused, a token with only `common_name` (a service token) is refused (D12), and a token with neither is refused;
  - `type` is `app`; the email is non-empty with no whitespace, is lower-cased with no plus-address folding, and must be in `allowed_emails`; the optional `policy_id` allowlist applies.

  **Revised 2026-12-23.** The two lifetime rules above were replaced by one limit on the time left on the token. Cloudflare Access Managed OAuth keeps `iat` at the first sign-in and gives each refreshed token a new `exp` about 900 s ahead (observed: `iat` 1798047179, `exp` 1798055133). Under the old rules every refreshed token was refused once the first hour had passed, so the owner's sign-in broke. The gateway now refuses only when `exp - now > 3600 + 60` (`PERSON_MAX_REMAINING_SECS`, `CLOCK_SKEW_SECS`), keeps `iat` required and not in the future, and drops the sign-in age limit with no replacement. The reference `praxia-mcp-remote` still applies the old rules, so this port now differs from the reference on those two points; the reference is not changed here and needs its own fix.

  The `Authorization` header and `cf-access-authenticated-user-email` are ignored. A bad JWT gets 401, a valid JWT with an email not on the list gets 403, and 503 comes back when keys cannot be fetched and the cache is more than an hour old.
- FR-3: The gateway starts each enabled plugin's MCP server as a stdio child process and serves its tools under the plugin's name as a prefix.
  The command, arguments and extra environment come from the gateway config. A myxcel tool appears as `myxcel_job_status`. Each child starts with its working directory set to an empty directory, so a stray `Path.cwd()` finds nothing. Children live in the gateway's systemd unit cgroup, so a gateway crash takes their in-flight ssh with them. Plugins open no network port of their own (D10).
- FR-4: The gateway serves only the tools its config lists, and it checks every argument against a schema in that config before the child sees the call.
  Each served tool declares a risk class (`read`, `cluster_read`, `write`, `cluster_write`). Phase 1 accepts only `read` and `cluster_read`. Each tool also declares its arguments, and unknown arguments are refused. `remote` must be one of the configured `remotes` (phase 1: `["engaging"]`). `slurm_id` must match `^[0-9]{1,10}$`. Array task ids such as `123_4` are refused in phase 1, because Python's `int("123_4")` silently returns `1234` and myxcel's paths call `int()` on the id (N2). A refused argument gets a structured `bad_argument` error. A built-in deny list cannot be overridden by config: myxcel `reconnect`, `mount_project`, `umount_project`, `remount_project`, `push_project`, `pull_project`, `pull_path`, `sync_project`, every `rsync_*`, `warmify*` and `snapshot_*` tool, `cancel_job`, `forget_job` and `register_job`. The gateway refuses to start if its config lists a denied tool or a risk class above the phase limit. A call to a tool that is not served returns "Unknown tool" and never reaches the child (spike S2). Only tools are served: prompts and resources are neither listed nor readable through the gateway, even when a child names one like a served tool (S1, r3.3).
- FR-5: The gateway writes one audit line per tool call, with an outcome from a fixed set.
  `outcome` is one of `ok` (the child returned a result with no `error` field), `tool_error` (the child returned a structured error; its `error` code is recorded), `refused` (the gateway refused: auth, allowlist, argument or concurrency), or `child_failed` (the child crashed or timed out). Each line also records time, email, JWT `sub`, a field named `client` holding the self-reported user-agent family (`claude`, `gemini` or `other`; evidence only, not a security signal), `tool`, duration and the `remote` and `slurm_id` values. It never records the JWT or other headers. The file is JSONL at `$XDG_STATE_HOME/cisternal-gateway/audit.jsonl`, mode 0600.
- FR-6: The gateway limits concurrency.
  At most 4 calls are in flight in total and at most 1 `cluster_read` call per plugin. A call over a limit gets a `rate_limited` error with `retry_after_s`. A child call that runs longer than `[limits] call_timeout_s` (a positive integer, default 90) is cut off: it is audited `child_failed` with outcome `timeout`, the caller gets a `timeout` error with `retry_after_s`, and the slot is freed (S2, r3.3).
- FR-7: The gateway answers a health check and restarts children that exit.
  `GET /health` returns each child's state (`running`, `exited` with its exit code, `restarting`) and no paths or identities. The tunnel's public-hostname route is limited to `/mcp` in the dashboard (r3.1: the local ingress file was dropped), and the gateway itself answers `/health` with 404 to any request whose Host is the configured public hostname or that carries a `Cf-*` header, so the health body cannot be reached from outside. A child that exits is restarted with backoff (1 s doubling to 5 min). While it is down, its tools answer `plugin_unavailable` with `retry_after_s`. The gateway's own unit uses `Restart=always`.
- FR-8: myxcel gains a remote mode in which no ssh it starts can open a new connection; ssh can only ride an existing ControlMaster.
  `myxcel serve --remote-mode` (or `MYXCEL_REMOTE_MODE=1`) writes its `ssh` shim into a 0700 runtime directory, makes it executable, and puts that directory first on `PATH`. Writing the shim at start-up avoids relying on a wheel to keep an exec bit. The shim runs the real ssh by absolute path (`MYXCEL_REAL_SSH`, default `/usr/bin/ssh`, checked at start-up), never through `PATH`. It passes a call through unchanged only when `-G`, `-O` or `-V` appears among the options before the host argument. It scans options in order, skips the value of each option that takes one (`-B -b -c -D -E -e -F -I -i -J -L -l -m -O -o -P -p -Q -R -S -W -w`), and stops at the first non-option word, so a `-G` in the remote command does not count (N6). To every other call it adds `-o BatchMode=yes -o ControlMaster=no -o ProxyCommand=false` ahead of the caller's options, because ssh keeps the first value it sees for an option.

  Before it execs ssh, the shim appends one JSON line to the spawn log. The log is `$MYXCEL_SSH_SPAWN_LOG`, which remote mode sets to `$XDG_STATE_HOME/myxcel/ssh_spawn.jsonl`. Each line is `{"ts": <unix seconds>, "pid": <shim pid>, "remote_mode": true, "argv": [<original args>]}`, written with a single `O_APPEND` write. Passed-through `-G`, `-O` and `-V` calls are logged with `"passthrough": true`. The drill (Task 4) and the deploy check (Task 8) count the lines without `passthrough` (N4).

  Four spikes show what this does:
  - With a live master, calls and rsync run over it with no new TCP connection (spike S6, against a loopback sshd; re-counted with `grep -cF` in spike S9).
  - With no live master, ssh fails locally, even under a config with `ProxyJump` and `ControlMaster auto`. In that run a listener saw 0 connections through the shim and 1 without it (spike S7). S4 shows the same with an empty config.
  - rsync's default remote shell goes through the shim (spike S5).
- FR-9: Before any ssh to the host in remote mode, myxcel runs one cluster check, in a fixed order and without network.
  The live socket is the truth. The order is:
  1. An owner hold for the remote means `unavailable` (`owner_hold`).
  2. `socket_state` runs (only `ssh -O check` on the local socket, spike S3; `myxcel/src/myxcel/connect.py:765-770`). If the socket is alive, the cluster is `available`, even during a maintenance window or a `degraded` mark. The check then clears any `AUTH_HALTED` row, any `degraded` mark and the outage record.
  3. Otherwise the cluster is `unavailable`, and the reason is the first that applies: `maintenance_window` if a window is active (the window supplies `until`), `cluster_unreachable` if a `degraded` mark is younger than 300 s, `auth_halted` if a halt row exists, or else `control_master_down`.

  An alive socket wins over a window, a halt and a `degraded` mark. `reconnect` already follows that rule for halts (`connect.py:332-342`), and the owner's `reconnect` also clears `degraded`. That is safe because in remote mode no call can reach the login node's auth (FR-8). A master that hangs stays alive only until its keepalives give up, about 45 s (spike S8, FR-16). Calls in that span time out.

  The check runs at the single choke point, `ssh_policy.run_ssh` and `async_run_ssh` (`myxcel/src/myxcel/ssh_policy.py:131-210`), which every served path uses (A36). That covers the live lookup, `_attach_pending_detail` (`tools.py:84-119`), `_attach_task_detail` (`tools.py:120-170`) and `query_job_spec`. When the check fails there, the choke point raises `ClusterUnavailable`, and nothing in it ever spawns ssh.

  The socket test never blocks the event loop (N7). `async_run_ssh` awaits `socket_state` directly. The sync `run_ssh` calls a sync twin that runs `ssh -O check` with `subprocess.run` and a 5 s timeout. Every served sync caller already runs in a worker thread through `asyncio.to_thread`: the pending and task details (`tools.py:230`, `:243`) and the live lookup's `query_job_spec` (`tools.py:322`). Both forms share a per-remote cached result with a 10 s time-to-live, so a burst of calls runs one check.

  After an ssh call, failures are sorted with `is_strict_ssh_auth_failure` (`ssh_policy.py:63-73`), not the broad `is_ssh_auth_failure` (`ssh_policy.py:38-52`, A37):
  - a strict auth failure records `AUTH_HALTED`;
  - output naming the control socket, a mux error or the proxy command means `control_master_down`;
  - a timeout sets `degraded` for 300 s (`cluster_unreachable`).

  Each of these writes the outage record (FR-13).
- FR-10: Every served myxcel tool in remote mode returns a structured error when the cluster is unavailable, and never a stale or partial answer.
  A wrapper on each served tool runs the cluster check before the tool. It checks again after the tool, so an outage that inner code caught and hid (for example `tasks_error` in `_attach_task_detail`) still becomes this error. The error is a dict with these fields:
  - `error: "cluster_auth_unavailable"`, `remote`, and `reason` (one of `control_master_down`, `auth_halted`, `maintenance_window`, `cluster_unreachable`, `owner_hold`);
  - `first_seen` from the outage record (FR-13), and `until` (the window's end for `maintenance_window`, the `degraded` expiry for `cluster_unreachable`, otherwise null);
  - `retry_after_s` (seconds to `until`, or 300 when the owner must act), `owner_action`, and `outage_key` (`<remote>:<first_seen>`, without the reason, so the key stays the same when the reason changes; N3);
  - `agent_instruction`: "Do not call other cluster tools for this remote until cluster_status reports available. You may call cluster_status at most once a minute. Tell the user the cluster needs the owner."

  The descriptions of the served tools repeat that instruction. In remote mode `job_status` needs `remote` and `slurm_id` and always asks SLURM live. It never answers from a local DB row, because no jobwatch updates those rows on titanix (C17).
- FR-11: myxcel maintenance windows can carry a start time, a timezone and a duration, so the Monday recycle can be active.
  Today the Monday "weekly auth renewal" window has no `duration_hours`, so it parses as 0.0 and is never active (spike S1, `connect.py:641-642`). All windows also start at local midnight with naive times (`connect.py:607-613`, `:638`). Windows gain optional `start = "HH:MM"` and `timezone = "America/New_York"`. When `timezone` is set, all window maths for that profile uses aware times, and the callers (`maintenance_schedule`, the CLI `maintenance` command, and `maintenance_overlap_warnings` from `submit.py:436`) pass an aware `now`. Old profiles keep their naive behaviour. Loading a profile logs a warning for a window whose `duration_hours` is 0. The socket check, not the calendar, is the source of truth (A12). The calendar only supplies `until`.
- FR-12: myxcel adds two tools for remote agents: `cluster_status`, which reports the cluster check without ssh, and `queue`, which lists the user's live SLURM jobs.
  `cluster_status(remote)` returns `{remote, cluster: "available" | "unavailable", reason, first_seen, until, retry_after_s, next_windows}`. It contains no file paths. `queue(remote)` returns the `(slurm_id, state)` pairs from `slurm.squeue_poll` (`myxcel/src/myxcel/slurm.py:3676-3713`, A34) after the cluster check passes. `load_profile` refuses a name that does not match `^[A-Za-z0-9_-]+$` (A38).
- FR-13: myxcel keeps one outage record per remote that the owner and agents can read.
  The first `unavailable` result for a remote writes a row `(remote, first_seen, reason, reasons)` to a `remote_outage` table in myxcel's jobs DB. The outage is identified by `(remote, first_seen)` only. Later calls in the same outage reuse that row, so `outage_key` stays the same across calls. When a later call sees a different reason (for example `maintenance_window` turning into `control_master_down` when the window ends), the row's `reason` is updated and `(ts, old_reason, new_reason)` is appended to its `reasons` JSON list. The key does not change (N3). The first `available` result deletes the row and appends `(remote, first_seen, cleared_at, reasons)` to an outage history table. The owner sees the record through `myxcel remote outages` on titanix and in `cluster_status`. A remote-mode `myxcel remote hold <remote> [--until <time>]` CLI sets an owner hold, and `myxcel remote release <remote>` clears it. Neither is served remotely. Phase 1 sends no push notice (D7). The gateway has no `notify_command`.
- FR-14: Phase 1 serves these myxcel tools and no others.

  | Served name | myxcel tool | Risk class | ssh to host? | Arguments |
  |---|---|---|---|---|
  | `myxcel_cluster_status` | `cluster_status` (new, FR-12) | read | no | `remote` |
  | `myxcel_maintenance_schedule` | `maintenance_schedule` | read | no | none |
  | `myxcel_queue` | `queue` (new, FR-12) | cluster_read | yes, after the cluster check | `remote` |
  | `myxcel_job_status` | `job_status` | cluster_read | yes, after the cluster check | `remote`, `slurm_id`, `include_tasks` |

  Phase 1 does not serve `socket_status_tool`, whose result carries the control-socket path (C16); `cluster_status` replaces it. It also does not serve `list_jobs` or `job_logs`, which read only the host's job DB and would be empty (A7, D14), `tail_job_log`, or anything on the FR-4 deny list.
- FR-15: A plugin is served only after it meets a short adoption contract, written down in a reference doc.
  The contract has four parts:
  - the server runs over stdio from one command;
  - every served tool has a risk class and an argument schema in the gateway config;
  - the served modules pass `cisternal.registration.cwd_lint.audit_mcp_cwd_usage` (`src/cisternal/registration/cwd_lint.py:317`) and resolve workspaces per spec 261211;
  - any tool that can reach a cluster runs a check like FR-9 first and returns an FR-10 style error.

  In phase 1 the owner reviews these four points by hand. The automated `check-plugin` command is deferred (C15).
- FR-16: The titanix deployment runs under a new unix account that holds every secret and nothing else.
  The account (D5, for example `praxia-tools`) is not in the `sudo` or `docker` groups, and its home is mode 0700. It owns the gateway, cloudflared, the titanix-only Engaging key (D6) and the ControlMaster. `cisternal-gateway.service` and `cloudflared-tools.service` are systemd user units of that account with lingering on.
  - The tunnel token reaches cloudflared through `LoadCredential=` and `--token-file "$CREDENTIALS_DIRECTORY/tunnel-token"`, never through argv or the environment (A39). If user units cannot load credentials, the token stays in a 0600 file read with `--token-file`.
  - The account's `~/.ssh/config` sets `ControlMaster no` for `Host engaging`, so only an explicit owner login creates a master. `myxcel reconnect` passes `-o ControlMaster=auto` explicitly.
  - That config also sets `ServerAliveInterval 15` and `ServerAliveCountMax 3`, so a hung master exits within about 45 s and the cluster check then sees it as down (spike S8). Calls made during that window time out and set `degraded` (FR-9).
  - The gateway refuses to start if its config, or any secret that `[secrets]` names (the token file, the Engaging key), can be read by group or others. A secret that `[secrets]` omits is not checked, and the gateway logs a warning at start-up naming it (r3.2).
  - No jobwatch daemon runs under this account. remote mode never starts one.
- FR-17: Once deployed, the gateway shows a successful `myxcel_job_status` call from a claude.ai session and one from the Gemini web app, and an outage drill shows no connection to Engaging.
  The evidence is the audit file. There are two `ok` lines for `myxcel_job_status`, one with `client` `claude` and one with `gemini`, each confirmed by the owner in that app. In the drill, a profile points at a dead ControlPath, and 20 calls give `tool_error` with `cluster_auth_unavailable` and one `outage_key`, while myxcel's events show no `ssh_spawn`.

## Acceptance

- [FR-1] `uv run pytest tests/gateway/test_gateway_listen.py -q`
- [FR-1] `uv run pytest tests/test_registration_init.py -q -k fastmcp_free_import`
- [FR-2] `uv run pytest tests/gateway/test_access_jwt.py -q`
- [FR-3] `uv run pytest tests/gateway/test_children.py -q`
- [FR-4] `uv run pytest tests/gateway/test_allowlist_and_args.py -q`
- [FR-5] `uv run pytest tests/gateway/test_audit.py -q`
- [FR-6] `uv run pytest tests/gateway/test_limits.py -q`
- [FR-7] `uv run pytest tests/gateway/test_health.py -q`
- [FR-8] `uv run --directory "$HOME/projects/myxcel" pytest tests/test_remote_mode_shim_real_ssh.py tests/test_remote_mode_ssh_callers.py tests/test_remote_mode_shim_args.py -q`
- [FR-9] `uv run --directory "$HOME/projects/myxcel" pytest tests/test_remote_mode_cluster_check.py tests/test_remote_mode_event_loop.py -q`
- [FR-10] `uv run --directory "$HOME/projects/myxcel" pytest tests/test_remote_mode_errors.py tests/test_remote_mode_outage_drill.py tests/test_remote_mode_job_ids.py -q`
- [FR-11] `uv run --directory "$HOME/projects/myxcel" pytest tests/test_maintenance_windows_start_tz.py -q`
- [FR-12] `uv run --directory "$HOME/projects/myxcel" pytest tests/test_cluster_status_and_queue_tools.py -q`
- [FR-13] `uv run --directory "$HOME/projects/myxcel" pytest tests/test_remote_outage_record.py -q`
- [FR-14] `uv run pytest tests/gateway/test_myxcel_profile.py -q`
- [FR-15] `test -s .praxia/docs/reference/261216_gateway-plugin-adoption.md`
- [FR-16] `uv run pytest tests/gateway/test_secret_perms.py tests/gateway/test_units.py -q`
- [FR-17] `jq -s '[.[] | select(.tool=="myxcel_job_status" and .outcome=="ok") | .client] | unique' "$XDG_STATE_HOME/cisternal-gateway/audit.jsonl"`

## Assumptions

`read:` paths that start with `myxcel/`, `bathos/` or `praxia/` are relative to `~/projects`. Other
paths are relative to this repo. The praxia spec lines are from `origin/main` at `567c9b279`.

| id | text | load_bearing | status | evidence |
|----|------|--------------|--------|----------|
| A1 | A maintenance window with no duration_hours, like the Monday auth renewal in engaging.toml, is never reported as active by active_maintenance_windows. | yes | verified | spike: S1 |
| A2 | A FastMCP 4.0.10 gateway can proxy a stdio MCP child under a namespace, list only the allowlisted tools, and refuse a call to a tool outside the allowlist without running it. | yes | verified | spike: S2 |
| A3 | ssh -O check against a control socket that no master is listening on exits non-zero without opening a new connection to the host. | yes | verified | spike: S3 |
| A4 | An ssh call with ProxyCommand set to false and a dead control socket fails without opening a TCP connection to the host. | yes | verified | spike: S4 |
| A5 | With a live ControlMaster, ssh calls through the remote-mode shim (BatchMode=yes, ControlMaster=no, ProxyCommand=false) run over the master, including rsync, and open no new TCP connection; once the master exits they fail without one. | yes | verified | spike: S6; spike: S9 |
| A6 | job_status with remote and slurm_id falls back to a live SLURM lookup when the job is not in the local events DB. | yes | verified | read: myxcel/src/myxcel/tools.py:438-442 |
| A7 | list_jobs and job_logs read only the host's events DB, so on titanix they see only jobs that titanix itself submitted or registered. | yes | verified | read: myxcel/src/myxcel/mcp_server.py:1291-1303; read: myxcel/src/myxcel/mcp_server.py:1462-1463; read: myxcel/src/myxcel/events.py:20 |
| A8 | jobwatch keeps a per-remote AUTH_HALTED state in the jobs DB that any process can read before it issues ssh. | yes | verified | read: myxcel/src/myxcel/jobwatch.py:126-133; read: myxcel/src/myxcel/jobwatch.py:247-266 |
| A9 | The MCP tool paths do not fully honour AUTH_HALTED: the live lookup checks it but never sets it, and the pending-detail squeue checks neither. | yes | verified | read: myxcel/src/myxcel/tools.py:302-320; read: myxcel/src/myxcel/tools.py:94-102 |
| A10 | socket_state reports absent without running ssh when no control socket file exists, and otherwise runs only ssh -O check. | yes | verified | read: myxcel/src/myxcel/connect.py:753-790 |
| A11 | A live ControlMaster socket is already treated as proof of auth and clears AUTH_HALTED. | yes | verified | read: myxcel/src/myxcel/connect.py:332-342 |
| A12 | maintenance_schedule reports only windows hand-written in profile TOML files and nothing feeds them from ORCD, so a window can only supply an until estimate and must not override a live socket. | yes | verified | read: myxcel/src/myxcel/mcp_server.py:1134-1157; read: myxcel/src/myxcel/config.py:386-397 |
| A13 | Maintenance windows open at midnight in the host's local time, because the code uses naive datetime.now(). | yes | verified | read: myxcel/src/myxcel/connect.py:607-613; read: myxcel/src/myxcel/connect.py:638 |
| A14 | titanix's system timezone is US Eastern, the same as the laptop's. | no | unverified | deferred: needs a titanix shell; FR-11 adds an explicit timezone so the answer stops mattering |
| A15 | Engaging recycles login sessions every Monday and has a monthly full outage on the 3rd Tuesday lasting about 4 hours. | yes | unverified | deferred: the only source is the owner's own notes in ~/.config/myxcel/engaging.toml (lines 131-140); ORCD's announcements need a web read and the owner's confirmation, including the start times |
| A16 | Duo re-approval is needed about once a week, provided the ControlMaster on titanix outlives idle nights. | yes | unverified | deferred: owner's statement of 2026-12-16 plus one week of observation on titanix; the laptop uses ControlPersist 8h, which would drop an idle master overnight, so the titanix ssh config needs a longer ControlPersist |
| A17 | ORCD permits a long-lived ControlMaster from titanix to orcd-login.mit.edu. | yes | unverified | deferred: ORCD policy question for the owner; no myxcel doc states it |
| A18 | titanix can open TCP port 22 to orcd-login.mit.edu, because the laptop's ssh config already reaches Engaging through titanix. | yes | unverified | deferred: the laptop's ~/.ssh/config is hidden from this sandbox and only the gap map cites it; the owner confirms with one manual login from titanix |
| A19 | cloudflared runs as a systemd user service on titanix without root. | yes | unverified | read: myxcel/.praxia/docs/specs/superpowers/261209_titanix-slurm-design.md:58; deferred: lingering user units exist on titanix, but installing and running cloudflared under the new account needs a titanix shell |
| A20 | A second self-hosted Access application on its own hostname, in front of a cloudflared tunnel, can live in the same Zero Trust team as the ledger server's application and adds the same Cf-Access-Jwt-Assertion header. | yes | unverified | deferred: needs the owner's Cloudflare account; checked in Task 8 |
| A21 | Cloudflare Access sends the identity only in Cf-Access-Jwt-Assertion and does not forward the client's Authorization header on the OAuth path. | yes | verified | read: praxia/.praxia/docs/specs/261201_remote-praxia-mcp-server.md:238 |
| A22 | FastMCP's built-in bearer auth reads only the Authorization header, so the gateway needs its own middleware for the Access header. | yes | verified | read: myxcel/.venv/lib/python3.13/site-packages/fastmcp/server/auth/middleware.py:76-83 |
| A23 | The praxia-mcp-remote verifier rules are the ones to port: single Host and JWT headers, RS256 only, required exp nbf iat iss aud sub, 60 s skew, exp not before iat, time left at most 1 h, iat at most 30 min old (the gateway no longer applies the iat-age rule, see the revision note under the checks list), exactly one identity claim and that claim email, type app, non-empty email without whitespace, optional policy_id allowlist. | yes | verified | read: praxia/crates/praxia-mcp-remote/src/auth/access.rs:139-189; read: praxia/crates/praxia-mcp-remote/src/auth/access.rs:337-416 |
| A24 | The Gemini web app connects through Access only with a client the owner registers, and Access must allow Gemini's exact user-bound redirect URI. | yes | verified | read: praxia/.praxia/docs/specs/261201_remote-praxia-mcp-server.md:1488 |
| A25 | bathos skips its write-tool token check over stdio unless BTH_MCP_REQUIRE_TOKEN=1 is set. | no | verified | read: bathos/src/bathos/mcp_auth.py:34-44; read: bathos/src/bathos/mcp_auth.py:68-79 |
| A26 | Calling myxcel's reconnect tool opens an interactive login attempt, so it must never be served remotely. | yes | verified | read: myxcel/src/myxcel/mcp_server.py:1113-1131; read: myxcel/src/myxcel/connect.py:411-421 |
| A27 | myxcel serve runs FastMCP's default stdio transport, which is what the gateway's child proxy needs. | yes | verified | read: myxcel/src/myxcel/cli.py:5998-6008 |
| A28 | cisternal already ships the request-scoped workspace helpers and the cwd lint from spec 261211. | yes | verified | read: src/cisternal/workspace.py:138; read: src/cisternal/adapters/workspace_middleware.py:42; read: src/cisternal/registration/cwd_lint.py:317 |
| A29 | The single solab account also runs four CI runners, and two of them have no resource caps. | yes | verified | read: myxcel/.praxia/docs/specs/superpowers/261209_titanix-slurm-design.md:47; read: myxcel/.praxia/docs/specs/superpowers/261209_titanix-slurm-design.md:54-56 |
| A30 | systemd user units on titanix can use InaccessiblePaths= to hide secret paths from the CI runner services. | no | unverified | deferred: no longer needed, because D5 moves the secrets to their own account |
| A31 | The gateway can check JWTs with joserfc, which FastMCP already depends on, so no new dependency is needed. | no | verified | read: myxcel/.venv/lib/python3.13/site-packages/fastmcp/server/auth/providers/jwt.py:14 |
| A32 | The served myxcel tools start ssh in only two ways: through ssh_policy.build_ssh_argv, or as rsync's default remote shell in the job_logs log pull. | yes | refuted | read: myxcel/src/myxcel/connect.py:54; read: myxcel/src/myxcel/connect.py:83; read: myxcel/src/myxcel/connect.py:769; changed: A36 replaces it; the cluster check moves to the run_ssh choke point and the shim covers every spawn (r2, C4) |
| A33 | rsync started without -e or RSYNC_RSH runs the first ssh found on PATH as its remote shell. | yes | verified | spike: S5 |
| A34 | slurm.squeue_poll lists the user's live jobs on a remote with one squeue call through run_ssh, without the local job DB. | yes | verified | read: myxcel/src/myxcel/slurm.py:3676-3713 |
| A35 | Through the remote-mode shim, real OpenSSH with a config that sets ProxyJump and ControlMaster auto, and with no live master, opens no TCP connection, for plain ssh and for rsync. | yes | verified | spike: S7 |
| A36 | Apart from ssh -G and ssh -O check, which open no connection, the phase-1 served myxcel tools reach the host only through ssh_policy.run_ssh or async_run_ssh. | yes | verified | read: myxcel/src/myxcel/ssh_policy.py:131-210; read: myxcel/src/myxcel/tools.py:94-102; read: myxcel/src/myxcel/tools.py:138-170; read: myxcel/src/myxcel/tools.py:302-320; read: myxcel/src/myxcel/slurm.py:3700-3713; read: myxcel/src/myxcel/slurm.py:4178 |
| A37 | is_ssh_auth_failure treats any exit-255 output containing denied, failed, closed by or connection refused as an auth failure, so it cannot tell a mux or network failure from an auth refusal, while is_strict_ssh_auth_failure can. | yes | verified | read: myxcel/src/myxcel/ssh_policy.py:38-52; read: myxcel/src/myxcel/ssh_policy.py:63-73 |
| A38 | load_profile builds the profile path from the caller's name with no check, so a remote name like ../x leaves the config directory. | yes | verified | read: myxcel/src/myxcel/config.py:363-370 |
| A39 | A systemd user unit on titanix can pass the tunnel token with LoadCredential=, and cloudflared can read it with --token-file. | yes | unverified | deferred: needs titanix's systemd and the installed cloudflared version; FR-16 names the fallback (a 0600 file under the dedicated account) |
| A40 | cloudflared can route a public hostname to an HTTP origin on a unix socket. | yes | unverified | deferred: needs cloudflared on titanix; FR-1 names the fallback (127.0.0.1, which only the dedicated account's processes share in practice) |
| A41 | OpenSSH on titanix behaves like the laptop's OpenSSH 9.6p1 for mux reuse, ProxyCommand precedence and BatchMode. | yes | unverified | deferred: needs a titanix shell; Task 8 re-runs the S6 and S7 probes there on loopback |
| A42 | A ControlMaster with ServerAlive keepalives exits by itself soon after the path to the host hangs, so the local socket check then reports it dead, while a mux call made during the hang blocks until its timeout. | yes | verified | spike: S8 |

## Prior art

- `praxia/crates/praxia-mcp-remote` (Rust): an Access-fronted HTTP MCP server with JWT checks (`src/auth/access.rs`), a static served-tool table (`src/gate/table.rs:137-148`) and health gating (`src/health.rs`). The gateway ports its JWT rules and its served-table idea, not its code (D11).
- `praxia/.praxia/docs/specs/261201_remote-praxia-mcp-server.md`: Access application settings (lines 247-262), managed OAuth, and the S15 result that Gemini needs an owner-registered client (line 1488).
- `.praxia/docs/specs/261211_mcp-workspace-context-and-roots-middleware.md` and its code: workspace resolution that fails closed when a remote client sends no roots. FR-15 reuses it.
- `myxcel/src/myxcel/jobwatch.py:126-297`: the per-remote `AUTH_HALTED` state the jobwatch daemon uses. FR-9 reuses it in the run_ssh choke point.
- `myxcel/src/myxcel/connect.py:632-720`: maintenance-window maths. FR-11 extends it.
- `~/.cisternal/claude-plugin-marketplace/plugins/gemini-notebook-mcp/skills/nlm-skill/references/remote-mcp.md:3-20`: the "loopback server behind an authenticated gateway" pattern.
- Gap map `praxia/.praxia/subagent_outputs/dsp_b4af1b6ce92c8622.1.md` and adversarial review `praxia/.praxia/subagent_outputs/dsp_7af6c4491aa922fb.2.md`.

Queries:
- `rg -n "cloudflared|tunnel|streamable|hosted|remote agent" ~/projects/cisternal ~/projects/myxcel/.praxia/docs` (via the gap map)
- `rg -n "halted_remotes|get_auth_halt|record_auth_halt" myxcel/src/myxcel`
- `rg -n '"ssh"' myxcel/src/myxcel`
- `rg -n "def mount|def create_proxy|class Visibility|class JWTVerifier" <myxcel venv>/fastmcp`

## Risks

| Risk | Mitigation |
|------|-----------|
| Another process under the gateway's account reads the Engaging key or rides the master | D5: the account runs only the gateway, cloudflared and the owner's reconnect. It is not in `sudo` or `docker`, and its home is 0700. The CI runners and the laptop agents stay under `solab` and cannot read it. Task 8 checks this. FR-8 protects only against the gateway's own code paths, not against arbitrary code under that uid, which D5 keeps out |
| A retry storm locks Engaging for about 1 hour | In remote mode no ssh can open a connection (FR-8, spikes S4, S6, S7). Retries during an outage cost a local check and no network. The concurrency caps (FR-6) bound load |
| A hung master makes calls hang | ServerAlive keepalives end it within about 45 s (S8), and timeouts set `degraded` for 300 s (FR-9) |
| The calendar is wrong (A15) and agents get a bad `until`, or a window blocks a cluster that is actually up | A live socket overrides a window and a `degraded` mark (FR-9). The calendar only supplies `until` while the socket is down |
| titanix's OpenSSH differs from the laptop's (A41) | Task 8 re-runs the S6 and S7 probes on titanix, on loopback, before anything is served |
| A stolen Access session calls served tools | Tools are read-only, arguments are checked (FR-4), the email allowlist has one entry, sessions are revoked in the Zero Trust dashboard, and the audit log shows every call |
| A tool result leaks a host path | `socket_status_tool` is not served, and `cluster_status` returns no paths (FR-12, FR-14) |
| cloudflared or titanix is down and nobody hears about it | Both units use `Restart=always` with lingering. Without push (D7), the owner finds out when a client fails to connect. The push follow-up is Deferred |
| Cloudflare Access is down, or its keys cannot be fetched for over an hour | Requests get 401 or 503 (FR-2). Nothing on titanix degrades beyond that |
| The Gemini client's token refresh fails after a day | Task 8 repeats the Gemini call after 24 hours |
| titanix's clock drifts | Task 8 checks `timedatectl show -p NTPSynchronized` is `yes`. JWT skew and window maths both depend on it |
| Building or deploying this slows the ledger deploy | D1: code tasks can run in parallel, but no owner step for this spec starts before the ledger server's first deploy |
| FastMCP API drift (4.0.10 installed, 4.2.10 available) | The `cisternal[gateway]` extra pins `fastmcp>=4.0.10,<4.1` and `mcp>=2.2.0,<2.3`; the core `fastmcp>=4` bound is unchanged for other projects. The gateway checks at start-up that every private member it reads is present and refuses to start otherwise (`compat.py`, S3, r3.3). Spike S2's probe stays a regression test |

## Design decisions

| id | decision | owner_quote (2026-12-16) |
|----|----------|--------------------------|
| D1 | The ledger deploy goes first and the tool host follows | "Ledger deploy, then tool host (Recommended)" |
| D2 | The host is titanix, reached through cloudflared | "titanix via cloudflared (Recommended)" |
| D3 | The spec lives in cisternal | "Spec now, in cisternal (Recommended)" |
| D4 | Weekly Duo is acceptable; outage awareness and no retry storms are required | "it needs me once a week once logged in, we just need to make sure that when there is auth down due to monthly maitnenace or monday recycle that the agents know not to spam" |
| D5 | The gateway, cloudflared, the titanix Engaging key and its ControlMaster run under a new dedicated unix account | "New dedicated account (Recommended)" |
| D6 | titanix gets its own Engaging key, which the owner can revoke alone | "Own key for titanix (Recommended)" |
| D7 | Phase 1 keeps a readable outage record; the phone push is debt | "phone push, but this can be debt, this will probably be a bit of work to set up the proper communication for this" |
| D8 | Phase 1 stays read-only; phase 2 adds preset submits after the titanix working copies are designed | "Phase 2 preset submits (Recommended)" |
| D16 | The gateway's hostname is tools.praxia.systems, with its own Access application; claude.ai and the Gemini web app are both live from the first deploy | "tools.praxia.systems, both (Recommended)" |
| D17 | No mirror of the laptop's job DB in phase 1; remote agents see titanix's own jobs and query Engaging by job id | "No, phase 1 (Recommended)" |

- **D1. The ledger deploy goes first and the tool host follows.** Code Tasks 1 to 7 may proceed when convenient. Task 8 (owner steps on Cloudflare and titanix) starts only after the praxia remote ledger server's first deploy.
- **D2. The host is titanix, reached through cloudflared.** titanix is always on, sits on a private address and already relays ssh to Engaging. An outbound tunnel needs no open inbound port. The ledger server's Cloudflare container has no credentials and no repos, so it cannot host these tools.
- **D3. The spec lives in cisternal.** cisternal owns plugin export and the shared FastMCP middleware. Per-plugin work (myxcel remote mode) lands in each plugin's repo against the FR-15 contract.
- **D4. Weekly Duo is acceptable, and outage awareness is the hard requirement.** FR-8 to FR-13 make "no ssh login while down", "tell the agent when to return" and "keep a record the owner can see" testable. Reconnecting stays with the owner.
- **D5. A dedicated unix account holds the gateway and every secret.** The owner runs the sudo steps once: create the account, enable lingering, keep it out of `sudo` and `docker`. This is a precondition of Task 8 with its own gate. It answers review C1: under `solab`, the CI runners and laptop agents share the uid and could read the key or ride the master.
- **D6. titanix gets its own Engaging key.** The owner generates it under the new account and registers it with ORCD. Revoking it does not affect the laptop.
- **D7. No push notice in phase 1.** Phase 1 keeps the outage record (FR-13), which the owner can see with `myxcel remote outages` and agents can see through `cluster_status`. The once-per-outage phone push moves to Deferred, and a debt item tracks it (named in Deferred). `notify_command` is removed from the gateway, not stubbed.
- **D8. Phase 2 adds preset submits.** Phase 1 serves no write. Phase 2 adds `submit_job` from named presets with caps, after a spec for titanix working copies.
- **D9. One gateway serves all plugins on one Access hostname.** One application per plugin would multiply owner setup: each needs its own OAuth client, Gemini redirect and Gemini client (A24). It would also split the allowlist, argument checks and audit across plugins. The cost is that one bad child could disturb the others, and FR-7 restarts children one at a time.
- **D10. Plugins run as stdio children, not as HTTP listeners.** Every plugin MCP server today is stdio (A27), and FastMCP can proxy a stdio child with an allowlist (S2). Separate venvs keep pins apart, and no plugin opens a port of its own.
- **D11. The gateway is Python inside cisternal and ports the praxia rules.** FastMCP supplies the proxy, namespacing and allowlist (S2). Its bearer auth reads only `Authorization`, which Access does not forward (A21, A22), so the gateway adds its own middleware that applies every A23 rule with joserfc (A31). The test vectors are copied case by case from `praxia-mcp-remote`.
- **D12. Access service tokens are refused for tool calls.** The rule is the same as `praxia-mcp-remote` (`access.rs:380-383`). Nothing in phase 1 needs a script caller.
- **D13. Remote mode makes every ssh mux-only through a shim, and the cluster check sits at the run_ssh choke point.** The shim catches every spawn, including rsync and anything added later. The choke point catches every served path to the host without a per-call-site list. The spikes show the shim is harmless with a live master (S6) and blocks every connection without one, even under ProxyJump (S7). r1's fallback of dropping `ProxyCommand=false` is removed.
- **D14. Phase 1 job data comes from live SLURM lookups.** titanix's job DB under the new account starts empty (A7). `queue` answers "what is running" (A34), and live `job_status` answers "how is job N doing" (A6).
- **D15. Secrets stay with the dedicated account, and the owner places each one.**

  | Secret | Where | Mode | Who creates it |
  |---|---|---|---|
  | cloudflared tunnel token (dashboard-managed tunnel) | `~/.config/cisternal-gateway/tunnel-token`, passed by `LoadCredential=` (A39) | 0600 | Owner, from the Zero Trust dashboard |
  | Access team domain, audience tag, policy ids, allowed emails | `~/.config/cisternal-gateway/gateway.toml` | 0600 | Owner |
  | titanix-only Engaging key | `~/.ssh/engaging_titanix` (+ `.pub`) | 0600 | Owner, then registered with ORCD |
  | ControlMaster socket | the account's `Host engaging` ControlPath, in a 0700 directory | 0600 | ssh, when the owner logs in |
  | Gemini OAuth client id and secret | Not on titanix: only in Gemini's connector settings | n/a | Owner, from their own terminal, never pasted into an agent session |

  All paths are under the dedicated account's home. No `cert.pem` stays on titanix; a dashboard-managed tunnel token avoids it.
- **D16. The hostname is tools.praxia.systems, and both clients are live from the first deploy.** The hostname has its own Access application, separate from the ledger server's. claude.ai signs in through managed OAuth with dynamic client registration. Gemini's dynamic registration fails against Access (praxia S15, A24), so the Gemini web app uses a client the owner registers ahead of time (Task 7). The registration output contains a client secret, so it is never pasted into an agent session.
- **D17. Phase 1 does not mirror the laptop's job history.** Remote agents see only titanix's own jobs (none in phase 1). They ask Engaging about a job by its id through live `job_status`, and about everything running through `queue` (D14).

## Deferred (with triggers)

| Deferred item | Reopen when |
|---|---|
| Phone push once per outage (D7); follow-up debt item "gateway outage push notice" in cisternal's debt store, to be filed by the orchestrator | The owner picks a push channel, or two outages in a month go unnoticed for more than a day according to the outage history (FR-13) |
| `submit_job` from named presets (D8, phase 2) | A titanix working-copy spec is accepted and phase 1 has run two weeks with zero `ssh_spawn` events while the cluster was `unavailable` |
| Working copies on titanix for submit, push and `tail_job_log` | D8 phase 2 starts |
| Serving `list_jobs` and `job_logs`, and any mirror of the laptop's job DB (D17) | Phase 2 submits from titanix fill its job DB, or the owner reverses D17 |
| An automated `cisternal-gateway check-plugin` command (C15) | A second plugin is proposed for the gateway |
| bathos on the gateway, with `BTH_MCP_REQUIRE_TOKEN=1` (A25) and read tools only | Phase 1 Task 8 passes and the owner asks for bathos remotely |
| Per-email rate limit and `audit summary` flags (C15) | A second person is added to `allowed_emails` |
| A gateway-side cache that answers cluster calls during an outage without asking the child (C11) | The audit shows more than 100 `cluster_auth_unavailable` results for one `outage_key` |
| Access service-token callers | A script or CI caller is needed, and praxia spike S16 has shown the token shape |
| A feed of ORCD's real maintenance calendar | A wrong `until` is seen twice in the outage history |

## Open Design Questions

| ID | Question | Alternatives | Status | Decision |
|----|----------|--------------|--------|----------|
| Q1 | May remote agents submit cluster jobs? | preset-only submits in phase 2; none; free-form | closed | D8: phase 2 preset submits, after the working-copy spec |
| Q2 | Where should the once-per-outage notice go? | phone push; email; ledger row; log only | closed | D7: phone push, deferred as debt; phase 1 keeps a readable record |
| Q3 | How are the secrets kept away from the CI runners? | dedicated account; InaccessiblePaths; shared account | closed | D5: dedicated account |
| Q4 | Which Engaging key does titanix use? | own key; copy of the laptop key | closed | D6: own key |
| Q5 | Which hostname, and are both clients live on day one? | a new `tools.` hostname with both clients; claude.ai first, Gemini later | closed | D16: tools.praxia.systems, both clients from the first deploy |
| Q6 | Should titanix see the laptop's job history? | no in phase 1; a read-only mirror on a timer | closed | D17: no mirror in phase 1 |

## Fixer Tasks

### Task 1: Gateway core: config, stdio children, allowlist, argument schemas, deny list, listener, health (FR-1, FR-3, FR-4, FR-7)

**Files**: `src/cisternal/gateway/__init__.py`, `src/cisternal/gateway/config.py`, `src/cisternal/gateway/server.py`, `src/cisternal/gateway/children.py`, `src/cisternal/gateway/args.py`, `src/cisternal/gateway/deny.py`, `pyproject.toml`, `tests/gateway/test_gateway_listen.py`, `tests/gateway/test_children.py`, `tests/gateway/test_allowlist_and_args.py`, `tests/gateway/test_health.py`, `tests/gateway/fixtures/toy_server.py`
**Gate**: `uv run pytest tests/gateway -q -k "listen or children or allowlist or health"` and `uv run pytest tests/test_registration_init.py -q -k fastmcp_free_import`
**Scope estimate**: ~500 LOC

1. Add a `cisternal-gateway` console script and a lazily imported `cisternal.gateway` package.
2. Parse `gateway.toml`: `[server] socket_path or host/port, hostname`, `[access] team_domain, audience, policy_ids, allowed_emails`, `remotes`, `[[plugins]] name, command, args, env`, and `[[plugins.tools]] name, risk, args` (each arg with a type and an enum or regex).
3. Mount each plugin with `create_proxy` and `mount(namespace=name)`, then add `Visibility(False, match_all=True)` and one `Visibility(True, names=...)` built from the allowlist. Turn spike S2's probe into a test using the toy server fixture, not real myxcel (C12).
4. Validate arguments in a middleware before forwarding. Refuse unknown arguments.
5. Listen on the unix socket, or on 127.0.0.1 with every other address refused. Auth is default-deny on every route except `/health`.
6. Run children with an empty working directory and restart them with backoff.

### Task 2: Access JWT middleware at parity with praxia-mcp-remote (FR-2)

**Files**: `src/cisternal/gateway/access.py`, `tests/gateway/test_access_jwt.py`, `tests/gateway/fixtures/jwks/`
**Gate**: `uv run pytest tests/gateway/test_access_jwt.py -q`
**Scope estimate**: ~300 LOC

1. Implement every FR-2 rule with joserfc, with a JWKS cache (1 h maximum age, 60 s refetch cooldown).
2. Add one test per rule, mirroring `access.rs` error reasons:
   - `missing_or_duplicate_host`, `host_mismatch`, `missing_or_duplicate_jwt`, `empty_jwt`;
   - `unsupported_alg` (none and HS256), `missing_kid`, `unknown_kid`, `invalid_signature_or_claims` (each missing required claim, wrong `iss`, wrong `aud`);
   - `expired`, `not_before_future`, `iat_future`, `lifetime_exceeded` (also `exp < iat`, and time left above 3660 s);
   - `both_identity_claims`, `missing_identity_claim`, `service_token_not_enabled`, `invalid_token_type`, `invalid_email` (empty, whitespace), `policy_id_mismatch`, `missing_sub`;
   - the 403 for a valid JWT whose email is not allowed, and the 503 for a cold cache with a failed fetch.
3. Never log the token.

### Task 3: Audit and concurrency limits (FR-5, FR-6)

**Files**: `src/cisternal/gateway/audit.py`, `src/cisternal/gateway/limits.py`, `tests/gateway/test_audit.py`, `tests/gateway/test_limits.py`
**Gate**: `uv run pytest tests/gateway -q -k "audit or limits"`
**Scope estimate**: ~150 LOC

1. Write the JSONL audit (0600) with the fixed `outcome` set. A child result with an `error` field is `tool_error`, never `ok`.
2. Add the total and per-plugin `cluster_read` concurrency caps.

### Task 4: myxcel remote mode: shim, cluster check at the choke point, outage record, structured errors (FR-8, FR-9, FR-10, FR-13)

This task runs in the myxcel repo, in its own worktree and PR. Paths are relative to the myxcel repo.

**Files**: `src/myxcel/remote_mode.py`, `src/myxcel/remote_mode_shim.sh`, `src/myxcel/ssh_policy.py`, `src/myxcel/jobs_db.py`, `src/myxcel/tools.py`, `src/myxcel/mcp_server.py`, `src/myxcel/connect.py`, `src/myxcel/cli.py`, `tests/test_remote_mode_shim_real_ssh.py`, `tests/test_remote_mode_ssh_callers.py`, `tests/test_remote_mode_shim_args.py`, `tests/test_remote_mode_job_ids.py`, `tests/test_remote_mode_event_loop.py`, `tests/test_remote_mode_cluster_check.py`, `tests/test_remote_mode_errors.py`, `tests/test_remote_mode_outage_drill.py`, `tests/test_remote_outage_record.py`
**Gate**: `uv run pytest tests/test_remote_mode_shim_real_ssh.py tests/test_remote_mode_ssh_callers.py tests/test_remote_mode_cluster_check.py tests/test_remote_mode_errors.py tests/test_remote_mode_outage_drill.py tests/test_remote_outage_record.py tests/test_remote_mode_shim_args.py tests/test_remote_mode_job_ids.py tests/test_remote_mode_event_loop.py -q` (in the myxcel worktree)
**Scope estimate**: ~550 LOC

1. Add `serve --remote-mode`. At start-up, write the shim (from package data, based on `.praxia/spikes/261216_remote-tool-host/S6/shim_ssh` without the spike-only `-F` line, but scanning for `-G`, `-O` and `-V` only before the host argument and writing the FR-8 JSON spawn log) into a 0700 runtime directory, chmod it 0700, check `MYXCEL_REAL_SSH` exists, and put the directory first on `PATH`.
2. Add `cluster_check(remote)` with the FR-9 order and the 10 s cached socket result, and call it inside `run_ssh` and `async_run_ssh` when remote mode is on. In remote mode, refuse a `slurm_id` that is not all digits before `_coerce_slurm_master_id` (`tools.py:428`) or any other `int()` sees it. Sort failures with `is_strict_ssh_auth_failure`, the mux and proxy markers, and timeouts. Set `AUTH_HALTED`, `control_master_down` or `degraded` to match.
3. Add the `remote_outage` and outage-history tables, plus `myxcel remote outages`, `remote hold` and `remote release`.
4. Add the served-tool wrapper that runs the check before and after each tool and returns the FR-10 dict. In remote mode `job_status` always asks SLURM live.
5. In `connect.reconnect`, pass `-o ControlMaster=auto` explicitly, so the owner's login still makes a master under `ControlMaster no` in ssh config.
6. Write the tests:
   - The real-ssh test turns spikes S6 and S7 into tests: a loopback sshd and a live master, then a ProxyJump config with no master and a listener counting `accept()`, with a no-shim positive control. Skip with a reason if `sshd` is missing.
   - The caller test walks the AST of `src/myxcel` and fails if any `"ssh"` or `"rsync"` argv appears outside an allowlist of functions (`build_ssh_argv`, `log_pull`, `_get_control_path`, `_get_hostport`, `socket_state`, `reconnect`, and the not-served CLI and worktree paths).
   - The drill test points `MYXCEL_REAL_SSH` at a recording fake and `MYXCEL_SSH_SPAWN_LOG` at a temp file. It makes 50 real calls against a dead socket, expects one `outage_key` and no non-passthrough lines in the spawn log. Its positive control marks the socket alive, makes one `job_status` call, and expects exactly one non-passthrough line (N4). A further case changes the reason mid-outage and expects the same `outage_key` with two entries in `reasons` (N3).
   - The shim argument test checks that `ssh engaging squeue -G` and `ssh -o ControlPath=/x engaging true` get the added options, and that `ssh -O check engaging` and `ssh -o X=y -G engaging` pass through (N6).
   - The job-id test checks that remote mode refuses `slurm_id` values `"123_4"`, `"1_000"` and `" 12"` with a `bad_argument`-style error before any `int()` runs, and accepts `"12345"` (N2).
   - The event-loop test calls the sync `run_ssh` check inside `asyncio.to_thread` while a concurrent coroutine ticks every 10 ms, and asserts no tick gap over 100 ms (N7).

### Task 5: Maintenance window start time and timezone, `cluster_status` and `queue`, profile-name check (FR-11, FR-12)

This task runs in the myxcel repo, in its own worktree and PR, after Task 4.

**Files**: `src/myxcel/config.py`, `src/myxcel/connect.py`, `src/myxcel/submit.py`, `src/myxcel/tools.py`, `tests/test_maintenance_windows_start_tz.py`, `tests/test_cluster_status_and_queue_tools.py`
**Gate**: `uv run pytest tests/test_maintenance_windows_start_tz.py tests/test_cluster_status_and_queue_tools.py -q` (in the myxcel worktree)
**Scope estimate**: ~250 LOC

1. Parse optional `start` and `timezone`. With `timezone` set, use aware times in every window function and in their callers (`maintenance_schedule`, the CLI command, `maintenance_overlap_warnings`).
2. Warn at load time for a window with `duration_hours` of 0. Make `load_profile` refuse names outside `^[A-Za-z0-9_-]+$`.
3. Add `cluster_status(remote)` (no paths, no ssh to the host) and `queue(remote)` in the `myxcel-mcp` registry.
4. Turn spike S1's probe into a test showing that a Monday window with `start` and a duration is active inside its hours.

### Task 6: Phase-1 myxcel profile and the adoption contract doc (FR-14, FR-15)

**Files**: `src/cisternal/gateway/profiles/myxcel.toml`, `tests/gateway/test_myxcel_profile.py`, `.praxia/docs/reference/261216_gateway-plugin-adoption.md`
**Gate**: `uv run pytest tests/gateway/test_myxcel_profile.py -q`
**Scope estimate**: ~100 LOC plus the doc

1. Ship the profile with exactly the four FR-14 tools, their argument schemas, `remotes = ["engaging"]`, the command `myxcel serve --remote-mode`, and a minimum myxcel version that contains Tasks 4 and 5.
2. The test parses the profile and checks the tool list, schemas and deny list without starting myxcel. The cross-repo run happens on titanix in Task 8 (C12).
3. Write the four-part adoption contract as a reference doc.

### Task 7: Units, permission and unit checks, owner runbook (FR-16)

**Files**: `src/cisternal/gateway/perms.py`, `src/cisternal/gateway/units/cisternal-gateway.service`, `src/cisternal/gateway/units/cloudflared-tools.service`, `tests/gateway/test_secret_perms.py`, `tests/gateway/test_units.py`, `tests/gateway/test_health.py` (the tunnel-origin `/health` cases), `.praxia/docs/reference/261216_titanix-tool-host-runbook.md`. No `cloudflared-config.yml` ships (r3.1).
**Gate**: `uv run pytest tests/gateway/test_secret_perms.py tests/gateway/test_units.py -q`
**Scope estimate**: ~200 LOC plus the runbook

1. Make the gateway refuse to start when a secret file can be read by group or others.
2. Ship the unit templates. Both units get `Restart=always`. The cloudflared unit uses `LoadCredential=tunnel-token:...` and `--token-file`. The route is set in the Zero Trust dashboard, not in a local file: hostname `tools.praxia.systems`, path `/mcp`, service = the gateway's unix socket (fallback `127.0.0.1` per FR-1). Whether the dashboard path is a regex and whether a unix-socket origin works for a remotely-managed tunnel are runbook checks (A40). The gateway enforces the rest: `/health` returns 404 to tunnel-origin requests (FR-7).
3. `test_units.py` runs `systemd-analyze --user verify` on copies of the units (binary paths pointed at an existing binary), skipping with a reason where systemd is absent or the sandbox blocks it. It also asserts `Restart=always`, the `LoadCredential=` token handling, that no unit passes the token in `Environment=` or argv, and that no unit contains a token-like literal. The profile and units must ship in the wheel (`[tool.setuptools.package-data]`), which `importlib.resources` checks.
4. Write the runbook in order, marking owner-only steps:
   - create the dedicated account with `sudo` (`useradd`, `loginctl enable-linger`), and confirm it is not in `sudo` or `docker`;
   - install cisternal from PyPI and myxcel from a wheel built at its release tag (myxcel is private and not on PyPI), both as uv tools at pinned versions;
   - create the account's `~/.config/myxcel/engaging.toml` with `remote`, `host`, `workspace` and `mount_root` (`myxcel/src/myxcel/config.py:382`), `no_mount = true`, and windows with `start`, `timezone` and `duration_hours`;
   - generate the titanix-only Engaging key and register it with ORCD;
   - write `~/.ssh/config` with `Host engaging`, `ControlMaster no`, the ControlPath, `ControlPersist` long enough for A16, and `ServerAliveInterval 15` with `ServerAliveCountMax 3`;
   - install cloudflared in `~/.local/bin`, create a dashboard-managed tunnel and save its token;
   - create the Access application for `tools.praxia.systems` (D16): one IdP, an exact-email Allow policy, and managed OAuth with dynamic client registration on (for claude.ai), plus the redirect `https://claude.ai/api/mcp/auth_callback`;
   - set up Gemini's fixed client, following praxia S15 (`praxia/.praxia/docs/specs/261201_remote-praxia-mcp-server.md:575`). In Gemini, add a custom connector with the URL `https://tools.praxia.systems/mcp`, then open "Show more" and copy Gemini's user-bound redirect URI. Add that exact URI to the Access application's allowed redirects. From the owner's own terminal, register a client at `https://<team>.cloudflareaccess.com/cdn-cgi/access/oauth/registration` with that redirect URI and `token_endpoint_auth_method` set to `client_secret_post`. Enter the client id and secret in Gemini's fallback fields. The registration output contains the client secret: never paste it into an agent session, and rotate the secret if it is ever exposed;
   - log in as the account, open tmux, run `myxcel reconnect engaging` and approve Duo;
   - enable both units.

5. External check (runbook step 13): an Access-signed-in browser opening `https://tools.praxia.systems/health` gets a 404, not the health JSON. An unauthenticated request proves only that Access intercepts it.

### Task 8: Owner deploy and live checks, after the ledger deploy (FR-16, FR-17)

**Files**: `.praxia/docs/reference/261216_titanix-tool-host-runbook.md`
**Gate**: `jq -s '[.[] | select(.tool=="myxcel_job_status" and .outcome=="ok") | .client] | unique' "$XDG_STATE_HOME/cisternal-gateway/audit.jsonl"` prints `["claude","gemini"]`, run as the dedicated account
**Scope estimate**: owner time, about 3 hours

1. Wait for the praxia ledger server's first deploy (D1).
2. Account precondition gate (D5). Every check must pass before anything else. "Runner users" means the users of the four CI runner units (today all `solab`, A29), listed with `systemctl --user show -p User` or `ps -o user= -p <pid>`.
   - `id -nG praxia-tools` lists neither `sudo` nor `docker`;
   - `stat -c %a ~praxia-tools` prints `700`;
   - `sudo -u solab test -r ~praxia-tools/.ssh/engaging_titanix` fails;
   - for `solab` and each runner user, `sudo -l -U <user>` shows no rule that lets it run commands as `praxia-tools` (no `(praxia-tools)`, `(ALL)` or `(ALL : ALL)` runas entry). The owner's own sudo rule needs a password, which an agent does not have (A29);
   - for `solab` and each runner user, `comm -12 <(id -G <user> | tr ' ' '\n' | sort) <(id -G praxia-tools | tr ' ' '\n' | sort)` prints nothing, so no group is shared;
   - `pgrep -u praxia-tools -f jobwatch` prints nothing.
3. Check `timedatectl show -p NTPSynchronized` prints `yes`. Run the S9 and S7 probes as the account on loopback, which answers A41. Answer A20 by creating the second Access application.
4. Connect claude.ai and Gemini. Have each call `myxcel_cluster_status`, then `myxcel_queue`, then `myxcel_job_status` for a real job id. Repeat the Gemini call after 24 hours.
5. Outage drill: point a drill profile at a dead ControlPath and call `myxcel_job_status` 20 times through the gateway. Confirm that the audit shows `tool_error` with `cluster_auth_unavailable` and one `outage_key`, that `myxcel remote outages` lists one record, and that `$XDG_STATE_HOME/myxcel/ssh_spawn.jsonl` gains no non-passthrough line during the drill. It must also gain exactly one after a single call made while the cluster is `available`.
6. Record A15 to A19 as observed and update this spec's Assumptions.

## Diagram

```mermaid
flowchart LR
  C1[claude.ai or Claude desktop] --> AX
  C2[Gemini web app with owner-registered client] --> AX
  AX[Cloudflare Access app on its own hostname, FR-2] --> TN[cloudflared tunnel, outbound from titanix, FR-16]
  TN --> GW[Gateway under its own account: JWT check, allowlist, argument check, audit, FR-1 to FR-7]
  GW --> MX[myxcel child in remote mode, ssh shim, FR-8]
  MX --> GT{Cluster check at run_ssh: owner hold, then is the socket alive? FR-9}
  GT -- available --> CM[Existing ControlMaster to Engaging, mux-only, FR-8]
  GT -- unavailable --> ER[Structured error with retry time, no ssh, FR-10]
  ER --> OR[Outage record the owner and agents can read, FR-13]
  OW[Owner in a terminal: Duo about weekly] --> CM
```

## Review response r2

Review: `praxia/.praxia/subagent_outputs/dsp_7af6c4491aa922fb.2.md` (NEEDS_WORK).

| C-id | Disposition | What changed (section) |
|------|-------------|------------------------|
| C1 | accepted | D5 dedicated account with a Task 8 precondition gate; token through `LoadCredential=` (A39); `ControlMaster no` in the account's ssh config with an explicit `-o ControlMaster=auto` in `reconnect` (FR-16, Task 4 step 5, Task 7, Task 8 step 2, Risks) |
| C2 | accepted | Persisted `remote_outage` row with `first_seen`; `outage_key` built from it; drill test makes 50 real calls (FR-13, FR-10, Task 4) |
| C3 | accepted | Spike S7 (real ssh, ProxyJump and ControlMaster auto config, accept counter, positive control); shim uses `MYXCEL_REAL_SSH` by absolute path and is written at start-up rather than relying on a wheel exec bit; real-ssh gate test (FR-8, A35, A41, Task 4) |
| C4 | accepted | Check moved to the `run_ssh`/`async_run_ssh` choke point; `_attach_task_detail` named; before-and-after wrapper so hidden errors become FR-10; A32 marked refuted, A36 added; AST caller test (FR-9, FR-10, Task 4) |
| C5 | accepted | Fixed check order; an alive socket clears a halt; strict classifier for auth; mux and timeout failures no longer halt (FR-9, A37) |
| C6 | accepted | Spike S6 verifies A5 against a loopback sshd; r1's fallback removed; with no possible login, the check-then-call race costs no login attempt (D13, Risks) |
| C7 | accepted | ServerAlive keepalives on titanix (spike S8: master gone in 4 s at 1 s x 3); timeouts set `degraded` / `cluster_unreachable` (FR-9, FR-16, A42) |
| C8 | accepted | Every access.rs check listed, with one test per reason; auth default-deny with `/health` as the only exception (FR-1, FR-2, A23, Task 2) |
| C9 | accepted | Per-tool argument schemas and a `remotes` allowlist in the gateway; `load_profile` name check (FR-4, FR-12, A38, Task 5) |
| C10 | accepted | `notify_command` removed per D7; push deferred with a trigger (FR-13, Deferred) |
| C11 | partly | `cluster_status` polling allowed once a minute; `retry_after_s` 300 when the owner must act; owner `hold` added (FR-10, FR-13). Rebuttal on the gateway-side cache: during an outage a call costs only a local check and cannot open a connection (S4, S6, S7), so the cache is deferred with a trigger |
| C12 | accepted | Gateway tests use a toy child; the myxcel profile test does not start myxcel; the cross-repo run moves to Task 8; profile pins a minimum myxcel version (Tasks 1, 6, 8) |
| C13 | partly | Fixed `outcome` enum, with `error` results never `ok` (FR-5). Rebuttal on user-agent spoofing: the client family is success evidence only and never grants access; identity comes from the JWT, and Task 8 has the owner confirm each app by hand |
| C14 | accepted | Risks rows for cloudflared or titanix down, Access outage, Gemini refresh and clock drift; cgroup kill of children (FR-3); aware-time callers (FR-11) |
| C15 | accepted | Deferred: per-email rate limit, audit flags, automated `check-plugin`, bathos adoption table (FR-6, FR-15, Deferred) |
| C16 | accepted | `socket_status_tool` dropped; `cluster_status` returns no paths; unix-socket origin with a loopback fallback (A40) (FR-1, FR-12, FR-14) |
| C17 | accepted | In remote mode `job_status` always asks SLURM live; Task 8 gate checks that no jobwatch runs under the account (FR-10, FR-16, Task 8) |
| C18 | accepted | `test_units.py`: `systemd-analyze verify`, `/mcp`-only ingress with a 404 catch-all, no token in env or argv; Q2 and Q3 closed by D7 and D5 (Task 7, Open Design Questions) |

Counts: 16 accepted, 2 partly, 0 rebutted.

## Review response r3

Review: `praxia/.praxia/subagent_outputs/dsp_90724687f48c02d9.1.md` (round 2, no blockers).

| Item | Disposition | What changed (section) |
|------|-------------|------------------------|
| C1 gap | accepted | Task 8 step 2 adds `sudo -l -U` (no runas rule to `praxia-tools`) and a shared-group check, for `solab` and each CI runner user |
| N1 | accepted | The live socket is the truth. FR-9 order: owner hold, then the socket (alive overrides a window and `degraded`), then window, `degraded`, halt or `control_master_down` as the reason; the window only supplies `until`; the owner's `reconnect` clears `degraded` (FR-9, A12, Risks) |
| N2 | accepted | Array task ids refused in phase 1: `slurm_id` is `^[0-9]{1,10}$` at the gateway, and remote mode refuses non-digit ids before `int()` (`tools.py:428`); new job-id test (FR-4, Task 4, FR-10 acceptance) |
| N3 | accepted | `outage_key` is `<remote>:<first_seen>`; `reason` is reported on its own; a reason change updates `reason` and appends to the row's `reasons` list, which moves to the history table on clear; drill case added (FR-10, FR-13, Task 4) |
| N4 | accepted | Spawn log named: `$MYXCEL_SSH_SPAWN_LOG`, set to `$XDG_STATE_HOME/myxcel/ssh_spawn.jsonl`, one JSON line per spawn; the drill and Task 8 add a positive control of one line for one call while `available` (FR-8, Task 4, Task 8) |
| N5 | accepted | The audit field is named `client` (FR-5, FR-17) |
| N6 | accepted | The shim honours `-G`, `-O` and `-V` only among options before the host argument; new shim argument test (FR-8, Task 4) |
| N7 | accepted | Async paths await `socket_state`; sync `run_ssh` callers already run under `asyncio.to_thread` (`tools.py:230`, `:243`, `:323`); a 10 s per-remote cache; event-loop test (FR-9, Task 4) |
| N8 | accepted | S6's record cannot be edited after it ran, so spike S9 re-ran S6's probe with `/usr/bin/grep -cF` counts. Same result: 1 connection after the master, after three shim calls and rsync, and at the end. A5 cites S6 and S9; Task 8 re-runs S9 (A5) |
| Q5 | closed | D16: `tools.praxia.systems` with its own Access app; claude.ai and Gemini from the first deploy; Gemini fixed-client steps in the Task 7 runbook, registration output never pasted into an agent session |
| Q6 | closed | D17: no mirror of the laptop's job DB in phase 1 (Deferred row updated) |

Counts: 9 review items accepted, 0 rebutted; 2 open questions closed by owner answers.

## Revision log

- r0: Initial draft. Spikes S1 to S4 run on 2026-12-16.
- r1: Self-review. Renamed the breaker states to `available` and `unavailable`. Added the ssh shim after finding the rsync path (spike S5). Dropped `list_jobs` and `job_logs` and added `queue`. Moved the myxcel tasks to their own repo. Added the owner decisions table.
- r2: Answered adversarial review C1 to C18 (see "Review response r2"). Recorded owner decisions D5 (dedicated account), D6 (own key), D7 (no push in phase 1; debt) and D8 (phase 2 preset submits), and renumbered the design decisions to D9 to D15. Ran spikes S6 (A5 verified against a loopback sshd), S7 (no connection under ProxyJump through the shim, with a positive control) and S8 (a hung master exits under keepalives). A32 refuted and replaced by A36. Trimmed phase 1 per C15. Closed Q1 to Q4.
- r3: Closed round-2 warnings N1 to N8 and the C1 sudo and group gap with line edits (see "Review response r3"). The live socket now overrides a window and a `degraded` mark; `outage_key` drops the reason; array task ids are refused in phase 1; the spawn log, the audit `client` field and the shim option scan are named; ran spike S9 (S6 re-counted with `grep -cF`, same result). Recorded owner decisions D16 (tools.praxia.systems, both clients from day one) and D17 (no job-history mirror), closing Q5 and Q6.
- r3.1 (2026-12-16): Cloudflare's docs state that `--token-file` is for remotely-managed tunnels only (requires cloudflared 2025.4.0 or later), and that a local config file is for locally-managed tunnels only. A dashboard-managed token tunnel therefore ignores a local ingress file, so `cloudflared-config.yml` is dropped. The `/mcp` route moves to the dashboard (Task 7 step 2), and the gateway enforces the health rule itself: `/health` returns 404 for a configured public Host or any `Cf-*` header (FR-7, FR-16, Task 7). The runbook checks the dashboard path semantics and unix-socket origin (A40) and the external `/health` result. The `[secrets]` config table names the token and key paths for the start-up mode check (FR-16).
- r3.2 (2026-12-16): The gateway unit sets `Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin`, because the child myxcel is started by name and a user manager's default PATH lacks `~/.local/bin`. The child inherits the gateway's PATH (checked by a test), so the unit's value reaches it. A secret omitted from `[secrets]` is logged as a warning at start-up. The runbook now enters the account with `machinectl`, runs every account step as the owner, creates config directories before writing, repeats the key and token readability checks after the steps that create them, copies the units and the profile from the installed wheel, and gives the LoadCredential fallback. Gemini connects in step 13, not step 9.
- r3.3 (2026-12-16): Security review fixes (review dsp_dd38a085d008b6e8.1). M1: a child tool that raises is audited `tool_error`, never `ok`, with `unspecified` when it has no code. S1: Visibility enables tools only, and prompts and resources are refused at the gateway (FR-4). S2: `[limits] call_timeout_s`, default 90, bounds each child call (FR-6). S3: the `gateway` extra pins fastmcp and mcp; the core `fastmcp>=4` bound is unchanged; the gateway refuses to start if a private member it reads is missing (`compat.py`, FR-3, Risks). S6: the MCP app is stateless (FR-1). Also: the team domain is normalised for the issuer and the certificate URL; a deeply nested JWT header is `malformed_jwt_header`; the socket is 0600 after bind; the gateway unit sets `RestartPreventExitStatus=2`, and the runbook restarts the unit by hand after a config fix; the health rule is checked locally with a public Host. Not done: `_meta` and the other request fields the proxy forwards (`input_responses`, `request_state`) are read from the request context by fastmcp's proxy, not from the middleware message, so the middleware cannot strip them without changing the proxy.
- r3.3 (2026-12-16): The runbook no longer installs myxcel by name from PyPI. myxcel is private and unpublished, so the step would fail, and the name could be claimed by someone else. The owner builds the wheel at the release tag and checks its sha256.
