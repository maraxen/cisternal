"""Page mode renders through doquet (doquet/2); records still import cleanly.

The fixture `fixtures/doquet_record.json` has the shape `ArtifactRulingChannel`
writes (`doquet/src/ruling/ArtifactRulingChannel.ts`, record built at ~L398):
`item_id = client_id`, plus `rev` and `epistemic_mode`, stored under doc id
sha256(packet_id + U+001F + client_id)[:32] in the `cisternal_rulings` collection.
"""

from __future__ import annotations

import hashlib
import json
import re
import socket
from dataclasses import replace
from pathlib import Path
from typing import Any

import doquet
import jsonschema
import pytest

from cisternal.shadow.ruling.doquet_v2 import client_id_for, to_ruling_v2
from cisternal.shadow.ruling.importer import import_labels
from cisternal.shadow.ruling.packet import (
    Origin,
    PacketError,
    RulingItem,
    RulingPacket,
    build_packet,
)
from cisternal.shadow.ruling.render import render

FIXTURE = Path(__file__).parent / "fixtures" / "doquet_record.json"
CURRENT = "f" * 64
PAGE_URL = "https://claude.ai/artifact/test-ruling-page"
_PACKET_TAG = re.compile(
    r'<script type="application/json" id="mrx-ruling-packet">(.*?)</script>', re.S
)
CARD = {
    "card": [
        {"id": "root", "component": "Card", "children": ["t"]},
        {"id": "t", "component": "Text", "text": {"@path": "/item/body"}},
    ],
    "data": {"item": {"body": "synthetic"}},
}


def _item(key: str = "k1", *, show: dict[str, Any] | None = None, probe: bool = False) -> RulingItem:
    return RulingItem(
        item_id=f"feat|{key}",
        feature="feat",
        subject_key=key,
        is_probe=probe,
        inputs_sha256=CURRENT,
        answer={"kind": "binary", "positive": "present", "negative": "absent"},
        show=show if show is not None else {"text": f"text {key}", "image_svg": None},
        adapter="cisternal.records",
        card=CARD,
    )


def _origin(records: Path) -> Origin:
    return Origin(
        host=socket.gethostname(),
        store_kind="cisternal_records",
        store_path=str(records.resolve()),
        session_id="sess-1",
        task_id="261215_ruling-cards-base",
    )


def _packet(tmp_path: Path, items: list[RulingItem] | None = None):  # noqa: ANN202
    return build_packet(items or [_item("k1", probe=True), _item("k2")], _origin(tmp_path / "logs"))


def _embedded(html: str) -> dict[str, Any]:
    matches = _PACKET_TAG.findall(html)
    assert len(matches) == 1
    return json.loads(matches[0])


def test_to_ruling_v2_validates_against_schema(tmp_path: Path) -> None:
    packet = _packet(tmp_path)
    schema = json.loads(Path(doquet.RULING_V2_SCHEMA_PATH).read_text(encoding="utf-8"))
    doc = to_ruling_v2(packet)
    assert list(jsonschema.Draft202012Validator(schema).iter_errors(doc)) == []
    assert doc["schema"] == "doquet/2"
    assert doc["epistemic_mode"] == "blind"
    assert doquet.v2.validate(doc) == []


def test_forbidden_show_key_still_refused(tmp_path: Path) -> None:
    bad = _item("k1", show={"text": "t", "verdict": True})
    with pytest.raises(PacketError):
        build_packet([bad], _origin(tmp_path))


def test_render_page_uses_doquet_shell(tmp_path: Path) -> None:
    packet = _packet(tmp_path)
    html = render(packet, "page")
    assert html.startswith("<!DOCTYPE html>")
    assert html.count('id="mrx-ruling-packet"') == 1
    assert _embedded(html)["packet_id"] == packet.packet_id


def test_page_packet_omits_probe_and_subject_key(tmp_path: Path) -> None:
    packet = _packet(tmp_path)
    html = render(packet, "page")
    assert '"is_probe"' not in html
    assert '"subject_key"' not in html
    doc = _embedded(html)
    for item in [*doc["items"], *doc["sheet_items"]]:
        assert "is_probe" not in item
        assert "subject_key" not in item
    # The local packet (what the importer reads) keeps them.
    probe = next(it for it in packet.items if it.is_probe)
    assert probe.subject_key == "k1"


def test_sheet_items_svg_not_on_page_and_packet_unmutated(tmp_path: Path) -> None:
    svg_item = _item("k3", show={"text": "t", "image_svg": "<svg xmlns='http://www.w3.org/2000/svg'/>"})
    packet = _packet(tmp_path, [svg_item])
    packet.sheet_items.append(svg_item)
    html = render(packet, "page")
    doc = _embedded(html)
    assert set(doc["sheet_items"][0]) == {"item_id", "text"}
    assert "image_svg" not in json.dumps(doc["sheet_items"])
    assert packet.sheet_items[0].show["image_svg"] is not None


def _write_channel_doc(out_dir: Path, record: dict[str, Any]) -> None:
    coll = out_dir / "cisternal_rulings"
    coll.mkdir(parents=True, exist_ok=True)
    doc_id = hashlib.sha256(
        f"{record['packet_id']}\u001f{record['client_id']}".encode()
    ).hexdigest()[:32]
    (coll / f"{doc_id}.json").write_text(json.dumps(record), encoding="utf-8")


def _verdict(records: Path, key: str) -> None:
    records.mkdir(parents=True, exist_ok=True)
    rec = {
        "name": "shadow.verdict",
        "ts": 1.0,
        "fields": {"feature": "feat", "subject_key": key, "verdict": True, "inputs_sha256": CURRENT},
    }
    with (records / "events.verdict.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")


@pytest.fixture(autouse=True)
def _no_pipeline_leak() -> Any:
    from cisternal.telemetry.pipeline import shutdown_pipeline

    shutdown_pipeline()
    yield
    shutdown_pipeline()


def test_page_item_id_is_derived(tmp_path: Path) -> None:
    packet = _packet(tmp_path)
    doc = _embedded(render(packet, "page"))
    real_ids = [item.item_id for item in packet.items]
    assert [entry["item_id"] for entry in doc["items"]] == [
        client_id_for(packet.packet_id, real_id) for real_id in real_ids
    ]
    dumped = json.dumps(doc)
    for real_id in real_ids:
        assert real_id not in dumped


def test_doquet_channel_record_imports_cleanly(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _verdict(records, "k1")
    packet = build_packet([_item("k1")], _origin(records))
    record = json.loads(FIXTURE.read_text(encoding="utf-8"))
    record["packet_id"] = packet.packet_id
    # Channel invariant: item_id == client_id == the page item's derived id.
    page_item = _embedded(render(packet, "page"))["items"][0]
    record["client_id"] = record["item_id"] = page_item["item_id"]
    assert page_item["item_id"] == client_id_for(packet.packet_id, "feat|k1")
    out_dir = tmp_path / "page_export"
    _write_channel_doc(out_dir, record)

    report = import_labels(
        out_dir, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )

    assert report.refused == {}
    assert report.imported == ["feat|k1"]
    labels = [
        json.loads(line)["fields"]
        for p in records.glob("events.*.jsonl")
        for line in p.read_text(encoding="utf-8").splitlines()
        if '"shadow.label"' in line
    ]
    assert len(labels) == 1
    assert labels[0]["label_source"] == "owner_confirmed"
    assert labels[0]["label"] is True


def test_skipped_channel_record_is_deferred_not_refused(tmp_path: Path) -> None:
    """M-6: a skip arrives as `skipped: true` top-level AND `answer.skipped`.

    An owner skip means "not ruled yet": the item is deferred (not refused),
    stays open, and writes no label.
    """
    records = tmp_path / "logs"
    _verdict(records, "k1")
    packet = build_packet([_item("k1")], _origin(records))
    record = json.loads(FIXTURE.read_text(encoding="utf-8"))
    record.update(packet_id=packet.packet_id, answer={"skipped": True}, skipped=True)
    out_dir = tmp_path / "page_export"
    _write_channel_doc(out_dir, record)

    report = import_labels(
        out_dir, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )

    assert report.imported == []
    assert report.deferred == ["feat|k1"]
    assert report.still_open == ["feat|k1"]
    assert report.refused == {}
    assert not any(p.read_text() and '"shadow.label"' in p.read_text() for p in records.glob("events.*.jsonl"))


def _triage_item(key: str) -> RulingItem:
    return _item(key, show={"text": f"t {key}", "triage_meta": {"batch_kind": "ack", "raw": {"source": "x"}}})


def test_triage_packet_renders_in_triage_mode(tmp_path: Path) -> None:
    packet = _packet(tmp_path, [_triage_item("k1"), _triage_item("k2")])
    html = render(packet, "page")
    doc = _embedded(html)
    assert doc["epistemic_mode"] == "triage"
    assert '"is_probe"' not in html
    schema = json.loads(Path(doquet.RULING_V2_SCHEMA_PATH).read_text(encoding="utf-8"))
    assert list(jsonschema.Draft202012Validator(schema).iter_errors(doc)) == []
    assert doc["schema"] == "doquet/2"


def test_non_triage_packet_stays_blind(tmp_path: Path) -> None:
    assert _embedded(render(_packet(tmp_path), "page"))["epistemic_mode"] == "blind"
    empty = build_packet([], _origin(tmp_path / "logs"))
    assert to_ruling_v2(empty)["epistemic_mode"] == "blind"


def test_mixed_packet_is_refused(tmp_path: Path) -> None:
    packet = _packet(tmp_path, [_triage_item("k1"), _item("k2")])
    with pytest.raises(PacketError, match="mixed_epistemic_mode"):
        to_ruling_v2(packet)


def test_blind_packet_with_nested_forbidden_key_still_refused(tmp_path: Path) -> None:
    # Positive control: the same card with a harmless nested key renders.
    ok_card = {
        "card": list(CARD["card"]),
        "data": {"item": {"body": "synthetic", "nested": {"other": "fine"}}},
    }
    ok_packet = _packet(tmp_path, [replace(_item("k1"), card=ok_card)])
    assert _embedded(render(ok_packet, "page"))["epistemic_mode"] == "blind"

    leak_card = {
        "card": list(CARD["card"]),
        "data": {"item": {"body": "synthetic", "nested": {"reason": "leak"}}},
    }
    bad = _item("k1")
    packet = _packet(tmp_path, [replace(bad, card=leak_card)])
    with pytest.raises((PacketError, doquet.PacketError), match="forbidden key"):
        render(packet, "page")


def test_null_show_triage_meta_renders_blind(tmp_path: Path) -> None:
    item = _item("k1", show={"text": "x", "triage_meta": None})
    packet = _packet(tmp_path, [item])
    html = render(packet, "page")
    assert _embedded(html)["epistemic_mode"] == "blind"
    # Check the items, not the whole packet: tmp_path (in origin.store_path) embeds the test name.
    doc = _embedded(html)
    assert "triage_meta" not in json.dumps([*doc["items"], *doc["sheet_items"]])
    # The caller's packet keeps the explicit null.
    assert packet.items[0].show == {"text": "x", "triage_meta": None}


def test_non_dict_triage_meta_refused(tmp_path: Path) -> None:
    packet = _packet(tmp_path, [_item("k1", show={"text": "t", "triage_meta": "yes"})])
    with pytest.raises(PacketError, match="invalid_triage_meta"):
        to_ruling_v2(packet)


def test_non_dict_show_is_not_triage(tmp_path: Path) -> None:
    # RulingItem is a plain dataclass, so a non-dict show can be constructed
    # directly; build_packet assumes a dict show and is bypassed here.
    odd = RulingItem(
        item_id="feat|k9",
        feature="feat",
        subject_key="k9",
        is_probe=False,
        inputs_sha256=CURRENT,
        answer={"kind": "binary", "positive": "present", "negative": "absent"},
        show="plain text",  # type: ignore[arg-type]
        adapter="cisternal.records",
        card=CARD,
    )
    packet = RulingPacket(
        packet_id="pkt_0000000000000000",
        created_at="2026-12-16T00:00:00+00:00",
        origin=_origin(tmp_path / "logs"),
        items=[odd],
        sheet_only=[],
    )
    assert to_ruling_v2(packet)["epistemic_mode"] == "blind"
