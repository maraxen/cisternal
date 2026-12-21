"""Map a cisternal `RulingPacket` onto a doquet/2 packet.

Page items ship a derived client id, a card and a ruling built from the item's
answer spec. Real `item_id`, `subject_key` and `is_probe` stay in the local
packet. Sheet items ship as text only.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from typing import Any, Literal, cast

import doquet
import doquet.v2

from cisternal.shadow.ruling.adapters import OwnerRuling
from cisternal.shadow.ruling.doquet_packet import _epistemic_mode
from cisternal.shadow.ruling.packet import PacketError, RulingItem, RulingPacket

SCHEMA_V2 = "doquet/2"
_V2_KINDS = frozenset({"binary", "tags"})
_DEFAULT_SEVERITIES = ["clear", "mild"]
_MIN_SUBJECT_KEY_SCAN = 8


def client_id_for(packet_id: str, item_id: str) -> str:
    """Return the 16-hex client id derived from `packet_id` and `item_id`."""
    digest = hashlib.sha256((packet_id + "\x1f" + item_id).encode()).hexdigest()
    return digest[:16]


def resolve_client_ids(
    rulings: list[OwnerRuling], packet: RulingPacket
) -> list[OwnerRuling]:
    """Return copies whose derived page ids are rewritten to real item ids.

    A ruling whose `item_id` equals `client_id_for(packet.packet_id, real)`
    for some item in `packet.items` or `packet.sheet_items` is copied with
    `item_id` set to that real id. Other rulings are left unchanged. The
    input list and its rulings are not mutated.
    """
    derived_to_real = {
        client_id_for(packet.packet_id, item.item_id): item.item_id
        for item in [*packet.items, *packet.sheet_items]
    }
    resolved: list[OwnerRuling] = []
    for ruling in rulings:
        real = derived_to_real.get(ruling.item_id)
        if real is None:
            resolved.append(ruling)
        else:
            resolved.append(replace(ruling, item_id=real))
    return resolved


def _answer_kind(item: RulingItem) -> str | None:
    if not isinstance(item.answer, dict):
        return None
    kind = item.answer.get("kind")
    return kind if isinstance(kind, str) else None


def _answer_v2_ready(item: RulingItem) -> bool:
    """True when the answer kind is mappable and its required fields are present."""
    kind = _answer_kind(item)
    if kind not in _V2_KINDS or not isinstance(item.answer, dict):
        return False
    if kind == "binary":
        return isinstance(item.answer.get("positive"), str) and isinstance(
            item.answer.get("negative"), str
        )
    return isinstance(item.answer.get("tags"), list)


def v2_ready(packet: RulingPacket) -> tuple[bool, list[str]]:
    """Whether every page item can ship as doquet/2.

    Returns `(True, [])` when `packet.items` is non-empty and every page item
    has a card and a well-formed `binary` or `tags` answer. Otherwise returns
    `(False, adapters)` with the sorted distinct adapter names of the items
    that blocked it. Sheet items never block.
    """
    if not packet.items:
        return False, []
    blocking = sorted(
        {
            item.adapter
            for item in packet.items
            if item.card is None or not _answer_v2_ready(item)
        }
    )
    if blocking:
        return False, blocking
    return True, []


def _ruling_for(item: RulingItem) -> dict[str, Any]:
    answer = item.answer
    kind = answer["kind"]
    if kind == "binary":
        return doquet.v2.rulings.binary(answer["positive"], answer["negative"])
    if kind == "tags":
        return doquet.v2.rulings.tags(
            answer["tags"],
            answer.get("severities") or list(_DEFAULT_SEVERITIES),
            allow_rewrite=bool(answer.get("allow_rewrite")),
        )
    raise PacketError(f"unmapped answer kind {kind!r} for doquet/2")


def _page_item(packet: RulingPacket, item: RulingItem) -> dict[str, Any]:
    payload = item.card
    if not isinstance(payload, dict) or "card" not in payload:
        raise PacketError(f"item {item.item_id!r} is missing a v2 card")
    data = payload.get("data", {})
    if not isinstance(data, dict):
        data = {}
    card = payload["card"]
    if not isinstance(card, list):
        raise PacketError(f"item {item.item_id!r} card payload must be a list")
    return doquet.v2.item(
        item_id=client_id_for(packet.packet_id, item.item_id),
        inputs_sha256=item.inputs_sha256,
        ruling=_ruling_for(item),
        card=card,
        data=data,
        facets={"feature": item.feature, "adapter": item.adapter},
    )


def _sheet_text(item: RulingItem) -> str:
    if isinstance(item.show, dict):
        text = item.show.get("text")
        if isinstance(text, str):
            return text
    return item.feature


def _sheet_item(packet: RulingPacket, item: RulingItem) -> dict[str, str]:
    return {
        "item_id": client_id_for(packet.packet_id, item.item_id),
        "text": _sheet_text(item),
    }


def _needle_forms(needle: str) -> tuple[str, str]:
    return needle, json.dumps(needle)[1:-1]


def _refuse_if_leaked(item: RulingItem, part: str, value: Any) -> None:
    dumped = json.dumps(value)
    needles = [item.item_id]
    if len(item.subject_key) >= _MIN_SUBJECT_KEY_SCAN:
        needles.append(item.subject_key)
    for needle in needles:
        if not needle:
            continue
        raw, escaped = _needle_forms(needle)
        if raw in dumped or escaped in dumped:
            raise PacketError(
                f"adapter {item.adapter} cannot ship doquet/2: real identifier in {part}"
            )


def _scan_page_item(item: RulingItem, mapped: dict[str, Any]) -> None:
    _refuse_if_leaked(item, "card", mapped["card"])
    _refuse_if_leaked(item, "data", mapped["data"])
    _refuse_if_leaked(item, "facets", mapped["facets"])
    _refuse_if_leaked(item, "ruling", mapped["ruling"])


def to_ruling_v2(packet: RulingPacket) -> dict[str, Any]:
    """Return the packet as a validated doquet/2 document.

    Raises:
        PacketError: The packet is not `v2_ready`, a real item id or long
            subject key appears in a shipped card, data, facets, ruling or
            text, the epistemic mode is mixed, or `doquet.v2.validate`
            reports a problem.
    """
    ready, _blocking = v2_ready(packet)
    if not ready:
        raise PacketError("packet is not ready for doquet/2")

    payload: dict[str, Any] = json.loads(packet.to_json())
    mode = _epistemic_mode([*payload["items"], *payload["sheet_items"]])
    items = []
    for item in packet.items:
        mapped = _page_item(packet, item)
        _scan_page_item(item, mapped)
        items.append(mapped)
    sheet_items = []
    for item in packet.sheet_items:
        mapped_sheet = _sheet_item(packet, item)
        _refuse_if_leaked(item, "text", mapped_sheet["text"])
        sheet_items.append(mapped_sheet)
    try:
        result = doquet.v2.packet(
            mode=cast(Literal["blind", "triage"], mode),
            items=items,
            packet_id=packet.packet_id,
            created_at=packet.created_at,
            sheet_items=sheet_items,
        )
    except doquet.PacketError as exc:
        raise PacketError(str(exc)) from exc

    problems = doquet.v2.validate(result)
    if problems:
        first = problems[0]
        raise PacketError(f"{first.code} at {first.path}")
    return result


__all__ = ["SCHEMA_V2", "client_id_for", "resolve_client_ids", "to_ruling_v2", "v2_ready"]
