"""Render the owner ruling page (Path A) or offline sheet (Path B), spec §5.2 and §5.5.

Page mode renders through doquet's standalone shell as a doquet/2 packet. Every
page item needs a card and a valid answer; otherwise the page is refused
and names the adapter. Sheet mode renders from
`template.html` (shipped as package data), whose `/*@page*/ ... /*@/page*/`
blocks are stripped at render time and whose `/*@sheet*/ ... /*@/sheet*/`
blocks are kept, so the sheet carries no capability code.

The sheet embeds a blind payload, built from an allow-list: `packet_id`, the
page and sheet items as `item_id`, `show` and `answer` only, and `sheet_only`.
Item ids are the derived client ids from `client_id_for`, so the sheet shows no
real id, subject key, feature, probe flag or origin. The allow-list chooses
fields only: each item's `show` and `answer` are copied as the adapter wrote
them, so an adapter must keep ids and subject keys out of those two. The downloaded labels
carry the client ids back, and the importer maps them to real ids.
`RulingPacket.to_json` is unchanged: the packet file keeps the real ids and
flags the importer needs. Every `<`, `>` and `&` in the payload is written as a
`\\uXXXX` escape, so packet text can never close the script tag.
"""

from __future__ import annotations

import importlib.resources
import json
import re
from typing import Any, Literal

import doquet

from cisternal.shadow.ruling.doquet_v2 import client_id_for, to_ruling_v2
from cisternal.shadow.ruling.packet import RulingItem, RulingPacket

Mode = Literal["page", "sheet"]

_PAGE_BLOCK = re.compile(r"/\*@page\*/.*?/\*@/page\*/", re.S)
_KEEP_SHEET = re.compile(r"/\*@sheet\*/(.*?)/\*@/sheet\*/", re.S)
_ESCAPES = {"<": "\\u003c", ">": "\\u003e", "&": "\\u0026"}
_SHEET_HEAD = (
    '<!doctype html>\n<html lang="en">\n<head>\n'
    '<meta charset="utf-8">\n'
    '<meta name="viewport" content="width=device-width,initial-scale=1">\n'
)


def _template_text() -> str:
    resource = importlib.resources.files("cisternal.shadow.ruling").joinpath("template.html")
    return resource.read_text(encoding="utf-8")


def _blind_entry(packet: RulingPacket, item: RulingItem) -> dict[str, Any]:
    """One sheet item: the client id, the text shown and the answer spec. Nothing else."""
    return {
        "item_id": client_id_for(packet.packet_id, item.item_id),
        "show": item.show,
        "answer": item.answer,
    }


def _blind_payload(packet: RulingPacket) -> dict[str, Any]:
    return {
        "packet_id": packet.packet_id,
        "items": [_blind_entry(packet, item) for item in packet.items],
        "sheet_items": [_blind_entry(packet, item) for item in packet.sheet_items],
        "sheet_only": [client_id_for(packet.packet_id, rid) for rid in packet.sheet_only],
    }


def _embed_json(packet: RulingPacket) -> str:
    text = json.dumps(_blind_payload(packet), indent=2, sort_keys=True)
    for char, escape in _ESCAPES.items():
        text = text.replace(char, escape)
    return text


def _render_page(packet: RulingPacket) -> str:
    """The Artifact page, built through the doquet shell.

    `to_ruling_v2` ships sheet items as id and text only, so no SVG reaches the page.
    """
    return doquet.standalone_page(to_ruling_v2(packet))


def render(packet: RulingPacket, mode: Mode) -> str:
    """Return a standalone HTML document for `packet` in `mode`.

    Args:
        packet: The ruling packet to embed.
        mode: "page" for the Artifact page with db and user capabilities,
            "sheet" for the offline file with no capabilities.

    Raises:
        ValueError: `mode` is neither "page" nor "sheet".
    """
    if mode not in ("page", "sheet"):
        raise ValueError(f"unknown ruling render mode {mode!r}")

    if mode == "page":
        return _render_page(packet)

    text = _template_text()
    text = _PAGE_BLOCK.sub("", text)
    text = _KEEP_SHEET.sub(lambda m: m.group(1), text)

    # Packet last, so any placeholder text inside packet content is never expanded.
    text = text.replace("__MODE__", mode)
    text = text.replace("__PACKET__", _embed_json(packet))
    # The sheet opens as a local file, so it is a complete document (R11).
    text = text.replace('<div class="wrap">', '</head>\n<body>\n<div class="wrap">', 1)
    return _SHEET_HEAD + text + "\n</body>\n</html>\n"


__all__ = ["Mode", "render"]
