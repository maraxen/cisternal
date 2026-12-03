"""Post-export / pre-install smoke checks for bundled plugin hooks.

Validates that bundled PreToolUse hook scripts have executable permissions and
respond with a valid allow output when fed a real surface benign envelope.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from pathlib import Path
from typing import Any

_ALLOW_ANTIGRAVITY_DECISIONS = frozenset({"allow", "ask"})


def benign_pretool_envelope(surface: str, matcher: str) -> dict[str, Any]:
    """Return a canonical benign PreToolUse stdin payload for *surface*."""
    if surface == "antigravity":
        if matcher in ("run_command", "Bash", ""):
            return {
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "echo ok"},
                }
            }
        return {"toolCall": {"name": matcher, "args": {}}}

    if surface == "cursor":
        if matcher in ("Shell", "Bash", ""):
            return {"tool_name": "Shell", "tool_input": {"command": "echo ok"}}
        return {"tool_name": matcher, "tool_input": {}}

    if matcher in ("Bash", ""):
        return {"tool_name": "Bash", "tool_input": {"command": "echo ok"}}
    return {"tool_name": matcher, "tool_input": {}}


def validate_allow_output(
    surface: str,
    returncode: int,
    stdout: str,
    stderr: str,
) -> str | None:
    """Validate a hook's stdout/exit code for a benign PreToolUse probe.

    Returns a descriptive error string on failure, or None when valid.
    """
    if returncode != 0:
        detail = (stderr or stdout).strip()
        if returncode == 126:
            suffix = f" ({detail})" if detail else ""
            return f"exited 126 (permission denied / missing +x){suffix}"
        suffix = f": {detail}" if detail else ""
        return f"exited {returncode}{suffix}"

    text = stdout.strip()
    if surface == "antigravity":
        if not text:
            return "emitted empty stdout; Antigravity requires {\"decision\": \"allow\"|\"ask\"}"
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            return f"emitted non-JSON stdout ({exc}): {text!r}"
        if not isinstance(parsed, dict):
            return f"emitted non-object JSON: {text!r}"
        decision = parsed.get("decision")
        if decision not in _ALLOW_ANTIGRAVITY_DECISIONS:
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
        if parsed.get("permission") == "deny" or parsed.get("decision") == "block":
            return f"blocked benign command on Cursor: {parsed!r}"
        return None

    # Claude Code accepts {} or {"decision": "approve", ...}, and rejects
    # {"decision": "allow"} as invalid schema or "block" as denial.
    decision = parsed.get("decision")
    if decision in ("block", "allow"):
        return f"invalid Claude PreToolUse decision {decision!r} in {parsed!r}"
    return None


def _iter_pretool_commands(hooks_doc: dict[str, Any], surface: str) -> list[tuple[str, str]]:
    """Extract (matcher, command) pairs for PreToolUse command hooks."""
    entries: list[Any] = []
    if surface == "antigravity":
        for plugin_block in hooks_doc.values():
            if isinstance(plugin_block, dict):
                pre = plugin_block.get("PreToolUse")
                if isinstance(pre, list):
                    entries.extend(pre)
    else:
        hooks_root = hooks_doc.get("hooks")
        if isinstance(hooks_root, dict):
            pre = hooks_root.get("PreToolUse")
            if isinstance(pre, list):
                entries.extend(pre)

    commands: list[tuple[str, str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        matcher = str(entry.get("matcher") or "")
        for hook in entry.get("hooks") or ():
            if isinstance(hook, dict) and hook.get("type", "command") == "command":
                cmd = hook.get("command")
                if isinstance(cmd, str) and cmd.strip():
                    commands.append((matcher, cmd.strip()))
    return commands


def _extract_bundled_script(command: str, surface: str) -> str | None:
    """Return bundle-relative script path if *command* invokes a bundled script."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()

    prefixes = (
        ("./scripts/",)
        if surface == "antigravity"
        else (
            "${CLAUDE_PLUGIN_ROOT}/hooks/scripts/",
            "$CLAUDE_PLUGIN_ROOT/hooks/scripts/",
            "./hooks/scripts/",
        )
    )
    for tok in tokens:
        for prefix in prefixes:
            if tok.startswith(prefix):
                rel = tok[len(prefix) :]
                if rel:
                    base = "scripts" if surface == "antigravity" else "hooks/scripts"
                    return f"{base}/{rel}"
    return None


def smoke_check_hooks(
    bundle_dir: Path,
    surface: str,
    *,
    timeout: float = 5.0,
) -> list[str]:
    """Run PreToolUse smoke checks on bundled hook scripts under *bundle_dir*.

    Only checks hooks whose command references a bundled script inside
    *bundle_dir*. Returns an empty list when all checks pass (or no bundled
    PreToolUse hooks exist).
    """
    hooks_path = (
        bundle_dir / "hooks.json"
        if surface == "antigravity"
        else bundle_dir / "hooks" / "hooks.json"
    )
    if not hooks_path.is_file():
        return []

    try:
        hooks_doc = json.loads(hooks_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"{hooks_path.name}: invalid JSON ({exc})"]
    if not isinstance(hooks_doc, dict):
        return [f"{hooks_path.name}: expected top-level JSON object"]

    root_resolved = bundle_dir.resolve()
    base_env = {k: v for k, v in os.environ.items() if k != "PRAXIA_HOOK_SURFACE"}
    if surface == "claude":
        base_env["CLAUDE_PLUGIN_ROOT"] = str(root_resolved)

    problems: list[str] = []
    for matcher, cmd in _iter_pretool_commands(hooks_doc, surface):
        rel_script = _extract_bundled_script(cmd, surface)
        if rel_script is None:
            continue

        rel_path = Path(rel_script)
        if ".." in rel_path.parts or rel_path.is_absolute():
            problems.append(f"{rel_script}: invalid bundled script path")
            continue

        script_path = (bundle_dir / rel_path).resolve()
        if not script_path.is_relative_to(root_resolved) or not script_path.is_file():
            problems.append(f"{rel_script}: bundled hook script does not exist")
            continue
        if not os.access(script_path, os.X_OK):
            problems.append(f"{rel_script}: script is not executable (missing +x)")
            continue

        envelope = json.dumps(benign_pretool_envelope(surface, matcher))
        try:
            proc = subprocess.run(
                ["sh", "-c", cmd],
                cwd=root_resolved,
                input=envelope,
                capture_output=True,
                text=True,
                env=base_env,
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            problems.append(f"{rel_script} ({matcher or '*'}): smoke run failed ({exc})")
            continue

        err = validate_allow_output(surface, proc.returncode, proc.stdout, proc.stderr)
        if err is not None:
            problems.append(f"{rel_script} ({matcher or '*'}): {err}")

    return problems
