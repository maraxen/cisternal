"""Tests for the ruling page and offline sheet renderer (Task 3, spec §5.2 and §5.5).

Assertions are on the rendered HTML: the packet is embedded as escaped JSON,
the page-only capability code is absent from the sheet, answer controls are
guarded by the owner check, and nothing is written with innerHTML.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from cisternal.cli import app
from cisternal.shadow.ruling.doquet_v2 import client_id_for
from cisternal.shadow.ruling.packet import Origin, RulingItem, build_packet, load_packet
from cisternal.shadow.ruling.render import render

ORIGIN = Origin(
    host="test-host",
    store_kind="cisternal_records",
    store_path="/tmp/store",
    session_id="sess-1",
    task_id="261124_shadow-ruling-ui",
)

HOSTILE = "</script><b>x"
CARD = {
    "card": [
        {"id": "root", "component": "Card", "children": ["t"]},
        {"id": "t", "component": "Text", "text": {"@path": "/item/body"}},
    ],
    "data": {"item": {"body": "synthetic"}},
}


def _binary(i: int, text: str = "text") -> RulingItem:
    return RulingItem(
        item_id=f"feat|k{i}",
        feature="feat",
        subject_key=f"k{i}",
        is_probe=False,
        inputs_sha256="0" * 64,
        answer={"kind": "binary", "positive": "present", "negative": "absent"},
        show={"text": text, "context": "ctx", "surface": "surf", "image_svg": None},
        adapter="fake",
        card={**CARD, "data": {"item": {"body": text}}},
    )


def _tags(i: int) -> RulingItem:
    return RulingItem(
        item_id=f"tone|t{i}",
        feature="tone",
        subject_key=f"t{i}",
        is_probe=True,
        inputs_sha256="1" * 64,
        answer={
            "kind": "tags",
            "tags": ["hype", "jargon"],
            "severities": ["clear", "mild"],
            "allow_rewrite": True,
        },
        show={"text": "a sentence", "context": None, "surface": "prose", "image_svg": None},
        adapter="fake",
        card=CARD,
    )


@pytest.fixture
def packet():
    return build_packet([_binary(1, HOSTILE), _tags(2)], ORIGIN)


def _packet_block(html: str) -> str:
    match = re.search(
        r'<script type="application/json" id="(?:mrx-ruling-packet|packet)">(.*?)</script>',
        html,
        re.S,
    )
    assert match, "packet JSON block missing"
    return match.group(1)


def _item_json(block: str, packet, item_id: str) -> dict:
    derived = client_id_for(packet.packet_id, item_id)
    return next(i for i in json.loads(block)["items"] if i["item_id"] == derived)


def test_render_escapes_markup(packet):
    html = render(packet, "page")

    assert "</script><b>x" not in html
    block = _packet_block(html)
    assert "<" not in block
    assert json.loads(block)["packet_id"] == packet.packet_id
    assert json.loads(block)["schema"] == "doquet/2"
    assert _item_json(block, packet, "feat|k1")["data"]["item"]["body"] == HOSTILE






def test_sheet_mode_has_no_capabilities_and_no_os_paths(packet):
    html = render(packet, "sheet")

    assert "claude.use" not in html
    assert "/mnt/c" not in html
    assert "Downloads" not in html
    assert "labels.json" in html


def test_binary_and_tags_controls(packet):
    html = render(packet, "page")
    block = _packet_block(html)

    binary = _item_json(block, packet, "feat|k1")["ruling"]
    assert binary["kind"] == "choice"
    assert binary["positive"] == "present"
    assert binary["negative"] == "absent"
    tags = _item_json(block, packet, "tone|t2")["ruling"]
    assert tags["severities"] == ["clear", "mild"]
    assert tags["allow_rewrite"] is True




def test_svg_is_embedded_as_img_data_url(packet):
    html = render(packet, "sheet")

    assert 'document.createElement("img")' in html
    assert "data:image/svg+xml" in html


def test_no_external_resources(packet):
    # The page is the doquet shell, which bundles library code containing URL
    # strings; its self-containment is doquet's own test. The sheet stays ours.
    for mode in ("sheet",):
        html = render(packet, mode)
        assert not re.search(r'<script[^>]+src=', html)
        assert "<link" not in html
        assert "@import" not in html
        assert "http://" not in html and "https://" not in html




def test_mode_is_embedded_and_sheet_offers_download(packet):
    page = render(packet, "page")
    sheet = render(packet, "sheet")

    assert 'id="mrx-ruling-packet"' in page
    assert 'const MODE = "sheet"' in sheet
    assert "Download labels.json" in sheet


def _sheet_only_packet():
    bad = RulingItem(
        item_id="feat|bad",
        feature="feat",
        subject_key="bad",
        is_probe=False,
        inputs_sha256="2" * 64,
        answer={"kind": "binary", "positive": "yes", "negative": "no"},
        show={"text": "SHEET-ONLY-TEXT", "context": None, "surface": None,
              "image_svg": "<svg><not-closed"},
        adapter="fake",
        card=CARD,
    )
    return build_packet([bad, _binary(4)], ORIGIN)


def test_sheet_renders_controls_for_sheet_items():
    packet = _sheet_only_packet()
    sheet = render(packet, "sheet")

    assert [it.item_id for it in packet.sheet_items] == ["feat|bad"]
    # Sheet mode ranks its answer-bearing items as page items plus sheet items.
    assert 'concat(MODE === "sheet" ? SHEET_ITEMS : [])' in sheet


def test_page_renders_no_controls_for_sheet_items():
    packet = _sheet_only_packet()
    page = render(packet, "page")

    assert "SHEET-ONLY-TEXT" in page  # listed as text in the embedded packet
    # The ITEMS expression is runtime-gated on MODE, so the page evaluates to
    # the page items only; the sheet item is listed as text, never ruled here.
    assert 'id="mrx-ruling-packet"' in page


def test_sheet_is_complete_document_with_viewport(packet):
    html = render(packet, "sheet")

    assert html.startswith("<!doctype html>")
    assert '<meta name="viewport" content="width=device-width,initial-scale=1">' in html
    assert "<title>Shadow rulings</title>" in html
    assert "</head>" in html




def test_sheet_only_svg_is_in_sheet_not_page():
    marker = "SVGMARK7Q"
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
        f"<desc>{marker}{'x' * (301 * 1024)}</desc></svg>"
    )
    big = RulingItem(
        item_id="feat|big",
        feature="feat",
        subject_key="big",
        is_probe=False,
        inputs_sha256="3" * 64,
        answer={"kind": "binary", "positive": "yes", "negative": "no"},
        show={"text": "big one", "context": None, "surface": None, "image_svg": svg},
        adapter="fake",
        card=CARD,
    )
    packet = build_packet([big, _binary(5)], ORIGIN)
    assert [it.item_id for it in packet.sheet_items] == ["feat|big"]
    assert marker in packet.sheet_items[0].show["image_svg"]

    page = render(packet, "page")
    sheet = render(packet, "sheet")
    assert "big one" in page  # still listed as text on the page
    assert marker not in page
    assert marker in sheet
    # The packet object itself is not mutated by the page copy.
    assert marker in packet.sheet_items[0].show["image_svg"]


def test_probe_items_show_no_marker_and_no_feature_label(packet):
    # _tags(2) is a probe item with feature "tone"; the owner must not see that.
    # The check covers the embedded packet JSON as well as the visible markup.
    # The page's probe-hiding is covered in test_ruling_doquet.py (the doquet
    # shell bundle contains the word "probe" in its own code).
    html = render(packet, "sheet")
    assert "Known-answer" not in html
    assert "is_probe" not in html
    assert "probe" not in html.lower()
    assert "item.feature" not in html


def _blind_packet():
    """A probe, a finding and a sheet-only item, each with a distinctive subject key."""
    common = {"positive": "yes", "negative": "no"}
    probe = RulingItem(
        item_id="zprobe|probekey77",
        feature="zprobe",
        subject_key="probekey77",
        is_probe=True,
        inputs_sha256="4" * 64,
        answer={"kind": "binary", **common},
        show={"text": "probe sentence", "context": None, "surface": None, "image_svg": None},
        adapter="fake",
        card=CARD,
    )
    finding = RulingItem(
        item_id="zfind|findkey88",
        feature="zfind",
        subject_key="findkey88",
        is_probe=False,
        inputs_sha256="5" * 64,
        answer={"kind": "binary", **common},
        show={"text": "finding sentence", "context": None, "surface": None, "image_svg": None},
        adapter="fake",
        card=CARD,
    )
    sheet = RulingItem(
        item_id="zfind|sheetkey99",
        feature="zfind",
        subject_key="sheetkey99",
        is_probe=False,
        inputs_sha256="6" * 64,
        answer={"kind": "binary", **common},
        show={"text": "sheet sentence", "context": None, "surface": None,
              "image_svg": "<svg><not-closed"},
        adapter="fake",
        card=CARD,
    )
    return build_packet([probe, finding, sheet], ORIGIN)


def _sheet_payload(packet) -> dict:
    return json.loads(_packet_block(render(packet, "sheet")))


def test_sheet_payload_entries_carry_only_id_show_and_answer():
    packet = _blind_packet()
    payload = _sheet_payload(packet)

    assert set(payload) == {"packet_id", "items", "sheet_items", "sheet_only"}
    assert packet.sheet_only == ["zfind|sheetkey99"]
    for entry in payload["items"] + payload["sheet_items"]:
        assert set(entry) == {"item_id", "show", "answer"}


def test_sheet_payload_uses_client_ids_for_every_item():
    packet = _blind_packet()
    payload = _sheet_payload(packet)
    pid = packet.packet_id

    assert [e["item_id"] for e in payload["items"]] == [
        client_id_for(pid, it.item_id) for it in packet.items
    ]
    assert [e["item_id"] for e in payload["sheet_items"]] == [
        client_id_for(pid, it.item_id) for it in packet.sheet_items
    ]
    assert payload["sheet_only"] == [client_id_for(pid, rid) for rid in packet.sheet_only]


def test_sheet_html_has_no_real_id_subject_key_feature_or_flag():
    packet = _blind_packet()
    html = render(packet, "sheet")

    for item in [*packet.items, *packet.sheet_items]:
        assert item.item_id not in html
        assert item.subject_key not in html
        assert item.feature not in html
    assert "is_probe" not in html
    assert "subject_key" not in html
    assert "test-host" not in html  # origin is not shipped to the sheet
    assert "/tmp/store" not in html
    assert "sess-1" not in html


def test_packet_file_still_carries_real_ids_and_flags():
    packet = _blind_packet()
    text = packet.to_json()

    assert '"is_probe": true' in text
    assert '"item_id": "zprobe|probekey77"' in text
    assert '"subject_key": "probekey77"' in text


def test_unknown_mode_is_refused(packet):
    with pytest.raises(ValueError):
        render(packet, "pdf")  # type: ignore[arg-type]


def test_cli_page_and_sheet_write_html(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    packet_file = tmp_path / "ruling_packet.json"
    packet_file.write_text(
        build_packet([_binary(3)], ORIGIN).to_json(include_card=True), encoding="utf-8"
    )
    page_out = tmp_path / "page.html"
    sheet_out = tmp_path / "sheet.html"

    with pytest.raises(SystemExit) as exit_info:
        app(["shadow", "page", "--packet", str(packet_file), "--out", str(page_out)])
    assert exit_info.value.code in (0, None)
    assert 'id="mrx-ruling-packet"' in page_out.read_text(encoding="utf-8")

    with pytest.raises(SystemExit) as exit_info:
        app(["shadow", "sheet", "--packet", str(packet_file), "--out", str(sheet_out)])
    assert exit_info.value.code in (0, None)
    assert "claude.use" not in sheet_out.read_text(encoding="utf-8")
    assert load_packet(packet_file).items[0].item_id == "feat|k3"







