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

"""The bounded SMF SysEx reader, against invented files.

Every fixture is built here from the format's own rules; nothing is copied
from a real XV-2020 dump.
"""

import pytest

from xv.smf import SmfMessage, _TrackStop, _read_vlq, read_smf

# An invented, well-formed Roland-shaped SysEx payload. All bytes are 7-bit
# and only the last one is F7; the values mean nothing.
PAYLOAD = b"\x41\x10\x00\x10\x12\x30\x00\x00\x00\x01\xf7"
#: The complete message the reader stores for that payload.
MESSAGE = b"\xf0" + PAYLOAD


# --- a small standard-library SMF writer ------------------------------------


def vlq(value: int) -> bytes:
    """Encode ``value`` as a MIDI variable-length quantity."""
    if not 0 <= value <= 0x0FFFFFFF:
        raise ValueError(f"{value} does not fit a 4-byte VLQ")
    out = bytearray((value & 0x7F,))
    value >>= 7
    while value:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    return bytes(reversed(out))


def event(delta: int, payload: bytes) -> bytes:
    """A delta time followed by raw event bytes."""
    return vlq(delta) + payload


def sysex(payload: bytes, delta: int = 0) -> bytes:
    """An ``F0 len payload`` event."""
    return event(delta, b"\xf0" + vlq(len(payload)) + payload)


def escape(payload: bytes, delta: int = 0) -> bytes:
    """An ``F7 len payload`` event."""
    return event(delta, b"\xf7" + vlq(len(payload)) + payload)


def meta(meta_type: int, payload: bytes = b"", delta: int = 0) -> bytes:
    """A meta event."""
    return event(delta, bytes((0xFF, meta_type)) + vlq(len(payload)) + payload)


END_OF_TRACK = meta(0x2F)


def track(*events: bytes) -> bytes:
    """An ``MTrk`` chunk around already-encoded events."""
    body = b"".join(events)
    return b"MTrk" + len(body).to_bytes(4, "big") + body


def smf(
    midi_format: int,
    *chunks: bytes,
    ntrks: int | None = None,
    division: int = 96,
    extra_header: bytes = b"",
) -> bytes:
    """An ``MThd`` header around chunks (tracks, junk, or deliberately bad)."""
    header = (
        midi_format.to_bytes(2, "big")
        + (len(chunks) if ntrks is None else ntrks).to_bytes(2, "big")
        + division.to_bytes(2, "big")
        + extra_header
    )
    return b"MThd" + len(header).to_bytes(4, "big") + header + b"".join(chunks)


# --- the reader ------------------------------------------------------------


class TestVlq:
    @pytest.mark.parametrize(
        ("encoded", "value"),
        [
            (b"\x00", 0),
            (b"\x7f", 0x7F),
            (b"\x81\x00", 0x80),
            (b"\xff\xff\xff\x7f", 0x0FFFFFFF),
        ],
    )
    def test_values(self, encoded, value):
        assert _read_vlq(encoded, 0, 1) == (value, len(encoded))

    def test_over_long_is_refused(self):
        with pytest.raises(_TrackStop) as caught:
            _read_vlq(b"\x81\x80\x80\x80\x00", 0, 1)
        assert caught.value.category == "vlq"

    def test_past_end_is_refused(self):
        with pytest.raises(_TrackStop) as caught:
            _read_vlq(b"\x81", 0, 1)
        assert caught.value.category == "truncated"

    @pytest.mark.parametrize(
        "delta", [b"\x00", b"\x7f", b"\x81\x00", b"\xff\xff\xff\x7f"]
    )
    def test_every_legal_delta_form_parses_end_to_end(self, delta):
        body = delta + b"\xf0" + vlq(len(PAYLOAD)) + PAYLOAD
        result = read_smf(smf(0, track(body)))
        assert result.issues == ()
        assert result.messages == (SmfMessage(MESSAGE, 1, 1),)

    def test_over_long_delta_stops_the_track(self):
        body = b"\x81\x80\x80\x80\x00" + b"\xf0" + vlq(len(PAYLOAD)) + PAYLOAD
        result = read_smf(smf(0, track(body)))
        assert result.messages == ()
        assert [issue.category for issue in result.issues] == ["vlq"]


class TestHeader:
    def test_short_file(self):
        result = read_smf(b"MThd")
        assert result.messages == ()
        assert [issue.category for issue in result.issues] == ["header"]

    def test_bad_magic(self):
        result = read_smf(b"RIFF" + (6).to_bytes(4, "big") + b"\x00" * 6)
        assert [issue.category for issue in result.issues] == ["header"]

    def test_header_shorter_than_six(self):
        result = read_smf(b"MThd" + (4).to_bytes(4, "big") + b"\x00\x01\x00\x01")
        assert [issue.category for issue in result.issues] == ["header"]

    def test_header_overruns_the_buffer(self):
        result = read_smf(b"MThd" + (6).to_bytes(4, "big") + b"\x00\x01")
        assert [issue.category for issue in result.issues] == ["header"]

    def test_unknown_format_is_refused(self):
        result = read_smf(smf(3, track(sysex(PAYLOAD), END_OF_TRACK)))
        assert result.messages == ()
        assert [issue.category for issue in result.issues] == ["header"]

    def test_extra_header_bytes_are_skipped(self):
        data = smf(
            0,
            track(sysex(PAYLOAD), END_OF_TRACK),
            extra_header=b"\xaa\xbb",
        )
        result = read_smf(data)
        assert result.messages == (SmfMessage(MESSAGE, 1, 1),)
        assert result.issues == ()


class TestChunks:
    def test_unknown_chunk_is_skipped(self):
        junk = b"JUNK" + (3).to_bytes(4, "big") + b"abc"
        data = smf(1, junk, track(sysex(PAYLOAD), END_OF_TRACK), ntrks=1)
        result = read_smf(data)
        assert result.messages == (SmfMessage(MESSAGE, 1, 1),)
        assert result.issues == ()

    def test_over_long_chunk_length_is_an_issue_and_stops(self):
        good = track(sysex(PAYLOAD), END_OF_TRACK)
        bad = b"MTrk" + (99).to_bytes(4, "big") + b"\x00\xff\x2f\x00"
        result = read_smf(smf(1, good, bad))
        assert result.messages == (SmfMessage(MESSAGE, 1, 1),)
        assert [issue.category for issue in result.issues] == ["chunk"]

    def test_over_long_chunk_first_keeps_nothing(self):
        bad = b"MTrk" + (10).to_bytes(4, "big") + b"\x00\xff\x2f\x00"
        result = read_smf(smf(0, bad))
        assert result.messages == ()
        assert [issue.category for issue in result.issues] == ["chunk"]


class TestFormats:
    def test_format_0_single_track(self):
        result = read_smf(smf(0, track(sysex(PAYLOAD), END_OF_TRACK)))
        assert result.messages == (SmfMessage(MESSAGE, 1, 1),)
        assert result.issues == ()
        assert result.escapes == 0

    def test_format_1_reads_every_track_in_order(self):
        first = track(sysex(PAYLOAD), END_OF_TRACK)
        second = track(meta(0x03, b"invented"), sysex(PAYLOAD), END_OF_TRACK)
        result = read_smf(smf(1, first, second))
        assert result.messages == (
            SmfMessage(MESSAGE, 1, 1),
            SmfMessage(MESSAGE, 2, 2),
        )
        assert result.issues == ()

    def test_format_2_is_accepted(self):
        result = read_smf(smf(2, track(sysex(PAYLOAD), END_OF_TRACK)))
        assert result.messages == (SmfMessage(MESSAGE, 1, 1),)


class TestEvents:
    def test_complete_payload_ending_f7(self):
        result = read_smf(smf(0, track(sysex(PAYLOAD), END_OF_TRACK)))
        assert result.messages[0].data == b"\xf0" + PAYLOAD
        assert result.messages[0].data[-1] == 0xF7

    def test_concatenated_frames_are_separate(self):
        result = read_smf(smf(0, track(sysex(PAYLOAD + MESSAGE), END_OF_TRACK)))
        assert result.messages == (SmfMessage(MESSAGE, 1, 1),) * 2
        assert result.issues == ()

    @pytest.mark.parametrize("payload", [b"\x01\xf0\x02\xf7", b"\x01\x90\xf7"])
    def test_status_inside_frame_is_reported(self, payload):
        result = read_smf(smf(0, track(sysex(payload), END_OF_TRACK)))
        assert result.messages == ()
        assert [issue.category for issue in result.issues] == ["status"]

    def test_trailing_data_is_not_joined_to_frame(self):
        result = read_smf(smf(0, track(sysex(PAYLOAD + b"\x01"), END_OF_TRACK)))
        assert result.messages == (SmfMessage(MESSAGE, 1, 1),)
        assert [issue.category for issue in result.issues] == ["status"]

    def test_foreign_events_are_skipped(self):
        events = (
            event(0, b"\x90\x3c\x40"),  # note on
            event(0, b"\xc0\x05"),  # program change, one data byte
            event(0, b"\xe0\x00\x40"),  # pitch bend, two data bytes
            meta(0x01, b"invented text"),
            sysex(PAYLOAD),
            END_OF_TRACK,
        )
        result = read_smf(smf(0, track(*events)))
        assert result.messages == (SmfMessage(MESSAGE, 1, 5),)
        assert result.issues == ()

    def test_running_status_across_a_sysex(self):
        events = (
            event(0, b"\x90\x3c\x40"),  # establishes running status 90
            sysex(PAYLOAD),
            event(0, b"\x3c\x40"),  # running status, same note on
            END_OF_TRACK,
        )
        result = read_smf(smf(0, track(*events)))
        assert result.messages == (SmfMessage(MESSAGE, 1, 2),)
        assert result.issues == ()

    def test_running_status_one_data_byte_for_c0(self):
        events = (
            event(0, b"\xc0\x05"),
            event(0, b"\x06"),  # running status program change
            sysex(PAYLOAD),
            END_OF_TRACK,
        )
        result = read_smf(smf(0, track(*events)))
        assert result.issues == ()
        # The SysEx is event 3 only if the one-byte message consumed exactly
        # one data byte.
        assert result.messages == (SmfMessage(MESSAGE, 1, 3),)

    def test_meta_cancels_running_status(self):
        events = (
            event(0, b"\x90\x3c\x40"),
            meta(0x01, b"invented"),
            event(0, b"\x3c\x40"),  # no status behind it any more
        )
        result = read_smf(smf(0, track(*events)))
        assert [issue.category for issue in result.issues] == ["status"]

    def test_system_common_status_is_an_issue(self):
        result = read_smf(smf(0, track(event(0, b"\xf1\x00"), END_OF_TRACK)))
        assert [issue.category for issue in result.issues] == ["status"]


class TestContinuation:
    def test_multi_packet_continuation(self):
        first = b"\x41\x10\x00"
        second = b"\x10\x12"
        third = b"\x30\xf7"
        events = (sysex(first), escape(second), escape(third), END_OF_TRACK)
        result = read_smf(smf(0, track(*events)))
        assert result.messages == (SmfMessage(b"\xf0" + first + second + third, 1, 1),)
        assert result.issues == ()
        assert result.escapes == 0

    def test_empty_continuation_packets_keep_waiting(self):
        events = (
            sysex(b"\x41\x10"),
            escape(b""),
            escape(b"\x00\xf7"),
            END_OF_TRACK,
        )
        result = read_smf(smf(0, track(*events)))
        assert result.messages == (SmfMessage(b"\xf0\x41\x10\x00\xf7", 1, 1),)

    def test_continuation_can_finish_and_start_another_frame(self):
        events = (sysex(PAYLOAD[:3]), escape(PAYLOAD[3:] + MESSAGE), END_OF_TRACK)
        result = read_smf(smf(0, track(*events)))
        assert result.messages == (SmfMessage(MESSAGE, 1, 1), SmfMessage(MESSAGE, 1, 2))
        assert result.issues == ()
        assert result.escapes == 0

    def test_unterminated_when_another_event_arrives(self):
        events = (sysex(b"\x41\x10"), meta(0x01, b"invented"))
        result = read_smf(smf(0, track(*events)))
        assert result.messages == ()
        assert [issue.category for issue in result.issues] == ["unterminated"]

    def test_unterminated_at_track_end(self):
        result = read_smf(smf(0, track(sysex(b"\x41\x10"))))
        assert result.messages == ()
        assert [issue.category for issue in result.issues] == ["unterminated"]


class TestEscape:
    def test_escape_outside_continuation_is_counted_not_stored(self):
        events = (escape(b"\x01\x02\x03"), END_OF_TRACK)
        result = read_smf(smf(0, track(*events)))
        assert result.messages == ()
        assert result.issues == ()
        assert result.escapes == 1

    def test_each_escape_counts(self):
        events = (escape(b"\x01"), escape(b"\x02\xf7"), END_OF_TRACK)
        result = read_smf(smf(0, track(*events)))
        assert result.messages == ()
        assert result.escapes == 2

    def test_complete_frames_in_escape_are_extracted(self):
        result = read_smf(smf(0, track(escape(MESSAGE + MESSAGE), END_OF_TRACK)))
        assert result.messages == (SmfMessage(MESSAGE, 1, 1),) * 2
        assert result.escapes == 1
        assert result.issues == ()

    def test_raw_escape_bytes_around_frame_remain_opaque(self):
        result = read_smf(smf(0, track(escape(b"\x90\x01\x02" + MESSAGE + b"\xf8"))))
        assert result.messages == (SmfMessage(MESSAGE, 1, 1),)
        assert result.escapes == 1
        assert result.issues == ()

    def test_unterminated_escaped_frame_is_reported_not_continued(self):
        result = read_smf(smf(0, track(escape(b"\xf0\x41"), escape(b"\xf7"))))
        assert result.messages == ()
        assert result.escapes == 2
        assert [issue.category for issue in result.issues] == ["unterminated"]

    def test_malformed_escaped_frame_reports_and_recovers_at_new_f0(self):
        result = read_smf(smf(0, track(escape(b"\xf0\x41" + MESSAGE))))
        assert result.messages == (SmfMessage(MESSAGE, 1, 1),)
        assert result.escapes == 1
        assert [issue.category for issue in result.issues] == ["status"]


class TestTruncation:
    def test_sysex_data_past_the_track_end(self):
        result = read_smf(smf(0, track(b"\x00\xf0\x05\x01\x02")))
        assert result.messages == ()
        assert [issue.category for issue in result.issues] == ["truncated"]

    def test_channel_message_missing_data(self):
        result = read_smf(smf(0, track(b"\x00\x90\x3c")))
        assert result.messages == ()
        assert [issue.category for issue in result.issues] == ["truncated"]

    def test_data_byte_without_status(self):
        result = read_smf(smf(0, track(b"\x00\x3c\x40")))
        assert result.messages == ()
        assert [issue.category for issue in result.issues] == ["status"]

    def test_a_broken_track_does_not_hide_later_tracks(self):
        broken = track(b"\x00\xf0\x05\x01")
        good = track(sysex(PAYLOAD), END_OF_TRACK)
        result = read_smf(smf(1, broken, good))
        assert result.messages == (SmfMessage(MESSAGE, 2, 1),)
        assert [issue.category for issue in result.issues] == ["truncated"]
        assert [issue.track for issue in result.issues] == [1]


class TestResult:
    def test_input_bytes_unchanged(self):
        data = smf(0, track(sysex(PAYLOAD), END_OF_TRACK))
        original = bytes(data)
        result = read_smf(data)
        assert data == original
        assert result.messages

    def test_nothing_is_a_clean_empty_result(self):
        result = read_smf(smf(0, track(END_OF_TRACK)))
        assert result.messages == ()
        assert result.issues == ()
        assert result.escapes == 0
