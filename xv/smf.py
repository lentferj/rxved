# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
#
# The Standard MIDI File chunk layout and event grammar implemented here are
# transcribed as data from the MIDI 1.0 specification's "Standard MIDI Files
# 1.0" document (MIDI Manufacturers Association). No code is taken from any
# other SMF parser.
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

"""Extract complete SysEx messages from a Standard MIDI File, bounded.

This is a reader, not a MIDI player. It walks an ``MThd`` file chunk by chunk
and returns only complete ``F0 ... F7`` byte strings, with provenance, plus
diagnostics. Delta times are read to be skipped: timing, tempo and the
``division`` field are never interpreted.

What it guarantees:

- The input is never modified, and every read is bounds-checked against the
  chunk or file it belongs to. There is no resynchronisation and no guessing.
- ``MThd`` must be at least 8 bytes, carry the ``MThd`` tag, declare a length
  of at least 6, and fit in the buffer. Extra header bytes are skipped. Only
  formats 0, 1 and 2 are read; ``ntrks`` is read but not trusted, because
  chunks are walked by their declared length.
- An unknown chunk type is skipped. A chunk whose declared length runs past
  the end of the buffer is an issue, and parsing stops there.
- Each ``MTrk`` chunk is parsed independently. A malformed VLQ, a truncated
  event or a system-common status ends that track with an issue and leaves
  the messages of earlier tracks intact.
- Variable-length quantities are at most four bytes. An over-long one, or
  one that runs past the track, is an issue.
- Channel messages honour running status (two data bytes, or one for
  ``Cn``/``Dn``). Running status is kept across SysEx and escape events and
  cancelled by a meta event. A data byte with no status behind it is an
  issue.
- ``FF type len data`` meta events are skipped; ``FF 2F`` (end of track)
  ends the track, and the rest of that chunk is ignored.
- ``F0 len payload`` starts a SysEx message. Following ``F7 len payload``
  events can continue it. Complete concatenated frames are separated, and
  malformed status bytes are reported rather than incorporated into a frame.
- ``F7`` outside a continuation is a counted escape of raw MIDI bytes.
  Complete SysEx frames in it are extracted; incomplete or malformed frames
  are reported. Other escaped bytes are not interpreted.

``track`` and ``event`` ordinals are 1-based. File-level issues (header and
chunk problems) use track 0 and event 0. ``category`` is one of ``header``,
``chunk``, ``vlq``, ``truncated``, ``status`` or ``unterminated``.
"""

from __future__ import annotations

from dataclasses import dataclass

from xv.messages import SYSEX_END, SYSEX_START

__all__ = ["SmfIssue", "SmfMessage", "SmfResult", "read_smf"]

_MTHD = b"MThd"
_MTRK = b"MTrk"
_META = 0xFF
_END_OF_TRACK = 0x2F
_MAX_VLQ_BYTES = 4
_MIDI_FORMATS = (0, 1, 2)


@dataclass(frozen=True)
class SmfMessage:
    """One complete SysEx message, and where it began.

    ``data`` is the whole ``F0 ... F7`` byte string. ``track`` and ``event``
    are 1-based ordinals; for a message split over several SMF events,
    ``event`` is the event that started it.
    """

    data: bytes
    track: int
    event: int


@dataclass(frozen=True)
class SmfIssue:
    """One malformed part of the file that was skipped or stopped parsing.

    File-level issues use ``track == event == 0``. Otherwise ``event`` is the
    1-based event ordinal being parsed when the problem was found.
    """

    track: int
    event: int
    category: str
    detail: str


@dataclass(frozen=True)
class SmfResult:
    """Everything the reader extracted, and everything it rejected."""

    messages: tuple[SmfMessage, ...]
    issues: tuple[SmfIssue, ...]
    escapes: int


class _TrackStop(Exception):
    """A malformed event that ends the current track only."""

    def __init__(self, category: str, detail: str, event: int) -> None:
        super().__init__(detail)
        self.category = category
        self.detail = detail
        self.event = event


def _read_vlq(data: bytes, pos: int, event: int) -> tuple[int, int]:
    """Read one variable-length quantity; return its value and new position.

    At most four bytes. Raises :class:`_TrackStop` when the quantity is longer
    than that, or when it runs past the end of ``data``.
    """
    value = 0
    for _ in range(_MAX_VLQ_BYTES):
        if pos >= len(data):
            raise _TrackStop(
                "truncated", "variable-length quantity runs past the end", event
            )
        byte = data[pos]
        pos += 1
        value = (value << 7) | (byte & 0x7F)
        if not byte & 0x80:
            return value, pos
    raise _TrackStop("vlq", "variable-length quantity is longer than four bytes", event)


class _TrackParser:
    """One ``MTrk`` chunk, parsed independently of every other track."""

    def __init__(self, body: bytes, track: int) -> None:
        self.body = body
        self.track = track
        self.pos = 0
        self.event = 0
        self.running: int | None = None
        self.pending: bytearray | None = None
        self.pending_event = 0
        self.messages: list[SmfMessage] = []
        self.issues: list[SmfIssue] = []
        self.escapes = 0

    def run(self) -> None:
        """Parse until the chunk ends, the track ends, or an issue stops it."""
        while self.pos < len(self.body):
            self.event += 1
            try:
                if self._read_event():
                    return
            except _TrackStop as stop:
                self._issue(stop.event, stop.category, stop.detail)
                return
        if self.pending is not None:
            self._issue(
                self.pending_event,
                "unterminated",
                "SysEx message is not terminated by F7 before the track ends",
            )

    def _issue(self, event: int, category: str, detail: str) -> None:
        self.issues.append(SmfIssue(self.track, event, category, detail))

    def _read_event(self) -> bool:
        """Parse one event. Returns True when it ends the track."""
        _, self.pos = _read_vlq(self.body, self.pos, self.event)
        if self.pending is not None and (
            self.pos >= len(self.body) or self.body[self.pos] != SYSEX_END
        ):
            raise _TrackStop(
                "unterminated",
                "SysEx message is not terminated by F7",
                self.pending_event,
            )
        if self.pos >= len(self.body):
            raise _TrackStop("truncated", "event ends after its delta time", self.event)
        status = self.body[self.pos]
        if status < 0x80:
            if self.running is None:
                raise _TrackStop(
                    "status",
                    f"data byte {status:#04x} without a preceding status",
                    self.event,
                )
            self._channel(self.running, first=status)
            return False
        self.pos += 1
        if status < 0xF0:
            self.running = status
            self._channel(status)
            return False
        if status == _META:
            return self._meta()
        if status == SYSEX_START:
            self._sysex_start()
            return False
        if status == SYSEX_END:
            self._sysex_continue()
            return False
        raise _TrackStop(
            "status",
            f"system-common status {status:#04x} is not an SMF event",
            self.event,
        )

    def _channel(self, status: int, first: int | None = None) -> None:
        """Consume a channel message's data bytes."""
        needed = 1 if (status & 0xF0) in (0xC0, 0xD0) else 2
        if first is not None:
            # ``first`` is the data byte that carried the running status; it
            # is still at self.pos and has to be stepped over as well.
            self.pos += 1
            needed -= 1
        for _ in range(needed):
            if self.pos >= len(self.body) or self.body[self.pos] >= 0x80:
                raise _TrackStop(
                    "truncated",
                    f"channel message {status:#04x} is missing data bytes",
                    self.event,
                )
            self.pos += 1

    def _meta(self) -> bool:
        """Skip a meta event. Returns True for end of track."""
        if self.pos >= len(self.body):
            raise _TrackStop("truncated", "meta event is missing its type", self.event)
        meta_type = self.body[self.pos]
        self.pos += 1
        self.running = None
        length, self.pos = _read_vlq(self.body, self.pos, self.event)
        if self.pos + length > len(self.body):
            raise _TrackStop(
                "truncated",
                "meta event data runs past the end of the track",
                self.event,
            )
        self.pos += length
        return meta_type == _END_OF_TRACK

    def _payload(self, length: int, what: str) -> bytes:
        if self.pos + length > len(self.body):
            raise _TrackStop(
                "truncated", f"{what} data runs past the end of the track", self.event
            )
        payload = self.body[self.pos : self.pos + length]
        self.pos += length
        return payload

    def _sysex_start(self) -> None:
        length, self.pos = _read_vlq(self.body, self.pos, self.event)
        payload = self._payload(length, "SysEx event")
        self.pending = bytearray((SYSEX_START,))
        self.pending_event = self.event
        self._sysex_bytes(payload)

    def _sysex_continue(self) -> None:
        length, self.pos = _read_vlq(self.body, self.pos, self.event)
        payload = self._payload(length, "SysEx continuation")
        pending = self.pending
        if pending is None:
            self.escapes += 1
            self._escape_bytes(payload)
            return
        self._sysex_bytes(payload)

    def _sysex_bytes(self, payload: bytes) -> None:
        """Consume SysEx packets, accepting only explicit frame boundaries."""
        for byte in payload:
            if self.pending is None:
                if byte != SYSEX_START:
                    raise _TrackStop(
                        "status",
                        "data after SysEx end is not a new F0 frame",
                        self.event,
                    )
                self.pending = bytearray((SYSEX_START,))
                self.pending_event = self.event
            elif byte == SYSEX_END:
                self.pending.append(byte)
                self._emit(bytes(self.pending), self.pending_event)
                self.pending = None
            elif byte >= 0x80:
                raise _TrackStop(
                    "status",
                    f"unexpected status {byte:#04x} inside SysEx",
                    self.event,
                )
            else:
                self.pending.append(byte)

    def _escape_bytes(self, payload: bytes) -> None:
        """Extract self-contained frames from an otherwise opaque escape."""
        start = None
        for index, byte in enumerate(payload):
            if start is None:
                if byte == SYSEX_START:
                    start = index
            elif byte == SYSEX_END:
                self._emit(payload[start : index + 1], self.event)
                start = None
            elif byte >= 0x80:
                self._issue(
                    self.event,
                    "status",
                    f"unexpected status {byte:#04x} inside escaped SysEx",
                )
                # A new F0 is an explicit new frame boundary.
                start = index if byte == SYSEX_START else None
        if start is not None:
            self._issue(
                self.event,
                "unterminated",
                "SysEx frame in escape is not terminated by F7",
            )

    def _emit(self, data: bytes, event: int) -> None:
        self.messages.append(SmfMessage(data=data, track=self.track, event=event))


def _header(raw: bytes, issues: list[SmfIssue]) -> tuple[int, int] | None:
    """Validate ``MThd``; return ``(format, offset after the header)``."""
    if len(raw) < 8:
        issues.append(
            SmfIssue(
                0,
                0,
                "header",
                f"file is {len(raw)} bytes; an MThd chunk needs at least 8",
            )
        )
        return None
    if raw[:4] != _MTHD:
        issues.append(
            SmfIssue(0, 0, "header", f"file starts with {raw[:4]!r}, not b'MThd'")
        )
        return None
    header_length = int.from_bytes(raw[4:8], "big")
    if header_length < 6:
        issues.append(
            SmfIssue(
                0,
                0,
                "header",
                f"MThd length {header_length} is shorter than the required 6",
            )
        )
        return None
    header_end = 8 + header_length
    if header_end > len(raw):
        issues.append(
            SmfIssue(
                0,
                0,
                "header",
                f"MThd declares {header_length} bytes but the file has "
                f"{len(raw) - 8} after the length",
            )
        )
        return None
    midi_format = int.from_bytes(raw[8:10], "big")
    # ntrks and division are part of the header and are read here, but this
    # reader never interprets timing and walks chunks by their declared
    # lengths rather than trusting ntrks.
    _ntrks = int.from_bytes(raw[10:12], "big")
    _division = int.from_bytes(raw[12:14], "big")
    if midi_format not in _MIDI_FORMATS:
        issues.append(
            SmfIssue(
                0,
                0,
                "header",
                f"SMF format {midi_format} is not 0, 1 or 2",
            )
        )
        return None
    return midi_format, header_end


def read_smf(data: bytes) -> SmfResult:
    """Extract every complete SysEx message from a Standard MIDI File.

    Never raises on malformed input: problems are returned as
    :class:`SmfIssue` entries. The input bytes are not modified.
    """
    raw = bytes(data)
    issues: list[SmfIssue] = []
    messages: list[SmfMessage] = []
    escapes = 0
    header = _header(raw, issues)
    if header is None:
        return SmfResult((), tuple(issues), escapes)
    _, pos = header
    track_number = 0
    while pos < len(raw):
        if len(raw) - pos < 8:
            issues.append(
                SmfIssue(
                    0,
                    0,
                    "chunk",
                    f"{len(raw) - pos} trailing bytes are too short for a chunk header",
                )
            )
            break
        chunk_type = raw[pos : pos + 4]
        length = int.from_bytes(raw[pos + 4 : pos + 8], "big")
        start = pos + 8
        end = start + length
        if end > len(raw):
            issues.append(
                SmfIssue(
                    0,
                    0,
                    "chunk",
                    f"chunk {chunk_type!r} declares {length} bytes but only "
                    f"{len(raw) - start} remain",
                )
            )
            break
        if chunk_type == _MTRK:
            track_number += 1
            parser = _TrackParser(raw[start:end], track_number)
            parser.run()
            messages.extend(parser.messages)
            issues.extend(parser.issues)
            escapes += parser.escapes
        pos = end
    return SmfResult(tuple(messages), tuple(issues), escapes)
