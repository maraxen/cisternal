"""Start-up refusal for loose secret files (FR-16). No fastmcp import here.

The gateway refuses to start when its config, the tunnel token file or the Engaging key can be
read by group or others. Only mode bits are read, never contents. Symlinks are followed, so a link
to a loose file is refused too. Error text names the path and the mode, never the contents.
"""

from __future__ import annotations

import logging
import os
import stat
from collections.abc import Mapping
from pathlib import Path

from cisternal.gateway.config import ConfigError, GatewayConfig

logger = logging.getLogger(__name__)

_GROUP_OR_OTHER_BITS = stat.S_IRWXG | stat.S_IRWXO


def check_secret_modes(paths: Mapping[str, Path]) -> None:
    """Raise ``ConfigError`` if any named file is missing or readable by group or others."""
    for label, path in paths.items():
        try:
            st = os.stat(path)  # follows symlinks: a link to a loose file is judged by its target
        except OSError as exc:
            raise ConfigError(f"{label} {path} cannot be checked: {exc.strerror}") from None
        if not stat.S_ISREG(st.st_mode):
            raise ConfigError(f"{label} {path} is not a regular file")
        if st.st_mode & _GROUP_OR_OTHER_BITS:
            mode = stat.S_IMODE(st.st_mode)
            raise ConfigError(
                f"{label} {path} is readable by group or others (mode {mode:04o}); "
                f"make it owner-only with chmod 600"
            )


def startup_secret_paths(config_path: Path, config: GatewayConfig) -> dict[str, Path]:
    """The files checked before serving: the config itself, plus each secret the config lists."""
    paths: dict[str, Path] = {"gateway config": Path(config_path)}
    if config.secrets.tunnel_token is not None:
        paths["tunnel token file"] = config.secrets.tunnel_token
    if config.secrets.engaging_key is not None:
        paths["Engaging key"] = config.secrets.engaging_key
    return paths


def check_startup_secrets(config_path: Path, config: GatewayConfig) -> None:
    """Start-up check for ``cisternal-gateway serve`` (FR-16).

    A secret the config does not name is not checked, so its omission is logged as a warning
    rather than passing silently.
    """
    for key, label in _OPTIONAL_SECRETS:
        if getattr(config.secrets, key) is None:
            logger.warning(
                "[secrets] %s is not set: the %s is not mode-checked at start-up", key, label
            )
    check_secret_modes(startup_secret_paths(config_path, config))


_OPTIONAL_SECRETS: tuple[tuple[str, str], ...] = (
    ("tunnel_token", "tunnel token file"),
    ("engaging_key", "Engaging key"),
)
