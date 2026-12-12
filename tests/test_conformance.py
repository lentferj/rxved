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

"""rxved keeps the contract the other eight projects in the family keep.

Every check below is the same one, run against this program rather than
written out again here. The reasons are in docs/UX-SPEC.md section 5 and in
the library: what drifted was never a bug anyone chose, it was a copy that
nobody had a second copy to compare against.
"""

from rxved.app import KEY_HINTS, RxvedApp, build_parser
from rxved.cli import build_parser as build_cli_parser
from vinsynlib import conformance, spec
from xv.terms import TERMS

#: This tool's own hints, named once. `rxved.screens.KEY_HINTS` is built
#: from `keys.legend(*EXTRA_HINTS)`, so the two cannot drift; naming them
#: again here is what the library's legend check needs to know which blocks
#: are meant to be ours and which are the family's.
EXTRA_HINTS = (
    "s scan bank",
    "S scan device",
    "D discard & rebuild",
    "x probe SRX",
    "C categories",
    "R re-read",
    "m multi setup",
    "M sound mode",
    "* rating",
    "V rating filter",
    "z undo",
    "Z undo all",
    "L library",
)


def test_the_browser_flags_match_the_family() -> None:
    # A tuple rather than the set in the template: check_flags takes a
    # Sequence, and mypy is right that a set is not one.
    assert not conformance.check_flags(
        build_parser(),
        required=(
            "port",
            "scan",
            "recv-port",
            "channel",
            "device-id",
            "demo",
            "timeout",
            "catalog",
            "config",
            "favorites",
        ),
    )


def test_the_browser_binds_the_shared_keys() -> None:
    # select=True, and unlike the two editors this tool does bind Enter to
    # an action. It is not a *priority* binding on purpose: a priority Enter
    # would fire over modal screens too, which silently broke the category
    # picker, so it arrives as the table's own RowSelected and calls
    # action_select_slot from there. The key works and the legend promises it.
    problems = conformance.check_bindings(
        RxvedApp, favourites=True, channel=True, select=True
    )
    # One deliberate divergence: rxved moves the favourites view off the
    # family's `F` and onto `v`. `f` writes the favourites database and `F`
    # does not, so the shift-pair left a write one slip away from a read;
    # `v` has no such twin. The family asks a tool that renames a shared key
    # to say why in its own test, and these two lines are the whole of the
    # divergence -- anything else appearing here is a real drift.
    assert set(problems) == {
        "F is not bound; the family binds it to cycle_favorites",
        "cycle_favorites is not reachable from F; it is bound to v",
    }, "\n".join(problems)


def test_the_legend_is_the_family_legend() -> None:
    problems = conformance.check_legend(KEY_HINTS, extras=EXTRA_HINTS)
    # `M sound mode` and `* rating` are passed as `extras`, so the library
    # expects them; the divergence left is the one the docstring records.
    assert set(problems) == {
        "the legend is missing 'F favourites view'",
        "the legend shows 'v favourites view', which is not in the family's",
    }, "\n".join(problems)


def test_every_subcommand_has_a_handler() -> None:
    """A parser entry with no `_COMMANDS` entry is a `KeyError` at runtime.

    This is not hypothetical: the sound-mode command was registered in the
    parser during a commit split and its `_COMMANDS` entry was left behind,
    so `rxvcli mode --help` worked and `rxvcli mode` raised `KeyError`. The
    parser and the dispatch table are two lists that must agree.
    """
    from rxved.cli import _COMMANDS, build_parser as build_cli

    parser = build_cli()
    subparsers = [
        action
        for action in parser._actions
        if hasattr(action, "choices") and action.choices
    ]
    names = set()
    for action in subparsers:
        names.update(action.choices)
    assert names, "no subparsers found -- is this still argparse?"
    assert names == set(_COMMANDS), (
        f"registered but not dispatched: {sorted(names - set(_COMMANDS))}; "
        f"dispatched but not registered: {sorted(set(_COMMANDS) - names)}"
    )


def test_the_two_front_ends_agree_on_the_shared_flags() -> None:
    """`rxved` and `rxvcli` are two front doors to one program.

    The spec says so: "every tool has two front ends with the same parser
    options", same help text, same exit codes. It is scoped to the family's
    canonical flags rather than to everything either parser has, because
    rxved's own flags are deliberately its own and need not be on both --
    `--backup-dir` is the TUI's, and `rxvcli` spells it `--dir` on the three
    `perf-*` commands that use it.

    Both are built by :func:`vinsynlib.cli.add_common_arguments`, so the
    remaining risk is the words being passed differently at the two call
    sites, which is exactly what this catches.
    """
    browser = {a.dest for a in build_parser()._actions}
    pipe = {a.dest for a in build_cli_parser()._actions}
    shared = {f.name.replace("-", "_") for f in spec.CANONICAL_FLAGS}
    missing = sorted(shared & browser - pipe)
    assert not missing, (
        f"rxvcli no longer offers {missing}; two front doors to one program "
        f"take the same options"
    )


def test_the_vocabulary_is_declared() -> None:
    assert not conformance.check_terms(TERMS)
