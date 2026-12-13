# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
# The preview seam -- a gated load into a non-store buffer, a read-back
# verdict, and an optional audition -- follows tg500ed's
# tg500ed/screens/library_send.py (tg500ed contributors), GPL-2.0-or-later.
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

"""Pre-listening one library record: load it, verify it, maybe play it.

This is the XV-2020 half of the shared library's ``Previewer`` seam. A
preview loads a stored patch into the **temporary patch** area -- the edit
buffer -- reads every block back, and reports one of the four verdicts the
shared screen renders. Nothing stored is written; a power cycle discards
the buffer.

What it costs, said plainly: the load **replaces whatever unsaved edits
the buffer held**. That is why the write gate starts locked and why the
gate is the previewer's own check rather than the screen's wording -- a
preview with the gate locked sends nothing at all.

Auditioning is the caller's choice (``play``), never the previewer's: a
verified load reports ``played=False`` unless a phrase was actually sent,
and a failed audition is a verbatim detail on an otherwise verified load
rather than a failed preview.
"""

from __future__ import annotations

from typing import Protocol

from vinsynlib.ui.library import (
    PREVIEW_FAILED,
    PREVIEW_MISMATCH,
    PREVIEW_REFUSED,
    PREVIEW_VERIFIED,
    PreviewResult,
)

from xv import preview

__all__ = ["PreviewGate", "XvLibraryPreviewer"]


class PreviewGate:
    """The arm a preview checks; locked until ``w`` opens it.

    Screen-scoped on purpose. It starts locked, the app locks it again when
    the library closes, and an arm therefore cannot outlive the screen it
    was made on. What it guards is the temporary patch area, which is the
    edit buffer: bounded, but not free -- unsaved edits there are replaced.
    """

    def __init__(self) -> None:
        self._armed = False

    @property
    def armed(self) -> bool:
        return self._armed

    def toggle(self) -> bool:
        self._armed = not self._armed
        return self._armed

    def lock(self) -> None:
        self._armed = False

    def describe(self) -> str:
        if self._armed:
            return "write gate ARMED: previews load the edit buffer"
        return "write gate locked: press w to arm previews"

    def refuse(self, what: str) -> str:
        return f"write gate is locked; press w to arm {what}"


class _PreviewDevice(Protocol):
    """What a preview asks of a device: load the edit buffer, maybe play."""

    def load_temporary_patch(self, body: bytes, *, verify: bool = ...) -> list[str]: ...

    def audition(self, *, channel: int = ...) -> None: ...


class XvLibraryPreviewer:
    """The shared library's ``Previewer`` over the temporary patch area."""

    def __init__(self, device: _PreviewDevice | None, gate: PreviewGate) -> None:
        self._device = device
        self._gate = gate

    def preview(self, record: bytes, kind: str, *, play: bool = False) -> PreviewResult:
        """Load ``record`` into the edit buffer, verify, and audition if asked."""
        if not self._gate.armed:
            return PreviewResult(PREVIEW_REFUSED, self._gate.refuse("a preview"))
        if self._device is None:
            return PreviewResult(PREVIEW_REFUSED, "no MIDI port; nothing was loaded")
        try:
            plan = preview.plan(kind, record)
        except ValueError as exc:
            return PreviewResult(PREVIEW_REFUSED, str(exc))
        try:
            mismatched = self._device.load_temporary_patch(plan.body)
        except (TimeoutError, OSError, RuntimeError, ValueError) as exc:
            return PreviewResult(PREVIEW_FAILED, _reason(exc))
        if mismatched:
            return PreviewResult(
                PREVIEW_MISMATCH,
                "block(s) " + ", ".join(mismatched) + " did not read back as sent",
            )
        if not play:
            return PreviewResult(PREVIEW_VERIFIED, "")
        try:
            self._device.audition(channel=self._channel)
        except (TimeoutError, OSError, RuntimeError, ValueError) as exc:
            return PreviewResult(
                PREVIEW_VERIFIED,
                f"loaded and verified; audition failed: {_reason(exc)}",
                played=False,
            )
        return PreviewResult(PREVIEW_VERIFIED, "", played=True)

    @property
    def _channel(self) -> int:
        channel = getattr(self._device, "channel", 0)
        try:
            return int(channel) & 0x0F
        except (TypeError, ValueError):
            return 0


def _reason(exc: BaseException) -> str:
    """A failure reason that is never an empty line."""
    return str(exc) or exc.__class__.__name__
