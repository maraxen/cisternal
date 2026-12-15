"""Shared 5-layer configuration setting resolver (ecosystem spec 261211 §3.1 #1).

Resolves a single named setting for a *consumer* across five layers, highest
precedence first:

1. explicit ``arg`` (``layer="arg"``)
2. environment variable ``env_var`` (``layer="env"``; values in
   ``disabled_env_values``, case-insensitively stripped, resolve to
   ``value=None``)
3. ``[tool.<consumer>].<pyproject_key>`` in the nearest ``pyproject.toml``
   walking upward from ``start`` (or ``Path.cwd()``), returning
   ``base_dir = pyproject.parent``
4. ``<user_config_key>`` at the top level (or ``[tool.<consumer>]`` fallback)
   in ``${XDG_CONFIG_HOME:-~/.config}/<consumer>/config.toml``, returning
   ``base_dir = config.parent`` (skipped cleanly when ``user_config_key`` is
   ``None`` to preserve repo-determinism)
5. ``default`` (``layer="default"``), or ``value=None, layer="off"`` when
   ``default is None``

Layers are consulted lazily: a lower config file is read only when every
higher layer is absent. This module uses the Python standard library only.
"""

from __future__ import annotations

import logging
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

__all__ = [
    "LayeredSettingError",
    "ResolvedSetting",
    "resolve_setting",
]

_log = logging.getLogger("cisternal.layered_setting")

LayerName = Literal["arg", "env", "pyproject", "user_config", "default", "off"]
MalformedPolicy = Literal["raise", "warn", "ignore"]

_VALID_MALFORMED_POLICIES = frozenset({"raise", "warn", "ignore"})


class LayeredSettingError(ValueError):
    """A consulted settings file exists but cannot be parsed or read."""


@dataclass(frozen=True, slots=True)
class ResolvedSetting:
    """Result of 5-layer setting resolution with declaring-file ``base_dir``."""

    value: Any
    layer: LayerName
    source_path: Path | None = None
    base_dir: Path | None = None


def _nearest_pyproject(start: Path) -> Path | None:
    """Return the nearest ``pyproject.toml`` at or above *start*, else ``None``."""
    for directory in (start, *start.parents):
        candidate = directory / "pyproject.toml"
        if candidate.is_file():
            return candidate
    return None


def _user_config_path(consumer: str) -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME") or ""
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / consumer / "config.toml"


def _load_toml(
    path: Path,
    *,
    setting_name: str,
    on_malformed: MalformedPolicy,
) -> dict[str, Any]:
    try:
        with open(path, "rb") as handle:
            data = tomllib.load(handle)
    except (tomllib.TOMLDecodeError, OSError) as exc:
        if on_malformed == "raise":
            raise LayeredSettingError(
                f"could not read setting {setting_name!r} from {path}: {exc}"
            ) from exc
        if on_malformed == "warn":
            _log.warning(
                "ignoring malformed settings file %s for %r: %s",
                path,
                setting_name,
                exc,
            )
        return {}
    return data if isinstance(data, dict) else {}


def resolve_setting(
    consumer: str,
    name: str,
    *,
    arg: Any = None,
    env_var: str | None = None,
    pyproject_key: str | None = None,
    user_config_key: str | None = None,
    start: Path | None = None,
    default: Any = None,
    disabled_env_values: frozenset[str] = frozenset({"none", ""}),
    on_malformed: MalformedPolicy = "raise",
) -> ResolvedSetting:
    """Resolve *name* for *consumer* across up to five precedence layers."""
    if not isinstance(consumer, str) or not consumer.strip():
        raise ValueError("consumer must be a non-empty string")
    if on_malformed not in _VALID_MALFORMED_POLICIES:
        raise ValueError(
            f"on_malformed must be one of {sorted(_VALID_MALFORMED_POLICIES)}, got {on_malformed!r}"
        )

    # Layer 1: explicit caller argument.
    if arg is not None:
        return ResolvedSetting(value=arg, layer="arg", source_path=None, base_dir=None)

    # Layer 2: environment variable. Values in disabled_env_values resolve to (None, "env").
    disabled_tokens = frozenset(v.strip().lower() for v in disabled_env_values)
    if env_var is not None and env_var in os.environ:
        raw = os.environ[env_var]
        if raw.strip().lower() in disabled_tokens:
            return ResolvedSetting(value=None, layer="env", source_path=None, base_dir=None)
        return ResolvedSetting(value=raw, layer="env", source_path=None, base_dir=None)

    # Layer 3: nearest pyproject.toml [tool.<consumer>].<pyproject_key>.
    if pyproject_key is not None:
        try:
            base = (Path.cwd() if start is None else Path(start)).resolve()
        except OSError:
            pyproject = None
        else:
            pyproject = _nearest_pyproject(base)
        if pyproject is not None:
            data = _load_toml(pyproject, setting_name=name, on_malformed=on_malformed)
            tool_tbl = data.get("tool", {})
            consumer_tbl = tool_tbl.get(consumer, {}) if isinstance(tool_tbl, dict) else {}
            value = consumer_tbl.get(pyproject_key) if isinstance(consumer_tbl, dict) else None
            if value is not None:
                return ResolvedSetting(
                    value=value,
                    layer="pyproject",
                    source_path=pyproject,
                    base_dir=pyproject.parent,
                )

    # Layer 4: user config ${XDG_CONFIG_HOME:-~/.config}/<consumer>/config.toml.
    if user_config_key is not None:
        config = _user_config_path(consumer)
        if config.is_file():
            data = _load_toml(config, setting_name=name, on_malformed=on_malformed)
            value = data.get(user_config_key)
            if value is None:
                tool_tbl = data.get("tool", {})
                if isinstance(tool_tbl, dict):
                    consumer_tbl = tool_tbl.get(consumer, {})
                    if isinstance(consumer_tbl, dict):
                        value = consumer_tbl.get(user_config_key)
            if value is not None:
                return ResolvedSetting(
                    value=value,
                    layer="user_config",
                    source_path=config,
                    base_dir=config.parent,
                )

    # Layer 5: default / off.
    if default is not None:
        return ResolvedSetting(value=default, layer="default", source_path=None, base_dir=None)
    return ResolvedSetting(value=None, layer="off", source_path=None, base_dir=None)
