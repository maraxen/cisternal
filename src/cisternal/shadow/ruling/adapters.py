"""Ruling adapter protocol and registry (spec §5.1).

An adapter owns one shadow feature family. It lists the open items in a store
and folds the owner's rulings back into that store. Adapters are discovered
through the `cisternal.ruling_adapters` entry-point group.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from cisternal.shadow.ruling.packet import RulingItem, RulingPacket

ADAPTER_GROUP = "cisternal.ruling_adapters"

_OLDEST = datetime.min.replace(tzinfo=timezone.utc)


def parse_ruled_at(raw: Any) -> datetime:
    """Parse a `ruled_at` value as an aware instant.

    Missing, non-string or unreadable values count as the oldest instant, so
    they never beat a readable one. A value without a zone is taken as UTC.
    Used for page rulings and for stored owner labels alike.
    """
    text = raw.strip() if isinstance(raw, str) else ""
    if not text:
        return _OLDEST
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return _OLDEST
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


@dataclass
class OwnerRuling:
    """One owner answer as read from a packet page.

    `answer` is `{"value": "<label>"}` for binary items or
    `{"tags": {"<tag>": "clear" | "mild"}}` for tag items (empty means fine).
    """

    item_id: str
    answer: dict
    rewrite: str | None
    viewer_id: str | None
    ruled_at: str
    doc_version: int | None
    source_path: str
    # The packet id the ruling document itself carries (None when absent).
    packet_id: str | None = None


@dataclass
class ImportReport:
    """Outcome of folding rulings back into a store."""

    imported: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    # Owner skipped the item on the page; it stays open.
    deferred: list[str] = field(default_factory=list)
    refused: dict[str, str] = field(default_factory=dict)
    not_written: list[str] = field(default_factory=list)
    still_open: list[str] = field(default_factory=list)
    # Item ids whose earlier accepted ruling was replaced by a later one.
    superseded: list[str] = field(default_factory=list)
    # Item ids where a newer ruling would have changed a stored owner answer.
    # The stored answer is kept and nothing is written. Settled by a higher
    # version: re-rule on the page, or raise doc_version in the sheet's labels.json.
    conflicts: list[str] = field(default_factory=list)


@runtime_checkable
class RulingAdapter(Protocol):
    """Contract every ruling adapter implements."""

    name: str
    # The kind of store this adapter reads, e.g. "cisternal_records" or
    # "maraxiom_rubric". Recorded as the packet origin's store_kind.
    store_kind: str

    def open_items(self, store: Path, limit: int) -> list[RulingItem]:
        """Return up to `limit` items still awaiting a ruling in `store`."""
        ...

    def import_rulings(
        self,
        rulings: list[OwnerRuling],
        packet: RulingPacket,
        *,
        page_url: str | None = None,
    ) -> ImportReport:
        """Record `rulings` against the items of `packet` and report the outcome.

        `page_url` is the published ruling page, or None for a sheet import.
        """
        ...


def load_adapter(name: str) -> RulingAdapter:
    """Load a registered adapter by entry-point name.

    A class entry point is instantiated with no arguments.

    Raises:
        KeyError: No adapter with that name; the message lists the known names.
    """
    registered = {ep.name: ep for ep in entry_points(group=ADAPTER_GROUP)}
    if name not in registered:
        raise KeyError(f"unknown ruling adapter {name!r}; known: {sorted(registered)}")
    loaded = registered[name].load()
    return loaded() if isinstance(loaded, type) else loaded
