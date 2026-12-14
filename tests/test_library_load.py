# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
#
# rxved is free software: you can redistribute it and/or modify it under the
# terms of the GNU General Public License as published by the Free Software
# Foundation, either version 2 of the License, or (at your own option) any
# later version.
#
# rxved is distributed in the hope that it will be useful, but WITHOUT ANY
# WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU General Public License for more
# details.
#
# You should have received a copy of the GNU General Public License along
# with this program.  If not, see <https://www.gnu.org/licenses/>.
#
# You should have received a copy of the GNU General Public License along
# with this program.  If not, see <https://www.gnu.org/licenses/>.

"""The library load flow: gate, mapping, fence, backup, write, report.

Every test is synthetic: the demo bridge answers the backup reads and
keeps the writes in memory, so no port is opened, and the only names in
play are invented ones -- never a manufacturer's.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from textual.pilot import Pilot
from textual.widgets import DataTable, Label, Static
from vinsynlib.ui.modals import ChoiceScreen

import rxved_fixtures as fx
from rxved.app import RxvedApp
from rxved.demo import DemoBridge
from rxved.favorites import Favorites
from rxved.library_capture import CaptureProgressScreen
from rxved.loadui import LoadFenceScreen, LoadMapScreen
from rxved.screens import ReportScreen
from rxved.syxdbui import XvLibraryScreen
from xv import messages
from xv import syxdb as libdb
from xv.config import settings as xv_settings

_NAMES = ("Quartz Pot", "Moss Lantern", "Tin Orchard")


def _build(
    tmp_path: Path,
    bridge: DemoBridge | None = None,
    *,
    demo: bool = True,
    backup_dir: str | None = None,
) -> tuple[RxvedApp, Favorites, libdb.SyxLibrary]:
    config_path = tmp_path / "config.toml"
    xv_settings.save_ui_state("import_dir", str(tmp_path), str(config_path))
    favorites = Favorites(str(tmp_path / "f.db"))
    store = libdb.store(":memory:")
    app = RxvedApp(
        bridge if bridge is not None else DemoBridge(),
        favorites=favorites,
        library_store=store,
        backup_dir=backup_dir if backup_dir is not None else str(tmp_path / "backups"),
        live_names_path=str(tmp_path / "live-names.json"),
        read_banks_at_startup=False,
        demo=demo,
        config_path=str(config_path),
    )
    return app, favorites, store


def _insert(store: libdb.SyxLibrary, kind: str, name: str, seed: int) -> None:
    store.insert_record(fx.record_for(kind, name=name, seed=seed), kind=kind)


class _FailingReadBridge(DemoBridge):
    """A demo unit that never answers a record read.

    ``xv.capture`` turns an ``OSError`` into a per-slot failure rather
    than raising, so this fails every slot of the destination-bank read
    and the load must refuse the incomplete snapshot whole.
    """

    def read_record(self, kind, base, *, timeout=None, lock=None) -> bytes:
        raise OSError("no reply (test double)")


class _SlowReadBridge(DemoBridge):
    """A demo unit slow enough to cancel a destination read mid-sweep."""

    def read_record(self, kind, base, *, timeout=None, lock=None) -> bytes:
        time.sleep(0.05)
        return super().read_record(kind, base, timeout=timeout, lock=lock)


class _FailSecondWriteBridge(DemoBridge):
    """A demo unit whose second record write fails with a plain error.

    A plain ``RuntimeError`` is one of the errors ``xv.userwrite.write``
    deliberately lets propagate, so the load worker catches it with no
    outcome to report from -- the partial-write path under test.
    """

    def __init__(self) -> None:
        super().__init__()
        self.write_calls = 0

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
    ):
        self.write_calls += 1
        if self.write_calls == 2:
            raise RuntimeError("write failed (test double)")
        return super().write_record_blocks(
            kind,
            base,
            body,
            on_progress=on_progress,
            verify=verify,
            timeout=timeout,
            lock=lock,
        )


class _LockRecordingBridge(DemoBridge):
    """A demo unit that records the lock handed to every record read."""

    def __init__(self) -> None:
        super().__init__()
        self.read_locks: list[tuple] = []

    def read_record(self, kind, base, *, timeout=None, lock=None) -> bytes:
        self.read_locks.append((kind, tuple(base), lock))
        return super().read_record(kind, base, timeout=timeout, lock=lock)


class _AlterSlotOnSecondReadBridge(DemoBridge):
    """One USER slot changes between the destination read and the backup.

    The first read of the slot is the pre-mapping destination read; the
    second is the backup's read of the same slot, and it returns a
    different invented record -- the unit changed under the fence.
    """

    def __init__(self, altered_name: str, seed: int, slot: int = 2) -> None:
        super().__init__()
        self._altered_body = fx.record_for("patch", name=altered_name, seed=seed)
        self._target_base = messages.user_patch_address(slot)
        self._target_reads = 0

    def read_record(self, kind, base, *, timeout=None, lock=None) -> bytes:
        if kind == "patch" and tuple(base) == self._target_base:
            self._target_reads += 1
            if self._target_reads == 2:
                return bytes(self._altered_body)
        return super().read_record(kind, base, timeout=timeout, lock=lock)


class _FailBackupReadBridge(DemoBridge):
    """Patch reads succeed; the backup's performance reads never answer.

    The destination read is patches only, so the mapping and fence
    open; the backup sweeps all three user banks, its performance
    reads fail, and the backup is refused whole.
    """

    def read_record(self, kind, base, *, timeout=None, lock=None) -> bytes:
        if kind == "performance":
            raise OSError("performance read failed (test double)")
        return super().read_record(kind, base, timeout=timeout, lock=lock)


class _PacedBridge(DemoBridge):
    """Records every ``pace`` call and the gap seen inside each record op.

    ``_out._gap`` starts at the bridge's real default, 0.02, and
    ``pace`` sets it the way the real bridge's output wrapper does, so
    a worker that paces a sweep at 0.1 s and restores afterwards reads
    0.1 inside the sweep and 0.02 again once it has finished.
    """

    def __init__(self) -> None:
        super().__init__()
        self._out = SimpleNamespace(_gap=0.02)
        self.pace_calls: list[float] = []
        self.read_gaps: list[float] = []
        self.write_gaps: list[float] = []

    def pace(self, gap: float) -> None:
        super().pace(gap)
        self.pace_calls.append(gap)
        self._out._gap = gap

    def read_record(self, kind, base, *, timeout=None, lock=None) -> bytes:
        self.read_gaps.append(self._out._gap)
        return super().read_record(kind, base, timeout=timeout, lock=lock)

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
    ):
        self.write_gaps.append(self._out._gap)
        return super().write_record_blocks(
            kind,
            base,
            body,
            on_progress=on_progress,
            verify=verify,
            timeout=timeout,
            lock=lock,
        )

    def clear_recorded(self) -> None:
        self.pace_calls.clear()
        self.read_gaps.clear()
        self.write_gaps.clear()


class _PacedFailingReadBridge(_PacedBridge):
    """Every record read fails with ``OSError``, as ``_FailingReadBridge``.

    The gap is recorded first, so a test can see the sweep ran paced
    even though it went nowhere.
    """

    def read_record(self, kind, base, *, timeout=None, lock=None) -> bytes:
        self.read_gaps.append(self._out._gap)
        raise OSError("no reply (test double)")


class _NoPaceBridge(DemoBridge):
    """A demo unit with no ``pace`` to call: ``getattr(bridge, "pace", None)``
    is ``None``, which is the path the pacing helper must survive."""

    pace = None  # type: ignore[assignment]


def _seed_user_slot(bridge: DemoBridge, number: int, name: str, seed: int) -> bytes:
    """Put an invented record in a USER slot of the demo unit.

    ``DemoBridge.write_record_blocks`` at ``messages.user_patch_address``
    is the supported write path, and it logs the write -- the log is
    cleared so seeding does not count as the load under test writing.
    """
    body = fx.record_for("patch", name=name, seed=seed)
    bridge.write_record_blocks("patch", messages.user_patch_address(number), body)
    bridge.record_writes.clear()
    return body


async def _until(pilot: Pilot[None], predicate: Any, tries: int = 600) -> None:
    for _ in range(tries):
        if predicate():
            return
        await asyncio.sleep(0.01)
        await pilot.pause()
    raise AssertionError("condition never became true")


async def _open_library(
    app: RxvedApp, pilot: Pilot[None], *, bank: str = "USER"
) -> XvLibraryScreen:
    index = app._bank_ids.index(bank)
    app._current_bank = bank
    app._fill_slots(bank)
    app.query_one("#bank-table", DataTable).move_cursor(row=index)
    await pilot.pause()
    await pilot.press("L")
    await _until(pilot, lambda: isinstance(app.screen, XvLibraryScreen))
    screen = app.screen
    assert isinstance(screen, XvLibraryScreen)
    return screen


def _status(screen: XvLibraryScreen) -> str:
    return str(screen.query_one("#library-status", Static).render())


async def _to_mapping(app: RxvedApp, pilot: Pilot[None]) -> LoadMapScreen:
    await pilot.press("w")
    await pilot.pause()
    await pilot.press("i")
    await _until(pilot, lambda: isinstance(app.screen, LoadMapScreen))
    screen = app.screen
    assert isinstance(screen, LoadMapScreen)
    return screen


def _backup_path_from_report(body: str) -> Path:
    backup_lines = [line for line in body.splitlines() if line.startswith("backup:")]
    assert len(backup_lines) == 1
    return Path(backup_lines[0].removeprefix("backup:").strip())


async def _to_fence(app: RxvedApp, pilot: Pilot[None]) -> LoadFenceScreen:
    """Assign the first two rows (slots 1 and 2) and open the fence."""
    await _to_mapping(app, pilot)
    await pilot.press("space")
    await pilot.press("down")
    await pilot.press("space")
    await pilot.pause()
    await pilot.press("ctrl+s")
    await _until(pilot, lambda: isinstance(app.screen, LoadFenceScreen))
    fence = app.screen
    assert isinstance(fence, LoadFenceScreen)
    return fence


async def _fire_fence(pilot: Pilot[None]) -> None:
    await pilot.press("a")
    await pilot.pause()
    await pilot.press("w")


class TestGateLocked:
    async def test_i_refuses_naming_the_gate_and_writes_nothing(
        self, tmp_path: Path
    ) -> None:
        bridge = DemoBridge()
        app, favorites, store = _build(tmp_path, bridge)
        _insert(store, "patch", _NAMES[0], seed=1)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await pilot.press("i")
                await pilot.pause()
                await pilot.pause()
                text = _status(screen)
                assert "write gate" in text
                assert "locked" in text
                assert app.screen is screen
                assert bridge.record_writes == []
                assert not app._busy
        finally:
            favorites.close()
            store.close()


class TestTheLoad:
    async def test_armed_mapping_fence_and_write_end_on_a_report(
        self, tmp_path: Path
    ) -> None:
        bridge = DemoBridge()
        app, favorites, store = _build(tmp_path, bridge)
        _insert(store, "patch", _NAMES[0], seed=1)
        _insert(store, "patch", _NAMES[1], seed=2)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                mapping = await _to_mapping(app, pilot)
                assert mapping.plan().bank_id == "USER"
                await pilot.press("space")
                await pilot.press("down")
                await pilot.press("space")
                await pilot.pause()
                await pilot.press("ctrl+s")
                await _until(pilot, lambda: isinstance(app.screen, LoadFenceScreen))
                await pilot.press("a")
                await pilot.pause()
                await pilot.press("w")
                await _until(pilot, lambda: isinstance(app.screen, ReportScreen))
                report = app.screen
                assert isinstance(report, ReportScreen)
                assert report.title_text == "Load report"
                assert "2 slot(s) written" in report.body
                assert "db-undo-load" in report.body
                assert "--yes" in report.body
                backup_lines = [
                    line
                    for line in report.body.splitlines()
                    if line.startswith("backup:")
                ]
                assert len(backup_lines) == 1
                backup_path = Path(backup_lines[0].removeprefix("backup:").strip())
                assert backup_path.is_file()
                assert backup_path.name.startswith("rxved-user-banks-")
                assert str(backup_path) in report.body
                changed = json.loads(
                    Path(f"{backup_path}.changed.json").read_text(encoding="utf-8")
                )
                assert changed == {"bank": "USER", "slots": [1, 2], "written": 2}
                assert len(bridge.record_writes) == 2
                kinds = {kind for kind, _base in bridge.record_writes}
                assert kinds == {"patch"}
                assert not app._busy
                await pilot.press("escape")
                await _until(pilot, lambda: app.screen is screen)
        finally:
            favorites.close()
            store.close()

    async def test_backup_reads_take_the_bridge_lock(self, tmp_path: Path) -> None:
        bridge = _LockRecordingBridge()
        app, favorites, store = _build(tmp_path, bridge)
        _insert(store, "patch", _NAMES[0], seed=1)
        _insert(store, "patch", _NAMES[1], seed=2)
        try:
            async with app.run_test() as pilot:
                await _open_library(app, pilot)
                await _to_fence(app, pilot)
                await _fire_fence(pilot)
                await _until(pilot, lambda: isinstance(app.screen, ReportScreen))
                # Rhythm and performance reads happen only in the backup
                # sweep (the destination read is USER patches only), so
                # their locks are the backup's locks: every one must be
                # the app's own bridge lock, not None.
                backup_locks = [
                    lock
                    for kind, _base, lock in bridge.read_locks
                    if kind in ("rhythm", "performance")
                ]
                assert len(backup_locks) == 68
                assert all(lock is app._bridge_lock for lock in backup_locks)
                assert all(
                    lock is app._bridge_lock for _kind, _base, lock in bridge.read_locks
                )
                assert not app._busy
        finally:
            favorites.close()
            store.close()

    async def test_cancelling_the_mapping_writes_nothing(self, tmp_path: Path) -> None:
        bridge = DemoBridge()
        app, favorites, store = _build(tmp_path, bridge)
        _insert(store, "patch", _NAMES[0], seed=1)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await _to_mapping(app, pilot)
                await pilot.press("escape")
                await _until(pilot, lambda: app.screen is screen)
                await pilot.pause()
                assert "cancelled" in _status(screen).lower()
                assert bridge.record_writes == []
                assert not app._busy
        finally:
            favorites.close()
            store.close()

    async def test_cancelling_the_fence_writes_nothing(self, tmp_path: Path) -> None:
        bridge = DemoBridge()
        app, favorites, store = _build(tmp_path, bridge)
        _insert(store, "patch", _NAMES[0], seed=1)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await _to_mapping(app, pilot)
                await pilot.press("A")
                await pilot.pause()
                await pilot.press("ctrl+s")
                await _until(pilot, lambda: isinstance(app.screen, LoadFenceScreen))
                await pilot.press("escape")
                await _until(pilot, lambda: app.screen is screen)
                await pilot.pause()
                assert "cancelled" in _status(screen).lower()
                assert "nothing" in _status(screen).lower()
                assert bridge.record_writes == []
                assert not app._busy
                backup_dir = tmp_path / "backups"
                assert (
                    not list(backup_dir.glob("*.db")) if backup_dir.exists() else True
                )
        finally:
            favorites.close()
            store.close()

    async def test_a_mixed_selection_is_refused_before_any_screen(
        self, tmp_path: Path
    ) -> None:
        bridge = DemoBridge()
        app, favorites, store = _build(tmp_path, bridge)
        _insert(store, "patch", _NAMES[0], seed=1)
        _insert(store, "rhythm", _NAMES[2], seed=3)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await pilot.press("w")
                await pilot.pause()
                await pilot.press("i")
                await pilot.pause()
                await pilot.pause()
                assert "mixed" in _status(screen).lower()
                assert app.screen is screen
                assert bridge.record_writes == []
                assert not app._busy
        finally:
            favorites.close()
            store.close()


class TestDestinationRead:
    """The destination bank is read before the mapping screen opens.

    Slot 1 of the demo unit is seeded with the exact body the library
    holds as ``Quartz Pot`` (seed 1), so it must show ``identical``;
    slot 2 is seeded with a different invented record, ``Tin Orchard``,
    so its current name is what the fence must name.
    """

    def _seeded(self, store: libdb.SyxLibrary, bridge: DemoBridge) -> None:
        _seed_user_slot(bridge, 1, _NAMES[0], seed=1)
        _seed_user_slot(bridge, 2, _NAMES[2], seed=98)
        _insert(store, "patch", _NAMES[0], seed=1)
        _insert(store, "patch", _NAMES[1], seed=2)

    async def test_mapping_shows_current_names_and_identical_state(
        self, tmp_path: Path
    ) -> None:
        bridge = DemoBridge()
        app, favorites, store = _build(tmp_path, bridge)
        self._seeded(store, bridge)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                mapping = await _to_mapping(app, pilot)
                source = mapping.query_one("#source-table", DataTable)
                slots = mapping.query_one("#slot-table", DataTable)
                assert [str(cell) for cell in source.get_row_at(0)] == [
                    "1",
                    _NAMES[0],
                    "—",
                    "unassigned",
                ]
                assert [str(cell) for cell in source.get_row_at(1)] == [
                    "2",
                    _NAMES[1],
                    "—",
                    "unassigned",
                ]
                assert [str(cell) for cell in slots.get_row_at(0)] == [
                    "1",
                    _NAMES[0],
                ]
                assert [str(cell) for cell in slots.get_row_at(1)] == [
                    "2",
                    _NAMES[2],
                ]
                await pilot.press("space")
                await pilot.press("down")
                await pilot.press("space")
                await pilot.pause()
                assert [str(cell) for cell in source.get_row_at(0)] == [
                    "1",
                    _NAMES[0],
                    "1",
                    "identical",
                ]
                assert [str(cell) for cell in source.get_row_at(1)] == [
                    "2",
                    _NAMES[1],
                    "2",
                    "overwrite",
                ]
                assert [str(cell) for cell in slots.get_row_at(0)] == [
                    "1",
                    _NAMES[0],
                ]
                assert [str(cell) for cell in slots.get_row_at(1)] == [
                    "2",
                    _NAMES[2],
                ]
                await pilot.press("escape")
                await _until(pilot, lambda: app.screen is screen)
                assert bridge.record_writes == []
                assert not app._busy
        finally:
            favorites.close()
            store.close()

    async def test_fence_names_what_it_replaces_and_skips_identical(
        self, tmp_path: Path
    ) -> None:
        bridge = DemoBridge()
        app, favorites, store = _build(tmp_path, bridge)
        self._seeded(store, bridge)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await _to_mapping(app, pilot)
                await pilot.press("space")
                await pilot.press("down")
                await pilot.press("space")
                await pilot.pause()
                await pilot.press("ctrl+s")
                await _until(pilot, lambda: isinstance(app.screen, LoadFenceScreen))
                fence = app.screen
                assert isinstance(fence, LoadFenceScreen)
                body = str(fence.query_one("#fence-body", Static).render())
                assert "1 slot(s) will be overwritten" in body
                assert f'slot 002: "{_NAMES[2]}"' in body
                assert "unknown" not in body
                assert "slot 001" not in body
                await pilot.press("escape")
                await _until(pilot, lambda: app.screen is screen)
                await pilot.pause()
                assert bridge.record_writes == []
                assert not app._busy
        finally:
            favorites.close()
            store.close()

    async def test_a_slot_changed_since_the_fence_read_is_not_written(
        self, tmp_path: Path
    ) -> None:
        bridge = _AlterSlotOnSecondReadBridge("Copper Field", seed=77)
        app, favorites, store = _build(tmp_path, bridge)
        self._seeded(store, bridge)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await _to_fence(app, pilot)
                await _fire_fence(pilot)
                await _until(
                    pilot,
                    lambda: app.screen is screen
                    and not app._busy
                    and "changed on the unit since it was read" in _status(screen),
                )
                await pilot.pause()
                status = _status(screen)
                assert "slot 002" in status
                assert "changed on the unit since it was read" in status
                assert _NAMES[2] in status
                assert "Copper Field" in status
                assert "backup taken at" in status
                assert bridge.record_writes == []
                assert not app._busy
        finally:
            favorites.close()
            store.close()

    async def test_an_identical_slot_changed_since_the_read_is_not_written(
        self, tmp_path: Path
    ) -> None:
        # Slot 1 is identical at the fence, so the fence showed no write
        # to it; by the backup it holds a different record, which the
        # re-plan would now write -- the change, not a silent write.
        bridge = _AlterSlotOnSecondReadBridge("Copper Field", seed=77, slot=1)
        app, favorites, store = _build(tmp_path, bridge)
        self._seeded(store, bridge)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await _to_fence(app, pilot)
                await _fire_fence(pilot)
                await _until(
                    pilot,
                    lambda: app.screen is screen
                    and not app._busy
                    and "changed on the unit since it was read" in _status(screen),
                )
                await pilot.pause()
                status = _status(screen)
                assert "slot 001" in status
                assert _NAMES[0] in status
                assert "Copper Field" in status
                assert "backup taken at" in status
                assert bridge.record_writes == []
                assert not app._busy
        finally:
            favorites.close()
            store.close()

    async def test_a_failed_destination_read_opens_no_mapping(
        self, tmp_path: Path
    ) -> None:
        bridge = _FailingReadBridge()
        app, favorites, store = _build(tmp_path, bridge)
        _insert(store, "patch", _NAMES[0], seed=1)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await pilot.press("w")
                await pilot.pause()
                await pilot.press("i")
                await _until(pilot, lambda: "could not be read" in _status(screen))
                await pilot.pause()
                assert app.screen is screen
                assert "128 slot(s) could not be read" in _status(screen)
                assert bridge.record_writes == []
                assert not app._busy
        finally:
            favorites.close()
            store.close()

    async def test_cancelling_the_destination_read_writes_nothing(
        self, tmp_path: Path
    ) -> None:
        bridge = _SlowReadBridge()
        app, favorites, store = _build(tmp_path, bridge)
        _insert(store, "patch", _NAMES[0], seed=1)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await pilot.press("w")
                await pilot.pause()
                await pilot.press("i")
                await _until(
                    pilot, lambda: isinstance(app.screen, CaptureProgressScreen)
                )
                await pilot.press("escape")
                await _until(
                    pilot,
                    lambda: app.screen is screen
                    and not app._busy
                    and "cancelled" in _status(screen).lower(),
                )
                await pilot.pause()
                assert bridge.record_writes == []
                assert "could not be read" in _status(screen)
        finally:
            favorites.close()
            store.close()


class TestLoadFile:
    async def test_o_with_one_patch_reaches_the_mapping(self, tmp_path: Path) -> None:
        bridge = DemoBridge()
        _seed_user_slot(bridge, 1, _NAMES[0], seed=99)
        app, favorites, store = _build(tmp_path, bridge)
        frames = fx.frames_for_record("patch", (0x30, 0, 0, 0), name=_NAMES[2], seed=3)
        (tmp_path / "one.syx").write_bytes(b"".join(frames))
        try:
            async with app.run_test() as pilot:
                await _open_library(app, pilot)
                await pilot.press("w")
                await pilot.pause()
                await pilot.press("o")
                await _until(pilot, lambda: not isinstance(app.screen, XvLibraryScreen))
                # Row 0 is the parent; the one .syx is the first file row.
                await pilot.press("down", "enter")
                await _until(pilot, lambda: isinstance(app.screen, LoadMapScreen))
                mapping = app.screen
                assert isinstance(mapping, LoadMapScreen)
                source = mapping.query_one("#source-table", DataTable)
                slots = mapping.query_one("#slot-table", DataTable)
                assert [str(cell) for cell in source.get_row_at(0)] == [
                    "1",
                    _NAMES[2],
                    "—",
                    "unassigned",
                ]
                assert [str(cell) for cell in slots.get_row_at(0)] == [
                    "1",
                    _NAMES[0],
                ]
                await pilot.press("A")
                await pilot.pause()
                plan = mapping.plan()
                assert plan.bank_id == "USER"
                assert [step.item.name for step in plan.steps] == [_NAMES[2]]
                assert bridge.record_writes == []
        finally:
            favorites.close()
            store.close()


class TestChangedRecordPartialAndPaths:
    """The load's aftermath: the changed-slot record, an honest partial
    report, a backup path that cannot leak busy state, and a demo backup
    that cannot be mistaken for a real one."""

    def test_report_omits_undo_when_the_changed_record_failed(
        self, tmp_path: Path
    ) -> None:
        plan = SimpleNamespace(bank_id="USER", identical=(), refused=())
        outcome = SimpleNamespace(
            written=(),
            failures=(),
            unattempted=(),
            cancelled=False,
            interrupted=False,
            stopped_by_timeout=False,
        )
        backup_path = str(tmp_path / "backups" / "example.db")
        body = RxvedApp._load_report_body(
            plan,
            outcome,
            backup_path,
            record_message=(
                f"could not write changed-slot record {backup_path}.changed.json: "
                "denied; the undo command is unavailable for this load"
            ),
        )
        assert "could not write changed-slot record" in body
        assert "undo command is unavailable" in body
        assert "db-undo-load" not in body

    def test_a_stale_token_still_writes_the_changed_record(
        self, tmp_path: Path
    ) -> None:
        bridge = DemoBridge()
        app, favorites, store = _build(tmp_path, bridge)
        try:
            step1 = SimpleNamespace(slot=1)
            step2 = SimpleNamespace(slot=2)
            plan = SimpleNamespace(
                bank_id="USER",
                writing=(step1, step2),
                identical=(),
                refused=(),
            )
            outcome = SimpleNamespace(
                written=(SimpleNamespace(step=step1), SimpleNamespace(step=step2)),
                failures=(),
                unattempted=(),
                cancelled=False,
                interrupted=False,
                stopped_by_timeout=False,
            )
            backup_dir = tmp_path / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup_path = str(backup_dir / "example.db")
            app._busy = True
            app._finish_library_load(
                SimpleNamespace(),
                CaptureProgressScreen("load USER", 2),
                object(),
                outcome,
                plan,
                backup_path,
                "",
            )
            assert Path(f"{backup_path}.changed.json").is_file()
            changed = json.loads(
                Path(f"{backup_path}.changed.json").read_text(encoding="utf-8")
            )
            assert changed == {"bank": "USER", "slots": [1, 2], "written": 2}
            assert not app._busy
        finally:
            favorites.close()
            store.close()

    async def test_a_device_error_mid_sweep_reports_a_partial_write(
        self, tmp_path: Path
    ) -> None:
        bridge = _FailSecondWriteBridge()
        app, favorites, store = _build(tmp_path, bridge)
        _insert(store, "patch", _NAMES[0], seed=1)
        _insert(store, "patch", _NAMES[1], seed=2)
        try:
            async with app.run_test() as pilot:
                await _open_library(app, pilot)
                await _to_fence(app, pilot)
                await _fire_fence(pilot)
                await _until(pilot, lambda: isinstance(app.screen, ReportScreen))
                report = app.screen
                assert isinstance(report, ReportScreen)
                assert report.title_text == "Load failed"
                assert "2 slot(s) written" not in report.body
                assert "1 slot(s) written before the failure" in report.body
                assert "001" in report.body
                assert "slot 002 may be partially written" in report.body
                backup_path = _backup_path_from_report(report.body)
                assert backup_path.is_file()
                assert str(backup_path) in report.body
                changed = json.loads(
                    Path(f"{backup_path}.changed.json").read_text(encoding="utf-8")
                )
                assert changed == {"bank": "USER", "slots": [1, 2], "written": 2}
                assert "db-undo-load" in report.body
                assert bridge.write_calls == 2
                assert len(bridge.record_writes) == 1
                assert not app._busy
        finally:
            favorites.close()
            store.close()

    async def test_a_demo_backup_lives_in_a_temporary_directory(
        self, tmp_path: Path
    ) -> None:
        bridge = DemoBridge()
        app, favorites, store = _build(tmp_path, bridge)
        # No backup directory named, as in a plain ``--demo`` run: the
        # unnamed demo backup goes to a temporary directory, while an
        # explicitly named directory would be honoured even in demo.
        app._backup_dir = None
        _insert(store, "patch", _NAMES[0], seed=1)
        _insert(store, "patch", _NAMES[1], seed=2)
        try:
            async with app.run_test() as pilot:
                await _open_library(app, pilot)
                await _to_fence(app, pilot)
                await _fire_fence(pilot)
                await _until(pilot, lambda: isinstance(app.screen, ReportScreen))
                report = app.screen
                assert isinstance(report, ReportScreen)
                backup_path = _backup_path_from_report(report.body)
                assert backup_path.is_file()
                assert "rxved-demo-load-" in str(backup_path)
                assert str(backup_path).startswith(tempfile.gettempdir())
                assert not str(backup_path).startswith(str(tmp_path))
                assert "demo backup" in report.body.lower()
                assert Path(f"{backup_path}.changed.json").is_file()
                assert not app._busy
        finally:
            favorites.close()
            store.close()

    async def test_cancelling_the_fence_in_demo_leaves_no_temporary_folder(
        self, tmp_path: Path
    ) -> None:
        bridge = DemoBridge()
        app, favorites, store = _build(tmp_path, bridge)
        app._backup_dir = None
        _insert(store, "patch", _NAMES[0], seed=1)
        _insert(store, "patch", _NAMES[1], seed=2)
        before = {
            path.name for path in Path(tempfile.gettempdir()).glob("rxved-demo-load-*")
        }
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await _to_fence(app, pilot)
                await pilot.press("escape")
                await _until(pilot, lambda: app.screen is screen and not app._busy)
                await pilot.pause()
                after = {
                    path.name
                    for path in Path(tempfile.gettempdir()).glob("rxved-demo-load-*")
                }
                assert after == before
                assert bridge.record_writes == []
                assert not app._busy
        finally:
            favorites.close()
            store.close()

    async def test_a_refused_backup_removes_the_empty_demo_folder(
        self, tmp_path: Path
    ) -> None:
        bridge = _FailBackupReadBridge()
        app, favorites, store = _build(tmp_path, bridge)
        app._backup_dir = None
        _insert(store, "patch", _NAMES[0], seed=1)
        _insert(store, "patch", _NAMES[1], seed=2)
        before = {
            path.name for path in Path(tempfile.gettempdir()).glob("rxved-demo-load-*")
        }
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await _to_fence(app, pilot)
                await _fire_fence(pilot)
                await _until(
                    pilot,
                    lambda: app.screen is screen
                    and not app._busy
                    and "backup incomplete" in _status(screen),
                )
                await pilot.pause()
                after = {
                    path.name
                    for path in Path(tempfile.gettempdir()).glob("rxved-demo-load-*")
                }
                assert after == before
                assert "nothing was written" in _status(screen)
                assert bridge.record_writes == []
                assert not app._busy
        finally:
            favorites.close()
            store.close()

    async def test_the_load_progress_screen_shows_the_load_wording(
        self, tmp_path: Path
    ) -> None:
        bridge = DemoBridge()
        app, favorites, store = _build(tmp_path, bridge)
        _insert(store, "patch", _NAMES[0], seed=1)
        _insert(store, "patch", _NAMES[1], seed=2)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await _to_fence(app, pilot)
                await pilot.pause()
                candidates = [
                    item
                    for item in app.screen_stack
                    if isinstance(item, CaptureProgressScreen)
                ]
                assert len(candidates) == 1
                progress = candidates[0]
                title = str(progress.query_one("#capture-title", Label).render())
                hint = str(progress.query_one("#capture-hint", Static).render())
                assert title == "Loading USER"
                assert hint == "backup, then writes · esc/q cancel after this request"
                await pilot.press("escape")
                await _until(pilot, lambda: app.screen is screen and not app._busy)
        finally:
            favorites.close()
            store.close()

    async def test_an_unwritable_backup_dir_refuses_and_clears_busy(
        self, tmp_path: Path
    ) -> None:
        # A regular file where the backup directory belongs: preparing
        # the path succeeds (nothing is created yet), firing fails when
        # the directory is created, and nothing may be left busy.
        blocker = tmp_path / "backups"
        blocker.write_text("not a directory", encoding="utf-8")
        bridge = DemoBridge()
        app, favorites, store = _build(tmp_path, bridge, backup_dir=str(blocker))
        _insert(store, "patch", _NAMES[0], seed=1)
        _insert(store, "patch", _NAMES[1], seed=2)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await _to_fence(app, pilot)
                assert blocker.is_file()
                await _fire_fence(pilot)
                await _until(
                    pilot,
                    lambda: app.screen is screen
                    and not app._busy
                    and "could not prepare backup directory" in _status(screen),
                )
                await pilot.pause()
                assert "nothing written" in _status(screen)
                assert bridge.record_writes == []
                assert blocker.is_file()
                assert not app._busy
        finally:
            favorites.close()
            store.close()

    async def test_opening_the_fence_does_not_create_the_backup_folder(
        self, tmp_path: Path
    ) -> None:
        backup_dir = tmp_path / "new-backups"
        bridge = DemoBridge()
        app, favorites, store = _build(tmp_path, bridge, backup_dir=str(backup_dir))
        _insert(store, "patch", _NAMES[0], seed=1)
        _insert(store, "patch", _NAMES[1], seed=2)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await _to_fence(app, pilot)
                assert not backup_dir.exists()
                await pilot.press("escape")
                await _until(pilot, lambda: app.screen is screen and not app._busy)
                await pilot.pause()
                assert not backup_dir.exists()
                assert bridge.record_writes == []
                assert not app._busy
        finally:
            favorites.close()
            store.close()


class TestCursorIsSilent:
    async def test_moving_the_cursor_sends_nothing(self, tmp_path: Path) -> None:
        bridge = DemoBridge()
        app, favorites, store = _build(tmp_path, bridge)
        _insert(store, "patch", _NAMES[0], seed=1)
        _insert(store, "patch", _NAMES[1], seed=2)
        try:
            async with app.run_test() as pilot:
                await _open_library(app, pilot)
                for _ in range(3):
                    await pilot.press("down")
                    await pilot.pause()
                    await pilot.press("up")
                    await pilot.pause()
                assert bridge.record_writes == []
                assert bridge.selected_log == []
        finally:
            favorites.close()
            store.close()


class TestSweepPacing:
    """Library sweeps run at 0.1 s and put the previous gap back.

    At the bridge's default 20 ms gap the XV-2020 stalls partway
    through a sweep and goes silent until power-cycled
    (docs/RESOLUTION_NOTES.md §15, §19); 0.1 s completes full sweeps.
    ``_PacedBridge`` starts at 0.02 and records the gap inside every
    record read/write, so "paced during, restored after" is asserted
    on what the sweep actually saw, not on what was sent.
    """

    async def test_destination_read_is_paced_and_restored(self, tmp_path: Path) -> None:
        bridge = _PacedBridge()
        app, favorites, store = _build(tmp_path, bridge)
        _insert(store, "patch", _NAMES[0], seed=1)
        try:
            async with app.run_test() as pilot:
                await _open_library(app, pilot)
                bridge.clear_recorded()
                await _to_mapping(app, pilot)
                assert bridge.read_gaps
                assert all(gap == 0.1 for gap in bridge.read_gaps)
                assert bridge.pace_calls == [0.1, 0.02]
                assert bridge._out._gap == 0.02
                await pilot.press("escape")
                await _until(
                    pilot,
                    lambda: isinstance(app.screen, XvLibraryScreen) and not app._busy,
                )
                assert bridge._out._gap == 0.02
        finally:
            favorites.close()
            store.close()

    async def test_backup_and_write_are_paced_and_restored(
        self, tmp_path: Path
    ) -> None:
        bridge = _PacedBridge()
        app, favorites, store = _build(tmp_path, bridge)
        _insert(store, "patch", _NAMES[0], seed=1)
        _insert(store, "patch", _NAMES[1], seed=2)
        try:
            async with app.run_test() as pilot:
                await _open_library(app, pilot)
                await _to_mapping(app, pilot)
                # The destination read is done; only the backup+write
                # worker's pacings are interesting from here on.
                bridge.clear_recorded()
                await pilot.press("space")
                await pilot.press("down")
                await pilot.press("space")
                await pilot.pause()
                await pilot.press("ctrl+s")
                await _until(pilot, lambda: isinstance(app.screen, LoadFenceScreen))
                await _fire_fence(pilot)
                await _until(pilot, lambda: isinstance(app.screen, ReportScreen))
                assert bridge.read_gaps
                assert all(gap == 0.1 for gap in bridge.read_gaps)
                assert bridge.write_gaps
                assert all(gap == 0.1 for gap in bridge.write_gaps)
                # One pace+restore for the backup sweep, one for the
                # writes: neither phase leaves the unit paced.
                assert bridge.pace_calls == [0.1, 0.02, 0.1, 0.02]
                assert bridge._out._gap == 0.02
                assert not app._busy
        finally:
            favorites.close()
            store.close()

    async def test_gap_is_restored_when_the_destination_read_fails(
        self, tmp_path: Path
    ) -> None:
        bridge = _PacedFailingReadBridge()
        app, favorites, store = _build(tmp_path, bridge)
        _insert(store, "patch", _NAMES[0], seed=1)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                bridge.clear_recorded()
                await pilot.press("w")
                await pilot.pause()
                await pilot.press("i")
                await _until(pilot, lambda: "could not be read" in _status(screen))
                await pilot.pause()
                assert app.screen is screen
                assert bridge.read_gaps
                assert all(gap == 0.1 for gap in bridge.read_gaps)
                assert bridge.pace_calls == [0.1, 0.02]
                assert bridge._out._gap == 0.02
                assert not app._busy
        finally:
            favorites.close()
            store.close()

    async def test_capture_is_paced_and_restored(self, tmp_path: Path) -> None:
        bridge = _PacedBridge()
        app, favorites, store = _build(tmp_path, bridge)
        try:
            async with app.run_test() as pilot:
                await _open_library(app, pilot, bank="R-USER")
                assert len(app._library_selection or ()) == 4
                bridge.clear_recorded()
                await pilot.press("c")
                await _until(pilot, lambda: isinstance(app.screen, ChoiceScreen))
                # Bypass the duplicate policy and let the shared walk insert.
                await pilot.press("down", "enter")
                await _until(pilot, lambda: store.count() == 4)
                assert bridge.read_gaps
                assert all(gap == 0.1 for gap in bridge.read_gaps)
                assert bridge.pace_calls == [0.1, 0.02]
                assert bridge._out._gap == 0.02
                assert not app._busy
        finally:
            favorites.close()
            store.close()

    async def test_a_bridge_without_pace_does_not_crash_the_workers(
        self, tmp_path: Path
    ) -> None:
        bridge = _NoPaceBridge()
        assert getattr(bridge, "pace", None) is None
        app, favorites, store = _build(tmp_path, bridge)
        _insert(store, "patch", _NAMES[0], seed=1)
        _insert(store, "patch", _NAMES[1], seed=2)
        try:
            async with app.run_test() as pilot:
                await _open_library(app, pilot)
                # The destination-read worker opens the mapping...
                await _to_fence(app, pilot)
                # ... and the backup+write worker completes the load.
                await _fire_fence(pilot)
                await _until(pilot, lambda: isinstance(app.screen, ReportScreen))
                report = app.screen
                assert isinstance(report, ReportScreen)
                assert "2 slot(s) written" in report.body
                assert len(bridge.record_writes) == 2
                assert not app._busy
        finally:
            favorites.close()
            store.close()
