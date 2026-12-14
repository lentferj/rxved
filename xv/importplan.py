# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
# The per-slot validation is xv.restore.plan's, over the user-bank
# addresses in xv.messages, transcribed from Roland's own "MIDI
# Implementation" chapter of the XV-2020 Owner's Manual (Roland
# Corporation, 2003), OM p. 146. See docs/RESOLUTION_NOTES.md.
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

"""The batch planner for loading records into the XV-2020 user banks.

Pure: no MIDI, no files, no UI. Given a source selection and a snapshot
of what the destination user bank holds now, this module returns a
:class:`LoadPlan` -- one :class:`Step` per destination slot, in selection
order -- before anything is sent anywhere. The writer comes later and
writes only the steps this planner labelled ``"write"``.

Each step is in exactly one of three states:

* **``"write"``** -- a valid record for that slot, and the snapshot does
  not already hold it there;
* **``"identical"``** -- the snapshot already holds that exact body in
  that slot, so writing it would change nothing. Identical steps are
  never written;
* **``"refused"``** -- the record may not go into that slot, with a
  non-empty ``reason`` naming why: a wrong kind for the bank, a body of
  the wrong width or not seven-bit, a slot the bank does not hold, or a
  slot already claimed by an earlier valid entry in the same selection.

Slot numbers here are **display** numbers (1-based, what the machine
shows), never program changes; nothing converts between the two.

Refusing before anything is sent is the point of the module: every
per-slot check is :func:`xv.restore.plan`'s, run here over the whole
selection while refusal is still free. That is the fence in CLAUDE.md
applied ahead of the write -- back up first, name what is replaced
(:attr:`Step.replaces`), and verify by read-back.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from xv import banks, restore
from xv.layouts import Address

__all__ = ["LoadPlan", "Snapshot", "SourceItem", "Step", "plan_map", "plan_whole"]

#: No record base: a refused step has no validated plan to take one from.
_NO_BASE: Address = (0, 0, 0, 0)


@dataclass(frozen=True)
class SourceItem:
    """One record offered for the destination bank."""

    kind: str  # "patch" or "rhythm"
    body: bytes
    name: str  # display name, already decoded and stripped
    source_label: str = ""  # where it came from, e.g. "XVL", "JV USER", a path
    source_slot: int | None = None


@dataclass(frozen=True)
class Snapshot:
    """What the destination bank holds now, read from the pre-write backup."""

    names: Mapping[int, str] = field(default_factory=dict)  # slot -> current name
    bodies: Mapping[int, bytes] = field(default_factory=dict)  # slot -> current body


@dataclass(frozen=True)
class Step:
    """One destination slot: what will be written, or why it will not."""

    index: int  # 0-based position in the source selection
    item: SourceItem
    bank_id: str
    slot: int  # 1-based display number
    base: Address
    body: bytes
    replaces: str  # the current name, "" when unknown
    state: str  # "write" | "identical" | "refused"
    reason: str = ""  # non-empty when state == "refused"


@dataclass(frozen=True)
class LoadPlan:
    """A whole selection planned against one destination bank."""

    bank_id: str
    kind: str
    steps: tuple[Step, ...]

    @property
    def writing(self) -> tuple[Step, ...]:
        """The steps a writer may send: state ``"write"`` only."""
        return tuple(step for step in self.steps if step.state == "write")

    @property
    def identical(self) -> tuple[Step, ...]:
        """The steps already holding their record: state ``"identical"``."""
        return tuple(step for step in self.steps if step.state == "identical")

    @property
    def refused(self) -> tuple[Step, ...]:
        """The steps that will not be written, each with its reason."""
        return tuple(step for step in self.steps if step.state == "refused")

    @property
    def clean(self) -> bool:
        """True when nothing in the selection was refused."""
        return not self.refused


def _destination_bank(bank_id: str) -> banks.Bank:
    """The destination bank, or a refusal naming the banks that are."""
    if bank_id not in restore.DESTINATION_BANKS:
        accepted = ", ".join(restore.DESTINATION_BANKS)
        raise ValueError(
            f"{bank_id!r} is not a destination bank; accepted banks: {accepted}"
        )
    return banks.bank(bank_id)


def _refused_step(
    index: int,
    item: SourceItem,
    bank_id: str,
    slot: int,
    replaces: str,
    reason: str,
) -> Step:
    """One refused step: no validated base or body to carry, and a reason."""
    return Step(
        index=index,
        item=item,
        bank_id=bank_id,
        slot=slot,
        base=_NO_BASE,
        body=bytes(item.body),
        replaces=replaces,
        state="refused",
        reason=reason,
    )


def _step_for(
    index: int,
    item: SourceItem,
    bank_id: str,
    slot: int,
    snapshot: Snapshot,
    taken: dict[int, int],
) -> Step:
    """Plan one item into one slot, claiming the slot for the rest of the run.

    A refused step does not consume the slot.
    """
    replaces = snapshot.names.get(slot, "")
    if slot in taken:
        return _refused_step(
            index,
            item,
            bank_id,
            slot,
            replaces,
            f"slot {slot} is already taken by item {taken[slot]}",
        )
    try:
        banks.slot(bank_id, slot)
    except LookupError as exc:
        return _refused_step(index, item, bank_id, slot, replaces, str(exc))
    try:
        planned = restore.plan(item.kind, bank_id, slot, item.body)
    except ValueError as exc:
        return _refused_step(index, item, bank_id, slot, replaces, str(exc))
    taken[slot] = index
    if snapshot.bodies.get(slot) == planned.body:
        return Step(
            index=index,
            item=item,
            bank_id=bank_id,
            slot=slot,
            base=planned.base,
            body=planned.body,
            replaces=replaces,
            state="identical",
            reason=(f"slot {slot} already holds an identical record; nothing to write"),
        )
    return Step(
        index=index,
        item=item,
        bank_id=bank_id,
        slot=slot,
        base=planned.base,
        body=planned.body,
        replaces=replaces,
        state="write",
    )


def plan_whole(
    items: Sequence[SourceItem],
    bank_id: str,
    snapshot: Snapshot = Snapshot(),  # noqa: B008 -- frozen, read-only here
) -> LoadPlan:
    """Plan a whole selection into the bank's first slots, in order.

    Item *i* goes to display slot *i+1*. A selection larger than the
    bank is an error, not a tail of refusals: it is the caller's
    selection that does not fit, so it is refused whole, naming the
    count and the capacity.
    """
    bank = _destination_bank(bank_id)
    selection = tuple(items)
    if len(selection) > bank.count:
        raise ValueError(
            f"{len(selection)} records do not fit in {bank_id}: "
            f"it holds {bank.count} slots"
        )
    taken: dict[int, int] = {}
    steps = tuple(
        _step_for(index, item, bank_id, index + 1, snapshot, taken)
        for index, item in enumerate(selection)
    )
    return LoadPlan(bank_id=bank_id, kind=bank.kind, steps=steps)


def plan_map(
    items: Sequence[SourceItem],
    bank_id: str,
    mapping: Sequence[tuple[int, int]],
    snapshot: Snapshot = Snapshot(),  # noqa: B008 -- frozen, read-only here
) -> LoadPlan:
    """Plan ``(item_index, slot)`` pairs into the bank, in mapping order.

    An item index outside the selection is an error, not a refusal:
    there is no record to refuse. A slot outside the bank, by contrast,
    is a per-slot refusal like any other, and two entries for one slot
    refuse the later one.
    """
    bank = _destination_bank(bank_id)
    selection = tuple(items)
    pairs = tuple(mapping)
    for item_index, _slot in pairs:
        if not 0 <= item_index < len(selection):
            raise ValueError(
                f"item index {item_index} is outside the selection "
                f"of {len(selection)} item(s)"
            )
    taken: dict[int, int] = {}
    steps = tuple(
        _step_for(item_index, selection[item_index], bank_id, slot, snapshot, taken)
        for item_index, slot in pairs
    )
    return LoadPlan(bank_id=bank_id, kind=bank.kind, steps=steps)
