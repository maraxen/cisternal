"""Map a cisternal `RulingPacket` onto the doquet `ruling.v1` packet shape.

doquet renders the ruling page. Its blind-mode guard refuses `is_probe` and
`subject_key` on items (they would tell the owner which items are known-answer
probes). cisternal resolves both from its local packet store by `item_id` at
import time, so they are dropped here and never ship in the page.
"""

from __future__ import annotations

import json
from typing import Any

from cisternal.shadow.ruling.packet import PacketError, RulingPacket

SCHEMA_VERSION = "ruling.v1"
# Item keys the doquet blind guard refuses; the importer reads them from the local packet.
_BLIND_ITEM_KEYS_DROPPED = ("is_probe", "subject_key")


def _item(raw: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in raw.items() if k not in _BLIND_ITEM_KEYS_DROPPED}
    # The channel stores rulings under client_id and writes item_id = client_id.
    out["client_id"] = raw["item_id"]
    show = out.get("show")
    # doquet's forbidden-key scan matches the key name even when it is null, so an
    # explicit `triage_meta: null` is dropped from the emitted copy (never the caller's).
    if isinstance(show, dict) and "triage_meta" in show and show["triage_meta"] is None:
        out["show"] = {k: v for k, v in show.items() if k != "triage_meta"}
    return out


def _is_triage(it: dict[str, Any]) -> bool:
    """True when `show` is a dict whose `triage_meta` is a dict (any dict, including {})."""
    show = it.get("show")
    if not isinstance(show, dict):
        return False
    meta = show.get("triage_meta")
    if meta is None:
        return False
    if isinstance(meta, dict):
        return True
    raise PacketError(
        f"invalid_triage_meta: item {it.get('item_id')!r} show.triage_meta must be an "
        f"object or absent, got {type(meta).__name__}"
    )


def _epistemic_mode(items: list[dict[str, Any]]) -> str:
    """"triage" when every item carries a dict `show.triage_meta`, "blind" when none does."""
    flags = [_is_triage(it) for it in items]
    if not flags or not any(flags):
        return "blind"
    if all(flags):
        return "triage"
    raise PacketError(
        "mixed_epistemic_mode: some items carry show.triage_meta and some do not; "
        "build separate packets"
    )


def to_ruling_v1(packet: RulingPacket) -> dict[str, Any]:
    """Return the packet as a static `ruling.v1` document (blind, or triage when every item is triage)."""
    payload: dict[str, Any] = json.loads(packet.to_json())
    payload["items"] = [_item(it) for it in payload["items"]]
    payload["sheet_items"] = [_item(it) for it in payload["sheet_items"]]
    payload["schema_version"] = SCHEMA_VERSION
    payload["epistemic_mode"] = _epistemic_mode([*payload["items"], *payload["sheet_items"]])
    payload["shell_mode"] = "static"
    return payload


__all__ = ["SCHEMA_VERSION", "to_ruling_v1"]
