"""Targeted AST-to-CFG guard-tree and conservative scoped taint pass (FR-3).

Classifies every return/raise sink and dominating branch into:
- ``Reachable``
- ``ProvablyWrapperDead``
- ``DataGated``
- ``UnresolvedTop``

Tags defensive/safety checks with ``guard_class="invariant"`` (for R-06
exemption) and flags three concrete contract violations using scoped taint
(``Untrusted``, ``Sanitized``, ``Pinned``, ``Top``):
1. ``read_only_write``: ``read_only=True`` DB connection flowing to mutating SQL
   (``INSERT``/``UPDATE``/``DELETE``/...) without an explicit ``not is_log_mode(...)`` guard.
2. ``l3_refusal_bypass``: untrusted/agent-supplied override reaching a Level 3
   Human Chair / privileged de-escalation path without an enforcing agent-refusal guard.
3. ``swallowed_except``: ``except Exception: pass`` or log-and-swallow around an
   invariant/escalation/DB write sink.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from cisternal.analysis.lattice import (
    CodebaseIndex,
    FunctionInfo,
    LatticeAnalysisResult,
    LatticeValue,
    Reachability,
    Top,
    evaluate_expr,
)

GuardClass = Literal["invariant", "none"]
TaintState = Literal["Untrusted", "Sanitized", "Pinned", "Top"]

_MUTATING_SQL_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|TRUNCATE|MERGE)\b",
    re.IGNORECASE,
)

_INVARIANT_EXC_SUBSTRS = (
    "Refused",
    "Unauthorized",
    "PermissionError",
    "IndependenceViolation",
    "EscalationLevelInvalid",
    "RootRefused",
)

_INVARIANT_GUARD_TOKENS = (
    "level == 3",
    "current_level == 3",
    "current_lvl == 3",
    "from_level == 3",
    "strict_agent_refusal",
    "agent_mode",
    "agent_detected",
    "is_agent_environment",
    "as_human_chair",
    "chair_token",
    "verify_chair_token",
    "require_human_chair",
    "opened_by_kind",
    "is_log_mode",
    "_log_mode",
    "is_independent",
)

_TOP_WIDENING_REASONS = frozenset(
    {
        "getattr",
        "os.environ",
        "os.getenv",
        "os.environ.get",
        "environ.get",
        "star_args",
        "double_star_kwargs",
        "callee_kwargs",
        "vararg",
        "kwarg",
    }
)

_UNTRUSTED_OVERRIDE_NAMES = frozenset(
    {
        "as_human_chair",
        "chair_token",
        "override",
        "bypass",
        "force",
        "force_human",
        "opened_by_kind",
        "reviewer_kind",
        "deescalate_to",
        "target_level",
    }
)


@dataclass(frozen=True)
class GuardPredicate:
    """Single dominating branch predicate along a CFG path."""

    expr: str
    negated: bool
    line: int
    guard_class: GuardClass
    reachability: Reachability
    test_node: ast.expr | None = None


@dataclass(frozen=True)
class CodepathNode:
    """Classified CFG branch/sink node for manifest emission."""

    codepath_id: str
    kind: Literal["cfg_branch", "cfg_sink", "semantic_marker"]
    module: str
    qualname: str
    file_path: Path
    line: int
    reachability: Reachability
    guard_class: GuardClass
    parent_tool: str | None = None
    dominating_guards: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "codepath_id": self.codepath_id,
            "kind": self.kind,
            "module": self.module,
            "qualname": self.qualname,
            "file": str(self.file_path),
            "line": self.line,
            "reachability": self.reachability,
            "guard_class": self.guard_class,
        }
        if self.parent_tool is not None:
            d["parent_tool"] = self.parent_tool
        return d


@dataclass(frozen=True)
class TaintFinding:
    """Concrete contract violation detected by scoped taint/CFG analysis."""

    kind: Literal["read_only_write", "l3_refusal_bypass", "swallowed_except"]
    severity: Literal["error", "warning"]
    module: str
    qualname: str
    file_path: Path
    line: int
    sink: str
    taint_state: TaintState
    guard_class: GuardClass
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "severity": self.severity,
            "module": self.module,
            "qualname": self.qualname,
            "file": str(self.file_path),
            "line": self.line,
            "sink": self.sink,
            "taint_state": self.taint_state,
            "guard_class": self.guard_class,
            "message": self.message,
        }


@dataclass
class CfgTaintReport:
    """Complete FR-3 CFG guard-tree and scoped taint report."""

    codepaths: list[CodepathNode] = field(default_factory=list)
    taint_findings: list[TaintFinding] = field(default_factory=list)


def _dotted(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        p = _dotted(node.value)
        return f"{p}.{node.attr}" if p else node.attr
    return ""


def _unparse_short(node: ast.AST, max_len: int = 80) -> str:
    try:
        text = ast.unparse(node)
    except Exception:
        return "<expr>"
    return text if len(text) <= max_len else f"{text[: max_len - 3]}..."


def _sanitize_id_segment(text: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", text).strip("_").lower()
    return cleaned[:48] or "cond"


def _is_invariant_exception_expr(exc_node: ast.expr | None) -> bool:
    if exc_node is None:
        return False
    text = _unparse_short(exc_node, 120)
    return any(tok in text for tok in _INVARIANT_EXC_SUBSTRS)


def _classify_guard_class(expr_text: str, body_nodes: list[ast.stmt] | None = None) -> GuardClass:
    if any(tok in expr_text for tok in _INVARIANT_GUARD_TOKENS):
        return "invariant"
    if body_nodes:
        for stmt in body_nodes:
            for sub in ast.walk(stmt):
                if isinstance(sub, ast.Raise) and _is_invariant_exception_expr(sub.exc):
                    return "invariant"
    return "none"


def _block_always_terminates(stmts: list[ast.stmt]) -> bool:
    for stmt in stmts:
        if isinstance(stmt, (ast.Return, ast.Raise)):
            return True
        if isinstance(stmt, ast.If) and stmt.orelse:
            if _block_always_terminates(stmt.body) and _block_always_terminates(stmt.orelse):
                return True
    return False


def _has_top_widening_expr(expr: ast.expr, env: dict[str, LatticeValue]) -> bool:
    for sub in ast.walk(expr):
        if isinstance(sub, ast.Call):
            fn_name = _dotted(sub.func)
            if fn_name in ("getattr", "os.getenv", "getenv", "os.environ.get"):
                return True
        elif isinstance(sub, ast.Attribute):
            if _dotted(sub).startswith("os.environ"):
                return True
        elif isinstance(sub, ast.Name) and sub.id in env:
            val = env[sub.id]
            if isinstance(val, Top) and val.reason in _TOP_WIDENING_REASONS:
                return True
    return False


def _evaluate_guard_reachability(
    test: ast.expr,
    negated: bool,
    fn: FunctionInfo,
    fn_env: dict[str, LatticeValue],
    wrapper_envs: list[dict[str, LatticeValue]],
) -> tuple[Reachability, bool]:
    """Return (branch_reachability, is_unresolved_top) for a guard arm."""
    envs = wrapper_envs if wrapper_envs else ([fn_env] if fn_env else [])
    names_in_test = {n.id for n in ast.walk(test) if isinstance(n, ast.Name)}

    if envs:
        arm_truths: list[bool | None] = []
        any_pinned_dep = False
        for env in envs:
            if any(name in env and not isinstance(env[name], Top) for name in names_in_test):
                any_pinned_dep = True
            val = evaluate_expr(test, env)
            t = val.truthiness()
            if t is not None:
                arm_truths.append((not t) if negated else t)
            else:
                arm_truths.append(None)
        if any_pinned_dep and arm_truths and all(t is False for t in arm_truths):
            return "ProvablyWrapperDead", False

    # Check if test directly uses Top-widened dynamic reflection / kwargs
    if _has_top_widening_expr(test, fn_env):
        return "UnresolvedTop", True

    return "DataGated", False


def _combine_dominating_reachability(guards: list[GuardPredicate]) -> Reachability:
    if not guards:
        return "Reachable"
    if any(g.reachability == "ProvablyWrapperDead" for g in guards):
        return "ProvablyWrapperDead"
    if any(g.reachability == "UnresolvedTop" for g in guards):
        return "UnresolvedTop"
    return "DataGated"


def _combine_guard_class(guards: list[GuardPredicate], sink_node: ast.stmt | None = None) -> GuardClass:
    if any(g.guard_class == "invariant" for g in guards):
        return "invariant"
    if isinstance(sink_node, ast.Raise) and _is_invariant_exception_expr(sink_node.exc):
        return "invariant"
    return "none"


_NOT_LOG_MODE_RE = re.compile(
    r"(?<![A-Za-z0-9_])not\s+(?:[A-Za-z_][A-Za-z0-9_]*\.)?(?:is_log_mode|_log_mode)\s*\("
)
_LOG_MODE_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Za-z_][A-Za-z0-9_]*\.)?(?:is_log_mode|_log_mode)\s*\("
)
_L3_LEVEL_NAMES = frozenset({"level", "current_level", "current_lvl", "from_level"})
_OVERRIDE_GUARD_NAMES = frozenset({"as_human_chair", "override", "bypass", "force_human"})
_L3_REFUSAL_TOKENS = (
    "agent_mode",
    "agent_detected",
    "strict_agent_refusal",
    "is_agent_environment",
    "is_agent",
    "is_human_chair",
    "chair_token",
    "verify_chair_token",
    "require_human_chair",
    "opened_by_kind",
)


def _has_not_log_mode_guard(guards: list[GuardPredicate]) -> bool:
    for g in guards:
        if not _LOG_MODE_RE.search(g.expr):
            continue
        # Either `... not is_log_mode(...)` with negated=False, OR `is_log_mode(...)` with negated=True
        # (e.g., `if is_log_mode(...): return ...` followed by `con.execute(...)`)
        if (not g.negated and _NOT_LOG_MODE_RE.search(g.expr)) or (
            g.negated and not _NOT_LOG_MODE_RE.search(g.expr)
        ):
            return True
    return False


def _has_l3_refusal_guard(guards: list[GuardPredicate]) -> bool:
    for g in guards:
        lower = g.expr.lower()
        if any(tok in lower for tok in _L3_REFUSAL_TOKENS):
            return True
    return False


def _expr_is_l3_level_eq_3(node: ast.expr | None, expr_text: str) -> bool:
    if node is not None:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Compare):
                names = {
                    (n.id if isinstance(n, ast.Name) else n.attr)
                    for n in (sub.left, *sub.comparators)
                    if isinstance(n, (ast.Name, ast.Attribute))
                }
                has_three = any(
                    isinstance(c, ast.Constant) and c.value == 3 and not isinstance(c.value, bool)
                    for c in (sub.left, *sub.comparators)
                )
                if (names & _L3_LEVEL_NAMES) and has_three and any(
                    isinstance(op, ast.Eq) for op in sub.ops
                ):
                    return True
        return False
    return bool(
        re.search(
            r"(?<![A-Za-z0-9_])(?:level|current_level|current_lvl|from_level)\s*==\s*3\b",
            expr_text,
        )
    )


def _expr_uses_override_ident(node: ast.expr | None, expr_text: str) -> bool:
    if node is not None:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and sub.id in _OVERRIDE_GUARD_NAMES:
                return True
            if isinstance(sub, ast.Attribute) and sub.attr in _OVERRIDE_GUARD_NAMES:
                return True
        return False
    return bool(
        re.search(
            r"(?<![A-Za-z0-9_\"'])(?:as_human_chair|override|bypass|force_human)(?![A-Za-z0-9_\"'])",
            expr_text,
        )
    )


def _extract_sql_string(expr: ast.expr, str_env: dict[str, str]) -> str | None:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    if isinstance(expr, ast.Name) and expr.id in str_env:
        return str_env[expr.id]
    if isinstance(expr, ast.JoinedStr):
        parts: list[str] = []
        for v in expr.values:
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                parts.append(v.value)
        return "".join(parts)
    return None


def _is_readonly_db_call(expr: ast.expr) -> bool:
    if not isinstance(expr, ast.Call):
        return False
    for kw in expr.keywords:
        if kw.arg == "read_only" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
            return True
    name = _dotted(expr.func).lower()
    return "connect_read" in name


def _is_writable_db_call(expr: ast.expr) -> bool:
    if not isinstance(expr, ast.Call):
        return False
    for kw in expr.keywords:
        if kw.arg == "read_only" and isinstance(kw.value, ast.Constant) and kw.value.value is False:
            return True
    return False


def _try_body_sink_kind(body: list[ast.stmt], str_env: dict[str, str] | None = None) -> str | None:
    """Return sink category if a try-body protects an invariant/DB-write sink, else None."""
    has_only_telemetry = True
    found_sink: str | None = None
    env = str_env or {}

    for stmt in body:
        for sub in ast.walk(stmt):
            if isinstance(sub, ast.Raise) and _is_invariant_exception_expr(sub.exc):
                return "invariant_raise"
            if isinstance(sub, ast.Call):
                cname = _dotted(sub.func)
                lower = cname.lower()
                if any(t in lower for t in ("telemetry", "event", "codepath", "emit_event", "logger.")):
                    continue
                has_only_telemetry = False
                if lower.endswith((".execute", ".executemany")) or lower in ("execute", "executemany"):
                    sql_text = _extract_sql_string(sub.args[0], env) if sub.args else None
                    if sql_text and _MUTATING_SQL_RE.search(sql_text):
                        return "sql_write"
                elif lower.endswith(".commit"):
                    found_sink = found_sink or "db_commit"
                elif any(
                    tok in lower
                    for tok in (
                        "transition_escalation",
                        "require_human_chair",
                        "verify_chair_token",
                        "resolve_stepback",
                        "escalate_stepback",
                        "save_escalation",
                        "save_review",
                    )
                ):
                    return f"invariant_call:{cname}"

    if has_only_telemetry:
        return None
    return found_sink


def _handler_swallows(handler: ast.ExceptHandler) -> bool:
    # Only flag broad exception swallows (`except:`, `except Exception:`, `except BaseException:`)
    if handler.type is not None:
        if isinstance(handler.type, ast.Tuple):
            if not any(
                _dotted(elt) in ("Exception", "BaseException")
                for elt in handler.type.elts
            ):
                return False
        else:
            exc_name = _dotted(handler.type)
            if exc_name not in ("Exception", "BaseException"):
                return False
    for stmt in handler.body:
        for sub in ast.walk(stmt):
            if isinstance(sub, ast.Raise):
                return False
    return True


def _resolve_parent_tool(
    fn: FunctionInfo,
    index: CodebaseIndex,
    lattice: LatticeAnalysisResult,
    repo_name: str,
) -> str | None:
    if fn.surface_kind in ("mcp", "both") and fn.surface_name:
        return f"{repo_name}/{fn.surface_name}"
    if fn.surface_kind == "cli" and fn.cli_command_name:
        return f"{repo_name}/{fn.cli_command_name.replace(' ', '_')}"

    matching_wrappers: list[str] = []
    for w_fq, callees in lattice.wrapper_callees.items():
        if fn.fqname in callees:
            w_fn = index.functions.get(w_fq)
            if w_fn and w_fn.surface_name:
                matching_wrappers.append(f"{repo_name}/{w_fn.surface_name}")
    if matching_wrappers:
        matching_wrappers.sort()
        return matching_wrappers[0]
    return None


class _CfgWalker:
    """Walks function AST statements maintaining CFG guard stack and taint map."""

    def __init__(
        self,
        fn: FunctionInfo,
        index: CodebaseIndex,
        lattice: LatticeAnalysisResult,
        wrapper_envs_by_callee: dict[str, list[dict[str, LatticeValue]]],
        parent_tool_by_callee: dict[str, str],
        repo_name: str,
        report: CfgTaintReport,
    ) -> None:
        self.fn = fn
        self.index = index
        self.lattice = lattice
        self.wrapper_envs = wrapper_envs_by_callee.get(fn.fqname, [])
        self.fn_env = (
            lattice.call_envs.get(fn.fqname, {})
            if self.wrapper_envs or fn.surface_kind in ("mcp", "cli", "both")
            else {}
        )
        self.repo_name = repo_name
        self.report = report
        if fn.surface_kind in ("mcp", "both") and fn.surface_name:
            self.parent_tool: str | None = f"{repo_name}/{fn.surface_name}"
        elif fn.surface_kind == "cli" and fn.cli_command_name:
            self.parent_tool = f"{repo_name}/{fn.cli_command_name.replace(' ', '_')}"
        else:
            self.parent_tool = parent_tool_by_callee.get(fn.fqname)
        self.guards: list[GuardPredicate] = []
        self.ro_conns: dict[str, TaintState] = {}
        self.str_env: dict[str, str] = {}
        self.override_taint: dict[str, TaintState] = {}
        self._branch_seq = 0
        self.l3_refusal_checked = False

        for p in fn.params:
            if p.name in _UNTRUSTED_OVERRIDE_NAMES:
                self.override_taint[p.name] = "Untrusted"

    def _emit_codepath(
        self,
        *,
        kind: Literal["cfg_branch", "cfg_sink"],
        line: int,
        suffix: str,
        reachability: Reachability,
        guard_class: GuardClass,
    ) -> None:
        self._branch_seq += 1
        cp_id = f"{self.fn.module}:{self.fn.qualname}:{suffix}_{line}"
        self.report.codepaths.append(
            CodepathNode(
                codepath_id=cp_id,
                kind=kind,
                module=self.fn.module,
                qualname=self.fn.qualname,
                file_path=self.fn.file_path,
                line=line,
                reachability=reachability,
                guard_class=guard_class,
                parent_tool=self.parent_tool,
                dominating_guards=tuple(
                    f"{'not ' if g.negated else ''}{g.expr}" for g in self.guards
                ),
            )
        )

    def _handle_assign(self, target: ast.AST, value: ast.expr) -> None:
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            if isinstance(target, ast.Name):
                self.str_env[target.id] = value.value
        elif isinstance(target, ast.Name):
            if _is_readonly_db_call(value):
                self.ro_conns[target.id] = "Pinned"
            elif _is_writable_db_call(value):
                self.ro_conns[target.id] = "Sanitized"
            elif isinstance(value, ast.Name) and value.id in self.ro_conns:
                self.ro_conns[target.id] = self.ro_conns[value.id]
            elif isinstance(value, ast.Name) and value.id in self.override_taint:
                self.override_taint[target.id] = self.override_taint[value.id]
        elif isinstance(target, (ast.Tuple, ast.List)):
            if _is_readonly_db_call(value):
                for elt in target.elts:
                    if isinstance(elt, ast.Name) and elt.id in ("con", "conn", "db", "cursor"):
                        self.ro_conns[elt.id] = "Pinned"
                # Also tag any second element if unpack pattern is `cat_dir, con, owns_db`
                if len(target.elts) >= 2 and isinstance(target.elts[1], ast.Name):
                    self.ro_conns[target.elts[1].id] = "Pinned"
            elif _is_writable_db_call(value):
                for elt in target.elts:
                    if isinstance(elt, ast.Name) and elt.id in ("con", "conn", "db", "cursor"):
                        self.ro_conns[elt.id] = "Sanitized"

    def _inspect_calls_in_stmt(self, stmt: ast.AST) -> None:
        for sub in ast.walk(stmt):
            if not isinstance(sub, ast.Call):
                continue
            cname = _dotted(sub.func)
            if cname in ("require_human_chair", "verify_chair_token") or cname.endswith(
                (".require_human_chair", ".verify_chair_token")
            ):
                self.l3_refusal_checked = True
            # Check SQL execution on read_only=True connection
            if isinstance(sub.func, ast.Attribute) and sub.func.attr in ("execute", "executemany"):
                if isinstance(sub.func.value, ast.Name):
                    conn_name = sub.func.value.id
                    if self.ro_conns.get(conn_name) == "Pinned":
                        sql_expr = sub.args[0] if sub.args else None
                        sql_text = _extract_sql_string(sql_expr, self.str_env) if sql_expr else None
                        if sql_text and _MUTATING_SQL_RE.search(sql_text):
                            if not _has_not_log_mode_guard(self.guards):
                                self.report.taint_findings.append(
                                    TaintFinding(
                                        kind="read_only_write",
                                        severity="error",
                                        module=self.fn.module,
                                        qualname=self.fn.qualname,
                                        file_path=self.fn.file_path,
                                        line=sub.lineno,
                                        sink=f"{conn_name}.{sub.func.attr}",
                                        taint_state="Pinned",
                                        guard_class="none",
                                        message=(
                                            f"Connection {conn_name!r} opened with read_only=True "
                                            f"flows to mutating SQL in {self.fn.qualname} (line {sub.lineno}) "
                                            f"without an explicit `not is_log_mode(...)` guard"
                                        ),
                                    )
                                )

            # Check L3 refusal bypass: caller/wrapper disabling strict_agent_refusal or agent_mode
            if cname in ("resolve_stepback", "transition_escalation", "snooze_stepback_trigger"):
                kw_map = {k.arg: k.value for k in sub.keywords if k.arg is not None}
                if self.fn.surface_kind in ("mcp", "both"):
                    for flag_name in ("strict_agent_refusal", "agent_mode"):
                        if flag_name in kw_map:
                            v = kw_map[flag_name]
                            if isinstance(v, ast.Constant) and v.value is False:
                                self.report.taint_findings.append(
                                    TaintFinding(
                                        kind="l3_refusal_bypass",
                                        severity="error",
                                        module=self.fn.module,
                                        qualname=self.fn.qualname,
                                        file_path=self.fn.file_path,
                                        line=sub.lineno,
                                        sink=cname,
                                        taint_state="Untrusted",
                                        guard_class="invariant",
                                        message=(
                                            f"MCP wrapper {self.fn.qualname} passes {flag_name}=False "
                                            f"to {cname}, bypassing Level 3 agent refusal"
                                        ),
                                    )
                                )
                    if "opened_by_kind" in kw_map:
                        v = kw_map["opened_by_kind"]
                        if isinstance(v, ast.Constant) and v.value in ("human", "chair"):
                            self.report.taint_findings.append(
                                TaintFinding(
                                    kind="l3_refusal_bypass",
                                    severity="error",
                                    module=self.fn.module,
                                    qualname=self.fn.qualname,
                                    file_path=self.fn.file_path,
                                    line=sub.lineno,
                                    sink=cname,
                                    taint_state="Untrusted",
                                    guard_class="invariant",
                                    message=(
                                        f"MCP wrapper {self.fn.qualname} passes opened_by_kind={v.value!r} "
                                        f"to {cname}, spoofing non-agent authority"
                                    ),
                                )
                            )

    def _check_l3_guard_bypass(self, stmt: ast.stmt) -> None:
        """Flag L3 de-escalation/override returns/writes lacking agent-refusal guards."""
        if not self.guards:
            return
        in_l3_branch = any(
            _expr_is_l3_level_eq_3(g.test_node, g.expr) and not g.negated
            for g in self.guards
        )
        uses_override = any(
            _expr_uses_override_ident(g.test_node, g.expr) and not g.negated
            for g in self.guards
        )
        if not (in_l3_branch or uses_override):
            return

        # If inside an L3 branch and returning without an agent-refusal guard on this path
        if in_l3_branch and isinstance(stmt, ast.Return):
            if not _has_l3_refusal_guard(self.guards) and not self.l3_refusal_checked:
                self.report.taint_findings.append(
                    TaintFinding(
                        kind="l3_refusal_bypass",
                        severity="error",
                        module=self.fn.module,
                        qualname=self.fn.qualname,
                        file_path=self.fn.file_path,
                        line=stmt.lineno,
                        sink=_unparse_short(stmt),
                        taint_state="Untrusted",
                        guard_class="invariant",
                        message=(
                            f"Level 3 branch in {self.fn.qualname} (line {stmt.lineno}) returns "
                            f"without an agent-refusal / human-chair verification guard"
                        ),
                    )
                )
        elif uses_override and isinstance(stmt, (ast.Return, ast.Expr)):
            # Explicit `if as_human_chair: return ...` or `if override: ...` without agent check
            if not _has_l3_refusal_guard(self.guards) and not self.l3_refusal_checked:
                # Check whether this is inside a chair verification function that already checks agent_mode
                is_allow_return = isinstance(stmt, ast.Return) and (
                    (isinstance(stmt.value, ast.Constant) and stmt.value.value is True)
                    or (
                        isinstance(stmt.value, ast.Dict)
                        and any(
                            isinstance(k, ast.Constant) and k.value in ("ok", "resolved", "status")
                            for k in stmt.value.keys
                        )
                    )
                )
                if is_allow_return:
                    self.report.taint_findings.append(
                        TaintFinding(
                            kind="l3_refusal_bypass",
                            severity="error",
                            module=self.fn.module,
                            qualname=self.fn.qualname,
                            file_path=self.fn.file_path,
                            line=stmt.lineno,
                            sink=_unparse_short(stmt),
                            taint_state="Untrusted",
                            guard_class="invariant",
                            message=(
                                f"Untrusted override branch in {self.fn.qualname} (line {stmt.lineno}) "
                                f"permits privileged return without verifying agent_mode/chair_token"
                            ),
                        )
                    )

    def walk_block(self, stmts: list[ast.stmt]) -> None:
        pushed_early_negations = 0
        saved_ro = dict(self.ro_conns)
        saved_str = dict(self.str_env)
        saved_l3_checked = self.l3_refusal_checked
        try:
            for stmt in stmts:
                if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
                    self._handle_assign(stmt.targets[0], stmt.value)
                    self._inspect_calls_in_stmt(stmt)
                elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
                    self._handle_assign(stmt.target, stmt.value)
                    self._inspect_calls_in_stmt(stmt)
                elif isinstance(stmt, (ast.Return, ast.Raise)):
                    self._inspect_calls_in_stmt(stmt)
                    self._check_l3_guard_bypass(stmt)
                    reach = _combine_dominating_reachability(self.guards)
                    gclass = _combine_guard_class(self.guards, stmt)
                    suffix = "return" if isinstance(stmt, ast.Return) else "raise"
                    self._emit_codepath(
                        kind="cfg_sink",
                        line=stmt.lineno,
                        suffix=suffix,
                        reachability=reach,
                        guard_class=gclass,
                    )
                elif isinstance(stmt, ast.If):
                    self._inspect_calls_in_stmt(stmt.test)
                    expr_str = _unparse_short(stmt.test)
                    gclass_then = _classify_guard_class(expr_str, stmt.body)
                    reach_then, _ = _evaluate_guard_reachability(
                        stmt.test, False, self.fn, self.fn_env, self.wrapper_envs
                    )
                    pred_then = GuardPredicate(
                        expr=expr_str,
                        negated=False,
                        line=stmt.lineno,
                        guard_class=gclass_then,
                        reachability=reach_then,
                        test_node=stmt.test,
                    )
                    self._emit_codepath(
                        kind="cfg_branch",
                        line=stmt.lineno,
                        suffix=f"if_{_sanitize_id_segment(expr_str)}",
                        reachability=reach_then,
                        guard_class=gclass_then,
                    )

                    branch_ro = dict(self.ro_conns)
                    branch_str = dict(self.str_env)
                    branch_l3 = self.l3_refusal_checked

                    self.guards.append(pred_then)
                    self.walk_block(stmt.body)
                    self.guards.pop()

                    # Restore state before sibling else/continuation
                    self.ro_conns = dict(branch_ro)
                    self.str_env = dict(branch_str)
                    self.l3_refusal_checked = branch_l3

                    if stmt.orelse:
                        gclass_else = _classify_guard_class(expr_str, stmt.orelse)
                        reach_else, _ = _evaluate_guard_reachability(
                            stmt.test, True, self.fn, self.fn_env, self.wrapper_envs
                        )
                        pred_else = GuardPredicate(
                            expr=expr_str,
                            negated=True,
                            line=stmt.orelse[0].lineno,
                            guard_class=gclass_else,
                            reachability=reach_else,
                            test_node=stmt.test,
                        )
                        self.guards.append(pred_else)
                        self.walk_block(stmt.orelse)
                        self.guards.pop()
                        self.ro_conns = dict(branch_ro)
                        self.str_env = dict(branch_str)
                        self.l3_refusal_checked = branch_l3
                    elif _block_always_terminates(stmt.body):
                        # Early return/raise: remaining sibling statements are dominated by `not test`
                        reach_after, _ = _evaluate_guard_reachability(
                            stmt.test, True, self.fn, self.fn_env, self.wrapper_envs
                        )
                        if gclass_then == "invariant" and _has_l3_refusal_guard(
                            [pred_then]
                        ):
                            self.l3_refusal_checked = True
                        self.guards.append(
                            GuardPredicate(
                                expr=expr_str,
                                negated=True,
                                line=stmt.lineno,
                                guard_class=gclass_then,
                                reachability=reach_after,
                                test_node=stmt.test,
                            )
                        )
                        pushed_early_negations += 1
                elif isinstance(stmt, ast.Try):
                    sink_kind = _try_body_sink_kind(stmt.body, self.str_env)
                    self.walk_block(stmt.body)
                    for handler in stmt.handlers:
                        if sink_kind is not None and _handler_swallows(handler):
                            self.report.taint_findings.append(
                                TaintFinding(
                                    kind="swallowed_except",
                                    severity="warning",
                                    module=self.fn.module,
                                    qualname=self.fn.qualname,
                                    file_path=self.fn.file_path,
                                    line=handler.lineno,
                                    sink=sink_kind,
                                    taint_state="Top",
                                    guard_class="invariant" if "invariant" in sink_kind else "none",
                                    message=(
                                        f"Exception handler in {self.fn.qualname} (line {handler.lineno}) "
                                        f"swallows exception around {sink_kind} sink without re-raising"
                                    ),
                                )
                            )
                        self.walk_block(handler.body)
                    self.walk_block(stmt.orelse)
                    self.walk_block(stmt.finalbody)
                elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith)):
                    if isinstance(stmt, (ast.For, ast.AsyncFor)):
                        self._inspect_calls_in_stmt(stmt.iter)
                    elif isinstance(stmt, ast.While):
                        self._inspect_calls_in_stmt(stmt.test)
                    elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                        for item in stmt.items:
                            self._inspect_calls_in_stmt(item.context_expr)
                    self.walk_block(stmt.body)
                    if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)) and stmt.orelse:
                        self.walk_block(stmt.orelse)
                else:
                    self._inspect_calls_in_stmt(stmt)
                    self._check_l3_guard_bypass(stmt)
        finally:
            for _ in range(pushed_early_negations):
                self.guards.pop()
            # Keep parent scope unchanged only when exiting an inner branch (handled by caller);
            # saved_* kept for clarity in future merges.
            _ = (saved_ro, saved_str, saved_l3_checked)


def analyze_cfg_and_taint(
    index: CodebaseIndex,
    lattice: LatticeAnalysisResult,
    *,
    repo_name: str | None = None,
) -> CfgTaintReport:
    """Run targeted CFG guard-tree classification and scoped taint across production modules."""
    report = CfgTaintReport()
    effective_repo = repo_name or index.repo_path.name

    wrapper_and_helper_fqs = {
        c for callees in lattice.wrapper_callees.values() for c in callees
    } | {w_fq for w_fq in lattice.wrapper_callees}
    non_wrapper_called: set[str] = set()
    queue: list[str] = []
    for fn_item in index.functions.values():
        if fn_item.is_test:
            continue
        f_mod = index.modules.get(fn_item.module)
        is_exported = (
            f_mod is not None
            and fn_item.qualname in f_mod.exports
            and fn_item.surface_kind == "internal"
        ) or fn_item.fqname in index.package_exports
        if is_exported:
            non_wrapper_called.add(fn_item.fqname)
            queue.append(fn_item.fqname)
        if fn_item.fqname not in wrapper_and_helper_fqs:
            for c in fn_item.call_sites:
                if c.callee_fqname and c.callee_fqname not in non_wrapper_called:
                    non_wrapper_called.add(c.callee_fqname)
                    queue.append(c.callee_fqname)
    while queue:
        cur_fq = queue.pop(0)
        cur_item = index.functions.get(cur_fq)
        if cur_item is None:
            continue
        for c in cur_item.call_sites:
            if c.callee_fqname and c.callee_fqname not in non_wrapper_called:
                non_wrapper_called.add(c.callee_fqname)
                queue.append(c.callee_fqname)

    wrapper_envs_by_callee: dict[str, list[dict[str, LatticeValue]]] = {}
    for (_w_fq, c_fq), env in lattice.wrapper_envs.items():
        if c_fq in non_wrapper_called:
            continue
        wrapper_envs_by_callee.setdefault(c_fq, []).append(env)

    parent_tool_by_callee: dict[str, str] = {}
    for w_fq, callees in sorted(lattice.wrapper_callees.items()):
        w_fn = index.functions.get(w_fq)
        if w_fn and w_fn.surface_name:
            ptool = f"{effective_repo}/{w_fn.surface_name}"
            for c_fq in callees:
                parent_tool_by_callee.setdefault(c_fq, ptool)

    for fq, fn in sorted(index.functions.items()):
        if fn.is_test:
            continue
        walker = _CfgWalker(
            fn,
            index,
            lattice,
            wrapper_envs_by_callee,
            parent_tool_by_callee,
            effective_repo,
            report,
        )
        walker.walk_block(fn.node.body)

    # Also emit semantic_marker entries from discovered cisternal.codepath() calls
    for mod in sorted(index.modules.values(), key=lambda m: m.module):
        if mod.is_test:
            continue
        for cp_id, fn_fq, lineno, explicit_gc in mod.codepath_markers:
            fn = index.functions.get(fn_fq)
            if fn is None:
                continue
            parent_tool = _resolve_parent_tool(fn, index, lattice, effective_repo)
            gclass: GuardClass
            if explicit_gc == "invariant":
                gclass = "invariant"
            elif explicit_gc == "none":
                gclass = "none"
            elif "refused" in cp_id.lower() or "invariant" in cp_id.lower() or "l3" in cp_id.lower():
                gclass = "invariant"
            else:
                gclass = "none"
            report.codepaths.append(
                CodepathNode(
                    codepath_id=cp_id,
                    kind="semantic_marker",
                    module=mod.module,
                    qualname=fn.qualname,
                    file_path=mod.file_path,
                    line=lineno,
                    reachability="Reachable",
                    guard_class=gclass,
                    parent_tool=parent_tool,
                )
            )

    return report


__all__ = [
    "CfgTaintReport",
    "CodepathNode",
    "GuardClass",
    "GuardPredicate",
    "TaintFinding",
    "TaintState",
    "analyze_cfg_and_taint",
]
