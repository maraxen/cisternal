---
title: Shared remote tool host on titanix behind Cloudflare Access, with a myxcel remote mode
description: One gateway on titanix serves an allowlisted subset of cisternal-plugin MCP tools (myxcel first, bathos next) to claude.ai, Claude desktop and the Gemini web app through Cloudflare Access and a cloudflared tunnel; myxcel gains a remote mode that never opens an ssh login while cluster auth is down.
status: draft
date: '261216'
task_id: 261216_remote-tool-host
---

# Spec: shared remote tool host on titanix

## Goal

Agents running in claude.ai, Claude desktop and the Gemini web app should be able to call a chosen
subset of cisternal-plugin MCP tools. myxcel's read-only cluster tools come first and bathos follows.
The tools run on titanix, the always-on lab workstation that already holds the repos and already
relays ssh to Engaging. A single gateway process on titanix listens only on loopback. A cloudflared
tunnel that titanix opens outbound reaches it, and a Cloudflare Access application with its own
hostname guards the tunnel. The gateway checks the Access identity on every request, shows only the
tools on its allowlist, and runs each plugin's MCP server as its own child process. myxcel gets a
remote mode for this host. In remote mode it notices when cluster auth is down (a dead
ControlMaster, the Monday session recycle, monthly maintenance), answers agents with a structured
error that tells them when to come back, and opens no ssh login while auth is down. The owner hears
about each outage once. This work follows the praxia remote ledger deploy (Lane B and Lane C in the
praxia repo) and must not delay it.

## Non-goals

- No remote write to the cluster in phase 1: no `submit_job`, `cancel_job`, push, pull, sync, mount, rsync, warmify or snapshot tools. Phase 2 `submit_job` is open question Q1.
- No remote `reconnect`, ever. Duo approval and ControlMaster start-up stay with the owner in a terminal.
- No arbitrary shell, file read or file write tool on the gateway.
- No working copies or repo sync on titanix for remote use in phase 1. Tools that need a project tree (`tail_job_log`, push, submit) wait for phase 2 (see Deferred).
- No Access service tokens for tool calls (D8), and no second login system: Access is the only authentication.
- No change to the praxia remote ledger server (`praxia-mcp-remote`), its Access application or its deploy plan.
- No multi-user tenancy. The allowlist of people is the owner's email address.
- No plugin other than myxcel is served in phase 1. bathos is phase 2 (see the adoption table in FR-15).

## Functional requirements

- FR-1: cisternal ships a gateway command, `cisternal-gateway serve`, that serves MCP over streamable HTTP on a loopback address only.
  It binds `127.0.0.1` (or `::1`) at the path `/mcp` and exits with an error if the configured host is any other address. The tunnel is the only route in from outside. The gateway module is imported lazily, so `import cisternal` stays FastMCP-free (the `test_fastmcp_free_import` rule from spec 261211).
- FR-2: The gateway accepts a request on `/mcp` only when it carries one valid Cloudflare Access person JWT for an allowed email.
  It reads the single `Cf-Access-Jwt-Assertion` header and applies the same rules as `praxia-mcp-remote` (`praxia/crates/praxia-mcp-remote/src/auth/access.rs:139-189`, `:337-416`): the `Host` header equals the configured hostname, `alg` is RS256 with a known `kid`, the signature checks against the team JWKS (cached up to 1 hour, refetched at most once a minute), `iss` and `aud` match, there is 60 s of clock skew, `exp - iat` is at most 3600 s and `iat` is at most 1800 s old, `type` is `app`, and the optional `policy_id` allowlist applies. The identity is the `email` claim, lower-cased with no plus-address folding, and it must appear in the gateway's `allowed_emails` list. A token with a `common_name` claim (an Access service token) is refused (D8). The `Authorization` header and `cf-access-authenticated-user-email` are ignored. Failures answer 401 for a bad JWT, 403 for a valid JWT whose email is not allowed, and 503 when keys cannot be fetched and the cache is older than an hour.
- FR-3: The gateway starts each enabled plugin's MCP server as a stdio child process and serves its tools under the plugin's name as a prefix.
  The command, arguments and extra environment come from the gateway config. A myxcel tool appears as `myxcel_job_status`. Each child starts with its working directory set to an empty directory owned by the gateway, so a stray `Path.cwd()` in a plugin finds nothing. Plugins open no network port of their own (D6).
- FR-4: The gateway serves only the tools that its config lists, each with a declared risk class, and treats every other tool as unknown.
  The risk classes are `read` (local state only), `cluster_read` (may run read-only commands over ssh), `write` and `cluster_write`. Phase 1 accepts only `read` and `cluster_read`. The gateway also carries a built-in deny list that config cannot override: myxcel `reconnect`, `mount_project`, `umount_project`, `remount_project`, `push_project`, `pull_project`, `pull_path`, `sync_project`, every `rsync_*`, `warmify*` and `snapshot_*` tool, `cancel_job`, `forget_job` and `register_job`. The gateway refuses to start if its config lists a denied tool or a tool whose risk class is above the phase limit. A call to a tool that is not served returns "Unknown tool" and never reaches the child (verified in spike S2).
- FR-5: The gateway writes one audit line per tool call.
  Each line records time, email, JWT `sub`, client family (`claude`, `gemini` or `other`, from the user agent), tool, outcome, duration, the error `code` if any, and an `outage_key` if any. It never records the JWT, other headers or argument values beyond the declared id fields (`remote`, `slurm_id`, `job_id`). The file is JSONL at `$XDG_STATE_HOME/cisternal-gateway/audit.jsonl`, mode 0600. `cisternal-gateway audit summary --since <dur>` prints counts by tool, client family and outcome.
- FR-6: The gateway limits call rates.
  The limits are 30 calls a minute per email, at most 4 calls in flight in total, and at most 1 `cluster_read` call in flight per plugin. A call over a limit gets a structured `rate_limited` error with `retry_after_s`.
- FR-7: The gateway answers a health check on loopback.
  `GET /health` returns 200 with each child's state (`running`, `exited` with its exit code, `restarting`). The tunnel ingress routes only `/mcp`, so `/health` cannot be reached from outside. A child that exits is restarted with backoff (1 s doubling to 5 min). While it is down, its tools answer `plugin_unavailable` with `retry_after_s`.
- FR-8: myxcel gains a remote mode in which every ssh call can only ride an existing ControlMaster and can never open a new login.
  `myxcel serve --remote-mode` (or `MYXCEL_REMOTE_MODE=1`) puts a small `ssh` shim first on the server's `PATH`. The shim passes `-G` and `-O` calls through unchanged. To every other call it adds `-o BatchMode=yes -o ControlMaster=no -o ProxyCommand=false` ahead of the caller's own options (ssh keeps the first value it sees), and it logs an event of kind `ssh_spawn` so a drill can count spawns. The shim covers every way myxcel's served tools start ssh: `ssh_policy.build_ssh_argv` (`myxcel/src/myxcel/ssh_policy.py:124-128`) and rsync's default remote shell in the `job_logs` log pull (`myxcel/src/myxcel/log_pull.py:315-335`), because rsync runs the first `ssh` on `PATH` (spike S5). When the master is dead, ssh fails locally with exit 255 and opens no TCP connection (spike S4, for both `ControlMaster=no` and `auto`).
- FR-9: Before any ssh in remote mode, myxcel runs a cluster check and refuses without ssh unless cluster auth is known to be up.
  The check needs no network. It reports the cluster `available` only when all three tests pass: (1) the remote has no `AUTH_HALTED` row (`myxcel/src/myxcel/jobwatch.py:247-266`); (2) no maintenance window for the remote is active; (3) `socket_state` reports `alive`. That last test runs only `ssh -O check` against the local socket and opens no connection to the host (spike S3; `myxcel/src/myxcel/connect.py:753-790`). In every other case the cluster is `unavailable`. In remote mode, any `SshAuthError` or mux failure records `AUTH_HALTED` for the remote. The existing live-lookup path only reads that state and never sets it (`myxcel/src/myxcel/tools.py:302-320`), and the pending-detail squeue reads neither (`tools.py:94-102`). Both now go through the check. The check clears `AUTH_HALTED` only when it sees an alive socket, which is the rule `reconnect` already follows (`connect.py:332-342`).
- FR-10: When the cluster check says `unavailable`, a myxcel tool returns a structured error that tells the agent to stop and when to try again.
  The error is a dict with these fields: `error: "cluster_auth_unavailable"`, `remote`, `reason` (one of `control_master_down`, `auth_halted`, `maintenance_window`), `since` (ISO time), `until` (the window's end for `maintenance_window`, otherwise null), `retry_after_s` (seconds to `until`, or 3600 when the owner must act), `owner_action` (for example "owner runs `myxcel reconnect engaging` on titanix and approves Duo"), `outage_key` (`<remote>:<reason>:<since>`), and `agent_instruction`: "Do not call cluster tools for this remote again before retry_after_s. Tell the user the cluster needs the owner." The tool description of every served `cluster_read` tool repeats that instruction.
- FR-11: myxcel maintenance windows can carry a start time, a timezone and a duration, so the Monday recycle can be active.
  Today the Monday "weekly auth renewal" window has no `duration_hours`, so it parses as 0.0 and is never reported active (spike S1, `connect.py:641-642`). All windows also start at midnight in the host's local time (`connect.py:607-613`). Windows gain optional `start = "HH:MM"` and `timezone = "America/New_York"` fields. The old behaviour stays when they are absent. Loading a profile logs a warning for a window whose `duration_hours` is 0. The owner sets real values in the titanix copy of `engaging.toml` (A15). Windows still come only from the owner's TOML (A12), so the socket check, not the calendar, is the source of truth. The calendar gives agents an `until`.
- FR-12: myxcel adds two tools for remote agents: `cluster_status`, which reports the cluster check without ssh, and `queue`, which lists the user's live SLURM jobs.
  `cluster_status(remote)` returns `{remote, cluster: "available" | "unavailable", reason, since, until, retry_after_s, next_windows}` and runs only the local tests in FR-9. Remote agents are told to call it before other cluster tools. `queue(remote)` returns the `(slurm_id, state)` pairs from `slurm.squeue_poll` (`myxcel/src/myxcel/slurm.py:3676-3713`, one `squeue -u $USER` over ssh) after the cluster check passes. It answers "what is running on Engaging" without the laptop's job history (D10).
- FR-13: The gateway notifies the owner once per outage, not once per call.
  When a child's result carries an `outage_key` the gateway has not seen, the gateway runs the configured `notify_command` once with the key, remote, reason and `owner_action` as arguments. It keeps the key in `$XDG_STATE_HOME/cisternal-gateway/outages.json` and suppresses repeats. The latch for a remote clears after the first successful `cluster_read` call to it. Without a `notify_command`, the gateway logs the outage at warning level and nothing else (Q2 picks the channel).
- FR-14: Phase 1 serves these myxcel tools and no others.

  | Served name | myxcel tool | Risk class | ssh? | Notes |
  |---|---|---|---|---|
  | `myxcel_cluster_status` | `cluster_status` (new, FR-12) | read | no | The first call an agent makes |
  | `myxcel_maintenance_schedule` | `maintenance_schedule` | read | no | Owner-written windows (A12) |
  | `myxcel_socket_status_tool` | `socket_status_tool` | read | no (local `ssh -O check` only) | |
  | `myxcel_queue` | `queue` (new, FR-12) | cluster_read | yes, after the cluster check | The user's live jobs on the remote |
  | `myxcel_job_status` | `job_status` | cluster_read | yes, after the cluster check | On a DB miss with `remote` and `slurm_id` it asks SLURM live (A6) |

  Phase 1 does not serve `list_jobs` or `job_logs`. Both read only the host's own job DB, and nothing registers jobs on titanix in phase 1, so they would always come back empty (A7, D10). It also does not serve `tail_job_log`, which needs a project working copy, `submit_job` (phase 2, Q1), `list_presets`, which is useful only with submit, or anything on the FR-4 deny list.
- FR-15: A plugin can be served only when it meets the adoption contract, which `cisternal-gateway check-plugin <name>` tests.
  The check starts the plugin as a stdio child with an empty working directory and no MCP roots. It fails when any of these is missing: (a) the server runs over stdio from one command; (b) every tool the plugin offers to the gateway declares a risk class in the plugin's `gateway.toml` fragment; (c) `cisternal.registration.cwd_lint.audit_mcp_cwd_usage` (`src/cisternal/registration/cwd_lint.py:317`) reports no bare `Path.cwd()` in the served tools; (d) workspace-dependent tools take an explicit `project_root` and resolve it with `cisternal.resolve_workspace_root` per spec 261211. With no roots, the middleware binds `roots_unavailable` and fails closed. (e) Write tools that rely on a stdio exemption have it turned off; for bathos that means `BTH_MCP_REQUIRE_TOKEN=1` (A25). (f) Any tool that can reach a cluster runs a cluster check like FR-9 first.

  | Plugin | Served | Why |
  |---|---|---|
  | myxcel | phase 1 (FR-14) | Needs only titanix-side config and a ControlMaster |
  | bathos | phase 2, read tools only | Catalog DB and runs live on the host that ran them; needs `BTH_MCP_REQUIRE_TOKEN=1` and synced trees for anything beyond catalog reads |
  | maraxiom, jaxlint, contemplex, alynxr, xtrax | later | Need working trees on titanix or cluster access; transport of jaxlint and xtrax not read |
  | gemini-notebook-mcp | not planned | Holds Google session cookies; its own guide says tunnel deployment is unsupported |
  | affigit, cisternal, demistify, naurmalade | n/a | No MCP server |
- FR-16: The titanix deployment runs as two systemd user units and keeps every secret in owner-only files.
  `cisternal-gateway.service` and `cloudflared-tools.service` run under `solab` with lingering on. The gateway refuses to start if its config file, the tunnel token file or the Engaging key is readable by group or others. The secrets and their homes are listed under D11. Agents never handle a credential. Every step that creates or moves a secret is an owner step in the runbook (Task 7).
- FR-17: Once deployed, the gateway shows one successful call to `myxcel_job_status` from a claude.ai session and one from the Gemini web app.
  The audit summary (FR-5) is the evidence. An outage drill on the live host shows zero TCP connections to Engaging while the cluster is `unavailable`.

## Acceptance

- [FR-1] `uv run pytest tests/gateway/test_gateway_bind.py -q`
- [FR-1] `uv run pytest tests/test_registration_init.py -q -k fastmcp_free_import`
- [FR-2] `uv run pytest tests/gateway/test_access_jwt.py -q`
- [FR-3] `uv run pytest tests/gateway/test_children.py -q`
- [FR-4] `uv run pytest tests/gateway/test_allowlist.py -q`
- [FR-5] `uv run pytest tests/gateway/test_audit.py -q`
- [FR-6] `uv run pytest tests/gateway/test_limits.py -q`
- [FR-7] `uv run pytest tests/gateway/test_health.py -q`
- [FR-8] `uv run --directory "$HOME/projects/myxcel" pytest tests/test_remote_mode_ssh.py tests/test_remote_mode_outage_drill.py -q`
- [FR-9] `uv run --directory "$HOME/projects/myxcel" pytest tests/test_remote_mode_cluster_check.py -q`
- [FR-10] `uv run --directory "$HOME/projects/myxcel" pytest tests/test_remote_mode_errors.py -q`
- [FR-11] `uv run --directory "$HOME/projects/myxcel" pytest tests/test_maintenance_windows_start_tz.py -q`
- [FR-12] `uv run --directory "$HOME/projects/myxcel" pytest tests/test_cluster_status_and_queue_tools.py -q`
- [FR-13] `uv run pytest tests/gateway/test_outage_notify.py -q`
- [FR-14] `uv run pytest tests/gateway/test_myxcel_profile.py -q`
- [FR-15] `uv run cisternal-gateway check-plugin myxcel --config tests/gateway/fixtures/gateway.toml`
- [FR-16] `uv run pytest tests/gateway/test_secret_perms.py -q`
- [FR-17] `cisternal-gateway audit summary --since 7d --tool myxcel_job_status --require-clients claude,gemini --require-outcome ok`

## Assumptions

`read:` paths that start with `myxcel/`, `bathos/` or `praxia/` are relative to `~/projects`. Other
paths are relative to this repo. The praxia spec lines are from `origin/main` at `567c9b279`.

| id | text | load_bearing | status | evidence |
|----|------|--------------|--------|----------|
| A1 | A maintenance window with no duration_hours, like the Monday auth renewal in engaging.toml, is never reported as active by active_maintenance_windows. | yes | verified | spike: S1 |
| A2 | A FastMCP 4.0.10 gateway can proxy a stdio MCP child under a namespace, list only the allowlisted tools, and refuse a call to a tool outside the allowlist without running it. | yes | verified | spike: S2 |
| A3 | ssh -O check against a control socket that no master is listening on exits non-zero without opening a new connection to the host. | yes | verified | spike: S3 |
| A4 | An ssh call with ProxyCommand set to false and a dead control socket fails without opening a TCP connection to the host. | yes | verified | spike: S4 |
| A5 | With a live ControlMaster, an ssh call with ProxyCommand set to false reuses the master and runs the command. | yes | unverified | deferred: needs a live master on titanix, which needs the owner's Duo approval; Task 8 checks it before anything is served |
| A6 | job_status with remote and slurm_id falls back to a live SLURM lookup when the job is not in the local events DB. | yes | verified | read: myxcel/src/myxcel/tools.py:438-442 |
| A7 | list_jobs and job_logs read only the host's events DB, so on titanix they see only jobs that titanix itself submitted or registered. | yes | verified | read: myxcel/src/myxcel/mcp_server.py:1291-1303; read: myxcel/src/myxcel/mcp_server.py:1462-1463; read: myxcel/src/myxcel/events.py:20 |
| A8 | jobwatch keeps a per-remote AUTH_HALTED state in the jobs DB that any process can read before it issues ssh. | yes | verified | read: myxcel/src/myxcel/jobwatch.py:126-133; read: myxcel/src/myxcel/jobwatch.py:247-266 |
| A9 | The MCP tool paths do not fully honour AUTH_HALTED: the live lookup checks it but never sets it, and the pending-detail squeue checks neither. | yes | verified | read: myxcel/src/myxcel/tools.py:302-320; read: myxcel/src/myxcel/tools.py:94-102 |
| A10 | socket_state reports absent without running ssh when no control socket file exists, and otherwise runs only ssh -O check. | yes | verified | read: myxcel/src/myxcel/connect.py:753-790 |
| A11 | A live ControlMaster socket is already treated as proof of auth and clears AUTH_HALTED. | yes | verified | read: myxcel/src/myxcel/connect.py:332-342 |
| A12 | maintenance_schedule reports only windows hand-written in profile TOML files; nothing feeds them from ORCD. | yes | verified | read: myxcel/src/myxcel/mcp_server.py:1134-1157; read: myxcel/src/myxcel/config.py:386-397 |
| A13 | Maintenance windows open at midnight in the host's local time, because the code uses naive datetime.now(). | yes | verified | read: myxcel/src/myxcel/connect.py:607-613; read: myxcel/src/myxcel/connect.py:638 |
| A14 | titanix's system timezone is US Eastern, the same as the laptop's. | no | unverified | deferred: needs a titanix shell; FR-11 adds an explicit timezone so the answer stops mattering |
| A15 | Engaging recycles login sessions every Monday and has a monthly full outage on the 3rd Tuesday lasting about 4 hours. | yes | unverified | deferred: the only source is the owner's own notes in ~/.config/myxcel/engaging.toml (lines 131-140); ORCD's announcements need a web read and the owner's confirmation, including the start times |
| A16 | Duo re-approval is needed about once a week, provided the ControlMaster on titanix outlives idle nights. | yes | unverified | deferred: owner's statement of 2026-12-16 plus one week of observation on titanix; the laptop uses ControlPersist 8h, which would drop an idle master overnight, so the titanix ssh config needs a longer ControlPersist or keepalive use |
| A17 | ORCD permits a long-lived ControlMaster from titanix to orcd-login.mit.edu. | yes | unverified | deferred: ORCD policy question for the owner; no myxcel doc states it |
| A18 | titanix can open TCP port 22 to orcd-login.mit.edu, because the laptop's ssh config already reaches Engaging through titanix. | yes | unverified | deferred: the laptop's ~/.ssh/config is hidden from this sandbox and only the gap map cites it; the owner confirms with one manual login from titanix |
| A19 | cloudflared runs as a systemd user service under solab on titanix without root. | yes | unverified | read: myxcel/.praxia/docs/specs/superpowers/261209_titanix-slurm-design.md:58; deferred: lingering user units exist on titanix, but installing and running cloudflared there needs a titanix shell |
| A20 | A second self-hosted Access application on its own hostname, in front of a cloudflared tunnel, can live in the same Zero Trust team as the ledger server's application and adds the same Cf-Access-Jwt-Assertion header. | yes | unverified | deferred: needs the owner's Cloudflare account; checked in Task 8 step 1 |
| A21 | Cloudflare Access sends the identity only in Cf-Access-Jwt-Assertion and does not forward the client's Authorization header on the OAuth path. | yes | verified | read: praxia/.praxia/docs/specs/261201_remote-praxia-mcp-server.md:238 |
| A22 | FastMCP's built-in bearer auth reads only the Authorization header, so the gateway needs its own middleware for the Access header. | yes | verified | read: myxcel/.venv/lib/python3.13/site-packages/fastmcp/server/auth/middleware.py:76-83 |
| A23 | The praxia-mcp-remote verifier rules are the ones to port: Host match, RS256 only, iss, aud, 60 s skew, lifetime at most 1 h, iat at most 30 min old, email claim only, type app, optional policy_id allowlist. | yes | verified | read: praxia/crates/praxia-mcp-remote/src/auth/access.rs:139-189; read: praxia/crates/praxia-mcp-remote/src/auth/access.rs:337-416 |
| A24 | The Gemini web app connects through Access only with a client the owner registers, and Access must allow Gemini's exact user-bound redirect URI. | yes | verified | read: praxia/.praxia/docs/specs/261201_remote-praxia-mcp-server.md:1488 |
| A25 | bathos skips its write-tool token check over stdio unless BTH_MCP_REQUIRE_TOKEN=1 is set. | yes | verified | read: bathos/src/bathos/mcp_auth.py:34-44; read: bathos/src/bathos/mcp_auth.py:68-79 |
| A26 | Calling myxcel's reconnect tool opens an interactive login attempt, so it must never be served remotely. | yes | verified | read: myxcel/src/myxcel/mcp_server.py:1113-1131; read: myxcel/src/myxcel/connect.py:411-421 |
| A27 | myxcel serve runs FastMCP's default stdio transport, which is what the gateway's child proxy needs. | yes | verified | read: myxcel/src/myxcel/cli.py:5998-6008 |
| A28 | cisternal already ships the request-scoped workspace helpers and the cwd lint from spec 261211. | yes | verified | read: src/cisternal/workspace.py:138; read: src/cisternal/adapters/workspace_middleware.py:42; read: src/cisternal/registration/cwd_lint.py:317 |
| A29 | The single solab account also runs four CI runners, and two of them have no resource caps. | yes | verified | read: myxcel/.praxia/docs/specs/superpowers/261209_titanix-slurm-design.md:47; read: myxcel/.praxia/docs/specs/superpowers/261209_titanix-slurm-design.md:54-56 |
| A30 | systemd user units on titanix can use InaccessiblePaths= to hide secret paths from the CI runner services. | yes | unverified | deferred: user-unit sandboxing needs unprivileged user namespaces, which Ubuntu can restrict; needs a titanix shell; the answer decides Q3 |
| A31 | The gateway can check JWTs with joserfc, which FastMCP already depends on, so no new dependency is needed. | no | verified | read: myxcel/.venv/lib/python3.13/site-packages/fastmcp/server/auth/providers/jwt.py:14 |
| A32 | The served myxcel tools start ssh in only two ways: through ssh_policy.build_ssh_argv, or as rsync's default remote shell in the job_logs log pull. | yes | verified | read: myxcel/src/myxcel/ssh_policy.py:124-128; read: myxcel/src/myxcel/log_pull.py:315-335; read: myxcel/src/myxcel/slurm.py:3700; read: myxcel/src/myxcel/snapshots.py:416-427 |
| A33 | rsync started without -e or RSYNC_RSH runs the first ssh found on PATH as its remote shell. | yes | verified | spike: S5 |
| A34 | slurm.squeue_poll lists the user's live jobs on a remote with one squeue call through run_ssh, without the local job DB. | yes | verified | read: myxcel/src/myxcel/slurm.py:3676-3713 |

## Prior art

- `praxia/crates/praxia-mcp-remote` (Rust): an Access-fronted HTTP MCP server with JWT checks (`src/auth/access.rs`), a static served-tool table (`src/gate/table.rs:137-148`), health gating (`src/health.rs`) and isolation tests. The gateway ports its JWT rules and its served-table idea, not its code (D7).
- `praxia/.praxia/docs/specs/261201_remote-praxia-mcp-server.md`: Access application settings (lines 247-262), managed OAuth, and the S15 result that Gemini needs an owner-registered client (line 1488).
- `.praxia/docs/specs/261211_mcp-workspace-context-and-roots-middleware.md` and its code (`src/cisternal/workspace.py`, `src/cisternal/adapters/workspace_middleware.py`, `src/cisternal/registration/cwd_lint.py`): workspace resolution that fails closed when a remote client sends no roots. FR-15 reuses it.
- `myxcel/src/myxcel/jobwatch.py:126-297`: the per-remote `AUTH_HALTED` breaker that the jobwatch daemon already uses. FR-9 extends it to the MCP tool paths.
- `myxcel/src/myxcel/connect.py:632-720`: maintenance-window maths. FR-11 extends it.
- `~/.cisternal/claude-plugin-marketplace/plugins/gemini-notebook-mcp/skills/nlm-skill/references/remote-mcp.md:3-20`: the "loopback server behind an authenticated gateway" pattern.
- Gap map `praxia/.praxia/subagent_outputs/dsp_b4af1b6ce92c8622.1.md`: finds no existing hosted-plugin design in cisternal, myxcel or bathos.

Queries:
- `rg -n "cloudflared|tunnel|streamable|hosted|remote agent" ~/projects/cisternal ~/projects/myxcel/.praxia/docs` (via the gap map)
- `rg -n "halted_remotes|get_auth_halt|record_auth_halt" myxcel/src/myxcel`
- `rg -n "def mount|def create_proxy|class Visibility|class JWTVerifier" <myxcel venv>/fastmcp`
- `rg -n "Path.cwd|WorkspaceContextMiddleware" myxcel/src/myxcel/mcp_server.py`

## Risks

| Risk | Mitigation |
|------|-----------|
| One unix account. The CI runners also run as `solab` (two of them uncapped, A29), so a PR's CI job could read the Engaging key, the tunnel token or the gateway config, or ride the live ControlMaster to Engaging | Q3: either a separate unix account for the gateway and the Engaging key (owner, needs sudo), or `InaccessiblePaths=` drop-ins on the runner units (A30). Until one is in place, the Engaging key on titanix is a key used only by titanix, which the owner can revoke alone (D11) |
| A retry storm locks Engaging for about 1 hour | Remote mode cannot open a login (FR-8, spikes S3, S4 and S5). The cluster check refuses before ssh (FR-9). The error tells agents when to return (FR-10), and the gateway caps cluster calls at 1 in flight per plugin (FR-6) |
| The calendar is wrong (A15) and agents get a bad `until` | The socket check is the truth and the calendar only estimates `until`. A wrong calendar gives a wrong hint, never an ssh attempt |
| Mux-only ssh does not reuse a live master (A5 false) | Every cluster tool would fail closed with `control_master_down`. That is safe but useless. Task 8 tests A5 before any tool is served. The fallback is to drop `ProxyCommand=false` and keep the FR-9 cluster check, which still bounds attempts to one per outage |
| A stolen Access session calls served tools | Tools are read-only in phase 1, the email allowlist has one entry, sessions are revoked in the Zero Trust dashboard, and the audit log shows every call |
| A plugin child leaks a host path or secret in a tool result | Phase 1 serves five reviewed tools. The adoption check (FR-15) runs before any new plugin is served |
| Building or deploying this slows the ledger deploy | D1: code tasks can run in parallel, but no owner step on Cloudflare or titanix for this spec starts before the ledger server's Lane C first deploy is done |
| FastMCP API drift (4.0.10 installed, 4.2.10 available) breaks `mount`, `create_proxy` or `Visibility` | FastMCP is already a core dependency of cisternal (`fastmcp>=4`). Pin its range for the gateway, declare `joserfc` as a direct dependency if the gateway imports it, and keep spike S2's probe as a regression test in Task 1 |

## Design decisions

| id | decision | owner_quote (2026-12-16) |
|----|----------|--------------------------|
| D1 | The ledger deploy goes first and the tool host follows | "Ledger deploy, then tool host (Recommended)" |
| D2 | The host is titanix, reached through cloudflared | "titanix via cloudflared (Recommended)" |
| D3 | The spec lives in cisternal | "Spec now, in cisternal (Recommended)" |
| D4 | Weekly Duo is acceptable; outage awareness and no retry storms are required | "it needs me once a week once logged in, we just need to make sure that when there is auth down due to monthly maitnenace or monday recycle that the agents know not to spam" |

- **D1. The ledger deploy goes first and the tool host follows.** Owner, 2026-12-16: "Ledger deploy, then tool host (Recommended)". Code Tasks 1 to 7 may proceed when convenient. Task 8 (owner steps on Cloudflare and titanix) starts only after the praxia remote ledger server's first deploy.
- **D2. The host is titanix, reached through cloudflared.** Owner, 2026-12-16: "titanix via cloudflared (Recommended)". titanix is always on, sits on a private address and already relays ssh to Engaging. An outbound tunnel needs no open inbound port. The Cloudflare container that hosts the ledger server is credential-free and has no repos, so it cannot host these tools.
- **D3. The spec lives in cisternal.** Owner, 2026-12-16: "Spec now, in cisternal (Recommended)". cisternal owns plugin export and already ships the shared FastMCP middleware, so the shared gateway lives here. Per-plugin work (myxcel remote mode, later bathos) lands in each plugin's repo against the FR-15 contract.
- **D4. Weekly Duo is acceptable, and outage awareness is the hard requirement.** Owner, 2026-12-16: "it needs me once a week once logged in, we just need to make sure that when there is auth down due to monthly maitnenace or monday recycle that the agents know not to spam". So FR-8 to FR-13 make "no ssh while down", "tell the agent when to return" and "tell the owner once" testable requirements. Reconnecting stays with the owner.
- **D5. One gateway serves all plugins on one Access hostname.** The alternative was one Access application and hostname per plugin. That multiplies owner setup (each needs its OAuth client, its Gemini redirect and its Gemini client registration, A24) and leaves the allowlist, audit, limits and outage latch to be rebuilt in every plugin. With one gateway those live in one place, and each person adds one connector. The cost is that one bad plugin child could take down the others; FR-7 restarts children one at a time.
- **D6. Plugins run as stdio children, not as HTTP listeners.** Every plugin MCP server today is stdio (A27; gap map section 2), and FastMCP can proxy a stdio child with an allowlist (spike S2). Separate venvs keep pins apart (bathos is pinned through `uvx`). No plugin opens a loopback port that every local process could reach without auth. A plugin that cannot run as a stdio child is out of scope until a later spec.
- **D7. The gateway is Python inside cisternal and ports the praxia rules instead of reusing the Rust crate.** The plugins are FastMCP servers, and FastMCP supplies the proxy, namespacing and allowlist (spike S2). FastMCP's bearer auth reads only `Authorization`, which Access does not forward (A21, A22), so the gateway adds a small middleware that applies the A23 rules with joserfc (A31). Test vectors are copied from `praxia-mcp-remote`'s auth tests so the two stay in step.
- **D8. Access service tokens are refused for tool calls.** The same rule holds as in `praxia-mcp-remote` (`access.rs:380-383`). Nothing in phase 1 needs a script caller. Reopening it needs a decision and the praxia S16 result.
- **D9. Remote mode makes ssh mux-only.** `ProxyCommand=false` means a dead master fails locally (S4). A shim on `PATH` applies it to every way the served tools start ssh, including rsync (A32, S5). Together with the cluster check (FR-9), a remote agent cannot cause even one login attempt against Engaging. The owner's own terminal sessions do not use remote mode and log in as before.
- **D10. Phase 1 job data comes from live SLURM lookups, not from a copy of the laptop's history.** Jobs are submitted from the laptop, so titanix's events DB starts empty (A7). `job_status` with `remote` and `slurm_id` already asks SLURM on a DB miss (A6), which covers "how is job N doing", and the new `queue` tool covers "what is running" (A34). `list_jobs` and `job_logs` would always be empty on titanix, so phase 1 does not serve them. Mirroring the laptop's DB is Q6 and Deferred.
- **D11. Secrets stay on titanix in owner-only files, and the owner places each one.**

  | Secret | Where on titanix | Mode | Who creates it |
  |---|---|---|---|
  | cloudflared tunnel token (dashboard-managed tunnel) | `~/.config/cisternal-gateway/tunnel.env`, read by the unit's `EnvironmentFile=` | 0600 | Owner, from the Zero Trust dashboard |
  | Access team domain, audience tag, policy ids, allowed emails | `~/.config/cisternal-gateway/gateway.toml` | 0600 | Owner |
  | Engaging ssh key, used only by titanix | `~/.ssh/engaging_titanix` (+ `.pub`) | 0600 | Owner generates it on titanix and registers the public key with ORCD |
  | ControlMaster socket | the titanix `Host engaging` ControlPath, in a 0700 directory | 0600 | ssh, when the owner logs in |
  | Gemini OAuth client id and secret | Not on titanix: only in Gemini's connector settings | n/a | Owner, from their own terminal, never pasted into an agent session |

  No `cert.pem` (the account-level tunnel management certificate) stays on titanix. Using a dashboard-managed tunnel token avoids it.

## Deferred (with triggers)

| Deferred item | Reopen when |
|---|---|
| `submit_job` from named presets over the gateway (phase 2) | The owner answers Q1, and phase 1 has run two weeks with zero `ssh_spawn` events while the cluster was `unavailable` |
| Working copies on titanix for remote submit, push and `tail_job_log` | Q1 is answered yes. Needs a spec for a sync manager that keeps titanix trees at a pinned commit |
| Serving `list_jobs` and `job_logs`, which need job history on titanix (a mirror of the laptop's events DB, or titanix as the submit host) | The owner answers Q6 with "mirror", or Q1 with yes, so titanix's job DB starts to fill |
| bathos read tools on the gateway | Phase 1 Task 8 passes, and bathos passes `check-plugin` with `BTH_MCP_REQUIRE_TOKEN=1` |
| Access service-token callers | A script or CI caller is needed, and praxia spike S16 has shown the token shape |
| A feed of ORCD's real maintenance calendar | A wrong `until` is seen twice in the audit log |
| Upgrade to FastMCP 4.2.x | Task 1's S2 regression test passes on the new version |

## Open Design Questions

| ID | Question | Alternatives | Status | Decision |
|----|----------|--------------|--------|----------|
| Q1 | May remote agents submit cluster jobs in phase 2? | (a, recommended) Yes, but only `submit_job` with a named preset, a project from an allowlist, a tree synced to a pinned commit, one job per call and a daily cap; (b) no remote submit; (c) free-form submit | open | |
| Q2 | Where should the once-per-outage notice go? | (a, recommended) a push notice (ntfy or similar) through `notify_command`; (b) email; (c) a staging row in the praxia remote ledger; (d) log only | open | |
| Q3 | How should the gateway and the Engaging key be kept away from the CI runners on titanix? | (a, recommended) a second unix account for the gateway, cloudflared and the Engaging key (needs sudo once); (b) `InaccessiblePaths=` on the runner units (A30); (c) accept the shared account for phase 1 and rely on the revocable titanix-only key | open | |
| Q4 | Which ssh key should titanix use for Engaging? | (a, recommended) a new key used only by titanix and registered with ORCD; (b) a copy of the laptop key | open | |
| Q5 | Which hostname, and should both clients be live on day one? | (a, recommended) a new `tools.` hostname on the domain the ledger server uses, with claude.ai and Gemini both on day one; (b) claude.ai first and Gemini later | open | |
| Q6 | Should titanix see the laptop's job history? | (a, recommended) not in phase 1: `queue` and live `job_status` answer "what is running" and "how is job N doing" (D10), and `list_jobs`, `job_logs` and log text wait; (b) a read-only mirror of the laptop's events DB pushed on a timer, which also brings back `list_jobs` and cached logs | open | |

## Fixer Tasks

### Task 1: Gateway core: config, stdio children, allowlist, deny list, loopback bind, health (FR-1, FR-3, FR-4, FR-7)

**Files**: `src/cisternal/gateway/__init__.py`, `src/cisternal/gateway/config.py`, `src/cisternal/gateway/server.py`, `src/cisternal/gateway/children.py`, `src/cisternal/gateway/deny.py`, `pyproject.toml`, `tests/gateway/test_gateway_bind.py`, `tests/gateway/test_children.py`, `tests/gateway/test_allowlist.py`, `tests/gateway/test_health.py`
**Gate**: `uv run pytest tests/gateway -q -k "bind or children or allowlist or health"` and `uv run pytest tests/test_registration_init.py -q -k fastmcp_free_import`
**Scope estimate**: ~450 LOC

1. Add a `cisternal-gateway` console script and a lazily imported `cisternal.gateway` package.
2. Parse `gateway.toml`: `[server] host, port, hostname`, `[access] team_domain, audience, policy_ids, allowed_emails`, `[[plugins]] name, command, args, env, [[plugins.tools]] name, risk`.
3. Mount each plugin with `create_proxy` and `mount(namespace=name)`, then add `Visibility(False, match_all=True)` and one `Visibility(True, names=...)` built from the allowlist (the pattern from spike S2). Copy `.praxia/spikes/261216_remote-tool-host/S2/` into a regression test.
4. Refuse non-loopback binds, denied tools and risk classes above the phase limit at startup.
5. Run children with an empty working directory, restart them with backoff, and serve `/health`.

### Task 2: Access JWT middleware (FR-2)

**Files**: `src/cisternal/gateway/access.py`, `tests/gateway/test_access_jwt.py`, `tests/gateway/fixtures/jwks/`
**Gate**: `uv run pytest tests/gateway/test_access_jwt.py -q`
**Scope estimate**: ~300 LOC

1. Add an ASGI middleware on `/mcp` that applies the A23 rules with joserfc and a JWKS cache (1 h maximum age, 60 s refetch cooldown).
2. Port each case from `praxia/crates/praxia-mcp-remote/src/auth/access.rs` tests and `tests/auth*.rs`, including `common_name`, both identity claims, a wrong host, `alg` none and HS256, an expired token, a lifetime over 1 h, `iat` over 30 min old, a wrong `type` and a wrong `policy_id`.
3. Map the outcomes to 401, 403 and 503 as FR-2 says, and never log the token.

### Task 3: Audit, rate limits and the outage latch (FR-5, FR-6, FR-13)

**Files**: `src/cisternal/gateway/audit.py`, `src/cisternal/gateway/limits.py`, `src/cisternal/gateway/outages.py`, `src/cisternal/gateway/cli.py`, `tests/gateway/test_audit.py`, `tests/gateway/test_limits.py`, `tests/gateway/test_outage_notify.py`
**Gate**: `uv run pytest tests/gateway -q -k "audit or limits or outage"`
**Scope estimate**: ~300 LOC

1. Write the JSONL audit (0600) and `audit summary` with `--require-clients` and `--require-outcome` exit codes.
2. Add per-email, total and per-plugin `cluster_read` limits that answer a `rate_limited` error.
3. Add the outage latch: the first new `outage_key` runs `notify_command` once, repeats are suppressed, and a success clears the latch. The test sends 50 calls that each return the same key and expects one notify.

### Task 4: myxcel remote mode: ssh shim, cluster check, halt recording, structured error (FR-8, FR-9, FR-10)

This task runs in the myxcel repo, in its own myxcel worktree and PR. Paths are relative to the myxcel repo.

**Files**: `src/myxcel/remote_mode.py`, `src/myxcel/remote_mode_shim/ssh`, `src/myxcel/tools.py`, `src/myxcel/mcp_server.py`, `src/myxcel/cli.py`, `tests/test_remote_mode_ssh.py`, `tests/test_remote_mode_cluster_check.py`, `tests/test_remote_mode_errors.py`, `tests/test_remote_mode_outage_drill.py`
**Gate**: `uv run pytest tests/test_remote_mode_ssh.py tests/test_remote_mode_cluster_check.py tests/test_remote_mode_errors.py tests/test_remote_mode_outage_drill.py -q` (in the myxcel worktree)
**Scope estimate**: ~400 LOC

1. Add `serve --remote-mode` and `MYXCEL_REMOTE_MODE`. In remote mode, prepend the shim directory to `PATH` before any tool runs. The shim passes `-G` and `-O` through, adds `BatchMode=yes`, `ControlMaster=no` and `ProxyCommand=false` ahead of the caller's options, logs an `ssh_spawn` event, then execs the real ssh by absolute path.
2. Add `remote_mode.cluster_check(remote)`, which uses `get_auth_halt`, `active_maintenance_windows` and `socket_state` and never runs ssh to the host. Call it before every ssh in the served tools, including `_attach_pending_detail`, the live lookup and the new `queue` tool.
3. In remote mode, record `AUTH_HALTED` on `SshAuthError` or a mux failure. Clear it only on an alive socket.
4. Return the FR-10 error dict and add the agent instruction to the served tools' descriptions.
5. Outage drill test: put a recording fake `ssh` behind the shim, make the cluster `unavailable` three ways (stale socket, active window, halted), call each served tool 20 times, and assert that the fake saw no call other than `-O check` and `-G`. Also assert that rsync, started the way `log_pull.py` starts it, reaches the shim (spike S5).

### Task 5: Maintenance window start time and timezone, plus the `cluster_status` and `queue` tools (FR-11, FR-12)

This task runs in the myxcel repo, in its own myxcel worktree and PR. Paths are relative to the myxcel repo. It depends on Task 4's `cluster_check`.

**Files**: `src/myxcel/config.py`, `src/myxcel/connect.py`, `src/myxcel/tools.py`, `tests/test_maintenance_windows_start_tz.py`, `tests/test_cluster_status_and_queue_tools.py`
**Gate**: `uv run pytest tests/test_maintenance_windows_start_tz.py tests/test_cluster_status_and_queue_tools.py -q` (in the myxcel worktree)
**Scope estimate**: ~250 LOC

1. Parse optional `start` and `timezone` on windows and compute window starts as timezone-aware times. Old profiles keep their behaviour.
2. Warn at load time for a window with `duration_hours` of 0.
3. Add `cluster_status(remote)` and `queue(remote)` as `@cisternal.tool` functions in the `myxcel-mcp` registry. `cluster_status` runs no ssh to the host. `queue` calls `cluster_check` and then `slurm.squeue_poll`.
4. Turn spike S1's probe into a test that shows a Monday window with `start` and a duration is active inside its hours.

### Task 6: Plugin adoption check and the myxcel gateway profile (FR-14, FR-15)

**Files**: `src/cisternal/gateway/check_plugin.py`, `src/cisternal/gateway/profiles/myxcel.toml`, `tests/gateway/test_myxcel_profile.py`, `tests/gateway/fixtures/gateway.toml`, `.praxia/docs/reference/261216_gateway-plugin-adoption.md`
**Gate**: `uv run pytest tests/gateway/test_myxcel_profile.py -q` and `uv run cisternal-gateway check-plugin myxcel --config tests/gateway/fixtures/gateway.toml`
**Scope estimate**: ~250 LOC

1. Implement the `check-plugin` checks (a) to (f) from FR-15.
2. Ship the phase-1 myxcel profile with the exact five tools of FR-14, `env = { MYXCEL_REMOTE_MODE = "1" }`, and the command `myxcel serve --remote-mode`.
3. Write the adoption contract as a reference doc and link it from the bathos and myxcel repos' backlogs.

### Task 7: Units, permissions check and owner runbook (FR-16)

**Files**: `src/cisternal/gateway/perms.py`, `src/cisternal/gateway/units/cisternal-gateway.service`, `src/cisternal/gateway/units/cloudflared-tools.service`, `tests/gateway/test_secret_perms.py`, `.praxia/docs/reference/261216_titanix-tool-host-runbook.md`
**Gate**: `uv run pytest tests/gateway/test_secret_perms.py -q`
**Scope estimate**: ~200 LOC plus the runbook

1. Make the gateway refuse to start when a secret file is readable by group or others.
2. Ship user unit templates: the gateway on loopback, and cloudflared with `EnvironmentFile=` and ingress for `/mcp` only.
3. Write the runbook in order (owner-only steps are marked): install cisternal and myxcel on titanix as uv tools at the released versions that contain Tasks 1 to 6; create the titanix copy of `~/.config/myxcel/engaging.toml` with the required `remote`, `host`, `workspace` and `mount_root` fields (`myxcel/src/myxcel/config.py:382`), `no_mount = true`, and maintenance windows with `start`, `timezone` and `duration_hours`; install cloudflared in `~/.local/bin`; create a dashboard-managed tunnel and save its token; create the Access application (one IdP, exact-email Allow policy, managed OAuth, the redirect `https://claude.ai/api/mcp/auth_callback` and Gemini's exact user-bound URI, Gemini's client registered from the owner's terminal with `client_secret_post`); generate the titanix-only Engaging key; add a titanix `Host engaging` entry with a ControlPersist long enough for A16; ssh to titanix, open tmux, run `myxcel reconnect engaging` and approve Duo; then enable both units.

### Task 8: Owner deploy and live checks, after the ledger deploy (FR-17)

**Files**: `.praxia/docs/reference/261216_titanix-tool-host-runbook.md`
**Gate**: `cisternal-gateway audit summary --since 7d --tool myxcel_job_status --require-clients claude,gemini --require-outcome ok`
**Scope estimate**: owner time, about 2 hours

1. Waits for the praxia ledger server's first deploy (D1). Answer A20 by creating the second Access application.
2. Check A5 on titanix by hand: with a live master, `ssh -o ProxyCommand=false -o ControlMaster=no engaging true` exits 0.
3. Connect claude.ai and Gemini, and have each call `myxcel_cluster_status`, then `myxcel_queue`, then `myxcel_job_status` for a real job id.
4. Outage drill: point a drill profile at a dead ControlPath so the cluster is `unavailable`, call `myxcel_job_status` 20 times through the gateway, and confirm that the audit shows `cluster_auth_unavailable` with one notify and that myxcel's events show no `ssh_spawn`.
5. Record A15, A16, A17 and A18 as observed, and update this spec's Assumptions.

## Diagram

```mermaid
flowchart LR
  C1[claude.ai or Claude desktop] --> AX
  C2[Gemini web app with owner-registered client] --> AX
  AX[Cloudflare Access app on its own hostname: OAuth sign-in, FR-2] --> TN[cloudflared tunnel, outbound from titanix, FR-16]
  TN --> GW[Gateway on titanix loopback: JWT check, allowlist, audit, limits, FR-1 to FR-7]
  GW --> MX[myxcel child in remote mode, FR-8 to FR-12]
  GW -.phase 2.-> BT[bathos child, read tools, FR-15]
  MX --> GT{Cluster check: not halted, no window, socket alive? FR-9}
  GT -- available --> CM[Existing ControlMaster to Engaging, mux-only ssh, FR-8]
  GT -- unavailable --> ER[Structured error with retry time, no ssh, FR-10]
  ER --> NT[One owner notice per outage, FR-13]
  OW[Owner in a terminal: Duo about weekly] --> CM
```

## Revision log

- r0: Initial draft. Spikes S1 to S4 run on 2026-12-16; A5, A15 to A20 and A30 are deferred to owner steps on titanix and Cloudflare.
- r1: Self-review before hand-off. Renamed the breaker states to `available` and `unavailable` so an agent cannot read "open" as "go". Found that the `job_logs` log pull starts ssh through rsync (A32), so remote mode now uses an ssh shim on `PATH`, which spike S5 shows rsync picks up. Dropped `list_jobs` and `job_logs` from phase 1 because they would always be empty on titanix (A7), and added a `queue` tool (A34). Moved the myxcel tasks to their own repo and worktree, fixed the FR-1 import test name, added install and profile steps to the runbook, and added the owner decisions table.
