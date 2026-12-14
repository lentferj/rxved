# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
# The sweep shape is xv.capture's; the steps written are xv.importplan's,
# over the user-bank addresses in xv.messages, transcribed from Roland's
# own "MIDI Implementation" chapter of the XV-2020 Owner's Manual
# (Roland Corporation, 2003), OM p. 146. See docs/RESOLUTION_NOTES.md.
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

"""Write a load plan's steps into the XV-2020 user banks, one by one.

Device-only by construction: a sweep touches nothing but the device's
``write_record_blocks`` method -- no file, database or UI access, and no
backup. The caller must have taken one first, unconditionally, through
:mod:`xv.userbackup`, because every write here replaces a stored user
record and nothing in this module can undo it.

Only the steps :mod:`xv.importplan` marked ``"write"`` are attempted, in
the order given; ``"identical"`` and ``"refused"`` steps never reach the
device. Every write is verified block by block by read-back inside
``write_record_blocks`` -- DT1 is unacknowledged, so a read-back is the
only evidence a write landed -- and a block that does not read back
identical is reported in :attr:`WriteResult.mismatched`, never folded
into success: the slot is written, but the caller must say which blocks
failed to verify rather than claim the load landed clean.

A timeout stops the whole sweep. Silence from the unit cannot be told
apart from a wrong port, a wrong device ID, Rx Exclusive off or a busy
unit, so the failure's reason passes the bridge's wording through
without picking one cause for it, and the remaining steps are reported
unattempted instead of the unit being pushed further. A checksum
failure, a :class:`~xv.bridge.DeviceError` or an :class:`OSError` fails
one slot and the sweep carries on. Cancellation (``cancel`` or
``closing()``) is checked before each write and again after it; a cancel
set during a write cannot un-send it, so that slot is still reported as
written (or failed), and the rest are unattempted.

``KeyboardInterrupt`` is the one place an interrupt becomes data: it is
caught, not re-raised, because the caller has to report that the
in-flight slot may be half-written and name the backup it can be
restored from, and a traceback would name neither. The interrupted slot
is a :class:`WriteFailure` whose reason starts with ``"interrupted"``,
carrying how many blocks were confirmed before the interrupt, and the
rest are unattempted. Every other unexpected exception propagates: a
programming error is not a device failure.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Protocol

from xv import messages
from xv.bridge import DEFAULT_TIMEOUT, DeviceError
from xv.importplan import Step

__all__ = ["WriteFailure", "WriteOutcome", "WriteResult", "write"]


@dataclass(frozen=True)
class WriteResult:
    """One slot the unit accepted; mismatched is empty when every block verified."""

    step: Step
    mismatched: tuple[str, ...]


@dataclass(frozen=True)
class WriteFailure:
    """One slot that could not be written, and how far it got."""

    step: Step
    reason: str
    blocks_confirmed: (
        int  # blocks the progress callback saw confirmed before the failure
    )


@dataclass(frozen=True)
class WriteOutcome:
    """What a write sweep did, including what it never attempted."""

    written: tuple[WriteResult, ...]
    failures: tuple[WriteFailure, ...]
    unattempted: tuple[Step, ...]
    cancelled: bool
    interrupted: bool
    stopped_by_timeout: bool
    planned: int  # number of "write" steps offered
    attempted: int  # number of writes actually started

    @property
    def clean(self) -> bool:
        """Whether every planned write landed and verified, with nothing left over."""
        return (
            not self.failures
            and not self.unattempted
            and not self.cancelled
            and not self.interrupted
            and not self.stopped_by_timeout
            and all(not result.mismatched for result in self.written)
        )


class _LockLike(Protocol):
    """A context-manager lock handed through to the device untouched."""

    def __enter__(self) -> object: ...

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> object: ...


class _WriteDevice(Protocol):
    """What a write sweep asks of a device: one ``write_record_blocks`` only."""

    def write_record_blocks(
        self,
        kind: str,
        base: messages.Address,
        body: bytes,
        *,
        on_progress: Callable[[int, int], None] | None,
        verify: bool,
        timeout: float | None,
        lock: _LockLike | None,
    ) -> list[str]: ...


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
class _StepOutcome:
    """One step's result: written, failed, or both absent on success."""

    result: WriteResult | None
    failure: WriteFailure | None
    stopped_by_timeout: bool
    interrupted: bool


def _write_step(
    device: _WriteDevice,
    step: Step,
    *,
    lock: _LockLike | None,
    timeout: float,
) -> _StepOutcome:
    """Write one step, turning every expected failure into an outcome.

    ``TimeoutError`` is caught before ``OSError`` although it is a
    subclass of it: a timeout stops the whole sweep, and catching it as
    a plain transport error would also carry on. A bad checksum
    (:class:`~xv.messages.XvChecksumError`, a ``ValueError`` subclass
    caught here by its own name so a plain ``ValueError`` -- a refused
    area, say -- still propagates), a :class:`~xv.bridge.DeviceError`
    and a plain :class:`OSError` fail this slot only.
    ``KeyboardInterrupt`` is caught here too, and only here: this is the
    one place an interrupt becomes data, because the caller has to
    report that this slot may be half-written and name the backup, and a
    traceback would not. The block count the progress callback saw
    confirmed before the failure rides along either way. Anything else
    is a programming error and propagates.
    """
    confirmed = 0

    def on_progress(done: int, _total: int) -> None:
        nonlocal confirmed
        confirmed = done

    try:
        mismatched = device.write_record_blocks(
            step.item.kind,
            step.base,
            step.body,
            on_progress=on_progress,
            verify=True,
            timeout=timeout,
            lock=lock,
        )
    except TimeoutError as exc:
        return _StepOutcome(
            None, WriteFailure(step, _reason(exc), confirmed), True, False
        )
    except KeyboardInterrupt as exc:
        reason = f"interrupted: {_reason(exc)}"
        return _StepOutcome(None, WriteFailure(step, reason, confirmed), False, True)
    except (messages.XvChecksumError, DeviceError, OSError) as exc:
        return _StepOutcome(
            None, WriteFailure(step, _reason(exc), confirmed), False, False
        )
    return _StepOutcome(WriteResult(step, tuple(mismatched)), None, False, False)


def write(
    device: _WriteDevice,
    steps: Sequence[Step],
    *,
    cancel: threading.Event | None = None,
    closing: Callable[[], bool] | None = None,
    progress: Callable[[Step, int, int, int], None] | None = None,
    lock: _LockLike | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> WriteOutcome:
    """Write every ``"write"`` step in ``steps`` into the user banks, in order.

    Device-only: the only device method called is
    ``write_record_blocks``, once per attempted step, at the step's own
    kind, base and validated body, with ``verify=True`` (DT1 is
    unacknowledged, so the read-back is the only evidence a write
    landed), the caller's ``timeout``, and the caller's ``lock`` handed
    through unchanged on every write -- the device takes it around its
    own writes, so a shutdown can step in between them. This module
    never backs anything up: the caller must have taken the backup
    first, through :mod:`xv.userbackup`, unconditionally.

    Only steps whose ``state`` is ``"write"`` are attempted, and
    ``planned`` counts only those; ``"identical"`` and ``"refused"``
    steps never reach the device and are not unattempted either, so a
    plan of nothing but identical steps returns an empty, clean outcome
    without touching the device. ``attempted`` counts writes actually
    started, and steps never started are named in ``unattempted``, so a
    partial sweep cannot look complete. Blocks that did not read back
    identical are not failures: the slot is in ``written`` with the
    mismatched labels named, because the caller must report them rather
    than claim success -- :attr:`WriteOutcome.clean` is false for such a
    sweep.

    A timeout fails that step, sets ``stopped_by_timeout`` and stops
    the sweep -- the unit has gone silent, for one of several causes
    the bridge's wording lists and this module does not pick between,
    and it must not be pushed further -- leaving the rest unattempted.
    Checksum, device and transport failures fail one step and the sweep
    continues. ``KeyboardInterrupt`` during a write is caught, not
    re-raised: ``interrupted`` is true, the in-flight step is a failure
    whose reason starts with ``"interrupted"`` (with the blocks
    confirmed before it), and the rest are unattempted. This is the one
    place an interrupt becomes data, because the caller has to report
    that this slot may be half-written and name the backup, and a
    traceback would not. Only ``KeyboardInterrupt`` is caught this way;
    every other unexpected exception -- a plain ``ValueError`` from the
    device included -- propagates.

    ``cancel`` and ``closing()`` are checked before each write and
    again after it. Set before a write, that step onward are
    unattempted; set during a write, the write has already been sent
    and cannot be unsent, so that slot is still reported as written (or
    failed) and the rest are unattempted.

    ``progress(step, attempted, planned, failures)`` is called before
    each write, with the counts so far: ``attempted`` includes the
    write about to be made and ``failures`` is how many steps have
    failed already.
    """
    writing = tuple(step for step in steps if step.state == "write")
    planned = len(writing)
    written: list[WriteResult] = []
    failures: list[WriteFailure] = []
    unattempted: list[Step] = []
    attempted = 0
    cancelled = False
    interrupted = False
    stopped_by_timeout = False

    for position, step in enumerate(writing):
        if _stopped(cancel, closing):
            cancelled = True
            unattempted.extend(writing[position:])
            break
        attempted += 1
        if progress is not None:
            progress(step, attempted, planned, len(failures))
        outcome = _write_step(device, step, lock=lock, timeout=timeout)
        if outcome.failure is not None:
            failures.append(outcome.failure)
        if outcome.result is not None:
            written.append(outcome.result)
        if outcome.stopped_by_timeout:
            stopped_by_timeout = True
            unattempted.extend(writing[position + 1 :])
            break
        if outcome.interrupted:
            interrupted = True
            unattempted.extend(writing[position + 1 :])
            break
        if _stopped(cancel, closing):
            cancelled = True
            unattempted.extend(writing[position + 1 :])
            break

    return WriteOutcome(
        written=tuple(written),
        failures=tuple(failures),
        unattempted=tuple(unattempted),
        cancelled=cancelled,
        interrupted=interrupted,
        stopped_by_timeout=stopped_by_timeout,
        planned=planned,
        attempted=attempted,
    )
