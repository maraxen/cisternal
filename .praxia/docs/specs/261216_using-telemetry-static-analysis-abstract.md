---
session_id: "c9928620"
title: "Cross-Repo Codepath Telemetry, Static Analysis, and Reflexive Facilitation"
description: "Acyclic 3-layer architecture across Cisternal, Praxia, and Bathos to detect unreachable, shadowed, orphaned, and underutilized tool codepaths and reflexively remediate them."
status: "adjudicated"
date: "2026-12-16"
topic: "Using telemetry, static analysis / abstract interpretation, and Praxia's reflex system to detect underutilized or misused tool codepaths (e.g., Bathos step-back reviews) and reflexively facilitate response"
task_type: "architectural"
winner: "Acyclic 3-Layer Codepath Telemetry & Reflex Architecture: (1) Zero-import, fastmcp-free cisternal.analysis performing bounded wrapper-to-engine parameter-lattice propagation (Const/FiniteSet/EmptyOrNone/Top across local lazy imports), cross-surface MCP/CLI parity & orphan detection, targeted CFG guard-tree + scoped taint (read_only->write, L3 refusal) outputting a git-SHA-stamped codepath_manifest.json with guard_class='invariant' tags paired with explicit semantic cisternal.codepath() regime markers; (2) Closed-domain arg_shape bitmasks + session_id_var correlation + codepath.hit events emitted via EventPipeline and joined offline in Praxia ingest.py; (3) Two-timescale reflex combining hermetic validate.py + coverage.py skill-opportunity closure, stdlib-only (at most 150 ms) PreToolUse/PostToolUse stateful nudge rules gated strictly at shadow in cisternal.shadow.mode_state (requiring Wilson CI + isolation proof before advisory), and Praxia's non-blocking daily G-C (codepath_health, R-03 Anti-Ouroboros, R-06 invariant guard exemption) -> miner.py -> promote_proposal.py -> G-R Bathos-sidecar outcome regression; piloted end-to-end on Bathos step-back reviews (lifecycle seams, wrapper/state fixes, Path A/B evidence parity, symptom-indexed skill, dual-oracle unit + retrospective campaign controls)."
created_at: "2026-12-16T16:13:57.130795+00:00"
---

# Spec: Cross-Repo Codepath Telemetry, Static Analysis, and Reflexive Facilitation

## Goal

Deliver an acyclic three-layer architecture spanning Cisternal, Praxia, and Bathos (piloted on Bathos step-back reviews) that statically identifies wrapper-shadowed parameters, cross-surface drift, orphaned helpers, and safety-contract violations without importing runtime dependencies, correlates closed-domain runtime and transcript telemetry to measure codepath denominators without self-gaming, and reflexively facilitates remediation through hermetic asset/skill closure, `shadow`-gated online hooks, and non-blocking daily Praxia reflex gates verified by downstream outcome sidecars.

## Non-goals

- Whole-repo unbounded SMT solving, general-purpose Python alias/points-to analysis, or executing AST/CFG/DuckDB scans inside online client hooks.
- Judging scientific prose quality in Path A/B reviews via static heuristics or regexes instead of blind empirical evidence checks and downstream outcome metrics.
- Auto-promoting online behavioral nudges past `shadow` without empirical Wilson confidence intervals and `prove_isolation` verification, or bypassing `ruling_guard.py`.
- Making Bathos step-back holds hard-blocking by default (violates Decision D1) or permitting MCP/agent callers to resolve Level 3 Human Chair escalations (violates Level 3 Iron Law).
- Mixing synthetic test, evaluation, or `cadence` / `rig_run` traffic into organic reflex/miner denominators (violates R-03 Anti-Ouroboros), or retiring zero-entropy invariant guards (violates R-06).
- Introducing any direct runtime dependency from `cisternal` onto `bathos` or `praxia`, or baking default derived-data paths into library code.

## Functional requirements

- FR-1: Implement a zero-import, `fastmcp`-free `cisternal.analysis` package (stdlib `ast` only) that builds an intra-module and bounded inter-procedural call graph resolving function-local lazy imports (e.g., `from bathos.stepback.engine import ...` inside async MCP wrappers) and propagates a 4-point parameter lattice (`Const(v)`, `FiniteSet(vs)`, `EmptyOrNone`, `Top`) from `@cisternal.tool` and Cyclopts wrappers into engine callees; dynamic `*args`, `**kwargs`, `os.environ`, `getattr`, and untyped `dict.get` widen conservatively to `Top`, and wrapper-pinned constants that shadow parameters or render callee branches unreachable are flagged as `ProvablyWrapperDead`.
- FR-2: Extend `cisternal.analysis` with a cross-surface parity and orphaned-entrypoint bipartite graph auditor linking `@cisternal.tool` definitions, Cyclopts CLI handlers, production runners/hooks, and `.praxia/manifest.toml` / `SKILL.md` references to detect zero-caller orphaned helpers (such as `get_execution_advisory`, `check_conclude_posture`, and `evaluate_downstream_outcomes`), MCP-vs-CLI parameter parity drift (such as dropped `reviewer_id` / `json_format` or missing `workspace_root` / `catalog_dir`), and unbacked hook/trigger claims.
- FR-3: Add a targeted AST-to-CFG guard-tree and conservative scoped taint pass (`Untrusted`, `Sanitized`, `Pinned`, `Top`) in `cisternal.analysis` that classifies every return/raise sink and dominating branch into `Reachable`, `ProvablyWrapperDead`, `DataGated`, or `UnresolvedTop`, tags defensive/safety checks with `guard_class = "invariant"` for R-06 exemption, and flags concrete contract violations (`read_only=True` DB connections flowing to mutating SQL sinks without an explicit `not is_log_mode(...)` cool-fallback guard, L3 agent-refusal bypasses, and swallowed invariant exceptions).
- FR-4: Emit a deterministic, schema-versioned `codepath_manifest.json` stamped with `schema_version`, `git_sha`, `generated_at`, surface parity inventory, branch denominators, per-tool `expected_usage` / `min_parent_calls` overrides (optional), and `guard_class` tags via a `fastmcp`-free `cisternal analysis manifest` CLI subcommand, refusing or marking stale joins whenever runtime `git_hash` diverges from manifest `git_sha`. Integration with `cisternal assets validate` emits non-fatal advisories for `ProvablyWrapperDead` and scoped contract-taint findings by default, failing with exit code `1` only when `--strict-analysis` is passed.
- FR-5: Provide a pure metadata/telemetry regime marker `cisternal.codepath(codepath_id, *, regime=None, guard_class=None)` and closed-domain `arg_shape` bitmasks (presence, boolean flags, and declared enum buckets only — never raw values or secrets per CH-6) emitted as `codepath.hit` and `mcp.tool_shape` records through `EventPipeline` (producer-thread `_build_record` snapshot, bounded `put_nowait` queue, no `os.fork()`).
- FR-6: Populate `cisternal.telemetry.context.session_id_var` (currently unset across `src/`) at MCP request entry in `CisternalMiddleware.on_call_tool` (binding client-supplied `_meta.sessionId` first, falling back to `CISTERNAL_SESSION_ID` env var, then `None` for offline `(workspace_root, timestamp)` join, and resetting via token with `ValueError` guard) and include `session_id`, `mcp_request_id`, and `arg_shape` on emitted events so offline `ingest.py` joins server spans with Claude Code transcript `tool_use_id` and client hook sessions.
- FR-7: Wire `cisternal/assets/validate.py` (`build_hermetic_tool_index`, C4a checks) and `cisternal/usage/coverage.py` (`SkillOpportunityReport`, `PrecisionRecallReport`) so every declared `@cisternal.tool`, `[families]`, and `[verbs]` entry resolves to at least one monitored `SKILL.md` `distinctive_strings` trigger or an explicit `guard`/internal exemption, reporting `loaded_before_action` vs `missed_opportunities` with `wilson_confidence_interval` bounds.
- FR-8: Implement an optional online `PreToolUse` / `PostToolUse` stateful nudge ledger inside `cisternal/usage/hooks.py` and `cisternal/usage/cli_hook.py` (stdlib-only, `<= 150 ms` cold-start budget, `MAX_RECORD_LINE_BYTES = 4096` / `MAX_FILE_SIZE_BYTES = 1_048_576` via `atomic_append_jsonl`, 5-layer `resolve_sessions_dir(is_hook=True)` with zero baked-in defaults, fail-open nudges vs fail-closed `ruling_guard`/`policy_hook`), gated strictly at `current_stage = "shadow"` in `cisternal.shadow.mode_state`. On the hook hot path (bypassing `EventPipeline` and `shadow/events.py:emit_verdict`), `shadow.verdict` flat JSONL records (supported by `shadow/scoring.py:4`) are appended via `atomic_append_jsonl` to the resolved `resolve_log_dir` / `records_dir` directory read by `mode_state.py` with zero `additionalContext` emitted until `shadow.scoring` Wilson CIs and `prove_isolation` (`writes_isolated = true`) permit `advisory`; once promoted to `advisory`, online `additionalContext` is restricted strictly to objective hold/lifecycle states (e.g., active L2/L3 holds or missing conclude-time trigger evaluations), never soft mid-campaign `repeated_marginal` advisories.
- FR-9: Extend Praxia `scripts/sensing/ingest.py` to ingest `codepath.hit`, `arg_shape`, `session_id`, and `provenance` fields from Cisternal JSONL streams into DuckDB/Parquet event tables, joining MCP calls to client transcripts and hook fires while respecting `sensing_root.py` 5-layer root precedence and D3 `RootRefused` (exit 2).
- FR-10: Add a seventh daily FFT reflex gate `G-C` (`codepath_health`) in `praxia/scripts/sensing/reflex.py` (registering `[codepath_health]` in `reflex_thresholds.toml`, `_SCHEMA`, and `_MINIMUM`, and adding `"codepath_health"` to `GATE_FUNCS` and `REPO_ROOT_GATES`) joining `codepath_manifest.json` against DuckDB observed denominators over `window_days`, strictly excluding `OUROBOROS_PROVENANCES = {"cadence", "rig_run"}` per R-03, exempting `hook_class == "guard"` and `guard_class == "invariant"` branches per R-06, distinguishing `ProvablyWrapperDead` from `DataGated` denominators, resolving per-tool configurable utilization thresholds (`[codepath_health.tool_overrides.<server_or_tool>]` / manifest `min_parent_calls`, defaulting to `min_parent_calls >= 20` over `14` days, plus matching manifest `git_sha` before emitting `retire_candidate` on zero-hit `DataGated` branches), obeying the 7-day debt cooldown, writing only under `<root>/reflex/`, and exiting `0` on all gate outcomes.
- FR-11: Extend `praxia/scripts/sensing/miner.py` (with R-03 provenance filtering and R-06 `load_guard_hooks` / `guard_class == "invariant"` exemption) to emit `wrapper_parity`, `skill_patch`, and `retire_candidate` proposals, registering `"wrapper_parity"` in `proposal_schema.py` (`VALID_KINDS`) and `promote_proposal.py` (`HANDLERS`) so all three route through `promote_proposal.py` to `.praxia/sidecars/<id>.bth.toml` outcome contracts paired with mandatory automated `<id>.result.json` evaluation writers scored on downstream outcomes (`excess_spend_avoided`, `missed_opportunity_rate`) for Gate `G-R` (`gate_outcome_regress`) after `check_after_days = 7`.
- FR-12: Wire `run_stepback_triggers` into Bathos `campaigns.py:add_run_to_campaign` (`campaigns.py:622`) and `runner.py` post-run completion (permitting `0 -> 1` and streak/multi-trigger `1 -> 2` escalation under Decision D1 non-blocking default), consolidate orphaned `get_execution_advisory`, `check_conclude_posture`, and `evaluate_downstream_outcomes` into `campaigns.py`, thread `proposed_tasks` into `evaluate_scale_up` from batch/array seams, and separate `stepback_run` (orchestrator minting dispatch ticket and selecting blind reviewer mode while preserving `fired` and `active_triggers` keys for existing callers) from `stepback_trigger` (pure evaluation).
- FR-13: Restore MCP/CLI wrapper parity and fix escalation state bugs in Bathos by forwarding `reviewer_id` and `json_format` / `json_output`, adding `workspace_root` and `catalog_dir` to all 11 `stepback_*` MCP tools (eliminating `_hold_discharge_policy` cwd drift), removing dead `as_human_chair` / `chair_token` parameters from MCP `stepback_resolve` (preserving `strict_agent_refusal=True` Level 3 Iron Law), gating `snooze_stepback_trigger` DB writes on `not is_log_mode(cat_dir)` (opening `read_only=False` when SQLite/DuckDB is writable per `campaigns.py:240-241` and relying on `save_escalation_cool` + `ingest_stepback_fragments` in log mode), setting `pivot_anchor_run_id` to the latest campaign member run ID in `record_stepback_review` on `final_rec == "PIVOT"` and via an explicit `pivot: bool = False` option on `resolve_stepback`, marking superseded escalations `EscalationStatus.SUPERSEDED`, honoring `snooze_until_runs` / `snooze_until_epoch` expiry in `get_escalation_state`, and emitting `cisternal.codepath()` markers at regime seams.
- FR-14: Enforce Bathos anti-gaming and symptom-indexed discovery by adding `rationales: dict[str, str] | None = None` (populating `ReviewRubricScore.rationale` at `schema.py:80`) to `record_stepback_review`, `stepback_record` / `stepback_review`, and `bth stepback record/review`, requiring `validate_campaign_evidence(..., min_citations=2)` across `rubric`, `open_analysis`, and `hybrid` plus non-empty per-dimension `rationales` on Path A whenever a campaign has `>= 1` member run (with an internal-only `strict_evidence: bool = True` override for zero-run synthetic unit fixtures, never exposed on MCP), binding `dispatched_at` and reviewer attribution to server-minted dispatch tickets from `stepback_run`, upgrading `sprint_audit.py` Signal 16 (live citation resolution/rot check) and Signal 17 (uncompacted cool-tier runs), re-indexing `bathos-step-back/SKILL.md` around natural research symptoms with `[families]` / `[verbs]` manifest declarations, and surfacing active step-back L1–L3 holds in `session_start.py` / `bth-session-start-hook` within its `2048`-byte budget.
- FR-15: Validate the end-to-end architecture with a dual-oracle benchmark combining adversarial unit probes (every trigger guard `insufficient_runs`, `no_decision_boundary`, `no_numeric_metric`, `exploratory_or_observed_window`; expired snooze; writable snooze persistence; `pivot_anchor_run_id`; Path A/hybrid empty-evidence refusal; server-bound `dispatched_at`; Level 3 MCP refusal) with retrospective catalog campaign controls (`6f792f0d`, `ec49fb00`, `ff94e8bb`, plus nominal exploratory controls) explicitly tagged `provenance="rig_run"` so R-03 excludes test runs from organic `G-C` and `miner.py` denominators.

## Acceptance

- [FR-1] `uv run pytest tests/analysis/test_parameter_lattice.py -k "lazy_import or wrapper_shadow or top_widening"`
- [FR-2] `uv run pytest tests/analysis/test_surface_parity.py -k "orphan_helper or missing_workspace_root or unbacked_hook"`
- [FR-3] `uv run pytest tests/analysis/test_cfg_taint.py -k "read_only_write or l3_refusal or invariant_tag or swallowed_except"`
- [FR-4] `uv run cisternal analysis manifest --repo /home/marielle/projects/bathos --out /tmp/codepath_manifest.json && uv run pytest tests/analysis/test_manifest_sha.py`
- [FR-5] `uv run pytest tests/telemetry/test_codepath_and_arg_shape.py -k "no_raw_values or closed_domain_bitmask or producer_snapshot"`
- [FR-6] `uv run pytest tests/adapters/test_v3_middleware_session_id.py -k "session_id_var_set and token_reset_value_error"`
- [FR-7] `uv run pytest tests/assets/test_validate_coverage_closure.py -k "family_verb_skill_closure and wilson_opportunity"`
- [FR-8] `uv run pytest tests/usage/test_shadow_nudge_ledger.py -k "cold_start_under_150ms and shadow_emits_no_additional_context and ruling_guard_fail_closed"`
- [FR-9] `uv run --project /home/marielle/projects/praxia pytest /home/marielle/projects/praxia/scripts/sensing/tests/test_ingest_codepath.py`
- [FR-10] `uv run --project /home/marielle/projects/praxia pytest /home/marielle/projects/praxia/scripts/sensing/tests/test_reflex_gate_gc.py -k "anti_ouroboros_r03 or invariant_guard_r06 or exit_zero_non_blocking"`
- [FR-11] `uv run --project /home/marielle/projects/praxia pytest /home/marielle/projects/praxia/scripts/sensing/tests/test_miner_sidecar_gr.py -k "retire_exempts_guards and sidecar_result_writer and gate_outcome_regress"`
- [FR-12] `uv run --project /home/marielle/projects/bathos pytest /home/marielle/projects/bathos/tests/stepback/test_lifecycle_seams.py -k "add_run_triggers or runner_completion or consolidate_orphans"`
- [FR-13] `uv run --project /home/marielle/projects/bathos pytest /home/marielle/projects/bathos/tests/stepback/test_parity_and_state.py -k "workspace_root_parity or writable_snooze or pivot_anchor or l3_mcp_refused"`
- [FR-14] `uv run --project /home/marielle/projects/bathos pytest /home/marielle/projects/bathos/tests/stepback/test_anti_gaming_and_discovery.py -k "path_a_citations or server_dispatched_at or signal16_rot or session_start_cap"`
- [FR-15] `uv run --project /home/marielle/projects/bathos pytest /home/marielle/projects/bathos/tests/stepback/test_dual_oracle.py -k "adversarial_guards or retrospective_campaigns or rig_run_provenance"`

## Assumptions

| id | text | load_bearing | status | evidence |
|---|---|---|---|---|
| A1 | Cisternal `@tool` returns `fn` unchanged and stores `ToolEntry` metadata (`name`, `cli_group`, `cli_name`, `cli_contract`), allowing static discovery without execution (`cisternal/src/cisternal/registration/decorator.py:65`). | yes | verified_by_inspection | `cisternal/src/cisternal/registration/decorator.py:65-120` |
| A2 | Cisternal CLI (`cisternal/src/cisternal/cli.py:18`) and hook entrypoint (`cisternal/src/cisternal/usage/cli_hook.py:3`) remain `fastmcp`-free and stdlib-only on the `<= 150 ms` hook hot path, matching `_CwdAstVisitor` (`cwd_lint.py:38`) and `ruling_write_denial` (`ruling_guard.py:44`). | yes | verified_by_inspection | `cisternal/src/cisternal/cli.py:18-22`, `cisternal/src/cisternal/usage/cli_hook.py:1-12` |
| A3 | Derived-data directories have zero baked-in defaults: Cisternal uses 5-layer `resolve_sessions_dir` (`paths.py:111`, `MAX_RECORD_LINE_BYTES = 4096`, `MAX_FILE_SIZE_BYTES = 1_048_576` at `paths.py:25-26`) and `shadow/resolution.py:1-16`, while Praxia uses 5-layer `sensing_root.py:7-26` with D3 `RootRefused` (exit 2). | yes | verified_by_inspection | `cisternal/src/cisternal/usage/paths.py:25-130`, `praxia/scripts/sensing/sensing_root.py:7-53` |
| A4 | `CisternalMiddleware.on_call_tool` (`v3_middleware.py:120`) currently logs `sorted(arguments.keys())` (CH-6) and sets `mcp_request_id_var` (`v3_middleware.py:124`), while `session_id_var` (`telemetry/context.py:27`) is defined and snapshotted on the producer thread (`context.py:105`) but unset across `src/`. | yes | verified_by_inspection | `cisternal/src/cisternal/adapters/v3_middleware.py:120-124`, `cisternal/src/cisternal/telemetry/context.py:27-105` |
| A5 | Cisternal `shadow/mode_state.py:41` (`VALID_STAGES = ("off", "shadow", "advisory", "enforce")`) and `shadow/scoring.py:23,131` (`PROVENANCE_RANKS`, `compute_wilson_interval`) enforce fail-closed `writes_isolated` (`mode_state.py:341`) and exit-3 strict TOML validation before promotion. | yes | verified_by_inspection | `cisternal/src/cisternal/shadow/mode_state.py:41-360`, `cisternal/src/cisternal/shadow/scoring.py:23-150` |
| A6 | `cisternal/assets/validate.py:90` (`build_hermetic_tool_index`) and `cisternal/usage/coverage.py:108` (`SkillOpportunityStat`) already exist to index manifest families/verbs and compute transcript opportunity Wilson CIs. | no | verified_by_inspection | `cisternal/src/cisternal/assets/validate.py:90-120`, `cisternal/src/cisternal/usage/coverage.py:60-120` |
| A7 | Praxia `reflex.py:8-10,982-989` runs 6 daily gates (`G-D`, `G-B`, `G-A`, `G-L`, `G-H`, `G-R`), always exits `0` on gate decisions, writes only under `<root>/reflex/`, exempts `hook_class == "guard"` (`reflex.py:820`, `loops.py:626`), and excludes `OUROBOROS_PROVENANCES = {"cadence", "rig_run"}` (`miner.py:42`). | yes | verified_by_inspection | `praxia/scripts/sensing/reflex.py:8-10,820-989`, `praxia/scripts/sensing/miner.py:42,92-125` |
| A8 | `promote_proposal.py:37` writes `.praxia/sidecars/<id>.bth.toml` expecting `<id>.result.json` with `metric_current` (`reflex.py:925-931`), and `G-R` evaluates after `check_after_days = 7` (`reflex.py:876,919`). | yes | verified_by_inspection | `praxia/scripts/sensing/promote_proposal.py:37-96`, `praxia/scripts/sensing/reflex.py:871-957` |
| A9 | Bathos `mcp.py:9883-10164` wraps 11 `stepback_*` tools using function-local lazy imports, drops `reviewer_id` (`mcp.py:9927`) and `json_format` (`mcp.py:10035`), omits `workspace_root`/`catalog_dir` on 7 tools, and exposes `as_human_chair`/`chair_token` on `stepback_resolve` (`mcp.py:10083-10084`) despite `strict_agent_refusal=True` (`mcp.py:10101`). | yes | verified_by_inspection | `bathos/src/bathos/mcp.py:9883-10164`, `bathos/src/bathos/cli_cyclopts.py:2470-2962` |
| A10 | Bathos `run_stepback_triggers` (`engine.py:461,512`) only transitions `0 -> 1` and is absent from `runner.py` and `campaigns.py` (`campaigns.py:953,2593` only read `get_escalation_state`; `add_run_to_campaign` is at `campaigns.py:622`); `get_execution_advisory` (`escalation.py:268`), `check_conclude_posture` (`escalation.py:300`), and `evaluate_downstream_outcomes` (`analysis.py:577`) have zero production call sites. | yes | verified_by_inspection | `bathos/src/bathos/stepback/engine.py:461-526`, `bathos/src/bathos/stepback/escalation.py:268-329`, `bathos/src/bathos/stepback/analysis.py:577-615`, `bathos/src/bathos/campaigns.py:622,948-970,2586-2610` |
| A11 | Bathos `snooze_stepback_trigger` (`engine.py:595,653,678`) opens DuckDB `read_only=True` and swallows `INSERT` errors while `connect_catalog_db` (`campaigns.py:240-241`) returns read-only in log mode; `EscalationStatus.SUPERSEDED` (`schema.py:72`) is never written; `pivot_anchor_run_id` (`escalation.py:245`) is never assigned; `get_escalation_state` (`catalog.py:472-480`) skips snooze expiry; `record_stepback_review` (`engine.py:718,772,817`) lacks `rationales` (leaving `ReviewRubricScore.rationale` at `schema.py:80` unwired) and skips `validate_campaign_evidence` on Path A and empty-hybrid. | yes | verified_by_inspection | `bathos/src/bathos/stepback/engine.py:595-678,718-820`, `bathos/src/bathos/campaigns.py:240-241`, `bathos/src/bathos/stepback/catalog.py:471-497`, `bathos/src/bathos/stepback/schema.py:72,80` |
| A12 | Bathos `sprint_audit.py:491,607,682` Signal 16 checks `parse_citation` syntax only, Signal 17 omits uncompacted cool runs, and Signal 18 skips `dispatched_at is None`; `session_start.py:291` (`byte_cap=2048` at `session_start.py:332`) omits step-back L1–L3 holds; `.praxia/manifest.toml:32-38` ignores `triggers`; and `scripts/experiments/validate_stepback_retrospective.py:1` benchmarks campaigns `6f792f0d`, `ec49fb00`, and `ff94e8bb`. | yes | verified_by_inspection | `bathos/src/bathos/sprint_audit.py:488-695`, `bathos/src/bathos/session_start.py:291-335`, `bathos/.praxia/manifest.toml:32-38`, `bathos/scripts/experiments/validate_stepback_retrospective.py:1` |

## Prior art

- `cisternal/src/cisternal/registration/cwd_lint.py` — Stdlib-only lexically scope-aware AST visitor (`_CwdAstVisitor`) verifying MCP tool path invariants without importing `fastmcp` or runtime modules.
- `cisternal/src/cisternal/assets/validate.py` — Hermetic asset validation (`build_hermetic_tool_index`, C4a checks) over `.praxia/manifest.toml` and `SKILL.md` frontmatter.
- `cisternal/src/cisternal/usage/coverage.py` — Offline transcript skill-opportunity scanner (`SkillOpportunityReport`, `PrecisionRecallReport`) computing Wilson confidence intervals on `loaded_before_action` vs `missed_opportunities`.
- `cisternal/src/cisternal/shadow/mode_state.py` & `scoring.py` — Fail-closed 4-stage shadow ladder (`off`, `shadow`, `advisory`, `enforce`) with `writes_isolated` proof checks and `PROVENANCE_RANKS` Wilson intervals.
- `praxia/.praxia/docs/specs/261016_5894-sensing-reflex-layer.md` & `praxia/scripts/sensing/reflex.py` — Non-blocking daily FFT reflex gates (`G-D`, `G-B`, `G-A`, `G-L`, `G-H`, `G-R`), 7-day debt cooldown, R-03 Anti-Ouroboros (`miner.py`), and R-06 invariant guard exemption (`loops.py`, `reflex.py`).
- `bathos/.praxia/docs/specs/261027_step-back-reviews-advisor-committee-escalation.md` & `bathos/scripts/experiments/validate_stepback_retrospective.py` — Step-back trigger math, Path A/B protocols, Decision D1 non-blocking posture, Level 3 Human Chair Iron Law, §2.2 anti-gaming principles, and retrospective campaigns (`6f792f0d`, `ec49fb00`, `ff94e8bb`).

Queries:
- `rg -n "session_id_var|MAX_RECORD_LINE_BYTES|writes_isolated|compute_wilson_interval" cisternal/src/`
- `rg -n "OUROBOROS_PROVENANCES|hook_class|gate_hook_health|gate_outcome_regress" praxia/scripts/sensing/`
- `rg -n "def stepback_|run_stepback_triggers|snooze_stepback_trigger|get_execution_advisory|SUPERSEDED|pivot_anchor_run_id" bathos/src/bathos/`
- `ls -la cisternal/.praxia/docs/ praxia/.praxia/docs/specs/ bathos/.praxia/docs/specs/`

## Risks

| Risk | Mitigation |
|---|---|
| Static `Top`-fatigue and invariant guard alert storms: widening `dict[str, Any]`, `getattr`, or `**kwargs` to `Top` without separating wrapper-dead paths from data-gated paths, or omitting `guard_class = "invariant"` tags, causes `G-C` to flood developers with unprovable or 0-hit guard debts until observability debts are muted. | Classify static nodes strictly into `Reachable`, `ProvablyWrapperDead`, `DataGated`, and `UnresolvedTop`; exempt `guard_class = "invariant"` and `hook_class == "guard"` per R-06; emit `G-C` debts only on persistent `ProvablyWrapperDead` or `Reachable` anomalies with non-trivial parent denominators. |
| Manifest/code skew and R-03 Ouroboros contamination: a stale `codepath_manifest.json` diverges from deployed runtime commits causing `G-C` misjoins and bogus `retire_candidate` proposals, while dual-oracle synthetic or retrospective test runs leak into `EventPipeline` without `cadence` / `rig_run` provenance. | Stamp `codepath_manifest.json` with `git_sha` and `schema_version`, skipping `retire_candidate` when runtime `git_hash != manifest.git_sha`; mandate `provenance="rig_run"` or `"cadence"` on all synthetic/retrospective fixtures and filter `OUROBOROS_PROVENANCES` in `G-C` and `miner.py` per R-03. |
| Goodhart compliance theater and hollow `G-R` sidecars (Bathos §2.2): online nudges and `G-C` activation targets incentivize agents to emit boilerplate Path A/B reviews (rotating synthetic `reviewer_id`s, citing bare UUIDs, filing `[4,4,4,4,4] CONTINUE`) and abuse `--force-verdict`, while promoted sidecars lack automated `result.json` writers so `G-R` stays silently healthy as wasted GPU compute climbs. | Gate online nudges strictly at `shadow` in `mode_state` until Wilson CIs clear; enforce Path A/B `validate_campaign_evidence` + server-minted `dispatched_at` + upgraded Signal 16/17 checks + `session_start` L1–L3 surfacing; require every promoted `.bth.toml` sidecar to register an automated `result.json` writer evaluated on `excess_spend_avoided` / `missed_opportunity_rate`. |
| Online hook cold-start latency creep (`> 150 ms`): adding stateful ledger scans to `cisternal-hook` pushes `PreToolUse` past its `150 ms` budget and triggers `G-H` `fail_open_rate` debts. | Keep `cli_hook.py` stdlib-only (`fastmcp`-free, zero AST/DuckDB imports), cap session ledgers at `MAX_RECORD_LINE_BYTES = 4096` / `MAX_FILE_SIZE_BYTES = 1_048_576`, and gate new stateful nudges behind `mode_state = "shadow"` latency benchmarks before promotion. |

## Design decisions

- **D1. Acyclic 3-Layer Cross-Repo Dependency Graph.** Keep dependencies strictly acyclic: `cisternal` owns generic zero-import static analysis (`cisternal.analysis`), `codepath()` markers, telemetry/middleware, `assets/validate.py`, `usage/coverage.py`, `cli_hook.py`, and `shadow/mode_state.py` with zero imports from `bathos` or `praxia`; `bathos` consumes `cisternal` (`@cisternal.tool`, `cisternal.codepath()`, `EventPipeline`); `praxia` consumes emitted JSONL telemetry, Claude transcripts, `codepath_manifest.json`, and `.praxia/sidecars/*.bth.toml` offline.
- **D2. Bounded Wrapper-to-Engine Lattice + Scoped Taint (`cisternal.analysis`).** Merge bounded parameter-lattice propagation (`Const`, `FiniteSet`, `EmptyOrNone`, `Top` across local lazy imports), cross-surface MCP/CLI parity and 0-caller orphan auditing, and targeted CFG guard-tree + scoped taint (`read_only=True` -> SQL write, L3 refusal bypass, swallowed invariant exceptions) into one zero-import, `fastmcp`-free AST/CFG pass rather than attempting whole-repo SMT/points-to solving, because Python dynamic dispatch (`_get_item_attr`, `dict[str, Any]`, `**kwargs`) makes unbounded solving brittle while bounded lattice propagation catches every observed Bathos wrapper/state bug cleanly.
- **D3. Hybrid Branch Identification (Auto-Synthesized Static IDs + Semantic `cisternal.codepath()` Markers).** Keep auto-synthesized CFG predicate IDs (`module:qualname:guard_key`) in `codepath_manifest.json` for zero-touch static diffing, while using explicit lightweight `cisternal.codepath()` markers at Bathos regime seams for live DuckDB/G-C telemetry instead of keying 14d/30d denominators on AST digests that churn across benign refactors.
- **D4. Closed-Domain `arg_shape` + `session_id_var` Correlation Bridge.** Populate `session_id_var` at MCP entry in `CisternalMiddleware.on_call_tool` and emit closed-domain `arg_shape` presence/bool/enum bitmasks (preserving CH-6 no-raw-values) plus `codepath.hit` records via producer-thread `_build_record` snapshots, enabling offline `ingest.py` DuckDB joins without hot-path hook overhead or `os.fork()` violations.
- **D5. Two-Timescale Reflex with Strict `shadow` Gating (`mode_state`) and Daily `G-C` / `G-R`.** Direct Bathos fixes (lifecycle seams, parity, snooze/pivot state, Path A/B evidence, symptom-indexed `SKILL.md`) resolve deterministic causes first; online `PreToolUse` / `PostToolUse` stateful nudges enter strictly at `stage = "shadow"` in `cisternal.shadow.mode_state` (emitting `shadow.verdict` only, zero `additionalContext`) until `shadow.scoring` Wilson CIs and `prove_isolation` clear; offline `praxia/scripts/sensing/reflex.py` adds non-blocking Gate `G-C` (`codepath_health`, exit `0`, R-03/R-06 compliant) feeding `miner.py` -> `promote_proposal.py` -> `.praxia/sidecars/<id>.bth.toml` -> Gate `G-R` (`outcome_regress`) with mandatory automated `result.json` writers.
- **D6. Bathos Pilot Remediation Preserving Decision D1, Level 3 Iron Law, and §2.2 Anti-Gaming.** Wire `run_stepback_triggers` at `campaigns.py:add_run_to_campaign` and `runner.py` completion under Decision D1 non-blocking warnings; keep `stepback_resolve` MCP unconditionally refusing Level 3 (`strict_agent_refusal=True`); close Path A/hybrid evidence bypasses via `validate_campaign_evidence(..., min_citations=2)`, Path A `rationales`, and server-minted `dispatched_at`; validate with dual-oracle unit probes plus `rig_run`-tagged retrospective campaigns (`6f792f0d`, `ec49fb00`, `ff94e8bb`).

### Cross-Repo Acyclic DAG and Interface Schemas

```
  +-------------------------------------------------------------------+
  | Layer 1: Cisternal (0 deps on Bathos / Praxia)                    |
  |  - cisternal.analysis (AST/CFG lattice, parity/orphan, taint)     |
  |    -> emits codepath_manifest.json (git_sha, guard_class tags)    |
  |  - cisternal.codepath() + arg_shape + session_id_var              |
  |    -> EventPipeline (producer snapshot -> JSONL)                  |
  |  - assets/validate.py + usage/coverage.py (skill/family closure)  |
  |  - usage/cli_hook.py (<=150ms stdlib) + shadow/mode_state (shadow)|
  +-----------------------------------+-------------------------------+
                                      | consumes cisternal APIs
                                      v
  +-------------------------------------------------------------------+
  | Layer 2: Bathos Pilot (consumes Cisternal; 0 dep on Praxia)       |
  |  - runner.py / campaigns.py:add_run_to_campaign -> triggers        |
  |  - mcp.py / cli_cyclopts.py parity + writable snooze + pivot      |
  |  - Path A/B evidence parity + server-bound dispatched_at          |
  |  - bathos-step-back/SKILL.md + [families]/[verbs] + session_start |
  +-----------------------------------+-------------------------------+
                                      | emits JSONL, manifest, sidecars
                                      v
  +-------------------------------------------------------------------+
  | Layer 3: Praxia Offline Sensing & Reflex (0 runtime import loop)  |
  |  - ingest.py -> DuckDB/Parquet (session_id, arg_shape, provenance)|
  |  - reflex.py Gate G-C (codepath_health, exit 0, R-03 & R-06)      |
  |  - miner.py (R-03/R-06) -> promote_proposal.py -> *.bth.toml      |
  |  - automated <id>.result.json writer -> reflex.py Gate G-R (7d)   |
  +-------------------------------------------------------------------+
```

```json
// codepath_manifest.json (emitted by `cisternal analysis manifest`)
{
  "schema_version": "1.0.0",
  "repo": "bathos",
  "git_sha": "<40-char-sha>",
  "generated_at": "2026-12-16T16:18:00Z",
  "surfaces": {
    "mcp_tools": ["stepback_status", "stepback_trigger", "stepback_run", "..."],
    "cli_commands": ["stepback status", "stepback trigger", "stepback run", "..."],
    "parity_deficits": [
      {"tool": "stepback_run", "surface": "mcp", "kind": "shadowed_param", "param": "reviewer_id"}
    ],
    "orphaned_functions": []
  },
  "codepaths": [
    {
      "codepath_id": "stepback.trigger.near_bound.no_decision_boundary",
      "kind": "semantic_marker",
      "module": "bathos.stepback.triggers",
      "qualname": "evaluate_near_bound",
      "reachability": "DataGated",
      "guard_class": "none",
      "parent_tool": "bathos/stepback_trigger",
      "min_parent_calls": 20,
      "expected_usage": "frequent"
    },
    {
      "codepath_id": "stepback.escalation.l3_agent_refused",
      "kind": "semantic_marker",
      "module": "bathos.stepback.escalation",
      "qualname": "transition_escalation",
      "reachability": "Reachable",
      "guard_class": "invariant",
      "parent_tool": "bathos/stepback_resolve"
    }
  ],
  "taint_findings": []
}
```

### Contemplex Synthesis Record (Session c9928620)

- **D7. Contemplex Winner, Runner-Up Steelman, and Trade-Off Synthesis.** Contemplex session `c9928620` converged on the Acyclic 3-Layer Codepath Telemetry & Reflex Architecture (`ACCEPT`: parameter-lattice + parity/orphan graph + scoped taint in `cisternal.analysis`, `session_id_var` + `arg_shape`, daily `G-C` with R-03/R-06, `validate.py` + `coverage.py` closure, `promote_proposal.py` -> `G-R` sidecars, Bathos pilot remediation + dual-oracle controls; `MERGE`: auto-synthesized CFG manifest IDs + explicit `cisternal.codepath()` markers for telemetry; `DEFER`: online stateful nudge promotion past `shadow`, manual `codepath()` annotations beyond regime seams; `REJECT`: whole-repo SMT/points-to solving, AST/DuckDB in online hooks, static regex prose scoring, default hard-blocking or MCP L3 override). **Strongest Runner-Up Steelman:** A leaner *Bathos-Local Remediation + Offline `G-C`/`G-R` Reflex Without Cross-Repo AST-to-CFG Abstract Interpretation or Online Stateful `PreToolUse` Nudge Ledgers* (relying only on `@cisternal.tool`/manifest signature parity, ~15–20 manual `codepath()` markers, `bth-session-start-hook` 2 KB surfacing, and offline `G-C`/`G-R`) eliminates CFG `Top`-precision maintenance on dynamic Python (`_get_item_attr`, `dict[str, Any]`) and avoids §2.2 nudge-induced compliance theater; the selected winner edges it by scoping `cisternal.analysis` strictly to bounded lattice + 3 high-signal taint sinks and locking online nudges at `shadow` until empirical Wilson CIs justify `advisory`.

## Deferred (with triggers)

| Deferred item | Reopen when |
|---|---|
| Promoting online `PreToolUse` / `PostToolUse` stateful nudge ledger beyond `stage = "shadow"` (`advisory` or `enforce`) | Bathos direct fixes (`FR-12`–`FR-14`) establish a 14-day baseline, `shadow.scoring` Wilson CI lower bounds exceed pre-registered precision/recall gates, and `prove_isolation` reports zero leaked writes |
| Expanding manual `cisternal.codepath()` annotations beyond core regime seams to every intra-function branch | Auto-synthesized CFG branch IDs show unacceptable rename-churn noise in 14-day/30-day `G-C` or `miner.py` denominators |
| Unbounded whole-repo SMT path solving, general alias/points-to analysis, or numeric interval domains | Bounded wrapper-to-engine lattice (`Const` / `FiniteSet` / `EmptyOrNone` / `Top`) misses recurring cross-module aliasing bugs verified in postmortems |
| Automated `skill_patch` application or cross-architecture review-quality grading | Promoted `skill_patch` sidecars demonstrate positive `excess_spend_avoided` and reduced `missed_opportunity_rate` across `>= 2` `G-R` evaluation cycles |

## Owner Rulings (Resolved 2026-12-16)

1. **`session_id_var` propagation across stdio MCP transport (`FR-6`):** Bind client-supplied `_meta.sessionId` first, fall back to `CISTERNAL_SESSION_ID` env var, then `None` (falling back to offline `(workspace_root, timestamp)` join in `ingest.py`).
2. **`cisternal.analysis` validation strictness in `cisternal assets validate` (`FR-4`, `FR-7`):** Emit non-fatal advisories by default for `ProvablyWrapperDead` and scoped contract-taint violations (`read_only=True` -> SQL write, L3 refusal bypass); fail with exit code `1` only when `--strict-analysis` is passed.
3. **`G-C` (`codepath_health`) minimum denominator & `DataGated` suppression policy (`FR-4`, `FR-10`):** Configurable per tool (`min_parent_calls` / `expected_usage` in `codepath_manifest.json` and `[codepath_health.tool_overrides]` in `reflex_thresholds.toml`), since tools differ in expected frequency, while requiring matching manifest `git_sha` and cleared tool-specific `min_parent_calls` floor (default `20` over `14` days) before filing `retire_candidate` for zero-hit `DataGated` branches.
4. **Scope of `advisory` online nudges once `shadow` Wilson CIs clear (`FR-8`):** Restrict live `additionalContext` in `cli_hook.py` strictly to objective hold/lifecycle states (e.g., active L2/L3 holds or missing conclude-time trigger evaluations), never soft mid-campaign `repeated_marginal` advisories.
