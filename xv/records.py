# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
# The DT1 frame shape, the ``00 10`` model ID and the checksum rule --
# over address *and* data -- are transcribed as data from Roland's own
# "MIDI Implementation" chapter of the XV-2020 Owner's Manual (Roland
# Corporation, 2003), OM pp. 140-146. See docs/RESOLUTION_NOTES.md §1.
#
# rxved is free software: you can redistribute it and/or modify it under the
# terms of the GNU General Public License as published by the Free Software
# Foundation, either version 2 of the License, or (at your option) any later
# version.
#
# rxved is distributed in the hope that it will be useful, but WITHOUT ANY
# WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU General Public License for more
# details.

"""DT1 frames in, whole records out: classification and assembly.

A frame's classification is kept deliberately plain about what it
cannot be:

* **foreign** -- not Roland, or too malformed to be anyone's DT1.
  A shared MIDI port carries other traffic all the time; counting it
  is not an error.
* **other Roland model** -- Roland, but the model bytes are not
  ``00 10`` (a ``6A`` JV layout, a ``00 6B`` layout, ...). Counted,
  and named in an issue with the model bytes, because it is a
  different layout this build does not reinterpret.
* **other XV** -- model ``00 10`` but not a DT1 (an RQ1, say), or a
  DT1 outside every record area (Setup, System, ...). Recognised XV
  data that is not a record; counted, not an error.
* **bad checksum** -- an XV DT1 whose checksum fails. A named issue:
  corruption on our own conversation.
* **malformed** -- an XV DT1 too short to contain its address and
  checksum. A named issue rather than silently counting it as foreign.
* **candidate** -- a well-formed XV DT1, matched against the block
  index by its exact address.

Assembly is keyed by ``(kind, record base)`` -- the base of the one
slot the frame belongs to, never the bank base. A repeated block
closes the earlier partial as incomplete and starts a fresh one, so
a repeated slot in a stream survives as two records, in order. A
record's blocks must share one device byte. Blocks are never padded,
truncated or joined: a wrong size or an off-boundary address is a
named issue, and the stream carries on.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from xv import layouts, messages
from xv.layouts import AREAS, KINDS, LAYOUTS, Area

__all__ = [
    "Assembly",
    "FrameInput",
    "Issue",
    "Record",
    "address_sub",
    "KNOWN_MODELS",
    "assemble",
    "roland_model",
    "validate_record",
]

#: A four-byte, 7-bit-per-byte Roland address.
Address = tuple[int, int, int, int]


@dataclass(frozen=True)
class FrameInput:
    """One frame, with the provenance its source can honestly give."""

    frame: bytes
    location: str
    ordinal: int
    segment: str | None = None


@dataclass(frozen=True)
class Record:
    """One assembled record: the blocks concatenated in table order."""

    kind: str
    slot: int | None
    area_label: str
    body: bytes
    first_ordinal: int
    segment: str | None
    device_byte: int


@dataclass(frozen=True)
class Issue:
    """One thing assembly refused or closed early, named where it fell."""

    location: str
    category: str
    detail: str


@dataclass(frozen=True)
class Assembly:
    """Everything a stream of frames turned into, counters included."""

    records: tuple[Record, ...]
    issues: tuple[Issue, ...]
    foreign: int
    other_roland: int
    other_xv: int


def _flatten(address: Sequence[int]) -> int:
    """A four-byte base-128 address as a plain integer."""
    value = 0
    for byte in address:
        value = value * 128 + byte
    return value


def _unflatten(value: int) -> Address:
    """The inverse of :func:`_flatten`."""
    return (
        (value // (128**3)) % 128,
        (value // (128**2)) % 128,
        (value // 128) % 128,
        value % 128,
    )


def address_sub(a: Sequence[int], b: Sequence[int]) -> Address:
    """``a - b`` in base 128: the inverse of :func:`xv.messages.address_add`.

    Roland addresses carry at 128, so subtraction borrows at 128 too:
    ``01 00 00 00`` minus ``00 7E 00 00`` is ``00 02 00 00``, not
    anything a byte-wise subtraction would say. A result below zero
    is refused rather than wrapped.
    """
    left = messages.pack_address(a)
    right = messages.pack_address(b)
    difference = _flatten(left) - _flatten(right)
    if difference < 0:
        raise ValueError(
            f"address {tuple(left)} is below {tuple(right)}; "
            "base-128 subtraction would be negative"
        )
    return _unflatten(difference)


def validate_record(body: bytes, kind: str) -> bytes:
    """One stored record, checked for kind, exact width and seven bits.

    This is the check every path that stores bytes goes through --
    including a caller-supplied name, which is exactly the path that
    would otherwise skip it.
    """
    layout = LAYOUTS.get(kind)
    if layout is None:
        known = ", ".join(sorted(LAYOUTS))
        raise ValueError(f"unknown record kind {kind!r}; known kinds: {known}")
    data = bytes(body)
    if len(data) != layout.total:
        raise ValueError(f"a {kind} record is {layout.total} bytes, not {len(data)}")
    for offset, byte in enumerate(data):
        if byte & 0x80:
            raise ValueError(
                f"{kind} record byte {offset} is {byte:#04x}; "
                "SysEx data must be seven-bit (bit 7 set)"
            )
    return data


@dataclass(frozen=True)
class _Decoded:
    """The classification of one frame, before assembly sees it."""

    status: str
    device: int = 0
    address: Address = (0, 0, 0, 0)
    data: bytes = b""
    detail: str = ""
    model: str = ""


#: Models other than the XV-2020 that have been seen, and where each is
#: documented. Hex is always shown; a name is shown only for what a Roland
#: document of the owner's own says. ``6A`` is the JV-1080's model ID: "The
#: model ID of the JV-1080 is 6AH" (JV-1080 Owner's Manual, Roland, 1994,
#: p. 149, and the address map on p. 150). One byte, where the XV-2020's is two.
KNOWN_MODELS: dict[str, str] = {
    "6A": "the JV-1080's model ID (JV-1080 Owner's Manual p. 149)",
}


def roland_model(frame: bytes) -> bytes:
    """The model ID of a Roland frame: zero extension bytes, then one more.

    ``00 10`` (XV-2020) is two bytes and ``6A`` (JV-1080) is one, so the
    command byte is not at a fixed offset. Reading two bytes for every model
    reported the JV-1080 as "6A 12", which names the Data Set 1 command as if
    it were part of the model.
    """
    end = 3
    while end < min(len(frame) - 1, 6) and frame[end] == 0:
        end += 1
    return bytes(frame[3 : end + 1])


def _hex(data: bytes) -> str:
    return " ".join(f"{byte:02X}" for byte in data)


def _decode(frame: bytes) -> _Decoded:
    """Classify one frame with the same rules as ``messages.parse_dt1``.

    ``parse_dt1`` is not used directly because it returns ``None``
    for every model but ``00 10`` alike, and the distinction between
    "somebody else's traffic", "another Roland layout" and "our own
    model, not a DT1" is the whole point of counting them apart.
    """
    if len(frame) < 7:
        return _Decoded("foreign")
    if frame[0] != messages.SYSEX_START or frame[-1] != messages.SYSEX_END:
        return _Decoded("foreign")
    if frame[1] != messages.ROLAND_ID:
        return _Decoded("foreign")
    model = roland_model(frame)
    if model != bytes(messages.MODEL_ID):
        return _Decoded("other_roland", model=_hex(model))
    if frame[5] != messages.CMD_DT1:
        return _Decoded("other_xv")
    if len(frame) < 12:
        return _Decoded(
            "malformed",
            detail=(
                f"XV DT1 frame is too short: {len(frame)} bytes, expected at "
                "least 12 for the header, four-byte address, checksum and "
                "SysEx end; check for a truncated frame"
            ),
        )
    body = frame[6:-2]
    if any(byte > 0x7F for byte in body) or frame[-2] > 0x7F:
        return _Decoded("foreign")
    expected = messages.checksum(body)
    if frame[-2] != expected:
        return _Decoded(
            "checksum",
            detail=(
                f"DT1 checksum mismatch: frame carries {frame[-2]:#04x}, "
                f"the address and data sum to {expected:#04x}"
            ),
        )
    return _Decoded(
        "candidate",
        device=frame[2],
        address=(body[0], body[1], body[2], body[3]),
        data=bytes(body[4:]),
    )


def _format(address: Address) -> str:
    return " ".join(f"{byte:02X}" for byte in address)


#: The largest block offset of each kind, as a flattened base-128 value:
#: how far past its record base a block address in that area can reach.
_MAX_OFFSET: dict[str, int] = {
    kind: max(_flatten(block.offset) + block.size - 1 for block in layout.blocks)
    for kind, layout in LAYOUTS.items()
}


def _in_record_area(address: Address) -> bool:
    """Whether an address lies inside some record area's reach.

    Not a block start -- a hole inside an area, whose DT1 is a named
    block issue -- as opposed to an address in no record area at all
    (Setup, System), which is counted as other XV data.
    """
    for area in AREAS:
        try:
            relative = _flatten(address_sub(address, area.base))
        except ValueError:
            continue
        if area.slotless:
            if relative <= _MAX_OFFSET[area.kind]:
                return True
            continue
        slot_index, remainder = divmod(relative, _flatten(area.step))
        if slot_index < area.count and remainder <= _MAX_OFFSET[area.kind]:
            return True
    return False


@dataclass
class _Partial:
    """One record under assembly: the blocks seen so far, and whence."""

    kind: str
    area: Area
    slot: int | None
    record_base: Address
    device_byte: int
    first_ordinal: int
    first_location: str
    segment: str | None
    blocks: dict[int, bytes] = field(default_factory=dict)

    def missing_labels(self) -> list[str]:
        layout = LAYOUTS[self.kind]
        return [
            block.label
            for index, block in enumerate(layout.blocks)
            if index not in self.blocks
        ]

    def describe(self) -> str:
        slot = "temporary area" if self.slot is None else f"slot {self.slot}"
        return (
            f"{self.kind} record at {_format(self.record_base)} "
            f"({self.area.label}, {slot})"
        )


def _locate_any(
    address: Address,
) -> tuple[str, Area, int | None, int] | None:
    """The (kind, area, slot, block) of an exact block address."""
    for kind in KINDS:
        found = layouts.locate_block(kind, address)
        if found is not None:
            area, slot, block_index = found
            return kind, area, slot, block_index
    return None


def _fresh_partial(
    inp: FrameInput,
    kind: str,
    area: Area,
    slot: int | None,
    record_base: Address,
    device: int,
) -> _Partial:
    return _Partial(
        kind=kind,
        area=area,
        slot=slot,
        record_base=record_base,
        device_byte=device,
        first_ordinal=inp.ordinal,
        first_location=inp.location,
        segment=inp.segment,
    )


def _add_candidate(
    inp: FrameInput,
    decoded: _Decoded,
    located: tuple[str, Area, int | None, int],
    partials: dict[tuple[str, Address], _Partial],
    issues: list[Issue],
) -> Record | None:
    """Fold one candidate DT1 into its partial, emitting when complete."""
    kind, area, slot, block_index = located
    layout = LAYOUTS[kind]
    block = layout.blocks[block_index]
    if len(decoded.data) != block.size:
        issues.append(
            Issue(
                inp.location,
                "block",
                f"{kind} {block.label} at {_format(decoded.address)} "
                f"({area.label}) is {len(decoded.data)} bytes, "
                f"expected {block.size}: a split or partial block, "
                "not reassembled",
            )
        )
        return None
    record_base = address_sub(decoded.address, block.offset)
    key = (kind, record_base)
    partial = partials.get(key)
    if partial is not None and partial.device_byte != decoded.device:
        issues.append(
            Issue(
                inp.location,
                "incomplete",
                f"{partial.describe()}: mixed device byte "
                f"{decoded.device:#04x} after "
                f"{partial.device_byte:#04x}; closed as incomplete, "
                "missing " + ", ".join(partial.missing_labels()),
            )
        )
        del partials[key]
        partial = None
    if partial is not None and block_index in partial.blocks:
        issues.append(
            Issue(
                inp.location,
                "incomplete",
                f"{partial.describe()}: duplicate {block.label} block; "
                "closed the earlier partial as incomplete, missing "
                + ", ".join(partial.missing_labels()),
            )
        )
        del partials[key]
        partial = None
    if partial is None:
        partial = _fresh_partial(inp, kind, area, slot, record_base, decoded.device)
        partials[key] = partial
    partial.blocks[block_index] = decoded.data
    if len(partial.blocks) != len(layout.blocks):
        return None
    body = b"".join(partial.blocks[index] for index in range(len(layout.blocks)))
    del partials[key]
    return Record(
        kind=kind,
        slot=partial.slot,
        area_label=partial.area.label,
        body=validate_record(body, kind),
        first_ordinal=partial.first_ordinal,
        segment=partial.segment,
        device_byte=partial.device_byte,
    )


def _unsupported_detail(model: str, count: int) -> str:
    """One sentence for every frame of one foreign model, never one per frame."""
    named = KNOWN_MODELS.get(model)
    who = f"Roland model {model}" + (f", {named}" if named else "")
    return (
        f"{count} frame(s) of {who}, not the XV-2020's 00 10: a different "
        "record layout that is not reinterpreted. None of them was imported."
    )


def _closing_issues(
    other_models: dict[str, tuple[int, str]],
    partials: dict[tuple[str, Address], _Partial],
    quiet_models: frozenset[str] = frozenset(),
) -> list[Issue]:
    """What is only known once the stream ends: foreign models, open records."""
    out = [
        Issue(first, "unsupported", _unsupported_detail(model, count))
        for model, (count, first) in other_models.items()
        if model not in quiet_models
    ]
    for partial in sorted(partials.values(), key=lambda item: item.first_ordinal):
        out.append(
            Issue(
                partial.first_location,
                "incomplete",
                f"{partial.describe()}: incomplete record, missing "
                + ", ".join(partial.missing_labels()),
            )
        )
    return out


def assemble(
    inputs: Iterable[FrameInput], *, quiet_models: frozenset[str] = frozenset()
) -> Assembly:
    """Assemble whole records from a stream of frames, in input order.

    Records come out in completion order. Nothing is silently dropped
    or overwritten: every refusal is a named :class:`Issue`, every
    recognised non-record is one of the three counters, and a good
    record after a bad one still assembles.

    Models named in ``quiet_models`` (hex strings such as ``"6A"``) are
    still counted in ``other_roland`` exactly as before, but get no
    ``"unsupported"`` closing issue: the caller is handling that model
    itself and reporting it in its own terms. The default counts and
    reports every foreign model, as before.
    """
    records: list[Record] = []
    issues: list[Issue] = []
    foreign = 0
    other_roland = 0
    other_xv = 0
    other_models: dict[str, tuple[int, str]] = {}
    partials: dict[tuple[str, Address], _Partial] = {}
    for inp in inputs:
        decoded = _decode(bytes(inp.frame))
        if decoded.status == "foreign":
            foreign += 1
            continue
        if decoded.status == "other_roland":
            other_roland += 1
            count, first = other_models.get(decoded.model, (0, inp.location))
            other_models[decoded.model] = (count + 1, first)
            continue
        if decoded.status == "other_xv":
            other_xv += 1
            continue
        if decoded.status in ("checksum", "malformed"):
            issues.append(Issue(inp.location, decoded.status, decoded.detail))
            continue
        located = _locate_any(decoded.address)
        if located is None:
            if _in_record_area(decoded.address):
                issues.append(
                    Issue(
                        inp.location,
                        "block",
                        f"DT1 address {_format(decoded.address)} is not "
                        "a block start in any record area: an "
                        "off-boundary or split block, not reassembled",
                    )
                )
            else:
                other_xv += 1
            continue
        record = _add_candidate(inp, decoded, located, partials, issues)
        if record is not None:
            records.append(record)
    issues.extend(_closing_issues(other_models, partials, quiet_models))
    return Assembly(
        records=tuple(records),
        issues=tuple(issues),
        foreign=foreign,
        other_roland=other_roland,
        other_xv=other_xv,
    )
