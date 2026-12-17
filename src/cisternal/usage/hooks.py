"""Hook handlers and error classification for Claude Code PreToolUse and PostToolUse (Spec §C5)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import tomllib
from typing import Any

from cisternal.telemetry_setting import ErrorEnvelopeKind, discover_registration
from cisternal.usage.paths import (
    MAX_FILE_SIZE_BYTES,
    MAX_RECORD_LINE_BYTES,
    atomic_append_jsonl,
    resolve_sessions_dir,
)
from cisternal.usage.registrations import ActiveRegistrations, scan_active_registrations
from cisternal.usage.transcript import canonical_tool_key, parse_cli_commands

_log = logging.getLogger("cisternal.usage.hooks")

DEFAULT_STATEFUL_NUDGE_FEATURE: str = "stateful_nudge_ledger"
NUDGE_STATE_FILENAME: str = "nudge_state.jsonl"
SHADOW_VERDICTS_FILENAME: str = "shadow_verdicts.jsonl"
VALID_NUDGE_STAGES: frozenset[str] = frozenset({"off", "shadow", "advisory", "enforce"})
OBJECTIVE_HOLD_STATES: frozenset[str] = frozenset(
    {
        "active_hold_l2",
        "active_hold_l3",
        "missing_conclude_trigger_eval",
    }
)
SUPPRESSED_SOFT_STATES: frozenset[str] = frozenset({"repeated_marginal"})
_CLEARED_STATES: frozenset[str] = frozenset({"cleared", "resolved", "nominal", "none", "off"})

# A session id becomes a directory name under the sessions dir; anything that
# could escape it (absolute paths, "..", separators) is rejected.
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _safe_session_id(raw: Any) -> str | None:
    session_id = str(raw or "").strip()
    if not session_id or not _SESSION_ID_RE.match(session_id) or ".." in session_id:
        return None
    return session_id


def classify_mcp_error(
    canonical_key: str,
    tool_response: Any,
    *,
    is_protocol_error: bool = False,
    error_envelope_kind: ErrorEnvelopeKind | None = None,
) -> tuple[bool, str | None, str | None]:
    """Classify tool result into ``(is_error, error_code, error_message)``.

    Envelope shapes:
    - ``"ok_false"`` (default): top-level ``ok is False``.
    - ``"ok_or_error_code"``: top-level ``ok is False`` or ``(bool(error_code) and ok is not True)``.
    - ``"error_and_message"``: top-level dict with non-empty str ``error``, str ``message``, and ``ok is not True``.
    """
    if is_protocol_error:
        msg: str | None = None
        if isinstance(tool_response, dict):
            if "content" in tool_response and isinstance(
                tool_response["content"], list
            ):
                for item in tool_response["content"]:
                    if isinstance(item, dict) and "text" in item:
                        msg = str(item["text"])
                        break
                    elif isinstance(item, str):
                        msg = item
                        break
            elif "text" in tool_response:
                msg = str(tool_response["text"])
            elif "message" in tool_response:
                msg = str(tool_response["message"])
            elif "error" in tool_response:
                msg = str(tool_response["error"])
        elif isinstance(tool_response, str):
            msg = tool_response

        if not msg:
            msg = "Protocol error" if tool_response is None else str(tool_response)
        return True, "PROTOCOL_ERROR", msg

    # Non-protocol: extract JSON text or dict
    text: str | None = None
    resp_obj: dict[str, Any] | None = None

    if isinstance(tool_response, dict):
        if "content" in tool_response and isinstance(tool_response["content"], list):
            for item in tool_response["content"]:
                if isinstance(item, dict) and "text" in item:
                    text = str(item["text"])
                    break
                elif isinstance(item, str):
                    text = item
                    break
        elif "text" in tool_response:
            text = str(tool_response["text"])
        else:
            resp_obj = tool_response
    elif isinstance(tool_response, list):
        for item in tool_response:
            if isinstance(item, dict) and "text" in item:
                text = str(item["text"])
                break
            elif isinstance(item, str):
                text = item
                break
    elif isinstance(tool_response, str):
        text = tool_response

    if resp_obj is None and text:
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                resp_obj = parsed
        except Exception:
            return False, None, None

    if resp_obj is None:
        return False, None, None

    server = canonical_key.split("/", 1)[0] if "/" in canonical_key else ""
    kind = error_envelope_kind
    if kind is None:
        reg = discover_registration(server) if server else None
        kind = reg.error_envelope_kind if reg is not None else "ok_false"

    # Envelope classification rules by ErrorEnvelopeKind:
    if kind == "ok_or_error_code":
        ok_val = resp_obj.get("ok")
        err_code = resp_obj.get("error_code")
        if ok_val is False or (bool(err_code) and ok_val is not True):
            code = str(err_code or resp_obj.get("error") or "error")
            msg = str(resp_obj.get("message") or resp_obj.get("error") or "")
            return True, code, msg
        return False, None, None

    if kind == "error_and_message":
        err = resp_obj.get("error")
        msg = resp_obj.get("message")
        ok_val = resp_obj.get("ok")
        if (
            isinstance(err, str)
            and bool(err)
            and isinstance(msg, str)
            and ok_val is not True
        ):
            return True, err, msg
        return False, None, None

    # Default ("ok_false"):
    if resp_obj.get("ok") is False:
        err_code = resp_obj.get("error_code") or resp_obj.get("error") or "error"
        msg = resp_obj.get("error") or resp_obj.get("message") or ""
        return True, str(err_code), str(msg)

    return False, None, None


def handle_post_tool_use(
    payload: dict[str, Any] | str,
    sessions_dir: Path | None = None,
    *,
    families: dict[str, tuple[str, ...]] | None = None,
    registrations: ActiveRegistrations | None = None,
) -> bool:
    """Process PostToolUse hook payload and record errors to session ledger."""
    try:
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict):
            return False

        tool_name = str(payload.get("tool_name") or payload.get("tool") or "")
        if not tool_name.startswith("mcp__"):
            return False

        session_id = _safe_session_id(payload.get("session_id"))
        if session_id is None:
            return False

        s_dir = sessions_dir
        if s_dir is None:
            resolved, _ = resolve_sessions_dir(is_hook=True)
            if resolved is None:
                return False
            s_dir = resolved

        regs = registrations
        if regs is None:
            try:
                regs = scan_active_registrations(sessions_dir=s_dir)
            except Exception:
                regs = None

        declared_servers = regs.servers if regs is not None else ()
        try:
            canonical_key = canonical_tool_key(tool_name, declared_servers=declared_servers)
        except Exception:
            return False

        tool_response = payload.get("tool_response") or payload.get("tool_result")

        is_proto_error = bool(
            payload.get("is_error")
            or payload.get("isError")
            or payload.get("hook_event_name") in ("PostToolUseFailure",)
            or (
                isinstance(tool_response, dict)
                and (
                    tool_response.get("is_error")
                    or tool_response.get("isError")
                )
            )
        )

        is_err, err_code, err_msg = classify_mcp_error(
            canonical_key, tool_response, is_protocol_error=is_proto_error
        )

        # Record any explicit lifecycle/hold state carried in the tool response
        _maybe_record_post_tool_state(
            session_id=session_id,
            canonical_key=canonical_key,
            payload=payload,
            tool_response=tool_response,
            sessions_dir=s_dir,
        )

        if not is_err:
            return False

        fam_map = families
        if fam_map is None:
            fam_map = regs.families if regs is not None else {}

        tool_family: str | None = None
        if fam_map:
            for fam_name, members in fam_map.items():
                if canonical_key in members:
                    tool_family = fam_name
                    break

        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "session_id": session_id,
            "tool": canonical_key,
            "family": tool_family,
            "error_code": str(err_code) if err_code is not None else None,
            "message": str(err_msg)[:512] if err_msg else None,
            "source": "post_tool_use",
        }

        ledger_path = s_dir / session_id / "errors.jsonl"
        return atomic_append_jsonl(ledger_path, record)
    except Exception as exc:
        _log.warning("PostToolUse hook error (failing open): %s", exc)
        return False


def is_suppressed(
    ledger_path: Path,
    canonical_key: str,
    tool_family: str | None,
) -> bool:
    """Return True if session ledger contains matching error for tool or family."""
    try:
        if not ledger_path.is_file():
            return False
        content = ledger_path.read_text(encoding="utf-8", errors="replace")
    except (OSError, UnicodeDecodeError) as exc:
        _log.warning("Failed reading error ledger %s: %s", ledger_path, exc)
        return False

    for line in content.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("tool") == canonical_key:
            return True
        if tool_family and rec.get("family") == tool_family:
            return True
    return False


def _normalize_verb_table(verbs: dict[str, Any]) -> dict[str, Any]:
    """Ensure verb table contains lookups by both manifest key and binary name."""
    norm = dict(verbs)
    for _k, v_val in verbs.items():
        binary = getattr(v_val, "binary", None)
        if not binary and isinstance(v_val, dict):
            binary = v_val.get("binary")
        if binary and isinstance(binary, str) and binary not in norm:
            norm[binary] = v_val
    return norm


def handle_pre_tool_use(
    payload: dict[str, Any] | str,
    sessions_dir: Path | None = None,
    *,
    registrations: ActiveRegistrations | None = None,
) -> dict[str, Any] | None:
    """Process PreToolUse hook payload and return nudge dictionary if applicable."""
    try:
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict):
            return None

        tool_name = str(payload.get("tool_name") or payload.get("tool") or "")
        if tool_name != "Bash":
            return None

        s_dir = sessions_dir
        if s_dir is None:
            resolved, _ = resolve_sessions_dir(is_hook=True)
            if resolved is None:
                return None
            s_dir = resolved

        try:
            if s_dir.exists() and not os.access(s_dir, os.R_OK | os.X_OK):
                return None
        except OSError:
            return None

        regs = registrations
        if regs is None:
            regs = scan_active_registrations(sessions_dir=s_dir)

        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            tool_input = payload.get("toolCall", {}).get("args", {})
        if not isinstance(tool_input, dict):
            return None

        cmd = str(
            tool_input.get("command") or tool_input.get("CommandLine") or ""
        ).strip()
        if not cmd:
            return None

        verb_table = _normalize_verb_table(regs.verbs)
        matches = parse_cli_commands(cmd, verb_table)
        if not matches:
            return None

        session_id = _safe_session_id(payload.get("session_id"))
        ledger_path = (
            (s_dir / session_id / "errors.jsonl")
            if session_id
            else Path("/nonexistent")
        )

        for binary, subcommand in matches:
            verb_info = verb_table.get(binary)
            if not verb_info:
                continue

            exclude = getattr(verb_info, "exclude", ())
            if not exclude and isinstance(verb_info, dict):
                exclude = verb_info.get("exclude", ())
            if subcommand in exclude:
                continue

            subcommands = getattr(verb_info, "subcommands", {})
            if not subcommands and isinstance(verb_info, dict):
                subcommands = verb_info.get("subcommands", {})
            canonical_target = subcommands.get(subcommand)
            if not canonical_target or not isinstance(canonical_target, str):
                continue

            tool_family = getattr(verb_info, "tool_family", None)
            if not tool_family and isinstance(verb_info, dict):
                tool_family = verb_info.get("tool_family")

            # Active check: canonical key must be registered
            raw_name = regs.tools.get(canonical_target)
            if not raw_name:
                continue

            # Suppression check: check session error ledger
            if is_suppressed(ledger_path, canonical_target, tool_family):
                continue

            # Nudge triggered on first eligible segment
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "additionalContext": (
                        f"An equivalent MCP tool is available: {raw_name} ({canonical_target})."
                    ),
                }
            }

        return None
    except Exception as exc:
        _log.warning("PreToolUse hook error (failing open): %s", exc)
        return None


def _parse_response_dict(tool_response: Any) -> dict[str, Any] | None:
    """Extract JSON dict from MCP tool_response payload if present."""
    if isinstance(tool_response, dict):
        content = tool_response.get("content")
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and "text" in item:
                    try:
                        parsed = json.loads(str(item["text"]))
                        if isinstance(parsed, dict):
                            return parsed
                    except Exception:
                        continue
        return tool_response
    if isinstance(tool_response, str):
        try:
            parsed = json.loads(tool_response)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return None
    return None


def _maybe_record_post_tool_state(
    *,
    session_id: str,
    canonical_key: str,
    payload: Mapping[str, Any],
    tool_response: Any,
    sessions_dir: Path,
) -> None:
    """Best-effort recording of explicit lifecycle/hold state from PostToolUse."""
    resp = _parse_response_dict(tool_response) or {}
    state_name: str | None = None
    for key in ("nudge_state", "stepback_state", "hold_state"):
        raw = resp.get(key) or payload.get(key)
        if isinstance(raw, str) and raw.strip():
            state_name = raw.strip()
            break

    hold_level = resp.get("escalation_level")
    if hold_level is None:
        hold_level = resp.get("hold_level")
    if state_name is None and hold_level in (2, 3):
        state_name = f"active_hold_l{hold_level}"
    elif state_name is None and hold_level == 0 and "escalation_level" in resp:
        state_name = "cleared"
    elif state_name is None and resp.get("conclude_trigger_evaluated") is False:
        state_name = "missing_conclude_trigger_eval"

    if not state_name:
        return

    campaign_id = resp.get("campaign_id") or payload.get("campaign_id")
    record_session_state(
        session_id,
        state_name,
        sessions_dir=sessions_dir,
        tool=canonical_key,
        campaign_id=str(campaign_id) if campaign_id is not None else None,
        hold_level=hold_level if isinstance(hold_level, (int, str)) else None,
        conclude_trigger_evaluated=(
            bool(resp["conclude_trigger_evaluated"])
            if isinstance(resp.get("conclude_trigger_evaluated"), bool)
            else None
        ),
        source="post_tool_use",
    )


def record_session_state(
    session_id: str,
    state: str | Mapping[str, Any],
    *,
    sessions_dir: Path | None = None,
    tool: str | None = None,
    campaign_id: str | None = None,
    hold_level: int | str | None = None,
    conclude_trigger_evaluated: bool | None = None,
    marginal_streak: int | None = None,
    metadata: Mapping[str, Any] | None = None,
    source: str = "hook_state",
) -> bool:
    """Append a bounded stateful nudge ledger entry under resolve_sessions_dir(is_hook=True).

    Uses ``atomic_append_jsonl`` with the 4096 B line cap and 1 MiB file cap.
    Fails open (returns False) on invalid session IDs, unconfigured sessions dir,
    or I/O errors.
    """
    try:
        safe_sid = _safe_session_id(session_id)
        if safe_sid is None:
            return False

        s_dir = sessions_dir
        if s_dir is None:
            resolved, _ = resolve_sessions_dir(is_hook=True)
            if resolved is None:
                return False
            s_dir = resolved

        extra: dict[str, Any] = {}
        if isinstance(state, Mapping):
            state_map: dict[str, Any] = {str(k): v for k, v in state.items()}
            state_name = str(state_map.get("state") or state_map.get("status") or "").strip()
            for k in (
                "tool",
                "campaign_id",
                "hold_level",
                "conclude_trigger_evaluated",
                "marginal_streak",
            ):
                val = state_map.get(k)
                if val is not None:
                    extra[k] = val
            meta_val = state_map.get("metadata")
            if isinstance(meta_val, Mapping):
                extra["metadata"] = dict(meta_val)
        else:
            state_name = str(state or "").strip()

        if not state_name:
            return False

        now = datetime.now(timezone.utc)
        record: dict[str, Any] = {
            "timestamp": now.isoformat(),
            "ts": now.timestamp(),
            "session_id": safe_sid,
            "state": state_name,
            "source": source,
            **extra,
        }
        if tool is not None:
            record["tool"] = tool
        if campaign_id is not None:
            record["campaign_id"] = campaign_id
        if hold_level is not None:
            record["hold_level"] = hold_level
        if conclude_trigger_evaluated is not None:
            record["conclude_trigger_evaluated"] = conclude_trigger_evaluated
        if marginal_streak is not None:
            record["marginal_streak"] = marginal_streak
        if metadata is not None:
            record["metadata"] = dict(metadata)

        ledger_path = s_dir / safe_sid / NUDGE_STATE_FILENAME
        return atomic_append_jsonl(
            ledger_path,
            record,
            max_file_size=MAX_FILE_SIZE_BYTES,
            max_line_bytes=MAX_RECORD_LINE_BYTES,
        )
    except Exception as exc:
        _log.warning("record_session_state error (failing open): %s", exc)
        return False


def _load_active_session_states(ledger_path: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """Load latest active state per (campaign/session scope, state_name) from nudge_state.jsonl."""
    try:
        if not ledger_path.is_file():
            return {}
        content = ledger_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        _log.warning("Failed reading nudge state ledger %s: %s", ledger_path, exc)
        return {}

    active: dict[tuple[str, str], dict[str, Any]] = {}
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        state_val = rec.get("state")
        if not isinstance(state_val, str) or not state_val.strip():
            continue
        state_clean = state_val.strip()
        scope = str(rec.get("campaign_id") or "__session__")
        if state_clean in _CLEARED_STATES:
            for key in [k for k in active if k[0] == scope]:
                active.pop(key, None)
        else:
            active[(scope, state_clean)] = rec
    return active


def _hook_project_root() -> Path | None:
    """Return $CLAUDE_PROJECT_DIR as a Path when set and non-empty (matches paths.py hook rule)."""
    raw = os.environ.get("CLAUDE_PROJECT_DIR", "").strip()
    return Path(raw) if raw else None


def _read_nudge_mode_state(
    *,
    feature: str | None = None,
    mode_state_path: Path | str | None = None,
    mode_state_dir: Path | str | None = None,
) -> tuple[str, str, str | None] | None:
    """Read mode-state TOML via stdlib tomllib (fail-open).

    Returns ``(feature_name, current_stage, feature_version)`` or ``None``.
    """
    try:
        feat_slug = (
            feature
            or os.environ.get("CISTERNAL_NUDGE_FEATURE")
            or DEFAULT_STATEFUL_NUDGE_FEATURE
        ).strip() or DEFAULT_STATEFUL_NUDGE_FEATURE

        if mode_state_path is not None:
            toml_path = Path(mode_state_path)
        else:
            from cisternal.shadow.resolution import resolve_mode_state_dir

            ms_res = resolve_mode_state_dir(
                cli_arg=mode_state_dir,
                repo_root=_hook_project_root(),
            )
            toml_path = ms_res.path / f"{feat_slug}.toml"

        if not toml_path.is_file():
            return None

        data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None

        ladder_tbl = data.get("ladder")
        if not isinstance(ladder_tbl, dict):
            return None
        stage = str(ladder_tbl.get("current_stage") or "").strip().lower()
        if stage not in VALID_NUDGE_STAGES:
            return None

        feat_tbl = data.get("feature")
        if isinstance(feat_tbl, dict):
            feature_name = str(feat_tbl.get("name") or feat_slug).strip() or feat_slug
            raw_ver = feat_tbl.get("version")
            feature_version = str(raw_ver).strip() if isinstance(raw_ver, str) and raw_ver.strip() else None
        else:
            feature_name = feat_slug
            feature_version = None

        return feature_name, stage, feature_version
    except Exception as exc:
        _log.debug("Mode-state read skipped/failed open: %s", exc)
        return None


def _resolve_shadow_records_dir(records_dir: Path | str | None = None) -> Path | None:
    """Resolve shadow records directory via cisternal.shadow.resolution (fail-open)."""
    try:
        if records_dir is not None:
            return Path(records_dir)
        from cisternal.shadow.resolution import resolve_log_dir

        return resolve_log_dir(cli_arg=None, repo_root=_hook_project_root()).path
    except Exception as exc:
        _log.debug("Shadow records dir resolution failed open: %s", exc)
        return None


def _format_objective_hold_context(holds: list[dict[str, Any]]) -> str:
    """Format concise PreToolUse additionalContext for objective hold/lifecycle states."""
    priority = {
        "active_hold_l3": 0,
        "active_hold_l2": 1,
        "missing_conclude_trigger_eval": 2,
    }
    ordered = sorted(
        holds,
        key=lambda rec: (
            priority.get(str(rec.get("state")), 99),
            str(rec.get("campaign_id") or ""),
        ),
    )
    parts: list[str] = []
    for rec in ordered:
        state_name = str(rec.get("state"))
        cid = rec.get("campaign_id")
        scope = f" for campaign {cid}" if cid else ""
        if state_name == "active_hold_l3":
            parts.append(
                f"Objective hold active (active_hold_l3){scope}: Level 3 Human Chair "
                "escalation hold requires human chair resolution."
            )
        elif state_name == "active_hold_l2":
            parts.append(
                f"Objective hold active (active_hold_l2){scope}: Level 2 step-back hold "
                "requires review or resolution."
            )
        elif state_name == "missing_conclude_trigger_eval":
            parts.append(
                f"Lifecycle check (missing_conclude_trigger_eval){scope}: conclude-time "
                "step-back trigger evaluation has not completed."
            )
        else:
            parts.append(f"Objective hold active ({state_name}){scope}.")
    return " ".join(parts)


def evaluate_stateful_nudge(
    payload: dict[str, Any] | str,
    sessions_dir: Path | None = None,
    *,
    feature: str | None = None,
    mode_state_path: Path | str | None = None,
    mode_state_dir: Path | str | None = None,
    records_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    """Evaluate stateful session nudge ledger under mode-state governance.

    - ``off`` or unconfigured: returns ``None``.
    - ``shadow``: evaluates objective hold/lifecycle candidate rule, appends a flat
      ``shadow.verdict`` JSONL record via ``atomic_append_jsonl`` to the resolved
      records/log dir (bypassing ``EventPipeline``), and returns ``None``
      (zero ``additionalContext`` emitted).
    - ``advisory`` / ``enforce``: emits ``additionalContext`` ONLY for objective
      hold/lifecycle states (``OBJECTIVE_HOLD_STATES``) and explicitly suppresses
      soft mid-campaign ``repeated_marginal`` advisories per Owner Ruling 4.
    """
    try:
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict):
            return None

        mode_info = _read_nudge_mode_state(
            feature=feature,
            mode_state_path=mode_state_path,
            mode_state_dir=mode_state_dir,
        )
        if mode_info is None:
            return None

        feature_name, stage, feature_version = mode_info
        if stage == "off":
            return None

        session_id = _safe_session_id(payload.get("session_id"))
        if session_id is None:
            return None

        s_dir = sessions_dir
        if s_dir is None:
            resolved, _ = resolve_sessions_dir(is_hook=True)
            s_dir = resolved

        active_states = (
            _load_active_session_states(s_dir / session_id / NUDGE_STATE_FILENAME)
            if s_dir is not None
            else {}
        )

        # Owner Ruling 4: only objective hold/lifecycle states qualify;
        # soft mid-campaign repeated_marginal states are explicitly suppressed.
        objective_holds = [
            rec
            for rec in active_states.values()
            if rec.get("state") in OBJECTIVE_HOLD_STATES
            and rec.get("state") not in SUPPRESSED_SOFT_STATES
        ]

        if stage == "shadow":
            r_dir = _resolve_shadow_records_dir(records_dir)
            if r_dir is not None:
                now = datetime.now(timezone.utc)
                raw_subject = payload.get("subject_key")
                subject_key = (
                    str(raw_subject).strip()
                    if isinstance(raw_subject, str) and raw_subject.strip()
                    else f"session:{session_id}"
                )
                verdict_record: dict[str, Any] = {
                    "event": "shadow.verdict",
                    "feature": feature_name,
                    "subject_key": subject_key,
                    "verdict": bool(objective_holds),
                    "stage": "shadow",
                    "ts": now.timestamp(),
                    "timestamp": now.isoformat(),
                }
                if feature_version is not None:
                    verdict_record["feature_version"] = feature_version
                if objective_holds:
                    verdict_record["matched_states"] = [
                        str(h.get("state")) for h in objective_holds
                    ]
                verdict_path = r_dir / SHADOW_VERDICTS_FILENAME
                try:
                    if verdict_path.is_file() and verdict_path.stat().st_size >= MAX_FILE_SIZE_BYTES:
                        os.replace(verdict_path, verdict_path.with_suffix(".jsonl.1"))
                except OSError:
                    pass
                atomic_append_jsonl(
                    verdict_path,
                    verdict_record,
                    max_file_size=MAX_FILE_SIZE_BYTES,
                    max_line_bytes=MAX_RECORD_LINE_BYTES,
                )
            return None

        if not objective_holds:
            return None

        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "additionalContext": _format_objective_hold_context(objective_holds),
            }
        }
    except Exception as exc:
        _log.warning("evaluate_stateful_nudge error (failing open): %s", exc)
        return None
