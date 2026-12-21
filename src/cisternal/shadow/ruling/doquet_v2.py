"""Map a cisternal `RulingPacket` onto a doquet/2 packet.

Page items ship a derived client id, a card and a ruling built from the item's
answer spec. Real `item_id`, `subject_key` and `is_probe` stay in the local
packet. Sheet items ship as text only.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal, cast

import doquet
import doquet.v2

from cisternal.shadow.ruling.doquet_packet import _epistemic_mode
from cisternal.shadow.ruling.packet import PacketError, RulingItem, RulingPacket

SCHEMA_V2 = "doquet/2"
_V2_KINDS = frozenset({"binary", "tags"})
_DEFAULT_SEVERITIES = ["clear", "mild"]


def client_id_for(packet_id: str, item_id: str) -> str:
    """Return the 16-hex client id derived from `packet_id` and `item_id`."""
    digest = hashlib.sha256((packet_id + "\x1f" + item_id).encode()).hexdigest()
    return digest[:16]


def _answer_kind(item: RulingItem) -> str | None:
    if not isinstance(item.answer, dict):
        return None
    kind = item.answer.get("kind")
    return kind if isinstance(kind, str) else None


def v2_ready(packet: RulingPacket) -> tuple[bool, list[str]]:
    """Whether every page item can ship as doquet/2.

    Returns `(True, [])` when `packet.items` is non-empty and every page item
    has a card and an answer kind in `{"binary", "tags"}`. Otherwise returns
    `(False, adapters)` with the sorted distinct adapter names of the items
    that blocked it. Sheet items never block.
    """
    if not packet.items:
        return False, []
    blocking = sorted(
        {
            item.adapter
            for item in packet.items
            if item.card is None or _answer_kind(item) not in _V2_KINDS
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


def to_ruling_v2(packet: RulingPacket) -> dict[str, Any]:
    """Return the packet as a validated doquet/2 document.

    Raises:
        PacketError: The packet is not `v2_ready`, the epistemic mode is mixed,
            or `doquet.v2.validate` reports a problem.
    """
    ready, _blocking = v2_ready(packet)
    if not ready:
        raise PacketError("packet is not ready for doquet/2")

    payload: dict[str, Any] = json.loads(packet.to_json())
    mode = _epistemic_mode([*payload["items"], *payload["sheet_items"]])
    items = [_page_item(packet, item) for item in packet.items]
    sheet_items = [_sheet_item(packet, item) for item in packet.sheet_items]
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


__all__ = ["SCHEMA_V2", "client_id_for", "to_ruling_v2", "v2_ready"]
