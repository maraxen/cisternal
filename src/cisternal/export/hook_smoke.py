"""Post-export / pre-install smoke checks for bundled plugin hooks.

Validates that bundled PreToolUse hook scripts exist inside the bundle, are
directly executable (or invoked through an allowed runtime interpreter), and
respond with a valid allow output when fed a canonical surface envelope.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

SUPPORTED_SURFACES = ("antigravity", "claude", "cursor")

_ALLOW_ANTIGRAVITY_DECISIONS = frozenset({"allow", "ask", "force_ask"})
_ALLOW_CLAUDE_PERMISSION_DECISIONS = frozenset({"allow", "ask"})
_ALLOW_CURSOR_PERMISSIONS = frozenset({"allow", "ask"})
_ALLOW_CURSOR_DECISIONS = frozenset({"allow", "ask"})
_VALID_CURSOR_EVENTS = frozenset({"beforeShellExecution", "preToolUse"})
_INTERPRETER_CMDS = frozenset({"python", "python3", "bash", "sh", "zsh", "node"})
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$", re.DOTALL)
_SHELL_META_CHARS = frozenset(";|&<>\n")
_BUNDLED_PATH_MARKERS = ("./scripts/", "hooks/scripts/", ".cursor/hooks/")
_BUNDLED_ROOT_VARS = (
    "${CLAUDE_PLUGIN_ROOT}/",
    "$CLAUDE_PLUGIN_ROOT/",
    "${PLUGIN_ROOT}/",
    "$PLUGIN_ROOT/",
    "${PLUGIN_DATA}/",
    "$PLUGIN_DATA/",
)
_BUNDLED_DIRS = ("scripts", "hooks/scripts", ".cursor/hooks")
_SUBTOKEN_SPLIT_RE = re.compile(r"[;|&<>()\s]+")
_AMBIENT_SURFACE_EXACT = frozenset({"CLAUDE_PLUGIN_ROOT", "PLUGIN_ROOT", "PLUGIN_DATA"})
_FORBIDDEN_ENV_KEYS = frozenset({
    "PATH",
    "HOME",
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONSTARTUP",
    "PYTHONUSERBASE",
    "BASH_ENV",
    "BASHOPTS",
    "SHELLOPTS",
    "PS4",
    "CDPATH",
    "PROMPT_COMMAND",
    "GLOBIGNORE",
    "ENV",
    "ZDOTDIR",
    "FPATH",
    "MODULE_PATH",
    "NODE_OPTIONS",
    "NODE_PATH",
    "PERL5OPT",
    "PERL5LIB",
    "PERLLIB",
    "PERL5DB",
    "RUBYOPT",
    "RUBYLIB",
    "GEM_HOME",
    "GEM_PATH",
    "GCONV_PATH",
    "GLIBC_TUNABLES",
    "LOCPATH",
    "IFS",
    "CLAUDE_PLUGIN_ROOT",
    "PLUGIN_ROOT",
    "PLUGIN_DATA",
})
_FORBIDDEN_ENV_PREFIXES = (
    "LD_",
    "DYLD_",
    "PYTHON",
    "BASH_",
    "NODE_",
    "ZSH_",
    "OPENSSL_",
)


def _is_forbidden_env_key(key: str) -> bool:
    upper = key.upper()
    return (
        key in _FORBIDDEN_ENV_KEYS
        or upper in _FORBIDDEN_ENV_KEYS
        or any(upper.startswith(prefix) for prefix in _FORBIDDEN_ENV_PREFIXES)
    )


def _matches_matcher(matcher: str, tool_name: str) -> bool:
    """Return True if *matcher* matches *tool_name* (literal, wildcard, or regex)."""
    if matcher in ("", "*", ".*"):
        return True
    try:
        return re.fullmatch(matcher, tool_name) is not None
    except re.error:
        return tool_name in matcher.split("|")


def _sample_tool_for_matcher(matcher: str, default_tool: str) -> str:
    """Pick a representative tool name for *matcher*."""
    if _matches_matcher(matcher, default_tool):
        return default_tool
    branch = matcher.split("|", 1)[0].strip()
    branch = branch.lstrip("^(").rstrip("$)")
    if branch.endswith(".*") or branch.endswith(".+"):
        branch = branch[:-2] + "sample"
    return branch or default_tool


def benign_pretool_envelope(
    surface: str,
    matcher: str,
    *,
    event: str | None = None,
    cwd: str = "/tmp",
) -> dict[str, Any]:
    """Return a canonical benign PreToolUse stdin payload for *surface*."""
    if surface not in SUPPORTED_SURFACES:
        raise ValueError(f"unsupported smoke-check surface: {surface!r}")

    if surface == "antigravity":
        if event is not None and event != "PreToolUse":
            raise ValueError(f"unsupported antigravity smoke-check event: {event!r}")
        if _matches_matcher(matcher, "run_command") or _matches_matcher(matcher, "Bash"):
            tool = "run_command"
        else:
            tool = _sample_tool_for_matcher(matcher, "run_command")
        args = {"CommandLine": "echo ok"} if tool == "run_command" else {}
        return {
            "hookEventName": "PreToolUse",
            "conversationId": "smoke-check",
            "workspacePaths": [cwd],
            "toolCall": {"id": "smoke-1", "name": tool, "args": args},
        }

    if surface == "cursor":
        if event is not None:
            if event not in _VALID_CURSOR_EVENTS:
                raise ValueError(f"unsupported Cursor smoke-check event: {event!r}")
            is_before_shell = event == "beforeShellExecution"
        else:
            is_before_shell = (
                _matches_matcher(matcher, "beforeShellExecution")
                or _matches_matcher(matcher, "Shell")
                or _matches_matcher(matcher, "Bash")
            )
        if is_before_shell:
            return {
                "hook_event_name": "beforeShellExecution",
                "command": "echo ok",
                "cwd": cwd,
                "workspace_roots": [cwd],
            }
        if _matches_matcher(matcher, "Shell"):
            tool = "Shell"
        elif _matches_matcher(matcher, "Bash"):
            tool = "Bash"
        else:
            tool = _sample_tool_for_matcher(matcher, "Shell")
        return {
            "hook_event_name": "preToolUse",
            "tool_name": tool,
            "tool_input": {"command": "echo ok"} if tool in ("Shell", "Bash") else {},
            "cwd": cwd,
            "workspace_roots": [cwd],
        }

    if event is not None and event != "PreToolUse":
        raise ValueError(f"unsupported claude smoke-check event: {event!r}")
    if _matches_matcher(matcher, "Bash"):
        tool = "Bash"
    else:
        tool = _sample_tool_for_matcher(matcher, "Bash")
    return {
        "hook_event_name": "PreToolUse",
        "session_id": "smoke-check",
        "cwd": cwd,
        "tool_name": tool,
        "tool_input": {"command": "echo ok"} if tool == "Bash" else {},
    }


def _validate_claude_allow(parsed: dict[str, Any]) -> str | None:
    if parsed.get("continue") is False:
        return f"halted execution (`continue: false`) on benign command: {parsed!r}"
    if "decision" in parsed:
        decision = parsed.get("decision")
        if not isinstance(decision, str) or decision != "approve":
            return f"invalid Claude PreToolUse decision {decision!r} in {parsed!r}"
    if "hookSpecificOutput" in parsed:
        hso = parsed.get("hookSpecificOutput")
        if not isinstance(hso, dict):
            return f"invalid Claude hookSpecificOutput (expected object): {parsed!r}"
        if "permissionDecision" in hso:
            perm = hso.get("permissionDecision")
            if not isinstance(perm, str) or perm not in _ALLOW_CLAUDE_PERMISSION_DECISIONS:
                return f"rejected/invalid Claude permissionDecision {perm!r} in {parsed!r}"
    return None


def validate_allow_output(
    surface: str,
    returncode: int,
    stdout: str,
    stderr: str,
) -> str | None:
    """Validate a hook's stdout/exit code for a benign PreToolUse probe.

    Returns a descriptive error string on failure, or None when valid.
    """
    if surface not in SUPPORTED_SURFACES:
        raise ValueError(f"unsupported smoke-check surface: {surface!r}")

    if returncode != 0:
        detail = (stderr or stdout).strip()
        if returncode == 126:
            suffix = f" ({detail})" if detail else ""
            return f"exited 126 (permission denied / missing +x or #! shebang){suffix}"
        suffix = f": {detail}" if detail else ""
        return f"exited {returncode}{suffix}"

    text = stdout.strip()
    if surface == "antigravity":
        if not text:
            return 'emitted empty stdout; Antigravity requires {"decision": "allow"|"ask"}'
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            return f"emitted non-JSON stdout ({exc}): {text!r}"
        if not isinstance(parsed, dict):
            return f"emitted non-object JSON: {text!r}"
        decision = parsed.get("decision")
        if not isinstance(decision, str) or decision not in _ALLOW_ANTIGRAVITY_DECISIONS:
            return (
                f"invalid Antigravity decision {decision!r} in {parsed!r} "
                "(missing/empty decision causes Antigravity to deny with an empty reason)"
            )
        return None

    if not text:
        return None
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        return f"emitted non-JSON stdout ({exc}): {text!r}"
    if not isinstance(parsed, dict):
        return f"emitted non-object JSON: {text!r}"

    if surface == "cursor":
        if parsed.get("continue") is False:
            return f"halted execution (`continue: false`) on Cursor: {parsed!r}"
        perm = parsed.get("permission")
        if "permission" in parsed and (not isinstance(perm, str) or perm not in _ALLOW_CURSOR_PERMISSIONS):
            return f"blocked/invalid Cursor permission {perm!r}: {parsed!r}"
        decision = parsed.get("decision")
        if "decision" in parsed and (not isinstance(decision, str) or decision not in _ALLOW_CURSOR_DECISIONS):
            return f"blocked/invalid Cursor decision {decision!r}: {parsed!r}"
        return None

    return _validate_claude_allow(parsed)


def _iter_pretool_commands(
    hooks_doc: dict[str, Any],
    surface: str,
) -> tuple[list[tuple[str, str, str]], list[str]]:
    """Extract (event_name, matcher, command) triples and format errors from hooks.json."""
    commands: list[tuple[str, str, str]] = []
    errors: list[str] = []

    if surface == "cursor":
        hooks_root = hooks_doc.get("hooks")
        if hooks_root is None:
            return commands, errors
        if not isinstance(hooks_root, dict):
            return commands, ["hooks.json: expected 'hooks' to be an object"]
        for event_key in ("beforeShellExecution", "preToolUse"):
            event_entries = hooks_root.get(event_key)
            if event_entries is None:
                continue
            if not isinstance(event_entries, list):
                errors.append(f"hooks.json: expected hooks.{event_key} to be a list")
                continue
            for entry in event_entries:
                if not isinstance(entry, dict):
                    errors.append(f"hooks.json: invalid entry in {event_key}")
                    continue
                raw_matcher = entry.get("matcher") or ""
                matcher = str(raw_matcher) if isinstance(raw_matcher, str) else ""
                cmd = entry.get("command")
                if isinstance(cmd, str) and cmd.strip():
                    commands.append((event_key, matcher, cmd.strip()))
        return commands, errors

    entries: list[Any] = []
    if surface == "antigravity":
        for plugin_name, plugin_block in hooks_doc.items():
            if not isinstance(plugin_block, dict):
                errors.append(f"hooks.json: expected {plugin_name!r} block to be an object")
                continue
            if plugin_block.get("enabled") is False:
                continue
            pre = plugin_block.get("PreToolUse")
            if pre is not None:
                if not isinstance(pre, list):
                    errors.append(f"hooks.json: expected {plugin_name}.PreToolUse to be a list")
                else:
                    entries.extend(pre)
    else:
        hooks_root = hooks_doc.get("hooks")
        if hooks_root is not None:
            if not isinstance(hooks_root, dict):
                errors.append("hooks.json: expected 'hooks' to be an object")
            else:
                pre = hooks_root.get("PreToolUse")
                if pre is not None:
                    if not isinstance(pre, list):
                        errors.append("hooks.json: expected hooks.PreToolUse to be a list")
                    else:
                        entries.extend(pre)

    for entry in entries:
        if not isinstance(entry, dict):
            errors.append("hooks.json: invalid PreToolUse entry")
            continue
        matcher = entry.get("matcher") or ""
        matcher_str = str(matcher) if isinstance(matcher, str) else ""
        hooks_list = entry.get("hooks")
        if hooks_list is None:
            continue
        if not isinstance(hooks_list, list):
            errors.append("hooks.json: expected entry.hooks to be a list")
            continue
        for hook in hooks_list:
            if not isinstance(hook, dict):
                errors.append("hooks.json: invalid hook entry in entry.hooks")
                continue
            if hook.get("type", "command") == "command":
                cmd = hook.get("command")
                if isinstance(cmd, str) and cmd.strip():
                    commands.append(("PreToolUse", matcher_str, cmd.strip()))
    return commands, errors


def _has_shell_metacharacters(command: str) -> bool:
    """True when *command* contains unquoted shell operators or substitutions."""
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        if not in_single:
            if ch == "`" or (ch == "$" and i + 1 < n and command[i + 1] in ("(", "'")):
                return True
            if not in_double and ch in _SHELL_META_CHARS:
                return True
        i += 1
    return False


def _token_mentions_bundled_dir(raw_piece: str) -> bool:
    cleaned = re.sub(r"""['"\\]""", "", raw_piece).strip()
    if not cleaned:
        return False
    candidates = [cleaned]
    if "=" in cleaned:
        candidates.append(cleaned.split("=", 1)[1])
    for cand in candidates:
        for prefix in _BUNDLED_ROOT_VARS:
            if cand.startswith(prefix):
                cand = cand[len(prefix) :]
                break
        if not cand:
            continue
        norm = posixpath.normpath(cand)
        if any(norm == d or norm.startswith(f"{d}/") for d in _BUNDLED_DIRS):
            return True
    return False


def _mentions_bundled_path(command: str) -> bool:
    if any(marker in command for marker in _BUNDLED_PATH_MARKERS):
        return True
    pieces: list[str] = list(_SUBTOKEN_SPLIT_RE.split(command))
    try:
        shlex_tokens = shlex.split(command)
    except ValueError:
        shlex_tokens = []
    for tok in shlex_tokens:
        pieces.append(tok)
        pieces.extend(_SUBTOKEN_SPLIT_RE.split(tok))
    return any(_token_mentions_bundled_dir(p) for p in pieces)


def _match_bundled_rel(token: str, surface: str) -> tuple[str | None, str | None]:
    """Return (allowed_subdir_rel, error) if *token* targets a bundled script."""
    if surface == "antigravity":
        for prefix in ("./scripts/", "${PLUGIN_ROOT}/scripts/", "$PLUGIN_ROOT/scripts/"):
            if token.startswith(prefix):
                rel = token[len(prefix) :]
                return (f"scripts/{rel}", None) if rel else (None, f"empty {prefix} path")
        return None, None

    if surface == "cursor":
        for prefix, base in (
            ("./.cursor/hooks/", ".cursor/hooks"),
            (".cursor/hooks/", ".cursor/hooks"),
            ("./scripts/", "scripts"),
            ("./hooks/scripts/", "hooks/scripts"),
        ):
            if token.startswith(prefix):
                rel = token[len(prefix) :]
                return (f"{base}/{rel}", None) if rel else (None, f"empty {prefix} path")
        return None, None

    for prefix in ("${CLAUDE_PLUGIN_ROOT}/hooks/scripts/", "$CLAUDE_PLUGIN_ROOT/hooks/scripts/"):
        if token.startswith(prefix):
            rel = token[len(prefix) :]
            return (f"hooks/scripts/{rel}", None) if rel else (None, f"empty {prefix} path")
    if token.startswith(("./hooks/scripts/", "hooks/scripts/")):
        return (
            None,
            f"{token}: Claude hooks run from workspace cwd, not plugin root; "
            'use "${CLAUDE_PLUGIN_ROOT}"/hooks/scripts/<name>',
        )
    return None, None


def _resolve_contained_script(
    rel_script: str,
    bundle_dir: Path,
    surface: str,
) -> tuple[Path | None, str | None]:
    allowed_dir = "scripts" if surface == "antigravity" else (
        "hooks/scripts" if surface == "claude" else "."
    )
    try:
        rel_path = Path(rel_script)
        if ".." in rel_path.parts or rel_path.is_absolute():
            return None, f"{rel_script}: invalid bundled script path"
        root_resolved = bundle_dir.resolve()
        allowed_resolved = (root_resolved / allowed_dir).resolve()
        script_path = (bundle_dir / rel_path).resolve()
    except (OSError, ValueError) as exc:
        return None, f"{rel_script}: invalid bundled script path ({exc})"

    if not (
        allowed_resolved.is_relative_to(root_resolved)
        and script_path.is_relative_to(allowed_resolved)
        and script_path.is_relative_to(root_resolved)
        and script_path.is_file()
    ):
        return None, f"{rel_script}: bundled hook script escapes or is missing from {allowed_dir}"
    return script_path, None


def _expand_trailing_args(args: list[str], root_resolved: Path, surface: str) -> list[str]:
    root_str = str(root_resolved)
    if surface == "claude":
        pairs = (("${CLAUDE_PLUGIN_ROOT}", root_str), ("$CLAUDE_PLUGIN_ROOT", root_str))
    elif surface == "antigravity":
        pairs = (
            ("${PLUGIN_ROOT}", root_str),
            ("$PLUGIN_ROOT", root_str),
            ("${PLUGIN_DATA}", root_str),
            ("$PLUGIN_DATA", root_str),
        )
    else:
        return list(args)
    out: list[str] = []
    for tok in args:
        for placeholder, val in pairs:
            tok = tok.replace(placeholder, val)
        out.append(tok)
    return out


def _parse_hook_invocation(
    command: str,
    bundle_dir: Path,
    surface: str,
) -> tuple[list[str] | None, dict[str, str], str | None, str | None]:
    """Parse *command* into (argv, inline_env, label, error).

    Returns (None, {}, None, None) when *command* is an external command that
    neither begins with nor references a bundled script.
    """
    mentions = _mentions_bundled_path(command)
    try:
        tokens = shlex.split(command)
    except ValueError as exc:
        if mentions:
            return None, {}, command, f"unparseable shell quoting in bundled hook command ({exc})"
        return None, {}, None, None

    if _has_shell_metacharacters(command):
        if mentions:
            return (
                None,
                {},
                command,
                "disallowed shell metacharacters or substitution in bundled hook command",
            )
        return None, {}, None, None

    idx = 0
    inline_env: dict[str, str] = {}
    if idx < len(tokens) and tokens[idx] == "env":
        idx += 1
        if idx < len(tokens) and tokens[idx].startswith("-"):
            if mentions:
                return None, {}, command, f"unsupported `env` flag {tokens[idx]!r} in hook command"
            return None, {}, None, None
    while idx < len(tokens) and _ENV_ASSIGN_RE.match(tokens[idx]):
        k, v = tokens[idx].split("=", 1)
        if _is_forbidden_env_key(k):
            if mentions:
                return None, {}, command, f"disallowed environment override {k!r} in bundled hook command"
            return None, {}, None, None
        if "`" in v or "$(" in v or "\n" in v:
            if mentions:
                return (
                    None,
                    {},
                    command,
                    f"disallowed command substitution or newline in inline environment value for {k!r}",
                )
            return None, {}, None, None
        inline_env[k] = v
        idx += 1

    argv = tokens[idx:]
    if not argv:
        return (None, {}, command, "empty bundled hook command") if mentions else (None, {}, None, None)

    root_resolved = bundle_dir.resolve()

    prog_rel, prog_err = _match_bundled_rel(argv[0], surface)
    if prog_err is not None:
        return None, {}, argv[0], prog_err
    if prog_rel is not None:
        script_path, res_err = _resolve_contained_script(prog_rel, bundle_dir, surface)
        if res_err is not None or script_path is None:
            return None, {}, prog_rel, res_err
        if not os.access(script_path, os.X_OK):
            return None, {}, prog_rel, f"{prog_rel}: script is not executable (missing +x or #! shebang)"
        extra_args = _expand_trailing_args(argv[1:], root_resolved, surface)
        return [str(script_path), *extra_args], inline_env, prog_rel, None

    if argv[0] in _INTERPRETER_CMDS and len(argv) >= 2 and not argv[1].startswith("-"):
        arg_rel, arg_err = _match_bundled_rel(argv[1], surface)
        if arg_err is not None:
            return None, {}, argv[1], arg_err
        if arg_rel is not None:
            script_path, res_err = _resolve_contained_script(arg_rel, bundle_dir, surface)
            if res_err is not None or script_path is None:
                return None, {}, arg_rel, res_err
            interp_path = shutil.which(argv[0], path=os.environ.get("PATH"))
            if interp_path is None:
                return None, {}, arg_rel, f"{argv[0]!r} interpreter not found on host PATH"
            extra_args = _expand_trailing_args(argv[2:], root_resolved, surface)
            return [interp_path, str(script_path), *extra_args], inline_env, arg_rel, None

    if mentions:
        return (
            None,
            {},
            command,
            "uncontained command referencing a bundled hook script (must execute the bundled script directly)",
        )
    return None, {}, None, None


def _build_hook_env(surface: str, root_resolved: Path, inline_env: dict[str, str]) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in _AMBIENT_SURFACE_EXACT
        and not k.endswith("_HOOK_SURFACE")
        and not k.endswith("_HOOK_EVENT")
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if surface == "claude":
        env["CLAUDE_PLUGIN_ROOT"] = str(root_resolved)
    elif surface == "antigravity":
        env["PLUGIN_ROOT"] = str(root_resolved)
        env["PLUGIN_DATA"] = str(root_resolved)
    env.update(inline_env)
    return env


def _run_hook_process(
    exec_argv: list[str],
    *,
    cwd: Path,
    stdin_payload: str,
    env: dict[str, str],
    timeout: float,
) -> tuple[int, str, str]:
    proc = subprocess.Popen(
        exec_argv,
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(input=stdin_payload, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()
        raise
    return proc.returncode, stdout, stderr


def smoke_check_hooks(
    bundle_dir: Path,
    surface: str,
    *,
    timeout: float = 5.0,
) -> list[str]:
    """Run PreToolUse smoke checks on bundled hook scripts under *bundle_dir*.

    Only checks hooks whose command references a bundled script inside
    *bundle_dir*. Returns an empty list when all checks pass (or no bundled
    PreToolUse hooks exist). Raises ``ValueError`` for unknown *surface*.
    """
    if surface not in SUPPORTED_SURFACES:
        raise ValueError(f"unsupported smoke-check surface: {surface!r}")

    if surface == "antigravity":
        hooks_path = bundle_dir / "hooks.json"
    elif surface == "cursor":
        hooks_path = bundle_dir / ".cursor" / "hooks.json"
    else:
        hooks_path = bundle_dir / "hooks" / "hooks.json"

    if not hooks_path.is_file():
        return []

    try:
        hooks_doc = json.loads(hooks_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"{hooks_path.name}: invalid JSON ({exc})"]
    if not isinstance(hooks_doc, dict):
        return [f"{hooks_path.name}: expected top-level JSON object"]

    commands, parse_errors = _iter_pretool_commands(hooks_doc, surface)
    problems: list[str] = list(parse_errors)
    if not commands:
        return problems

    root_resolved = bundle_dir.resolve()
    with tempfile.TemporaryDirectory(prefix="cisternal-smoke-cwd-") as workspace_tmp:
        run_cwd = root_resolved if surface == "antigravity" else Path(workspace_tmp).resolve()
        for event_name, matcher, cmd in commands:
            exec_argv, inline_env, label, err = _parse_hook_invocation(cmd, bundle_dir, surface)
            if err is not None:
                problems.append(err)
                continue
            if exec_argv is None or label is None:
                continue

            env = _build_hook_env(surface, root_resolved, inline_env)
            envelope = json.dumps(
                benign_pretool_envelope(surface, matcher, event=event_name, cwd=str(run_cwd))
            )
            try:
                rc, stdout, stderr = _run_hook_process(
                    exec_argv,
                    cwd=run_cwd,
                    stdin_payload=envelope,
                    env=env,
                    timeout=timeout,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                problems.append(f"{label} ({matcher or '*'}): smoke run failed ({exc})")
                continue

            verdict_err = validate_allow_output(surface, rc, stdout, stderr)
            if verdict_err is not None:
                problems.append(f"{label} ({matcher or '*'}): {verdict_err}")

    return problems


def stage_and_smoke_check(
    files: Mapping[str, str],
    surface: str,
    *,
    timeout: float = 5.0,
) -> list[str]:
    """Stage *files* into a temp dir, verify materialization, and run ``smoke_check_hooks``.

    Fails closed if ``write_bundle`` drops or truncates any emitted file (since
    ``FileWriterSink`` logs and swallows ``OSError`` without raising).
    """
    if surface not in SUPPORTED_SURFACES:
        raise ValueError(f"unsupported smoke-check surface: {surface!r}")
    hooks_rel = (
        "hooks.json"
        if surface == "antigravity"
        else (".cursor/hooks.json" if surface == "cursor" else "hooks/hooks.json")
    )
    if hooks_rel not in files:
        return []

    from cisternal.export.write import write_bundle  # noqa: PLC0415

    try:
        with tempfile.TemporaryDirectory(prefix=f"cisternal-{surface}-smoke-") as tmp:
            staged = Path(tmp)
            write_bundle(dict(files), staged, dry_run=False)
            missing: list[str] = []
            for rel, content in sorted(files.items()):
                staged_file = staged / rel
                expected_bytes = str(content).encode("utf-8", errors="surrogatepass")
                try:
                    if not staged_file.is_file() or staged_file.read_bytes() != expected_bytes:
                        missing.append(rel)
                except OSError:
                    missing.append(rel)
            if missing:
                return [
                    "failed to materialize staged bundle file(s) before hook smoke check: "
                    + ", ".join(missing)
                ]
            return smoke_check_hooks(staged, surface, timeout=timeout)
    except (OSError, ValueError) as exc:
        return [f"failed to stage bundle for hook smoke check ({exc})"]
