"""Tests for stdlib-only cisternal.layered_setting (261211 §3.1 #1, V5)."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from cisternal.layered_setting import LayeredSettingError, ResolvedSetting, resolve_setting


def test_layered_setting_is_stdlib_only() -> None:
    src_path = Path(__file__).resolve().parents[1] / "src" / "cisternal" / "layered_setting.py"
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    stdlib = sys.stdlib_module_names | {"__future__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                assert a.name.split(".", 1)[0] in stdlib
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".", 1)[0] in stdlib


def test_precedence_all_five_layers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    sub = repo / "nested" / "dir"
    sub.mkdir(parents=True)
    pyproj = repo / "pyproject.toml"
    pyproj.write_text('[tool.demo]\nmy_key = "from-pyproj"\n', encoding="utf-8")

    xdg_dir = tmp_path / "xdg"
    cfg_dir = xdg_dir / "demo"
    cfg_dir.mkdir(parents=True)
    cfg = cfg_dir / "config.toml"
    cfg.write_text('my_user_key = "from-user"\n', encoding="utf-8")

    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_dir))
    monkeypatch.setenv("DEMO_VAR", "from-env")

    # 1. arg beats env, pyproject, user_config, default
    r1 = resolve_setting(
        "demo",
        "my_setting",
        arg="from-arg",
        env_var="DEMO_VAR",
        pyproject_key="my_key",
        user_config_key="my_user_key",
        start=sub,
        default="from-default",
    )
    assert r1 == ResolvedSetting(value="from-arg", layer="arg", source_path=None, base_dir=None)

    # 2. env beats pyproject, user_config, default
    r2 = resolve_setting(
        "demo",
        "my_setting",
        env_var="DEMO_VAR",
        pyproject_key="my_key",
        user_config_key="my_user_key",
        start=sub,
        default="from-default",
    )
    assert r2 == ResolvedSetting(value="from-env", layer="env", source_path=None, base_dir=None)

    # Disabled env value resolves to (None, "env") without falling through
    monkeypatch.setenv("DEMO_VAR", "none")
    r_dis = resolve_setting(
        "demo",
        "my_setting",
        env_var="DEMO_VAR",
        pyproject_key="my_key",
        user_config_key="my_user_key",
        start=sub,
        default="from-default",
    )
    assert r_dis == ResolvedSetting(value=None, layer="env", source_path=None, base_dir=None)

    # 3. pyproject beats user_config and default, capturing base_dir
    monkeypatch.delenv("DEMO_VAR")
    r3 = resolve_setting(
        "demo",
        "my_setting",
        env_var="DEMO_VAR",
        pyproject_key="my_key",
        user_config_key="my_user_key",
        start=sub,
        default="from-default",
    )
    assert r3 == ResolvedSetting(
        value="from-pyproj",
        layer="pyproject",
        source_path=pyproj.resolve(),
        base_dir=repo.resolve(),
    )

    # 4. user_config beats default, capturing base_dir
    pyproj.unlink()
    r4 = resolve_setting(
        "demo",
        "my_setting",
        env_var="DEMO_VAR",
        pyproject_key="my_key",
        user_config_key="my_user_key",
        start=sub,
        default="from-default",
    )
    assert r4 == ResolvedSetting(
        value="from-user",
        layer="user_config",
        source_path=cfg,
        base_dir=cfg_dir,
    )

    # 5. user_config_key=None enforces repo-determinism (skips XDG even when malformed)
    cfg.write_text("not = [valid toml", encoding="utf-8")
    r5 = resolve_setting(
        "demo",
        "my_setting",
        pyproject_key="my_key",
        user_config_key=None,
        start=sub,
        default="from-default",
    )
    assert r5 == ResolvedSetting(value="from-default", layer="default", source_path=None, base_dir=None)

    # 6. None default -> layer="off"
    r6 = resolve_setting("demo", "my_setting", user_config_key=None, start=sub)
    assert r6 == ResolvedSetting(value=None, layer="off", source_path=None, base_dir=None)


def test_user_config_tool_table_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    xdg = tmp_path / "xdg"
    cfg_dir = xdg / "demo"
    cfg_dir.mkdir(parents=True)
    cfg = cfg_dir / "config.toml"
    cfg.write_text('[tool.demo]\nnested_k = 42\n', encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

    res = resolve_setting("demo", "nested_k", user_config_key="nested_k", start=tmp_path)
    assert res == ResolvedSetting(value=42, layer="user_config", source_path=cfg, base_dir=cfg_dir)


def test_malformed_toml_policies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    xdg = tmp_path / "xdg"
    (xdg / "demo").mkdir(parents=True)
    (xdg / "demo" / "config.toml").write_text("broken = [", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

    pyproj = tmp_path / "pyproject.toml"
    pyproj.write_text("not_toml = [", encoding="utf-8")

    # Raise (default) names both the setting and the file
    with pytest.raises(LayeredSettingError, match="pyproject.toml"):
        resolve_setting("demo", "my_setting", pyproject_key="k", start=tmp_path)

    # warn & ignore fall through cleanly
    res_ignore = resolve_setting(
        "demo",
        "my_setting",
        pyproject_key="k",
        user_config_key="k",
        start=tmp_path,
        default="fallback",
        on_malformed="ignore",
    )
    assert res_ignore == ResolvedSetting(value="fallback", layer="default")

    with caplog.at_level(logging.WARNING, logger="cisternal.layered_setting"):
        res_warn = resolve_setting(
            "demo",
            "my_setting",
            pyproject_key="k",
            user_config_key="k",
            start=tmp_path,
            default="fallback",
            on_malformed="warn",
        )
    assert res_warn == ResolvedSetting(value="fallback", layer="default")
    assert any("malformed" in rec.message and "my_setting" in rec.message for rec in caplog.records)

    # Higher layer winning does NOT inspect malformed lower file
    assert (
        resolve_setting(
            "demo",
            "my_setting",
            arg="explicit",
            pyproject_key="k",
            start=tmp_path,
            on_malformed="raise",
        ).value
        == "explicit"
    )


def test_invalid_inputs() -> None:
    with pytest.raises(ValueError, match="consumer"):
        resolve_setting("", "k")
    with pytest.raises(ValueError, match="on_malformed"):
        resolve_setting("demo", "k", on_malformed="bogus")  # type: ignore[arg-type]
