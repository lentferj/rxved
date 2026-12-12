# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
# The block sizes are transcribed as data from Roland's own
# "MIDI Implementation" chapter of the XV-2020 Owner's Manual (Roland
# Corporation, 2003), OM p. 146, and cross-checked against the block
# sizes in Roland's XV-2020 Editor Script; the performance block table
# is this project's own ``xv.params.PERFORMANCE_BLOCKS``, used on
# hardware by ``read_performance_blocks``. See
# docs/RESOLUTION_NOTES.md.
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

"""The one block table behind the sysex library's three record kinds.

A stored record is the concatenation of its kind's blocks in the order
below. Widths are exact: patch 948 bytes in 9 blocks, rhythm 17,282 in
92, performance 1,309 in 36.

**Block offsets sit in bytes 3-4, because byte 2 is the slot.** A user
address is ``<area> <slot> <block-hi> <block-lo>`` -- that is how
:func:`xv.messages.user_patch_address` builds a Common address and how
``XvBridge.read_performance_blocks`` builds every performance block
address from a two-byte base plus ``PERFORMANCE_BLOCKS``' sub-address.
So a block offset relative to its record base is ``(0, 0, hi, lo)``,
and the rhythm tones' third-byte stride carries into byte 2 past tone
56 (tone 57 is ``(0, 1, 0, 0)``) without ever reaching the next
rhythm slot, whose byte 2 steps by ``0x10``. Putting the block
selector in byte 2 instead would make block addresses collide across
slots -- USER slot 2's Tone 3 would share an address with slot 4's
Tone 2, slot 6's Tone 1 and slot 38's Common -- and no address lookup
could tell them apart.

Performance blocks are derived from
:data:`xv.params.PERFORMANCE_BLOCKS`, never copied: change that table
and this layout follows it.

:func:`locate_block` and :data:`BLOCK_INDEX` are the O(1) form of
"which block is this DT1 address?" -- every exact block address of
every slot, built once from the tables above. Building the index
refuses a duplicate address loudly, so a future table edit that
reintroduces a collision fails at import instead of misassembling
records in silence.
"""

from __future__ import annotations

from dataclasses import dataclass

from xv import messages
from xv.params import PERFORMANCE_BLOCKS

__all__ = [
    "AREAS",
    "BLOCK_INDEX",
    "KINDS",
    "LAYOUTS",
    "Area",
    "Block",
    "Layout",
    "area_for",
    "locate_block",
    "slot_number",
]

#: A four-byte, 7-bit-per-byte Roland address.
Address = tuple[int, int, int, int]

#: The three kinds the library stores.
KINDS = ("patch", "rhythm", "performance")


@dataclass(frozen=True)
class Block:
    """One named block of a record, at one offset from the record base."""

    label: str
    offset: Address
    size: int


@dataclass(frozen=True)
class Layout:
    """One kind's blocks in canonical order, its width and its FX range.

    ``fx`` is the ``[start, end)`` byte range of the MFX, Chorus and
    Reverb blocks inside the concatenated record -- the payload whose
    difference makes a duplicate an FX-only one.
    """

    kind: str
    blocks: tuple[Block, ...]
    total: int
    fx: tuple[int, int] | None


@dataclass(frozen=True)
class Area:
    """A bank of record bases, or one slotless temporary area.

    ``base`` is the first slot's record base (the only base, for a
    slotless area); slot ``n``'s record base is ``base`` plus ``step``
    taken ``n - first`` times, in base 128. ``first`` and ``count``
    are display numbers: slot 1 is the first slot, whatever its wire
    byte is.
    """

    label: str
    bank_id: str | None
    base: Address
    kind: str
    first: int
    count: int
    step: Address
    slotless: bool = False


def _total(blocks: tuple[Block, ...]) -> int:
    return sum(block.size for block in blocks)


def _fx_range(blocks: tuple[Block, ...]) -> tuple[int, int]:
    """Common, then MFX+Chorus+Reverb: the first four blocks."""
    return (blocks[0].size, sum(block.size for block in blocks[:4]))


_PATCH_BLOCKS: tuple[Block, ...] = (
    Block("Common", (0, 0, 0, 0), 79),
    Block("MFX", (0, 0, 2, 0), 145),
    Block("Chorus", (0, 0, 4, 0), 52),
    Block("Reverb", (0, 0, 6, 0), 83),
    Block("TMT", (0, 0, 0x10, 0), 41),
    Block("Tone1", (0, 0, 0x20, 0), 137),
    Block("Tone2", (0, 0, 0x22, 0), 137),
    Block("Tone3", (0, 0, 0x24, 0), 137),
    Block("Tone4", (0, 0, 0x26, 0), 137),
)

_RHYTHM_HEAD: tuple[Block, ...] = (
    Block("Common", (0, 0, 0, 0), 18),
    Block("MFX", (0, 0, 2, 0), 145),
    Block("Chorus", (0, 0, 4, 0), 52),
    Block("Reverb", (0, 0, 6, 0), 83),
)

# 88 tones from (0, 0, 0x10, 0) at a stride of (0, 0, 2, 0), built with
# the base-128 arithmetic rather than written out: tone 56 is
# (0, 0, 0x7E, 0), tone 57 carries in byte 3 to (0, 1, 0, 0) and tone
# 88 is (0, 1, 0x3E, 0).
_RHYTHM_TONES: tuple[Block, ...] = tuple(
    Block(
        f"Tone{index + 1}",
        messages.address_add(
            (0, 0, 0x10, 0),
            messages.address_scale((0, 0, 2, 0), index),
        ),
        193,
    )
    for index in range(88)
)

_RHYTHM_BLOCKS: tuple[Block, ...] = _RHYTHM_HEAD + _RHYTHM_TONES

# Derived, not copied: PERFORMANCE_BLOCKS' (hi, lo) is the block
# sub-address in bytes 3-4, exactly as read_performance_blocks uses it.
_PERFORMANCE_LAYOUT_BLOCKS: tuple[Block, ...] = tuple(
    Block(name, (0, 0, hi, lo), size) for name, (hi, lo), size in PERFORMANCE_BLOCKS
)

#: Kind -> layout. The single block table of the library.
LAYOUTS: dict[str, Layout] = {
    "patch": Layout(
        "patch", _PATCH_BLOCKS, _total(_PATCH_BLOCKS), _fx_range(_PATCH_BLOCKS)
    ),
    "rhythm": Layout(
        "rhythm",
        _RHYTHM_BLOCKS,
        _total(_RHYTHM_BLOCKS),
        _fx_range(_RHYTHM_BLOCKS),
    ),
    "performance": Layout(
        "performance",
        _PERFORMANCE_LAYOUT_BLOCKS,
        _total(_PERFORMANCE_LAYOUT_BLOCKS),
        _fx_range(_PERFORMANCE_LAYOUT_BLOCKS),
    ),
}

#: Every record area accepted: the three user banks, then the two
#: temporary areas, which hold one slotless record each.
AREAS: tuple[Area, ...] = (
    Area("USER", "USER", (0x30, 0, 0, 0), "patch", 1, 128, (0, 1, 0, 0)),
    Area("R-USER", "R-USER", (0x40, 0, 0, 0), "rhythm", 1, 4, (0, 0x10, 0, 0)),
    Area(
        "P-USER",
        "P-USER",
        (0x20, 0, 0, 0),
        "performance",
        1,
        64,
        (0, 1, 0, 0),
    ),
    Area(
        "temporary patch",
        None,
        (0x1F, 0, 0, 0),
        "patch",
        1,
        1,
        (0, 0, 0, 0),
        slotless=True,
    ),
    Area(
        "temporary performance",
        None,
        (0x10, 0, 0, 0),
        "performance",
        1,
        1,
        (0, 0, 0, 0),
        slotless=True,
    ),
)


def _flatten(address: Address) -> int:
    """A four-byte base-128 address as a plain integer."""
    value = 0
    for byte in address:
        value = value * 128 + byte
    return value


def _record_bases(area: Area) -> tuple[tuple[Address, int | None], ...]:
    """Every record base of an area: ``(base, display slot or None)``."""
    if area.slotless:
        return ((area.base, None),)
    return tuple(
        (
            messages.address_add(
                area.base,
                messages.address_scale(area.step, index),
            ),
            area.first + index,
        )
        for index in range(area.count)
    )


def _build_block_index() -> dict[tuple[str, Address], tuple[Area, int | None, int]]:
    """Every exact block address -> ``(area, slot, block index)``."""
    index: dict[tuple[str, Address], tuple[Area, int | None, int]] = {}
    for area in AREAS:
        layout = LAYOUTS[area.kind]
        for record_base, slot in _record_bases(area):
            for block_index, block in enumerate(layout.blocks):
                address = messages.address_add(record_base, block.offset)
                key = (area.kind, address)
                if key in index:
                    raise ValueError(
                        f"block address {address} for kind {area.kind!r} "
                        f"is claimed by both {index[key][0].label} slot "
                        f"{index[key][1]} block {index[key][2]} and "
                        f"{area.label} slot {slot} block {block_index}; "
                        "the layout tables collide and cannot be indexed"
                    )
                index[key] = (area, slot, block_index)
    return index


#: (kind, exact block address) -> (area, display slot or None, block
#: index), for every slot of every area. Built once at import.
BLOCK_INDEX: dict[tuple[str, Address], tuple[Area, int | None, int]] = (
    _build_block_index()
)


def locate_block(kind: str, address: Address) -> tuple[Area, int | None, int] | None:
    """The block at one exact DT1 address, or ``None``.

    The address is a whole block address -- a slot's record base plus
    a block offset -- never a bank base plus an offset: USER slot 2's
    Tone 3 lives at ``30 01 24 00``, and ``30 00 24 00`` is slot 1's
    Tone 3, because that really is its address.
    """
    if len(address) != 4:
        return None
    key: Address = (address[0], address[1], address[2], address[3])
    return BLOCK_INDEX.get((kind, key))


def slot_number(area: Area, record_base: Address) -> int | None:
    """The display number of one record base in its area.

    ``None`` for a slotless area. A base that is not on the area's
    step grid, or past its last slot, is refused rather than guessed
    at: returning a number for it would invent a slot the bank does
    not have.
    """
    if area.slotless:
        return None
    # Imported here, not at module scope: xv.records imports this
    # module, and slot_number only needs the subtraction when called.
    from xv.records import address_sub

    relative = address_sub(record_base, area.base)
    step = _flatten(area.step)
    if step == 0:
        raise ValueError(f"area {area.label!r} has a zero slot step")
    offset, remainder = divmod(_flatten(relative), step)
    if remainder:
        raise ValueError(
            f"{tuple(record_base)} is not a record base in "
            f"{area.label!r}: it is not on the step grid from "
            f"{area.base}"
        )
    slot = area.first + offset
    if not area.first <= slot < area.first + area.count:
        raise ValueError(
            f"{tuple(record_base)} is outside {area.label!r} "
            f"({area.first}-{area.first + area.count - 1})"
        )
    return slot


def area_for(base: Address, kind: str) -> Area | None:
    """The area whose exact record base ``base`` is, for ``kind``.

    An exact record base: the bank base itself (slot one), any later
    slot's base, or a temporary area's sole base. A block address, an
    off-grid address and another kind's base all return ``None`` --
    this is a base check, not a prefix match.
    """
    for area in AREAS:
        if area.kind != kind:
            continue
        if area.slotless:
            if tuple(base) == area.base:
                return area
            continue
        try:
            slot_number(area, base)
        except ValueError:
            continue
        return area
    return None
