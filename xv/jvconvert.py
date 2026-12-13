# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
# The temporary-patch address is that already in xv.messages
# (temporary_patch_address), transcribed from Roland's own "MIDI
# Implementation" chapter of the XV-2020 Owner's Manual (Roland
# Corporation, 2003), OM p. 146. The sweep pattern is xv.capture's.
# The JV-1080 frames it sends through the bridge are xv.jv's; see
# docs/RESOLUTION_NOTES.md §19-§20.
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

"""Device-only conversion of JV-1080 patches through the unit itself.

The XV-2020 converts a JV-1080 patch when its frames are sent to the JV
temporary area, and the converted XV patch then sits in the XV edit
buffer (the temporary patch, 948 bytes). Converting therefore replaces
the user's unsaved edit buffer, so this sweep snapshots that buffer
first and always restores it afterwards: the snapshot is read back
through ``load_temporary_patch`` and compared byte for byte with what
was there before, and a restore that fails or differs is reported
loudly in the outcome -- ``restored`` false with the reason named --
never folded into success.

Device-only by construction: the only device methods called are
``read_record``, ``convert_jv_patch`` and ``load_temporary_patch`` --
no file, database or UI access. What is written is the edit buffer
only, via the bridge's allowlisted JV temporary frames; stored user
memory is never addressed. Pacing is the caller's job: pass
:data:`JV_PACE` to ``device.pace()`` before calling, since 0.1 s is
the only send pace proven on this unit (RESOLUTION_NOTES §15/§19) and
this module invents no gap of its own.

A timeout stops the whole sweep. Silence from the unit cannot be told
apart from a wrong port, a wrong device ID, Rx Exclusive off or a busy
unit, and a unit that has gone silent mid-sweep must not be pushed
further (at 20 ms pacing it wedged until a power cycle, §15); the
remaining patches are reported unattempted instead. A checksum
failure, a :class:`~xv.bridge.DeviceError` or an :class:`OSError`
fails one patch and the sweep carries on. Cancellation is checked
before each conversion and again after it, so a cancel set during a
conversion discards that result rather than reporting it. Programming
errors are never caught.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from types import TracebackType
from typing import Protocol

from xv import jv, messages
from xv.bridge import DEFAULT_TIMEOUT, DeviceError

__all__ = [
    "JV_PACE",
    "ConvertFailure",
    "ConvertOutcome",
    "ConvertedPatch",
    "convert",
]

#: The only send pace proven on this unit, in seconds
#: (RESOLUTION_NOTES §15/§19); callers apply it with ``device.pace()``.
JV_PACE: float = 0.1


class _LockLike(Protocol):
    """A context-manager lock handed through to the device untouched."""

    def __enter__(self) -> object: ...

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> object: ...


class _ConvertDevice(Protocol):
    """What a conversion sweep asks of a device, and nothing else."""

    def read_record(
        self,
        kind: str,
        base: messages.Address,
        *,
        timeout: float,
        lock: _LockLike | None,
    ) -> bytes: ...

    def load_temporary_patch(
        self,
        body: bytes,
        *,
        verify: bool = True,
        timeout: float | None = None,
    ) -> list[str]: ...

    def convert_jv_patch(
        self,
        patch: jv.JvPatch,
        *,
        timeout: float,
        lock: _LockLike | None,
    ) -> bytes: ...


@dataclass(frozen=True)
class ConvertedPatch:
    """One JV patch the unit converted, and the XV patch it became."""

    index: int  # position in the input sequence, 0-based
    patch: jv.JvPatch
    body: bytes  # the 948-byte XV patch
    non_internal: tuple[int, ...]  # jv.non_internal_tones(patch)


@dataclass(frozen=True)
class ConvertFailure:
    """One patch that was sent and did not yield a converted patch."""

    index: int
    patch: jv.JvPatch
    reason: str


@dataclass(frozen=True)
class ConvertOutcome:
    """What a sweep did, including what it never attempted.

    ``restored`` is ``None`` when nothing was sent, so no restore was
    needed; ``True`` when the snapshot was loaded back and read back
    identical; ``False`` when the restore failed or differed, with
    ``restore_detail`` saying what went wrong.
    """

    records: tuple[ConvertedPatch, ...]
    failures: tuple[ConvertFailure, ...]
    unattempted: tuple[int, ...]  # input indices never sent
    cancelled: bool
    planned: int
    attempted: int
    stopped_by_timeout: bool
    snapshot_error: str  # "" when the snapshot was taken; else why nothing was sent
    restored: bool | None
    restore_detail: str  # "" on success/None; else what went wrong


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


def _buffer_name(body: bytes) -> str:
    """The edit buffer's name field: printable ASCII, else ``?``."""
    return "".join(
        chr(byte) if 0x20 <= byte <= 0x7E else "?" for byte in body[:12]
    ).rstrip()


def _restore(
    device: _ConvertDevice,
    snapshot: bytes,
    *,
    timeout: float,
    lock: _LockLike | None,
) -> tuple[bool, str]:
    """Put the snapshot back and verify it, turning failures into a verdict.

    Every expected failure -- a timeout (an ``OSError`` subclass), a
    bad checksum, a device error or a transport error -- becomes
    ``(False, reason)`` here, so a failed restore is reported in the
    outcome and never raised over it. Anything else is a programming
    error and propagates.
    """
    temporary = messages.temporary_patch_address()
    try:
        if lock is not None:
            with lock:
                mismatched = device.load_temporary_patch(snapshot)
        else:
            mismatched = device.load_temporary_patch(snapshot)
        back = device.read_record("patch", temporary, timeout=timeout, lock=lock)
    except (messages.XvChecksumError, DeviceError, OSError) as exc:
        return False, _reason(exc)
    details: list[str] = []
    if mismatched:
        details.append(
            "blocks did not read back identical after the restore: "
            + ", ".join(mismatched)
        )
    if bytes(back) != snapshot:
        details.append("read-back differs from the snapshot")
    if details:
        return False, "; ".join(details)
    return True, ""


def convert(
    device: _ConvertDevice,
    patches: Sequence[jv.JvPatch],
    *,
    cancel: threading.Event | None = None,
    closing: Callable[[], bool] | None = None,
    progress: Callable[[jv.JvPatch, int, int, int, int], None] | None = None,
    lock: _LockLike | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> ConvertOutcome:
    """Convert every patch in ``patches`` through the unit, one by one.

    Device-only: the device methods called are ``read_record`` (the
    snapshot, and the restore's read-back), ``convert_jv_patch`` (once
    per attempted patch, with ``timeout`` and the caller's ``lock``
    handed through unchanged) and ``load_temporary_patch`` (the
    restore, under ``lock`` when one is given). The edit buffer is
    snapshotted before anything is sent; if that read fails, nothing
    is sent and the outcome says why in ``snapshot_error``.

    ``attempted`` counts conversions actually made and ``planned`` is
    ``len(patches)``; patches never sent are named by index in
    ``unattempted``, so a partial sweep cannot look complete. A
    timeout fails that patch, stops the sweep -- the unit has gone
    silent and must not be pushed further -- and leaves the rest
    unattempted; checksum, device and transport failures fail one
    patch and the sweep continues. A converted patch whose name field
    is not the JV patch's own name is a failure: the unit did not take
    that patch. ``cancel`` and ``closing()`` are checked before each
    conversion and again after it; set during a conversion, that
    result is discarded -- neither a record nor a failure -- and the
    rest are unattempted.

    Whatever happened, the snapshot is restored and verified in a
    ``finally`` whenever anything was attempted -- including when a
    ``KeyboardInterrupt`` is propagating, which then continues. The
    restore's verdict lands in ``restored``/``restore_detail``; a
    failed restore never raises over the outcome.

    ``progress(patch, attempted, planned, failures, unattempted)`` is
    called before each conversion, with the counts so far:
    ``attempted`` includes the conversion about to be made.
    """
    planned_patches = tuple(patches)
    planned = len(planned_patches)
    temporary = messages.temporary_patch_address()
    try:
        snapshot = bytes(
            device.read_record("patch", temporary, timeout=timeout, lock=lock)
        )
    except (messages.XvChecksumError, DeviceError, OSError) as exc:
        return ConvertOutcome(
            records=(),
            failures=(),
            unattempted=tuple(range(planned)),
            cancelled=False,
            planned=planned,
            attempted=0,
            stopped_by_timeout=False,
            snapshot_error=_reason(exc),
            restored=None,
            restore_detail="",
        )

    found: list[ConvertedPatch] = []
    failures: list[ConvertFailure] = []
    unattempted: list[int] = []
    attempted = 0
    cancelled = False
    stopped_by_timeout = False
    restored: bool | None = None
    restore_detail = ""

    try:
        for index, patch in enumerate(planned_patches):
            if _stopped(cancel, closing):
                cancelled = True
                unattempted.extend(range(index, planned))
                break
            attempted += 1
            if progress is not None:
                progress(patch, attempted, planned, len(failures), len(unattempted))
            try:
                body = device.convert_jv_patch(patch, timeout=timeout, lock=lock)
            except TimeoutError as exc:
                failures.append(ConvertFailure(index, patch, _reason(exc)))
                stopped_by_timeout = True
                unattempted.extend(range(index + 1, planned))
                break
            except (messages.XvChecksumError, DeviceError, OSError) as exc:
                failures.append(ConvertFailure(index, patch, _reason(exc)))
                continue
            if bytes(body[:12]) != bytes(patch.name_bytes):
                failures.append(
                    ConvertFailure(
                        index,
                        patch,
                        "the unit did not take this patch: the edit "
                        f"buffer's name is {_buffer_name(bytes(body))!r}, "
                        f"not {patch.name!r}",
                    )
                )
                continue
            if _stopped(cancel, closing):
                cancelled = True
                unattempted.extend(range(index + 1, planned))
                break
            found.append(
                ConvertedPatch(
                    index=index,
                    patch=patch,
                    body=bytes(body),
                    non_internal=jv.non_internal_tones(patch),
                )
            )
    finally:
        if attempted > 0:
            restored, restore_detail = _restore(
                device, snapshot, timeout=timeout, lock=lock
            )

    return ConvertOutcome(
        records=tuple(found),
        failures=tuple(failures),
        unattempted=tuple(unattempted),
        cancelled=cancelled,
        planned=planned,
        attempted=attempted,
        stopped_by_timeout=stopped_by_timeout,
        snapshot_error="",
        restored=restored,
        restore_detail=restore_detail,
    )
