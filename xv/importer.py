# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
# The content-first dispatch and the .sqs span handling follow emorphed's
# emu/importer.py (emorphed contributors), GPL-2.0-or-later.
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

"""Reading one file into ordered records and diagnostics.

This is the library's reading half, not its storing half. It answers what
a file held -- every assembled record in completion order, plus a plain
account of everything that was *not* one -- and leaves duplicate policy,
names and the database to callers. Two occurrences of the same slot are two
entries here on purpose.

Dispatch is by content, never by suffix:

* ``MThd`` is a Standard MIDI File, read by :mod:`xv.smf` and then
  assembled;
* a MidiQuest ``LIST`` container goes through :mod:`vinsynlib.sysex`;
* a first byte of ``F0`` is a raw SysEx stream;
* ``XVLibrarianFile`` and ``SVD0`` are recognised containers this build
  does not read, refused by name; anything else is an unknown container.

Every source's frames are handed to :func:`xv.records.assemble` exactly
once, so records may complete across segments (a bank boundary in an
``.sqs``, a track boundary in an SMF is still one stream per track, but the
assembly is shared). Nothing here rewrites the input: the file is read once
and never modified.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from vinsynlib import sysex

from xv import records, smf

__all__ = [
    "ImportIssue",
    "ImportSource",
    "ImportedRecord",
    "read_import",
]

#: A Standard MIDI File announces itself with this chunk id.
_MTHD = b"MThd"

_SYSEX_START = b"\xf0"

#: Recognised containers this build refuses by name, before any other work.
_XVL_MAGIC = b"XVLibrarianFile"
_SVD_MAGIC = b"SVD0"
_SVD_OFFSET = 2


@dataclass(frozen=True)
class ImportedRecord:
    """One whole record, with the area and origin it came from.

    ``slot`` is the region-local display number (1-based) or ``None`` for a
    temporary area. ``first_frame_ordinal`` and ``segment`` are the
    provenance of the first block that arrived: an SMF event ordinal and
    ``track N``, a per-segment frame ordinal and ``FORM N`` for an ``.sqs``
    bank, or a stream frame ordinal and ``None``.
    """

    kind: str
    slot: int | None
    area_label: str
    body: bytes
    first_frame_ordinal: int
    segment: str | None
    device_byte: int


@dataclass(frozen=True)
class ImportIssue:
    """One thing a source could not turn into a record, and where it was."""

    location: str
    category: str
    detail: str


@dataclass(frozen=True)
class ImportSource:
    """What one file held, in source order, with its diagnostics."""

    path: str
    format: str
    records: tuple[ImportedRecord, ...]
    issues: tuple[ImportIssue, ...]
    foreign: int
    other_roland: int
    other_xv: int
    escapes: int
    native_bodies: int = 0
    mixed_bodies: int = 0
    dropped: int = 0


@dataclass
class _Tally:
    """A growing account while one source is walked."""

    inputs: list[records.FrameInput] = field(default_factory=list)
    issues: list[ImportIssue] = field(default_factory=list)


def _frame_location(label: str, ordinal: int) -> str:
    return f"{label} frame {ordinal}" if label else f"frame {ordinal}"


def _add_span(tally: _Tally, data: bytes, segment: str | None, label: str) -> None:
    """Walk one byte span once, keeping complete frames and naming the rest."""
    split = sysex.split_frames_resync(data)
    if split.skipped:
        tally.issues.append(
            ImportIssue(
                location=label or "stream",
                category="skipped",
                detail=(f"{split.skipped} bytes outside any complete F0 ... F7 frame"),
            )
        )
    for ordinal, frame in enumerate(split.frames, start=1):
        location = _frame_location(label, ordinal)
        if frame.error == sysex.UNTERMINATED_FRAME:
            tally.issues.append(
                ImportIssue(
                    location=location,
                    category="unterminated",
                    detail=frame.error,
                )
            )
            continue
        tally.inputs.append(
            records.FrameInput(
                frame=frame.data,
                location=location,
                ordinal=ordinal,
                segment=segment,
            )
        )


def _imported(record: records.Record) -> ImportedRecord:
    """One assembled record, field for field, in the importer's vocabulary."""
    return ImportedRecord(
        kind=record.kind,
        slot=record.slot,
        area_label=record.area_label,
        body=record.body,
        first_frame_ordinal=record.first_ordinal,
        segment=record.segment,
        device_byte=record.device_byte,
    )


def _assembled(
    path: str,
    source_format: str,
    tally: _Tally,
    *,
    escapes: int = 0,
    native_bodies: int = 0,
    mixed_bodies: int = 0,
    dropped: int = 0,
) -> ImportSource:
    """Assemble every frame once and fold the counters into one source."""
    assembly = records.assemble(tally.inputs)
    issues = [
        *tally.issues,
        *(
            ImportIssue(
                location=issue.location,
                category=issue.category,
                detail=issue.detail,
            )
            for issue in assembly.issues
        ),
    ]
    return ImportSource(
        path=path,
        format=source_format,
        records=tuple(_imported(record) for record in assembly.records),
        issues=tuple(issues),
        foreign=assembly.foreign,
        other_roland=assembly.other_roland,
        other_xv=assembly.other_xv,
        escapes=escapes,
        native_bodies=native_bodies,
        mixed_bodies=mixed_bodies,
        dropped=dropped,
    )


def _read_mid(path: str, data: bytes) -> ImportSource:
    """A Standard MIDI File: every extracted message, then one assembly."""
    result = smf.read_smf(data)
    tally = _Tally()
    for issue in result.issues:
        tally.issues.append(
            ImportIssue(
                location=f"track {issue.track} event {issue.event}",
                category=issue.category,
                detail=issue.detail,
            )
        )
    for message in result.messages:
        tally.inputs.append(
            records.FrameInput(
                frame=message.data,
                location=f"track {message.track} event {message.event}",
                ordinal=message.event,
                segment=f"track {message.track}",
            )
        )
    return _assembled(path, "mid", tally, escapes=result.escapes)


def _read_sqs(path: str, data: bytes) -> ImportSource:
    """A MidiQuest container: its bank spans once, then one assembly."""
    source = sysex.read_sqs_bytes(data)
    tally = _Tally()
    joined = b"".join(source.banks)
    if source.stream.endswith(joined):
        # In the listed dialect the frames before the first FORM are in
        # ``stream`` but in no bank. They are a prefix, not a second copy of
        # the banks: peel them off once, then walk each bank once.
        prefix = source.stream[: len(source.stream) - len(joined)]
        if prefix:
            _add_span(tally, prefix, None, "unassigned")
        for ordinal, bank in enumerate(source.banks, start=1):
            _add_span(tally, bank, f"FORM {ordinal}", f"FORM {ordinal}")
    else:
        # The payloads do not line up with the stream, so the bank
        # association cannot be trusted. Read the stream once rather than
        # guess offsets, and say what was lost.
        _add_span(tally, source.stream, None, "")
        tally.issues.append(
            ImportIssue(
                location="container",
                category="banks",
                detail=(
                    "the bank payloads are not a suffix of the container "
                    "stream; records are unassigned to FORMs"
                ),
            )
        )
    if source.native_bodies:
        tally.issues.append(
            ImportIssue(
                location="container",
                category="native",
                detail=(
                    f"{source.native_bodies} native body/bodies without a "
                    "complete SysEx frame were skipped"
                ),
            )
        )
    if source.dropped:
        tally.issues.append(
            ImportIssue(
                location="container",
                category="dropped",
                detail=(
                    f"{source.dropped} bytes were dropped while resyncing "
                    "the container scan"
                ),
            )
        )
    if not source.stream:
        tally.issues.append(
            ImportIssue(
                location="container",
                category="empty",
                detail="the container carried no SysEx frames",
            )
        )
    return _assembled(
        path,
        "sqs",
        tally,
        native_bodies=source.native_bodies,
        mixed_bodies=source.mixed_bodies,
        dropped=source.dropped,
    )


def _read_raw(path: str, data: bytes) -> ImportSource:
    """A raw SysEx stream: one span, then one assembly."""
    tally = _Tally()
    _add_span(tally, data, None, "")
    return _assembled(path, "syx", tally)


def read_import(path: str) -> ImportSource:
    """Read one file into ordered records and diagnostics.

    The file is read once. Content decides the format first: ``MThd`` is an
    SMF whatever the suffix, a ``LIST`` container goes to the shared ``.sqs``
    reader, and anything else must begin with the ``F0`` of a raw SysEx
    stream. A recognised container this build cannot read is refused by
    name, and an unrecognised one is an unknown container -- all as
    :class:`ValueError`, before any caller opens a database. A malformed or
    native ``.sqs`` raises the shared reader's own ``ValueError`` or
    ``SqsUnsupported``. A partly damaged source returns the records it could
    prove plus an issue for each refusal.
    """
    with open(path, "rb") as handle:
        data = handle.read()
    if data.startswith(_MTHD):
        return _read_mid(path, data)
    if sysex.is_sqs(data):
        return _read_sqs(path, data)
    if data.startswith(_SYSEX_START):
        return _read_raw(path, data)
    if data.startswith(_XVL_MAGIC):
        raise ValueError("Roland XV Librarian (.xvl) is not read")
    if data[_SVD_OFFSET : _SVD_OFFSET + len(_SVD_MAGIC)] == _SVD_MAGIC:
        raise ValueError("Roland SVD is not read")
    if not data:
        raise ValueError("unknown container: the file is empty")
    raise ValueError(f"unknown container: starts with {data[:8]!r}")
