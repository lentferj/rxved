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

"""A keyboard file chooser for the library's import.

Ported from emorphed's reviewed picker, with the priority suffixes adapted
to the containers rxved imports (``.syx``, ``.mid``, ``.sqs``, ``.xvl``). The
family's pickers are table-and-pane screens driven by arrows and ``enter``;
this is the same shape without a mouse. The navigation keys are few on
purpose:

* ``↑``/``↓`` move; ``enter`` descends into a directory or chooses a file;
* ``backspace`` goes up a directory, or erases one filter character;
* ``home`` returns to the directory the picker opened in;
* typing filters the visible names, including the letters ``q`` and ``esc``
  spelled into a filter -- a filter is text, and losing it because a letter
  happens to be a key would make the filter untrustworthy.

``esc`` always cancels; ``q`` cancels only when there is no filter to type
into. The caller owns the starting directory and persists it; this screen
touches no settings and opens no database. A directory that cannot be read
leaves the error in the status line rather than an empty, unexplained
table.
"""

from __future__ import annotations

import os
from typing import Any, ClassVar

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.events import Key
from textual.screen import ModalScreen
from textual.widgets import DataTable, Label, Static
from vinsynlib.ui.library import markup_escape

__all__ = ["FilePickerScreen"]

#: Suffixes worth showing first, in the order the library understands them.
PRIORITY_SUFFIXES = (".syx", ".mid", ".sqs", ".xvl")

#: The row that goes one directory up, written as a name no real entry has.
PARENT_ROW = ".."


def _priority(name: str) -> int:
    lower = name.lower()
    for rank, suffix in enumerate(PRIORITY_SUFFIXES):
        if lower.endswith(suffix):
            return rank
    return len(PRIORITY_SUFFIXES)


class FilePickerScreen(ModalScreen[str | None]):
    """Choose one file, or return ``None``.

    Returns an absolute path. Every entry is shown, not only the priority
    suffixes: a user may have named a raw dump something else, and hiding it
    would make the picker silently narrower than the importer.
    """

    DEFAULT_CSS = """
    FilePickerScreen { align: center middle; }
    FilePickerScreen > Vertical {
        width: 90%; height: 90%; border: thick $accent;
        background: $surface; padding: 1 2;
    }
    FilePickerScreen DataTable { height: 1fr; width: 1fr; }
    FilePickerScreen .hint { color: $text-muted; }
    """

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "cancel", "Cancel"),
    ]

    def __init__(
        self, start: str | os.PathLike[str] | None = None, **kwargs: Any
    ) -> None:
        super().__init__(**kwargs)
        base = os.fspath(start) if start else os.getcwd()
        if not os.path.isdir(base):
            base = os.getcwd()
        self._start = os.path.abspath(base)
        self._cwd = self._start
        self._filter = ""
        self._status = ""
        self._entries: list[tuple[str, bool]] = []

    # --- composition --------------------------------------------------------

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("", id="picker-title")
            yield DataTable(id="picker-rows", cursor_type="row", zebra_stripes=True)
            yield Static("", id="picker-status", classes="hint")

    def on_mount(self) -> None:
        table = self.query_one("#picker-rows", DataTable)
        table.add_column("", key="name")
        table.focus()
        self._refill()

    # --- listing ------------------------------------------------------------

    def _read_entries(self) -> list[tuple[str, bool]]:
        """``(name, is_directory)`` for the current directory."""
        try:
            with os.scandir(self._cwd) as scan:
                entries = [(entry.name, entry.is_dir()) for entry in scan]
        except OSError as exc:
            self._status = f"cannot read {self._cwd}: {exc}"
            return []
        self._status = ""
        return entries

    def _visible(self) -> list[tuple[str, bool]]:
        needle = self._filter.lower()
        entries = [
            (name, is_dir)
            for name, is_dir in self._entries
            if not needle or needle in name.lower()
        ]
        directories = sorted(
            (entry for entry in entries if entry[1]),
            key=lambda entry: entry[0].lower(),
        )
        files = sorted(
            (entry for entry in entries if not entry[1]),
            key=lambda entry: (_priority(entry[0]), entry[0].lower()),
        )
        rows: list[tuple[str, bool]] = []
        if os.path.dirname(self._cwd) != self._cwd:
            rows.append((PARENT_ROW, True))
        rows.extend(directories)
        rows.extend(files)
        return rows

    def _refill(self) -> None:
        self._entries = self._read_entries()
        self._entries.sort(key=lambda entry: entry[0].lower())
        rows = self._visible()
        table = self.query_one("#picker-rows", DataTable)
        table.clear(columns=False)
        for name, is_dir in rows:
            label = f"{name}/" if is_dir else name
            table.add_row(markup_escape(label), key=f"{int(is_dir)}:{name}")
        if rows:
            table.move_cursor(row=0)
        title = markup_escape(self._cwd)
        if self._filter:
            title += f"  [dim]filter: {markup_escape(self._filter)}[/dim]"
        self.query_one("#picker-title", Label).update(title)
        self.query_one("#picker-status", Static).update(
            markup_escape(
                self._status or "enter choose · ⌫ up · home start · esc cancel"
            )
        )

    # --- keys ---------------------------------------------------------------

    def on_key(self, event: Key) -> None:
        key = event.key
        if key == "escape":
            event.stop()
            self.dismiss(None)
            return
        if key == "q" and not self._filter:
            event.stop()
            self.dismiss(None)
            return
        if key == "backspace":
            event.stop()
            if self._filter:
                self._filter = self._filter[:-1]
                self._refill()
            else:
                self._go_up()
            return
        if key == "home":
            event.stop()
            self._cwd = self._start
            self._filter = ""
            self._refill()
            return
        if len(key) == 1 and key.isprintable():
            # A filter is text; `q` and every other letter belong to it
            # while there is a filter to extend.
            event.stop()
            self._filter += key
            self._refill()

    def _go_up(self) -> None:
        parent = os.path.dirname(self._cwd)
        if parent != self._cwd:
            self._cwd = parent
            self._filter = ""
            self._refill()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id != "picker-rows":
            return
        chosen = self._chosen()
        if chosen is None:
            return
        name, is_dir = chosen
        if name == PARENT_ROW:
            self._go_up()
            return
        path = os.path.join(self._cwd, name)
        if is_dir:
            self._cwd = path
            self._filter = ""
            self._refill()
            return
        self.dismiss(os.path.abspath(path))

    def _chosen(self) -> tuple[str, bool] | None:
        table = self.query_one("#picker-rows", DataTable)
        if not table.row_count:
            return None
        key = str(table.coordinate_to_cell_key(table.cursor_coordinate)[0].value)
        _flag, _, name = key.partition(":")
        rows = self._visible()
        for entry in rows:
            if entry[0] == name:
                return entry
        return None

    def action_cancel(self) -> None:
        self.dismiss(None)
