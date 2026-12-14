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
record, with the live unassigned/overwrite/write/identical/refused
state from the planner;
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
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.events import Key
from textual.screen import ModalScreen
from textual.widgets import DataTable, Static

from xv import banks, restore
from xv.importplan import LoadPlan, Snapshot, SourceItem, Step, plan_map

__all__ = ["LoadFenceScreen", "LoadMapScreen", "MappingChoice", "holds_real_program"]


def holds_real_program(name: str) -> bool:
    """Whether ``name`` looks like a real program worth warning about.

    This is a name-based heuristic for the DISPLAY only: it decides
    whether a write is shown as a red ``overwrite`` or quietly as a
    ``write`` into an empty slot. It is not a safety decision. A user
    can have saved a real patch under the name ``INIT PATCH``, so the
    fence still lists every slot to be written regardless of what this
    helper says.

    The rule, on the destination's current name (``Step.replaces``):

    * empty or whitespace-only: not a real program;
    * stripped, case-insensitive, starting with ``INIT`` followed by
      the end of the name or a space (``INIT PATCH``, ``INIT RHYTHM``,
      ``INIT PERFORM`` ...): not a real program;
    * the word ``unknown`` (no name was read): a real program --
      conservative, because when we cannot tell, we warn;
    * anything else: a real program.
    """
    stripped = name.strip()
    if not stripped:
        return False
    upper = stripped.upper()
    return not (upper == "INIT" or upper.startswith("INIT "))


@dataclass(frozen=True)
class MappingChoice:
    """What the mapping screen accepted: the pairs and the bank they target."""

    bank_id: str
    pairs: tuple[tuple[int, int], ...]  # (source index, 1-based slot), in source order


class LoadMapScreen(ModalScreen[MappingChoice | None]):
    """Map source records onto destination slots in one of the user banks.

    This screen sends nothing: it only builds the assignment the caller
    then fences and writes. It is laid out as two independently
    scrollable panes side by side, because a source selection can run
    to several thousand records and, in a single table, scrolling down
    the source rows took the destination slots out of sight -- exactly
    the slots whose current contents the user must see before deciding
    where a record goes.

    The left (source) pane has one row per source record, in source
    order: ``#``, ``name``, ``target`` (the assigned slot, or an em
    dash when unassigned) and ``state``. The right (destination) pane
    has one row per slot in the destination bank (1..capacity):
    ``#`` and ``current program`` (the snapshot's name for that slot,
    or ``unknown`` when the snapshot has none). The state column comes
    from :meth:`plan`, recomputed whenever the assignment changes, so
    the screen and the planner can never disagree. The state cell is
    one of ``unassigned`` (dim), ``overwrite`` (bold red, when the
    target slot holds a real program per :func:`holds_real_program`),
    ``write`` (into an empty slot), ``identical`` (dim) or ``refused``
    (red). A planner refusal shows ``refused`` in the state cell and
    its reason in the status line under the panes; the status line
    also names an overwrite of the highlighted row. A mapped
    destination slot is marked by bolding its ``#`` cell -- bold red
    when its write will overwrite a real program -- no extra column
    is spent on it.

    ``tab`` / ``shift+tab`` switch focus between the panes; the arrow
    keys move only the focused pane's cursor. Whenever the source
    cursor moves onto a row that has an assigned target, the
    destination pane's cursor (and scroll) follows it to that slot
    without stealing focus, so the slot about to be overwritten stays
    in sight; an unassigned source row leaves the destination pane
    where it is. Moving a cursor changes no assignment.

    The keys, in either pane: ``space`` assigns the highlighted source
    row to the lowest free slot, ``enter`` in the destination pane
    assigns it to the highlighted destination slot, typed digits then
    ``enter`` set the highlighted source row's slot,
    ``u`` unassigns the highlighted source row, ``A`` assigns every
    unassigned row in source order, ``ctrl+s`` accepts when every row
    is assigned, no slot is used twice and the plan has no refusal.
    """

    DEFAULT_CSS = """
    LoadMapScreen { align: center middle; }
    LoadMapScreen > Vertical {
        width: 96; height: 80%; border: thick $accent;
        background: $surface; padding: 1 2;
    }
    LoadMapScreen #map-panes { height: 1fr; width: 100%; }
    LoadMapScreen #source-table {
        width: 60%; height: 1fr; border: solid #7a7a7a;
    }
    LoadMapScreen #slot-table {
        width: 40%; height: 1fr; border: solid #7a7a7a;
    }
    LoadMapScreen #source-table:focus { border: solid $accent; }
    LoadMapScreen #slot-table:focus { border: solid $accent; }
    LoadMapScreen .hint { color: $text-muted; }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "cancel", "Cancel"),
        Binding("q", "cancel", "Cancel"),
        Binding("tab", "switch_pane", "Switch pane"),
        Binding("shift+tab", "switch_pane", "Switch pane"),
        # Priority, like `enter`: a DataTable's own home/end only
        # scrolls its viewport, but here they must move the focused
        # pane's cursor to its first / last row.
        Binding("home", "cursor_home", "First row", priority=True),
        Binding("end", "cursor_end", "Last row", priority=True),
        Binding("space", "assign", "Assign"),
        Binding("u", "unassign", "Unassign"),
        Binding("A", "assign_all", "All"),
        Binding("ctrl+s", "accept", "Import"),
        # `enter` is committed by the mapping screen even while a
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
        #: What each source row's target/state cells last showed, as
        #: (target, state word, state style), so a change refreshes
        #: only the cells that actually changed (the source can number
        #: several thousand rows; capacity is small). The state cell is
        #: a ``Text``, so it is compared by plain text and style, never
        #: by object identity.
        self._source_cache: list[tuple[str, str, str] | None] = [None] * len(
            self._items
        )
        #: The style each destination slot's ``#`` cell last showed
        #: (``""``, ``"bold"`` or ``"bold red"``), by slot, 1-based
        #: position ``slot - 1``.
        self._slot_mapped_cache: list[str | None] = [None] * self._capacity()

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
            with Horizontal(id="map-panes"):
                yield DataTable(
                    id="source-table", cursor_type="row", zebra_stripes=True
                )
                yield DataTable(id="slot-table", cursor_type="row", zebra_stripes=True)
            yield Static("", id="map-status")
            yield Static(
                "[dim]tab switch pane · space next free slot · "
                "enter (destination pane) this slot · "
                "type a slot number, then enter · "
                "u unassign · A assign all · ctrl+s accept · esc/q cancel[/dim]",
                classes="hint",
                id="map-legend",
            )

    def on_mount(self) -> None:
        source = self.query_one("#source-table", DataTable)
        slots = self.query_one("#slot-table", DataTable)
        source.border_title = "source"
        slots.border_title = f"destination: {self._bank_id}"
        for label, key in (
            ("#", "num"),
            ("name", "name"),
            ("target", "target"),
            ("state", "state"),
        ):
            source.add_column(label, key=key)
        for label, key in (("#", "num"), ("current program", "current")):
            slots.add_column(label, key=key)
        plan = self.plan()
        self._fill_source(plan)
        self._fill_slots(plan)
        self._render_status(plan)
        source.focus()

    # --- rows -------------------------------------------------------------

    @staticmethod
    def _state_key(cell: Text) -> tuple[str, str]:
        """A state cell's comparison key: (plain word, style)."""
        styles = [str(cell.style or "")]
        styles.extend(str(span.style) for span in cell.spans)
        return str(cell), " ".join(part for part in styles if part)

    def _source_cells(self, index: int, by_index: dict[int, Step]) -> tuple[str, Text]:
        """One source row's (target, state) cells for the data model.

        The state cell's plain text is exactly one of ``unassigned``,
        ``overwrite``, ``write``, ``identical`` or ``refused``; a
        planner ``write`` into a slot holding a real program (see
        :func:`holds_real_program`) reads ``overwrite`` in bold red,
        so a write about to destroy a real program cannot be mistaken
        for a harmless write into an empty slot.
        """
        assigned = index in self._assignment
        target = str(self._assignment[index]) if assigned else "—"
        if not assigned:
            return target, Text("unassigned", style="dim")
        step = by_index.get(index)
        if step is None:
            return target, Text("unassigned", style="dim")
        if step.state == "write":
            if holds_real_program(step.replaces):
                return target, Text("overwrite", style="bold red")
            return target, Text("write")
        if step.state == "identical":
            return target, Text("identical", style="dim")
        if step.state == "refused":
            # The reason (when refused) is under the panes.
            return target, Text("refused", style="red")
        return target, Text(step.state)

    def _fill_source(self, plan: LoadPlan) -> None:
        """Populate the source pane once; row keys are the source index."""
        table = self.query_one("#source-table", DataTable)
        by_index = {step.index: step for step in plan.steps}
        for index, item in enumerate(self._items):
            target, state = self._source_cells(index, by_index)
            word, style = self._state_key(state)
            self._source_cache[index] = (target, word, style)
            table.add_row(
                str(index + 1),
                markup_escape(item.name),
                target,
                state,
                key=str(index),
            )

    def _slot_styles(self, plan: LoadPlan) -> list[str]:
        """Each destination slot's ``#`` style: ``""``, bold, bold red.

        Bold red marks a slot whose write will overwrite a real
        program; bold alone marks a mapped slot whose write lands in
        an empty slot, is identical, or is refused.
        """
        styles = [""] * self._capacity()
        for step in plan.steps:
            if not 1 <= step.slot <= self._capacity():
                continue
            overwrite = step.state == "write" and holds_real_program(step.replaces)
            if overwrite:
                styles[step.slot - 1] = "bold red"
            elif styles[step.slot - 1] != "bold red":
                styles[step.slot - 1] = "bold"
        return styles

    def _slot_number_cell(self, slot: int, style: str) -> str | Text:
        """A destination row's ``#`` cell, styled per :meth:`_slot_styles`."""
        cell: str | Text = Text(str(slot), style=style) if style else str(slot)
        return cell

    def _fill_slots(self, plan: LoadPlan) -> None:
        """Populate the destination pane once; row keys are the slot number."""
        table = self.query_one("#slot-table", DataTable)
        styles = self._slot_styles(plan)
        for slot in range(1, self._capacity() + 1):
            style = styles[slot - 1]
            self._slot_mapped_cache[slot - 1] = style
            now = self._snapshot.names.get(slot, "unknown")
            table.add_row(
                self._slot_number_cell(slot, style),
                markup_escape(now),
                key=str(slot),
            )

    def _refresh(self, plan: LoadPlan | None = None) -> None:
        """Recompute the plan once and patch only the cells that changed.

        Neither table is cleared or rebuilt: with several thousand
        source rows, a change touches the rows whose target/state
        actually moved (at most the small destination capacity of
        them), plus the styling of the affected destination ``#``
        cells. Row and column keys are stable, so ``update_cell``
        addresses them directly.
        """
        if plan is None:
            plan = self.plan()
        source = self.query_one("#source-table", DataTable)
        by_index = {step.index: step for step in plan.steps}
        for index in range(len(self._items)):
            target, state = self._source_cells(index, by_index)
            word, style = self._state_key(state)
            cached = self._source_cache[index]
            if cached is not None:
                if cached[0] != target:
                    source.update_cell(str(index), "target", target)
                if (cached[1], cached[2]) != (word, style):
                    source.update_cell(str(index), "state", state)
            self._source_cache[index] = (target, word, style)
        slots = self.query_one("#slot-table", DataTable)
        styles = self._slot_styles(plan)
        for slot in range(1, self._capacity() + 1):
            style = styles[slot - 1]
            if self._slot_mapped_cache[slot - 1] != style:
                slots.update_cell(str(slot), "num", self._slot_number_cell(slot, style))
                self._slot_mapped_cache[slot - 1] = style
        self._render_status(plan)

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
        # Digits typed are for the row they were typed on; moving
        # either cursor discards them (and changes no assignment).
        self._entry = ""
        if event.data_table.id == "source-table":
            # Keep the assigned destination slot in sight in the right
            # pane, without stealing focus from the source pane. An
            # unassigned row leaves the destination pane where it is.
            index = self._cursor_index()
            if index is not None:
                self._follow_source(index)
                # The status line follows the highlighted row (its
                # overwrite / empty-slot note replaces the last
                # transient message); a forced refusal keeps its
                # own wording. Moving a cursor still assigns nothing.
                if not self._forced:
                    self._message = ""
                self._render_status()

    def _cursor_index(self) -> int | None:
        table = self.query_one("#source-table", DataTable)
        row = table.cursor_row
        if 0 <= row < len(self._items):
            return row
        return None

    def _slot_cursor(self) -> int | None:
        """The destination pane's highlighted slot (1-based), or None."""
        table = self.query_one("#slot-table", DataTable)
        row = table.cursor_row
        if 0 <= row < self._capacity():
            return row + 1
        return None

    def _slot_focused(self) -> bool:
        return self.query_one("#slot-table", DataTable).has_focus

    def _follow_source(self, index: int) -> None:
        """Move the destination cursor to ``index``'s slot, if it has one."""
        slot = self._assignment.get(index)
        if slot is None or not 1 <= slot <= self._capacity():
            return
        table = self.query_one("#slot-table", DataTable)
        if table.row_count == 0:
            return
        table.move_cursor(row=slot - 1)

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
        plan = self.plan()
        self._refresh(plan)
        self._follow_source(index)
        self._say(f"row {index + 1} -> slot {slot}", plan=plan)

    # --- action_ methods ----------------------------------------------------

    def action_cancel(self) -> None:
        self.dismiss(None)

    def action_switch_pane(self) -> None:
        """Move focus to the other pane (``tab`` / ``shift+tab``)."""
        if self._slot_focused():
            self.query_one("#source-table", DataTable).focus()
        else:
            self.query_one("#slot-table", DataTable).focus()

    def _focused_table(self) -> DataTable:
        if self._slot_focused():
            return self.query_one("#slot-table", DataTable)
        return self.query_one("#source-table", DataTable)

    def action_cursor_home(self) -> None:
        """Move the focused pane's cursor to its first row."""
        table = self._focused_table()
        if table.row_count:
            table.move_cursor(row=0)

    def action_cursor_end(self) -> None:
        """Move the focused pane's cursor to its last row."""
        table = self._focused_table()
        if table.row_count:
            table.move_cursor(row=table.row_count - 1)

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
            plan = self.plan()
            self._refresh(plan)
            self._say(f"unassigned row {index + 1}", plan=plan)
        else:
            self._say(f"row {index + 1} is not assigned")

    def action_assign_all(self) -> None:
        self._entry = ""
        # One pass over the source rows, handing out the free slots in
        # order (capacity is small, the source may be thousands): rows
        # past the last free slot simply stay unassigned.
        used = set(self._assignment.values())
        free_slots = [
            slot for slot in range(1, self._capacity() + 1) if slot not in used
        ]
        assigned = 0
        for index in range(len(self._items)):
            if index in self._assignment:
                continue
            if assigned >= len(free_slots):
                break
            self._assignment[index] = free_slots[assigned]
            assigned += 1
        if assigned == 0:
            self._say(f"no free destination slot in 1-{self._capacity()}", refused=True)
            return
        plan = self.plan()
        self._refresh(plan)
        remaining = len(self._items) - len(self._assignment)
        if remaining:
            self._say(
                f"assigned {assigned} record(s); no free slot in "
                f"1-{self._capacity()} for the {remaining} remaining",
                refused=True,
                plan=plan,
            )
        else:
            self._say(f"assigned {assigned} record(s) to free slots", plan=plan)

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
        # the next one typed. A pending entry commits as a typed slot
        # number in either pane; with none pending, `enter` in the
        # destination pane assigns the highlighted source row to the
        # highlighted destination slot, and in the source pane it does
        # nothing (as before).
        entry, self._entry = self._entry, ""
        if not entry:
            if self._slot_focused():
                self._assign_to_highlighted_slot()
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

    def _assign_to_highlighted_slot(self) -> None:
        """`enter` in the destination pane: this slot, for the source row.

        A slot held by a different row is refused, naming that row:
        the assignment is never silently stolen; the holder is
        unassigned first with `u`.
        """
        index = self._cursor_index()
        if index is None:
            self._say("no source record selected", refused=True)
            return
        slot = self._slot_cursor()
        if slot is None:
            self._say("no destination slot selected", refused=True)
            return
        holders = sorted(
            other
            for other, held in self._assignment.items()
            if held == slot and other != index
        )
        if holders:
            holder = holders[0]
            self._say(
                f"slot {slot} is assigned to row {holder + 1} "
                f"({self._items[holder].name}); unassign it first with u",
                refused=True,
            )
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

    def _highlighted_note(self, plan: LoadPlan) -> str:
        """The status note for the highlighted row's write, if any.

        ``will overwrite slot NNN (<current name>)`` when the target
        holds a real program, ``writes into empty slot NNN`` for a
        harmless write. Empty for an unassigned, identical or refused
        row, and while a slot number is being typed (the note would
        describe the old target).
        """
        if self._entry:
            return ""
        index = self._cursor_index()
        if index is None:
            return ""
        slot = self._assignment.get(index)
        if slot is None:
            return ""
        step = next(
            (
                planned
                for planned in plan.steps
                if planned.index == index and planned.slot == slot
            ),
            None,
        )
        if step is None or step.state != "write":
            return ""
        if holds_real_program(step.replaces):
            return f"will overwrite slot {step.slot:03d} ({step.replaces})"
        return f"writes into empty slot {step.slot:03d}"

    def _render_status(self, plan: LoadPlan | None = None) -> None:
        """The status line under the panes.

        A planner refusal always shows its reason here, unless the last
        thing said was a refusal forcing its own wording (the accept
        refusal names a duplicated slot the planner's reason only implies).
        Otherwise the last message shows, with the highlighted row's
        overwrite / empty-slot note appended. ``plan`` reuses the one
        recomputation a change already made.
        """
        if plan is None:
            plan = self.plan()
        refused = plan.refused
        if refused and not self._forced:
            text = "; ".join(f"row {step.index + 1}: {step.reason}" for step in refused)
        else:
            text = self._message
            if not self._forced:
                note = self._highlighted_note(plan)
                if note and note not in text:
                    text = f"{text}; {note}" if text else note
        self.query_one("#map-status", Static).update(markup_escape(text))

    def _say(
        self, message: str, *, refused: bool = False, plan: LoadPlan | None = None
    ) -> None:
        self._message = message
        self._forced = refused
        self._render_status(plan)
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
        lost = sum(1 for step in writing if holds_real_program(step.replaces))
        count_line = (
            f"{lost} of {len(writing)} slot(s) hold a program that will be lost"
        )
        lines.append(
            f"[bold red]{count_line}[/bold red]" if lost else f"[dim]{count_line}[/dim]"
        )
        for step in writing:
            if step.replaces:
                line = f'slot {step.slot:03d}: "{markup_escape(step.replaces)}"'
            else:
                line = f"slot {step.slot:03d}: unknown"
            if holds_real_program(step.replaces):
                line = f"[red]{line}[/red]"
            lines.append(line)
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
