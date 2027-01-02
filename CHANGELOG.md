# Changelog

All notable changes to cisternal are recorded here. The project is beta: the public API
(`wire`, `tool`, the telemetry functions, the assets manifest and CLI) is expected to hold,
but may still change before `1.0`. Entries are written per change and grouped under the release
that ships them; unreleased work sits under "Unreleased".

## Unreleased

### Changed

- **An agent's limits are kept on every surface (debt 4796).** Claude, Copilot, Cursor, opencode and Pi exports no longer drop the `tools`, `disallowedTools` or `permissionMode` set in an agent's own file; before, such an agent was written without them and so had every tool. `default_tools` and a manifest's `tools` were already written. Claude writes `tools` and `disallowedTools`. Copilot writes `tools`, and `tools: []` when the file declares an empty list. Cursor and Pi write `tools` as before and print that it is not confirmed there. opencode no longer writes a `tools` list: opencode 1.17.11 rejects it ("Expected object") and the whole configuration fails, so an agent with a tool list is left out and named. An agent with `permissionMode` is left out of Claude, Copilot, Cursor, opencode and Pi, and one with `disallowedTools` is left out of Copilot, Cursor, opencode and Pi. Each such agent is named, with the reason, by the install, dry run, `plugin export`, `assets export` and `assets publish-shared`, and it is not listed in `plugin.json`. A manifest `tools = []` is ignored and printed as ignored. A manifest value still replaces the agent file's, and a line names the file's value when the manifest lists a tool the file does not, or drops a denied one. A limit given twice, or merged in with `<<`, leaves the agent out. Frontmatter that cannot be read leaves the agent out only if a tool or permission setting seems to be in it; otherwise the agent is written as before with a printed line. The exporters never delete files, so a file already in `--out` for an agent left out over a limit is named, and `assets install` refuses while it is there. `--prune-shadowed` no longer moves a user's copy of an agent that was left out. `plugin repo-bundle` and its `--check` print the same lines. An unknown key in an agent file is printed and the agent is still written, as before. An agent that declares no limit is written exactly as before. A bundle snapshot made by 0.3.0 or earlier does not record limits, so its agents without tools are written as before with a printed line, except for Antigravity. A snapshot made by a version between 0.3.0 and this change may leave out more agents than it should: run `cisternal assets snapshot` again. Antigravity still leaves out every agent with a limit.

## 0.4.0 (2027-01-02)

### Added

- **Antigravity exports agents and a version (debt 2954).** Each agent with a body and a description is written to `agents/<name>.md` with `name` and `description`, so agy loads it. `plugin.json` now declares the bundle's `version`, which agy needs to list the plugin. An agent with a tool limit is left out and the install, dry run, `plugin export` and `assets export` print one line naming it and the reason. agy 1.6.7 does not show which tool names its agent `tools` field accepts, so no limit is translated and every agent with a limit is left out rather than exported with wider access. That includes an agent whose source has a setting cisternal does not know (`tools`, `disallowedTools` or `permissionMode` in the agent file, for example), an empty or malformed tool list, or frontmatter that cannot be read. Such settings are recorded on the agent and in bundle snapshots. A snapshot from an earlier version does not record them, so an agent without tools in it is left out until `cisternal assets snapshot` is run again, and `assets snapshot --check` reports that snapshot as out of date. The export never writes a `model` key. An offline test runs `agy plugin validate` on the export with an empty HOME, and is skipped when agy is missing.

### Changed

- **doquet 0.6 and 0.7 are allowed.** The runtime dependency is now `doquet>=0.4.1,<0.8`. doquet 0.7 gives ruling pages a layout for tablets and wide screens. A choice option may carry `detail`, a second line under its label; a blank or non-string `detail` used to be dropped and is now refused.
- **jcode export writes the files jcode reads (debt 3416).** The export now writes `.jcode/mcp.json` and `.jcode/skills/<name>/` (with resources). **It no longer writes `plugin.json`, `marketplace.json` or `agents/`:** jcode 0.81.1 does not read them (owner decision, 2026-12-31). Agents, the marketplace, commands, hooks, skills with no body and MCP servers that are not started by a command are left out, and the export prints one line for each. Sites that copied `plugin.json` or `agents/` from a jcode export must read `.jcode/` instead. Exporting over an earlier export does not delete the old files.

- **opencode export is checked by opencode (debt 3414).** The export keeps the flat `mcp.<name>` form, which opencode 1.17.11 accepts. Its `mcp.servers` form exits 1 in `opencode debug config`, so the change proposed in the debt is not made. The output is unchanged. A test runs `opencode debug config` on the export with an empty HOME and fails if a server is not listed. It is skipped when opencode is missing.
- **pi export says that a package does not carry MCP servers (debt 3415).** The pi export still writes `.pi/mcp.json`, which pi reads from a trusted project. pi's docs say `pi install` does not load it. When the bundle has MCP servers, the export prints one line saying where to copy them. The statement comes from pi's docs and was not tried with pi. The files written do not change.

### Fixed

- **Antigravity install refuses a duplicate MCP server name (debt 3722).** Before `agy plugin install` writes anything, the install and its dry run read the Antigravity home (`~/.gemini`) and compare the bundle with it. A server name already in `config/mcp_config.json` or in another installed plugin's `mcp_config.json` refuses the install and names the file and the server, because agy then fails to start. A skill or agent with the same name is reported and does not block. Skills and agents are also compared with the user's own folders under `~/.gemini`. The bundle's own installed copy is not a clash, so reinstalling works. A file or folder that cannot be read is reported as unknown, not as clean. Only names are read; env and command values are never printed.
- **Antigravity MCP env no longer shadows an inherited variable (debt 3417).** An env entry whose value is exactly its own placeholder (`KEY = "${KEY}"`) is left out of `mcp_config.json`, so the server inherits KEY and agy does not pass the literal text `${KEY}`. A placeholder that is renamed or embedded in other text cannot work that way, so it is kept, and the install and export print the variable's name, never a default value. Literal values are unchanged.
- **Withheld provenance names its paths (debt 3957).** When a sidecar's sha is withheld, the warning names up to three paths for each non-zero count of mismatched, missing and extra files, and for skipped entries, e.g. `2 mismatched (a.py, b.py), 0 missing, 300 extra (out/1, out/2, out/3, +297 more)`. A path with a newline or control character is shown with its repr so the warning stays on one line, and a very long path is shortened. The counts and their order are unchanged.
- **No warning for an empty `.mcp.json` (debt 3624).** A registration file that is empty or only whitespace is read as having no registrations and logs at DEBUG. A malformed file still logs a warning.
- **A conflict when versions and dates disagree (debt 4674).** A ruling that is not imported is now reported as a conflict (exit 1) when it is later than the stored answer with the highest `ruling_doc_version`, and would change it, as well as when it is later than the latest-dated stored answer. Importing a stored ruling again is still skipped. What is written does not change.
- **Probes are mixed among findings (debt 4673).** A ruling packet no longer puts every probe first. The cap and the SVG budget still select probes before findings, but probes then take slots spread evenly over the packet, derived from a sha256 of the item ids, and findings keep their order. The same items give the same order, and `sheet_only` follows that order. Owner decision, 2026-12-30: some probes go unanswered when a session stops partway through a packet.

### Upgrading

The jcode export no longer writes `plugin.json`, `marketplace.json` or `agents/`, and a bundle snapshot made by an earlier version should be made again with `cisternal assets snapshot`, so that its agents reach the Antigravity export. See "Added" and "Changed" above.

With doquet 0.7, `to_ruling_v2` and the ruling page refuse some blind packets that were accepted before. The error names the adapter.

- **Prefilled answers.** `default_verdicts`, or a non-empty `default_rewrite`, is refused, because the page would open with that answer selected. An adapter that prefills answers must build a triage packet (`show.triage_meta` on every item).
- **More forbidden names.** `predicted_label`, `judge_reason`, `model_verdict`, `prior_verdict`, `suggested_answer`, `suggestion_text` and `agent_suggestion` are refused as keys in card data and in `labels`.
- **Near misses.** Field names in card data are compared with separators ignored, so `suggestedLabel` and `suggested-label` are refused like `suggested_label`. Keys in `labels` still match exactly. The loose match also applies to the action names used as keys in `fields_required_for`.
- **Empty boxes.** On a blind page the reviewed and candidate boxes are no longer filled from the card data, so every box starts empty. A blind `flow_lock` or `needs_quote` ruling can therefore be saved with empty boxes. Name the boxes in `fields_required_for` to require them: an ack answer can require the quote, an approve answer any of the three.

## 0.3.0 (2026-12-30)

### Added

- **Shadow abstentions and coverage (backlog 7609).** `cisternal.shadow.emit_abstain` records that a feature looked at a subject and gave no verdict (`shadow.abstain`). `emit_override` records that a person rejected an outcome or undid an applied action (`shadow.override`, kind `override` or `restore`). A subject's latest verdict or abstention decides its state. `shadow score` reports coverage (verdict subjects over verdict and abstained subjects), or "not recorded" when there are no abstentions. `shadow check` reports coverage, the abstention count and the verdicts it dropped per version. New optional settings: `[scoring] records_abstentions`, `[scoring] stratum_field` and `[promotion] min_coverage`. A feature with abstentions but no verdict exits 1 with `all_abstained`.
- **Shadow health and override (backlog 7609).** `cisternal shadow health <feature>` reads the new optional `[ladder] stage_since` (a date and time with a zone) and `proven_version`, and the new `[demotion]` table. Records made before `stage_since` do not count; a label counts only when it was itself made since then (`ruled_at` when present). Rules: override and restore counts, precision and false-positive rate once there are enough new labels, coverage, and an unproven version (the newest verdict or abstention comes from a version other than the proven one). With `stratum_field` it also shows the figures per stratum. It exits 1 when a rule fires, 2 when there is nothing to judge, 3 for a settings mistake (checked at `advisory` or `enforce` only), and 0 otherwise. It is read-only: a person still commits any stage change. `cisternal shadow override <feature> <subject_key> --kind override|restore --reason TEXT --actor NAME` writes the record that health counts. Mode-file loading only checks the names, types and ranges of the new settings, so a mistake in `[demotion]` never switches a feature off.

### Upgrading

- Mode files without the new settings behave as in 0.2.2. cisternal 0.2.2 and older reject the new settings, so raise a project's minimum to `cisternal>=0.3.0` before adding any of them.

## 0.2.2 (2026-12-30)

### Fixed

- **A newer owner answer is no longer dropped silently, and an older page answer no longer replaces a newer sheet answer (debt 4557).** When a ruling document is later than the stored owner label for the same item and would change its label or rewrite, but its version is not higher, the import keeps the stored answer, writes nothing, and lists the item in the new `conflicts` field of the import report. `cisternal shadow import-labels` then prints one line per conflict to stderr and exits 1. For a page item, re-ruling it on the page with a higher rev settles it. For a sheet-only item, which has no page version, the line names the item's id in `labels.json` and says to set its `doc_version` to a number higher than the stored one (1 if it has none) and import again. A sheet answer has no version, so a page ruling that would replace it is compared by `ruled_at`: an older page ruling is skipped and writes nothing, a later one is imported, and a missing or unreadable `ruled_at` keeps the previous behaviour. Versioned rulings still compare by rev: a higher rev is imported. An older or same-time answer whose rev is not higher is still skipped, and re-importing the same answer still exits 0.
- **The offline sheet no longer reveals probes or subject keys.** The sheet's embedded packet is built from an allow-list: each item carries only its client id, `show` and `answer`, and `sheet_only` lists client ids. It no longer carries real item ids, subject keys, feature names, probe flags or the packet origin (debt 4117). The allow-list chooses fields only: each item's `show` and `answer` are copied as the adapter wrote them, so an adapter must keep ids and subject keys out of those two fields. The packet file is unchanged, and the labels downloaded from the sheet import by client id as before. Labels from an older sheet that use real ids still import.
- **Required boxes reach the page for ack and approve (debt 4570).** A `fields_required_for` set on an ack or approve answer (for example `{"approve": ["quote", "reviewed"]}`) is now sent to the ruling page. It was dropped before. Other kinds never send it, and a malformed value is refused with an error that names the adapter. This needs doquet 0.4.1, so the runtime dependency is now `doquet>=0.4.1,<0.6`.
- **Plugin command failures always reach the terminal (debt 4107).** `plugin install`, `plugin update` and `plugin export` print a failure as `error: <message>` to stderr and still exit 1. The message used to go only to the `cisternal` logger, so a host that hides that logger showed nothing. The same failure is also logged at DEBUG, so it appears once on screen under default logging.
- **`plugin update --dry-run` checks what is installed (debt 4661).** It runs the update's marketplace and install checks: a conflicting marketplace registration and an install that is not there are refused with the real update's error and exit 1. It then prints one `would update` line per out-of-date install with its scope and installed version, or the same "already up to date" line the real update prints. It does not run the bundle's hook scripts, so the real update can still refuse a bundle whose hooks fail their smoke check. It needs the `claude` (or `agy`) command to be available, because it lists installs first. It still writes nothing. `plugin install --dry-run` is unchanged.
- **Lazily exported names have their types for type checkers (debt 4245).** `cisternal.wire`, `WiredRegistry`, `codepath`, `compute_arg_shape`, `emit_skill_opportunity`, `emit_tool_shape`, `write_bundle`, `AssetSpec`, `AssetBundle`, `registry_assets`, `Emitter`, `ClaudeEmitter`, `WorkspaceContextMiddleware`, `shadow` and `analysis` now resolve to their real types under `ty`. Before, a call such as `cisternal.codepath(...)` was reported as "not callable". Runtime loading is unchanged: `import cisternal` still loads no fastmcp, export, shadow or analysis module.

## 0.2.1 (2026-12-30)

### Changed

- **doquet 0.5 is allowed.** The runtime dependency is now `doquet>=0.3.1,<0.6`. doquet 0.5 fixes ruling pages that saved an answer when a key was pressed behind the keyboard shortcuts dialog. No cisternal code changed.

## 0.2.0 (2026-12-28)

### Changed

- **Gateway: the person-token time rule now limits only the time left on the token.** A Cloudflare Access Managed OAuth token keeps `iat` at the first sign-in and gets a new `exp` about 900 s ahead on each refresh, so the old `exp - iat` and `iat` age limits refused every refreshed token 30 minutes after sign-in. The gateway now refuses a person token only when `exp - now` exceeds 3600 s plus the 60 s clock skew (`PERSON_MAX_REMAINING_SECS`). The sign-in age limit is removed with no replacement. `iat` is still required and may not be in the future, and expiry, `nbf`, signature, audience, issuer, type, host and email checks are unchanged. The refusal reason stays `lifetime_exceeded`.
- **Ruling pages are always doquet/2.** Every answer kind is supported. An item without a card, or with an invalid ruling, is refused and names the adapter. `to_ruling_v1` is removed. The offline sheet is unchanged. The runtime dependency is now `doquet>=0.3.1,<0.5`. A packet file saved without cards can no longer be rendered as a page. Import keeps the latest answer when two documents name the same item. Build a new packet instead of rendering again a packet whose page was published by an earlier version, because answers already imported from the old page can block later ones.

## 0.1.20 (2026-12-21)

### Changed

- **Ruling pages can show doquet v2 cards.** The runtime dependency is now `doquet>=0.3,<0.4`. A ruling item may carry an optional v2 card. `cisternal shadow packet` stores the card. The default JSON, the offline sheet, and the v1 page leave the card out. `cisternal shadow page` renders a doquet v2 page when every item has a card and a binary or tags answer. Otherwise it renders the v1 page and logs which adapters have items that lack a card or use an answer kind other than binary or tags. The page command's JSON summary reports the schema. The v2 control keeps the item's labels, swipe, and defaults.
- **A v2 page uses derived item ids.** The page refuses to build, and names the adapter, when a card, data, facets, ruling, or text repeats any item's real id or a subject key of 8 or more characters. Shorter subject keys are not checked. `cisternal shadow import-labels` maps the derived ids back, so rulings from v1 and v2 pages import the same way. A packet file written with cards cannot be read by cisternal 0.1.19.

## 0.1.19 (2026-12-17)

### Fixed

- **Gateway: a cancelled plugin start-up no longer leaves the plugin dead.** A child whose start-up is cancelled (client disconnect or call timeout) now gets backoff and automatic restart instead of staying in `starting`. The process the cancelled start already launched is also stopped, so it no longer runs without a session and blocks the restart, even if the call is cancelled again during that clean-up. Affects 0.1.18.

## 0.1.18 (2026-12-17)

### Added

- **Remote tool gateway behind Cloudflare Access (`cisternal.gateway`).** Added remote MCP/CLI gateway support behind Cloudflare Access. PR #105.
- **Static codepath analysis, codepath telemetry, and shadow nudge ledger (`FR-1`–`FR-8`, spec `261216`).** Added `cisternal.analysis` static reachability & codepath site discovery with `cisternal assets validate --strict-analysis`, runtime `cisternal.codepath(...)` & `emit_skill_opportunity(...)` emitters plus session `cwd` emission, and the shadow nudge ledger (`cisternal.telemetry.nudge_ledger`). PR #107.

## 0.1.17 (2026-12-16)

### Changed

- **Ruling page renders through doquet (`ruling.v1`).** `render(packet, "page")` now returns `doquet.standalone_page(to_ruling_v1(packet))`; new runtime dependency `doquet>=0.1,<0.2`. The page no longer exposes `is_probe` or `subject_key` (blind leak). The epistemic mode is derived per packet: all items with a `show.triage_meta` object → triage, none → blind, mixed → refused (`mixed_epistemic_mode`). `cisternal shadow page`/`sheet` exit 2 on a refused packet. The offline sheet is unchanged. PR #101.

### Fixed

- **Owner skips import as `deferred`, not refused.** `ImportReport` gains `deferred`; a skipped card stays open and no longer makes `cisternal shadow import-labels` exit 1. PR #103.

## 0.1.16 (2026-12-15)

### Added

- **`cisternal.layered_setting`, scoped log-dir resolution, and extended consumer registration (`Ecosystem S1`).** Added the stdlib-only 5-layer setting resolver (`resolve_setting`, `ResolvedSetting`, `LayeredSettingError`), `exclude=` parameter on `cisternal.wire()`, `cisternal.provenance_ignore_patterns` entry-point discovery with `is_exempt_untracked_file` and `extra_exclude_patterns`, scoped `resolve_log_dir(..., consumer=None, extra_env_vars=())`, stdlib `VerbSpec` and extended `Registration` metadata (`legacy_log_dir_env_vars`, `error_envelope_kind`, `surface`, `cli_verbs`) with `discover_all_registrations()`, and the AST downstream-blindness CI gate (`tests/test_downstream_blindness_lint.py`). PR #98 (#4061).
- **Generic `PreToolUse` path-and-URL policy hook (`cisternal.usage` WP23).** Added consumer-configurable path and URL policy checking for `PreToolUse` hook dispatch. PR #97.

### Changed

- **Purified `cisternal` substrate modules for downstream blindness.** Generalized all 16 downstream-aware modules under `src/cisternal/` to consumer-neutral primitives (`OkFalseEnvelopeAdapter`, `OkOrErrorCodeAdapter`, `ErrorAndMessageAdapter`, `namespace="cisternal"`) and isolated sunset-dated `v0.1.x` compatibility shims in `adapters/_legacy_aliases.py`, `provenance/_wire_compat.py`, and `telemetry/_legacy_env.py` (scheduled for removal in `v0.2.0`). PR #98 (#4061).

## 0.1.15 (2026-12-14)

### Added

- **MCP workspace context middleware and CWD AST lint (`cisternal.workspace`, `cisternal.adapters.workspace_middleware`, `cisternal.registration.cwd_lint`).** Added stdlib-only request-scoped workspace resolution (`resolve_workspace_root`, `workspace_root_context`, `AmbiguousWorkspaceRootError`) and `WorkspaceContextMiddleware` (integrated into `CisternalMiddleware` via `workspace_context=True`) to resolve MCP `project_root` / `workspace_root` arguments and MCP `roots` URIs fail-closed without relying on process CWD. Added `audit_mcp_cwd_usage` AST linter to detect bare process-CWD usage (`Path()`, `Path(".")`, `os.getcwd()`) in MCP tool modules. PR #95.
- **`cisternal-core` v0.1.0 workspace package and tag-routed publish workflow.** Added the stdlib-only `packages/cisternal-core` workspace package (pack format, probe-record core, comparison protocols, and synced v1 parity schemas; `cisternal` now depends on `cisternal-core>=0.1.0`) and updated `.github/workflows/publish.yml` to route `cisternal-core-v*` release tags to `--package cisternal-core`. PR #91, PR #92, PR #94.
- **Canonical `ruff`/`ty` lint baseline and `cisternal lint-config` CLI.** Added shared canonical `ruff` (including `S110`) and `ty` baseline validation (`cisternal.lint_config`, `src/cisternal/assets/data/lint_baseline.toml`), exposed `cisternal lint-config check|show` in the CLI, and cleaned remaining `S110` sites. PR #93 (#1533).

## 0.1.14 (2026-12-04)

### Added

- **Scope-aware `post_install` callback on `PluginSpec`.** `PluginSpec` accepts an optional
  `post_install: Callable[[PostInstallContext], None]` hook invoked after `<tool> plugin install` or
  `<tool> plugin update` completes (and on `--dry-run`, with `ctx.dry_run=True`, before returning).
  `PostInstallContext` carries `surface`, `scope`, `dry_run`, `require_installed`, and `spec`, and is
  lazily exported from `cisternal.plugin`. PR #88.
- **Pre-install and pre-publish smoke gate for bundled `PreToolUse` hooks.** `cisternal.export` exports
  `smoke_check_hooks`, `benign_pretool_envelope`, and `validate_allow_output` (`cisternal.export.hook_smoke`)
  to probe bundled hook scripts on Antigravity, Claude Code, and Cursor surfaces before installation or
  publication. Bundled hook commands must resolve inside the bundle without symlink escape, execute directly
  (`+x` with shebang) or via a bare runtime interpreter without shell metacharacters, inline command
  substitutions, or unsafe inline environment overrides (including `PATH`, `HOME`, `SHELLOPTS`, `LD_*`,
  `DYLD_*`, `PYTHON*`, `BASH_*`, `NODE_*`, `ZSH_*`, `OPENSSL_*`, and `ZDOTDIR`), and emit a valid
  surface-specific allow response on a canonical benign probe (`beforeShellExecution` vs `preToolUse`
  honoring explicit Cursor event names). `plugin install`/`update` (`claude_install`, `antigravity_install`),
  `publish_bundle` (`assets publish-shared`, `assets update-all`), `write_repo_bundle`, and `cisternal assets
  install` stage, verify materialization, and smoke-check hooks fail-closed before writing output or invoking
  `claude`/`agy`. PR #89, Debt 3838.

## 0.1.13 (2026-11-25)

### Added

- **Claude bundles ship hook scripts.** A `[[plugin.hook_specs]]` entry with a `path` key now has its script written
  into the Claude plugin bundle at `hooks/scripts/<file name>`, and its command becomes
  `"${CLAUDE_PLUGIN_ROOT}"/hooks/scripts/<file name>`, so the hook runs on a machine that does not have the tool's
  repository. A new optional `resources` list on the entry ships helper files beside the script (Antigravity bundles
  write them beside their script too). Entries without `path` are unchanged, as is Cursor and Copilot output.
- **Bundle files that start with `#!` are written executable** (mode 0755).

### Changed

- **A hook entry that cannot be bundled safely is left unbundled, with a load warning.** This covers a `script` with
  whitespace, a backslash or a `..` segment, a file name outside `[A-Za-z0-9._-]`, a `path` or resource that resolves
  outside the manifest root, an empty file, and a file name already used by an earlier hook file with different
  content. Such an entry keeps its literal `script` as the command.
- **A file that is not valid UTF-8 now produces a load warning instead of raising.** This applies to skill and agent
  bodies as well as hook files.

## 0.1.12 (2026-11-24)

### Added

- **Shadow ruling flow: owners rule on a claude.ai page, agents read the answers back.** `cisternal shadow packet`
  builds a ruling packet for the items a session touched, `cisternal shadow page` renders it as a private ruling page
  (answers are saved to the reserved `cisternal_rulings` collection), and `cisternal shadow sheet` renders the same
  items as an offline `labels.json` sheet. `cisternal shadow import-labels` folds the owner's rulings into the store
  the packet came from, or writes a standalone `shadow.label` JSONL with `--labels-out` (binary items only). A
  `labels.json` sheet import needs `--confirm-owner`, which only the owner's own `!` line may pass. The
  `closing-session` skill describes the close-out and pickup steps.
- **Agents cannot write rulings.** A PreToolUse guard denies `ArtifactData` writes to `cisternal_rulings` (including
  batches that touch it) and denies a Bash call that runs `cisternal shadow import-labels --confirm-owner`, whether
  invoked as `cisternal`, `uv run cisternal`, `python -m cisternal` or by path. It fails closed: a call whose target
  cannot be read, or a guard that raises, is denied. The guard is active only once the 0.1.12 plugin is installed
  (`cisternal plugin update`).

### Changed

- **Ruling documents are versioned by `rev`.** The page writes an integer `rev` on each saved answer (the previous
  saved rev for that item, or 0, plus one). The importer uses a document-level integer `version` when present, else
  `rev`, so a lower version arriving after a newer import is skipped and a higher one supersedes it.
- **Tag answers need a severity.** On the page, Save is disabled until at least one severity is chosen, and tapping a
  chosen severity again clears it. "Fine" remains a separate explicit answer.
- **The "too large for this page" list shows the item text,** or "(no text)", and never the internal item id.

### Fixed

- **`import-labels` on a directory without `cisternal_rulings/` is a usage error (exit 2)** with a message naming the
  missing directory. It used to import nothing and exit 0.

## 0.1.11 (2026-11-19)

### Fixed

- **A pushed submodule no longer withholds the git sha.** `myxcel push` copies a submodule's files, so
  `vendor/cimist` is populated but has no `.git`, and the pin-only gitlink check reported it as mismatched and listed
  its files as extras (bathos recorded `git_hash="unknown"`). The writer now also records
  `submodules[<path>] = (tree, files)` from the pinned commit's tree, and the reader verifies a populated gitlink
  directory by content: tampered files are `mismatched`, absent ones `missing`, anything else under it an extra (a
  `.gitignore` inside the submodule cannot hide files). A submodule that is dirty, nested or unreadable still fails
  closed. `manifest_version` is unchanged, and older readers ignore the new key and fail closed as before. The new
  `submodules` field is trusted as far as the manifest itself, since the pushed copy has no `.git` to resolve the pin.
  `TreeVerification.verified_submodules` lists what was verified. Debt 3483, PR #84.
- **The verify budget is configurable and scales with manifest size.** `DEFAULT_MAX_SECONDS = 60` was hard-coded.
  `verify_tree(max_seconds=None)` now resolves argument > `CISTERNAL_PROVENANCE_MAX_SECONDS` (`none` or empty means
  default) > `[tool.cisternal.provenance] max_seconds` in the nearest `pyproject.toml` >
  `[provenance] max_seconds` in `${XDG_CONFIG_HOME:-~/.config}/cisternal/config.toml` > default. The default is
  `clamp(0.5 s x files, 60 s, 900 s)`; configured values are used exactly. `TreeVerification.budget_seconds` and
  `budget_source` say which layer decided, and a malformed value fails verification loudly (`malformed provenance
  budget: ...`) instead of falling back. A local `DEFAULT_MAX_SECONDS` hand-patch is undone by this release.
- **The Copilot export writes MCP servers in the shape the Copilot CLI validates.** `command` was written as a list and
  `args` was missing; the Copilot CLI's own schema (read from its installed package) wants `command` as a string and `args` as
  a required string list, and its plugin docs show the same. The program is now `command` and the rest of the command line is
  `args`, in both `plugin.json` and `.mcp.json`. Rust-parity output is unchanged. Runtime behaviour of the installed CLI on the
  old shape was not probed (plugin servers are not visible to `copilot mcp list` offline). Debt 3413.

## 0.1.10 (2026-11-16)

### Added

- **`cisternal telemetry where` lists how to set telemetry on each surface.** A "how to set it" section
  (text, and `how_to_set` in the JSON report) names the route for Claude Code, Antigravity, opencode,
  Copilot, Cursor, jcode and pi, and the machine file. The same list prints on every surface: `where` does
  not detect which one it runs under, and each line says what its claim rests on (a validator message,
  second-hand docs, "not documented"). Spec `261116_cross-surface-plugin-config`.

### Changed

- **An unexpanded placeholder in a telemetry behaviour variable means no opinion.** A value that is
  wholly `${NAME}`, `${NAME:-text}`, `{env:NAME}`, `$NAME` or `%NAME%` in `CISTERNAL_TELEMETRY_SPANS` or
  `_SHADOW` (a surface that passes a placeholder "as written", as Antigravity's validator says it does) is
  now ignored with a one-time stderr notice, so it can no longer fail a setting closed (`where` exiting 3,
  the consumer resolving the behaviour off). Any other unrecognised value still raises.

## 0.1.9 (2026-11-16)

### Fixed

- **`cisternal.telemetry_setting` no longer raises on two odd environments.** A deeply nested
  `settings.json` raised `RecursionError` out of the resolver; it now fails closed like any unreadable
  file (the behaviour resolves to off and the decision carries an `error`). A deleted working directory
  raised `FileNotFoundError` from the repository-root search; it now means no repository root, so the
  `pyproject.toml` layer is skipped.

## 0.1.8 (2026-11-16)

### Added

- **`cisternal.telemetry_setting`**: one resolver for whether a consumer's telemetry behaviour is on,
  for two behaviours, `spans` (span timing) and `shadow` (shadow-ladder records). Order, first hit
  wins: explicit argument; `CISTERNAL_TELEMETRY_SPANS`/`_SHADOW`; `CISTERNAL_TELEMETRY`;
  `[tool.cisternal.telemetry]` (then `.<consumer>`) in the repository's `pyproject.toml`; the user's
  saved Claude Code plugin option, read from `settings.json` (read-only); `[telemetry]` (then
  `[telemetry.<consumer>]`) in `~/.config/cisternal/config.toml`; the consumer's registered default;
  off. `TelemetryDecision` says which layer and file decided. A consumer registers its defaults
  through the `cisternal.telemetry_consumers` entry-point group or by passing `registration=`.
  The saved option is read from the `pluginConfigs` entries for the plugin, whichever Claude Code scope
  installed it; `enabledPlugins` only chooses between several marketplaces' entries. A saved plugin
  option that cannot be read (bad JSON, a value outside `inherit|on|off`, several entries that cannot
  be told apart) fails closed: the behaviour resolves to off and the decision carries an `error`.
  `set_machine_value` / `set_telemetry_setting` write `[telemetry.<consumer>]` in the machine file
  (table-aware, other lines preserved, validated with `tomllib` before an atomic replace) and report
  when a higher layer overrides the write.
- **`cisternal telemetry where --consumer NAME [--json]`**: read-only report of the deciding layer
  and file for each behaviour, the records and mode-state directories, and whether shadow is "on but
  inert". Exit 0 ok, 1 a saved plugin option failed closed, 3 a configuration is malformed.
- **Manifest `[plugin.telemetry]` and `[plugin.config.<key>]`**, loaded into `AssetBundle.telemetry`
  and `AssetBundle.config_options` (new `TelemetryAsset` and `ConfigOptionAsset`). The Claude export
  renders `[plugin.config.*]` as `plugin.json` `userConfig` and nothing else: no `${user_config.*}`
  placeholder reaches `.mcp.json`, hook commands or any other surface. Snapshots omit the new fields
  when unused, so committed snapshots do not go stale under `assets snapshot --check`.

### Changed

- `cisternal.probe.telemetry_env.consumer_telemetry_enabled` (and so `telemetry doctor`) now asks the
  resolver for the consumer's `spans` behaviour. Unset is still disabled for a consumer with no
  registered default, and `all`/`1`/`true`/`yes` or the consumer's name still enables it. Two edge
  cases change: an empty `CISTERNAL_TELEMETRY`, or one naming a different consumer, used to mean
  "disabled" and now means "no opinion" (lower layers decide); and `off`/`none`/`0`/`false` now
  disables explicitly, overriding every file layer. `CISTERNAL_TELEMETRY` also accepts a
  comma-separated list.
- `tests/conftest.py` gains an opt-in `isolated_user_config_dirs` fixture (empty temp `XDG_CONFIG_HOME`
  and `CLAUDE_CONFIG_DIR`), used by the four `*_telemetry_cutover.py` tests so a developer's real
  machine config and Claude Code settings cannot leak into the gate they exercise.

### Fixed

- `EventPipeline.shutdown()` drains records already on the queue before it
  stops the listener. A `True` return from `cisternal.shadow.events.emit_*`
  means the record was enqueued, not that it has been written.

## 0.1.7 (2026-11-10)

Two new subsystems: the shared shadow-development pattern (`cisternal.shadow`) and tool-surface
triage (usage counting, a prune list, guidance-coverage lint and Claude Code hooks). Neither changes
existing consumer behaviour unless adopted: manifests and packaged snapshots from 0.1.6 validate and
pass `assets snapshot --check` unchanged.

**Upgrade order for the cisternal plugin itself:** upgrade the installed tool first (it now ships a
`cisternal-hook` command), then run `cisternal plugin update claude`. Updating the plugin first
leaves its hooks pointing at a command that does not exist yet.

### Added

- **`cisternal.shadow`** (#71): mode-state TOML ladders (`off -> shadow -> advisory -> enforce`),
  non-blocking verdict and label telemetry, a scoring engine, `cisternal shadow score` and
  `cisternal shadow check` (read-only promotion gate), and the `prove_isolation` pytest helper.
  Ships the `developing-in-shadow` skill. `cisternal.shadow` is loaded on first access.
- **Tool-surface triage** (#72): `cisternal usage` (MCP, CLI, skill and ToolSearch usage across
  transcripts, stratified main vs subagent sessions), `cisternal prune-list` (drop /
  enable-per-project recommendations with session and calendar floors), `cisternal skill-coverage`,
  and the `triage-tool` skill.
- **Manifest `[families]` and `[verbs]`**, plus skill frontmatter `covers_families` and
  `distinctive_strings`. `assets validate` reports uncovered families as advisories. It treats a
  dangling `mcp__` tool reference as fatal only when that server's tool inventory is known, and runs
  a static honesty lint on skills that declare `distinctive_strings` (`--baseline-ref` compares
  against a git ref).
- **Claude Code hooks** in cisternal's own plugin: a `PreToolUse` (Bash) hook that suggests the
  equivalent MCP tool for a CLI command, and a `PostToolUse` (`mcp__.*`) per-session error ledger.
  Both run the new `cisternal-hook` console script (`cisternal.usage.cli_hook:main`). The median
  measured start-up is about 110 ms, against 210 ms through the full CLI.
- `NormalizedError` and `normalize_error` / `normalize_exception` on adapters. They have no
  production callers yet.

### Changed

- **Sessions data has no baked-in location.** `resolve_sessions_dir` resolves, in order: explicit
  argument, `$CISTERNAL_SESSIONS_DIR`, `[tool.cisternal] sessions_dir` in `pyproject.toml`, then
  `sessions_dir` in `${XDG_CONFIG_HOME:-~/.config}/cisternal/config.toml`. If none of these is set,
  it returns `(None, "unconfigured")`. `<tool> plugin install|update` writes the config entry (and
  says so on stderr) when the bundle ships `cisternal-hook` hooks and the key is absent. Hooks
  never write config, and unconfigured hooks do nothing.
- `plugin.config.write_user_config` takes `key=` and `comment=`. The default call is unchanged.
- The test that drives the real `claude` CLI is opt-in (`CISTERNAL_E2E_CLAUDE=1`) and gets a
  minimal environment (#73).

### Fixed

- The registration cache (`active_servers.json`) is reused only when a fingerprint of its inputs
  matches. Before, a cache built in one project was served in others, and Claude Code's constant
  rewrites of `~/.claude.json` invalidated it on almost every call.

## 0.1.6 (2026-11-02)

A project whose submodules are checked out at their pinned commits can now be verified by the
tree manifest instead of always reading `hash=unknown`. Consumers that read manifests (bathos,
alynxr) need this release to accept such a manifest; myxcel needs it to write one.

### Changed

- **Pinned submodules no longer force `hash=unknown`.** The tree manifest records a submodule
  gitlink as a `160000` entry carrying its pinned commit, verified at build time (initialised,
  HEAD equals the pin) and, on the no-`.git` reader, by the path being absent or an empty
  directory. A submodule that is uninitialised, at a different HEAD, or unreadable is `skipped`
  (`gitlink-uninitialized:`, `gitlink-mismatch:`, `gitlink-unreadable:`) and still withholds the
  sha, as does any plain directory or untracked nested repo. The verdict covers the pin, not
  submodule code on the host. Readers without this change reject a `160000` entry as an
  unparseable manifest and withhold the sha.
- `TreeManifest.from_dict` now rejects non-string `declared_dirs`, `extra_excludes` and `skipped`
  entries (they were accepted and could crash the withheld-sha warning).
- The withheld-sha warning names skipped entries instead of reporting "0 mismatched, 0 missing, 0 extra".

## 0.1.5 (2026-10-25)

### Changed

- **cyclopts 5.x is allowed** (`cyclopts>=4.18.0,<6`, was `<5`). cyclopts 5 no longer turns
  underscores into hyphens in command names, so CLI commands are now called by their registered
  name (`failing_cli_tool`, not `failing-cli-tool`). The full suite passes on cyclopts 5.3.0.

### Fixed

- **Cursor MCP servers now load.** The Cursor export wrote MCP servers to `.mcp.json`
  (Claude's file name, which Cursor ignores) and inline in `plugin.json`, with `command` as
  an argv array. It now writes a root `mcp.json` in Cursor's stdio shape
  (`{"type": "stdio", "command": "<str>", "args": [...], "env": {...}}`, empty
  `args`/`env` omitted) and points `plugin.json` at it with `"mcpServers": "./mcp.json"`,
  matching Cursor's published plugins. Installs patched by hand can be re-exported as-is.

## 0.1.4 (2026-10-23)

`<tool> plugin install|update` can now install into Antigravity.

### Added

- **`plugin install antigravity` / `plugin update antigravity`** (#63). The Antigravity
  bundle is emitted into a temporary directory named after the plugin and handed to
  `agy plugin install <dir>`, which copies it to `~/.gemini/config/plugins/<name>/`,
  replacing any earlier copy. `--agy-bin` picks the binary. Antigravity plugins carry no
  version, so every run reinstalls; `update` refuses when `agy plugin list --json` does
  not show the plugin. `--scope` (other than `user`), `--marketplace` and
  `--prune-shadowed` are Claude-only and are refused for antigravity.

### Fixed

- **Sub-app cache no longer stale-hits when `id(app)` is reused** (#62). A
  garbage-collected `App`'s id could be reused and short-circuit the "already a command,
  not a group" check; each cache key now tracks a weakref to its parent.

### Changed

- **`customizing-tools` skill listing text trimmed** (#61) to concrete triggers; the
  skill body is unchanged.

## 0.1.3 (2026-10-17)

Skill export now follows the SKILL.md frontmatter schema Claude Code actually reads.

### Changed

- **`triggers` is no longer exported.** Claude Code ignores a `triggers` key (unknown
  frontmatter keys are dropped silently), so the field never influenced skill selection. A
  skill's legacy trigger phrases are folded into `when_to_use` as a trailing
  `Triggers: a, b, c.` sentence, which Claude Code appends to `description` in the skill
  listing. `triggers` stays accepted as a deprecated manifest and frontmatter input.
- **Fold cost.** Folding makes those phrases count against Claude Code's skill-listing
  budget (1% of the context window by default, `skillListingBudgetFraction`) and the
  1,536-character per-skill cap, where the ignored `triggers` key cost nothing. Across
  seventy-two skills in ten projects the fold adds about 10,200 characters.
- **Rust-parity emitters are unchanged** and still write only `name` and `description`.

### Added

- **`SkillAsset` models the documented frontmatter keys**: `when_to_use`, `paths`,
  `argument-hint`, `arguments`, `disable-model-invocation`, `user-invocable`, `allowed-tools`,
  `disallowed-tools`, `model`, `effort`, `context`, `agent`, `shell`, `license`,
  `compatibility`. Keys at their absent value are omitted, so a skill that sets none exports as
  before. Read from the manifest entry (which wins) and from the SKILL.md frontmatter, parsed
  with a real YAML parser. Not yet modelled: `hooks`, `background`, `metadata`.
- **Loader warnings** for invalid YAML in a SKILL.md frontmatter (Claude Code loads such a
  skill with empty metadata), for source keys the export does not carry, for
  `description` + `when_to_use` over 1,536 characters, and for forbidden characters in a name.
- **`cisternal assets skillmod --manifest <path>... [--apply]`** migrates a plugin's sources
  from `triggers` to `when_to_use`. Dry run by default; edits are textual, and a skill is only
  written after a re-parse shows every other key unchanged and the exported listing text
  identical.

### Fixed

- A `---` inside a frontmatter value no longer ends the block early when a SKILL.md is split.

## 0.1.2 (2026-10-16)

First non-prerelease. Promotes 0.1.1a15 unchanged in code.

### Changed

- **Development status is now Beta** (`Development Status :: 4 - Beta`), and this release is
  published as a regular release rather than a pre-release, so consumers can depend on
  `cisternal>=0.1.2` without opting their resolver into prereleases.

## 0.1.1a15 (2026-10-02)

### Added

- **`wire()` rich CLI contract (#30).** A declarative `CliContract` gives the CLI side of
  `wire()` its own behaviour without touching the MCP surface. Fields: `exit_codes`
  (exception type to an int 1..255 or an `(exc, ctx) -> int | None` handler, resolved along
  the exception's MRO), `format_success`, `options` (CLI-only options, never passed to the
  tool), `prepare` (runs before dispatch, may mutate `ctx.arguments`), `help` and `show`.
  Attach it per `wire()` call (`wire(cli_contract=...)`), per tool
  (`@cisternal.tool(cli_contract=...)`) or per tool name from the wiring site
  (`wire(cli_contracts={name: contract})`); a tool contract refines the wire-level one
  field by field (`CliContract.merged_over`).
- New public names, exported from `cisternal` and `cisternal.registration`:
  `CliContract`, `CliOption`, `CliContext`, `json_option`, `default_report`,
  `exit_code_attr`, `cli_command` and `cli_group`. `cli_command(fn, ...)` builds the same
  CLI callable `wire()` would, for hand-written composite commands. `exit_code_attr` covers
  int-valued attributes only; string or enum codes need a handler with a lookup table.
- **Nested and pre-existing command groups.** `cli_group` accepts a path
  (`"flow visuals"` or `("flow", "visuals")`); `wire(cli_group_help={...})` gives each
  level help text; a user-constructed `App` already mounted at a group name is adopted
  instead of raising `CommandCollisionError`; `cisternal.cli_group(app, path, help=None)`
  returns the same sub-App `wire()` uses.
- `ToolEntry.cli_contract` and `register(..., cli_contract=)` / `tool(..., cli_contract=)`.
- **Onboarding guide:** `docs/guides/wire-onboarding.md` (linked from the README). Its
  worked examples are executed by `tests/test_docs_examples.py`.

### Fixed

- A tool module with `from __future__ import annotations` that annotates a parameter with a
  name `wired.py` does not import (`Annotated`, `Path`, `Parameter`, ...) no longer raises
  `NameError` from `wire(..., app)`. CLI annotations are resolved per parameter against the
  tool module's globals, also through `functools.wraps` decorators such as `timed_command`.
  A return type imported only under `TYPE_CHECKING` no longer matters. Verified on CPython
  3.13. bathos' post-`def` `__annotations__` workaround keeps working and is no longer
  needed.

### Changed

- With no contract, `wire()` behaves as before (same stderr bytes, exit codes, return
  values, telemetry and `app.command(name=...)` arguments), with these observable edges:
  the registered CLI callable's `__annotations__` no longer carries a `return` key (its
  `__signature__` still does); and `wire()` now validates every CLI callable and name
  before its first `add_tool` / `app.command` call, so a name planned twice at one level,
  or already present on the App, raises `CisternalWireError` up front instead of
  `CommandCollisionError` partway through registration. A failed `wire()` leaves the server
  and the App untouched.
- Whitespace in a `cli_group` string now separates path segments.
- `pyproject.toml` bounds `cyclopts` to `>=4.18.0,<5`: the contract builder uses a few
  cyclopts internals (`default_name_transform`, `Parameter.get_negatives`,
  `Parameter.combine`).
