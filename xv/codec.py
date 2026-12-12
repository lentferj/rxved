# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
# The twelve-byte name field at the start of every record's Common
# block is transcribed from Roland's own XV-2020 Owner's Manual
# (Roland Corporation, 2003), OM p. 149. See docs/RESOLUTION_NOTES.md.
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

"""The XV-2020's half of the sysex library's record contract.

What the shared store cannot know: how wide each record is, where its
name sits, and which bytes a "same sound" comparison may ignore.
The name is the first twelve bytes of every record (each kind's
Common block comes first), decoded without trimming so leading
spaces survive; the store trims the trailing padding itself.

The sound mask clears the name bits and the FX bytes -- the MFX,
Chorus and Reverb blocks, which this instrument stores as separate
named blocks. That is the FX tier: ``full`` means sound and FX
agree, ``fx-only`` means the sound agrees and the FX settings
differ. There is no remap tier: no ROM-remap rewriting is known for
this unit, so identity stays literal -- equal records do not imply
equal sound on a unit with different boards fitted.
"""

from __future__ import annotations

from vinsynlib.syxdb import KindSpec, Mask, RecordCodec

from xv import records
from xv.layouts import KINDS, LAYOUTS

__all__ = ["XvCodec"]

#: Bytes, not bits: the name occupies the first twelve bytes.
_NAME_BYTES = 12


class XvCodec(RecordCodec):
    """Name and fingerprint patch, rhythm and performance records."""

    kinds: dict[str, KindSpec] = {  # noqa: RUF012
        kind: KindSpec(name=kind, record_bytes=LAYOUTS[kind].total) for kind in KINDS
    }

    def name(self, record: bytes, kind: str) -> str:
        """The record's own twelve-byte name, padding left exactly as read."""
        data = records.validate_record(record, kind)
        return "".join(
            chr(byte) if 32 <= byte <= 126 else "." for byte in data[:_NAME_BYTES]
        )

    def sound_mask(self, kind: str) -> Mask:
        """The name bits plus the FX bytes, and nothing else."""
        layout = LAYOUTS.get(kind)
        if layout is None:
            known = ", ".join(sorted(self.kinds))
            raise ValueError(f"unknown record kind {kind!r}; known kinds: {known}")
        mask = Mask((0, _NAME_BYTES * 8))
        if layout.fx is None:
            return mask
        start, end = layout.fx
        return Mask((0, _NAME_BYTES * 8), (start * 8, (end - start) * 8))

    def sound_mask_for(self, record: bytes, kind: str) -> Mask:
        """Validate the record before answering its mask.

        The shared store skips :meth:`name` when the caller supplies
        one, so validating only there would let a direct insert store
        bytes this build cannot read. Every digest path asks this.
        """
        records.validate_record(record, kind)
        return self.sound_mask(kind)

    def fx_bytes(self, record: bytes, kind: str) -> bytes:
        """The MFX, Chorus and Reverb bytes of one validated record."""
        data = records.validate_record(record, kind)
        layout = LAYOUTS[kind]
        if layout.fx is None:  # pragma: no cover -- every kind has FX blocks
            return b""
        start, end = layout.fx
        return data[start:end]
