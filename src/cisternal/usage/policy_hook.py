"""Generic path-and-URL PreToolUse policy handler (Parity Evidence Standard §5.3, WP23).

Evaluates tool calls against a deny policy (paths, write-denied paths, repo/mirror
URLs, and identifying strings) across the full §5.3 tool surface:
``Read``, ``Edit``, ``Write``, ``NotebookRead``, ``NotebookEdit``, ``Grep``,
``Glob``, ``WebFetch``, ``WebSearch``, ``Bash``, and MCP tools carrying path,
workspace, URL, URI, or query arguments.

Stdlib + ``cisternal.usage.paths`` only to stay well within the 150 ms hook
cold-start budget.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import fnmatch
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shlex
import tomllib
from typing import Any
from urllib.parse import unquote, urlparse

from cisternal.usage.paths import atomic_append_jsonl, resolve_sessions_dir

__all__ = [
    "POLICY_LOG_MAX_FILE_BYTES",
    "VALID_MODES",
    "PathUrlPolicy",
    "PolicyDecision",
    "canonicalize_path",
    "evaluate_policy",
    "handle_policy_hook",
    "load_policy",
    "normalize_url",
]

_log = logging.getLogger("cisternal.usage.policy_hook")

VALID_MODES: frozenset[str] = frozenset({"off", "shadow", "advisory", "enforce"})
POLICY_LOG_MAX_FILE_BYTES: int = 64 * 1024 * 1024  # 64 MiB

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

_FILE_READ_TOOLS = frozenset({"Read", "NotebookRead"})
_FILE_WRITE_TOOLS = frozenset({"Write", "Edit", "NotebookEdit"})
_SEARCH_TOOLS = frozenset({"Grep", "Glob"})
_WEB_TOOLS = frozenset({"WebFetch", "WebSearch"})
_COVERED_LOCAL_TOOLS = _FILE_READ_TOOLS | _FILE_WRITE_TOOLS | _SEARCH_TOOLS | frozenset({"Bash"})

_PATH_ARG_KEYS = frozenset({
    "path",
    "paths",
    "file_path",
    "filepath",
    "file",
    "files",
    "dir",
    "dirs",
    "directory",
    "directories",
    "root",
    "roots",
    "workspace",
    "workspaces",
    "workspace_root",
    "repo",
    "repo_path",
    "project_root",
    "project_dir",
    "cwd",
    "target",
    "source",
    "src",
    "dest",
    "destination",
    "notebook_path",
    "folder",
    "base_path",
})
_PATH_ARG_SUFFIXES = ("_path", "_paths", "_dir", "_dirs", "_root", "_file", "_workspace", "_folder")

_URL_ARG_KEYS = frozenset({
    "url",
    "urls",
    "uri",
    "uris",
    "href",
    "endpoint",
    "link",
    "repo_url",
    "remote",
})
_URL_ARG_SUFFIXES = ("_url", "_urls", "_uri", "_uris")

_QUERY_ARG_KEYS = frozenset({
    "query",
    "q",
    "search_query",
    "keywords",
    "term",
    "prompt",
})

_NETWORK_TOOL_HINTS = (
    "web",
    "fetch",
    "http",
    "browser",
    "internet",
    "online",
    "brave",
    "tavily",
    "exa",
    "perplexity",
    "serp",
    "google",
    "bing",
    "ddg",
    "duckduckgo",
    "context7",
)

_SHELL_BINARIES = frozenset({"sh", "bash", "dash", "zsh", "ksh", "fish"})
_MUTATING_VERBS = frozenset({
    "rm",
    "rmdir",
    "mv",
    "cp",
    "tee",
    "touch",
    "truncate",
    "dd",
    "ln",
    "chmod",
    "chown",
    "install",
    "mkdir",
    "sed",
    "awk",
    "perl",
    "ruby",
    "python",
    "python3",
    "node",
    "sh",
    "bash",
    "dash",
    "zsh",
    "patch",
    "git",
})

_EMBEDDED_URL_RE = re.compile(
    r"(?:https?|ssh|git)://[^\s\"'<>()\[\]{},;]+|"
    r"[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:[^\s\"'<>()\[\]{},;]+"
)
_EMBEDDED_PATH_RE = re.compile(
    r"file://[^\s\"'<>()\[\]{},;]+|"
    r"(?:~|\.\.?)(?:/[^\s\"'`<>()\[\]{},;:]*)+|"
    r"/[^\s\"'`<>()\[\]{},;:]*"
)
_GH_REPO_CLONE_RE = re.compile(
    r"\bgh\s+repo\s+clone\s+(?:-[A-Za-z0-9]+\s+|--[A-Za-z0-9-]+(?:=\S+|\s+\S+)?\s+)*"
    r"([^\s\"';|&<>()]+)"
)
_REDIR_PREFIX_RE = re.compile(r"^[0-9]*[<>]+")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*")
_VAR_AFTER_DOLLAR_RE = re.compile(r"^[A-Za-z_{(@*#?!0-9-]")
_SCP_GIT_RE = re.compile(r"^([A-Za-z0-9._-]+)@([A-Za-z0-9.-]+):(.+)$")


@dataclass(frozen=True, slots=True)
class PathUrlPolicy:
    """Path, URL, and identifying-string deny policy for PreToolUse enforcement."""

    denied_paths: tuple[str, ...] = ()
    denied_urls: tuple[str, ...] = ()
    identifying_strings: tuple[str, ...] = ()
    write_denied_paths: tuple[str, ...] = ()
    mode: str = "enforce"
    policy_sha256: str | None = None
    record_id: str | None = None
    log_path: str | None = None
    cwd: str | None = None

    def __post_init__(self) -> None:
        if self.mode not in VALID_MODES:
            raise ValueError(f"Invalid policy mode {self.mode!r}; expected one of {sorted(VALID_MODES)}")

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        *,
        policy_sha256: str | None = None,
    ) -> PathUrlPolicy:
        """Build a PathUrlPolicy from a parsed TOML or JSON dictionary."""
        raw = dict(data)
        nested = raw.get("policy")
        if isinstance(nested, dict):
            merged = dict(nested)
            for key in ("mode", "record_id", "policy_sha256", "log_path", "cwd"):
                if key in raw and key not in merged:
                    merged[key] = raw[key]
            raw = merged

        def _str_tuple(key: str) -> tuple[str, ...]:
            val = raw.get(key, ())
            if val is None:
                return ()
            if isinstance(val, str):
                return (val,) if val else ()
            if not isinstance(val, (list, tuple)):
                raise ValueError(f"Policy field {key!r} must be a list of strings")
            out: list[str] = []
            for item in val:
                if not isinstance(item, str):
                    raise ValueError(f"Policy field {key!r} entries must be strings, got {item!r}")
                if item:
                    out.append(item)
            return tuple(out)

        mode_raw = raw.get("mode", "enforce")
        if not isinstance(mode_raw, str):
            raise ValueError(f"Policy field 'mode' must be a string, got {mode_raw!r}")

        sha = raw.get("policy_sha256") or policy_sha256
        return cls(
            denied_paths=_str_tuple("denied_paths"),
            denied_urls=_str_tuple("denied_urls"),
            identifying_strings=_str_tuple("identifying_strings"),
            write_denied_paths=_str_tuple("write_denied_paths"),
            mode=mode_raw,
            policy_sha256=str(sha) if sha is not None else None,
            record_id=str(raw["record_id"]) if raw.get("record_id") is not None else None,
            log_path=str(raw["log_path"]) if raw.get("log_path") is not None else None,
            cwd=str(raw["cwd"]) if raw.get("cwd") is not None else None,
        )


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    """Result of evaluating a tool call against a PathUrlPolicy."""

    allowed: bool
    decision: str  # "allow" | "deny" | "would_deny"
    mode: str
    tool_name: str
    matched_rule: str | None
    reason: str | None
    session_id: str | None
    agent_id: str | None
    agent_type: str | None
    argument_digest: str
    policy_sha256: str | None = None
    identifying_matches: tuple[str, ...] = ()

    def to_log_record(self) -> dict[str, Any]:
        """Serialize to an append-only JSONL decision log record."""
        rec: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "session_id": self.session_id,
            "agent_id": self.agent_id,
            "agent_type": self.agent_type,
            "tool": self.tool_name,
            "mode": self.mode,
            "decision": self.decision,
            "matched_rule": self.matched_rule,
            "reason": self.reason,
            "argument_digest": self.argument_digest,
            "policy_sha256": self.policy_sha256,
        }
        if self.identifying_matches:
            rec["identifying_matches"] = list(self.identifying_matches)
        return rec

    def to_hook_output(self) -> dict[str, Any] | None:
        """Return Claude Code PreToolUse deny JSON when denied, else None."""
        if self.allowed:
            return None
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": self.reason or "Denied by path/URL policy.",
            }
        }


def load_policy(path: Path | str) -> PathUrlPolicy:
    """Load a PathUrlPolicy from a ``.toml`` or ``.json`` file."""
    policy_path = Path(path)
    raw_bytes = policy_path.read_bytes()
    sha = hashlib.sha256(raw_bytes).hexdigest()
    text = raw_bytes.decode("utf-8")

    if policy_path.suffix.lower() == ".json":
        doc = json.loads(text)
    else:
        try:
            doc = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            # Allow extensionless JSON policy files too.
            doc = json.loads(text)

    if not isinstance(doc, dict):
        raise ValueError(f"{policy_path}: policy must parse to a mapping")
    return PathUrlPolicy.from_dict(doc, policy_sha256=sha)


def canonicalize_path(raw_path: str, *, cwd: str | None = None) -> str:
    """Resolve *raw_path* to a symlink-canonical absolute path.

    Handles ``file://`` URIs, ``~`` expansion, relative paths anchored to *cwd*,
    and non-existent leaf paths under symlinked parent directories.
    """
    if "\x00" in raw_path:
        raise ValueError("Path contains NUL byte")
    candidate = raw_path
    if candidate.startswith("file://"):
        parsed = urlparse(candidate)
        candidate = unquote(parsed.path)
        if not candidate:
            raise ValueError(f"Empty path in file URI: {raw_path!r}")

    expanded = os.path.expanduser(candidate)
    if not os.path.isabs(expanded):
        base = cwd or os.getcwd()
        expanded = os.path.join(base, expanded)
    return os.path.realpath(expanded)


def _is_path_under(candidate_real: str, denied_real: str) -> bool:
    if candidate_real == denied_real:
        return True
    if denied_real == os.sep:
        return candidate_real.startswith(os.sep)
    prefix = denied_real.rstrip(os.sep) + os.sep
    return candidate_real.startswith(prefix)


def normalize_url(raw_url: str) -> str | None:
    """Normalize a URL, ``git@host:owner/repo``, or ``gh`` repo spec to ``host/path``."""
    text = raw_url.strip()
    if not text or "\x00" in text:
        return None

    # SCP-style git remote: git@github.com:owner/repo.git
    scp_match = _SCP_GIT_RE.match(text)
    if scp_match and "://" not in text:
        host = scp_match.group(2).lower()
        path = scp_match.group(3).strip("/")
        if path.endswith(".git"):
            path = path[:-4]
        path = path.rstrip("/").lower()
        return f"{host}/{path}" if path else host

    if "://" in text:
        parsed = urlparse(text)
        if parsed.scheme.lower() == "file":
            return None
        host = (parsed.hostname or "").lower()
        if not host:
            return None
        path = unquote(parsed.path).strip("/")
        if path.endswith(".git"):
            path = path[:-4]
        path = path.rstrip("/").lower()
        return f"{host}/{path}" if path else host

    return None


def _gh_repo_spec_to_url(spec: str, *, hostname: str = "github.com") -> str | None:
    """Convert a ``gh repo clone`` target argument into a normalized URL."""
    cleaned = spec.strip()
    if not cleaned:
        return None
    norm = normalize_url(cleaned)
    if norm is not None:
        return norm
    if cleaned.startswith((".", "/", "~", "-")):
        return None
    parts = [p for p in cleaned.split("/") if p]
    if len(parts) == 2:
        repo = parts[1][:-4] if parts[1].endswith(".git") else parts[1]
        return f"{hostname.lower()}/{parts[0].lower()}/{repo.lower()}"
    if len(parts) == 3:
        repo = parts[2][:-4] if parts[2].endswith(".git") else parts[2]
        return f"{parts[0].lower()}/{parts[1].lower()}/{repo.lower()}"
    return None


def _url_matches(candidate_norm: str, denied_norm: str) -> bool:
    if candidate_norm == denied_norm:
        return True
    return (
        candidate_norm.startswith(denied_norm + "/")
        or candidate_norm == denied_norm + ".git"
        or candidate_norm.startswith(denied_norm + ".git/")
    )


def _safe_session_id(raw: Any) -> str | None:
    session_id = str(raw or "").strip()
    if not session_id or not _SESSION_ID_RE.match(session_id) or ".." in session_id:
        return None
    return session_id


def _optional_str(raw: Any) -> str | None:
    if raw is None:
        return None
    val = str(raw).strip()
    return val if val else None


def _argument_digest(tool_input: Any) -> str:
    try:
        canonical = json.dumps(tool_input, sort_keys=True, separators=(",", ":"), default=str)
    except Exception:
        canonical = repr(tool_input)
    digest = hashlib.sha256(canonical.encode("utf-8", errors="replace")).hexdigest()
    return f"sha256:{digest}"


@dataclass(frozen=True, slots=True)
class _CompiledPolicy:
    policy: PathUrlPolicy
    cwd: str
    denied_roots: tuple[tuple[str, str], ...]  # (canonical_root, original_entry)
    write_denied_roots: tuple[tuple[str, str], ...]
    denied_urls: tuple[tuple[str, str], ...]  # (normalized_url, original_entry)
    identifying_strings: tuple[tuple[str, str], ...]  # (lower, original_entry)


def _compile_policy(policy: PathUrlPolicy, *, cwd: str) -> _CompiledPolicy:
    denied_roots = tuple(
        (canonicalize_path(p, cwd=cwd), p) for p in policy.denied_paths if p
    )
    write_denied_roots = tuple(
        (canonicalize_path(p, cwd=cwd), p) for p in policy.write_denied_paths if p
    )
    denied_urls_list: list[tuple[str, str]] = []
    for raw_url in policy.denied_urls:
        norm = normalize_url(raw_url)
        if norm is not None:
            denied_urls_list.append((norm, raw_url))
    id_strings = tuple(
        (s.lower(), s) for s in policy.identifying_strings if s and s.strip()
    )
    return _CompiledPolicy(
        policy=policy,
        cwd=cwd,
        denied_roots=denied_roots,
        write_denied_roots=write_denied_roots,
        denied_urls=tuple(denied_urls_list),
        identifying_strings=id_strings,
    )


def _match_path(
    raw_path: str,
    compiled: _CompiledPolicy,
    *,
    cwd: str,
    include_write_denied: bool = False,
) -> tuple[str, str] | None:
    """Return (matched_rule, reason) if *raw_path* hits a denied root, else None."""
    try:
        cand_real = canonicalize_path(raw_path, cwd=cwd)
    except ValueError as exc:
        return ("invalid_path", f"Path {raw_path!r} could not be resolved safely: {exc}")

    for denied_real, orig in compiled.denied_roots:
        if _is_path_under(cand_real, denied_real):
            return (
                f"denied_path:{orig}",
                f"Path {raw_path!r} (resolved: {cand_real}) is under denied path {orig!r}.",
            )
    if include_write_denied:
        for denied_real, orig in compiled.write_denied_roots:
            if _is_path_under(cand_real, denied_real):
                return (
                    f"write_denied_path:{orig}",
                    f"Write/edit to {raw_path!r} (resolved: {cand_real}) is under protected path {orig!r}.",
                )
    return None


def _match_url(raw_url: str, compiled: _CompiledPolicy) -> tuple[str, str] | None:
    norm = normalize_url(raw_url)
    if norm is None:
        return None
    for denied_norm, orig in compiled.denied_urls:
        if _url_matches(norm, denied_norm):
            return (
                f"denied_url:{orig}",
                f"URL {raw_url!r} matches denied URL {orig!r}.",
            )
    return None


def _find_identifying_matches(text: str, compiled: _CompiledPolicy) -> list[str]:
    if not text or not compiled.identifying_strings:
        return []
    lowered = text.lower()
    found: list[str] = []
    for needle_lower, orig in compiled.identifying_strings:
        if needle_lower in lowered and orig not in found:
            found.append(orig)
    return found


def _scan_text_references(
    text: str,
    compiled: _CompiledPolicy,
    *,
    cwd: str,
    include_write_denied: bool = False,
) -> tuple[tuple[str, str] | None, list[str]]:
    """Scan free text (Write/Edit content or embedded code) for denied paths, URLs, and id strings."""
    if not text:
        return None, []

    id_matches = _find_identifying_matches(text, compiled)

    for url_match in _EMBEDDED_URL_RE.finditer(text):
        hit = _match_url(url_match.group(0), compiled)
        if hit is not None:
            return hit, id_matches

    for gh_match in _GH_REPO_CLONE_RE.finditer(text):
        gh_url = _gh_repo_spec_to_url(gh_match.group(1))
        if gh_url is not None:
            for denied_norm, orig in compiled.denied_urls:
                if _url_matches(gh_url, denied_norm):
                    return (
                        f"denied_url:{orig}",
                        f"`gh repo clone {gh_match.group(1)}` matches denied URL {orig!r}.",
                    ), id_matches

    for path_match in _EMBEDDED_PATH_RE.finditer(text):
        candidate = path_match.group(0)
        hit = _match_path(
            candidate, compiled, cwd=cwd, include_write_denied=include_write_denied
        )
        if hit is not None:
            return hit, id_matches

    return None, id_matches


def _expand_simple_braces(token: str, *, limit: int = 64) -> list[str]:
    """Expand single-level ``{a,b}`` brace expressions up to *limit* variants."""
    start = token.find("{")
    if start == -1:
        return [token]
    end = token.find("}", start + 1)
    if end == -1 or "," not in token[start + 1 : end]:
        return [token]
    prefix = token[:start]
    suffix = token[end + 1 :]
    options = token[start + 1 : end].split(",")
    if len(options) > limit:
        return [token]
    expanded: list[str] = []
    for opt in options:
        for tail in _expand_simple_braces(suffix, limit=max(1, limit // len(options))):
            expanded.append(prefix + opt + tail)
            if len(expanded) >= limit:
                return expanded
    return expanded


def _split_bash_fail_closed(cmd: str) -> tuple[list[tuple[str, str]], tuple[str, str] | None]:
    """Split *cmd* into ``(segment, separator_after)`` pairs, failing closed on syntax/dynamic forms.

    Returns ``(segments, failure_tuple_or_None)``.
    """
    segments: list[tuple[str, str]] = []
    current: list[str] = []
    i = 0
    n = len(cmd)
    in_single = False
    in_double = False

    while i < n:
        ch = cmd[i]

        if in_single:
            if ch == "'":
                in_single = False
            current.append(ch)
            i += 1
            continue

        if in_double:
            if ch == "\\":
                if i + 1 >= n:
                    return [], ("bash_unclosed_quote", "Bash command ends with a dangling escape inside quotes.")
                current.append(ch)
                current.append(cmd[i + 1])
                i += 2
                continue
            if ch == "`":
                return [], ("bash_dynamic_substitution", "Bash command uses backtick substitution, which cannot be resolved statically.")
            if ch == "$":
                if i + 1 < n and cmd[i + 1] == "(":
                    return [], ("bash_dynamic_substitution", "Bash command uses `$(...)` command substitution, which cannot be resolved statically.")
                if i + 1 < n and _VAR_AFTER_DOLLAR_RE.match(cmd[i + 1]):
                    return [], ("bash_variable_expansion", "Bash command uses variable expansion inside double quotes, which cannot be resolved statically.")
            if ch == '"':
                in_double = False
            current.append(ch)
            i += 1
            continue

        # Outside quotes
        if ch == "\\":
            if i + 1 >= n:
                return [], ("bash_unparseable", "Bash command ends with a trailing backslash.")
            current.append(ch)
            current.append(cmd[i + 1])
            i += 2
            continue

        if ch == "'":
            in_single = True
            current.append(ch)
            i += 1
            continue

        if ch == '"':
            in_double = True
            current.append(ch)
            i += 1
            continue

        if ch == "`":
            return [], ("bash_dynamic_substitution", "Bash command uses backtick substitution, which cannot be resolved statically.")

        if ch == "$":
            if i + 1 < n and cmd[i + 1] == "(":
                return [], ("bash_dynamic_substitution", "Bash command uses `$(...)` command substitution, which cannot be resolved statically.")
            if i + 1 < n and cmd[i + 1] == "'":
                return [], ("bash_dynamic_quoting", "Bash command uses `$'...'` ANSI-C quoting, which cannot be resolved statically.")
            if i + 1 < n and _VAR_AFTER_DOLLAR_RE.match(cmd[i + 1]):
                return [], ("bash_variable_expansion", "Bash command uses variable expansion, which cannot be resolved statically.")

        if ch in ("<", ">") and i + 1 < n and cmd[i + 1] == "(":
            return [], ("bash_dynamic_substitution", "Bash command uses process substitution, which cannot be resolved statically.")

        if i + 1 < n and cmd[i : i + 2] in ("&&", "||"):
            seg = "".join(current).strip()
            if seg:
                segments.append((seg, cmd[i : i + 2]))
            current = []
            i += 2
            continue

        if ch in (";", "\n", "|"):
            seg = "".join(current).strip()
            if seg:
                segments.append((seg, ch))
            current = []
            i += 1
            continue

        if ch == "&":
            prev_str = "".join(current).rstrip()
            if prev_str.endswith(">") or prev_str.endswith("<"):
                current.append(ch)
                i += 1
                continue
            seg = "".join(current).strip()
            if seg:
                segments.append((seg, "&"))
            current = []
            i += 1
            continue

        current.append(ch)
        i += 1

    if in_single or in_double:
        return [], ("bash_unclosed_quote", "Bash command contains an unclosed quote and cannot be parsed safely.")

    seg = "".join(current).strip()
    if seg:
        segments.append((seg, ""))
    return segments, None


def _strip_bash_wrappers(tokens: list[str]) -> tuple[int, list[str]]:
    """Advance past leading env assignments and wrapper commands; return (verb_idx, env_values)."""
    idx = 0
    env_values: list[str] = []
    while idx < len(tokens):
        tok = tokens[idx]
        if _ENV_ASSIGN_RE.match(tok):
            env_values.append(tok.partition("=")[2])
            idx += 1
            continue
        if tok in ("rtk", "just", "time", "nohup", "command", "builtin"):
            idx += 1
            continue
        if tok == "env":
            idx += 1
            while idx < len(tokens):
                sub = tokens[idx]
                if sub in ("-i", "-0", "--null"):
                    idx += 1
                elif sub == "-u" and idx + 1 < len(tokens):
                    idx += 2
                elif sub.startswith("-u"):
                    idx += 1
                elif _ENV_ASSIGN_RE.match(sub):
                    env_values.append(sub.partition("=")[2])
                    idx += 1
                else:
                    break
            continue
        if tok == "sudo":
            idx += 1
            while idx < len(tokens):
                sub = tokens[idx]
                if sub == "--":
                    idx += 1
                    break
                if sub in ("-u", "-g", "-p", "-C", "-h", "-r", "-t", "-T", "-D", "--user", "--group", "--prompt", "--chdir"):
                    idx += 2
                    continue
                if sub.startswith("-"):
                    idx += 1
                    continue
                break
            continue
        if tok == "nice":
            idx += 1
            if idx < len(tokens):
                if tokens[idx] == "-n" and idx + 1 < len(tokens):
                    idx += 2
                elif re.match(r"^-\d+$", tokens[idx]):
                    idx += 1
            continue
        if tok == "timeout":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                if tokens[idx] in ("-s", "-k", "--signal", "--kill-after") and idx + 1 < len(tokens):
                    idx += 2
                else:
                    idx += 1
            if idx < len(tokens) and not tokens[idx].startswith("-"):
                idx += 1
            continue
        break
    return idx, env_values


def _inspect_bash_token(
    token: str,
    compiled: _CompiledPolicy,
    *,
    cwd: str,
    check_write_denied: bool,
) -> tuple[str, str] | None:
    """Check one Bash token (including braces, URLs, paths, and embedded references)."""
    stripped = _REDIR_PREFIX_RE.sub("", token)
    if not stripped:
        return None

    for variant in _expand_simple_braces(stripped):
        # 1. Direct URL match
        url_hit = _match_url(variant, compiled)
        if url_hit is not None:
            return url_hit

        # 2. Direct path match (avoid treating flags like -la as relative paths,
        #    while still checking --opt=/path or RHS of VAR=/path).
        if "=" in variant and variant.startswith("-"):
            rhs = variant.partition("=")[2]
            if rhs:
                rhs_hit = _inspect_bash_token(
                    rhs, compiled, cwd=cwd, check_write_denied=check_write_denied
                )
                if rhs_hit is not None:
                    return rhs_hit
        elif not variant.startswith("-"):
            path_hit = _match_path(
                variant, compiled, cwd=cwd, include_write_denied=check_write_denied
            )
            if path_hit is not None:
                return path_hit

        # 3. Embedded URLs and path-like substrings (e.g. python -c "open('/tmp/upstream/x')")
        embedded_hit, _ = _scan_text_references(
            variant, compiled, cwd=cwd, include_write_denied=check_write_denied
        )
        if embedded_hit is not None:
            return embedded_hit

    return None


def _check_gh_repo_clone(tokens: list[str], compiled: _CompiledPolicy) -> tuple[str, str] | None:
    """Detect ``gh repo clone <spec>`` and match against denied URLs."""
    if len(tokens) < 4:
        return None
    if os.path.basename(tokens[0]) != "gh" or tokens[1] != "repo" or tokens[2] != "clone":
        return None

    hostname = "github.com"
    i = 3
    after_double_dash = False
    while i < len(tokens):
        tok = tokens[i]
        if not after_double_dash and tok == "--":
            after_double_dash = True
            i += 1
            continue
        if not after_double_dash:
            if tok == "--hostname" and i + 1 < len(tokens):
                hostname = tokens[i + 1]
                i += 2
                continue
            if tok.startswith("--hostname="):
                hostname = tok.partition("=")[2]
                i += 1
                continue
            if tok in ("-u", "--upstream-remote-name") and i + 1 < len(tokens):
                i += 2
                continue
            if tok.startswith("-"):
                i += 1
                continue
        gh_norm = _gh_repo_spec_to_url(tok, hostname=hostname)
        if gh_norm is not None:
            for denied_norm, orig in compiled.denied_urls:
                if _url_matches(gh_norm, denied_norm):
                    return (
                        f"denied_url:{orig}",
                        f"`gh repo clone {tok}` matches denied URL {orig!r}.",
                    )
        break
    return None


def _evaluate_bash(
    tool_input: Any,
    compiled: _CompiledPolicy,
    *,
    depth: int = 0,
) -> tuple[tuple[str, str] | None, list[str]]:
    if depth > 4:
        return (
            ("bash_recursion_limit", "Nested shell `-c` evaluation exceeded depth limit."),
            [],
        )
    if not isinstance(tool_input, dict):
        return (
            ("bash_invalid_input", "Bash tool_input is not an object; failing closed."),
            [],
        )
    raw_cmd = tool_input.get("command")
    if raw_cmd is None:
        raw_cmd = tool_input.get("CommandLine")
    if not isinstance(raw_cmd, str):
        return (
            ("bash_invalid_input", "Bash command is missing or not a string; failing closed."),
            [],
        )
    if not raw_cmd.strip():
        return None, []

    id_matches = _find_identifying_matches(raw_cmd, compiled)
    segments, failure = _split_bash_fail_closed(raw_cmd)
    if failure is not None:
        return failure, id_matches

    effective_cwd = compiled.cwd
    for seg, sep in segments:
        try:
            tokens = shlex.split(seg)
        except ValueError as exc:
            return (
                ("bash_unparseable", f"Bash segment could not be tokenized ({exc}); failing closed."),
                id_matches,
            )
        if not tokens:
            continue

        verb_idx, env_values = _strip_bash_wrappers(tokens)
        for val in env_values:
            hit = _inspect_bash_token(val, compiled, cwd=effective_cwd, check_write_denied=False)
            if hit is not None:
                return hit, id_matches

        if verb_idx >= len(tokens):
            continue

        cmd_tokens = tokens[verb_idx:]
        verb = os.path.basename(cmd_tokens[0])

        if verb == "eval":
            return (
                ("bash_eval", "Bash `eval` cannot be resolved statically; failing closed."),
                id_matches,
            )

        # gh repo clone <owner/repo>
        gh_hit = _check_gh_repo_clone(cmd_tokens, compiled)
        if gh_hit is not None:
            return gh_hit, id_matches

        # Nested shell invocation: sh -c '...' / bash -lc '...'
        if verb in _SHELL_BINARIES:
            j = 1
            while j < len(cmd_tokens):
                arg = cmd_tokens[j]
                if arg == "--":
                    break
                if arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:]:
                    if j + 1 < len(cmd_tokens):
                        sub_hit, sub_ids = _evaluate_bash(
                            {"command": cmd_tokens[j + 1]},
                            _compile_policy_with_cwd(compiled, effective_cwd),
                            depth=depth + 1,
                        )
                        for m in sub_ids:
                            if m not in id_matches:
                                id_matches.append(m)
                        if sub_hit is not None:
                            return sub_hit, id_matches
                    else:
                        return (
                            ("bash_unparseable", f"Shell `{verb} -c` is missing its script argument."),
                            id_matches,
                        )
                j += 1

        has_output_redir = any(
            t == ">" or t == ">>" or t == "<>" or re.match(r"^[0-9]*>+", t)
            for t in tokens
        )
        can_mutate = has_output_redir or (verb in _MUTATING_VERBS)

        for tok in cmd_tokens:
            hit = _inspect_bash_token(
                tok, compiled, cwd=effective_cwd, check_write_denied=can_mutate
            )
            if hit is not None:
                return hit, id_matches

        # Track sequential `cd <dir>` across && / ; / \n (not | pipelines).
        if verb == "cd" and len(cmd_tokens) >= 2 and sep != "|":
            target = cmd_tokens[1]
            if not target.startswith("-"):
                try:
                    effective_cwd = canonicalize_path(target, cwd=effective_cwd)
                except ValueError as exc:
                    return (
                        ("invalid_path", f"`cd {target}` could not be resolved: {exc}"),
                        id_matches,
                    )

    return None, id_matches


def _compile_policy_with_cwd(compiled: _CompiledPolicy, cwd: str) -> _CompiledPolicy:
    if cwd == compiled.cwd:
        return compiled
    return _CompiledPolicy(
        policy=compiled.policy,
        cwd=cwd,
        denied_roots=compiled.denied_roots,
        write_denied_roots=compiled.write_denied_roots,
        denied_urls=compiled.denied_urls,
        identifying_strings=compiled.identifying_strings,
    )


def _extract_string_values(obj: Any) -> list[str]:
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, list):
        for item in obj:
            out.extend(_extract_string_values(item))
    elif isinstance(obj, dict):
        for val in obj.values():
            out.extend(_extract_string_values(val))
    return out


def _evaluate_glob_pattern(
    pattern: str,
    compiled: _CompiledPolicy,
    *,
    base_dir: str,
) -> tuple[str, str] | None:
    # Check static prefix before any glob wildcard (*, ?, [)
    wildcard_idx = len(pattern)
    for ch in ("*", "?", "["):
        pos = pattern.find(ch)
        if pos != -1 and pos < wildcard_idx:
            wildcard_idx = pos
    static_prefix = pattern[:wildcard_idx]
    if static_prefix:
        # Strip incomplete trailing component if wildcard occurred mid-filename
        if wildcard_idx < len(pattern) and not static_prefix.endswith(os.sep):
            parent = os.path.dirname(static_prefix)
        else:
            parent = static_prefix
        if parent:
            hit = _match_path(parent, compiled, cwd=base_dir)
            if hit is not None:
                return hit

    # Also catch globs anchored near a denied root like /tmp/up* or /tmp/upstream*
    if wildcard_idx < len(pattern):
        abs_pat = (
            os.path.expanduser(pattern)
            if os.path.isabs(os.path.expanduser(pattern))
            else os.path.join(base_dir, pattern)
        )
        # Canonicalize the static directory part before checking fnmatch against denied roots
        pat_dir = os.path.dirname(abs_pat[:wildcard_idx] or abs_pat)
        pat_tail = abs_pat[len(pat_dir) :].lstrip(os.sep) if pat_dir else abs_pat
        try:
            canon_pat_dir = canonicalize_path(pat_dir, cwd=base_dir) if pat_dir else base_dir
        except ValueError as exc:
            return ("invalid_path", f"Glob pattern {pattern!r} could not be resolved: {exc}")
        canon_pat = os.path.join(canon_pat_dir, pat_tail) if pat_tail else canon_pat_dir
        for denied_real, orig in compiled.denied_roots:
            if fnmatch.fnmatch(denied_real, canon_pat) or fnmatch.fnmatch(
                denied_real + "/", canon_pat
            ):
                return (
                    f"denied_path:{orig}",
                    f"Glob pattern {pattern!r} matches denied path {orig!r}.",
                )
    return None


def _is_path_key(key_lower: str) -> bool:
    return key_lower in _PATH_ARG_KEYS or key_lower.endswith(_PATH_ARG_SUFFIXES)


def _is_url_key(key_lower: str) -> bool:
    return key_lower in _URL_ARG_KEYS or key_lower.endswith(_URL_ARG_SUFFIXES)


def _is_query_key(key_lower: str) -> bool:
    return key_lower in _QUERY_ARG_KEYS


def _is_network_mcp_tool(tool_name: str, tool_input: dict[str, Any]) -> bool:
    lower_name = tool_name.lower()
    if any(hint in lower_name for hint in _NETWORK_TOOL_HINTS):
        return True
    for key in tool_input:
        if isinstance(key, str) and _is_url_key(key.lower()):
            return True
    return False


def _evaluate_mcp_or_generic(
    tool_name: str,
    tool_input: Any,
    compiled: _CompiledPolicy,
) -> tuple[tuple[str, str] | None, list[str]]:
    if not isinstance(tool_input, dict):
        if tool_name.startswith("mcp__"):
            return (
                ("invalid_tool_input", f"{tool_name} tool_input is not an object; failing closed."),
                [],
            )
        return None, []

    is_network = _is_network_mcp_tool(tool_name, tool_input)
    id_matches: list[str] = []

    def _walk(node: Any, key_hint: str | None = None) -> tuple[str, str] | None:
        if isinstance(node, dict):
            for k, v in node.items():
                k_str = str(k).lower()
                res = _walk(v, k_str)
                if res is not None:
                    return res
            return None
        if isinstance(node, list):
            for item in node:
                res = _walk(item, key_hint)
                if res is not None:
                    return res
            return None
        if not isinstance(node, str) or not node:
            return None

        if key_hint and _is_path_key(key_hint):
            hit = _match_path(node, compiled, cwd=compiled.cwd)
            if hit is not None:
                return hit

        if key_hint and _is_url_key(key_hint):
            if node.startswith("file://"):
                hit = _match_path(node, compiled, cwd=compiled.cwd)
                if hit is not None:
                    return hit
            url_hit = _match_url(node, compiled)
            if url_hit is not None:
                return url_hit
            for m in _find_identifying_matches(node, compiled):
                if m not in id_matches:
                    id_matches.append(m)
            if id_matches:
                return (
                    f"identifying_string:{id_matches[0]}",
                    f"Network URL argument {key_hint!r} contains identifying string {id_matches[0]!r}.",
                )

        if key_hint and _is_query_key(key_hint):
            for m in _find_identifying_matches(node, compiled):
                if m not in id_matches:
                    id_matches.append(m)
            if is_network and id_matches:
                return (
                    f"identifying_string:{id_matches[0]}",
                    f"Network search query {key_hint!r} contains identifying string {id_matches[0]!r}.",
                )

        # Fallback scan on arbitrary string values for embedded denied URLs or paths
        scan_hit, scan_ids = _scan_text_references(node, compiled, cwd=compiled.cwd)
        for m in scan_ids:
            if m not in id_matches:
                id_matches.append(m)
        if scan_hit is not None:
            return scan_hit
        return None

    return _walk(tool_input), id_matches


def _evaluate_tool(
    tool_name: str,
    tool_input: Any,
    compiled: _CompiledPolicy,
) -> tuple[tuple[str, str] | None, list[str]]:
    if tool_name == "Bash":
        return _evaluate_bash(tool_input, compiled)

    if tool_name in _FILE_READ_TOOLS:
        if not isinstance(tool_input, dict):
            return (("invalid_tool_input", f"{tool_name} tool_input is not an object; failing closed."), [])
        for key in ("file_path", "notebook_path", "path"):
            val = tool_input.get(key)
            if isinstance(val, str) and val:
                hit = _match_path(val, compiled, cwd=compiled.cwd)
                if hit is not None:
                    return hit, []
        return None, []

    if tool_name in _FILE_WRITE_TOOLS:
        if not isinstance(tool_input, dict):
            return (("invalid_tool_input", f"{tool_name} tool_input is not an object; failing closed."), [])
        for key in ("file_path", "notebook_path", "path"):
            val = tool_input.get(key)
            if isinstance(val, str) and val:
                hit = _match_path(val, compiled, cwd=compiled.cwd, include_write_denied=True)
                if hit is not None:
                    return hit, []
        id_matches: list[str] = []
        for content_key in ("content", "old_string", "new_string", "new_source", "edits", "text", "source"):
            if content_key not in tool_input:
                continue
            for text in _extract_string_values(tool_input[content_key]):
                hit, found_ids = _scan_text_references(
                    text, compiled, cwd=compiled.cwd, include_write_denied=True
                )
                for m in found_ids:
                    if m not in id_matches:
                        id_matches.append(m)
                if hit is not None:
                    return hit, id_matches
        return None, id_matches

    if tool_name in _SEARCH_TOOLS:
        if not isinstance(tool_input, dict):
            return (("invalid_tool_input", f"{tool_name} tool_input is not an object; failing closed."), [])
        base_dir = compiled.cwd
        checked_path = False
        for key in ("path", "directory", "root", "workspace"):
            val = tool_input.get(key)
            if isinstance(val, str) and val:
                checked_path = True
                hit = _match_path(val, compiled, cwd=compiled.cwd)
                if hit is not None:
                    return hit, []
                try:
                    base_dir = canonicalize_path(val, cwd=compiled.cwd)
                except ValueError as exc:
                    return (("invalid_path", f"{tool_name} path could not be resolved: {exc}"), [])
        for val in _extract_string_values(tool_input.get("paths")):
            if val:
                checked_path = True
                hit = _match_path(val, compiled, cwd=compiled.cwd)
                if hit is not None:
                    return hit, []

        if not checked_path:
            hit = _match_path(compiled.cwd, compiled, cwd=compiled.cwd)
            if hit is not None:
                return hit, []

        glob_val = tool_input.get("glob") if tool_name == "Grep" else tool_input.get("pattern")
        if isinstance(glob_val, str) and glob_val:
            hit = _evaluate_glob_pattern(glob_val, compiled, base_dir=base_dir)
            if hit is not None:
                return hit, []

        id_matches = []
        if tool_name == "Grep":
            pat = tool_input.get("pattern")
            if isinstance(pat, str) and pat:
                id_matches = _find_identifying_matches(pat, compiled)
        return None, id_matches

    if tool_name in _WEB_TOOLS:
        if not isinstance(tool_input, dict):
            return (("invalid_tool_input", f"{tool_name} tool_input is not an object; failing closed."), [])
        id_matches = []
        for key in ("url", "uri"):
            val = tool_input.get(key)
            if isinstance(val, str) and val:
                if val.startswith("file://"):
                    hit = _match_path(val, compiled, cwd=compiled.cwd)
                    if hit is not None:
                        return hit, id_matches
                url_hit = _match_url(val, compiled)
                if url_hit is not None:
                    return url_hit, id_matches
                found_ids = _find_identifying_matches(val, compiled)
                if found_ids:
                    return (
                        f"identifying_string:{found_ids[0]}",
                        f"{tool_name} URL contains identifying string {found_ids[0]!r}.",
                    ), found_ids

        for key in ("query", "q", "search_query", "prompt"):
            val = tool_input.get(key)
            if isinstance(val, str) and val:
                scan_hit, found_ids = _scan_text_references(val, compiled, cwd=compiled.cwd)
                for m in found_ids:
                    if m not in id_matches:
                        id_matches.append(m)
                if scan_hit is not None:
                    return scan_hit, id_matches
                if found_ids:
                    return (
                        f"identifying_string:{found_ids[0]}",
                        f"{tool_name} query contains identifying string {found_ids[0]!r}.",
                    ), found_ids

        for dom in _extract_string_values(tool_input.get("allowed_domains")):
            url_hit = _match_url(f"https://{dom}", compiled)
            if url_hit is not None:
                return url_hit, id_matches
            found_ids = _find_identifying_matches(dom, compiled)
            if found_ids:
                return (
                    f"identifying_string:{found_ids[0]}",
                    f"{tool_name} allowed_domains contains identifying string {found_ids[0]!r}.",
                ), found_ids
        return None, id_matches

    return _evaluate_mcp_or_generic(tool_name, tool_input, compiled)


def evaluate_policy(
    payload: dict[str, Any] | str,
    policy: PathUrlPolicy,
    *,
    cwd: str | None = None,
) -> PolicyDecision:
    """Evaluate a PreToolUse hook *payload* against *policy* without performing I/O."""
    if isinstance(payload, str):
        payload = json.loads(payload)
    if not isinstance(payload, dict):
        raise ValueError("Hook payload must be a JSON object")

    tool_name = str(payload.get("tool_name") or payload.get("tool") or "")
    tool_input = payload.get("tool_input")
    if tool_input is None and isinstance(payload.get("toolCall"), dict):
        tool_input = payload["toolCall"].get("args")

    session_id = _safe_session_id(payload.get("session_id"))
    agent_id = _optional_str(payload.get("agent_id"))
    agent_type = _optional_str(payload.get("agent_type"))
    arg_digest = _argument_digest(tool_input)

    if policy.mode == "off":
        return PolicyDecision(
            allowed=True,
            decision="allow",
            mode=policy.mode,
            tool_name=tool_name,
            matched_rule=None,
            reason=None,
            session_id=session_id,
            agent_id=agent_id,
            agent_type=agent_type,
            argument_digest=arg_digest,
            policy_sha256=policy.policy_sha256,
        )

    effective_cwd = (
        _optional_str(cwd)
        or _optional_str(payload.get("cwd"))
        or policy.cwd
        or os.getcwd()
    )
    compiled = _compile_policy(policy, cwd=effective_cwd)
    violation, id_matches = _evaluate_tool(tool_name, tool_input, compiled)

    if violation is None:
        matched_rule = f"identifying_string:{id_matches[0]}" if id_matches else None
        return PolicyDecision(
            allowed=True,
            decision="allow",
            mode=policy.mode,
            tool_name=tool_name,
            matched_rule=matched_rule,
            reason=None,
            session_id=session_id,
            agent_id=agent_id,
            agent_type=agent_type,
            argument_digest=arg_digest,
            policy_sha256=policy.policy_sha256,
            identifying_matches=tuple(id_matches),
        )

    matched_rule, reason = violation
    if policy.mode == "enforce":
        return PolicyDecision(
            allowed=False,
            decision="deny",
            mode=policy.mode,
            tool_name=tool_name,
            matched_rule=matched_rule,
            reason=reason,
            session_id=session_id,
            agent_id=agent_id,
            agent_type=agent_type,
            argument_digest=arg_digest,
            policy_sha256=policy.policy_sha256,
            identifying_matches=tuple(id_matches),
        )

    # shadow / advisory: do not deny, record as would_deny
    return PolicyDecision(
        allowed=True,
        decision="would_deny",
        mode=policy.mode,
        tool_name=tool_name,
        matched_rule=matched_rule,
        reason=reason,
        session_id=session_id,
        agent_id=agent_id,
        agent_type=agent_type,
        argument_digest=arg_digest,
        policy_sha256=policy.policy_sha256,
        identifying_matches=tuple(id_matches),
    )


def _resolve_log_path(
    policy: PathUrlPolicy,
    *,
    log_path: Path | str | None,
    session_id: str | None,
) -> Path | None:
    if log_path is not None:
        return Path(log_path)
    env_log = os.environ.get("CISTERNAL_POLICY_LOG", "").strip()
    if env_log:
        return Path(env_log)
    if policy.log_path:
        return Path(policy.log_path)
    if session_id:
        s_dir, _ = resolve_sessions_dir(is_hook=True)
        if s_dir is not None:
            return s_dir / session_id / "policy_decisions.jsonl"
    return None


def handle_policy_hook(
    payload: dict[str, Any] | str,
    policy: PathUrlPolicy | Path | str,
    *,
    log_path: Path | str | None = None,
    cwd: str | None = None,
    mode_override: str | None = None,
) -> dict[str, Any] | None:
    """Evaluate *payload* against *policy*, append to the decision JSONL log, and return deny JSON if denied."""
    resolved_policy = load_policy(policy) if isinstance(policy, (Path, str)) else policy
    if mode_override is not None:
        resolved_policy = replace(resolved_policy, mode=mode_override)

    decision = evaluate_policy(payload, resolved_policy, cwd=cwd)
    target_log = _resolve_log_path(
        resolved_policy,
        log_path=log_path,
        session_id=decision.session_id,
    )
    if target_log is not None and resolved_policy.mode != "off":
        ok = atomic_append_jsonl(
            target_log,
            decision.to_log_record(),
            max_file_size=POLICY_LOG_MAX_FILE_BYTES,
        )
        if not ok:
            _log.warning("Failed appending policy decision log to %s", target_log)

    return decision.to_hook_output()
