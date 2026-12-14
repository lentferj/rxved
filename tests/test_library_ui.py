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

"""The library screen inside the browser: open, import, capture, refusals."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest
from textual.pilot import Pilot
from textual.widgets import DataTable, Static
from vinsynlib.ui.modals import ChoiceScreen

from rxved.app import RxvedApp
from rxved.demo import DemoBridge
from rxved.favorites import Favorites
from rxved.screens import ReportScreen
from rxved.syxdbui import XvLibraryScreen
from xv import syxdb as libdb
from xv.config import settings as xv_settings

import rxved_fixtures as fx


def _build(
    tmp_path: Path, bridge: DemoBridge | None = None, **kwargs: Any
) -> tuple[RxvedApp, Favorites]:
    favorites = kwargs.pop("favorites", None)
    if favorites is None:
        favorites = Favorites(str(tmp_path / "f.db"))
    kwargs.setdefault("backup_dir", str(tmp_path / "backups"))
    kwargs.setdefault("live_names_path", str(tmp_path / "live-names.json"))
    kwargs.setdefault("read_banks_at_startup", False)
    kwargs.setdefault("demo", True)
    app = RxvedApp(
        bridge if bridge is not None else DemoBridge(),
        favorites=favorites,
        **kwargs,
    )
    return app, favorites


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


class TestOpening:
    async def test_the_library_opens_on_the_selected_bank(self, tmp_path: Path) -> None:
        app, favorites = _build(tmp_path)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot, bank="R-USER")
                assert screen.bank_id == "R-USER"
                assert app.screen is screen
                selection = app._library_selection or ()
                assert {slot.bank_id for slot in selection} == {"R-USER"}
                assert [slot.number for slot in selection] == [1, 2, 3, 4]
                # Demo with no explicit --db is a throwaway store.
                assert app._library_store is not None
                assert app._library_store.path == ":memory:"
        finally:
            favorites.close()

    async def test_closing_and_reopening_reuses_the_same_store(
        self, tmp_path: Path
    ) -> None:
        app, favorites = _build(tmp_path)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                store = app._library_store
                await pilot.press("q")
                await _until(pilot, lambda: app.screen is not screen)
                screen2 = await _open_library(app, pilot)
                assert screen2 is not screen
                assert app._library_store is store
        finally:
            favorites.close()

    async def test_a_demo_with_an_explicit_path_persists(self, tmp_path: Path) -> None:
        # The path is explicit, so the store is a file even in demo.
        path = str(tmp_path / "lib.db")
        app, favorites = _build(tmp_path, library_path=path)
        try:
            async with app.run_test() as pilot:
                await _open_library(app, pilot)
                assert app._library_store is not None
                assert app._library_store.path == path
            assert Path(path).exists()
        finally:
            favorites.close()


class TestOwnership:
    async def test_an_owned_store_is_closed_by_the_app(self, tmp_path: Path) -> None:
        app, favorites = _build(tmp_path, library_path=str(tmp_path / "lib.db"))
        try:
            async with app.run_test() as pilot:
                await _open_library(app, pilot)
                store = app._library_store
                assert store is not None
            # No explicit app.close_library() here: this is what proves
            # the store is closed by the app's own shutdown
            # (on_unmount), not only by a caller that remembers to call
            # close_library() afterwards.
            with pytest.raises((sqlite3.ProgrammingError, ValueError)):
                store.count()
        finally:
            favorites.close()

    async def test_a_borrowed_store_stays_usable(self, tmp_path: Path) -> None:
        store = libdb.store(":memory:")
        app, favorites = _build(tmp_path, library_store=store)
        try:
            async with app.run_test() as pilot:
                await _open_library(app, pilot)
            assert store.count() == 0
        finally:
            favorites.close()
            store.close()


class TestCapabilityRefusals:
    async def test_gate_locked_send_and_auto_preview_refuse_and_persist_nothing(
        self, tmp_path: Path
    ) -> None:
        config_path = tmp_path / "config.toml"
        app, favorites = _build(tmp_path, config_path=str(config_path))
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                assert app._library_store is not None
                before = config_path.read_text() if config_path.exists() else None
                status = screen.query_one("#library-status", Static)
                # `i` reaches the load flow now; with the gate locked it is
                # refused by name of the gate, not by a missing write path.
                await pilot.press("i")
                await pilot.pause()
                await pilot.pause()
                text = str(status.render())
                assert "write gate is locked" in text, text
                assert app.screen is screen
                # `a` (auto-preview) still refuses on this screen, in its
                # own words.
                await pilot.press("a")
                await pilot.pause()
                text = str(status.render())
                assert "auto-preview is not offered" in text, text
                assert app.screen is screen
                # `l` with the gate locked is a refusal, not a load.
                await pilot.press("l")
                await pilot.pause()
                assert "write gate is locked" in str(status.render())
                # No view/auto state was persisted, and nothing was
                # stored: the toggles the refusals replaced stay off.
                assert not screen._auto_preview
                assert not screen._auto_play
                assert app._library_store.count() == 0
                after = config_path.read_text() if config_path.exists() else None
                assert after == before
        finally:
            favorites.close()


class TestAppKeysStayOut:
    async def test_the_browser_keys_do_nothing_under_the_library(
        self, tmp_path: Path
    ) -> None:
        bridge = DemoBridge()
        app, favorites = _build(tmp_path, bridge=bridge)
        try:
            async with app.run_test() as pilot:
                await _open_library(app, pilot)
                channel = app.target_channel
                for key in (
                    "x",
                    "S",
                    "M",
                    "s",
                    "r",
                    "R",
                    "m",
                    "W",
                    "left_square_bracket",
                    "right_square_bracket",
                ):
                    await pilot.press(key)
                    await pilot.pause()
                # The demo device heard nothing: no select, no raw
                # restore, no parameter write, and the send channel
                # the bracket keys move did not move either.
                assert bridge.selected_log == []
                assert bridge.raw_log == []
                assert bridge._part_edits == {}
                assert bridge._channel_edits == {}
                assert bridge._common_edits == {}
                assert bridge._fx_edits == {}
                assert app.target_channel == channel
        finally:
            favorites.close()


class TestImport:
    async def test_a_file_flows_through_the_picker_and_policy(
        self, tmp_path: Path
    ) -> None:
        source = tmp_path / "one.syx"
        # USER slot 3: base byte 2 is the 0-based slot, display number 3.
        source.write_bytes(
            b"".join(fx.frames_for_record("patch", (0x30, 2, 0, 0), name="Imported"))
        )
        config_path = tmp_path / "config.toml"
        xv_settings.save_ui_state("import_dir", str(tmp_path), str(config_path))
        store = libdb.store(":memory:")
        app, favorites = _build(
            tmp_path, config_path=str(config_path), library_store=store
        )
        try:
            async with app.run_test() as pilot:
                await _open_library(app, pilot)
                await pilot.press("I")
                # The picker starts in the remembered folder; row 0 is
                # the parent, and the one .syx sorts to the first file
                # row after it (priority suffixes first).
                await _until(
                    pilot,
                    lambda: not isinstance(app.screen, XvLibraryScreen),
                )
                await pilot.press("down", "enter")
                await _until(pilot, lambda: isinstance(app.screen, ChoiceScreen))
                # Choose "insert without checking" (second row).
                await pilot.press("down", "enter")
                await _until(pilot, lambda: store.count() == 1)
                got = store.list_records()
                assert [(row.kind, row.name) for row in got] == [("patch", "Imported")]
                assert got[0].source_kind == "syx"
                assert got[0].source_slot == 3
                await _until(pilot, lambda: isinstance(app.screen, ReportScreen))
                report = app.screen
                assert isinstance(report, ReportScreen)
                assert "imported 1 row(s), skipped 0" in report.body
                await pilot.press("escape")
                await _until(pilot, lambda: isinstance(app.screen, XvLibraryScreen))
        finally:
            favorites.close()
            store.close()

    async def test_duplicate_skip_is_named_in_report(self, tmp_path: Path) -> None:
        source = tmp_path / "duplicate.syx"
        source.write_bytes(
            b"".join(fx.frames_for_record("patch", (0x30, 2, 0, 0), name="Odd [red]"))
        )
        config_path = tmp_path / "config.toml"
        xv_settings.save_ui_state("import_dir", str(tmp_path), str(config_path))
        store = libdb.store(":memory:")
        app, favorites = _build(
            tmp_path, config_path=str(config_path), library_store=store
        )
        try:
            from xv import importer

            body = importer.read_import(str(source)).records[0].body
            store.insert_record(body, kind="patch")
            async with app.run_test() as pilot:
                await _open_library(app, pilot)
                await pilot.press("I")
                await _until(pilot, lambda: not isinstance(app.screen, XvLibraryScreen))
                await pilot.press("down", "enter")
                await _until(pilot, lambda: isinstance(app.screen, ChoiceScreen))
                await pilot.press("down", "down", "enter")
                await _until(pilot, lambda: isinstance(app.screen, ReportScreen))
                report = app.screen
                assert isinstance(report, ReportScreen)
                assert "skipped 1" in report.body
                rendered = str(report.query_one(".body", Static).render())
                assert "'Odd [red]'" in rendered
                assert "duplicate" in report.body.lower()
                assert store.count() == 1
        finally:
            favorites.close()
            store.close()


class TestImportOfWhatIsNotXv:
    async def _pick(self, tmp_path: Path, downs: int) -> tuple[str, int]:
        config_path = tmp_path / "config.toml"
        xv_settings.save_ui_state("import_dir", str(tmp_path), str(config_path))
        store = libdb.store(":memory:")
        app, favorites = _build(
            tmp_path, config_path=str(config_path), library_store=store
        )
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await pilot.press("I")
                await _until(pilot, lambda: not isinstance(app.screen, XvLibraryScreen))
                await pilot.press(*(["down"] * downs), "enter")
                await _until(pilot, lambda: isinstance(app.screen, XvLibraryScreen))
                await pilot.pause()
                return str(screen.query_one("#library-status", Static).render()), (
                    store.count()
                )
        finally:
            favorites.close()
            store.close()

    async def test_a_jv_file_says_what_it_is_once_and_points_at_the_xvl(
        self, tmp_path: Path
    ) -> None:
        frames = [fx.jv_dt1_frame((0x11, n, 0, 0), bytes(4)) for n in range(6)]
        (tmp_path / "jv.syx").write_bytes(b"".join(frames))
        (tmp_path / "set.xvl").write_bytes(fx.xvl_file([fx.record_for("patch")]))
        # Rows: parent, then .syx before .xvl.
        text, count = await self._pick(tmp_path, downs=1)
        assert count == 0
        assert "jv.syx: nothing imported" in text
        assert "6 frame(s) of Roland model 6A" in text
        assert "6A 12" not in text and "could not read" not in text
        assert "set.xvl" in text

    async def test_an_xvl_is_imported_like_any_other_file(self, tmp_path: Path) -> None:
        bodies = [
            fx.record_for("patch", name=f"Invented {n}", seed=n) for n in range(2)
        ]
        (tmp_path / "set.xvl").write_bytes(fx.xvl_file(bodies))
        config_path = tmp_path / "config.toml"
        xv_settings.save_ui_state("import_dir", str(tmp_path), str(config_path))
        store = libdb.store(":memory:")
        app, favorites = _build(
            tmp_path, config_path=str(config_path), library_store=store
        )
        try:
            async with app.run_test() as pilot:
                await _open_library(app, pilot)
                await pilot.press("I")
                await _until(pilot, lambda: not isinstance(app.screen, XvLibraryScreen))
                await pilot.press("down", "enter")
                await _until(pilot, lambda: isinstance(app.screen, ChoiceScreen))
                await pilot.press("down", "enter")
                await _until(pilot, lambda: store.count() == 2)
                got = store.list_records()
                assert [(r.name, r.source_kind, r.source_label) for r in got] == [
                    ("Invented 0", "xvl", "XVL"),
                    ("Invented 1", "xvl", "XVL"),
                ]
                assert [r.source_slot for r in got] == [1, 2]
        finally:
            favorites.close()
            store.close()


class TestCapture:
    async def test_capture_of_r_user_stages_with_device_provenance(
        self, tmp_path: Path
    ) -> None:
        store = libdb.store(":memory:")
        app, favorites = _build(tmp_path, library_store=store)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot, bank="R-USER")
                assert len(app._library_selection or ()) == 4
                await pilot.press("c")
                await _until(pilot, lambda: isinstance(app.screen, ChoiceScreen))
                # Bypass the duplicate policy and let the shared walk insert.
                await pilot.press("down", "enter")
                await _until(pilot, lambda: store.count() == 4)
                got = store.list_records(kind="rhythm")
                assert {row.source_kind for row in got} == {"device"}
                assert {row.source_label for row in got} == {"R-USER"}
                # 1-based display numbers, never the 0-based wire byte:
                # R-USER's program changes are 0-3, its slots are 1-4.
                assert sorted(
                    row.source_slot
                    for row in got  # type: ignore[arg-type]
                ) == [1, 2, 3, 4]
                await _until(pilot, lambda: isinstance(app.screen, ReportScreen))
                report = app.screen
                assert isinstance(report, ReportScreen)
                assert "captured 4 row(s), skipped 0" in report.body
                await pilot.press("escape")
                await _until(pilot, lambda: app.screen is screen)
                assert app.screen is screen
        finally:
            favorites.close()
            store.close()

    async def test_capture_copies_favourite_annotations(self, tmp_path: Path) -> None:
        store = libdb.store(":memory:")
        app, favorites = _build(tmp_path, library_store=store)
        try:
            favorites.add("R-USER", 2, name="kept", rating=4, tags="invented", note="n")
            async with app.run_test() as pilot:
                await _open_library(app, pilot, bank="R-USER")
                await pilot.press("c")
                await _until(pilot, lambda: isinstance(app.screen, ChoiceScreen))
                await pilot.press("down", "enter")
                await _until(pilot, lambda: store.count() == 4)
                got = {
                    row.source_slot: row for row in store.list_records(kind="rhythm")
                }
                kept = got[2]
                assert kept.favourite
                assert kept.rating == 4
                assert kept.tags == "invented"
                assert kept.note == "n"
                assert not got[1].favourite
        finally:
            favorites.close()
            store.close()

    async def test_cancel_stores_nothing(self, tmp_path: Path) -> None:
        class SlowRecordBridge(DemoBridge):
            """A capture read slow enough to cancel between slots.

            ``xv.capture`` has no pacing gap to monkeypatch and the
            demo bridge's latency is 0, so slowness is put on the one
            device method the sweep calls, per record.
            """

            def read_record(self, kind, base, *, timeout=None, lock=None):
                import time

                time.sleep(0.05)
                return super().read_record(kind, base, timeout=timeout, lock=lock)

        store = libdb.store(":memory:")
        app, favorites = _build(
            tmp_path, bridge=SlowRecordBridge(), library_store=store
        )
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot, bank="R-USER")
                await pilot.press("c")
                await _until(
                    pilot,
                    lambda: (
                        getattr(app, "_capture_cancels", None)
                        and len(app._capture_cancels) == 1
                    ),
                )
                for event in app._capture_cancels:
                    assert isinstance(event, threading.Event)
                    event.set()
                await _until(
                    pilot,
                    lambda: any(
                        "cancelled" in str(w.render()).lower()
                        for w in screen.query(Static)
                    ),
                )
                assert store.count() == 0
                assert not app._busy
        finally:
            favorites.close()
            store.close()

    async def test_a_non_capturable_bank_is_refused_without_reading(
        self, tmp_path: Path
    ) -> None:
        bridge = DemoBridge()
        store = libdb.store(":memory:")
        app, favorites = _build(tmp_path, bridge=bridge, library_store=store)
        try:
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot, bank="PST-A")
                await pilot.pause()
                assert bridge.record_reads == []
                await pilot.press("c")
                await pilot.pause()
                await pilot.pause()
                text = str(screen.query_one("#library-status", Static).render())
                assert "preset and SRX banks have no addresses" in text, text
                assert "would play the instrument" in text
                assert app.screen is screen
                assert bridge.record_reads == []
                assert store.count() == 0
                assert not app._busy
        finally:
            favorites.close()
            store.close()
