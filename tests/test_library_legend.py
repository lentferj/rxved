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

"""The library screen's key legend: shown, whole, and true to the bindings."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from textual.binding import Binding
from textual.pilot import Pilot
from textual.widgets import DataTable

from rxved.app import RxvedApp
from rxved.demo import DemoBridge
from rxved.favorites import Favorites
from rxved.syxdbui import LIBRARY_KEY_HINTS, XvLibraryScreen, _LibraryLegend
from xv import syxdb as libdb

#: The keys the shared screen binds that this one only refuses. ``send``
#: (``i``) is no longer one: it hands the rows on screen to the load flow.
REFUSED_ACTIONS = {"toggle_auto_preview"}

#: A hint's key as the binding spells it.
KEY_NAMES = {"*": "asterisk", "/": "slash", "esc": "escape"}


def _bindings() -> dict[str, str]:
    """Every binding of the screen's class chain, first definition winning."""
    found: dict[str, str] = {}
    for cls in XvLibraryScreen.__mro__:
        for item in vars(cls).get("BINDINGS", ()):
            if isinstance(item, Binding):
                found.setdefault(item.key, item.action)
    return found


class TestTheListIsTrue:
    def test_every_advertised_key_is_bound_and_does_something(self) -> None:
        bound = _bindings()
        problems = []
        for hint in LIBRARY_KEY_HINTS:
            keys = hint.split(" ", 1)[0]
            if keys == "↑↓":
                continue  # the table's own cursor keys
            for key in [keys] if keys == "/" else keys.split("/"):
                name = KEY_NAMES.get(key, key)
                action = bound.get(name)
                if action is None:
                    problems.append(f"{hint!r}: {name!r} is not bound")
                elif action in REFUSED_ACTIONS:
                    problems.append(f"{hint!r}: {name!r} only refuses ({action})")
                elif not hasattr(XvLibraryScreen, f"action_{action}"):
                    problems.append(f"{hint!r}: no action_{action}")
        assert not problems, "\n".join(problems)

    def test_the_refusing_keys_are_not_advertised(self) -> None:
        text = " ".join(LIBRARY_KEY_HINTS)
        # The one genuine refusal stays unadvertised ...
        assert "auto-preview" not in text
        # ... and the send key, which used to refuse, is advertised now,
        # with the destination the load flow writes to.
        assert "i send to user banks" in text
        assert "o load file into user banks" in text

    def test_the_legend_has_no_pointer_to_a_help_screen(self) -> None:
        assert "?" not in _LibraryLegend.MORE


async def _until(pilot: Pilot[None], predicate: Any, tries: int = 600) -> None:
    for _ in range(tries):
        if predicate():
            return
        await asyncio.sleep(0.01)
        await pilot.pause()
    raise AssertionError("condition never became true")


async def _open(tmp_path: Path, size: tuple[int, int]) -> tuple[str, Any, Any, int]:
    favorites = Favorites(str(tmp_path / "f.db"))
    store = libdb.store(":memory:")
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
    try:
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            await pilot.press("L")
            await _until(pilot, lambda: isinstance(app.screen, XvLibraryScreen))
            await pilot.pause()
            legend = app.screen.query_one(_LibraryLegend)
            table = app.screen.query_one("#library-table", DataTable)
            return str(legend.render()), legend.region, table.region, app.size.height
    finally:
        favorites.close()
        store.close()


class TestTheLegendIsShown:
    @pytest.mark.parametrize("size", [(80, 24), (120, 40), (60, 24)])
    async def test_every_key_is_on_screen_and_the_table_keeps_rows(
        self, tmp_path: Path, size: tuple[int, int]
    ) -> None:
        text, legend, table, height = await _open(tmp_path, size)
        for hint in LIBRARY_KEY_HINTS:
            assert hint in text, f"{hint!r} is cut from the legend at {size}"
        assert legend.height >= 1
        assert legend.bottom <= height, "the legend is pushed off the screen"
        assert table.height >= 8, "the legend leaves the table too few rows"
        assert table.bottom <= legend.y, "the table runs under the legend"
