"""Render the owner ruling page (Path A) or offline sheet (Path B), spec §5.2 and §5.5.

Page mode renders through doquet's standalone shell. When every page item has a
v2 card and a binary or tags answer, the page is `doquet.standalone_page` of a
doquet/2 packet; otherwise it falls back to ruling.v1. Sheet mode renders from
`template.html` (shipped as package data), whose `/*@page*/ ... /*@/page*/`
blocks are stripped at render time and whose `/*@sheet*/ ... /*@/sheet*/`
blocks are kept, so the sheet carries no capability code. The sheet embeds the
packet as JSON with every `<`, `>` and `&` written as a `\\uXXXX` escape, so
packet text can never close the script tag.
"""

from __future__ import annotations

import importlib.resources
import logging
import re
from dataclasses import replace
from typing import Literal

import doquet

from cisternal.shadow.ruling.doquet_packet import to_ruling_v1
from cisternal.shadow.ruling.doquet_v2 import to_ruling_v2, v2_ready
from cisternal.shadow.ruling.packet import RulingPacket

_log = logging.getLogger("cisternal.shadow.ruling")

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


def _embed_json(packet: RulingPacket) -> str:
    text = packet.to_json()
    for char, escape in _ESCAPES.items():
        text = text.replace(char, escape)
    return text


def _render_page(packet: RulingPacket) -> str:
    """The Artifact page, built through the doquet shell."""
    # Sheet-only items are text on the page; their SVG ships only in the sheet.
    # Copy, do not mutate: the caller's packet keeps its SVG.
    packet = replace(
        packet,
        sheet_items=[
            replace(item, show={**item.show, "image_svg": None})
            for item in packet.sheet_items
        ],
    )
    ready, blocking = v2_ready(packet)
    if ready:
        return doquet.standalone_page(to_ruling_v2(packet))
    if any(item.card is not None for item in packet.items):
        for adapter in blocking:
            _log.warning(
                "ruling page falls back to doquet v1: adapter %s has items without a v2 card or with an answer kind other than binary or tags",
                adapter,
            )
    return doquet.standalone_page(to_ruling_v1(packet))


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
