# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
# The JV-1080 address map, block sizes, model ID and checksum rule are
# transcribed as data from Roland's JV-1080 Owner's Manual (Roland
# Corporation, 1994), pp. 149-153. See docs/RESOLUTION_NOTES.md §19-§20.
# The 74-byte Common size is corroborated by the tgoelles JV-2080
# parameter map; see LICENSE and docs/RESOLUTION_NOTES.md §20.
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

"""JV-1080 patch layout, frame assembly and conversion frames.

Pure and offline: this module recognises JV-1080 DT1 frames, assembles
whole JV-1080 patches from them, counts the other JV areas it has
passed over, and builds the five frames that re-address one patch to
the JV-1080 *temporary* patch area. Nothing here opens a port or sends
a byte; sending is a caller's deliberate act, fenced by
:func:`check_conversion_frames`.

A JV-1080 DT1 frame is ``F0 41 <device> 6A 12 a1 a2 a3 a4 <data...>
<checksum> F7``: the model ID is the single byte ``6AH`` (JV-1080
Owner's Manual, Roland, 1994, p. 149), where the XV-2020's is two. The
checksum rule is Roland's usual one over address and data, taken from
:func:`xv.messages.checksum` rather than reimplemented.

Only two areas are assembled into patches: the Patch-mode temporary
patch at ``03 00 00 00`` (OM p. 150) and the user patches at
``11 nn 00 00`` for ``nn`` 0..127 (OM p. 150). Everything else with the
JV model ID -- system, user performances, user rhythm sets, and any
other address -- is counted by kind and distinct address pair, never
assembled. A patch is Common (72 bytes) plus four Tones (129 bytes
each), 588 in all (OM pp. 152-153).

Sent to the temporary patch address, the five frames of a JV-1080
patch are converted by an XV-2020 into its own patch in the edit
buffer. That is the only destination this module will build frames
for: re-addressing them to ``11 nn`` instead would overwrite the
instrument's stored user memory, so the conversion builder is guarded
by an address allowlist checked before anything could be sent.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from xv import messages
from xv.records import FrameInput

__all__ = [
    "CMD_DT1",
    "CONVERSION_ADDRESSES",
    "JV_MODEL",
    "PATCH_BLOCKS",
    "PATCH_SIZE",
    "TEMPORARY_PATCH",
    "USER_PATCH_MSB",
    "Address",
    "JvAssembly",
    "JvIssue",
    "JvPatch",
    "assemble",
    "check_conversion_frames",
    "conversion_frames",
    "is_jv_frame",
    "jv_frame",
    "non_internal_tones",
]

#: The JV-1080's model ID, one byte (OM p. 149).
JV_MODEL: int = 0x6A

#: Data Set 1, as on the XV-2020.
CMD_DT1: int = 0x12

#: A four-byte, 7-bit-per-byte Roland address.
Address = tuple[int, int, int, int]

#: The five blocks of a JV-1080 patch: ``(offset (2 bytes), size,
#: label)``, in table order (OM pp. 152-153).
PATCH_BLOCKS: tuple[tuple[tuple[int, int], int, str], ...] = (
    ((0x00, 0x00), 72, "common"),
    ((0x10, 0x00), 129, "tone 1"),
    ((0x12, 0x00), 129, "tone 2"),
    ((0x14, 0x00), 129, "tone 3"),
    ((0x16, 0x00), 129, "tone 4"),
)

#: A whole JV-1080 patch: 72 + 4 * 129 bytes (OM pp. 152-153).
PATCH_SIZE: int = 588

# The 74-byte form preserves two additional Common parameters.
COMMON_SIZES = (72, 74)

#: Patch-mode temporary patch base (OM p. 150).
TEMPORARY_PATCH: Address = (0x03, 0x00, 0x00, 0x00)

#: First address byte of the user patches, ``11 nn 00 00`` with ``nn``
#: 0..127 (OM p. 150).
USER_PATCH_MSB: int = 0x11

#: The only addresses conversion_frames may ever produce, in order:
#: the temporary patch area, Common then Tones 1-4.
CONVERSION_ADDRESSES: tuple[Address, ...] = (
    (3, 0, 0, 0),
    (3, 0, 0x10, 0),
    (3, 0, 0x12, 0),
    (3, 0, 0x14, 0),
    (3, 0, 0x16, 0),
)

#: Block lookup by its two-byte offset: index in PATCH_BLOCKS, size, label.
_BLOCK_BY_OFFSET: dict[tuple[int, int], tuple[int, int, str]] = {
    offset: (index, size, label)
    for index, (offset, size, label) in enumerate(PATCH_BLOCKS)
}


def _format(address: Sequence[int]) -> str:
    return " ".join(f"{byte:02X}" for byte in address)


@dataclass(frozen=True)
class JvPatch:
    """One assembled JV-compatible patch: five blocks in table order.

    ``slot`` is the 1-based USER number for the ``11 nn`` area and
    ``None`` for the temporary area; ``area_label`` says which, as
    ``"JV USER"`` or ``"JV TEMP"``. The blocks are validated here, at
    the one place a patch can be constructed: exactly five, sizes
    72 or 74 for Common and 129 for each tone, every byte seven-bit.
    """

    slot: int | None
    area_label: str
    blocks: tuple[bytes, ...]
    device_byte: int
    first_location: str
    first_ordinal: int

    def __post_init__(self) -> None:
        blocks = tuple(bytes(block) for block in self.blocks)
        object.__setattr__(self, "blocks", blocks)
        if len(blocks) != len(PATCH_BLOCKS):
            raise ValueError(
                f"a JV-1080 patch has {len(PATCH_BLOCKS)} blocks, not {len(blocks)}"
            )
        for (_, size, label), block in zip(PATCH_BLOCKS, blocks, strict=True):
            if len(block) not in (COMMON_SIZES if label == "common" else (size,)):
                raise ValueError(
                    f"JV patch {label} block is {len(block)} bytes, expected {size}"
                )
            if any(byte > 0x7F for byte in block):
                raise ValueError(
                    f"JV patch {label} block is not seven-bit; "
                    "SysEx data bytes must be 0-127"
                )

    @property
    def variant(self) -> str:
        """Layout indicated by the Common block, not a proven source model."""
        if len(self.blocks[0]) == 74:
            return "JV-2080-compatible"
        return "JV-1080-compatible"

    @property
    def name_bytes(self) -> bytes:
        """The name field: the first twelve bytes of the Common block."""
        return self.blocks[0][:12]

    @property
    def name(self) -> str:
        """The patch name: printable ASCII as itself, anything else ``?``."""
        return "".join(
            chr(byte) if 0x20 <= byte <= 0x7E else "?" for byte in self.name_bytes
        ).rstrip()

    def body(self) -> bytes:
        """The five blocks concatenated: 588 or 590 bytes."""
        return b"".join(self.blocks)


@dataclass(frozen=True)
class JvIssue:
    """One thing assembly refused or closed early, named where it fell."""

    location: str
    category: str  # "checksum" | "block" | "incomplete"
    detail: str


@dataclass(frozen=True)
class JvAssembly:
    """Everything a stream of frames turned into, counters included."""

    patches: tuple[JvPatch, ...]  # completion order
    issues: tuple[JvIssue, ...]
    other: tuple[tuple[str, int], ...]
    frames: int  # JV (model 6A) frames seen in total


def jv_frame(
    address: Sequence[int], data: Sequence[int], *, device: int = 0x10
) -> bytes:
    """One JV-1080 DT1 frame: ``F0 41 <device> 6A 12 <address> <data> sum F7``.

    ``device`` is the wire byte, passed through as a wire byte and
    never converted. Address and data bytes are refused outside the
    seven-bit range rather than masked: a masked address would aim
    the frame somewhere else entirely and still look well-formed.
    The checksum covers address and data, by
    :func:`xv.messages.checksum` (OM p. 149).
    """
    if not 0 <= device <= 0x7F:
        raise ValueError(f"device byte {device} is outside the 7-bit range")
    payload = list(messages.pack_address(address)) + [int(byte) for byte in data]
    for byte in payload:
        if not 0 <= byte <= 0x7F:
            raise ValueError(f"data byte {byte} is outside the 7-bit range")
    return (
        bytes((messages.SYSEX_START, messages.ROLAND_ID, device, JV_MODEL, CMD_DT1))
        + bytes(payload)
        + bytes((messages.checksum(payload), messages.SYSEX_END))
    )


def is_jv_frame(frame: bytes) -> bool:
    """Whether a frame is in the JV-1080's SysEx shape at all.

    ``F0 41 <device> 6A ... F7`` and at least twelve bytes -- the
    header, four address bytes, a checksum and F7 leave room for no
    data at all in fewer. The command byte is not judged here: a JV
    frame that is not a DT1 is still a JV frame, and assembly counts
    it as one.
    """
    return (
        len(frame) >= 12
        and frame[0] == messages.SYSEX_START
        and frame[1] == messages.ROLAND_ID
        and frame[3] == JV_MODEL
        and frame[-1] == messages.SYSEX_END
    )


def _checksum_valid(frame: bytes) -> bool:
    """Whether a JV DT1 frame's checksum matches its address and data."""
    body = frame[5:-2]
    if frame[-2] > 0x7F or any(byte > 0x7F for byte in body):
        return False
    return messages.checksum(body) == frame[-2]


def _checksum_detail(frame: bytes) -> str:
    body = frame[5:-2]
    address = _format(body[:4])
    if frame[-2] <= 0x7F and all(byte <= 0x7F for byte in body):
        expected = messages.checksum(body)
        return (
            f"JV DT1 checksum mismatch at {address}: frame carries "
            f"{frame[-2]:#04x}, the address and data sum to {expected:#04x}"
        )
    return (
        f"JV DT1 checksum mismatch at {address}: frame carries "
        f"{frame[-2]:#04x}, outside the seven-bit range"
    )


def _other_kind(first: int, second: int) -> str:
    """The counted kind of a non-patch JV address, by its first two bytes."""
    if first == 0x00:
        return "system"
    if first == 0x10 and second in (0x40, 0x41):
        return "rhythm"
    if first == 0x10 and 0x00 <= second <= 0x1F:
        return "performance"
    return "other"


def _is_patch_area(address: Address) -> bool:
    """Whether an address is in one of the two areas assembled as patches."""
    return (address[0], address[1]) == (0x03, 0x00) or address[0] == USER_PATCH_MSB


def _slot_and_label(address: Address) -> tuple[int | None, str]:
    if (address[0], address[1]) == (0x03, 0x00):
        return None, "JV TEMP"
    return address[1] + 1, "JV USER"


@dataclass
class _Partial:
    """One patch under assembly: the blocks seen so far, and whence."""

    record_base: Address
    slot: int | None
    area_label: str
    device_byte: int
    first_location: str
    first_ordinal: int
    blocks: dict[int, bytes] = field(default_factory=dict)

    def missing_labels(self) -> list[str]:
        return [
            label
            for index, (_, _, label) in enumerate(PATCH_BLOCKS)
            if index not in self.blocks
        ]

    def describe(self) -> str:
        slot = "temporary area" if self.slot is None else f"slot {self.slot}"
        return f"JV patch at {_format(self.record_base)} ({self.area_label}, {slot})"


def _close_partial(
    partial: _Partial, location: str, reason: str, issues: list[JvIssue]
) -> None:
    issues.append(
        JvIssue(
            location,
            "incomplete",
            f"{partial.describe()}: {reason}, missing "
            + ", ".join(partial.missing_labels()),
        )
    )


def _add_patch_block(
    inp: FrameInput,
    address: Address,
    data: bytes,
    device: int,
    partials: dict[Address, _Partial],
    issues: list[JvIssue],
) -> JvPatch | None:
    """Fold one patch-area DT1 into its partial, emitting when complete."""
    found = _BLOCK_BY_OFFSET.get((address[2], address[3]))
    if found is None:
        issues.append(
            JvIssue(
                inp.location,
                "block",
                f"JV DT1 address {_format(address)} is not a patch "
                "block start: an off-boundary or split block, "
                "not reassembled",
            )
        )
        return None
    block_index, size, label = found
    if len(data) not in (COMMON_SIZES if block_index == 0 else (size,)):
        expected = "72 or 74" if block_index == 0 else str(size)
        issues.append(
            JvIssue(
                inp.location,
                "block",
                f"JV patch {label} at {_format(address)} is "
                f"{len(data)} bytes, expected {expected}: a split or "
                "partial block, not reassembled",
            )
        )
        return None
    record_base: Address = (address[0], address[1], 0, 0)
    partial = partials.get(record_base)
    if partial is not None and partial.device_byte != device:
        _close_partial(
            partial,
            inp.location,
            f"mixed device byte {device:#04x} after "
            f"{partial.device_byte:#04x}; closed as incomplete",
            issues,
        )
        del partials[record_base]
        partial = None
    if partial is not None and block_index in partial.blocks:
        _close_partial(
            partial,
            inp.location,
            f"duplicate {label} block; closed the earlier partial as incomplete",
            issues,
        )
        del partials[record_base]
        partial = None
    if partial is None:
        slot, area_label = _slot_and_label(address)
        partial = _Partial(
            record_base=record_base,
            slot=slot,
            area_label=area_label,
            device_byte=device,
            first_location=inp.location,
            first_ordinal=inp.ordinal,
        )
        partials[record_base] = partial
    partial.blocks[block_index] = data
    if len(partial.blocks) != len(PATCH_BLOCKS):
        return None
    blocks = tuple(partial.blocks[index] for index in range(len(PATCH_BLOCKS)))
    del partials[record_base]
    return JvPatch(
        slot=partial.slot,
        area_label=partial.area_label,
        blocks=blocks,
        device_byte=partial.device_byte,
        first_location=partial.first_location,
        first_ordinal=partial.first_ordinal,
    )


def _count_other_address(
    address: Address, seen: dict[str, set[tuple[int, int]]]
) -> None:
    kind = _other_kind(address[0], address[1])
    seen.setdefault(kind, set()).add((address[0], address[1]))


def _count_non_dt1(frame: bytes, seen: dict[str, set[tuple[int, int]]]) -> int:
    """Count one non-DT1 JV frame; 1 if it carries no address to group by."""
    if len(frame) < 7:
        return 1
    _count_other_address((frame[5], frame[6], 0, 0), seen)
    return 0


def _other_counts(
    seen: dict[str, set[tuple[int, int]]], unaddressed: int
) -> tuple[tuple[str, int], ...]:
    out: list[tuple[str, int]] = []
    for kind in ("performance", "rhythm", "system", "other"):
        count = len(seen.get(kind, set()))
        if kind == "other":
            count += unaddressed
        if count > 0:
            out.append((kind, count))
    return tuple(out)


def assemble(inputs: Iterable[FrameInput]) -> JvAssembly:
    """Assemble JV-1080 patches from a stream of frames, in input order.

    Patches come out in completion order, and only from the temporary
    patch area (``03 00``) and the user patches (``11 nn``): every
    other JV area is counted in ``other`` by kind and distinct address
    pair, never assembled. Non-JV frames -- an XV-2020 ``00 10`` frame
    among them -- are ignored entirely and not counted even in
    ``frames``. Within a patch area, a block at no block offset or of
    the wrong size is a ``"block"`` issue and is not reassembled; a bad
    checksum is a ``"checksum"`` issue and the frame is skipped; a
    changed device byte or a repeated block closes the earlier partial
    as ``"incomplete"`` naming the missing blocks, and a partial left
    open at the end of the stream is likewise ``"incomplete"``.
    """
    patches: list[JvPatch] = []
    issues: list[JvIssue] = []
    frames = 0
    seen: dict[str, set[tuple[int, int]]] = {}
    unaddressed_other = 0
    partials: dict[Address, _Partial] = {}
    for inp in inputs:
        frame = bytes(inp.frame)
        if not is_jv_frame(frame):
            continue
        frames += 1
        if frame[4] != CMD_DT1:
            unaddressed_other += _count_non_dt1(frame, seen)
            continue
        if not _checksum_valid(frame):
            issues.append(JvIssue(inp.location, "checksum", _checksum_detail(frame)))
            continue
        body = frame[5:-2]
        address: Address = (body[0], body[1], body[2], body[3])
        if _is_patch_area(address):
            patch = _add_patch_block(
                inp, address, bytes(body[4:]), frame[2], partials, issues
            )
            if patch is not None:
                patches.append(patch)
        else:
            _count_other_address(address, seen)
    for partial in sorted(partials.values(), key=lambda item: item.first_ordinal):
        issues.append(
            JvIssue(
                partial.first_location,
                "incomplete",
                f"{partial.describe()}: incomplete patch, missing "
                + ", ".join(partial.missing_labels()),
            )
        )
    return JvAssembly(
        patches=tuple(patches),
        issues=tuple(issues),
        other=_other_counts(seen, unaddressed_other),
        frames=frames,
    )


def _check_conversion_frame(index: int, frame: bytes) -> None:
    expected_address = CONVERSION_ADDRESSES[index]
    _, expected_size, label = PATCH_BLOCKS[index]
    if not is_jv_frame(frame) or frame[4] != CMD_DT1:
        raise ValueError(
            f"conversion frame {index} is not a JV DT1 frame (model 6AH, command 12H)"
        )
    body = frame[5:-2]
    address: Address = (body[0], body[1], body[2], body[3])
    if address != expected_address:
        raise ValueError(
            f"conversion frame {index} addresses {_format(address)}, "
            f"expected {_format(expected_address)}: only the temporary "
            "patch area may be produced, never a user patch address"
        )
    if not _checksum_valid(frame):
        raise ValueError(f"conversion frame {index} has a bad checksum")
    data_size = len(body) - 4
    if data_size not in (COMMON_SIZES if index == 0 else (expected_size,)):
        raise ValueError(
            f"conversion frame {index} ({label}) carries {data_size} "
            f"bytes of data, expected {expected_size}"
        )


def check_conversion_frames(frames: Sequence[bytes]) -> None:
    """Refuse any conversion frame set that is not exactly the allowed five.

    This is a safety fence, checked before anything could be sent:
    sending to ``11 nn`` would overwrite the instrument's stored user
    memory, so a frame for any address other than the temporary patch
    addresses in :data:`CONVERSION_ADDRESSES` must be refused outright.

    Raises :class:`ValueError` unless there are exactly five frames,
    each a JV DT1 (``F0 41 .. 6A 12 .. F7``), frame *i* addressed at
    ``CONVERSION_ADDRESSES[i]``, checksum valid, and carrying exactly
    its block's PATCH_BLOCKS size of data.
    """
    if len(frames) != len(CONVERSION_ADDRESSES):
        raise ValueError(
            f"a conversion is exactly {len(CONVERSION_ADDRESSES)} frames, "
            f"not {len(frames)}"
        )
    for index, frame in enumerate(frames):
        _check_conversion_frame(index, bytes(frame))


def conversion_frames(patch: JvPatch, *, device: int) -> tuple[bytes, ...]:
    """The five JV DT1 frames that re-address ``patch`` to the temporary area.

    The XV-2020 converts a JV-1080 patch sent to its temporary patch
    address (``03 00 xx 00``, model ``6A``) into its own patch in the
    edit buffer. The frames built here are run through
    :func:`check_conversion_frames` before being returned, so no
    frame for any other address can leave this function.
    """
    frames = tuple(
        jv_frame(CONVERSION_ADDRESSES[index], patch.blocks[index], device=device)
        for index in range(len(PATCH_BLOCKS))
    )
    check_conversion_frames(frames)
    return frames


def non_internal_tones(patch: JvPatch) -> tuple[int, ...]:
    """1-based tones that are on and do not use an internal wave.

    Tone Switch at tone offset ``00H`` (0 off, 1 on) and Wave Group at
    offset ``01H`` (0 = INT; nonzero = PCM card or expansion board),
    OM p. 152. A tone counts here when its switch is nonzero and its
    wave group is nonzero -- the tones an XV-2020 conversion cannot
    reproduce from its internal waves alone.
    """
    tones: list[int] = []
    for index in range(1, len(PATCH_BLOCKS)):
        block = patch.blocks[index]
        if block[0] != 0 and block[1] != 0:
            tones.append(index)
    return tuple(tones)
