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

"""Pre-listen: the gate, the edit-buffer load, and the verdict it reports.

Every test is synthetic. The screen tests drive the demo bridge, which
stores what it is loaded with and records the notes an audition sends, so
no port is opened by anything in this file.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from textual.pilot import Pilot
from textual.widgets import DataTable, Static
from vinsynlib.ui.library import (
    PREVIEW_FAILED,
    PREVIEW_MISMATCH,
    PREVIEW_REFUSED,
    PREVIEW_VERIFIED,
)

import rxved_fixtures as fx
from rxved.app import RxvedApp
from rxved.demo import DemoBridge
from rxved.favorites import Favorites
from rxved.library_preview import PreviewGate, XvLibraryPreviewer
from rxved.syxdbui import XvLibraryScreen
from xv import bridge as b
from xv import layouts
from xv import messages as m
from xv import preview
from xv import syxdb as libdb


def _body(name: str = "Invented") -> bytes:
    return fx.record_for("patch", name=name)


class FakeDevice:
    """Records what a preview asks for, and answers as told."""

    def __init__(self, *, mismatched: list[str] | None = None, fail=None) -> None:
        self.channel = 3
        self.loaded: list[bytes] = []
        self.auditions: list[int] = []
        self.mismatched = mismatched or []
        self.fail = fail

    def load_temporary_patch(self, body: bytes, *, verify: bool = True) -> list[str]:
        if self.fail is not None:
            raise self.fail
        self.loaded.append(bytes(body))
        return self.mismatched

    def audition(self, *, channel: int = 0) -> None:
        self.auditions.append(channel)


class TestThePlan:
    def test_a_patch_lands_in_the_temporary_patch_area(self) -> None:
        plan = preview.plan("patch", _body())
        assert plan.base == m.temporary_patch_address()
        body = b"".join(payload for _address, payload in plan.blocks())
        assert body == _body()

    @pytest.mark.parametrize("kind", ["rhythm", "performance"])
    def test_a_kind_with_no_edit_buffer_is_refused(self, kind: str) -> None:
        body = fx.record_for(kind)
        with pytest.raises(ValueError, match="no temporary"):
            preview.plan(kind, body)

    def test_a_wrong_width_or_eight_bit_body_is_refused(self) -> None:
        with pytest.raises(ValueError, match="bytes"):
            preview.plan("patch", b"\x00")
        body = bytearray(_body())
        body[0] = 0x80
        with pytest.raises(ValueError, match="seven-bit"):
            preview.plan("patch", bytes(body))


class TestTheGate:
    def test_it_starts_locked(self) -> None:
        gate = PreviewGate()
        assert gate.armed is False
        assert "locked" in gate.describe()
        assert "press w" in gate.refuse("a preview")

    def test_toggle_arms_and_locks(self) -> None:
        gate = PreviewGate()
        assert gate.toggle() is True
        assert "ARMED" in gate.describe()
        assert gate.toggle() is False
        gate.toggle()
        gate.lock()
        assert gate.armed is False


class TestThePreviewer:
    def test_a_locked_gate_sends_nothing(self) -> None:
        device = FakeDevice()
        result = XvLibraryPreviewer(device, PreviewGate()).preview(_body(), "patch")
        assert result.outcome == PREVIEW_REFUSED
        assert "write gate is locked" in result.detail
        assert device.loaded == []

    def test_a_missing_device_is_refused(self) -> None:
        gate = PreviewGate()
        gate.toggle()
        result = XvLibraryPreviewer(None, gate).preview(_body(), "patch")
        assert result.outcome == PREVIEW_REFUSED
        assert "no MIDI port" in result.detail

    def test_a_patch_is_loaded_and_verified(self) -> None:
        gate = PreviewGate()
        gate.toggle()
        device = FakeDevice()
        result = XvLibraryPreviewer(device, gate).preview(_body(), "patch")
        assert (result.outcome, result.played) == (PREVIEW_VERIFIED, False)
        assert device.loaded == [_body()]
        assert device.auditions == []

    def test_a_mismatched_block_is_named(self) -> None:
        gate = PreviewGate()
        gate.toggle()
        device = FakeDevice(mismatched=["Tone1"])
        result = XvLibraryPreviewer(device, gate).preview(_body(), "patch")
        assert result.outcome == PREVIEW_MISMATCH
        assert "Tone1" in result.detail

    def test_a_failed_exchange_is_failed_not_verified(self) -> None:
        gate = PreviewGate()
        gate.toggle()
        device = FakeDevice(fail=TimeoutError("no reply"))
        result = XvLibraryPreviewer(device, gate).preview(_body(), "patch")
        assert result.outcome == PREVIEW_FAILED
        assert "no reply" in result.detail

    def test_play_auditions_on_the_device_channel(self) -> None:
        gate = PreviewGate()
        gate.toggle()
        device = FakeDevice()
        result = XvLibraryPreviewer(device, gate).preview(_body(), "patch", play=True)
        assert (result.outcome, result.played) == (PREVIEW_VERIFIED, True)
        assert device.auditions == [3]

    def test_a_failed_audition_does_not_become_a_failed_preview(self) -> None:
        class Deaf(FakeDevice):
            def audition(self, *, channel: int = 0) -> None:
                raise OSError("port went away")

        gate = PreviewGate()
        gate.toggle()
        result = XvLibraryPreviewer(Deaf(), gate).preview(_body(), "patch", play=True)
        assert (result.outcome, result.played) == (PREVIEW_VERIFIED, False)
        assert "audition failed" in result.detail

    def test_a_rhythm_record_is_refused_by_the_previewer(self) -> None:
        gate = PreviewGate()
        gate.toggle()
        device = FakeDevice()
        result = XvLibraryPreviewer(device, gate).preview(
            fx.record_for("rhythm"), "rhythm"
        )
        assert result.outcome == PREVIEW_REFUSED
        assert "no temporary" in result.detail
        assert device.loaded == []


class EchoBridge(b.XvBridge):
    """A device that stores what it is sent, so the read-back can pass."""

    def __init__(self, *, corrupt: tuple[tuple[int, ...], ...] = ()) -> None:
        self.device_id = 0x10
        self.channel = 2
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


class TestTheBridgeWriter:
    def test_the_patch_is_sent_to_the_temporary_addresses(self, monkeypatch) -> None:
        monkeypatch.setattr(b, "SEND_GAP", 0)
        device = EchoBridge()
        assert device.load_temporary_patch(_body()) == []
        layout = layouts.LAYOUTS["patch"]
        expected = [
            m.address_add(m.temporary_patch_address(), block.offset)
            for block in layout.blocks
        ]
        parsed = [m.parse_dt1(frame) for frame in device.sent]
        assert [tuple(packet.address) for packet in parsed if packet] == [
            tuple(address) for address in expected
        ]

    def test_a_corrupted_block_is_named(self, monkeypatch) -> None:
        monkeypatch.setattr(b, "SEND_GAP", 0)
        tone1 = m.address_add(
            m.temporary_patch_address(), layouts.LAYOUTS["patch"].blocks[5].offset
        )
        device = EchoBridge(corrupt=(tone1,))
        assert device.load_temporary_patch(_body()) == ["Tone1"]

    def test_the_audition_always_releases_the_notes(self, monkeypatch) -> None:
        monkeypatch.setattr(b, "SEND_GAP", 0)
        monkeypatch.setattr(b.XvBridge, "AUDITION_HOLD", 0)
        monkeypatch.setattr(b.XvBridge, "AUDITION_GAP", 0)
        device = EchoBridge()
        device.audition(channel=2, notes=(60,))
        # Note on, note off, and All Notes Off -- the last in a finally.
        assert device.sent[0] == bytes((0x92, 60, 96))
        assert device.sent[1] == bytes((0x82, 60, 0))
        assert device.sent[-1] == bytes((0xB2, 123, 0))

    def test_a_channel_outside_0_to_15_is_refused(self) -> None:
        with pytest.raises(ValueError, match="0-15"):
            EchoBridge().audition(channel=16)


def _build(tmp_path: Path) -> tuple[RxvedApp, Favorites, libdb.SyxLibrary]:
    favorites = Favorites(str(tmp_path / "f.db"))
    store = libdb.store(":memory:")
    store.insert_record(
        _body("Preview Me"),
        kind="patch",
        source_kind="syx",
        source_path="invented.syx",
        source_slot=1,
        source_label="USER",
    )
    app = RxvedApp(
        DemoBridge(),
        favorites=favorites,
        library_store=store,
        backup_dir=str(tmp_path / "backups"),
        live_names_path=str(tmp_path / "live-names.json"),
        read_banks_at_startup=False,
        demo=True,
        config_path=str(tmp_path / "config.toml"),
    )
    return app, favorites, store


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


class TestTheScreen:
    async def test_w_arms_preview_and_l_loads_the_edit_buffer(
        self, tmp_path: Path
    ) -> None:
        app, favorites, store = _build(tmp_path)
        bridge = app.bridge
        try:
            assert isinstance(bridge, DemoBridge)
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await pilot.press("l")
                await pilot.pause()
                assert "write gate is locked" in _status(screen)
                assert bridge.record_writes == []

                await pilot.press("w")
                await pilot.pause()
                assert "ARMED" in _status(screen)

                await pilot.press("l")
                await _until(pilot, lambda: not app._busy)
                await pilot.pause()
                assert "loaded and verified" in _status(screen)
                assert ("patch", m.temporary_patch_address()) in bridge.record_writes
        finally:
            favorites.close()
            store.close()

    async def test_closing_the_library_locks_the_arm_again(
        self, tmp_path: Path
    ) -> None:
        app, favorites, store = _build(tmp_path)
        try:
            async with app.run_test() as pilot:
                await _open_library(app, pilot)
                await pilot.press("w")
                await pilot.pause()
                assert app._library_gate is not None
                assert app._library_gate.armed
                await pilot.press("escape")
                await pilot.pause()
                assert app._library_gate is None
        finally:
            favorites.close()
            store.close()

    async def test_auto_play_auditions_and_records_the_notes(
        self, tmp_path: Path
    ) -> None:
        app, favorites, store = _build(tmp_path)
        bridge = app.bridge
        try:
            assert isinstance(bridge, DemoBridge)
            async with app.run_test() as pilot:
                screen = await _open_library(app, pilot)
                await pilot.press("w", "p")
                await pilot.pause()
                await pilot.press("l")
                await _until(pilot, lambda: not app._busy)
                await pilot.pause()
                assert "loaded and verified" in _status(screen)
                assert bridge.notes_played, "auto-play was on but nothing played"
        finally:
            favorites.close()
            store.close()
