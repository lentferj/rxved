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
# with this program.  If not, see <https://www.gnu.org/licenses/>.

"""The library's ``I`` on a JV-1080 file: gate, confirm, conversion, staging.

Every test is synthetic. The demo bridge fakes a conversion into its
edit buffer and records what it was asked to convert, so no port is
opened by anything in this file, and the names are invented here --
never a manufacturer's.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from textual.pilot import Pilot
from textual.widgets import DataTable, Static
from vinsynlib.ui.modals import ChoiceScreen

import rxved_fixtures as fx
from rxved.app import RxvedApp
from rxved.demo import DemoBridge
from rxved.favorites import Favorites
from rxved.screens import ConfirmScreen
from rxved.syxdbui import XvLibraryScreen
from xv import messages as m
from xv import syxdb as libdb
from xv.config import settings as xv_settings

_NAMES = ("Quartz Pot", "Moss Lantern")


def _build(
    tmp_path: Path, bridge: DemoBridge | None = None
) -> tuple[RxvedApp, Favorites, libdb.SyxLibrary]:
    config_path = tmp_path / "config.toml"
    xv_settings.save_ui_state("import_dir", str(tmp_path), str(config_path))
    favorites = Favorites(str(tmp_path / "f.db"))
    store = libdb.store(":memory:")
    app = RxvedApp(
        bridge if bridge is not None else DemoBridge(),
        favorites=favorites,
        library_store=store,
        backup_dir=str(tmp_path / "backups"),
        live_names_path=str(tmp_path / "live-names.json"),
        read_banks_at_startup=False,
        demo=True,
        config_path=str(config_path),
    )
    return app, favorites, store


def _write_jv_file(tmp_path: Path) -> Path:
    frames: list[bytes] = []
    for number, name in enumerate(_NAMES):
        frames.extend(fx.jv_patch_frames((0x11, number, 0, 0), name))
    path = tmp_path / "jv.syx"
    path.write_bytes(b"".join(frames))
    return path


async def _until(pilot: Pilot[None], predicate: Any, tries: int = 600) -> None:
    for _ in range(tries):
        if predicate():
            return
        await asyncio.sleep(0.01)
        await pilot.pause()
    raise AssertionError("condition never became true")


async def _open_library(app: RxvedApp, pilot: Pilot[None]) -> XvLibraryScreen:
    app._current_bank = "USER"
    app._fill_slots("USER")
    app.query_one("#bank-table", DataTable).move_cursor(row=0)
    await pilot.pause()
    await pilot.press("L")
    await _until(pilot, lambda: isinstance(app.screen, XvLibraryScreen))
    screen = app.screen
    assert isinstance(screen, XvLibraryScreen)
    return screen


def _status(screen: XvLibraryScreen) -> str:
    return str(screen.query_one("#library-status", Static).render())


async def _pick_jv(app: RxvedApp, pilot: Pilot[None]) -> None:
    await pilot.press("I")
    await _until(pilot, lambda: not isinstance(app.screen, XvLibraryScreen))
    # Row 0 is the parent; the one .syx is the first file row after it.
    await pilot.press("down", "enter")
    await pilot.pause()
    await pilot.pause()


async def _choose_insert(app: RxvedApp, pilot: Pilot[None]) -> None:
    await _until(pilot, lambda: isinstance(app.screen, ChoiceScreen))
    await pilot.press("down", "enter")


class TestJvConversionFromTheLibrary:
    async def test_no_unit_reports_jv_2080_variant(self, tmp_path: Path) -> None:
        frames = fx.jv_patch_frames((0x11, 0, 0, 0), "Quartz Pot")
        frames[0] = fx.jv_dt1_frame((0x11, 0, 0, 0), frames[0][9:-2] + bytes(2))
        (tmp_path / "jv.syx").write_bytes(b"".join(frames))
        bridge = DemoBridge()
        app, favorites, store = _build(tmp_path, bridge)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                app.bridge = None
                await _pick_jv(app, pilot)
                await _until(pilot, lambda: "connected XV-2020" in _status(screen))
                assert "JV-2080-compatible" in _status(screen)
                assert "JV-1080-compatible" not in _status(screen)
                assert bridge.jv_conversions == []
                assert store.count() == 0
        finally:
            favorites.close()
            store.close()

    @pytest.mark.parametrize("change", ["gate", "busy", "screen"])
    async def test_confirmation_rechecks_state(
        self, tmp_path: Path, change: str
    ) -> None:
        _write_jv_file(tmp_path)
        bridge = DemoBridge()
        app, favorites, store = _build(tmp_path, bridge)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await pilot.press("w")
                await _pick_jv(app, pilot)
                await _until(pilot, lambda: isinstance(app.screen, ConfirmScreen))
                if change == "gate":
                    assert app._library_gate is not None
                    app._library_gate.lock()
                elif change == "busy":
                    app._busy = True
                else:
                    app._library_screen = None
                await pilot.press("y")
                await _until(pilot, lambda: app.screen is screen)
                assert bridge.jv_conversions == []
                assert store.count() == 0
                assert app._busy is (change == "busy")
                expected = {
                    "busy": "busy",
                    "gate": "nothing sent",
                    "screen": "no longer",
                }
                assert expected[change] in _status(screen)
        finally:
            favorites.close()
            store.close()

    async def test_gate_locked_after_confirmation_before_worker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _write_jv_file(tmp_path)
        bridge = DemoBridge()
        app, favorites, store = _build(tmp_path, bridge)
        start = app._start_library_jv
        reads: list[Any] = []
        read_record = bridge.read_record

        def record_read(*args: Any, **kwargs: Any) -> Any:
            reads.append(args)
            return read_record(*args, **kwargs)

        def lock_then_start(*args: Any) -> None:
            assert app._library_gate is not None
            app._library_gate.lock()
            start(*args)

        monkeypatch.setattr(bridge, "read_record", record_read)
        monkeypatch.setattr(app, "_start_library_jv", lock_then_start)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await pilot.press("w")
                await _pick_jv(app, pilot)
                await _until(pilot, lambda: isinstance(app.screen, ConfirmScreen))
                await pilot.press("y")
                await _until(pilot, lambda: "nothing sent" in _status(screen))
                assert app.screen is screen
                assert not app._busy
                assert reads == []
                assert bridge.jv_conversions == []
                assert store.count() == 0
        finally:
            favorites.close()
            store.close()

    async def test_a_locked_gate_converts_nothing(self, tmp_path: Path) -> None:
        _write_jv_file(tmp_path)
        bridge = DemoBridge()
        app, favorites, store = _build(tmp_path, bridge)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await _pick_jv(app, pilot)
                await _until(
                    pilot,
                    lambda: "JV patch(es)" in _status(screen),
                )
                text = _status(screen)
                assert "2 JV patch(es)" in text
                assert "press w" in text
                assert bridge.jv_conversions == []
                assert store.count() == 0
                assert not app._busy
        finally:
            favorites.close()
            store.close()

    async def test_armed_and_confirmed_converts_and_stages(
        self, tmp_path: Path
    ) -> None:
        _write_jv_file(tmp_path)
        bridge = DemoBridge()
        before = bridge.read_record("patch", m.temporary_patch_address())
        app, favorites, store = _build(tmp_path, bridge)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await pilot.press("w")
                await pilot.pause()
                await _pick_jv(app, pilot)
                await _until(pilot, lambda: isinstance(app.screen, ConfirmScreen))
                await pilot.press("y")
                await _until(pilot, lambda: isinstance(app.screen, ChoiceScreen))
                text = _status(screen)
                assert "converted 2 of 2" in text
                assert "edit buffer restored" in text
                assert [patch.name for patch in bridge.jv_conversions] == list(_NAMES)
                await pilot.press("down", "enter")
                await _until(pilot, lambda: store.count() == 2)
                got = store.list_records()
                assert [(row.name, row.source_kind) for row in got] == [
                    ("Quartz Pot", "jv"),
                    ("Moss Lantern", "jv"),
                ]
                assert [row.source_slot for row in got] == [1, 2]
                assert {row.source_label for row in got} == {"JV USER"}
                after = bridge.read_record("patch", m.temporary_patch_address())
                assert after == before
        finally:
            favorites.close()
            store.close()

    async def test_declining_the_confirm_converts_nothing(self, tmp_path: Path) -> None:
        _write_jv_file(tmp_path)
        bridge = DemoBridge()
        app, favorites, store = _build(tmp_path, bridge)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await pilot.press("w")
                await pilot.pause()
                await _pick_jv(app, pilot)
                await _until(pilot, lambda: isinstance(app.screen, ConfirmScreen))
                await pilot.press("n")
                await _until(pilot, lambda: app.screen is screen)
                assert "JV conversion cancelled; nothing sent" in _status(screen)
                assert bridge.jv_conversions == []
                assert store.count() == 0
                assert not app._busy
        finally:
            favorites.close()
            store.close()

    async def test_a_timeout_stops_and_stages_what_converted(
        self, tmp_path: Path
    ) -> None:
        _write_jv_file(tmp_path)
        bridge = DemoBridge()
        bridge.jv_fail_at = {2: TimeoutError("silent")}
        app, favorites, store = _build(tmp_path, bridge)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await pilot.press("w")
                await pilot.pause()
                await _pick_jv(app, pilot)
                await _until(pilot, lambda: isinstance(app.screen, ConfirmScreen))
                await pilot.press("y")
                await _until(pilot, lambda: isinstance(app.screen, ChoiceScreen))
                text = _status(screen)
                assert "converted 1 of 2" in text
                assert "1 failed" in text
                assert "stopped" in text
                assert "unit silent" in text
                assert [patch.name for patch in bridge.jv_conversions] == ["Quartz Pot"]
                await pilot.press("down", "enter")
                await _until(pilot, lambda: store.count() == 1)
                got = store.list_records()
                assert [(row.name, row.source_kind) for row in got] == [
                    ("Quartz Pot", "jv")
                ]
        finally:
            favorites.close()
            store.close()
