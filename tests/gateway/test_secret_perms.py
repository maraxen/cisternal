"""FR-16: the gateway refuses to start when its config, the tunnel token file or the Engaging key
can be read by group or others. Error text names the path, never the contents."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from cisternal.gateway.config import ConfigError, parse_config
from cisternal.gateway.perms import check_secret_modes, check_startup_secrets, startup_secret_paths
from cisternal.gateway.server import main

SECRET_TEXT = "SECRET-CONTENT-DO-NOT-PRINT-7f3a"


def _write(path: Path, mode: int, text: str = SECRET_TEXT) -> Path:
    path.write_text(text, encoding="utf-8")
    os.chmod(path, mode)
    return path


def _config_text(extra: str = "") -> str:
    return '[server]\nhost = "127.0.0.1"\nport = 8765\n' + extra


@pytest.mark.parametrize("mode", [0o600, 0o400])
def test_owner_only_file_passes(tmp_path: Path, mode: int) -> None:
    path = _write(tmp_path / "token", mode)
    check_secret_modes({"tunnel token file": path})


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o644, 0o666, 0o660])
def test_group_or_other_readable_file_is_refused(tmp_path: Path, mode: int) -> None:
    path = _write(tmp_path / "key", mode)
    with pytest.raises(ConfigError) as info:
        check_secret_modes({"Engaging key": path})
    message = str(info.value)
    assert str(path) in message
    assert "Engaging key" in message
    assert SECRET_TEXT not in message


def test_missing_file_is_refused_and_named(tmp_path: Path) -> None:
    missing = tmp_path / "no-such-token"
    with pytest.raises(ConfigError) as info:
        check_secret_modes({"tunnel token file": missing})
    assert str(missing) in str(info.value)


def test_symlink_to_a_loose_file_is_refused(tmp_path: Path) -> None:
    target = _write(tmp_path / "real-token", 0o644)
    link = tmp_path / "link-token"
    os.symlink(target, link)
    with pytest.raises(ConfigError) as info:
        check_secret_modes({"tunnel token file": link})
    assert SECRET_TEXT not in str(info.value)


def test_symlink_to_an_owner_only_file_passes(tmp_path: Path) -> None:
    target = _write(tmp_path / "real-token", 0o600)
    link = tmp_path / "link-token"
    os.symlink(target, link)
    check_secret_modes({"tunnel token file": link})


def test_directory_in_place_of_a_secret_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not a regular file"):
        check_secret_modes({"Engaging key": tmp_path})


def test_start_up_paths_come_from_config(tmp_path: Path) -> None:
    config_path = _write(tmp_path / "gateway.toml", 0o600, _config_text())
    token = tmp_path / "tunnel-token"
    key = tmp_path / "engaging_titanix"
    config = parse_config(
        {
            "server": {"host": "127.0.0.1", "port": 8765},
            "secrets": {"tunnel_token": str(token), "engaging_key": str(key)},
        }
    )
    assert startup_secret_paths(config_path, config) == {
        "gateway config": config_path,
        "tunnel token file": token,
        "Engaging key": key,
    }


def test_unlisted_secrets_are_not_checked(tmp_path: Path) -> None:
    config_path = _write(tmp_path / "gateway.toml", 0o600, _config_text())
    config = parse_config({"server": {"host": "127.0.0.1", "port": 8765}})
    assert startup_secret_paths(config_path, config) == {"gateway config": config_path}


def test_relative_secret_path_is_refused_by_the_config_parser() -> None:
    with pytest.raises(ConfigError, match="absolute"):
        parse_config(
            {
                "server": {"host": "127.0.0.1", "port": 8765},
                "secrets": {"tunnel_token": "relative/token"},
            }
        )


def test_loose_config_file_stops_start_up(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    config_path = _write(tmp_path / "gateway.toml", 0o644, _config_text())
    assert main(["serve", "--config", str(config_path)]) == 2
    err = capsys.readouterr().err
    assert str(config_path) in err
    assert "group or others" in err


def test_loose_token_file_stops_start_up(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    token = _write(tmp_path / "tunnel-token", 0o640)
    config_path = _write(
        tmp_path / "gateway.toml",
        0o600,
        _config_text(f'\n[secrets]\ntunnel_token = "{token}"\n'),
    )
    assert main(["serve", "--config", str(config_path)]) == 2
    err = capsys.readouterr().err
    assert str(token) in err
    assert SECRET_TEXT not in err


def test_unlisted_secret_keys_are_logged_as_warnings(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    token = _write(tmp_path / "tunnel-token", 0o600)
    config_path = _write(tmp_path / "gateway.toml", 0o600, _config_text())
    config = parse_config(
        {
            "server": {"host": "127.0.0.1", "port": 8765},
            "secrets": {"tunnel_token": str(token)},
        }
    )
    with caplog.at_level("WARNING", logger="cisternal.gateway.perms"):
        check_startup_secrets(config_path, config)
    messages = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(messages) == 1
    assert "engaging_key" in messages[0]
    assert "tunnel_token" not in messages[0]


def test_empty_secrets_table_warns_for_both_keys(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config_path = _write(tmp_path / "gateway.toml", 0o600, _config_text())
    config = parse_config({"server": {"host": "127.0.0.1", "port": 8765}})
    with caplog.at_level("WARNING", logger="cisternal.gateway.perms"):
        check_startup_secrets(config_path, config)
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "tunnel_token" in text and "engaging_key" in text


def test_check_startup_secrets_passes_for_owner_only_files(tmp_path: Path) -> None:
    token = _write(tmp_path / "tunnel-token", 0o600)
    config_path = _write(tmp_path / "gateway.toml", 0o600, _config_text())
    config = parse_config(
        {
            "server": {"host": "127.0.0.1", "port": 8765},
            "secrets": {"tunnel_token": str(token)},
        }
    )
    check_startup_secrets(config_path, config)
