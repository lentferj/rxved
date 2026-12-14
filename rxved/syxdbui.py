# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
# Import-run reporting follows emorphed's emorphed/syxdbui.py
# (emorphed contributors), GPL-2.0-or-later.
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
are the shared screen's. This subclass adds only rxved's entry points
-- a file picker that hands rows back through the public ``stage_import``
seam, a capture action that asks the application to run the silent
device sweep in a worker, and a preview that asks it to run the
edit-buffer load in one too. The send and load-file keys likewise hand
the visible rows (or a picked file) to the application, which runs the
mapping, the arm-then-fire fence, the backup and the write in a worker;
this screen itself still sends nothing. The write-gate key arms
previews of the temporary patch area, which a power cycle discards --
and, now, the load that the fence separately governs slot by slot.

The capture source is a
:class:`~rxved.syxdblib.StagedCaptureSource`: by the time the shared
``action_capture`` runs (through :meth:`capture_staged`), the MIDI work
has already happened in the app's worker and this screen only walks the
frozen result.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, ClassVar

from textual.app import ComposeResult
from textual.binding import Binding, BindingType

from rxved.picker import FilePickerScreen
from rxved.screens import ConfirmScreen, ReportScreen
from vinsynlib.syxdb import ImportRun
from vinsynlib.ui.hints import KeyHints
from vinsynlib.ui.library import LibraryScreen, SourceRow, markup_escape
from xv import importer
from xv import syxdb as libdb
from xv.importplan import SourceItem

if TYPE_CHECKING:
    from xv import jvconvert

__all__ = ["LIBRARY_KEY_HINTS", "XvLibraryScreen", "jv_rows"]

#: The keys this screen answers, for its legend. The shared screen binds them
#: but never shows them, and the application has no Footer. ``a``
#: (auto-preview) is bound by the shared screen and refuses on this one, and
#: advertising a key that only refuses is worse than saying nothing.
#: ``i`` (send) hands the rows on screen to the application's load flow and
#: ``o`` loads a file the same way, so both are advertised with their
#: destination. ``tests/test_library_legend.py`` checks every entry against
#: the bindings.
LIBRARY_KEY_HINTS: tuple[str, ...] = (
    "↑↓ move",
    "I import file",
    "o load file into user banks",
    "i send to user banks",
    "c capture bank",
    "l preview",
    "w arm preview",
    "p auto-play",
    "f favourite",
    "* rating",
    "t tags",
    "n note",
    "/ search",
    "V rating filter",
    "v view",
    "s sort",
    "D dedupe",
    "E erase",
    "esc/q close",
)


class _LibraryLegend(KeyHints):
    """The library's legend: all of it, with no pointer to a help screen.

    The library has no help screen of its own to point at, so the cap is the
    line count of the whole list at a narrow width rather than two lines and
    a ``? for all keys`` that leads nowhere. Advertising ``i`` and spelling
    out ``o`` to their user-bank destination took the narrow-width count
    from four lines to five; the cap follows the list rather than dropping
    a key to keep the old number.
    """

    MAX_LINES = 5
    MORE = "…"


def _escape(text: str) -> str:
    """Stored or error text as markup that renders as itself."""
    return markup_escape(text)


def _skip_sentence(decision: Any) -> str:
    """Describe the incoming row and the duplicate decision safely."""
    reason = _escape(str(decision.reason or "skipped"))
    row = decision.row
    if row is None:
        existing = getattr(getattr(decision.match, "row", None), "name", "")
        return reason + (
            f" (duplicate of {_escape(str(existing))})" if existing else ""
        )
    kind = _escape(str(row.kind or ""))
    where = kind if row.slot is None else f"{kind} {row.slot}"
    name = str(row.name or "")
    return f"{where} {_escape(repr(name))}: {reason}" if name else f"{where}: {reason}"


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


def jv_rows(
    converted: Iterable[jvconvert.ConvertedPatch], path: str
) -> list[SourceRow]:
    """Rows for patches converted through the unit, provenance kept.

    The name is read back from the converted body the way a file import
    reads it from its own; the slot and area label are the JV patch's
    own, which is where the sound came from.
    """
    rows: list[SourceRow] = []
    for record in converted:
        patch = record.patch
        name = libdb.CODEC.name(record.body, "patch").rstrip()
        rows.append(
            SourceRow(
                name,
                record.body,
                "patch",
                slot=patch.slot,
                source_kind="jv",
                source_label=patch.area_label,
                source_path=path,
            )
        )
    return rows


def _nothing_imported(source: importer.ImportSource, path: str) -> str:
    """Why a file gave no records, said once and plainly.

    Not "could not read import source": the file was read, and what is in it
    is not XV-2020 data. The first issue carries the reason (one per foreign
    model, never one per frame), and a converted ``.xvl`` beside the file is
    named as a suggestion.
    """
    name = os.path.basename(path)
    if source.issues:
        message = f"{name}: nothing imported. {source.issues[0].detail}"
        if len(source.issues) > 1:
            message += f" (and {len(source.issues) - 1} more issue(s))"
    else:
        message = f"{name}: nothing imported; no XV-2020 records in it."
    hint = importer.sibling_hint(path)
    return f"{message} Note: {hint}." if hint else message


class XvLibraryScreen(LibraryScreen):
    """The shared browser with a file picker and an asynchronous capture."""

    # `o` is free on this screen: the shared bindings run f, t, n, /, V, v,
    # s, w, I, c, D, i, l, a, p, E, esc and q, and none of them is `o`.
    # Textual merges this onto the shared screen's bindings by key.
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("o", "load_file", "Load file"),
    ]

    # The shared dialog fills the screen; leave the legend the lines it needs.
    DEFAULT_CSS = """
    XvLibraryScreen > Vertical#library-dialog { height: 1fr; }
    XvLibraryScreen _LibraryLegend { height: auto; }
    """

    def compose(self) -> ComposeResult:
        yield from super().compose()
        yield _LibraryLegend(LIBRARY_KEY_HINTS)

    def report_import_run(
        self,
        run: ImportRun,
        *,
        verb: str,
        inserted: int,
        stopped: bool,
        tail: str,
    ) -> None:
        """Show each finished import or capture, as in emorphed."""
        if self.app.screen is not self:
            return
        lines = [f"{verb} {inserted} row(s), skipped {len(run.skipped)}{_escape(tail)}"]
        if run.asked:
            lines.append(f"asked about {len(run.asked)} duplicate(s)")
        if run.skipped:
            lines.extend(("", "skipped:"))
            for skip in run.skipped:
                lines.append(f"  {_skip_sentence(skip)}")
        if stopped:
            lines.extend(("", "the run was stopped before its last row"))
        title = "Capture report" if verb == "captured" else "Import report"
        self.app.push_screen(ReportScreen(title, "\n".join(lines)))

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
        self._load_request: object | None = None

    @property
    def bank_id(self) -> str:
        """The bank frozen when the library opened."""
        return self._bank_id

    # --- honest refusals ----------------------------------------------------

    def _unavailable(self, what: str) -> None:
        self.say(
            f"{what} needs the rxved application, not a bare screen: "
            f"the application owns the write gate, the three-bank backup "
            f"and the block-by-block read-back. "
            f"`rxvcli db-load` does the same from the command line.",
            refused=True,
        )

    def action_send(self) -> None:
        """Hand the rows on screen to the application's load flow (``i``)."""
        app: Any = self.app
        request = getattr(app, "request_library_load", None)
        if request is None:
            self._unavailable("sending a record to the unit")
            return
        request(self)

    def load_items(self) -> tuple[SourceItem, ...]:
        """The currently visible rows as load items, built on this thread.

        The library store is main-thread-only, so the conversion from a
        visible store row to an :class:`~xv.importplan.SourceItem` happens
        here, where the screen reads its rows -- never in the app's worker.
        """
        items: list[SourceItem] = []
        for row in self.current_rows():
            label = str(getattr(row, "source_label", "") or "")
            if not label:
                label = str(getattr(row, "source_kind", "") or "")
            slot = getattr(row, "source_slot", None)
            items.append(
                SourceItem(
                    kind=str(row.kind),
                    body=bytes(row.record),
                    name=str(row.name).rstrip(),
                    source_label=label,
                    source_slot=None if slot is None else int(slot),
                )
            )
        return tuple(items)

    def load_bank_guess(self) -> str:
        """The destination bank the visible rows imply, or ``""``.

        ``"R-USER"`` when every visible row is a rhythm set and ``"USER"``
        when every one is a patch; anything else -- no rows, a mixture, or
        a kind with no writable user bank -- guesses nothing.
        """
        kinds = {str(row.kind) for row in self.current_rows()}
        if kinds == {"rhythm"}:
            return "R-USER"
        if kinds == {"patch"}:
            return "USER"
        return ""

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

    # --- file load ----------------------------------------------------------

    def action_load_file(self) -> None:
        """Push a picker for a file to load into the user banks (``o``).

        The picked path goes straight to the application's load flow; the
        file is not imported into the library first. The picker dance is
        ``action_import``'s, with its own token so a stale callback from
        one picker can never route a path into the other flow.
        """
        busy = self.refuse_if_busy()
        if busy is not None:
            self.say(busy, refused=True)
            return
        if self._picker_open:
            self.say("a file picker is already open", refused=True)
            return
        app: Any = self.app
        if getattr(app, "request_library_load_file", None) is None:
            self.say(
                "load file needs the rxved application, not a bare screen",
                refused=True,
            )
            return
        self._picker_open = True
        token = object()
        self._load_request = token
        start = self._start_folder()
        self.say("choose a file to load…")
        self.app.push_screen(
            FilePickerScreen(start),
            lambda path: self._picked_load(path, token),
        )

    def _picked_load(self, path: str | None, token: object) -> None:
        if self._load_request is not token or not self.is_mounted:
            return
        self._load_request = None
        self._picker_open = False
        if path is None:
            self.say("load file cancelled; nothing sent")
            return
        self._remember_folder(path)
        app: Any = self.app
        request = getattr(app, "request_library_load_file", None)
        if request is None:
            self.say(
                "load file needs the rxved application, not a bare screen",
                refused=True,
            )
            return
        request(self, path)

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
        if not rows and source.jv_patches:
            app: Any = self.app
            request = getattr(app, "request_library_jv_convert", None)
            if request is not None:
                request(self, source, path)
                return
        if not rows:
            self.stage_import()
            self.say(_escape(_nothing_imported(source, path)), refused=True)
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
