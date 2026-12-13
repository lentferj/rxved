# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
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
#
# You should have received a copy of the GNU General Public License along
# with this program.  If not, see <https://www.gnu.org/licenses/>.

"""rxved's thin layer over the shared library screen.

Browsing, search, annotations, duplicate policy, dedupe, erase and close
are the shared screen's. This subclass adds only rxved's two entry points
-- a file picker that hands rows back through the public ``stage_import``
seam, and a capture action that asks the application to run the silent
device sweep in a worker -- plus a preview that asks it to run the
edit-buffer load in one too. Nothing here writes a stored slot or
restores user memory, and the write-gate key arms previews only: the
temporary patch area, which a power cycle discards. The program's one
stored write stays in the CLI, ``rxvcli db-restore``, which backs the
three user banks up first.

The capture source is a
:class:`~rxved.syxdblib.StagedCaptureSource`: by the time the shared
``action_capture`` runs (through :meth:`capture_staged`), the MIDI work
has already happened in the app's worker and this screen only walks the
frozen result.
"""

from __future__ import annotations

import contextlib
import os
from typing import Any

from rxved.picker import FilePickerScreen
from rxved.screens import ConfirmScreen
from vinsynlib.ui.library import LibraryScreen, SourceRow, markup_escape
from xv import importer
from xv import syxdb as libdb

__all__ = ["XvLibraryScreen"]


def _escape(text: str) -> str:
    """Stored or error text as markup that renders as itself."""
    return markup_escape(text)


def _rows(source: importer.ImportSource, path: str) -> list[SourceRow]:
    rows: list[SourceRow] = []
    for record in source.records:
        name = libdb.CODEC.name(record.body, record.kind).rstrip()
        rows.append(
            SourceRow(
                name,
                record.body,
                record.kind,
                slot=record.slot,
                source_kind=source.format,
                source_label=record.area_label,
                source_path=path,
            )
        )
    return rows


class XvLibraryScreen(LibraryScreen):
    """The shared browser with a file picker and an asynchronous capture."""

    def __init__(
        self,
        *args: Any,
        import_settings: Any = None,
        import_path: str | None = None,
        bank_id: str = "",
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._import_settings = import_settings
        self._import_path = import_path
        self._bank_id = bank_id
        self._picker_open = False
        self._import_request: object | None = None

    @property
    def bank_id(self) -> str:
        """The bank frozen when the library opened."""
        return self._bank_id

    # --- honest refusals ----------------------------------------------------

    def _unavailable(self, what: str) -> None:
        self.say(
            f"{what} is not offered here: this screen has no write path "
            f"and never writes to, previews on, or restores hardware. "
            f"`rxvcli db-restore` writes one record, after backing the "
            f"user banks up.",
            refused=True,
        )

    def action_send(self) -> None:
        self._unavailable("sending a record to the unit")

    def action_toggle_auto_preview(self) -> None:
        # A cursor move would have to send from the main thread, and this
        # library's rule is that only a worker touches MIDI.
        self.say(
            "auto-preview is not offered: a cursor move would send from "
            "the main thread. Arm the gate (w) and press l to preview.",
            refused=True,
        )

    # --- preview ------------------------------------------------------------

    def action_preview(self) -> None:
        """Ask the application to load the highlighted record, in a worker."""
        app: Any = self.app
        request = getattr(app, "request_library_preview", None)
        if request is None:
            self.say(
                "preview needs the rxved application, not a bare screen",
                refused=True,
            )
            return
        request(self)

    def preview_source(self) -> tuple[bytes, str] | None:
        """The highlighted row's bytes and kind, or ``None`` when empty."""
        record = self._cursor_record()
        if record is None:
            return None
        return bytes(record.record), str(record.kind)

    def preview_refusal(self) -> str | None:
        """The gate's refusal, or ``None`` when a preview may start."""
        return self._write_gate_refusal()

    def play_after_load(self) -> bool:
        """Whether the shared screen's auto-play toggle is on."""
        return bool(self._auto_play)

    def show_preview_result(self, result: Any) -> None:
        """Render a verdict the worker produced, on the main thread."""
        self._say_preview_result(result)

    # --- file import --------------------------------------------------------

    def action_import(self) -> None:
        """Push a picker; the shared screen allows a pending source."""
        busy = self.refuse_if_busy()
        if busy is not None:
            self.say(busy, refused=True)
            return
        if self._picker_open:
            self.say("a file picker is already open", refused=True)
            return
        self._picker_open = True
        token = object()
        self._import_request = token
        start = self._start_folder()
        self.say("choose a file to import…")
        self.app.push_screen(
            FilePickerScreen(start),
            lambda path: self._picked(path, token),
        )

    def _start_folder(self) -> str | None:
        path = self._import_path
        settings = self._import_settings
        if settings is None or path is None:
            return None
        try:
            value = settings.load_ui_str("import_dir", path)
        except Exception:
            return None
        return str(value) if value else None

    def _picked(self, path: str | None, token: object) -> None:
        if self._import_request is not token or not self.is_mounted:
            return
        self._import_request = None
        self._picker_open = False
        if path is None:
            self.stage_import()  # the shared spelling for "cancelled"
            return
        try:
            source = importer.read_import(path)
        except (OSError, ValueError) as exc:
            self.stage_import(error=_escape(str(exc)))
            return
        self._remember_folder(path)
        rows = _rows(source, path)
        if not rows:
            reason = f"{path}: no native XV records found"
            if source.issues:
                first = source.issues[0]
                reason += f" ({len(source.issues)} issue(s), first: "
                reason += f"{first.location}: {first.detail})"
            self.stage_import(error=_escape(reason))
            return
        if source.issues:
            self._ask_partial(source, rows)
            return
        self.stage_import(rows)

    def _ask_partial(
        self, source: importer.ImportSource, rows: list[SourceRow]
    ) -> None:
        text = (
            f"{len(rows)} usable record(s) and {len(source.issues)} "
            f"issue(s) in this file — import the valid subset?"
        )
        self.app.push_screen(
            ConfirmScreen(text),
            lambda yes: (self.stage_import(rows) if yes else self.stage_import()),
        )

    def _remember_folder(self, path: str) -> None:
        settings = self._import_settings
        target = self._import_path
        if settings is None or target is None:
            return
        # A read-only config directory costs the remembered folder and
        # nothing else; forgetting it beats refusing the import.
        with contextlib.suppress(OSError):
            settings.save_ui_state("import_dir", os.path.dirname(path), target)

    # --- capture ------------------------------------------------------------

    def action_capture(self) -> None:
        """Ask the application to read the frozen bank in a worker."""
        app: Any = self.app
        request = getattr(app, "request_library_capture", None)
        if request is None:
            self.say(
                "capture needs the rxved application, not a bare screen",
                refused=True,
            )
            return
        request(self)

    def capture_staged(self) -> None:
        """Re-enter the shared capture walk over the staged, read result."""
        super().action_capture()
