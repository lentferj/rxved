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

"""The one modal a device sweep owns: progress, with a cancel that waits.

Ported from emorphed's reviewed capture modal. A capture here is a silent
read of the user banks by information request: nothing is selected, so
nothing plays, but the sweep is still slow enough that the screen must stay
honest about what is happening and let the user stop after the request in
flight. This widget does no MIDI and touches no database; it holds a
cancellation event the worker checks between requests, and it refuses to
disappear until the worker says the sweep has ended.

**It owns every key it sees.** The browser's own bindings -- ``q`` to quit,
``enter`` to select a sound -- must not fire underneath a capture. The modal
stops every key; ``esc``/``q`` ask to cancel, and even those wait for the
in-flight request.

The counts it shows are the worker's own numbers -- attempted of planned,
failures so far, and slots not attempted -- so a sweep that stalled,
failed or was cancelled never reports a bare fraction that hides why it
stopped.
"""

from __future__ import annotations

import threading
from typing import Any, ClassVar

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.events import Key
from textual.screen import ModalScreen
from textual.widgets import Label, Static

__all__ = ["CaptureProgressScreen"]


class CaptureProgressScreen(ModalScreen[None]):
    """Progress for one device sweep, and a cooperative cancel."""

    DEFAULT_CSS = """
    CaptureProgressScreen { align: center middle; background: $surface; }
    CaptureProgressScreen > Vertical {
        width: 70%; height: 12; border: thick $accent;
        background: $surface; padding: 1 2;
    }
    CaptureProgressScreen .hint { color: $text-muted; }
    """

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "request_cancel", "Cancel"),
        Binding("q", "request_cancel", "Cancel"),
    ]

    def __init__(
        self,
        label: str,
        planned: int,
        *,
        title: str | None = None,
        hint: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        #: The sweep's cooperative stop. The worker checks it between
        #: requests; it is never used to close a port underneath a read.
        self.cancel = threading.Event()
        self._label = label
        self._planned = planned
        #: Optional title/hint overrides, for a sweep that is not a silent
        #: read (the library load backs up, then writes). ``None`` keeps
        #: the reading wording this screen was built for.
        self._title = title
        self._hint = hint
        self._attempted = 0
        self._failures = 0
        self._unattempted = 0
        self._cancelling = False

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Label("", id="capture-title")
            yield Static("", id="capture-counts")
            yield Static(
                self._hint
                if self._hint is not None
                else "silent reads · esc/q cancel after this request",
                id="capture-hint",
                classes="hint",
            )

    def on_mount(self) -> None:
        title = self._title if self._title is not None else f"Reading {self._label}"
        self.query_one("#capture-title", Label).update(title)
        self._show()

    def _show(self) -> None:
        # Deliberately not named `_render`: Textual's Widget already has a
        # `_render` method, and shadowing it would corrupt the display
        # instead of painting these counts.
        state = "cancelling…" if self._cancelling else ""
        self.query_one("#capture-counts", Static).update(
            f"{self._attempted}/{self._planned} requested · "
            f"{self._failures} failed · {self._unattempted} unattempted"
            + (f" · {state}" if state else "")
        )

    def update_progress(
        self,
        attempted: int,
        *,
        failures: int = 0,
        unattempted: int = 0,
    ) -> None:
        """The worker's main-thread report between requests."""
        self._attempted = attempted
        self._failures = failures
        self._unattempted = unattempted
        self._show()

    def action_request_cancel(self) -> None:
        """Ask the worker to stop; stay mounted until it actually does."""
        self._cancelling = True
        self.cancel.set()
        self._show()

    def on_key(self, event: Key) -> None:
        """Stop every key the browser below would otherwise act on."""
        event.stop()
        if event.key in ("escape", "q"):
            self.action_request_cancel()
