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

"""The load mapping screen and the arm-then-fire fence: keys and results.

Every record is invented bytes from ``rxved_fixtures`` under an invented
name, per CLAUDE.md, and nothing opens a port: the screens are pure UI.
"""

from __future__ import annotations

from typing import Any

import pytest
from textual.app import App
from textual.widgets import DataTable, Static

import rxved_fixtures as fx
from xv.importplan import Snapshot, SourceItem, plan_map
from rxved.loadui import LoadFenceScreen, LoadMapScreen, MappingChoice


def _item(kind: str = "patch", name: str = "Quartz Pot", seed: int = 1) -> SourceItem:
    return SourceItem(
        kind=kind, body=fx.record_for(kind, name=name, seed=seed), name=name
    )


class _App(App[None]):
    """Pushes a screen once and remembers what it returned."""

    def __init__(self, screen: Any) -> None:
        super().__init__()
        self._screen = screen
        self.result: Any = "not answered"

    def on_mount(self) -> None:
        self.push_screen(self._screen, self._done)

    def _done(self, value: Any) -> None:
        self.result = value
        self.exit()


def _rows(screen: LoadMapScreen) -> list[list[str]]:
    table = screen.query_one("#map-table", DataTable)
    return [
        [str(cell) for cell in table.get_row_at(index)]
        for index in range(table.row_count)
    ]


def _status(screen: LoadMapScreen) -> str:
    status = screen.query_one("#map-status", Static)
    return str(status.render())


class TestLoadMapScreenConstruction:
    def test_an_unknown_bank_is_refused(self) -> None:
        with pytest.raises(ValueError) as excinfo:
            LoadMapScreen([_item()], "PST-A", Snapshot())
        message = str(excinfo.value)
        assert "USER" in message
        assert "R-USER" in message

    def test_an_initial_pair_outside_the_selection_is_refused(self) -> None:
        with pytest.raises(ValueError):
            LoadMapScreen([_item()], "USER", Snapshot(), initial=[(5, 1)])


class TestLoadMapScreenRows:
    async def test_one_row_per_item_targets_unassigned_and_names_shown(self) -> None:
        items = [_item(name="Quartz Pot"), _item(name="Moss Lantern", seed=2)]
        snapshot = Snapshot(names={1: "Alpha Slot", 2: "Beta Slot"})
        app = _App(LoadMapScreen(items, "USER", snapshot))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            rows = _rows(screen)
            assert rows == [
                ["1", "Quartz Pot", "—", "free", "Alpha Slot"],
                ["2", "Moss Lantern", "—", "free", "Beta Slot"],
            ]

    async def test_an_unsnapshotted_slot_shows_unknown(self) -> None:
        items = [_item()]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            rows = _rows(screen)
            assert rows[0][4] == "unknown"


class TestLoadMapScreenAssignment:
    async def test_space_on_row_1_then_row_2_assigns_slots_1_and_2(self) -> None:
        items = [_item(), _item(name="Moss Lantern", seed=2)]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("space")
            await pilot.press("down")
            await pilot.press("space")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            rows = _rows(screen)
            assert rows[0][2] == "1"
            assert rows[1][2] == "2"
            assert rows[0][3] == "write"
            assert rows[1][3] == "write"
            assert screen.mapping() == ((0, 1), (1, 2))
            assert len(screen.plan().writing) == 2

    async def test_a_digit_then_enter_retargets_the_cursor_row(self) -> None:
        items = [_item()]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("space")
            await pilot.press("5")
            await pilot.press("enter")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            assert _rows(screen)[0][2] == "5"
            assert screen.mapping() == ((0, 5),)

    async def test_an_out_of_range_number_keeps_the_old_target(self) -> None:
        items = [_item()]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("space")
            await pilot.press("9")
            await pilot.press("9")
            await pilot.press("9")
            await pilot.press("enter")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            rows = _rows(screen)
            assert rows[0][2] == "1"
            assert "1-128" in _status(screen)

    async def test_a_refused_number_does_not_poison_the_next_one(self) -> None:
        items = [_item()]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("space")
            await pilot.press("9", "9", "9", "enter")
            await pilot.pause()
            await pilot.press("5", "enter")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            assert _rows(screen)[0][2] == "5"
            assert screen.mapping() == ((0, 5),)

    async def test_a_non_number_keeps_the_old_target_and_says_why(self) -> None:
        items = [_item()]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("space")
            await pilot.press("x")
            await pilot.press("enter")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            assert _rows(screen)[0][2] == "1"
            assert "not a number" in _status(screen)
            assert screen.mapping() == ((0, 1),)

    async def test_space_reassigns_to_the_lowest_slot_no_other_row_holds(
        self,
    ) -> None:
        items = [_item()]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("5", "enter")
            await pilot.pause()
            await pilot.press("space")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            assert _rows(screen)[0][2] == "1"

    async def test_u_clears_the_cursor_row(self) -> None:
        items = [_item(), _item(name="Moss Lantern", seed=2)]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("space")
            await pilot.press("u")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            rows = _rows(screen)
            assert rows[0][2] == "—"
            assert screen.mapping() == ()

    async def test_a_assigns_every_unassigned_row_in_source_order(self) -> None:
        items = [
            _item(),
            _item(name="Moss Lantern", seed=2),
            _item(name="Tin Orchard", seed=3),
        ]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("A")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            assert screen.mapping() == ((0, 1), (1, 2), (2, 3))

    async def test_ctrl_s_after_a_dismisses_with_the_mapping_choice(self) -> None:
        items = [
            _item(),
            _item(name="Moss Lantern", seed=2),
            _item(name="Tin Orchard", seed=3),
        ]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("A")
            await pilot.pause()
            await pilot.press("ctrl+s")
            await pilot.pause()
        assert app.result == MappingChoice(
            bank_id="USER", pairs=((0, 1), (1, 2), (2, 3))
        )

    async def test_moving_the_cursor_changes_nothing(self) -> None:
        items = [_item(), _item(name="Moss Lantern", seed=2)]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("down")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            assert screen.mapping() == ()

    async def test_two_rows_the_same_slot_is_refused_by_ctrl_s(self) -> None:
        items = [_item(), _item(name="Moss Lantern", seed=2)]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("space")
            await pilot.press("down")
            await pilot.press("1")
            await pilot.press("enter")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            assert _rows(screen)[1][2] == "1"
            await pilot.press("ctrl+s")
            await pilot.pause()
            # Still open, and told the slot is used twice.
            assert app.result == "not answered"
            assert "used twice" in _status(screen)

    async def test_ctrl_s_with_nothing_assigned_refuses(self) -> None:
        items = [_item()]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("ctrl+s")
            await pilot.pause()
            assert app.result == "not answered"
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            assert "unassigned" in _status(screen)

    async def test_ctrl_s_after_u_refuses(self) -> None:
        items = [_item(), _item(name="Moss Lantern", seed=2)]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("space")
            await pilot.press("u")
            await pilot.pause()
            await pilot.press("ctrl+s")
            await pilot.pause()
            assert app.result == "not answered"
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            assert "unassigned" in _status(screen)

    async def test_escape_dismisses_none(self) -> None:
        items = [_item()]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
        assert app.result is None


class TestLoadMapScreenPlannerStates:
    async def test_an_identical_body_shows_identical_and_not_in_writing(self) -> None:
        item = _item()
        snapshot = Snapshot(bodies={1: item.body})
        app = _App(LoadMapScreen([item], "USER", snapshot))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("space")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            rows = _rows(screen)
            assert rows[0][3] == "identical"
            assert screen.plan().writing == ()

    async def test_an_initial_assignment_is_shown_and_planned(self) -> None:
        item = _item()
        snapshot = Snapshot(names={2: "Beta Slot"}, bodies={2: item.body})
        app = _App(LoadMapScreen([item], "USER", snapshot, initial=[(0, 2)]))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            assert _rows(screen) == [["1", "Quartz Pot", "2", "identical", "Beta Slot"]]
            assert screen.mapping() == ((0, 2),)

    async def test_a_patch_aimed_at_r_user_shows_refused_with_reason(self) -> None:
        items = [_item()]
        app = _App(LoadMapScreen(items, "R-USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("space")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            rows = _rows(screen)
            # The short state word in the cell; its reason under the table.
            assert rows[0][3] == "refused"
            assert "rhythm" in _status(screen)
            await pilot.press("ctrl+s")
            await pilot.pause()
            assert app.result == "not answered"
            assert "cannot use" in _status(screen)


class TestLoadFenceScreen:
    def _plan_with_names(self) -> Any:
        items = [_item(), _item(name="Moss Lantern", seed=2)]
        snapshot = Snapshot(names={1: "Alpha Slot", 2: "Beta Slot"})
        return plan_map(items, "USER", [(0, 1), (1, 2)], snapshot)

    def _plan_with_unknown(self) -> Any:
        items = [_item()]
        return plan_map(items, "USER", [(0, 1)], Snapshot())

    def test_a_plan_without_writing_steps_is_refused(self) -> None:
        item = _item()
        plan = plan_map([item], "USER", [(0, 1)], Snapshot(bodies={1: item.body}))
        with pytest.raises(ValueError):
            LoadFenceScreen(plan)

    async def test_the_fence_lists_every_slot_with_its_current_name(self) -> None:
        app = _App(LoadFenceScreen(self._plan_with_names()))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadFenceScreen)
            lines = screen._body_lines()
            assert lines[0] == "Load into USER"
            assert 'slot 001: "Alpha Slot"' in lines
            assert 'slot 002: "Beta Slot"' in lines

    async def test_an_unnamed_slot_lists_unknown(self) -> None:
        app = _App(LoadFenceScreen(self._plan_with_unknown()))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadFenceScreen)
            lines = screen._body_lines()
            assert "slot 001: unknown" in lines

    def test_the_bindings_arm_and_fire_on_different_keys(self) -> None:
        keys = {binding.key for binding in LoadFenceScreen.BINDINGS}
        assert {"escape", "q", "a", "w"} <= keys
        # Enter is never the fire key.
        assert "enter" not in keys

    async def test_w_without_a_does_not_dismiss(self) -> None:
        app = _App(LoadFenceScreen(self._plan_with_names()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("w")
            await pilot.pause()
            assert app.result == "not answered"
            screen = app.screen
            assert isinstance(screen, LoadFenceScreen)
            status = screen.query_one("#fence-status", Static)
            assert str(status.render()) == "not armed — press a first"

    async def test_a_then_w_dismisses_true(self) -> None:
        app = _App(LoadFenceScreen(self._plan_with_names()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("a")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadFenceScreen)
            lines = screen._body_lines()
            assert any("Armed" in line for line in lines)
            assert any("backup" in line for line in lines)
            assert any("overwrites exactly slots 001, 002" in line for line in lines)
            await pilot.press("w")
            await pilot.pause()
        assert app.result is True

    async def test_a_then_a_stray_key_then_w_does_not_dismiss(self) -> None:
        app = _App(LoadFenceScreen(self._plan_with_names()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("a")
            await pilot.pause()
            await pilot.press("x")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadFenceScreen)
            assert not any("Armed" in line for line in screen._body_lines())
            await pilot.press("w")
            await pilot.pause()
            assert app.result == "not answered"
            status = screen.query_one("#fence-status", Static)
            assert "not armed" in str(status.render())

    async def test_escape_dismisses_false(self) -> None:
        app = _App(LoadFenceScreen(self._plan_with_names()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("escape")
            await pilot.pause()
        assert app.result is False

    async def test_enter_does_not_fire(self) -> None:
        app = _App(LoadFenceScreen(self._plan_with_names()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("a")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert app.result == "not answered"
            # The enter disarmed the fence.
            screen = app.screen
            assert isinstance(screen, LoadFenceScreen)
            assert not any("Armed" in line for line in screen._body_lines())
            await pilot.press("w")
            await pilot.pause()
            assert app.result == "not answered"
            status = screen.query_one("#fence-status", Static)
            assert "not armed" in str(status.render())
