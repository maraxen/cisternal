"""FR-14 and FR-15 (Task 6): the shipped myxcel profile serves exactly the four phase-1 tools.

The profile is a fragment, so each test composes it with placeholder [server], [access] and
[secrets] tables and parses it with the real loader. Nothing here starts myxcel or touches ssh.
"""

from __future__ import annotations

import copy
import tomllib
from fnmatch import fnmatchcase
from importlib import resources
from typing import Any

import pytest

from cisternal.gateway.args import ArgumentRefused, check_arguments
from cisternal.gateway.config import ConfigError, GatewayConfig, parse_config, require_access
from cisternal.gateway.deny import DENIED_TOOL_GLOBS, DENIED_TOOL_NAMES

PROFILE_NAME = "myxcel.toml"
EXPECTED = {
    "myxcel_cluster_status": "read",
    "myxcel_maintenance_schedule": "read",
    "myxcel_queue": "cluster_read",
    "myxcel_job_status": "cluster_read",
}


def _profile_text() -> str:
    return (
        resources.files("cisternal.gateway")
        .joinpath("profiles", PROFILE_NAME)
        .read_text(encoding="utf-8")
    )


def _fragment() -> dict[str, Any]:
    return tomllib.loads(_profile_text())


def _with_placeholders(fragment: dict[str, Any]) -> dict[str, Any]:
    """Owner values are placeholders on purpose. Nothing here is a real account or domain."""
    data = copy.deepcopy(fragment)
    data["server"] = {"socket_path": "/PLACEHOLDER/cisternal-gateway/gateway.sock"}
    data["access"] = {
        "team_domain": "PLACEHOLDER-TEAM.cloudflareaccess.com",
        "audience": "PLACEHOLDER_AUDIENCE_TAG",
        "allowed_emails": ["owner@example.invalid"],
    }
    data["server"]["hostname"] = "tools.praxia.systems"
    return data


def _config() -> GatewayConfig:
    return parse_config(_with_placeholders(_fragment()))


def _tool_args(served: str) -> dict[str, Any]:
    plugin, tool = _config().served_names()[served]
    return tool.args


def _check(served: str, arguments: dict[str, Any]) -> None:
    config = _config()
    _plugin, tool = config.served_names()[served]
    check_arguments(tool.args, arguments, config.remotes)


def test_profile_parses_once_placeholders_are_present() -> None:
    config = _config()
    require_access(config)  # the owner-supplied values are all there
    assert config.remotes == ("engaging",)
    assert [p.name for p in config.plugins] == ["myxcel"]


def test_profile_serves_exactly_the_four_phase_one_tools() -> None:
    served = _config().served_names()
    assert set(served) == set(EXPECTED)
    for name, risk in EXPECTED.items():
        assert served[name][1].risk == risk, name


def test_profile_command_and_minimum_version() -> None:
    (plugin,) = _config().plugins
    assert plugin.command == "myxcel"
    assert plugin.args == ("serve", "--remote-mode")
    assert plugin.min_version == "0.4.0"


def test_remote_and_slurm_schemas() -> None:
    args = _tool_args("myxcel_job_status")
    assert set(args) == {"remote", "slurm_id", "include_tasks"}
    assert args["remote"].remote and args["remote"].required
    assert args["slurm_id"].pattern is not None
    assert args["slurm_id"].pattern.pattern == "^[0-9]{1,10}$"
    assert args["slurm_id"].required
    assert args["include_tasks"].type == "boolean"
    assert not args["include_tasks"].required


@pytest.mark.parametrize("slurm_id", ["1", "12345", "1234567890"])
def test_job_status_accepts_plain_digit_ids(slurm_id: str) -> None:
    _check("myxcel_job_status", {"remote": "engaging", "slurm_id": slurm_id})


@pytest.mark.parametrize(
    "slurm_id",
    [
        "123_4",  # int("123_4") == 1234 in Python (N2)
        "1_000",
        " 12",
        "12\n",  # re.fullmatch, so a trailing newline is refused too
        "12345678901",  # eleven digits
        "",
        "12a",
        "../12",
    ],
)
def test_job_status_refuses_non_plain_ids(slurm_id: str) -> None:
    with pytest.raises(ArgumentRefused):
        _check("myxcel_job_status", {"remote": "engaging", "slurm_id": slurm_id})


def test_job_status_refuses_missing_and_unknown_arguments() -> None:
    with pytest.raises(ArgumentRefused, match="required"):
        _check("myxcel_job_status", {"remote": "engaging"})
    with pytest.raises(ArgumentRefused, match="unknown"):
        _check("myxcel_job_status", {"remote": "engaging", "slurm_id": "1", "force": True})


def test_include_tasks_must_be_a_boolean() -> None:
    _check("myxcel_job_status", {"remote": "engaging", "slurm_id": "1", "include_tasks": True})
    with pytest.raises(ArgumentRefused):
        _check("myxcel_job_status", {"remote": "engaging", "slurm_id": "1", "include_tasks": "yes"})


@pytest.mark.parametrize("served", ["myxcel_cluster_status", "myxcel_queue", "myxcel_job_status"])
def test_remote_must_be_a_configured_remote(served: str) -> None:
    base: dict[str, Any] = {"remote": "engaging"}
    if served == "myxcel_job_status":
        base["slurm_id"] = "1"
    _check(served, base)
    with pytest.raises(ArgumentRefused):
        _check(served, {**base, "remote": "titanix-other"})
    with pytest.raises(ArgumentRefused):
        _check(served, {**base, "remote": "../engaging"})


def test_cluster_status_and_queue_require_remote() -> None:
    for served in ("myxcel_cluster_status", "myxcel_queue"):
        with pytest.raises(ArgumentRefused, match="required"):
            _check(served, {})


def test_maintenance_schedule_takes_no_arguments() -> None:
    _check("myxcel_maintenance_schedule", {})
    with pytest.raises(ArgumentRefused, match="unknown"):
        _check("myxcel_maintenance_schedule", {"remote": "engaging"})


def test_profile_lists_no_denied_tool() -> None:
    raw_names = {tool["name"] for tool in _fragment()["plugins"][0]["tools"]}
    assert raw_names == {"cluster_status", "maintenance_schedule", "queue", "job_status"}
    assert not (raw_names & DENIED_TOOL_NAMES)
    assert all(not any(fnmatchcase(name, glob) for glob in DENIED_TOOL_GLOBS) for name in raw_names)


@pytest.mark.parametrize(
    "denied",
    ["reconnect", "mount_project", "rsync_pull", "warmify_env", "snapshot_list", "cancel_job"],
)
def test_adding_a_denied_tool_to_the_profile_is_refused(denied: str) -> None:
    data = _with_placeholders(_fragment())
    data["plugins"][0]["tools"].append({"name": denied, "risk": "read"})
    with pytest.raises(ConfigError, match="refused"):
        parse_config(data)


def test_adding_a_write_class_tool_is_refused() -> None:
    data = _with_placeholders(_fragment())
    data["plugins"][0]["tools"].append({"name": "submit_job", "risk": "cluster_write"})
    with pytest.raises(ConfigError, match="above the phase-1 limit"):
        parse_config(data)


def test_min_version_must_look_like_a_version() -> None:
    data = _with_placeholders(_fragment())
    data["plugins"][0]["min_version"] = "0.4"
    with pytest.raises(ConfigError, match="min_version"):
        parse_config(data)
