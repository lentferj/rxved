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

"""``rxved`` -- a terminal browser for the XV-2020's sounds.

Two panes: banks on the left, that bank's slots on the right, with the three
numbers that actually select a sound -- program change, Bank Select LSB and
Bank Select MSB -- on every row, in that order, because that is the order
the hardware that receives them asks for it (an MPC One's MIDI track, for
one). That is the whole of the first version, and
the numbers are the point: everything else about a patch can be found by
listening to it, and those three cannot.

Three design rules, each of which is about not lying to the user:

**Moving the cursor never sends anything.** Selecting a patch on an XV-2020
changes what it is playing, audibly and immediately, and a browser that did
that on arrow-key movement would be unusable next to a running sequencer.
Selection is bound to Enter and nothing else, and the two operations that
sweep a whole bank (scanning preset names, probing for an SRX card) ask
first, because they play several hundred patches in a row.

**A name read from the device and a name read from a book are drawn
differently.** The USER bank's printed contents are what the machine shipped
with; after the user saves anything they are fiction. Live names are marked,
and a live name that disagrees with the printed one is marked more strongly
-- see :mod:`xv.catalog`.

**Nothing is cached across runs except favourites.** A front-panel edit is
invisible to us, so anything persisted would confidently go stale. The
sibling s3ked project states the same rule for the same reason.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from rich.markup import escape as markup_escape
from rich.text import Text

from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import DataTable, Header, Static, Checkbox
from vinsynlib.cli import add_common_arguments, make_parser, validate_common
from vinsynlib.build import build_of
from vinsynlib.spec import flag_help
from vinsynlib.ui.library import CaptureItem
from vinsynlib.ui.work import QUIET_BRIDGE_ERRORS

from xv import banks
from xv import catalog as cat
from xv import syxdb as libdb
from xv.importplan import Snapshot, SourceItem, plan_map
from xv.params import INITIALISING_SOUND_MODES, SOUND_MODES
from xv.config import UNSET, load_ui_state, save_ui_state
from xv.config import settings as _xv_settings

from rxved import favorites as favorites_module
from rxved import livenames
from rxved.favorites import rating_cell
from rxved.library_capture import CaptureProgressScreen
from rxved.library_preview import PreviewGate, XvLibraryPreviewer
from rxved.loadui import LoadFenceScreen, LoadMapScreen, MappingChoice
from rxved.scan import ScanOfferScreen, ScanScreen
from rxved.syxdblib import SlotNote, StagedCaptureSource
from rxved.syxdbui import XvLibraryScreen, jv_rows

__all__ = [
    "RxvedApp",
    "main",
    # Re-exported for backward compatibility: these live in
    # :mod:`rxved.screens` now, but tests and callers import them from here.
    "ConfirmScreen",
    "TextPromptScreen",
    "ReportScreen",
    "StoreScreen",
    "PerformanceScreen",
    "CommonScreen",
    "ChoiceScreen",
    "EffectsScreen",
    "PatchPickerScreen",
    "MultiScreen",
    "CategoryScreen",
    "RatingFilterScreen",
    "RatingFilter",
    "KeyHints",
    "wrap_blocks",
    "KEY_HINTS",
    "VIEW_ALL",
    "VIEW_BANK_FAVOURITES",
    "VIEW_ALL_FAVOURITES",
    "VIEW_CYCLE",
    "VIEW_LABEL",
    "EDITABLE_PART_COLUMNS",
    "EDITABLE_CHANNEL_COLUMNS",
    "EDITABLE_COMMON_COLUMNS",
    "_BIAS",
]

sys.setrecursionlimit(10000)

#: How long to let the synth load a performance before reading it back.
#: Reading too early returns the previous performance, silently -- the same
#: failure mode `scan_bank`'s retry loop exists for.
PERFORMANCE_LOAD_SETTLE = 0.2

#: What a bridge call can raise when the synth, the port or the arguments
#: are at fault. Workers catch exactly this -- not bare ``Exception`` -- so
#: a programming error (AttributeError, TypeError, ...) still fails loudly
#: instead of surfacing as a status-line "read failed".
#:
#: The family's quiet set (a lost connection, a timeout, an OS error) is the
#: part every tool shares and comes from :mod:`vinsynlib.ui.work`; the rest
#: are this instrument's own bridge raising for a request the device cannot
#: serve -- an out-of-range slot, a performance on a control channel set to
#: OFF, a reply that does not parse. Those must be caught and reported, not
#: allowed to escape a worker, so they are added here rather than dropped in
#: favour of the shared set alone.
_BRIDGE_ERRORS = (
    *QUIET_BRIDGE_ERRORS,
    ValueError,
    LookupError,
    RuntimeError,
    SystemError,
)

#: The send pace for the library sweeps in this app (seconds). At the
#: bridge's default 20 ms gap the XV-2020 stalls partway through a sweep
#: and goes silent until power-cycled; 0.1 s completes full sweeps on the
#: hardware (docs/RESOLUTION_NOTES.md §15, §19 -- the same value as
#: ``xv.jvconvert.JV_PACE``, kept as one constant here so the load and
#: capture workers share it rather than each inventing a gap).
LIBRARY_SWEEP_GAP = 0.1


# Screens, the legend and the multi-mode table live in :mod:`rxved.screens`;
# this module keeps the browser itself. The names below are re-exported so
# ``from rxved.app import MultiScreen`` keeps working.
from rxved.screens import (  # noqa: E402
    VIEW_ALL,
    VIEW_ALL_FAVOURITES,
    VIEW_BANK_FAVOURITES,
    VIEW_CYCLE,
    VIEW_LABEL,
    CategoryScreen,
    RatingFilter,
    RatingFilterScreen,
    CommonScreen,
    ChoiceScreen,
    EffectsScreen,
    ConfirmScreen,
    EDITABLE_CHANNEL_COLUMNS,
    EDITABLE_COMMON_COLUMNS,
    EDITABLE_PART_COLUMNS,
    KEY_HINTS,
    KeyHints,
    MultiScreen,
    PatchPickerScreen,
    PerformanceScreen,
    ReportScreen,
    SearchScreen,
    StoreScreen,
    TextPromptScreen,
    _BIAS,
    _CHANNEL_FIELDS,
    _KIND_LABEL,
    wrap_blocks,
)


# --- the application --------------------------------------------------------


@dataclass(frozen=True)
class _Change:
    """One recorded change to the favourites store, enough to undo it.

    Favourites are the only thing rxved writes today, so a change is a slot
    plus the value before and after: ``old``/``new`` are the active flag for
    a toggle, the tag or note text for those. The shape is data rather than a
    closure so that the same log and the same ``z``/``Z`` keys can carry a
    preset write when editing arrives.
    """

    kind: str  # "favourite" | "tags" | "note" | "rating"
    bank_id: str
    number: int
    old: object
    new: object
    #: The displayed name, for re-favouriting an un-favourited slot: the
    #: store's ``toggle`` uses the stored name first, this as the fallback.
    name: str = ""

    @property
    def key(self) -> str:
        return f"{self.bank_id}:{self.number:03d}"

    @property
    def label(self) -> str:
        return {
            "favourite": "favourite",
            "tags": "tags",
            "note": "note",
            "rating": "rating",
        }.get(self.kind, self.kind)


class RxvedApp(App):
    """The browser."""

    CSS = """
    Screen { layers: base; }
    #panes { height: 1fr; }
    /* Sized to its content like the sibling projects', not to a number.
       These bank labels are short enough for a fixed width today, but a
       fixed one does not truncate the end of a label -- the table scrolls
       sideways and clips the *start*, which reads as corruption rather
       than as narrow. p2ked hit exactly that. */
    #banks {
        width: auto; min-width: 24; max-width: 52;
        border-right: solid $panel;
    }
    #slots { width: 1fr; }
    DataTable { height: 1fr; }
    #status { height: 1; background: $boost; color: $text; padding: 0 1; }
    #detail { height: 4; padding: 0 1; border-top: solid $panel; }
    /* The ID has to be repeated or this rule never paints. `.refused` on its
       own was dead CSS: an ID selector outranks a class, so every refusal in
       the program -- and there are two dozen -- was drawn in the same $boost
       grey as a success, which is the whole reason a refused keypress could
       be missed. Bold as well as red, because one 1-high line at the bottom
       of a wall of key hints has to be legible at a glance. */
    #status.refused { background: $error; color: $text; text-style: bold; }
    """

    # The legend is drawn by KeyHints, not by Textual's Footer, so nothing
    # is lost off the edge -- a narrow terminal truncates to MAX_LINES with
    # a pointer, and the help screen lists every key. `priority` on enter
    # is still load-bearing: a focused DataTable consumes Enter for its own
    # row selection.
    BINDINGS = [
        # Deliberately NOT a priority binding, and not a binding at all for
        # the key itself -- see on_data_table_row_selected. A priority Enter
        # here fires over modal screens too, which silently broke the
        # category picker: its own Enter binding never ran, so the only way
        # out was escape, which discards the choice.
        Binding("enter", "select_slot", "Select on synth", show=False),
        Binding("left_square_bracket", "channel_down", "Channel -"),
        Binding("right_square_bracket", "channel_up", "Channel +"),
        Binding("c", "pick_channel", "Set channel"),
        Binding("C", "pick_categories", "Categories"),
        Binding("R", "refresh_state", "Re-read the synth"),
        Binding("f", "toggle_favorite", "Favourite"),
        Binding("v", "cycle_favorites", "Favourites view"),
        Binding("t", "edit_tags", "Tags"),
        Binding("n", "edit_note", "Note"),
        Binding("asterisk", "edit_rating", "Rating"),
        Binding("V", "rating_filter", "Rating filter"),
        Binding("z", "undo", "Undo"),
        Binding("Z", "undo_all", "Undo all"),
        Binding("slash", "search", "Search"),
        Binding("r", "read_names", "Read names"),
        Binding("s", "scan_bank", "Scan bank"),
        # `S` is the shift of `s`: the whole device rather than this bank.
        # `R` is already "re-read the synth", so the rebuild takes a letter
        # that is free and reads as what it does.
        Binding("S", "scan_device", "Scan device"),
        Binding("D", "rebuild_catalog", "Discard & rebuild"),
        Binding("x", "probe_srx", "Probe SRX"),
        Binding("m", "multi_setup", "Multi-mode setup"),
        # `m` was already multi-mode setup, so the shift pair is this one --
        # the same convention as C for categories and W for the store screen.
        Binding("M", "set_mode", "Sound mode"),
        Binding("i", "device_info", "Device"),
        Binding("L", "open_library", "Library"),
        Binding("question_mark", "help", "Help"),
        Binding("tab", "switch_pane", "Switch pane"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(
        self,
        bridge,
        *,
        favorites,
        catalog=None,
        channel: int = 0,
        backup_dir: Optional[str] = None,
        config_path: Optional[str] = None,
        live_names_path: Optional[str] = None,
        read_banks_at_startup: bool = True,
        demo: bool = False,
        offer_scan: bool = False,
        library_path: Optional[str] = None,
        library_store: Any = None,
        favorites_explicit: bool = True,
    ) -> None:
        super().__init__()
        self.bridge = bridge
        #: Where the send channel is remembered between runs. Injected, and
        #: None in tests, so a test cannot write a config into the working
        #: directory -- the same reason backup_dir is injected.
        self._config_path = config_path
        #: Where names read off the synth are kept between runs. Injected for
        #: the same reason: a test that exercises a bank read must not write
        #: into the real data directory.
        self._live_names_path = live_names_path
        #: Whether to re-read the writable banks when the window opens.
        #: Injectable for the same reason `backup_dir` is: a test that mounts
        #: the app would otherwise start a background read that overwrites
        #: the catalog it was handed and writes the result into the real
        #: data directory.
        self._read_banks_at_startup = read_banks_at_startup
        #: Whether this is the demo synth. It invents its names, so a scan
        #: of it is meaningless and must never write the real catalog.
        self._demo = demo
        #: Whether to offer a scan when there is no catalog at all. Off by
        #: default so a test never gets a modal it did not ask for.
        self._offer_scan = offer_scan
        #: Raised by the scan modal's Cancel, checked between banks.
        self._scan_cancel = threading.Event()
        #: Whether the empty-catalog offer was answered "don't ask again".
        #: Loaded from config below; remembered so a restart does not ask.
        self._scan_offer_dismissed = False
        #: Where the generated catalog lives, if this run has a file for it.
        #: `main()` stows the resolved path here rather than passing it
        #: through the constructor, whose shape the tests share and whose
        #: fixtures hand over a `Catalog` object with no file behind it. None
        #: means a rebuild's names live only for this session.
        self._catalog_path: Optional[str] = None
        #: The sysex library: an injected store is borrowed and never
        #: closed here; one this app opens is owned and closed at exit.
        self._library_store = library_store
        self._library_path = library_path
        self._library_owned = False
        self._library_shut = False
        self._library_screen: Optional[XvLibraryScreen] = None
        self._library_source: Optional[StagedCaptureSource] = None
        self._library_selection: Optional[Tuple[banks.Slot, ...]] = None
        #: The preview arm and its adapter, both created per opening and
        #: discarded on close so an arm cannot outlive its screen.
        self._library_gate: Optional[PreviewGate] = None
        self._library_previewer: Optional[XvLibraryPreviewer] = None
        #: Whether the favourites store was named explicitly. A demo run
        #: with only the default store must not copy real annotations.
        self._favorites_explicit = favorites_explicit
        self._library_token: Optional[object] = None
        self._capture_cancels: set = set()
        self.favorites = favorites
        #: Where performance backups are written. Injected rather than
        #: looked up inside the worker so that tests -- which exercise the
        #: destructive store -- cannot write into the real data directory.
        #: They did, once, and left files in it.
        self._backup_dir = backup_dir
        self.catalog = catalog if catalog is not None else cat.empty()
        self.channel = channel
        #: Every bridge call is taken under this, and shutdown waits on it --
        #: see :func:`_close_when_idle`. A worker mid-request that has its
        #: port closed underneath it leaves the synth composing a reply for
        #: nobody, which is how the sibling projects wedged their hardware.
        self._bridge_lock = threading.RLock()
        self._bank_ids: List[str] = banks.bank_ids()
        self._current_bank: str = self._bank_ids[0]
        self._current_slots: List[banks.Slot] = []
        #: Set while we are repopulating a table, so the row-highlight
        #: handler does not react to our own writes.
        self._filling = False
        self._busy = False
        #: Set by :func:`_close_when_idle` before it starts waiting, so a
        #: long background read can give up instead of holding shutdown for
        #: its whole length. The bridge lock already makes closing safe; this
        #: only makes it quick.
        self._closing = False
        self.last_status = ""
        self.last_status_refused = False
        #: Undo log, oldest first, in-memory only. Favourites are the only
        #: thing written today, so an entry is a slot and the value before
        #: and after; `z`/`Z` replay it backwards.
        self._changes: List[_Change] = []
        #: Which of VIEW_CYCLE the slot pane is showing.
        self.view_mode = VIEW_ALL
        #: Category codes to narrow to; empty means no narrowing. Applied on
        #: top of the favourites view rather than instead of it, so "soft
        #: pads I have favourited" is one filter over another.
        self.categories: set = set()
        #: The rating filter, or ``None``. Same stacking as the categories:
        #: over the favourites view and over them, not instead of them.
        self.rating_filter: Optional[RatingFilter] = None
        #: The MIDI channel the browser sends on, 0-based. Set from the
        #: synth's own Patch Receive Channel once that has been read --
        #: until then it is whatever was configured, and the UI says so.
        self.target_channel = channel
        #: Whether the channel came from config (not default). If True, we
        #: don't overwrite it with the device's Patch Receive Channel.
        self._channel_from_config = channel != 0
        self.channel_is_from_device = False
        #: The currently open MultiScreen, if any. Used by the refresh callback.
        self._multi_screen: Optional[MultiScreen] = None
        #: Saved search options (names, tags, notes). Defaults to all on.
        self._search_options: Dict[str, bool] = {
            "names": True,
            "tags": True,
            "notes": True,
        }

        # Load persisted UI state (bank position, slot cursor, view mode, categories)
        if self._config_path is not None:
            ui_state = load_ui_state(self._config_path)
            if "bank_index" in ui_state:
                idx = ui_state["bank_index"]
                if 0 <= idx < len(self._bank_ids):
                    self._current_bank = self._bank_ids[idx]
                    self._saved_bank_index = idx
            if "slot_cursor" in ui_state:
                self._saved_slot_cursor = ui_state["slot_cursor"]
            else:
                self._saved_slot_cursor = None
            if "view_mode" in ui_state:
                vm = ui_state["view_mode"]
                if vm in VIEW_CYCLE:
                    self.view_mode = vm
            if "categories" in ui_state:
                self.categories = set(ui_state["categories"])
            if "rating_stars" in ui_state:
                self.rating_filter = RatingFilter(
                    stars=ui_state["rating_stars"],
                    at_least=bool(ui_state.get("rating_at_least", False)),
                )
            if "scan_offer_dismissed" in ui_state:
                self._scan_offer_dismissed = bool(ui_state["scan_offer_dismissed"])
        else:
            self._saved_slot_cursor = None

    # --- layout -------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        with Horizontal(id="panes"):
            with Vertical(id="banks"):
                yield DataTable(id="bank-table", cursor_type="row")
            with Vertical(id="slots"):
                yield DataTable(id="slot-table", cursor_type="row")
        yield Static("", id="detail")
        yield Static("", id="status")
        yield KeyHints(KEY_HINTS, id="hints")

    def on_mount(self) -> None:
        self.title = "rxved"
        self.sub_title = getattr(self.bridge, "description", "")

        # Keyed columns, because a favourite toggle changes exactly two
        # cells and rebuilding a table to change a cell is what caused the
        # cursor to jump -- see _mark_favorite and on_data_table_row_highlighted.
        bank_table = self.query_one("#bank-table", DataTable)
        for label, key in (
            ("bank", "bank"),
            ("kind", "kind"),
            ("n", "n"),
            ("fav", "fav"),
        ):
            bank_table.add_column(label, key=key)
        self._fill_banks()

        # Restore bank table cursor position from saved state
        saved_bank_index = getattr(self, "_saved_bank_index", 0)
        if 0 <= saved_bank_index < len(self._bank_ids):
            bank_table.move_cursor(row=saved_bank_index)

        slot_table = self.query_one("#slot-table", DataTable)
        # PC, LSB, MSB -- least significant first. Not the order the
        # manual's tables print, but the order a sequencer's MIDI track
        # asks for the three, which is where these numbers get typed.
        # The favourite marker leads the row rather than trailing it, and
        # is a heart rather than an asterisk. Leading, because it is a
        # gutter mark the eye runs down; a heart, because an asterisk
        # already means "this name disagrees with the catalog" two columns
        # over, and one glyph should not mean two things in one table.
        # The rating column is pinned to five rather than fitted to its
        # content: fitted, it is five wide in a bank you have rated and one
        # wide in a bank you have not, so the same column changes shape
        # depending on data that has nothing to do with it -- and the row
        # you just rated would jump sideways as it appeared.
        for label, key, width in (
            ("♥", "fav", None),
            ("#", "num", None),
            ("name", "name", None),
            ("★", "rating", 5),
            ("PC", "pc", None),
            ("LSB", "lsb", None),
            ("MSB", "msb", None),
            ("cat", "cat", None),
        ):
            slot_table.add_column(label, key=key, width=width)
        # Use saved slot cursor on first fill
        saved_cursor = getattr(self, "_saved_slot_cursor", 0)
        self._fill_slots(self._current_bank, cursor=saved_cursor or 0)
        self._saved_slot_cursor = None  # Only use once

        bank_table.focus()

        # Re-apply slot cursor after bank table gets focus -- focus changes
        # can reset the visual cursor, so we re-apply it once the dust settles.
        if saved_cursor:
            # Use a timer with a small delay to ensure focus changes have settled
            self.set_timer(0.1, lambda: self._restore_slot_cursor(saved_cursor))
        self._read_channels_worker()
        self._read_user_bank_at_startup()
        if not self.catalog:
            self.notify_status(
                "no name catalog -- numbers only. Build one with "
                "tools/extract_catalog.py, or press r/s to read names off "
                "the synth."
            )
        else:
            self.notify_status(
                f"{len(self.catalog)} names from {self.catalog.source or 'catalog'}"
            )

        if self._offer_scan:
            # Deferred: the first status line should be readable before a
            # modal lands on top of it.
            self.set_timer(0.6, self._maybe_offer_scan)

    @work(thread=True)
    def _read_channels_worker(self) -> None:
        """Learn the synth's mode, channels and per-part state, at startup.

        Silent -- nothing is selected. Worth doing eagerly because until it
        is known, rxved cannot say what a Bank Select on any given channel
        would even hit: in Patch mode only one channel selects anything, and
        in Performance mode it depends which part listens where.
        """
        try:
            with self._bridge_lock:
                state = self.bridge.read_state()
        except _BRIDGE_ERRORS as exc:
            self.call_from_thread(
                self.notify_status,
                f"could not read the synth's state ({exc}); sending on "
                f"channel {self.target_channel + 1}, which may hit nothing",
                refused=True,
            )
            return
        self.call_from_thread(self._adopt_state, state, True)

    #: The writable banks, and the only ones worth re-reading at startup.
    #:
    #: USER is here because it is the bank that is *about* to be wrong. The
    #: printed list says what the factory shipped; anything the user has
    #: saved into says something else, and nothing else in the program can
    #: tell the difference -- only the instrument can. The other two are
    #: cheap (about a second each) and just as authoritatively the user's
    #: own, so there is no reason to leave them stale.
    STARTUP_BANKS = ("USER", "R-USER", "P-USER")

    def _read_user_bank_at_startup(self) -> None:
        """Re-read the writable banks in the background, once, quietly.

        Runs off the main thread and never asks, because it selects nothing:
        `read_user_bank` is RQ1/DT1 against addresses in the parameter map,
        so the instrument is not touched and keeps playing whatever it was
        playing. About three seconds for all three banks, against a bridge
        the user may be about to press a key on -- hence the background, and
        hence sharing `_busy` with everything else so the two cannot overlap.

        Whatever was read last time is already on screen by the time this
        runs, so this only ever *corrects* the display. If it fails, the
        stored names stand and there is nothing to undo.
        """
        if not self._read_banks_at_startup or not hasattr(
            self.bridge, "read_user_bank"
        ):
            return
        self._busy = True
        self._startup_read_worker()

    @work(thread=True)
    def _startup_read_worker(self) -> None:
        for bank_id in self.STARTUP_BANKS:
            if self._closing:
                self.call_from_thread(self._end_busy)
                return

            def progress(done: int, total: int, _bank=bank_id) -> None:
                self.call_from_thread(
                    self.notify_progress, f"reading {_bank} names: {done}/{total}"
                )

            try:
                with self._bridge_lock:
                    names = self.bridge.read_user_bank(bank_id, on_progress=progress)
            except _BRIDGE_ERRORS as exc:
                self.call_from_thread(
                    self.notify_status,
                    f"could not read {bank_id} names ({exc}); keeping the "
                    f"ones read last time",
                    refused=True,
                )
                continue
            self.call_from_thread(self._apply_names_quiet, bank_id, names)
        self.call_from_thread(self._end_busy)

    def _save_live_names(self, bank_id: str, names: Dict[int, str]) -> None:
        """Persist one bank's hardware-read names, if we have somewhere to.

        `live_names_path` is resolved by `main()` and injected, rather than
        defaulted here, for the reason `backup_dir` is: a path this class
        looks up for itself is a path a test can write to by accident. Two
        tests in tests/test_legend.py build an app without one, and did --
        writing DemoBridge's invented patch names into the real data
        directory. None meaning "do not persist" makes that impossible.
        """
        if not self._live_names_path:
            return
        livenames.save(
            {livenames.key(bank_id, n): name for n, name in names.items()},
            self._live_names_path,
        )

    def _end_busy(self) -> None:
        self._busy = False
        self._refresh_current_bank()

    def _apply_names_quiet(self, bank_id: str, names: Dict[int, str]) -> None:
        """`_apply_names` without the status line.

        The startup read is not something the user asked for and three
        banks' worth of "read 128 names from USER" would bury the message
        they are actually waiting for. It reports nothing on success; a
        failure still speaks, because silently showing yesterday's names
        for a bank that has since changed is the bug this whole thing
        exists to fix.
        """
        for number, name in names.items():
            self.catalog.set_live_name(bank_id, number, name)
        self._save_live_names(bank_id, names)
        self.favorites.refresh_names(lambda b, n: self.catalog.live_name(b, n))

    def _adopt_state(self, state, move_cursor: bool = False) -> None:
        """Take a freshly read DeviceState and redraw what depends on it."""
        if (
            move_cursor
            and not self.channel_is_from_device
            and not self._channel_from_config
        ):
            # Start where the synth is actually listening rather than on
            # channel 1 by assumption. But don't override a channel loaded
            # from config (non-default).
            self.target_channel = state.channels.patch_receive
            self.channel_is_from_device = True
        self._update_detail(self.query_one("#slot-table", DataTable).cursor_row)
        self.notify_status(f"read back from the synth — {state.setup.mode_name} mode")

    # --- filling the tables -------------------------------------------------

    def _fill_banks(self) -> None:
        table = self.query_one("#bank-table", DataTable)
        self._filling = True
        try:
            table.clear()
            for bank_id in self._bank_ids:
                entry = banks.bank(bank_id)
                marked = len(self.favorites.keys_for_bank(bank_id))
                table.add_row(
                    bank_id,
                    _KIND_LABEL[entry.kind],
                    str(entry.count),
                    str(marked) if marked else "",
                    key=bank_id,
                )
        finally:
            self._filling = False

    def _visible_slots(self, bank_id: str) -> List[banks.Slot]:
        """The rows the right-hand pane should show, for the current view.

        In the all-favourites view this spans banks, so the caller cannot
        assume every slot belongs to ``bank_id`` -- which is why row keys are
        ``slot.key`` (``PST-B:029``) rather than the slot number. Two banks
        can both hold a slot 29, and a duplicate row key is a silent
        corruption in a DataTable.
        """
        if self.view_mode == VIEW_ALL:
            rows = banks.slots(bank_id)
        elif self.view_mode == VIEW_BANK_FAVOURITES:
            marked = self.favorites.keys_for_bank(bank_id)
            rows = [s for s in banks.slots(bank_id) if s.number in marked]
        else:
            rows = []
            for favourite in self.favorites.all(order="bank"):
                try:
                    rows.append(banks.slot(favourite.bank_id, favourite.number))
                except LookupError:
                    # A favourite for a bank this build no longer defines.
                    # Skipped rather than crashing the view.
                    continue
            # In the bank pane's order, not the store's alphabetical one.
            # `order="bank"` is `ORDER BY bank_id`, and U sorts after P, so a
            # USER favourite lands below every PST- favourite -- while the pane
            # the bank came from puts USER first because it is the bank you
            # actually work in. Two halves of one screen disagreeing about
            # which bank comes first reads as a bug in one of them, and the
            # user cannot tell which.
            position = {bank_id: index for index, bank_id in enumerate(self._bank_ids)}
            unseen = len(position)
            rows.sort(key=lambda s: (position.get(s.bank_id, unseen), s.number))
        return self._by_rating(self._by_category(rows))

    def _by_rating(self, rows: List[banks.Slot]) -> List[banks.Slot]:
        """Narrow to the rating filter. A no-op when there is none.

        Last of the three, and over all of them: a rating filter applied only
        to the favourites views would be a different filter depending on
        which view is showing, which is how a keypress ends up doing
        something you cannot predict.
        """
        if self.rating_filter is None:
            return rows
        everything = self.favorites.all()
        ratings = {fav.key: fav.rating for fav in everything}
        return [s for s in rows if self.rating_filter.matches(ratings.get(s.key, 0))]

    def _still_shown(self, slot: banks.Slot) -> bool:
        """Whether a slot would survive all three filters right now.

        A row that has stopped matching has to leave the table, and until now
        the only condition that made one leave was un-favouriting *inside a
        favourites view*. A rating filter makes rows leave from the all-slots
        view too -- un-favourite a rated slot there and its rating goes with
        it -- so the question is asked of the same ``_visible_slots`` that
        builds the table, rather than of each caller guessing which of the
        three filters it had just changed.

        It costs one ``_visible_slots`` run -- a bank of rows and a couple of
        queries -- which is what a rebuild already costs, minus the redraw.
        """
        return any(s.key == slot.key for s in self._visible_slots(slot.bank_id))

    def _by_category(self, rows: List[banks.Slot]) -> List[banks.Slot]:
        """Narrow to the selected categories. A no-op when none are chosen."""
        if not self.categories:
            return rows
        return [
            s
            for s in rows
            if self.catalog.category(s.bank_id, s.number) in self.categories
        ]

    def _fill_slots(self, bank_id: str, *, cursor: int = 0) -> None:
        """Rebuild the slot table. Only for when every row changes.

        A change to one cell goes through :meth:`DataTable.update_cell`
        instead: ``clear()`` resets the cursor and *posts* a RowHighlighted,
        which is delivered after this method has returned.
        """
        table = self.query_one("#slot-table", DataTable)
        entry = banks.bank(bank_id)
        self._current_bank = bank_id
        self._current_slots = self._visible_slots(bank_id)
        across_banks = self.view_mode == VIEW_ALL_FAVOURITES
        # One query for both the heart set and the ratings, rather than a
        # `keys()` and a `get()` per row: a bank is over a hundred rows
        # redrawn on every cursor move, and the store is behind a lock.
        everything = self.favorites.all()
        favorited = {fav.key for fav in everything}
        ratings = {fav.key: fav.rating for fav in everything}
        # When nothing in this bank agrees with the printed list any more --
        # the normal state of a USER bank somebody works in -- marking every
        # row tells the eye nothing. The printed name moves to the detail
        # line for the slot you are actually on.
        self._printed_void = self.catalog.printed_list_void(
            bank_id, (s.number for s in self._current_slots)
        )
        self._filling = True
        try:
            table.clear()
            for slot in self._current_slots:
                name = self.catalog.display_name(slot.bank_id, slot.number)
                if self.catalog.differs(slot.bank_id, slot.number) and not (
                    self._printed_void and not across_banks
                ):
                    # The machine and the book disagree, and *rarely*, which
                    # is what makes it worth a glance: somebody saved over
                    # this slot.
                    shown = f"[b]{name}[/b] [dim]*[/dim]"
                elif self.catalog.is_live(slot.bank_id, slot.number):
                    shown = f"[b]{name}[/b]"
                else:
                    shown = name
                catalog_entry = self.catalog.entry(slot.bank_id, slot.number)
                table.add_row(
                    "[b]♥[/b]" if slot.key in favorited else "",
                    (
                        f"{slot.bank_id} {slot.number:03d}"
                        if across_banks
                        else f"{slot.number:03d}"
                    ),
                    shown,
                    rating_cell(ratings.get(slot.key, 0)),
                    str(slot.program_change),
                    str(slot.lsb),
                    str(slot.msb),
                    (catalog_entry.category or "") if catalog_entry else "",
                    key=slot.key,
                )
        finally:
            self._filling = False
        column = table.columns.get("num")
        if column is not None:
            column.label = Text("bank / #" if across_banks else "#")
        table.refresh()
        if 0 < cursor < len(self._current_slots):
            table.move_cursor(row=cursor)
        self._update_subtitle()
        self._update_detail(table.cursor_row)

    def _restore_slot_cursor(self, cursor: int) -> None:
        """Re-apply slot cursor after focus changes have settled."""
        try:
            table = self.query_one("#slot-table", DataTable)
            if 0 <= cursor < len(self._current_slots):
                table.move_cursor(row=cursor)
        except (LookupError, ValueError, AttributeError):
            pass

    def _update_subtitle(self) -> None:
        entry = banks.bank(self._current_bank)
        shown = len(self._current_slots)
        # The denominator is the same view with the two filters lifted, which
        # is what turns "12 patches" into "12 of 128 patches" -- a count alone
        # reads as "a small bank", where a count against a larger one reads as
        # "I am looking at part of something". That distinction is the whole
        # answer to "why is this list shorter than I remember", and it is
        # asked most often after a restart, because a rating filter is
        # remembered between runs and a channel is not something you would
        # guess at three days later.
        saved_categories, saved_rating = self.categories, self.rating_filter
        self.categories, self.rating_filter = set(), None
        try:
            total = len(self._visible_slots(self._current_bank))
        finally:
            self.categories, self.rating_filter = saved_categories, saved_rating

        # "12 of 128" rather than "128 of 12": the denominator belongs with the
        # thing it counts, which is the row word, not the number.
        counted = f"{shown} of {total}" if shown != total else f"{shown}"

        if self.view_mode == VIEW_ALL:
            plural = {
                "patch": "patches",
                "rhythm": "rhythm sets",
                "performance": "performances",
            }[entry.kind]
            what = f"{entry.label} ({self._current_bank}) — {counted} {plural}"
        elif self.view_mode == VIEW_BANK_FAVOURITES:
            what = (
                f"{entry.label} ({self._current_bank}) — {counted} "
                f"favourite{'' if shown == 1 else 's'}"
            )
        else:
            what = (
                f"all favourites — {counted} "
                f"across {len({s.bank_id for s in self._current_slots})} "
                f"bank(s)"
            )
        # The filters lead rather than trailing the send channel, which is the
        # one piece of state you always want and would not think to ask about.
        # A rating filter is exceptional state -- it is the only thing that can
        # come back from a restart and quietly take rows away -- so it is first,
        # and `ch` stays last where it reads as a permanent setting.
        filters = ""
        if self.rating_filter is not None:
            filters += f"★ {self.rating_filter.label}   "
        if self.categories:
            filters += "/".join(sorted(self.categories)) + "   "
        line = f"{filters}{what}   ·   ch {self.target_channel + 1}"
        if self._changes:
            line += f"   ·   Δ{len(self._changes)}"
        self.sub_title = line

    def _update_detail(self, row: int) -> None:
        if not 0 <= row < len(self._current_slots):
            if self.view_mode != VIEW_ALL:
                where = (
                    "this bank"
                    if self.view_mode == VIEW_BANK_FAVOURITES
                    else "any bank"
                )
                self.query_one("#detail", Static).update(
                    f"[b]No favourites in {where}.[/b]\n"
                    f"Press [b]F[/b] for the next view, or go back to the "
                    f"full list and press [b]f[/b] on a slot."
                )
            else:
                self.query_one("#detail", Static).update("")
            return
        slot = self._current_slots[row]
        name = self.catalog.display_name(slot.bank_id, slot.number)
        fav = self.favorites.get(slot.bank_id, slot.number)
        header = f"[b]{slot.bank.label} {slot.number:03d}[/b]  {name}"
        printed = self.catalog.name(slot.bank_id, slot.number)
        if self.catalog.differs(slot.bank_id, slot.number) and printed:
            # The factory name, for the slot you are on rather than on all
            # 128 rows at once. On a bank nobody has saved into, the
            # printed list still describes the machine and this is the only
            # place it is shown.
            header += f"   [dim]factory: {printed}[/dim]"
        lines = [
            header,
            f"Program Change [b]{slot.program_change}[/b] "
            f"[dim](wire, 0-based; the display shows "
            f"{slot.number})[/dim]   "
            f"Bank Select LSB [b]{slot.lsb}[/b] (CC#32)   "
            f"MSB [b]{slot.msb}[/b] (CC#0)",
        ]
        state = getattr(self.bridge, "state", None)
        if state is not None:
            lines.append(
                f"[b]{state.setup.mode_name}[/b] mode  ·  sending on ch "
                f"[b]{self.target_channel + 1}[/b]  ·  "
                f"{state.describes_short(self.target_channel)}"
            )
        else:
            lines.append(
                f"send on ch [b]{self.target_channel + 1}[/b] "
                f"[dim](synth state not read)[/dim]"
            )
        if fav is not None:
            bits = ["favourite"]
            if fav.rating:
                bits.append("*" * fav.rating)
            if fav.tags:
                bits.append(f"tags: {fav.tags}")
            if fav.note:
                bits.append(fav.note)
            lines.append("[b]" + "  |  ".join(bits) + "[/b]")
        self.query_one("#detail", Static).update("\n".join(lines))

    def action_set_mode(self) -> None:
        """Set the machine's Sound Mode: PATCH, PERFORM, GM1, GM2, GS.

        The only write in rxved that does not go to Temporary Performance, so
        the modes that initialise the sound generator are confirmed before
        anything is sent -- CLAUDE.md's arm-then-fire rule, and GM settings
        have no user memory to come back to.
        """
        options = [(value, name) for value, name in SOUND_MODES.items()]
        self.push_screen(
            ChoiceScreen("Sound mode", options, self._mode_as_read()),
            self._mode_picked,
        )

    def _mode_as_read(self):
        """The sound mode as last read, or ``None`` if the synth is quiet.

        Not named ``_current_mode``: that name is a string on this class
        already, the mode the *browser* shows.
        """
        state = getattr(self.bridge, "state", None)
        return state.setup.mode if state is not None else None

    def _mode_picked(self, value) -> None:
        if value is None:
            return
        if value in INITIALISING_SOUND_MODES:
            self.push_screen(
                ConfirmScreen(
                    f"Switch to {SOUND_MODES[value]}?\n\n"
                    "GM and GS initialise the sound generator, and their "
                    "settings are not stored in user memory -- a power cycle "
                    "will not bring back what is there now."
                ),
                lambda ok: self._write_sound_mode(value) if ok else None,
            )
            return
        self._write_sound_mode(value)

    def _write_sound_mode(self, mode: int) -> None:
        if self._busy:
            self.notify_status("busy", refused=True)
            return
        # Set on the main thread, for the reason every other write says: a
        # @work(thread=True) method returns at once.
        self._busy = True
        self._set_mode_worker(mode)

    @work(thread=True)
    def _set_mode_worker(self, mode: int) -> None:
        """**MIDI only.** Write the mode, then re-read the whole state.

        A mode change makes every part parameter mean something different,
        so the cached state is wrong the moment the byte lands.
        """
        try:
            with self._bridge_lock:
                landed = self.bridge.write_sound_mode(mode)
                state = self.bridge.read_state(with_parts=True)
        except _BRIDGE_ERRORS as exc:
            self.call_from_thread(self.notify_status, f"mode: {exc}", refused=True)
            return
        finally:
            self._busy = False
        self.call_from_thread(self._adopt_state, state)
        if landed != mode:
            self.call_from_thread(
                self.notify_status,
                f"asked for {SOUND_MODES[mode]}, synth reports "
                f"{SOUND_MODES.get(landed, landed)}",
                refused=True,
            )
        else:
            self.call_from_thread(
                self.notify_status, f"sound mode set to {SOUND_MODES[landed]}"
            )

    # --- events -------------------------------------------------------------

    def on_data_table_row_selected(self, event) -> None:
        """Enter on a slot row selects it on the synth.

        Handled as the table's own event rather than as an App-level Enter
        binding. A focused DataTable consumes Enter for row selection, so a
        plain binding never fires; a `priority` binding does fire, but also
        fires over any modal screen that is open, which is worse.
        """
        if event.data_table.id == "slot-table":
            self.action_select_slot()

    def on_data_table_row_highlighted(self, event) -> None:
        if self._filling:
            return
        if event.data_table.id == "bank-table":
            row = event.cursor_row
            if 0 <= row < len(self._bank_ids):
                bank_id = self._bank_ids[row]
                # Idempotent on purpose. `_filling` cannot guard this -- the
                # message is delivered after the flag is cleared -- so the
                # handler has to be safe to receive for the bank it is
                # already showing.
                if self.view_mode == VIEW_ALL_FAVOURITES:
                    # The right pane is the union across banks; letting the
                    # bank cursor silently replace it would make the view
                    # impossible to hold still while scrolling the left pane.
                    self._current_bank = bank_id
                    return
                if bank_id != self._current_bank:
                    self._fill_slots(bank_id)
                    self._save_ui_state(bank_index=row)
        elif event.data_table.id == "slot-table":
            self._update_detail(event.cursor_row)
            # Only save slot cursor when the slot table is focused -- i.e. the
            # user is actively navigating. This prevents programmatic cursor
            # moves during startup (when bank table gets focus) from
            # overwriting the saved position.
            if self._focused_table().id == "slot-table":
                self._save_ui_state(slot_cursor=event.cursor_row)

    # --- status -------------------------------------------------------------

    def notify_status(self, message: str, *, refused: bool = False) -> None:
        #: The last thing said to the user. Kept as an attribute as well as
        #: rendered, because a Static's text is not reliably readable back
        #: out of the widget across Textual versions, and the status line is
        #: where every refusal explains itself -- it needs to be assertable.
        self.last_status = message
        self.last_status_refused = refused
        widget = self.query_one("#status", Static)
        widget.update(message)
        widget.set_class(refused, "refused")

    def notify_progress(self, message: str) -> None:
        """Report a background worker's running total, which is not news.

        Progress ticks are barred from overwriting a refusal. The startup
        read of the three writable banks posts one tick per patch and takes
        about three seconds against real hardware, so anything the user keyed
        in that window used to be erased milliseconds later -- `*` on a slot
        that was not a favourite came back as total silence, which is the one
        thing a refusal must never do. The tick is dropped rather than
        queued: the worker's own summary follows it and is the message that
        should be left standing.
        """
        if self.last_status_refused:
            return
        self.last_status = message
        self.query_one("#status", Static).update(message)

    def _refuse_no_favourite(self, slot: banks.Slot, key: str) -> None:
        """Why `t`, `n` and `*` did nothing, and the two keys that fix it.

        Three keys write to a favourite and only to a favourite, and they
        shared this refusal by having the same sentence pasted three times --
        which is how one of them can drift from the other two. Naming both
        the key that was pressed and the key to press next is the difference
        between "the program is broken" and "oh, it wants a favourite first".
        """
        self.notify_status(
            f"{slot} is not a favourite yet -- {key} writes to a favourite, "
            f"so press f first and {key} again",
            refused=True,
        )

    def _refuse_no_slot(self, what: str) -> None:
        """`_current_slot()` returned None, so there is nothing to act on.

        The favourites views can be empty by design, and a keypress that
        returns without a word is indistinguishable from a key that was never
        wired up at all. This is the message that keeps the two apart.
        """
        self.notify_status(
            f"nothing under the cursor to {what} -- this view has no slots; "
            f"press v to step to another view",
            refused=True,
        )

    # --- helpers ------------------------------------------------------------

    def _focused_table(self) -> DataTable:
        focused = self.focused
        if isinstance(focused, DataTable):
            return focused
        return self.query_one("#bank-table", DataTable)

    def _current_slot(self) -> Optional[banks.Slot]:
        table = self.query_one("#slot-table", DataTable)
        row = table.cursor_row
        if not 0 <= row < len(self._current_slots):
            return None
        return self._current_slots[row]

    def _refresh_current_bank(self) -> None:
        """Rebuild the slot table in place, keeping the cursor.

        Deliberately does **not** touch the bank table. Rebuilding that was
        the bug behind the cursor jumping to slot 001 on every favourite
        toggle: ``clear()`` snaps the bank cursor to row 0 and posts a
        RowHighlighted that arrives after ``_filling`` is back to False, so
        the handler faithfully loaded bank 0's slots. Nothing here changes
        the bank list's contents anyway.
        """
        table = self.query_one("#slot-table", DataTable)
        self._fill_slots(self._current_bank, cursor=table.cursor_row)

    def _relist_without(self, slot: banks.Slot, table) -> None:
        """Rebuild after a row stopped matching, holding the cursor put.

        The cursor stays at the same *position*, which is now the row that
        took the old one's place -- the same thing a mail client does when you
        delete out of a filtered list. It does not follow the row out, because
        the row is gone and there is nothing to follow.
        """
        row = table.cursor_row
        self._fill_slots(self._current_bank)
        remaining = len(self._current_slots)
        if remaining:
            table.move_cursor(row=min(row, remaining - 1))
        self._update_detail(table.cursor_row)

    def _mark_favorite(self, slot: banks.Slot, now: bool) -> None:
        """Reflect a favourite toggle, without moving the cursor."""
        slot_table = self.query_one("#slot-table", DataTable)
        marked = len(self.favorites.keys_for_bank(slot.bank_id))
        try:
            self.query_one("#bank-table", DataTable).update_cell(
                slot.bank_id, "fav", str(marked) if marked else ""
            )
        except (KeyError, ValueError, LookupError, AttributeError):
            pass

        if not now and not self._still_shown(slot):
            self._relist_without(slot, slot_table)
            return

        try:
            slot_table.update_cell(slot.key, "fav", "[b]♥[/b]" if now else "")
            # Un-favouriting blanks the rating too: the row carrying it is no
            # longer active, so the store stops reporting it and the cell
            # would otherwise show a rating on a slot with no heart. Going
            # the other way, `toggle` restores whatever the slot was carrying
            # -- the whole point of `remove` keeping the row -- so a
            # re-favourite has to read the rating back rather than assume
            # blank.
            restored = self.favorites.get(slot.bank_id, slot.number)
            slot_table.update_cell(
                slot.key,
                "rating",
                rating_cell(restored.rating if restored is not None else 0),
            )
        except (KeyError, ValueError, LookupError, AttributeError):
            # The row is gone (the bank changed under us); a full rebuild is
            # the honest fallback and costs one frame.
            self._refresh_current_bank()
        self._update_detail(slot_table.cursor_row)

    # --- actions ------------------------------------------------------------

    def action_switch_pane(self) -> None:
        if self._focused_table().id == "bank-table":
            self.query_one("#slot-table", DataTable).focus()
        else:
            self.query_one("#bank-table", DataTable).focus()

    def action_select_slot(self) -> None:
        """Select the highlighted slot on the synth. Bound to Enter only."""
        slot = self._current_slot()
        if slot is None:
            return
        self._select_worker(slot)

    @work(thread=True)
    def _select_worker(self, slot: banks.Slot) -> None:
        try:
            with self._bridge_lock:
                # A performance is selected on the Performance Control
                # Channel and nowhere else, so that one is not the user's to
                # choose. Everything else goes out on the channel they
                # picked, because in a multitimbral mode that is precisely
                # which part they are aiming at.
                used = self._channel_for(slot)
                if used is None:
                    raise RuntimeError(
                        "this synth has its Performance Control Channel set "
                        "to OFF, so performances cannot be selected over MIDI"
                    )
                self.bridge.select(slot, channel=used)
        except _BRIDGE_ERRORS as exc:
            self.call_from_thread(self.notify_status, f"select: {exc}", refused=True)
            return
        message = (
            f"selected {slot} on MIDI channel {used + 1} "
            f"(PC {slot.program_change}, LSB {slot.lsb}, MSB {slot.msb})"
        )
        state = getattr(self.bridge, "state", None)
        if state is None:
            message += "  —  synth state not read; this may have hit nothing"
        self.call_from_thread(self.notify_status, message)
        # Read back what the synth now says it is on, rather than assuming
        # the send landed: a Bank/PC aimed at a channel nothing listens on is
        # ignored in silence.
        self._refresh_channel_worker(used)

    def _channel_for(self, slot: banks.Slot):
        """Which channel this slot must go out on."""
        if slot.kind == banks.Kind.PERFORMANCE:
            channels = getattr(self.bridge, "channels", None)
            if channels is not None:
                return channels.performance_control
        return self.target_channel

    def action_toggle_favorite(self) -> None:
        slot = self._current_slot()
        if slot is None:
            self._refuse_no_slot("favourite")
            return
        name = self.catalog.display_name(slot.bank_id, slot.number)
        label = "" if name == cat.UNNAMED else name
        was = self.favorites.get(slot.bank_id, slot.number) is not None
        now = self.favorites.toggle(slot.bank_id, slot.number, name=label)
        self._record_change(
            _Change(
                "favourite", slot.bank_id, slot.number, old=was, new=now, name=label
            )
        )
        self._mark_favorite(slot, now)
        self.notify_status(
            f"{slot} {'added to' if now else 'removed from'} favourites "
            f"({len(self.favorites)} total)"
        )

    def action_edit_tags(self) -> None:
        slot = self._current_slot()
        if slot is None:
            self._refuse_no_slot("tag")
            return
        existing = self.favorites.get(slot.bank_id, slot.number)
        if existing is None:
            self._refuse_no_favourite(slot, "t")
            return

        def apply(value: Optional[str]) -> None:
            if value is None:
                return
            old = existing.tags
            self.favorites.set_tags(slot.bank_id, slot.number, value)
            self._record_change(
                _Change("tags", slot.bank_id, slot.number, old=old, new=value)
            )
            self._update_detail(self.query_one("#slot-table", DataTable).cursor_row)
            self.notify_status(f"{slot} tags set")

        self.push_screen(
            TextPromptScreen(f"Tags for {slot} (comma separated)", existing.tags),
            apply,
        )

    def action_edit_note(self) -> None:
        slot = self._current_slot()
        if slot is None:
            self._refuse_no_slot("write a note on")
            return
        existing = self.favorites.get(slot.bank_id, slot.number)
        if existing is None:
            self._refuse_no_favourite(slot, "n")
            return

        def apply(value: Optional[str]) -> None:
            if value is None:
                return
            old = existing.note
            self.favorites.set_note(slot.bank_id, slot.number, value)
            self._record_change(
                _Change("note", slot.bank_id, slot.number, old=old, new=value)
            )
            self._update_detail(self.query_one("#slot-table", DataTable).cursor_row)
            self.notify_status(f"{slot} note set")

        self.push_screen(TextPromptScreen(f"Note for {slot}", existing.note), apply)

    def action_edit_rating(self) -> None:
        """Rate the favourite under the cursor, 0 to 5.

        The one favourite field with no key until now. The CLI could set a
        rating at add time and the undo machinery reverted one, but nothing
        in the TUI could produce the change, which made the README's claim
        of "ratings, tags and notes" half true of the interface.
        """
        slot = self._current_slot()
        if slot is None:
            self._refuse_no_slot("rate")
            return
        existing = self.favorites.get(slot.bank_id, slot.number)
        if existing is None:
            self._refuse_no_favourite(slot, "*")
            return
        options = [(stars, "*" * stars or "no rating") for stars in range(6)]
        self.push_screen(
            ChoiceScreen(f"Rating for {slot}", options, existing.rating),
            lambda value: self._apply_rating(slot, existing, value),
        )

    def _apply_rating(self, slot, existing, value) -> None:
        if value is None:
            return
        old = existing.rating
        self.favorites.set_rating(slot.bank_id, slot.number, value)
        self._record_change(
            _Change("rating", slot.bank_id, slot.number, old=old, new=value)
        )
        table = self.query_one("#slot-table", DataTable)
        # Rating can take the row *out* of the filtered list: rate a 3-star
        # down to nothing under a ">= 2" filter and it no longer belongs
        # there. The cell is updated in place while it does -- `clear()`
        # resets the cursor and posts a RowHighlighted, which is the jump `f`
        # avoids for the same reason -- and the table is rebuilt when it does
        # not, because a row the filter does not describe is worse than a
        # stale cell: it is the row that makes the list a lie.
        if not self._still_shown(slot):
            self._relist_without(slot, table)
            self._update_subtitle()
            self.notify_status(
                f"{slot} rated {value} — no longer matches the filter"
                if value
                else f"{slot} rating cleared — no longer matches the filter"
            )
            return
        try:
            table.update_cell(slot.key, "rating", rating_cell(value))
        except (KeyError, ValueError, LookupError, AttributeError):
            # The row is gone (the bank changed under us); a full rebuild is
            # the honest fallback and costs one frame.
            self._refresh_current_bank()
        self._update_detail(table.cursor_row)
        self.notify_status(
            f"{slot} rated {value}" if value else f"{slot} rating cleared"
        )

    # --- undo ---------------------------------------------------------------

    def _record_change(self, change: _Change) -> None:
        """Append one change to the undo log and show the pending count."""
        self._changes.append(change)
        self._update_subtitle()

    def action_undo(self) -> None:
        self._undo(1)

    def action_undo_all(self) -> None:
        self._undo(len(self._changes))

    def _undo(self, count: int) -> None:
        """Reverse the last ``count`` changes, newest first.

        In-memory and unbounded, like the sibling editors: there is nothing
        here worth surviving a restart, and a cap would only ever be hit by
        the person who wants it least.
        """
        if not self._changes:
            self.notify_status("nothing to undo")
            return
        reverted: List[_Change] = []
        for _ in range(min(count, len(self._changes))):
            change = self._changes[-1]
            try:
                self._apply_undo(change)
            except Exception as exc:
                # Popped only after the write succeeded, so a failure part-way
                # leaves the log describing what is still applied -- the same
                # rule the sibling editors' undo follows.
                self.notify_status(f"undo failed: {exc}", refused=True)
                break
            self._changes.pop()
            reverted.append(change)
        if not reverted:
            return
        self._refresh_after_undo(reverted)
        self._update_subtitle()
        if len(reverted) == 1:
            change = reverted[0]
            left = f" — Δ{len(self._changes)} left" if self._changes else ""
            self.notify_status(f"undid {change.label} on {change.key}{left}")
        else:
            self.notify_status(f"undid {len(reverted)} change(s)")

    def _apply_undo(self, change: _Change) -> None:
        """Reverse one recorded change in the favourites store."""
        if change.kind == "favourite":
            # toggle is its own inverse: it flips the active flag and restores
            # whatever annotations the row was carrying.
            self.favorites.toggle(change.bank_id, change.number, name=change.name)
        elif change.kind == "tags":
            self.favorites.set_tags(change.bank_id, change.number, str(change.old))
        elif change.kind == "note":
            self.favorites.set_note(change.bank_id, change.number, str(change.old))
        elif change.kind == "rating":
            self.favorites.set_rating(change.bank_id, change.number, int(change.old))
        else:
            raise ValueError(f"unknown change kind {change.kind!r}")

    def _refresh_after_undo(self, reverted: List[_Change]) -> None:
        """Repaint what an undo touched: the slot table, bank counts, detail."""
        bank_table = self.query_one("#bank-table", DataTable)
        for bank_id in {c.bank_id for c in reverted if c.kind == "favourite"}:
            marked = len(self.favorites.keys_for_bank(bank_id))
            try:
                bank_table.update_cell(bank_id, "fav", str(marked) if marked else "")
            except (KeyError, ValueError, LookupError, AttributeError):
                pass
        self._refresh_current_bank()
        self._update_detail(self.query_one("#slot-table", DataTable).cursor_row)

    def action_cycle_favorites(self) -> None:
        """Step: all slots -> this bank's favourites -> every favourite.

        A filter over the real table rather than a read-only list, so a
        favourite can be played, re-tagged or un-favourited straight from it.

        **Always exactly three steps**, even when a view would come up empty.
        An earlier version skipped empty views to be helpful, which made one
        keypress land somewhere different depending on what happened to be
        favourited -- a key whose behaviour you cannot predict is worse than
        an empty list that explains itself.
        """
        index = VIEW_CYCLE.index(self.view_mode)
        self.view_mode = VIEW_CYCLE[(index + 1) % len(VIEW_CYCLE)]
        self._fill_slots(self._current_bank)
        self._save_ui_state(view_mode=self.view_mode)
        self.query_one("#slot-table", DataTable).focus()
        shown = len(self._current_slots)
        if self.view_mode == VIEW_ALL:
            self.notify_status("showing all slots")
        elif not shown:
            where = (
                "this bank" if self.view_mode == VIEW_BANK_FAVOURITES else "any bank"
            )
            self.notify_status(
                f"no favourites in {where} yet — press f on a slot to add "
                f"one, or F again for the next view"
            )
        else:
            self.notify_status(
                f"showing {VIEW_LABEL[self.view_mode]} — {shown} row(s); "
                f"enter still selects, f un-favourites"
            )

    def action_rating_filter(self) -> None:
        """Narrow the list by rating, exactly or at least.

        The shift pair of `*`, and it narrows rather than writes, which is
        the same distinction `C` and `c` draw. Offered with no counts, unlike
        the category picker: six thresholds is not thirty-eight categories,
        and every one of them is a question worth asking.
        """

        def apply(chosen) -> None:
            # Escape comes back as the filter unchanged, so "nothing changed"
            # and "cleared" are different answers and only one rebuilds.
            if chosen == self.rating_filter:
                return
            self.rating_filter = chosen
            self._fill_slots(self._current_bank)
            self.query_one("#slot-table", DataTable).focus()
            shown = len(self._current_slots)
            if chosen is None:
                self.notify_status(f"rating filter cleared — {shown} rows")
            else:
                self.notify_status(f"{chosen.label} — {shown} rows")
            self._save_ui_state(
                rating_stars=None if chosen is None else chosen.stars,
                rating_at_least=None if chosen is None else chosen.at_least,
            )

        self.push_screen(RatingFilterScreen(self.rating_filter), apply)

    def action_pick_categories(self) -> None:
        """Narrow the current list by category. Stacks on the current view."""
        # Offered over the *unfiltered* rows of the current view, so the
        # picker still lists a category after you have filtered it away --
        # otherwise the only way back would be to clear the filter blind.
        saved, self.categories = self.categories, set()
        try:
            rows = self._visible_slots(self._current_bank)
        finally:
            self.categories = saved
        counts = self.catalog.categories_in([(s.bank_id, s.number) for s in rows])
        if not counts:
            self.notify_status("nothing to categorise here", refused=True)
            return

        def apply(chosen) -> None:
            if chosen is None:
                return
            self.categories = set(chosen)
            self._fill_slots(self._current_bank)
            self.query_one("#slot-table", DataTable).focus()
            shown = len(self._current_slots)
            if not self.categories:
                self.notify_status(f"category filter cleared — {shown} rows")
            else:
                self.notify_status(
                    f"{'/'.join(sorted(self.categories))} — {shown} of {len(rows)} rows"
                )
            self._save_ui_state(categories=list(self.categories))

        self.push_screen(CategoryScreen(counts, self.categories), apply)

    def action_search(self) -> None:
        """Prompt for search term with checkboxes for what to search in."""
        opts = self._search_options

        def run(result: Optional[Tuple[str, Dict[str, bool]]]) -> None:
            if result is None:
                return
            needle, options = result
            # Remember the options for next time
            self._search_options = options
            self._perform_search(needle, options)

        self.push_screen(
            SearchScreen(
                search_names=opts.get("names", True),
                search_tags=opts.get("tags", True),
                search_notes=opts.get("notes", True),
            ),
            run,
        )

    def _perform_search(self, needle: str, options: Dict[str, bool]) -> None:
        """Run the search with the given options and show results."""
        hits: List[Tuple[str, int, str]] = []
        search_names = options.get("names", False)
        search_tags = options.get("tags", False)
        search_notes = options.get("notes", False)

        # Search catalog names if requested
        if search_names:
            hits.extend(self.catalog.search(needle))

        # Search favorites if requested
        if search_tags or search_notes:
            fav_hits = self.favorites.search(needle)
            # Filter by what the user selected
            for fav in fav_hits:
                match = False
                if search_tags and fav.tags and needle.lower() in fav.tags.lower():
                    match = True
                if search_notes and fav.note and needle.lower() in fav.note.lower():
                    match = True
                if match:
                    hits.append((fav.bank_id, fav.number, fav.name))

        # Deduplicate by (bank_id, number)
        seen = set()
        unique_hits = []
        for bank_id, number, name in hits:
            key = (bank_id, number)
            if key not in seen:
                seen.add(key)
                unique_hits.append((bank_id, number, name))

        if not unique_hits:
            self.notify_status(f"nothing matching {needle!r}")
            return

        unique_hits.sort(key=lambda row: (row[0], row[1]))
        lines = [f"{len(unique_hits)} match(es) for {needle!r}", ""]
        for bank_id, number, name in unique_hits[:400]:
            try:
                slot = banks.slot(bank_id, number)
                wire = (
                    f"PC {slot.program_change:>3}  LSB {slot.lsb:>3}  MSB {slot.msb:>3}"
                )
            except LookupError:
                wire = ""
            lines.append(f"{bank_id:<10} {number:03d}  {name:<14} {wire}")
        if len(unique_hits) > 400:
            lines.append(f"... and {len(unique_hits) - 400} more")
        self.push_screen(ReportScreen(f"Search: {needle}", "\n".join(lines)))

    def action_read_names(self) -> None:
        """Read the highlighted bank's names off the synth, if it has an address.

        Genuinely read-only -- nothing is selected and the instrument keeps
        playing whatever it was playing -- so unlike scan it needs no
        confirmation.

        Named ``read_names`` because that is what the family calls this key:
        ``r`` means *re-read from the device*, and it was bound to
        ``read_bank`` here, which said the same thing in a way no other tool
        in the family used.
        """
        bank_id = self._current_bank
        if bank_id not in ("USER", "P-USER", "R-USER"):
            self.notify_status(
                f"{bank_id} is ROM or expansion and has no address in the "
                f"parameter map -- press s to scan it by selection instead "
                f"(that plays the synth)",
                refused=True,
            )
            return
        if self._busy:
            self.notify_status("already talking to the synth", refused=True)
            return
        # Set on the main thread, not in the worker. A
        # @work(thread=True) method returns at once and would set the
        # flag on its own thread, so two quick presses both passed the
        # check above before either worker ran -- two of whatever the
        # worker does, from one intent.
        self._busy = True
        self._read_bank_worker(bank_id)

    @work(thread=True)
    def _read_bank_worker(self, bank_id: str) -> None:
        try:

            def progress(done: int, total: int) -> None:
                self.call_from_thread(
                    self.notify_progress, f"reading {bank_id}: {done}/{total}"
                )

            with self._bridge_lock:
                names = self.bridge.read_user_bank(bank_id, on_progress=progress)
        except _BRIDGE_ERRORS as exc:
            self.call_from_thread(
                self.notify_status, f"read {bank_id}: {exc}", refused=True
            )
            return
        finally:
            self._busy = False
        self.call_from_thread(self._apply_names, bank_id, names)

    def action_scan_bank(self) -> None:
        """Learn a bank's names by selecting every slot in it. Asks first."""
        bank_id = self._current_bank
        entry = banks.bank(bank_id)
        if self._busy:
            self.notify_status("already talking to the synth", refused=True)
            return
        # Checked before the confirmation, not after: in Performance mode the
        # scan cannot work at all, and asking "play 128 notes?" first and
        # then refusing is worse than saying so up front. Observed on real
        # hardware -- the synth answered every read with the patch it was
        # already on, and every slot came back with that one name.
        state = getattr(self.bridge, "state", None)
        if state is not None and not state.setup.is_patch_mode:
            self.notify_status(
                f"the synth is in [b]{state.setup.mode_name}[/b] mode, where a "
                f"program change on the patch receive channel does not change "
                f"the patch that gets read back -- so scanning would report "
                f"the current patch's name for every one of {entry.count} "
                f"slots. Switch to PATCH mode (SYSTEM/MIDI) and press s "
                f"again. Nothing has been sent.",
                refused=True,
            )
            return
        if bank_id in ("USER", "P-USER", "R-USER"):
            # Scanning these is not just slower than reading them, it is
            # wrong: it plays 128 program changes to learn what `r` reads
            # silently and exactly, and on a synth that is not following the
            # program change it reports the patch the synth is sitting on,
            # once per slot. Verified on hardware -- 128 slots all reading
            # the current patch's name.
            self.notify_status(
                f"{bank_id} has addresses in the parameter map, so r reads it "
                f"directly: silent, exact, and about 3 seconds. s is only "
                f"for ROM and expansion banks, which have no address.",
                refused=True,
            )
            return

        def go(confirmed: bool) -> None:
            if confirmed:
                if self._busy:
                    self.notify_status("already talking to the synth", refused=True)
                    return
                # Set on the main thread, not in the worker. A
                # @work(thread=True) method returns at once and would set the
                # flag on its own thread, so two quick presses both passed the
                # check above before either worker ran -- two of whatever the
                # worker does, from one intent.
                self._busy = True
                self._scan_bank_worker(bank_id)

        self.push_screen(
            ConfirmScreen(
                f"Scan {entry.label} ({bank_id}) by selecting each of its "
                f"{entry.count} slots?\n\n"
                f"This is the only way to read preset and expansion names -- "
                f"they have no address in the parameter map -- but it "
                f"[b]plays the synth[/b]: it sends {entry.count} program "
                f"changes on MIDI channel {self.target_channel + 1}. rxved puts "
                f"the synth back on the patch it was on when the scan "
                f"finishes, but everything in between is audible — not what "
                f"you want mid-take."
            ),
            go,
        )

    @work(thread=True)
    def _scan_bank_worker(self, bank_id: str) -> None:
        try:

            def progress(done: int, total: int, name: str) -> None:
                self.call_from_thread(
                    self.notify_progress,
                    f"scanning {bank_id}: {done}/{total}  {name}",
                )

            with self._bridge_lock:
                names = self.bridge.scan_bank(bank_id, on_progress=progress)
        except _BRIDGE_ERRORS as exc:
            self.call_from_thread(
                self.notify_status, f"scan {bank_id}: {exc}", refused=True
            )
            return
        finally:
            self._busy = False
        self.call_from_thread(self._apply_names, bank_id, names)

    def _apply_names(self, bank_id: str, names: Dict[int, str]) -> None:
        for number, name in names.items():
            self.catalog.set_live_name(bank_id, number, name)
        # Persisted here rather than at exit: a crash, a power cut or a
        # `q` during the read should not cost the read, and these names are
        # the only authority there is for a bank somebody has saved into.
        self._save_live_names(bank_id, names)
        changed = self.favorites.refresh_names(
            lambda b, n: self.catalog.live_name(b, n)
        )
        self._refresh_current_bank()
        differing = sum(1 for number in names if self.catalog.differs(bank_id, number))
        message = f"read {len(names)} name(s) from {bank_id}"
        void = self.catalog.printed_list_void(bank_id, names)
        if void:
            message += (
                "; this bank has been saved into, so the printed list no "
                "longer describes it (factory name of the highlighted slot "
                "is shown below)"
            )
        elif differing:
            message += f"; {differing} differ from the printed list (marked *)"
        if changed:
            message += f"; relabelled {changed} favourite(s)"
        self.notify_status(message)

    # --- the empty-catalog offer and a whole-device scan --------------------

    def _maybe_offer_scan(self) -> None:
        """Ask to build a catalog, once, when there is none at all.

        Only when there is *nothing*: a catalog that knows any bank means
        the browser is usable and a modal would be an interruption. The
        demo is skipped because its names are invented -- scanning it would
        write fiction into the real catalog -- and a test that presses keys
        before the timer fires must not have a screen land on them, which is
        why `_busy` is checked too.
        """
        if self._demo or self._busy or self.catalog:
            return
        if self._scan_offer_dismissed:
            return
        self.push_screen(ScanOfferScreen(), self._scan_offer_answered)

    def _scan_offer_answered(self, answer) -> None:
        """Act on the offer's three answers.

        Only "never" is remembered. Escape and the "Not now" button arrive
        as "later", and a key pressed to make a dialog go away must not
        quietly change a preference -- hence the three-way answer rather
        than a yes/no.
        """
        if answer == "never":
            self._scan_offer_dismissed = True
            self._save_ui_state(scan_offer_dismissed=True)
            return
        if answer == "scan":
            self.action_scan_device()
        # "later" and a bare dismissal change nothing.

    def action_scan_device(self) -> None:
        """Scan the whole device: the user banks, then every SRX bank.

        The user banks are read directly and silently. Every SRX bank has no
        address in the parameter map, so its name can only be read by
        selecting the patch -- which plays the instrument -- so this asks
        first, always. The preset banks are not swept: their names are in
        the catalog already, and re-reading them would play them for no
        information the file does not already hold.

        The scan is refused outright on the demo synth: it invents its
        names, so scanning it would overwrite the real catalog with fiction.
        """
        if self._busy:
            self.notify_status("already talking to the synth", refused=True)
            return
        if self._demo:
            self.notify_status(
                "this is the demo synth -- it invents its names, and scanning "
                "it would write fiction into the real catalog. Nothing has "
                "been sent.",
                refused=True,
            )
            return

        writable = [b for b in self.STARTUP_BANKS if b in self._bank_ids]
        expansion = [b for b in self._bank_ids if b.startswith("SRX")]
        device_banks = writable + expansion

        def go(confirmed: bool) -> None:
            if not confirmed:
                return
            if self._busy:
                self.notify_status("already talking to the synth", refused=True)
                return
            # Set on the main thread, not in the worker, for the reason every
            # other write says: a @work(thread=True) method returns at once,
            # and the flag would be set on its own thread.
            self._busy = True
            self._scan_cancel = threading.Event()
            self.push_screen(ScanScreen(self._scan_cancel))
            self._scan_worker(device_banks)

        self.push_screen(
            ConfirmScreen(
                f"Scan the whole device for names -- {len(device_banks)} "
                f"bank(s)?\n\n"
                f"The user banks ({', '.join(writable)}) are read silently: "
                f"nothing there is selected and nothing sounds. The "
                f"{len(expansion)} SRX banks have no address in the parameter "
                f"map, so their names can only be read by selecting each "
                f"patch in turn -- which [b]plays the synth[/b], one program "
                f"change per slot, for as long as that takes. rxved puts the "
                f"synth back on the patch it was on when the scan finishes."
            ),
            go,
        )

    @work(thread=True)
    def _scan_worker(self, device_banks: List[str]) -> None:
        """**MIDI only.** Read each bank, then hand the names to the app.

        A read already in flight is not interrupted: the cancel flag is
        checked between banks, so cancelling stops at the next boundary and
        never leaves a half-read bank behind. The names come back through
        the bridge, the applying and the saving are the main thread's.
        """
        done = 0
        total = len(device_banks)
        try:
            for bank_id in device_banks:
                if self._scan_cancel.is_set():
                    break

                def progress(step: int, count: int, _bank=bank_id) -> None:
                    self.call_from_thread(self._scan_progress, _bank, step, count)

                try:
                    with self._bridge_lock:
                        if bank_id in self.STARTUP_BANKS:
                            names = self.bridge.read_user_bank(
                                bank_id, on_progress=progress
                            )
                        else:
                            names = self.bridge.scan_bank(bank_id, on_progress=progress)
                except _BRIDGE_ERRORS as exc:
                    self.call_from_thread(
                        self.notify_status, f"scan {bank_id}: {exc}", refused=True
                    )
                    continue
                self.call_from_thread(self._scan_apply, bank_id, names)
                done += 1
        finally:
            self.call_from_thread(self._scan_finished, done, total)

    def _scan_progress(self, bank_id: str, done: int, total: int) -> None:
        """Main thread. Show the running bank, if its screen is up.

        The worker starts and the screen is pushed in the same breath, so
        the first report can outrun the mount; `set_progress` keeps the line
        itself and this only reaches it when it exists.
        """
        screen = self.screen
        if isinstance(screen, ScanScreen):
            screen.set_progress(f"scanning {bank_id}: {done}/{total}")

    def _scan_apply(self, bank_id: str, names: Dict[int, str]) -> None:
        """Main thread. Take one bank's names into the catalog and store."""
        for number, name in names.items():
            self.catalog.set_live_name(bank_id, number, name)
        self._save_live_names(bank_id, names)
        self.favorites.refresh_names(lambda b, n: self.catalog.live_name(b, n))
        if bank_id == self._current_bank:
            self._refresh_current_bank()

    def _scan_finished(self, done: int, total: int) -> None:
        """Main thread. Close the progress screen and say what happened.

        The live names are already persisted, one bank at a time, by
        :meth:`_scan_apply`; this only redraws the counts and reports. The
        cancel flag is read here rather than passed in, because the screen
        that raised it is being torn down.
        """
        self._busy = False
        self._fill_banks()
        if isinstance(self.screen, ScanScreen):
            self.screen.dismiss(None)
        if self._scan_cancel.is_set():
            self.notify_status(f"scan cancelled after {done} of {total} bank(s)")
        else:
            self.notify_status(f"scanned {done} of {total} bank(s)")

    def action_rebuild_catalog(self) -> None:
        """Throw the names away and scan them back. Asks twice.

        Names only: favourites, ratings, tags and notes live in the
        favourites database, keyed by bank and slot, which the catalog
        cannot reach -- so a rebuild loses none of them. Two confirmations
        rather than one because this is the only key that empties the
        catalog, and the second is what a person means when they have read
        the first and still pressed on.
        """
        if self._demo:
            self.notify_status(
                "this is the demo synth -- it invents its names, so rebuilding "
                "from it would write fiction into the real catalog. Nothing "
                "has been done.",
                refused=True,
            )
            return

        def rebuild(confirmed: bool) -> None:
            if not confirmed:
                return
            self.catalog.clear()
            self._save_catalog()
            self._fill_slots(self._current_bank)
            self.notify_status(
                "catalog emptied -- favourites, ratings, tags and notes are "
                "untouched; scanning the device to fill the names back in"
            )
            self.action_scan_device()

        def warn(confirmed: bool) -> None:
            if not confirmed:
                return
            self.push_screen(
                ConfirmScreen(
                    "Really discard every name?\n\n"
                    "This empties the name catalog, printed and read. "
                    "[b]Favourites, ratings, tags and notes are not "
                    "touched[/b] -- they live in the favourites database, "
                    "not here. After this the sounds show as numbers until "
                    "the scan that follows puts names back, and the scan "
                    "plays the synth for the SRX banks."
                ),
                rebuild,
            )

        self.push_screen(
            ConfirmScreen(
                "Discard the whole name catalog and rebuild it from the "
                "synth?\n\n"
                "Every name is forgotten and read back by scanning: the user "
                "banks silently, and every SRX bank by playing the synth. "
                "Favourites, ratings, tags and notes are untouched."
            ),
            warn,
        )

    def _save_catalog(self) -> None:
        """Write the name catalog back out, if this run knows where it is.

        `main()` resolves the path and stows it on the app rather than
        passing it through the constructor: the fixtures hand over a
        `Catalog` object with no file behind it, and a test must not write
        into the real data directory. With no path the rebuilt names live
        only for this session -- the same as a catalog built from nothing.
        """
        if self._catalog_path is None:
            return
        try:
            cat.dump(self.catalog, self._catalog_path)
        except OSError as exc:
            self.notify_status(
                f"could not save the catalog to {self._catalog_path} ({exc})",
                refused=True,
            )

    def action_probe_srx(self) -> None:
        """Find which SRX Bank Select LSBs the fitted card answers on."""
        if self._busy:
            self.notify_status("already talking to the synth", refused=True)
            return

        def go(confirmed: bool) -> None:
            if confirmed:
                if self._busy:
                    self.notify_status("already talking to the synth", refused=True)
                    return
                # Set on the main thread, not in the worker. A
                # @work(thread=True) method returns at once and would set the
                # flag on its own thread, so two quick presses both passed the
                # check above before either worker ran -- two of whatever the
                # worker does, from one intent.
                self._busy = True
                self._probe_srx_worker()

        self.push_screen(
            ConfirmScreen(
                "Probe for a fitted SRX card?\n\n"
                "rxved only has the Bank Select allocation for cards whose "
                "manual it has read (SRX-07, SRX-08). This finds any card by "
                "selecting patch 1 at each candidate LSB and reading back "
                "what the synth says it is now playing.\n\n"
                "It [b]plays the synth[/b] — 64 program changes — though "
                "rxved puts it back on the patch it was on when the probe "
                "finishes."
            ),
            go,
        )

    @work(thread=True)
    def _probe_srx_worker(self) -> None:
        try:

            def progress(lsb: int, name: Optional[str]) -> None:
                self.call_from_thread(
                    self.notify_progress,
                    f"probing SRX LSB {lsb}" + (f": {name}" if name else ""),
                )

            with self._bridge_lock:
                found = self.bridge.probe_srx(on_progress=progress)
        except _BRIDGE_ERRORS as exc:
            self.call_from_thread(self.notify_status, f"probe: {exc}", refused=True)
            return
        finally:
            self._busy = False
        self.call_from_thread(self._report_srx, found)

    def _report_srx(self, found: Dict[int, str]) -> None:
        if not found:
            self.notify_status(
                "no SRX card answered. That is not proof there is none -- "
                "the synth answers an unsupported bank by staying put, so "
                "'no change' is the only signal available."
            )
            return
        lines = [
            "Bank Select LSBs under MSB 93 that produced a distinct patch 1:",
            "",
        ]
        for lsb, name in sorted(found.items()):
            known = [card.id for card in banks.SRX_CARDS if lsb in card.patch_lsbs]
            tag = f"  ({known[0]})" if known else "  (not in rxved's table)"
            lines.append(f"  LSB {lsb:>3}   {name:<14}{tag}")
        lines += [
            "",
            "An LSB missing here is not proof the card lacks it: the device",
            "answers an unsupported Bank Select by staying where it was, so a",
            "page whose patch 1 shares a name with the previous page's reads",
            "as absent. Confirm against the card's own manual.",
        ]
        self.push_screen(ReportScreen("SRX probe", "\n".join(lines)))

    def action_channel_down(self) -> None:
        self._set_channel((self.target_channel - 1) % 16)

    def action_channel_up(self) -> None:
        self._set_channel((self.target_channel + 1) % 16)

    def _remember_channel(self, channel: int) -> None:
        """Save the send channel for next time.

        Only **OSError** is swallowed -- a read-only directory or a full
        disk, where forgetting the channel is better than refusing to run.
        A broader ``except`` is what hid the first version of this method
        failing outright: the bridge module was imported inside ``main``
        only, so every call raised NameError into a bare handler and the
        file was silently never written.
        """
        if self._config_path is None:
            return
        from xv import bridge as bridge_module

        try:
            bridge_module.save_channel(channel, self._config_path)
        except OSError:
            pass

    def _save_ui_state(
        self,
        *,
        bank_index=UNSET,
        slot_cursor=UNSET,
        view_mode=UNSET,
        categories=UNSET,
        rating_stars=UNSET,
        rating_at_least=UNSET,
        scan_offer_dismissed=UNSET,
    ) -> None:
        """Persist UI state (bank, slot cursor, view mode, categories).

        :data:`UNSET` forwards nothing, so saving the view leaves the bank
        position alone. ``None`` on a rating key is not that: it removes the
        key, which is how clearing a filter stops it coming back next launch.
        Both states have to exist, and only one of them is ``None``.
        """
        if self._config_path is None:
            return
        try:
            save_ui_state(
                self._config_path,
                bank_index=bank_index,
                slot_cursor=slot_cursor,
                view_mode=view_mode,
                categories=categories,
                rating_stars=rating_stars,
                rating_at_least=rating_at_least,
                scan_offer_dismissed=scan_offer_dismissed,
            )
        except OSError:
            pass

    def action_pick_channel(self) -> None:
        def apply(value):
            if value is None:
                return
            try:
                number = int(value.strip())
            except ValueError:
                self.notify_status(f"{value!r} is not a channel number", refused=True)
                return
            if not 1 <= number <= 16:
                self.notify_status("MIDI channels are 1-16", refused=True)
                return
            self._set_channel(number - 1)

        self.push_screen(
            TextPromptScreen(
                "Send on MIDI channel (1-16)", str(self.target_channel + 1)
            ),
            apply,
        )

    def _set_channel(self, channel: int) -> None:
        """Change the send channel and read back what is on the new one.

        The read-back is the point. Bank Select and Program Change are
        per-channel, so "which channel" decides whether a select lands on a
        patch, on one part of a performance, on several layered parts at
        once, or on nothing at all -- and the synth reports none of that
        back on its own.
        """
        self.target_channel = channel
        self.channel_is_from_device = True
        self._channel_from_config = True
        self._remember_channel(channel)
        self._update_subtitle()
        self._update_detail(self.query_one("#slot-table", DataTable).cursor_row)
        if self._busy:
            self.notify_status(f"send channel {channel + 1} (synth busy; not re-read)")
            return
        self._refresh_channel_worker(channel)

    @work(thread=True)
    def _refresh_channel_worker(self, channel: int) -> None:
        try:
            with self._bridge_lock:
                state = self.bridge.refresh_channel(channel)
        except _BRIDGE_ERRORS as exc:
            self.call_from_thread(
                self.notify_status,
                f"channel {channel + 1}: could not read back ({exc})",
                refused=True,
            )
            return
        self.call_from_thread(self._adopt_state, state)

    def action_refresh_state(self) -> None:
        """Full re-read, including every part's receive channel."""
        if self._busy:
            self.notify_status("already talking to the synth", refused=True)
            return
        # Set on the main thread, not in the worker. A
        # @work(thread=True) method returns at once and would set the
        # flag on its own thread, so two quick presses both passed the
        # check above before either worker ran -- two of whatever the
        # worker does, from one intent.
        self._busy = True
        self._refresh_state_worker()

    @work(thread=True)
    def _refresh_state_worker(self) -> None:
        try:

            def progress(done, total):
                self.call_from_thread(
                    self.notify_progress, f"reading part {done}/{total}"
                )

            with self._bridge_lock:
                state = self.bridge.read_state(with_parts=True, on_progress=progress)
        except _BRIDGE_ERRORS as exc:
            self.call_from_thread(self.notify_status, f"refresh: {exc}", refused=True)
            return
        finally:
            self._busy = False
        self.call_from_thread(self._adopt_state, state)

    def action_multi_setup(self) -> None:
        """Show all 16 parts, reading them fresh first.

        Fresh rather than cached: the cached state may have been assembled
        by refresh_channel, which re-reads only the parts on one channel, and
        a stale Receive Switch on this screen is exactly the wrong thing to
        be wrong about.
        """
        if self._busy:
            self.notify_status("busy", refused=True)
            return
        # Set on the main thread, not in the worker. A
        # @work(thread=True) method returns at once and would set the
        # flag on its own thread, so two quick presses both passed the
        # check above before either worker ran -- two of whatever the
        # worker does, from one intent.
        self._busy = True
        self._multi_setup_worker()

    @work(thread=True)
    def _multi_setup_worker(self) -> None:
        """**MIDI only** -- the screen is built on the main thread."""
        try:

            def progress(done, total):
                self.call_from_thread(
                    self.notify_progress, f"reading part {done}/{total}"
                )

            with self._bridge_lock:
                state = self.bridge.read_state(with_parts=True, on_progress=progress)
        except _BRIDGE_ERRORS as exc:
            self.call_from_thread(
                self.notify_status, f"multi setup: {exc}", refused=True
            )
            return
        finally:
            self._busy = False
        self.call_from_thread(self._show_multi_setup, state)

    def _show_multi_setup(self, state) -> None:
        self._adopt_state(state)
        if not state.parts:
            # Single-timbral: there is nothing to tabulate, and a table of
            # sixteen unused parts would imply there is.
            self.push_screen(
                ReportScreen(
                    "Multi-mode setup",
                    "\n".join(f"· {line}" for line in state.silence_report()),
                )
            )
            return
        # push_screen returns an AwaitMount; the screen is mounted synchronously,
        # so we can get the actual screen instance via the screen stack.
        awaitable = self.push_screen(
            MultiScreen(
                state,
                self.catalog,
                on_write=self._write_part_param,
                on_write_channel=self._write_channel_param,
                on_refresh=self._refresh_multi_setup,
                on_load=self._load_performance,
                on_pick_patch=self._pick_patch,
                on_write_common=self._write_common_param,
                on_write_common_name=self._write_common_name,
                on_write_effect=self._write_effect_param,
                on_close=lambda: setattr(self, "_multi_screen", None),
            )
        )
        # The screen is now the active screen; grab it from the screen stack.
        self._multi_screen = self.screen

    def _refresh_multi_setup(self) -> None:
        """Re-read the full multi-mode state from the synth."""
        if self._busy:
            self.notify_status("busy", refused=True)
            return
        if self._multi_screen is None:
            self.notify_status("multi-mode screen not open", refused=True)
            return
        self._busy = True
        self._refresh_multi_worker()

    @work(thread=True)
    def _refresh_multi_worker(self) -> None:
        """**MIDI only** -- re-read the full state for the multi-mode screen."""
        try:

            def progress(done, total):
                self.call_from_thread(
                    self.notify_progress, f"reading part {done}/{total}"
                )

            with self._bridge_lock:
                state = self.bridge.read_state(with_parts=True, on_progress=progress)
        except _BRIDGE_ERRORS as exc:
            self.call_from_thread(
                self.notify_status, f"multi refresh: {exc}", refused=True
            )
            return
        finally:
            self._busy = False
        self.call_from_thread(self._on_multi_refresh_complete, state)

    def _on_multi_refresh_complete(self, state) -> None:
        """Update the multi-mode screen with fresh state."""
        self._adopt_state(state)
        # Prefer the tracked screen reference, but fall back to the current
        # screen if it's a MultiScreen (e.g., if the reference wasn't captured).
        screen = self._multi_screen
        if screen is None and isinstance(self.screen, MultiScreen):
            screen = self.screen
        if screen is not None:
            screen.update_state(state)

    def _load_performance(self, slot: banks.Slot) -> None:
        """Load a stored performance into the edit buffer. Main thread."""
        if self._busy:
            self.notify_status("busy", refused=True)
            return
        # Set on the main thread, not in the worker (see _multi_setup_worker).
        self._busy = True
        self._load_performance_worker(slot)

    @work(thread=True)
    def _load_performance_worker(self, slot: banks.Slot) -> None:
        """**MIDI only** -- select the performance, then re-read the state.

        A performance is selected on the Performance Control Channel and
        nowhere else, so that one is not the user's to choose. The settle
        between the select and the read is the load time: reading too early
        returns the performance that was there before, silently.
        """
        try:
            with self._bridge_lock:
                used = self._channel_for(slot)
                if used is None:
                    raise RuntimeError(
                        "this synth has its Performance Control Channel set "
                        "to OFF, so performances cannot be selected over MIDI"
                    )
                self.bridge.select(slot, channel=used)
                time.sleep(PERFORMANCE_LOAD_SETTLE)
                state = self.bridge.read_state(with_parts=True)
        except _BRIDGE_ERRORS as exc:
            self.call_from_thread(self.notify_status, f"load: {exc}", refused=True)
            return
        finally:
            self._busy = False
        self.call_from_thread(self.notify_status, f"loaded {slot} into the edit buffer")
        self.call_from_thread(self._on_multi_refresh_complete, state)

    def _pick_patch(self, part: int, slot: banks.Slot, adopt) -> None:
        """Set a part's sound from a picked slot. Main thread."""
        if self._busy:
            self.notify_status("busy", refused=True)
            return
        self._busy = True
        self._pick_patch_worker(part, slot, adopt)

    @work(thread=True)
    def _pick_patch_worker(self, part: int, slot: banks.Slot, adopt) -> None:
        """**MIDI only.** Write the part's MSB, LSB and PC, then re-read it.

        Three bytes rather than one: the bank select only latches on the
        program change, so all three have to land, in that order, for the
        part to end up on the chosen sound.
        """
        try:
            with self._bridge_lock:
                self.bridge.write_part_param(part, 0x04, slot.msb)
                self.bridge.write_part_param(part, 0x05, slot.lsb)
                self.bridge.write_part_param(part, 0x06, slot.program_change)
                fresh = self.bridge.read_part(part)
        except _BRIDGE_ERRORS as exc:
            self.call_from_thread(self.notify_status, f"pick: {exc}", refused=True)
            return
        finally:
            self._busy = False
        self.call_from_thread(adopt, fresh)
        self.call_from_thread(self.notify_status, f"part {part} set to {slot}")

    def _write_effect_param(self, block: str, offset: int, value: int, adopt) -> None:
        """Hand one effect-head byte to a worker. Main thread."""
        if self._busy:
            self.notify_status("busy", refused=True)
            return
        self._busy = True
        self._write_effect_worker(block, offset, value, adopt)

    @work(thread=True)
    def _write_effect_worker(self, block, offset, value, adopt) -> None:
        """**MIDI only.** Write one effect byte, then re-read the heads.

        Re-reads all three heads rather than the byte written: the synth is
        free to adjust a neighbour, and the summary line at the top of the
        multi-mode screen has to agree with what is on screen.
        """
        try:
            with self._bridge_lock:
                self.bridge.write_performance_effect(block, offset, value)
                fresh = self.bridge.read_performance_fx()
        except _BRIDGE_ERRORS as exc:
            self.call_from_thread(self.notify_status, f"write: {exc}", refused=True)
            return
        finally:
            self._busy = False
        self.call_from_thread(self._adopt_effects, fresh, adopt)
        self.call_from_thread(self.notify_status, "effects written (temporary)")

    def _adopt_effects(self, fresh, adopt) -> None:
        """Show what the device reported: the Effects screen and the summary."""
        adopt(fresh)
        screen = self._multi_screen
        if screen is not None:
            screen.update_fx(fresh)

    def _write_common_param(self, offset: int, value: int, adopt) -> None:
        """Hand one Performance Common byte to a worker. Main thread."""
        if self._busy:
            self.notify_status("busy", refused=True)
            return
        self._busy = True
        self._write_common_worker(offset, value, None, adopt)

    def _write_common_name(self, name: str, adopt) -> None:
        """Hand the Performance Name to a worker. Main thread."""
        if self._busy:
            self.notify_status("busy", refused=True)
            return
        self._busy = True
        self._write_common_worker(None, None, name, adopt)

    @work(thread=True)
    def _write_common_worker(self, offset, value, name, adopt) -> None:
        """**MIDI only.** Write one common byte or the name, then re-read.

        Re-reads the whole block rather than the byte written: the XV-2020
        is free to adjust a neighbour in response, and the name and the
        sources have to agree with what is on screen afterwards.
        """
        try:
            with self._bridge_lock:
                if name is not None:
                    self.bridge.write_performance_name(name)
                else:
                    self.bridge.write_performance_common(offset, value)
                fresh = self.bridge.read_performance_common()
        except _BRIDGE_ERRORS as exc:
            self.call_from_thread(self.notify_status, f"write: {exc}", refused=True)
            return
        finally:
            self._busy = False
        self.call_from_thread(self._adopt_common, fresh, adopt)
        self.call_from_thread(
            self.notify_status, "performance common written (temporary)"
        )

    def _adopt_common(self, fresh, adopt) -> None:
        """Show what the device reported: the Common screen, and the title."""
        adopt(fresh)
        screen = self._multi_screen
        if screen is not None:
            screen.update_common(fresh)

    def _write_part_param(self, part: int, offset: int, value: int, adopt) -> None:
        """Hand one part-parameter write to a worker. Main thread."""
        if self._busy:
            self.notify_status("busy", refused=True)
            return
        # Set on the main thread, not in the worker. A
        # @work(thread=True) method returns at once and would set the
        # flag on its own thread, so two quick presses both passed the
        # check above before either worker ran -- two of whatever the
        # worker does, from one intent.
        self._busy = True
        self._write_part_worker(part, offset, value, adopt)

    def backup_dir(self) -> str:
        """Where backups go. The per-platform data directory unless a
        caller said otherwise."""
        if self._backup_dir is not None:
            return self._backup_dir
        from xv import backup as bk
        from rxved.favorites import data_dir

        return bk.default_dir(data_dir())

    def open_store_screen(self, source_name: str) -> None:
        """Show the arm-then-fire write screen. Main thread; sends nothing.

        Slot names are whatever has already been read -- from a `r` on
        P-USER, or from a previous visit. Reading all 64 here would cost 64
        round trips before showing anything, and an unread slot is labelled
        as unread rather than blank, so nothing is misrepresented as empty.
        """
        names = {}
        for number in range(1, 65):
            name = self.catalog.live_name("P-USER", number)
            if name:
                names[number] = name
        self.push_screen(StoreScreen(source_name, names, on_store=self._store_to_slot))

    def _store_to_slot(self, slot: int) -> None:
        if self._busy:
            self.notify_status("busy", refused=True)
            return
        # Set on the main thread, not in the worker. A
        # @work(thread=True) method returns at once and would set the
        # flag on its own thread, so two quick presses both passed the
        # check above before either worker ran -- two of whatever the
        # worker does, from one intent.
        self._busy = True
        self._store_worker(slot)

    @work(thread=True)
    def _store_worker(self, slot: int) -> None:
        """**MIDI only**, plus one file write, which is the point of it.

        The backup is written from this thread deliberately: it is a plain
        file, not the favourites SQLite connection, and holding 1.3 KB of
        somebody's performance in a variable while hopping threads is a
        chance to lose it that buys nothing.
        """
        from xv import backup as bk

        try:

            def progress(done, total):
                self.call_from_thread(
                    self.notify_progress, f"writing block {done}/{total}"
                )

            with self._bridge_lock:
                previous, mismatched = self.bridge.store_temporary_to_slot(
                    slot, on_progress=progress
                )
            path = bk.save(
                previous,
                self.backup_dir(),
                slot=slot,
                device_id=self.bridge.device_id,
                source=f"{self.bridge.description} (before store)",
            )
        except _BRIDGE_ERRORS as exc:
            self.call_from_thread(self.notify_status, f"store: {exc}", refused=True)
            return
        finally:
            self._busy = False

        if mismatched:
            self.call_from_thread(
                self.notify_status,
                f"slot {slot}: {len(mismatched)} block(s) did NOT read back "
                f"as written ({', '.join(mismatched[:3])}...). Previous "
                f"contents are in {path}",
                refused=True,
            )
        else:
            self.call_from_thread(
                self.notify_status,
                f"stored into user performance {slot}; what was there is in {path}",
            )

    def _write_channel_param(
        self, channel: int, offset: int, value: int, adopt
    ) -> None:
        """Hand one Performance MIDI write to a worker. Main thread."""
        if self._busy:
            self.notify_status("busy", refused=True)
            return
        # Set on the main thread, not in the worker. A
        # @work(thread=True) method returns at once and would set the
        # flag on its own thread, so two quick presses both passed the
        # check above before either worker ran -- two of whatever the
        # worker does, from one intent.
        self._busy = True
        self._write_channel_worker(channel, offset, value, adopt)

    @work(thread=True)
    def _write_channel_worker(
        self, channel: int, offset: int, value: int, adopt
    ) -> None:
        """**MIDI only.** Write one byte, then re-read the channel's block."""
        try:
            with self._bridge_lock:
                landed = self.bridge.write_channel_param(channel, offset, value)
                fresh = self.bridge.read_performance_midi(channel)
        except _BRIDGE_ERRORS as exc:
            self.call_from_thread(self.notify_status, f"write: {exc}", refused=True)
            return
        finally:
            self._busy = False
        self.call_from_thread(adopt, fresh)
        if landed != value:
            self.call_from_thread(
                self.notify_status,
                f"ch {channel + 1}: wrote {value}, synth reports {landed}",
                refused=True,
            )
        else:
            self.call_from_thread(
                self.notify_status,
                f"ch {channel + 1}: set to {landed} in the temporary "
                f"performance (not stored)",
            )

    @work(thread=True)
    def _write_part_worker(self, part: int, offset: int, value: int, adopt) -> None:
        """**MIDI only.** Write one byte, then re-read the whole part.

        The whole part, not the byte written: the XV-2020 is free to adjust
        neighbouring parameters in response -- and whether it does is not
        something rxved knows -- so re-reading only what was sent could leave
        the rest of the row saying something that stopped being true.
        """
        try:
            with self._bridge_lock:
                landed = self.bridge.write_part_param(part, offset, value)
                fresh = self.bridge.read_part(part)
        except _BRIDGE_ERRORS as exc:
            self.call_from_thread(self.notify_status, f"write: {exc}", refused=True)
            return
        finally:
            self._busy = False
        self.call_from_thread(adopt, fresh)
        if landed != value:
            # Not an error: the synth is entitled to refuse, and saying
            # nothing would leave the user believing a write that did not
            # happen. The row already shows the truth; this says why.
            self.call_from_thread(
                self.notify_status,
                f"part {part}: wrote {value}, synth reports {landed}",
                refused=True,
            )
        else:
            self.call_from_thread(
                self.notify_status,
                f"part {part}: set to {landed} in the temporary performance "
                f"(not stored)",
            )

    def action_device_info(self) -> None:
        self._device_info_worker()

    @work(thread=True)
    def _device_info_worker(self) -> None:
        """Ask the synth who it is. **MIDI only** -- see _show_device_info.

        This worker deliberately touches nothing but the bridge. Building the
        report needs the favourites database, and that is a SQLite connection
        opened on the main thread, which refuses cross-thread use; doing it
        here crashed the whole application the first time anybody pressed
        `i`. The rule the rest of the app already followed and this one broke:
        a worker does the MIDI, the main thread does everything else.
        """
        try:
            with self._bridge_lock:
                identity = self.bridge.identify()
        except _BRIDGE_ERRORS as exc:
            self.call_from_thread(self.notify_status, f"identify: {exc}", refused=True)
            return
        self.call_from_thread(self._show_device_info, identity)

    def _show_device_info(self, identity) -> None:
        """Build and show the device report. Main thread only."""
        if identity is None:
            self.notify_status(
                "no Identity Reply. The XV-2020 answers a request it cannot "
                "serve with silence, so this means powered off, wrong port, "
                "Rx Exclusive off -- or simply busy.",
                refused=True,
            )
            return
        rows = [
            f"connection        {getattr(self.bridge, 'description', '?')}",
            f"device ID         {identity.device_display} "
            f"(wire byte {identity.device_id:#04x})",
            f"family            {identity.family[0]:#04x} {identity.family[1]:#04x}",
            f"family number     {identity.family_number[0]:#04x} "
            f"{identity.family_number[1]:#04x}",
            f"software revision {identity.revision_text}",
        ]
        state = getattr(self.bridge, "state", None)
        if state is not None:
            rows += [
                "",
                f"sound mode        {state.setup.mode_name}",
                f"patch channel     {state.channels.patch_display}",
                f"performance chan  "
                + (
                    str(state.channels.performance_display)
                    if state.channels.performance_display is not None
                    else "OFF"
                ),
                f"rxved sends on    ch {self.target_channel + 1}"
                f"  ({state.describes_short(self.target_channel)})",
            ]
            if state.parts:
                rows.append("")
                rows.append("part  ch   slot")
                for part in state.parts:
                    rows.append(
                        f"{part.part:>4}  {part.channel_display:>2}   "
                        f"{part.slot if part.slot else '?'}"
                    )
        else:
            rows.append(
                f"rxved sends on    ch {self.target_channel + 1} (synth state not read)"
            )
        rows += [
            "",
            f"catalog           {len(self.catalog)} names"
            + (f" from {self.catalog.source}" if self.catalog.source else ""),
            f"favourites        {len(self.favorites)} in {self.favorites.path}",
        ]
        self.push_screen(ReportScreen("Device", "\n".join(rows)))

    # --- the sysex library --------------------------------------------------

    def _ensure_library(self) -> Any:
        """Open the library once, or return the cached store.

        A demo app with no explicit ``--db`` gets a throwaway store:
        invented captures must never populate the user's persistent
        library by accident. An explicit path is intentional even in
        demo. ``xv.capture`` is imported lazily in the capture paths
        below for the same reason the bridge is: importing this module
        must not pull in ``xv.bridge`` (and with it rtmidi) in demo mode.
        """
        if self._library_store is not None:
            return self._library_store
        path = self._library_path
        if path is None and self._demo:
            path = ":memory:"
        self._library_store = libdb.store(path)
        self._library_owned = True
        return self._library_store

    def close_library(self) -> None:
        """Close the store only when this app opened it; safe to call twice."""
        if self._library_shut:
            return
        if self._library_owned and self._library_store is not None:
            with contextlib.suppress(Exception):
                self._library_store.close()
        self._library_shut = True

    def on_unmount(self) -> None:
        """Close an owned library on every path out, not only ``main``.

        ``run()``/``run_async()`` in production and ``run_test()`` in a
        test both dispatch unmount to the app during shutdown, so this
        is the hook that actually fires either way. ``close_library``
        is idempotent, so an explicit earlier call costs nothing extra.
        """
        self.close_library()

    async def action_quit(self) -> None:
        """Ask a library sweep to stop before the app exits."""
        self._cancel_library_captures()
        await super().action_quit()

    def action_open_library(self) -> None:
        """Open the shared library screen on the bank selected now."""
        if self._library_screen is not None:
            self.notify_status("library already open", refused=True)
            return
        if self._busy:
            self.notify_status("busy", refused=True)
            return
        try:
            bank_id = self._current_bank
            selection = tuple(banks.slots(bank_id))
            store = self._ensure_library()
            count = store.count()
        except Exception as exc:
            self.notify_status(f"library: {exc}", refused=True)
            return
        source = StagedCaptureSource(bank_id)
        gate = PreviewGate()
        previewer = XvLibraryPreviewer(self.bridge, gate)
        screen = XvLibraryScreen(
            store,
            favorites=favorites_module,
            capture_source=source,
            write_gate=gate,
            previewer=previewer,
            ui_state_settings=_xv_settings,
            ui_state_path=self._config_path,
            import_settings=_xv_settings,
            import_path=self._config_path,
            bank_id=bank_id,
        )
        self._library_source = source
        self._library_selection = selection
        self._library_screen = screen
        self._library_gate = gate
        self._library_previewer = previewer
        self.push_screen(screen, self._library_closed)
        if bank_id in ("USER", "R-USER", "P-USER"):
            capture_message = f"capture reads {bank_id}"
        else:
            capture_message = "capture is unavailable for this bank"
        self.notify_status(f"library: {count} record(s); {capture_message}")

    def _library_closed(self, _result: Any = None) -> None:
        if self._library_gate is not None:
            self._library_gate.lock()
        self._library_screen = None
        self._library_source = None
        self._library_selection = None
        self._library_gate = None
        self._library_previewer = None

    def _snapshot_notes(self) -> Dict[Tuple[str, int], SlotNote]:
        """Copy the slot annotations now, on the main thread."""
        if self.favorites is None or (self._demo and not self._favorites_explicit):
            return {}
        notes: Dict[Tuple[str, int], SlotNote] = {}
        for entry in self.favorites.all():
            notes[(entry.bank_id, entry.number)] = SlotNote(
                favourite=True,
                rating=entry.rating,
                tags=entry.tags,
                note=entry.note,
            )
        for entry in self.favorites.dormant():
            notes.setdefault(
                (entry.bank_id, entry.number),
                SlotNote(
                    favourite=False,
                    rating=entry.rating,
                    tags=entry.tags,
                    note=entry.note,
                ),
            )
        return notes

    def _say_on(self, screen: Any, message: str, *, refused: bool) -> None:
        say = getattr(screen, "say", None)
        if say is None:
            self.notify_status(message, refused=refused)
            return
        with contextlib.suppress(Exception):
            say(message, refused=refused)

    def request_library_preview(self, screen: XvLibraryScreen) -> None:
        """Load the highlighted record into the edit buffer, in a worker.

        The gate is checked here so a locked preview costs a message rather
        than a worker; the adapter checks it again in the worker, because a
        gate that moves between the two is exactly what an arm must not do.
        """
        if self._library_screen is not screen:
            self._say_on(screen, "this library is no longer the open one", refused=True)
            return
        if self._busy:
            self._say_on(screen, "busy", refused=True)
            return
        refusal = screen.preview_refusal()
        if refusal is not None:
            self._say_on(screen, f"preview: {refusal}", refused=True)
            return
        source = screen.preview_source()
        if source is None:
            self._say_on(screen, "no record selected", refused=True)
            return
        previewer = self._library_previewer
        if previewer is None:
            self._say_on(screen, "preview: no previewer wired", refused=True)
            return
        play = screen.play_after_load()
        self._busy = True
        self._library_preview_worker(screen, previewer, source[0], source[1], play)

    @work(thread=True)
    def _library_preview_worker(
        self,
        screen: XvLibraryScreen,
        previewer: XvLibraryPreviewer,
        record: bytes,
        kind: str,
        play: bool,
    ) -> None:
        """**MIDI only.** The verdict is rendered on the main thread."""
        from vinsynlib.ui.library import PREVIEW_FAILED, PreviewResult

        try:
            result = previewer.preview(record, kind, play=play)
        except _BRIDGE_ERRORS as exc:
            result = PreviewResult(PREVIEW_FAILED, str(exc) or exc.__class__.__name__)
        self.call_from_thread(self._finish_library_preview, screen, result)

    def _finish_library_preview(self, screen: XvLibraryScreen, result: Any) -> None:
        self._busy = False
        if self._library_screen is screen:
            screen.show_preview_result(result)

    def request_library_capture(self, screen: XvLibraryScreen) -> None:
        """Start a silent sweep of the frozen bank in a worker."""
        if self._library_screen is not screen:
            self._say_on(screen, "this library is no longer the open one", refused=True)
            return
        if not self._library_selection:
            self._say_on(screen, "no bank was frozen to capture", refused=True)
            return
        if self._busy:
            self._say_on(screen, "busy", refused=True)
            return
        # Imported here, not at module scope, so importing this module
        # in demo mode does not pull in xv.bridge and rtmidi.
        from xv import capture

        bank_id = self._library_selection[0].bank_id
        if bank_id not in capture.CAPTURABLE_BANKS:
            self._say_on(
                screen,
                f"cannot capture {bank_id}: preset and SRX banks have no "
                f"addresses and reading them would play the instrument",
                refused=True,
            )
            return
        try:
            notes = self._snapshot_notes()
        except Exception as exc:
            self._say_on(screen, f"cannot read slot annotations: {exc}", refused=True)
            return
        # Set on the main thread, not in the worker, for the reason
        # every other sweep in this app says: a @work(thread=True)
        # method returns at once and would set the flag on its own
        # thread, so two quick presses could both pass the check.
        self._busy = True
        progress = CaptureProgressScreen(
            self._library_selection[0].bank.label,
            len(self._library_selection),
        )
        token = object()
        self._library_token = token
        self._capture_cancels.add(progress.cancel)
        try:
            self.push_screen(progress)
        except Exception:
            self._capture_cancels.discard(progress.cancel)
            self._library_token = None
            self._busy = False
            raise
        self.call_after_refresh(
            self._start_library_capture,
            screen,
            self._library_selection,
            notes,
            progress,
            token,
        )

    def _start_library_capture(
        self,
        screen: XvLibraryScreen,
        selection: Tuple[banks.Slot, ...],
        notes: Dict[Tuple[str, int], SlotNote],
        progress: CaptureProgressScreen,
        token: object,
    ) -> None:
        if token is not self._library_token:
            return
        self._library_capture_worker(screen, selection, notes, progress, token)

    @contextlib.contextmanager
    def _paced(self, gap: float) -> Iterator[None]:
        """Pace the bridge at ``gap`` for the block, then put the old gap back.

        Runs inside the worker thread that owns the sweep: the pace
        change is a plain attribute write on the bridge's output
        wrapper, so no lock is needed (the JV conversion worker did
        exactly this). The previous gap is read the same way, and put
        back only when it was a real number -- a bridge with no output
        wrapper (the demo bridge, say) has no previous gap to restore,
        and a bridge with no ``pace`` at all is simply left alone. The
        restore sits in ``finally``, so a refused, cancelled or failed
        sweep never leaves the unit paced at this sweep's gap. Touches
        nothing but the bridge, so it is safe to enter from a worker.
        """
        pace = getattr(self.bridge, "pace", None)
        previous = getattr(getattr(self.bridge, "_out", None), "_gap", None)
        try:
            if pace is not None:
                pace(gap)
            yield
        finally:
            if (
                pace is not None
                and isinstance(previous, (int, float))
                and not isinstance(previous, bool)
            ):
                pace(previous)

    @work(thread=True)
    def _library_capture_worker(
        self,
        screen: XvLibraryScreen,
        selection: Tuple[banks.Slot, ...],
        notes: Dict[Tuple[str, int], SlotNote],
        progress: CaptureProgressScreen,
        token: object,
    ) -> None:
        """**MIDI only.** The screen and database wait on the main thread.

        ``xv.capture.capture`` takes ``_bridge_lock`` itself, per block
        inside ``read_record``, so the lock is handed through rather
        than held around the whole sweep -- shutdown can step in
        between blocks within its grace. No SQLite is touched here.
        Bridge errors (the quiet set plus this instrument's own) are
        reported through the finisher; a programming error propagates.
        """
        from xv import capture

        outcome = None
        failure: Optional[BaseException] = None
        try:
            with self._paced(LIBRARY_SWEEP_GAP):
                outcome = capture.capture(
                    self.bridge,
                    selection,
                    cancel=progress.cancel,
                    closing=lambda: self._closing,
                    progress=lambda slot, done, total, fails, unatt: (
                        self.call_from_thread(
                            progress.update_progress,
                            done,
                            failures=fails,
                            unattempted=unatt,
                        )
                    ),
                    lock=self._bridge_lock,
                )
        except _BRIDGE_ERRORS as exc:
            failure = exc
        if failure is not None:
            self.call_from_thread(
                self._library_capture_failed,
                screen,
                progress,
                token,
                str(failure),
            )
        elif outcome is not None:
            self.call_from_thread(
                self._finish_library_capture,
                screen,
                progress,
                outcome,
                notes,
                token,
            )

    def _retire_capture(self, progress: CaptureProgressScreen, token: object) -> bool:
        """Whether this completion still owns the run; release it if so."""
        if token is not self._library_token:
            return False
        self._library_token = None
        self._capture_cancels.discard(progress.cancel)
        with contextlib.suppress(Exception):
            if self.screen is progress:
                self.pop_screen()
        return True

    def _library_capture_failed(
        self,
        screen: XvLibraryScreen,
        progress: CaptureProgressScreen,
        token: object,
        message: str,
    ) -> None:
        if not self._retire_capture(progress, token):
            return
        self._busy = False
        self._say_on(screen, f"capture failed: {message}", refused=True)

    def _finish_library_capture(
        self,
        screen: XvLibraryScreen,
        progress: CaptureProgressScreen,
        outcome: Any,
        notes: Dict[Tuple[str, int], SlotNote],
        token: object,
    ) -> None:
        if not self._retire_capture(progress, token):
            return
        self._busy = False
        if outcome.cancelled:
            self._say_on(
                screen,
                f"capture cancelled after {outcome.attempted}/"
                f"{outcome.planned} request(s); nothing stored",
                refused=True,
            )
            return
        if not outcome.records:
            self._say_on(
                screen,
                f"nothing captured; {len(outcome.failures)} slot(s) failed, "
                f"{len(outcome.unattempted)} unattempted",
                refused=True,
            )
            return
        if outcome.failures or outcome.unattempted:
            text = (
                f"{len(outcome.records)} captured, "
                f"{len(outcome.failures)} failed, "
                f"{len(outcome.unattempted)} unattempted. "
                f"Import captured valid subset?"
            )
            self.push_screen(
                ConfirmScreen(text),
                lambda yes: (
                    self._commit_library_capture(screen, outcome, notes)
                    if yes
                    else self._say_on(
                        screen,
                        "capture discarded; nothing stored",
                        refused=True,
                    )
                ),
            )
            return
        self._commit_library_capture(screen, outcome, notes)

    def _commit_library_capture(
        self,
        screen: XvLibraryScreen,
        outcome: Any,
        notes: Dict[Tuple[str, int], SlotNote],
    ) -> None:
        if self._library_screen is not screen or self._library_source is None:
            return
        items: List[CaptureItem] = []
        for captured in outcome.records:
            key = (captured.slot.bank_id, captured.slot.number)
            note = notes.get(key, SlotNote())
            name = libdb.CODEC.name(captured.body, captured.slot.kind).rstrip()
            items.append(
                CaptureItem(
                    # The bank-local display number (1-based), like the
                    # CLI and the file importer store it -- never a wire
                    # program change or a global index.
                    slot=captured.slot.number,
                    name=name,
                    record=captured.body,
                    kind=captured.slot.kind,
                    favourite=note.favourite,
                    rating=note.rating,
                    tags=note.tags,
                    note=note.note,
                    source_label=captured.slot.bank_id,
                )
            )
        failures: List[Tuple[int, str]] = [
            (failure.slot.number, str(failure.reason)) for failure in outcome.failures
        ]
        failures.extend(
            (slot.number, "not attempted: the sweep stopped")
            for slot in outcome.unattempted
        )
        busy = screen.refuse_if_busy()
        if busy is not None:
            self._say_on(screen, busy, refused=True)
            return
        self._library_source.stage(items, failures)
        screen.capture_staged()
        # The shared walk has copied the items into its own rows; a
        # second ``c`` must not re-insert the same sweep.
        self._library_source.clear()

    def request_library_jv_convert(
        self, screen: XvLibraryScreen, source: Any, path: str
    ) -> None:
        """Offer to convert a picked file's JV-1080 patches through the unit.

        Refused unless a bridge that can convert is connected and the
        write gate is armed: a conversion loads each patch into the
        edit buffer, which is the bounded temporary area the gate guards
        for previews too. The conversion itself runs in a worker; this
        method only asks, on the main thread.
        """
        if self._library_screen is not screen:
            self._say_on(screen, "this library is no longer the open one", refused=True)
            return
        if self._busy:
            self._say_on(screen, "busy", refused=True)
            return
        # Imported here, not at module scope, so importing this module
        # in demo mode does not pull in xv.bridge and rtmidi.
        from xv import importer

        patches = source.jv_patches
        count = len(patches)
        basename = os.path.basename(path)
        bridge = self.bridge
        if bridge is None or not hasattr(bridge, "convert_jv_patch"):
            summary = importer.jv_summary(
                count, source.jv_other, variants=tuple(p.variant for p in patches)
            )
            message = f"converting JV patches needs a connected XV-2020: {summary}"
            hint = importer.sibling_hint(path)
            if hint:
                message += f" Note: {hint}."
            self._say_on(screen, message, refused=True)
            return
        refusal = screen.preview_refusal()
        if refusal is not None:
            self._say_on(
                screen,
                f"{count} JV patch(es) in {basename}: converting "
                f"writes the unit's edit buffer; {refusal}",
                refused=True,
            )
            return
        minutes = max(1, round(count * 2 / 60))
        text = (
            f"{count} JV patch(es) in {basename}. Convert them "
            f"through the XV-2020? Each one is loaded into the edit "
            f"buffer, which is saved first and restored afterwards; "
            f"about {minutes} min."
        )
        if source.jv_other:
            summary = importer.jv_summary(count, source.jv_other)
            marker = "; not convertible: "
            if marker in summary:
                text += f" Not convertible: {summary.split(marker, 1)[1]}"
        self.push_screen(
            ConfirmScreen(text),
            lambda yes: (
                self._begin_library_jv(screen, patches, path)
                if yes
                else screen.say("JV conversion cancelled; nothing sent")
            ),
        )

    def _begin_library_jv(
        self, screen: XvLibraryScreen, patches: Any, path: str
    ) -> None:
        if self._library_screen is not screen or self.screen is not screen:
            self._say_on(screen, "this library is no longer the open one", refused=True)
            return
        if self._busy:
            self._say_on(screen, "busy", refused=True)
            return
        refusal = screen.preview_refusal()
        if refusal is not None:
            self._say_on(
                screen, f"JV conversion: {refusal}; nothing sent", refused=True
            )
            return
        # Set on the main thread, for the reason every other sweep in
        # this app says: a @work(thread=True) method returns at once and
        # would set the flag on its own thread.
        self._busy = True
        progress = CaptureProgressScreen(
            f"JV patches from {os.path.basename(path)}", len(patches)
        )
        token = object()
        self._library_token = token
        self._capture_cancels.add(progress.cancel)
        try:
            self.push_screen(progress)
        except Exception:
            self._capture_cancels.discard(progress.cancel)
            self._library_token = None
            self._busy = False
            raise
        self.call_after_refresh(
            self._start_library_jv, screen, patches, path, progress, token
        )

    def _start_library_jv(
        self,
        screen: XvLibraryScreen,
        patches: Any,
        path: str,
        progress: CaptureProgressScreen,
        token: object,
    ) -> None:
        if token is not self._library_token:
            return
        self._library_jv_worker(screen, patches, path, progress, token)

    def _authorize_library_jv(
        self, screen: XvLibraryScreen, progress: CaptureProgressScreen, token: object
    ) -> bool:
        """Recheck the UI-owned gate on the main thread at worker start."""
        if token is not self._library_token:
            return False
        if (
            self._closing
            or self._library_screen is not screen
            or self.screen is not progress
            or not self._busy
            or progress.cancel.is_set()
        ):
            refusal = "library conversion is no longer active"
        else:
            refusal = screen.preview_refusal()
        if refusal is None:
            return True
        self._retire_capture(progress, token)
        self._busy = False
        self._say_on(screen, f"JV conversion: {refusal}; nothing sent", refused=True)
        return False

    @work(thread=True)
    def _library_jv_worker(
        self,
        screen: XvLibraryScreen,
        patches: Any,
        path: str,
        progress: CaptureProgressScreen,
        token: object,
    ) -> None:
        """**MIDI only.** The screen and the staged import wait on the main thread.

        ``xv.jvconvert.convert`` snapshots the edit buffer and restores
        it itself; this worker only paces the bridge at the JV pace for
        the duration of the sweep and puts the previous gap back, so a
        conversion never leaves the unit paced at another sweep's gap.
        """
        from xv import jvconvert

        if not self.call_from_thread(
            self._authorize_library_jv, screen, progress, token
        ):
            return
        outcome = None
        failure: Optional[BaseException] = None
        try:
            with self._paced(jvconvert.JV_PACE):
                outcome = jvconvert.convert(
                    self.bridge,
                    patches,
                    cancel=progress.cancel,
                    closing=lambda: self._closing,
                    progress=lambda patch, done, total, fails, unatt: (
                        self.call_from_thread(
                            progress.update_progress,
                            done,
                            failures=fails,
                            unattempted=unatt,
                        )
                    ),
                    lock=self._bridge_lock,
                )
        except _BRIDGE_ERRORS as exc:
            failure = exc
        if failure is not None:
            self.call_from_thread(
                self._library_jv_failed,
                screen,
                progress,
                token,
                str(failure),
            )
        elif outcome is not None:
            self.call_from_thread(
                self._finish_library_jv, screen, progress, outcome, path, token
            )

    def _library_jv_failed(
        self,
        screen: XvLibraryScreen,
        progress: CaptureProgressScreen,
        token: object,
        message: str,
    ) -> None:
        retired = self._retire_capture(progress, token)
        self._busy = False
        if not retired:
            return
        self._say_on(screen, f"JV conversion failed: {message}", refused=True)

    def _finish_library_jv(
        self,
        screen: XvLibraryScreen,
        progress: CaptureProgressScreen,
        outcome: Any,
        path: str,
        token: object,
    ) -> None:
        retired = self._retire_capture(progress, token)
        self._busy = False
        if not retired:
            return
        if self._library_screen is not screen:
            return
        if outcome.snapshot_error:
            message = (
                "nothing sent: could not read the edit buffer first: "
                f"{outcome.snapshot_error}"
            )
            refused = True
        elif outcome.cancelled:
            message = "JV conversion cancelled; nothing staged"
            refused = True
        else:
            rows = jv_rows(outcome.records, path)
            if rows:
                screen.stage_import(rows)
            else:
                screen.stage_import()
            message = self._jv_converted_message(outcome)
            refused = False
        suffix, restore_refused = self._jv_restore_status(outcome)
        self._say_on(screen, message + suffix, refused=refused or restore_refused)

    @staticmethod
    def _jv_converted_message(outcome: Any) -> str:
        message = f"converted {len(outcome.records)} of {outcome.planned} JV patch(es)"
        if outcome.failures:
            message += f"; {len(outcome.failures)} failed"
        if outcome.stopped_by_timeout:
            message += f"; stopped, unit silent, {len(outcome.unattempted)} not sent"
        non_internal = sum(1 for record in outcome.records if record.non_internal)
        if non_internal:
            message += f"; {non_internal} use non-INT waves and may sound different"
        return message

    @staticmethod
    def _jv_restore_status(outcome: Any) -> Tuple[str, bool]:
        if outcome.restored is None:
            return "", False
        if outcome.restored:
            return "; edit buffer restored", False
        return (
            f"; WARNING: edit buffer NOT restored: {outcome.restore_detail}",
            True,
        )

    # --- library load: mapping, fence, backup, write ----------------------
    #
    # The order is stated once here and again in the worker, because it is
    # the safety property of the whole flow: the destination bank's NAMES
    # are read silently first (one request per slot, bodies not read), so
    # the mapping and the fence can name what a load would overwrite;
    # then arm-and-fire, then the worker takes the backup -- of that one
    # destination bank -- and writes. The fence is the user's consent to
    # the write, the worker's first act is the backup, and nothing is
    # written if it fails.

    def request_library_load(self, screen: XvLibraryScreen) -> None:
        """Open the load mapping for the rows on screen, or refuse plainly.

        The gate is checked here so a locked load costs a message rather
        than a screen; it is checked again after the mapping and again at
        the fence, because a gate that moves in between is exactly what
        an arm must not do. The items are built on the main thread by the
        screen, whose store is main-thread-only.
        """
        if self._library_screen is not screen:
            self._say_on(screen, "this library is no longer the open one", refused=True)
            return
        if self._busy:
            self._say_on(screen, "busy", refused=True)
            return
        refusal_fn = getattr(screen, "preview_refusal", None)
        refusal = (
            refusal_fn()
            if callable(refusal_fn)
            else "no write gate: the application did not pass one"
        )
        if refusal is not None:
            self._say_on(
                screen,
                "load: sending is not offered while the write gate is "
                f"locked -- {refusal}; this screen has no write path "
                "until the gate is armed (w)",
                refused=True,
            )
            return
        load_items = getattr(screen, "load_items", None)
        if not callable(load_items):
            self._say_on(
                screen,
                "load is not offered here: this screen has no write path "
                "to hand the selection to",
                refused=True,
            )
            return
        items = tuple(load_items())
        if not items:
            self._say_on(
                screen, "load: no records selected; nothing to load", refused=True
            )
            return
        kinds = {item.kind for item in items}
        if len(kinds) > 1:
            self._say_on(
                screen,
                f"load: mixed record kinds ({', '.join(sorted(kinds))}) "
                "selected; load one kind at a time -- patches into USER "
                "or rhythm sets into R-USER",
                refused=True,
            )
            return
        guess_fn = getattr(screen, "load_bank_guess", None)
        bank_id = guess_fn() if callable(guess_fn) else ""
        if not bank_id:
            self._say_on(
                screen,
                f"load: {', '.join(sorted(kinds))} record(s) cannot go "
                "into a user bank; the destination banks are USER "
                "(patch) and R-USER (rhythm)",
                refused=True,
            )
            return
        self._begin_library_load(screen, items, bank_id)

    def request_library_load_file(self, screen: XvLibraryScreen, path: str) -> None:
        """Open the load mapping for a picked file's patch/rhythm records.

        The file is read on the main thread: it is not MIDI and not the
        SQLite store, and refusing a file that holds nothing loadable is
        a message here rather than a screen the user must back out of.
        """
        if self._library_screen is not screen:
            self._say_on(screen, "this library is no longer the open one", refused=True)
            return
        if self._busy:
            self._say_on(screen, "busy", refused=True)
            return
        refusal_fn = getattr(screen, "preview_refusal", None)
        refusal = (
            refusal_fn()
            if callable(refusal_fn)
            else "no write gate: the application did not pass one"
        )
        if refusal is not None:
            self._say_on(
                screen,
                "load: sending is not offered while the write gate is "
                f"locked -- {refusal}; this screen has no write path "
                "until the gate is armed (w)",
                refused=True,
            )
            return
        # Imported here, not at module scope, for the reason the JV
        # conversion path gives: importing this module in demo mode must
        # not pull in xv.bridge and rtmidi.
        from xv import importer

        basename = os.path.basename(path)
        try:
            source = importer.read_import(path)
        except (OSError, ValueError) as exc:
            self._say_on(screen, f"load: cannot read {basename}: {exc}", refused=True)
            return
        records = [
            record for record in source.records if record.kind in ("patch", "rhythm")
        ]
        if not records:
            if source.records:
                counts: Dict[str, int] = {}
                for record in source.records:
                    counts[record.kind] = counts.get(record.kind, 0) + 1
                held = ", ".join(f"{counts[kind]} {kind}" for kind in sorted(counts))
            elif source.jv_patches:
                held = f"{len(source.jv_patches)} JV patch(es), not loadable directly"
            elif source.issues:
                held = source.issues[0].detail
            else:
                held = "no records at all"
            self._say_on(
                screen,
                f"load: {basename} holds no patch or rhythm records -- "
                f"it holds {held}; nothing loaded",
                refused=True,
            )
            return
        kinds = {record.kind for record in records}
        if len(kinds) > 1:
            self._say_on(
                screen,
                f"load: {basename} holds mixed record kinds "
                f"({', '.join(sorted(kinds))}); load one kind at a time "
                "-- patches into USER or rhythm sets into R-USER",
                refused=True,
            )
            return
        bank_id = "R-USER" if kinds == {"rhythm"} else "USER"
        items = tuple(
            SourceItem(
                kind=record.kind,
                body=bytes(record.body),
                name=libdb.CODEC.name(record.body, record.kind).rstrip(),
                source_label=record.area_label or source.format,
                source_slot=record.slot,
            )
            for record in records
        )
        self._begin_library_load(screen, items, bank_id, path)

    def _begin_library_load(
        self,
        screen: XvLibraryScreen,
        items: Tuple[SourceItem, ...],
        bank_id: str,
        path: Optional[str] = None,
    ) -> None:
        """Read the destination bank's names, then open the mapping.

        The mapping screen's ``current program`` column and the fence's
        ``replaces`` lines are only honest over the destination bank's
        real current names, so that bank's names are read -- silently,
        one request per slot, bodies not read -- before either screen
        opens. ``path`` is the picked file's path for a file load, and
        ``None`` for rows picked in the library; the read itself needs
        neither. A failed, cancelled or incomplete read stops here (see
        :meth:`_finish_library_load_read`): a fence that does not know
        what it overwrites must not open. Whether a slot already holds
        the record being loaded (``identical``) is decided later, after
        the backup has read the bodies.
        """
        if self._library_screen is not screen:
            self._say_on(screen, "this library is no longer the open one", refused=True)
            return
        if self._busy:
            self._say_on(screen, "busy", refused=True)
            return
        if bank_id not in ("USER", "R-USER"):
            self._say_on(
                screen,
                f"load: bank {bank_id!r} has no names-only reader; "
                "accepted banks are USER, R-USER; nothing loaded",
                refused=True,
            )
            return
        try:
            planned = banks.bank(bank_id).count
        except LookupError as exc:
            self._say_on(screen, f"load: {exc}; nothing loaded", refused=True)
            return
        # Set on the main thread, for the reason every other sweep in
        # this app says: a @work(thread=True) method returns at once and
        # would set the flag on its own thread.
        self._busy = True
        # ``CaptureProgressScreen`` prefixes the label with "Reading", so
        # the label is just the bank and what is being read from it:
        # "Reading USER names" -- not "Reading reading USER".
        progress = CaptureProgressScreen(
            f"{bank_id} names",
            planned,
            hint="reading names · esc/q cancel after this request",
        )
        token = object()
        self._library_token = token
        self._capture_cancels.add(progress.cancel)
        try:
            self.push_screen(progress)
        except Exception:
            self._capture_cancels.discard(progress.cancel)
            self._library_token = None
            self._busy = False
            raise
        self.call_after_refresh(
            self._start_library_load_read,
            screen,
            items,
            bank_id,
            progress,
            token,
        )

    def _start_library_load_read(
        self,
        screen: XvLibraryScreen,
        items: Tuple[SourceItem, ...],
        bank_id: str,
        progress: CaptureProgressScreen,
        token: object,
    ) -> None:
        if token is not self._library_token:
            return
        self._library_load_read_worker(screen, items, bank_id, progress, token)

    @work(thread=True)
    def _library_load_read_worker(
        self,
        screen: XvLibraryScreen,
        items: Tuple[SourceItem, ...],
        bank_id: str,
        progress: CaptureProgressScreen,
        token: object,
    ) -> None:
        """**MIDI only.** Read one user bank's names; the snapshot waits.

        ``xv.capture.read_names`` takes ``_bridge_lock`` itself, per
        request inside the bridge's name reader, so the lock is handed
        through rather than held around the whole sweep. Nothing is
        selected and nothing is written: this read exists only so the
        mapping and the fence can name what a load would replace. One
        request per slot -- a name, not a whole body -- so this is the
        cheap read; bodies (and with them any ``identical`` decision)
        come only with the post-fence backup.
        """
        from xv.capture import read_names

        outcome = None
        failure: Optional[BaseException] = None
        try:
            with self._paced(LIBRARY_SWEEP_GAP):
                outcome = read_names(
                    self.bridge,
                    bank_id,
                    cancel=progress.cancel,
                    closing=lambda: self._closing,
                    progress=lambda slot, done, total, fails, unatt: (
                        self.call_from_thread(
                            progress.update_progress,
                            done,
                            failures=fails,
                            unattempted=unatt,
                        )
                    ),
                    lock=self._bridge_lock,
                )
        except _BRIDGE_ERRORS as exc:
            failure = exc
        if failure is not None:
            self.call_from_thread(
                self._library_load_read_failed,
                screen,
                bank_id,
                progress,
                token,
                str(failure) or failure.__class__.__name__,
            )
        elif outcome is not None:
            self.call_from_thread(
                self._finish_library_load_read,
                screen,
                items,
                bank_id,
                progress,
                outcome,
                token,
            )

    def _library_load_read_failed(
        self,
        screen: XvLibraryScreen,
        bank_id: str,
        progress: CaptureProgressScreen,
        token: object,
        message: str,
    ) -> None:
        if not self._retire_capture(progress, token):
            return
        self._busy = False
        self._say_on(
            screen,
            f"load: could not read {bank_id}: {message}; nothing loaded",
            refused=True,
        )

    def _finish_library_load_read(
        self,
        screen: XvLibraryScreen,
        items: Tuple[SourceItem, ...],
        bank_id: str,
        progress: CaptureProgressScreen,
        outcome: Any,
        token: object,
    ) -> None:
        """Build the names snapshot from a complete read, or stop.

        A partial snapshot is refused whole, naming how many slots
        could not be read: opening the mapping over the slots that
        happened to answer would show ``unknown`` for the rest and
        dress that hole up as a fence that names what it overwrites.
        The snapshot carries names only -- ``bodies`` is empty, because
        bodies are not read here; they arrive with the backup after
        the fence, which is where ``identical`` is decided.
        """
        if not self._retire_capture(progress, token):
            return
        self._busy = False
        missing = outcome.planned - len(outcome.names)
        if outcome.cancelled:
            self._say_on(
                screen,
                f"load: reading {bank_id} cancelled after "
                f"{outcome.attempted}/{outcome.planned} request(s); "
                f"{missing} slot(s) could not be read; nothing loaded",
                refused=True,
            )
            return
        if outcome.failures or outcome.unattempted or missing:
            self._say_on(
                screen,
                f"load: could not read {bank_id} completely: "
                f"{len(outcome.failures)} failed, "
                f"{len(outcome.unattempted)} unattempted "
                f"({missing} slot(s) could not be read); "
                f"mapping not opened and nothing loaded",
                refused=True,
            )
            return
        if self._library_screen is not screen:
            self._say_on(screen, "this library is no longer the open one", refused=True)
            return
        snapshot = Snapshot(names=dict(outcome.names), bodies={})
        self.push_screen(
            LoadMapScreen(items, bank_id, snapshot),
            lambda choice: self._library_load_chosen(screen, items, choice, snapshot),
        )

    def _library_load_chosen(
        self,
        screen: XvLibraryScreen,
        items: Tuple[SourceItem, ...],
        choice: Optional[MappingChoice],
        snapshot: Snapshot,
    ) -> None:
        """After the mapping: fresh gate check, progress, then the fence.

        Arm-and-fire comes before the backup and the write (see the
        section note above). The fence is planned over the same snapshot
        the mapping screen showed -- names only, no bodies -- so its
        ``replaces`` lines name what will be destroyed, but no slot can
        be shown ``identical`` yet: that is decided after the backup,
        when the worker re-plans over the fresh backup snapshot (with
        bodies) before anything is sent. It stops if that re-plan would
        write a slot the fence did not show, or if a slot it will write
        no longer holds the name -- and, where the fence's snapshot had
        a body for it, the body -- that the fence's snapshot held.
        """
        if choice is None:
            self._say_on(screen, "load cancelled; nothing sent", refused=False)
            return
        if self._library_screen is not screen:
            self._say_on(screen, "this library is no longer the open one", refused=True)
            return
        if self._busy:
            self._say_on(screen, "busy", refused=True)
            return
        refusal = screen.preview_refusal()
        if refusal is not None:
            self._say_on(screen, f"load: {refusal}; nothing sent", refused=True)
            return
        try:
            plan = plan_map(items, choice.bank_id, choice.pairs, snapshot)
        except ValueError as exc:
            self._say_on(screen, f"load: {exc}; nothing sent", refused=True)
            return
        if not plan.writing:
            self._say_on(
                screen,
                "load: nothing to write -- no assigned slot needs a new "
                "record; nothing sent",
                refused=True,
            )
            return
        # Prepare the backup path before ``_busy``, the token and the
        # cancel registration are touched, so a failure here reports and
        # returns with ``_busy`` untouched. Preparing the path does not
        # create the (real) backup directory -- that happens only when
        # the fence is fired, in :meth:`_library_load_fired` -- so merely
        # opening the fence creates no folder. In an unnamed demo run
        # the path is in a fresh temporary directory as well -- a path
        # that does not exist yet, created the same way when the fence
        # is fired, so cancelling the fence leaves no empty folder.
        try:
            backup_path = self._load_backup_path(choice.bank_id)
        except Exception as exc:
            self._say_on(
                screen,
                f"load: could not prepare a backup path: {exc}; nothing sent",
                refused=True,
            )
            return
        # Set on the main thread, for the reason every other sweep in
        # this app says: a @work(thread=True) method returns at once and
        # would set the flag on its own thread.
        self._busy = True
        # The count covers the backup reads and then the writes against
        # the same ``planned``: the backup phase reports its own reads
        # (the destination bank only -- 128 USER slots or 4 R-USER
        # slots) first, and the write phase then reports its attempts
        # against the number of planned writes. The title and hint say
        # so, rather than calling the whole run a read.
        progress = CaptureProgressScreen(
            f"load {choice.bank_id}",
            len(plan.steps),
            title=f"Loading {choice.bank_id}",
            hint="backup, then writes · esc/q cancel after this request",
        )
        token = object()
        self._library_token = token
        self._capture_cancels.add(progress.cancel)
        try:
            self.push_screen(progress)
            self.push_screen(
                LoadFenceScreen(plan),
                lambda fired: self._library_load_fired(
                    screen,
                    items,
                    choice,
                    progress,
                    token,
                    backup_path,
                    fired,
                    plan,
                    snapshot,
                ),
            )
        except Exception:
            self._retire_capture(progress, token)
            self._busy = False
            raise

    def _library_load_fired(
        self,
        screen: XvLibraryScreen,
        items: Tuple[SourceItem, ...],
        choice: MappingChoice,
        progress: CaptureProgressScreen,
        token: object,
        backup_path: str,
        fired: Any,
        confirmed_plan: Any = None,
        confirmed_snapshot: Any = None,
    ) -> None:
        """The fence's answer: start the worker, or retire and say so."""
        if token is not self._library_token:
            return
        if not fired:
            retired = self._retire_capture(progress, token)
            self._busy = False
            if retired:
                self._say_on(
                    screen,
                    "load cancelled at the fence; nothing written",
                    refused=False,
                )
            return
        if (
            self._closing
            or self._library_screen is not screen
            or progress.cancel.is_set()
        ):
            retired = self._retire_capture(progress, token)
            self._busy = False
            if retired:
                self._say_on(
                    screen,
                    "load: no longer active; nothing sent",
                    refused=True,
                )
            return
        refusal = screen.preview_refusal()
        if refusal is not None:
            retired = self._retire_capture(progress, token)
            self._busy = False
            if retired:
                self._say_on(screen, f"load: {refusal}; nothing sent", refused=True)
            return
        # The load is confirmed, so now -- and only now -- create the
        # backup directory the prepared path lives in. Opening the fence
        # created nothing. A failure here retires the run and clears
        # ``_busy`` like every other refusal in this method, because the
        # token and cancel registration are already in place by now.
        backup_directory = os.path.dirname(backup_path)
        if backup_directory:
            try:
                os.makedirs(backup_directory, exist_ok=True)
            except OSError as exc:
                self._remove_empty_demo_load_dir(backup_path)
                retired = self._retire_capture(progress, token)
                self._busy = False
                if retired:
                    self._say_on(
                        screen,
                        f"load: could not prepare backup directory "
                        f"{backup_directory}: {exc}; nothing written",
                        refused=True,
                    )
                return
        self.call_after_refresh(
            self._start_library_load,
            screen,
            items,
            choice,
            progress,
            token,
            backup_path,
            confirmed_plan,
            confirmed_snapshot,
        )

    def _start_library_load(
        self,
        screen: XvLibraryScreen,
        items: Tuple[SourceItem, ...],
        choice: MappingChoice,
        progress: CaptureProgressScreen,
        token: object,
        backup_path: str,
        confirmed_plan: Any = None,
        confirmed_snapshot: Any = None,
    ) -> None:
        if token is not self._library_token:
            self._remove_empty_demo_load_dir(backup_path)
            return
        self._library_load_worker(
            screen,
            items,
            choice,
            progress,
            token,
            choice.bank_id,
            backup_path,
            confirmed_plan,
            confirmed_snapshot,
        )

    def _load_backup_path(self, bank_id: str) -> str:
        """A fresh backup path; never reused.

        Preparing the path does not create the backup directory -- in a
        real run the directory is created only when the fence is fired
        (see :meth:`_library_load_fired`), so opening the fence has no
        such side effect. A demo run with no backup directory named is
        the exception in one respect: its backup must never land in the
        real backup folder looking like a real backup, so its directory
        is a fresh temporary directory
        (``rxved-demo-load-<random>`` under the system temporary
        directory) -- named here but, like the real backup directory,
        created only when the fence is fired, so cancelling the fence
        leaves no empty folder behind. If the run is then stopped
        before anything is written (the backup is refused), the empty
        directory is removed again (see
        :meth:`_remove_empty_demo_load_dir`). An explicitly named backup
        directory is likewise honoured here even in demo, and the report
        names an unnamed demo backup as one in a temporary directory.
        """
        if self._demo and self._backup_dir is None:
            directory = os.path.join(
                tempfile.gettempdir(), f"rxved-demo-load-{uuid.uuid4().hex}"
            )
        else:
            directory = self.backup_dir()
        stamp = time.strftime("%Y%m%d-%H%M%S")
        path = os.path.join(directory, f"rxved-user-banks-{stamp}.db")
        counter = 1
        while os.path.exists(path):
            counter += 1
            path = os.path.join(directory, f"rxved-user-banks-{stamp}-{counter}.db")
        return path

    def _remove_empty_demo_load_dir(self, backup_path: str) -> None:
        """Remove an unnamed demo load's temporary directory iff it is empty.

        Only the directory :meth:`_load_backup_path` names for an
        unnamed demo run qualifies (``rxved-demo-load-*``), and
        ``os.rmdir`` refuses a non-empty directory, so a backup that
        was taken -- the file the report names -- always keeps its
        folder. This runs when a load is stopped before anything is
        written, as when the backup is refused, so the folder created
        when the fence was fired is not left empty behind.
        """
        if not (self._demo and self._backup_dir is None):
            return
        directory = os.path.dirname(backup_path)
        if not directory or not os.path.basename(directory).startswith(
            "rxved-demo-load-"
        ):
            return
        with contextlib.suppress(OSError):
            os.rmdir(directory)

    @work(thread=True)
    def _library_load_worker(
        self,
        screen: XvLibraryScreen,
        items: Tuple[SourceItem, ...],
        choice: MappingChoice,
        progress: CaptureProgressScreen,
        token: object,
        bank_id: str,
        backup_path: str,
        confirmed_plan: Any = None,
        confirmed_snapshot: Any = None,
    ) -> None:
        """**MIDI only.** Backup first, then write; report on the main thread.

        The order is the fence's: arm-and-fire already happened on the
        main thread, before this worker existed. The silent names read
        of the destination bank before the mapping names what the fence
        overwrites, but the backup file and the write still follow the
        consent: this worker's first act is the backup -- of the one
        destination bank being written, not all three user banks --
        and if it is refused nothing is written. The post-backup
        snapshot (names AND bodies, from the backup's records for that
        bank) and the re-plan over it are plain data built here; the
        screen and every store wait on the main thread. The lock handed
        to both the backup and the writer is the app's own bridge lock.
        For the backup it is forwarded by ``backup_user_banks`` through
        ``xv.capture`` to
        every ``read_record``, where the bridge takes it per block --
        around each block's request -- so a shutdown can step in
        between backup blocks (and reads) but never inside one. For
        the writes the same lock is taken by the bridge per block,
        around each block's send and its read-back, so a shutdown can
        step in between blocks but never inside one, and
        ``closing()`` is honoured between steps.
        """
        # Imported here, not at module scope, so importing this module
        # in demo mode does not pull in xv.bridge and rtmidi.
        from xv.userbackup import BackupRefused, backup_user_banks
        from xv.userwrite import write

        backup: Any = None
        failure_message = ""
        try:
            with self._paced(LIBRARY_SWEEP_GAP):
                backup = backup_user_banks(
                    self.bridge,
                    backup_path,
                    banks=[bank_id],
                    progress=lambda slot, done, total, fails, unatt: (
                        self.call_from_thread(
                            progress.update_progress,
                            done,
                            failures=fails,
                            unattempted=unatt,
                        )
                    ),
                    cancel=progress.cancel,
                    lock=self._bridge_lock,
                )
        except BackupRefused as exc:
            failure_message = str(exc)
        except _BRIDGE_ERRORS as exc:
            failure_message = str(exc) or exc.__class__.__name__
        if failure_message:
            self.call_from_thread(
                self._finish_library_load,
                screen,
                progress,
                token,
                None,
                None,
                backup_path,
                failure_message,
            )
            return
        # The post-backup snapshot, from the backup outcome's records
        # for the destination bank only (the backup read only that
        # bank; the filter keeps the snapshot to it regardless).
        names: Dict[int, str] = {}
        bodies: Dict[int, bytes] = {}
        for captured in backup.outcome.records:
            slot = captured.slot
            if slot.bank_id != bank_id:
                continue
            names[slot.number] = libdb.CODEC.name(captured.body, slot.kind).rstrip()
            bodies[slot.number] = bytes(captured.body)
        snapshot = Snapshot(names=names, bodies=bodies)
        plan: Any = None
        outcome: Any = None
        # Slots whose write was started, in write order, from the
        # writer's progress callback (called before each write). Only
        # this worker touches the list; it exists so that a device
        # error the writer lets propagate -- a plain ``ValueError`` or
        # ``RuntimeError`` -- can still be reported as the partial write
        # it is: every started slot before the last one completed, and
        # the last one is the slot in flight.
        started_slots: List[int] = []

        def write_progress(
            step: Any, attempted: int, planned: int, failures: int
        ) -> None:
            started_slots.append(step.slot)
            self.call_from_thread(
                progress.update_progress,
                attempted,
                failures=failures,
                unattempted=max(0, planned - attempted),
            )

        try:
            plan = plan_map(items, bank_id, choice.pairs, snapshot)
            if confirmed_plan is not None:
                confirmed_by_slot = {step.slot: step for step in confirmed_plan.writing}
                confirmed_slots = set(confirmed_by_slot)
                # The fence must name the record actually destroyed: for
                # every slot this re-plan will write, the name the
                # backup holds must still be the name the fence's
                # snapshot held -- the confirmed step's ``replaces``
                # and the snapshot's names for the slot. Bodies are
                # compared too, but only where the fence's snapshot HAS
                # a body for the slot: the names-only snapshot the TUI
                # now carries has none, so there the name compare is
                # the whole guard (a direct caller that passed bodies
                # still gets the body compare). A slot changed on the
                # unit since that read would otherwise be destroyed
                # under a name the user never saw confirmed -- stop
                # before writing, naming the slot and both names (the
                # finisher's message names the backup). This also
                # covers a slot that was ``identical`` at the fence
                # (a bodies-carrying snapshot): it is the
                # not-shown-a-write case below, said as the change it
                # is. A former write turning ``identical`` in this
                # re-plan needs no such stop: it is simply skipped.
                confirmed_any_by_slot = {
                    step.slot: step for step in confirmed_plan.steps
                }
                for fresh_step in plan.writing:
                    slot = fresh_step.slot
                    new_name = fresh_step.replaces
                    new_body = snapshot.bodies.get(slot)
                    if confirmed_snapshot is not None and (
                        slot in confirmed_snapshot.bodies
                        or slot in confirmed_snapshot.names
                        or slot in confirmed_any_by_slot
                    ):
                        confirmed_step = confirmed_any_by_slot.get(slot)
                        old_name = confirmed_snapshot.names.get(
                            slot, confirmed_step.replaces if confirmed_step else ""
                        )
                        name_differs = new_name != old_name
                        body_differs = (
                            slot in confirmed_snapshot.bodies
                            and confirmed_snapshot.bodies.get(slot) != new_body
                        )
                    elif slot in confirmed_by_slot:
                        old_name = confirmed_by_slot[slot].replaces
                        name_differs = new_name != old_name
                        body_differs = False
                    else:
                        continue
                    if name_differs or body_differs:
                        not_shown = (
                            f" (re-plan after backup would write slot(s) "
                            f"{slot:03d} that the fence did not show)"
                            if slot not in confirmed_slots
                            else ""
                        )
                        self.call_from_thread(
                            self._finish_library_load,
                            screen,
                            progress,
                            token,
                            None,
                            plan,
                            backup_path,
                            f"slot {slot:03d} changed on the unit "
                            "since it was read: "
                            f'"{markup_escape(old_name)}" -> '
                            f'"{markup_escape(new_name)}"{not_shown}; '
                            "nothing written",
                        )
                        return
                fresh_slots = {step.slot for step in plan.writing}
                if not fresh_slots.issubset(confirmed_slots):
                    extra = ", ".join(
                        f"{slot:03d}" for slot in sorted(fresh_slots - confirmed_slots)
                    )
                    self.call_from_thread(
                        self._finish_library_load,
                        screen,
                        progress,
                        token,
                        None,
                        plan,
                        backup_path,
                        "re-plan after backup would write slot(s) "
                        f"{extra} that the fence did not show; nothing written",
                    )
                    return
            with self._paced(LIBRARY_SWEEP_GAP):
                outcome = write(
                    self.bridge,
                    plan.steps,
                    cancel=progress.cancel,
                    closing=lambda: self._closing,
                    progress=write_progress,
                    lock=self._bridge_lock,
                )
        except _BRIDGE_ERRORS as exc:
            # ``xv.userwrite.write`` lets a plain device
            # ``ValueError``/``RuntimeError`` propagate, so there is no
            # outcome to report from. Hand the finisher what the
            # progress callback recorded instead: the slots written
            # before the failure, and the slot in flight (the last one
            # started), which may be partially written. With no slot
            # started the failure was not in a write -- planning, say --
            # and the finisher takes its plain failure path.
            in_flight_slot = started_slots[-1] if started_slots else None
            written_before = tuple(started_slots[:-1]) if started_slots else ()
            self.call_from_thread(
                self._finish_library_load,
                screen,
                progress,
                token,
                None,
                plan,
                backup_path,
                str(exc) or exc.__class__.__name__,
                partial_written_slots=written_before,
                partial_in_flight_slot=in_flight_slot,
            )
            return
        self.call_from_thread(
            self._finish_library_load,
            screen,
            progress,
            token,
            outcome,
            plan,
            backup_path,
            "",
        )

    def _finish_library_load(
        self,
        screen: XvLibraryScreen,
        progress: CaptureProgressScreen,
        token: object,
        outcome: Any,
        plan: Any,
        backup_path: str,
        failure_message: str = "",
        *,
        partial_written_slots: Tuple[int, ...] = (),
        partial_in_flight_slot: Optional[int] = None,
    ) -> None:
        """Retire the progress screen and report, on the main thread.

        On the main thread, like the JV conversion finisher: retire the
        progress screen, clear ``_busy``, then report. The changed-slot
        record (``<backup>.changed.json``) is written here too, through
        the shared writer in :mod:`xv.userbackup` -- the same file the
        CLI writes, and the one ``db-undo-load`` requires before it will
        offer the undo the report advertises. A record that could not be
        written is carried in the report and suppresses the undo line.

        The record is written before the progress screen's token is
        checked: writes may already have gone out, so a stale token
        must not skip the undo record for them. A stale token still
        clears ``_busy``; it only skips the screen and report work.
        """
        # Imported here, not at module scope, for the reason the worker
        # gives: importing this module in demo mode must not pull in
        # xv.bridge and rtmidi (xv.userbackup reaches it via xv.capture).
        from xv.userbackup import record_changed_slots

        # Only an unnamed demo backup is in a temporary directory (see
        # :meth:`_load_backup_path`); an explicitly named backup
        # directory is honoured even in demo and is not labelled so.
        demo_backup = self._demo and self._backup_dir is None
        record_message = ""
        partial = bool(
            failure_message and plan is not None and partial_in_flight_slot is not None
        )
        if partial:
            # A device error propagated out of the writer mid-sweep, so
            # there is no outcome: earlier slots were written and the
            # slot in flight may be partially written. Record every
            # started slot for undo -- the written-before slots and the
            # in-flight slot, in write order, no duplicates -- and
            # report a partial write, never a success. Recording the
            # in-flight slot is always safe: the undo re-plans against
            # a fresh read, so a slot that was not actually written
            # comes out ``identical`` and is skipped, while omitting it
            # could strand a damaged slot with no way back.
            recorded_slots: List[int] = []
            for slot in partial_written_slots:
                if slot not in recorded_slots:
                    recorded_slots.append(slot)
            if (
                partial_in_flight_slot is not None
                and partial_in_flight_slot not in recorded_slots
            ):
                recorded_slots.append(partial_in_flight_slot)
            record_message = record_changed_slots(
                backup_path, plan.bank_id, recorded_slots
            )
        elif not failure_message and outcome is not None and plan is not None:
            # Every slot whose write was started -- written and failed
            # alike, in write order: a failed slot's DT1 was sent, so it may
            # be half-written and must be undoable exactly like a verified
            # one. Written before the screen check, so the record exists
            # even if the library screen has gone.
            position = {step.slot: index for index, step in enumerate(plan.writing)}
            started = [result.step.slot for result in outcome.written] + [
                failure.step.slot for failure in outcome.failures
            ]
            started_slots = sorted(
                set(started), key=lambda slot: position.get(slot, len(position))
            )
            record_message = record_changed_slots(
                backup_path, plan.bank_id, started_slots
            )
        elif failure_message or outcome is None or plan is None:
            # Nothing was written (the backup was refused, or the
            # re-plan guard stopped the load): an unnamed demo load's
            # temporary folder, created when the fence was fired, is
            # empty and is removed -- unless a backup was taken into
            # it, in which case ``os.rmdir`` inside refuses and the
            # folder, with the backup the message names, stays.
            self._remove_empty_demo_load_dir(backup_path)
        retired = self._retire_capture(progress, token)
        self._busy = False
        if not retired:
            return
        if partial:
            if self._library_screen is not screen:
                return
            self.push_screen(
                ReportScreen(
                    "Load failed",
                    self._load_partial_report_body(
                        plan,
                        backup_path,
                        partial_written_slots,
                        partial_in_flight_slot,
                        failure_message,
                        record_message=record_message,
                        demo=demo_backup,
                    ),
                )
            )
            return
        if failure_message or outcome is None or plan is None:
            message = failure_message or "load failed"
            suffix = ""
            if backup_path and os.path.exists(backup_path):
                suffix = f"; backup taken at {backup_path}"
            self._say_on(screen, f"load failed: {message}{suffix}", refused=True)
            return
        if self._library_screen is not screen:
            return
        self.push_screen(
            ReportScreen(
                "Load report",
                self._load_report_body(
                    plan,
                    outcome,
                    backup_path,
                    record_message=record_message,
                    demo=demo_backup,
                ),
            )
        )

    @staticmethod
    def _load_partial_report_body(
        plan: Any,
        backup_path: str,
        written_slots: Tuple[int, ...],
        in_flight_slot: int,
        failure_message: str,
        *,
        record_message: str = "",
        demo: bool = False,
    ) -> str:
        """The partial-write report for a device error mid-sweep.

        Says which slots were written before the failure, that the slot
        in flight may be partially written, and where the backup is --
        and, like the load report, offers the undo only when the
        changed-slot record was actually written.
        """
        written_text = ", ".join(f"{slot:03d}" for slot in written_slots) or "none"
        lines = [
            f"load into {plan.bank_id} failed: {markup_escape(failure_message)}",
            f"partial write: {len(written_slots)} slot(s) written before "
            f"the failure: {written_text}",
            f"slot {in_flight_slot:03d} may be partially written: it was "
            "in flight when the device error happened",
            "",
            f"backup: {backup_path}",
        ]
        if demo:
            lines.append(
                "demo backup: this backup is in a temporary directory, "
                "not the real backup folder"
            )
        if record_message:
            lines.append(markup_escape(record_message))
        else:
            lines.append(f"undo: rxvcli db-undo-load {backup_path} --yes")
        return "\n".join(lines)

    @staticmethod
    def _load_report_body(
        plan: Any,
        outcome: Any,
        backup_path: str,
        *,
        record_message: str = "",
        demo: bool = False,
    ) -> str:
        """The load report: written, skipped, failed, mismatched, undo."""
        lines = [
            f"load into {plan.bank_id}: {len(outcome.written)} slot(s) written",
            f"skipped: {len(plan.identical)} identical step(s) "
            f"already held the record, "
            f"{len(plan.refused)} refused step(s)",
        ]
        for step in plan.refused:
            lines.append(
                f"refused slot {step.slot:03d} "
                f"({markup_escape(step.item.name)}): "
                f"{markup_escape(step.reason)}"
            )
        for failure in outcome.failures:
            line = (
                f"failed slot {failure.step.slot:03d} "
                f"({markup_escape(failure.step.item.name)}): "
                f"{markup_escape(failure.reason)}"
            )
            if failure.blocks_confirmed:
                line += (
                    f" ({failure.blocks_confirmed} block(s) confirmed; "
                    "may be partially written)"
                )
            lines.append(line)
        for result in outcome.written:
            if result.mismatched:
                lines.append(
                    f"slot {result.step.slot:03d} "
                    f"({markup_escape(result.step.item.name)}): "
                    "block(s) did not read back as sent: "
                    + ", ".join(markup_escape(label) for label in result.mismatched)
                )
        if outcome.unattempted:
            slots = ", ".join(f"{step.slot:03d}" for step in outcome.unattempted)
            lines.append(f"{len(outcome.unattempted)} slot(s) not attempted: {slots}")
        if outcome.cancelled:
            lines.append(
                "cancelled: the sweep stopped early; slots listed as "
                "not attempted were not sent"
            )
        if outcome.interrupted:
            lines.append(
                "interrupted: the sweep was interrupted; the slot in "
                "flight may be partially written"
            )
        if outcome.stopped_by_timeout:
            lines.append(
                "stopped: the unit went silent (timeout); remaining "
                "slots were not attempted"
            )
        lines.extend(("", f"backup: {backup_path}"))
        if demo:
            lines.append(
                "demo backup: this backup is in a temporary directory, "
                "not the real backup folder"
            )
        # The undo is offered only when its changed-slot record was
        # written; otherwise the record's own message says so instead.
        if record_message:
            lines.append(markup_escape(record_message))
        else:
            lines.append(f"undo: rxvcli db-undo-load {backup_path} --yes")
        return "\n".join(lines)

    def _cancel_library_captures(self) -> None:
        for cancel in list(self._capture_cancels):
            cancel.set()

    def action_help(self) -> None:
        self.push_screen(ReportScreen("rxved", f"{_build_line()}\n\n{_HELP}"))


def _build_line() -> str:
    """One line naming both builds: this tool, and the library under it.

    Both, because they are installed separately and only one of them is
    usually the bug -- one version number would send a reader down the
    wrong path. The words are rxved's; the facts are the library's
    (:func:`vinsynlib.build.build_of`), so the command line and the help
    screen cannot disagree later.

    A checkout names its commit. A release names its version, which is
    the identity the family tags -- there is no commit to name, and
    nothing here invents one.
    """
    parts = []
    for name, origin in (("rxved", __file__), ("vinsynlib", None)):
        build = build_of(name, origin=origin)
        where = build.version or "an unknown version"
        if build.commit:
            # The tag, when there is one pointing at the commit: "you are
            # on v0.4.1 exactly" answers a support question in a way a
            # sha alone does not.
            tagged = ""
            if build.tag:
                tagged = f", {build.tag.removeprefix('refs/tags/')}"
            where += f" ({build.commit[:7]}{tagged})"
        parts.append(f"{name} {where}")
    return "built from " + " and ".join(parts)


_HELP = """\
Two panes. Left: every bank the XV-2020 can be sent to. Right: that bank's
slots, with the three numbers that select each one.

  PC    Program Change            -- the byte on the wire, 0-based
  LSB   Bank Select LSB, CC#32    -- which bank within the kind
  MSB   Bank Select MSB, CC#0     -- what kind of thing (85 performance,
                                     86 rhythm, 87 patch, 92/93 SRX,
                                     120/121 GM)

They are shown in that order -- PC first, MSB last -- because that is the
order a sequencer asks for them on a MIDI track, and this screen exists to
be copied from. The synth receives them the other way round: both Bank
Select bytes must arrive BEFORE the program change, or the program change
lands in whatever bank was already selected.

The "#" column is what the synth's own display shows, and it is one more
than PC. Both are given because both are right, in different places: the
manual's tables number patches 001-128 and the MIDI byte runs 0-127.

Bank Select and Program Change are PER MIDI CHANNEL, so which channel you
send on decides what a select actually hits:

  PATCH mode     only the Patch Receive Channel selects anything. Every
                 other channel is ignored in silence.
  PERFORM mode   each of the 16 parts has its own receive channel and its
                 own patch. Several parts may share one channel, and then a
                 Program Change there changes all of them. The whole
                 performance is selected on the Performance Control Channel,
                 which is a separate setting again.

The line under the table says which mode the synth is in, which channel
rxved will send on, and what is currently on that channel -- read back from
the synth, not assumed. It re-reads whenever you change channel or select
something.

Keys
  arrows / tab   move; tab switches pane
  [ / ]          previous / next send channel      c  type a channel
  R              re-read everything, including each part's receive channel
  m              multi-mode setup: the 16 parts' patches and channels
                 (PERFORM mode only)
  M              sound mode: PATCH, PERFORM, GM1, GM2 or GS
  enter          select this slot ON THE SYNTH -- it will sound
  f              favourite / un-favourite
  v              cycle the right pane: all slots → this bank's favourites →
                 every favourite. The filtered views are the real table, so
                 enter still selects and f still un-favourites.
  t / n          tags / note (favourites only)
  *              rate this favourite, 0 to 5 stars (favourites only)
  V              filter by rating, exactly or at least -- and it stacks on
                 the favourites view and the category filter
  z / Z          undo / undo all (favourite toggles, tags, notes)
  C              filter by category — multi-select, and it stacks on top of
                 whichever favourites view is showing
  /              search names
  r              read this bank's names from the synth (USER banks only,
                 read-only, nothing is selected)
  s              scan this bank by selecting every slot -- the only way to
                 read preset and SRX names, and it plays the synth
  S              scan the whole device: the user banks, then every SRX
                 bank. The user banks are silent; the SRX banks play.
  D              discard the catalog and rebuild it from the synth. Asks
                 twice; favourites, ratings, tags and notes are untouched.
  x              probe for a fitted SRX card
  L              sysex library: import, capture and annotate the bank
                 selected in the left pane. w arms previews, l loads the
                 highlighted patch into the edit buffer (verified, never
                 stored), p auditions it. Nothing is sent to a stored
                 slot; `rxvcli db-restore` is that write.
  i              device identity     ?  this screen     q  quit

Names in bold were read from the synth. A trailing * means the synth
disagrees with the printed list -- normal for a USER bank somebody has
saved into, and the most useful thing on the screen.
"""


# --- entry point ------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = make_parser("rxved", "Terminal browser for the Roland XV-2020's sounds.")
    # --port and --scan are mutually exclusive here, and are added by hand
    # rather than by add_common_arguments for that reason: --scan says "do
    # not trust the remembered port", which is not a question --port can
    # also be answering, and a flag accepted and then ignored is worse than
    # no flag. The help text is still the family's, from vinsynlib.spec.
    #
    # This is the one place this tool's command line is not entirely
    # assembled by the shared helper. It is a real divergence and it is
    # deliberate: the group is this project's rule, not the family's.
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--port", default=None, help=flag_help("port"))
    group.add_argument(
        "--scan", action="store_true", default=False, help=flag_help("scan")
    )
    add_common_arguments(
        parser,
        port=False,
        scan=False,
        recv_port=True,
        channel=True,
        device_id=True,
        demo=True,
        timeout=True,
        catalog=True,
        config=True,
        favorites=True,
    )
    # --live-names and --backup-dir are rxved's own, and stay: they name
    # concepts this family has no opinion about -- where names read off a
    # synth are cached, and where performance backups go. A flag the family
    # has no contract for is not a flag the family should be given.
    parser.add_argument(
        "--live-names",
        default=None,
        help="where names read from the synth are kept between runs "
        "(default: beside the favourites database)",
    )
    parser.add_argument(
        "--backup-dir",
        default=None,
        help="where performance backups are written "
        "(default: alongside the favourites database)",
    )
    parser.add_argument(
        "--db",
        default=None,
        metavar="PATH",
        help="the sysex library file (default: beside the favourites "
        "database; a demo with no path uses memory)",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    # The family's range checks, before anything is opened: a mistyped
    # channel costs a message rather than a wrong program change sent to a
    # live instrument, and a wrong channel is not an error anywhere -- the
    # synth simply plays nothing, or something else does.
    validate_common(args)
    channel = (args.channel - 1) if args.channel is not None else None

    # --device-id is a byte family-wide, because that is what a SysEx device
    # ID is in most of these protocols. This one is not: the XV-2020
    # *displays* it as 17-32, and :func:`xv.messages.device_id_byte` takes a
    # panel number and refuses a wire byte. So the shared check is followed
    # by this unit's own, which is the one that can say so.
    if args.device_id is not None and not 17 <= args.device_id <= 32:
        sys.exit("error: --device-id is 17-32, as the panel shows it")

    if args.demo:
        from rxved.demo import DemoBridge

        bridge = DemoBridge(channel=channel or 0)
        config_path = None
    else:
        # Before any port is opened: SIGTERM otherwise ends the process where
        # it stands, leaving the port open and the synth composing an answer
        # nobody will read. See xv.bridge.install_clean_exit.
        from xv import bridge as b

        b.install_clean_exit()
        config_path = args.config or b.DEFAULT_CONFIG_PATH
        if channel is None:
            channel = b.load_channel(config_path) or 0
        kwargs = {}
        if args.timeout is not None:
            kwargs["timeout"] = args.timeout
        try:
            if args.port:
                device_id = (
                    args.device_id
                    if args.device_id is not None
                    else (b.load_device_id(config_path) or 17)
                )
                bridge = b.XvBridge.standard(
                    args.port,
                    recv_port_name=args.recv_port,
                    device_id=device_id,
                    channel=channel,
                    **kwargs,
                )
            else:
                bridge = b.XvBridge.connect(
                    config_path=config_path,
                    channel=channel,
                    scan=args.scan,
                    on_try=lambda name: print(f"  probing {name}...", file=sys.stderr),
                    **kwargs,
                )
        except _BRIDGE_ERRORS as exc:
            sys.exit(f"error: {exc}")

    from rxved.favorites import Favorites

    catalog = cat.load(args.catalog)
    # Before the app is built, so the first frame already shows the names the
    # synth gave last time. Waiting for the hardware read to come back would
    # mean opening on the printed list and correcting it a moment later,
    # which is the flicker this exists to remove -- and for a USER bank the
    # printed list is not a rough version of the truth, it is a different
    # bank's worth of names.
    livenames.apply_to(catalog, args.live_names)
    try:
        favorites = Favorites(args.favorites)
    except (_BRIDGE_ERRORS, sqlite3.Error) as exc:
        # _migrate refuses a database written by a newer build, which is the
        # right refusal, and sqlite3 raises on a file that is not a database
        # at all. Every other startup failure here leaves by sys.exit; these
        # two used to print a traceback.
        raise SystemExit(f"error: {exc}")

    app = RxvedApp(
        bridge,
        favorites=favorites,
        catalog=catalog,
        channel=channel or 0,
        backup_dir=args.backup_dir,
        config_path=config_path,
        live_names_path=args.live_names or livenames.default_path(),
        demo=args.demo,
        offer_scan=not args.demo,
        library_path=args.db,
        favorites_explicit=(not args.demo or args.favorites is not None),
    )
    # Where `D` writes a rebuilt catalog back. The default when no --catalog
    # was given is the same file `cat.load` read, so a rebuild replaces what
    # it started from rather than a path nobody named.
    app._catalog_path = args.catalog or cat.DEFAULT_CATALOG_PATH
    try:
        app.run()
    finally:
        _close_when_idle(app, bridge)
        app.close_library()
        favorites.close()
    return 0


#: How long shutdown waits for an in-flight exchange to finish. Generous: a
#: bank scan is one select-and-read per slot and a worker mid-sweep needs
#: seconds, not milliseconds.
SHUTDOWN_GRACE = 8.0


def _close_when_idle(app, bridge, grace: float = SHUTDOWN_GRACE) -> None:
    """Close the bridge, but not while a worker is mid-exchange.

    Ported from s3ked, along with the finding behind it: closing the port
    tidily is not enough. The application's bridge calls run in worker
    threads, and unwinding the main thread closes the port underneath a
    worker that has sent a request and is waiting for the answer -- leaving
    the instrument composing a reply for a listener that has gone. In the
    sibling project that state wedged an S3000XL until it was power cycled.

    So this takes the same lock every bridge call takes, and waits -- but
    boundedly, because a hung worker must not hold the process open forever.
    """
    lock = getattr(app, "_bridge_lock", None)
    # Ask a library sweep to stop before waiting on the lock: capture
    # checks this cancel between blocks, and each block holds the lock
    # only for its own request, so the grace below is ample.
    cancel_captures = getattr(app, "_cancel_library_captures", None)
    if callable(cancel_captures):
        cancel_captures()
    # Tell a background worker to stop starting new work, before waiting on
    # it -- otherwise quitting during the startup bank read waits for all
    # three banks to finish.
    app._closing = True
    acquired = False
    if lock is not None:
        acquired = lock.acquire(timeout=grace)
    try:
        bridge.close()
    finally:
        if acquired:
            lock.release()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
