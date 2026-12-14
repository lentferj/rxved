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

"""The ``db-jv-import`` command line, against the demo device.

Every JV patch is invented by ``rxved_fixtures`` under an invented name --
no manufacturer's patch name appears. All runs use ``--demo``, so no MIDI
port is opened: the demo bridge fakes the XV-2020's JV conversion apart
from the patch name, which is enough to exercise the CLI's gating,
storing, noting and failure reporting.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import rxved_fixtures as fx

from rxved import cli
from rxved import favorites as favmod
from rxved.demo import DemoBridge
from xv import messages as m
from xv import syxdb as libdb


def write_syx(path: Path, *frames: bytes) -> Path:
    path.write_bytes(b"".join(frames))
    return path


def three_patch_file(path: Path) -> Path:
    """Three invented JV user patches, slots 1-3."""
    return write_syx(
        path,
        *fx.jv_patch_frames((0x11, 0, 0, 0), "Quartz Pot"),
        *fx.jv_patch_frames((0x11, 1, 0, 0), "Moss Lantern"),
        *fx.jv_patch_frames((0x11, 2, 0, 0), "Tin Orchard"),
    )


def rows(path: Path) -> list[Any]:
    store = libdb.store(str(path))
    try:
        return store.list_records()
    finally:
        store.close()


def run_import(source: Path, target: Path, *extra: str) -> int:
    return cli.main(
        [
            "--demo",
            "db-jv-import",
            str(source),
            "--db",
            str(target),
            "--yes",
            *extra,
        ]
    )


class TestYesGate:
    def test_without_yes_nothing_is_sent_and_no_library_is_created(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = three_patch_file(tmp_path / "jv.syx")
        target = tmp_path / "lib.db"
        code = cli.main(["--demo", "db-jv-import", str(source), "--db", str(target)])
        err = capsys.readouterr().err
        assert code == 2
        assert "Nothing has been sent" in err
        assert "3 JV patch(es)" in err
        assert not target.exists()

    def test_gap_out_of_range_is_a_usage_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = three_patch_file(tmp_path / "jv.syx")
        target = tmp_path / "lib.db"
        code = cli.main(
            [
                "--demo",
                "db-jv-import",
                str(source),
                "--db",
                str(target),
                "--yes",
                "--gap",
                "9",
            ]
        )
        err = capsys.readouterr().err
        assert code == 2
        assert "--gap is 0-5" in err
        assert not target.exists()


class TestConverting:
    @pytest.mark.parametrize("existing", [False, True])
    def test_demo_implicit_target_is_isolated(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        existing: bool,
    ) -> None:
        # Same isolation as test_cli_load's _isolate_home: every platform
        # branch of vinsynlib's data_dir() (XDG, HOME, LOCALAPPDATA/
        # APPDATA/USERPROFILE) must land under tmp_path first, then the
        # resolved default is frozen by patching the functions the CLI
        # calls, so the Windows branch cannot resolve to the real
        # %LOCALAPPDATA%\rxved and trip (or be clobbered by) the
        # assertions below. The parent does not exist until an
        # ``existing`` run creates it.
        home = tmp_path / "home"
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
        monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
        source = three_patch_file(tmp_path / "jv.syx")
        default = Path(libdb.default_path())
        monkeypatch.setattr("xv.syxdb.default_path", lambda: str(default))
        favorites_default = Path(favmod.default_path())
        monkeypatch.setattr(
            "rxved.favorites.default_path", lambda: str(favorites_default)
        )
        if existing:
            default.parent.mkdir(parents=True, exist_ok=True)
            default.write_bytes(b"not a library")

        assert cli.main(["--demo", "db-jv-import", str(source), "--yes"]) == 0
        assert "converted 3, stored 3" in capsys.readouterr().out
        if existing:
            assert default.read_bytes() == b"not a library"
        else:
            assert not default.exists()

        target = tmp_path / "explicit.db"
        assert run_import(source, target) == 0
        assert len(rows(target)) == 3

    def test_three_patches_are_converted_and_stored_with_provenance(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = three_patch_file(tmp_path / "jv.syx")
        target = tmp_path / "lib.db"
        assert run_import(source, target) == 0
        out = capsys.readouterr().out
        assert "converted 3, stored 3, skipped 0" in out
        got = rows(target)
        assert [row.source_kind for row in got] == ["jv", "jv", "jv"]
        assert [row.source_label for row in got] == ["JV USER"] * 3
        assert [row.source_slot for row in got] == [1, 2, 3]
        assert [row.name for row in got] == [
            "Quartz Pot",
            "Moss Lantern",
            "Tin Orchard",
        ]
        assert {row.source_path for row in got} == {str(source)}
        assert [row.note for row in got] == ["", "", ""]

    def test_a_non_internal_tone_is_named_in_the_note(self, tmp_path: Path) -> None:
        source = write_syx(
            tmp_path / "jv.syx",
            *fx.jv_patch_frames(
                (0x11, 0, 0, 0), "Quartz Pot", wave_groups=(0, 1, 0, 0)
            ),
        )
        target = tmp_path / "lib.db"
        assert run_import(source, target) == 0
        got = rows(target)
        assert len(got) == 1
        assert "tone(s) 2" in got[0].note
        assert "non-INT" in got[0].note

    def test_a_file_with_no_jv_patches_needs_no_port(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An XV-only file is refused in preflight, before any bridge exists."""
        source = write_syx(
            tmp_path / "xv.syx",
            *fx.frames_for_record(
                "patch", m.user_patch_address(1), name="Invented", seed=1
            ),
        )
        target = tmp_path / "lib.db"

        def refuse(*_args: Any, **_kwargs: Any) -> None:
            raise AssertionError("built a bridge before refusing the file")

        monkeypatch.setattr(cli, "_build_bridge", refuse)
        code = cli.main(
            [
                "--port",
                "fake",
                "db-jv-import",
                str(source),
                "--db",
                str(target),
                "--yes",
            ]
        )
        assert code == 1
        assert not target.exists()


class TestDuplicatePolicy:
    def test_the_default_policy_keeps_duplicates_on_a_second_run(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The default (per-hit) policy asks, and the CLI keeps what it asks about.

        ``syxdb.policy_of`` defaults to ``PER_HIT`` when no policy flag is
        given, and ``_decide`` announces an ``Ask`` and keeps the incoming
        record -- so a second run stores the same three patches again
        rather than skipping them. ``--discard-full`` is the flag that
        skips exact duplicates instead.
        """
        source = three_patch_file(tmp_path / "jv.syx")
        target = tmp_path / "lib.db"
        assert run_import(source, target) == 0
        capsys.readouterr()
        assert run_import(source, target) == 0
        err = capsys.readouterr().err
        assert "duplicates an existing row; kept" in err
        assert len(rows(target)) == 6
        # The discarding policy does skip the duplicates on a third run.
        assert run_import(source, target, "--discard-full") == 0
        assert len(rows(target)) == 6


class TestFailureInjection:
    def test_a_timeout_stops_the_sweep_and_stores_only_what_converted(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        source = three_patch_file(tmp_path / "jv.syx")
        target = tmp_path / "lib.db"
        calls = {"count": 0}
        original = DemoBridge.convert_jv_patch

        def flaky(
            self: DemoBridge, patch: Any, *, timeout: Any = None, lock: Any = None
        ) -> bytes:
            calls["count"] += 1
            if calls["count"] == 2:
                raise TimeoutError("the unit went silent")
            return original(self, patch, timeout=timeout, lock=lock)

        monkeypatch.setattr(DemoBridge, "convert_jv_patch", flaky)
        code = run_import(source, target)
        err = capsys.readouterr().err
        assert code == 1
        assert "silent" in err
        assert "not sent" in err
        got = rows(target)
        assert [row.source_slot for row in got] == [1]
