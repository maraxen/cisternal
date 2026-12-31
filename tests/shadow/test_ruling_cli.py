"""Tests for the `cisternal shadow packet` command (Task 2 of the ruling UI).

Covers: a packet file written from adapter items with the stdout summary,
the empty-store path (exit 0, no file), and an unknown adapter (exit 2).
"""

from __future__ import annotations

import json
import socket
from dataclasses import replace
from pathlib import Path

import pytest

import cisternal.shadow.ruling.adapters as adapters_mod
from cisternal.cli import app
from cisternal.shadow.ruling.packet import Origin, RulingItem, build_packet, load_packet


def _item(i: int, *, probe: bool = False) -> RulingItem:
    return RulingItem(
        item_id=f"feat|k{i}",
        feature="feat",
        subject_key=f"k{i}",
        is_probe=probe,
        inputs_sha256="0" * 64,
        answer={"kind": "binary", "positive": "present", "negative": "absent"},
        show={"text": f"text {i}"},
        adapter="fake",
    )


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
    """Register a fake `fake` adapter behind the entry-point group."""

    def _register(items: list[RulingItem]) -> None:
        eps = [_FakeEntryPoint("fake", _FakeAdapter(items))]
        monkeypatch.setattr(
            adapters_mod,
            "entry_points",
            lambda group: eps if group == adapters_mod.ADAPTER_GROUP else [],
        )

    return _register


def test_packet_cli_writes_packet(
    tmp_path: Path, register_adapter, capsys: pytest.CaptureFixture[str]
) -> None:
    register_adapter([_item(0), _item(1, probe=True), _item(2)])
    store = tmp_path / "store"
    store.mkdir()
    out = tmp_path / "ruling_packet.json"

    with pytest.raises(SystemExit) as exit_info:
        app(
            [
                "shadow", "packet",
                "--adapter", "fake",
                "--store", str(store),
                "--out", str(out),
                "--session-id", "sess-1",
                "--task-id", "261124_shadow-ruling-ui",
            ]
        )
    assert exit_info.value.code in (0, None)

    assert out.exists()
    summary = json.loads(capsys.readouterr().out)
    assert summary["items"] == 3
    assert summary["probes"] == 1
    assert summary["sheet_only"] == 0
    assert summary["packet"] == str(out)

    packet = load_packet(out)
    assert packet.origin.host == socket.gethostname()
    assert packet.origin.store_kind == "cisternal_records"
    assert Path(packet.origin.store_path).is_absolute()
    assert packet.origin.store_path == str(store.resolve())
    assert packet.origin.session_id == "sess-1"
    assert packet.origin.task_id == "261124_shadow-ruling-ui"
    assert any(it.is_probe for it in packet.items)  # the probe is in the packet, not pinned first


def test_packet_cli_nothing_open(
    tmp_path: Path, register_adapter, capsys: pytest.CaptureFixture[str]
) -> None:
    register_adapter([])
    store = tmp_path / "store"
    store.mkdir()
    out = tmp_path / "ruling_packet.json"

    with pytest.raises(SystemExit) as exit_info:
        app(
            [
                "shadow", "packet",
                "--adapter", "fake",
                "--store", str(store),
                "--out", str(out),
                "--session-id", "sess-1",
                "--task-id", "261124_shadow-ruling-ui",
            ]
        )
    assert exit_info.value.code in (0, None)
    assert not out.exists()
    assert json.loads(capsys.readouterr().out) == {
        "packet": None,
        "message": "nothing to rule",
    }


def test_packet_cli_unknown_adapter(
    tmp_path: Path, register_adapter, capsys: pytest.CaptureFixture[str]
) -> None:
    register_adapter([_item(0)])
    store = tmp_path / "store"
    store.mkdir()
    out = tmp_path / "ruling_packet.json"

    with pytest.raises(SystemExit) as exit_info:
        app(
            [
                "shadow", "packet",
                "--adapter", "no-such-adapter",
                "--store", str(store),
                "--out", str(out),
                "--session-id", "sess-1",
                "--task-id", "261124_shadow-ruling-ui",
            ]
        )
    assert exit_info.value.code == 2
    assert not out.exists()
    assert "no-such-adapter" in capsys.readouterr().err


def test_cli_page_mixed_packet_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    triage = replace(
        _item(0),
        card=_CLI_CARD,
        show={"text": "t0", "triage_meta": {"batch_kind": "ack"}},
    )
    packet = build_packet(
        [triage, replace(_item(1), card=_CLI_CARD)],
        Origin(
            host=socket.gethostname(),
            store_kind="cisternal_records",
            store_path=str(tmp_path / "store"),
            session_id="sess-1",
            task_id="261215_ruling-cards-base",
        ),
    )
    packet_path = tmp_path / "ruling_packet.json"
    packet_path.write_text(packet.to_json(include_card=True) + "\n", encoding="utf-8")
    out = tmp_path / "ruling_page.html"

    with pytest.raises(SystemExit) as exit_info:
        app(["shadow", "page", "--packet", str(packet_path), "--out", str(out)])
    assert exit_info.value.code == 2
    assert not out.exists()
    err = capsys.readouterr().err
    assert "mixed_epistemic_mode" in err
    assert "Traceback" not in err


def test_cli_import_owner_skip_exits_0(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    records = tmp_path / "logs"
    packet = build_packet(
        [_item(0)],
        Origin(
            host=socket.gethostname(),
            store_kind="cisternal_records",
            store_path=str(records.resolve()),
            session_id="sess-1",
            task_id="261215_ruling-cards-base",
        ),
    )
    packet_path = tmp_path / "ruling_packet.json"
    packet_path.write_text(packet.to_json() + "\n", encoding="utf-8")
    source = tmp_path / "page"
    target = source / "cisternal_rulings"
    target.mkdir(parents=True)
    doc = {
        "item_id": "feat|k0",
        "answer": {"skipped": True},
        "skipped": True,
        "packet_id": packet.packet_id,
        "rev": 1,
        "viewer_id": "viewer-1",
        "ruled_at": "2026-11-24T10:00:00+00:00",
    }
    (target / "doc0.json").write_text(json.dumps(doc), encoding="utf-8")

    with pytest.raises(SystemExit) as exit_info:
        app(
            [
                "shadow", "import-labels", str(source),
                "--packet", str(packet_path),
                "--records-dir", str(records),
                "--page-url", "https://claude.ai/artifact/test-ruling-page",
            ]
        )
    assert exit_info.value.code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["deferred"] == ["feat|k0"]
    assert printed["refused"] == {}


def test_cli_packet_persists_card(
    tmp_path: Path, register_adapter, capsys: pytest.CaptureFixture[str]
) -> None:
    card = {"card": [{"kind": "text"}], "data": {}}
    register_adapter([replace(_item(0), card=card)])
    store = tmp_path / "store"
    store.mkdir()
    out = tmp_path / "ruling_packet.json"

    with pytest.raises(SystemExit) as exit_info:
        app(
            [
                "shadow", "packet",
                "--adapter", "fake",
                "--store", str(store),
                "--out", str(out),
                "--session-id", "sess-1",
                "--task-id", "261124_shadow-ruling-ui",
            ]
        )
    assert exit_info.value.code in (0, None)
    assert out.exists()
    written = json.loads(out.read_text(encoding="utf-8"))
    assert written["items"][0]["card"] == card
    capsys.readouterr()


def test_sheet_summary_has_no_schema(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    packet = build_packet(
        [_item(0)],
        Origin(
            host=socket.gethostname(),
            store_kind="cisternal_records",
            store_path=str(tmp_path / "store"),
            session_id="sess-1",
            task_id="261215_ruling-cards-base",
        ),
    )
    packet_path = tmp_path / "ruling_packet.json"
    packet_path.write_text(packet.to_json() + "\n", encoding="utf-8")
    out = tmp_path / "ruling_sheet.html"

    with pytest.raises(SystemExit) as exit_info:
        app(["shadow", "sheet", "--packet", str(packet_path), "--out", str(out)])
    assert exit_info.value.code in (0, None)
    summary = json.loads(capsys.readouterr().out)
    assert "schema" not in summary
    assert summary["mode"] == "sheet"
    assert out.exists()


_CLI_CARD = {
    "card": [
        {"id": "root", "component": "Card", "children": ["t"]},
        {"id": "t", "component": "Text", "text": {"@path": "/item/body"}},
    ],
    "data": {"item": {"body": "synthetic"}},
}


def test_cli_page_schema_is_always_doquet_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    packet = build_packet(
        [replace(_item(0), card=_CLI_CARD)],
        Origin(
            host=socket.gethostname(),
            store_kind="cisternal_records",
            store_path=str(tmp_path / "store"),
            session_id="sess-1",
            task_id="000000_example",
        ),
    )
    packet_path = tmp_path / "ruling_packet.json"
    packet_path.write_text(packet.to_json(include_card=True) + "\n", encoding="utf-8")
    out = tmp_path / "ruling_page.html"

    with pytest.raises(SystemExit) as exit_info:
        app(["shadow", "page", "--packet", str(packet_path), "--out", str(out)])
    assert exit_info.value.code in (0, None)
    summary = json.loads(capsys.readouterr().out)
    assert summary["schema"] == "doquet/2"


def test_cli_page_without_card_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    packet = build_packet(
        [_item(0)],
        Origin(
            host=socket.gethostname(),
            store_kind="cisternal_records",
            store_path=str(tmp_path / "store"),
            session_id="sess-1",
            task_id="000000_example",
        ),
    )
    packet_path = tmp_path / "ruling_packet.json"
    packet_path.write_text(packet.to_json() + "\n", encoding="utf-8")
    out = tmp_path / "ruling_page.html"

    with pytest.raises(SystemExit) as exit_info:
        app(["shadow", "page", "--packet", str(packet_path), "--out", str(out)])
    assert exit_info.value.code == 2
    assert not out.exists()
    err = capsys.readouterr().err
    assert "fake" in err
    assert "Traceback" not in err
