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

"""The block tables: widths, offsets, areas and the address index."""

import pytest

from xv import layouts, messages as m
from xv.params import PERFORMANCE_BLOCKS


class TestWidths:
    def test_kinds_are_the_three(self):
        assert layouts.KINDS == ("patch", "rhythm", "performance")
        assert set(layouts.LAYOUTS) == set(layouts.KINDS)

    def test_widths_are_exact_and_distinct(self):
        totals = {kind: layout.total for kind, layout in layouts.LAYOUTS.items()}
        assert totals == {"patch": 948, "rhythm": 17282, "performance": 1309}
        assert len(set(totals.values())) == 3

    def test_total_is_the_sum_of_the_blocks(self):
        for layout in layouts.LAYOUTS.values():
            assert layout.total == sum(block.size for block in layout.blocks)

    def test_block_counts(self):
        assert len(layouts.LAYOUTS["patch"].blocks) == 9
        assert len(layouts.LAYOUTS["rhythm"].blocks) == 92
        assert len(layouts.LAYOUTS["performance"].blocks) == 36

    def test_fx_ranges_are_the_effect_blocks(self):
        assert layouts.LAYOUTS["patch"].fx == (79, 359)
        assert layouts.LAYOUTS["rhythm"].fx == (18, 298)
        assert layouts.LAYOUTS["performance"].fx == (53, 333)
        for layout in layouts.LAYOUTS.values():
            start, end = layout.fx
            labels = [block.label for block in layout.blocks[:4]]
            assert start == layout.blocks[0].size
            assert end - start == sum(block.size for block in layout.blocks[1:4])
            assert labels[1:4] in (
                ["MFX", "Chorus", "Reverb"],
                ["mfx", "chorus", "reverb"],
            )


class TestPatchAndRhythmOffsets:
    """Block offsets are (0, 0, hi, lo): byte 2 is the slot.

    That is the shape ``user_patch_address`` and
    ``read_performance_blocks`` already build on hardware. Putting
    the block selector in byte 2 would collide across slots (USER
    slot 2 Tone 3 would share an address with slot 4 Tone 2), which
    the index tests below pin down.
    """

    def test_patch_offsets_and_sizes(self):
        expected = [
            ("Common", (0, 0, 0, 0), 79),
            ("MFX", (0, 0, 2, 0), 145),
            ("Chorus", (0, 0, 4, 0), 52),
            ("Reverb", (0, 0, 6, 0), 83),
            ("TMT", (0, 0, 0x10, 0), 41),
            ("Tone1", (0, 0, 0x20, 0), 137),
            ("Tone2", (0, 0, 0x22, 0), 137),
            ("Tone3", (0, 0, 0x24, 0), 137),
            ("Tone4", (0, 0, 0x26, 0), 137),
        ]
        got = [
            (block.label, block.offset, block.size)
            for block in layouts.LAYOUTS["patch"].blocks
        ]
        assert got == expected

    def test_rhythm_head(self):
        blocks = layouts.LAYOUTS["rhythm"].blocks
        assert [(b.label, b.offset, b.size) for b in blocks[:4]] == [
            ("Common", (0, 0, 0, 0), 18),
            ("MFX", (0, 0, 2, 0), 145),
            ("Chorus", (0, 0, 4, 0), 52),
            ("Reverb", (0, 0, 6, 0), 83),
        ]

    def test_rhythm_tone_offsets_including_the_carries(self):
        blocks = layouts.LAYOUTS["rhythm"].blocks
        tones = blocks[4:]
        assert len(tones) == 88
        assert all(block.size == 193 for block in tones)
        assert tones[0].offset == (0, 0, 0x10, 0)
        assert tones[55].offset == (0, 0, 0x7E, 0)
        # Tone 57 is where the third-byte stride carries in base 128.
        assert tones[56].offset == (0, 1, 0, 0)
        assert tones[87].offset == (0, 1, 0x3E, 0)
        assert [block.label for block in tones[:3]] == ["Tone1", "Tone2", "Tone3"]
        assert tones[-1].label == "Tone88"

    def test_rhythm_tones_are_built_by_stride(self):
        tones = layouts.LAYOUTS["rhythm"].blocks[4:]
        for index, block in enumerate(tones):
            assert block.offset == m.address_add(
                (0, 0, 0x10, 0), m.address_scale((0, 0, 2, 0), index)
            )


class TestPerformanceDerived:
    def test_blocks_match_performance_blocks(self):
        blocks = layouts.LAYOUTS["performance"].blocks
        assert [(b.label, b.size) for b in blocks] == [
            (name, size) for name, _sub, size in PERFORMANCE_BLOCKS
        ]
        assert [(b.offset[2], b.offset[3]) for b in blocks] == [
            sub for _name, sub, _size in PERFORMANCE_BLOCKS
        ]
        assert all(block.offset[:2] == (0, 0) for block in blocks)

    def test_offsets_reproduce_the_bridge_addresses(self):
        """record base + offset is (area, slot, hi, lo), as on hardware."""
        blocks = layouts.LAYOUTS["performance"].blocks
        for slot in (1, 2, 64):
            base = m.user_performance_address(slot)
            for block, (_name, (hi, lo), _size) in zip(
                blocks, PERFORMANCE_BLOCKS, strict=True
            ):
                assert m.address_add(base, block.offset) == (
                    0x20,
                    slot - 1,
                    hi,
                    lo,
                )


class TestAreas:
    def test_the_five_areas(self):
        by_label = {area.label: area for area in layouts.AREAS}
        assert set(by_label) == {
            "USER",
            "R-USER",
            "P-USER",
            "temporary patch",
            "temporary performance",
        }
        user = by_label["USER"]
        assert (user.bank_id, user.base, user.kind) == (
            "USER",
            (0x30, 0, 0, 0),
            "patch",
        )
        assert (user.first, user.count, user.step, user.slotless) == (
            1,
            128,
            (0, 1, 0, 0),
            False,
        )
        rhythm = by_label["R-USER"]
        assert (rhythm.bank_id, rhythm.base, rhythm.kind) == (
            "R-USER",
            (0x40, 0, 0, 0),
            "rhythm",
        )
        assert (rhythm.first, rhythm.count, rhythm.step) == (
            1,
            4,
            (0, 0x10, 0, 0),
        )
        perf = by_label["P-USER"]
        assert (perf.bank_id, perf.base, perf.kind) == (
            "P-USER",
            (0x20, 0, 0, 0),
            "performance",
        )
        assert (perf.first, perf.count, perf.step) == (1, 64, (0, 1, 0, 0))
        temp_patch = by_label["temporary patch"]
        assert (temp_patch.bank_id, temp_patch.base, temp_patch.kind) == (
            None,
            (0x1F, 0, 0, 0),
            "patch",
        )
        assert temp_patch.slotless
        temp_perf = by_label["temporary performance"]
        assert (temp_perf.bank_id, temp_perf.base, temp_perf.kind) == (
            None,
            (0x10, 0, 0, 0),
            "performance",
        )
        assert temp_perf.slotless

    def test_area_bases_are_the_messages_bases(self):
        by_label = {area.label: area for area in layouts.AREAS}
        assert by_label["USER"].base == m.ADDR_USER_PATCH
        assert by_label["R-USER"].base == m.ADDR_USER_RHYTHM
        assert by_label["P-USER"].base == m.ADDR_USER_PERFORMANCE
        assert by_label["temporary patch"].base == m.ADDR_TEMP_PATCH_PATCH_MODE
        assert by_label["temporary performance"].base == m.ADDR_TEMP_PERFORMANCE


class TestAreaForAndSlotNumber:
    def test_bank_bases(self):
        assert layouts.area_for((0x30, 0, 0, 0), "patch").label == "USER"
        assert layouts.area_for((0x40, 0, 0, 0), "rhythm").label == "R-USER"
        assert layouts.area_for((0x20, 0, 0, 0), "performance").label == "P-USER"
        assert layouts.area_for((0x1F, 0, 0, 0), "patch").label == ("temporary patch")
        assert layouts.area_for((0x10, 0, 0, 0), "performance").label == (
            "temporary performance"
        )

    def test_later_slot_bases_are_record_bases(self):
        assert layouts.area_for((0x30, 1, 0, 0), "patch").label == "USER"
        assert layouts.area_for((0x40, 0x10, 0, 0), "rhythm").label == "R-USER"
        assert layouts.area_for((0x20, 63, 0, 0), "performance").label == "P-USER"

    def test_wrong_kind_and_non_bases_match_nothing(self):
        assert layouts.area_for((0x30, 0, 0, 0), "rhythm") is None
        # A block address is not a record base.
        assert layouts.area_for((0x30, 0, 2, 0), "patch") is None
        # Off the R-USER step grid: byte 2 steps by 0x10 there.
        assert layouts.area_for((0x40, 1, 0, 0), "rhythm") is None
        assert layouts.area_for((0x30, 0, 0, 0), "nope") is None

    def test_slot_number_is_the_display_number(self):
        user = layouts.area_for((0x30, 0, 0, 0), "patch")
        assert layouts.slot_number(user, (0x30, 0, 0, 0)) == 1
        assert layouts.slot_number(user, (0x30, 1, 0, 0)) == 2
        assert layouts.slot_number(user, m.user_patch_address(128)) == 128
        rhythm = layouts.area_for((0x40, 0, 0, 0), "rhythm")
        assert layouts.slot_number(rhythm, (0x40, 0x10, 0, 0)) == 2
        assert layouts.slot_number(rhythm, m.user_rhythm_address(4)) == 4
        perf = layouts.area_for((0x20, 0, 0, 0), "performance")
        assert layouts.slot_number(perf, m.user_performance_address(64)) == 64

    def test_slotless_areas_have_no_number(self):
        temp = layouts.area_for((0x1F, 0, 0, 0), "patch")
        assert layouts.slot_number(temp, (0x1F, 0, 0, 0)) is None

    def test_off_grid_and_out_of_range_bases_are_refused(self):
        user = layouts.area_for((0x30, 0, 0, 0), "patch")
        with pytest.raises(ValueError):
            layouts.slot_number(user, (0x30, 0, 1, 0))
        rhythm = layouts.area_for((0x40, 0, 0, 0), "rhythm")
        with pytest.raises(ValueError):
            layouts.slot_number(rhythm, (0x40, 0x40, 0, 0))


class TestLocateBlock:
    def test_user_slot_two_tone_three(self):
        found = layouts.locate_block("patch", (0x30, 1, 0x24, 0))
        assert found is not None
        area, slot, block_index = found
        assert area.label == "USER"
        assert slot == 2
        assert layouts.LAYOUTS["patch"].blocks[block_index].label == "Tone3"

    def test_r_user_slot_two_tone_one(self):
        found = layouts.locate_block("rhythm", (0x40, 0x10, 0x10, 0))
        assert found is not None
        area, slot, block_index = found
        assert area.label == "R-USER"
        assert slot == 2
        assert layouts.LAYOUTS["rhythm"].blocks[block_index].label == "Tone1"

    def test_bank_base_plus_offset_really_is_slot_one(self):
        # Bank base is slot 1's record base, so its blocks are slot 1's.
        _area, slot, block_index = layouts.locate_block("patch", (0x30, 0, 0x24, 0))
        assert (slot, block_index) == (1, 7)
        _area, slot, block_index = layouts.locate_block("rhythm", (0x40, 0, 0x10, 0))
        assert (slot, block_index) == (1, 4)

    def test_wrong_slot_arithmetic_is_not_a_block(self):
        # The block selector in byte 2 (the slot byte) is no block at
        # all: (0x30, 0x24, 0, 0) would be "USER base + Tone 3 offset"
        # under the wrong arithmetic. It is in fact slot 37's Common
        # -- it must not be mistaken for slot 1's Tone 3.
        _area, slot, block_index = layouts.locate_block("patch", (0x30, 0x24, 0, 0))
        assert (slot, block_index) == (37, 0)
        # Byte 2 = 1 with an odd tone byte is a hole between rhythm
        # tones 65 and 66, not a block: tone starts are even there.
        assert layouts.locate_block("rhythm", (0x40, 1, 0x11, 0)) is None
        _area, slot, block_index = layouts.locate_block("rhythm", (0x40, 1, 0x10, 0))
        assert (slot, block_index) == (1, 68)
        # An off-boundary hole inside an area is not a block either.
        assert layouts.locate_block("patch", (0x30, 0, 1, 0)) is None
        assert layouts.locate_block("patch", (0x30, 0, 0, 0)) is not None
        assert layouts.locate_block("unknown", (0x30, 0, 0, 0)) is None

    def test_temporary_areas_locate_slotless(self):
        area, slot, block_index = layouts.locate_block("patch", (0x1F, 0, 0x20, 0))
        assert area.label == "temporary patch"
        assert slot is None
        assert layouts.LAYOUTS["patch"].blocks[block_index].label == "Tone1"
        area, slot, block_index = layouts.locate_block(
            "performance", (0x10, 0, 0x2F, 0)
        )
        assert area.label == "temporary performance"
        assert slot is None
        assert layouts.LAYOUTS["performance"].blocks[block_index].label == "part16"

    def test_index_covers_every_slot_of_every_area_once(self):
        expected = 0
        for area in layouts.AREAS:
            count = 1 if area.slotless else area.count
            expected += count * len(layouts.LAYOUTS[area.kind].blocks)
        assert len(layouts.BLOCK_INDEX) == expected == 3869
        # Every entry round-trips through address_add.
        for (kind, address), (area, slot, block_index) in layouts.BLOCK_INDEX.items():
            block = layouts.LAYOUTS[kind].blocks[block_index]
            if slot is None:
                base = area.base
            else:
                base = m.address_add(
                    area.base,
                    m.address_scale(area.step, slot - area.first),
                )
            assert m.address_add(base, block.offset) == address
