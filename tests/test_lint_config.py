"""Tests for shared canonical ruff/ty baseline enforcement (`cisternal.lint_config`)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from cisternal.lint_config import (
    check_pyproject_lint_config,
    load_lint_baseline,
    render_canonical_snippet,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_load_lint_baseline_matches_canonical_values() -> None:
    baseline = load_lint_baseline()
    assert baseline.schema_version == 1
    assert baseline.ruff_target_version == "py313"
    assert baseline.ruff_line_length == 100
    assert set(baseline.required_rules) == {"E4", "E7", "E9", "F", "S110"}
    assert set(baseline.forbidden_ignores) == {"S110", "E722", "F"}
    assert baseline.ty_python_version == "3.13"
    assert baseline.ty_required_includes == ("src/**/*.py",)


def test_cisternal_own_pyproject_passes_baseline() -> None:
    res = check_pyproject_lint_config(REPO_ROOT / "pyproject.toml")
    assert res.ok, res.format_text()


def test_compliant_extend_select_and_explicit_superset_pass(tmp_path: Path) -> None:
    extend_toml = tmp_path / "extend.toml"
    extend_toml.write_text(
        '[tool.ruff]\nline-length = 100\ntarget-version = "py313"\n'
        '[tool.ruff.lint]\nextend-select = ["S110"]\n'
        '[tool.ty.environment]\npython-version = "3.13"\n'
        '[tool.ty.src]\ninclude = ["src/**/*.py", "agent_assets/hooks/**/*.py"]\n',
        encoding="utf-8",
    )
    assert check_pyproject_lint_config(extend_toml).ok

    superset_toml = tmp_path / "superset.toml"
    superset_toml.write_text(
        '[tool.ruff]\nline-length = 100\ntarget-version = "py313"\n'
        '[tool.ruff.lint]\nselect = ["E", "F", "W", "I", "UP", "ARG", "SIM", "S110"]\n'
        'ignore = ["E501"]\n'
        '[tool.ty.environment]\npython-version = "3.13"\n'
        '[tool.ty.src]\ninclude = ["src/**/*.py"]\n',
        encoding="utf-8",
    )
    assert check_pyproject_lint_config(superset_toml).ok


def test_prefix_s_covers_s110_but_sim_does_not(tmp_path: Path) -> None:
    sim_only = tmp_path / "sim.toml"
    sim_only.write_text(
        '[tool.ruff]\nline-length = 100\ntarget-version = "py313"\n'
        '[tool.ruff.lint]\nextend-select = ["SIM"]\n'
        '[tool.ty.environment]\npython-version = "3.13"\n'
        '[tool.ty.src]\ninclude = ["src/**/*.py"]\n',
        encoding="utf-8",
    )
    res_sim = check_pyproject_lint_config(sim_only)
    assert not res_sim.ok
    assert any(f.code == "RUFF-MISSING-RULES" for f in res_sim.findings)

    s_family = tmp_path / "s_family.toml"
    s_family.write_text(
        '[tool.ruff]\nline-length = 100\ntarget-version = "py313"\n'
        '[tool.ruff.lint]\nextend-select = ["S"]\n'
        '[tool.ty.environment]\npython-version = "3.13"\n'
        '[tool.ty.src]\ninclude = ["src/**/*.py"]\n',
        encoding="utf-8",
    )
    assert check_pyproject_lint_config(s_family).ok


def test_drift_detection_catches_all_violations(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text(
        '[tool.ruff]\nline-length = 88\ntarget-version = "py311"\n'
        '[tool.ruff.lint]\nselect = ["E", "I"]\nignore = ["S110", "E7", "F"]\n'
        '[tool.ty.environment]\npython-version = "3.11"\n'
        '[tool.ty.src]\ninclude = ["other/**/*.py"]\n',
        encoding="utf-8",
    )
    res = check_pyproject_lint_config(bad)
    assert not res.ok
    codes = {f.code for f in res.findings}
    assert {
        "RUFF-TARGET",
        "RUFF-LINE-LENGTH",
        "RUFF-MISSING-RULES",
        "RUFF-FORBIDDEN-IGNORE",
        "TY-PYTHON-VERSION",
        "TY-SRC-INCLUDE",
    } <= codes


def test_missing_and_invalid_toml_return_error(tmp_path: Path) -> None:
    missing = check_pyproject_lint_config(tmp_path / "missing.toml")
    assert not missing.ok
    assert missing.error is not None

    invalid_path = tmp_path / "broken.toml"
    invalid_path.write_text("[tool.ruff\n", encoding="utf-8")
    invalid = check_pyproject_lint_config(invalid_path)
    assert not invalid.ok
    assert invalid.error is not None and "invalid TOML" in invalid.error


def test_render_canonical_snippet_is_compliant(tmp_path: Path) -> None:
    snippet = render_canonical_snippet()
    toml_path = tmp_path / "pyproject.toml"
    toml_path.write_text(snippet, encoding="utf-8")
    res = check_pyproject_lint_config(toml_path)
    assert res.ok, res.format_text()


def test_cli_check_and_show_and_fastmcp_free(tmp_path: Path) -> None:
    # fastmcp-free check: importing cisternal.cli and cisternal.lint_config must not import fastmcp
    proc_import = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, cisternal.cli, cisternal.lint_config; "
                "assert 'fastmcp' not in sys.modules, list(sys.modules)"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_import.returncode == 0, proc_import.stderr

    proc_ok = subprocess.run(
        [
            sys.executable,
            "-m",
            "cisternal.cli",
            "lint-config",
            "check",
            str(REPO_ROOT / "pyproject.toml"),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr
    assert json.loads(proc_ok.stdout)["ok"] is True

    bad = tmp_path / "pyproject.toml"
    bad.write_text('[tool.ruff]\ntarget-version = "py311"\n', encoding="utf-8")
    proc_drift = subprocess.run(
        [
            sys.executable,
            "-m",
            "cisternal.cli",
            "lint-config",
            "check",
            str(bad),
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_drift.returncode == 1
    assert json.loads(proc_drift.stdout)["ok"] is False

    proc_missing = subprocess.run(
        [
            sys.executable,
            "-m",
            "cisternal.cli",
            "lint-config",
            "check",
            str(tmp_path / "nope.toml"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_missing.returncode == 2

    proc_show = subprocess.run(
        [sys.executable, "-m", "cisternal.cli", "lint-config", "show"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_show.returncode == 0
    assert "[tool.ruff]" in proc_show.stdout
    assert 'target-version = "py313"' in proc_show.stdout
