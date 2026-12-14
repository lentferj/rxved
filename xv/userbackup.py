# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
# The user-bank addresses are those already in xv.messages
# (user_patch_address, user_rhythm_address, user_performance_address),
# transcribed from Roland's own "MIDI Implementation" chapter of the
# XV-2020 Owner's Manual (Roland Corporation, 2003), OM p. 146. See
# docs/RESOLUTION_NOTES.md.
# The pre-write backup taken here is the unconditional first step
# CLAUDE.md's fence requires before stored user memory is written.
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

"""The unconditional pre-write backup of the named user banks.

Before rxved writes stored user memory, the destination must be readable
back afterwards: CLAUDE.md's fence requires the banks a write will touch
to be read in full and written to a file before a byte goes to the
instrument, unconditionally and first. If that read fails or is
incomplete, nothing is written -- a store that cannot be undone is not
one this program performs -- so an incomplete sweep of those banks is a
refusal (:class:`BackupRefused`), never a warning a caller may wave
through. A backup with holes in it would leave the very slots a writer
is about to overwrite unprotected.

By default the sweep covers all three user banks, which is what the
CLI's ``db-restore`` uses. A caller that writes only one bank (a
``db-load``, or an undo of one) names only that bank, so only that bank
is read: the destination of such a write is that one bank, and reading
the others would only add minutes to the sweep.

This module is the one shared implementation of that step, for the CLI's
``db-restore``, a future batch writer and the TUI alike. It only reads:
the sole device method called is ``read_record``, once per slot, through
:func:`xv.capture.capture`. Nothing is ever written to the instrument
here; the caller writes only after this function has returned a complete
backup.

It also owns the changed-slot record written beside a backup after a
load lands (:func:`record_changed_slots`), so the CLI and the TUI write
the same ``<backup>.changed.json`` file: that is a local file write only,
never a write to the instrument, and a failure to write it is returned
as a message for the caller to report rather than raised. The backup
itself takes an optional caller-owned ``lock`` forwarded to every
capture read, taken per read, so a shutdown can step in between reads
but never inside one.

``xv/`` must not import ``rxved/``, so a refusal is raised as
:class:`BackupRefused` rather than the CLI's ``UsageError``; callers
translate it into their own refusal at their own boundary.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Protocol

from xv import banks
from xv import capture as cap
from xv import messages
from xv import syxdb as libdb

__all__ = ["BackupRefused", "BackupResult", "backup_user_banks", "record_changed_slots"]


class BackupRefused(ValueError):
    """The backup could not be taken, so nothing may be written."""


@dataclass(frozen=True)
class BackupResult:
    """A complete pre-write backup of the banks named, with what the sweep found."""

    path: str
    count: int  # records written to the backup file for the banks named
    outcome: cap.CaptureOutcome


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


def record_changed_slots(path: str, bank_id: str, slots: Sequence[int]) -> str:
    """Write ``<path>.changed.json``; return "" on success, else a message.

    The caller prints the message: an xv module does not write to stderr
    on its own, and a failed record must not undo a load that landed --
    it only means the undo command is unavailable for that run.
    """
    changed_path = f"{path}.changed.json"
    payload = {"bank": bank_id, "slots": list(slots), "written": len(slots)}
    try:
        with open(changed_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
    except OSError as exc:
        return (
            f"could not write changed-slot record {changed_path}: {exc}; "
            "the undo command is unavailable for this load"
        )
    return ""


def backup_user_banks(
    device: _RecordDevice,
    path: str,
    *,
    banks: Sequence[str] = cap.CAPTURABLE_BANKS,
    progress: Callable[[banks.Slot, int, int, int, int], None] | None = None,
    cancel: threading.Event | None = None,
    lock: _LockLike | None = None,
) -> BackupResult:
    """Read the named user banks into ``path`` before anything is written.

    Unconditional and first, as the fence requires. ``banks`` names the
    banks the sweep covers: by default all three user banks
    (:data:`xv.capture.CAPTURABLE_BANKS`), which is what ``db-restore``
    uses; a load or an undo passes only the one bank it will write. A
    bank that cannot be captured makes :func:`xv.capture.selection`
    raise ``ValueError``, which propagates as-is -- it is a caller
    mistake, not a refusal. ``path`` must not already exist -- a backup
    never overwrites another file -- and the sweep of the banks named
    must be complete: a cancelled sweep, any failed or unattempted
    slot, or no records at all is a :class:`BackupRefused`, as is a
    failure to write the backup file itself. In every refusal case
    nothing has been written to the instrument, and a half-written
    backup file is removed (after the store is closed) rather than left
    behind looking like a usable backup.

    One request per slot goes through :func:`xv.capture.capture`;
    ``progress`` is passed straight through to it when given, so callers
    print their own lines, and ``cancel`` likewise stops the sweep.
    ``lock``, when given, is the caller's and is forwarded to the
    capture, which hands it to every read: it is taken per read, so a
    shutdown can step in between reads but never inside one. This
    function only reads the instrument.
    """
    if os.path.exists(path):
        raise BackupRefused(f"{path} already exists; choose a fresh --backup path")
    selection = cap.selection(banks)
    outcome = cap.capture(
        device, selection, progress=progress, cancel=cancel, lock=lock
    )
    if outcome.cancelled:
        raise BackupRefused(
            f"backup cancelled after {outcome.attempted}/{outcome.planned} "
            f"request(s); nothing was written to the instrument"
        )
    if outcome.failures or outcome.unattempted or not outcome.records:
        details = "; ".join(
            f"{failure.slot}: {failure.reason}" for failure in outcome.failures
        )
        raise BackupRefused(
            f"backup incomplete ({len(outcome.failures)} failed, "
            f"{len(outcome.unattempted)} unattempted); nothing was written "
            f"to the instrument" + (f": {details}" if details else "")
        )
    try:
        store = libdb.store(path)
    except (sqlite3.Error, ValueError, KeyError, OSError) as exc:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise BackupRefused(f"backup could not be written to {path}: {exc}") from exc
    count = 0
    written = False
    try:
        with store.transaction():
            for captured in outcome.records:
                slot = captured.slot
                store.insert_record(
                    captured.body,
                    kind=slot.kind,
                    source_kind="device",
                    source_path="",
                    source_slot=slot.number,
                    source_label=slot.bank_id,
                )
        count = store.count()
        written = True
    except (sqlite3.Error, ValueError, KeyError) as exc:
        raise BackupRefused(f"backup could not be written to {path}: {exc}") from exc
    finally:
        # Closed before the half-written file is removed: a Windows host
        # will not unlink a file that is still open.
        store.close()
        if not written:
            with contextlib.suppress(OSError):
                os.unlink(path)
    return BackupResult(path=path, count=count, outcome=outcome)
