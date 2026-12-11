---
title: 'Request-Scoped MCP Workspace Context, Fail-Closed Roots Middleware, and CWD Lint Guardrail'
description: Adjudicated buildable specification for request-scoped workspace resolution in cisternal (cisternal.workspace, WorkspaceContextMiddleware, AST cwd_lint) and downstream consumer adoption contracts (bathos, maraxiom, myxcel, alynxr, contemplex).
status: adjudicated
date: '261211'
task_id: s174_mcp_workspace_context
---

# Request-Scoped MCP Workspace Context & Roots Middleware (`cisternal`)

## 1. Problem Statement & Separation of Concerns

MCP servers launched by IDE hosts (Antigravity, Cursor, Claude Desktop) frequently run with a process working directory (`Path.cwd()`) outside the active workspace or across multiple workspaces simultaneously. Calling `Path.cwd()`, `os.getcwd()`, or zero-argument config/workspace discovery helpers inside an MCP tool either fails to locate project configuration (`.bth.toml`, `praxia.toml`, `myxcel.toml`) or silently operates on the wrong repository.

Real incident (`bathos` / Antigravity, 2026-12-11): `bathos_bathos:sync` failed with `"Could not find .bth.toml in project hierarchy"` because `bathos/src/bathos/mcp.py:4336,4404` called `find_project_config(Path.cwd())` while the server's process `cwd` was outside `/home/marielle/projects/prolix`, and `sync_tool` / `mcp_sync_tool` lacked a `project_root` parameter. Across downstream consumers, related hazards appear:
- `maraxiom/src/maraxiom/mcp_server.py` defaults `working_dir: str = "."` / `Path(".")` and relies on `MARAXIOM_PROJECT_ROOT` for pinned tools like `accept_repin_request` (whose wire signature cannot change), while skipping `CisternalMiddleware` whenever telemetry spans are disabled (`install_middleware`).
- `myxcel/src/myxcel/mcp_server.py` uses `"workspace"` for remote base paths and Praxia/myxcel use `"workspace"` for logical workspace names/slugs, while local IDE `file://` roots may not exist on remote/container MCP hosts.
- `bathos` runs on SLURM via `BTH_WORKSPACE_ROOT` and distinguishes filesystem `fs_root` / worktree `main_root` from logical project identity (`slug` / `[project] root`).

| Responsibility | Owner | Rationale |
|---|---|---|
| Request-scoped `ContextVar`s (`workspace_root_var`, `workspace_root_source_var`, `workspace_roots_var`), `resolve_workspace_root()`, strict `parse_file_root_uri()`, standalone FastMCP v4 `WorkspaceContextMiddleware`, stdlib AST bare-cwd lint `audit_mcp_cwd_usage()` | **`cisternal`** | Shared substrate across `bathos`, `maraxiom`, `myxcel`, `alynxr`, `contemplex`, `demistify`. Resolves **filesystem root hints only**, never logical project identity (`slug` / `project_id`). |
| Explicit `project_root: str = ""` (or consumer equivalent) on workspace-dependent MCP tools, domain config/identity resolution (`.bth.toml`, worktree -> `main_root`, catalogs, remote bindings), environment pins (`BTH_WORKSPACE_ROOT`, `MARAXIOM_PROJECT_ROOT`), and schema-pin compliance | **Downstream servers (`bathos`, etc.)** | Explicit tool parameters remain mandatory for multi-root hosts, `2026-07-28` MCP clients (`roots/list` deprecated), background Docket tasks (`@server.tool(task=True)`), and remote execution. |
| Stdlib-only pack format, `ProbeRecord`, comparison protocol | **`cisternal-core`** | **Untouched.** Zero FastMCP or runtime dependencies added to `cisternal-core`. |

Non-goals & scope limits:
- NEVER call `os.chdir()` inside MCP requests (unsafe across concurrent async tasks/threads and mutates process-global state).
- `WorkspaceContextMiddleware` implements `on_call_tool` (not `on_read_resource` or `on_get_prompt`). FastMCP Docket background tasks (`@server.tool(task=True)`) run outside `on_call_tool` and must receive explicit root arguments.

---

## 2. Design Details

### 2.1 `cisternal.workspace` (New Module — Strictly Stdlib-Only)

Imports **only** Python stdlib (`contextlib`, `contextvars`, `errno`, `os`, `pathlib`, `typing`, `urllib.parse`, `urllib.request`) — zero `fastmcp` and zero `pydantic` imports, so `import cisternal` keeps passing `test_fastmcp_free_import` and `cisternal-hook` keeps its `<= 150 ms` cold-start budget.

- **Exception class:**
  - `class AmbiguousWorkspaceRootError(ValueError):` Raised fail-closed when MCP client exposes `>= 2` valid filesystem roots (or a mixed remote+local `file://` root set) and no explicit override or pinned env var was supplied. Carries `.roots: tuple[Path, ...]` and an actionable message telling the caller to pass `project_root` explicitly.

- **Context variables:**
  - `workspace_root_var: ContextVar[Path | None] = ContextVar("cisternal.workspace_root", default=None)`
  - `workspace_root_source_var: ContextVar[str | None] = ContextVar("cisternal.workspace_root_source", default=None)`
  - `workspace_roots_var: ContextVar[tuple[Path, ...]] = ContextVar("cisternal.workspace_roots", default=())`
  - **Closed source vocabulary & exact semantics:**
    - `None` — outside `WorkspaceContextMiddleware` (e.g., CLI invocation, direct Python call, unit test).
    - `"explicit_arg"` — resolved from an unambiguous absolute path parameter in `context.message.arguments`.
    - `"mcp_root"` — resolved from exactly 1 valid existing local `file://` root returned by MCP `roots/list`.
    - `"no_mcp_roots"` — MCP `roots/list` succeeded and returned 0 usable local roots.
    - `"ambiguous_mcp_roots"` — MCP `roots/list` returned `>= 2` distinct canonical local roots (or `>= 2` roots with any invalid/remote `file://` root).
    - `"roots_unavailable"` — `fastmcp_context` missing, no active session, client `protocol_version` in `MODERN_PROTOCOL_VERSIONS` (e.g. `2026-07-28`), client lacks `roots` capability, `NoBackChannelError`, or `mcp_root` directory does not exist on the server host (`require_root_exists=True`).
    - `"roots_error"` — `TimeoutError`, `MCPError`, or unexpected `Exception` during `list_roots()`.

- **`parse_file_root_uri(uri: Any, *, resolve: bool = False) -> Path | None`:**
  - Safely rejects `None`, `bytes`, NUL bytes (`"\x00"`), or non-convertible objects (returns `None`, never raises).
  - Parses `raw = str(uri).strip()` via `urllib.parse.urlparse`:
    - Requires `parsed.scheme.lower() == "file"`.
    - Requires local netloc: `parsed.netloc.lower() in ("", "localhost")`.
    - Requires `not parsed.params`, `not parsed.query`, `not parsed.fragment`, and non-empty `parsed.path`.
  - Decodes `pathname = urllib.request.url2pathname(parsed.path)`.
    - Rejects empty `pathname`, `"\x00" in pathname` (prevents `%00` decoding bypass!), or UNC-like leading `"//"` (`pathname.startswith("//")`).
  - Builds `cand = Path(pathname)`; requires `cand.is_absolute()`.
  - If `resolve=True`: wraps `cand.resolve()` in `try/except (OSError, RuntimeError, ValueError): return None`.
  - If `resolve=False`: normalizes `.` and `..` via `Path(os.path.normpath(os.fspath(cand)))`.

- **Helper `_normalize_explicit_path(value: Any, *, require_absolute: bool = False) -> Path | None`:**
  - If `value is None`: return `None`.
  - If `not isinstance(value, (str, os.PathLike))` (or `isinstance(value, bool)`): raise `TypeError` (so `explicit=False`, `0`, `[]` never silently fall through!).
  - Convert `raw = os.fspath(value)`; if `isinstance(raw, bytes)`: raise `TypeError`.
  - If `"\x00" in raw`: raise `ValueError("Workspace path contains NUL byte")`.
  - Strip whitespace: `cleaned = raw.strip()`.
  - Treat sentinel empty/dot defaults (`""`, `"."`, `"./"`, `".\\"`, e.g. `Path("")` -> `"."`, `maraxiom` `working_dir="."`) as **unset (`None`)**!
  - Expand user: `cand = Path(cleaned).expanduser()`.
  - If `require_absolute and not cand.is_absolute()`: return `None` (used by middleware when inspecting tool arguments so logical slugs like `workspace="bathos"` or relative strings never bind `workspace_root_var`).
  - Return `cand`.

- **`resolve_workspace_root(...) -> Path | None`:**
  Signature:
  ```python
  def resolve_workspace_root(
      explicit: str | os.PathLike[str] | None = None,
      *,
      pinned_env_vars: Sequence[str] = (),
      env_vars: Sequence[str] = (),
      fallback_cwd: bool = True,
      allow_mcp_cwd_fallback: bool = False,
      require_exists: bool = False,
      require_dir: bool = False,
  ) -> Path | None:
  ```
  Strict precedence & fail-closed contract:
  1. **Explicit argument:** `exp = _normalize_explicit_path(explicit)`. If `exp is not None`: candidate = `exp`.
  2. **Request explicit arg (`ContextVar`):** elif `source == "explicit_arg"` and `req_root is not None`: candidate = `req_root`.
  3. **Pinned server/process env overrides (`pinned_env_vars`, e.g. `MARAXIOM_PROJECT_ROOT`):** first non-empty/non-sentinel env var normalized via `_normalize_explicit_path`.
  4. **MCP single root (`ContextVar`):** elif `source == "mcp_root"` and `req_root is not None`: candidate = `req_root`.
  5. **Ambiguous MCP roots gate:** elif `source == "ambiguous_mcp_roots"`: raise `AmbiguousWorkspaceRootError(...)`! (Unless already resolved by steps 1–3 above, NEVER fall back to `env_vars` or `Path.cwd()`!)
  6. **Job/fallback env overrides (`env_vars`, e.g. `BTH_WORKSPACE_ROOT` for SLURM compute nodes):** first valid normalized value.
  7. **CWD fallback (CLI/library vs MCP distinction):**
     - If `fallback_cwd` is True AND (`source is None` OR `allow_mcp_cwd_fallback` is True): candidate = `Path.cwd()`.
     - Otherwise (inside MCP middleware where `source in {"no_mcp_roots", "roots_unavailable", "roots_error"}` and `allow_mcp_cwd_fallback` is False): return `None` — **fail closed, NEVER silently read the MCP server's accidental process `cwd`!**
  - **Existence checks (only on non-`None` candidate when requested):**
    - Wait: if `candidate` came purely from ambient `"mcp_root"` (step 4) and middleware had `require_root_exists=True`, non-existent roots are already filtered to `"roots_unavailable"`. If `require_dir=True` and not `candidate.is_dir()`: raise `NotADirectoryError` / `FileNotFoundError(errno.ENOTDIR/ENOENT, ...)` (when `require_exists=True`: raise `FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(candidate))` if not `candidate.exists()`).

- **`workspace_root_context(path: str | os.PathLike[str] | None, *, source: str = "explicit_arg") -> Iterator[Path | None]`:**
  - Context manager setting `workspace_root_var`, `workspace_root_source_var`, and `workspace_roots_var` (`()`), and resetting all 3 tokens in independent `with contextlib.suppress(ValueError):` blocks inside `finally` (`ruff` `S110` compliant). Required pattern for dual-wired CLI+MCP functions whose inner helpers call `resolve_workspace_root()` without threading `explicit`.

### 2.2 `cisternal.adapters.workspace_middleware.WorkspaceContextMiddleware` (New Module)

- Subclasses `fastmcp.server.middleware.middleware.Middleware`.
- **Standalone & composable:** Decoupled from `CisternalMiddleware` so both servers without `CisternalMiddleware` (`bathos`) AND servers where `CisternalMiddleware` is conditionally disabled (`maraxiom` when telemetry spans are off) can unconditionally install `app.add_middleware(WorkspaceContextMiddleware(...))`.
- **Recommended ordering when paired with `CisternalMiddleware`:** Install `WorkspaceContextMiddleware()` **before** `CisternalMiddleware(...)` (`FastMCP._run_middleware` applies middleware in list order: index 0 is outermost). This ensures `CisternalMiddleware.emit_start` / `t0` / `finally` run inside workspace context cleanly AND (when standalone) keeps `roots/list` RPC outside `CisternalMiddleware` timing if desired, OR `CisternalMiddleware(..., workspace_context: bool = False)` (keyword-only!) resolves workspace **before** `t0 = time.monotonic_ns()` and `adapter.emit_start(...)` so `duration_ms` never includes client `roots/list` roundtrip latency!
- **Constructor parameters:**
  - `arg_names: tuple[str, ...] = ("project_root", "workspace_root")` (safe defaults — omits bare `"workspace"` to prevent collision with logical slugs/remote paths, and omits `working_dir` unless opted in by consumers like `maraxiom`; `"."` sentinels are ignored regardless via `_normalize_explicit_path(..., require_absolute=True)`)
  - `use_mcp_roots: bool = True`
  - `roots_timeout_s: float = 0.5`
  - `require_unambiguous_root: bool = True`
  - `require_root_exists: bool = True` (prevents phantom macOS IDE paths or deleted worktrees from being bound on Linux/remote/container hosts!)
- **Exact `on_call_tool` flow:**
  1. **Nested-call / pre-bound preservation:** If NO valid absolute explicit arg exists in `context.message.arguments` AND `workspace_root_source_var.get() is not None`: preserve the outer ContextVar state verbatim (`return await call_next(context)` without re-issuing `list_roots()` or clobbering outer bindings!).
  2. **Explicit argument extraction:** Inspect `args = context.message.arguments` (if `Mapping`). Pick first key in `arg_names` passing `_normalize_explicit_path(args.get(k), require_absolute=True)`. If found: bind `(cand, "explicit_arg", ())`.
  3. **MCP `roots/list` fallback (iff `use_mcp_roots` and no explicit arg):**
     - Guarded strictly against `Exception` (NEVER `BaseException`, so `asyncio.CancelledError` propagates!).
     - Obtain `fctx = context.fastmcp_context`. Try accessing `session = fctx.session if fctx is not None else None` (catching `RuntimeError` when session isn't established, e.g. `server.call_tool()`). If `session is None`: `(None, "roots_unavailable", ())`.
     - Check `protocol_version`: `from mcp_types.version import MODERN_PROTOCOL_VERSIONS` (try/except ImportError). If `getattr(session, "protocol_version", None) in MODERN_PROTOCOL_VERSIONS`: `(None, "roots_unavailable", ())` — short-circuit without calling deprecated `list_roots()` (`NoBackChannelError` on `2026-07-28`)!
     - Check capability: if `hasattr(session, "check_client_capability")` and not `session.check_client_capability(mt.ClientCapabilities(roots=mt.RootsCapability()))`: `(None, "roots_unavailable", ())`.
     - Call `list_roots()` **without** holding `warnings.catch_warnings()` across `await` (prevents async warning-filter corruption under concurrency!):
       ```python
       with warnings.catch_warnings():
           warnings.simplefilter("ignore", MCPDeprecationWarning)
           coro = session.list_roots()  # ty: ignore[deprecated]
       try:
           roots_result = await asyncio.wait_for(coro, timeout=self._roots_timeout_s)
       except BaseException:
           coro.close()
           raise
       ```
     - Map exceptions cleanly: `NoBackChannelError` / `RuntimeError` -> `"roots_unavailable"`; `TimeoutError` / `MCPError` / other `Exception` -> `"roots_error"`. (`from mcp.shared.exceptions import MCPError, MCPDeprecationWarning, NoBackChannelError`.)
     - Parse each `root.uri`:
       - Deduplicate canonical paths preserving order (resolve symlinks / `..` cleanly: `p.resolve()` with `OSError` fallback to `p`).
       - Track rejected `file://` URIs (e.g., remote host `file://otherhost/...`). If `len(raw_roots) >= 2` and any `file://` root was rejected alongside local roots, fail closed as `(None, "ambiguous_mcp_roots", tuple(canon_roots))`.
       - If `len(canon_roots) == 0`: `(None, "no_mcp_roots", ())`.
       - If `len(canon_roots) == 1`:
         - Check `canon_roots[0].is_dir()` if `self._require_root_exists`; if missing on this host -> `(None, "roots_unavailable", ())`, else `(canon_roots[0], "mcp_root", (canon_roots[0],))`.
       - If `len(canon_roots) >= 2`:
         - If `self._require_unambiguous_root`: `(None, "ambiguous_mcp_roots", tuple(canon_roots))`.
         - Else (filter existing dirs if `require_root_exists`): bind first valid root with `"mcp_root"`.
  4. **Pre-existing non-middleware scope preservation:** If resolved root is `None` AND `workspace_root_var.get() is not None` AND `workspace_root_source_var.get() is None`, keep existing `workspace_root_var` untouched (so an outer `workspace_root_context` test fixture isn't erased if `list_roots()` is unavailable). Otherwise set `tok_root`, `tok_src`, `tok_roots`, run `await call_next(context)`, and reset all set tokens in independent `with contextlib.suppress(ValueError):` blocks in `finally`.

- **Module & package exports (`cisternal/__init__.py` & `cisternal/adapters/__init__.py`):**
  - Export `AmbiguousWorkspaceRootError`, `resolve_workspace_root`, `workspace_root_context` cleanly from `cisternal.workspace` (and directly or via `__all__` in `cisternal/__init__.py`, since `cisternal.workspace` is stdlib-only!).
  - Export `WorkspaceContextMiddleware` in `cisternal/__init__.py` **strictly via `_lazy_import` + `__getattr__` + `__all__`** (matching `wire` / `WiredRegistry`), and do **not** eagerly import `workspace_middleware` in `cisternal/adapters/__init__.py`, preserving `test_fastmcp_free_import` and `cisternal-hook` startup speed!

### 2.3 `cisternal.registration.cwd_lint` (New Module — Stdlib-Only)

- Imports only `ast`, `dataclasses`, `pathlib`, `typing` (zero `fastmcp`, zero `telemetry`).
- Frozen dataclass `CwdViolation(path: Path, line: int, col: int, function_name: str, pattern: str)`.
- `audit_mcp_cwd_usage(paths: Path | Sequence[Path], *, allowed_functions: Collection[str] = frozenset({"_resolve_project_root", "resolve_workspace_root"}), flag_dot_paths: bool = False, forbidden_zero_arg_helpers: Collection[str] = ()) -> list[CwdViolation]`:
  - Accepts files or directories (recursively globs `*.py`), raising explicit `SyntaxError` / `OSError` (or documented diagnostic handling; fail closed cleanly).
  - Handles BOTH `ast.FunctionDef` and `ast.AsyncFunctionDef` (plus class body / module / default args / lambdas).
  - Scope-aware tracking of top-level AND function-local imports & aliases:
    - `Path.cwd()`, `PosixPath.cwd()`, `WindowsPath.cwd()`, `pathlib.Path.cwd()` (including aliased `import pathlib as pl`, `from pathlib import Path as P`, `P = pathlib.Path; P.cwd()`, `Path().cwd()`, `Path(".").cwd()`)
    - `os.getcwd()`, `os.getcwdb()` (including `from os import getcwd as g; g()`, `g = os.getcwd; g()`)
    - Optional (`flag_dot_paths=True`): `Path("."|"").resolve()`, `Path().resolve()`, `Path("."|"").absolute()`, `os.path.abspath/realpath("."|"")`.
    - Optional (`forbidden_zero_arg_helpers`): catches `fn()` with 0 positional/keyword args (for downstream e.g. `("find_project_config", "resolve_workspace", "require_project_slug", "soft_project_slug")`).
  - **Exemption safety:** Excludes a function by `allowed_functions` **ONLY when it is a top-level function** (never a nested `def` defined inside another function, preventing local bypass definitions!).
  - Explicit scope note: AST linting verifies direct and configured zero-arg CWD calls; deeper multi-hop helper wrappers must still be reviewed or listed in `forbidden_zero_arg_helpers`.

### 2.4 Rollout & Downstream Consumer Adoption Contract (`bathos` & Peers)

- **`cisternal` version & `bathos` CI compatibility:**
  - `bathos` (`origin/main`) currently specifies `"cisternal>=0.1.7"` (`0.1.7` pinned in `uv.lock`), CI gates every PR with `ty check src` at full error strength, and `cisternal` exposes no `cisternal.__version__` attribute.
  - Therefore, any pre-release `bathos` adoption PR running while `bathos/pyproject.toml` still resolves `cisternal<0.1.15` **must** import `cisternal.workspace` and `cisternal.adapters.workspace_middleware` dynamically via `importlib.import_module(...)` (not static `from cisternal.workspace import ...`) so `ty check src` passes cleanly, with graceful fallback until `cisternal 0.1.15` is published and bumped in `bathos/pyproject.toml`.
- **`bathos` adoption specifics (`src/bathos/mcp.py` & `cli_common.py` / `workspace.py`):**
  1. Single `_resolve_project_root(project_root: str = "") -> Path | None` (returning explicit/ContextVar/`BTH_WORKSPACE_ROOT`/CLI-`Path.cwd()` root, propagating `AmbiguousWorkspaceRootError`, and distinguishing explicit missing paths vs ambient missing paths in `_get_catalog_dir`).
  2. Add `project_root: str = ""` to `sync_tool`/`mcp_sync_tool`, `defect_declare_tool`/`mcp_defect_declare_tool`, `defect_list_tool`/`mcp_defect_list_tool`, and `run_tool`/`mcp_run_tool` — keeping **`run_cli_tool` WITHOUT an unprefixed `--project-root`** (or using `--bth-project-root`) so `bth run script.py --project-root data/` never steals `--project-root` from the user's script (`test_cli_flag_contracts.py`!).
  3. Forward resolved root into `_get_catalog_dir(catalog_dir or None, project_root=project_root or None)`, `run_tool` (`cwd=`, `_bare_script_argv`, `launch_remote_run`, `run_script`, `require_project_slug(start_dir=...)`), `list_outputs_tool`, `outputs_summary_tool`, `_missing_catalog_message`, `_review_workspace`, `archive_artifact_tool`, `lint_tool`, `check_tool`, `campaign_create_tool`.
  4. Install `WorkspaceContextMiddleware()` on `bathos.mcp.app` (using `arg_names=("project_root", "workspace_root", "worktree_root")`) when present in installed `cisternal`.
- **Other consumers (`maraxiom`, `myxcel`, `alynxr`, `contemplex`):**
  - Wait on `tests/maraxiom/test_mcp_surface_unchanged.py` before adding wire params to existing tools; use `WorkspaceContextMiddleware(arg_names=("working_dir", "deck_dir", "figures_dir"))` added **before** `install_middleware(mcp)` + `pinned_env_vars=("MARAXIOM_PROJECT_ROOT",)`.
  - Notice `myxcel` should pass `arg_names=("project_dir",)` (never `"workspace"`!) and `contemplex` `brainstorm_start` should snapshot `resolve_workspace_root()` at session start.

---

## 3. Acceptance Criteria & Negative Controls

1. **Precedence & Overridability:** `explicit` > `source="explicit_arg"` > `pinned_env_vars` > `source="mcp_root"` > (`AmbiguousWorkspaceRootError` gate) > `env_vars` > (`Path.cwd()` iff `fallback_cwd=True` and `(source is None or allow_mcp_cwd_fallback)`).
2. **Async Isolation & Concurrent Coroutines:** Concurrent `asyncio.gather` FastMCP `Client(..., mode="legacy")` calls with distinct `roots=` and `project_root=` arguments stay 100% isolated across `await asyncio.sleep(...)` yield points, and synchronous tools via `cisternal.registration.shim.dispatch()` inherit `workspace_root_var`.
3. **Token Reset & S110 Safety:** Exception or `asyncio.CancelledError` inside `call_next` resets `workspace_root_var`, `workspace_root_source_var`, and `workspace_roots_var` independently via `contextlib.suppress(ValueError)`.
4. **NC-1 (`AmbiguousWorkspaceRootError` Fail-Closed):** FastMCP `Client(server, roots=[r1, r2], mode="legacy")` -> middleware binds `(None, "ambiguous_mcp_roots", (r1, r2))`; `resolve_workspace_root(fallback_cwd=True)` raises `AmbiguousWorkspaceRootError` instead of falling back to server `Path.cwd()`.
5. **NC-2 (FastMCP `2026-07-28` Modern Client & Stalled/Erroring/No-BackChannel Clients):** Default FastMCP `Client(server, roots=[r1])` (`mode="auto"`, `2026-07-28`) short-circuits cleanly to `(None, "roots_unavailable")` with ZERO `MCPDeprecationWarning` and zero crash; concurrent warning test confirms global `warnings.filters` is never mutated across coroutines; timeout past `roots_timeout_s` binds `(None, "roots_error")`.
6. **NC-3 (URI & Sentinel & Remote-Host Safety):**
   - `parse_file_root_uri` returns `None` for `file:///a/%00bad`, `file:///repo?x=1`, `file:///repo#frag`, `file:relative/path`, `file://otherhost/path`, `file:////unc/share`, `https://x`, and `None`.
   - `arg_names` ignores `""`, `"   "`, `"."`, `"./"`, `"bathos"` (non-absolute slug); `resolve_workspace_root(Path(""))` falls through as unset; `resolve_workspace_root(False)` raises `TypeError`.
   - Non-existent host dir from `file:///nonexistent/macos/path` binds `(None, "roots_unavailable")` when `require_root_exists=True`.
   - `"."` default in `maraxiom`-style `working_dir="."` does NOT clobber single `mcp_root`.
7. **NC-4 (`cwd_lint` AST Adversarial Suite):** Catches bare `Path.cwd()`, `pathlib.Path.cwd()`, `PosixPath.cwd()`, `Path().cwd()`, `async def` tool calls, local aliases (`from os import getcwd as gc; gc()`), `P = pathlib.Path; P.cwd()`, `flag_dot_paths=True` (`Path(".").resolve()`), `forbidden_zero_arg_helpers`, AND nested `def _resolve_project_root(): return Path.cwd()` inside a tool while permitting top-level `def _resolve_project_root(): ...`.
8. **NC-5 (Import Isolation & `cisternal-core` Cleanliness):** `sys.modules["fastmcp"] = None; import cisternal` passes (`cisternal.workspace` and `cisternal.registration.cwd_lint` are fastmcp-free); `cisternal-core` files and dependencies remain unchanged; `CisternalMiddleware` default `workspace_context=False` preserves 100% backward compatibility (including `Mock()` context tests) and when `workspace_context=True` resolves workspace before `t0`/`emit_start`.

---

## 4. 5-Critic Adversarial Adjudication Log (2026-12-11)

All P0 and P1 findings from Critics 1–5 (`0cc797b3`, `cac1e1dd`, `5b35d092`, `65b5b238`, `7c4aa242`) were accepted and resolved in this revision:
- **FastMCP `4.0.10` `2026-07-28` (`NoBackChannelError` + `MCPDeprecationWarning` + `MCPError`) [Critic 1 P0-1, P1-1, P1-2; Critic 2 P1-5; Critic 5 P1-5]:** Added `MODERN_PROTOCOL_VERSIONS` short-circuit, scoped `warnings.catch_warnings()` strictly to synchronous `session.list_roots()` creation (never across `await`), corrected `McpError` -> `MCPError`, pinned `mode="legacy"` for live-roots tests + explicit `mode="auto"` NC.
- **Lazy `cisternal/__init__.py` export & stdlib `workspace`/`cwd_lint` [Critic 1 P0-2; Critic 2 P0-1, P2-8; Critic 5 P2-9]:** Mandated `_lazy_import` for `WorkspaceContextMiddleware`, stdlib-only `cisternal.workspace` & `cisternal.registration.cwd_lint`.
- **Fail-closed `resolve_workspace_root` on `ambiguous_mcp_roots` / MCP missing roots [Critic 2 P0-2; Critic 3 P0-1; Critic 5 P0-2]:** Added `AmbiguousWorkspaceRootError`, `workspace_roots_var`, distinction between CLI (`source is None`) vs MCP fail-closed (`source != None`), preventing silent fallback to server `Path.cwd()`.
- **Strict `parse_file_root_uri` & mixed-root ambiguity [Critic 3 P0-2, P1-1]:** Closed `%00`, `?query`/`#frag`, relative `file:`, `//` UNC, and `LOCALHOST` bypasses; canonical symlink deduplication and fail-closed mixed `file://` rejection.
- **Consumer parameter collisions (`"workspace"`, `"."` sentinels, `Path("")`, `False`) & env/remote tiers [Critic 3 P1-2; Critic 5 P0-1, P0-3, P0-4]:** Removed `"workspace"` from default `arg_names`, normalized `"."`/`Path("")`/`"   "` as unset while requiring absolute paths for middleware args, added `pinned_env_vars`/`env_vars` rungs, and added `require_root_exists=True` host check on `mcp_root`.
- **Middleware ordering, nested preservation, `contextlib.suppress` [Critic 1 P1-3; Critic 2 P1-3, P1-4; Critic 4 P2-8; Critic 5 P1-6, P1-8]:** Pinned outer-first `WorkspaceContextMiddleware` -> `CisternalMiddleware`, pre-bound/nested preservation, before-`t0` resolution on `workspace_context=True`, `contextlib.suppress(ValueError)` per token, and `workspace_root_context` for dual CLI+MCP tools.
- **AST `cwd_lint` scope & downstream `bathos` rollout (`ty`, `importlib`, `run_cli_tool` flag stealing, indirect helpers) [Critic 3 P1-4; Critic 4 P0-1, P0-2, P0-3, P1-4..P1-7; Critic 5 P1-7]:** Closed `async def`/alias/nested-def/`Path().cwd()` holes, added `extra_zero_arg` + dot-path support, pinned `importlib.import_module` compatibility for `bathos`, and kept `--project-root` off `run_cli_tool`.
