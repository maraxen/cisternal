"""Tests for `cisternal shadow import-labels` and the cisternal.records adapter (Task 5).

Covers: origin refusal (and the --labels-out escape), changed-subject refusal,
version idempotence and supersession, the sheet --confirm-owner gate, read-back
after drain (not_written), the --page-url requirement (R15), and the evidence
fields carried on written labels (ruling_page = URL, source_path = file).
"""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

import pytest

import cisternal.shadow.ruling.adapters as adapters_mod
import cisternal.shadow.cli as cli_mod
import cisternal.shadow.ruling.importer as importer_mod
import cisternal.shadow.ruling.records_adapter as records_mod
from cisternal.shadow.ruling.records_adapter import _is_conflict
from cisternal.cli import app
from cisternal.shadow.resolution import ResolutionError
from cisternal.shadow.ruling.adapters import OwnerRuling
from cisternal.shadow.ruling.doquet_v2 import client_id_for
from cisternal.shadow.ruling.importer import import_labels, read_rulings
from cisternal.shadow.ruling.packet import Origin, RulingItem, RulingPacket, build_packet
from cisternal.shadow.ruling.records_adapter import RecordsAdapter
from cisternal.shadow.ruling.render import render

PACKET_ID = "pkt_0123456789abcdef"
ZERO = "0" * 64
CURRENT = "f" * 64
PAGE_URL = "https://claude.ai/artifact/test-ruling-page"


def _item(key: str = "k1", *, sha: str = ZERO) -> RulingItem:
    return RulingItem(
        item_id=f"feat|{key}",
        feature="feat",
        subject_key=key,
        is_probe=False,
        inputs_sha256=sha,
        answer={"kind": "binary", "positive": "present", "negative": "absent"},
        show={"text": f"text {key}"},
        adapter="cisternal.records",
    )


def _packet(records_dir: Path, *, host: str | None = None, items: list[RulingItem] | None = None) -> RulingPacket:
    return RulingPacket(
        packet_id=PACKET_ID,
        created_at="2026-11-24T00:00:00+00:00",
        origin=Origin(
            host=host or socket.gethostname(),
            store_kind="cisternal_records",
            store_path=str(records_dir.resolve()),
            session_id="sess-1",
            task_id="261124_shadow-ruling-ui",
        ),
        items=items if items is not None else [_item()],
        sheet_only=[],
        sheet_items=[],
    )


def _write_verdict(records_dir: Path, key: str, sha: str, ts: float = 1.0) -> None:
    records_dir.mkdir(parents=True, exist_ok=True)
    rec = {
        "name": "shadow.verdict",
        "ts": ts,
        "fields": {
            "feature": "feat",
            "subject_key": key,
            "verdict": True,
            "inputs_sha256": sha,
        },
    }
    with (records_dir / "events.verdict.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")


def _write_page_doc(
    source: Path,
    doc_id: str,
    *,
    item_id: str = "feat|k1",
    value: str = "present",
    version: int | None = 1,
    packet_id: str = PACKET_ID,
    nested: bool = False,
    rev: int | None = None,
    ruled_at: str = "2026-11-24T10:00:00+00:00",
    rewrite: str | None = None,
) -> None:
    target = source / "cisternal_rulings"
    target.mkdir(parents=True, exist_ok=True)
    doc: dict[str, Any] = {
        "item_id": item_id,
        "answer": {"value": value},
        "rewrite": rewrite,
        "viewer_id": "viewer-1",
        "ruled_at": ruled_at,
    }
    if packet_id is not None:
        doc["packet_id"] = packet_id
    if nested:
        payload: dict[str, Any] = {"data": doc}
        if version is not None:
            payload["version"] = version
    else:
        payload = {**doc}
        if version is not None:
            payload["version"] = version
    if rev is not None:
        payload["rev"] = rev
    (target / f"{doc_id}.json").write_text(json.dumps(payload), encoding="utf-8")


def _labels(records_dir: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for path in sorted(records_dir.glob("events.*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec.get("name") == "shadow.label":
                out.append(rec.get("fields", rec))
    return out


@pytest.fixture(autouse=True)
def _no_pipeline_leak() -> Any:
    from cisternal.telemetry.pipeline import shutdown_pipeline

    shutdown_pipeline()
    yield
    shutdown_pipeline()


def _run_cli(argv: list[str]) -> int:
    with pytest.raises(SystemExit) as exit_info:
        app(["shadow", "import-labels", *argv])
    return int(exit_info.value.code or 0)


def test_import_refuses_origin_mismatch(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", CURRENT)
    packet = _packet(records, host="engaging-login")
    source = tmp_path / "page"
    _write_page_doc(source, "doc1", version=1)

    report = import_labels(
        source, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )

    assert report.refused == {"feat|k1": "origin_mismatch"}
    assert report.imported == []
    assert _labels(records) == []


def test_origin_mismatch_exits_1_from_cli(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", CURRENT)
    packet_path = tmp_path / "ruling_packet.json"
    packet_path.write_text(_packet(records, host="engaging-login").to_json(), encoding="utf-8")
    source = tmp_path / "page"
    _write_page_doc(source, "doc1", version=1)

    code = _run_cli(
        [
            "--packet", str(packet_path), str(source),
            "--records-dir", str(records), "--page-url", PAGE_URL,
        ]
    )
    assert code == 1


def test_origin_mismatch_with_labels_out_writes_standalone_file(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    packet = _packet(records, host="engaging-login")
    source = tmp_path / "page"
    _write_page_doc(source, "doc1", version=1)
    labels_out = tmp_path / "labels.jsonl"

    report = import_labels(
        source,
        packet,
        confirm_owner=False,
        labels_out=labels_out,
        records_dir=records,
        page_url=PAGE_URL,
    )

    assert report.refused == {}
    assert report.imported == ["feat|k1"]
    lines = [json.loads(x) for x in labels_out.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(lines) == 1
    assert lines[0]["fields"]["label"] is True
    assert lines[0]["fields"]["packet_id"] == PACKET_ID
    assert lines[0]["fields"]["ruling_page"] == PAGE_URL
    assert not records.exists() or _labels(records) == []


def test_import_refuses_changed_subject(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", CURRENT)
    packet = _packet(records)
    source = tmp_path / "page"
    _write_page_doc(source, "doc1", version=1)

    report = import_labels(
        source, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )

    assert report.refused == {"feat|k1": "subject_changed"}
    assert _labels(records) == []


def test_import_version_idempotent_and_supersedes(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    source = tmp_path / "page"
    _write_page_doc(source, "doc1", version=2)

    first = import_labels(
        source, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )
    assert first.imported == ["feat|k1"]

    second = import_labels(
        source, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )
    assert second.skipped == ["feat|k1"]
    assert second.imported == []
    assert len(_labels(records)) == 1

    newer_source = tmp_path / "page2"
    _write_page_doc(newer_source, "doc1", value="absent", version=3)
    third = import_labels(
        newer_source, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )
    assert third.imported == ["feat|k1"]
    labels = _labels(records)
    assert len(labels) == 2
    assert {lab["ruling_doc_version"] for lab in labels} == {2, 3}


def test_sheet_import_requires_confirm_owner(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet_path = tmp_path / "ruling_packet.json"
    packet_path.write_text(_packet(records).to_json(), encoding="utf-8")
    sheet = tmp_path / "labels.json"
    sheet.write_text(
        json.dumps(
            {
                "packet_id": PACKET_ID,
                "rulings": [
                    {
                        "item_id": "feat|k1",
                        "answer": {"value": "present"},
                        "rewrite": None,
                        "viewer_id": None,
                        "ruled_at": "2026-11-24T10:00:00+00:00",
                        "doc_version": None,
                        "source_path": "sheet",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    code = _run_cli(
        ["--packet", str(packet_path), str(sheet), "--records-dir", str(records)]
    )
    assert code == 2
    assert _labels(records) == []


def test_sheet_import_with_confirm_owner_imports(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet_path = tmp_path / "ruling_packet.json"
    packet_path.write_text(_packet(records).to_json(), encoding="utf-8")
    sheet = tmp_path / "labels.json"
    sheet.write_text(
        json.dumps(
            {
                "packet_id": PACKET_ID,
                "rulings": [
                    {
                        "item_id": "feat|k1",
                        "answer": {"value": "absent"},
                        "rewrite": None,
                        "viewer_id": None,
                        "ruled_at": "2026-11-24T10:00:00+00:00",
                        "doc_version": None,
                        "source_path": "sheet",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    code = _run_cli(
        [
            "--packet", str(packet_path), str(sheet),
            "--records-dir", str(records), "--confirm-owner",
        ]
    )
    assert code == 0
    labels = _labels(records)
    assert len(labels) == 1
    assert labels[0]["label"] is False


def _sheet_packet_with_sheet_only(records: Path) -> RulingPacket:
    packet = _packet(records, items=[_item("k1")])
    packet.sheet_items = [_item("k2")]
    packet.sheet_only = ["feat|k2"]
    return packet


def _write_sheet(path: Path, rulings: list[dict[str, Any]]) -> None:
    path.write_text(
        json.dumps({"packet_id": PACKET_ID, "rulings": rulings}), encoding="utf-8"
    )


def _sheet_ruling(item_id: str, value: str) -> dict[str, Any]:
    return {
        "item_id": item_id,
        "answer": {"value": value},
        "rewrite": None,
        "viewer_id": None,
        "ruled_at": "2026-11-24T10:00:00+00:00",
        "doc_version": None,
        "source_path": "sheet",
    }


def test_sheet_labels_with_client_ids_import_the_right_items(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    _write_verdict(records, "k2", ZERO)
    packet = _sheet_packet_with_sheet_only(records)
    packet_path = tmp_path / "ruling_packet.json"
    packet_path.write_text(packet.to_json(), encoding="utf-8")
    sheet = tmp_path / "labels.json"
    _write_sheet(
        sheet,
        [
            _sheet_ruling(client_id_for(PACKET_ID, "feat|k1"), "absent"),
            _sheet_ruling(client_id_for(PACKET_ID, "feat|k2"), "present"),
        ],
    )

    code = _run_cli(
        [
            "--packet", str(packet_path), str(sheet),
            "--records-dir", str(records), "--confirm-owner",
        ]
    )

    assert code == 0
    labels = _labels(records)
    assert sorted((lab["subject_key"], lab["label"]) for lab in labels) == [
        ("k1", False),
        ("k2", True),
    ]


def test_sheet_labels_with_real_ids_from_an_older_sheet_still_import(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    _write_verdict(records, "k2", ZERO)
    packet = _sheet_packet_with_sheet_only(records)
    packet_path = tmp_path / "ruling_packet.json"
    packet_path.write_text(packet.to_json(), encoding="utf-8")
    sheet = tmp_path / "labels.json"
    _write_sheet(
        sheet,
        [_sheet_ruling("feat|k1", "absent"), _sheet_ruling("feat|k2", "present")],
    )

    code = _run_cli(
        [
            "--packet", str(packet_path), str(sheet),
            "--records-dir", str(records), "--confirm-owner",
        ]
    )

    assert code == 0
    labels = _labels(records)
    assert sorted((lab["subject_key"], lab["label"]) for lab in labels) == [
        ("k1", False),
        ("k2", True),
    ]


def test_import_reads_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    source = tmp_path / "page"
    _write_page_doc(source, "doc1", version=1)

    # Simulate an enqueued label that the store never keeps: emit reports success,
    # nothing is written, so read-back after drain must find nothing.
    monkeypatch.setattr(records_mod, "emit_label", lambda *a, **k: True)

    report = import_labels(
        source, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )
    assert report.not_written == ["feat|k1"]
    assert report.imported == []


def test_import_not_written_exits_1_from_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet_path = tmp_path / "ruling_packet.json"
    packet_path.write_text(_packet(records).to_json(), encoding="utf-8")
    source = tmp_path / "page"
    _write_page_doc(source, "doc1", version=1)
    monkeypatch.setattr(records_mod, "emit_label", lambda *a, **k: True)

    code = _run_cli(
        [
            "--packet", str(packet_path), str(source),
            "--records-dir", str(records), "--page-url", PAGE_URL,
        ]
    )
    assert code == 1


def test_page_import_without_page_url_exits_2(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet_path = tmp_path / "ruling_packet.json"
    packet_path.write_text(_packet(records).to_json(), encoding="utf-8")
    source = tmp_path / "page"
    _write_page_doc(source, "doc1", version=1)

    code = _run_cli(
        ["--packet", str(packet_path), str(source), "--records-dir", str(records)]
    )
    assert code == 2
    assert _labels(records) == []


def test_page_doc_without_packet_id_refused(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    source = tmp_path / "page"
    _write_page_doc(source, "doc1", version=1, packet_id=None)

    report = import_labels(
        source, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )

    assert report.refused == {"feat|k1": "missing_packet_id"}
    assert report.imported == []
    assert _labels(records) == []


def test_sheet_without_packet_id_exits_2(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet_path = tmp_path / "ruling_packet.json"
    packet_path.write_text(_packet(records).to_json(), encoding="utf-8")
    sheet = tmp_path / "labels.json"
    sheet.write_text(json.dumps({"rulings": []}), encoding="utf-8")

    code = _run_cli(
        [
            "--packet", str(packet_path), str(sheet), "--records-dir", str(records),
            "--confirm-owner",
        ]
    )
    assert code == 2


def test_sheet_import_with_page_url_exits_2(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet_path = tmp_path / "ruling_packet.json"
    packet_path.write_text(_packet(records).to_json(), encoding="utf-8")
    sheet = tmp_path / "labels.json"
    sheet.write_text(
        json.dumps({"packet_id": PACKET_ID, "rulings": []}), encoding="utf-8"
    )

    code = _run_cli(
        [
            "--packet", str(packet_path), str(sheet), "--records-dir", str(records),
            "--confirm-owner", "--page-url", PAGE_URL,
        ]
    )
    assert code == 2


def test_page_import_carries_evidence(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    source = tmp_path / "page"
    _write_page_doc(source, "doc1", value="present", version=4, nested=True)

    report = import_labels(
        source, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )
    assert report.imported == ["feat|k1"]

    labels = _labels(records)
    assert len(labels) == 1
    label = labels[0]
    assert label["label_source"] == "owner_confirmed"
    assert label["label"] is True
    assert label["packet_id"] == PACKET_ID
    assert label["ruling_doc_version"] == 4
    assert label["ruling_page"] == PAGE_URL
    assert label["source_path"] == str(source / "cisternal_rulings" / "doc1.json")
    assert label["labeller"] == "viewer-1"


def test_read_rulings_accepts_flat_and_nested_documents(tmp_path: Path) -> None:
    source = tmp_path / "page"
    _write_page_doc(source, "flat", item_id="feat|a", version=5)
    _write_page_doc(source, "nested", item_id="feat|b", version=6, nested=True)

    rulings, mode = read_rulings(source)

    assert mode == "page"
    by_id = {r.item_id: r for r in rulings}
    assert by_id["feat|a"].doc_version == 5
    assert by_id["feat|b"].doc_version == 6
    assert by_id["feat|b"].answer == {"value": "present"}


def test_records_adapter_registered_under_entry_point_name(monkeypatch: pytest.MonkeyPatch) -> None:
    class _EP:
        name = "cisternal.records"

        def load(self) -> type[RecordsAdapter]:
            return RecordsAdapter

    monkeypatch.setattr(
        adapters_mod,
        "entry_points",
        lambda group: [_EP()] if group == adapters_mod.ADAPTER_GROUP else [],
    )
    adapter = adapters_mod.load_adapter("cisternal.records")
    assert isinstance(adapter, RecordsAdapter)
    assert adapter.name == "cisternal.records"
    assert adapter.store_kind == "cisternal_records"


def _tag_item(key: str = "t1", *, adapter: str = "fake.tags") -> RulingItem:
    return RulingItem(
        item_id=f"tagfeat|{key}",
        feature="tagfeat",
        subject_key=key,
        is_probe=False,
        inputs_sha256=ZERO,
        answer={"kind": "tags", "tags": ["jargon"]},
        show={"text": f"text {key}"},
        adapter=adapter,
    )


def _write_tag_doc(source: Path, doc_id: str, item_id: str) -> None:
    target = source / "cisternal_rulings"
    target.mkdir(parents=True, exist_ok=True)
    doc = {
        "item_id": item_id,
        "answer": {"tags": {"jargon": "mild"}},
        "rewrite": None,
        "viewer_id": "viewer-1",
        "ruled_at": "2026-11-24T10:00:00+00:00",
        "packet_id": PACKET_ID,
        "version": 1,
    }
    (target / f"{doc_id}.json").write_text(json.dumps(doc), encoding="utf-8")


def _import_page(source: Path, records: Path, packet: RulingPacket) -> Any:
    return import_labels(
        source, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )


def test_rev_is_used_as_doc_version(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    source = tmp_path / "page"
    _write_page_doc(source, "doc1", version=None, rev=4)

    report = _import_page(source, records, packet)

    assert report.imported == ["feat|k1"]
    assert [lab["ruling_doc_version"] for lab in _labels(records)] == [4]


def test_lower_rev_after_newer_import_is_skipped(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    newer = tmp_path / "newer"
    _write_page_doc(newer, "doc1", version=None, rev=5)
    _import_page(newer, records, packet)

    older = tmp_path / "older"
    _write_page_doc(older, "doc1", version=None, rev=3, value="absent")
    report = _import_page(older, records, packet)

    assert report.skipped == ["feat|k1"]
    assert report.imported == []
    assert [lab["ruling_doc_version"] for lab in _labels(records)] == [5]


def test_higher_rev_supersedes(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    first = tmp_path / "first"
    _write_page_doc(first, "doc1", version=None, rev=2)
    _import_page(first, records, packet)

    second = tmp_path / "second"
    _write_page_doc(second, "doc1", version=None, rev=3, value="absent")
    report = _import_page(second, records, packet)

    assert report.imported == ["feat|k1"]
    assert {lab["ruling_doc_version"] for lab in _labels(records)} == {2, 3}


def test_doc_level_version_wins_over_rev(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    source = tmp_path / "page"
    _write_page_doc(source, "doc1", version=7, rev=2)

    _import_page(source, records, packet)

    assert [lab["ruling_doc_version"] for lab in _labels(records)] == [7]


def test_page_without_rulings_directory_is_usage_error(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    empty = tmp_path / "export"
    empty.mkdir()

    with pytest.raises(importer_mod.ImportUsageError, match="cisternal_rulings"):
        _import_page(empty, records, packet)
    assert _labels(records) == []


def _register_fake_tags(monkeypatch: pytest.MonkeyPatch, calls: list) -> None:
    """Register a fake `fake.tags` adapter that records each import call."""

    class _FakeTags:
        name = "fake.tags"
        store_kind = "fake_store"

        def open_items(self, store: Path, limit: int) -> list:
            return []

        def import_rulings(self, rulings: list, packet: RulingPacket, *, page_url: str | None = None):
            calls.append((list(rulings), packet, page_url))
            return adapters_mod.ImportReport(imported=[r.item_id for r in rulings])

    class _EP:
        name = "fake.tags"

        def load(self) -> type:
            return _FakeTags

    monkeypatch.setattr(
        adapters_mod,
        "entry_points",
        lambda group: [_EP()] if group == adapters_mod.ADAPTER_GROUP else [],
    )


def test_rulings_route_to_item_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records, items=[_item(), _tag_item()])
    source = tmp_path / "page"
    _write_page_doc(source, "doc1", version=1)
    _write_tag_doc(source, "doc2", "tagfeat|t1")
    calls: list = []
    _register_fake_tags(monkeypatch, calls)

    report = import_labels(
        source, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )

    assert report.refused == {}
    assert sorted(report.imported) == ["feat|k1", "tagfeat|t1"]
    assert report.still_open == []
    labels = _labels(records)
    assert [lab["feature"] for lab in labels] == ["feat"]
    assert labels[0]["label"] is True
    assert len(calls) == 1
    rulings, got_packet, got_url = calls[0]
    assert [r.item_id for r in rulings] == ["tagfeat|t1"]
    assert rulings[0].answer == {"tags": {"jargon": "mild"}}
    assert got_packet is packet
    assert got_url == PAGE_URL


def test_item_with_unregistered_adapter_refused_unknown_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records, items=[_item(), _tag_item(adapter="no.such.adapter")])
    source = tmp_path / "page"
    _write_page_doc(source, "doc1", version=1)
    _write_tag_doc(source, "doc2", "tagfeat|t1")
    _register_fake_tags(monkeypatch, [])

    report = import_labels(
        source, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )

    assert report.refused == {"tagfeat|t1": "unknown_adapter"}
    assert report.imported == ["feat|k1"]
    assert report.still_open == ["tagfeat|t1"]


def _prose_packet(store: Path, items: list[RulingItem]) -> RulingPacket:
    """A packet whose origin is a maraxiom rubric store, not a records dir."""
    return RulingPacket(
        packet_id=PACKET_ID,
        created_at="2026-11-24T00:00:00+00:00",
        origin=Origin(
            host=socket.gethostname(),
            store_kind="maraxiom_rubric",
            store_path=str(store.resolve()),
            session_id="sess-1",
            task_id="261124_shadow-ruling-ui",
        ),
        items=items,
        sheet_only=[],
        sheet_items=[],
    )


def _no_log_dir(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Make any log_dir resolution fail; the returned flag records a call."""
    called: list[bool] = []

    def _boom(*_a: Any, **_k: Any) -> None:
        called.append(True)
        raise ResolutionError("log_dir is not configured")

    monkeypatch.setattr(importer_mod, "resolve_log_dir", _boom)
    monkeypatch.setattr(cli_mod, "resolve_log_dir", _boom)
    return called


def test_prose_packet_imports_without_records_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "rubric"
    store.mkdir()
    packet = _prose_packet(store, [_tag_item("t1")])
    source = tmp_path / "page"
    _write_tag_doc(source, "doc1", "tagfeat|t1")
    calls: list = []
    _register_fake_tags(monkeypatch, calls)
    resolved = _no_log_dir(monkeypatch)

    report = import_labels(
        source, packet, confirm_owner=False, labels_out=None, records_dir=None,
        page_url=PAGE_URL,
    )

    assert resolved == []
    assert report.refused == {}
    assert report.imported == ["tagfeat|t1"]
    assert len(calls) == 1
    assert calls[0][2] == PAGE_URL


def test_prose_packet_missing_store_refused_store_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "rubric-gone"
    packet = _prose_packet(store, [_tag_item("t1")])
    source = tmp_path / "page"
    _write_tag_doc(source, "doc1", "tagfeat|t1")
    calls: list = []
    _register_fake_tags(monkeypatch, calls)
    resolved = _no_log_dir(monkeypatch)

    report = import_labels(
        source, packet, confirm_owner=False, labels_out=None, records_dir=None,
        page_url=PAGE_URL,
    )

    assert resolved == []
    assert report.refused == {"tagfeat|t1": "store_missing"}
    assert report.imported == []
    assert report.still_open == ["tagfeat|t1"]
    assert calls == []


def test_prose_packet_cli_import_does_not_need_log_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "rubric"
    store.mkdir()
    packet_path = tmp_path / "ruling_packet.json"
    packet_path.write_text(_prose_packet(store, [_tag_item("t1")]).to_json(), encoding="utf-8")
    source = tmp_path / "page"
    _write_tag_doc(source, "doc1", "tagfeat|t1")
    calls: list = []
    _register_fake_tags(monkeypatch, calls)
    resolved = _no_log_dir(monkeypatch)

    code = _run_cli(["--packet", str(packet_path), str(source), "--page-url", PAGE_URL])

    assert resolved == []
    assert code == 0
    assert len(calls) == 1


def test_merged_report_counts_across_adapters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(
        records,
        items=[
            _item(),
            _tag_item("t1"),
            _tag_item("u1", adapter="no.such.adapter"),
            _tag_item("o1"),
        ],
    )
    source = tmp_path / "page"
    _write_page_doc(source, "doc1", version=1)
    _write_tag_doc(source, "doc2", "tagfeat|t1")
    _write_tag_doc(source, "doc3", "tagfeat|u1")
    _write_page_doc(source, "doc4", item_id="feat|ghost", version=1)
    calls: list = []
    _register_fake_tags(monkeypatch, calls)

    report = import_labels(
        source, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )

    assert sorted(report.imported) == ["feat|k1", "tagfeat|t1"]
    assert report.skipped == []
    assert report.not_written == []
    assert report.refused == {
        "tagfeat|u1": "unknown_adapter",
        "feat|ghost": "unknown_item",
    }
    assert report.still_open == ["tagfeat|u1", "tagfeat|o1"]
    assert len(calls) == 1


def _write_skip_doc(source: Path, doc_id: str, item_id: str) -> None:
    """A page document for an owner skip: `answer.skipped` and top-level skipped."""
    target = source / "cisternal_rulings"
    target.mkdir(parents=True, exist_ok=True)
    doc = {
        "item_id": item_id,
        "answer": {"skipped": True},
        "skipped": True,
        "packet_id": PACKET_ID,
        "rev": 1,
        "viewer_id": "viewer-1",
        "ruled_at": "2026-11-24T10:00:00+00:00",
    }
    (target / f"{doc_id}.json").write_text(json.dumps(doc), encoding="utf-8")


def test_page_owner_skip_is_deferred_not_refused(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    _write_verdict(records, "k2", ZERO)
    packet = _packet(records, items=[_item("k1"), _item("k2")])
    source = tmp_path / "page"
    _write_page_doc(source, "doc1", item_id="feat|k1", value="present")
    _write_skip_doc(source, "doc2", "feat|k2")

    report = import_labels(
        source, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )

    assert report.imported == ["feat|k1"]
    assert report.deferred == ["feat|k2"]
    assert "feat|k2" in report.still_open
    assert report.refused == {}
    labels = _labels(records)
    assert [label["subject_key"] for label in labels] == ["k1"]


def test_sheet_owner_skip_is_deferred(tmp_path: Path) -> None:
    # The sheet reader passes `answer` through unchanged, so a skip survives it.
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    _write_verdict(records, "k2", ZERO)
    packet = _packet(records, items=[_item("k1"), _item("k2")])
    sheet = tmp_path / "labels.json"
    sheet.write_text(
        json.dumps(
            {
                "packet_id": PACKET_ID,
                "rulings": [
                    {
                        "item_id": "feat|k1",
                        "answer": {"value": "absent"},
                        "rewrite": None,
                        "viewer_id": None,
                        "ruled_at": "2026-11-24T10:00:00+00:00",
                        "doc_version": None,
                        "source_path": "sheet",
                    },
                    {
                        "item_id": "feat|k2",
                        "answer": {"skipped": True},
                        "rewrite": None,
                        "viewer_id": None,
                        "ruled_at": "2026-11-24T10:00:00+00:00",
                        "doc_version": None,
                        "source_path": "sheet",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    report = import_labels(
        sheet, packet, confirm_owner=True, labels_out=None, records_dir=records,
    )

    assert report.imported == ["feat|k1"]
    assert report.deferred == ["feat|k2"]
    assert "feat|k2" in report.still_open
    assert report.refused == {}


def test_labels_out_excludes_owner_skip(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    _write_verdict(records, "k2", ZERO)
    packet = _packet(records, items=[_item("k1"), _item("k2")])
    source = tmp_path / "page"
    _write_page_doc(source, "doc1", item_id="feat|k1", value="present")
    _write_skip_doc(source, "doc2", "feat|k2")
    labels_out = tmp_path / "labels_out.jsonl"

    report = import_labels(
        source, packet, confirm_owner=False, labels_out=labels_out, records_dir=None,
        page_url=PAGE_URL,
    )

    assert report.deferred == ["feat|k2"]
    assert report.refused == {}
    written = [json.loads(line)["fields"] for line in labels_out.read_text(encoding="utf-8").splitlines()]
    assert [fields["subject_key"] for fields in written] == ["k1"]


_IMPORT_CARD = {
    "card": [
        {"id": "root", "component": "Card", "children": ["t"]},
        {"id": "t", "component": "Text", "text": {"@path": "/item/body"}},
    ],
    "data": {"item": {"body": "synthetic"}},
}
_KIND_SAVED_ANSWERS: dict[str, dict[str, Any]] = {
    "binary": {"value": "present"},
    "tags": {"tags": {"hype": "mild"}},
    "classify": {"classification": "fixed"},
    "choice": {"value": "keep"},
    "ack": {"action": "ack"},
    "approve": {"action": "approve"},
    "conflict_choice": {"tags": {"hype": "mild"}, "promoted_from_ruling_id": "cand-1"},
}
# A preview card saves no answer, so it has nothing to import.
_KIND_SPECS: dict[str, dict[str, Any]] = {
    "binary": {"kind": "binary", "positive": "present", "negative": "absent"},
    "tags": {"kind": "tags", "tags": ["hype", "jargon"]},
    "classify": {"kind": "classify", "options": ["fixed", "accepted"]},
    "choice": {"kind": "choice", "choices": ["keep", "drop"]},
    "ack": {"kind": "ack", "actions": ["ack"]},
    "approve": {"kind": "approve", "actions": ["approve", "dismiss"]},
    "conflict_choice": {
        "kind": "conflict_choice",
        "tags": ["hype"],
        "severities": ["clear", "mild"],
        "candidates": [{"ruling_id": "cand-1", "verdicts": {"hype": "mild"}}],
    },
}


def _carded_item(
    key: str,
    answer: dict[str, Any],
    *,
    adapter: str = "example.page",
    show: dict[str, Any] | None = None,
) -> RulingItem:
    return RulingItem(
        item_id=f"feat|{key}",
        feature="feat",
        subject_key=key,
        is_probe=False,
        inputs_sha256=CURRENT,
        answer=answer,
        show=show if show is not None else {"text": f"text {key}"},
        adapter=adapter,
        card=_IMPORT_CARD,
    )


def _write_kind_doc(
    source: Path, doc_id: str, *, item_id: str, packet_id: str, answer: dict[str, Any]
) -> None:
    target = source / "cisternal_rulings"
    target.mkdir(parents=True, exist_ok=True)
    doc = {
        "item_id": item_id,
        "client_id": item_id,
        "answer": answer,
        "rewrite": None,
        "viewer_id": "viewer-1",
        "ruled_at": "2026-12-15T10:00:00.000Z",
        "packet_id": packet_id,
        "rev": 1,
    }
    (target / f"{doc_id}.json").write_text(json.dumps(doc), encoding="utf-8")


def _register_recording_adapter(
    monkeypatch: pytest.MonkeyPatch, calls: list[list[OwnerRuling]]
) -> None:
    class _PageAdapter:
        name = "example.page"
        store_kind = "cisternal_records"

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
        name = "example.page"

        def load(self) -> type[_PageAdapter]:
            return _PageAdapter

    monkeypatch.setattr(
        adapters_mod,
        "entry_points",
        lambda group: [_EP()] if group == adapters_mod.ADAPTER_GROUP else [],
    )


@pytest.mark.parametrize(
    "kind",
    ["binary", "tags", "classify", "ack", "approve", "conflict_choice", "choice"],
)
def test_import_each_kind_from_v2_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    records = tmp_path / "logs"
    records.mkdir()
    show = None
    if kind == "conflict_choice":
        show = {"text": f"text {kind}", "triage_meta": {}}
    item = _carded_item(f"subj-{kind}", _KIND_SPECS[kind], show=show)
    packet = build_packet([item], Origin(
        host=socket.gethostname(),
        store_kind="cisternal_records",
        store_path=str(records.resolve()),
        session_id="sess-1",
        task_id="000000_example",
    ))
    html = render(packet, "page")
    assert '"schema": "doquet/2"' in html or '"schema":"doquet/2"' in html
    derived = client_id_for(packet.packet_id, item.item_id)
    saved = dict(_KIND_SAVED_ANSWERS[kind])
    source = tmp_path / "page"
    _write_kind_doc(
        source, "doc1", item_id=derived, packet_id=packet.packet_id, answer=saved
    )
    calls: list[list[OwnerRuling]] = []
    _register_recording_adapter(monkeypatch, calls)

    report = import_labels(
        source, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )

    assert report.refused == {}
    assert report.imported == [item.item_id]
    assert len(calls) == 1
    assert calls[0][0].item_id == item.item_id
    assert calls[0][0].answer == saved


def test_import_answers_from_an_older_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = tmp_path / "logs"
    records.mkdir()
    raw_item = _carded_item("subj-raw", _KIND_SPECS["binary"])
    derived_item = _carded_item("subj-derived", _KIND_SPECS["binary"])
    packet = build_packet(
        [raw_item, derived_item],
        Origin(
            host=socket.gethostname(),
            store_kind="cisternal_records",
            store_path=str(records.resolve()),
            session_id="sess-1",
            task_id="000000_example",
        ),
    )
    source = tmp_path / "page"
    raw_answer = {"value": "present"}
    derived_answer = {"value": "absent"}
    _write_kind_doc(
        source,
        "doc-raw",
        item_id=raw_item.item_id,
        packet_id=packet.packet_id,
        answer=raw_answer,
    )
    _write_kind_doc(
        source,
        "doc-derived",
        item_id=client_id_for(packet.packet_id, derived_item.item_id),
        packet_id=packet.packet_id,
        answer=derived_answer,
    )
    calls: list[list[OwnerRuling]] = []
    _register_recording_adapter(monkeypatch, calls)

    report = import_labels(
        source, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )

    assert report.refused == {}
    assert sorted(report.imported) == sorted([raw_item.item_id, derived_item.item_id])
    by_id = {ruling.item_id: ruling.answer for ruling in calls[0]}
    assert by_id[raw_item.item_id] == raw_answer
    assert by_id[derived_item.item_id] == derived_answer


def _write_timed_doc(
    source: Path,
    doc_id: str,
    *,
    item_id: str,
    packet_id: str | None,
    answer: dict[str, Any],
    ruled_at: str,
    rev: int,
) -> None:
    target = source / "cisternal_rulings"
    target.mkdir(parents=True, exist_ok=True)
    doc: dict[str, Any] = {
        "item_id": item_id,
        "answer": answer,
        "rewrite": None,
        "viewer_id": "viewer-1",
        "ruled_at": ruled_at,
        "rev": rev,
    }
    if packet_id is not None:
        doc["packet_id"] = packet_id
    (target / f"{doc_id}.json").write_text(json.dumps(doc), encoding="utf-8")


@pytest.mark.parametrize(
    ("older_name", "newer_name"),
    [("a-older", "z-newer"), ("z-older", "a-newer")],
)
def test_import_keeps_latest_answer_when_two_docs_name_the_same_item(
    tmp_path: Path, older_name: str, newer_name: str
) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    derived = client_id_for(packet.packet_id, "feat|k1")
    source = tmp_path / "page"
    _write_timed_doc(
        source,
        older_name,
        item_id="feat|k1",
        packet_id=packet.packet_id,
        answer={"value": "present"},
        ruled_at="2026-12-20T10:00:00+00:00",
        rev=3,
    )
    _write_timed_doc(
        source,
        newer_name,
        item_id=derived,
        packet_id=packet.packet_id,
        answer={"value": "absent"},
        ruled_at="2026-12-27T10:00:00.000Z",
        rev=1,
    )

    report = import_labels(
        source, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )

    labels = _labels(records)
    assert len(labels) == 1
    assert labels[0]["label"] is False
    assert report.imported == ["feat|k1"]
    assert report.superseded == ["feat|k1"]
    assert report.refused == {}


@pytest.mark.parametrize(
    ("older_name", "newer_name"),
    [("a-older", "z-newer"), ("z-older", "a-newer")],
)
def test_labels_out_keeps_latest_answer_when_two_docs_name_the_same_item(
    tmp_path: Path, older_name: str, newer_name: str
) -> None:
    records = tmp_path / "logs"
    packet = _packet(records)
    derived = client_id_for(packet.packet_id, "feat|k1")
    source = tmp_path / "page"
    _write_timed_doc(
        source,
        older_name,
        item_id="feat|k1",
        packet_id=packet.packet_id,
        answer={"value": "present"},
        ruled_at="2026-12-20T10:00:00+00:00",
        rev=3,
    )
    _write_timed_doc(
        source,
        newer_name,
        item_id=derived,
        packet_id=packet.packet_id,
        answer={"value": "absent"},
        ruled_at="2026-12-27T10:00:00.000Z",
        rev=1,
    )
    labels_out = tmp_path / "labels.jsonl"

    report = import_labels(
        source, packet, confirm_owner=False, labels_out=labels_out, records_dir=records,
        page_url=PAGE_URL,
    )

    written = [
        json.loads(line)["fields"]
        for line in labels_out.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(written) == 1
    assert written[0]["label"] is False
    assert report.imported == ["feat|k1"]
    assert report.superseded == ["feat|k1"]


def test_newer_refused_document_does_not_replace_older_accepted(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    derived = client_id_for(packet.packet_id, "feat|k1")
    source = tmp_path / "page"
    _write_timed_doc(
        source,
        "a-older",
        item_id="feat|k1",
        packet_id=packet.packet_id,
        answer={"value": "present"},
        ruled_at="2026-12-20T10:00:00+00:00",
        rev=3,
    )
    _write_timed_doc(
        source,
        "z-newer",
        item_id=derived,
        packet_id=None,
        answer={"value": "absent"},
        ruled_at="2026-12-27T10:00:00.000Z",
        rev=1,
    )

    report = import_labels(
        source, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )

    labels = _labels(records)
    assert len(labels) == 1
    assert labels[0]["label"] is True
    assert report.imported == ["feat|k1"]
    assert report.superseded == []


def test_newer_skip_defers_item_and_does_not_write_older_answer(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    derived = client_id_for(packet.packet_id, "feat|k1")
    source = tmp_path / "page"
    _write_timed_doc(
        source,
        "a-older",
        item_id="feat|k1",
        packet_id=packet.packet_id,
        answer={"value": "present"},
        ruled_at="2026-12-20T10:00:00+00:00",
        rev=3,
    )
    _write_timed_doc(
        source,
        "z-newer",
        item_id=derived,
        packet_id=packet.packet_id,
        answer={"skipped": True},
        ruled_at="2026-12-27T10:00:00.000Z",
        rev=1,
    )

    report = import_labels(
        source, packet, confirm_owner=False, labels_out=None, records_dir=records,
        page_url=PAGE_URL,
    )

    assert _labels(records) == []
    assert report.imported == []
    assert report.deferred == ["feat|k1"]
    assert report.superseded == ["feat|k1"]
    assert "feat|k1" in report.still_open


# --- debt 4557: a newer answer that would be dropped is reported as a conflict ---

DAY1 = "2026-12-28T10:00:00+00:00"
DAY2 = "2026-12-29T10:00:00+00:00"


def _stored_present_on_day1(records: Path, packet: RulingPacket, tmp_path: Path) -> None:
    first = tmp_path / "first"
    _write_page_doc(first, "doc1", value="present", version=None, rev=1, ruled_at=DAY1)
    assert _import_page(first, records, packet).imported == ["feat|k1"]


def test_newer_different_answer_at_same_rev_is_a_conflict(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    _stored_present_on_day1(records, packet, tmp_path)

    second = tmp_path / "second"
    _write_page_doc(second, "doc1", value="absent", version=None, rev=1, ruled_at=DAY2)
    report = _import_page(second, records, packet)

    assert report.conflicts == ["feat|k1"]
    assert report.skipped == []
    assert report.imported == []
    assert [lab["label"] for lab in _labels(records)] == [True]


def test_newer_same_answer_at_same_rev_is_skipped_not_conflict(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    _stored_present_on_day1(records, packet, tmp_path)

    second = tmp_path / "second"
    _write_page_doc(second, "doc1", value="present", version=None, rev=1, ruled_at=DAY2)
    report = _import_page(second, records, packet)

    assert report.conflicts == []
    assert report.skipped == ["feat|k1"]
    assert report.imported == []
    assert len(_labels(records)) == 1


def test_older_different_answer_after_newer_import_is_skipped_not_conflict(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    newer = tmp_path / "newer"
    _write_page_doc(newer, "doc1", value="absent", version=None, rev=1, ruled_at=DAY2)
    _import_page(newer, records, packet)

    older = tmp_path / "older"
    _write_page_doc(older, "doc1", value="present", version=None, rev=1, ruled_at=DAY1)
    report = _import_page(older, records, packet)

    assert report.conflicts == []
    assert report.skipped == ["feat|k1"]
    assert [lab["label"] for lab in _labels(records)] == [False]


def test_newer_same_label_with_different_rewrite_is_a_conflict(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    first = tmp_path / "first"
    _write_page_doc(first, "doc1", value="present", version=None, rev=1, ruled_at=DAY1)
    _import_page(first, records, packet)

    second = tmp_path / "second"
    _write_page_doc(
        second, "doc1", value="present", version=None, rev=1, ruled_at=DAY2, rewrite="new wording"
    )
    report = _import_page(second, records, packet)

    assert report.conflicts == ["feat|k1"]
    assert report.skipped == []
    labels = _labels(records)
    assert len(labels) == 1
    assert labels[0].get("owner_rewrite") is None


def test_higher_rev_with_different_answer_still_imports(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    _stored_present_on_day1(records, packet, tmp_path)

    second = tmp_path / "second"
    _write_page_doc(second, "doc1", value="absent", version=None, rev=2, ruled_at=DAY2)
    report = _import_page(second, records, packet)

    assert report.imported == ["feat|k1"]
    assert report.conflicts == []
    assert {lab["ruling_doc_version"] for lab in _labels(records)} == {1, 2}


def test_missing_ruled_at_at_same_rev_does_not_raise(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    _stored_present_on_day1(records, packet, tmp_path)

    second = tmp_path / "second"
    _write_page_doc(second, "doc1", value="absent", version=None, rev=1, ruled_at="")
    report = _import_page(second, records, packet)

    assert report.conflicts == []
    assert report.skipped == ["feat|k1"]


def test_conflict_cli_exits_1_and_names_the_item(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    packet_path = tmp_path / "ruling_packet.json"
    packet_path.write_text(packet.to_json(), encoding="utf-8")
    _stored_present_on_day1(records, packet, tmp_path)
    second = tmp_path / "second"
    _write_page_doc(second, "doc1", value="absent", version=None, rev=1, ruled_at=DAY2)

    code = _run_cli(
        [
            "--packet", str(packet_path), str(second),
            "--records-dir", str(records), "--page-url", PAGE_URL,
        ]
    )

    assert code == 1
    err = capsys.readouterr().err
    assert "feat|k1" in err
    assert "kept" in err
    assert "rev is higher" in err
    assert [lab["label"] for lab in _labels(records)] == [True]


# --- debt 4557 follow-up: a page answer never replaces a newer sheet answer ---

DAY3 = "2026-12-30T10:00:00+00:00"


def _write_sheet_doc(
    path: Path,
    *,
    item_id: str = "feat|k1",
    value: str,
    ruled_at: str,
    doc_version: int | None = None,
) -> None:
    rec = _sheet_ruling(item_id, value)
    rec["ruled_at"] = ruled_at
    rec["doc_version"] = doc_version
    _write_sheet(path, [rec])


def _import_sheet(sheet: Path, records: Path, packet: RulingPacket) -> Any:
    return import_labels(
        sheet, packet, confirm_owner=True, labels_out=None, records_dir=records,
    )


def _stored_sheet_absent_on_day2(records: Path, packet: RulingPacket, tmp_path: Path) -> None:
    sheet = tmp_path / "labels.json"
    _write_sheet_doc(sheet, value="absent", ruled_at=DAY2)
    assert _import_sheet(sheet, records, packet).imported == ["feat|k1"]


def test_older_page_answer_does_not_replace_newer_sheet_answer(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    _stored_sheet_absent_on_day2(records, packet, tmp_path)

    page = tmp_path / "page"
    _write_page_doc(page, "doc1", value="present", version=None, rev=1, ruled_at=DAY1)
    report = _import_page(page, records, packet)

    assert report.skipped == ["feat|k1"]
    assert report.imported == []
    assert report.conflicts == []
    assert [lab["label"] for lab in _labels(records)] == [False]


def test_older_sheet_answer_after_newer_sheet_answer_is_skipped_not_conflict(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    _stored_sheet_absent_on_day2(records, packet, tmp_path)

    page = tmp_path / "page"
    _write_page_doc(page, "doc1", value="present", version=None, rev=1, ruled_at=DAY1)
    _import_page(page, records, packet)

    later = tmp_path / "later.json"
    _write_sheet_doc(later, value="absent", ruled_at=DAY3)
    report = _import_sheet(later, records, packet)

    assert report.conflicts == []
    assert report.skipped == ["feat|k1"]
    assert len(_labels(records)) == 1


def test_later_page_answer_replaces_older_sheet_answer(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    sheet = tmp_path / "labels.json"
    _write_sheet_doc(sheet, value="absent", ruled_at=DAY2)
    _import_sheet(sheet, records, packet)

    page = tmp_path / "page"
    _write_page_doc(page, "doc1", value="present", version=None, rev=1, ruled_at=DAY3)
    report = _import_page(page, records, packet)

    assert report.imported == ["feat|k1"]
    assert report.skipped == []
    assert [lab["label"] for lab in _labels(records)] == [False, True]


def test_page_answer_without_readable_ruled_at_keeps_today_behaviour(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    _stored_sheet_absent_on_day2(records, packet, tmp_path)

    page = tmp_path / "page"
    _write_page_doc(page, "doc1", value="present", version=None, rev=1, ruled_at="")
    report = _import_page(page, records, packet)

    assert report.imported == ["feat|k1"]
    assert report.skipped == []


# --- debt 4557 follow-up: conflict advice that the owner can follow ---


def _sheet_only_packet_file(records: Path, tmp_path: Path) -> tuple[RulingPacket, Path]:
    packet = _sheet_packet_with_sheet_only(records)
    packet_path = tmp_path / "ruling_packet.json"
    packet_path.write_text(packet.to_json(), encoding="utf-8")
    return packet, packet_path


def test_sheet_only_conflict_cli_gives_sheet_advice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    _write_verdict(records, "k2", ZERO)
    _packet_obj, packet_path = _sheet_only_packet_file(records, tmp_path)
    first = tmp_path / "first.json"
    _write_sheet_doc(first, item_id="feat|k2", value="present", ruled_at=DAY1)
    assert _run_cli(
        ["--packet", str(packet_path), str(first),
         "--records-dir", str(records), "--confirm-owner"]
    ) == 0
    capsys.readouterr()

    second = tmp_path / "second.json"
    _write_sheet_doc(second, item_id="feat|k2", value="absent", ruled_at=DAY2)
    code = _run_cli(
        ["--packet", str(packet_path), str(second),
         "--records-dir", str(records), "--confirm-owner"]
    )

    assert code == 1
    err = capsys.readouterr().err
    assert "feat|k2" in err
    assert "labels.json" in err
    assert "doc_version" in err
    assert "higher" in err
    assert "on the page" not in err
    assert "rev is higher" not in err
    assert [lab["label"] for lab in _labels(records)] == [True]


def test_sheet_only_conflict_advice_names_the_id_in_labels_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The sheet writes client ids, so the advice must name the id the owner will find."""
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    _write_verdict(records, "k2", ZERO)
    packet, packet_path = _sheet_only_packet_file(records, tmp_path)
    client_id = client_id_for(packet.packet_id, "feat|k2")
    labels = tmp_path / "labels.json"
    args = ["--packet", str(packet_path), str(labels),
            "--records-dir", str(records), "--confirm-owner"]
    _write_sheet_doc(labels, item_id=client_id, value="present", ruled_at=DAY1)
    assert _run_cli(args) == 0
    _write_sheet_doc(labels, item_id=client_id, value="absent", ruled_at=DAY2)
    capsys.readouterr()

    assert _run_cli(args) == 1
    assert f"item_id {client_id}" in capsys.readouterr().err

    doc = json.loads(labels.read_text(encoding="utf-8"))
    (entry,) = [r for r in doc["rulings"] if r["item_id"] == client_id]
    entry["doc_version"] = 1
    labels.write_text(json.dumps(doc), encoding="utf-8")
    assert _run_cli(args) == 0
    assert [lab["label"] for lab in _labels(records)] == [True, False]


def test_sheet_only_conflict_advice_doc_version_1_imports(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    _write_verdict(records, "k2", ZERO)
    packet, _packet_path = _sheet_only_packet_file(records, tmp_path)
    first = tmp_path / "first.json"
    _write_sheet_doc(first, item_id="feat|k2", value="present", ruled_at=DAY1)
    _import_sheet(first, records, packet)
    second = tmp_path / "second.json"
    _write_sheet_doc(second, item_id="feat|k2", value="absent", ruled_at=DAY2)
    assert _import_sheet(second, records, packet).conflicts == ["feat|k2"]

    _write_sheet_doc(second, item_id="feat|k2", value="absent", ruled_at=DAY2, doc_version=1)
    report = _import_sheet(second, records, packet)

    assert report.imported == ["feat|k2"]
    assert report.conflicts == []
    assert [lab["label"] for lab in _labels(records)] == [True, False]


def test_page_item_conflict_keeps_page_wording(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    _write_verdict(records, "k2", ZERO)
    packet, packet_path = _sheet_only_packet_file(records, tmp_path)
    _stored_present_on_day1(records, packet, tmp_path)
    second = tmp_path / "second"
    _write_page_doc(second, "doc1", value="absent", version=None, rev=1, ruled_at=DAY2)

    code = _run_cli(
        ["--packet", str(packet_path), str(second),
         "--records-dir", str(records), "--page-url", PAGE_URL]
    )

    assert code == 1
    err = capsys.readouterr().err
    assert "feat|k1" in err
    assert "rev is higher" in err
    assert "labels.json" not in err


# --- debt 4674: a version that is dated earlier, and disagrees with the highest stored
# version, is a conflict; a copy of a stored ruling, or an older one, is only skipped ---

T1 = "2026-12-26T10:00:00+00:00"
T2 = "2026-12-27T10:00:00+00:00"
T3 = "2026-12-28T10:00:00+00:00"
T4 = "2026-12-29T10:00:00+00:00"


def _store_v3_at_t4_and_v5_at_t2(records: Path, packet: RulingPacket, tmp_path: Path) -> None:
    """Stored: version 3 ruled at T4 (absent), then version 5 ruled at T2 (present)."""
    first = tmp_path / "v3"
    _write_page_doc(first, "doc1", value="absent", version=None, rev=3, ruled_at=T4)
    assert _import_page(first, records, packet).imported == ["feat|k1"]
    second = tmp_path / "v5"
    _write_page_doc(second, "doc1", value="present", version=None, rev=5, ruled_at=T2)
    assert _import_page(second, records, packet).imported == ["feat|k1"]


def _stored_pairs(records: Path) -> list[tuple[int, bool]]:
    return sorted((lab["ruling_doc_version"], lab["label"]) for lab in _labels(records))


def test_version_4_at_t3_disagreeing_with_version_5_is_a_conflict(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    _store_v3_at_t4_and_v5_at_t2(records, packet, tmp_path)

    incoming = tmp_path / "v4"
    _write_page_doc(incoming, "doc1", value="absent", version=None, rev=4, ruled_at=T3)
    report = _import_page(incoming, records, packet)

    assert report.conflicts == ["feat|k1"]
    assert report.skipped == []
    assert report.imported == []
    assert _stored_pairs(records) == [(3, False), (5, True)]


def test_version_4_at_t3_agreeing_with_version_5_is_skipped(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    _store_v3_at_t4_and_v5_at_t2(records, packet, tmp_path)

    incoming = tmp_path / "v4"
    _write_page_doc(incoming, "doc1", value="present", version=None, rev=4, ruled_at=T3)
    report = _import_page(incoming, records, packet)

    assert report.conflicts == []
    assert report.skipped == ["feat|k1"]
    assert _stored_pairs(records) == [(3, False), (5, True)]


def test_version_4_at_t1_is_skipped_not_conflict(tmp_path: Path) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    _store_v3_at_t4_and_v5_at_t2(records, packet, tmp_path)

    incoming = tmp_path / "v4"
    _write_page_doc(incoming, "doc1", value="absent", version=None, rev=4, ruled_at=T1)
    report = _import_page(incoming, records, packet)

    assert report.conflicts == []
    assert report.skipped == ["feat|k1"]
    assert _stored_pairs(records) == [(3, False), (5, True)]


@pytest.mark.parametrize(("rev", "ruled_at", "value"), [(3, T4, "absent"), (5, T2, "present")])
def test_importing_a_stored_ruling_again_is_skipped(
    tmp_path: Path, rev: int, ruled_at: str, value: str
) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    _store_v3_at_t4_and_v5_at_t2(records, packet, tmp_path)

    again = tmp_path / "again"
    _write_page_doc(again, "doc1", value=value, version=None, rev=rev, ruled_at=ruled_at)
    report = _import_page(again, records, packet)

    assert report.conflicts == []
    assert report.skipped == ["feat|k1"]
    assert _stored_pairs(records) == [(3, False), (5, True)]


def test_version_4_at_t3_disagreeing_with_version_5_exits_1_from_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    packet_path = tmp_path / "ruling_packet.json"
    packet_path.write_text(packet.to_json(), encoding="utf-8")
    _store_v3_at_t4_and_v5_at_t2(records, packet, tmp_path)

    incoming = tmp_path / "v4"
    _write_page_doc(incoming, "doc1", value="absent", version=None, rev=4, ruled_at=T3)
    code = _run_cli(
        ["--packet", str(packet_path), str(incoming),
         "--records-dir", str(records), "--page-url", PAGE_URL]
    )

    assert code == 1
    assert "feat|k1" in capsys.readouterr().err


@pytest.mark.parametrize(("rev", "ruled_at", "value"), [(3, T4, "absent"), (5, T2, "present")])
def test_importing_a_stored_ruling_again_exits_0_from_cli(
    tmp_path: Path, rev: int, ruled_at: str, value: str
) -> None:
    records = tmp_path / "logs"
    _write_verdict(records, "k1", ZERO)
    packet = _packet(records)
    packet_path = tmp_path / "ruling_packet.json"
    packet_path.write_text(packet.to_json(), encoding="utf-8")
    _store_v3_at_t4_and_v5_at_t2(records, packet, tmp_path)

    again = tmp_path / "again"
    _write_page_doc(again, "doc1", value=value, version=None, rev=rev, ruled_at=ruled_at)
    code = _run_cli(
        ["--packet", str(packet_path), str(again),
         "--records-dir", str(records), "--page-url", PAGE_URL]
    )

    assert code == 0


def _incoming(doc_version: int, ruled_at: str, rewrite: str | None) -> OwnerRuling:
    return OwnerRuling(
        item_id="feat|k1", answer={}, rewrite=rewrite, viewer_id=None, ruled_at=ruled_at,
        doc_version=doc_version, source_path="",
    )


def _stored(version: int, ruled_at: str, label: bool, rewrite: str | None = None) -> dict[str, Any]:
    return {"ruling_doc_version": version, "ruled_at": ruled_at, "label": label, "owner_rewrite": rewrite}


@pytest.mark.parametrize(
    ("version", "ruled_at", "label", "rewrite", "conflict"),
    [
        (3, T4, True, None, False),  # the stored version 3 again
        (4, T4, True, None, True),  # another version
        (3, T3, True, None, True),  # another time
        (3, T4, False, None, True),  # another label
        (3, T4, True, "y", True),  # another rewrite
    ],
)
def test_only_an_exact_copy_of_a_stored_ruling_is_exempt(
    version: int, ruled_at: str, label: bool, rewrite: str | None, conflict: bool
) -> None:
    stored = [_stored(3, T4, True), _stored(5, T2, True, "x")]
    ruling = _incoming(doc_version=version, ruled_at=ruled_at, rewrite=rewrite)
    assert _is_conflict(ruling, label, stored) is conflict


def test_equal_highest_versions_compare_with_the_latest_of_them() -> None:
    stored = [_stored(3, T4, False), _stored(5, T1, True), _stored(5, T3, True)]
    ruling = _incoming(doc_version=4, ruled_at=T2, rewrite=None)
    assert _is_conflict(ruling, False, stored) is False
