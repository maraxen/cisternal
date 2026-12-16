"""S3: the gateway refuses to start when a private fastmcp or mcp member it reads is missing, and
the core dependency is not tightened (the bounds sit in the ``gateway`` extra)."""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from cisternal.gateway import server
from cisternal.gateway.compat import (
    GATEWAY_EXTRA_BOUNDS,
    PRIVATE_CHECKS,
    missing_private_members,
    require_private_api,
)
from cisternal.gateway.config import ConfigError

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_private_members_are_present_in_this_environment() -> None:
    assert missing_private_members() == []
    require_private_api()


def test_missing_member_refuses_to_start_and_names_it() -> None:
    def renamed_away() -> str | None:
        return "fastmcp StdioTransport._connect_task"

    with pytest.raises(ConfigError) as info:
        require_private_api([renamed_away, *PRIVATE_CHECKS])
    message = str(info.value)
    assert "refusing to start" in message
    assert "fastmcp StdioTransport._connect_task" in message
    assert GATEWAY_EXTRA_BOUNDS in message


def test_main_refuses_to_start_when_the_private_api_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    config_path = tmp_path / "gateway.toml"
    config_path.write_text('[server]\nhost = "127.0.0.1"\nport = 8765\n', encoding="utf-8")
    config_path.chmod(0o600)

    def refuse() -> None:
        raise ConfigError("refusing to start: test member missing")

    monkeypatch.setattr(server, "require_private_api", refuse)
    assert server.main(["serve", "--config", str(config_path)]) == 2
    assert "refusing to start" in capsys.readouterr().err


def test_core_fastmcp_dependency_is_not_tightened_and_the_extra_is_bounded() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    core = pyproject["project"]["dependencies"]
    assert "fastmcp>=4" in core, "other projects depend on the core fastmcp>=4 bound"
    extra = pyproject["project"]["optional-dependencies"]["gateway"]
    assert "fastmcp>=4.0.10,<4.1" in extra
    assert any(dep.startswith("mcp>=2.2.0") and "<2.3" in dep for dep in extra)
