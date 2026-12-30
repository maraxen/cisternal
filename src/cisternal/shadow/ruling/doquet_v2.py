"""Map a cisternal `RulingPacket` onto a doquet/2 packet.

Page items ship a derived client id, a card and a ruling built from the item's
answer spec. Real `item_id`, `subject_key` and `is_probe` stay in the local
packet. Sheet items ship as text only.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from typing import Any, Literal, cast

import doquet
import doquet.v2

from cisternal.shadow.ruling.adapters import OwnerRuling
from cisternal.shadow.ruling.packet import PacketError, RulingItem, RulingPacket

SCHEMA_V2 = "doquet/2"
_V2_KINDS = frozenset(
    {
        "binary",
        "tags",
        "classify",
        "ack",
        "approve",
        "preview",
        "conflict_choice",
        "choice",
    }
)
_DEFAULT_SEVERITIES = ["clear", "mild"]
_MIN_SUBJECT_KEY_SCAN = 8
_DISPLAY_FIELDS = ("labels", "swipe", "irreversible", "note")


def client_id_for(packet_id: str, item_id: str) -> str:
    """Return the 16-hex client id derived from `packet_id` and `item_id`."""
    digest = hashlib.sha256((packet_id + "\x1f" + item_id).encode()).hexdigest()
    return digest[:16]


def resolve_client_ids(
    rulings: list[OwnerRuling], packet: RulingPacket
) -> list[OwnerRuling]:
    """Return copies whose derived page ids are rewritten to real item ids.

    A ruling whose `item_id` equals `client_id_for(packet.packet_id, real)`
    for some item in `packet.items` or `packet.sheet_items` is copied with
    `item_id` set to that real id. Other rulings are left unchanged. The
    input list and its rulings are not mutated.
    """
    derived_to_real = {
        client_id_for(packet.packet_id, item.item_id): item.item_id
        for item in [*packet.items, *packet.sheet_items]
    }
    resolved: list[OwnerRuling] = []
    for ruling in rulings:
        real = derived_to_real.get(ruling.item_id)
        if real is None:
            resolved.append(ruling)
        else:
            resolved.append(replace(ruling, item_id=real))
    return resolved


def _answer_kind(item: RulingItem) -> str | None:
    if not isinstance(item.answer, dict):
        return None
    kind = item.answer.get("kind")
    return kind if isinstance(kind, str) else None


def _triage_meta(item: RulingItem) -> dict[str, Any] | None:
    show = item.show
    if not isinstance(show, dict):
        return None
    meta = show.get("triage_meta")
    return meta if isinstance(meta, dict) else None


def _flag(item: RulingItem, key: str) -> Any:
    """Return `key` from the answer when it is non-None, else from triage_meta."""
    answer = item.answer
    if isinstance(answer, dict) and key in answer and answer[key] is not None:
        return answer[key]
    meta = _triage_meta(item)
    if meta is not None and key in meta and meta[key] is not None:
        return meta[key]
    return None


def _optional_list(value: Any) -> list[Any] | None:
    return list(value) if isinstance(value, list) else None


def _list_field_ok(answer: dict[str, Any], key: str) -> bool:
    """True when `key` is absent, None, or a list."""
    if key not in answer or answer[key] is None:
        return True
    return isinstance(answer[key], list)


def _choice_entry_ok(choice: Any) -> bool:
    """True when a choice is a string, or a dict whose `value` is a string."""
    if isinstance(choice, str):
        return True
    return isinstance(choice, dict) and isinstance(choice.get("value"), str)


def _nonempty_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value != "" else None


def _conflict_candidates(source: Any) -> list[dict[str, Any]]:
    """Keep the first well-formed candidate for each non-empty ruling_id."""
    if not isinstance(source, list):
        return []
    kept: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in source:
        if not isinstance(entry, dict):
            continue
        ruling_id = entry.get("ruling_id")
        if not isinstance(ruling_id, str) or ruling_id == "":
            continue
        if ruling_id in seen:
            continue
        verdicts = entry.get("verdicts")
        if not isinstance(verdicts, dict):
            continue
        if any(
            not isinstance(tag, str) or not isinstance(severity, str)
            for tag, severity in verdicts.items()
        ):
            continue
        seen.add(ruling_id)
        kept.append(entry)
    return kept


def _answer_v2_ready(item: RulingItem) -> bool:
    """True when the answer kind is mappable and its required fields are present.

    A malformed answer returns False and does not raise: the per-kind shape
    checks reject it, and so does a mapping that raises while building the
    ruling.
    """
    kind = _answer_kind(item)
    if kind not in _V2_KINDS or not isinstance(item.answer, dict):
        return False
    answer = item.answer
    if kind == "binary":
        shaped = isinstance(answer.get("positive"), str) and isinstance(
            answer.get("negative"), str
        )
    elif kind == "tags":
        shaped = isinstance(answer.get("tags"), list)
    elif kind == "classify":
        options = answer.get("options")
        shaped = options is None or isinstance(options, list)
    elif kind == "choice":
        choices = answer.get("choices")
        shaped = (
            isinstance(choices, list)
            and len(choices) > 0
            and all(_choice_entry_ok(choice) for choice in choices)
        )
    elif kind == "ack":
        actions = answer.get("actions")
        shaped = actions is None or isinstance(actions, list)
    elif kind == "approve":
        actions = answer.get("actions")
        shaped = (actions is None or isinstance(actions, list)) and _list_field_ok(
            answer, "candidates"
        )
    elif kind == "conflict_choice":
        shaped = (
            _list_field_ok(answer, "tags")
            and _list_field_ok(answer, "severities")
            and _list_field_ok(answer, "candidates")
        )
    else:
        shaped = kind == "preview"
    if not shaped:
        return False
    try:
        _ruling_for(item)
    except (PacketError, AttributeError, KeyError, TypeError, ValueError):
        return False
    return True


def _is_triage(it: dict[str, Any]) -> bool:
    """True when `show` is a dict whose `triage_meta` is a dict (any dict, including {})."""
    show = it.get("show")
    if not isinstance(show, dict):
        return False
    meta = show.get("triage_meta")
    if meta is None:
        return False
    if isinstance(meta, dict):
        return True
    raise PacketError(
        f"invalid_triage_meta: item {it.get('item_id')!r} show.triage_meta must be an "
        f"object or absent, got {type(meta).__name__}"
    )


def _epistemic_mode(items: list[dict[str, Any]]) -> str:
    """"triage" when every item carries a dict `show.triage_meta`, "blind" when none does."""
    flags = [_is_triage(it) for it in items]
    if not flags or not any(flags):
        return "blind"
    if all(flags):
        return "triage"
    raise PacketError(
        "mixed_epistemic_mode: some items carry show.triage_meta and some do not; "
        "build separate packets"
    )


def v2_ready(packet: RulingPacket) -> tuple[bool, list[str]]:
    """Whether every page item can ship as doquet/2.

    Returns `(True, [])` when there are no page items, or when every page item
    has a card and a well-formed answer of a known kind. Otherwise returns
    `(False, adapters)` with the sorted distinct adapter names of the items
    that blocked it. Sheet items never block.
    """
    if not packet.items:
        return True, []
    blocking = sorted(
        {
            item.adapter
            for item in packet.items
            if item.card is None or not _answer_v2_ready(item)
        }
    )
    if blocking:
        return False, blocking
    return True, []


def _present_fields(answer: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: answer[key] for key in keys if key in answer}


def _with_batch_kind(item: RulingItem, ruling: dict[str, Any]) -> dict[str, Any]:
    batch_kind = _flag(item, "batch_kind")
    if batch_kind is not None:
        ruling["batch_kind"] = batch_kind
    return ruling


def _preview_command(item: RulingItem) -> str | None:
    answer = item.answer
    if isinstance(answer, dict):
        command = _nonempty_str(answer.get("command"))
        if command is not None:
            return command
    return _nonempty_str(_flag(item, "cli_command"))


def _ruling_for(item: RulingItem) -> dict[str, Any]:
    answer = item.answer
    kind = answer["kind"]
    display = _DISPLAY_FIELDS
    if kind == "binary":
        return doquet.v2.rulings.binary(
            answer["positive"],
            answer["negative"],
            **_present_fields(answer, (*display, "note_required_for")),
        )
    if kind == "tags":
        extra = _present_fields(answer, (*display, "default_verdicts", "default_rewrite"))
        extra["allow_rewrite"] = answer.get("allow_rewrite")
        return _with_batch_kind(
            item,
            doquet.v2.rulings.tags(
                answer["tags"],
                answer.get("severities") or list(_DEFAULT_SEVERITIES),
                **extra,
            ),
        )
    if kind == "classify":
        options = answer.get("options")
        return _with_batch_kind(
            item,
            doquet.v2.rulings.classify(
                cast("list[str]", list(options)) if isinstance(options, list) else None,
                **_present_fields(answer, (*display, "note_required_for")),
            ),
        )
    if kind == "choice":
        return doquet.v2.rulings.choice(
            answer["choices"],
            **_present_fields(answer, (*display, "note_required_for")),
        )
    if kind == "ack":
        return doquet.v2.rulings.ack(
            _optional_list(answer.get("actions")),
            **_present_fields(
                answer, (*display, "note_required_for", "fields_required_for")
            ),
            feedback_kind=_flag(item, "feedback_kind"),
            batch_kind=_flag(item, "batch_kind"),
            needs_quote=_flag(item, "needs_quote"),
            flow_lock=_flag(item, "flow_lock"),
            require_note=answer.get("require_note") is True,
        )
    if kind == "approve":
        ruling = doquet.v2.rulings.approve(
            _optional_list(answer.get("actions")),
            **_present_fields(
                answer, (*display, "note_required_for", "fields_required_for")
            ),
            candidates=_optional_list(answer.get("candidates")),
            allow_dismiss=answer.get("allow_dismiss"),
        )
        flow_lock = _flag(item, "flow_lock")
        if flow_lock is not None:
            ruling["flow_lock"] = flow_lock
        return _with_batch_kind(item, ruling)
    if kind == "preview":
        command = _preview_command(item)
        read_only = _flag(item, "read_only") is True
        has_command = isinstance(command, str) and command.strip() != ""
        extra = _present_fields(answer, ("note",))
        return doquet.v2.rulings.preview(
            command=command,
            read_only=read_only and not has_command,
            **extra,
        )
    if kind == "conflict_choice":
        source = answer.get("candidates")
        if not isinstance(source, list):
            source = _flag(item, "relayed_candidates")
        filtered = _conflict_candidates(source)
        extra = _present_fields(
            answer, (*display, "default_verdicts", "default_rewrite")
        )
        return _with_batch_kind(
            item,
            doquet.v2.rulings.conflict(
                tags=_optional_list(answer.get("tags")),
                severities=_optional_list(answer.get("severities")),
                allow_rewrite=answer.get("allow_rewrite"),
                candidates=filtered or None,
                **extra,
            ),
        )
    raise PacketError(f"unmapped answer kind {kind!r} for doquet/2")


def _adapter_error(adapter: str, detail: str) -> PacketError:
    return PacketError(f"adapter {adapter} cannot ship doquet/2: {detail}")


def _page_item(packet: RulingPacket, item: RulingItem) -> dict[str, Any]:
    payload = item.card
    if not isinstance(payload, dict):
        raise _adapter_error(item.adapter, "card is not an object")
    card = payload.get("card")
    if not isinstance(card, list):
        raise _adapter_error(item.adapter, "card payload must be a list")
    if "data" in payload:
        data = payload["data"]
        if not isinstance(data, dict):
            raise _adapter_error(item.adapter, "card data must be an object")
    else:
        data = {}
    try:
        return doquet.v2.item(
            item_id=client_id_for(packet.packet_id, item.item_id),
            inputs_sha256=item.inputs_sha256,
            ruling=_ruling_for(item),
            card=card,
            data=data,
            facets={"feature": item.feature, "adapter": item.adapter},
        )
    except PacketError:
        raise
    except Exception as exc:
        raise _adapter_error(item.adapter, str(exc)) from exc


def _sheet_text(item: RulingItem) -> str:
    if isinstance(item.show, dict):
        text = item.show.get("text")
        if isinstance(text, str):
            return text
    return item.feature


def _sheet_item(packet: RulingPacket, item: RulingItem) -> dict[str, str]:
    return {
        "item_id": client_id_for(packet.packet_id, item.item_id),
        "text": _sheet_text(item),
    }


def _needle_forms(needle: str) -> tuple[str, str]:
    return needle, json.dumps(needle)[1:-1]


def _packet_needles(packet: RulingPacket) -> list[tuple[str, str]]:
    """Raw and JSON-escaped forms of every real id and long subject key."""
    needles: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in [*packet.items, *packet.sheet_items]:
        candidates = [item.item_id]
        if len(item.subject_key) >= _MIN_SUBJECT_KEY_SCAN:
            candidates.append(item.subject_key)
        for needle in candidates:
            if not needle or needle in seen:
                continue
            seen.add(needle)
            needles.append(_needle_forms(needle))
    return needles


def _refuse_if_leaked(
    adapter: str | None,
    part: str,
    value: Any,
    needles: list[tuple[str, str]],
) -> None:
    dumped = json.dumps(value)
    for raw, escaped in needles:
        if raw in dumped or escaped in dumped:
            if adapter is None:
                raise PacketError(f"cannot ship doquet/2: real identifier in {part}")
            raise PacketError(
                f"adapter {adapter} cannot ship doquet/2: real identifier in {part}"
            )


def _scan_page_item(
    item: RulingItem, mapped: dict[str, Any], needles: list[tuple[str, str]]
) -> None:
    _refuse_if_leaked(item.adapter, "card", mapped["card"], needles)
    _refuse_if_leaked(item.adapter, "data", mapped["data"], needles)
    _refuse_if_leaked(item.adapter, "facets", mapped["facets"], needles)
    _refuse_if_leaked(item.adapter, "ruling", mapped["ruling"], needles)


def _adapter_from_path(packet: RulingPacket, path: str) -> str | None:
    for prefix, collection in (
        ("$.items[", packet.items),
        ("$.sheet_items[", packet.sheet_items),
    ):
        if not path.startswith(prefix):
            continue
        index_text, sep, _rest = path[len(prefix) :].partition("]")
        if sep and index_text.isdigit():
            index = int(index_text)
            if 0 <= index < len(collection):
                return collection[index].adapter
    return None


def _wrap_doquet_failure(
    packet: RulingPacket,
    exc: BaseException,
    *,
    items: list[dict[str, Any]],
    sheet_items: list[dict[str, str]],
    mode: str,
) -> PacketError:
    adapter: str | None = None
    for index, item in enumerate(packet.items):
        try:
            doquet.v2.packet(
                mode=cast(Literal["blind", "triage"], mode),
                items=[items[index]],
                packet_id=packet.packet_id,
                created_at=packet.created_at,
            )
        except Exception:
            adapter = item.adapter
            break
    if adapter is None:
        problems = doquet.v2.validate(
            {
                "schema": SCHEMA_V2,
                "epistemic_mode": mode,
                "packet_id": packet.packet_id,
                "items": items,
                "sheet_items": sheet_items,
            }
        )
        if problems:
            adapter = _adapter_from_path(packet, problems[0].path)
    if adapter is not None:
        return _adapter_error(adapter, str(exc))
    return PacketError(str(exc))


def to_ruling_v2(packet: RulingPacket) -> dict[str, Any]:
    """Return the packet as a validated doquet/2 document.

    Raises:
        PacketError: The packet is not `v2_ready`, a card is malformed, a
            real item id or long subject key appears in a shipped card,
            data, facets, ruling, text or the finished packet, the
            epistemic mode is mixed, or `doquet.v2.validate` reports a
            problem.
    """
    ready, blocking = v2_ready(packet)
    if not ready:
        names = ", ".join(blocking)
        noun = "adapter" if len(blocking) == 1 else "adapters"
        raise PacketError(
            f"{noun} {names} cannot ship doquet/2: every page item needs a card and a valid answer"
        )

    needles = _packet_needles(packet)
    payload: dict[str, Any] = json.loads(packet.to_json())
    mode = _epistemic_mode([*payload["items"], *payload["sheet_items"]])
    items = []
    for item in packet.items:
        mapped = _page_item(packet, item)
        _scan_page_item(item, mapped, needles)
        items.append(mapped)
    sheet_items = []
    for item in packet.sheet_items:
        mapped_sheet = _sheet_item(packet, item)
        _refuse_if_leaked(item.adapter, "text", mapped_sheet["text"], needles)
        sheet_items.append(mapped_sheet)
    try:
        result = doquet.v2.packet(
            mode=cast(Literal["blind", "triage"], mode),
            items=items,
            packet_id=packet.packet_id,
            created_at=packet.created_at,
            sheet_items=sheet_items,
        )
    except Exception as exc:
        raise _wrap_doquet_failure(
            packet, exc, items=items, sheet_items=sheet_items, mode=mode
        ) from exc

    _refuse_if_leaked(None, "packet", result, needles)

    try:
        problems = doquet.v2.validate(result)
    except Exception as exc:
        raise PacketError(str(exc)) from exc
    if problems:
        first = problems[0]
        adapter = _adapter_from_path(packet, first.path)
        detail = f"{first.code} at {first.path}"
        if adapter is not None:
            raise _adapter_error(adapter, detail)
        raise PacketError(detail)
    return result


__all__ = ["SCHEMA_V2", "client_id_for", "resolve_client_ids", "to_ruling_v2", "v2_ready"]
