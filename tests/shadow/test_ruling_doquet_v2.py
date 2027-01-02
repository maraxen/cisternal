"""Page mode renders a doquet/2 packet. Every page item needs a card."""

from __future__ import annotations

import hashlib
import json
import re
import socket
from dataclasses import asdict, replace
from importlib.metadata import version
from pathlib import Path
from typing import Any

import doquet
import jsonschema
import pytest

import cisternal.shadow.ruling.adapters as adapters_mod
from cisternal.cli import app
from cisternal.shadow.ruling.adapters import OwnerRuling
from cisternal.shadow.ruling.doquet_v2 import (
    client_id_for,
    resolve_client_ids,
    to_ruling_v2,
    v2_ready,
)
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
        task_id="000000_example",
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


def test_v2_ruling_keeps_answer_fields(tmp_path: Path) -> None:
    binary = replace(
        _binary(
            "subj-fields-bin",
            adapter="example.adapter",
            show=_triage_show("subj-fields-bin"),
        ),
        answer={
            "kind": "binary",
            "positive": "present",
            "negative": "absent",
            "labels": {"present": "Real bug", "absent": "Noise"},
            "swipe": {"left": "absent", "right": "present"},
            "irreversible": ["present"],
            "note": "optional",
        },
    )
    tags = replace(
        _tags(
            "subj-fields-tags",
            adapter="example.adapter",
            show=_triage_show("subj-fields-tags"),
        ),
        answer={
            "kind": "tags",
            "tags": ["hype", "jargon"],
            "severities": ["clear", "mild"],
            "allow_rewrite": True,
            "labels": {"hype": "Hype", "jargon": "Jargon"},
            "swipe": {"left": "hype", "right": "jargon"},
            "irreversible": ["hype"],
            "note": "required",
            "default_verdicts": {"hype": "mild"},
            "default_rewrite": "rewrite me",
        },
    )
    packet = _packet(tmp_path, [binary, tags])
    v2_items = to_ruling_v2(packet)["items"]
    binary_keys = ("labels", "swipe", "irreversible", "note")
    tags_keys = (*binary_keys, "allow_rewrite", "default_verdicts", "default_rewrite")
    for key in binary_keys:
        assert v2_items[0]["ruling"][key] == binary.answer[key]
    for key in tags_keys:
        assert v2_items[1]["ruling"][key] == tags.answer[key]


@pytest.mark.skipif(
    tuple(int(part) for part in version("doquet").split(".")[:2]) < (0, 7),
    reason="doquet refuses prefilled blind answers from 0.7",
)
@pytest.mark.parametrize(
    "prefill",
    [{"default_verdicts": {"hype": "mild"}}, {"default_rewrite": "rewrite me"}],
    ids=["default_verdicts", "default_rewrite"],
)
def test_blind_packet_refuses_a_prefilled_answer(
    tmp_path: Path, prefill: dict[str, Any]
) -> None:
    """A blind page must not start with an answer filled in; the error names the adapter."""
    item = _tags("subj-prefill", adapter="example.adapter", severities=["clear", "mild"])
    packet = _packet(tmp_path, [replace(item, answer={**item.answer, **prefill})])
    with pytest.raises(PacketError) as caught:
        to_ruling_v2(packet)
    message = str(caught.value)
    assert "example.adapter" in message
    assert next(iter(prefill)) in message


def test_tags_without_allow_rewrite_keeps_default(tmp_path: Path) -> None:
    packet = _packet(tmp_path, [_tags("subj-tags")])
    ruling = to_ruling_v2(packet)["items"][0]["ruling"]
    assert "allow_rewrite" not in ruling


_KIND_ANSWERS: dict[str, dict[str, Any]] = {
    "binary": {"kind": "binary", "positive": "present", "negative": "absent"},
    "tags": {"kind": "tags", "tags": ["hype", "jargon"]},
    "classify": {
        "kind": "classify",
        "options": ["fixed", "accepted"],
        "batch_kind": "classify",
    },
    "choice": {"kind": "choice", "choices": ["keep", "drop"]},
    "ack": {"kind": "ack", "actions": ["ack"], "feedback_kind": "general"},
    "approve": {
        "kind": "approve",
        "actions": ["approve", "dismiss"],
        "flow_lock": True,
        "batch_kind": "promote_relayed",
        "allow_dismiss": True,
        "candidates": [{"figure_id": "fig-a", "title": "Candidate A"}],
    },
    "preview": {"kind": "preview", "command": "echo x"},
    "conflict_choice": {
        "kind": "conflict_choice",
        "tags": ["hype"],
        "severities": ["clear", "mild"],
        "candidates": [{"ruling_id": "cand-1", "verdicts": {"hype": "mild"}}],
    },
}
_EXPECTED_RULING_KIND = {
    "binary": "choice",
    "classify": "choice",
    "choice": "choice",
    "conflict_choice": "conflict",
}


def _item_with_answer(
    key: str,
    answer: dict[str, Any],
    *,
    adapter: str = "cisternal.records",
    show: dict[str, Any] | None = None,
) -> RulingItem:
    return replace(
        _binary(key, adapter=adapter, show=show),
        answer=answer,
    )


@pytest.mark.parametrize(
    "kind",
    ["binary", "tags", "classify", "ack", "approve", "preview", "conflict_choice", "choice"],
)
def test_every_answer_kind_ships_v2(tmp_path: Path, kind: str) -> None:
    show = None
    if kind in {"conflict_choice", "approve"}:
        # Blind packets refuse the candidates key; those candidates ship in triage.
        show = {"text": f"text subj-{kind}", "triage_meta": {}}
    packet = _packet(
        tmp_path,
        [_item_with_answer(f"subj-{kind}", _KIND_ANSWERS[kind], show=show)],
    )
    assert v2_ready(packet) == (True, [])
    doc = to_ruling_v2(packet)
    assert doquet.v2.validate(doc) == []
    ruling = doc["items"][0]["ruling"]
    assert ruling["kind"] == _EXPECTED_RULING_KIND.get(kind, kind)
    if kind == "classify":
        assert ruling["batch_kind"] == "classify"
    if kind == "ack":
        assert ruling["feedback_kind"] == "general"
    if kind == "approve":
        assert ruling["flow_lock"] is True
        assert ruling["batch_kind"] == "promote_relayed"
        assert ruling["allow_dismiss"] is True
        assert ruling["candidates"] == [{"figure_id": "fig-a", "title": "Candidate A"}]


def test_flags_fall_back_to_triage_meta(tmp_path: Path) -> None:
    ack = _item_with_answer(
        "subj-ack-flags",
        {"kind": "ack", "actions": ["ack"]},
        show={
            "text": "t ack",
            "triage_meta": {"needs_quote": True, "batch_kind": "ack"},
        },
    )
    ruling = to_ruling_v2(_packet(tmp_path, [ack]))["items"][0]["ruling"]
    assert ruling["needs_quote"] is True
    assert ruling["batch_kind"] == "ack"

    ack_answer_wins = replace(
        ack,
        answer={
            "kind": "ack",
            "actions": ["ack"],
            "needs_quote": False,
            "batch_kind": "classify",
        },
    )
    ruling = to_ruling_v2(_packet(tmp_path, [ack_answer_wins]))["items"][0]["ruling"]
    assert ruling["needs_quote"] is False
    assert ruling["batch_kind"] == "classify"

    tags = replace(
        _tags("subj-tags-promote"),
        show={
            "text": "t tags",
            "triage_meta": {"batch_kind": "promote_relayed"},
        },
    )
    ruling = to_ruling_v2(_packet(tmp_path, [tags]))["items"][0]["ruling"]
    assert ruling["batch_kind"] == "promote_relayed"


def test_binary_keeps_required_notes(tmp_path: Path) -> None:
    item = _item_with_answer(
        "subj-bin-notes",
        {
            "kind": "binary",
            "positive": "present",
            "negative": "absent",
            "note_required_for": ["present"],
        },
    )
    ruling = to_ruling_v2(_packet(tmp_path, [item]))["items"][0]["ruling"]
    assert ruling["note_required_for"] == ["present"]


def test_preview_with_command_is_copyable(tmp_path: Path) -> None:
    item = _item_with_answer(
        "subj-preview",
        {"kind": "preview", "command": "x", "read_only": True},
    )
    ruling = to_ruling_v2(_packet(tmp_path, [item]))["items"][0]["ruling"]
    assert "read_only" not in ruling

    from_meta = _item_with_answer(
        "subj-preview-meta",
        {"kind": "preview"},
        show={
            "text": "t preview",
            "triage_meta": {"cli_command": "echo from-meta"},
        },
    )
    ruling = to_ruling_v2(_packet(tmp_path, [from_meta]))["items"][0]["ruling"]
    assert ruling["command"] == "echo from-meta"


def test_bad_conflict_candidates_are_dropped(tmp_path: Path) -> None:
    good = {"ruling_id": "keep-me", "verdicts": {"hype": "mild"}}
    item = _item_with_answer(
        "subj-conflict",
        {
            "kind": "conflict_choice",
            "tags": ["hype"],
            "severities": ["clear", "mild"],
            "candidates": [
                good,
                {"ruling_id": "keep-me", "verdicts": {"hype": "clear"}},
                {"verdicts": {"hype": "mild"}},
                {"ruling_id": "bad-sev", "verdicts": {"hype": 1}},
            ],
        },
        show={"text": "t conflict", "triage_meta": {}},
    )
    ruling = to_ruling_v2(_packet(tmp_path, [item]))["items"][0]["ruling"]
    assert ruling["candidates"] == [good]

    relayed = {"ruling_id": "from-meta", "verdicts": {"hype": "clear"}}
    from_meta = _item_with_answer(
        "subj-conflict-meta",
        {
            "kind": "conflict_choice",
            "tags": ["hype"],
            "severities": ["clear", "mild"],
        },
        show={
            "text": "t conflict meta",
            "triage_meta": {"relayed_candidates": [relayed]},
        },
    )
    ruling = to_ruling_v2(_packet(tmp_path, [from_meta]))["items"][0]["ruling"]
    assert ruling["candidates"] == [relayed]


def test_unknown_kind_blocks(tmp_path: Path) -> None:
    item = _item_with_answer(
        "subj-mystery",
        {"kind": "mystery"},
        adapter="adapter.alpha",
    )
    assert v2_ready(_packet(tmp_path, [item])) == (False, ["adapter.alpha"])


@pytest.mark.parametrize(
    "answer",
    [
        {"kind": "choice"},
        {"kind": "choice", "choices": []},
        {"kind": "choice", "choices": [1]},
        {"kind": "choice", "choices": [{}]},
        {"kind": "classify", "options": [1]},
        {"kind": "ack", "require_note": True, "note": "optional"},
    ],
)
def test_malformed_answer_is_not_ready(tmp_path: Path, answer: dict[str, Any]) -> None:
    item = _item_with_answer(
        "subj-bad-answer",
        answer,
        adapter="adapter.alpha",
    )
    assert v2_ready(_packet(tmp_path, [item])) == (False, ["adapter.alpha"])


def test_mixed_cards_are_refused_naming_adapter(tmp_path: Path) -> None:
    packet = _packet(
        tmp_path,
        [
            _binary("subj-carded", adapter="adapter.with.card"),
            _binary("subj-plain", adapter="adapter.without.card", card=None),
        ],
    )
    with pytest.raises(PacketError) as exc:
        render(packet, "page")
    message = str(exc.value)
    assert "adapter.without.card" in message
    assert "adapter.with.card" not in message


def test_classify_kind_renders_v2(tmp_path: Path) -> None:
    item = replace(
        _binary("subj-classify", adapter="adapter.classify"),
        answer={"kind": "classify", "options": ["fixed", "accepted"]},
    )
    packet = _packet(tmp_path, [item])
    html = render(packet, "page")
    assert _embedded(html)["schema"] == "doquet/2"
    assert _embedded(html)["items"][0]["ruling"]["kind"] == "choice"


def test_no_cards_are_refused(tmp_path: Path) -> None:
    packet = _packet(
        tmp_path,
        [_binary("subj-a", card=None), _binary("subj-b", card=None)],
    )
    with pytest.raises(PacketError) as exc:
        render(packet, "page")
    assert "cisternal.records" in str(exc.value)


def test_empty_packet_stays_v2(tmp_path: Path) -> None:
    packet = build_packet([], _origin(tmp_path / "logs"))
    doc = _embedded(render(packet, "page"))
    assert doc["schema"] == "doquet/2"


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


def test_card_absent_from_sheet(tmp_path: Path) -> None:
    packet = _packet(
        tmp_path,
        [
            _binary("subj-carded"),
            _binary("subj-plain", card=None),
        ],
    )
    sheet = _embedded(render(packet, "sheet"))
    dumped = json.dumps(sheet)
    assert '"card"' not in dumped
    for item in [*sheet.get("items", []), *sheet.get("sheet_items", [])]:
        assert "card" not in item
    with pytest.raises(PacketError):
        render(packet, "page")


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

    uncarded_packet = _packet(
        tmp_path,
        [_binary("subj-plain", card=None), sheet],
    )
    with pytest.raises(PacketError):
        render(uncarded_packet, "page")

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
                "000000_example",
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


def test_cross_item_leak_refused(tmp_path: Path) -> None:
    item_a = _binary("subjalpha1", adapter="example.alpha")
    item_b = _binary("subjbravo22", adapter="example.bravo")
    leak_card = {
        "card": list(CARD["card"]),
        "data": {"item": {"body": f"see also {item_b.item_id}"}},
    }
    packet = _packet(tmp_path, [replace(item_a, card=leak_card), item_b])
    with pytest.raises(PacketError) as exc:
        to_ruling_v2(packet)
    message = str(exc.value)
    assert message == "adapter example.alpha cannot ship doquet/2: real identifier in data"
    assert item_a.item_id not in message
    assert item_b.item_id not in message
    assert item_a.subject_key not in message
    assert item_b.subject_key not in message


def test_non_dict_card_data_refused(tmp_path: Path) -> None:
    item = replace(
        _binary("subj-bad-data", adapter="example.adapter"),
        card={"card": list(CARD["card"]), "data": ["body"]},
    )
    packet = _packet(tmp_path, [item])
    with pytest.raises(PacketError) as exc:
        to_ruling_v2(packet)
    message = str(exc.value)
    assert "example.adapter" in message
    assert item.item_id not in message
    assert item.subject_key not in message


def test_malformed_card_names_adapter(tmp_path: Path) -> None:
    cases: list[object] = [
        ["not", "a", "dict"],
        {},
        {"card": "x"},
        {
            "card": [{"id": "t", "component": "Text", "text": "hi"}],
            "data": {"item": {"body": "synthetic"}},
        },
    ]
    for card in cases:
        item = replace(
            _binary("subj-bad-card", adapter="example.adapter"),
            card=card,  # type: ignore[arg-type]
        )
        packet = _packet(tmp_path, [item])
        with pytest.raises(PacketError) as exc:
            to_ruling_v2(packet)
        message = str(exc.value)
        assert "example.adapter" in message
        assert item.item_id not in message
        assert item.subject_key not in message


def test_short_subject_key_not_scanned(tmp_path: Path) -> None:
    item = _binary("k1", adapter="adapter.short")
    packet = _packet(tmp_path, [replace(item, card=_card_with_text("label k1"))])
    doc = to_ruling_v2(packet)
    assert doc["schema"] == "doquet/2"
    assert _embedded(render(packet, "page"))["schema"] == "doquet/2"


def test_binary_missing_positive_is_refused(tmp_path: Path) -> None:
    item = replace(
        _binary("subj-nopos", adapter="adapter.binary"),
        answer={"kind": "binary", "negative": "absent"},
    )
    packet = _packet(tmp_path, [item])
    with pytest.raises(PacketError) as exc:
        render(packet, "page")
    assert "adapter.binary" in str(exc.value)


def test_tags_missing_tags_is_refused(tmp_path: Path) -> None:
    item = replace(
        _tags("subj-notags", adapter="adapter.tags"),
        answer={"kind": "tags"},
    )
    packet = _packet(tmp_path, [item])
    with pytest.raises(PacketError) as exc:
        render(packet, "page")
    assert "adapter.tags" in str(exc.value)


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


def test_v2_owner_skip_is_deferred(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    item = _binary("subj-skip")
    _verdict(records, item.subject_key)
    packet = build_packet([item], _origin(records))
    record = _v2_channel_record(packet, item)
    record.update(answer={"skipped": True}, skipped=True)
    out_dir = tmp_path / "page_export"
    _write_channel_doc(out_dir, record)

    report = import_labels(
        out_dir, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )

    assert report.imported == []
    assert report.deferred == [item.item_id]
    assert report.still_open == [item.item_id]
    assert report.refused == {}


def test_v2_sheet_item_record_imports(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    sheet = _binary(
        "subj-sheet-imp",
        show={"text": "sheet only text", "image_svg": "<svg><not-closed"},
    )
    page = _binary("subj-page-imp")
    _verdict(records, sheet.subject_key)
    _verdict(records, page.subject_key)
    packet = build_packet([sheet, page], _origin(records))
    assert [entry.item_id for entry in packet.sheet_items] == [sheet.item_id]
    record = _v2_channel_record(packet, packet.sheet_items[0])
    out_dir = tmp_path / "page_export"
    _write_channel_doc(out_dir, record)

    report = import_labels(
        out_dir, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )

    assert report.refused == {}
    assert report.imported == [sheet.item_id]


def test_v1_and_v2_records_import_together(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    item_v1 = _binary("subj-v1-imp")
    item_v2 = _binary("subj-v2-imp")
    _verdict(records, item_v1.subject_key)
    _verdict(records, item_v2.subject_key)
    packet = build_packet([item_v1, item_v2], _origin(records))
    v1_record = json.loads(V2_FIXTURE.read_text(encoding="utf-8"))
    v1_record["packet_id"] = packet.packet_id
    v1_record["item_id"] = item_v1.item_id
    v1_record["client_id"] = item_v1.item_id
    v2_record = _v2_channel_record(packet, item_v2)
    out_dir = tmp_path / "page_export"
    _write_channel_doc(out_dir, v1_record)
    _write_channel_doc(out_dir, v2_record)

    report = import_labels(
        out_dir, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )

    assert report.refused == {}
    assert sorted(report.imported) == sorted([item_v1.item_id, item_v2.item_id])


def test_v2_tags_record_reaches_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[OwnerRuling]] = []

    class _TagsAdapter:
        name = "example.tags"
        store_kind = "example_store"

        def open_items(self, store: Path, limit: int) -> list[RulingItem]:
            return []

        def import_rulings(
            self,
            rulings: list[OwnerRuling],
            packet: RulingPacket,
            *,
            page_url: str | None = None,
        ) -> adapters_mod.ImportReport:
            calls.append(list(rulings))
            return adapters_mod.ImportReport(imported=[ruling.item_id for ruling in rulings])

    class _EP:
        name = "example.tags"

        def load(self) -> type[_TagsAdapter]:
            return _TagsAdapter

    monkeypatch.setattr(
        adapters_mod,
        "entry_points",
        lambda group: [_EP()] if group == adapters_mod.ADAPTER_GROUP else [],
    )

    records = tmp_path / "logs"
    records.mkdir()
    item = _tags("subj-tags-imp", adapter="example.tags")
    packet = build_packet([item], _origin(records))
    record = _v2_channel_record(packet, item)
    record["answer"] = {"tags": {"hype": "mild"}}
    record["rewrite"] = "please rewrite"
    out_dir = tmp_path / "page_export"
    _write_channel_doc(out_dir, record)

    report = import_labels(
        out_dir, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )

    assert report.refused == {}
    assert report.imported == [item.item_id]
    assert len(calls) == 1
    assert calls[0][0].item_id == item.item_id
    assert calls[0][0].answer == {"tags": {"hype": "mild"}}
    assert calls[0][0].rewrite == "please rewrite"


def test_item_without_card_is_refused_naming_adapter(tmp_path: Path) -> None:
    packet = _packet(
        tmp_path,
        [
            _binary("subj-carded", adapter="adapter.with.card"),
            _binary("subj-plain", adapter="adapter.without.card", card=None),
        ],
    )
    with pytest.raises(PacketError) as exc:
        render(packet, "page")
    message = str(exc.value)
    assert "adapter.without.card" in message
    assert "adapter.with.card" not in message
    assert "feat|subj-plain" not in message
    assert "feat|subj-carded" not in message


def test_invalid_ruling_is_refused_naming_adapter(tmp_path: Path) -> None:
    healthy = _binary("subj-healthy", adapter="adapter.healthy")
    bad_choice = replace(
        _binary("subj-dup-choice", adapter="adapter.bad.choice"),
        answer={"kind": "choice", "choices": ["a", "a"]},
    )
    packet = _packet(tmp_path, [bad_choice, healthy])
    with pytest.raises(PacketError) as exc:
        render(packet, "page")
    message = str(exc.value)
    assert "adapter.bad.choice" in message
    assert "adapter.healthy" not in message

    bad_tags = replace(
        _tags("subj-bad-tags", adapter="adapter.bad.tags"),
        answer={"kind": "tags", "tags": [1]},
    )
    packet = _packet(tmp_path, [bad_tags, healthy])
    with pytest.raises(PacketError) as exc:
        render(packet, "page")
    message = str(exc.value)
    assert "adapter.bad.tags" in message
    assert "adapter.healthy" not in message


def test_page_with_only_sheet_items_renders_v2(tmp_path: Path) -> None:
    sheet = _binary(
        "subj-sheet-only",
        show={"text": "sheet only text", "image_svg": "<svg><not-closed"},
        card=None,
    )
    packet = build_packet([sheet], _origin(tmp_path / "logs"))
    assert packet.items == []
    assert [item.item_id for item in packet.sheet_items] == [sheet.item_id]
    doc = _embedded(render(packet, "page"))
    assert doc["schema"] == "doquet/2"
    assert doc["items"] == []
    assert doc["sheet_items"][0]["text"] == "sheet only text"


def test_empty_packet_renders_v2(tmp_path: Path) -> None:
    packet = build_packet([], _origin(tmp_path / "logs"))
    doc = _embedded(render(packet, "page"))
    assert doc["schema"] == "doquet/2"
    assert doc["epistemic_mode"] == "blind"
    assert doc["items"] == []


def _kind_answer_for_mode(kind: str, mode: str) -> dict[str, Any]:
    answer = dict(_KIND_ANSWERS[kind])
    if mode == "blind" and kind in {"approve", "conflict_choice"}:
        answer.pop("candidates", None)
    return answer


@pytest.mark.parametrize("mode", ["blind", "triage"])
@pytest.mark.parametrize(
    "kind",
    ["binary", "tags", "classify", "ack", "approve", "preview", "conflict_choice", "choice"],
)
def test_leaked_id_is_refused_for_every_kind(
    tmp_path: Path, kind: str, mode: str
) -> None:
    show_a = {"text": f"text subj-a-{kind}"}
    show_b = {"text": f"text subj-b-{kind}"}
    if mode == "triage":
        show_a = {**show_a, "triage_meta": {}}
        show_b = {**show_b, "triage_meta": {}}
    item_a = _item_with_answer(
        f"subj-a-{kind}",
        _kind_answer_for_mode(kind, mode),
        adapter="adapter.alpha",
        show=show_a,
    )
    item_b = _item_with_answer(
        f"subj-b-{kind}",
        _kind_answer_for_mode(kind, mode),
        adapter="adapter.bravo",
        show=show_b,
    )
    leak_card = {
        "card": list(CARD["card"]),
        "data": {"item": {"body": f"see also {item_b.item_id}"}},
    }
    packet = _packet(tmp_path, [replace(item_a, card=leak_card), item_b])
    with pytest.raises(PacketError) as exc:
        render(packet, "page")
    message = str(exc.value)
    assert "adapter.alpha" in message
    assert item_a.item_id not in message
    assert item_b.item_id not in message


def test_no_page_embeds_ruling_v1(tmp_path: Path) -> None:
    packets = [
        _packet(tmp_path),
        build_packet([], _origin(tmp_path / "logs")),
        build_packet(
            [
                _binary(
                    "subj-sheet-only",
                    show={"text": "sheet only text", "image_svg": "<svg><not-closed"},
                )
            ],
            _origin(tmp_path / "logs"),
        ),
        _packet(
            tmp_path,
            [
                _binary("subj-t1", show=_triage_show("subj-t1")),
                _tags("subj-t2", show=_triage_show("subj-t2")),
            ],
        ),
    ]
    for kind, answer in _KIND_ANSWERS.items():
        show = None
        if kind in {"conflict_choice", "approve"}:
            show = {"text": f"text subj-{kind}", "triage_meta": {}}
        packets.append(
            _packet(
                tmp_path,
                [_item_with_answer(f"subj-{kind}", answer, show=show)],
            )
        )
    for packet in packets:
        html = render(packet, "page")
        embedded = _embedded(html)
        assert embedded["schema"] == "doquet/2"
        assert "schema_version" not in embedded
        assert "ruling.v1" not in json.dumps(embedded)


def test_blind_approve_ships_v2(tmp_path: Path) -> None:
    item = _item_with_answer(
        "subj-blind-approve",
        {"kind": "approve", "actions": ["approve", "dismiss"]},
    )
    packet = _packet(tmp_path, [item])
    doc = to_ruling_v2(packet)
    assert doc["epistemic_mode"] == "blind"
    assert doquet.v2.validate(doc) == []
    assert doc["items"][0]["ruling"]["kind"] == "approve"


def test_conflict_choice_keeps_batch_kind_from_triage_meta(tmp_path: Path) -> None:
    item = _item_with_answer(
        "subj-conflict-batch",
        {
            "kind": "conflict_choice",
            "tags": ["hype"],
            "severities": ["clear", "mild"],
            "candidates": [{"ruling_id": "cand-1", "verdicts": {"hype": "mild"}}],
        },
        show={
            "text": "t conflict batch",
            "triage_meta": {"batch_kind": "promote_relayed"},
        },
    )
    packet = _packet(tmp_path, [item])
    assert v2_ready(packet) == (True, [])
    doc = to_ruling_v2(packet)
    assert doquet.v2.validate(doc) == []
    assert doc["items"][0]["ruling"]["batch_kind"] == "promote_relayed"


@pytest.mark.parametrize(
    "choices",
    [
        [{"value": 1}],
        [{"value": None}],
        [1],
        [None],
    ],
)
def test_choice_value_that_is_not_a_string_is_not_ready(
    tmp_path: Path, choices: list[Any]
) -> None:
    item = _item_with_answer(
        "subj-choice-bad",
        {"kind": "choice", "choices": choices},
        adapter="adapter.alpha",
    )
    packet = _packet(tmp_path, [item])
    assert v2_ready(packet) == (False, ["adapter.alpha"])
    with pytest.raises(PacketError, match="adapter.alpha"):
        to_ruling_v2(packet)


@pytest.mark.parametrize(
    ("answer", "show"),
    [
        (
            {
                "kind": "conflict_choice",
                "tags": "hype",
                "severities": ["clear", "mild"],
                "candidates": [{"ruling_id": "cand-1", "verdicts": {"hype": "mild"}}],
            },
            {"text": "t conflict tags", "triage_meta": {}},
        ),
        (
            {
                "kind": "conflict_choice",
                "tags": ["hype"],
                "severities": "clear",
                "candidates": [{"ruling_id": "cand-1", "verdicts": {"hype": "mild"}}],
            },
            {"text": "t conflict sev", "triage_meta": {}},
        ),
        (
            {
                "kind": "conflict_choice",
                "tags": ["hype"],
                "severities": ["clear", "mild"],
                "candidates": "x",
            },
            {"text": "t conflict cand", "triage_meta": {}},
        ),
        (
            {"kind": "approve", "actions": ["approve"], "candidates": "x"},
            {"text": "t approve cand", "triage_meta": {}},
        ),
    ],
)
def test_non_list_list_field_is_not_ready(
    tmp_path: Path, answer: dict[str, Any], show: dict[str, Any]
) -> None:
    item = _item_with_answer(
        "subj-bad-list",
        answer,
        adapter="adapter.alpha",
        show=show,
    )
    packet = _packet(tmp_path, [item])
    assert v2_ready(packet) == (False, ["adapter.alpha"])
    with pytest.raises(PacketError, match="adapter.alpha"):
        to_ruling_v2(packet)


def test_ack_required_quote_reaches_page(tmp_path: Path) -> None:
    item = _item_with_answer(
        "subj-ack-required",
        {
            "kind": "ack",
            "actions": ["ack"],
            "fields_required_for": {"ack": ["quote"]},
        },
    )
    ruling = to_ruling_v2(_packet(tmp_path, [item]))["items"][0]["ruling"]
    assert ruling["fields_required_for"] == {"ack": ["quote"]}


def test_approve_required_boxes_reach_page(tmp_path: Path) -> None:
    item = _item_with_answer(
        "subj-approve-required",
        {
            "kind": "approve",
            "actions": ["approve", "dismiss"],
            "fields_required_for": {"approve": ["quote", "reviewed"]},
        },
    )
    doc = to_ruling_v2(_packet(tmp_path, [item]))
    assert doquet.v2.validate(doc) == []
    ruling = doc["items"][0]["ruling"]
    assert ruling["fields_required_for"] == {"approve": ["quote", "reviewed"]}


def test_required_boxes_absent_when_not_asked(tmp_path: Path) -> None:
    item = _item_with_answer(
        "subj-ack-plain",
        {"kind": "ack", "actions": ["ack"]},
    )
    ruling = to_ruling_v2(_packet(tmp_path, [item]))["items"][0]["ruling"]
    assert "fields_required_for" not in ruling


def test_required_boxes_never_sent_for_other_kinds(tmp_path: Path) -> None:
    item = _item_with_answer(
        "subj-binary-boxes",
        {
            "kind": "binary",
            "positive": "present",
            "negative": "absent",
            "fields_required_for": {"present": ["quote"]},
        },
    )
    ruling = to_ruling_v2(_packet(tmp_path, [item]))["items"][0]["ruling"]
    assert "fields_required_for" not in ruling


@pytest.mark.parametrize(
    "answer",
    [
        {"kind": "ack", "actions": ["ack"], "fields_required_for": {"ack": ["reviewed"]}},
        {"kind": "ack", "actions": ["ack"], "fields_required_for": {"ack": "quote"}},
        {
            "kind": "approve",
            "actions": ["approve", "dismiss"],
            "fields_required_for": {"not-an-action": ["quote"]},
        },
    ],
)
def test_malformed_required_boxes_refused_naming_adapter(
    tmp_path: Path, answer: dict[str, Any]
) -> None:
    item = _item_with_answer("subj-bad-boxes", answer, adapter="adapter.bad.boxes")
    packet = _packet(tmp_path, [item, _binary("subj-ok-boxes", adapter="adapter.ok")])
    with pytest.raises(PacketError) as exc:
        to_ruling_v2(packet)
    message = str(exc.value)
    assert "adapter.bad.boxes" in message
    assert "adapter.ok" not in message


def test_required_boxes_reach_rendered_page(tmp_path: Path) -> None:
    item = _item_with_answer(
        "subj-render-boxes",
        {
            "kind": "approve",
            "actions": ["approve", "dismiss"],
            "fields_required_for": {"approve": ["candidate"]},
        },
    )
    html = render(_packet(tmp_path, [item]), "page")
    ruling = _embedded(html)["items"][0]["ruling"]
    assert ruling["fields_required_for"] == {"approve": ["candidate"]}
