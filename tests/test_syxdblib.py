# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
#
# rxved is free software: you can redistribute it and/or modify it under the
# terms of the GNU General Public License as published by the Free Software
# Foundation, either version 3 of the License, or (at your option) any later
# version.
#
# rxved is distributed in the hope that it will be useful, but WITHOUT ANY
# WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU General Public License for more
# details.
#
# You should have received a copy of the GNU General Public License along
# with this program.  If not, see <https://www.gnu.org/licenses/>.

"""The staged capture adapter: no reads until the worker has answered."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import FrozenInstanceError, dataclass
from pathlib import Path

import pytest
from vinsynlib.ui.library import CaptureItem, CaptureSource

from rxved.syxdblib import SlotNote, StagedCaptureSource, failure_pairs


def _item(kind: str = "patch", slot: int = 1) -> CaptureItem:
    return CaptureItem(
        slot=slot,
        name="Invented One",
        record=b"invented record bytes \x01\x02\x03",
        kind=kind,
        favourite=True,
        rating=4,
        tags="invented",
        note="invented note",
        source_label="USER",
    )


class TestTheStagedSource:
    def test_it_is_the_shared_protocol(self) -> None:
        assert isinstance(StagedCaptureSource("USER"), CaptureSource)

    def test_items_before_staging_is_an_error(self) -> None:
        source = StagedCaptureSource("USER")
        with pytest.raises(ValueError, match="has not been read"):
            source.items()

    def test_staged_items_come_back_in_order(self) -> None:
        source = StagedCaptureSource("USER")
        first, second = _item(slot=1), _item(slot=2)
        source.stage([first, second])
        assert source.items() == [first, second]
        assert source.label() == "USER"

    def test_the_caller_cannot_mutate_the_stage(self) -> None:
        source = StagedCaptureSource("USER")
        staged = [_item()]
        source.stage(staged)
        # Neither the list handed in nor the list handed back is the stage.
        staged.append(_item(slot=9))
        got = source.items()
        got.clear()
        assert len(source.items()) == 1

    def test_an_empty_stage_is_a_real_answer(self) -> None:
        source = StagedCaptureSource("USER")
        source.stage([])
        assert source.items() == []

    def test_failures_keep_their_slot_and_sentence(self) -> None:
        source = StagedCaptureSource("R-USER")
        source.stage([_item(kind="rhythm")], [(3, "no reply")])
        assert source.failures == ((3, "no reply"),)
        assert source.failures_callable() == [(3, "no reply")]

    def test_clear_forgets_the_last_sweep(self) -> None:
        source = StagedCaptureSource("USER")
        source.stage([_item()], [(1, "failed")])
        source.clear()
        with pytest.raises(ValueError):
            source.items()
        assert source.failures == ()

    def test_slot_notes_are_plain_frozen_values(self) -> None:
        note = SlotNote(favourite=True, rating=5, tags="a,b", note="n")
        assert note.favourite and note.rating == 5
        assert note.tags == "a,b"
        assert note.note == "n"
        with pytest.raises(FrozenInstanceError):
            note.rating = 1  # type: ignore[misc]

    def test_importing_does_not_import_textual(self) -> None:
        root = Path(__file__).resolve().parents[1]
        script = (
            "import sys; import rxved.syxdblib; "
            "sys.exit(1 if 'textual' in sys.modules else 0)"
        )
        # Fixed argv, no shell, and the script above is a literal:
        # nothing untrusted reaches it.
        proc = subprocess.run(  # noqa: S603
            [sys.executable, "-c", script],
            cwd=root,
            check=False,
        )
        assert proc.returncode == 0


@dataclass(frozen=True)
class _Slot:
    number: int


@dataclass(frozen=True)
class _Failure:
    slot: _Slot
    reason: str


class _Outcome:
    def __init__(self, failures: list[_Failure]) -> None:
        self.failures = failures


def test_failure_pairs_flatten_the_outcome() -> None:
    outcome = _Outcome(
        [
            _Failure(_Slot(number=3), "checksum"),
            _Failure(_Slot(number=7), "no reply"),
        ]
    )
    assert failure_pairs(outcome) == [(3, "checksum"), (7, "no reply")]


def test_failure_pairs_tolerate_an_outcome_without_failures() -> None:
    assert failure_pairs(object()) == []
    assert failure_pairs(_Outcome([])) == []
