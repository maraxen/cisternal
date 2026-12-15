"""Sunset-dated v0.1.x legacy job-context environment variable aliases.

Sunset: remove in cisternal v0.2.0 (ecosystem spec 261211 §4.1 #8, OD-6(a)).
"""

from __future__ import annotations

LEGACY_TASK_ID_ENV_VARS: tuple[str, ...] = ("MYX_JOB_ID", "BTH_TASK_ID")
LEGACY_RUN_UUID_ENV_VARS: tuple[str, ...] = ("MYX_RUN_UUID", "BTH_RUN_UUID")
