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

"""DemoBridge.convert_jv_patch: invented conversion, no wire, no ports."""

import pytest

from rxved_fixtures import jv_patch_frames
from rxved.demo import DemoBridge
from xv import jv, records
from xv import messages as m


def _jv_patch(name, base=(0x11, 0, 0, 0)):
    frames = jv_patch_frames(base, name)
    assembly = jv.assemble(
        [
            records.FrameInput(frame=f, location=f"frame {i}", ordinal=i)
            for i, f in enumerate(frames, 1)
        ]
    )
    assert assembly.issues == ()
    assert len(assembly.patches) == 1
    return assembly.patches[0]


def test_convert_jv_patch_returns_invented_patch_carrying_the_name():
    bridge = DemoBridge()
    patch = _jv_patch("Quartz Kettle")

    body = bridge.convert_jv_patch(patch)

    assert len(body) == 948
    assert all(byte <= 0x7F for byte in body)
    assert body[:12] == patch.name_bytes
    assert bridge.jv_conversions == [patch]
    temporary = m.temporary_patch_address()
    assert bridge.read_record("patch", temporary) == body
    assert ("patch", temporary) in bridge.record_writes


def test_convert_jv_patch_snapshot_convert_restore_round_trips():
    bridge = DemoBridge()
    patch = _jv_patch("Moss Lantern")
    temporary = m.temporary_patch_address()
    snapshot = bridge.read_record("patch", temporary)

    bridge.convert_jv_patch(patch)
    assert bridge.read_record("patch", temporary) != snapshot

    bridge.load_temporary_patch(snapshot)
    assert bridge.read_record("patch", temporary) == snapshot


def test_convert_jv_patch_fail_at_raises_without_recording():
    bridge = DemoBridge()
    bridge.jv_fail_at = {2: TimeoutError("silent")}
    patch = _jv_patch("Quartz Kettle", base=(0x11, 0, 0, 0))
    other = _jv_patch("Moss Lantern", base=(0x11, 1, 0, 0))

    first = bridge.convert_jv_patch(patch)
    assert len(first) == 948
    writes_after_first = list(bridge.record_writes)

    with pytest.raises(TimeoutError, match="silent"):
        bridge.convert_jv_patch(other)

    assert bridge.jv_conversions == [patch]
    assert bridge.record_writes == writes_after_first


def test_convert_jv_patch_two_patches_give_two_different_bodies():
    bridge = DemoBridge()
    first_patch = _jv_patch("Quartz Kettle", base=(0x11, 0, 0, 0))
    second_patch = _jv_patch("Moss Lantern", base=(0x11, 1, 0, 0))

    first = bridge.convert_jv_patch(first_patch)
    second = bridge.convert_jv_patch(second_patch)

    assert first != second
    assert first[:12] == first_patch.name_bytes
    assert second[:12] == second_patch.name_bytes
    assert bridge.jv_conversions == [first_patch, second_patch]
