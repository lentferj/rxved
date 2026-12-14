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

"""The shared pre-write backup of the named user banks (all three by default).

Every test here is synthetic and every record name is invented. The fake
devices answer ``read_record`` from a dict keyed by kind and record base,
or time out, and record any write-shaped call so a backup that wrote to
the instrument would fail loudly. No port is opened by anything here.
"""

from __future__ import annotations

import inspect
import threading
from pathlib import Path

import pytest

import rxved_fixtures as fx
from rxved import dbcli
from xv import capture as cap
from xv import messages as m
from xv import syxdb as libdb
from xv import userbackup

_Address = tuple[int, int, int, int]

_BASE_FOR_BANK = {
    "USER": m.user_patch_address,
    "R-USER": m.user_rhythm_address,
    "P-USER": m.user_performance_address,
}


def _selection() -> tuple:
    return cap.selection(cap.CAPTURABLE_BANKS)


def _bodies() -> dict[tuple[str, _Address], bytes]:
    bodies: dict[tuple[str, _Address], bytes] = {}
    for slot in _selection():
        base = tuple(_BASE_FOR_BANK[slot.bank_id](slot.number))
        bodies[(slot.kind, base)] = fx.record_for(
            slot.kind,
            name=f"Invented{slot.number:03d}",
            seed=slot.number,
        )
    return bodies


def _backup_rows(path: Path) -> list:
    store = libdb.store(str(path))
    try:
        return store.list_records()
    finally:
        store.close()


class _DictDevice:
    """Answers reads from a dict and records every call it receives.

    ``cancel_on_read`` is the 0-based read ordinal on which ``cancel``
    is set, mid-read, the way a caller cancelling a sweep would land:
    ``xv.capture`` then discards the in-flight record and reports the
    sweep cancelled.
    """

    def __init__(
        self,
        bodies: dict[tuple[str, _Address], bytes] | None = None,
        *,
        cancel: threading.Event | None = None,
        cancel_on_read: int | None = None,
    ) -> None:
        self._bodies = bodies or {}
        self._cancel = cancel
        self._cancel_on_read = cancel_on_read
        self.calls: list[str] = []
        self.read_bases: list[tuple[str, _Address]] = []
        self.write_calls: list[str] = []
        self.lock_ids: list[int] = []
        self._reads = 0

    def read_record(self, kind, base, *, timeout, lock):
        self.calls.append("read_record")
        self.read_bases.append((kind, tuple(base)))
        self.lock_ids.append(id(lock))
        ordinal = self._reads
        self._reads += 1
        if lock is not None:
            with lock:
                return self._read(kind, tuple(base), ordinal)
        return self._read(kind, tuple(base), ordinal)

    def _read(self, kind: str, base: _Address, ordinal: int) -> bytes:
        if (
            self._cancel is not None
            and self._cancel_on_read is not None
            and ordinal == self._cancel_on_read
        ):
            self._cancel.set()
        return self._bodies[(kind, base)]

    def _forbidden_write(self, name: str):
        self.write_calls.append(name)
        raise AssertionError(f"backup must not call device.{name}")

    def write_record(self, *args, **kwargs):
        return self._forbidden_write("write_record")

    def write_record_blocks(self, *args, **kwargs):
        return self._forbidden_write("write_record_blocks")

    def write_part_param(self, *args, **kwargs):
        return self._forbidden_write("write_part_param")

    def select(self, *args, **kwargs):
        return self._forbidden_write("select")

    def scan_bank(self, *args, **kwargs):
        return self._forbidden_write("scan_bank")


class _SilentDevice(_DictDevice):
    """A device that never answers: every read times out."""

    def read_record(self, kind, base, *, timeout, lock):
        self.calls.append("read_record")
        self.lock_ids.append(id(lock))
        raise TimeoutError("invented no reply")


class _RecordingLock:
    """A lock that counts how many times it was taken."""

    def __init__(self) -> None:
        self._inner = threading.Lock()
        self.enters = 0

    def __enter__(self):
        self.enters += 1
        self._inner.acquire()
        return self

    def __exit__(self, _exc_type, _exc, _traceback):
        self._inner.release()


class TestBackupUserBanks:
    def test_a_complete_sweep_writes_every_user_bank_record(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "backup.db"
        device = _DictDevice(_bodies())
        seen: list[tuple] = []

        def progress(slot, attempted, planned, failures, unattempted) -> None:
            seen.append((slot, attempted, planned, failures, unattempted))

        result = userbackup.backup_user_banks(device, str(path), progress=progress)
        selection = _selection()
        assert result.path == str(path)
        assert result.count == len(selection)
        assert result.outcome.planned == len(selection)
        assert len(result.outcome.records) == len(selection)
        assert not result.outcome.failures
        assert not result.outcome.unattempted
        assert not result.outcome.cancelled
        # Progress was passed straight through, once per slot.
        assert len(seen) == len(selection)
        assert seen[0][1:] == (1, len(selection), 0, 0)
        assert seen[-1][1] == len(selection)
        # The file is a readable library holding exactly the sweep.
        store = libdb.store(str(path))
        try:
            assert store.count() == len(selection)
            rows = store.list_records()
            assert len(rows) == len(selection)
            by_kind = {
                kind: sum(1 for row in rows if row.kind == kind)
                for kind in ("patch", "rhythm", "performance")
            }
        finally:
            store.close()
        assert by_kind == {"patch": 128, "rhythm": 4, "performance": 64}

    def test_a_single_rhythm_bank_reads_only_that_bank(self, tmp_path: Path) -> None:
        path = tmp_path / "backup.db"
        device = _DictDevice(_bodies())
        result = userbackup.backup_user_banks(device, str(path), banks=["R-USER"])
        selection = cap.selection(["R-USER"])
        assert result.count == len(selection)
        assert result.outcome.planned == len(selection)
        assert len(result.outcome.records) == len(selection)
        # The device was asked only for rhythm bases, in slot order.
        assert device.read_bases == [
            ("rhythm", tuple(m.user_rhythm_address(slot.number))) for slot in selection
        ]
        rows = _backup_rows(path)
        assert len(rows) == len(selection)
        assert {row.source_label for row in rows} == {"R-USER"}
        assert {row.kind for row in rows} == {"rhythm"}
        assert sorted(row.source_slot for row in rows) == [1, 2, 3, 4]
        assert device.write_calls == []

    def test_a_single_performance_bank_reads_only_that_bank(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "backup.db"
        device = _DictDevice(_bodies())
        result = userbackup.backup_user_banks(device, str(path), banks=["P-USER"])
        selection = cap.selection(["P-USER"])
        assert result.count == len(selection)
        assert result.outcome.planned == len(selection)
        assert device.read_bases == [
            ("performance", tuple(m.user_performance_address(slot.number)))
            for slot in selection
        ]
        rows = _backup_rows(path)
        assert len(rows) == len(selection)
        assert {row.source_label for row in rows} == {"P-USER"}
        assert {row.kind for row in rows} == {"performance"}
        assert device.write_calls == []

    @pytest.mark.parametrize("bank_id", ["A", "PST-A"])
    def test_a_non_capturable_bank_is_a_value_error_not_a_refusal(
        self, tmp_path: Path, bank_id: str
    ) -> None:
        path = tmp_path / "backup.db"
        device = _DictDevice(_bodies())
        with pytest.raises(ValueError) as excinfo:
            userbackup.backup_user_banks(device, str(path), banks=[bank_id])
        # A caller mistake, propagated from cap.selection as-is, never
        # turned into a BackupRefused.
        assert type(excinfo.value) is ValueError
        assert bank_id in str(excinfo.value)
        assert device.calls == []
        assert device.write_calls == []
        assert not path.exists()

    def test_an_existing_path_is_refused_without_touching_the_device(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "backup.db"
        path.write_bytes(b"someone else's backup")
        device = _DictDevice(_bodies())
        with pytest.raises(userbackup.BackupRefused, match="already exists"):
            userbackup.backup_user_banks(device, str(path))
        assert device.calls == []
        assert device.write_calls == []
        assert path.read_bytes() == b"someone else's backup"

    def test_a_timing_out_device_refuses_and_leaves_no_file(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "backup.db"
        device = _SilentDevice()
        with pytest.raises(userbackup.BackupRefused) as excinfo:
            userbackup.backup_user_banks(device, str(path))
        message = str(excinfo.value)
        assert "backup incomplete" in message
        assert "invented no reply" in message
        assert "nothing was written to the instrument" in message
        assert not path.exists()
        assert device.write_calls == []

    def test_a_cancelled_sweep_is_refused(self, tmp_path: Path) -> None:
        path = tmp_path / "backup.db"
        cancel = threading.Event()
        device = _DictDevice(_bodies(), cancel=cancel, cancel_on_read=1)
        with pytest.raises(userbackup.BackupRefused) as excinfo:
            userbackup.backup_user_banks(device, str(path), cancel=cancel)
        message = str(excinfo.value)
        assert "cancelled" in message
        assert "nothing was written to the instrument" in message
        assert not path.exists()
        assert device.write_calls == []

    def test_the_lock_is_given_to_every_read(self, tmp_path: Path) -> None:
        path = tmp_path / "backup.db"
        device = _DictDevice(_bodies())
        lock = _RecordingLock()
        result = userbackup.backup_user_banks(device, str(path), lock=lock)
        selection = _selection()
        assert result.count == len(selection)
        assert device.lock_ids == [id(lock)] * len(selection)
        assert lock.enters == len(selection)
        assert device.write_calls == []

    def test_without_a_lock_every_read_gets_none(self, tmp_path: Path) -> None:
        path = tmp_path / "backup.db"
        device = _DictDevice(_bodies())
        result = userbackup.backup_user_banks(device, str(path))
        selection = _selection()
        assert result.count == len(selection)
        assert device.lock_ids == [id(None)] * len(selection)

    def test_the_backup_never_calls_a_write_method(self, tmp_path: Path) -> None:
        device = _DictDevice(_bodies())
        result = userbackup.backup_user_banks(device, str(tmp_path / "backup.db"))
        assert result.count == len(_selection())
        assert device.write_calls == []
        assert device.calls == ["read_record"] * len(_selection())


class TestRecordChangedSlots:
    def test_writes_the_exact_json_shape(self, tmp_path: Path) -> None:
        path = tmp_path / "backup.db"
        message = userbackup.record_changed_slots(str(path), "USER", [3, 17])
        assert message == ""
        changed_path = tmp_path / "backup.db.changed.json"
        assert changed_path.read_text(encoding="utf-8") == (
            "{\n"
            '  "bank": "USER",\n'
            '  "slots": [\n'
            "    3,\n"
            "    17\n"
            "  ],\n"
            '  "written": 2\n'
            "}\n"
        )

    def test_an_unwritable_path_returns_a_message_and_does_not_raise(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "nope" / "x.db"
        message = userbackup.record_changed_slots(str(path), "USER", [1, 2])
        assert f"{path}.changed.json" in message
        assert "the undo command is unavailable for this load" in message
        assert not path.exists()

    def test_it_never_creates_a_library_file(self, tmp_path: Path) -> None:
        path = tmp_path / "backup.db"
        message = userbackup.record_changed_slots(str(path), "USER", [5])
        assert message == ""
        assert not path.exists()
        assert sorted(p.name for p in tmp_path.iterdir()) == ["backup.db.changed.json"]


class TestDbcliAdapter:
    def test_the_adapter_still_raises_usage_error_with_status_1(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "backup.db"
        device = _SilentDevice()
        with pytest.raises(dbcli.UsageError) as excinfo:
            dbcli._backup_user_banks(device, str(path))
        assert excinfo.value.status == 1
        message = str(excinfo.value)
        assert "backup incomplete" in message
        assert "invented no reply" in message
        assert "nothing was written to the instrument" in message
        assert not path.exists()
        assert device.write_calls == []

    def test_the_adapter_forwards_the_named_banks(self, tmp_path: Path) -> None:
        path = tmp_path / "backup.db"
        device = _DictDevice(_bodies())
        count, outcome = dbcli._backup_user_banks(device, str(path), banks=["R-USER"])
        assert count == len(cap.selection(["R-USER"]))
        assert outcome.planned == len(cap.selection(["R-USER"]))
        rows = _backup_rows(path)
        assert {row.source_label for row in rows} == {"R-USER"}

    def test_the_changed_slot_wrapper_prints_the_returned_message(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        parameters = list(inspect.signature(dbcli._record_changed_slots).parameters)
        assert parameters == ["path", "bank_id", "slots"]
        path = tmp_path / "nope" / "x.db"
        dbcli._record_changed_slots(str(path), "USER", [1, 2])
        captured = capsys.readouterr()
        assert f"{path}.changed.json" in captured.err
        assert "the undo command is unavailable for this load" in captured.err
        assert captured.out == ""
