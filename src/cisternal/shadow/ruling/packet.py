"""Ruling packet model (spec §5.1).

A packet is the unit a reviewer rules on: a bounded, ordered list of items
drawn from one shadow store. Probes are selected before findings, so a cap or
an SVG budget never drops a probe while a finding stays. Their position in the
packet is then mixed among the findings, so position does not reveal which
items are probes. `show` carries only what the owner may read; it never holds
a verdict, judge hint or relayed answer.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cisternal.shadow.ruling.svg import SvgRejected, sanitize_svg

PACKET_VERSION = 1
DEFAULT_CAP = 40
SVG_ITEM_CAP_BYTES = 300 * 1024
SVG_PACKET_CAP_BYTES = 8 * 1024 * 1024
FORBIDDEN_SHOW_KEYS = frozenset({"verdict", "tag", "severity", "hint", "relayed"})


class PacketError(ValueError):
    """Raised for an invalid item, a forbidden `show` key or an unsupported packet version."""


@dataclass(frozen=True)
class Origin:
    """Where a packet's items came from."""

    host: str
    store_kind: str
    store_path: str
    session_id: str
    task_id: str


@dataclass(frozen=True)
class RulingItem:
    """One rulable record. `answer` holds the answer spec, not an owner ruling."""

    item_id: str
    feature: str
    subject_key: str
    is_probe: bool
    inputs_sha256: str
    answer: dict[str, Any]
    show: dict[str, Any]
    adapter: str
    card: dict[str, Any] | None = None
    """Optional doquet v2 card.

    Shape: `{"card": [<doquet catalog components>], "data": {...}}`.
    cisternal sets the item id, ruling and facets when it builds the page.
    Every page item needs a card. A card must not
    repeat any item's real id or subject key.
    """


@dataclass
class RulingPacket:
    """An ordered, budgeted set of items plus the ids that did not fit the page."""

    packet_id: str
    created_at: str
    origin: Origin
    items: list[RulingItem]
    sheet_only: list[str]
    packet_v: int = PACKET_VERSION
    # Full items moved off the page (R10): listed as text on the page,
    # answerable on the offline sheet. Their ids are also in `sheet_only`.
    sheet_items: list[RulingItem] = field(default_factory=list)

    def to_json(self, *, include_card: bool = False) -> str:
        """Serialize to a stable JSON document with `packet_v` first.

        `card` is omitted from each item unless `include_card` is true and the
        value is not None, so the default document stays readable by older
        loaders and by the page and sheet renderers.
        """

        def _item_dict(item: RulingItem) -> dict[str, Any]:
            raw = asdict(item)
            if not include_card or raw.get("card") is None:
                raw.pop("card", None)
            return raw

        payload = {
            "packet_v": self.packet_v,
            "packet_id": self.packet_id,
            "created_at": self.created_at,
            "origin": asdict(self.origin),
            "items": [_item_dict(item) for item in self.items],
            "sheet_only": list(self.sheet_only),
            "sheet_items": [_item_dict(item) for item in self.sheet_items],
        }
        return json.dumps(payload, indent=2, sort_keys=True)


def _validate_item(item: RulingItem) -> None:
    if item.item_id != f"{item.feature}|{item.subject_key}":
        raise PacketError(
            f"item_id {item.item_id!r} does not match feature|subject_key"
        )
    leaked = FORBIDDEN_SHOW_KEYS.intersection(item.show)
    if leaked:
        raise PacketError(
            f"item {item.item_id!r} show carries forbidden keys: {sorted(leaked)}"
        )


def _svg_bytes(item: RulingItem) -> int:
    svg = item.show.get("image_svg")
    return len(svg.encode("utf-8")) if isinstance(svg, str) else 0


def _digest(*parts: str) -> bytes:
    return hashlib.sha256("\n".join(parts).encode("utf-8")).digest()


def _mixed_order(items: list[RulingItem]) -> list[int]:
    """Indices into `items` in packet order: findings as given, probes spread among them.

    Every slot is equally likely to hold a probe. The slots depend only on the set of
    item ids, so the same items give the same order however the probes arrived.
    """
    findings = [i for i, it in enumerate(items) if not it.is_probe]
    probes = [i for i, it in enumerate(items) if it.is_probe]
    probes.sort(key=lambda i: (_digest(items[i].item_id), items[i].item_id))
    seed = _digest(*sorted(it.item_id for it in items)).hex()
    slots = sorted(range(len(items)), key=lambda slot: _digest(seed, str(slot)))
    probe_slots = set(slots[: len(probes)])
    next_probe, next_finding = iter(probes), iter(findings)
    return [next(next_probe if slot in probe_slots else next_finding) for slot in range(len(items))]


def build_packet(
    items: list[RulingItem], origin: Origin, cap: int = DEFAULT_CAP
) -> RulingPacket:
    """Select, budget and order items into a packet.

    Selection comes first, with probes ahead of findings in the selection order,
    so the cap and the SVG budget drop findings before they drop a probe. The
    first `cap` items are considered, the rest are dropped from this packet. Each
    SVG is sanitized; an SVG that is unsafe, or over the per-item cap, moves its
    item to `sheet_only`. If the packet's SVG total still exceeds the packet cap,
    items with SVGs are moved to `sheet_only` from the end.

    The result is then ordered: findings keep their input order, and probes take
    slots spread evenly over the packet, derived from a sha256 of the item ids. The
    same items give the same order. `sheet_items` and `sheet_only` follow that same order.

    Raises:
        PacketError: An item's id does not match its feature and subject, or
            its `show` carries a verdict-side key.
    """
    for item in items:
        _validate_item(item)

    ordered = [it for it in items if it.is_probe] + [
        it for it in items if not it.is_probe
    ]
    ordered = ordered[:cap]

    # Keyed by index into `ordered`, not by item id: two items may share an id.
    moved: dict[int, RulingItem] = {}
    kept: dict[int, RulingItem] = {}
    for idx, item in enumerate(ordered):
        svg = item.show.get("image_svg")
        if isinstance(svg, str):
            try:
                clean = sanitize_svg(svg)
            except SvgRejected:
                moved[idx] = replace(item, show={**item.show, "image_svg": None})
                continue
            item = replace(item, show={**item.show, "image_svg": clean})
            if len(clean.encode("utf-8")) > SVG_ITEM_CAP_BYTES:
                moved[idx] = item
                continue
        kept[idx] = item

    total = sum(_svg_bytes(it) for it in kept.values())
    for idx in sorted(kept, reverse=True):
        if total <= SVG_PACKET_CAP_BYTES:
            break
        size = _svg_bytes(kept[idx])
        if size > 0:
            total -= size
            moved[idx] = kept.pop(idx)

    order = _mixed_order(ordered)
    sheet_items = [moved[idx] for idx in order if idx in moved]
    return RulingPacket(
        packet_id=f"pkt_{uuid.uuid4().hex[:16]}",
        created_at=datetime.now(UTC).isoformat(timespec="seconds"),
        origin=origin,
        items=[kept[idx] for idx in order if idx in kept],
        sheet_only=[it.item_id for it in sheet_items],
        sheet_items=sheet_items,
    )


def load_packet(path: Path) -> RulingPacket:
    """Read a packet JSON file.

    Raises:
        PacketError: Unknown `packet_v`, or a document missing required fields.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PacketError(f"cannot read packet {path}: {exc}") from exc

    version = data.get("packet_v")
    if version != PACKET_VERSION:
        raise PacketError(
            f"unsupported packet_v {version!r}; expected {PACKET_VERSION}"
        )
    try:
        return RulingPacket(
            packet_id=data["packet_id"],
            created_at=data["created_at"],
            origin=Origin(**data["origin"]),
            items=[RulingItem(**raw) for raw in data["items"]],
            sheet_only=list(data["sheet_only"]),
            packet_v=version,
            sheet_items=[RulingItem(**raw) for raw in data.get("sheet_items", [])],
        )
    except (KeyError, TypeError) as exc:
        raise PacketError(f"malformed packet {path}: {exc}") from exc


__all__ = [
    "DEFAULT_CAP",
    "FORBIDDEN_SHOW_KEYS",
    "PACKET_VERSION",
    "SVG_ITEM_CAP_BYTES",
    "SVG_PACKET_CAP_BYTES",
    "Origin",
    "PacketError",
    "RulingItem",
    "RulingPacket",
    "build_packet",
    "load_packet",
]
