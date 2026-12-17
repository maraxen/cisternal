"""Lightweight CLI entry point for Claude Code hooks (PreToolUse, PostToolUse).

Bypasses heavy CLI framework loading to satisfy the <= 150 ms cold start budget (Spec §C5).
"""

from __future__ import annotations

import json
import os
import sys
from typing import Sequence


def _emit_deny(reason: str) -> None:
    deny = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
    sys.stdout.write(json.dumps(deny) + "\n")
    sys.stdout.flush()


def _parse_policy_options(args: Sequence[str]) -> tuple[str | None, str | None, str | None]:
    policy_file = os.environ.get("CISTERNAL_POLICY_FILE", "").strip() or None
    log_file = os.environ.get("CISTERNAL_POLICY_LOG", "").strip() or None
    mode = os.environ.get("CISTERNAL_POLICY_MODE", "").strip() or None

    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--policy" and i + 1 < len(args):
            policy_file = args[i + 1].strip() or None
            i += 2
            continue
        if arg.startswith("--policy="):
            policy_file = arg.partition("=")[2].strip() or None
            i += 1
            continue
        if arg == "--log" and i + 1 < len(args):
            log_file = args[i + 1].strip() or None
            i += 2
            continue
        if arg.startswith("--log="):
            log_file = arg.partition("=")[2].strip() or None
            i += 1
            continue
        if arg == "--mode" and i + 1 < len(args):
            mode = args[i + 1].strip() or None
            i += 2
            continue
        if arg.startswith("--mode="):
            mode = arg.partition("=")[2].strip() or None
            i += 1
            continue
        i += 1

    return policy_file, log_file, mode


def _merge_pre_tool_nudges(
    primary: dict[str, object] | None,
    secondary: dict[str, object] | None,
) -> dict[str, object] | None:
    """Merge up to two PreToolUse additionalContext payloads into one JSON object."""
    if primary is None:
        return secondary
    if secondary is None:
        return primary
    out_a = primary.get("hookSpecificOutput") if isinstance(primary, dict) else None
    out_b = secondary.get("hookSpecificOutput") if isinstance(secondary, dict) else None
    ctx_a = out_a.get("additionalContext") if isinstance(out_a, dict) else None
    ctx_b = out_b.get("additionalContext") if isinstance(out_b, dict) else None
    if isinstance(ctx_a, str) and isinstance(ctx_b, str) and ctx_a and ctx_b:
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "additionalContext": f"{ctx_a}\n{ctx_b}",
            }
        }
    return primary


def main(argv: Sequence[str] | None = None) -> int:
    """Execute hook handler based on CLI arguments and standard input."""
    if argv is None:
        argv = sys.argv[1:]

    if not argv:
        return 0

    subcommand = argv[0].strip()
    policy_file, log_file, mode_override = _parse_policy_options(argv[1:])

    is_policy_cmd = subcommand in ("policy-check", "policy_check")
    is_pre_tool_cmd = subcommand in ("pre-tool-use", "pre_tool_use")

    if is_policy_cmd and policy_file is None:
        sys.stderr.write("cisternal-hook policy-check requires --policy or CISTERNAL_POLICY_FILE\n")
        sys.stderr.flush()
        return 2

    def _fail_closed_for_active_policy(reason: str) -> int:
        effective_mode = mode_override
        if effective_mode is None and policy_file is not None:
            try:
                from cisternal.usage.policy_hook import load_policy

                effective_mode = load_policy(policy_file).mode
            except Exception:
                effective_mode = "enforce"
        if effective_mode in ("off", "shadow"):
            return 0
        _emit_deny(reason)
        return 0

    try:
        raw_in = sys.stdin.read()
        if not raw_in.strip():
            if policy_file is not None and (is_pre_tool_cmd or is_policy_cmd):
                return _fail_closed_for_active_policy(
                    "path/URL policy hook received empty stdin; failing closed"
                )
            return 0
        payload = json.loads(raw_in)
    except Exception as exc:
        if policy_file is not None and (is_pre_tool_cmd or is_policy_cmd):
            return _fail_closed_for_active_policy(
                f"path/URL policy hook received invalid stdin JSON ({type(exc).__name__}); failing closed"
            )
        # Fail open on unreadable/invalid input when no policy is active
        return 0

    if not isinstance(payload, dict):
        if policy_file is not None and (is_pre_tool_cmd or is_policy_cmd):
            return _fail_closed_for_active_policy(
                "path/URL policy hook payload is not a JSON object; failing closed"
            )
        return 0

    if subcommand in ("pre-tool-use", "pre_tool_use"):
        # Ruling guard runs first and outside the fail-open try below: a broken
        # usage handler must never let a ruling write through. The guard itself
        # fails closed: an exception inside it denies the call.
        try:
            from cisternal.usage.ruling_guard import guard_denial

            denial = guard_denial(payload.get("tool_name"), payload.get("tool_input"))
        except Exception as exc:
            denial = (
                "ruling guard could not run "
                f"({type(exc).__name__}), so this call is denied (fail closed)"
            )
        if denial is not None:
            _emit_deny(denial)
            return 0

    if policy_file is not None and subcommand in (
        "pre-tool-use",
        "pre_tool_use",
        "policy-check",
        "policy_check",
    ):
        # Policy hook also runs outside the fail-open try below when a policy is active.
        try:
            from cisternal.usage.policy_hook import handle_policy_hook

            policy_deny = handle_policy_hook(
                payload,
                policy_file,
                log_path=log_file,
                mode_override=mode_override,
            )
        except Exception as exc:
            if mode_override in ("off", "shadow"):
                policy_deny = None
            else:
                _emit_deny(
                    "path/URL policy hook could not run "
                    f"({type(exc).__name__}), so this call is denied (fail closed)"
                )
                return 0
        if policy_deny is not None:
            sys.stdout.write(json.dumps(policy_deny) + "\n")
            sys.stdout.flush()
            return 0

    if subcommand in ("policy-check", "policy_check"):
        return 0

    try:
        if subcommand in ("pre-tool-use", "pre_tool_use"):
            from cisternal.usage.hooks import (
                evaluate_stateful_nudge,
                handle_pre_tool_use,
            )

            nudge = handle_pre_tool_use(payload)
            stateful_nudge = evaluate_stateful_nudge(payload)
            combined = _merge_pre_tool_nudges(nudge, stateful_nudge)
            if combined is not None:
                sys.stdout.write(json.dumps(combined) + "\n")
                sys.stdout.flush()
        elif subcommand in ("post-tool-use", "post_tool_use"):
            from cisternal.usage.hooks import handle_post_tool_use

            handle_post_tool_use(payload)
        elif subcommand in ("post-tool-failure", "post_tool_failure"):
            from cisternal.usage.hooks import handle_post_tool_use

            payload["is_error"] = True
            handle_post_tool_use(payload)
    except Exception:  # noqa: S110  # Hook handlers fail open
        pass

    return 0


if __name__ == "__main__":
    sys.exit(main())
