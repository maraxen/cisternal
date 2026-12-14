"""Generic path-and-URL PreToolUse policy handler (Parity Evidence Standard §5.3, WP23).

Evaluates tool calls against a deny policy (paths, write-denied paths, repo/mirror
URLs, and identifying strings) across the full §5.3 tool surface:
``Read``, ``Edit``, ``MultiEdit``, ``Write``, ``NotebookRead``, ``NotebookEdit``,
``Grep``, ``Glob``, ``WebFetch``, ``WebSearch``, ``Bash``, and MCP tools carrying
path, workspace, URL, URI, or query arguments.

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
from urllib.parse import unquote, unquote_plus, urlparse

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
_FILE_WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})
_SEARCH_TOOLS = frozenset({"Grep", "Glob"})
_WEB_TOOLS = frozenset({"WebFetch", "WebSearch"})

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
    "github",
    "firecrawl",
    "jina",
    "playwright",
    "puppeteer",
    "scrape",
    "crawl",
    "pypi",
    "npm",
)

_SHELL_BINARIES = frozenset({"sh", "bash", "dash", "zsh", "ksh", "fish"})
_MUTATING_VERBS = frozenset({
    "rm",
    "rmdir",
    "unlink",
    "shred",
    "wipe",
    "srm",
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
    r"/[^\s\"'`<>()\[\]{},;:]*",
    re.IGNORECASE,
)
_GH_REPO_CLONE_RE = re.compile(
    r"\bgh\s+repo\s+clone\s+(?:-[A-Za-z0-9]+\s+|--[A-Za-z0-9-]+(?:=\S+|\s+\S+)?\s+)*"
    r"(?:[\"']([^\"'\s;|&<>()]+)[\"']|([^\s\"';|&<>()]+))"
)
_REDIR_PREFIX_RE = re.compile(r"^[0-9]*[<>]+")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*")
_VAR_AFTER_DOLLAR_RE = re.compile(r"^[A-Za-z_{(@*#?!0-9-]")
_SCP_GIT_RE = re.compile(r"^([A-Za-z0-9._-]+)@([A-Za-z0-9.-]+):(.+)$")
_BRACE_SEQ_RE = re.compile(r"^[A-Za-z0-9_+-]+\.\.[A-Za-z0-9_+-]+(?:\.\.-?\d+)?$")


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
            raise ValueError(
                f"Invalid policy mode {self.mode!r}; expected one of {sorted(VALID_MODES)}"
            )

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
            doc = json.loads(text)

    if not isinstance(doc, dict):
        raise ValueError(f"{policy_path}: policy must parse to a mapping")
    return PathUrlPolicy.from_dict(doc, policy_sha256=sha)


def canonicalize_path(raw_path: str, *, cwd: str | None = None) -> str:
    """Resolve *raw_path* to a symlink-canonical absolute path.

    Handles case-insensitive ``file://`` URIs, ``~`` expansion, relative paths
    anchored to *cwd*, and non-existent leaf paths under symlinked parent directories.
    """
    if "\x00" in raw_path:
        raise ValueError("Path contains NUL byte")
    candidate = raw_path
    if candidate[:7].lower() == "file://":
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


def _has_glob_meta(text: str) -> bool:
    return any(ch in text for ch in ("*", "?", "["))


def normalize_url(raw_url: str) -> str | None:
    """Normalize a URL, ``git@host:owner/repo``, or ``gh`` repo spec to ``host/path``."""
    text = raw_url.strip()
    if not text or "\x00" in text:
        return None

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


def _glob_segments_overlap(pat_segs: list[str], den_segs: list[str]) -> bool:
    """Return True if glob segments *pat_segs* can match *den_segs* or anything inside it."""
    norm_pat = [s for s in pat_segs if s != "."]
    m, n = len(norm_pat), len(den_segs)
    memo: dict[tuple[int, int, bool], bool] = {}

    def _rec(i: int, j: int, used_wild: bool) -> bool:
        key = (i, j, used_wild)
        if key in memo:
            return memo[key]
        if j == n:
            memo[key] = True
            return True
        if i == m:
            memo[key] = used_wild
            return used_wild
        p = norm_pat[i]
        if p == "**":
            res = _rec(i + 1, j, True) or _rec(i, j + 1, True)
        elif fnmatch.fnmatchcase(den_segs[j], p):
            res = _rec(i + 1, j + 1, used_wild or _has_glob_meta(p))
        else:
            res = False
        memo[key] = res
        return res

    return _rec(0, 0, False)


def _expand_brace_token(token: str, *, limit: int = 64) -> tuple[list[str], bool]:
    """Expand bash brace expressions safely; return ``(variants, failed_closed)``."""
    pos = 0
    n = len(token)
    has_path_or_glob = "/" in token or _has_glob_meta(token)
    while pos < n:
        start = token.find("{", pos)
        if start == -1:
            return [token], False

        depth = 1
        i = start + 1
        has_nested = False
        while i < n and depth > 0:
            if token[i] == "{":
                has_nested = True
                depth += 1
            elif token[i] == "}":
                depth -= 1
            i += 1

        if depth != 0:
            return [token], False

        end = i - 1
        inner = token[start + 1 : end]
        is_code_or_prose = (
            ":" in inner
            or "'" in inner
            or '"' in inner
            or ";" in inner
            or not has_path_or_glob
        )
        if any(ch.isspace() for ch in inner) and is_code_or_prose:
            pos = end + 1
            continue

        if has_nested:
            return [], True

        if _BRACE_SEQ_RE.match(inner):
            return [], True

        if "," not in inner:
            pos = end + 1
            continue

        options = inner.split(",")
        if len(options) > limit:
            return [], True

        prefix = token[:start]
        suffix = token[end + 1 :]
        tail_variants, tail_failed = _expand_brace_token(suffix, limit=limit)
        if tail_failed:
            return [], True

        results: list[str] = []
        for opt in options:
            for tail in tail_variants:
                results.append(prefix + opt + tail)
                if len(results) > limit:
                    return [], True
        return results, False

    return [token], False


def _match_glob_or_path(
    raw_pattern: str,
    compiled: _CompiledPolicy,
    *,
    cwd: str,
    include_write_denied: bool = False,
) -> tuple[str, str] | None:
    """Evaluate a path or glob/brace pattern against denied (and optionally write-denied) roots."""
    variants, brace_failed = _expand_brace_token(raw_pattern)
    if brace_failed:
        return (
            "unexpandable_brace",
            f"Brace expression in {raw_pattern!r} cannot be expanded safely; failing closed.",
        )

    roots: list[tuple[str, str, str]] = [
        (d_real, orig, "denied_path") for d_real, orig in compiled.denied_roots
    ]
    if include_write_denied:
        roots.extend(
            (d_real, orig, "write_denied_path")
            for d_real, orig in compiled.write_denied_roots
        )

    for variant in variants:
        if not variant:
            continue
        if not _has_glob_meta(variant):
            hit = _match_path(
                variant, compiled, cwd=cwd, include_write_denied=include_write_denied
            )
            if hit is not None:
                return hit
            continue

        candidate = variant
        if candidate[:7].lower() == "file://":
            parsed = urlparse(candidate)
            candidate = unquote(parsed.path)
            if not candidate:
                return ("invalid_path", f"Empty path in file URI: {variant!r}")

        if candidate == "~" or candidate.startswith("~/"):
            candidate = os.path.expanduser("~") + candidate[1:]
        if not os.path.isabs(candidate):
            candidate = os.path.join(cwd, candidate)

        w_idx = len(candidate)
        for ch in ("*", "?", "["):
            idx = candidate.find(ch)
            if idx != -1 and idx < w_idx:
                w_idx = idx

        static_part = candidate[:w_idx]
        wild_part = candidate[w_idx:]
        wild_segs = [s for s in wild_part.split(os.sep) if s]
        if ".." in wild_segs:
            return (
                "glob_parent_after_wildcard",
                f"Pattern {variant!r} uses `..` after a wildcard, which cannot be resolved statically; failing closed.",
            )
        try:
            if static_part.endswith(os.sep):
                canon_dir = canonicalize_path(static_part, cwd=cwd)
                canon_pattern = os.path.join(canon_dir, wild_part)
            else:
                dir_part, _, file_prefix = static_part.rpartition(os.sep)
                canon_dir = canonicalize_path(dir_part or os.sep, cwd=cwd)
                canon_pattern = os.path.join(canon_dir, file_prefix + wild_part)
        except ValueError as exc:
            return ("invalid_path", f"Pattern {variant!r} could not be resolved: {exc}")

        pat_segs = [s for s in canon_pattern.split(os.sep) if s]
        for denied_real, orig, rule_kind in roots:
            den_segs = [s for s in denied_real.split(os.sep) if s]
            if _glob_segments_overlap(pat_segs, den_segs):
                return (
                    f"{rule_kind}:{orig}",
                    f"Pattern {variant!r} (resolved prefix: {canon_pattern}) overlaps protected path {orig!r}.",
                )
    return None


def _match_url(raw_url: str, compiled: _CompiledPolicy) -> tuple[str, str] | None:
    candidates: list[str] = [raw_url]
    decoded = unquote(raw_url)
    if decoded != raw_url:
        candidates.append(decoded)

    for text in (raw_url, decoded):
        for match in _EMBEDDED_URL_RE.finditer(text):
            sub = match.group(0)
            if sub not in candidates:
                candidates.append(sub)
        # Also detect URLs nested after a proxy path slash, e.g.
        # https://r.jina.ai/https://github.com/org/repo
        if "://" in text:
            tail_idx = text.find("://") + 3
            for sub_match in _EMBEDDED_URL_RE.finditer(text, pos=tail_idx):
                sub = sub_match.group(0)
                if sub not in candidates:
                    candidates.append(sub)

    for cand in candidates:
        norm = normalize_url(cand)
        if norm is None:
            continue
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
    forms = [text.lower()]
    decoded = unquote_plus(text).lower()
    if decoded != forms[0]:
        forms.append(decoded)
    decoded_raw = unquote(text).lower()
    if decoded_raw not in forms:
        forms.append(decoded_raw)

    found: list[str] = []
    for needle_lower, orig in compiled.identifying_strings:
        if any(needle_lower in form for form in forms) and orig not in found:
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
        target = gh_match.group(1) or gh_match.group(2) or ""
        gh_url = _gh_repo_spec_to_url(target)
        if gh_url is not None:
            for denied_norm, orig in compiled.denied_urls:
                if _url_matches(gh_url, denied_norm):
                    return (
                        f"denied_url:{orig}",
                        f"`gh repo clone {target}` matches denied URL {orig!r}.",
                    ), id_matches

    for path_match in _EMBEDDED_PATH_RE.finditer(text):
        candidate = path_match.group(0)
        hit = _match_glob_or_path(
            candidate, compiled, cwd=cwd, include_write_denied=include_write_denied
        )
        if hit is not None:
            return hit, id_matches

    return None, id_matches


def _split_bash_fail_closed(
    cmd: str,
) -> tuple[list[tuple[str, str, bool]], tuple[str, str] | None]:
    """Split *cmd* into ``(segment, separator_after, has_output_redir)`` pairs.

    Fails closed on unclosed quotes, dangling escapes, unquoted/double-quoted
    variables, substitutions, ``$'...'``, ``$"..."``, and process substitutions.
    Tracks ``#`` comments, subshell ``(...)`` markers, and unquoted ``<``/``>`` spacing.
    """
    segments: list[tuple[str, str, bool]] = []
    current: list[str] = []
    has_out_redir = False
    i = 0
    n = len(cmd)
    in_single = False
    in_double = False

    def _flush(sep: str) -> None:
        nonlocal current, has_out_redir
        seg = "".join(current).strip()
        if seg:
            segments.append((seg, sep, has_out_redir))
        current = []
        has_out_redir = False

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
                    return [], (
                        "bash_unclosed_quote",
                        "Bash command ends with a dangling escape inside quotes.",
                    )
                current.append(ch)
                current.append(cmd[i + 1])
                i += 2
                continue
            if ch == "`":
                return [], (
                    "bash_dynamic_substitution",
                    "Bash command uses backtick substitution, which cannot be resolved statically.",
                )
            if ch == "$":
                if i + 1 < n and cmd[i + 1] == "(":
                    return [], (
                        "bash_dynamic_substitution",
                        "Bash command uses `$(...)` command substitution, which cannot be resolved statically.",
                    )
                if i + 1 < n and _VAR_AFTER_DOLLAR_RE.match(cmd[i + 1]):
                    return [], (
                        "bash_variable_expansion",
                        "Bash command uses variable expansion inside double quotes, which cannot be resolved statically.",
                    )
            if ch == '"':
                in_double = False
            current.append(ch)
            i += 1
            continue

        # Outside quotes: shell comments starting at word boundary
        if ch == "#" and (
            i == 0 or cmd[i - 1] in (" ", "\t", "\n", ";", "&", "|", "(", "{")
        ):
            while i < n and cmd[i] != "\n":
                i += 1
            continue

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
            return [], (
                "bash_dynamic_substitution",
                "Bash command uses backtick substitution, which cannot be resolved statically.",
            )

        if ch == "$":
            if i + 1 < n and cmd[i + 1] == "(":
                return [], (
                    "bash_dynamic_substitution",
                    "Bash command uses `$(...)` command substitution, which cannot be resolved statically.",
                )
            if i + 1 < n and cmd[i + 1] == "'":
                return [], (
                    "bash_dynamic_quoting",
                    "Bash command uses `$'...'` ANSI-C quoting, which cannot be resolved statically.",
                )
            if i + 1 < n and cmd[i + 1] == '"':
                return [], (
                    "bash_dynamic_quoting",
                    'Bash command uses `$"..."` localized quoting, which cannot be resolved statically.',
                )
            if i + 1 < n and _VAR_AFTER_DOLLAR_RE.match(cmd[i + 1]):
                return [], (
                    "bash_variable_expansion",
                    "Bash command uses variable expansion, which cannot be resolved statically.",
                )

        if ch in ("<", ">") and i + 1 < n and cmd[i + 1] == "(":
            return [], (
                "bash_dynamic_substitution",
                "Bash command uses process substitution, which cannot be resolved statically.",
            )

        # Subshell grouping '(' and ')' (keep empty '()' together if function def)
        if ch == "(":
            if i + 1 < n and cmd[i + 1] == ")":
                current.append("()")
                i += 2
                continue
            _flush("(")
            segments.append(("__SUBSHELL_OPEN__", "(", False))
            i += 1
            continue

        if ch == ")":
            _flush(")")
            segments.append(("__SUBSHELL_CLOSE__", ")", False))
            i += 1
            continue

        # 2-char control operators: &&, ||
        if i + 1 < n and cmd[i : i + 2] in ("&&", "||"):
            _flush(cmd[i : i + 2])
            i += 2
            continue

        # 1-char control operators: ;, |, \n
        if ch in (";", "\n", "|"):
            _flush(ch)
            i += 1
            continue

        if ch == "&":
            prev_str = "".join(current).rstrip()
            if prev_str.endswith(">") or prev_str.endswith("<"):
                current.append(ch)
                i += 1
                continue
            _flush("&")
            i += 1
            continue

        # Redirection operators (separate from adjacent tokens so `cat<path` and `echo x>path` tokenize cleanly)
        if ch in ("<", ">"):
            if i + 1 < n and cmd[i : i + 2] in (">>", "<<", "<>"):
                op = cmd[i : i + 2]
                if ">" in op:
                    has_out_redir = True
                current.extend((" ", op, " "))
                i += 2
                continue
            if i + 1 < n and cmd[i + 1] == "&":
                # fd duplication like 2>&1 or >&2
                current.append(cmd[i : i + 2])
                i += 2
                continue
            if ch == ">":
                has_out_redir = True
            current.extend((" ", ch, " "))
            i += 1
            continue

        current.append(ch)
        i += 1

    if in_single or in_double:
        return [], (
            "bash_unclosed_quote",
            "Bash command contains an unclosed quote and cannot be parsed safely.",
        )

    _flush("")
    return segments, None


_SHELL_CONTROL_KEYWORDS = frozenset({
    "if",
    "then",
    "elif",
    "else",
    "fi",
    "while",
    "until",
    "do",
    "done",
    "!",
})


def _strip_bash_wrappers(
    tokens: list[str],
    *,
    cwd: str,
) -> tuple[int, list[str], str, tuple[str, str] | None]:
    """Advance past leading env assignments and wrappers; return (verb_idx, env_values, cwd, err)."""
    idx = 0
    env_values: list[str] = []
    cur_cwd = cwd
    while idx < len(tokens):
        tok = tokens[idx]
        if _ENV_ASSIGN_RE.match(tok):
            env_values.append(tok.partition("=")[2])
            idx += 1
            continue
        if tok in _SHELL_CONTROL_KEYWORDS:
            idx += 1
            continue
        if tok in ("rtk", "just", "nohup", "builtin"):
            idx += 1
            continue
        if tok == "command":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                flag = tokens[idx]
                if flag == "--":
                    idx += 1
                    break
                if flag in ("-p", "-v", "-V"):
                    idx += 1
                    continue
                return idx, env_values, cur_cwd, (
                    "bash_unparseable_wrapper",
                    f"Unsupported `command` flag {flag!r}; failing closed.",
                )
            continue
        if tok == "time":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                flag = tokens[idx]
                if flag == "--":
                    idx += 1
                    break
                if flag in ("-p", "-v", "-q", "--portability", "--verbose", "--quiet"):
                    idx += 1
                    continue
                if flag in ("-f", "--format", "-o", "--output") and idx + 1 < len(tokens):
                    idx += 2
                    continue
                if flag.startswith(("--format=", "--output=", "-f", "-o")):
                    idx += 1
                    continue
                return idx, env_values, cur_cwd, (
                    "bash_unparseable_wrapper",
                    f"Unsupported `time` flag {flag!r}; failing closed.",
                )
            continue
        if tok == "exec":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                flag = tokens[idx]
                if flag == "--":
                    idx += 1
                    break
                if flag == "-a" and idx + 1 < len(tokens):
                    idx += 2
                    continue
                if flag in ("-c", "-l"):
                    idx += 1
                    continue
                return idx, env_values, cur_cwd, (
                    "bash_unparseable_wrapper",
                    f"Unsupported `exec` flag {flag!r}; failing closed.",
                )
            continue
        if tok == "env":
            idx += 1
            while idx < len(tokens):
                sub = tokens[idx]
                if sub == "--":
                    idx += 1
                    break
                if sub in ("-i", "-0", "--null", "-v", "--debug"):
                    idx += 1
                elif sub in ("-u", "--unset") and idx + 1 < len(tokens):
                    idx += 2
                elif sub.startswith(("-u", "--unset=")):
                    idx += 1
                elif sub in ("-C", "--chdir") and idx + 1 < len(tokens):
                    target = tokens[idx + 1]
                    env_values.append(target)
                    try:
                        cur_cwd = canonicalize_path(target, cwd=cur_cwd)
                    except ValueError as exc:
                        return idx, env_values, cur_cwd, (
                            "invalid_path",
                            f"`env {sub} {target}` could not be resolved: {exc}",
                        )
                    idx += 2
                elif sub.startswith(("-C", "--chdir=")):
                    target = sub.partition("=")[2] if "=" in sub else sub[2:]
                    env_values.append(target)
                    try:
                        cur_cwd = canonicalize_path(target, cwd=cur_cwd)
                    except ValueError as exc:
                        return idx, env_values, cur_cwd, (
                            "invalid_path",
                            f"`env {sub}` could not be resolved: {exc}",
                        )
                    idx += 1
                elif sub.startswith("-"):
                    return idx, env_values, cur_cwd, (
                        "bash_unparseable_wrapper",
                        f"Unsupported `env` flag {sub!r}; failing closed.",
                    )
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
                if sub in ("-D", "--chdir") and idx + 1 < len(tokens):
                    target = tokens[idx + 1]
                    env_values.append(target)
                    try:
                        cur_cwd = canonicalize_path(target, cwd=cur_cwd)
                    except ValueError as exc:
                        return idx, env_values, cur_cwd, (
                            "invalid_path",
                            f"`sudo {sub} {target}` could not be resolved: {exc}",
                        )
                    idx += 2
                    continue
                if sub.startswith("--chdir="):
                    target = sub.partition("=")[2]
                    env_values.append(target)
                    try:
                        cur_cwd = canonicalize_path(target, cwd=cur_cwd)
                    except ValueError as exc:
                        return idx, env_values, cur_cwd, (
                            "invalid_path",
                            f"`sudo {sub}` could not be resolved: {exc}",
                        )
                    idx += 1
                    continue
                if sub in (
                    "-u",
                    "-g",
                    "-p",
                    "-C",
                    "-h",
                    "-r",
                    "-t",
                    "-T",
                    "--user",
                    "--group",
                    "--prompt",
                ):
                    idx += 2
                    continue
                if sub.startswith("-"):
                    idx += 1
                    continue
                break
            continue
        if tok == "nice":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                sub = tokens[idx]
                if sub == "--":
                    idx += 1
                    break
                if sub in ("-n", "--adjustment") and idx + 1 < len(tokens):
                    idx += 2
                    continue
                if sub.startswith("--adjustment=") or re.match(r"^-n\d+$", sub) or re.match(r"^-\d+$", sub):
                    idx += 1
                    continue
                return idx, env_values, cur_cwd, (
                    "bash_unparseable_wrapper",
                    f"Unsupported `nice` flag {sub!r}; failing closed.",
                )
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
    return idx, env_values, cur_cwd, None


def _inspect_bash_token(
    token: str,
    compiled: _CompiledPolicy,
    *,
    cwd: str,
    check_write_denied: bool,
) -> tuple[str, str] | None:
    """Check one Bash token (including braces, globs, URLs, paths, and embedded references)."""
    stripped = _REDIR_PREFIX_RE.sub("", token)
    if not stripped:
        return None

    variants, brace_failed = _expand_brace_token(stripped)
    if brace_failed:
        return (
            "bash_unexpandable_brace",
            f"Brace expression in {token!r} cannot be expanded safely; failing closed.",
        )

    for variant in variants:
        url_hit = _match_url(variant, compiled)
        if url_hit is not None:
            return url_hit

        if "=" in variant and variant.startswith("-"):
            rhs = variant.partition("=")[2]
            if rhs:
                rhs_hit = _inspect_bash_token(
                    rhs, compiled, cwd=cwd, check_write_denied=check_write_denied
                )
                if rhs_hit is not None:
                    return rhs_hit
        elif not variant.startswith("-"):
            path_hit = _match_glob_or_path(
                variant, compiled, cwd=cwd, include_write_denied=check_write_denied
            )
            if path_hit is not None:
                return path_hit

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


def _extract_shell_c_script(cmd_tokens: list[str]) -> tuple[str | None, bool]:
    """Return ``(script, missing_arg_error)`` for ``sh/bash ... -c ... <script>``."""
    saw_c = False
    i = 1
    end_of_opts = False
    while i < len(cmd_tokens):
        arg = cmd_tokens[i]
        if not end_of_opts:
            if arg == "--":
                end_of_opts = True
                i += 1
                continue
            if arg in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file"):
                i += 2
                continue
            if arg in ("--command",) or (
                arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:]
            ):
                saw_c = True
                i += 1
                continue
            if arg.startswith(("-", "+")):
                i += 1
                continue
        if saw_c:
            return arg, False
        return None, False
    if saw_c:
        return None, True
    return None, False


def _extract_cd_target(cmd_tokens: list[str]) -> str:
    """Extract target directory from ``cd [-L|-P|-e|-@] [--] [dir]``."""
    i = 1
    after_double_dash = False
    while i < len(cmd_tokens):
        tok = cmd_tokens[i]
        if not after_double_dash and tok == "--":
            after_double_dash = True
            i += 1
            continue
        if not after_double_dash and tok.startswith("-") and tok != "-":
            i += 1
            continue
        return tok
    return "~"


def _evaluate_command_tokens(
    tokens: list[str],
    compiled: _CompiledPolicy,
    *,
    effective_cwd: str,
    has_output_redir: bool,
    id_matches: list[str],
    depth: int,
) -> tuple[tuple[str, str] | None, str]:
    """Inspect one tokenized command segment; return ``(violation_or_None, updated_cwd)``."""
    if not tokens:
        return None, effective_cwd

    # Strip leading/trailing brace-group tokens (`{ ...; }`)
    cleaned = list(tokens)
    while cleaned and cleaned[0] == "{":
        cleaned.pop(0)
    while cleaned and cleaned[-1] == "}":
        cleaned.pop()
    if not cleaned:
        return None, effective_cwd

    verb_idx, env_values, seg_cwd, wrapper_err = _strip_bash_wrappers(cleaned, cwd=effective_cwd)
    if wrapper_err is not None:
        return wrapper_err, effective_cwd

    for val in env_values:
        hit = _inspect_bash_token(val, compiled, cwd=seg_cwd, check_write_denied=False)
        if hit is not None:
            return hit, effective_cwd

    if verb_idx >= len(cleaned):
        return None, effective_cwd

    cmd_tokens = cleaned[verb_idx:]
    verb = os.path.basename(cmd_tokens[0])

    if verb == "eval":
        return (
            ("bash_eval", "Bash `eval` cannot be resolved statically; failing closed."),
            effective_cwd,
        )

    gh_hit = _check_gh_repo_clone(cmd_tokens, compiled)
    if gh_hit is not None:
        return gh_hit, effective_cwd

    if verb in _SHELL_BINARIES:
        script, missing_arg = _extract_shell_c_script(cmd_tokens)
        if missing_arg:
            return (
                ("bash_unparseable", f"Shell `{verb} -c` is missing its script argument."),
                effective_cwd,
            )
        if script is not None:
            sub_hit, sub_ids = _evaluate_bash(
                {"command": script},
                _compile_policy_with_cwd(compiled, seg_cwd),
                depth=depth + 1,
            )
            for m in sub_ids:
                if m not in id_matches:
                    id_matches.append(m)
            if sub_hit is not None:
                return sub_hit, effective_cwd

    # `find ... -delete` / `find ... -exec <cmd> ;|+`
    find_delete = False
    if verb == "find":
        i = 1
        while i < len(cmd_tokens):
            arg = cmd_tokens[i]
            if arg == "-delete":
                find_delete = True
                i += 1
                continue
            if arg in ("-exec", "-execdir", "-ok", "-okdir"):
                sub_start = i + 1
                sub_end = sub_start
                while sub_end < len(cmd_tokens) and cmd_tokens[sub_end] not in (";", "+"):
                    sub_end += 1
                if sub_end >= len(cmd_tokens):
                    return (
                        ("bash_unparseable", f"`find {arg}` missing terminator (`;` or `+`)."),
                        effective_cwd,
                    )
                sub_tokens = cmd_tokens[sub_start:sub_end]
                sub_hit, _ = _evaluate_command_tokens(
                    sub_tokens,
                    compiled,
                    effective_cwd=seg_cwd,
                    has_output_redir=False,
                    id_matches=id_matches,
                    depth=depth + 1,
                )
                if sub_hit is not None:
                    return sub_hit, effective_cwd
                i = sub_end + 1
                continue
            i += 1

    # `xargs [flags] <cmd> ...`
    if verb == "xargs":
        i = 1
        while i < len(cmd_tokens):
            arg = cmd_tokens[i]
            if arg == "--":
                i += 1
                break
            if arg in (
                "-a",
                "-d",
                "-E",
                "-I",
                "-L",
                "-n",
                "-P",
                "-s",
                "--arg-file",
                "--delimiter",
                "--eof",
                "--replace",
                "--max-lines",
                "--max-args",
                "--max-procs",
                "--max-chars",
            ):
                i += 2
                continue
            if arg.startswith("-"):
                i += 1
                continue
            break
        if i < len(cmd_tokens):
            sub_hit, _ = _evaluate_command_tokens(
                cmd_tokens[i:],
                compiled,
                effective_cwd=seg_cwd,
                has_output_redir=False,
                id_matches=id_matches,
                depth=depth + 1,
            )
            if sub_hit is not None:
                return sub_hit, effective_cwd

    can_mutate = has_output_redir or find_delete or (verb in _MUTATING_VERBS)
    if verb == "xargs":
        # Check if xargs invokes a mutating verb (handled above); also mark mutating if sub_tokens mutates.
        can_mutate = True

    for tok in cmd_tokens:
        hit = _inspect_bash_token(
            tok, compiled, cwd=seg_cwd, check_write_denied=can_mutate
        )
        if hit is not None:
            return hit, effective_cwd

    if verb == "cd":
        target = _extract_cd_target(cmd_tokens)
        try:
            new_cwd = canonicalize_path(target, cwd=seg_cwd)
        except ValueError as exc:
            return (
                ("invalid_path", f"`cd {target}` could not be resolved: {exc}"),
                effective_cwd,
            )
        return None, new_cwd

    return None, effective_cwd


def _evaluate_bash(
    tool_input: Any,
    compiled: _CompiledPolicy,
    *,
    depth: int = 0,
) -> tuple[tuple[str, str] | None, list[str]]:
    if depth > 6:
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

    # Mark segments that belong to a `|` pipeline containing a mutator / xargs
    # (e.g. `echo .bathos-cleanroom.toml | xargs rm`), without affecting unrelated `&&` commands.
    seg_mutating_pipeline = [False] * len(segments)
    idx = 0
    while idx < len(segments):
        end = idx
        while end < len(segments) and segments[end][1] == "|":
            end += 1
        if end > idx:
            pipe_mutates = False
            for k in range(idx, min(end + 1, len(segments))):
                try:
                    seg_toks = shlex.split(segments[k][0])
                except ValueError:
                    seg_toks = []
                if any(
                    os.path.basename(t) in _MUTATING_VERBS or os.path.basename(t) == "xargs"
                    for t in seg_toks
                ):
                    pipe_mutates = True
                    break
            if pipe_mutates:
                for k in range(idx, min(end + 1, len(segments))):
                    seg_mutating_pipeline[k] = True
        idx = end + 1

    effective_cwd = compiled.cwd
    cwd_stack: list[str] = []
    for seg_idx, (seg, sep, has_out_redir) in enumerate(segments):
        if seg == "__SUBSHELL_OPEN__":
            cwd_stack.append(effective_cwd)
            continue
        if seg == "__SUBSHELL_CLOSE__":
            if cwd_stack:
                effective_cwd = cwd_stack.pop()
            continue

        try:
            tokens = shlex.split(seg)
        except ValueError as exc:
            return (
                ("bash_unparseable", f"Bash segment could not be tokenized ({exc}); failing closed."),
                id_matches,
            )

        hit, next_cwd = _evaluate_command_tokens(
            tokens,
            compiled,
            effective_cwd=effective_cwd,
            has_output_redir=has_out_redir or seg_mutating_pipeline[seg_idx],
            id_matches=id_matches,
            depth=depth,
        )
        if hit is not None:
            return hit, id_matches
        if sep != "|":
            effective_cwd = next_cwd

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


_QUERY_ARG_KEYS = frozenset({
    "query",
    "q",
    "search_query",
    "keywords",
    "term",
    "prompt",
})


def _is_path_key(key_lower: str) -> bool:
    return key_lower in _PATH_ARG_KEYS or key_lower.endswith(_PATH_ARG_SUFFIXES)


def _is_url_key(key_lower: str) -> bool:
    return key_lower in _URL_ARG_KEYS or key_lower.endswith(_URL_ARG_SUFFIXES)


def _is_query_key(key_lower: str) -> bool:
    return key_lower in _QUERY_ARG_KEYS


def _has_url_key_recursive(node: Any) -> bool:
    if isinstance(node, dict):
        for key, val in node.items():
            if isinstance(key, str) and _is_url_key(key.lower()):
                return True
            if _has_url_key_recursive(val):
                return True
    elif isinstance(node, list):
        for item in node:
            if _has_url_key_recursive(item):
                return True
    return False


def _is_network_mcp_tool(tool_name: str, tool_input: dict[str, Any]) -> tuple[bool, bool]:
    """Return ``(is_network_by_name, has_url_arg)``."""
    lower_name = tool_name.lower()
    by_name = any(hint in lower_name for hint in _NETWORK_TOOL_HINTS)
    has_url = _has_url_key_recursive(tool_input)
    return by_name, has_url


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

    is_network_by_name, has_url_arg = _is_network_mcp_tool(tool_name, tool_input)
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
            hit = _match_glob_or_path(node, compiled, cwd=compiled.cwd)
            if hit is not None:
                return hit

        node_ids = _find_identifying_matches(node, compiled)
        for m in node_ids:
            if m not in id_matches:
                id_matches.append(m)

        if key_hint and _is_url_key(key_hint):
            if node[:7].lower() == "file://":
                hit = _match_glob_or_path(node, compiled, cwd=compiled.cwd)
                if hit is not None:
                    return hit
            url_hit = _match_url(node, compiled)
            if url_hit is not None:
                return url_hit
            if node_ids:
                return (
                    f"identifying_string:{node_ids[0]}",
                    f"Network URL argument {key_hint!r} contains identifying string {node_ids[0]!r}.",
                )

        if node_ids and (
            is_network_by_name or (has_url_arg and key_hint is not None and _is_query_key(key_hint))
        ):
            return (
                f"identifying_string:{node_ids[0]}",
                f"Network MCP argument {key_hint or '<value>'!r} contains identifying string {node_ids[0]!r}.",
            )

        scan_hit, _ = _scan_text_references(node, compiled, cwd=compiled.cwd)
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
            return (
                ("invalid_tool_input", f"{tool_name} tool_input is not an object; failing closed."),
                [],
            )
        id_matches: list[str] = []
        for key in ("file_path", "notebook_path", "path"):
            val = tool_input.get(key)
            if isinstance(val, str) and val:
                for m in _find_identifying_matches(val, compiled):
                    if m not in id_matches:
                        id_matches.append(m)
                hit = _match_path(val, compiled, cwd=compiled.cwd)
                if hit is not None:
                    return hit, id_matches
        return None, id_matches

    if tool_name in _FILE_WRITE_TOOLS:
        if not isinstance(tool_input, dict):
            return (
                ("invalid_tool_input", f"{tool_name} tool_input is not an object; failing closed."),
                [],
            )
        for key in ("file_path", "notebook_path", "path"):
            val = tool_input.get(key)
            if isinstance(val, str) and val:
                hit = _match_path(val, compiled, cwd=compiled.cwd, include_write_denied=True)
                if hit is not None:
                    return hit, []

        # P2-1: for Edit/MultiEdit, scan new_string (not old_string) with include_write_denied=False
        # so edits removing leaked strings or referencing protected config docs aren't blocked.
        content_texts: list[str] = []
        if tool_name in ("Edit", "MultiEdit"):
            if isinstance(tool_input.get("new_string"), str):
                content_texts.append(tool_input["new_string"])
            edits = tool_input.get("edits")
            if isinstance(edits, list):
                for entry in edits:
                    if isinstance(entry, dict) and isinstance(entry.get("new_string"), str):
                        content_texts.append(entry["new_string"])
                    elif isinstance(entry, str):
                        content_texts.append(entry)
        else:
            for content_key in ("content", "new_source", "text", "source"):
                if content_key in tool_input:
                    content_texts.extend(_extract_string_values(tool_input[content_key]))

        id_matches = []
        for text in content_texts:
            hit, found_ids = _scan_text_references(
                text, compiled, cwd=compiled.cwd, include_write_denied=False
            )
            for m in found_ids:
                if m not in id_matches:
                    id_matches.append(m)
            if hit is not None:
                return hit, id_matches
        return None, id_matches

    if tool_name in _SEARCH_TOOLS:
        if not isinstance(tool_input, dict):
            return (
                ("invalid_tool_input", f"{tool_name} tool_input is not an object; failing closed."),
                [],
            )
        id_matches = []
        base_dir = compiled.cwd
        checked_path = False
        for key in ("path", "directory", "root", "workspace"):
            val = tool_input.get(key)
            if isinstance(val, str) and val:
                checked_path = True
                for m in _find_identifying_matches(val, compiled):
                    if m not in id_matches:
                        id_matches.append(m)
                hit = _match_path(val, compiled, cwd=compiled.cwd)
                if hit is not None:
                    return hit, id_matches
                try:
                    base_dir = canonicalize_path(val, cwd=compiled.cwd)
                except ValueError as exc:
                    return (
                        ("invalid_path", f"{tool_name} path could not be resolved: {exc}"),
                        id_matches,
                    )
        for val in _extract_string_values(tool_input.get("paths")):
            if val:
                checked_path = True
                for m in _find_identifying_matches(val, compiled):
                    if m not in id_matches:
                        id_matches.append(m)
                hit = _match_path(val, compiled, cwd=compiled.cwd)
                if hit is not None:
                    return hit, id_matches

        if not checked_path:
            hit = _match_path(compiled.cwd, compiled, cwd=compiled.cwd)
            if hit is not None:
                return hit, id_matches

        pat_val = tool_input.get("pattern")
        if isinstance(pat_val, str) and pat_val:
            for m in _find_identifying_matches(pat_val, compiled):
                if m not in id_matches:
                    id_matches.append(m)

        glob_val = tool_input.get("glob") if tool_name == "Grep" else pat_val
        if isinstance(glob_val, str) and glob_val:
            for m in _find_identifying_matches(glob_val, compiled):
                if m not in id_matches:
                    id_matches.append(m)
            hit = _match_glob_or_path(glob_val, compiled, cwd=base_dir)
            if hit is not None:
                return hit, id_matches

        return None, id_matches

    if tool_name in _WEB_TOOLS:
        if not isinstance(tool_input, dict):
            return (
                ("invalid_tool_input", f"{tool_name} tool_input is not an object; failing closed."),
                [],
            )
        id_matches = []
        for key in ("url", "uri"):
            val = tool_input.get(key)
            if isinstance(val, str) and val:
                if val[:7].lower() == "file://":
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
    strict_log: bool = False,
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
            if strict_log and resolved_policy.mode == "enforce":
                raise OSError(f"Failed appending policy decision log to {target_log}")
            _log.warning("Failed appending policy decision log to %s", target_log)

    return decision.to_hook_output()
