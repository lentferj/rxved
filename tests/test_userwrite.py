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

"""Writing a load plan into the user banks: the device-only write sweep.

Every record here is invented bytes from ``rxved_fixtures`` under an
invented name, per CLAUDE.md, and the fake device below only records
what it is sent -- no port is opened by anything in this file.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

import pytest

import rxved_fixtures as fx
from xv import layouts, messages
from xv.bridge import DeviceError
from xv.importplan import Snapshot, SourceItem, Step, plan_whole
from xv.userwrite import write

_Address = tuple[int, int, int, int]

_NAMES = ("Quartz Pot", "Moss Lantern", "Tin Orchard", "Copper Harbor")


def _item(index: int) -> SourceItem:
    name = _NAMES[index]
    return SourceItem(
        kind="patch",
        body=fx.record_for("patch", name=name, seed=index + 1),
        name=name,
    )


def _steps(count: int) -> tuple[Step, ...]:
    return plan_whole([_item(index) for index in range(count)], "USER").writing


class _FakeDevice:
    """Records every write and its lock; can fail, mismatch or cancel.

    ``fail`` and ``mismatched`` are keyed by 0-based write ordinal. A
    failing write first reports ``blocks_before_fail`` blocks through
    ``on_progress``, so the confirmed count a failure carries is real.
    ``cancel_on`` is the write ordinal on which ``cancel`` is set,
    mid-write, the way a caller cancelling a sweep would land.
    """

    def __init__(
        self,
        *,
        fail: dict[int, BaseException] | None = None,
        mismatched: dict[int, list[str]] | None = None,
        cancel: threading.Event | None = None,
        cancel_on: int | None = None,
        blocks_before_fail: int = 0,
    ) -> None:
        self.calls: list[tuple[str, _Address, bytes]] = []
        self.locks: list[object] = []
        self._fail = fail or {}
        self._mismatched = mismatched or {}
        self._cancel = cancel
        self._cancel_on = cancel_on
        self._blocks_before_fail = blocks_before_fail

    def write_record_blocks(
        self,
        kind: str,
        base: _Address,
        body: bytes,
        *,
        on_progress: Callable[[int, int], None] | None = None,
        verify: bool = True,
        timeout: float | None = None,
        lock: object = None,
    ) -> list[str]:
        ordinal = len(self.calls)
        self.calls.append((kind, tuple(base), bytes(body)))
        self.locks.append(lock)
        if self._cancel is not None and ordinal == self._cancel_on:
            self._cancel.set()
        total = len(layouts.LAYOUTS[kind].blocks)
        failure = self._fail.get(ordinal)
        if failure is not None:
            if on_progress is not None:
                for done in range(1, self._blocks_before_fail + 1):
                    on_progress(done, total)
            raise failure
        if on_progress is not None:
            for done in range(1, total + 1):
                on_progress(done, total)
        return list(self._mismatched.get(ordinal, []))


class TestTheSweep:
    def test_three_patch_steps_all_land_in_slot_order(self) -> None:
        steps = _steps(3)
        device = _FakeDevice()
        outcome = write(device, steps)
        assert outcome.planned == 3
        assert outcome.attempted == 3
        assert [result.step.slot for result in outcome.written] == [1, 2, 3]
        assert [result.step for result in outcome.written] == list(steps)
        assert all(result.mismatched == () for result in outcome.written)
        assert outcome.failures == ()
        assert outcome.unattempted == ()
        assert not outcome.cancelled
        assert not outcome.interrupted
        assert not outcome.stopped_by_timeout
        assert outcome.clean
        assert device.calls == [
            (step.item.kind, step.base, step.body) for step in steps
        ]
        assert [call[1] for call in device.calls] == [
            messages.user_patch_address(slot) for slot in (1, 2, 3)
        ]

    def test_identical_and_refused_steps_never_reach_the_device(self) -> None:
        identical = _item(1)
        refused = SourceItem(kind="patch", body=b"\x00", name="Tin Orchard")
        plan = plan_whole(
            [_item(0), identical, refused],
            "USER",
            Snapshot(bodies={2: identical.body}),
        )
        assert [step.state for step in plan.steps] == ["write", "identical", "refused"]
        device = _FakeDevice()
        outcome = write(device, plan.steps)
        assert outcome.planned == 1
        assert outcome.attempted == 1
        assert [result.step.slot for result in outcome.written] == [1]
        assert outcome.failures == ()
        assert outcome.unattempted == ()
        assert outcome.clean
        assert device.calls == [
            (plan.steps[0].item.kind, plan.steps[0].base, plan.steps[0].body)
        ]

    def test_a_plan_with_no_write_steps_touches_nothing(self) -> None:
        item = _item(0)
        plan = plan_whole([item], "USER", Snapshot(bodies={1: item.body}))
        assert [step.state for step in plan.steps] == ["identical"]
        device = _FakeDevice()
        seen: list[tuple[Step, int, int, int]] = []
        outcome = write(device, plan.steps, progress=lambda *args: seen.append(args))
        assert outcome.planned == 0
        assert outcome.attempted == 0
        assert outcome.written == ()
        assert outcome.failures == ()
        assert outcome.unattempted == ()
        assert outcome.clean
        assert device.calls == []
        assert seen == []

    def test_mismatched_blocks_are_written_but_not_clean(self) -> None:
        device = _FakeDevice(mismatched={0: ["tone 2"]})
        outcome = write(device, _steps(1))
        assert outcome.attempted == 1
        assert outcome.failures == ()
        (result,) = outcome.written
        assert result.step.slot == 1
        assert result.mismatched == ("tone 2",)
        assert not outcome.clean

    def test_the_lock_is_the_same_object_the_device_receives(self) -> None:
        lock = threading.Lock()
        device = _FakeDevice()
        outcome = write(device, _steps(3), lock=lock)
        assert outcome.attempted == 3
        assert device.locks == [lock, lock, lock]
        assert all(received is lock for received in device.locks)

    def test_progress_is_called_once_per_write_with_increasing_counts(
        self,
    ) -> None:
        steps = _steps(3)
        device = _FakeDevice(fail={1: DeviceError("invented short block")})
        seen: list[tuple[int, int, int, int]] = []

        def progress(step: Step, attempted: int, planned: int, failures: int) -> None:
            seen.append((step.slot, attempted, planned, failures))

        outcome = write(device, steps, progress=progress)
        assert outcome.attempted == 3
        assert seen == [(1, 1, 3, 0), (2, 2, 3, 0), (3, 3, 3, 1)]


class TestWriteFailures:
    def test_a_timeout_stops_the_sweep_and_leaves_the_rest_unattempted(
        self,
    ) -> None:
        steps = _steps(4)
        reason = (
            "no reply: the unit may be absent, busy, on the wrong "
            "device ID, with Rx Exclusive off or on the wrong port"
        )
        device = _FakeDevice(fail={1: TimeoutError(reason)}, blocks_before_fail=2)
        outcome = write(device, steps)
        assert outcome.planned == 4
        assert outcome.attempted == 2
        assert [result.step.slot for result in outcome.written] == [1]
        (failure,) = outcome.failures
        assert failure.step == steps[1]
        assert failure.reason == reason
        assert failure.blocks_confirmed == 2
        assert outcome.stopped_by_timeout
        assert not outcome.cancelled
        assert not outcome.interrupted
        assert outcome.unattempted == steps[2:]
        assert len(device.calls) == 2
        assert not outcome.clean

    def test_a_device_error_fails_one_slot_and_the_sweep_continues(self) -> None:
        steps = _steps(4)
        device = _FakeDevice(fail={1: DeviceError("invented short block")})
        outcome = write(device, steps)
        assert outcome.planned == 4
        assert outcome.attempted == 4
        assert [result.step.slot for result in outcome.written] == [1, 3, 4]
        (failure,) = outcome.failures
        assert failure.step == steps[1]
        assert failure.reason == "invented short block"
        assert failure.blocks_confirmed == 0
        assert outcome.unattempted == ()
        assert not outcome.stopped_by_timeout
        assert not outcome.clean
        assert len(device.calls) == 4

    @pytest.mark.parametrize(
        "failure",
        [
            messages.XvChecksumError("invented bad checksum"),
            DeviceError("invented wrong reply"),
            OSError("invented port gone"),
        ],
    )
    def test_checksum_device_and_transport_failures_continue(
        self, failure: BaseException
    ) -> None:
        steps = _steps(3)
        device = _FakeDevice(fail={1: failure})
        outcome = write(device, steps)
        assert outcome.attempted == 3
        assert [result.step.slot for result in outcome.written] == [1, 3]
        (written_failure,) = outcome.failures
        assert written_failure.step == steps[1]
        assert written_failure.reason == str(failure)
        assert outcome.unattempted == ()

    def test_a_value_error_from_the_device_propagates(self) -> None:
        device = _FakeDevice(
            fail={0: ValueError("refusing to write: not a user-bank record base")}
        )
        with pytest.raises(ValueError, match="not a user-bank record base"):
            write(device, _steps(2))

    def test_an_interrupt_is_reported_not_raised(self) -> None:
        steps = _steps(4)
        device = _FakeDevice(fail={1: KeyboardInterrupt()}, blocks_before_fail=1)
        outcome = write(device, steps)
        assert outcome.interrupted
        assert not outcome.cancelled
        assert not outcome.stopped_by_timeout
        assert outcome.planned == 4
        assert outcome.attempted == 2
        assert [result.step.slot for result in outcome.written] == [1]
        (failure,) = outcome.failures
        assert failure.step == steps[1]
        assert failure.reason.startswith("interrupted")
        assert failure.blocks_confirmed == 1
        assert outcome.unattempted == steps[2:]
        assert not outcome.clean


class TestWriteCancellation:
    def test_cancel_before_the_first_write_attempts_nothing(self) -> None:
        steps = _steps(4)
        event = threading.Event()
        event.set()
        device = _FakeDevice()
        outcome = write(device, steps, cancel=event)
        assert outcome.planned == 4
        assert outcome.attempted == 0
        assert outcome.cancelled
        assert outcome.written == ()
        assert outcome.failures == ()
        assert outcome.unattempted == steps
        assert device.calls == []
        assert not outcome.clean

    def test_closing_before_the_first_write_attempts_nothing(self) -> None:
        steps = _steps(2)
        device = _FakeDevice()
        outcome = write(device, steps, closing=lambda: True)
        assert outcome.cancelled
        assert outcome.attempted == 0
        assert outcome.unattempted == steps
        assert device.calls == []

    def test_cancel_during_a_write_still_reports_that_write(self) -> None:
        steps = _steps(4)
        event = threading.Event()
        device = _FakeDevice(cancel=event, cancel_on=0)
        outcome = write(device, steps, cancel=event)
        assert outcome.cancelled
        assert outcome.attempted == 1
        # The first write was sent before the cancel landed; it cannot be
        # un-sent, so it is reported as written and the rest are left.
        assert [result.step.slot for result in outcome.written] == [1]
        assert outcome.failures == ()
        assert outcome.unattempted == steps[1:]
        assert len(device.calls) == 1
        assert not outcome.clean
