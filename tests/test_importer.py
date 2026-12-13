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

"""The importer's dispatch, spans and diagnostics, on invented files.

Every fixture is built here or by ``rxved_fixtures`` from the formats' own
rules; nothing is copied from a real dump. The SMF and IFF writers are local
and standard-library only, so this file does not depend on another test
module's helpers.
"""

from pathlib import Path

import pytest

from rxved_fixtures import (
    block_for,
    dt1_frame,
    frames_for_record,
    jv_dt1_frame,
    jv_patch_frames,
    record_for,
    xvl_file,
)
from vinsynlib import sysex
from xv import messages as m
from xv import records
from xv.importer import jv_summary, read_import


# --- a small standard-library SMF writer ------------------------------------


def vlq(value: int) -> bytes:
    """Encode ``value`` as a MIDI variable-length quantity."""
    out = bytearray((value & 0x7F,))
    value >>= 7
    while value:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    return bytes(reversed(out))


def event(delta: int, payload: bytes) -> bytes:
    """A delta time followed by raw event bytes."""
    return vlq(delta) + payload


def sysex_event(payload: bytes, delta: int = 0) -> bytes:
    """An ``F0 len payload`` event."""
    return event(delta, b"\xf0" + vlq(len(payload)) + payload)


def escape_event(payload: bytes, delta: int = 0) -> bytes:
    """An ``F7 len payload`` escape event: raw bytes, not a SysEx message."""
    return event(delta, b"\xf7" + vlq(len(payload)) + payload)


def meta_event(meta_type: int, payload: bytes = b"", delta: int = 0) -> bytes:
    """A meta event."""
    return event(delta, bytes((0xFF, meta_type)) + vlq(len(payload)) + payload)


END_OF_TRACK = meta_event(0x2F)


def track(*events: bytes) -> bytes:
    """An ``MTrk`` chunk around already-encoded events."""
    body = b"".join(events)
    return b"MTrk" + len(body).to_bytes(4, "big") + body


def smf(*tracks: bytes, midi_format: int = 0) -> bytes:
    """An ``MThd`` header around tracks."""
    header = (
        midi_format.to_bytes(2, "big")
        + len(tracks).to_bytes(2, "big")
        + (96).to_bytes(2, "big")
    )
    return b"MThd" + len(header).to_bytes(4, "big") + header + b"".join(tracks)


def frame_event(frame: bytes) -> bytes:
    """One complete ``F0 ... F7`` frame as an SMF SysEx event."""
    return sysex_event(frame[1:])


def smf_of_frames(frames: list[bytes]) -> bytes:
    """One track carrying every frame, then end of track."""
    return smf(track(*(frame_event(frame) for frame in frames), END_OF_TRACK))


# --- a small IFF .sqs writer ------------------------------------------------


def body_chunk(payload: bytes) -> bytes:
    """One ``BODY`` chunk, padded to an even length the IFF way."""
    padding = b"\x00" if len(payload) & 1 else b""
    return b"BODY" + len(payload).to_bytes(4, "big") + payload + padding


def form(*bodies: bytes, type_word: bytes = b"BANK") -> bytes:
    """One ``FORM`` chunk carrying ``BODY`` chunks under ``type_word``."""
    content = b"".join(body_chunk(body) for body in bodies)
    return (
        b"FORM"
        + (len(type_word) + len(content)).to_bytes(4, "big")
        + type_word
        + content
    )


def sqs(*forms: bytes, type_word: bytes = b"SQS ") -> bytes:
    """A ``LIST`` container around already-built ``FORM`` chunks."""
    content = type_word + b"".join(forms)
    return b"LIST" + len(content).to_bytes(4, "big") + content


# --- file helpers ----------------------------------------------------------


def write(tmp_path: Path, name: str, data: bytes) -> str:
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def imported(tmp_path: Path, name: str, data: bytes):
    return read_import(write(tmp_path, name, data))


def categories(source) -> list[str]:
    return [issue.category for issue in source.issues]


def patch_frames(numbers) -> list[bytes]:
    frames: list[bytes] = []
    for number in numbers:
        frames.extend(
            frames_for_record("patch", m.user_patch_address(number), seed=number)
        )
    return frames


# --- SMF -------------------------------------------------------------------


class TestSmf:
    def test_128_patches_in_order(self, tmp_path):
        source = imported(
            tmp_path, "invented.mid", smf_of_frames(patch_frames(range(1, 129)))
        )
        assert source.format == "mid"
        assert [record.slot for record in source.records] == list(range(1, 129))
        assert [record.kind for record in source.records] == ["patch"] * 128
        assert [record.area_label for record in source.records] == ["USER"] * 128
        assert [record.body for record in source.records] == [
            record_for("patch", seed=number) for number in range(1, 129)
        ]
        assert [record.segment for record in source.records] == ["track 1"] * 128
        # Nine events per record: the second Common is event ten.
        assert [record.first_frame_ordinal for record in source.records[:2]] == [
            1,
            10,
        ]
        assert all(record.device_byte == 0x10 for record in source.records)
        assert source.issues == ()
        assert (source.foreign, source.other_roland, source.other_xv) == (0, 0, 0)
        assert source.escapes == 0

    def test_escape_is_counted(self, tmp_path):
        frames = frames_for_record("patch", m.user_patch_address(1), seed=1)
        body = [
            escape_event(b"\x01\x02\x03"),
            *(frame_event(frame) for frame in frames),
            END_OF_TRACK,
        ]
        source = imported(tmp_path, "invented.mid", smf(track(*body)))
        assert len(source.records) == 1
        assert source.escapes == 1
        assert source.issues == ()


# --- raw streams -----------------------------------------------------------


class TestRaw:
    def test_same_frames_as_raw_give_identical_bodies(self, tmp_path):
        frames = patch_frames(range(1, 129))
        mid = imported(tmp_path, "invented.mid", smf_of_frames(frames))
        raw = imported(tmp_path, "invented.syx", b"".join(frames))
        assert raw.format == "syx"
        assert [record.body for record in raw.records] == [
            record.body for record in mid.records
        ]
        assert [record.slot for record in raw.records] == [
            record.slot for record in mid.records
        ]
        assert raw.issues == ()

    def test_repeated_slot_gives_two_records(self, tmp_path):
        base = m.user_patch_address(3)
        frames = frames_for_record("patch", base, seed=1) + frames_for_record(
            "patch", base, seed=2
        )
        source = imported(tmp_path, "invented.syx", b"".join(frames))
        assert [record.slot for record in source.records] == [3, 3]
        assert [record.body for record in source.records] == [
            record_for("patch", seed=1),
            record_for("patch", seed=2),
        ]
        assert source.issues == ()

    def test_interleaved_records_assemble(self, tmp_path):
        first = frames_for_record("patch", m.user_patch_address(1), seed=1)
        second = frames_for_record("patch", m.user_patch_address(2), seed=2)
        frames = [frame for pair in zip(first, second, strict=True) for frame in pair]
        source = imported(tmp_path, "invented.mid", smf_of_frames(frames))
        assert [record.slot for record in source.records] == [1, 2]
        assert [record.body for record in source.records] == [
            record_for("patch", seed=1),
            record_for("patch", seed=2),
        ]

    def test_junk_before_and_between_frames_is_reported(self, tmp_path):
        first = frames_for_record("patch", m.user_patch_address(1), seed=1)
        second = frames_for_record("patch", m.user_patch_address(2), seed=2)
        # A raw stream must start with F0, so the "junk before" is a dangling
        # header, diagnosed separately from the bytes between frames.
        data = b"\xf0\x01\x02" + b"".join(first) + b"\x03\x04\x05" + b"".join(second)
        source = imported(tmp_path, "invented.syx", data)
        assert [record.slot for record in source.records] == [1, 2]
        assert categories(source) == ["skipped", "unterminated"]
        assert source.issues[0].location == "stream"
        assert "3 bytes" in source.issues[0].detail
        assert source.issues[1].location == "frame 1"

    def test_interrupted_and_trailing_frames_are_reported(self, tmp_path):
        good = frames_for_record("patch", m.user_patch_address(1), seed=1)
        data = b"\xf0\x01\xf0\x02" + b"".join(good) + b"\xf0\x03"
        source = imported(tmp_path, "invented.syx", data)
        assert [record.body for record in source.records] == [
            record_for("patch", seed=1)
        ]
        assert source.records[0].first_frame_ordinal == 3
        assert [(issue.location, issue.category) for issue in source.issues] == [
            ("frame 1", "unterminated"),
            ("frame 2", "unterminated"),
            (f"frame {len(good) + 3}", "unterminated"),
        ]


# --- assembly issues -------------------------------------------------------


class TestIssues:
    def test_missing_tone(self, tmp_path):
        bad = frames_for_record("patch", m.user_patch_address(1), seed=1)
        bad = bad[:7] + bad[8:]  # Tone3 is block index 7.
        good = frames_for_record("patch", m.user_patch_address(2), seed=2)
        source = imported(tmp_path, "invented.syx", b"".join(bad + good))
        assert [record.slot for record in source.records] == [2]
        assert categories(source) == ["incomplete"]
        assert "Tone3" in source.issues[0].detail

    def test_duplicate_block(self, tmp_path):
        first = frames_for_record("patch", m.user_patch_address(1), seed=1)
        second = frames_for_record("patch", m.user_patch_address(1), seed=2)
        good = frames_for_record("patch", m.user_patch_address(2), seed=3)
        frames = [first[0], *second, *good]
        source = imported(tmp_path, "invented.syx", b"".join(frames))
        assert [record.slot for record in source.records] == [1, 2]
        assert categories(source) == ["incomplete"]
        assert "duplicate" in source.issues[0].detail

    def test_off_boundary_block_address(self, tmp_path):
        stray = dt1_frame((0x30, 0, 1, 0), bytes(10))
        good = frames_for_record("patch", m.user_patch_address(1), seed=3)
        source = imported(tmp_path, "invented.syx", stray + b"".join(good))
        assert len(source.records) == 1
        assert categories(source) == ["block"]
        assert "not a block start" in source.issues[0].detail

    def test_wrong_block_size(self, tmp_path):
        stray = dt1_frame((0x30, 0, 0, 0), bytes(10))
        good = frames_for_record("patch", m.user_patch_address(1), seed=4)
        source = imported(tmp_path, "invented.syx", stray + b"".join(good))
        assert len(source.records) == 1
        assert categories(source) == ["block"]
        assert "expected 79" in source.issues[0].detail

    def test_bad_checksum(self, tmp_path):
        frame = bytearray(dt1_frame((0x30, 0, 0, 0), bytes(79)))
        frame[-2] ^= 1
        good = frames_for_record("patch", m.user_patch_address(1), seed=5)
        source = imported(tmp_path, "invented.syx", bytes(frame) + b"".join(good))
        assert len(source.records) == 1
        assert categories(source) == ["checksum"]

    def test_mixed_device_bytes(self, tmp_path):
        base = m.user_patch_address(1)
        miscoloured = dt1_frame(base, block_for("patch", "Common", seed=1), device=0x11)
        good = frames_for_record("patch", base, seed=1)
        later = frames_for_record("patch", m.user_patch_address(2), seed=2)
        source = imported(
            tmp_path, "invented.syx", miscoloured + b"".join(good + later)
        )
        assert [record.slot for record in source.records] == [1, 2]
        assert categories(source) == ["incomplete"]
        assert "device" in source.issues[0].detail


# --- unsupported models and containers --------------------------------------


class TestUnsupportedModels:
    @pytest.mark.parametrize(
        ("model", "named"),
        [((0x00, 0x6A), "00 6A"), ((0x00, 0x6B), "00 6B")],
    )
    def test_model_is_named_and_no_record_is_made(self, tmp_path, model, named):
        frame = dt1_frame((0x30, 0, 0, 0), bytes(4), model=model)
        source = imported(tmp_path, "invented.syx", frame)
        assert source.records == ()
        assert categories(source) == ["unsupported"]
        assert named in source.issues[0].detail
        assert source.other_roland == 1


class TestXvl:
    def bodies(self, count=3):
        return [record_for("patch", name=f"Invented {n}", seed=n) for n in range(count)]

    def test_each_entry_is_one_patch_numbered_from_one(self, tmp_path):
        bodies = self.bodies()
        source = read_import(write(tmp_path, "invented.xvl", xvl_file(bodies)))
        assert source.format == "xvl"
        assert [r.body for r in source.records] == bodies
        assert [(r.kind, r.slot, r.area_label) for r in source.records] == [
            ("patch", 1, "XVL"),
            ("patch", 2, "XVL"),
            ("patch", 3, "XVL"),
        ]
        assert source.issues == ()

    def test_the_tail_is_left_and_counted(self, tmp_path):
        source = read_import(write(tmp_path, "invented.xvl", xvl_file(self.bodies())))
        # 1,088 bytes per entry, and none of them is in any record.
        assert source.ignored == 3 * 1088
        assert all(b"\x05" * 16 not in r.body for r in source.records)

    def test_an_empty_library_is_no_records_and_no_error(self, tmp_path):
        source = read_import(write(tmp_path, "invented.xvl", xvl_file([])))
        assert source.records == () and source.issues == ()

    def test_a_short_file_is_refused_by_size(self, tmp_path):
        path = write(tmp_path, "invented.xvl", b"XVLibrarianFile0000" + bytes(8))
        with pytest.raises(ValueError, match="header alone is 160"):
            read_import(path)

    def test_an_unmeasured_version_is_refused(self, tmp_path):
        path = write(
            tmp_path, "invented.xvl", xvl_file(self.bodies(1), version=b"0001")
        )
        with pytest.raises(ValueError, match="not one this build has measured"):
            read_import(path)

    def test_a_size_that_does_not_match_the_count_is_refused(self, tmp_path):
        path = write(tmp_path, "invented.xvl", xvl_file(self.bodies(2), count=3))
        with pytest.raises(ValueError, match="declares 3 entries"):
            read_import(path)

    def test_an_entry_of_another_length_is_skipped_by_name(self, tmp_path):
        path = write(
            tmp_path, "invented.xvl", xvl_file(self.bodies(3), lengths=[2036, 9, 2036])
        )
        source = read_import(path)
        assert [r.slot for r in source.records] == [1, 3]
        assert [(i.location, i.category) for i in source.issues] == [("entry 2", "xvl")]
        assert "declares length 9" in source.issues[0].detail

    def test_an_eight_bit_body_is_skipped_by_name(self, tmp_path):
        bodies = self.bodies(2)
        bodies[0] = b"\x80" + bodies[0][1:]
        source = read_import(write(tmp_path, "invented.xvl", xvl_file(bodies)))
        assert [r.slot for r in source.records] == [2]
        assert "seven-bit" in source.issues[0].detail


class TestContainers:
    def test_svd_is_refused_by_name(self, tmp_path):
        path = write(tmp_path, "invented.svd", b"\x00\x00SVD0" + bytes(8))
        with pytest.raises(ValueError, match="Roland SVD is not read"):
            read_import(path)

    def test_unknown_container_names_its_start(self, tmp_path):
        path = write(tmp_path, "invented.bin", b"RIFF" + bytes(4))
        with pytest.raises(ValueError, match="unknown container"):
            read_import(path)


# --- .sqs containers -------------------------------------------------------


class TestSqs:
    def test_banked_container_imports_with_form_labels(self, tmp_path):
        first = b"".join(frames_for_record("patch", m.user_patch_address(1), seed=1))
        second = b"".join(frames_for_record("patch", m.user_patch_address(2), seed=2))
        source = imported(tmp_path, "invented.sqs", sqs(form(first), form(second)))
        assert source.format == "sqs"
        assert [record.slot for record in source.records] == [1, 2]
        assert [record.segment for record in source.records] == ["FORM 1", "FORM 2"]
        # Frame ordinals restart in each bank.
        assert [record.first_frame_ordinal for record in source.records] == [1, 1]
        assert source.issues == ()

    def test_record_completes_across_banks(self, tmp_path):
        frames = frames_for_record("patch", m.user_patch_address(1), seed=1)
        data = sqs(form(b"".join(frames[:4])), form(b"".join(frames[4:])))
        source = imported(tmp_path, "invented.sqs", data)
        assert len(source.records) == 1
        assert source.records[0].segment == "FORM 1"
        assert source.records[0].first_frame_ordinal == 1
        assert source.issues == ()

    def test_all_native_banked_body_raises(self, tmp_path):
        path = write(tmp_path, "invented.sqs", sqs(form(b"\x80\x01\x02\x03")))
        with pytest.raises(sysex.SqsUnsupported):
            read_import(path)

    def test_listed_frameless_container_reads_as_empty(self, tmp_path):
        # No BANK type word -> the listed dialect; no F0 anywhere -> no
        # frames, and the listed dialect has no native-body refusal.
        data = sqs(form(b"invented-body", type_word=b"    "))
        source = imported(tmp_path, "invented.sqs", data)
        assert source.format == "sqs"
        assert source.records == ()
        assert source.native_bodies == 0
        assert categories(source) == ["empty"]


# --- JV-1080 patches --------------------------------------------------------


class TestJvPatches:
    def jv_patch_data(self):
        frames: list[bytes] = []
        names = ("Quartz Pot", "Moss Lantern", "Amber Sconce")
        for index, name in enumerate(names):
            frames.extend(jv_patch_frames((0x11, index, 0, 0), name))
        return b"".join(frames), names

    def test_three_jv_user_patches_are_carried_not_imported(self, tmp_path):
        data, names = self.jv_patch_data()
        source = imported(tmp_path, "invented.syx", data)
        assert source.records == ()
        assert len(source.jv_patches) == 3
        assert [patch.slot for patch in source.jv_patches] == [1, 2, 3]
        assert [patch.area_label for patch in source.jv_patches] == ["JV USER"] * 3
        assert [patch.name for patch in source.jv_patches] == list(names)
        assert source.issues[0].location == "file"
        assert source.issues[0].category == "jv"
        assert source.issues[0].detail.startswith("3 JV-1080-compatible patch(es)")
        assert not any(
            "frame(s) of Roland model 6A" in issue.detail for issue in source.issues
        )
        assert source.other_roland == 15

    def test_jv_patches_with_performance_and_rhythm_are_summarised(self, tmp_path):
        data, _names = self.jv_patch_data()
        data += jv_dt1_frame((0x10, 0x00, 0x00, 0x00), bytes(4))
        data += jv_dt1_frame((0x10, 0x40, 0x00, 0x00), bytes(4))
        source = imported(tmp_path, "invented.syx", data)
        assert len(source.jv_patches) == 3
        assert source.jv_other == (("performance", 1), ("rhythm", 1))
        assert "1 performance(s)" in source.issues[0].detail
        assert "1 rhythm set(s)" in source.issues[0].detail

    def test_incomplete_jv_patch_issues_are_prefixed(self, tmp_path):
        frames = jv_patch_frames((0x11, 0, 0, 0), "Quartz Pot")
        frames += jv_patch_frames((0x11, 1, 0, 0), "Moss Lantern")[:1]
        source = imported(tmp_path, "invented.syx", b"".join(frames))
        assert len(source.jv_patches) == 1
        assert categories(source) == ["jv", "jv incomplete"]

    @pytest.mark.parametrize("problem", ["block", "checksum", "incomplete"])
    def test_jv_issue_survives_without_assembled_material(self, tmp_path, problem):
        if problem == "block":
            frame = jv_dt1_frame((0x11, 0, 0, 0), bytes(10))
        elif problem == "checksum":
            bad = bytearray(jv_patch_frames((0x11, 0, 0, 0), "Quartz Pot")[0])
            bad[-2] ^= 1
            frame = bytes(bad)
        else:
            frame = jv_patch_frames((0x11, 0, 0, 0), "Quartz Pot")[0]
        source = imported(tmp_path, "invented.syx", frame)
        assert source.jv_patches == () and source.jv_other == ()
        issue = next(
            issue for issue in source.issues if issue.category == f"jv {problem}"
        )
        assert issue.location == "frame 1"
        assert issue.detail
        assert "unsupported" in categories(source)
        assert "jv" not in categories(source)
        assert source.other_roland == 1

    def test_mixed_jv_layouts_report_compatible_variants(self, tmp_path):
        first = jv_patch_frames((0x11, 0, 0, 0), "Quartz Pot")
        second = jv_patch_frames((0x11, 1, 0, 0), "Moss Lantern")
        second[0] = jv_dt1_frame((0x11, 1, 0, 0), second[0][9:-2] + bytes(2))
        source = imported(tmp_path, "invented.syx", b"".join(first + second))
        assert len(source.jv_patches) == 2
        assert "JV-1080-compatible/JV-2080-compatible" in source.issues[0].detail

    def test_xv_only_file_has_no_jv_material(self, tmp_path):
        source = imported(tmp_path, "invented.syx", b"".join(patch_frames([1])))
        assert len(source.records) == 1
        assert source.jv_patches == ()
        assert source.jv_other == ()

    def test_quiet_models_suppress_only_the_unsupported_issue(self):
        frames = jv_patch_frames((0x11, 0, 0, 0), "Quartz Pot")
        inputs = [
            records.FrameInput(frame=frame, location=f"frame {index}", ordinal=index)
            for index, frame in enumerate(frames, start=1)
        ]
        loud = records.assemble(inputs)
        quiet = records.assemble(inputs, quiet_models=frozenset({"6A"}))
        assert loud.other_roland == quiet.other_roland == len(frames)
        assert any(issue.category == "unsupported" for issue in loud.issues)
        assert not any(issue.category == "unsupported" for issue in quiet.issues)

    def test_jv_summary_with_no_patches(self):
        assert jv_summary(0, [("performance", 2)]) == (
            "no JV patches; not convertible: 2 performance(s)"
        )


# --- the input is only ever read -------------------------------------------


class TestInputUntouched:
    def test_file_bytes_are_unchanged(self, tmp_path):
        frames = frames_for_record("patch", m.user_patch_address(1), seed=3)
        cases = (
            ("invented.mid", smf_of_frames(frames)),
            ("invented.syx", b"".join(frames)),
            ("invented.sqs", sqs(form(b"".join(frames)))),
        )
        for name, data in cases:
            path = write(tmp_path, name, data)
            read_import(path)
            assert Path(path).read_bytes() == data
