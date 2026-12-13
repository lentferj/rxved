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
* ``XVLibrarianFile`` is a Roland XV Librarian patch library, read by
  :func:`_read_xvl` (measured, not specified: see its docstring);
* ``SVD0`` is a recognised container this build does not read, refused by
  name; anything else is an unknown container.

Every source's frames are handed to :func:`xv.records.assemble` exactly
once, so records may complete across segments (a bank boundary in an
``.sqs``, a track boundary in an SMF is still one stream per track, but the
assembly is shared). Nothing here rewrites the input: the file is read once
and never modified.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass, field

from vinsynlib import sysex

from xv import jv, layouts, records, smf

__all__ = [
    "ImportIssue",
    "ImportSource",
    "ImportedRecord",
    "jv_summary",
    "read_import",
    "sibling_hint",
]

#: A Standard MIDI File announces itself with this chunk id.
_MTHD = b"MThd"

_SYSEX_START = b"\xf0"

#: Recognised containers this build refuses by name, before any other work.
_XVL_MAGIC = b"XVLibrarianFile"
_SVD_MAGIC = b"SVD0"

#: The ``.xvl`` shape, **measured** on three files (one 128-entry, one 65-entry
#: and one 38-entry patch library) and not taken from any Roland document:
#: a 160-byte header -- ``XVLibrarianFile0000`` padded with spaces, the entry
#: count as a big-endian 32-bit number at 0x20 -- then ``count`` entries of 2,040
#: bytes. An entry is a 4-byte big-endian length (2,036 in every entry seen),
#: the 948-byte patch in ``xv.layouts`` block order, and 1,088 further bytes
#: whose meaning is unknown and which are not imported.
_XVL_HEADER = 160
_XVL_COUNT_AT = 0x20
_XVL_ENTRY = 2040
_XVL_ENTRY_LENGTH = 2036
_XVL_VERSION = b"0000"
_XVL_VERSION_AT = len(_XVL_MAGIC)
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
    """What one file held, in source order, with its diagnostics.

    ``jv_patches`` carries assembled JV-compatible patches found in the file,
    in completion order, and ``jv_other`` counts the JV areas that were
    passed over by kind (``"performance"``, ``"rhythm"``, ``"system"``,
    ``"other"``) with counts greater than zero. Both are empty when the
    file held no JV material worth reporting: an ``.xvl`` never has JV
    patches, and JV frames that assemble to nothing leave them empty.
    """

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
    #: Bytes of a container that were read past and not imported, because
    #: their meaning is not known (an ``.xvl`` entry's tail). Not an issue:
    #: nothing was refused, but the report says how much was left behind.
    ignored: int = 0
    #: Assembled JV-compatible patches, carried for a caller that converts them
    #: through a connected XV-2020; never counted in ``records``.
    jv_patches: tuple[jv.JvPatch, ...] = ()
    #: JV areas passed over, by kind, with counts greater than zero.
    jv_other: tuple[tuple[str, int], ...] = ()


@dataclass
class _Tally:
    """A growing account while one source is walked."""

    inputs: list[records.FrameInput] = field(default_factory=list)
    issues: list[ImportIssue] = field(default_factory=list)


def _frame_location(label: str, ordinal: int) -> str:
    return f"{label} frame {ordinal}" if label else f"frame {ordinal}"


def _add_span(tally: _Tally, data: bytes, segment: str | None, label: str) -> None:
    """Walk one byte span once, keeping complete frames and naming the rest."""
    cursor = 0
    skipped = 0
    ordinal = 0
    span_issues: list[ImportIssue] = []
    while cursor < len(data):
        start = data.find(b"\xf0", cursor)
        if start < 0:
            skipped += len(data) - cursor
            break
        skipped += start - cursor
        end = data.find(b"\xf7", start + 1)
        following = data.find(b"\xf0", start + 1)
        ordinal += 1
        location = _frame_location(label, ordinal)
        if end < 0 or (following >= 0 and following < end):
            span_issues.append(
                ImportIssue(location, "unterminated", sysex.UNTERMINATED_FRAME)
            )
            cursor = following if following >= 0 else len(data)
            continue
        tally.inputs.append(
            records.FrameInput(
                frame=data[start : end + 1],
                location=location,
                ordinal=ordinal,
                segment=segment,
            )
        )
        cursor = end + 1
    if skipped:
        tally.issues.append(
            ImportIssue(
                location=label or "stream",
                category="skipped",
                detail=f"{skipped} bytes outside any F0 ... F7 frame",
            )
        )
    tally.issues.extend(span_issues)


def jv_summary(
    patches: int,
    other: Sequence[tuple[str, int]],
    *,
    variants: Sequence[str] = (),
) -> str:
    """One plain sentence for the JV material in a file.

    ``patches`` is a count of assembled JV patches and ``other`` the
    ``(kind, count)`` pairs from :class:`xv.jv.JvAssembly`. Patches are
    convertible only through a connected XV-2020, so they are reported
    here rather than imported; every other JV kind is not convertible.
    """
    counts = dict(other)
    labels = (
        ("performance", "performance(s)"),
        ("rhythm", "rhythm set(s)"),
        ("system", "system block(s)"),
        ("other", "other JV area(s)"),
    )
    not_convertible = ", ".join(
        f"{counts[kind]} {label}" for kind, label in labels if counts.get(kind, 0)
    )
    if patches > 0:
        variant_text = "/".join(sorted(set(variants))) if variants else "JV"
        summary = (
            f"{patches} {variant_text} patch(es), convertible only through a "
            "connected XV-2020 (rxvcli db-jv-import, or the library's I "
            "with the write gate armed); not imported here"
        )
    else:
        summary = "no JV patches"
    if not_convertible:
        summary += f"; not convertible: {not_convertible}"
    return summary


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
    jv_assembly = jv.assemble(tally.inputs)
    has_jv = bool(jv_assembly.patches or jv_assembly.other)
    if has_jv:
        assembly = records.assemble(tally.inputs, quiet_models=frozenset({"6A"}))
    else:
        assembly = records.assemble(tally.inputs)
    issues: list[ImportIssue] = []
    if has_jv:
        issues.append(
            ImportIssue(
                location="file",
                category="jv",
                detail=jv_summary(
                    len(jv_assembly.patches),
                    jv_assembly.other,
                    variants=tuple(p.variant for p in jv_assembly.patches),
                ),
            )
        )
    jv_issues = [
        ImportIssue(
            location=issue.location,
            category=f"jv {issue.category}",
            detail=issue.detail,
        )
        for issue in jv_assembly.issues
    ]
    if has_jv:
        issues.extend(jv_issues)
    issues.extend(tally.issues)
    issues.extend(
        ImportIssue(
            location=issue.location,
            category=issue.category,
            detail=issue.detail,
        )
        for issue in assembly.issues
    )
    if not has_jv:
        issues.extend(jv_issues)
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
        jv_patches=jv_assembly.patches if has_jv else (),
        jv_other=jv_assembly.other if has_jv else (),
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


def _read_xvl(path: str, data: bytes) -> ImportSource:
    """A Roland XV Librarian patch library, entry by entry.

    The format is **measured** (see ``_XVL_HEADER``), so what was measured is
    all that is accepted: the version, a file size equal to the header plus
    ``count`` whole entries, and an entry length of 2,036. Anything else is
    refused by name rather than guessed at -- a rhythm or performance library
    would have another entry width, and reading it as patches would store
    wrong bytes under a right-looking name.

    Each entry's first 948 bytes are one patch, checked by the same
    ``validate_record`` every other path uses. The 1,088 bytes after it are
    not imported; ``ImportSource.ignored`` says how many were left.
    """
    if len(data) < _XVL_HEADER:
        raise ValueError(
            f"XV Librarian file is {len(data)} bytes; its header alone is {_XVL_HEADER}"
        )
    version = data[_XVL_VERSION_AT : _XVL_VERSION_AT + len(_XVL_VERSION)]
    if version != _XVL_VERSION:
        raise ValueError(
            f"XV Librarian file version {version!r} is not one this build has "
            f"measured ({_XVL_VERSION!r})"
        )
    count = int.from_bytes(data[_XVL_COUNT_AT : _XVL_COUNT_AT + 4], "big")
    expected = _XVL_HEADER + count * _XVL_ENTRY
    if len(data) != expected:
        raise ValueError(
            f"XV Librarian file declares {count} entries, so {expected} bytes, but "
            f"is {len(data)}; only patch libraries ({_XVL_ENTRY} bytes per entry) "
            "have been measured"
        )
    patch_bytes = layouts.LAYOUTS["patch"].total
    records_found: list[ImportedRecord] = []
    issues: list[ImportIssue] = []
    for index in range(count):
        start = _XVL_HEADER + index * _XVL_ENTRY
        entry = data[start : start + _XVL_ENTRY]
        location = f"entry {index + 1}"
        length = int.from_bytes(entry[:4], "big")
        if length != _XVL_ENTRY_LENGTH:
            issues.append(
                ImportIssue(
                    location,
                    "xvl",
                    f"declares length {length}, not {_XVL_ENTRY_LENGTH}: not a "
                    "patch entry as measured, not imported",
                )
            )
            continue
        body = entry[4 : 4 + patch_bytes]
        try:
            valid = records.validate_record(body, "patch")
        except ValueError as exc:
            issues.append(ImportIssue(location, "xvl", f"{exc}; not imported"))
            continue
        records_found.append(
            ImportedRecord(
                kind="patch",
                slot=index + 1,
                area_label="XVL",
                body=valid,
                first_frame_ordinal=index + 1,
                segment=None,
                device_byte=0,
            )
        )
    return ImportSource(
        path=path,
        format="xvl",
        records=tuple(records_found),
        issues=tuple(issues),
        foreign=0,
        other_roland=0,
        other_xv=0,
        escapes=0,
        ignored=len(records_found) * (_XVL_ENTRY - 4 - patch_bytes),
    )


def _read_raw(path: str, data: bytes) -> ImportSource:
    """A raw SysEx stream: one span, then one assembly."""
    tally = _Tally()
    _add_span(tally, data, None, "")
    return _assembled(path, "syx", tally)


def sibling_hint(path: str) -> str:
    """Name the XV Librarian libraries beside ``path``, or return nothing.

    A soundset is often sold as a JV ``.syx`` *and* an XV ``.xvl`` of the same
    patches. Pointing from the refused file to its neighbour is a suggestion
    and nothing more: that the two hold the same sounds is not checked.
    """
    folder = os.path.dirname(os.path.abspath(path))
    try:
        found = sorted(
            name for name in os.listdir(folder) if name.lower().endswith(".xvl")
        )
    except OSError:
        return ""
    if not found:
        return ""
    shown = ", ".join(found[:3]) + (
        f" and {len(found) - 3} more" if len(found) > 3 else ""
    )
    return (
        f"an XV Librarian library (.xvl) sits in the same folder ({shown}); "
        "rxved can import that"
    )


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
        return _read_xvl(path, data)
    if data[_SVD_OFFSET : _SVD_OFFSET + len(_SVD_MAGIC)] == _SVD_MAGIC:
        raise ValueError(
            "Roland SVD is not read: rxved reads .syx, .mid, .sqs and .xvl "
            "(open the SVD in Roland's XV Librarian and save it as .xvl)"
        )
    if not data:
        raise ValueError("unknown container: the file is empty")
    raise ValueError(f"unknown container: starts with {data[:8]!r}")
