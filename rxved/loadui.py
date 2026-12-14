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

"""The load mapping screen and the arm-then-fire fence.

Two modals, neither of which sends anything. The first maps the source
records onto destination slots in the user banks, one row per source
record, with the live free/identical/refused state from the planner;
the second names what the load will overwrite and requires arm-then-fire,
the way :class:`rxved.screens.StoreScreen` does.

Both follow the family's fence rule: opening sends nothing, arming sends
nothing, firing is a different key and only while armed, and a stray
key disarms because an arm that survives a stray key is aimed where
nobody is looking.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, ClassVar

from rich.markup import escape as markup_escape
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.events import Key
from textual.screen import ModalScreen
from textual.widgets import DataTable, Static

from xv import banks, restore
from xv.importplan import LoadPlan, Snapshot, SourceItem, plan_map

__all__ = ["LoadFenceScreen", "LoadMapScreen", "MappingChoice"]


@dataclass(frozen=True)
class MappingChoice:
    """What the mapping screen accepted: the pairs and the bank they target."""

    bank_id: str
    pairs: tuple[tuple[int, int], ...]  # (source index, 1-based slot), in source order


class LoadMapScreen(ModalScreen[MappingChoice | None]):
    """Map source records onto destination slots in one of the user banks.

    One row per source record, in source order: ``#``, ``name``,
    ``target`` (the assigned slot, or an em dash when unassigned),
    ``state`` and ``target now`` (the current name from the snapshot, or
    ``unknown`` when the snapshot has none). The state and target-now
    columns come from :meth:`plan`, recomputed whenever the assignment
    changes, so the screen and the planner can never disagree. A planner
    refusal shows ``refused`` in the state cell and its reason in the
    status line under the table.

    The keys: ``space`` assigns the cursor row to the lowest free slot,
    typed digits then ``enter`` set the cursor row's slot,
    ``u`` unassigns the cursor row, ``A`` assigns every unassigned row
    in source order, ``ctrl+s`` accepts when every row is assigned, no
    slot is used twice and the plan has no refusal.
    """

    DEFAULT_CSS = """
    LoadMapScreen { align: center middle; }
    LoadMapScreen > Vertical {
        width: 88; height: 80%; border: thick $accent;
        background: $surface; padding: 1 2;
    }
    LoadMapScreen DataTable { height: 1fr; }
    LoadMapScreen .hint { color: $text-muted; }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "cancel", "Cancel"),
        Binding("q", "cancel", "Cancel"),
        Binding("space", "assign", "Assign"),
        Binding("u", "unassign", "Unassign"),
        Binding("A", "assign_all", "All"),
        Binding("ctrl+s", "accept", "Import"),
        # `enter` is committed by the mapping screen even while the
        # DataTable is focused: the table would otherwise select a row.
        Binding("enter", "commit_target", "Commit", priority=True),
    ] + [
        Binding(str(digit), f"type_digit('{digit}')", show=False) for digit in range(10)
    ]

    def __init__(
        self,
        items: Sequence[SourceItem],
        bank_id: str,
        snapshot: Snapshot,
        *,
        initial: Sequence[tuple[int, int]] = (),
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        if bank_id not in restore.DESTINATION_BANKS:
            accepted = ", ".join(restore.DESTINATION_BANKS)
            raise ValueError(
                f"{bank_id!r} is not a destination bank; accepted banks: {accepted}"
            )
        self._items: tuple[SourceItem, ...] = tuple(items)
        self._bank_id = bank_id
        self._snapshot = snapshot
        #: The assignment: source index -> 1-based destination slot.
        self._assignment: dict[int, int] = {}
        for index, slot in initial:
            if not 0 <= index < len(self._items):
                raise ValueError(
                    f"item index {index} is outside the selection "
                    f"of {len(self._items)} item(s)"
                )
            self._assignment[index] = slot
        #: Digits typed but not yet committed with `enter`.
        self._entry: str = ""
        #: The last message said under the table, and whether a refusal is
        #: forcing it to stay (see `_render_status`).
        self._message: str = ""
        self._forced: bool = False

    # --- the planner-facing API ------------------------------------------

    def mapping(self) -> tuple[tuple[int, int], ...]:
        """The current assignment as (source index, slot) pairs, source order."""
        return tuple(
            (index, self._assignment[index]) for index in sorted(self._assignment)
        )

    def plan(self) -> LoadPlan:
        """The plan for the current assignment, over the current snapshot."""
        return plan_map(self._items, self._bank_id, self.mapping(), self._snapshot)

    # --- layout -----------------------------------------------------------

    def compose(self) -> ComposeResult:
        with Vertical(id="map-outer"):
            yield Static(f"Load into {self._bank_id}", id="map-title")
            yield DataTable(id="map-table", cursor_type="row", zebra_stripes=True)
            yield Static("", id="map-status")
            yield Static(
                "[dim]space assign · type a slot number, then enter · "
                "u unassign · A assign all · ctrl+s accept · esc/q cancel[/dim]",
                classes="hint",
                id="map-legend",
            )

    def on_mount(self) -> None:
        table = self.query_one("#map-table", DataTable)
        for label in ("#", "name", "target", "state", "target now"):
            table.add_column(label)
        self._fill()
        table.focus()

    # --- rows -------------------------------------------------------------

    def _rows(self) -> list[list[str]]:
        plan = self.plan()
        by_index = {step.index: step for step in plan.steps}
        rows: list[list[str]] = []
        for index, item in enumerate(self._items):
            assigned = index in self._assignment
            target = str(self._assignment[index]) if assigned else "—"
            if not assigned:
                state = "free"
            else:
                step = by_index.get(index)
                # "write" | "identical" | "refused": the short state word in
                # the cell; its reason (when refused) is under the table.
                state = "free" if step is None else step.state
            # What the target slot currently holds; an unassigned row
            # shows what its default slot (its position in source order)
            # holds, so the snapshot's names are still visible.
            slot = self._assignment[index] if assigned else index + 1
            now = self._snapshot.names.get(slot, "unknown")
            rows.append(
                [
                    str(index + 1),
                    markup_escape(item.name),
                    target,
                    state,
                    markup_escape(now),
                ]
            )
        return rows

    def _fill(self) -> None:
        table = self.query_one("#map-table", DataTable)
        where = table.cursor_row if table.row_count else None
        table.clear()
        for row in self._rows():
            table.add_row(*row)
        if where is not None and where < table.row_count:
            table.move_cursor(row=where)
        self._render_status()

    # --- keys -------------------------------------------------------------

    #: Keys with their own bindings, so a stray character buffered for the
    #: next `enter` never swallows one of them.
    _BOUND_KEYS = frozenset({"q", "u", "A"})

    def on_key(self, event: Key) -> None:
        # Digits arrive through their bindings (`action_type_digit`); any
        # other single printable character that is not a bound key is
        # buffered too, so `enter` can refuse it as not a number rather
        # than staying silent.
        key = event.key
        if len(key) == 1 and key not in self._BOUND_KEYS and not key.isdigit():
            self._entry += key
            self._say(f"target {self._entry}")

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        # Digits typed are for the row they were typed on; moving the
        # cursor discards them (and changes no assignment).
        if event.data_table.id == "map-table":
            self._entry = ""

    def _cursor_index(self) -> int | None:
        table = self.query_one("#map-table", DataTable)
        row = table.cursor_row
        if 0 <= row < len(self._items):
            return row
        return None

    def _capacity(self) -> int:
        return banks.bank(self._bank_id).count

    def _lowest_free(self, used: set[int]) -> int | None:
        for slot in range(1, self._capacity() + 1):
            if slot not in used:
                return slot
        return None

    def _assign(self, index: int, slot: int) -> None:
        self._assignment[index] = slot
        self._entry = ""
        self._fill()
        self._say(f"row {index + 1} -> slot {slot}")

    # --- action_ methods ----------------------------------------------------

    def action_cancel(self) -> None:
        self.dismiss(None)

    def action_type_digit(self, digit: str) -> None:
        """A typed digit, held until `enter` commits the number."""
        self._entry += digit
        self._say(f"target {self._entry}")

    def action_assign(self) -> None:
        index = self._cursor_index()
        if index is None:
            self._say("no source record selected", refused=True)
            return
        # The lowest slot no *other* row holds: the cursor row's own slot
        # does not count against it.
        used = {slot for other, slot in self._assignment.items() if other != index}
        slot = self._lowest_free(used)
        if slot is None:
            self._say(f"no free destination slot in 1-{self._capacity()}", refused=True)
            return
        self._assign(index, slot)

    def action_unassign(self) -> None:
        index = self._cursor_index()
        if index is None:
            return
        self._entry = ""
        if index in self._assignment:
            del self._assignment[index]
            self._fill()
            self._say(f"unassigned row {index + 1}")
        else:
            self._say(f"row {index + 1} is not assigned")

    def action_assign_all(self) -> None:
        self._entry = ""
        used = set(self._assignment.values())
        assigned = 0
        for index in range(len(self._items)):
            if index in self._assignment:
                continue
            slot = self._lowest_free(used)
            if slot is None:
                break
            self._assignment[index] = slot
            used.add(slot)
            assigned += 1
        if assigned == 0:
            self._say(f"no free destination slot in 1-{self._capacity()}", refused=True)
            return
        self._fill()
        remaining = len(self._items) - len(self._assignment)
        if remaining:
            self._say(
                f"assigned {assigned} record(s); no free slot in "
                f"1-{self._capacity()} for the {remaining} remaining",
                refused=True,
            )
        else:
            self._say(f"assigned {assigned} record(s) to free slots")

    def action_accept(self) -> None:
        problems = self._accept_problems()
        if problems:
            self._say("; ".join(problems), refused=True)
            return
        pairs = tuple(
            (index, self._assignment[index]) for index in range(len(self._items))
        )
        self.dismiss(MappingChoice(bank_id=self._bank_id, pairs=pairs))

    def action_commit_target(self) -> None:
        # The entry is spent either way: a refused number must not poison
        # the next one typed.
        entry, self._entry = self._entry, ""
        if not entry:
            return
        index = self._cursor_index()
        if index is None:
            self._say("no source record selected", refused=True)
            return
        try:
            slot = int(entry)
        except ValueError:
            self._say(f"{entry!r} is not a number", refused=True)
            return
        capacity = self._capacity()
        if not 1 <= slot <= capacity:
            self._say(f"target must be 1-{capacity}, not {slot}", refused=True)
            return
        self._assign(index, slot)

    # --- refusal checks ---------------------------------------------------

    def _accept_problems(self) -> list[str]:
        problems: list[str] = []
        for index in range(len(self._items)):
            if index not in self._assignment:
                problems.append(f"row {index + 1} is unassigned")
        plan = self.plan()
        for step in plan.refused:
            problems.append(
                f"row {step.index + 1} cannot use slot {step.slot}: {step.reason}"
            )
        slots: dict[int, list[int]] = {}
        for index, slot in self._assignment.items():
            slots.setdefault(slot, []).append(index)
        for slot, indexes in slots.items():
            if len(indexes) > 1:
                problems.append(f"slot {slot} is used twice")
        return problems

    # --- messages -----------------------------------------------------------

    def _render_status(self) -> None:
        """The status line under the table.

        A planner refusal always shows its reason here, unless the last
        thing said was a refusal forcing its own wording (the accept
        refusal names a duplicated slot the planner's reason only implies).
        """
        refused = self.plan().refused
        if refused and not self._forced:
            text = "; ".join(f"row {step.index + 1}: {step.reason}" for step in refused)
        else:
            text = self._message
        self.query_one("#map-status", Static).update(markup_escape(text))

    def _say(self, message: str, *, refused: bool = False) -> None:
        self._message = message
        self._forced = refused
        self._render_status()
        if refused:
            notify = getattr(self.app, "notify_status", None)
            if callable(notify):
                notify(message, refused=True)


class LoadFenceScreen(ModalScreen[bool]):
    """The fence for a load: name what it overwrites, arm, then fire.

    The rule, as the StoreScreen states it: opening sends nothing,
    arming sends nothing, firing is a different key and only while
    armed, and any other key disarms, because an arm that survives a
    stray key is aimed where nobody is looking.
    """

    DEFAULT_CSS = """
    LoadFenceScreen { align: center middle; }
    LoadFenceScreen > Vertical {
        width: 76; height: auto; max-height: 80%; border: thick $error;
        background: $surface; padding: 1 2;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "cancel", "Cancel"),
        Binding("q", "cancel", "Cancel"),
        Binding("a", "arm", "Arm", show=False),
        # Deliberately not Enter, and deliberately not next to "a": the fire
        # key should not be the one a finger is already resting on.
        Binding("w", "fire", "Load", show=False),
    ]

    def __init__(self, plan: LoadPlan, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        if not plan.writing:
            raise ValueError("plan has no writing steps: nothing to fire")
        self._plan = plan
        self._armed = False

    # --- layout ---------------------------------------------------------

    def compose(self) -> ComposeResult:
        with Vertical(id="fence-outer"):
            yield Static("\n".join(self._body_lines()), id="fence-body")
            yield Static("", id="fence-status")

    # --- display ----------------------------------------------------------

    def _body_lines(self) -> list[str]:
        plan = self._plan
        lines = [f"Load into {plan.bank_id}"]
        writing = plan.writing
        lines.append(f"{len(writing)} slot(s) will be overwritten")
        for step in writing:
            if step.replaces:
                lines.append(f'slot {step.slot:03d}: "{markup_escape(step.replaces)}"')
            else:
                lines.append(f"slot {step.slot:03d}: unknown")
        if self._armed:
            slots = ", ".join(f"{step.slot:03d}" for step in writing)
            lines.append(
                f"Armed: pressing w overwrites exactly slots {slots}; "
                "the whole three-bank backup is taken first."
            )
        return lines

    def _refresh(self) -> None:
        body = self.query_one("#fence-body", Static)
        body.update("\n".join(self._body_lines()))

    # --- keys -------------------------------------------------------------

    def on_key(self, event: Key) -> None:
        # This screen owns every key: an arm must not survive a stray
        # keystroke. The bound keys (escape/q cancel, a arms, w fires) are
        # left to their bindings; anything else -- enter included, and "a"
        # pressed while already armed -- stops here and disarms.
        if event.key in ("escape", "q", "w"):
            return
        if event.key == "a" and not self._armed:
            return
        event.stop()
        if self._armed:
            self._disarm()

    # --- actions -----------------------------------------------------------

    def action_cancel(self) -> None:
        self.dismiss(False)

    def action_arm(self) -> None:
        self._armed = True
        self._refresh()
        self.query_one("#fence-status", Static).update("")

    def action_fire(self) -> None:
        # The guard lives here as well as in `on_key`: a fire key that
        # reaches its action unarmed is a refusal, never a dismissal.
        if not self._armed:
            self._say("not armed — press a first")
            return
        self.dismiss(True)

    def _disarm(self) -> None:
        self._armed = False
        self._refresh()
        self.query_one("#fence-status", Static).update("disarmed — press a to arm")

    def _say(self, message: str) -> None:
        self.query_one("#fence-status", Static).update(markup_escape(message))
        notify = getattr(self.app, "notify_status", None)
        if callable(notify):
            notify(message, refused=True)
