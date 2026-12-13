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

"""The device-only JV conversion sweep, against a hand-written fake.

Every patch name here is invented, and the fake device's converted
bodies are its own invention: the patch's name in the first twelve
bytes and zeros after that. A passing test says the sweep's
bookkeeping agrees with the fake; it says nothing about a unit.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

import pytest

from rxved_fixtures import jv_patch_frames
from xv import jv, messages
from xv.bridge import DEFAULT_TIMEOUT, DeviceError
from xv.jvconvert import JV_PACE, convert
from xv.records import FrameInput

_Address = tuple[int, int, int, int]

#: The edit buffer the fake starts with: an invented name and a
#: deterministic seven-bit tail, at the full 948-byte patch width.
_ORIGINAL: bytes = b"Original    " + bytes(
    (offset * 7 + 3) % 128 for offset in range(948 - 12)
)


def _patch(
    name: str,
    *,
    slot: int = 0,
    wave_groups: tuple[int, int, int, int] = (0, 0, 0, 0),
) -> jv.JvPatch:
    """One invented JV patch, assembled from its five frames."""
    frames = jv_patch_frames((0x11, slot, 0, 0), name, wave_groups=wave_groups)
    assembly = jv.assemble(
        [
            FrameInput(frame=frame, location=f"frame {index}", ordinal=index)
            for index, frame in enumerate(frames, 1)
        ]
    )
    assert assembly.issues == ()
    assert len(assembly.patches) == 1
    return assembly.patches[0]


def _three_patches() -> tuple[jv.JvPatch, jv.JvPatch, jv.JvPatch]:
    return (
        _patch("Quartz Pot", slot=0),
        _patch("Moss Lantern", slot=1),
        _patch("Tin Orchard", slot=2),
    )


class _FakeDevice:
    """Records its calls in order and holds an edit buffer.

    ``convert_jv_patch`` overwrites the buffer with a 948-byte body
    whose first twelve bytes are the patch's name (or a wrong name for
    the ``wrong_name_for`` ordinal); ``load_temporary_patch`` puts the
    given body back. Failures are injected by convert ordinal, by the
    first (snapshot) read, or on the restore load.
    """

    def __init__(
        self,
        *,
        fail_convert: dict[int, BaseException] | None = None,
        fail_snapshot: BaseException | None = None,
        fail_load: BaseException | None = None,
        load_mismatch: list[str] | None = None,
        wrong_name_for: int | None = None,
        on_convert: Callable[[int], None] | None = None,
    ) -> None:
        self.buffer = bytearray(_ORIGINAL)
        self.calls: list[tuple[str, object]] = []
        self._fail_convert = fail_convert or {}
        self._fail_snapshot = fail_snapshot
        self._fail_load = fail_load
        self._load_mismatch = load_mismatch or []
        self._wrong_name_for = wrong_name_for
        self._on_convert = on_convert
        self._read_count = 0
        self._convert_count = 0

    def kinds(self) -> list[str]:
        return [kind for kind, _detail in self.calls]

    def converted_names(self) -> list[object]:
        return [detail for kind, detail in self.calls if kind == "convert"]

    def read_record(
        self,
        kind: str,
        base: _Address,
        *,
        timeout: float,
        lock: object = None,
    ) -> bytes:
        self.calls.append(("read", (kind, tuple(base), timeout, lock)))
        ordinal = self._read_count
        self._read_count += 1
        if ordinal == 0 and self._fail_snapshot is not None:
            raise self._fail_snapshot
        return bytes(self.buffer)

    def convert_jv_patch(
        self,
        patch: jv.JvPatch,
        *,
        timeout: float,
        lock: object = None,
    ) -> bytes:
        ordinal = self._convert_count
        self._convert_count += 1
        self.calls.append(("convert", patch.name))
        if self._on_convert is not None:
            self._on_convert(ordinal)
        failure = self._fail_convert.get(ordinal)
        if failure is not None:
            raise failure
        body = bytearray(948)
        if ordinal == self._wrong_name_for:
            body[:12] = b"Wrong Name  "
        else:
            body[:12] = bytes(patch.name_bytes)
        self.buffer = bytearray(body)
        return bytes(body)

    def load_temporary_patch(
        self,
        body: bytes,
        *,
        verify: bool = True,
        timeout: float | None = None,
    ) -> list[str]:
        self.calls.append(("load", bytes(body)))
        if self._fail_load is not None:
            raise self._fail_load
        self.buffer = bytearray(body)
        return list(self._load_mismatch)


class TestConvertSuccess:
    def test_three_patches_convert_in_order_and_the_buffer_is_restored(
        self,
    ) -> None:
        patches = _three_patches()
        device = _FakeDevice()
        outcome = convert(device, patches)

        assert JV_PACE == 0.1
        assert [record.index for record in outcome.records] == [0, 1, 2]
        assert [record.patch for record in outcome.records] == list(patches)
        for record in outcome.records:
            assert len(record.body) == 948
            assert record.body[:12] == bytes(record.patch.name_bytes)
            assert record.body[12:] == bytes(948 - 12)
            assert record.non_internal == ()
        assert outcome.failures == ()
        assert outcome.unattempted == ()
        assert not outcome.cancelled
        assert outcome.planned == 3
        assert outcome.attempted == 3
        assert not outcome.stopped_by_timeout
        assert outcome.snapshot_error == ""
        assert outcome.restored is True
        assert outcome.restore_detail == ""
        assert bytes(device.buffer) == _ORIGINAL

        # The snapshot read comes first; the restore's load and its
        # read-back come last.
        assert device.kinds() == [
            "read",
            "convert",
            "convert",
            "convert",
            "load",
            "read",
        ]
        assert device.calls[0][1] == (
            "patch",
            messages.temporary_patch_address(),
            DEFAULT_TIMEOUT,
            None,
        )
        assert device.calls[-1][1] == (
            "patch",
            messages.temporary_patch_address(),
            DEFAULT_TIMEOUT,
            None,
        )
        assert device.calls[4][1] == _ORIGINAL

    def test_a_name_mismatch_fails_one_patch_and_the_sweep_continues(
        self,
    ) -> None:
        patches = _three_patches()
        device = _FakeDevice(wrong_name_for=1)
        outcome = convert(device, patches)

        assert [record.index for record in outcome.records] == [0, 2]
        assert len(outcome.failures) == 1
        failure = outcome.failures[0]
        assert failure.index == 1
        assert failure.patch == patches[1]
        assert "the unit did not take this patch" in failure.reason
        assert "'Wrong Name'" in failure.reason
        assert "'Moss Lantern'" in failure.reason
        assert outcome.attempted == 3
        assert outcome.unattempted == ()
        assert not outcome.stopped_by_timeout
        assert outcome.restored is True
        assert device.converted_names() == [patch.name for patch in patches]
        assert bytes(device.buffer) == _ORIGINAL


class TestConvertFailures:
    def test_a_timeout_stops_the_sweep_and_leaves_the_rest_unattempted(
        self,
    ) -> None:
        patches = (*_three_patches(), _patch("Fern Circuit", slot=3))
        device = _FakeDevice(
            fail_convert={1: TimeoutError("silent on the second patch")}
        )
        outcome = convert(device, patches)

        assert [record.index for record in outcome.records] == [0]
        assert [failure.index for failure in outcome.failures] == [1]
        assert outcome.failures[0].reason == "silent on the second patch"
        assert outcome.stopped_by_timeout
        assert outcome.unattempted == (2, 3)
        assert outcome.planned == 4
        assert outcome.attempted == 2
        assert not outcome.cancelled
        assert outcome.restored is True
        assert device.converted_names() == ["Quartz Pot", "Moss Lantern"]
        assert device.kinds() == ["read", "convert", "convert", "load", "read"]
        assert bytes(device.buffer) == _ORIGINAL

    def test_a_device_error_fails_one_patch_and_the_sweep_continues(
        self,
    ) -> None:
        patches = _three_patches()
        device = _FakeDevice(fail_convert={1: DeviceError("invented short block")})
        outcome = convert(device, patches)

        assert [record.index for record in outcome.records] == [0, 2]
        assert [failure.index for failure in outcome.failures] == [1]
        assert outcome.failures[0].reason == "invented short block"
        assert not outcome.stopped_by_timeout
        assert outcome.unattempted == ()
        assert outcome.attempted == 3
        assert outcome.restored is True
        assert bytes(device.buffer) == _ORIGINAL


class TestConvertCancellationAndSnapshot:
    def test_cancel_before_the_start_attempts_nothing_and_restores_nothing(
        self,
    ) -> None:
        patches = _three_patches()
        event = threading.Event()
        event.set()
        device = _FakeDevice()
        outcome = convert(device, patches, cancel=event)

        assert outcome.cancelled
        assert outcome.attempted == 0
        assert outcome.planned == 3
        assert outcome.records == ()
        assert outcome.failures == ()
        assert outcome.unattempted == (0, 1, 2)
        assert outcome.restored is None
        assert outcome.restore_detail == ""
        assert outcome.snapshot_error == ""
        # The snapshot read happens; no conversion and no restore load.
        assert device.kinds() == ["read"]
        assert bytes(device.buffer) == _ORIGINAL

    def test_cancel_during_the_first_conversion_discards_that_result(
        self,
    ) -> None:
        patches = _three_patches()
        event = threading.Event()

        def cancel_first(ordinal: int) -> None:
            if ordinal == 0:
                event.set()

        device = _FakeDevice(on_convert=cancel_first)
        outcome = convert(device, patches, cancel=event)

        assert outcome.cancelled
        assert outcome.attempted == 1
        assert outcome.records == ()
        assert outcome.failures == ()
        assert outcome.unattempted == (1, 2)
        assert outcome.restored is True
        assert device.kinds() == ["read", "convert", "load", "read"]
        assert bytes(device.buffer) == _ORIGINAL

    def test_a_snapshot_timeout_sends_nothing(self) -> None:
        patches = _three_patches()
        device = _FakeDevice(fail_snapshot=TimeoutError("silent on the snapshot read"))
        outcome = convert(device, patches)

        assert outcome.records == ()
        assert outcome.failures == ()
        assert outcome.unattempted == (0, 1, 2)
        assert outcome.attempted == 0
        assert outcome.planned == 3
        assert not outcome.cancelled
        assert not outcome.stopped_by_timeout
        assert outcome.snapshot_error == "silent on the snapshot read"
        assert outcome.restored is None
        assert outcome.restore_detail == ""
        assert device.kinds() == ["read"]
        assert bytes(device.buffer) == _ORIGINAL


class TestConvertRestore:
    def test_a_restore_failure_is_reported_and_the_records_stand(self) -> None:
        patches = _three_patches()[:2]
        device = _FakeDevice(fail_load=TimeoutError("silent on the restore load"))
        outcome = convert(device, patches)

        assert [record.index for record in outcome.records] == [0, 1]
        assert outcome.restored is False
        assert outcome.restore_detail == "silent on the restore load"
        assert device.kinds() == ["read", "convert", "convert", "load"]
        # The load never landed, so the last converted patch is still
        # sitting in the buffer the user had been editing.
        assert bytes(device.buffer) != _ORIGINAL

    def test_a_restore_mismatch_is_reported_as_not_restored(self) -> None:
        patches = _three_patches()[:2]
        device = _FakeDevice(load_mismatch=["tone 2"])
        outcome = convert(device, patches)

        assert [record.index for record in outcome.records] == [0, 1]
        assert outcome.restored is False
        assert "tone 2" in outcome.restore_detail
        assert device.kinds() == [
            "read",
            "convert",
            "convert",
            "load",
            "read",
        ]
        assert bytes(device.buffer) == _ORIGINAL


class TestConvertProgressNonInternalAndInterrupt:
    def test_progress_is_called_once_per_attempted_patch(self) -> None:
        patches = _three_patches()
        device = _FakeDevice(fail_convert={1: DeviceError("invented short block")})
        seen: list[tuple[jv.JvPatch, int, int, int, int]] = []

        def progress(
            patch: jv.JvPatch,
            attempted: int,
            planned: int,
            failures: int,
            unattempted: int,
        ) -> None:
            seen.append((patch, attempted, planned, failures, unattempted))

        outcome = convert(device, patches, progress=progress)

        assert outcome.attempted == 3
        assert seen == [
            (patches[0], 1, 3, 0, 0),
            (patches[1], 2, 3, 0, 0),
            (patches[2], 3, 3, 1, 0),
        ]

    def test_non_internal_tones_are_propagated(self) -> None:
        patch = _patch("Tin Orchard", slot=0, wave_groups=(0, 1, 0, 0))
        device = _FakeDevice()
        outcome = convert(device, (patch,))

        assert len(outcome.records) == 1
        assert outcome.records[0].non_internal == (2,)
        assert outcome.records[0].patch == patch
        assert outcome.restored is True

    def test_a_keyboard_interrupt_still_restores_the_snapshot(self) -> None:
        patches = _three_patches()
        device = _FakeDevice(fail_convert={1: KeyboardInterrupt()})

        with pytest.raises(KeyboardInterrupt):
            convert(device, patches)

        assert device.kinds() == ["read", "convert", "convert", "load", "read"]
        assert bytes(device.buffer) == _ORIGINAL
