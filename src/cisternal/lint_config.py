"""Shared ruff + ty baseline validation across the Praxia tool family.

This module is stdlib-only and fastmcp-free so `cisternal.cli` and external
repos can validate their `pyproject.toml` lint/type-check blocks without
pulling in heavy telemetry or runtime dependencies.
"""

from __future__ import annotations

import importlib.resources
import json
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Ruff's built-in default `select` set when `tool.ruff.lint.select` is omitted.
_RUFF_DEFAULT_SELECT: tuple[str, ...] = ("E4", "E7", "E9", "F")


@dataclass(frozen=True)
class LintDriftFinding:
    """Single canonical lint/type-check baseline violation."""

    code: str
    section: str
    message: str
    expected: str
    actual: str

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "section": self.section,
            "message": self.message,
            "expected": self.expected,
            "actual": self.actual,
        }


@dataclass(frozen=True)
class LintBaseline:
    """Canonical ruff and ty configuration requirements."""

    schema_version: int
    ruff_target_version: str
    ruff_line_length: int
    required_rules: tuple[str, ...]
    forbidden_ignores: tuple[str, ...]
    ty_python_version: str
    ty_required_includes: tuple[str, ...]


@dataclass
class LintCheckResult:
    """Validation result for one pyproject.toml file."""

    path: Path
    ok: bool
    findings: list[LintDriftFinding] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "ok": self.ok,
            "error": self.error,
            "findings": [f.to_dict() for f in self.findings],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)

    def format_text(self) -> str:
        if self.error is not None:
            return f"ERROR: {self.path}: {self.error}"
        if self.ok:
            return f"OK: {self.path} matches the canonical lint/type-check baseline"
        lines = [f"DRIFT: {self.path} has {len(self.findings)} baseline violation(s):"]
        for f in self.findings:
            lines.append(
                f"  - [{f.code}] {f.section}: {f.message} "
                f"(expected {f.expected}, got {f.actual})"
            )
        return "\n".join(lines)


def load_lint_baseline() -> LintBaseline:
    """Load the packaged canonical `lint_baseline.toml`."""
    raw = (
        importlib.resources.files("cisternal.assets.data")
        .joinpath("lint_baseline.toml")
        .read_text(encoding="utf-8")
    )
    data = tomllib.loads(raw)
    ruff = data["ruff"]
    ruff_lint = ruff["lint"]
    ty = data["ty"]
    return LintBaseline(
        schema_version=int(data["schema_version"]),
        ruff_target_version=str(ruff["target-version"]),
        ruff_line_length=int(ruff["line-length"]),
        required_rules=tuple(str(r) for r in ruff_lint["required_rules"]),
        forbidden_ignores=tuple(str(r) for r in ruff_lint["forbidden_ignores"]),
        ty_python_version=str(ty["environment"]["python-version"]),
        ty_required_includes=tuple(str(p) for p in ty["src"]["required_includes"]),
    )


def _rule_covers(pattern: str, rule: str) -> bool:
    """Return True iff Ruff rule selector `pattern` covers `rule`.

    Examples:
        - `"ALL"` covers any rule.
        - `"E"` covers `"E4"`, `"E7"`, `"E9"`, `"E501"`, `"E722"`.
        - `"S"` covers `"S110"`, NOT `"SIM"` or `"SLF"` (letters after prefix belong
          to a different linter family unless followed by a digit).
        - `"F"` covers `"F"`, `"F401"`, NOT `"FA"` or `"FLY"`.
    """
    if pattern == "ALL" or pattern == rule:
        return True
    if not rule.startswith(pattern):
        return False
    if pattern[-1].isdigit():
        return True
    return len(rule) > len(pattern) and rule[len(pattern)].isdigit()


def _rule_in_set(rule: str, patterns: set[str]) -> bool:
    return any(_rule_covers(p, rule) for p in patterns)


def _as_str_list(val: Any) -> list[str] | None:
    if not isinstance(val, list):
        return None
    out: list[str] = []
    for item in val:
        if not isinstance(item, str):
            return None
        out.append(item)
    return out


def check_pyproject_lint_config(
    pyproject_path: Path,
    baseline: LintBaseline | None = None,
) -> LintCheckResult:
    """Validate `pyproject_path` against `baseline` (defaults to packaged baseline)."""
    if baseline is None:
        baseline = load_lint_baseline()

    try:
        raw = pyproject_path.read_text(encoding="utf-8")
    except OSError as exc:
        return LintCheckResult(path=pyproject_path, ok=False, error=str(exc))

    try:
        data = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as exc:
        return LintCheckResult(
            path=pyproject_path, ok=False, error=f"invalid TOML: {exc}"
        )

    findings: list[LintDriftFinding] = []
    tool = data.get("tool")
    if not isinstance(tool, dict):
        tool = {}

    # ── [tool.ruff] ──────────────────────────────────────────────────────
    ruff = tool.get("ruff")
    if not isinstance(ruff, dict):
        ruff = {}

    target_version = ruff.get("target-version")
    if target_version != baseline.ruff_target_version:
        findings.append(
            LintDriftFinding(
                code="RUFF-TARGET",
                section="[tool.ruff].target-version",
                message="Python target-version must match baseline",
                expected=repr(baseline.ruff_target_version),
                actual=repr(target_version),
            )
        )

    line_length = ruff.get("line-length")
    if line_length != baseline.ruff_line_length:
        findings.append(
            LintDriftFinding(
                code="RUFF-LINE-LENGTH",
                section="[tool.ruff].line-length",
                message="line-length must match baseline",
                expected=str(baseline.ruff_line_length),
                actual=repr(line_length),
            )
        )

    # ── [tool.ruff.lint] ─────────────────────────────────────────────────
    ruff_lint = ruff.get("lint")
    if not isinstance(ruff_lint, dict):
        ruff_lint = {}

    raw_select = ruff_lint.get("select")
    raw_extend = ruff_lint.get("extend-select")
    select_list = _as_str_list(raw_select)
    extend_list = _as_str_list(raw_extend)

    if raw_select is not None and select_list is None:
        findings.append(
            LintDriftFinding(
                code="RUFF-SELECT-TYPE",
                section="[tool.ruff.lint].select",
                message="select must be a list of rule strings",
                expected="list[str]",
                actual=type(raw_select).__name__,
            )
        )
    if raw_extend is not None and extend_list is None:
        findings.append(
            LintDriftFinding(
                code="RUFF-EXTEND-SELECT-TYPE",
                section="[tool.ruff.lint].extend-select",
                message="extend-select must be a list of rule strings",
                expected="list[str]",
                actual=type(raw_extend).__name__,
            )
        )

    effective_rules: set[str] = (
        set(select_list) if select_list is not None else set(_RUFF_DEFAULT_SELECT)
    )
    if extend_list is not None:
        effective_rules.update(extend_list)

    missing_rules = [
        req for req in baseline.required_rules if not _rule_in_set(req, effective_rules)
    ]
    if missing_rules:
        findings.append(
            LintDriftFinding(
                code="RUFF-MISSING-RULES",
                section="[tool.ruff.lint]",
                message="required lint rules are not enabled",
                expected=", ".join(missing_rules),
                actual=str(sorted(effective_rules)),
            )
        )

    raw_ignore = ruff_lint.get("ignore")
    ignore_list = _as_str_list(raw_ignore)
    if raw_ignore is not None and ignore_list is None:
        findings.append(
            LintDriftFinding(
                code="RUFF-IGNORE-TYPE",
                section="[tool.ruff.lint].ignore",
                message="ignore must be a list of rule strings",
                expected="list[str]",
                actual=type(raw_ignore).__name__,
            )
        )
    ignore_set = set(ignore_list or [])
    for forbidden in baseline.forbidden_ignores:
        if _rule_in_set(forbidden, ignore_set):
            findings.append(
                LintDriftFinding(
                    code="RUFF-FORBIDDEN-IGNORE",
                    section="[tool.ruff.lint].ignore",
                    message=f"global ignore must not suppress required rule {forbidden!r}",
                    expected=f"{forbidden!r} not ignored",
                    actual=str(sorted(ignore_set)),
                )
            )

    # ── [tool.ty.environment] & [tool.ty.src] ────────────────────────────
    ty = tool.get("ty")
    if not isinstance(ty, dict):
        ty = {}

    ty_env = ty.get("environment")
    if not isinstance(ty_env, dict):
        ty_env = {}
    py_ver = ty_env.get("python-version")
    if py_ver != baseline.ty_python_version:
        findings.append(
            LintDriftFinding(
                code="TY-PYTHON-VERSION",
                section="[tool.ty.environment].python-version",
                message="ty python-version must match baseline",
                expected=repr(baseline.ty_python_version),
                actual=repr(py_ver),
            )
        )

    ty_src = ty.get("src")
    if not isinstance(ty_src, dict):
        ty_src = {}
    raw_include = ty_src.get("include")
    include_list = _as_str_list(raw_include) or []
    missing_includes = [
        inc for inc in baseline.ty_required_includes if inc not in include_list
    ]
    if missing_includes:
        findings.append(
            LintDriftFinding(
                code="TY-SRC-INCLUDE",
                section="[tool.ty.src].include",
                message="required source glob missing from ty include list",
                expected=", ".join(missing_includes),
                actual=repr(raw_include),
            )
        )

    return LintCheckResult(path=pyproject_path, ok=not findings, findings=findings)


def render_canonical_snippet(baseline: LintBaseline | None = None) -> str:
    """Render the recommended pyproject.toml snippet for the canonical baseline."""
    if baseline is None:
        baseline = load_lint_baseline()
    includes = ", ".join(f'"{p}"' for p in baseline.ty_required_includes)
    return (
        f"[tool.ruff]\n"
        f"line-length = {baseline.ruff_line_length}\n"
        f'target-version = "{baseline.ruff_target_version}"\n\n'
        f"[tool.ruff.lint]\n"
        f'extend-select = ["S110"]\n\n'
        f"[tool.ty.environment]\n"
        f'python-version = "{baseline.ty_python_version}"\n\n'
        f"[tool.ty.src]\n"
        f"include = [{includes}]\n"
    )
