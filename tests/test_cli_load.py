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
#
# You should have received a copy of the GNU General Public License along
# with this program. If not, see <https://www.gnu.org/licenses/>.

"""The ``db-load`` command line: the fenced batch load into a user bank.

Every record is invented by ``rxved_fixtures`` under an invented name --
no manufacturer's patch name appears. The demo runs go through
``cli.main(["--demo", ...])`` and the failure runs hand a fake device to
``dbcli.run``; no MIDI port is opened by anything in this file.
"""

from __future__ import annotations

import argparse
import json
import re
import tempfile
from pathlib import Path
from typing import Any

import pytest

import rxved_fixtures as fx
from rxved import cli, dbcli
from rxved import favorites as favmod
from rxved.demo import DemoBridge
from xv import layouts
from xv import messages as m
from xv import syxdb as libdb
from xv import userbackup

_NAMES = ("Quartz Pot", "Moss Lantern")


def two_patch_file(path: Path) -> Path:
    """Two invented user patches, slots 1 and 2."""
    path.write_bytes(
        b"".join(
            frame
            for slot, name in enumerate(_NAMES, start=1)
            for frame in fx.frames_for_record(
                "patch", m.user_patch_address(slot), name=name, seed=slot
            )
        )
    )
    return path


def three_patch_file(path: Path) -> Path:
    """Three invented user patches, slots 1, 2 and 3."""
    names = ("Quartz Pot", "Moss Lantern", "Velvet Circuit")
    path.write_bytes(
        b"".join(
            frame
            for slot, name in enumerate(names, start=1)
            for frame in fx.frames_for_record(
                "patch", m.user_patch_address(slot), name=name, seed=slot
            )
        )
    )
    return path


def patch_and_rhythm_file(path: Path) -> Path:
    """One invented patch (slot 1) followed by one invented rhythm (slot 1)."""
    path.write_bytes(
        b"".join(
            fx.frames_for_record(
                "patch", m.user_patch_address(1), name="Quartz Pot", seed=1
            )
        )
        + b"".join(
            fx.frames_for_record(
                "rhythm", m.user_rhythm_address(1), name="Copper Meadow", seed=3
            )
        )
    )
    return path


def patch_body(slot: int) -> bytes:
    return fx.record_for("patch", name=_NAMES[slot - 1], seed=slot)


def changed_slots(backup: Path) -> dict[str, Any]:
    return json.loads(Path(f"{backup}.changed.json").read_text(encoding="utf-8"))


def backup_count(path: Path) -> int:
    store = libdb.store(str(path))
    try:
        return store.count()
    finally:
        store.close()


def backup_rows(path: Path) -> list:
    store = libdb.store(str(path))
    try:
        return store.list_records()
    finally:
        store.close()


def demo_load(source: Path, backup: Path, library: Path, *extra: str) -> int:
    return cli.main(
        [
            "--demo",
            "db-load",
            "--file",
            str(source),
            "--db",
            str(library),
            "--bank",
            "USER",
            "--backup",
            str(backup),
            "--yes",
            *extra,
        ]
    )


class FakeDevice:
    """A device that serves invented bodies and records its writes.

    ``fail`` and ``mismatched`` are keyed by 0-based write ordinal. A
    failing write first reports ``blocks_before_fail`` blocks through
    ``on_progress``, so the confirmed-block count a failure carries is
    real. ``stored`` seeds what ``read_record`` hands back, keyed by
    ``(kind, base)`` -- the identical-record case.
    """

    def __init__(
        self,
        *,
        fail: dict[int, BaseException] | None = None,
        mismatched: dict[int, list[str]] | None = None,
        blocks_before_fail: int | dict[int, int] = 0,
        stored: dict[tuple[str, tuple[int, int, int, int]], bytes] | None = None,
    ) -> None:
        self.writes: list[tuple[str, tuple[int, ...], bytes]] = []
        self.gaps: list[float] = []
        self.stored = dict(stored or {})
        self._fail = fail or {}
        self._mismatched = mismatched or {}
        self._blocks_before_fail = blocks_before_fail

    def pace(self, gap: float) -> None:
        self.gaps.append(gap)

    def read_record(self, kind, base, *, timeout=None, lock=None) -> bytes:
        key = (kind, tuple(base))
        if key in self.stored:
            return self.stored[key]
        return fx.record_for(kind, name="Invented Existing", seed=sum(base) % 128)

    def write_record_blocks(
        self,
        kind,
        base,
        body,
        *,
        on_progress=None,
        verify=True,
        timeout=None,
        lock=None,
    ) -> list[str]:
        ordinal = len(self.writes)
        self.writes.append((kind, tuple(base), bytes(body)))
        total = len(layouts.LAYOUTS[kind].blocks)
        failure = self._fail.get(ordinal)
        if failure is not None:
            before_fail = (
                self._blocks_before_fail.get(ordinal, 0)
                if isinstance(self._blocks_before_fail, dict)
                else self._blocks_before_fail
            )
            if on_progress is not None:
                for done in range(1, before_fail + 1):
                    on_progress(done, total)
            raise failure
        if on_progress is not None:
            for done in range(1, total + 1):
                on_progress(done, total)
        self.stored[(kind, tuple(base))] = bytes(body)
        return list(self._mismatched.get(ordinal, []))


def fake_load(
    tmp_path: Path, source: Path, device: FakeDevice, *extra: str, bank: str = "USER"
) -> tuple[int, Path]:
    """Run one load against a fake device, preflight included."""
    backup = tmp_path / "backup.db"
    args = cli.build_parser().parse_args(
        [
            "db-load",
            "--db",
            str(tmp_path / "lib.db"),
            "--file",
            str(source),
            "--bank",
            bank,
            "--backup",
            str(backup),
            "--yes",
            *extra,
        ]
    )
    dbcli.preflight(args)
    return dbcli.run(args, device), backup


class TestTheFence:
    def test_without_yes_nothing_is_sent_and_no_backup_is_created(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = two_patch_file(tmp_path / "in.syx")
        backup = tmp_path / "backup.db"
        code = cli.main(
            [
                "--demo",
                "db-load",
                "--file",
                str(source),
                "--db",
                str(tmp_path / "lib.db"),
                "--bank",
                "USER",
                "--whole",
                "--backup",
                str(backup),
            ]
        )
        err = capsys.readouterr().err
        assert code == 2
        assert "Nothing has been sent" in err
        assert "Re-run with --yes." in err
        assert "2 record(s)" in err
        assert "USER" in err
        assert str(backup) in err
        assert not backup.exists()
        assert not Path(f"{backup}.changed.json").exists()

    def test_gap_out_of_range_is_a_usage_error(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = two_patch_file(tmp_path / "in.syx")
        backup = tmp_path / "backup.db"
        code = cli.main(
            [
                "--demo",
                "db-load",
                "--file",
                str(source),
                "--db",
                str(tmp_path / "lib.db"),
                "--bank",
                "USER",
                "--whole",
                "--backup",
                str(backup),
                "--yes",
                "--gap",
                "9",
            ]
        )
        err = capsys.readouterr().err
        assert code == 2
        assert "--gap is 0-5" in err
        assert not backup.exists()


def _five_patch_file(path: Path) -> Path:
    """Five invented patches: one too many for the four-slot R-USER."""
    path.write_bytes(
        b"".join(
            frame
            for slot in range(1, 6)
            for frame in fx.frames_for_record(
                "patch",
                m.user_patch_address(slot),
                name=f"Invented {slot}",
                seed=slot,
            )
        )
    )
    return path


def test_five_patches_into_four_slot_r_user_is_refused_in_preflight(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The fit refusal is exit 2, before any backup is created.

    Five patches ``--whole`` into the four-slot ``R-USER``: preflight now
    plans against an empty snapshot, ``plan_whole`` raises ``ValueError``
    there, and the refusal leaves as ``UsageError(..., 2)`` -- ``main``
    returns it as the ``error:`` exit code 2, with no backup file written
    and no device opened. A kind mismatch into ``R-USER`` would not
    exercise this: it is a per-slot refusal, not a raised planner error.
    """
    source = _five_patch_file(tmp_path / "in.syx")
    backup = tmp_path / "backup.db"
    code = cli.main(
        [
            "--demo",
            "db-load",
            "--file",
            str(source),
            "--db",
            str(tmp_path / "lib.db"),
            "--bank",
            "R-USER",
            "--whole",
            "--backup",
            str(backup),
            "--yes",
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "error:" in err
    assert "R-USER" in err
    assert not backup.exists()
    assert not Path(f"{backup}.changed.json").exists()


def test_handler_raised_usage_error_keeps_its_status_without_preflight(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The handler alone still refuses the same fit, with status 2.

    ``dbcli.run`` is called directly, with no preflight, so the refusal
    can only come from ``_cmd_load``: it backs up, snapshots, calls
    ``_build_load_plan`` and ``plan_whole`` raises there, wrapped as
    ``UsageError(..., 2)`` -- the handler re-plans and refuses whole
    rather than depending on preflight having caught it first.
    """
    source = _five_patch_file(tmp_path / "in.syx")
    backup = tmp_path / "backup.db"
    args = cli.build_parser().parse_args(
        [
            "db-load",
            "--db",
            str(tmp_path / "lib.db"),
            "--file",
            str(source),
            "--bank",
            "R-USER",
            "--whole",
            "--backup",
            str(backup),
            "--yes",
        ]
    )
    device = FakeDevice()
    with pytest.raises(dbcli.UsageError) as excinfo:
        dbcli.run(args, device)
    capsys.readouterr()
    assert excinfo.value.status == 2
    assert "R-USER" in str(excinfo.value)
    assert device.writes == []


class TestDemoLoad:
    def test_whole_loads_two_patches_and_records_them(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        source = two_patch_file(tmp_path / "in.syx")
        backup = tmp_path / "backup.db"
        code = demo_load(source, backup, tmp_path / "lib.db", "--whole")
        out = capsys.readouterr().out
        assert code == 0
        assert 'slot 001 <- "Quartz Pot" (replaces ' in out
        assert 'slot 002 <- "Moss Lantern" (replaces ' in out
        assert "2 slot(s) will be overwritten" in out
        assert "loaded 2 of 2, skipped 0" in out
        assert f"backed up 128 user-bank record(s) to {backup}" in out
        assert backup.exists()
        # A load backs up only the bank it writes: USER alone, not all three.
        assert backup_count(backup) == 128
        assert {row.source_label for row in backup_rows(backup)} == {"USER"}
        changed = changed_slots(backup)
        assert changed["bank"] == "USER"
        assert changed["slots"] == [1, 2]
        assert changed["written"] == 2

    def test_map_loads_into_the_named_slots(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        source = two_patch_file(tmp_path / "in.syx")
        backup = tmp_path / "backup.db"
        code = demo_load(
            source, backup, tmp_path / "lib.db", "--map", "1:5", "--map", "2:6"
        )
        out = capsys.readouterr().out
        assert code == 0
        assert "slot 005" in out
        assert "slot 006" in out
        assert "loaded 2 of 2, skipped 0" in out
        changed = changed_slots(backup)
        assert changed["slots"] == [5, 6]

    def test_r_user_load_backs_up_only_r_user(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        source = tmp_path / "in.syx"
        source.write_bytes(
            b"".join(
                fx.frames_for_record(
                    "rhythm",
                    m.user_rhythm_address(1),
                    name="Copper Meadow",
                    seed=3,
                )
            )
        )
        backup = tmp_path / "backup.db"
        code = cli.main(
            [
                "--demo",
                "db-load",
                "--file",
                str(source),
                "--db",
                str(tmp_path / "lib.db"),
                "--bank",
                "R-USER",
                "--whole",
                "--backup",
                str(backup),
                "--yes",
            ]
        )
        out = capsys.readouterr().out
        assert code == 0
        assert "loaded 1 of 1, skipped 0" in out
        assert f"backed up 4 user-bank record(s) to {backup}" in out
        assert backup.exists()
        assert backup_count(backup) == 4
        rows = backup_rows(backup)
        assert {row.source_label for row in rows} == {"R-USER"}
        assert {row.kind for row in rows} == {"rhythm"}
        changed = changed_slots(backup)
        assert changed["bank"] == "R-USER"
        assert changed["slots"] == [1]


class TestFakeDeviceLoad:
    def test_a_patch_into_the_rhythm_bank_is_refused_and_not_written(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # Preflight plans against an empty snapshot, so the kind mismatch
        # is refused there as exit 2, before the device is asked for a
        # backup or any write: no backup file, no writes, no pace set.
        source = two_patch_file(tmp_path / "in.syx")
        device = FakeDevice()
        with pytest.raises(dbcli.UsageError) as excinfo:
            fake_load(tmp_path, source, device, "--whole", bank="R-USER")
        capsys.readouterr()
        assert excinfo.value.status == 2
        assert "refused" in str(excinfo.value)
        assert "holds rhythm records, not patch" in str(excinfo.value)
        assert device.writes == []
        assert device.gaps == []
        assert not (tmp_path / "backup.db").exists()

    def test_records_already_in_place_are_not_written(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = two_patch_file(tmp_path / "in.syx")
        stored = {
            ("patch", m.user_patch_address(1)): patch_body(1),
            ("patch", m.user_patch_address(2)): patch_body(2),
        }
        device = FakeDevice(stored=stored)
        code, _backup = fake_load(tmp_path, source, device, "--whole")
        out = capsys.readouterr().out
        assert code == 0
        assert "already in place" in out
        assert device.writes == []

    def test_a_timeout_on_the_second_slot_stops_the_load(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = two_patch_file(tmp_path / "in.syx")
        device = FakeDevice(fail={1: TimeoutError("the unit went silent: no reply")})
        code, backup = fake_load(tmp_path, source, device, "--whole")
        captured = capsys.readouterr()
        assert code == 1
        assert "slot 002" in captured.err
        assert "the unit went silent" in captured.err
        assert "may be partially overwritten" in captured.err
        assert str(backup) in captured.err
        # Both slots were started, so both are recorded for undo and the
        # count says which one was not confirmed.
        assert "loaded 2 of 2" in captured.out
        assert "not confirmed: 002" in captured.out
        assert changed_slots(backup)["slots"] == [1, 2]
        assert device.gaps == [0.1]

    def test_an_interrupt_warns_about_the_partial_slot(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = two_patch_file(tmp_path / "in.syx")
        device = FakeDevice(fail={1: KeyboardInterrupt()}, blocks_before_fail=1)
        code, backup = fake_load(tmp_path, source, device, "--whole")
        err = capsys.readouterr().err
        assert code == 130
        assert "slot 002" in err
        assert "partially" in err
        assert str(backup) in err
        assert changed_slots(backup)["slots"] == [1, 2]

    def test_a_writer_interrupt_warns_about_the_partial_slot(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        source = two_patch_file(tmp_path / "in.syx")
        device = FakeDevice()

        def raising_writer(*args: Any, **kwargs: Any) -> Any:
            # The interrupt lands on the first slot, in flight: the
            # writer reported it started, then raised instead of
            # returning. That slot is recorded for undo like any other
            # started slot, even though nothing was confirmed for it.
            progress = kwargs.get("progress")
            steps = args[1] if len(args) > 1 else ()
            writing = [step for step in steps if step.state == "write"]
            if progress is not None and writing:
                progress(writing[0], 1, len(writing), 0)
            raise KeyboardInterrupt

        monkeypatch.setattr(dbcli.userwrite, "write", raising_writer)
        code, backup = fake_load(tmp_path, source, device, "--whole")
        captured = capsys.readouterr()
        assert code == 130
        assert "slot 001" in captured.err
        assert "partially" in captured.err
        assert str(backup) in captured.err
        assert changed_slots(backup)["slots"] == [1]
        assert "loaded 1 of 2, skipped 0" in captured.out

    def test_a_writer_interrupt_before_any_write_started_records_nothing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        source = two_patch_file(tmp_path / "in.syx")
        device = FakeDevice()

        def early_raising_writer(*_args: Any, **_kwargs: Any) -> Any:
            raise KeyboardInterrupt

        monkeypatch.setattr(dbcli.userwrite, "write", early_raising_writer)
        code, backup = fake_load(tmp_path, source, device, "--whole")
        captured = capsys.readouterr()
        assert code == 130
        assert "before any write started" in captured.err
        assert "may be partially overwritten" not in captured.err
        assert "WARNING" not in captured.err
        assert not Path(f"{backup}.changed.json").exists()
        assert "loaded 0 of 2, skipped 0" in captured.out
        assert device.writes == []

    def test_records_can_come_from_library_rows(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = two_patch_file(tmp_path / "in.syx")
        library = tmp_path / "lib.db"
        assert cli.main(["db-import", str(source), "--db", str(library)]) == 0
        store = libdb.store(str(library))
        try:
            record_id = store.list_records()[0].id
        finally:
            store.close()
        capsys.readouterr()
        backup = tmp_path / "backup.db"
        args = cli.build_parser().parse_args(
            [
                "db-load",
                "--db",
                str(library),
                "--id",
                str(record_id),
                "--bank",
                "USER",
                "--whole",
                "--backup",
                str(backup),
                "--yes",
            ]
        )
        dbcli.preflight(args)
        device = FakeDevice()
        assert dbcli.run(args, device) == 0
        assert device.writes == [("patch", m.user_patch_address(1), patch_body(1))]
        assert changed_slots(backup)["slots"] == [1]

    def test_a_missing_library_id_is_refused_by_name(self, tmp_path: Path) -> None:
        args = cli.build_parser().parse_args(
            [
                "db-load",
                "--db",
                str(tmp_path / "lib.db"),
                "--id",
                "999",
                "--bank",
                "USER",
                "--whole",
                "--backup",
                str(tmp_path / "backup.db"),
                "--yes",
            ]
        )
        with pytest.raises(dbcli.UsageError, match="id 999") as excinfo:
            dbcli.preflight(args)
        assert excinfo.value.status == 1

    def test_a_mismatched_block_is_named_and_fails_the_load(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = two_patch_file(tmp_path / "in.syx")
        device = FakeDevice(mismatched={0: ["Tone1"]})
        code, backup = fake_load(tmp_path, source, device, "--whole")
        captured = capsys.readouterr()
        assert code == 1
        assert "slot 001" in captured.err
        assert "blocks did not read back identical: Tone1" in captured.err
        assert changed_slots(backup)["slots"] == [1, 2]


class TestRefusalsStopTheWholeRun:
    """A refused step refuses the run, not just its own slot."""

    def test_a_duplicate_map_target_writes_nothing(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # Preflight plans against an empty snapshot, so two records
        # mapped to slot 1 are exit 2 before any device is built and
        # before any backup file is created.
        source = two_patch_file(tmp_path / "in.syx")
        backup = tmp_path / "backup.db"
        code = cli.main(
            [
                "--demo",
                "db-load",
                "--file",
                str(source),
                "--db",
                str(tmp_path / "lib.db"),
                "--bank",
                "USER",
                "--map",
                "1:1",
                "--map",
                "2:1",
                "--backup",
                str(backup),
                "--yes",
            ]
        )
        captured = capsys.readouterr()
        assert code == 2
        assert "error:" in captured.err
        assert "slot 001" in captured.err
        assert "already taken by item 0" in captured.err
        assert not backup.exists()
        assert not Path(f"{backup}.changed.json").exists()

    def test_a_patch_aimed_at_r_user_writes_no_rhythm_either(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # The rhythm in this file is valid for R-USER and would have been
        # written under the old per-slot behaviour; the refused patch
        # now stops the whole run in preflight, exit 2, before the first
        # DT1 and before any backup file is created.
        source = patch_and_rhythm_file(tmp_path / "in.syx")
        backup = tmp_path / "backup.db"
        code = cli.main(
            [
                "--demo",
                "db-load",
                "--file",
                str(source),
                "--db",
                str(tmp_path / "lib.db"),
                "--bank",
                "R-USER",
                "--whole",
                "--backup",
                str(backup),
                "--yes",
            ]
        )
        captured = capsys.readouterr()
        assert code == 2
        assert "error:" in captured.err
        assert "holds rhythm records, not patch" in captured.err
        assert not backup.exists()

    def test_the_handler_still_refuses_a_duplicate_map_without_preflight(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # Called directly, with no preflight, the handler must still
        # re-plan against the real snapshot and refuse the whole run:
        # it backs up first, then the refusal returns 1 with no writes.
        source = two_patch_file(tmp_path / "in.syx")
        backup = tmp_path / "backup.db"
        args = cli.build_parser().parse_args(
            [
                "db-load",
                "--db",
                str(tmp_path / "lib.db"),
                "--file",
                str(source),
                "--bank",
                "USER",
                "--map",
                "1:5",
                "--map",
                "2:5",
                "--backup",
                str(backup),
                "--yes",
            ]
        )
        device = FakeDevice()
        code = dbcli.run(args, device)
        captured = capsys.readouterr()
        assert code == 1
        assert device.writes == []
        assert tuple(m.user_patch_address(5)) not in [
            base for _kind, base, _body in device.writes
        ]
        assert "slot 005" in captured.out
        assert "already taken by item 0" in captured.out
        assert "1 record(s) refused; nothing was written" in captured.err


def load_args_without_preflight(
    tmp_path: Path, source: Path, *extra: str
) -> argparse.Namespace:
    """Parsed ``db-load`` args with no preflight run and no ``--backup``."""
    return cli.build_parser().parse_args(
        [
            "db-load",
            "--db",
            str(tmp_path / "lib.db"),
            "--file",
            str(source),
            "--bank",
            "USER",
            "--whole",
            "--yes",
            *extra,
        ]
    )


class TestCheckedBackupPathIsTheOneUsed:
    """The handler uses the checked path, and checks it when preflight skipped."""

    def test_an_existing_cached_backup_path_is_refused_before_any_write(
        self, tmp_path: Path
    ) -> None:
        source = two_patch_file(tmp_path / "in.syx")
        existing = tmp_path / "already.db"
        existing.write_bytes(b"an older backup")
        args = load_args_without_preflight(tmp_path, source)
        # What preflight would have cached: this exact path, not a
        # freshly stamped one beside the library.
        args.load_backup_path = str(existing)
        device = FakeDevice()
        with pytest.raises(dbcli.UsageError, match="already exists") as excinfo:
            dbcli.run(args, device)
        assert str(existing) in str(excinfo.value)
        assert device.writes == []
        assert device.gaps == []

    def test_a_cached_backup_path_in_a_missing_folder_is_refused(
        self, tmp_path: Path
    ) -> None:
        source = two_patch_file(tmp_path / "in.syx")
        missing = tmp_path / "missing-folder"
        cached = missing / "backup.db"
        args = load_args_without_preflight(tmp_path, source)
        args.load_backup_path = str(cached)
        device = FakeDevice()
        with pytest.raises(dbcli.UsageError, match="is not a directory") as excinfo:
            dbcli.run(args, device)
        assert str(missing) in str(excinfo.value)
        assert device.writes == []
        assert not missing.exists()

    def test_a_missing_backup_folder_is_refused_by_name_via_the_cli(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = two_patch_file(tmp_path / "in.syx")
        missing = tmp_path / "missing-folder"
        backup = missing / "backup.db"
        code = demo_load(source, backup, tmp_path / "lib.db", "--whole")
        err = capsys.readouterr().err
        assert code == 2
        assert str(missing) in err
        assert not backup.exists()
        assert not missing.exists()


def loaded_demo_bridge(
    tmp_path: Path,
) -> tuple[DemoBridge, Path, Path, dict[int, bytes]]:
    """One demo bridge after a two-patch load, and what it held before."""
    source = two_patch_file(tmp_path / "in.syx")
    backup = tmp_path / "backup.db"
    library = tmp_path / "lib.db"
    bridge = DemoBridge()
    before = {
        slot: bridge.read_record("patch", m.user_patch_address(slot)) for slot in (1, 2)
    }
    args = cli.build_parser().parse_args(
        [
            "db-load",
            "--file",
            str(source),
            "--db",
            str(library),
            "--bank",
            "USER",
            "--whole",
            "--backup",
            str(backup),
            "--yes",
        ]
    )
    dbcli.preflight(args)
    assert dbcli.run(args, bridge) == 0
    return bridge, backup, library, before


def run_undo(device: Any, backup: Path, library: Path, save: Path, *extra: str) -> int:
    """Run one undo against a bridge the caller keeps, preflight included."""
    args = cli.build_parser().parse_args(
        [
            "db-undo-load",
            str(backup),
            "--db",
            str(library),
            "--save",
            str(save),
            *extra,
        ]
    )
    dbcli.preflight(args)
    return dbcli.run(args, device)


class TestUndo:
    def test_undo_restores_the_pre_load_bodies(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        bridge, backup, library, before = loaded_demo_bridge(tmp_path)
        capsys.readouterr()
        save = tmp_path / "save.db"
        code = run_undo(bridge, backup, library, save, "--yes")
        out = capsys.readouterr().out
        assert code == 0
        assert "slot 001 <- " in out
        assert '(replaces "Quartz Pot")' in out
        assert "slot 002 <- " in out
        assert '(replaces "Moss Lantern")' in out
        assert "restored 2 of 2 slot(s)" in out
        for slot in (1, 2):
            held = bridge.read_record("patch", m.user_patch_address(slot))
            assert held == before[slot]
        assert not Path(f"{save}.changed.json").exists()

    def test_undo_takes_its_own_backup_of_only_the_changed_bank(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        bridge, backup, library, _before = loaded_demo_bridge(tmp_path)
        capsys.readouterr()
        save = tmp_path / "save.db"
        assert run_undo(bridge, backup, library, save, "--yes") == 0
        out = capsys.readouterr().out
        assert f"backed up 128 user-bank record(s) to {save}" in out
        assert save.exists()
        rows = backup_rows(save)
        assert len(rows) == 128
        assert {row.source_label for row in rows} == {"USER"}

    def test_undo_accepts_an_old_three_bank_backup(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # A backup taken before load backups narrowed to one bank holds
        # all three; the undo reads its rows by bank label, so it must
        # still restore from such a file. Build it with the default
        # three-bank sweep, then change the bridge the way a load would.
        bridge = DemoBridge()
        backup = tmp_path / "old-backup.db"
        result = userbackup.backup_user_banks(bridge, str(backup))
        assert result.count == 196
        assert {row.source_label for row in backup_rows(backup)} == {
            "USER",
            "R-USER",
            "P-USER",
        }
        before = {
            slot: bridge.read_record("patch", m.user_patch_address(slot))
            for slot in (1, 2)
        }
        for slot in (1, 2):
            assert (
                bridge.write_record_blocks(
                    "patch", m.user_patch_address(slot), patch_body(slot)
                )
                == []
            )
        assert userbackup.record_changed_slots(str(backup), "USER", [1, 2]) == ""
        capsys.readouterr()
        save = tmp_path / "save.db"
        code = run_undo(bridge, backup, tmp_path / "lib.db", save, "--yes")
        out = capsys.readouterr().out
        assert code == 0
        assert "restored 2 of 2 slot(s)" in out
        for slot in (1, 2):
            held = bridge.read_record("patch", m.user_patch_address(slot))
            assert held == before[slot]
        # The undo's own save backup is the narrowed one-bank sweep.
        assert backup_count(save) == 128
        assert {row.source_label for row in backup_rows(save)} == {"USER"}

    def test_without_yes_nothing_is_sent_and_no_save_is_created(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _bridge, backup, library, _before = loaded_demo_bridge(tmp_path)
        capsys.readouterr()
        save = tmp_path / "save.db"
        code = cli.main(
            [
                "--demo",
                "db-undo-load",
                str(backup),
                "--db",
                str(library),
                "--save",
                str(save),
            ]
        )
        err = capsys.readouterr().err
        assert code == 2
        assert "nothing has been sent" in err
        assert str(backup) in err
        assert "USER" in err
        assert "001" in err
        assert "002" in err
        assert not save.exists()

    def test_a_backup_without_a_changed_record_cannot_be_undone(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _bridge, backup, library, _before = loaded_demo_bridge(tmp_path)
        capsys.readouterr()
        Path(f"{backup}.changed.json").unlink()
        save = tmp_path / "save.db"
        code = cli.main(
            [
                "--demo",
                "db-undo-load",
                str(backup),
                "--db",
                str(library),
                "--save",
                str(save),
                "--yes",
            ]
        )
        err = capsys.readouterr().err
        assert code == 1
        assert "does not record which slots a load changed" in err
        assert "cannot be undone slot-by-slot" in err
        assert "whole-bank restore is deliberately not offered here" in err
        assert not save.exists()

    def test_a_changed_slot_the_backup_does_not_hold_is_refused(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _bridge, backup, _library, _before = loaded_demo_bridge(tmp_path)
        capsys.readouterr()
        partial = tmp_path / "partial.db"
        store = libdb.store(str(backup))
        try:
            row = next(
                record
                for record in store.list_records()
                if record.source_label == "USER" and record.source_slot == 1
            )
            body = bytes(row.record)
            kind = row.kind
        finally:
            store.close()
        store = libdb.store(str(partial))
        try:
            store.insert_record(
                body,
                kind=kind,
                source_kind="device",
                source_path="",
                source_slot=1,
                source_label="USER",
            )
        finally:
            store.close()
        Path(f"{partial}.changed.json").write_text(
            json.dumps({"bank": "USER", "slots": [1, 2], "written": 2}),
            encoding="utf-8",
        )
        save = tmp_path / "save.db"
        code = cli.main(
            [
                "--demo",
                "db-undo-load",
                str(partial),
                "--db",
                str(tmp_path / "lib.db"),
                "--save",
                str(save),
                "--yes",
            ]
        )
        err = capsys.readouterr().err
        assert code == 1
        assert "002" in err
        assert "slot 2" in err
        assert not save.exists()

    @pytest.mark.parametrize(
        ("payload", "bad"),
        [
            ({"bank": "NOPE", "slots": [1]}, "NOPE"),
            ({"bank": "USER", "slots": []}, "[]"),
            ({"bank": "USER", "slots": [999]}, "999"),
        ],
    )
    def test_a_malformed_changed_record_names_the_bad_value(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        payload: dict[str, Any],
        bad: str,
    ) -> None:
        _bridge, backup, library, _before = loaded_demo_bridge(tmp_path)
        capsys.readouterr()
        Path(f"{backup}.changed.json").write_text(json.dumps(payload), encoding="utf-8")
        save = tmp_path / "save.db"
        code = cli.main(
            [
                "--demo",
                "db-undo-load",
                str(backup),
                "--db",
                str(library),
                "--save",
                str(save),
                "--yes",
            ]
        )
        err = capsys.readouterr().err
        assert code == 1
        assert bad in err
        assert not save.exists()

    def test_a_timeout_mid_undo_names_the_failure_and_the_save(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = two_patch_file(tmp_path / "in.syx")
        device = FakeDevice()
        code, backup = fake_load(tmp_path, source, device, "--whole")
        assert code == 0
        capsys.readouterr()
        undo_device = FakeDevice(
            fail={1: TimeoutError("the unit went silent: no reply")},
            blocks_before_fail=1,
            stored=dict(device.stored),
        )
        save = tmp_path / "save.db"
        code = run_undo(undo_device, backup, tmp_path / "lib.db", save, "--yes")
        captured = capsys.readouterr()
        assert code == 1
        assert "slot 002" in captured.err
        assert "the unit went silent" in captured.err
        assert "WARNING" in captured.err
        assert "partially" in captured.err
        assert str(save) in captured.err
        assert "restored 1 of 2 slot(s)" in captured.out
        assert save.exists()

    def test_an_undo_interrupted_after_an_earlier_failure_counts_only_written(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        source = three_patch_file(tmp_path / "in.syx")
        device = FakeDevice()
        code, backup = fake_load(tmp_path, source, device, "--whole")
        assert code == 0
        capsys.readouterr()
        undo_device = FakeDevice(
            fail={0: OSError("invented transport stall")},
            stored=dict(device.stored),
        )

        def writer(dev: Any, steps: Any, progress: Any = None, **_kwargs: Any) -> Any:
            # Mirrors xv.userwrite.write's progress contract (failures
            # so far), but raises KeyboardInterrupt on the third write
            # instead of returning an interrupted outcome: slot 1 fails
            # with a plain transport error, slot 2 lands, slot 3 is in
            # flight when the interrupt arrives.
            writing = [step for step in steps if step.state == "write"]
            failures = 0
            for index, step in enumerate(writing, start=1):
                if progress is not None:
                    progress(step, index, len(writing), failures)
                try:
                    if index == 3:
                        raise KeyboardInterrupt
                    dev.write_record_blocks(
                        step.item.kind,
                        step.base,
                        step.body,
                        on_progress=None,
                    )
                except OSError:
                    failures += 1
            return None

        monkeypatch.setattr(dbcli.userwrite, "write", writer)
        save = tmp_path / "save.db"
        code = run_undo(undo_device, backup, tmp_path / "lib.db", save, "--yes")
        captured = capsys.readouterr()
        assert code == 130
        assert "slot 003" in captured.err
        assert "may be partially overwritten" in captured.err
        assert str(save) in captured.err
        # Only slot 2 was actually restored: slot 1 failed and slot 3
        # never finished, so the count must not credit the failed slot.
        assert "restored 1 of 3 slot(s)" in captured.out


class TestStartedSlotsAreRecorded:
    """Every slot whose write was started is warned about and recorded."""

    def test_first_block_timeout_warns_records_and_undo_accepts(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = two_patch_file(tmp_path / "in.syx")
        # Zero blocks confirmed: the DT1 for the first block was already
        # sent before its read-back timed out.
        device = FakeDevice(fail={0: TimeoutError("the unit went silent: no reply")})
        code, backup = fake_load(tmp_path, source, device, "--whole")
        captured = capsys.readouterr()
        assert code == 1
        warnings = [
            line for line in captured.err.splitlines() if line.startswith("WARNING")
        ]
        assert len(warnings) == 1
        assert "slot 001" in warnings[0]
        assert "may be partially overwritten" in warnings[0]
        assert "its write was started and not confirmed" in warnings[0]
        assert "0 block(s) confirmed" not in warnings[0]
        assert str(backup) in warnings[0]
        assert changed_slots(backup) == {"bank": "USER", "slots": [1], "written": 1}
        assert "loaded 1 of 2" in captured.out
        assert "not confirmed: 001" in captured.out
        # The undo's own validation accepts the record, and the undo runs.
        assert dbcli._read_changed_slots(str(backup)) == ("USER", (1,))
        save = tmp_path / "save.db"
        code = run_undo(DemoBridge(), backup, tmp_path / "lib.db", save, "--yes")
        out = capsys.readouterr().out
        assert code == 0
        assert "restored 1 of 1 slot(s)" in out
        assert save.exists()

    def test_two_failures_are_both_warned_in_write_order(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = two_patch_file(tmp_path / "in.syx")
        device = FakeDevice(
            fail={
                0: OSError("invented transport stall"),
                1: OSError("invented transport stall"),
            },
            blocks_before_fail={0: 0, 1: 2},
        )
        code, backup = fake_load(tmp_path, source, device, "--whole")
        captured = capsys.readouterr()
        assert code == 1
        warnings = [
            line for line in captured.err.splitlines() if line.startswith("WARNING")
        ]
        assert len(warnings) == 2
        assert "slot 001" in warnings[0]
        assert "may be partially overwritten" in warnings[0]
        assert "block(s) confirmed before the failure" not in warnings[0]
        assert str(backup) in warnings[0]
        assert "slot 002" in warnings[1]
        assert "; 2 block(s) confirmed before the failure" in warnings[1]
        assert str(backup) in warnings[1]
        assert changed_slots(backup) == {"bank": "USER", "slots": [1, 2], "written": 2}
        assert "loaded 2 of 2" in captured.out
        assert "not confirmed: 001, 002" in captured.out

    def test_successful_run_records_write_order_without_duplicates(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        source = two_patch_file(tmp_path / "in.syx")
        device = FakeDevice()
        code, backup = fake_load(
            tmp_path, source, device, "--map", "2:6", "--map", "1:5"
        )
        captured = capsys.readouterr()
        assert code == 0
        changed = changed_slots(backup)
        assert set(changed) == {"bank", "slots", "written"}
        assert changed == {"bank": "USER", "slots": [6, 5], "written": 2}
        assert len(changed["slots"]) == len(set(changed["slots"]))
        assert [write[1] for write in device.writes] == [
            tuple(m.user_patch_address(6)),
            tuple(m.user_patch_address(5)),
        ]
        assert "loaded 2 of 2, skipped 0" in captured.out
        assert "not confirmed" not in captured.out

    def test_writer_interrupt_after_two_written_names_the_in_flight_slot(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        source = three_patch_file(tmp_path / "in.syx")
        device = FakeDevice()

        def writer(dev: Any, steps: Any, progress: Any = None, **_kwargs: Any) -> Any:
            writing = [step for step in steps if step.state == "write"]
            for index, step in enumerate(writing, start=1):
                if progress is not None:
                    progress(step, index, len(writing), 0)
                if index < 3:
                    dev.write_record_blocks(
                        step.item.kind,
                        step.base,
                        step.body,
                        on_progress=None,
                    )
                else:
                    raise KeyboardInterrupt
            return None

        monkeypatch.setattr(dbcli.userwrite, "write", writer)
        code, backup = fake_load(tmp_path, source, device, "--whole")
        captured = capsys.readouterr()
        assert code == 130
        # The in-flight slot 3 is recorded too, in write order: the
        # interrupt can land after its write returned, and the undo
        # re-plans against a fresh read, so recording it is always safe.
        assert changed_slots(backup)["slots"] == [1, 2, 3]
        warnings = [
            line for line in captured.err.splitlines() if line.startswith("WARNING")
        ]
        assert len(warnings) == 1
        assert "slot 003" in warnings[0]
        assert "partially" in warnings[0]
        assert str(backup) in warnings[0]
        assert "loaded 3 of 3, skipped 0" in captured.out


class TestDemoTargetIsolation:
    """A demo load/undo with no ``--db`` must not touch the real library.

    ``db-load`` and ``db-undo-load`` resolved an unnamed ``--db`` to the
    default library even under ``--demo`` -- probing it in preflight --
    unlike ``db-capture`` and ``db-jv-import``, which use the in-memory
    target. A broken default library therefore refused a demo run.
    """

    def _isolate_home(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        # Every platform branch of vinsynlib's data_dir() must land under
        # tmp_path: XDG on Linux, HOME (~/Library/Application Support) on
        # macOS, and LOCALAPPDATA/APPDATA (USERPROFILE for ~) on Windows.
        # Setting only HOME/XDG left the Windows branch resolving to the
        # real %LOCALAPPDATA%\rxved, where a leftover sysex-library.db
        # made the "does not exist" assertions below fail.
        home = tmp_path / "home"
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
        monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
        # With every branch redirected, the env-resolved paths are
        # already inside tmp_path and their parents do not exist yet.
        # Freeze them by patching the exact functions the CLI calls --
        # dbcli._target_path via xv.syxdb.default_path and
        # dbcli._slot_notes via rxved.favorites.default_path -- so a
        # platform branch that ignores some env vars (macOS ignores XDG)
        # cannot escape, and the returned path is the one the CLI uses.
        default = Path(libdb.default_path())
        monkeypatch.setattr("xv.syxdb.default_path", lambda: str(default))
        favorites_default = Path(favmod.default_path())
        monkeypatch.setattr(
            "rxved.favorites.default_path", lambda: str(favorites_default)
        )
        return default

    @pytest.mark.parametrize("existing", [False, True])
    def test_demo_load_without_db_does_not_touch_default_library(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        existing: bool,
    ) -> None:
        default = self._isolate_home(tmp_path, monkeypatch)
        if existing:
            default.parent.mkdir(parents=True, exist_ok=True)
            default.write_bytes(b"not a library")
        source = two_patch_file(tmp_path / "in.syx")
        backup = tmp_path / "backup.db"
        code = cli.main(
            [
                "--demo",
                "db-load",
                "--file",
                str(source),
                "--bank",
                "USER",
                "--whole",
                "--backup",
                str(backup),
                "--yes",
            ]
        )
        out = capsys.readouterr().out
        assert code == 0
        assert "loaded 2 of 2, skipped 0" in out
        assert backup.exists()
        if existing:
            assert default.read_bytes() == b"not a library"
        else:
            assert not default.exists()

    def test_demo_load_with_explicit_db_is_still_probed(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # db-load stores no library rows -- its target is probed in
        # preflight and read when the source is --id -- so an explicit
        # broken library being refused is what "honoured" looks like:
        # it must not be silently diverted to the demo's memory target.
        explicit = tmp_path / "explicit.db"
        explicit.write_bytes(b"not a library")
        source = two_patch_file(tmp_path / "in.syx")
        backup = tmp_path / "backup.db"
        code = cli.main(
            [
                "--demo",
                "db-load",
                "--file",
                str(source),
                "--db",
                str(explicit),
                "--bank",
                "USER",
                "--whole",
                "--backup",
                str(backup),
                "--yes",
            ]
        )
        capsys.readouterr()
        assert code == 2
        assert explicit.read_bytes() == b"not a library"
        assert not backup.exists()

    def test_demo_undo_without_db_does_not_touch_default_library(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        default = self._isolate_home(tmp_path, monkeypatch)
        default.parent.mkdir(parents=True, exist_ok=True)
        default.write_bytes(b"not a library")
        source = two_patch_file(tmp_path / "in.syx")
        backup = tmp_path / "backup.db"
        save = tmp_path / "save.db"
        bridge = DemoBridge()
        load_args = cli.build_parser().parse_args(
            [
                "--demo",
                "db-load",
                "--file",
                str(source),
                "--bank",
                "USER",
                "--whole",
                "--backup",
                str(backup),
                "--yes",
            ]
        )
        dbcli.preflight(load_args)
        assert dbcli.run(load_args, bridge) == 0
        undo_args = cli.build_parser().parse_args(
            [
                "--demo",
                "db-undo-load",
                str(backup),
                "--save",
                str(save),
                "--yes",
            ]
        )
        dbcli.preflight(undo_args)
        assert dbcli.run(undo_args, bridge) == 0
        assert save.exists()
        assert default.read_bytes() == b"not a library"

    def test_demo_undo_with_explicit_db_is_still_probed(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _bridge, backup, _library, _before = loaded_demo_bridge(tmp_path)
        capsys.readouterr()
        explicit = tmp_path / "explicit.db"
        explicit.write_bytes(b"not a library")
        save = tmp_path / "save.db"
        code = cli.main(
            [
                "--demo",
                "db-undo-load",
                str(backup),
                "--db",
                str(explicit),
                "--save",
                str(save),
                "--yes",
            ]
        )
        capsys.readouterr()
        assert code == 2
        assert explicit.read_bytes() == b"not a library"
        assert not save.exists()

    def test_demo_id_without_db_never_opens_real_library(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        default = self._isolate_home(tmp_path, monkeypatch)
        backup = tmp_path / "backup.db"
        code = cli.main(
            [
                "--demo",
                "db-load",
                "--id",
                "1",
                "--bank",
                "USER",
                "--whole",
                "--backup",
                str(backup),
                "--yes",
            ]
        )
        err = capsys.readouterr().err
        # The in-memory demo library holds no row 1, so the run refuses
        # honestly instead of reading the user's real library.
        assert code == 1
        assert "no library record with id 1" in err
        assert not default.exists()
        assert not backup.exists()

    def test_demo_id_with_explicit_db_uses_the_explicit_file(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        default = self._isolate_home(tmp_path, monkeypatch)
        source = two_patch_file(tmp_path / "in.syx")
        library = tmp_path / "explicit.db"
        assert cli.main(["db-import", str(source), "--db", str(library)]) == 0
        store = libdb.store(str(library))
        try:
            record_id = store.list_records()[0].id
        finally:
            store.close()
        capsys.readouterr()
        backup = tmp_path / "backup.db"
        code = cli.main(
            [
                "--demo",
                "db-load",
                "--id",
                str(record_id),
                "--db",
                str(library),
                "--bank",
                "USER",
                "--whole",
                "--backup",
                str(backup),
                "--yes",
            ]
        )
        out = capsys.readouterr().out
        assert code == 0
        assert "loaded 1 of 1, skipped 0" in out
        assert changed_slots(backup)["slots"] == [1]
        assert library.exists()
        assert not default.exists()

    def test_demo_load_without_db_or_backup_creates_nothing_under_data_dir(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        # With neither --db nor --backup, the implicit backup must go to
        # the temp dir (the demo target is :memory:), never beside the
        # real library under the isolated data dir.
        default = self._isolate_home(tmp_path, monkeypatch)
        data_dir = tmp_path / "data"
        source = two_patch_file(tmp_path / "in.syx")
        backup_path: Path | None = None
        try:
            code = cli.main(
                [
                    "--demo",
                    "db-load",
                    "--file",
                    str(source),
                    "--bank",
                    "USER",
                    "--whole",
                    "--yes",
                ]
            )
            out = capsys.readouterr().out
            assert code == 0
            assert "loaded 2 of 2, skipped 0" in out
            match = re.search(r"backed up \d+ user-bank record\(s\) to (\S+)", out)
            assert match is not None
            backup_path = Path(match.group(1))
            assert backup_path.parent == Path(tempfile.gettempdir())
            assert backup_path.exists()
            assert not default.exists()
            assert not data_dir.exists() or not any(data_dir.rglob("*"))
        finally:
            if backup_path is not None:
                backup_path.unlink(missing_ok=True)
                Path(f"{backup_path}.changed.json").unlink(missing_ok=True)
