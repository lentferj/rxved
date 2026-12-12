# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
# The command shape and the snapshot/import habits follow emorphed's
# emorphed/dbcli.py (emorphed contributors), GPL-2.0-or-later.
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

"""The ``db-*`` commands: a local library, never a device write.

Import, listing, annotations, duplicate reports and capture all store the
XV-2020's own bodies in the shared :mod:`vinsynlib.syxdb` store. Capture
reads the instrument; nothing here sends a patch, selects a sound or
restores hardware.

Two rules shape the file access:

* a report or dry run works on an SQLite **backup snapshot**, so the user's
  library is never migrated, opened for writing, or left in WAL mode by a
  listing;
* a live import or capture opens the real target only after every input has
  been parsed and the target checked, and commits each file (or the whole
  sweep) as one transaction.

Exit status: 0 completed, 1 an operational or partial failure, 2 a usage
mistake refused before any MIDI or library write, 130 interrupted.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sqlite3
import sys
import tempfile
import urllib.parse
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from vinsynlib import render, syxdb

from xv import capture as cap
from xv import importer, records
from xv import syxdb as libdb
from xv.layouts import KINDS

from rxved import favorites as favmod
from rxved.syxdblib import SlotNote

__all__ = [
    "ISSUE_LIMIT",
    "OFFLINE_COMMANDS",
    "UsageError",
    "preflight",
    "register",
    "run",
]

#: Context lines before an import's issue list is bounded. The remaining
#: count is always printed, so a bounded report cannot read as a whole one.
ISSUE_LIMIT = 20

#: The ``db-*`` commands that never need a bridge. ``db-capture`` is the one
#: that reads the instrument, so it is deliberately not here.
OFFLINE_COMMANDS: tuple[str, ...] = (
    "db-import",
    "db-list",
    "db-fav",
    "db-rate",
    "db-tag",
    "db-note",
    "db-dedupe",
)


class UsageError(ValueError):
    """A command line that cannot work, refused before any write."""

    def __init__(self, message: str, status: int = 2) -> None:
        super().__init__(message)
        self.status = status


# --- paths and stores --------------------------------------------------------


def _target_path(path: str | None) -> str:
    return path or libdb.default_path()


def _capture_target(args: argparse.Namespace) -> str:
    """The library to use for a capture: memory, for an implicit demo target.

    A demo sweep invents its data, so an unnamed ``--db`` must not resolve
    to the user's real, persistent library -- the same rule
    :func:`_capture_notes` already applies to the favourites snapshot. An
    explicit ``--db`` is still honoured, even in demo.
    """
    if getattr(args, "demo", False) and args.db is None:
        return ":memory:"
    return _target_path(args.db)


def _readonly_uri(path: str) -> str:
    quoted = urllib.parse.quote(os.path.abspath(path), safe="/")
    return f"file:{quoted}?mode=ro"


@contextlib.contextmanager
def _backup(path: str) -> Iterator[str]:
    """A committed-state copy of ``path`` in a scratch directory.

    ``Connection.backup`` reads through WAL, which copying a single file
    does not. The source is opened read-only and both handles are closed
    before the caller opens the copy with the shared store.
    """
    with tempfile.TemporaryDirectory(prefix="rxved-library-") as folder:
        scratch = os.path.join(folder, "snapshot.db")
        source = sqlite3.connect(_readonly_uri(path), uri=True)
        destination = sqlite3.connect(scratch)
        try:
            source.backup(destination)
        finally:
            destination.close()
            source.close()
        yield scratch


@contextlib.contextmanager
def snapshot_store(path: str | None = None) -> Iterator[syxdb.SyxLibrary]:
    """A store safe to read, or to simulate writes in, without real data."""
    resolved = _target_path(path)
    if resolved == ":memory:" or not os.path.exists(resolved):
        store = libdb.store(":memory:")
        try:
            yield store
        finally:
            store.close()
        return
    with _backup(resolved) as scratch:
        store = libdb.store(scratch)
        try:
            yield store
        finally:
            store.close()


@contextlib.contextmanager
def mutable_store(
    path: str | None = None, *, create: bool = True
) -> Iterator[syxdb.SyxLibrary]:
    """The real library, opened only where the command intends to write."""
    resolved = _target_path(path)
    if not create and resolved != ":memory:" and not os.path.exists(resolved):
        raise UsageError(f"no library at {resolved}; import or capture first", 1)
    store = libdb.store(resolved)
    try:
        yield store
    finally:
        store.close()


def _check_target(store: syxdb.SyxLibrary) -> None:
    """Refuse a library holding rows this build cannot read.

    This is a compatibility check, not an ownership proof: the shared
    schema has no application column, so an empty shared-schema file cannot
    be assigned an owner. A foreign row that happens to have a known kind
    and an invalid body is still refused rather than mixed in silently.
    """
    for row in store.list_records(inactive=True):
        if row.kind not in libdb.CODEC.kinds:
            raise ValueError(
                f"library holds row {row.id} of unknown kind {row.kind!r}; "
                f"refusing to mix it with rxved records"
            )
        try:
            records.validate_record(row.record, row.kind)
        except ValueError as exc:
            raise ValueError(
                f"library row {row.id} is not a valid {row.kind} body: {exc}"
            ) from exc


# --- shared reporting --------------------------------------------------------


def _table(rows: Sequence[Sequence[str]], headers: Sequence[str]) -> str:
    return render.table(headers, rows, empty="(nothing)")


def _report_issues(source: importer.ImportSource, *, limit: int = ISSUE_LIMIT) -> None:
    """Name what a source could not use, bounded but never vague."""
    issues = list(source.issues)
    for issue in issues[:limit]:
        print(
            f"  {issue.location}: {issue.category}: {issue.detail}",
            file=sys.stderr,
        )
    if len(issues) > limit:
        print(
            f"  ...and {len(issues) - limit} more issue(s)",
            file=sys.stderr,
        )
    extra = []
    if source.foreign:
        extra.append(f"{source.foreign} foreign frame(s)")
    if source.other_roland:
        extra.append(f"{source.other_roland} other Roland model frame(s)")
    if source.other_xv:
        extra.append(f"{source.other_xv} XV frame(s) outside record areas")
    if source.escapes:
        extra.append(f"{source.escapes} SMF escape event(s)")
    if source.native_bodies:
        extra.append(f"{source.native_bodies} native SQS bod(ies)")
    if source.mixed_bodies:
        extra.append(f"{source.mixed_bodies} mixed SQS bod(ies)")
    if source.dropped:
        extra.append(f"{source.dropped} dropped SQS byte(s)")
    if extra:
        print(f"  also: {', '.join(extra)}", file=sys.stderr)


def _kind_filter(
    source: importer.ImportSource, kind: str | None
) -> list[importer.ImportedRecord]:
    return [record for record in source.records if kind is None or record.kind == kind]


def _slotted(record: importer.ImportedRecord) -> str:
    """A source record for a message: its area and display slot, no row id."""
    if record.slot is None:
        return record.area_label
    return f"{record.area_label} {record.slot:03d}"


# --- duplicate walk ----------------------------------------------------------


@dataclass
class WalkResult:
    inserted: int = 0
    skipped: int = 0


def _decide(
    store: syxdb.SyxLibrary,
    body: bytes,
    kind: str,
    policy: syxdb.DuplicatePolicy,
    display: str,
) -> bool:
    """Whether one incoming record is stored, after reporting the policy.

    The one policy walk both the live and the dry-run import use:
    ``BYPASS`` does no lookup at all, a ``Skip`` is reported and dropped,
    and an ``Ask`` -- which the CLI has no terminal to ask on -- is
    announced and the incoming record kept.
    """
    matches = (
        []
        if policy is syxdb.DuplicatePolicy.BYPASS
        else store.find_matches(body, kind=kind)
    )
    decision = syxdb.apply_policy(matches, policy)
    if isinstance(decision, syxdb.Skip):
        print(f"  skipped {display}: {decision.reason}", file=sys.stderr)
        return False
    if isinstance(decision, syxdb.Ask):
        print(
            f"  {display}: duplicates an existing row; kept",
            file=sys.stderr,
        )
    return True


def _walk_import(
    store: syxdb.SyxLibrary,
    source: importer.ImportSource,
    rows: Sequence[importer.ImportedRecord],
    policy: syxdb.DuplicatePolicy,
) -> WalkResult:
    """Insert one source's usable records, in the order the file held them."""
    result = WalkResult()
    for record in rows:
        if not _decide(store, record.body, record.kind, policy, _slotted(record)):
            result.skipped += 1
            continue
        store.insert_record(
            record.body,
            kind=record.kind,
            source_kind=source.format,
            source_path=source.path,
            source_slot=record.slot,
            source_label=record.area_label,
        )
        result.inserted += 1
    return result


def _walk_capture(
    store: syxdb.SyxLibrary,
    outcome: cap.CaptureOutcome,
    notes: dict[tuple[str, int], SlotNote],
    policy: syxdb.DuplicatePolicy,
) -> WalkResult:
    """Store a finished sweep under the same policy engine as an import."""
    result = WalkResult()
    for captured in outcome.records:
        slot = captured.slot
        note = notes.get((slot.bank_id, slot.number), SlotNote())
        if not _decide(store, captured.body, slot.kind, policy, str(slot)):
            result.skipped += 1
            continue
        store.insert_record(
            captured.body,
            kind=slot.kind,
            source_kind="device",
            source_path="",
            source_slot=slot.number,
            source_label=slot.bank_id,
            favourite=note.favourite,
            rating=note.rating,
            tags=note.tags,
            note=note.note,
        )
        result.inserted += 1
    return result


# --- annotations snapshot ----------------------------------------------------


def _slot_notes(path: str | None) -> dict[tuple[str, int], SlotNote]:
    """Slot annotations read from a snapshot, or none when there is no file.

    A missing favourites database means "nothing to copy" and must not be
    created. A broken one is an error: silently capturing with no notes
    would look like the favourite had been cleared.
    """
    resolved = path or favmod.default_path()
    if not os.path.exists(resolved):
        return {}
    notes: dict[tuple[str, int], SlotNote] = {}
    with _backup(resolved) as scratch:
        store = favmod.Favorites(scratch)
        try:
            for entry in store.all():
                notes[(entry.bank_id, entry.number)] = SlotNote(
                    favourite=True,
                    rating=entry.rating,
                    tags=entry.tags,
                    note=entry.note,
                )
            for entry in store.dormant():
                notes.setdefault(
                    (entry.bank_id, entry.number),
                    SlotNote(
                        favourite=False,
                        rating=entry.rating,
                        tags=entry.tags,
                        note=entry.note,
                    ),
                )
        finally:
            store.close()
    return notes


def _capture_notes(args: argparse.Namespace) -> dict[tuple[str, int], SlotNote]:
    """The annotation snapshot a capture copies, demo-safe by default."""
    if args.demo and getattr(args, "favorites", None) is None:
        # A demo sweep must not copy the user's real slot annotations.
        return {}
    return _slot_notes(getattr(args, "favorites", None))


# --- command implementations -------------------------------------------------


def _import_sources(
    store: syxdb.SyxLibrary,
    sources: Sequence[tuple[importer.ImportSource, list[importer.ImportedRecord]]],
    args: argparse.Namespace,
    *,
    dry_run: bool,
) -> int:
    policy = syxdb.policy_of(args)
    total = WalkResult()
    committed = 0
    partial = False
    for source, usable in sources:
        # A source with rejected frames is a partial result even when its
        # valid records import cleanly: the exit code is the only signal a
        # script has that something in this file was not stored. Frames
        # from another Roland model are rejected; XV data outside the record
        # areas and SMF escape events are recognised and counted, not
        # rejected, so they do not by themselves make the run partial.
        if source.issues or source.other_roland:
            partial = True
        if not usable:
            print(f"{source.path}: nothing of the requested kind")
            continue
        try:
            with store.transaction():
                result = _walk_import(store, source, usable, policy)
        except (sqlite3.Error, ValueError, KeyError) as exc:
            print(
                f"{source.path}: rolled back: {exc}",
                file=sys.stderr,
            )
            partial = True
            continue
        total.inserted += result.inserted
        total.skipped += result.skipped
        if not dry_run:
            committed += 1
        verb = "would insert" if dry_run else "inserted"
        print(f"{source.path}: {verb} {result.inserted}, skipped {result.skipped}")
    verb = "would insert" if dry_run else "inserted"
    print(
        f"{verb} {total.inserted} record(s), skipped {total.skipped}"
        + (f" from {committed} file(s)" if committed else "")
    )
    return 1 if partial else 0


def _cmd_import(args: argparse.Namespace) -> int:
    sources: list[tuple[importer.ImportSource, list[importer.ImportedRecord]]] = []
    for path in args.file:
        source = importer.read_import(path)
        usable = _kind_filter(source, args.kind)
        sources.append((source, usable))
        print(
            f"{source.path}: {len(source.records)} native record(s), "
            f"{len(usable)} after --kind"
        )
        _report_issues(source)
    if not any(usable for _, usable in sources):
        print("no usable records to import", file=sys.stderr)
        return 1
    if args.dry_run:
        with snapshot_store(args.db) as store:
            try:
                _check_target(store)
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
            return _import_sources(store, sources, args, dry_run=True)
    with mutable_store(args.db) as store:
        try:
            _check_target(store)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        return _import_sources(store, sources, args, dry_run=False)


def _cmd_list(args: argparse.Namespace) -> int:
    selection = syxdb.selection_of(args)
    with snapshot_store(args.db) as store:
        rows = store.list_records(
            kind=args.kind,
            search=selection.search or None,
            favourites=selection.favs,
            rating_equal=selection.rating_equal,
            rating_at_least=selection.rating_at_least,
            order=args.order,
            inactive=args.inactive,
        )
        if not rows:
            print(f"no records in {_target_path(args.db)}")
            return 0
        names = store.display_names(rows)
        table = [
            [
                str(row.id),
                row.kind,
                names.get(row.id, row.name),
                "*" * row.rating,
                "f" if row.favourite else "",
                row.source_label,
                "" if row.source_slot is None else str(row.source_slot),
            ]
            for row in rows
        ]
        print(
            _table(
                table,
                ["id", "kind", "name", "rating", "fav", "source", "slot"],
            )
        )
    return 0


def _one_id(store: syxdb.SyxLibrary, record_id: int) -> syxdb.SyxRecord:
    try:
        return store.get(record_id)
    except KeyError as exc:
        raise UsageError(f"no library record with id {record_id}", 1) from exc


def _cmd_fav(args: argparse.Namespace) -> int:
    with mutable_store(args.db, create=False) as store:
        _one_id(store, args.id)
        state = store.toggle_favourite(args.id)
        print(f"record {args.id} favourite: {'yes' if state else 'no'}")
    return 0


def _cmd_rate(args: argparse.Namespace) -> int:
    with mutable_store(args.db, create=False) as store:
        _one_id(store, args.id)
        store.set_rating(args.id, args.stars)
        print(f"record {args.id} rated {args.stars}")
    return 0


def _cmd_tag(args: argparse.Namespace) -> int:
    with mutable_store(args.db, create=False) as store:
        _one_id(store, args.id)
        store.set_tags(args.id, args.tags)
        print(f"record {args.id} tags replaced")
    return 0


def _cmd_note(args: argparse.Namespace) -> int:
    with mutable_store(args.db, create=False) as store:
        _one_id(store, args.id)
        store.set_note(args.id, args.text)
        print(f"record {args.id} note replaced")
    return 0


def _cmd_dedupe(args: argparse.Namespace) -> int:
    if args.discard:
        return _dedupe_discard(args)
    with snapshot_store(args.db) as store:
        groups = store.duplicate_groups(kind=args.kind)
        if not groups:
            print("no duplicate groups")
            return 0
        for group in groups:
            try:
                pairs = group.with_tiers(libdb.CODEC)
            except ValueError as exc:
                print(
                    f"group {group.best.id}: cannot tier: {exc}",
                    file=sys.stderr,
                )
                continue
            print(
                f"group {group.best.id} ({group.kind}): "
                f"keep {group.best.id} {group.best.name!r}"
            )
            for row, tier in pairs[1:]:
                print(f"  discard {row.id} {row.name!r}: {tier}")
    return 0


def _dedupe_discard(args: argparse.Namespace) -> int:
    with mutable_store(args.db, create=False) as store:
        groups = store.duplicate_groups(kind=args.kind)
        cleaned = 0
        deleted = 0
        failed = False
        for group in groups:
            try:
                group.with_tiers(libdb.CODEC)
            except ValueError as exc:
                print(
                    f"group {group.best.id}: refused, {exc}",
                    file=sys.stderr,
                )
                failed = True
                continue
            try:
                with store.transaction():
                    for row in group.others:
                        store.discard(row.id, merge_into=group.best.id)
            except (sqlite3.Error, ValueError, KeyError) as exc:
                print(
                    f"group {group.best.id}: failed: {exc}",
                    file=sys.stderr,
                )
                failed = True
                continue
            cleaned += 1
            deleted += len(group.others)
            print(
                f"group {group.best.id}: kept {group.best.id}, "
                f"deleted {len(group.others)}"
            )
        print(f"cleaned {cleaned} of {len(groups)} group(s), deleted {deleted} row(s)")
    return 1 if failed else 0


def _cmd_capture(args: argparse.Namespace, device: Any) -> int:
    if device is None:
        print("error: capture needs a device (or --demo)", file=sys.stderr)
        return 1
    selected = cap.selection(args.bank, args.slot or ())
    notes = _capture_notes(args)
    label = ", ".join(sorted({slot.bank_id for slot in selected}))

    def progress(
        slot: Any, attempted: int, planned: int, failures: int, unattempted: int
    ) -> None:
        line = render.progress(f"{slot.bank_id} {slot.number:03d}", attempted, planned)
        if failures or unattempted:
            line += f"  failed {failures}, unattempted {unattempted}"
        print(line, end="", file=sys.stderr, flush=True)

    outcome = cap.capture(device, selected, progress=progress)
    print("", file=sys.stderr)
    for failure in outcome.failures:
        print(
            f"  {failure.slot}: {failure.reason}",
            file=sys.stderr,
        )
    if outcome.cancelled:
        print(
            f"cancelled after {outcome.attempted}/{outcome.planned} "
            f"request(s); nothing stored",
            file=sys.stderr,
        )
        return 1
    if outcome.unattempted:
        print(
            f"{len(outcome.unattempted)} slot(s) unattempted",
            file=sys.stderr,
        )
    if not outcome.records:
        print(f"nothing captured from {label}", file=sys.stderr)
        return 1
    policy = syxdb.policy_of(args)
    with mutable_store(_capture_target(args)) as store:
        try:
            _check_target(store)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        try:
            with store.transaction():
                result = _walk_capture(store, outcome, notes, policy)
        except (sqlite3.Error, ValueError, KeyError) as exc:
            print(f"capture rolled back: {exc}", file=sys.stderr)
            return 1
    print(f"captured {result.inserted}, skipped {result.skipped} from {label}")
    partial = bool(outcome.failures or outcome.unattempted)
    if partial:
        print(
            f"partial: {len(outcome.failures)} failed, "
            f"{len(outcome.unattempted)} unattempted",
            file=sys.stderr,
        )
    return 1 if partial else 0


# --- registration ------------------------------------------------------------


def add_import_flags(
    sp: argparse.ArgumentParser,
    *,
    dry_run: bool = True,
    files: bool = False,
    kind: bool = True,
) -> None:
    """The flags import and capture share: policy, target, optional dry run."""
    syxdb.add_cli(sp, selection=False, dry_run=dry_run)
    if kind:
        sp.add_argument("--kind", choices=list(KINDS), default=None)
    if files:
        sp.add_argument("file", nargs="+")


def register(sub: Any) -> None:
    """Add the eight ``db-*`` commands to the CLI's subparsers."""
    sp = sub.add_parser("db-import", help="import SysEx records into the library")
    add_import_flags(sp, files=True)
    sp.set_defaults(handler=_cmd_import)

    sp = sub.add_parser("db-list", help="list library records")
    syxdb.add_cli(sp, policy=False, dry_run=False)
    sp.add_argument("--kind", choices=list(KINDS), default=None)
    sp.add_argument(
        "--order",
        choices=sorted(("id", "name", "rating", "added")),
        default="id",
    )
    sp.add_argument("--inactive", action="store_true")
    sp.set_defaults(handler=_cmd_list)

    for name, handler, help_text in (
        ("db-fav", _cmd_fav, "toggle a record's favourite mark"),
        ("db-rate", _cmd_rate, "set a record's rating"),
        ("db-tag", _cmd_tag, "replace a record's tags"),
        ("db-note", _cmd_note, "replace a record's note"),
    ):
        sp = sub.add_parser(name, help=help_text)
        syxdb.add_cli(sp, selection=False, policy=False, dry_run=False)
        sp.add_argument("id", type=int)
        if name == "db-rate":
            sp.add_argument("stars", type=int, metavar="0-5")
        elif name == "db-tag":
            sp.add_argument("tags")
        elif name == "db-note":
            sp.add_argument("text")
        sp.set_defaults(handler=handler)

    sp = sub.add_parser("db-dedupe", help="report or clean duplicate groups")
    syxdb.add_cli(sp, selection=False, policy=False, dry_run=False)
    sp.add_argument("--kind", choices=list(KINDS), default=None)
    mode = sp.add_mutually_exclusive_group()
    mode.add_argument("--report", action="store_true", default=True)
    mode.add_argument("--discard", action="store_true")
    sp.set_defaults(handler=_cmd_dedupe)

    sp = sub.add_parser("db-capture", help="read stored records from the instrument")
    add_import_flags(sp, dry_run=False, kind=False)
    sp.add_argument(
        "--bank",
        action="append",
        required=True,
        choices=list(cap.CAPTURABLE_BANKS),
        help="a bank to read; repeat for more than one",
    )
    sp.add_argument(
        "--slot",
        action="append",
        type=int,
        default=[],
        metavar="N",
        help="one 1-based display number; needs exactly one --bank",
    )
    sp.set_defaults(handler=_cmd_capture, needs_device=True)


# --- preflight and dispatch --------------------------------------------------


def preflight(args: argparse.Namespace) -> None:
    """Everything that can be refused before a port or library is opened."""
    command = args.command
    if command == "db-list":
        try:
            syxdb.selection_of(args)
        except ValueError as exc:
            raise UsageError(str(exc)) from exc
    elif command == "db-rate":
        if not 0 <= args.stars <= syxdb.MAX_RATING:
            raise UsageError(f"a rating is 0-{syxdb.MAX_RATING}, not {args.stars}")
    elif command == "db-capture":
        try:
            cap.selection(args.bank, args.slot or ())
        except (LookupError, ValueError) as exc:
            raise UsageError(str(exc)) from exc
        resolved = _capture_target(args)
        if resolved != ":memory:":
            if os.path.isdir(resolved):
                raise UsageError(f"{resolved} is a directory, not a library file")
            # An existing target is checked now, not after the device has
            # already answered: a broken file or an incompatible schema is
            # refused before any MIDI is opened, not after a slot is read.
            if os.path.exists(resolved):
                try:
                    with snapshot_store(resolved) as probe:
                        _check_target(probe)
                except (
                    ValueError,
                    sqlite3.Error,
                    OSError,
                    RuntimeError,
                ) as exc:
                    raise UsageError(str(exc)) from exc
        try:
            _capture_notes(args)
        except (sqlite3.Error, RuntimeError, OSError) as exc:
            raise UsageError(str(exc)) from exc
    elif command == "db-import":
        for path in args.file:
            if os.path.isdir(path):
                raise UsageError(f"{path} is a directory, not a file")


def run(args: argparse.Namespace, device: Any = None) -> int:
    """Dispatch one parsed ``db-*`` command."""
    try:
        if getattr(args, "needs_device", False):
            return _cmd_capture(args, device)
        handler = args.handler
        return int(handler(args) or 0)
    except sqlite3.Error as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
