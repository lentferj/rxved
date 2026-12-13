# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
# The user-bank addresses are those already in xv.messages
# (user_patch_address, user_rhythm_address, user_performance_address),
# transcribed from Roland's own "MIDI Implementation" chapter of the
# XV-2020 Owner's Manual (Roland Corporation, 2003), OM p. 146. See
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

"""One record back into a user slot: the plan, and what is refused.

Nothing here talks to MIDI. It answers two questions before a byte is sent:
which record base a target slot has, and whether this record may be written
there at all. The bridge sends the blocks, the CLI has already written a
full backup of the user banks by then, and the TUI has no path here at all.
Programming this as a pure function is what lets every refusal be tested
without a port, a device or a file.

What is refused, and why:

* **a preset or SRX bank** -- ROM has no writable address. The addresses
  that do exist near those banks belong to the temporary area, which is a
  different thing entirely;
* **a bank whose kind is not the record's kind** -- a patch body sent to a
  rhythm slot lands on block addresses that do exist and writes a sound
  nobody asked for;
* **a temporary area** -- the edit buffer is not a slot. "Restore" there
  would be overwritten by the next patch selection, so it is refused rather
  than offered as a store that cannot keep anything;
* **a performance** -- ``perf-restore`` already writes user performances
  from a backup file. One writer per area is what keeps the fence
  auditable, so this module does not add a second one;
* **a body of the wrong width, or with a byte whose bit 7 is set** -- SysEx
  data is seven-bit, and masking a high bit would write a different value
  than the one that was asked for.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from xv import banks, layouts, messages, records
from xv.layouts import Address

__all__ = [
    "DESTINATION_BANKS",
    "RestorePlan",
    "describe",
    "plan",
]

#: The banks a restore can target: the two whose records have no other
#: writer. ``P-USER`` is deliberately absent; see :func:`plan`.
DESTINATION_BANKS: tuple[str, ...] = ("USER", "R-USER")

#: Record base builders, by destination bank. Kept private: callers get the
#: base from a :class:`RestorePlan`, never from a bank id and a number.
_BASE_FOR_BANK: dict[str, Callable[[int], Address]] = {
    "USER": messages.user_patch_address,
    "R-USER": messages.user_rhythm_address,
}


@dataclass(frozen=True)
class RestorePlan:
    """Exactly what a restore will send, once every check has passed."""

    kind: str
    bank_id: str
    slot: int
    base: Address
    body: bytes

    def blocks(self) -> tuple[tuple[Address, bytes], ...]:
        """The ``(address, payload)`` pairs, in the layout's canonical order."""
        layout = layouts.LAYOUTS[self.kind]
        out: list[tuple[Address, bytes]] = []
        offset = 0
        for block in layout.blocks:
            payload = self.body[offset : offset + block.size]
            offset += block.size
            out.append((messages.address_add(self.base, block.offset), payload))
        return tuple(out)


def describe(bank_id: str, slot: int) -> str:
    """How a destination is named in a message: bank, then display number."""
    return f"{bank_id} slot {slot:03d}"


def plan(kind: str, bank_id: str, slot: int, body: bytes) -> RestorePlan:
    """Validate one restore and resolve its record base.

    ``slot`` is the destination's **display** number (1-based), as
    :class:`xv.banks.Slot` carries it -- never a wire program change. A
    target this build cannot write, or a body this build cannot read, is a
    :class:`ValueError` naming the reason; nothing is silently coerced.
    """
    if kind not in layouts.KINDS:
        known = ", ".join(sorted(layouts.KINDS))
        raise ValueError(f"unknown record kind {kind!r}; known kinds: {known}")
    if bank_id == "P-USER" or kind == "performance":
        raise ValueError(
            "restore does not write performances: use perf-restore, which "
            "writes a performance backup file into a user performance slot"
        )
    if bank_id not in DESTINATION_BANKS:
        raise ValueError(
            f"{bank_id!r} has no writable user slots; restore writes "
            + " or ".join(DESTINATION_BANKS)
            + " only"
        )
    if isinstance(slot, bool) or not isinstance(slot, int):
        raise ValueError(f"{slot!r} is not a slot number")
    if banks.bank(bank_id).kind != kind:
        raise ValueError(
            f"{bank_id} holds {banks.bank(bank_id).kind} records, not {kind}"
        )
    base = _BASE_FOR_BANK[bank_id](slot)
    data = records.validate_record(body, kind)
    return RestorePlan(kind=kind, bank_id=bank_id, slot=slot, base=base, body=data)
