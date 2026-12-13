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

"""JV-1080 frame recognition, patch assembly and conversion frames.

On invented bytes only.
"""

import pytest

from rxved_fixtures import dt1_frame, jv_dt1_frame, jv_patch_frames
from xv import jv, messages
from xv.jv import (
    CONVERSION_ADDRESSES,
    PATCH_BLOCKS,
    JvPatch,
    assemble,
    check_conversion_frames,
    conversion_frames,
    is_jv_frame,
    jv_frame,
    non_internal_tones,
)
from xv.records import FrameInput


def inputs(frames, *, start=0):
    return [
        FrameInput(bytes(frame), f"frame {index}", start + index)
        for index, frame in enumerate(frames)
    ]


def categories(result):
    return [issue.category for issue in result.issues]


def one_patch(frames):
    result = assemble(inputs(frames))
    assert result.issues == ()
    assert len(result.patches) == 1
    return result.patches[0]


def corrupt_checksum(frame):
    return frame[:-2] + bytes((frame[-2] ^ 0x01,)) + frame[-1:]


class TestManualVector:
    def test_om_p150_worked_example(self):
        frame = jv_frame((0x01, 0x00, 0x00, 0x28), (0x06,), device=0x10)
        assert frame == bytes.fromhex("F041106A120100002806" + "51F7")


class TestIsJvFrame:
    def test_recognises_jv_and_rejects_xv(self):
        assert is_jv_frame(jv_frame((0x01, 0, 0, 0), (0x00,)))
        assert not is_jv_frame(dt1_frame((0x01, 0, 0, 0), b"\x00"))
        assert not is_jv_frame(b"\xf0\x41\x10\x6a")
        assert not is_jv_frame(b"not sysex at all, honestly")

    def test_patch_table_totals(self):
        assert sum(size for _, size, _ in PATCH_BLOCKS) == jv.PATCH_SIZE == 588


class TestAssembleUserPatches:
    def test_two_user_patches(self):
        first_frames = jv_patch_frames((0x11, 0, 0, 0), "Moss Lantern")
        second_frames = jv_patch_frames((0x11, 5, 0, 0), "Tin Orchard")
        result = assemble(inputs(first_frames + second_frames))
        assert result.issues == ()
        assert result.frames == 10
        assert [patch.slot for patch in result.patches] == [1, 6]
        assert [patch.area_label for patch in result.patches] == ["JV USER"] * 2
        assert [patch.name for patch in result.patches] == [
            "Moss Lantern",
            "Tin Orchard",
        ]
        for patch, frames in zip(
            result.patches, (first_frames, second_frames), strict=True
        ):
            assert len(patch.body()) == 588
            assert patch.body() == b"".join(frame[9:-2] for frame in frames)
            assert patch.blocks == tuple(frame[9:-2] for frame in frames)
            assert patch.name_bytes == patch.blocks[0][:12]

    def test_temporary_patch(self):
        frames = jv_patch_frames((0x03, 0, 0, 0), "Moss Lantern")
        result = assemble(inputs(frames))
        assert result.issues == ()
        (patch,) = result.patches
        assert patch.slot is None
        assert patch.area_label == "JV TEMP"
        assert patch.name == "Moss Lantern"


class TestIncompleteAndBadBlocks:
    def test_missing_tone_4(self):
        frames = jv_patch_frames((0x11, 0, 0, 0), "Moss Lantern")[:4]
        result = assemble(inputs(frames))
        assert result.patches == ()
        assert categories(result) == ["incomplete"]
        assert "tone 4" in result.issues[0].detail

    def test_wrong_block_size(self):
        frame = jv_dt1_frame((0x11, 0, 0x10, 0), b"\x01\x00\x00\x00")
        result = assemble(inputs([frame]))
        assert result.patches == ()
        assert categories(result) == ["block"]
        detail = result.issues[0].detail
        assert "129" in detail
        assert "4" in detail

    def test_bad_checksum(self):
        frame = jv_patch_frames((0x11, 0, 0, 0), "Moss Lantern")[0]
        result = assemble(inputs([corrupt_checksum(frame)]))
        assert result.patches == ()
        assert categories(result) == ["checksum"]
        assert result.frames == 1

    def test_mixed_device_byte_closes_partial(self):
        frames = jv_patch_frames((0x11, 0, 0, 0), "Moss Lantern")
        other_device = jv_patch_frames((0x11, 0, 0, 0), "Moss Lantern", device=0x11)
        result = assemble(inputs([frames[0], frames[1], other_device[2]]))
        assert result.patches == ()
        assert "incomplete" in categories(result)
        assert any("tone 2" in issue.detail for issue in result.issues)
        assert any("mixed device" in issue.detail for issue in result.issues)

    def test_duplicate_block_closes_partial_and_rest_starts_fresh(self):
        frames = jv_patch_frames((0x11, 0, 0, 0), "Moss Lantern")
        result = assemble(inputs([frames[0], frames[0], *frames[1:]]))
        assert categories(result) == ["incomplete"]
        assert "common" in result.issues[0].detail
        (patch,) = result.patches
        assert patch.name == "Moss Lantern"
        assert patch.first_ordinal == 1


class TestOtherAreas:
    def test_performance_rhythm_system_counted_distinct(self):
        frames = []
        for second in (0x00, 0x01, 0x02):
            frames.append(jv_dt1_frame((0x10, second, 0x00, 0), b"\x00\x00"))
        # A second frame for the first performance counts once more.
        frames.append(jv_dt1_frame((0x10, 0x00, 0x10, 0), b"\x00\x00"))
        for second in (0x40, 0x41):
            frames.append(jv_dt1_frame((0x10, second, 0x00, 0), b"\x00\x00"))
        frames.append(jv_dt1_frame((0x00, 0x00, 0x00, 0), b"\x00\x00"))
        result = assemble(inputs(frames))
        assert result.patches == ()
        assert result.issues == ()
        assert result.other == (("performance", 3), ("rhythm", 2), ("system", 1))
        assert result.frames == len(frames)

    def test_xv_frame_is_ignored_and_not_counted(self):
        frames = jv_patch_frames((0x11, 0, 0, 0), "Moss Lantern")
        xv_frame = dt1_frame((0x30, 0, 0, 0), bytes(72))
        result = assemble(inputs([xv_frame, *frames]))
        assert [patch.name for patch in result.patches] == ["Moss Lantern"]
        assert result.issues == ()
        assert result.frames == 5
        assert result.other == ()


class TestConversionFrames:
    def test_jv2080_common_is_preserved(self):
        frames = jv_patch_frames((0x11, 0, 0, 0), "Moss Lantern")
        frames[0] = jv_dt1_frame((0x11, 0, 0, 0), frames[0][9:-2] + b"\x01\x16")
        patch = one_patch(frames)
        assert patch.variant == "JV-2080-compatible"
        assert len(patch.body()) == 590
        output = conversion_frames(patch, device=0x10)
        assert output[0][9:-2] == frames[0][9:-2]
        assert tuple(output[0][5:9]) == CONVERSION_ADDRESSES[0]

    @pytest.mark.parametrize("size", [71, 73, 75])
    def test_common_other_sizes_refused(self, size):
        frame = jv_dt1_frame((0x11, 0, 0, 0), bytes(size))
        assert categories(assemble(inputs([frame]))) == ["block"]

    def test_importer_reports_compatible_variant(self, tmp_path):
        from xv import importer

        frames = jv_patch_frames((0x11, 0, 0, 0), "Moss Lantern")
        frames[0] = jv_dt1_frame((0x11, 0, 0, 0), frames[0][9:-2] + b"\x01\x16")
        path = tmp_path / "source.syx"
        path.write_bytes(b"".join(frames))
        source = importer.read_import(str(path))
        assert len(source.jv_patches) == 1
        assert "JV-2080-compatible" in source.issues[0].detail

    def test_frames_address_blocks_device_and_checksum(self):
        patch = one_patch(jv_patch_frames((0x11, 3, 0, 0), "Tin Orchard"))
        frames = conversion_frames(patch, device=0x11)
        assert len(frames) == 5
        for index, frame in enumerate(frames):
            assert is_jv_frame(frame)
            assert frame[2] == 0x11
            assert frame[3] == 0x6A
            assert frame[4] == 0x12
            assert tuple(frame[5:9]) == CONVERSION_ADDRESSES[index]
            assert frame[5] != 0x11
            assert frame[9:-2] == patch.blocks[index]
            assert messages.checksum(frame[5:-2]) == frame[-2]
        check_conversion_frames(frames)

    def test_no_frame_ever_addresses_a_user_patch(self):
        patch = one_patch(jv_patch_frames((0x11, 0, 0, 0), "Moss Lantern"))
        for frame in conversion_frames(patch, device=0x10):
            assert frame[5] != 0x11

    def test_check_refuses_readdressing_to_user_memory(self):
        patch = one_patch(jv_patch_frames((0x11, 0, 0, 0), "Moss Lantern"))
        frames = list(conversion_frames(patch, device=0x10))
        frames[0] = jv_frame((0x11, 0, 0, 0), patch.blocks[0], device=0x10)
        with pytest.raises(ValueError, match="temporary"):
            check_conversion_frames(frames)

    def test_check_refuses_wrong_frame_counts(self):
        patch = one_patch(jv_patch_frames((0x11, 0, 0, 0), "Moss Lantern"))
        frames = conversion_frames(patch, device=0x10)
        with pytest.raises(ValueError, match="exactly 5"):
            check_conversion_frames(frames[:4])
        with pytest.raises(ValueError, match="exactly 5"):
            check_conversion_frames([*frames, frames[0]])

    def test_check_refuses_an_xv_model_frame(self):
        patch = one_patch(jv_patch_frames((0x11, 0, 0, 0), "Moss Lantern"))
        frames = list(conversion_frames(patch, device=0x10))
        frames[0] = dt1_frame(CONVERSION_ADDRESSES[0], patch.blocks[0])
        with pytest.raises(ValueError, match="not a JV DT1"):
            check_conversion_frames(frames)

    def test_check_refuses_a_bad_checksum(self):
        patch = one_patch(jv_patch_frames((0x11, 0, 0, 0), "Moss Lantern"))
        frames = list(conversion_frames(patch, device=0x10))
        frames[2] = corrupt_checksum(frames[2])
        with pytest.raises(ValueError, match="bad checksum"):
            check_conversion_frames(frames)


class TestNonInternalTones:
    def test_wave_groups(self):
        patch = one_patch(
            jv_patch_frames((0x11, 0, 0, 0), "Moss Lantern", wave_groups=(0, 1, 0, 2))
        )
        assert non_internal_tones(patch) == (2, 4)

    def test_switch_off_excludes_the_tone(self):
        patch = one_patch(
            jv_patch_frames(
                (0x11, 0, 0, 0),
                "Moss Lantern",
                wave_groups=(0, 1, 0, 2),
                tone_switches=(1, 0, 1, 1),
            )
        )
        assert non_internal_tones(patch) == (4,)


class TestJvPatchValidation:
    def test_blocks_are_validated(self):
        good = one_patch(jv_patch_frames((0x11, 0, 0, 0), "Moss Lantern"))
        fields = dict(
            slot=good.slot,
            area_label=good.area_label,
            device_byte=good.device_byte,
            first_location=good.first_location,
            first_ordinal=good.first_ordinal,
        )
        with pytest.raises(ValueError, match="not 4"):
            JvPatch(blocks=good.blocks[:4], **fields)
        short = (good.blocks[0], b"\x01\x00", *good.blocks[2:])
        with pytest.raises(ValueError, match="expected 129"):
            JvPatch(blocks=short, **fields)
        wide = (bytes((0x80,)) + good.blocks[0][1:], *good.blocks[1:])
        with pytest.raises(ValueError, match="seven-bit"):
            JvPatch(blocks=wide, **fields)
