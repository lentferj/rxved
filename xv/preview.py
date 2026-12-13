# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
# The temporary patch address is xv.messages.temporary_patch_address(),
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

"""Loading one stored record into the edit buffer, so it can be heard.

The XV-2020's non-store buffer is the **temporary patch** area: whatever
is written there is what PATCH mode plays, and a power cycle discards it.
That is the same place the editor writes when a parameter is moved, and
the same place the multi-mode screen already writes a handful of bytes
into, so a preview is a bounded write on the edit buffer -- not a stored
slot, not a user bank.

Only a patch has such a buffer. A rhythm set and a performance do not load
into the patch edit buffer, and this unit publishes no temporary area for
either, so :func:`plan` refuses them by name rather than writing something
that would be heard as a different kind of thing. A performance has its
own writer (``perf-restore``) and a rhythm set has none.

Nothing here talks to MIDI: it resolves the base address and validates the
body, so every refusal is testable without a port.
"""

from __future__ import annotations

from dataclasses import dataclass

from xv import layouts, messages, records
from xv.layouts import Address

__all__ = ["PREVIEW_KINDS", "PreviewPlan", "plan"]

#: The one kind with a temporary area this unit will load for a listen.
PREVIEW_KINDS: tuple[str, ...] = ("patch",)


@dataclass(frozen=True)
class PreviewPlan:
    """Exactly what a preview will write, once every check has passed."""

    kind: str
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


def plan(kind: str, body: bytes) -> PreviewPlan:
    """Validate one preview and resolve the edit-buffer base.

    A kind other than a patch is a :class:`ValueError` naming why; a body
    that is not the kind's exact width, or not seven-bit, is refused the
    same way the stored write path refuses it.
    """
    if kind not in PREVIEW_KINDS:
        raise ValueError(
            f"this unit has no temporary {kind} area to load for a listen; "
            f"previewing is offered for {' and '.join(PREVIEW_KINDS)} only"
        )
    data = records.validate_record(body, kind)
    return PreviewPlan(kind=kind, base=messages.temporary_patch_address(), body=data)
