---
title: Adopting a plugin into the cisternal tool gateway
description: The four-part contract a plugin meets before cisternal-gateway serves any of its tools, with the myxcel phase-1 profile as the worked example.
status: active
date: '261216'
task_id: 261216_remote-tool-host
---

# Adopting a plugin into the cisternal tool gateway

Spec: `.praxia/docs/specs/261216_remote-tool-host.md` (FR-14, FR-15). A plugin is served only after
it meets this four-part contract. Phase 1 has no automated checker (C15); the owner reviews the four
points by hand and records the review in the plugin's profile commit message.

## The contract

1. **One stdio command.** The server runs over stdio from one command line, with no port of its own
   (D10, FR-3). The gateway starts it as a child in an empty working directory. For myxcel the
   command is `myxcel serve --remote-mode` (A27).
2. **Every served tool has a risk class and an argument schema in the gateway config.** Each tool
   in the plugin's profile names `risk` (`read` or `cluster_read` in phase 1) and an `args` table.
   Unknown arguments are refused. A string argument can carry a `pattern`, an `enum` or `remote =
   true`, which must be one of the top-level `remotes` (FR-4). A tool that is not listed is not
   served.
3. **The served modules pass the cwd lint and resolve workspaces per spec 261211.** The served
   modules pass `cisternal.registration.cwd_lint.audit_mcp_cwd_usage`
   (`src/cisternal/registration/cwd_lint.py:317`). They resolve workspaces through the request-scoped
   helpers (A28), never through `Path.cwd()`.
4. **Any tool that can reach a cluster runs a cluster check first and returns a structured error.**
   The check runs before any ssh, at the single choke point the plugin uses for ssh (FR-9). When the
   cluster is unavailable, the tool returns an FR-10 style error with `error`, `reason`,
   `retry_after_s` and an `agent_instruction`. It never returns a stale or partial answer.

## Checks the gateway enforces at start-up

These are not the owner's review. The gateway enforces them on every start, from the profile:

- the tool name is not on the built-in deny list (`src/cisternal/gateway/deny.py`); a config
  cannot override that list;
- the risk class is `read` or `cluster_read` (write classes are refused in phase 1);
- no served name is defined twice across plugins;
- `min_version`, when present, looks like `1.2.3`. It is recorded, not enforced: the runbook has the
  owner check `myxcel --version` by hand.

## Worked example: the myxcel phase-1 profile

The profile is `src/cisternal/gateway/profiles/myxcel.toml`, shipped in the wheel and read with
`importlib.resources`. It serves exactly four tools:

| Served name | myxcel tool | Risk | Arguments |
|---|---|---|---|
| `myxcel_cluster_status` | `cluster_status` | read | `remote` (required) |
| `myxcel_maintenance_schedule` | `maintenance_schedule` | read | none |
| `myxcel_queue` | `queue` | cluster_read | `remote` (required) |
| `myxcel_job_status` | `job_status` | cluster_read | `remote` (required), `slurm_id` (required, `^[0-9]{1,10}$`), `include_tasks` (boolean) |

Against the four parts:

1. Command: `myxcel` with arguments `serve --remote-mode`. Minimum release `0.4.0`, the first
   release with Tasks 4 and 5 of the spec (0.3.0 has neither).
2. Schemas: as in the table. `slurm_id` refuses `123_4`, `1_000`, ` 12` and a trailing newline (N2).
3. Cwd and workspaces: the myxcel review is a Task 8 item on titanix, where the cross-repo run
   happens (C12). Until it passes, the profile is not deployed.
4. Cluster check: `cluster_status` and `queue` and `job_status` run the FR-9 check at myxcel's
   `run_ssh` choke point, and `job_status` always asks SLURM live (C17).

The test `tests/gateway/test_myxcel_profile.py` checks the tool list, the schemas (accept and
refuse cases) and the deny list, without starting myxcel.

## Adding a plugin

1. Write its profile under `src/cisternal/gateway/profiles/` with the four parts above.
2. Add a test in the style of `tests/gateway/test_myxcel_profile.py`.
3. Add its package-data glob if it is not already covered by `profiles/*.toml`.
4. Get the owner's review of the four points, then merge the profile.
