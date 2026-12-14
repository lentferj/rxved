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

import time
from typing import Any

import pytest
from textual.app import App
from textual.widgets import DataTable, Static

import rxved_fixtures as fx
from xv.importplan import Snapshot, SourceItem, plan_map
from rxved.loadui import (
    LoadFenceScreen,
    LoadMapScreen,
    MappingChoice,
    holds_real_program,
)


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


def _source_rows(screen: LoadMapScreen) -> list[list[str]]:
    table = screen.query_one("#source-table", DataTable)
    return [
        [str(cell) for cell in table.get_row_at(index)]
        for index in range(table.row_count)
    ]


def _slot_rows(screen: LoadMapScreen) -> list[list[str]]:
    table = screen.query_one("#slot-table", DataTable)
    return [
        [str(cell) for cell in table.get_row_at(index)]
        for index in range(table.row_count)
    ]


def _status(screen: LoadMapScreen) -> str:
    status = screen.query_one("#map-status", Static)
    return str(status.render())


def _cell_style(cell: Any) -> str:
    """The styles on a table cell: its Text style plus any span styles."""
    parts = [str(getattr(cell, "style", "") or "")]
    parts.extend(str(span.style) for span in getattr(cell, "spans", []) or [])
    return " ".join(part for part in parts if part)


def _span_styles_covering(rendered: Any, needle: str) -> list[str]:
    """The span styles covering the first occurrence of ``needle``."""
    plain = str(rendered)
    start = plain.index(needle)
    end = start + len(needle)
    return [
        str(span.style)
        for span in getattr(rendered, "spans", [])
        if span.start < end and start < span.end
    ]


class TestHoldsRealProgram:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("", False),
            ("   ", False),
            ("INIT PATCH", False),
            ("init patch", False),
            ("INIT RHYTHM", False),
            ("INIT PERFORM", False),
            ("INIT", False),
            ("  INIT PATCH  ", False),
            ("unknown", True),
            ("Quartz Pot", True),
            ("Reinit Pad", True),
            ("INITIAL", True),
        ],
    )
    def test_holds_real_program(self, name: str, expected: bool) -> None:
        assert holds_real_program(name) is expected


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
            assert _source_rows(screen) == [
                ["1", "Quartz Pot", "—", "unassigned"],
                ["2", "Moss Lantern", "—", "unassigned"],
            ]
            # The snapshot names moved to the destination pane.
            assert _slot_rows(screen)[:2] == [
                ["1", "Alpha Slot"],
                ["2", "Beta Slot"],
            ]

    async def test_an_unsnapshotted_slot_shows_unknown(self) -> None:
        items = [_item()]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            assert _slot_rows(screen)[0] == ["1", "unknown"]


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
            rows = _source_rows(screen)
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
            assert _source_rows(screen)[0][2] == "5"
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
            rows = _source_rows(screen)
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
            assert _source_rows(screen)[0][2] == "5"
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
            assert _source_rows(screen)[0][2] == "1"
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
            assert _source_rows(screen)[0][2] == "1"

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
            rows = _source_rows(screen)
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
            assert _source_rows(screen)[1][2] == "1"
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
            rows = _source_rows(screen)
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
            assert _source_rows(screen) == [["1", "Quartz Pot", "2", "identical"]]
            assert _slot_rows(screen)[1] == ["2", "Beta Slot"]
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
            rows = _source_rows(screen)
            # The short state word in the cell; its reason under the table.
            assert rows[0][3] == "refused"
            assert "rhythm" in _status(screen)
            await pilot.press("ctrl+s")
            await pilot.pause()
            assert app.result == "not answered"
            assert "cannot use" in _status(screen)


class TestLoadMapScreenOverwriteDisplay:
    async def test_a_write_into_a_real_program_slot_shows_overwrite_in_red(
        self,
    ) -> None:
        snapshot = Snapshot(names={1: "Tin Orchard"})
        app = _App(LoadMapScreen([_item()], "USER", snapshot))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("space")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            source = screen.query_one("#source-table", DataTable)
            state_cell = source.get_row_at(0)[3]
            assert str(state_cell) == "overwrite"
            style = _cell_style(state_cell)
            assert "red" in style
            assert "bold" in style
            assert "will overwrite slot 001 (Tin Orchard)" in _status(screen)
            slots = screen.query_one("#slot-table", DataTable)
            slot_style = _cell_style(slots.get_row_at(0)[0])
            assert "bold" in slot_style
            assert "red" in slot_style
            assert str(slots.get_row_at(0)[1]) == "Tin Orchard"

    async def test_a_write_into_an_init_slot_shows_plain_write(self) -> None:
        snapshot = Snapshot(names={1: "INIT PATCH"})
        app = _App(LoadMapScreen([_item()], "USER", snapshot))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("space")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            source = screen.query_one("#source-table", DataTable)
            state_cell = source.get_row_at(0)[3]
            assert str(state_cell) == "write"
            assert "red" not in _cell_style(state_cell)
            assert "writes into empty slot 001" in _status(screen)
            slots = screen.query_one("#slot-table", DataTable)
            slot_style = _cell_style(slots.get_row_at(0)[0])
            assert "bold" in slot_style
            assert "red" not in slot_style
            assert str(slots.get_row_at(0)[1]) == "INIT PATCH"

    async def test_an_unassigned_row_shows_dim_unassigned(self) -> None:
        app = _App(LoadMapScreen([_item()], "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            source = screen.query_one("#source-table", DataTable)
            state_cell = source.get_row_at(0)[3]
            assert str(state_cell) == "unassigned"
            assert "dim" in _cell_style(state_cell)

    async def test_an_identical_row_shows_dim_identical_and_bold_slot(
        self,
    ) -> None:
        item = _item()
        snapshot = Snapshot(names={1: "Tin Orchard"}, bodies={1: item.body})
        app = _App(LoadMapScreen([item], "USER", snapshot))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("space")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            source = screen.query_one("#source-table", DataTable)
            state_cell = source.get_row_at(0)[3]
            assert str(state_cell) == "identical"
            assert "dim" in _cell_style(state_cell)
            assert "will overwrite" not in _status(screen)
            slots = screen.query_one("#slot-table", DataTable)
            slot_style = _cell_style(slots.get_row_at(0)[0])
            assert "bold" in slot_style
            assert "red" not in slot_style

    async def test_a_wrong_kind_row_shows_refused_in_red(self) -> None:
        app = _App(LoadMapScreen([_item()], "R-USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("space")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            source = screen.query_one("#source-table", DataTable)
            state_cell = source.get_row_at(0)[3]
            assert str(state_cell) == "refused"
            assert "red" in _cell_style(state_cell)
            # The full reason stays in the status line.
            assert "rhythm" in _status(screen)
            assert "will overwrite" not in _status(screen)

    async def test_u_after_an_overwrite_restores_unassigned_and_plain_slot(
        self,
    ) -> None:
        snapshot = Snapshot(names={1: "Tin Orchard"})
        app = _App(LoadMapScreen([_item()], "USER", snapshot))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("space")
            await pilot.pause()
            await pilot.press("u")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            source = screen.query_one("#source-table", DataTable)
            assert _source_rows(screen)[0] == [
                "1",
                "Quartz Pot",
                "—",
                "unassigned",
            ]
            assert "dim" in _cell_style(source.get_row_at(0)[3])
            slots = screen.query_one("#slot-table", DataTable)
            slot_cell = slots.get_row_at(0)[0]
            assert str(slot_cell) == "1"
            slot_style = _cell_style(slot_cell)
            assert "bold" not in slot_style
            assert "red" not in slot_style

    async def test_the_highlighted_rows_note_follows_the_source_cursor(
        self,
    ) -> None:
        items = [_item(), _item(name="Moss Lantern", seed=2)]
        snapshot = Snapshot(names={1: "Tin Orchard", 2: "INIT PATCH"})
        app = _App(LoadMapScreen(items, "USER", snapshot))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("A")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            assert "will overwrite slot 001 (Tin Orchard)" in _status(screen)
            await pilot.press("down")
            await pilot.pause()
            assert "writes into empty slot 002" in _status(screen)
            assert "will overwrite" not in _status(screen)
            await pilot.press("up")
            await pilot.pause()
            assert "will overwrite slot 001 (Tin Orchard)" in _status(screen)


class TestLoadMapScreenPanes:
    async def test_both_panes_exist_with_their_columns_and_row_counts(self) -> None:
        items = [_item(name="Quartz Pot"), _item(name="Moss Lantern", seed=2)]
        snapshot = Snapshot(names={1: "Alpha Slot", 2: "Beta Slot"})
        app = _App(LoadMapScreen(items, "USER", snapshot))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            source = screen.query_one("#source-table", DataTable)
            slots = screen.query_one("#slot-table", DataTable)
            assert [str(column.label) for column in source.columns.values()] == [
                "#",
                "name",
                "target",
                "state",
            ]
            assert [str(column.label) for column in slots.columns.values()] == [
                "#",
                "current program",
            ]
            assert source.row_count == 2
            assert slots.row_count == 128
            assert str(source.border_title) == "source"
            assert str(slots.border_title) == "destination: USER"
            assert _slot_rows(screen)[127] == ["128", "unknown"]
            legend = str(screen.query_one("#map-legend", Static).render())
            assert "tab switch pane" in legend
            assert "enter (destination pane) this slot" in legend

    async def test_the_r_user_destination_pane_has_four_rows(self) -> None:
        app = _App(LoadMapScreen([_item(kind="rhythm")], "R-USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            slots = screen.query_one("#slot-table", DataTable)
            assert slots.row_count == 4
            assert _slot_rows(screen) == [
                ["1", "unknown"],
                ["2", "unknown"],
                ["3", "unknown"],
                ["4", "unknown"],
            ]

    async def test_tab_moves_focus_between_the_panes(self) -> None:
        app = _App(LoadMapScreen([_item()], "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            source = screen.query_one("#source-table", DataTable)
            slots = screen.query_one("#slot-table", DataTable)
            assert source.has_focus
            await pilot.press("tab")
            await pilot.pause()
            assert slots.has_focus
            assert not source.has_focus
            await pilot.press("shift+tab")
            await pilot.pause()
            assert source.has_focus
            assert not slots.has_focus

    async def test_space_assigns_the_lowest_free_slot_from_either_pane(self) -> None:
        app = _App(LoadMapScreen([_item()], "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("tab")
            await pilot.pause()
            await pilot.press("space")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            assert screen.mapping() == ((0, 1),)
            # `u` likewise acts on the highlighted source row.
            await pilot.press("u")
            await pilot.pause()
            assert screen.mapping() == ()

    async def test_left_moves_do_not_move_right_unless_the_row_has_a_target(
        self,
    ) -> None:
        items = [_item(), _item(name="Moss Lantern", seed=2)]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            source = screen.query_one("#source-table", DataTable)
            slots = screen.query_one("#slot-table", DataTable)
            await pilot.press("space")  # row 1 -> slot 1
            await pilot.press("down")  # row 2 is unassigned: right stays
            await pilot.pause()
            assert source.cursor_row == 1
            assert slots.cursor_row == 0
            await pilot.press("space")  # row 2 -> slot 2: right follows
            await pilot.pause()
            assert slots.cursor_row == 1
            await pilot.press("up")  # row 1 -> slot 1: right follows back
            await pilot.pause()
            assert slots.cursor_row == 0
            await pilot.press("down")  # row 2 -> slot 2 again
            await pilot.pause()
            assert slots.cursor_row == 1
            assert screen.mapping() == ((0, 1), (1, 2))

    async def test_space_moves_the_right_cursor_to_the_assigned_slot(self) -> None:
        items = [_item(), _item(name="Moss Lantern", seed=2)]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            slots = screen.query_one("#slot-table", DataTable)
            await pilot.press("5", "enter")  # row 1 -> slot 5
            await pilot.pause()
            assert slots.cursor_row == 4
            await pilot.press("down")  # row 2 unassigned: right stays at 5
            await pilot.pause()
            assert slots.cursor_row == 4
            await pilot.press("space")  # row 2 -> lowest free slot, 1
            await pilot.pause()
            assert slots.cursor_row == 0
            assert screen.mapping() == ((0, 5), (1, 1))

    async def test_moving_to_an_assigned_row_changes_no_assignment(self) -> None:
        items = [_item(), _item(name="Moss Lantern", seed=2)]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            slots = screen.query_one("#slot-table", DataTable)
            await pilot.press("A")
            await pilot.pause()
            await pilot.press("down")
            await pilot.pause()
            assert slots.cursor_row == 1
            await pilot.press("up")
            await pilot.pause()
            assert slots.cursor_row == 0
            assert screen.mapping() == ((0, 1), (1, 2))

    async def test_enter_in_the_right_pane_assigns_the_highlighted_slot(
        self,
    ) -> None:
        items = [_item(), _item(name="Moss Lantern", seed=2)]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            source = screen.query_one("#source-table", DataTable)
            slots = screen.query_one("#slot-table", DataTable)
            await pilot.press("tab")
            await pilot.pause()
            await pilot.press("down", "down")  # destination row: slot 3
            await pilot.pause()
            assert slots.cursor_row == 2
            await pilot.press("enter")
            await pilot.pause()
            assert screen.mapping() == ((0, 3),)
            assert _source_rows(screen)[0][2] == "3"
            # Navigating the right pane moved neither the source
            # cursor nor any assignment beyond the one entered.
            assert source.cursor_row == 0

    async def test_enter_in_the_right_pane_refuses_a_held_slot_naming_its_row(
        self,
    ) -> None:
        items = [_item(), _item(name="Moss Lantern", seed=2)]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            await pilot.press("space")  # row 1 -> slot 1
            await pilot.press("down")  # row 2 highlighted; right stays at 1
            await pilot.press("tab")
            await pilot.pause()
            await pilot.press("enter")  # row 2 -> slot 1 is held by row 1
            await pilot.pause()
            assert screen.mapping() == ((0, 1),)
            status = _status(screen)
            assert "slot 1" in status
            assert "row 1" in status
            assert "Quartz Pot" in status
            # Unassign the holder first, then the same enter works.
            await pilot.press("shift+tab")
            await pilot.press("up")
            await pilot.press("u")
            await pilot.press("down")
            await pilot.press("tab")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert screen.mapping() == ((1, 1),)

    async def test_enter_in_the_left_pane_with_no_entry_does_nothing(self) -> None:
        app = _App(LoadMapScreen([_item()], "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            assert screen.mapping() == ()

    async def test_right_pane_navigation_alone_changes_nothing(self) -> None:
        items = [_item(), _item(name="Moss Lantern", seed=2)]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("tab")
            await pilot.press("down", "down", "down")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            source = screen.query_one("#source-table", DataTable)
            assert source.cursor_row == 0
            assert screen.mapping() == ()

    async def test_a_mapped_slot_number_is_bold_with_no_extra_column(self) -> None:
        app = _App(LoadMapScreen([_item()], "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("space")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            slots = screen.query_one("#slot-table", DataTable)
            assert len(slots.columns) == 2
            mapped_cell = slots.get_row_at(0)[0]
            assert str(mapped_cell) == "1"
            assert "bold" in str(getattr(mapped_cell, "style", ""))
            assert not hasattr(slots.get_row_at(1)[0], "style")


class TestLoadMapScreenScale:
    async def test_3000_sources_scroll_and_assign_all_in_one_pass(self) -> None:
        body = fx.record_for("patch", name="Quartz Pot", seed=1)
        items = [
            SourceItem(kind="patch", body=body, name=f"Invented Source {index + 1}")
            for index in range(3000)
        ]
        app = _App(LoadMapScreen(items, "USER", Snapshot()))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadMapScreen)
            source = screen.query_one("#source-table", DataTable)
            slots = screen.query_one("#slot-table", DataTable)
            assert source.row_count == 3000
            assert slots.row_count == 128
            await pilot.press("end")
            await pilot.pause()
            assert source.cursor_row == 2999
            assert 0 <= slots.cursor_row < 128
            started = time.monotonic()
            await pilot.press("A")
            await pilot.pause()
            elapsed = time.monotonic() - started
            # Generous bound: a rebuild-per-row (or a clear per
            # assignment) over 3000 rows would not finish in this.
            assert elapsed < 5.0, f"A over 3000 rows took {elapsed:.2f}s"
            assert screen.mapping() == tuple((index, index + 1) for index in range(128))
            assert [str(cell) for cell in source.get_row_at(0)] == [
                "1",
                "Invented Source 1",
                "1",
                "write",
            ]
            assert str(source.get_row_at(127)[2]) == "128"
            assert str(source.get_row_at(128)[2]) == "—"
            assert str(source.get_row_at(128)[3]) == "unassigned"
            assert str(source.get_row_at(2999)[2]) == "—"
            status = _status(screen)
            assert "no free slot in 1-128" in status
            assert "2872 remaining" in status
            assert 0 <= slots.cursor_row < 128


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
            # The per-slot lines are styled in the body; their plain
            # wording is what the rendered body shows.
            body = str(screen.query_one("#fence-body", Static).render())
            assert 'slot 001: "Alpha Slot"' in body
            assert 'slot 002: "Beta Slot"' in body

    async def test_an_unnamed_slot_lists_unknown(self) -> None:
        app = _App(LoadFenceScreen(self._plan_with_unknown()))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadFenceScreen)
            lines = screen._body_lines()
            assert "slot 001: unknown" in lines

    async def test_the_fence_counts_lost_programs_and_styles_them_red(
        self,
    ) -> None:
        items = [_item(), _item(name="Moss Lantern", seed=2)]
        snapshot = Snapshot(names={1: "Tin Orchard", 2: "INIT PATCH"})
        plan = plan_map(items, "USER", [(0, 1), (1, 2)], snapshot)
        app = _App(LoadFenceScreen(plan))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadFenceScreen)
            rendered = screen.query_one("#fence-body", Static).render()
            body = str(rendered)
            count_line = "1 of 2 slot(s) hold a program that will be lost"
            assert count_line in body
            count_styles = " ".join(_span_styles_covering(rendered, count_line))
            assert "bold" in count_styles
            assert "red" in count_styles
            # Every pre-existing line keeps its wording.
            assert "2 slot(s) will be overwritten" in body
            assert 'slot 001: "Tin Orchard"' in body
            assert 'slot 002: "INIT PATCH"' in body
            lost_styles = " ".join(
                _span_styles_covering(rendered, 'slot 001: "Tin Orchard"')
            )
            assert "red" in lost_styles
            init_styles = " ".join(
                _span_styles_covering(rendered, 'slot 002: "INIT PATCH"')
            )
            assert "red" not in init_styles

    async def test_the_fence_count_line_is_dim_when_nothing_is_lost(
        self,
    ) -> None:
        items = [_item(), _item(name="Moss Lantern", seed=2)]
        snapshot = Snapshot(names={1: "INIT PATCH", 2: "INIT PATCH"})
        plan = plan_map(items, "USER", [(0, 1), (1, 2)], snapshot)
        app = _App(LoadFenceScreen(plan))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, LoadFenceScreen)
            rendered = screen.query_one("#fence-body", Static).render()
            count_line = "0 of 2 slot(s) hold a program that will be lost"
            assert count_line in str(rendered)
            count_styles = " ".join(_span_styles_covering(rendered, count_line))
            assert "dim" in count_styles
            assert "red" not in count_styles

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
