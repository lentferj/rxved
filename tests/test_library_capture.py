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

"""The capture modal: progress, cancel, and no keys leaking underneath."""

from __future__ import annotations

from typing import Any, ClassVar

from textual.app import App
from textual.widgets import Static

from rxved.library_capture import CaptureProgressScreen


class Host(App[None]):
    """An app whose own bindings must not fire under the modal."""

    BINDINGS: ClassVar[list[Any]] = [
        ("q", "quit", "Quit"),
        ("x", "quit", "Quit"),
        ("s", "quit", "Quit"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.quit_called = False

    def on_mount(self) -> None:
        self.push_screen(CaptureProgressScreen("USER", 16))

    async def action_quit(self) -> None:
        self.quit_called = True
        self.exit()


class TestTheCaptureModal:
    async def test_progress_counts_are_visible(self) -> None:
        app = Host()
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, CaptureProgressScreen)
            text = str(screen.query_one("#capture-counts", Static).render())
            assert "0/16" in text
            assert "0 failed" in text
            assert "0 unattempted" in text
            screen.update_progress(3, failures=1, unattempted=13)
            await pilot.pause()
            text = str(screen.query_one("#capture-counts", Static).render())
            assert "3/16" in text
            assert "1 failed" in text
            assert "13 unattempted" in text
            await pilot.press("escape")
        assert screen.cancel.is_set()
        assert not app.quit_called

    async def test_q_cancels_instead_of_quitting(self) -> None:
        app = Host()
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, CaptureProgressScreen)
            await pilot.press("q")
        assert screen.cancel.is_set()
        assert not app.quit_called

    async def test_other_keys_do_not_reach_the_app(self) -> None:
        app = Host()
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, CaptureProgressScreen)
            await pilot.press("x", "s", "enter", "down")
        assert not screen.cancel.is_set()
        assert not app.quit_called

    async def test_cancelling_is_shown_and_the_modal_stays(self) -> None:
        app = Host()
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, CaptureProgressScreen)
            await pilot.press("q")
            assert app.screen is screen
            text = str(screen.query_one("#capture-counts", Static).render())
            assert screen.cancel.is_set()
            assert "cancelling" in text

    async def test_action_request_cancel_keeps_the_modal_mounted(
        self,
    ) -> None:
        app = Host()
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, CaptureProgressScreen)
            screen.action_request_cancel()
            await pilot.pause()
            assert app.screen is screen
            assert screen.cancel.is_set()
            text = str(screen.query_one("#capture-counts", Static).render())
            assert "cancelling" in text

    def test_no_method_shadows_textual_render(self) -> None:
        # Textual's Widget owns `_render`; a widget method of that name
        # would shadow it and corrupt painting instead of showing counts.
        assert "_render" not in CaptureProgressScreen.__dict__
