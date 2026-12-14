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

"""Selection and the device-only capture sweep.

Every body here is invented, built by the fake device below at the
record width of its kind with an invented name and a deterministic
7-bit tail. A passing test says the synthetic pieces agree with each
other; it says nothing about a unit.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from types import TracebackType
from typing import Any

import pytest

from xv import banks, layouts
from xv import capture as cap
from xv import messages as m
from xv.bridge import DEFAULT_TIMEOUT, DeviceError

_Address = tuple[int, int, int, int]
_Hook = Callable[[int, str, _Address], None]
_NameHook = Callable[[int, str, int], None]


def _body(kind: str, base: _Address) -> bytes:
    """A deterministic invented record: invented name, varied 7-bit tail."""
    total = layouts.LAYOUTS[kind].total
    number = base[1] // 0x10 + 1 if kind == "rhythm" else base[1] + 1
    name = f"Invented{number:03d}".encode("ascii").ljust(12, b" ")
    tail = bytes((base[0] + number + offset) & 0x7F for offset in range(total - 12))
    return name + tail


class _TrackingLock:
    """A lock that counts its own enters and exits, on the entering thread."""

    def __init__(self) -> None:
        self.enters = 0
        self.exits = 0
        self.thread_ids: list[int] = []
        self._held = threading.Lock()

    def __enter__(self) -> _TrackingLock:
        self.enters += 1
        self.thread_ids.append(threading.get_ident())
        self._held.acquire()
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> bool:
        self.exits += 1
        self._held.release()
        return False


class _FakeDevice:
    """Records every read, its thread and its lock; can fail or hook a read.

    ``fail`` is keyed by 0-based read ordinal. A failing read first
    builds a partial body (recorded in ``partial_bodies``) and then
    raises, which is as much of a partial read as a bridge that raises
    instead of returning can show a caller. Any other device method
    capture might reach for -- a select, a write, or an attribute it
    does not have -- is recorded in ``forbidden``.
    """

    def __init__(
        self,
        *,
        fail: dict[int, BaseException] | None = None,
        hook: _Hook | None = None,
    ) -> None:
        self.forbidden: list[str] = []
        self.calls: list[tuple[str, _Address, float, Any]] = []
        self.call_names: list[str] = []
        self.thread_ids: list[int] = []
        self.partial_bodies: list[bytes] = []
        self._fail = fail or {}
        self._hook = hook

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        forbidden = self.__dict__.setdefault("forbidden", [])
        forbidden.append(f"attribute:{name}")

        def _forbidden(*_args: Any, **_kwargs: Any) -> Any:
            forbidden.append(f"call:{name}")
            raise AssertionError(f"capture must not use device.{name}")

        return _forbidden

    def select(self, *_args: Any, **_kwargs: Any) -> None:
        self.forbidden.append("select")

    def write_part_param(self, *_args: Any, **_kwargs: Any) -> None:
        self.forbidden.append("write_part_param")

    def write_record(self, *_args: Any, **_kwargs: Any) -> None:
        self.forbidden.append("write_record")

    def scan_bank(self, *_args: Any, **_kwargs: Any) -> None:
        self.forbidden.append("scan_bank")

    def read_record(
        self, kind: str, base: _Address, *, timeout: float, lock: Any
    ) -> bytes:
        ordinal = len(self.calls)
        self.calls.append((kind, tuple(base), timeout, lock))
        self.call_names.append("read_record")
        self.thread_ids.append(threading.get_ident())
        if lock is None:
            return self._read(ordinal, kind, tuple(base))
        with lock:
            return self._read(ordinal, kind, tuple(base))

    def _read(self, ordinal: int, kind: str, base: _Address) -> bytes:
        if self._hook is not None:
            self._hook(ordinal, kind, base)
        failure = self._fail.get(ordinal)
        if failure is not None:
            self.partial_bodies.append(_body(kind, base)[:10])
            raise failure
        return _body(kind, base)


class _FakeNameDevice:
    """Records every name read, its number and its lock; can fail or hook.

    Mirrors ``_FakeDevice``: ``fail`` and ``hook`` are keyed by 0-based
    name-read ordinal, and a lock handed in is entered around the read,
    as the real bridge enters it inside ``user_*_name``. The names it
    returns are invented and padded with trailing spaces, so a reader
    that forgets to strip is caught.
    """

    def __init__(
        self,
        *,
        fail: dict[int, BaseException] | None = None,
        hook: _NameHook | None = None,
    ) -> None:
        self.calls: list[tuple[str, int, float, Any]] = []
        self.call_names: list[str] = []
        self.lock_ids: list[int] = []
        self._fail = fail or {}
        self._hook = hook

    def user_patch_name(self, number: int, *, timeout: float, lock: Any) -> str:
        return self._name("user_patch_name", number, timeout=timeout, lock=lock)

    def user_rhythm_name(self, number: int, *, timeout: float, lock: Any) -> str:
        return self._name("user_rhythm_name", number, timeout=timeout, lock=lock)

    def _name(self, method: str, number: int, *, timeout: float, lock: Any) -> str:
        ordinal = len(self.calls)
        self.calls.append((method, number, timeout, lock))
        self.call_names.append(method)
        self.lock_ids.append(id(lock))
        if lock is None:
            return self._produce(ordinal, method, number)
        with lock:
            return self._produce(ordinal, method, number)

    def _produce(self, ordinal: int, method: str, number: int) -> str:
        if self._hook is not None:
            self._hook(ordinal, method, number)
        failure = self._fail.get(ordinal)
        if failure is not None:
            raise failure
        return f"Invented{number:03d}   "


class TestSelection:
    @pytest.mark.parametrize(
        ("bank_id", "count", "kind"),
        [
            ("USER", 128, "patch"),
            ("R-USER", 4, "rhythm"),
            ("P-USER", 64, "performance"),
        ],
    )
    def test_each_capturable_bank_whole_in_display_order(
        self, bank_id: str, count: int, kind: str
    ) -> None:
        chosen = cap.selection((bank_id,))
        assert len(chosen) == count
        assert [slot.number for slot in chosen] == list(range(1, count + 1))
        assert all(slot.bank_id == bank_id for slot in chosen)
        assert all(slot.kind == kind for slot in chosen)

    def test_there_is_no_default_bank(self) -> None:
        with pytest.raises(ValueError, match="at least one bank"):
            cap.selection(())

    @pytest.mark.parametrize(
        "bank_id", ["PST-A", "PR-A", "P-PST-A", "R-PST-A", "SRX-01-1", "SRX-01-R", "GM"]
    )
    def test_preset_and_srx_banks_are_refused(self, bank_id: str) -> None:
        with pytest.raises((LookupError, ValueError)) as excinfo:
            cap.selection((bank_id,))
        message = str(excinfo.value).lower()
        assert "preset and srx banks have no parameter-map addresses" in message
        assert "reading them would play the instrument" in message

    def test_slot_numbers_are_one_based_display_numbers(self) -> None:
        (first,) = cap.selection(("USER",), (1,))
        assert (first.number, first.program_change) == (1, 0)
        (last,) = cap.selection(("USER",), (128,))
        assert (last.number, last.program_change) == (128, 127)
        (rhythm,) = cap.selection(("R-USER",), (2,))
        assert (rhythm.number, rhythm.program_change) == (2, 1)
        (performance,) = cap.selection(("P-USER",), (3,))
        assert (performance.number, performance.program_change) == (3, 2)

    def test_numbers_deduplicate_and_sort(self) -> None:
        chosen = cap.selection(("USER",), (3, 1, 3, 2, 1))
        assert [slot.number for slot in chosen] == [1, 2, 3]

    def test_numbers_need_exactly_one_distinct_bank(self) -> None:
        with pytest.raises(ValueError, match="exactly one distinct bank"):
            cap.selection(("USER", "R-USER"), (1,))
        # Repeating the one bank is still one distinct bank.
        chosen = cap.selection(("USER", "USER"), (2, 1))
        assert [slot.number for slot in chosen] == [1, 2]

    def test_repeated_banks_collapse_in_stable_order(self) -> None:
        chosen = cap.selection(("R-USER", "USER", "R-USER"))
        assert [slot.bank_id for slot in chosen[:4]] == ["R-USER"] * 4
        assert [slot.number for slot in chosen[:4]] == [1, 2, 3, 4]
        assert len(chosen) == 4 + 128
        assert chosen[4] == banks.slot("USER", 1)
        assert chosen[-1] == banks.slot("USER", 128)

    @pytest.mark.parametrize(
        ("bank_id", "number"),
        [("USER", 0), ("USER", 129), ("R-USER", 5), ("P-USER", 65)],
    )
    def test_a_number_outside_the_bank_is_refused_clearly(
        self, bank_id: str, number: int
    ) -> None:
        with pytest.raises((LookupError, ValueError), match="no slot"):
            cap.selection((bank_id,), (number,))

    def test_a_bool_is_not_a_slot_number(self) -> None:
        with pytest.raises(ValueError, match="not a slot number"):
            cap.selection(("USER",), (True,))


class TestCaptureIsReadOnly:
    def test_only_read_record_at_the_correct_bases(self) -> None:
        chosen = (
            cap.selection(("USER",), (1, 2))
            + cap.selection(("R-USER",), (2,))
            + cap.selection(("P-USER",), (3,))
        )
        device = _FakeDevice()
        outcome = cap.capture(device, chosen)
        assert device.call_names == ["read_record"] * 4
        assert [call[0] for call in device.calls] == [
            "patch",
            "patch",
            "rhythm",
            "performance",
        ]
        assert [call[1] for call in device.calls] == [
            (0x30, 0, 0, 0),
            (0x30, 1, 0, 0),
            (0x40, 0x10, 0, 0),
            (0x20, 2, 0, 0),
        ]
        # The bases are the messages builders', at the display numbers.
        assert [call[1] for call in device.calls] == [
            m.user_patch_address(1),
            m.user_patch_address(2),
            m.user_rhythm_address(2),
            m.user_performance_address(3),
        ]
        assert [call[2] for call in device.calls] == [DEFAULT_TIMEOUT] * 4
        assert [call[3] for call in device.calls] == [None] * 4
        assert device.forbidden == []
        assert [record.slot for record in outcome.records] == list(chosen)
        assert [len(record.body) for record in outcome.records] == [
            layouts.LAYOUTS[slot.kind].total for slot in chosen
        ]
        assert outcome.unattempted == ()
        assert outcome.failures == ()
        assert not outcome.cancelled
        # The sweep runs synchronously on its caller's thread.
        assert set(device.thread_ids) == {threading.get_ident()}

    def test_bodies_are_deterministic_and_distinct_per_slot(self) -> None:
        chosen = cap.selection(("USER",), (1, 2))
        first = cap.capture(_FakeDevice(), chosen)
        second = cap.capture(_FakeDevice(), chosen)
        assert first.records == second.records
        assert first.records[0].body != first.records[1].body
        assert all(byte & 0x80 == 0 for record in first.records for byte in record.body)

    def test_first_slot_and_the_whole_128_patch_bank(self) -> None:
        chosen = cap.selection(("USER",))
        assert chosen[0] == banks.slot("USER", 1)
        assert chosen[0].number == 1
        device = _FakeDevice()
        outcome = cap.capture(device, chosen)
        assert outcome.planned == 128
        assert outcome.attempted == 128
        assert len(outcome.records) == 128
        assert outcome.records[0].slot == chosen[0]
        assert device.calls[0][1] == (0x30, 0, 0, 0)
        assert device.calls[-1][1] == (0x30, 127, 0, 0)

    def test_the_lock_is_passed_per_record_and_used_by_the_device(self) -> None:
        chosen = cap.selection(("USER",), (1, 2)) + cap.selection(("R-USER",), (1,))
        device = _FakeDevice()
        lock = _TrackingLock()
        outcome = cap.capture(device, chosen, lock=lock)
        assert outcome.attempted == 3
        assert all(call[3] is lock for call in device.calls)
        assert lock.enters == 3
        assert lock.exits == 3
        assert set(lock.thread_ids) == {threading.get_ident()}


class TestCaptureFailures:
    def test_timeout_abandons_the_rest_of_its_bank_only(self) -> None:
        chosen = cap.selection(("USER",), (1, 2, 3)) + cap.selection(
            ("R-USER",), (1, 2)
        )
        device = _FakeDevice(fail={1: TimeoutError("silent on invented USER 2")})
        outcome = cap.capture(device, chosen)
        assert outcome.planned == 5
        assert outcome.attempted == 4
        assert not outcome.cancelled
        assert [record.slot for record in outcome.records] == [
            banks.slot("USER", 1),
            banks.slot("R-USER", 1),
            banks.slot("R-USER", 2),
        ]
        assert [failure.slot for failure in outcome.failures] == [banks.slot("USER", 2)]
        assert outcome.failures[0].reason == "silent on invented USER 2"
        assert outcome.unattempted == (banks.slot("USER", 3),)
        assert [call[1] for call in device.calls] == [
            (0x30, 0, 0, 0),
            (0x30, 1, 0, 0),
            (0x40, 0, 0, 0),
            (0x40, 0x10, 0, 0),
        ]

    @pytest.mark.parametrize(
        "failure",
        [
            m.XvChecksumError("invented bad checksum"),
            DeviceError("invented short block"),
            OSError("invented port gone"),
        ],
    )
    def test_one_bad_slot_fails_and_the_sweep_continues(
        self, failure: BaseException
    ) -> None:
        chosen = cap.selection(("USER",), (1, 2, 3))
        device = _FakeDevice(fail={1: failure})
        outcome = cap.capture(device, chosen)
        assert outcome.attempted == 3
        assert [record.slot.number for record in outcome.records] == [1, 3]
        assert [item.slot.number for item in outcome.failures] == [2]
        assert outcome.failures[0].reason == str(failure)
        assert outcome.unattempted == ()
        assert not outcome.cancelled

    def test_a_failed_partial_read_never_adds_a_record(self) -> None:
        chosen = cap.selection(("USER",), (1, 2))
        device = _FakeDevice(fail={0: DeviceError("invented truncated reply")})
        outcome = cap.capture(device, chosen)
        assert device.partial_bodies  # the fake really did start a body
        assert [record.slot.number for record in outcome.records] == [2]
        assert len(outcome.records[0].body) == layouts.LAYOUTS["patch"].total
        assert [failure.slot.number for failure in outcome.failures] == [1]

    def test_programming_errors_propagate(self) -> None:
        chosen = cap.selection(("USER",), (1, 2))
        device = _FakeDevice(fail={0: RuntimeError("invented programming error")})
        with pytest.raises(RuntimeError, match="invented programming error"):
            cap.capture(device, chosen)


class TestCaptureCancellation:
    def test_cancel_before_the_sweep_attempts_nothing(self) -> None:
        chosen = cap.selection(("USER",), (1, 2, 3))
        event = threading.Event()
        event.set()
        device = _FakeDevice()
        seen: list[tuple[banks.Slot, int, int, int, int]] = []
        outcome = cap.capture(device, chosen, cancel=event, progress=seen.append)
        assert outcome.cancelled
        assert outcome.attempted == 0
        assert outcome.planned == 3
        assert outcome.records == ()
        assert outcome.failures == ()
        assert outcome.unattempted == chosen
        assert device.calls == []
        assert seen == []

    def test_closing_before_the_sweep_attempts_nothing(self) -> None:
        chosen = cap.selection(("USER",), (1, 2))
        device = _FakeDevice()
        outcome = cap.capture(device, chosen, closing=lambda: True)
        assert outcome.cancelled
        assert outcome.attempted == 0
        assert outcome.unattempted == chosen
        assert device.calls == []

    def test_cancel_mid_sweep_discards_the_in_flight_record(self) -> None:
        chosen = cap.selection(("USER",), (1, 2, 3))
        event = threading.Event()

        def hook(ordinal: int, _kind: str, _base: _Address) -> None:
            if ordinal == 1:
                event.set()

        device = _FakeDevice(hook=hook)
        outcome = cap.capture(device, chosen, cancel=event)
        assert outcome.cancelled
        assert outcome.attempted == 2
        # Slot 1 was completed before the cancel; slot 2's body, read
        # while the cancel landed, is discarded rather than staged.
        assert [record.slot.number for record in outcome.records] == [1]
        assert outcome.failures == ()
        assert outcome.unattempted == (banks.slot("USER", 3),)
        assert len(device.calls) == 2

    def test_cancel_during_the_last_request_still_cancels(self) -> None:
        chosen = cap.selection(("USER",), (1, 2))
        event = threading.Event()

        def hook(ordinal: int, _kind: str, _base: _Address) -> None:
            if ordinal == 1:
                event.set()

        device = _FakeDevice(hook=hook)
        outcome = cap.capture(device, chosen, cancel=event)
        assert outcome.cancelled
        assert outcome.attempted == 2
        assert [record.slot.number for record in outcome.records] == [1]
        assert outcome.unattempted == ()
        assert outcome.failures == ()

    def test_closing_mid_sweep_discards_the_in_flight_record(self) -> None:
        chosen = cap.selection(("USER",), (1, 2, 3))
        state = {"closing": False}

        def hook(ordinal: int, _kind: str, _base: _Address) -> None:
            if ordinal == 0:
                state["closing"] = True

        device = _FakeDevice(hook=hook)
        outcome = cap.capture(device, chosen, closing=lambda: state["closing"])
        assert outcome.cancelled
        assert outcome.attempted == 1
        assert outcome.records == ()
        assert outcome.unattempted == chosen[1:]
        assert len(device.calls) == 1


class TestProgressAndProvenance:
    def test_progress_carries_failure_and_unattempted_counts(self) -> None:
        chosen = cap.selection(("USER",), (1, 2, 3)) + cap.selection(
            ("R-USER",), (1, 2)
        )
        device = _FakeDevice(fail={0: TimeoutError("invented silence")})
        seen: list[tuple[banks.Slot, int, int, int, int]] = []

        def progress(
            slot: banks.Slot,
            attempted: int,
            planned: int,
            failures: int,
            unattempted: int,
        ) -> None:
            seen.append((slot, attempted, planned, failures, unattempted))

        outcome = cap.capture(device, chosen, progress=progress)
        assert outcome.attempted == 3
        assert seen == [
            (banks.slot("USER", 1), 1, 5, 0, 0),
            (banks.slot("R-USER", 1), 2, 5, 1, 2),
            (banks.slot("R-USER", 2), 3, 5, 1, 2),
        ]

    def test_progress_counts_a_single_failure_for_the_next_slot(self) -> None:
        chosen = cap.selection(("USER",), (1, 2, 3))
        device = _FakeDevice(fail={1: DeviceError("invented short block")})
        seen: list[tuple[int, int, int, int]] = []

        def progress(
            slot: banks.Slot,
            attempted: int,
            planned: int,
            failures: int,
            unattempted: int,
        ) -> None:
            seen.append((slot.number, attempted, failures, unattempted))
            assert planned == 3

        cap.capture(device, chosen, progress=progress)
        assert seen == [(1, 1, 0, 0), (2, 2, 0, 0), (3, 3, 1, 0)]

    def test_provenance_is_the_display_number_for_rhythm_and_performance(self) -> None:
        chosen = cap.selection(("R-USER",), (2,)) + cap.selection(("P-USER",), (3,))
        device = _FakeDevice()
        outcome = cap.capture(device, chosen)
        assert [record.slot.number for record in outcome.records] == [2, 3]
        assert [record.slot.bank_id for record in outcome.records] == [
            "R-USER",
            "P-USER",
        ]
        # Display numbers, not wire values: PC stays number - 1, and the
        # SysEx bases are the 0x40 / 0x20 areas at those display slots.
        assert [record.slot.program_change for record in outcome.records] == [1, 2]
        assert [call[1] for call in device.calls] == [
            (0x40, 0x10, 0, 0),
            (0x20, 2, 0, 0),
        ]
        assert [len(record.body) for record in outcome.records] == [
            layouts.LAYOUTS["rhythm"].total,
            layouts.LAYOUTS["performance"].total,
        ]


class TestReadNames:
    def test_complete_user_bank_reads_all_128_names_stripped(self) -> None:
        device = _FakeNameDevice()
        outcome = cap.read_names(device, "USER")
        assert outcome.complete
        assert outcome.planned == 128
        assert outcome.attempted == 128
        assert not outcome.cancelled
        assert outcome.failures == ()
        assert outcome.unattempted == ()
        assert list(outcome.names) == list(range(1, 129))
        assert outcome.names[1] == "Invented001"
        assert outcome.names[128] == "Invented128"
        assert all(name == name.rstrip() for name in outcome.names.values())
        assert device.call_names == ["user_patch_name"] * 128
        assert [call[1] for call in device.calls] == list(range(1, 129))
        assert [call[2] for call in device.calls] == [DEFAULT_TIMEOUT] * 128
        assert [call[3] for call in device.calls] == [None] * 128

    def test_complete_rhythm_bank_reads_all_4_names(self) -> None:
        device = _FakeNameDevice()
        outcome = cap.read_names(device, "R-USER")
        assert outcome.complete
        assert outcome.planned == 4
        assert outcome.attempted == 4
        assert list(outcome.names) == [1, 2, 3, 4]
        assert outcome.names[4] == "Invented004"
        assert device.call_names == ["user_rhythm_name"] * 4
        assert [call[1] for call in device.calls] == [1, 2, 3, 4]

    def test_the_display_number_and_the_lock_object_are_handed_over(
        self,
    ) -> None:
        device = _FakeNameDevice()
        lock = _TrackingLock()
        outcome = cap.read_names(device, "R-USER", lock=lock)
        assert outcome.complete
        # 1-based display numbers, never program changes (0-based).
        assert [call[1] for call in device.calls] == [1, 2, 3, 4]
        assert all(call[3] is lock for call in device.calls)
        assert device.lock_ids == [id(lock)] * 4
        assert lock.enters == 4
        assert lock.exits == 4

    def test_timeout_on_slot_5_abandons_the_rest_of_the_bank(self) -> None:
        device = _FakeNameDevice(fail={4: TimeoutError("invented silence")})
        seen: list[tuple[banks.Slot, int, int, int, int]] = []

        def progress(
            slot: banks.Slot,
            attempted: int,
            planned: int,
            failures: int,
            unattempted: int,
        ) -> None:
            seen.append((slot, attempted, planned, failures, unattempted))

        outcome = cap.read_names(device, "USER", progress=progress)
        assert not outcome.complete
        assert not outcome.cancelled
        assert outcome.planned == 128
        assert outcome.attempted == 5
        assert list(outcome.names) == [1, 2, 3, 4]
        assert [failure.slot for failure in outcome.failures] == [banks.slot("USER", 5)]
        assert outcome.failures[0].reason == "invented silence"
        assert outcome.unattempted == tuple(banks.slots("USER")[5:])
        assert [call[1] for call in device.calls] == [1, 2, 3, 4, 5]
        # Progress is called before each request made, and for no other slot.
        assert [entry[0].number for entry in seen] == [1, 2, 3, 4, 5]

    @pytest.mark.parametrize(
        "failure",
        [
            m.XvChecksumError("invented bad checksum"),
            DeviceError("invented short block"),
            OSError("invented port gone"),
        ],
    )
    def test_one_bad_slot_fails_and_the_rest_are_read(
        self, failure: BaseException
    ) -> None:
        device = _FakeNameDevice(fail={1: failure})
        outcome = cap.read_names(device, "R-USER")
        assert not outcome.complete
        assert outcome.attempted == 4
        assert list(outcome.names) == [1, 3, 4]
        assert [item.slot.number for item in outcome.failures] == [2]
        assert outcome.failures[0].reason == str(failure)
        assert outcome.unattempted == ()
        assert not outcome.cancelled

    def test_programming_errors_propagate(self) -> None:
        device = _FakeNameDevice(fail={0: RuntimeError("invented bug")})
        with pytest.raises(RuntimeError, match="invented bug"):
            cap.read_names(device, "R-USER")

    def test_cancel_before_the_first_request_attempts_nothing(self) -> None:
        event = threading.Event()
        event.set()
        device = _FakeNameDevice()
        seen: list[tuple[banks.Slot, int, int, int, int]] = []
        outcome = cap.read_names(device, "R-USER", cancel=event, progress=seen.append)
        assert outcome.cancelled
        assert not outcome.complete
        assert outcome.attempted == 0
        assert outcome.planned == 4
        assert outcome.names == {}
        assert outcome.failures == ()
        assert outcome.unattempted == tuple(banks.slots("R-USER"))
        assert device.calls == []
        assert seen == []

    def test_cancel_during_a_request_discards_that_name(self) -> None:
        event = threading.Event()

        def hook(ordinal: int, _method: str, _number: int) -> None:
            if ordinal == 1:
                event.set()

        device = _FakeNameDevice(hook=hook)
        outcome = cap.read_names(device, "R-USER", cancel=event)
        assert outcome.cancelled
        assert not outcome.complete
        assert outcome.attempted == 2
        assert list(outcome.names) == [1]
        assert outcome.failures == ()
        assert outcome.unattempted == tuple(banks.slots("R-USER")[2:])
        assert len(device.calls) == 2

    def test_cancel_during_the_last_request_still_cancels(self) -> None:
        event = threading.Event()

        def hook(ordinal: int, _method: str, _number: int) -> None:
            if ordinal == 3:
                event.set()

        device = _FakeNameDevice(hook=hook)
        outcome = cap.read_names(device, "R-USER", cancel=event)
        assert outcome.cancelled
        assert not outcome.complete
        assert outcome.attempted == 4
        assert list(outcome.names) == [1, 2, 3]
        assert outcome.unattempted == ()
        assert outcome.failures == ()

    def test_progress_carries_attempted_failure_and_unattempted_counts(
        self,
    ) -> None:
        device = _FakeNameDevice(fail={1: DeviceError("invented short block")})
        seen: list[tuple[int, int, int, int, int]] = []

        def progress(
            slot: banks.Slot,
            attempted: int,
            planned: int,
            failures: int,
            unattempted: int,
        ) -> None:
            seen.append((slot.number, attempted, planned, failures, unattempted))

        outcome = cap.read_names(device, "R-USER", progress=progress)
        assert outcome.attempted == 4
        assert seen == [
            (1, 1, 4, 0, 0),
            (2, 2, 4, 0, 0),
            (3, 3, 4, 1, 0),
            (4, 4, 4, 1, 0),
        ]

    @pytest.mark.parametrize("bank_id", ["P-USER", "A"])
    def test_a_bank_with_no_names_reader_is_refused(self, bank_id: str) -> None:
        device = _FakeNameDevice()
        with pytest.raises(ValueError, match="accepted banks are USER, R-USER"):
            cap.read_names(device, bank_id)
        assert device.calls == []
