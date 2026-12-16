"""Gateway config: parsing and load-time refusals (FR-1, FR-3, FR-4). No fastmcp import here.

A config that fails any check raises ``ConfigError`` before the gateway starts, so a bad file can
never serve a denied tool or a write-class risk.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from cisternal.gateway.deny import ALLOWED_RISK_CLASSES, KNOWN_RISK_CLASSES, denied_reason

LOOPBACK_HOST = "127.0.0.1"
# AF_UNIX paths are limited to about 108 bytes; keep a safety margin.
MAX_SOCKET_PATH_BYTES = 103

_PLUGIN_NAME = re.compile(r"[a-z][a-z0-9]*")
_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_TOOL_NAME = re.compile(r"[a-z][a-z0-9_]*")
_REMOTE_NAME = re.compile(r"[A-Za-z0-9_-]+")
_ARG_NAME = re.compile(r"[a-z][a-z0-9_]*")
ARG_TYPES: frozenset[str] = frozenset({"string", "integer", "boolean"})


class ConfigError(ValueError):
    """The gateway config is malformed or lists something the gateway must refuse."""


@dataclass(frozen=True)
class ArgSpec:
    """One argument a served tool accepts. Unknown arguments are refused."""

    name: str
    type: str
    required: bool = False
    pattern: re.Pattern[str] | None = None
    enum: tuple[str, ...] | None = None
    remote: bool = False  # value must be one of the top-level ``remotes``


@dataclass(frozen=True)
class ToolSpec:
    """A child tool the gateway serves, with its risk class and argument schema."""

    name: str
    risk: str
    args: Mapping[str, ArgSpec] = field(default_factory=dict)


@dataclass(frozen=True)
class PluginSpec:
    """A plugin's stdio MCP server, started as a child process (FR-3)."""

    name: str
    command: str
    args: tuple[str, ...]
    env: Mapping[str, str]
    tools: tuple[ToolSpec, ...]
    # Minimum version of the plugin the profile was written for. Recorded for the owner and the
    # runbook; the gateway does not enforce it at start-up (Task 6).
    min_version: str | None = None


@dataclass(frozen=True)
class SecretsSpec:
    """Secret files the gateway checks at start-up (FR-16). Each is optional; a listed path must
    be absolute. Only the mode is checked, never the contents."""

    tunnel_token: Path | None = None
    engaging_key: Path | None = None


@dataclass(frozen=True)
class AccessSpec:
    """Cloudflare Access settings, checked by ``parse_config`` and ``require_access`` (FR-2).

    ``allowed_emails`` entries are lower-cased. ``team_domain`` is the bare team domain, so the
    issuer is ``https://<team_domain>``.
    """

    team_domain: str | None = None
    audience: str | None = None
    policy_ids: tuple[str, ...] = ()
    allowed_emails: tuple[str, ...] = ()


@dataclass(frozen=True)
class ServerSpec:
    """Where the gateway listens: a unix socket, or 127.0.0.1 only (FR-1)."""

    socket_path: Path | None
    host: str | None
    port: int | None
    hostname: str | None = None


@dataclass(frozen=True)
class AuditSpec:
    """Where the audit log goes. ``path`` None means the env var or the default decides (FR-5)."""

    path: Path | None = None


@dataclass(frozen=True)
class LimitsSpec:
    """Concurrency caps (FR-6) and the per-call timeout (S2).

    ``call_timeout_s`` bounds one child call. A wedged child is not dead, so without it a slot
    would stay taken until a restart.
    """

    max_in_flight: int = 4
    cluster_read_per_plugin: int = 1
    call_timeout_s: int = 90


@dataclass(frozen=True)
class GatewayConfig:
    server: ServerSpec
    access: AccessSpec
    remotes: tuple[str, ...]
    plugins: tuple[PluginSpec, ...]
    audit: AuditSpec = field(default_factory=AuditSpec)
    limits: LimitsSpec = field(default_factory=LimitsSpec)
    secrets: SecretsSpec = field(default_factory=SecretsSpec)

    def served_names(self) -> dict[str, tuple[PluginSpec, ToolSpec]]:
        """Map each served (prefixed) tool name to its plugin and tool spec."""
        served: dict[str, tuple[PluginSpec, ToolSpec]] = {}
        for plugin in self.plugins:
            for tool in plugin.tools:
                served[f"{plugin.name}_{tool.name}"] = (plugin, tool)
        return served


def load_config(path: Path) -> GatewayConfig:
    """Read and validate a gateway TOML file."""
    try:
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"cannot read gateway config {path}: {exc}") from exc
    return parse_config(data)


def parse_config(data: Mapping[str, Any]) -> GatewayConfig:
    """Validate an already-parsed config mapping. Raises ``ConfigError`` on any refusal."""
    server = _parse_server(_table(data, "server", "config", required=True))
    access = _parse_access(_table(data, "access", "config"))
    remotes = _parse_remotes(data.get("remotes", []))
    plugins = _parse_plugins(data.get("plugins", []), remotes)
    _check_unique_served_names(plugins)
    audit = _parse_audit(_table(data, "audit", "config"))
    limits = _parse_limits(_table(data, "limits", "config"))
    secrets = _parse_secrets(_table(data, "secrets", "config"))
    return GatewayConfig(
        server=server,
        access=access,
        remotes=remotes,
        plugins=plugins,
        audit=audit,
        limits=limits,
        secrets=secrets,
    )


def _parse_secrets(raw: Mapping[str, Any]) -> SecretsSpec:
    unknown = sorted(set(raw) - {"tunnel_token", "engaging_key"})
    if unknown:
        raise ConfigError(f"[secrets] has unknown keys {unknown}")
    values: dict[str, Path | None] = {}
    for key in ("tunnel_token", "engaging_key"):
        value = raw.get(key)
        if value is None:
            values[key] = None
            continue
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ConfigError(f"[secrets] {key} must be an absolute path")
        values[key] = Path(value)
    return SecretsSpec(**values)


def _parse_audit(raw: Mapping[str, Any]) -> AuditSpec:
    unknown = sorted(set(raw) - {"path"})
    if unknown:
        raise ConfigError(f"[audit] has unknown keys {unknown}")
    path = raw.get("path")
    if path is None:
        return AuditSpec()
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise ConfigError("[audit] path must be an absolute path")
    return AuditSpec(path=Path(path))


def _parse_limits(raw: Mapping[str, Any]) -> LimitsSpec:
    unknown = sorted(set(raw) - {"max_in_flight", "cluster_read_per_plugin", "call_timeout_s"})
    if unknown:
        raise ConfigError(f"[limits] has unknown keys {unknown}")
    defaults = LimitsSpec()
    return LimitsSpec(
        max_in_flight=_positive_int(raw, "max_in_flight", defaults.max_in_flight),
        cluster_read_per_plugin=_positive_int(
            raw, "cluster_read_per_plugin", defaults.cluster_read_per_plugin
        ),
        call_timeout_s=_positive_int(raw, "call_timeout_s", defaults.call_timeout_s),
    )


def _positive_int(raw: Mapping[str, Any], key: str, default: int) -> int:
    value = raw.get(key, default)
    if type(value) is not int or value < 1:  # bool is an int subclass; refuse it too
        raise ConfigError(f"[limits] {key} must be a positive integer")
    return value


def _table(data: Mapping[str, Any], key: str, where: str, *, required: bool = False) -> dict:
    value = data.get(key)
    if value is None:
        if required:
            raise ConfigError(f"{where}: missing [{key}] table")
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: [{key}] must be a table")
    return value


def _parse_server(raw: Mapping[str, Any]) -> ServerSpec:
    socket_path = raw.get("socket_path")
    host = raw.get("host")
    port = raw.get("port")
    hostname = raw.get("hostname")
    if hostname is not None:
        if not isinstance(hostname, str):
            raise ConfigError("[server] hostname must be a string")
        hostname = normalize_hostname(hostname)
    if socket_path is not None and (host is not None or port is not None):
        raise ConfigError("[server] set either socket_path or host/port, not both")
    if socket_path is not None:
        if not isinstance(socket_path, str) or not Path(socket_path).is_absolute():
            raise ConfigError("[server] socket_path must be an absolute path")
        if len(socket_path.encode()) > MAX_SOCKET_PATH_BYTES:
            raise ConfigError("[server] socket_path is too long for an AF_UNIX socket")
        return ServerSpec(Path(socket_path), None, None, hostname)
    if host is None and port is None:
        raise ConfigError("[server] needs socket_path, or host and port")
    if host != LOOPBACK_HOST:
        raise ConfigError(f"[server] host must be exactly {LOOPBACK_HOST!r} (FR-1)")
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ConfigError("[server] port must be an integer from 1 to 65535")
    return ServerSpec(None, LOOPBACK_HOST, port, hostname)


_ACCESS_KEYS = frozenset({"team_domain", "audience", "policy_ids", "allowed_emails"})
_HOSTNAME_FORBIDDEN = ("://", "/", "?", "#", "@")


def normalize_hostname(raw: str, where: str = "[server] hostname") -> str:
    """Lower-case and check a bare hostname, as praxia's ``normalize_access_hostname`` does."""
    trimmed = raw.strip()
    if (
        not trimmed
        or any(token in trimmed for token in _HOSTNAME_FORBIDDEN)
        or any(char.isspace() for char in trimmed)
    ):
        raise ConfigError(f"{where} must be a bare hostname, got {raw!r}")
    return trimmed.lower()


def _parse_access(raw: Mapping[str, Any]) -> AccessSpec:
    unknown = sorted(set(raw) - _ACCESS_KEYS)
    if unknown:
        raise ConfigError(f"[access] has unknown keys {unknown}")
    team_domain = _optional_str(raw, "team_domain", "[access]")
    if team_domain is not None:
        # Keep the normalised value: the issuer and the certificate URL are built from it.
        team_domain = normalize_hostname(team_domain, "[access] team_domain")
    audience = _optional_str(raw, "audience", "[access]")
    if audience is not None and (not audience or any(c.isspace() for c in audience)):
        raise ConfigError("[access] audience must be a non-empty string with no whitespace")
    policy_ids = _str_tuple(raw.get("policy_ids", []), "[access] policy_ids")
    if any(not policy_id.strip() for policy_id in policy_ids):
        raise ConfigError("[access] policy_ids must not contain empty values")
    emails = _str_tuple(raw.get("allowed_emails", []), "[access] allowed_emails")
    return AccessSpec(
        team_domain=team_domain,
        audience=audience,
        policy_ids=policy_ids,
        allowed_emails=tuple(_normalize_email(email) for email in emails),
    )


def _normalize_email(raw: str) -> str:
    """Lower-case an allowlist entry. Plus addresses are not folded (FR-2)."""
    email = raw.strip()
    local, sep, domain = email.partition("@")
    if not sep or not local or not domain or "@" in domain or any(c.isspace() for c in email):
        raise ConfigError(f"[access] allowed_emails entry {raw!r} is not an email address")
    return email.lower()


def require_access(config: GatewayConfig) -> None:
    """Refuse to serve without a complete ``[access]`` table and ``[server] hostname`` (FR-2)."""
    missing = [
        name
        for name, value in (
            ("[access] team_domain", config.access.team_domain),
            ("[access] audience", config.access.audience),
            ("[server] hostname", config.server.hostname),
        )
        if value is None
    ]
    if missing:
        raise ConfigError(f"the gateway cannot serve without {', '.join(missing)}")
    if not config.access.allowed_emails:
        raise ConfigError("[access] allowed_emails is empty: nobody could sign in")


def _parse_remotes(raw: Any) -> tuple[str, ...]:
    remotes = _str_tuple(raw, "remotes")
    for remote in remotes:
        if not _REMOTE_NAME.fullmatch(remote):
            raise ConfigError(f"remote name {remote!r} is not allowed")
    return remotes


def _parse_plugins(raw: Any, remotes: tuple[str, ...]) -> tuple[PluginSpec, ...]:
    if not isinstance(raw, list):
        raise ConfigError("[[plugins]] must be an array of tables")
    plugins = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise ConfigError("each [[plugins]] entry must be a table")
        name = entry.get("name")
        if not isinstance(name, str) or not _PLUGIN_NAME.fullmatch(name):
            raise ConfigError(f"plugin name {name!r} must match [a-z][a-z0-9]*")
        if name in seen:
            raise ConfigError(f"plugin {name!r} is listed twice")
        seen.add(name)
        where = f"plugin {name!r}"
        command = entry.get("command")
        if not isinstance(command, str) or not command:
            raise ConfigError(f"{where}: command must be a non-empty string")
        env = entry.get("env", {})
        if not isinstance(env, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in env.items()
        ):
            raise ConfigError(f"{where}: env must map strings to strings")
        min_version = entry.get("min_version")
        if min_version is not None and (
            not isinstance(min_version, str) or not _VERSION.fullmatch(min_version)
        ):
            raise ConfigError(f"{where}: min_version must look like 1.2.3")
        plugins.append(
            PluginSpec(
                name=name,
                command=command,
                args=_str_tuple(entry.get("args", []), f"{where} args"),
                env=dict(env),
                tools=_parse_tools(entry.get("tools", []), where, remotes),
                min_version=min_version,
            )
        )
    return tuple(plugins)


def _parse_tools(raw: Any, where: str, remotes: tuple[str, ...]) -> tuple[ToolSpec, ...]:
    if not isinstance(raw, list):
        raise ConfigError(f"{where}: tools must be an array of tables")
    tools = []
    seen: set[str] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise ConfigError(f"{where}: each tools entry must be a table")
        tool_name = entry.get("name")
        if not isinstance(tool_name, str) or not _TOOL_NAME.fullmatch(tool_name):
            raise ConfigError(f"{where}: tool name {tool_name!r} is not allowed")
        if tool_name in seen:
            raise ConfigError(f"{where}: tool {tool_name!r} is listed twice")
        seen.add(tool_name)
        reason = denied_reason(tool_name)
        if reason is not None:
            raise ConfigError(f"{where}: tool {tool_name!r} is refused: {reason}")
        risk = entry.get("risk")
        if risk not in KNOWN_RISK_CLASSES:
            raise ConfigError(f"{where}: tool {tool_name!r} has unknown risk class {risk!r}")
        if risk not in ALLOWED_RISK_CLASSES:
            raise ConfigError(
                f"{where}: tool {tool_name!r} risk {risk!r} is above the phase-1 limit"
            )
        args = _parse_args(entry.get("args", {}), f"{where} tool {tool_name!r}", remotes)
        tools.append(ToolSpec(name=tool_name, risk=risk, args=args))
    return tuple(tools)


def _parse_args(raw: Any, where: str, remotes: tuple[str, ...]) -> dict[str, ArgSpec]:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: args must be a table")
    specs: dict[str, ArgSpec] = {}
    for arg_name, spec in raw.items():
        if not _ARG_NAME.fullmatch(arg_name):
            raise ConfigError(f"{where}: argument name {arg_name!r} is not allowed")
        if not isinstance(spec, dict):
            raise ConfigError(f"{where}: argument {arg_name!r} must be a table")
        arg_type = spec.get("type")
        if arg_type not in ARG_TYPES:
            raise ConfigError(f"{where}: argument {arg_name!r} needs a type in {sorted(ARG_TYPES)}")
        pattern = _compile_pattern(spec.get("pattern"), f"{where} argument {arg_name!r}")
        if pattern is not None and arg_type != "string":
            raise ConfigError(f"{where}: argument {arg_name!r} can only use pattern with string")
        enum = spec.get("enum")
        if enum is not None:
            if arg_type != "string" or not isinstance(enum, list) or not enum:
                raise ConfigError(f"{where}: argument {arg_name!r} enum must be a non-empty list")
            enum = _str_tuple(enum, f"{where} argument {arg_name!r} enum")
        remote = spec.get("remote", False)
        if not isinstance(remote, bool):
            raise ConfigError(f"{where}: argument {arg_name!r} remote must be a boolean")
        if remote and (arg_type != "string" or not remotes):
            raise ConfigError(
                f"{where}: argument {arg_name!r} remote needs string type and remotes"
            )
        required = spec.get("required", False)
        if not isinstance(required, bool):
            raise ConfigError(f"{where}: argument {arg_name!r} required must be a boolean")
        specs[arg_name] = ArgSpec(
            name=arg_name,
            type=arg_type,
            required=required,
            pattern=pattern,
            enum=enum,
            remote=remote,
        )
    return specs


def _compile_pattern(raw: Any, where: str) -> re.Pattern[str] | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ConfigError(f"{where}: pattern must be a string")
    try:
        return re.compile(raw)
    except re.error as exc:
        raise ConfigError(f"{where}: pattern does not compile: {exc}") from exc


def _check_unique_served_names(plugins: tuple[PluginSpec, ...]) -> None:
    seen: set[str] = set()
    for plugin in plugins:
        for tool in plugin.tools:
            served = f"{plugin.name}_{tool.name}"
            if served in seen:
                raise ConfigError(f"served tool name {served!r} is defined twice")
            seen.add(served)


def _optional_str(raw: Mapping[str, Any], key: str, where: str) -> str | None:
    value = raw.get(key)
    if value is None or isinstance(value, str):
        return value
    raise ConfigError(f"{where} {key} must be a string")


def _str_tuple(raw: Any, where: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ConfigError(f"{where} must be a list of strings")
    return tuple(raw)
