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

"""Planning a batch load into the user banks: steps, refusals, identical.

Every record here is invented bytes from ``rxved_fixtures`` under an
invented name, per CLAUDE.md, and nothing opens a port: the planner is
pure, and these tests stay that way.
"""

from __future__ import annotations

import pytest

import rxved_fixtures as fx
from xv import messages
from xv.importplan import Snapshot, SourceItem, plan_map, plan_whole


def _item(kind: str = "patch", name: str = "Quartz Pot", seed: int = 1) -> SourceItem:
    return SourceItem(
        kind=kind, body=fx.record_for(kind, name=name, seed=seed), name=name
    )


class TestPlanWhole:
    def test_three_patches_land_in_the_first_three_slots(self) -> None:
        items = [
            _item(name="Quartz Pot", seed=1),
            _item(name="Moss Lantern", seed=2),
            _item(name="Tin Orchard", seed=3),
        ]
        plan = plan_whole(items, "USER")
        assert (plan.bank_id, plan.kind) == ("USER", "patch")
        assert [step.index for step in plan.steps] == [0, 1, 2]
        assert [step.slot for step in plan.steps] == [1, 2, 3]
        assert [step.state for step in plan.steps] == ["write"] * 3
        for step, item in zip(plan.steps, items, strict=True):
            assert step.base == messages.user_patch_address(step.slot)
            assert step.body == item.body
            assert step.reason == ""
        assert plan.writing == plan.steps
        assert plan.identical == ()
        assert plan.refused == ()
        assert plan.clean

    def test_a_rhythm_item_writes_into_r_user(self) -> None:
        item = _item("rhythm", "Tin Orchard", seed=4)
        plan = plan_whole([item], "R-USER")
        assert (plan.bank_id, plan.kind) == ("R-USER", "rhythm")
        (step,) = plan.steps
        assert (step.slot, step.state) == (1, "write")
        assert step.base == messages.user_rhythm_address(1)
        assert step.body == item.body
        assert plan.clean

    def test_an_empty_selection_is_an_empty_clean_plan(self) -> None:
        plan = plan_whole([], "USER")
        assert plan.steps == ()
        assert plan.kind == "patch"
        assert plan.clean

    def test_more_items_than_slots_is_an_error_not_a_refusal(self) -> None:
        items = [_item("rhythm", "Tin Orchard", seed=seed) for seed in range(5)]
        with pytest.raises(ValueError) as excinfo:
            plan_whole(items, "R-USER")
        message = str(excinfo.value)
        assert "5" in message
        assert "4" in message

    def test_an_unknown_bank_names_the_accepted_ones(self) -> None:
        with pytest.raises(ValueError) as excinfo:
            plan_whole([], "PST-A")
        message = str(excinfo.value)
        assert "USER" in message
        assert "R-USER" in message


class TestRefusals:
    def test_a_patch_for_the_rhythm_bank_is_refused_by_kind(self) -> None:
        plan = plan_whole([_item()], "R-USER")
        (step,) = plan.steps
        assert step.state == "refused"
        assert "rhythm" in step.reason
        assert plan.writing == ()
        assert plan.refused == plan.steps
        assert not plan.clean

    def test_a_body_of_the_wrong_width_is_refused_not_raised(self) -> None:
        item = SourceItem(kind="patch", body=b"\x00", name="Quartz Pot")
        plan = plan_whole([item], "USER")
        (step,) = plan.steps
        assert step.state == "refused"
        assert "948" in step.reason
        assert not plan.clean

    @pytest.mark.parametrize("slot", [0, 129])
    def test_a_slot_outside_the_bank_is_refused_with_its_range(self, slot: int) -> None:
        plan = plan_map([_item()], "USER", [(0, slot)])
        (step,) = plan.steps
        assert step.state == "refused"
        assert "1-128" in step.reason
        assert not plan.clean

    @pytest.mark.parametrize("bad_index", [-1, 1, 99])
    def test_an_item_index_out_of_range_is_an_error(self, bad_index: int) -> None:
        with pytest.raises(ValueError):
            plan_map([_item()], "USER", [(bad_index, 1)])

    def test_the_second_entry_for_a_slot_is_refused_naming_the_first(
        self,
    ) -> None:
        items = [_item(seed=1), _item(name="Moss Lantern", seed=2)]
        plan = plan_map(items, "USER", [(0, 10), (1, 10)])
        first, second = plan.steps
        assert (first.state, first.slot) == ("write", 10)
        assert (second.index, second.slot) == (1, 10)
        assert second.state == "refused"
        assert "already taken by item 0" in second.reason
        assert plan.writing == (first,)
        assert not plan.clean

    def test_a_refused_wrong_kind_does_not_claim_its_slot(self) -> None:
        items = [
            _item("rhythm", "Tin Orchard", seed=5),
            _item(name="Quartz Pot", seed=1),
        ]
        plan = plan_map(items, "USER", [(0, 10), (1, 10)])
        first, second = plan.steps
        assert first.state == "refused"
        assert "rhythm" in first.reason
        assert "already taken" not in first.reason
        assert (second.index, second.slot, second.state) == (1, 10, "write")
        assert plan.writing == (second,)
        assert not plan.clean

    @pytest.mark.parametrize("bad_slot", [0, 129])
    def test_an_out_of_range_slot_does_not_block_a_later_valid_item(
        self, bad_slot: int
    ) -> None:
        items = [_item(seed=1), _item(name="Moss Lantern", seed=2)]
        plan = plan_map(items, "USER", [(0, bad_slot), (1, 10)])
        first, second = plan.steps
        assert first.state == "refused"
        assert "1-128" in first.reason
        assert "already taken" not in first.reason
        assert (second.slot, second.state) == (10, "write")
        assert plan.writing == (second,)


class TestTheSnapshot:
    def test_a_slot_already_holding_the_body_is_identical(self) -> None:
        item = _item()
        snapshot = Snapshot(bodies={2: item.body})
        plan = plan_map([item], "USER", [(0, 2)], snapshot)
        (step,) = plan.steps
        assert step.state == "identical"
        assert "identical" in step.reason
        assert step.base == messages.user_patch_address(2)
        assert step.body == item.body
        assert plan.writing == ()
        assert plan.identical == plan.steps
        assert plan.clean

    def test_identical_is_only_decided_for_an_otherwise_valid_step(
        self,
    ) -> None:
        item = SourceItem(kind="patch", body=b"\x00", name="Quartz Pot")
        snapshot = Snapshot(bodies={1: b"\x00"})
        plan = plan_whole([item], "USER", snapshot)
        (step,) = plan.steps
        assert step.state == "refused"
        assert "948" in step.reason

    def test_replaces_names_what_the_slot_now_holds(self) -> None:
        snapshot = Snapshot(names={1: "Moss Lantern"})
        plan = plan_whole([_item()], "USER", snapshot)
        (step,) = plan.steps
        assert step.replaces == "Moss Lantern"

    def test_replaces_is_empty_when_the_slot_is_unknown(self) -> None:
        plan = plan_whole([_item()], "USER")
        (step,) = plan.steps
        assert step.replaces == ""
