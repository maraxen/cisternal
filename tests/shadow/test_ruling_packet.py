"""Tests for cisternal.shadow.ruling packet model, SVG sanitizer and adapter protocol.

Covers the Task 1 contract: probe selection under a cap, mixed probe order, verdict-key
rejection in `show`, SVG allowlist sanitizing, the per-item and per-packet SVG
budgets with sheet-only overflow, and packet JSON round-trip with version gate.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cisternal.shadow.ruling.packet import (
    Origin,
    PacketError,
    RulingItem,
    RulingPacket,
    build_packet,
    load_packet,
)
from cisternal.shadow.ruling.svg import SvgRejected, sanitize_svg

ORIGIN = Origin(
    host="test-host",
    store_kind="file",
    store_path="/tmp/store",
    session_id="sess-1",
    task_id="261124_shadow-ruling-ui",
)


def _item(i: int, *, probe: bool = False, show: dict | None = None) -> RulingItem:
    return RulingItem(
        item_id=f"feat|k{i}",
        feature="feat",
        subject_key=f"k{i}",
        is_probe=probe,
        inputs_sha256="0" * 64,
        answer={"kind": "binary", "positive": "present", "negative": "absent"},
        show=show if show is not None else {"text": f"text {i}"},
        adapter="maraxiom.prose",
    )


def _svg_of_bytes(n: int) -> str:
    """Return a well-formed SVG whose serialized size is exactly n bytes or more."""
    head = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
    tail = "</svg>"
    filler_len = max(0, n - len(head) - len(tail) - len('<desc>""</desc>'))
    return f"{head}<desc>{'x' * filler_len}</desc>{tail}"


def test_build_packet_caps_and_keeps_every_probe_under_the_cap() -> None:
    findings = [_item(i) for i in range(40)]
    probes = [_item(100 + i, probe=True) for i in range(5)]
    packet = build_packet(findings + probes, ORIGIN)
    assert len(packet.items) == 40
    kept = {it.item_id for it in packet.items}
    assert kept == {it.item_id for it in probes} | {it.item_id for it in findings[:35]}
    assert [it.item_id for it in packet.items if not it.is_probe] == [
        it.item_id for it in findings[:35]
    ]


def _order(packet: RulingPacket) -> list[str]:
    return [it.item_id for it in packet.items]


def test_probe_order_does_not_depend_on_input_order() -> None:
    findings = [_item(i) for i in range(12)]
    probes = [_item(100 + i, probe=True) for i in range(4)]
    forward = _order(build_packet(findings + probes, ORIGIN))
    probes_first = _order(build_packet(probes + findings, ORIGIN))
    probes_reversed = _order(build_packet(findings + list(reversed(probes)), ORIGIN))
    assert forward == probes_first == probes_reversed


def test_same_items_give_the_same_order_each_time() -> None:
    items = [_item(i) for i in range(12)] + [_item(100 + i, probe=True) for i in range(4)]
    assert _order(build_packet(items, ORIGIN)) == _order(build_packet(items, ORIGIN))


def test_findings_keep_their_order_and_probes_fall_among_them() -> None:
    findings = [_item(i) for i in range(12)]
    probes = [_item(100 + i, probe=True) for i in range(4)]
    packet = build_packet(findings + probes, ORIGIN)
    assert [it.item_id for it in packet.items if not it.is_probe] == [
        it.item_id for it in findings
    ]
    assert not all(it.is_probe for it in packet.items[:4])


@pytest.mark.parametrize(("n_findings", "n_probes"), [(30, 4), (10, 10), (1, 4)])
def test_every_slot_is_equally_likely_to_hold_a_probe(n_findings: int, n_probes: int) -> None:
    """Also when probes outnumber findings. The ids are fixed, so this cannot flake."""
    sets = 1500
    n = n_findings + n_probes
    counts = [0] * n
    for s in range(sets):
        items = [_item(s * 100 + i) for i in range(n_findings)]
        items += [_item(s * 100 + 50 + i, probe=True) for i in range(n_probes)]
        for slot, item in enumerate(build_packet(items, ORIGIN).items):
            counts[slot] += item.is_probe
    fair = n_probes / n
    assert max(abs(c / sets - fair) for c in counts) < 0.05


def test_order_is_the_same_in_every_process() -> None:
    """Pinned: an order built on hash() would change from run to run."""
    items = [_item(i) for i in range(6)] + [_item(100 + i, probe=True) for i in range(3)]
    assert [i.removeprefix("feat|") for i in _order(build_packet(items, ORIGIN))] == [
        "k0", "k102", "k1", "k2", "k3", "k100", "k4", "k101", "k5",
    ]


def test_items_that_share_an_id_are_all_kept() -> None:
    bad = {"text": "moved", "image_svg": "<svg><not-closed"}
    items = [_item(1, show={"text": "a"}), _item(1, show={"text": "b"}), _item(1, show=bad)]
    items.append(_item(1, probe=True, show={"text": "probe"}))
    packet = build_packet(items, ORIGIN)
    assert sorted(it.show["text"] for it in packet.items) == ["a", "b", "probe"]
    assert [it.show["text"] for it in packet.sheet_items] == ["moved"]
    assert packet.sheet_only == ["feat|k1"]


def test_sheet_only_follows_the_same_order_as_the_packet() -> None:
    def with_svg(i: int, svg: str | None, *, probe: bool = False) -> RulingItem:
        show: dict = {"text": f"t{i}"}
        if svg is not None:
            show["image_svg"] = svg
        return _item(i, probe=probe, show=show)

    bad = "<svg><not-closed"
    good = _svg_of_bytes(1024)
    spec = [
        (0, bad, False), (1, good, False), (2, None, False), (3, good, False),
        (100, bad, True), (101, good, True), (102, None, True),
        (4, good, False), (5, None, False),
    ]
    rejected = build_packet([with_svg(i, svg, probe=p) for i, svg, p in spec], ORIGIN)
    clean = build_packet(
        [with_svg(i, None if svg == bad else svg, probe=p) for i, svg, p in spec], ORIGIN
    )
    clean_order = _order(clean)
    assert rejected.sheet_only
    assert rejected.sheet_only == [
        item_id for item_id in clean_order if item_id in rejected.sheet_only
    ]
    assert [it.item_id for it in rejected.sheet_items] == rejected.sheet_only


def test_svg_budget_drops_findings_before_any_probe() -> None:
    findings = [
        _item(i, show={"text": "t", "image_svg": _svg_of_bytes(290 * 1024)})
        for i in range(30)
    ]
    probes = [
        _item(100 + i, probe=True, show={"text": "t", "image_svg": _svg_of_bytes(290 * 1024)})
        for i in range(3)
    ]
    packet = build_packet(findings + probes, ORIGIN)
    assert {p.item_id for p in probes} <= {it.item_id for it in packet.items}
    assert packet.sheet_only == [it.item_id for it in findings[-5:]]


def test_show_rejects_verdict_keys() -> None:
    for key in ("verdict", "tag", "severity", "hint", "relayed"):
        bad = _item(0, show={"text": "ok", key: "leak"})
        with pytest.raises(PacketError):
            build_packet([bad], ORIGIN)


def test_svg_sanitize_strips_script_and_external_href() -> None:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg">'
        "<script>alert(1)</script>"
        "<foreignObject><div>x</div></foreignObject>"
        '<a href="http://evil.example/x"><rect width="5" height="5"/></a>'
        '<image href="http://evil.example/i.png"/>'
        '<rect width="3" height="3" onclick="bad()"/>'
        "</svg>"
    )
    out = sanitize_svg(svg)
    assert "<script" not in out
    assert "foreignObject" not in out
    assert 'href="http' not in out
    assert "onclick" not in out
    assert "<rect" in out


def test_svg_sanitize_rejects_unparseable() -> None:
    with pytest.raises(SvgRejected):
        sanitize_svg("<svg><not-closed")


def test_svg_sanitize_strips_external_url_in_style_keeps_local() -> None:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg">'
        '<rect width="5" height="5" style="fill:url(#a);background:url(http://evil/x)"/>'
        "</svg>"
    )
    out = sanitize_svg(svg)
    assert "evil" not in out
    assert "<rect" in out


def test_svg_sanitize_strips_external_url_in_fill_keeps_local() -> None:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg">'
        '<rect width="5" height="5" fill="url(http://evil/x.svg#p)"/>'
        '<rect width="3" height="3" fill="url(#p)"/>'
        "</svg>"
    )
    out = sanitize_svg(svg)
    assert "evil" not in out
    assert 'fill="url(#p)"' in out
    assert out.count("<rect") == 2


EVIL_CSS_VALUES = [
    r"u\rl(http://evil/x)",
    r"\75 rl(http://evil/x)",
    r"url\28 http://evil/x\29",
    'image-set("http://evil/x" 1x)',
]


@pytest.mark.parametrize("attr", ["fill", "style"])
@pytest.mark.parametrize("value", EVIL_CSS_VALUES)
def test_svg_strips_escaped_or_image_set_references(attr: str, value: str) -> None:
    xml_value = value.replace("&", "&amp;").replace('"', "&quot;")
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg">'
        f'<rect width="5" height="5" {attr}="{xml_value}"/>'
        "</svg>"
    )
    out = sanitize_svg(svg)
    assert "evil" not in out
    assert f" {attr}=" not in out
    assert "<rect" in out


def test_svg_keeps_local_url_in_fill_and_style() -> None:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg">'
        '<rect width="5" height="5" fill="url(#a)"/>'
        '<rect width="3" height="3" style="fill:url(#a)"/>'
        "</svg>"
    )
    out = sanitize_svg(svg)
    assert 'fill="url(#a)"' in out
    assert 'style="fill:url(#a)"' in out


def test_build_packet_rejected_svg_moves_item_to_sheet_only() -> None:
    bad = _item(0, show={"text": "bad", "image_svg": "<svg><not-closed"})
    good = _item(1, show={"text": "good", "image_svg": _svg_of_bytes(1024)})
    packet = build_packet([bad, good], ORIGIN)
    assert bad.item_id not in [it.item_id for it in packet.items]
    assert bad.item_id in packet.sheet_only
    assert good.item_id in [it.item_id for it in packet.items]


def test_svg_budget_moves_oversize_to_sheet_only() -> None:
    oversize = _item(0, show={"text": "big", "image_svg": _svg_of_bytes(301 * 1024)})
    small = _item(1, show={"text": "small", "image_svg": _svg_of_bytes(1024)})
    packet = build_packet([oversize, small], ORIGIN)
    assert oversize.item_id not in [it.item_id for it in packet.items]
    assert oversize.item_id in packet.sheet_only
    assert small.item_id in [it.item_id for it in packet.items]


def test_svg_packet_budget_trims_from_end_into_sheet_only() -> None:
    # Each item is just under the 300 KB per-item cap; 30 of them exceed 8 MB total.
    items = [
        _item(i, show={"text": "t", "image_svg": _svg_of_bytes(290 * 1024)})
        for i in range(30)
    ]
    packet = build_packet(items, ORIGIN)
    kept_bytes = sum(len(it.show["image_svg"].encode("utf-8")) for it in packet.items)
    assert kept_bytes <= 8 * 1024 * 1024
    assert packet.items and packet.sheet_only
    assert packet.items[0].item_id == items[0].item_id
    assert packet.sheet_only[-1] == items[-1].item_id


def test_packet_roundtrip_and_unknown_version(tmp_path: Path) -> None:
    items = [_item(i) for i in range(3)]
    packet = build_packet(items, ORIGIN)
    path = tmp_path / "packet.json"
    path.write_text(packet.to_json(), encoding="utf-8")
    assert load_packet(path) == packet

    bumped = packet.to_json().replace('"packet_v": 1', '"packet_v": 2')
    path.write_text(bumped, encoding="utf-8")
    with pytest.raises(PacketError):
        load_packet(path)


def test_oversize_item_goes_to_sheet_items_with_its_svg() -> None:
    oversize = _item(0, show={"text": "big", "image_svg": _svg_of_bytes(301 * 1024)})
    small = _item(1, show={"text": "small", "image_svg": _svg_of_bytes(1024)})
    packet = build_packet([oversize, small], ORIGIN)
    by_id = {it.item_id: it for it in packet.sheet_items}
    assert list(by_id) == [oversize.item_id]
    assert by_id[oversize.item_id].show["text"] == "big"
    assert isinstance(by_id[oversize.item_id].show["image_svg"], str)
    assert "<svg" in by_id[oversize.item_id].show["image_svg"]
    assert packet.sheet_only == [oversize.item_id]


def test_rejected_item_goes_to_sheet_items_without_svg() -> None:
    bad = _item(0, show={"text": "bad", "image_svg": "<svg><not-closed"})
    good = _item(1, show={"text": "good", "image_svg": _svg_of_bytes(1024)})
    packet = build_packet([bad, good], ORIGIN)
    assert [it.item_id for it in packet.sheet_items] == [bad.item_id]
    assert packet.sheet_items[0].show["text"] == "bad"
    assert packet.sheet_items[0].show["image_svg"] is None
    assert packet.sheet_only == [bad.item_id]


def test_packet_budget_trim_keeps_svg_in_sheet_items() -> None:
    items = [
        _item(i, show={"text": "t", "image_svg": _svg_of_bytes(290 * 1024)})
        for i in range(30)
    ]
    packet = build_packet(items, ORIGIN)
    assert [it.item_id for it in packet.sheet_items] == packet.sheet_only
    assert packet.sheet_items
    for it in packet.sheet_items:
        assert isinstance(it.show["image_svg"], str)
    assert len(packet.items) + len(packet.sheet_items) == 30


def test_roundtrip_keeps_sheet_items(tmp_path: Path) -> None:
    bad = _item(0, show={"text": "bad", "image_svg": "<svg><not-closed"})
    packet = build_packet([bad, _item(1)], ORIGIN)
    path = tmp_path / "packet.json"
    path.write_text(packet.to_json(), encoding="utf-8")
    loaded = load_packet(path)
    assert loaded == packet
    assert [it.item_id for it in loaded.sheet_items] == [bad.item_id]


def test_packet_without_sheet_items_key_loads_empty(tmp_path: Path) -> None:
    packet = build_packet([_item(0)], ORIGIN)
    data = json.loads(packet.to_json())
    del data["sheet_items"]
    path = tmp_path / "packet.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert load_packet(path).sheet_items == []


_CARD = {"card": [{"kind": "text"}], "data": {}}


def _item_with_card(i: int, *, probe: bool = False) -> RulingItem:
    base = _item(i, probe=probe)
    return RulingItem(
        item_id=base.item_id,
        feature=base.feature,
        subject_key=base.subject_key,
        is_probe=base.is_probe,
        inputs_sha256=base.inputs_sha256,
        answer=base.answer,
        show=base.show,
        adapter=base.adapter,
        card=_CARD,
    )


def test_to_json_omits_card_by_default() -> None:
    packet = build_packet([_item_with_card(0)], ORIGIN)
    assert "card" not in json.loads(packet.to_json())["items"][0]


def test_to_json_include_card_roundtrip(tmp_path: Path) -> None:
    packet = build_packet([_item_with_card(0), _item(1)], ORIGIN)
    path = tmp_path / "packet.json"
    path.write_text(packet.to_json(include_card=True), encoding="utf-8")
    loaded = load_packet(path)
    assert loaded == packet
    by_id = {it.item_id: it for it in loaded.items}
    assert by_id["feat|k0"].card == _CARD
    assert by_id["feat|k1"].card is None


def test_card_key_written_only_when_set() -> None:
    packet = build_packet([_item(0), _item(1)], ORIGIN)
    assert packet.to_json(include_card=True) == packet.to_json()


def test_load_old_packet_without_card(tmp_path: Path) -> None:
    # 0.1.19 packets have no `card` key on items or sheet items.
    old = {
        "packet_v": 1,
        "packet_id": "pkt_oldshape0001",
        "created_at": "2026-12-21T00:00:00+00:00",
        "origin": {
            "host": "test-host",
            "store_kind": "file",
            "store_path": "/tmp/store",
            "session_id": "sess-1",
            "task_id": "000000_example",
        },
        "items": [
            {
                "item_id": "feat|k0",
                "feature": "feat",
                "subject_key": "k0",
                "is_probe": False,
                "inputs_sha256": "0" * 64,
                "answer": {
                    "kind": "binary",
                    "positive": "present",
                    "negative": "absent",
                },
                "show": {"text": "text 0"},
                "adapter": "example.adapter",
            }
        ],
        "sheet_only": ["feat|k1"],
        "sheet_items": [
            {
                "item_id": "feat|k1",
                "feature": "feat",
                "subject_key": "k1",
                "is_probe": False,
                "inputs_sha256": "0" * 64,
                "answer": {
                    "kind": "binary",
                    "positive": "present",
                    "negative": "absent",
                },
                "show": {"text": "text 1"},
                "adapter": "example.adapter",
            }
        ],
    }
    path = tmp_path / "packet.json"
    path.write_text(json.dumps(old), encoding="utf-8")
    loaded = load_packet(path)
    assert loaded.items
    assert all(it.card is None for it in loaded.items)
    assert loaded.sheet_items
    assert all(it.card is None for it in loaded.sheet_items)
