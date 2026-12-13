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

"""Restoring one record into a user slot: the plan, the writer, the fence.

Every test here is synthetic. The fake device is a subclass that stores what
it is sent, so the read-back verification has something honest to compare
against, and no port is opened by anything in this file.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import rxved_fixtures as fx
from rxved import cli, dbcli
from rxved import demo as demo_mod
from xv import bridge as b
from xv import layouts
from xv import messages as m
from xv import restore


def _body(kind: str = "patch", name: str = "Invented") -> bytes:
    return fx.record_for(kind, name=name)


class TestThePlan:
    def test_a_patch_lands_on_its_slot_base(self) -> None:
        plan = restore.plan("patch", "USER", 2, _body())
        assert plan.base == m.user_patch_address(2)
        assert (plan.kind, plan.bank_id, plan.slot) == ("patch", "USER", 2)

    def test_blocks_are_the_record_split_in_layout_order(self) -> None:
        body = _body("rhythm", "Invented Rhythm")
        plan = restore.plan("rhythm", "R-USER", 3, body)
        blocks = plan.blocks()
        assert len(blocks) == len(layouts.LAYOUTS["rhythm"].blocks)
        assert b"".join(payload for _address, payload in blocks) == body
        assert blocks[0][0] == m.user_rhythm_address(3)

    def test_the_display_number_is_the_one_checked(self) -> None:
        # Slot 128 is display 128 and wire 127; 129 does not exist.
        assert restore.plan("patch", "USER", 128, _body()).base == (
            m.user_patch_address(128)
        )
        with pytest.raises(ValueError, match="1-128"):
            restore.plan("patch", "USER", 129, _body())

    def test_a_patch_body_for_a_rhythm_slot_is_refused(self) -> None:
        with pytest.raises(ValueError, match="holds rhythm"):
            restore.plan("patch", "R-USER", 1, _body())

    def test_a_performance_is_refused_and_names_the_writer_that_owns_it(
        self,
    ) -> None:
        body = fx.record_for("performance", name="Invented Performance")
        with pytest.raises(ValueError, match="perf-restore"):
            restore.plan("performance", "P-USER", 1, body)

    def test_a_preset_bank_is_refused(self) -> None:
        with pytest.raises(ValueError, match="no writable user slots"):
            restore.plan("patch", "PST-A", 1, _body())

    def test_a_wrong_width_or_eight_bit_body_is_refused(self) -> None:
        with pytest.raises(ValueError, match="bytes"):
            restore.plan("patch", "USER", 1, b"\x00")
        body = bytearray(_body())
        body[0] = 0x80
        with pytest.raises(ValueError, match="seven-bit"):
            restore.plan("patch", "USER", 1, bytes(body))


class EchoBridge(b.XvBridge):
    """A device that keeps what it is sent, so verification can pass."""

    def __init__(self, *, corrupt: tuple[tuple[int, ...], ...] = ()) -> None:
        self.device_id = 0x10
        self.sent: list[bytes] = []
        self.corrupt = {tuple(address) for address in corrupt}

    def _send(self, frame: bytes) -> None:
        self.sent.append(bytes(frame))

    def request(self, address, size, *, timeout=None):  # type: ignore[override]
        for frame in reversed(self.sent):
            packet = m.parse_dt1(frame)
            if packet is not None and tuple(packet.address) == tuple(address):
                data = bytearray(packet.data)
                if tuple(address) in self.corrupt:
                    data[0] ^= 0x01
                return bytes(data)
        return b""


class TestTheWriter:
    def test_every_block_is_sent_to_its_own_address(self, monkeypatch) -> None:
        monkeypatch.setattr(b, "SEND_GAP", 0)
        device = EchoBridge()
        body = _body()
        base = m.user_patch_address(4)
        assert device.write_record_blocks("patch", base, body) == []
        plan = restore.plan("patch", "USER", 4, body)
        expected = list(fx.frames_for_record("patch", base))
        assert device.sent == expected
        parsed = [m.parse_dt1(frame) for frame in device.sent]
        assert all(packet is not None for packet in parsed)
        assert [
            (tuple(packet.address), bytes(packet.data))
            for packet in parsed
            if packet is not None
        ] == list(plan.blocks())

    def test_a_corrupted_block_is_named_not_ignored(self, monkeypatch) -> None:
        monkeypatch.setattr(b, "SEND_GAP", 0)
        base = m.user_patch_address(1)
        tone1 = m.address_add(base, layouts.LAYOUTS["patch"].blocks[5].offset)
        device = EchoBridge(corrupt=(tone1,))
        assert device.write_record_blocks("patch", base, _body()) == ["Tone1"]

    def test_a_temporary_area_is_refused_before_anything_is_sent(
        self, monkeypatch
    ) -> None:
        monkeypatch.setattr(b, "SEND_GAP", 0)
        device = EchoBridge()
        with pytest.raises(ValueError, match="not a user-bank record base"):
            device.write_record_blocks("patch", (0x1F, 0, 0, 0), _body())
        assert device.sent == []

    def test_a_performance_is_refused_by_name(self, monkeypatch) -> None:
        monkeypatch.setattr(b, "SEND_GAP", 0)
        device = EchoBridge()
        body = fx.record_for("performance")
        with pytest.raises(ValueError, match="own writer"):
            device.write_record_blocks("performance", (0x20, 0, 0, 0), body)
        assert device.sent == []


def _args(argv: list[str]):
    return cli.build_parser().parse_args(argv)


def write_patch_file(path: Path, *, name: str = "Invented") -> Path:
    path.write_bytes(
        b"".join(fx.frames_for_record("patch", m.user_patch_address(1), name=name))
    )
    return path


class TestTheCommand:
    def test_without_yes_nothing_is_parsed_for_a_device(self, tmp_path: Path) -> None:
        source = write_patch_file(tmp_path / "in.syx")
        code = cli.main(
            [
                "db-restore",
                "--db",
                str(tmp_path / "lib.db"),
                "--file",
                str(source),
                "--bank",
                "USER",
                "--slot",
                "1",
            ]
        )
        assert code == 2

    def test_an_existing_backup_file_is_not_overwritten(self, tmp_path: Path) -> None:
        source = write_patch_file(tmp_path / "in.syx")
        backup = tmp_path / "bk.db"
        backup.write_bytes(b"someone else's backup")
        assert (
            cli.main(
                [
                    "db-restore",
                    "--db",
                    str(tmp_path / "lib.db"),
                    "--file",
                    str(source),
                    "--bank",
                    "USER",
                    "--slot",
                    "1",
                    "--backup",
                    str(backup),
                    "--yes",
                ]
            )
            == 2
        )
        assert backup.read_bytes() == b"someone else's backup"

    def test_a_failed_backup_writes_nothing(self, tmp_path: Path) -> None:
        source = write_patch_file(tmp_path / "in.syx")
        args = _args(
            [
                "db-restore",
                "--db",
                str(tmp_path / "lib.db"),
                "--file",
                str(source),
                "--bank",
                "USER",
                "--slot",
                "1",
                "--backup",
                str(tmp_path / "bk.db"),
                "--yes",
            ]
        )
        dbcli.preflight(args)

        class SilentDevice:
            def __init__(self) -> None:
                self.writes: list[object] = []

            def read_record(self, kind, base, *, timeout, lock):
                raise TimeoutError("no reply: one of five causes")

            def write_record_blocks(self, *args, **kwargs):
                self.writes.append((args, kwargs))
                return []

        device = SilentDevice()
        with pytest.raises(
            dbcli.UsageError, match=r"backup incomplete.*one of five causes"
        ):
            dbcli.run(args, device)
        assert device.writes == []
        assert not (tmp_path / "bk.db").exists()

    def test_handler_requires_yes_without_preflight(self, tmp_path: Path) -> None:
        args = _args(
            [
                "db-restore",
                "--file",
                str(tmp_path / "missing"),
                "--bank",
                "USER",
                "--slot",
                "1",
            ]
        )
        with pytest.raises(dbcli.UsageError, match="requires --yes"):
            dbcli.run(args, object())

    @pytest.mark.parametrize(
        "failure",
        [
            TimeoutError("silent"),
            m.XvChecksumError("bad checksum"),
            OSError("transport"),
            KeyboardInterrupt(),
        ],
    )
    def test_partial_write_reports_backup_and_blocks(
        self, tmp_path: Path, monkeypatch, capsys, failure
    ) -> None:
        source = write_patch_file(tmp_path / "in.syx")
        backup = tmp_path / "backup.db"
        args = _args(
            [
                "db-restore",
                "--file",
                str(source),
                "--bank",
                "USER",
                "--slot",
                "1",
                "--backup",
                str(backup),
                "--yes",
            ]
        )
        monkeypatch.setattr(b, "SEND_GAP", 0)
        monkeypatch.setattr(
            dbcli,
            "_backup_user_banks",
            lambda device, path: (1, SimpleNamespace(records=())),
        )

        class FailingBridge(EchoBridge):
            def request(self, address, size, *, timeout=None):
                if len(self.sent) == 2:
                    raise failure
                return super().request(address, size, timeout=timeout)

        device = FailingBridge()
        assert dbcli.run(args, device) == (
            130 if isinstance(failure, KeyboardInterrupt) else 1
        )
        err = capsys.readouterr().err
        labels = [block.label for block in layouts.LAYOUTS["patch"].blocks]
        assert "may be partially overwritten" in err
        assert labels[0] in err and labels[1] in err
        assert "unconfirmed writes may not have landed" in err
        assert str(backup) in err
        assert len(device.sent) == 2

    def test_record_with_id_is_refused(self, tmp_path: Path) -> None:
        args = _args(
            [
                "db-restore",
                "--db",
                str(tmp_path / "lib.db"),
                "--id",
                "1",
                "--record",
                "1",
                "--bank",
                "USER",
                "--slot",
                "1",
                "--yes",
            ]
        )
        with pytest.raises(dbcli.UsageError, match="no meaning with --id"):
            dbcli.preflight(args)

    def test_a_demo_restore_backs_every_bank_up_first(self, tmp_path: Path) -> None:
        source = write_patch_file(tmp_path / "in.syx", name="Invented Restore")
        library = tmp_path / "lib.db"
        backup = tmp_path / "bk.db"
        assert (
            cli.main(
                [
                    "--demo",
                    "db-restore",
                    "--db",
                    str(library),
                    "--file",
                    str(source),
                    "--bank",
                    "USER",
                    "--slot",
                    "5",
                    "--backup",
                    str(backup),
                    "--gap",
                    "0.1",
                    "--yes",
                ]
            )
            == 0
        )
        assert backup.exists()
        from xv import syxdb as libdb

        store = libdb.store(str(backup))
        try:
            got = store.count()
        finally:
            store.close()
        # Every slot of all three user banks, not only the one about to change.
        assert got == 128 + 4 + 64
        assert not library.exists()

    def test_the_record_can_come_from_a_library_row(self, tmp_path: Path) -> None:
        source = write_patch_file(tmp_path / "in.syx", name="Invented Row")
        library = tmp_path / "lib.db"
        assert cli.main(["db-import", str(source), "--db", str(library)]) == 0
        from xv import syxdb as libdb

        store = libdb.store(str(library))
        try:
            record_id = store.list_records()[0].id
        finally:
            store.close()
        args = _args(
            [
                "db-restore",
                "--db",
                str(library),
                "--id",
                str(record_id),
                "--bank",
                "USER",
                "--slot",
                "7",
                "--backup",
                str(tmp_path / "bk.db"),
                "--yes",
            ]
        )
        dbcli.preflight(args)
        device = demo_mod.DemoBridge()
        assert dbcli.run(args, device) == 0
        assert device.record_writes == [("patch", m.user_patch_address(7))]

    def test_a_file_with_several_records_needs_record(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = tmp_path / "two.syx"
        path.write_bytes(
            b"".join(fx.frames_for_record("patch", m.user_patch_address(1)))
            + b"".join(fx.frames_for_record("patch", m.user_patch_address(2)))
        )
        common = [
            "db-restore",
            "--db",
            str(tmp_path / "lib.db"),
            "--file",
            str(path),
            "--bank",
            "USER",
            "--slot",
            "1",
            "--backup",
            str(tmp_path / "bk.db"),
            "--yes",
        ]
        # A preflight refusal is exit 2, names the range, and writes nothing.
        assert cli.main(common) == 2
        assert "--record 1-2" in capsys.readouterr().err
        assert not (tmp_path / "bk.db").exists()


class _Paced:
    """A device that records the pace it was given and reads nothing."""

    def __init__(self) -> None:
        self.gaps: list[float] = []

    def pace(self, gap: float) -> None:
        self.gaps.append(gap)

    def read_record(self, kind, base, *, timeout, lock):
        raise TimeoutError("no reply: one of five causes")


class TestThePace:
    def test_pace_sets_the_bridge_gap(self) -> None:
        class Wrapper:
            _gap = 0.02

        device = EchoBridge()
        device._out = Wrapper()  # type: ignore[attr-defined]
        device.pace(0.1)
        assert device._out._gap == 0.1
        with pytest.raises(ValueError, match="zero or more"):
            device.pace(-0.1)

    def test_a_bridge_without_a_paced_output_refuses(self) -> None:
        with pytest.raises(ValueError, match="no settable send pace"):
            EchoBridge().pace(0.1)

    def test_capture_applies_the_gap_before_reading(self, tmp_path: Path) -> None:
        args = _args(
            [
                "db-capture",
                "--db",
                str(tmp_path / "lib.db"),
                "--bank",
                "R-USER",
                "--slot",
                "1",
                "--gap",
                "0.1",
            ]
        )
        dbcli.preflight(args)
        device = _Paced()
        # One failing slot and nothing captured: the command reports a
        # failure, and the pace was still set before the sweep began.
        assert dbcli.run(args, device) == 1
        assert device.gaps == [0.1]

    def test_restore_applies_the_gap_before_backing_up(self, tmp_path: Path) -> None:
        source = write_patch_file(tmp_path / "in.syx")
        args = _args(
            [
                "db-restore",
                "--db",
                str(tmp_path / "lib.db"),
                "--file",
                str(source),
                "--bank",
                "USER",
                "--slot",
                "1",
                "--backup",
                str(tmp_path / "bk.db"),
                "--gap",
                "0.1",
                "--yes",
            ]
        )
        dbcli.preflight(args)
        device = _Paced()
        with pytest.raises(dbcli.UsageError, match="backup incomplete"):
            dbcli.run(args, device)
        assert device.gaps == [0.1]
        assert not (tmp_path / "bk.db").exists()

    def test_a_bad_gap_is_refused(self, tmp_path: Path) -> None:
        args = _args(
            [
                "db-capture",
                "--db",
                str(tmp_path / "lib.db"),
                "--bank",
                "R-USER",
                "--slot",
                "1",
                "--gap",
                "9",
            ]
        )
        with pytest.raises(dbcli.UsageError, match="0-5 seconds"):
            dbcli.preflight(args)
