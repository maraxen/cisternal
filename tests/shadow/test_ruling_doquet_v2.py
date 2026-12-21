"""Page mode renders a doquet/2 packet when every page item has a v2 card."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import socket
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import doquet
import jsonschema
import pytest

import cisternal.shadow.ruling.adapters as adapters_mod
from cisternal.cli import app
from cisternal.shadow.ruling.adapters import OwnerRuling
from cisternal.shadow.ruling.doquet_v2 import client_id_for, resolve_client_ids, to_ruling_v2
from cisternal.shadow.ruling.importer import import_labels
from cisternal.shadow.ruling.packet import (
    Origin,
    PacketError,
    RulingItem,
    RulingPacket,
    build_packet,
    load_packet,
)
from cisternal.shadow.ruling.render import render

CURRENT = "f" * 64
PAGE_URL = "https://claude.ai/artifact/test-ruling-page"
V2_FIXTURE = Path(__file__).parent / "fixtures" / "doquet_v2_record.json"
LOGGER = "cisternal.shadow.ruling"
_PACKET_TAG = re.compile(
    r'<script type="application/json" id="(?:mrx-ruling-packet|packet)">(.*?)</script>', re.S
)
CARD = {
    "card": [
        {"id": "root", "component": "Card", "children": ["t"]},
        {"id": "t", "component": "Text", "text": {"@path": "/item/body"}},
    ],
    "data": {"item": {"body": "synthetic"}},
}
SHEET_CARD = {
    "card": [
        {"id": "root", "component": "Card", "children": ["t"]},
        {"id": "t", "component": "Text", "text": {"@path": "/item/body"}},
    ],
    "data": {"item": {"body": "sheet-card-marker-9f3a"}},
}


def _origin(records: Path) -> Origin:
    return Origin(
        host=socket.gethostname(),
        store_kind="cisternal_records",
        store_path=str(records.resolve()),
        session_id="sess-1",
        task_id="261124_shadow-ruling-ui",
    )


def _binary(
    key: str = "subj-alpha",
    *,
    adapter: str = "cisternal.records",
    card: dict[str, Any] | None = CARD,
    show: dict[str, Any] | None = None,
    probe: bool = False,
) -> RulingItem:
    return RulingItem(
        item_id=f"feat|{key}",
        feature="feat",
        subject_key=key,
        is_probe=probe,
        inputs_sha256=CURRENT,
        answer={"kind": "binary", "positive": "present", "negative": "absent"},
        show=show if show is not None else {"text": f"text {key}", "image_svg": None},
        adapter=adapter,
        card=card,
    )


def _tags(
    key: str = "subj-beta",
    *,
    adapter: str = "cisternal.records",
    card: dict[str, Any] | None = CARD,
    severities: list[str] | None = None,
    show: dict[str, Any] | None = None,
) -> RulingItem:
    answer: dict[str, Any] = {"kind": "tags", "tags": ["hype", "jargon"]}
    if severities is not None:
        answer["severities"] = severities
        answer["allow_rewrite"] = True
    return RulingItem(
        item_id=f"tone|{key}",
        feature="tone",
        subject_key=key,
        is_probe=False,
        inputs_sha256=CURRENT,
        answer=answer,
        show=show if show is not None else {"text": f"text {key}", "image_svg": None},
        adapter=adapter,
        card=card,
    )


def _packet(tmp_path: Path, items: list[RulingItem] | None = None) -> RulingPacket:
    return build_packet(items or [_binary(probe=True), _tags()], _origin(tmp_path / "logs"))


def _embedded(html: str) -> dict[str, Any]:
    matches = _PACKET_TAG.findall(html)
    assert len(matches) == 1
    return json.loads(matches[0])


def _triage_show(key: str) -> dict[str, Any]:
    return {"text": f"t {key}", "triage_meta": {"batch_kind": "ack", "raw": {"source": "x"}}}


def test_all_cards_render_v2(tmp_path: Path) -> None:
    html = render(_packet(tmp_path), "page")
    assert _embedded(html)["schema"] == "doquet/2"


def test_v2_packet_id_is_local_id(tmp_path: Path) -> None:
    packet = _packet(tmp_path)
    assert to_ruling_v2(packet)["packet_id"] == packet.packet_id


def test_v2_hides_real_ids(tmp_path: Path) -> None:
    packet = _packet(tmp_path)
    doc = to_ruling_v2(packet)
    dumped = json.dumps(doc)
    for item in [*packet.items, *packet.sheet_items]:
        assert item.item_id not in dumped
        assert item.subject_key not in dumped
    assert '"subject_key"' not in dumped
    assert '"is_probe"' not in dumped
    real_ids = [item.item_id for item in packet.items]
    assert [entry["item_id"] for entry in doc["items"]] == [
        client_id_for(packet.packet_id, real_id) for real_id in real_ids
    ]


def test_v2_validates(tmp_path: Path) -> None:
    schema = json.loads(Path(doquet.RULING_V2_SCHEMA_PATH).read_text(encoding="utf-8"))
    blind = _packet(tmp_path)
    triage = _packet(
        tmp_path,
        [
            _binary("subj-t1", show=_triage_show("subj-t1")),
            _tags("subj-t2", show=_triage_show("subj-t2")),
        ],
    )
    for packet in (blind, triage):
        doc = to_ruling_v2(packet)
        assert doquet.v2.validate(doc) == []
        jsonschema.validate(doc, schema)
        assert doc["epistemic_mode"] == (
            "triage" if packet is triage else "blind"
        )


def test_binary_saves_value_choices(tmp_path: Path) -> None:
    packet = _packet(tmp_path, [_binary("subj-bin")])
    ruling = to_ruling_v2(packet)["items"][0]["ruling"]
    values = [choice["value"] for choice in ruling["choices"]]
    assert values == ["present", "absent"]
    assert ruling["positive"] == "present"
    assert ruling["negative"] == "absent"


def test_tags_without_severities_defaults(tmp_path: Path) -> None:
    packet = _packet(tmp_path, [_tags("subj-tags")])
    doc = to_ruling_v2(packet)
    ruling = doc["items"][0]["ruling"]
    assert ruling["severities"] == ["clear", "mild"]
    assert doquet.v2.validate(doc) == []


def test_mixed_cards_fall_back_to_v1(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    packet = _packet(
        tmp_path,
        [
            _binary("subj-carded", adapter="adapter.with.card"),
            _binary("subj-plain", adapter="adapter.without.card", card=None),
        ],
    )
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        html = render(packet, "page")
    doc = _embedded(html)
    assert doc["schema_version"] == "ruling.v1"
    messages = [record.getMessage() for record in caplog.records if record.name == LOGGER]
    assert any("adapter.without.card" in message for message in messages)
    assert not any("adapter.with.card" in message for message in messages)


def test_unmapped_kind_falls_back_to_v1(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    item = replace(
        _binary("subj-classify", adapter="adapter.classify"),
        answer={"kind": "classify", "options": ["fixed", "accepted"]},
    )
    packet = _packet(tmp_path, [item])
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        html = render(packet, "page")
    assert _embedded(html)["schema_version"] == "ruling.v1"
    messages = [record.getMessage() for record in caplog.records if record.name == LOGGER]
    assert any("adapter.classify" in message for message in messages)


def test_no_cards_no_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    packet = _packet(
        tmp_path,
        [_binary("subj-a", card=None), _binary("subj-b", card=None)],
    )
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        html = render(packet, "page")
    assert _embedded(html)["schema_version"] == "ruling.v1"
    assert [record for record in caplog.records if record.name == LOGGER] == []


def test_empty_packet_stays_v1(tmp_path: Path) -> None:
    packet = build_packet([], _origin(tmp_path / "logs"))
    doc = _embedded(render(packet, "page"))
    assert doc["schema_version"] == "ruling.v1"
    assert "schema" not in doc or doc.get("schema") != "doquet/2"


def test_sheet_items_text_only(tmp_path: Path) -> None:
    svg = "<svg><desc>SHEETSVG</desc>"
    sheet = _binary(
        "subj-sheet",
        show={"text": "sheet only text", "image_svg": svg},
        card=CARD,
    )
    packet = build_packet([sheet, _binary("subj-page")], _origin(tmp_path / "logs"))
    assert [item.item_id for item in packet.sheet_items] == [sheet.item_id]
    doc = to_ruling_v2(packet)
    assert len(doc["sheet_items"]) == 1
    entry = doc["sheet_items"][0]
    assert set(entry) == {"item_id", "text"}
    assert entry["text"] == "sheet only text"
    assert entry["item_id"] == client_id_for(packet.packet_id, sheet.item_id)
    dumped = json.dumps(doc)
    assert "SHEETSVG" not in dumped
    assert sheet.item_id not in dumped
    page = _embedded(render(packet, "page"))
    assert page["sheet_items"][0] == entry


def test_card_absent_from_v1_and_sheet(tmp_path: Path) -> None:
    packet = _packet(
        tmp_path,
        [
            _binary("subj-carded"),
            _binary("subj-plain", card=None),
        ],
    )
    fallback = _embedded(render(packet, "page"))
    sheet = _embedded(render(packet, "sheet"))
    for doc in (fallback, sheet):
        dumped = json.dumps(doc)
        assert '"card"' not in dumped
        for item in [*doc.get("items", []), *doc.get("sheet_items", [])]:
            assert "card" not in item


def test_sheet_item_card_not_shipped(tmp_path: Path) -> None:
    sheet = replace(
        _binary(
            "subj-sheet-card",
            show={"text": "sheet card text", "image_svg": "<svg><not-closed"},
        ),
        card=SHEET_CARD,
    )
    page_ready = _packet(tmp_path, [_binary("subj-page"), sheet])
    assert page_ready.sheet_items
    assert page_ready.sheet_items[0].card == SHEET_CARD

    v2_doc = _embedded(render(page_ready, "page"))
    assert v2_doc["schema"] == "doquet/2"
    assert "sheet-card-marker-9f3a" not in json.dumps(v2_doc)
    assert '"card"' not in json.dumps(v2_doc["sheet_items"])

    fallback_packet = _packet(
        tmp_path,
        [_binary("subj-plain", card=None), sheet],
    )
    v1_doc = _embedded(render(fallback_packet, "page"))
    assert v1_doc["schema_version"] == "ruling.v1"
    assert "sheet-card-marker-9f3a" not in json.dumps(v1_doc)
    assert '"card"' not in json.dumps(v1_doc)

    dumped = page_ready.to_json()
    assert "sheet-card-marker-9f3a" not in dumped
    assert '"card"' not in dumped
    with_card = json.loads(page_ready.to_json(include_card=True))
    assert with_card["sheet_items"][0]["card"] == SHEET_CARD


class _FakeAdapter:
    name = "fake"
    store_kind = "cisternal_records"

    def __init__(self, items: list[RulingItem]) -> None:
        self._items = items

    def open_items(self, store: Path, limit: int) -> list[RulingItem]:
        return self._items[:limit]


class _FakeEntryPoint:
    def __init__(self, name: str, obj: object) -> None:
        self.name = name
        self._obj = obj

    def load(self) -> object:
        return self._obj


@pytest.fixture
def register_adapter(monkeypatch: pytest.MonkeyPatch):
    def _register(items: list[RulingItem]) -> None:
        eps = [_FakeEntryPoint("fake", _FakeAdapter(items))]
        monkeypatch.setattr(
            adapters_mod,
            "entry_points",
            lambda group: eps if group == adapters_mod.ADAPTER_GROUP else [],
        )

    return _register


def test_cli_packet_then_page_reaches_v2(
    tmp_path: Path, register_adapter, capsys: pytest.CaptureFixture[str]
) -> None:
    register_adapter([_binary("subj-cli", adapter="fake")])
    store = tmp_path / "store"
    store.mkdir()
    packet_path = tmp_path / "ruling_packet.json"
    page_path = tmp_path / "ruling_page.html"

    with pytest.raises(SystemExit) as exit_info:
        app(
            [
                "shadow",
                "packet",
                "--adapter",
                "fake",
                "--store",
                str(store),
                "--out",
                str(packet_path),
                "--session-id",
                "sess-1",
                "--task-id",
                "261124_shadow-ruling-ui",
            ]
        )
    assert exit_info.value.code in (0, None)
    capsys.readouterr()
    loaded = load_packet(packet_path)
    assert loaded.items[0].card == CARD

    with pytest.raises(SystemExit) as exit_info:
        app(["shadow", "page", "--packet", str(packet_path), "--out", str(page_path)])
    assert exit_info.value.code in (0, None)
    summary = json.loads(capsys.readouterr().out)
    assert summary["schema"] == "doquet/2"
    assert _embedded(page_path.read_text(encoding="utf-8"))["schema"] == "doquet/2"


def _card_with_text(text: str) -> dict[str, Any]:
    return {
        "card": [
            {"id": "root", "component": "Card", "children": ["t"]},
            {"id": "t", "component": "Text", "text": text},
        ],
        "data": {"item": {"body": "synthetic"}},
    }


def test_card_leaking_item_id_refused(tmp_path: Path) -> None:
    item = _binary("subj-card-leak", adapter="adapter.alpha")
    packet = _packet(tmp_path, [replace(item, card=_card_with_text(item.item_id))])
    with pytest.raises(PacketError) as exc:
        to_ruling_v2(packet)
    message = str(exc.value)
    assert message == "adapter adapter.alpha cannot ship doquet/2: real identifier in card"
    assert item.item_id not in message
    assert item.subject_key not in message


def test_data_leaking_subject_key_refused(tmp_path: Path) -> None:
    item = _binary("subject-key-long", adapter="adapter.beta")
    leak_card = {
        "card": list(CARD["card"]),
        "data": {"item": {"body": item.subject_key}},
    }
    packet = _packet(tmp_path, [replace(item, card=leak_card)])
    with pytest.raises(PacketError) as exc:
        to_ruling_v2(packet)
    message = str(exc.value)
    assert message == "adapter adapter.beta cannot ship doquet/2: real identifier in data"
    assert item.item_id not in message
    assert item.subject_key not in message


def test_sheet_text_leaking_item_id_refused(tmp_path: Path) -> None:
    sheet = _binary(
        "subj-sheet-leak",
        adapter="adapter.gamma",
        show={"text": "see feat|subj-sheet-leak", "image_svg": "<svg><not-closed"},
    )
    packet = build_packet(
        [sheet, _binary("subj-page-ok")],
        _origin(tmp_path / "logs"),
    )
    assert [entry.item_id for entry in packet.sheet_items] == [sheet.item_id]
    with pytest.raises(PacketError) as exc:
        to_ruling_v2(packet)
    message = str(exc.value)
    assert message == "adapter adapter.gamma cannot ship doquet/2: real identifier in text"
    assert sheet.item_id not in message
    assert sheet.subject_key not in message


def test_facets_leaking_subject_key_refused(tmp_path: Path) -> None:
    key = "subject-key-long"
    item = replace(
        _binary(key, adapter="adapter.delta"),
        feature=key,
        item_id=f"{key}|{key}",
    )
    packet = _packet(tmp_path, [item])
    with pytest.raises(PacketError) as exc:
        to_ruling_v2(packet)
    message = str(exc.value)
    assert message == "adapter adapter.delta cannot ship doquet/2: real identifier in facets"
    assert item.item_id not in message
    assert item.subject_key not in message


def test_escaped_id_leak_refused(tmp_path: Path) -> None:
    item = _binary('subj"escaped', adapter="adapter.epsilon")
    packet = _packet(tmp_path, [replace(item, card=_card_with_text(item.item_id))])
    with pytest.raises(PacketError) as exc:
        to_ruling_v2(packet)
    message = str(exc.value)
    assert message == "adapter adapter.epsilon cannot ship doquet/2: real identifier in card"
    assert item.item_id not in message
    assert item.subject_key not in message


def test_short_subject_key_not_scanned(tmp_path: Path) -> None:
    item = _binary("k1", adapter="adapter.short")
    packet = _packet(tmp_path, [replace(item, card=_card_with_text("label k1"))])
    doc = to_ruling_v2(packet)
    assert doc["schema"] == "doquet/2"
    assert _embedded(render(packet, "page"))["schema"] == "doquet/2"


def test_binary_missing_positive_falls_back(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    item = replace(
        _binary("subj-nopos", adapter="adapter.binary"),
        answer={"kind": "binary", "negative": "absent"},
    )
    packet = _packet(tmp_path, [item])
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        html = render(packet, "page")
    assert _embedded(html)["schema_version"] == "ruling.v1"
    messages = [record.getMessage() for record in caplog.records if record.name == LOGGER]
    assert any("adapter.binary" in message for message in messages)


def test_tags_missing_tags_falls_back(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    item = replace(
        _tags("subj-notags", adapter="adapter.tags"),
        answer={"kind": "tags"},
    )
    packet = _packet(tmp_path, [item])
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        html = render(packet, "page")
    assert _embedded(html)["schema_version"] == "ruling.v1"
    messages = [record.getMessage() for record in caplog.records if record.name == LOGGER]
    assert any("adapter.tags" in message for message in messages)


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


def _v2_channel_record(packet: RulingPacket, item: RulingItem) -> dict[str, Any]:
    record = json.loads(V2_FIXTURE.read_text(encoding="utf-8"))
    derived = client_id_for(packet.packet_id, item.item_id)
    record["packet_id"] = packet.packet_id
    record["item_id"] = derived
    record["client_id"] = derived
    return record


def test_v2_channel_record_imports(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    item = _binary("subj-alpha")
    _verdict(records, item.subject_key)
    packet = build_packet([item], _origin(records))
    record = _v2_channel_record(packet, item)
    page_item = _embedded(render(packet, "page"))["items"][0]
    assert record["client_id"] == record["item_id"] == page_item["item_id"]
    out_dir = tmp_path / "page_export"
    _write_channel_doc(out_dir, record)

    report = import_labels(
        out_dir, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )

    assert report.refused == {}
    assert report.imported == [item.item_id]
    labels = [
        json.loads(line)["fields"]
        for p in records.glob("events.*.jsonl")
        for line in p.read_text(encoding="utf-8").splitlines()
        if '"shadow.label"' in line
    ]
    assert len(labels) == 1
    assert labels[0]["label_source"] == "owner_confirmed"
    assert labels[0]["label"] is True


def test_v2_record_labels_out(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    item = _binary("subj-alpha")
    packet = build_packet([item], _origin(records))
    record = _v2_channel_record(packet, item)
    out_dir = tmp_path / "page_export"
    _write_channel_doc(out_dir, record)
    labels_out = tmp_path / "labels.jsonl"

    report = import_labels(
        out_dir, packet, confirm_owner=False, labels_out=labels_out, records_dir=records,
        page_url=PAGE_URL,
    )

    assert report.refused == {}
    assert report.imported == [item.item_id]
    lines = [
        json.loads(line)
        for line in labels_out.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 1
    assert lines[0]["fields"]["feature"] == item.feature
    assert lines[0]["fields"]["subject_key"] == item.subject_key


def test_unknown_derived_id_refused(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    item = _binary("subj-alpha")
    _verdict(records, item.subject_key)
    packet = build_packet([item], _origin(records))
    unknown = "0123456789abcdef"
    assert unknown != client_id_for(packet.packet_id, item.item_id)
    record = json.loads(V2_FIXTURE.read_text(encoding="utf-8"))
    record["packet_id"] = packet.packet_id
    record["item_id"] = unknown
    record["client_id"] = unknown
    out_dir = tmp_path / "page_export"
    _write_channel_doc(out_dir, record)

    report = import_labels(
        out_dir, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )

    assert report.imported == []
    assert report.refused[unknown] == "unknown_item"
    assert unknown in report.refused


def test_resolve_client_ids_does_not_mutate(tmp_path: Path) -> None:
    packet = _packet(tmp_path, [_binary("subj-alpha")])
    item = packet.items[0]
    derived = client_id_for(packet.packet_id, item.item_id)
    ruling = OwnerRuling(
        item_id=derived,
        answer={"kind": "binary", "value": "present"},
        rewrite=None,
        viewer_id="owner-1",
        ruled_at="2026-12-15T10:00:00.000Z",
        doc_version=1,
        source_path="page",
        packet_id=packet.packet_id,
    )
    rulings = [ruling]
    before_list = list(rulings)
    before_ruling = asdict(ruling)

    resolved = resolve_client_ids(rulings, packet)

    assert rulings == before_list
    assert rulings[0] is ruling
    assert asdict(ruling) == before_ruling
    assert resolved[0] is not ruling
    assert resolved[0].item_id == item.item_id
    assert ruling.item_id == derived
