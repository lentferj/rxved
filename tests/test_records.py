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

"""Frame classification and record assembly, on invented bytes only."""

import pytest

from rxved_fixtures import dt1_frame, frames_for_record, jv_dt1_frame, record_for
from xv import layouts, messages as m
from xv.records import (
    FrameInput,
    address_sub,
    assemble,
    roland_model,
    validate_record,
)


def inputs(frames, *, segment=None, start=0):
    return [
        FrameInput(bytes(frame), f"frame {index}", start + index, segment)
        for index, frame in enumerate(frames)
    ]


def categories(result):
    return [issue.category for issue in result.issues]


class TestAddressSub:
    @pytest.mark.parametrize(
        ("base", "offset"),
        [
            ((0, 0, 0, 0), (0, 0, 0, 0)),
            ((0x30, 0, 0, 0), (0, 0, 0x24, 0)),
            ((0x30, 1, 0, 0), (0, 0, 0x20, 0)),
            ((0, 0x7E, 0, 0), (0, 2, 0, 0)),
            ((0, 0, 0x7F, 0), (0, 0, 1, 0)),
            ((0, 0, 0, 0x7F), (0, 0, 0, 1)),
            ((0x40, 0x10, 0, 0), (0, 1, 0x3E, 0)),
            ((0, 1, 0, 0), (0, 0, 0, 0)),
        ],
    )
    def test_round_trips_through_address_add(self, base, offset):
        assert address_sub(m.address_add(base, offset), base) == tuple(offset)
        assert m.address_add(base, address_sub(m.address_add(base, offset), base)) == (
            m.address_add(base, offset)
        )

    def test_carries_borrow_in_base_128(self):
        assert m.address_add((0, 0x7E, 0, 0), (0, 2, 0, 0)) == (1, 0, 0, 0)
        assert address_sub((1, 0, 0, 0), (0, 0x7E, 0, 0)) == (0, 2, 0, 0)
        assert address_sub((0, 1, 0, 0), (0, 0, 0x7F, 0)) == (0, 0, 1, 0)

    def test_negative_result_is_refused(self):
        with pytest.raises(ValueError):
            address_sub((0, 0, 0, 0), (0, 1, 0, 0))

    def test_out_of_range_bytes_are_refused(self):
        with pytest.raises(ValueError):
            address_sub((0, 0, 0, 0x80), (0, 0, 0, 0))
        with pytest.raises(ValueError):
            address_sub((0, 0, 0), (0, 0, 0, 0))


class TestValidateRecord:
    @pytest.mark.parametrize("kind", layouts.KINDS)
    def test_accepts_a_whole_record(self, kind):
        body = record_for(kind)
        assert validate_record(body, kind) == body

    def test_unknown_kind_is_refused(self):
        with pytest.raises(ValueError, match="unknown"):
            validate_record(b"", "nope")

    def test_wrong_width_is_refused(self):
        with pytest.raises(ValueError, match="948"):
            validate_record(record_for("patch")[:-1], "patch")

    def test_high_bit_is_refused(self):
        body = bytearray(record_for("patch"))
        body[100] = 0x80
        with pytest.raises(ValueError, match="seven-bit"):
            validate_record(bytes(body), "patch")


class TestChecksumError:
    def test_parse_dt1_raises_the_named_subclass(self):
        frame = bytearray(dt1_frame((0x30, 0, 0, 0), b"\x01\x02"))
        frame[-2] ^= 1
        with pytest.raises(m.XvChecksumError, match="checksum mismatch"):
            m.parse_dt1(bytes(frame))
        # And it is still a ValueError for existing callers.
        with pytest.raises(ValueError):
            m.parse_dt1(bytes(frame))


class TestAssemblyHappyPaths:
    def test_128_patch_records_in_order(self):
        frames = []
        for number in range(1, 129):
            frames.extend(
                frames_for_record("patch", m.user_patch_address(number), seed=number)
            )
        result = assemble(inputs(frames))
        assert [record.slot for record in result.records] == list(range(1, 129))
        assert all(record.area_label == "USER" for record in result.records)
        assert result.issues == ()
        assert all(
            record.body == record_for("patch", seed=record.slot)
            for record in result.records
        )

    def test_repeated_slot_gives_two_records(self):
        base = m.user_patch_address(3)
        frames = frames_for_record("patch", base, seed=1) + frames_for_record(
            "patch", base, seed=2
        )
        result = assemble(inputs(frames))
        assert [record.body for record in result.records] == [
            record_for("patch", seed=1),
            record_for("patch", seed=2),
        ]
        assert result.issues == ()

    def test_interleaved_records_assemble(self):
        first = frames_for_record("patch", m.user_patch_address(1), seed=1)
        second = frames_for_record("patch", m.user_patch_address(2), seed=2)
        frames = [frame for pair in zip(first, second, strict=True) for frame in pair]
        result = assemble(inputs(frames))
        assert [record.slot for record in result.records] == [1, 2]
        assert result.records[0].body == record_for("patch", seed=1)
        assert result.records[1].body == record_for("patch", seed=2)

    def test_rhythm_and_performance_slots(self):
        rhythm = assemble(
            inputs(frames_for_record("rhythm", m.user_rhythm_address(2), seed=5))
        )
        assert len(rhythm.records) == 1
        assert rhythm.records[0].kind == "rhythm"
        assert rhythm.records[0].slot == 2
        assert rhythm.records[0].area_label == "R-USER"
        assert rhythm.records[0].body == record_for("rhythm", seed=5)

        perf = assemble(
            inputs(
                frames_for_record("performance", m.user_performance_address(3), seed=6)
            )
        )
        assert perf.records[0].kind == "performance"
        assert perf.records[0].slot == 3
        assert perf.records[0].area_label == "P-USER"
        assert perf.records[0].body == record_for("performance", seed=6)

    def test_temporary_areas_are_slotless_records(self):
        patch = assemble(inputs(frames_for_record("patch", (0x1F, 0, 0, 0))))
        assert len(patch.records) == 1
        assert patch.records[0].slot is None
        assert patch.records[0].area_label == "temporary patch"

        perf = assemble(inputs(frames_for_record("performance", (0x10, 0, 0, 0))))
        assert perf.records[0].slot is None
        assert perf.records[0].area_label == "temporary performance"

    def test_provenance_comes_from_the_first_block(self):
        frames = frames_for_record("patch", m.user_patch_address(4))
        result = assemble(inputs(frames, segment="seg-a", start=40))
        assert result.records[0].first_ordinal == 40
        assert result.records[0].segment == "seg-a"
        assert result.records[0].device_byte == 0x10


class TestAssemblyIssues:
    def test_missing_tone_is_an_incomplete_issue_and_later_records_survive(self):
        bad = frames_for_record("patch", m.user_patch_address(1), seed=1)
        # Drop Tone 3 (block index 7).
        bad = bad[:7] + bad[8:]
        good = frames_for_record("patch", m.user_patch_address(2), seed=2)
        result = assemble(inputs(bad + good))
        assert [record.slot for record in result.records] == [2]
        assert categories(result) == ["incomplete"]
        assert "Tone3" in result.issues[0].detail

    def test_duplicate_block_closes_the_earlier_partial(self):
        first = frames_for_record("patch", m.user_patch_address(1), seed=1)
        second = frames_for_record("patch", m.user_patch_address(1), seed=2)
        # The first Common arrives twice; the second starts the record
        # that actually completes.
        frames = [first[0], *second]
        result = assemble(inputs(frames))
        assert [record.body for record in result.records] == [
            record_for("patch", seed=2)
        ]
        assert categories(result) == ["incomplete"]
        assert "duplicate" in result.issues[0].detail

    def test_off_boundary_address_is_a_block_issue(self):
        stray = dt1_frame((0x30, 0, 1, 0), bytes(10))
        good = frames_for_record("patch", m.user_patch_address(1), seed=3)
        result = assemble(inputs([stray, *good]))
        assert categories(result) == ["block"]
        assert "not a block start" in result.issues[0].detail
        assert len(result.records) == 1

    def test_wrong_size_is_a_block_issue(self):
        stray = dt1_frame((0x30, 0, 0, 0), bytes(10))
        good = frames_for_record("patch", m.user_patch_address(1), seed=4)
        result = assemble(inputs([stray, *good]))
        assert categories(result) == ["block"]
        assert "expected 79" in result.issues[0].detail
        assert result.records[0].body == record_for("patch", seed=4)

    def test_bad_checksum_is_a_named_issue(self):
        frame = bytearray(dt1_frame((0x30, 0, 0, 0), bytes(79)))
        frame[-2] ^= 1
        good = frames_for_record("patch", m.user_patch_address(1), seed=5)
        result = assemble(inputs([bytes(frame), *good]))
        assert categories(result) == ["checksum"]
        assert len(result.records) == 1

    def test_mixed_device_byte_closes_the_partial(self):
        base = m.user_patch_address(1)
        frames = frames_for_record("patch", base, seed=1, device=0x10)
        # The last block arrives from another device byte.
        tone4 = dt1_frame(
            m.address_add(base, layouts.LAYOUTS["patch"].blocks[8].offset),
            frames[8][6:-2][4:],
            device=0x11,
        )
        good = frames_for_record("patch", m.user_patch_address(2), seed=2)
        result = assemble(inputs([*frames[:8], tone4, *good]))
        assert [record.slot for record in result.records] == [2]
        assert categories(result) == ["incomplete", "incomplete"]
        assert "device" in result.issues[0].detail

    def test_leftover_partial_at_end_of_stream(self):
        frames = frames_for_record("patch", m.user_patch_address(1))[:3]
        result = assemble(inputs(frames))
        assert result.records == ()
        assert categories(result) == ["incomplete"]
        assert "Tone1" in result.issues[0].detail


class TestClassification:
    @pytest.mark.parametrize("length", range(7, 12))
    def test_short_xv_dt1_is_a_named_issue(self, length):
        frame = bytes((0xF0, 0x41, 0x10, 0x00, 0x10, 0x12))
        frame += bytes(length - 7) + b"\xf7"
        good = frames_for_record("patch", m.user_patch_address(1), seed=8)
        result = assemble(inputs([frame, *good]))
        assert result.foreign == 0
        assert categories(result) == ["malformed"]
        assert result.issues[0].location == "frame 0"
        assert f"{length} bytes" in result.issues[0].detail
        assert "at least 12" in result.issues[0].detail
        assert "truncated" in result.issues[0].detail
        assert result.records[0].body == record_for("patch", seed=8)

    def test_short_foreign_frames_remain_foreign(self):
        frames = [
            b"\xf0\x7e\x10\x00\x10\x12\xf7",
            b"\xf0\x41\x10\x00\x10\xf7",
            b"\x01\x41\x10\x00\x10\x12\xf7",
        ]
        result = assemble(inputs(frames))
        assert result.foreign == len(frames)
        assert result.issues == ()

    def test_a_one_byte_model_is_not_read_as_two(self):
        # The JV-1080's model is 6A and the 12 after it is the command.
        frame = jv_dt1_frame((0x11, 0, 0, 0), bytes(4))
        assert roland_model(frame) == b"\x6a"
        result = assemble(inputs([frame]))
        assert result.other_roland == 1
        assert result.records == ()
        assert categories(result) == ["unsupported"]
        detail = result.issues[0].detail
        assert "model 6A" in detail and "6A 12" not in detail
        assert "JV-1080 Owner's Manual p. 149" in detail

    def test_the_xv_model_is_still_two_bytes(self):
        frame = dt1_frame((0x30, 0, 0, 0), bytes(4))
        assert roland_model(frame) == b"\x00\x10"

    def test_every_frame_of_one_model_is_one_issue(self):
        frames = [jv_dt1_frame((0x11, n, 0, 0), bytes(4)) for n in range(5)]
        result = assemble(inputs(frames))
        assert result.other_roland == 5
        assert len(result.issues) == 1
        assert result.issues[0].detail.startswith("5 frame(s) of Roland model 6A")
        assert result.issues[0].location == "frame 0"

    def test_two_foreign_models_are_two_issues(self):
        frames = [
            jv_dt1_frame((0x11, 0, 0, 0), bytes(4)),
            dt1_frame((0x30, 0, 0, 0), bytes(4), model=(0, 0x6B)),
        ]
        result = assemble(inputs(frames))
        assert result.other_roland == 2
        assert [i.detail.split(" of ")[1][:12] for i in result.issues] == [
            "Roland model",
            "Roland model",
        ]

    def test_other_roland_two_byte_model(self):
        frame = dt1_frame((0x30, 0, 0, 0), bytes(4), model=(0, 0x6B))
        result = assemble(inputs([frame]))
        assert result.other_roland == 1
        assert "00 6B" in result.issues[0].detail

    def test_non_dt1_xv_frame_is_other_xv(self):
        frame = m.rq1((0x30, 0, 0, 0), m.size_bytes(79))
        result = assemble(inputs([frame]))
        assert result.other_xv == 1
        assert result.issues == ()

    def test_dt1_outside_the_record_areas_is_other_xv(self):
        frame = dt1_frame(m.ADDR_SETUP, bytes(15))
        result = assemble(inputs([frame]))
        assert result.other_xv == 1
        assert result.issues == ()

    def test_foreign_and_malformed_are_counted(self):
        foreign = bytes((0xF0, 0x7E, 0x10, 0x06, 0x01, 0xF7))
        malformed = b"\x01\x02\x03"
        result = assemble(inputs([foreign, malformed]))
        assert result.foreign == 2
        assert result.issues == ()

    def test_wrong_slot_arithmetic_dt1_is_not_slot_ones_block(self):
        # A DT1 whose block selector sits in the slot byte must not
        # be mistaken for slot 1's Tone 3: that address is slot 37's
        # Common, and 137 bytes is the wrong size for it, so it is a
        # named block issue and a following good record still
        # assembles into slot 1.
        stray = dt1_frame((0x30, 0x24, 0, 0), bytes(137))
        good = frames_for_record("patch", m.user_patch_address(1), seed=7)
        result = assemble(inputs([stray, *good]))
        assert [record.slot for record in result.records] == [1]
        assert result.records[0].body == record_for("patch", seed=7)
        assert all(issue.category == "block" for issue in result.issues)
        assert result.issues
