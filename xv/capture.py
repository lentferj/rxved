# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
# The user-bank addresses are those already in xv.messages
# (user_patch_address, user_rhythm_address, user_performance_address),
# transcribed from Roland's own "MIDI Implementation" chapter of the
# XV-2020 Owner's Manual (Roland Corporation, 2003), OM p. 146. See
# docs/RESOLUTION_NOTES.md.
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

"""Silent capture of the three user banks, plus its selection rule.

Device-only by construction: a sweep touches nothing but the device's
``read_record`` method -- no file, database, UI or favourites access, and
no selection or write, so nothing is ever played. The records it returns
are whatever ``read_record`` handed back, addressed from the record bases
in :mod:`xv.messages`; validating a body's width is the bridge's job (it
raises on a short block), and the store's job when the bytes are staged.

A name is one request per slot, where a body is nine or more, so
:func:`read_names` exists for callers that only need names -- the load
flow that shows what a bank currently holds -- without paying for whole
records they will throw away.

Only ``USER``, ``R-USER`` and ``P-USER`` can be captured this way. Preset
and SRX banks have no parameter-map addresses: reading one would mean
selecting it and reading the temporary area, which plays the instrument,
so :func:`selection` refuses them outright rather than offering a sweep
that changes what the unit is sounding.

Pacing and cancellation, stated plainly because neither has been measured
on hardware: every request gets the bridge's ``DEFAULT_TIMEOUT`` (2 s)
passed explicitly -- a per-request bound, not a bank-sized one -- and no
extra gap is invented beyond what the bridge already uses. Cancellation
(``cancel`` or ``closing()``) is checked before each record and again
after the in-flight read, so a cancel set during the last request still
discards that record instead of reporting a finished sweep. A timeout
fails one slot and abandons the rest of its bank -- silence from a busy
unit, a wrong device ID and an absent unit are indistinguishable on this
protocol, so the sweep moves to the next bank rather than hammering on --
while a checksum failure, a :class:`~xv.bridge.DeviceError` or an
:class:`OSError` fails one slot and carries on. Programming errors are
never caught.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Protocol

from xv import banks
from xv import messages
from xv.bridge import DEFAULT_TIMEOUT, DeviceError

# ``selection``'s first parameter is also named ``banks`` (its public
# API), which shadows the module inside that function; this second name
# for the same module object is what it calls through.
_banks = banks

__all__ = [
    "CAPTURABLE_BANKS",
    "CaptureFailure",
    "CaptureOutcome",
    "CapturedRecord",
    "NamesOutcome",
    "capture",
    "read_names",
    "selection",
]

#: The banks with parameter-map addresses a silent sweep can read.
CAPTURABLE_BANKS: tuple[str, ...] = ("USER", "R-USER", "P-USER")

#: The banks whose names :func:`read_names` can read, one request per slot.
_NAME_BANKS: tuple[str, ...] = ("USER", "R-USER")

#: Why the other banks are refused, in one sentence. Kept as a constant
#: because the capture refusal in the UI and CLI repeats it.
_NOT_CAPTURABLE = (
    "preset and SRX banks have no parameter-map addresses and reading "
    "them would play the instrument"
)

#: Record base builders, by bank id. Each takes the slot's display
#: number (1-based), exactly as xv.banks.Slot.number carries it.
_BASE_FOR_BANK: dict[str, Callable[[int], messages.Address]] = {
    "USER": messages.user_patch_address,
    "R-USER": messages.user_rhythm_address,
    "P-USER": messages.user_performance_address,
}


class _LockLike(Protocol):
    """A context-manager lock handed through to the device untouched."""

    def __enter__(self) -> object: ...

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> object: ...


class _RecordDevice(Protocol):
    """What a sweep asks of a device: one ``read_record`` and nothing else."""

    def read_record(
        self,
        kind: str,
        base: messages.Address,
        *,
        timeout: float,
        lock: _LockLike | None,
    ) -> bytes: ...


class _NameDevice(Protocol):
    """What a names reader asks of a device: the two user name reads."""

    def user_patch_name(
        self, number: int, *, timeout: float, lock: _LockLike | None
    ) -> str: ...

    def user_rhythm_name(
        self, number: int, *, timeout: float, lock: _LockLike | None
    ) -> str: ...


@dataclass(frozen=True)
class CapturedRecord:
    """One record body and the slot it was read from."""

    slot: banks.Slot
    body: bytes


@dataclass(frozen=True)
class CaptureFailure:
    """One slot that was requested and did not yield a record."""

    slot: banks.Slot
    reason: str


@dataclass(frozen=True)
class CaptureOutcome:
    """What a sweep did, including what it never attempted."""

    records: tuple[CapturedRecord, ...]
    failures: tuple[CaptureFailure, ...]
    cancelled: bool
    planned: int
    attempted: int
    unattempted: tuple[banks.Slot, ...]


@dataclass(frozen=True)
class NamesOutcome:
    """What a names read did, including what it never attempted."""

    names: dict[int, str]
    failures: tuple[CaptureFailure, ...]
    unattempted: tuple[banks.Slot, ...]
    cancelled: bool
    planned: int
    attempted: int

    @property
    def complete(self) -> bool:
        """Whether every planned slot yielded a name, with nothing amiss."""
        return (
            not self.failures
            and not self.unattempted
            and not self.cancelled
            and len(self.names) == self.planned
        )


def _ordered_banks(bank_ids: Sequence[str]) -> list[str]:
    """The capturable banks named, deduplicated in first-appearance order."""
    named = list(bank_ids)
    if not named:
        raise ValueError("choose at least one bank; there is no default")
    ordered: list[str] = []
    seen: set[str] = set()
    for bank_id in named:
        if bank_id not in CAPTURABLE_BANKS:
            raise ValueError(f"bank {bank_id!r} cannot be captured: {_NOT_CAPTURABLE}")
        if bank_id not in seen:
            seen.add(bank_id)
            ordered.append(bank_id)
    return ordered


def _sorted_numbers(numbers: Sequence[int]) -> list[int]:
    """Display numbers deduplicated and sorted, each checked an int."""
    numbers_list = list(numbers)
    for number in numbers_list:
        if isinstance(number, bool) or not isinstance(number, int):
            raise ValueError(f"{number!r} is not a slot number")
    return sorted(set(numbers_list))


def selection(
    banks: Sequence[str], numbers: Sequence[int] = ()
) -> tuple[banks.Slot, ...]:
    """Freeze exactly which slots a sweep will request.

    At least one bank is required; there is deliberately no default
    sweep. Only :data:`CAPTURABLE_BANKS` are accepted -- any other bank
    is refused, because preset and SRX banks have no parameter-map
    addresses and reading them would play the instrument. Repeating a
    bank collapses to its first appearance.

    ``numbers`` are 1-based display numbers. They need exactly one
    distinct bank (repeating it still counts as one), are deduplicated
    and sorted, and each is resolved through :func:`xv.banks.slot`. A
    number the bank does not hold is a :class:`LookupError` naming the
    range the bank does hold. Without ``numbers`` every slot of each
    chosen bank is selected, in display order.
    """
    ordered = _ordered_banks(banks)
    if numbers:
        if len(ordered) != 1:
            raise ValueError(
                "slot numbers need exactly one distinct bank; got " + ", ".join(ordered)
            )
        bank_id = ordered[0]
        try:
            return tuple(
                _banks.slot(bank_id, number) for number in _sorted_numbers(numbers)
            )
        except LookupError as exc:
            raise LookupError(f"{bank_id} slot selection failed: {exc}") from exc
    chosen: list[_banks.Slot] = []
    for bank_id in ordered:
        chosen.extend(_banks.slots(bank_id))
    return tuple(chosen)


def _stopped(
    cancel: threading.Event | None, closing: Callable[[], bool] | None
) -> bool:
    """Whether the sweep was asked to stop, by either route."""
    cancelled = cancel is not None and cancel.is_set()
    closing_now = closing is not None and bool(closing())
    return cancelled or closing_now


def _reason(exc: BaseException) -> str:
    """A failure reason that is never empty."""
    return str(exc) or exc.__class__.__name__


@dataclass(frozen=True)
class _ReadOutcome:
    """One slot's result: a record, a failure, or both absent on success."""

    record: CapturedRecord | None
    failure: CaptureFailure | None
    abandon_bank: bool


@dataclass(frozen=True)
class _NameReadOutcome:
    """One slot's result: a name, a failure, or both absent on success."""

    name: str | None
    failure: CaptureFailure | None
    abandon_bank: bool


def _record_base(slot: banks.Slot) -> messages.Address:
    """The record base for one capturable slot, by display number."""
    builder = _BASE_FOR_BANK.get(slot.bank_id)
    if builder is None:
        raise ValueError(f"bank {slot.bank_id!r} cannot be captured: {_NOT_CAPTURABLE}")
    return builder(slot.number)


def _read_slot(
    device: _RecordDevice, slot: banks.Slot, lock: _LockLike | None
) -> _ReadOutcome:
    """Read one slot, turning every expected failure into an outcome.

    ``TimeoutError`` is caught before ``OSError`` although it is a
    subclass of it: a timeout asks the caller to abandon the rest of
    the bank, and catching it as a plain transport error would also
    sweep. A bad checksum (:class:`~xv.messages.XvChecksumError`), a
    :class:`~xv.bridge.DeviceError` (a short or wrong reply) and a
    plain :class:`OSError` fail this slot only. A partially read
    record never reaches here as a return value -- the bridge raises
    instead -- so it can never be staged as a record. Anything else
    is a programming error and propagates.
    """
    try:
        body = device.read_record(
            slot.kind,
            _record_base(slot),
            timeout=DEFAULT_TIMEOUT,
            lock=lock,
        )
    except TimeoutError as exc:
        return _ReadOutcome(None, CaptureFailure(slot, _reason(exc)), True)
    except (messages.XvChecksumError, DeviceError, OSError) as exc:
        return _ReadOutcome(None, CaptureFailure(slot, _reason(exc)), False)
    return _ReadOutcome(CapturedRecord(slot, bytes(body)), None, False)


def _read_name(
    device: _NameDevice,
    slot: banks.Slot,
    *,
    lock: _LockLike | None,
    timeout: float,
) -> _NameReadOutcome:
    """Read one slot's name, turning every expected failure into an outcome.

    The failure split is :func:`_read_slot`'s: a timeout abandons the
    rest of the bank, while a bad checksum, a device error and a plain
    transport error fail this slot only. Anything else is a programming
    error and propagates. The number handed to the device is the slot's
    1-based display number, never its program change.
    """
    try:
        if slot.bank_id == "USER":
            raw = device.user_patch_name(slot.number, timeout=timeout, lock=lock)
        elif slot.bank_id == "R-USER":
            raw = device.user_rhythm_name(slot.number, timeout=timeout, lock=lock)
        else:
            raise ValueError(
                f"bank {slot.bank_id!r} has no names-only reader; "
                f"accepted banks are {', '.join(_NAME_BANKS)}"
            )
    except TimeoutError as exc:
        return _NameReadOutcome(None, CaptureFailure(slot, _reason(exc)), True)
    except (messages.XvChecksumError, DeviceError, OSError) as exc:
        return _NameReadOutcome(None, CaptureFailure(slot, _reason(exc)), False)
    return _NameReadOutcome(raw.rstrip(), None, False)


def capture(
    device: _RecordDevice,
    selected: Sequence[banks.Slot],
    *,
    cancel: threading.Event | None = None,
    closing: Callable[[], bool] | None = None,
    progress: Callable[[banks.Slot, int, int, int, int], None] | None = None,
    lock: _LockLike | None = None,
) -> CaptureOutcome:
    """Read every selected slot from ``device``, silently.

    Device-only: the only device method called is ``read_record``, once
    per attempted slot, at the record base for the slot's bank and
    display number, with ``timeout=DEFAULT_TIMEOUT`` and the caller's
    ``lock`` handed through unchanged on every request (the device
    takes it around its own reads, so a shutdown can step in between
    them). ``attempted`` counts requests actually made and ``planned``
    is ``len(selected)``; slots that were never requested are named in
    ``unattempted``, so a partial sweep cannot look complete.

    ``cancel`` and ``closing()`` are checked before each record and
    again after the in-flight read. Set before a record, the current
    slot onward are unattempted; set during a read, that record is
    discarded -- never staged -- the slots after it are unattempted,
    and ``cancelled`` is true even if it was the last request. A
    timeout abandons the rest of that slot's bank; checksum, device
    and transport failures fail one slot and the sweep continues.
    Programming errors propagate.

    ``progress(slot, attempted, planned, failures, unattempted)`` is
    called before each request, with the counts so far: ``attempted``
    includes the request about to be made, ``failures`` is how many
    slots have failed already and ``unattempted`` how many have been
    set aside (a timed-out bank's remainder) already.
    """
    planned_slots = tuple(selected)
    planned = len(planned_slots)
    found: list[CapturedRecord] = []
    failures: list[CaptureFailure] = []
    unattempted: list[banks.Slot] = []
    abandoned_banks: set[str] = set()
    attempted = 0
    cancelled = False

    for position, slot in enumerate(planned_slots):
        if _stopped(cancel, closing):
            cancelled = True
            unattempted.extend(planned_slots[position:])
            break
        if slot.bank_id in abandoned_banks:
            unattempted.append(slot)
            continue
        attempted += 1
        if progress is not None:
            progress(slot, attempted, planned, len(failures), len(unattempted))
        outcome = _read_slot(device, slot, lock)
        if outcome.failure is not None:
            failures.append(outcome.failure)
        if outcome.abandon_bank:
            abandoned_banks.add(slot.bank_id)
        if _stopped(cancel, closing):
            cancelled = True
            unattempted.extend(planned_slots[position + 1 :])
            break
        if outcome.record is not None:
            found.append(outcome.record)

    return CaptureOutcome(
        records=tuple(found),
        failures=tuple(failures),
        cancelled=cancelled,
        planned=planned,
        attempted=attempted,
        unattempted=tuple(unattempted),
    )


def read_names(
    device: _NameDevice,
    bank_id: str,
    *,
    cancel: threading.Event | None = None,
    closing: Callable[[], bool] | None = None,
    progress: Callable[[banks.Slot, int, int, int, int], None] | None = None,
    lock: _LockLike | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> NamesOutcome:
    """Read every name in ``bank_id`` from ``device``, silently.

    One request per slot -- the device's ``user_patch_name`` for
    ``USER``, its ``user_rhythm_name`` for ``R-USER`` -- at the slot's
    1-based display number, never its program change, with the caller's
    ``lock`` and ``timeout`` handed through unchanged on every request.
    ``names`` maps that display number to the name read, right-stripped;
    ``attempted`` counts requests actually made and ``planned`` is the
    bank's slot count, so slots that were never requested are named in
    ``unattempted`` and a partial read cannot look complete.

    Only ``USER`` and ``R-USER`` are accepted; anything else -- ``P-USER``
    included -- raises :class:`ValueError` naming the accepted banks.

    Cancellation, failure and progress semantics are :func:`capture`'s,
    unchanged: ``cancel`` and ``closing()`` are checked before each
    request and again after the in-flight one, so a cancel set during
    the last request still reports cancelled and discards that name; a
    timeout fails its slot and abandons the rest of the bank to
    ``unattempted``, because a unit that has gone silent must not be
    pushed further; checksum, device and transport failures fail one
    slot and the read carries on. Programming errors propagate.

    ``progress(slot, attempted, planned, failures, unattempted)`` is
    called before each request, with the counts so far, in the same
    meaning as :func:`capture`'s.
    """
    if bank_id not in _NAME_BANKS:
        raise ValueError(
            f"bank {bank_id!r} has no names-only reader; "
            f"accepted banks are {', '.join(_NAME_BANKS)}"
        )
    planned_slots = tuple(banks.slots(bank_id))
    planned = len(planned_slots)
    names: dict[int, str] = {}
    failures: list[CaptureFailure] = []
    unattempted: list[banks.Slot] = []
    attempted = 0
    cancelled = False

    for position, slot in enumerate(planned_slots):
        if _stopped(cancel, closing):
            cancelled = True
            unattempted.extend(planned_slots[position:])
            break
        attempted += 1
        if progress is not None:
            progress(slot, attempted, planned, len(failures), len(unattempted))
        outcome = _read_name(device, slot, lock=lock, timeout=timeout)
        if outcome.failure is not None:
            failures.append(outcome.failure)
        if _stopped(cancel, closing):
            cancelled = True
            unattempted.extend(planned_slots[position + 1 :])
            break
        if outcome.abandon_bank:
            unattempted.extend(planned_slots[position + 1 :])
            break
        if outcome.name is not None:
            names[slot.number] = outcome.name

    return NamesOutcome(
        names=names,
        failures=tuple(failures),
        unattempted=tuple(unattempted),
        cancelled=cancelled,
        planned=planned,
        attempted=attempted,
    )
