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

"""The ``db-*`` command line: paths, policies, and no accidental writes.

Every record is invented by ``rxved_fixtures`` -- no manufacturer's patch,
rhythm or performance name appears. The db commands are the one place the
CLI writes anything, so these tests care about what they *do not* touch
(the real library on a report or dry run, MIDI on an offline command, the
default library on a demo capture) as much as about what they store.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import Any

import pytest
import rxved_fixtures as fx

from rxved import cli
from rxved import favorites as favmod
from xv import messages as m
from xv import syxdb as libdb


# --- invented inputs ---------------------------------------------------------


def write_syx(path: Path, *frames: bytes) -> Path:
    path.write_bytes(b"".join(frames))
    return path


def patch_frames(
    number: int = 1, *, seed: int = 0, name: str = "Invented"
) -> list[bytes]:
    return fx.frames_for_record(
        "patch", m.user_patch_address(number), name=name, seed=seed
    )


def two_records(path: Path) -> Path:
    """Three patch records: two sound duplicates (renamed) and one distinct."""
    return write_syx(
        path,
        *patch_frames(1, seed=1, name="Alpha"),
        *patch_frames(2, seed=1, name="Beta"),
        *patch_frames(3, seed=2, name="Gamma"),
    )


def rows(path: Path) -> list[Any]:
    store = libdb.store(str(path))
    try:
        return store.list_records()
    finally:
        store.close()


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestArgumentPlacement:
    def test_db_is_accepted_after_the_subcommand(self, tmp_path: Path) -> None:
        assert cli.main(["db-list", "--db", str(tmp_path / "x.db")]) == 0

    def test_db_before_the_subcommand_is_an_argparse_error(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(SystemExit):
            cli.main(["--db", str(tmp_path / "x.db"), "db-list"])

    def test_a_global_flag_stays_before_the_subcommand(self, tmp_path: Path) -> None:
        target = tmp_path / "x.db"
        code = cli.main(
            [
                "--demo",
                "db-capture",
                "--db",
                str(target),
                "--bank",
                "R-USER",
                "--slot",
                "2",
            ]
        )
        assert code == 0
        assert [(row.kind, row.source_slot) for row in rows(target)] == [("rhythm", 2)]


class TestImport:
    def test_repeated_slots_are_two_rows(self, tmp_path: Path) -> None:
        base = m.user_patch_address(1)
        source = write_syx(
            tmp_path / "in.syx",
            *fx.frames_for_record("patch", base, seed=1),
            *fx.frames_for_record("patch", base, seed=2),
        )
        target = tmp_path / "lib.db"
        assert cli.main(["db-import", str(source), "--db", str(target)]) == 0
        got = rows(target)
        assert [row.source_slot for row in got] == [1, 1]
        assert [row.source_label for row in got] == ["USER", "USER"]
        assert [row.source_kind for row in got] == ["syx", "syx"]
        assert {row.source_path for row in got} == {str(source)}
        # The order is the file's, and the two bodies are really different.
        assert got[0].record != got[1].record

    def test_dry_run_creates_no_library(self, tmp_path: Path) -> None:
        source = two_records(tmp_path / "in.syx")
        target = tmp_path / "lib.db"
        assert (
            cli.main(["db-import", str(source), "--db", str(target), "--dry-run"]) == 0
        )
        assert not target.exists()

    def test_dry_run_leaves_an_existing_library_byte_identical(
        self, tmp_path: Path
    ) -> None:
        source = two_records(tmp_path / "in.syx")
        target = tmp_path / "lib.db"
        assert cli.main(["db-import", str(source), "--db", str(target)]) == 0
        before = digest(target)
        assert (
            cli.main(
                [
                    "db-import",
                    str(source),
                    "--db",
                    str(target),
                    "--dry-run",
                    "--discard-full",
                ]
            )
            == 0
        )
        assert digest(target) == before

    def test_discard_full_skips_a_sound_duplicate(self, tmp_path: Path) -> None:
        source = two_records(tmp_path / "in.syx")
        target = tmp_path / "lib.db"
        assert (
            cli.main(
                [
                    "db-import",
                    str(source),
                    "--db",
                    str(target),
                    "--discard-full",
                ]
            )
            == 0
        )
        # Alpha and Beta have the same sound (only the name differs), so the
        # second is skipped under discard-full.
        assert [row.source_slot for row in rows(target)] == [1, 3]

    def test_kind_filters_before_the_target_is_opened(self, tmp_path: Path) -> None:
        source = write_syx(
            tmp_path / "in.syx",
            *fx.frames_for_record("patch", m.user_patch_address(1), seed=1),
            *fx.frames_for_record("rhythm", m.user_rhythm_address(1), seed=2),
        )
        target = tmp_path / "lib.db"
        assert (
            cli.main(
                [
                    "db-import",
                    str(source),
                    "--db",
                    str(target),
                    "--kind",
                    "rhythm",
                ]
            )
            == 0
        )
        assert [row.kind for row in rows(target)] == ["rhythm"]

    def test_no_record_of_the_requested_kind_is_a_failure(self, tmp_path: Path) -> None:
        source = write_syx(
            tmp_path / "in.syx",
            *fx.frames_for_record("patch", m.user_patch_address(1), seed=1),
        )
        target = tmp_path / "lib.db"
        assert (
            cli.main(
                [
                    "db-import",
                    str(source),
                    "--db",
                    str(target),
                    "--kind",
                    "rhythm",
                ]
            )
            == 1
        )
        assert not target.exists()

    def test_bad_input_creates_no_library(self, tmp_path: Path) -> None:
        source = tmp_path / "bad.syx"
        source.write_bytes(b"\x00not sysex")
        target = tmp_path / "lib.db"
        # An unknown container is refused by name, per file, with exit 1.
        assert cli.main(["db-import", str(source), "--db", str(target)]) == 1
        assert not target.exists()

    def test_a_standard_midi_file_without_records_is_a_failure(
        self, tmp_path: Path
    ) -> None:
        # A truncated SMF: the reader returns an issue and no SysEx at all,
        # so there is nothing usable and no library is created.
        source = tmp_path / "song.mid"
        source.write_bytes(
            b"MThd\x00\x00\x00\x06\x00\x00\x00\x01\x00\x60"
            + b"MTrk\x00\x00\x00\x02\x00\xff"
        )
        target = tmp_path / "lib.db"
        assert cli.main(["db-import", str(source), "--db", str(target)]) == 1
        assert not target.exists()

    def test_a_bad_frame_beside_a_good_one_is_reported_but_kept(
        self, tmp_path: Path
    ) -> None:
        good = fx.frames_for_record(
            "patch", m.user_patch_address(2), name="Good", seed=2
        )
        bad = bytearray(
            fx.frames_for_record("patch", m.user_patch_address(1), seed=1)[0]
        )
        bad[-2] ^= 0x01
        source = write_syx(tmp_path / "in.syx", bytes(bad), *good)
        target = tmp_path / "lib.db"
        # 1, not 0: the valid record is kept, but a frame was lost, and the
        # exit code is the only signal a script gets of that.
        assert cli.main(["db-import", str(source), "--db", str(target)]) == 1
        assert [row.source_slot for row in rows(target)] == [2]

    def test_a_fully_rolled_back_transaction_is_a_failure(self, tmp_path: Path) -> None:
        """A transaction that never commits must not read as success.

        Stands in for a disk-full or locked-database failure mid-insert: a
        store with a trigger that always refuses the write.
        """
        source = two_records(tmp_path / "in.syx")
        target = tmp_path / "lib.db"
        libdb.store(str(target)).close()
        with sqlite3.connect(target) as conn:
            conn.execute(
                "CREATE TRIGGER forbid_insert BEFORE INSERT ON records "
                "BEGIN SELECT RAISE(FAIL, 'disk full'); END"
            )
        assert cli.main(["db-import", str(source), "--db", str(target)]) == 1
        assert rows(target) == []

    @pytest.mark.parametrize(
        ("name", "data"),
        [
            ("invented.xvl", b"XVLibrarianFile0000" + bytes(8)),
            ("invented.svd", b"\x00\x00SVD0" + bytes(8)),
        ],
    )
    def test_xvl_and_svd_are_refused_by_name(
        self, tmp_path: Path, name: str, data: bytes
    ) -> None:
        source = tmp_path / name
        source.write_bytes(data)
        target = tmp_path / "lib.db"
        # Refused, and the refusal is the exit code rather than a traceback:
        # a batch of files continues past one this build cannot read.
        assert cli.main(["db-import", str(source), "--db", str(target)]) == 1
        assert not target.exists()

    def test_one_unreadable_file_does_not_abort_the_batch(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        good = write_syx(tmp_path / "good.syx", *patch_frames(1, seed=1))
        bad = tmp_path / "invented.xvl"
        bad.write_bytes(b"XVLibrarianFile0000" + bytes(8))
        target = tmp_path / "lib.db"
        # The good file is still imported, and the exit code says the batch
        # was not wholly read.
        assert cli.main(["db-import", str(bad), str(good), "--db", str(target)]) == 1
        assert [row.source_slot for row in rows(target)] == [1]
        assert f"{bad}: refused" in capsys.readouterr().err


class TestListingAndAnnotations:
    def _library(self, tmp_path: Path) -> Path:
        source = two_records(tmp_path / "in.syx")
        target = tmp_path / "lib.db"
        assert cli.main(["db-import", str(source), "--db", str(target)]) == 0
        return target

    def test_a_missing_target_lists_empty_without_creating_it(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "absent.db"
        assert cli.main(["db-list", "--db", str(target)]) == 0
        assert not target.exists()

    def test_filters_are_applied(self, tmp_path: Path) -> None:
        target = self._library(tmp_path)
        assert (
            cli.main(
                [
                    "db-list",
                    "--db",
                    str(target),
                    "--kind",
                    "patch",
                    "--search",
                    "^Alpha$",
                ]
            )
            == 0
        )

    def test_annotations_land_on_the_named_row(self, tmp_path: Path) -> None:
        target = self._library(tmp_path)
        first = rows(target)[0].id
        assert cli.main(["db-rate", str(first), "4", "--db", str(target)]) == 0
        assert cli.main(["db-tag", str(first), "warm", "--db", str(target)]) == 0
        assert cli.main(["db-note", str(first), "note", "--db", str(target)]) == 0
        assert cli.main(["db-fav", str(first), "--db", str(target)]) == 0
        row = rows(target)[0]
        assert (row.rating, row.tags, row.note, row.favourite) == (
            4,
            "warm",
            "note",
            True,
        )

    def test_an_annotation_on_a_missing_id_is_an_error(self, tmp_path: Path) -> None:
        target = self._library(tmp_path)
        with pytest.raises(SystemExit):
            cli.main(["db-rate", "9999", "3", "--db", str(target)])

    def test_a_file_that_is_not_a_database_is_an_error_not_a_traceback(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "not.db"
        target.write_text("this is not sqlite")
        assert cli.main(["db-list", "--db", str(target)]) == 1

    def test_an_annotation_on_a_missing_library_is_an_error(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(SystemExit):
            cli.main(["db-rate", "1", "3", "--db", str(tmp_path / "absent.db")])

    def test_an_out_of_range_rating_is_a_usage_error(self, tmp_path: Path) -> None:
        target = self._library(tmp_path)
        assert cli.main(["db-rate", "1", "6", "--db", str(target)]) == 2


class TestDedupe:
    def _library(self, tmp_path: Path) -> Path:
        source = two_records(tmp_path / "in.syx")
        target = tmp_path / "lib.db"
        assert cli.main(["db-import", str(source), "--db", str(target)]) == 0
        return target

    def test_report_changes_nothing(self, tmp_path: Path) -> None:
        target = self._library(tmp_path)
        before = digest(target)
        assert cli.main(["db-dedupe", "--db", str(target), "--report"]) == 0
        assert digest(target) == before
        assert len(rows(target)) == 3

    def test_discard_merges_annotations_and_deletes_the_duplicate(
        self, tmp_path: Path
    ) -> None:
        target = self._library(tmp_path)
        first, second = rows(target)[0], rows(target)[1]
        assert cli.main(["db-fav", str(second.id), "--db", str(target)]) == 0
        assert cli.main(["db-dedupe", "--db", str(target), "--discard"]) == 0
        survivors = {row.id: row for row in rows(target)}
        # The favourite is the survivor; the merge deletes the other row
        # and does not move the body or its digests.
        assert first.id not in survivors
        assert survivors[second.id].favourite

    def test_discard_is_a_failure_when_a_row_cannot_be_removed(
        self, tmp_path: Path
    ) -> None:
        target = self._library(tmp_path)
        survivor, blocked = rows(target)[0], rows(target)[1]
        with sqlite3.connect(target) as conn:
            conn.execute(
                "CREATE TRIGGER forbid_delete BEFORE DELETE ON records "
                f"WHEN OLD.id = {blocked.id} "
                "BEGIN SELECT RAISE(FAIL, 'blocked row'); END"
            )
        assert cli.main(["db-dedupe", "--db", str(target), "--discard"]) == 1
        # The blocked row is still there; the command did not silently
        # report the group as cleaned.
        remaining = {row.id for row in rows(target)}
        assert {survivor.id, blocked.id} <= remaining


class TestCapture:
    def test_demo_capture_stores_a_record_with_its_provenance(
        self, tmp_path: Path
    ) -> None:
        target = tmp_path / "lib.db"
        assert (
            cli.main(
                [
                    "--demo",
                    "db-capture",
                    "--db",
                    str(target),
                    "--bank",
                    "R-USER",
                    "--slot",
                    "2",
                ]
            )
            == 0
        )
        got = rows(target)
        assert [
            (row.kind, row.source_kind, row.source_label, row.source_slot)
            for row in got
        ] == [("rhythm", "device", "R-USER", 2)]

    def test_slot_annotations_are_copied_not_linked(self, tmp_path: Path) -> None:
        favourites = tmp_path / "favorites.db"
        favourites_store = favmod.Favorites(str(favourites))
        try:
            favourites_store.add(
                "R-USER", 2, name="label", rating=5, tags="t", note="n"
            )
        finally:
            favourites_store.close()
        target = tmp_path / "lib.db"
        assert (
            cli.main(
                [
                    "--favorites",
                    str(favourites),
                    "--demo",
                    "db-capture",
                    "--db",
                    str(target),
                    "--bank",
                    "R-USER",
                    "--slot",
                    "2",
                ]
            )
            == 0
        )
        row = rows(target)[0]
        assert (row.favourite, row.rating, row.tags, row.note) == (
            True,
            5,
            "t",
            "n",
        )

    def test_a_dormant_annotation_is_copied_without_refavouriting(
        self, tmp_path: Path
    ) -> None:
        favourites = tmp_path / "favorites.db"
        favourites_store = favmod.Favorites(str(favourites))
        try:
            favourites_store.add(
                "R-USER", 2, name="label", rating=4, tags="x", note="y"
            )
            # Un-favouriting keeps the metadata as a dormant row; the
            # capture must copy it without claiming the slot is favourite.
            favourites_store.remove("R-USER", 2)
        finally:
            favourites_store.close()
        target = tmp_path / "lib.db"
        assert (
            cli.main(
                [
                    "--favorites",
                    str(favourites),
                    "--demo",
                    "db-capture",
                    "--db",
                    str(target),
                    "--bank",
                    "R-USER",
                    "--slot",
                    "2",
                ]
            )
            == 0
        )
        row = rows(target)[0]
        assert (row.favourite, row.rating, row.tags, row.note) == (
            False,
            4,
            "x",
            "y",
        )

    def test_a_demo_without_an_explicit_favourites_file_copies_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        default = tmp_path / "default-favorites.db"
        annotated = favmod.Favorites(str(default))
        try:
            annotated.add("R-USER", 2, name="real", rating=5, tags="t")
        finally:
            annotated.close()
        monkeypatch.setattr("rxved.favorites.default_path", lambda: str(default))
        target = tmp_path / "lib.db"
        assert (
            cli.main(
                [
                    "--demo",
                    "db-capture",
                    "--db",
                    str(target),
                    "--bank",
                    "R-USER",
                    "--slot",
                    "2",
                ]
            )
            == 0
        )
        row = rows(target)[0]
        assert (row.favourite, row.rating, row.tags) == (False, 0, "")

    def test_a_demo_capture_with_no_explicit_db_never_touches_the_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unnamed ``--db`` in ``--demo`` must resolve to memory.

        Otherwise an invented sweep would land in the user's real,
        persistent library the next time ``rxvcli`` is run for real
        against the same default path.
        """
        default = tmp_path / "default-library.db"
        monkeypatch.setattr("xv.syxdb.default_path", lambda: str(default))
        assert (
            cli.main(
                [
                    "--demo",
                    "db-capture",
                    "--bank",
                    "R-USER",
                    "--slot",
                    "2",
                ]
            )
            == 0
        )
        assert not default.exists()

    def test_repeated_slots_are_read_once(self, tmp_path: Path) -> None:
        target = tmp_path / "lib.db"
        assert (
            cli.main(
                [
                    "--demo",
                    "db-capture",
                    "--db",
                    str(target),
                    "--bank",
                    "R-USER",
                    "--slot",
                    "2",
                    "--slot",
                    "1",
                    "--slot",
                    "2",
                ]
            )
            == 0
        )
        assert [row.source_slot for row in rows(target)] == [1, 2]

    def test_a_bad_slot_is_refused_before_the_device(self, tmp_path: Path) -> None:
        target = tmp_path / "lib.db"
        assert (
            cli.main(
                [
                    "--demo",
                    "db-capture",
                    "--db",
                    str(target),
                    "--bank",
                    "R-USER",
                    "--slot",
                    "99",
                ]
            )
            == 2
        )
        assert not target.exists()


class TestCapturePreflight:
    def test_an_invalid_target_is_refused_before_any_device_connects(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A broken ``--db`` is refused before the device is even opened.

        Otherwise the first thing to notice the broken file is
        ``insert_record``, long after a real sweep has read every selected
        slot from the unit for nothing.
        """
        target = tmp_path / "broken.db"
        target.write_text("not a database")

        def refuse(*_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("built a bridge before validating --db")

        monkeypatch.setattr(cli, "_build_bridge", refuse)
        code = cli.main(
            [
                "--port",
                "fake",
                "db-capture",
                "--db",
                str(target),
                "--bank",
                "R-USER",
                "--slot",
                "2",
            ]
        )
        assert code == 2


class TestOfflineCommandsOpenNoPort:
    def test_listing_never_constructs_a_bridge(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def refuse(*_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("an offline command opened MIDI")

        monkeypatch.setattr(cli, "_build_bridge", refuse)
        # --scan would be meaningless offline; it must change nothing.
        assert cli.main(["--scan", "db-list", "--db", str(tmp_path / "x.db")]) == 0


class TestXvlAndJv:
    def test_an_xvl_is_imported_with_its_position_as_the_slot(
        self, tmp_path: Path
    ) -> None:
        bodies = [
            fx.record_for("patch", name=f"Invented {n}", seed=n) for n in range(3)
        ]
        source = tmp_path / "set.xvl"
        source.write_bytes(fx.xvl_file(bodies))
        target = tmp_path / "lib.db"
        assert cli.main(["db-import", str(source), "--db", str(target)]) == 0
        got = rows(target)
        assert [(r.source_kind, r.source_label, r.source_slot) for r in got] == [
            ("xvl", "XVL", 1),
            ("xvl", "XVL", 2),
            ("xvl", "XVL", 3),
        ]

    def test_a_jv_file_is_one_line_and_names_the_xvl_beside_it(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        jv = tmp_path / "jv.syx"
        jv.write_bytes(
            b"".join(fx.jv_dt1_frame((0x11, n, 0, 0), bytes(4)) for n in range(40))
        )
        (tmp_path / "set.xvl").write_bytes(fx.xvl_file([fx.record_for("patch")]))
        target = tmp_path / "lib.db"
        assert cli.main(["db-import", str(jv), "--db", str(target)]) == 1
        err = capsys.readouterr().err
        assert err.count("frame(s) of Roland model 6A") == 1
        assert "40 frame(s)" in err
        assert "note: an XV Librarian library (.xvl)" in err and "set.xvl" in err
        assert not target.exists()
