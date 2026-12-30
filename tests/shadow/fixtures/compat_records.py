"""Deterministic synthetic telemetry for the compatibility mode files (spec 261230, AC5).

`compat_mode_state/` holds one invented mode file for each combination of settings in use before
spec 261230. Every feature in it gets the same kind of records: verdicts on twelve subjects,
labels on ten of them from mixed sources, a pinned or older feature_version where the mode file
pins one, and isolation events for some features. Stdlib only, so the golden file can be
regenerated from another checkout of cisternal.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

FIXTURE_DIR = Path(__file__).resolve().parent / "compat_mode_state"


def mode_files() -> list[Path]:
    """The compatibility mode files, in name order."""
    return sorted(FIXTURE_DIR.glob("*.toml"))


def build_records(mode_index: int, path: Path) -> list[dict[str, Any]]:
    """Records for one mode file. `mode_index` varies the pattern between features."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    name = data["feature"]["name"]
    pin = data.get("promotion", {}).get("feature_version")
    enforcer = data.get("shadow", {}).get("writes_isolated_enforced_by")
    sources = ["frozen_gold", "at_work", "retrospective"]

    records: list[dict[str, Any]] = []
    for k in range(12):
        sk = f"{name}:{k}"
        predicted = (k + mode_index) % 3 != 0
        truth = (k * 5 + mode_index) % 4 < 2
        fields: dict[str, Any] = {"feature": name, "subject_key": sk, "verdict": predicted}
        if pin is not None:
            # Most verdicts carry the pinned version; some carry an older one and must not count.
            fields["feature_version"] = pin if k % 4 != 3 else "0"
        records.append({"name": "shadow.verdict", "ts": 100.0 + k, "fields": fields})
        if k < 10:
            records.append({
                "name": "shadow.label",
                "ts": 200.0 + k,
                "fields": {
                    "feature": name,
                    "subject_key": sk,
                    "label": truth,
                    "label_source": sources[k % 3],
                },
            })
    if enforcer and mode_index % 2 == 0:
        records.append({
            "name": "shadow.isolation",
            "ts": 900.0,
            "fields": {"feature": name, "writes_isolated": True, "leaked_paths": [], "enforced_by": enforcer},
        })
    if mode_index % 5 == 1:
        records.append({
            "name": "shadow.isolation",
            "ts": 901.0,
            "fields": {"feature": name, "writes_isolated": False, "leaked_paths": ["out.txt"], "enforced_by": "other"},
        })
    return records


def all_records() -> list[dict[str, Any]]:
    """Records for every mode file, one list."""
    out: list[dict[str, Any]] = []
    for i, path in enumerate(mode_files()):
        out.extend(build_records(i, path))
    return out


def write_events(records_dir: Path) -> Path:
    """Write the synthetic records to one events file under records_dir."""
    records_dir.mkdir(parents=True, exist_ok=True)
    target = records_dir / "events.jsonl"
    with target.open("w", encoding="utf-8") as fh:
        for record in all_records():
            fh.write(json.dumps(record) + "\n")
    return target
