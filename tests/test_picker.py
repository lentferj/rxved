# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
#
# rxved is free software: you can redistribute it and/or modify it under the
# terms of the GNU General Public License as published by the Free Software
# Foundation, either version 3 of the License, or (at your option) any later
# version.
#
# rxved is distributed in the hope that it will be useful, but WITHOUT ANY
# WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU General Public License for more
# details.
#
# You should have received a copy of the GNU General Public License along
# with this program.  If not, see <https://www.gnu.org/licenses/>.

"""The keyboard file chooser: returns paths and never swallows a filter."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest
from textual.app import App
from textual.widgets import DataTable, Static

from rxved.picker import PRIORITY_SUFFIXES, FilePickerScreen


class Host(App[None]):
    """Pushes the picker once and remembers what it returned."""

    def __init__(self, start: str | Path) -> None:
        super().__init__()
        self.start = start
        self.result: str | None = "not answered"

    def on_mount(self) -> None:
        self.push_screen(FilePickerScreen(self.start), self._done)

    def _done(self, value: str | None) -> None:
        self.result = value
        self.exit()


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "sounds"
    (root / "nested").mkdir(parents=True)
    (root / "alpha.syx").write_bytes(b"\xf0invented\xf7")
    (root / "beta.sqs").write_bytes(b"LISTinvented")
    (root / "gamma.mid").write_bytes(b"MThdinvented")
    (root / "zeta.MID").write_bytes(b"MThdinvented")
    (root / "notes.txt").write_text("not sysex, still choosable")
    (root / "nested" / "deep.mid").write_bytes(b"MThdinvented")
    return root


class TestThePicker:
    async def test_a_file_is_chosen_and_returned_absolute(self, tree: Path) -> None:
        app = Host(str(tree))
        async with app.run_test() as pilot:
            await pilot.pause()
            # Row 0 is the parent; then the directory, then the .syx file.
            await pilot.press("down", "down", "enter")
        assert app.result == os.path.abspath(tree / "alpha.syx")

    async def test_a_directory_is_descended_into(self, tree: Path) -> None:
        app = Host(str(tree))
        async with app.run_test() as pilot:
            await pilot.pause()
            # Down past the parent row to "nested/", then enter.
            await pilot.press("down", "enter")
            await pilot.pause()
            # ...and inside it, past the parent row to the file.
            await pilot.press("down", "enter")
        assert app.result == os.path.abspath(tree / "nested" / "deep.mid")

    async def test_priority_suffixes_first_and_everything_visible(
        self, tree: Path
    ) -> None:
        assert PRIORITY_SUFFIXES == (".syx", ".mid", ".sqs", ".xvl")
        app = Host(str(tree))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, FilePickerScreen)
            table = screen.query_one("#picker-rows", DataTable)
            labels = [
                str(table.get_row_at(index)[0]) for index in range(table.row_count)
            ]
            # Directories first, then .syx, .mid (either case), .sqs,
            # then everything else -- notes.txt is listed, not hidden.
            assert labels == [
                "../",
                "nested/",
                "alpha.syx",
                "gamma.mid",
                "zeta.MID",
                "beta.sqs",
                "notes.txt",
            ]
            await pilot.press("escape")
        assert app.result is None

    async def test_typing_filters_and_q_is_text_not_cancel(self, tree: Path) -> None:
        app = Host(str(tree))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("b", "e", "t", "a")
            screen = app.screen
            assert isinstance(screen, FilePickerScreen)
            assert screen._filter == "beta"
            # `q` extends the filter rather than cancelling.
            await pilot.press("q")
            assert app.is_running
            assert screen._filter == "betaq"
            await pilot.press("backspace")
            table = screen.query_one("#picker-rows", DataTable)
            # The parent row is always there; then the one matching file.
            assert table.row_count == 2
            await pilot.press("down", "enter")
        assert app.result == os.path.abspath(tree / "beta.sqs")

    async def test_markup_in_names_and_filters_is_shown_literally(
        self, tree: Path
    ) -> None:
        awkward = tree / "dump [bold]A.syx"
        awkward.write_bytes(b"\xf0invented\xf7")
        app = Host(str(tree))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, FilePickerScreen)
            table = screen.query_one("#picker-rows", DataTable)
            labels = [str(table.get_row_at(i)[0]) for i in range(table.row_count)]
            # DataTable stores the escaped markup source; Rich renders the
            # brackets literally instead of interpreting them.
            assert r"dump \[bold]A.syx" in labels
            screen._filter = "[bold]"
            screen._refill()
            assert app.is_running
            assert screen._filter == "[bold]"
            await pilot.press("escape")
        assert app.result is None

    async def test_q_with_no_filter_cancels(self, tree: Path) -> None:
        app = Host(str(tree))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("q")
        assert app.result is None

    async def test_escape_cancels_even_with_a_filter(self, tree: Path) -> None:
        app = Host(str(tree))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("a", "l")
            await pilot.press("escape")
        assert app.result is None

    async def test_backspace_erases_a_filter_then_goes_up(self, tree: Path) -> None:
        app = Host(str(tree))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("a", "l")
            await pilot.press("backspace", "backspace")
            screen = app.screen
            assert isinstance(screen, FilePickerScreen)
            assert screen._filter == ""
            # A third backspace leaves the starting directory.
            await pilot.press("backspace")
            assert screen._cwd == os.path.dirname(str(tree))
            await pilot.press("escape")
        assert app.result is None

    async def test_home_returns_to_the_start(self, tree: Path) -> None:
        app = Host(str(tree))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("down", "enter")
            screen = app.screen
            assert isinstance(screen, FilePickerScreen)
            assert screen._cwd == str(tree / "nested")
            await pilot.press("home")
            assert screen._cwd == str(tree)
            await pilot.press("escape")
        assert app.result is None

    async def test_an_unreadable_directory_stays_visible(self, tree: Path) -> None:
        app = Host(str(tree))
        async with app.run_test() as pilot:
            await pilot.pause()
            # Descend, then remove the directory behind the picker's back:
            # the next refill cannot read it, and must say so.
            await pilot.press("down", "enter")
            await pilot.pause()
            shutil.rmtree(tree / "nested")
            await pilot.press("x")
            screen = app.screen
            assert isinstance(screen, FilePickerScreen)
            status = screen.query_one("#picker-status", Static)
            assert "cannot read" in str(status.render())
            await pilot.press("escape")
        assert app.result is None

    async def test_a_missing_start_falls_back_to_the_working_directory(
        self, tmp_path: Path
    ) -> None:
        missing = tmp_path / "absent"
        # A Path (not just a str) is accepted for the start directory.
        app = Host(missing)
        async with app.run_test() as pilot:
            await pilot.pause()
            # It fell back to the working directory rather than crashing.
            screen = app.screen
            assert isinstance(screen, FilePickerScreen)
            assert screen._cwd == os.getcwd()
            await pilot.press("escape")
        assert app.result is None
