"""FR-16: the two systemd user units ship in the package, restart always, and never carry the
tunnel token in argv or the environment. ``systemd-analyze verify`` runs when systemd is present."""

from __future__ import annotations

import re
import shutil
import subprocess
import tomllib
from importlib import resources
from pathlib import Path

import pytest

GATEWAY_UNIT = "cisternal-gateway.service"
TUNNEL_UNIT = "cloudflared-tools.service"
UNITS = (GATEWAY_UNIT, TUNNEL_UNIT)
REPO_ROOT = Path(__file__).resolve().parents[2]

# A token-like literal: a JWT-style prefix, or a long run of base64-ish characters.
TOKEN_LIKE = re.compile(r"eyJ[A-Za-z0-9_-]{8,}|[A-Za-z0-9+/_=-]{40,}")


def _unit_text(name: str) -> str:
    return resources.files("cisternal.gateway").joinpath("units", name).read_text(encoding="utf-8")


def _parse_unit(text: str) -> dict[str, dict[str, list[str]]]:
    """A small reader for systemd's INI syntax: sections of repeatable key=value lines."""
    sections: dict[str, dict[str, list[str]]] = {}
    current: dict[str, list[str]] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1], {})
            continue
        key, sep, value = line.partition("=")
        assert sep, f"not a key=value line: {line!r}"
        assert current is not None, f"key outside a section: {line!r}"
        current.setdefault(key.strip(), []).append(value.strip())
    return sections


def _values(unit: dict[str, dict[str, list[str]]], section: str, key: str) -> list[str]:
    return unit.get(section, {}).get(key, [])


@pytest.mark.parametrize("name", UNITS)
def test_unit_is_packaged_and_findable(name: str) -> None:
    assert resources.files("cisternal.gateway").joinpath("units", name).is_file()


def test_pyproject_ships_the_profile_and_units() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    patterns = pyproject["tool"]["setuptools"]["package-data"]["cisternal.gateway"]
    assert "profiles/*.toml" in patterns
    assert "units/*.service" in patterns


@pytest.mark.parametrize("name", UNITS)
def test_restart_always(name: str) -> None:
    unit = _parse_unit(_unit_text(name))
    assert _values(unit, "Service", "Restart") == ["always"]


def test_gateway_unit_does_not_loop_on_a_config_error() -> None:
    # A config error exits 2 (server.py main). Restart=always would retry every few seconds, so
    # exit status 2 is excluded from restarts. The runbook says how to start the unit again.
    unit = _parse_unit(_unit_text(GATEWAY_UNIT))
    assert _values(unit, "Service", "RestartPreventExitStatus") == ["2"]


def test_gateway_unit_runs_serve_with_the_config_path() -> None:
    unit = _parse_unit(_unit_text(GATEWAY_UNIT))
    (exec_start,) = _values(unit, "Service", "ExecStart")
    assert " serve " in exec_start
    assert "--config" in exec_start
    assert "gateway.toml" in exec_start


def test_gateway_unit_sets_a_path_that_finds_user_tools() -> None:
    # The child myxcel is started by name, and a user manager's default PATH lacks ~/.local/bin.
    unit = _parse_unit(_unit_text(GATEWAY_UNIT))
    (path_env,) = _values(unit, "Service", "Environment")
    assert path_env.startswith("PATH=")
    entries = path_env[len("PATH=") :].split(":")
    assert entries[0] == "%h/.local/bin"
    assert "/usr/bin" in entries


def test_tunnel_unit_loads_the_token_as_a_credential() -> None:
    unit = _parse_unit(_unit_text(TUNNEL_UNIT))
    assert _values(unit, "Service", "LoadCredential") == [
        "tunnel-token:%h/.config/cisternal-gateway/tunnel-token"
    ]
    (exec_start,) = _values(unit, "Service", "ExecStart")
    assert "--token-file" in exec_start
    assert "${CREDENTIALS_DIRECTORY}/tunnel-token" in exec_start


@pytest.mark.parametrize("name", UNITS)
def test_no_token_in_environment_or_argv(name: str) -> None:
    unit = _parse_unit(_unit_text(name))
    for section in unit.values():
        for key in ("Environment", "EnvironmentFile", "PassEnvironment"):
            for value in section.get(key, []):
                assert "token" not in value.lower(), (name, key)
    for exec_key in ("ExecStart", "ExecStartPre", "ExecStartPost", "ExecReload"):
        for value in _values(unit, "Service", exec_key):
            assert not re.search(r"--token(\s|=)", value), (name, exec_key)
            assert "tunnel-token" not in value or "--token-file" in value, (name, exec_key)


@pytest.mark.parametrize("name", UNITS)
def test_no_token_like_literal_anywhere_in_the_unit(name: str) -> None:
    text = _unit_text(name)
    assert TOKEN_LIKE.search(text) is None, name


@pytest.mark.parametrize("name", UNITS)
def test_unit_does_not_expose_the_gateway_to_the_network(name: str) -> None:
    # Nothing binds a port here: the gateway listens on its socket or 127.0.0.1 (FR-1).
    text = _unit_text(name)
    assert "0.0.0.0" not in text and "::" not in text


def _verify_copy(name: str, directory: Path) -> Path:
    """A copy of the unit whose binary paths point at an existing binary.

    The real %h/.local/bin binaries are installed by the runbook, not in this checkout, so
    ``systemd-analyze verify`` would fail on a missing ExecStart for reasons unrelated to the unit.
    """
    text = _unit_text(name).replace("%h/.local/bin/", "/bin/")
    text = text.replace("/bin/cisternal-gateway", "/bin/true")
    text = text.replace("/bin/cloudflared", "/bin/true")
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize("name", UNITS)
def test_systemd_analyze_verify(name: str, tmp_path: Path) -> None:
    analyzer = shutil.which("systemd-analyze")
    if analyzer is None:
        pytest.skip("systemd-analyze is not installed here")
    unit_path = _verify_copy(name, tmp_path)
    result = subprocess.run(
        [analyzer, "--user", "verify", str(unit_path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    output = result.stdout + result.stderr
    if result.returncode != 0 and re.search(
        r"Failed to connect|Operation not permitted|Permission denied|Failed to create", output
    ):
        pytest.skip(f"systemd-analyze cannot run in this sandbox: {output.strip()[:200]}")
    assert result.returncode == 0, output
