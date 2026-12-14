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

"""The ``db-*`` commands for the local library and explicit device operations.

Import, listing, annotations, duplicate reports and capture all store the
XV-2020's own bodies in the shared :mod:`vinsynlib.syxdb` store. Capture
reads the instrument; restore writes a backed-up user slot, and JV import
uses the temporary edit buffer.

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
import json
import os
import sqlite3
import sys
import tempfile
import time
import urllib.parse
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any, cast

from vinsynlib import render, syxdb

from xv import banks
from xv import capture as cap
from xv import importer, importplan, jv, jvconvert, layouts, records, restore
from xv import userbackup, userwrite
from xv import syxdb as libdb
from xv.layouts import KINDS

from rxved import favorites as favmod
from rxved.syxdblib import SlotNote

__all__ = [
    "DEVICE_COMMANDS",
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

#: The ``db-*`` commands that talk to the instrument: one reads it, one
#: writes a single record back into a user slot, one converts JV-1080
#: patches through the edit buffer, one loads a planned batch of records
#: into a user bank, and one writes a load run's changed slots back.
DEVICE_COMMANDS: tuple[str, ...] = (
    "db-capture",
    "db-restore",
    "db-jv-import",
    "db-load",
    "db-undo-load",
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
    """The library for device-generated records, demo-safe by default.

    A demo sweep or conversion invents its data, so an unnamed ``--db`` must
    not resolve to the user's real, persistent library -- the same rule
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


def _probe_existing_target(resolved: str) -> None:
    """Refuse a broken or incompatible existing library, before any MIDI.

    An existing target is checked now, not after the device has already
    answered: a broken file or an incompatible schema is refused before
    any MIDI is opened, not after a slot is read. A missing target is
    fine -- the command that writes creates it -- and ``":memory:"`` has
    nothing on disk to probe.
    """
    if resolved == ":memory:":
        return
    if os.path.isdir(resolved):
        raise UsageError(f"{resolved} is a directory, not a library file")
    if not os.path.exists(resolved):
        return
    try:
        with snapshot_store(resolved) as probe:
            _check_target(probe)
    except (ValueError, sqlite3.Error, OSError, RuntimeError) as exc:
        raise UsageError(str(exc)) from exc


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
    if source.ignored:
        extra.append(
            f"{source.ignored} byte(s) after the patches not imported "
            "(their meaning is unknown)"
        )
    if extra:
        print(f"  also: {', '.join(extra)}", file=sys.stderr)
    if source.other_roland and not source.records:
        hint = importer.sibling_hint(source.path)
        if hint:
            print(f"  note: {hint}", file=sys.stderr)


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
    refused = 0
    for path in args.file:
        try:
            source = importer.read_import(path)
        except (OSError, ValueError) as exc:
            # One unreadable container must not cost the rest of the batch.
            # The importer's damage model is per file: name the refusal, keep
            # going, and let the exit code say that something was not read.
            print(f"{path}: refused: {exc}", file=sys.stderr)
            refused += 1
            continue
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
            code = _import_sources(store, sources, args, dry_run=True)
    else:
        with mutable_store(args.db) as store:
            try:
                _check_target(store)
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
            code = _import_sources(store, sources, args, dry_run=False)
    return 1 if refused else code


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


def _apply_pace(device: Any, args: argparse.Namespace) -> None:
    """Honour --gap before a sweep sends anything.

    Refused rather than ignored on a device that has no settable pace: an
    accepted-and-ignored flag would say the sweep was slowed when it was
    not.
    """
    gap = getattr(args, "gap", None)
    if gap is None:
        return
    pace = getattr(device, "pace", None)
    if pace is None:
        raise UsageError("this device has no settable send pace")
    pace(gap)


def _cmd_capture(args: argparse.Namespace, device: Any) -> int:
    if device is None:
        print("error: capture needs a device (or --demo)", file=sys.stderr)
        return 1
    _apply_pace(device, args)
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


# --- JV conversion import ----------------------------------------------------


def _jv_display(patch: jv.JvPatch) -> str:
    """A JV patch for a message: its area and display slot, no row id."""
    if patch.slot is None:
        return patch.area_label
    return f"{patch.area_label} {patch.slot:03d}"


def _jv_note(non_internal: tuple[int, ...]) -> str:
    """The stored note for a conversion whose source tones may not survive."""
    if not non_internal:
        return ""
    tones = ", ".join(map(str, non_internal))
    return (
        f"JV source tone(s) {tones} use a non-INT wave group "
        "(PCM card or expansion board); this conversion may sound different"
    )


def _jv_plan_and_summaries(
    args: argparse.Namespace,
) -> tuple[tuple[tuple[str, jv.JvPatch], ...], tuple[str, ...]]:
    """Every JV patch in the named files, in file order, with per-file summaries.

    Each file is read before any port opens. A directory, an unreadable
    file or a file with no JV patches is refused by name here, so the
    refusal costs a message rather than a conversion started on nothing.
    The summary for a file names the JV material that is not converted
    (performances, rhythm sets and the like), via
    :func:`xv.importer.jv_summary`.
    """
    plan: list[tuple[str, jv.JvPatch]] = []
    summaries: list[str] = []
    for path in args.file:
        if os.path.isdir(path):
            raise UsageError(f"{path} is a directory, not a file")
        try:
            source = importer.read_import(path)
        except (OSError, ValueError) as exc:
            raise UsageError(f"{path}: {exc}", 1) from exc
        plan.extend((path, patch) for patch in source.jv_patches)
        variants = tuple(p.variant for p in source.jv_patches)
        summary = importer.jv_summary(
            len(source.jv_patches), source.jv_other, variants=variants
        )
        summaries.append(f"{path}: {summary}")
    if not plan:
        raise UsageError(
            "no JV-1080 or JV-2080 patches in "
            + ", ".join(args.file)
            + "; "
            + "; ".join(summaries),
            1,
        )
    return tuple(plan), tuple(summaries)


def _jv_plan_from_args(
    args: argparse.Namespace,
) -> tuple[tuple[tuple[str, jv.JvPatch], ...], tuple[str, ...]]:
    """The plan preflight built, rebuilding it only if a caller skipped that."""
    cached_plan = getattr(args, "jv_plan", None)
    cached_summaries = getattr(args, "jv_summaries", None)
    if isinstance(cached_plan, tuple) and isinstance(cached_summaries, tuple):
        plan = cast("tuple[tuple[str, jv.JvPatch], ...]", cached_plan)
        summaries = cast("tuple[str, ...]", cached_summaries)
        return plan, summaries
    return _jv_plan_and_summaries(args)


def _preflight_jv_import(args: argparse.Namespace) -> None:
    """Refuse a JV conversion that cannot or must not run, before any port.

    Reads every file, probes an existing target library the way the
    capture branch does, and -- without ``--yes`` -- refuses with the
    plan and its rough duration, having sent nothing. The duration is
    stated as ``about``: it counts two gap-length waits per patch at the
    chosen pacing, which is an estimate, not a measurement.
    """
    plan, summaries = _jv_plan_and_summaries(args)
    args.jv_plan = plan
    args.jv_summaries = summaries
    _probe_existing_target(_capture_target(args))
    if getattr(args, "yes", False):
        return
    gap_value = getattr(args, "gap", None)
    gap = float(gap_value) if gap_value is not None else jvconvert.JV_PACE
    minutes = max(1, round(len(plan) * 2.0 * (gap / 0.1) / 60))
    raise UsageError(
        f"this sends {len(plan)} JV patch(es) from {len(args.file)} "
        "file(s) to the XV-2020, one at a time, through its JV temporary "
        "patch area (03 00 xx 00); the edit buffer is replaced during the "
        f"run and restored afterwards; about {minutes} min at {gap} s "
        "pacing. Nothing has been sent. Re-run with --yes.",
        2,
    )


def _apply_jv_pace(device: Any, args: argparse.Namespace) -> None:
    """Pace a conversion: ``--gap`` if given, else the proven JV pace.

    Refused rather than ignored on a device with no settable pace, for
    the same reason as :func:`_apply_pace`: an accepted-and-ignored flag
    would say the conversion was slowed when it was not.
    """
    if getattr(args, "gap", None) is not None:
        _apply_pace(device, args)
        return
    pace = getattr(device, "pace", None)
    if pace is None:
        raise UsageError("this device has no settable send pace")
    pace(jvconvert.JV_PACE)


def _report_jv_outcome(outcome: jvconvert.ConvertOutcome) -> None:
    """A conversion sweep's failures and edit-buffer verdict, on stderr."""
    for failure in outcome.failures:
        print(f"  {_jv_display(failure.patch)}: {failure.reason}", file=sys.stderr)
    if outcome.stopped_by_timeout:
        print(
            "stopped: the unit went silent; "
            f"{len(outcome.unattempted)} patch(es) not sent",
            file=sys.stderr,
        )
    if outcome.restored is True:
        print("edit buffer restored", file=sys.stderr)
    elif outcome.restored is False:
        print(
            f"WARNING: the edit buffer was NOT restored: {outcome.restore_detail}",
            file=sys.stderr,
        )


def _jv_succeeded(outcome: jvconvert.ConvertOutcome) -> bool:
    """Whether a conversion sweep may be reported as wholly successful."""
    return not (
        outcome.failures
        or outcome.unattempted
        or outcome.cancelled
        or outcome.restored is not True
    )


def _store_jv_records(
    args: argparse.Namespace,
    plan: tuple[tuple[str, jv.JvPatch], ...],
    outcome: jvconvert.ConvertOutcome,
) -> WalkResult | None:
    """Store converted patches under the usual policy, or ``None`` if refused.

    The conversion already happened, so a refusal here -- a target this
    build cannot mix with, or a transaction that rolls back -- is
    reported and the caller exits 1 rather than claiming success for
    patches that are not in the library.
    """
    policy = syxdb.policy_of(args)
    with mutable_store(_capture_target(args)) as store:
        try:
            _check_target(store)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return None
        result = WalkResult()
        try:
            with store.transaction():
                for converted in outcome.records:
                    display = _jv_display(converted.patch)
                    if not _decide(store, converted.body, "patch", policy, display):
                        result.skipped += 1
                        continue
                    store.insert_record(
                        converted.body,
                        kind="patch",
                        source_kind="jv",
                        source_path=plan[converted.index][0],
                        source_slot=converted.patch.slot,
                        source_label=converted.patch.area_label,
                        note=_jv_note(converted.non_internal),
                    )
                    result.inserted += 1
        except (sqlite3.Error, ValueError, KeyError) as exc:
            print(f"JV import rolled back: {exc}", file=sys.stderr)
            return None
    return result


def _cmd_jv_import(args: argparse.Namespace, device: Any) -> int:
    """Convert JV-1080/2080 patches through the XV-2020 and store the results.

    This is a device command, deliberately separate from the port-free
    ``db-import``: a JV patch becomes an XV patch only inside a connected
    XV-2020, to whose JV temporary patch area (``03 00 xx 00``) its
    frames are sent. That writes the unit's edit buffer -- bounded, and
    restored by :func:`xv.jvconvert.convert` itself, so it is not the
    arm-then-fire fence ``db-restore`` needs -- and never stored user
    memory: the only addresses conversion frames may carry are the
    temporary-area allowlist in :mod:`xv.jv`. ``db-import`` stays
    port-free, which is why this is its own command, gated on ``--yes``
    in preflight, before any port opens.
    """
    if device is None:
        print("error: JV import needs a device (or --demo)", file=sys.stderr)
        return 1
    plan, summaries = _jv_plan_from_args(args)
    _apply_jv_pace(device, args)
    for line in summaries:
        print(line)

    def progress(
        patch: jv.JvPatch,
        attempted: int,
        planned: int,
        _failures: int,
        _unattempted: int,
    ) -> None:
        label = "JV TEMP" if patch.slot is None else f"JV {patch.slot:03d} {patch.name}"
        print(
            render.progress(label, attempted, planned),
            end="",
            file=sys.stderr,
            flush=True,
        )

    outcome = jvconvert.convert(device, [patch for _, patch in plan], progress=progress)
    print("", file=sys.stderr)
    if outcome.snapshot_error:
        print(
            "nothing sent: could not read the edit buffer first: "
            f"{outcome.snapshot_error}",
            file=sys.stderr,
        )
        return 1
    _report_jv_outcome(outcome)
    if outcome.cancelled:
        print("cancelled; nothing stored", file=sys.stderr)
        return 1
    result = _store_jv_records(args, plan, outcome)
    if result is None:
        return 1
    print(
        f"converted {len(outcome.records)}, stored {result.inserted}, "
        f"skipped {result.skipped}"
    )
    return 0 if _jv_succeeded(outcome) else 1


# --- restore -----------------------------------------------------------------


def _record_name(body: bytes, kind: str) -> str:
    """A record's own name, or a placeholder that is honest about the gap."""
    name = str(libdb.CODEC.name(body, kind)).rstrip()
    return name or "(unnamed)"


def _restore_plan(args: argparse.Namespace) -> restore.RestorePlan:
    """Resolve and validate the one record a restore will write.

    Everything here happens before a port is opened: the source is read,
    its width and seven-bit-ness are checked, and the destination slot is
    resolved. A refusal costs a message, not a program change.
    """
    cached = getattr(args, "restore_plan", None)
    if isinstance(cached, restore.RestorePlan):
        return cached
    if (args.id is None) == (args.file is None):
        raise UsageError("choose one source: --id N from the library, or --file PATH")
    if args.id is not None and args.record is not None:
        raise UsageError(
            "--record picks a record inside --file; it has no meaning with --id"
        )
    kind = banks.bank(args.bank).kind
    if args.id is not None:
        with snapshot_store(args.db) as store:
            row = _one_id(store, args.id)
            if row.kind != kind:
                raise UsageError(
                    f"library row {row.id} is a {row.kind}; {args.bank} holds "
                    f"{kind} records"
                )
            body = bytes(row.record)
    else:
        try:
            source = importer.read_import(args.file)
        except (OSError, ValueError) as exc:
            raise UsageError(str(exc)) from exc
        matches = [record for record in source.records if record.kind == kind]
        if args.record is None:
            if len(matches) != 1:
                raise UsageError(
                    f"{args.file} holds {len(matches)} {kind} record(s); "
                    f"choose one with --record 1-{len(matches)}"
                )
            chosen = matches[0]
        else:
            if not 1 <= args.record <= len(matches):
                raise UsageError(
                    f"--record is 1-{len(matches)} for the {kind} records in "
                    f"{args.file}"
                )
            chosen = matches[args.record - 1]
        body = chosen.body
    try:
        return restore.plan(kind, args.bank, args.slot, body)
    except (LookupError, ValueError) as exc:
        raise UsageError(str(exc)) from exc


def _backup_path(args: argparse.Namespace) -> str:
    """Where the pre-write backup goes: never the library, never reused."""
    if args.backup:
        return os.path.abspath(str(args.backup))
    # Resolve through _capture_target, not _target_path: a --demo run with
    # no explicit --db targets ":memory:" (see _capture_target), so its
    # implicit backup belongs in the temp dir below rather than beside the
    # user's real library. An explicit --db is still honoured, even in demo.
    # db-restore shares this path, so it gets the same demo-safe default.
    target = _capture_target(args)
    folder = (
        tempfile.gettempdir()
        if target == ":memory:"
        else os.path.dirname(os.path.abspath(target))
    )
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return os.path.join(folder, f"rxved-user-banks-{stamp}.db")


def _backup_user_banks(
    device: Any, path: str, banks: Sequence[str] = cap.CAPTURABLE_BANKS
) -> tuple[int, cap.CaptureOutcome]:
    """Read the named user banks into ``path`` before anything is written.

    Unconditional and first, as the fence requires: a store that cannot be
    undone is not one this program performs. By default all three user
    banks are read, which is what ``db-restore`` uses; ``db-load`` and
    ``db-undo-load`` name only the one bank they will write. An
    incomplete sweep of the banks named is a refusal -- not a warning --
    because a backup with holes in it would leave the very slots a write
    is about to overwrite unprotected.
    """

    def progress(
        slot: Any, attempted: int, planned: int, failures: int, unattempted: int
    ) -> None:
        line = render.progress(
            f"backup {slot.bank_id} {slot.number:03d}", attempted, planned
        )
        if failures or unattempted:
            line += f"  failed {failures}, unattempted {unattempted}"
        print(line, end="", file=sys.stderr, flush=True)

    existed = os.path.exists(path)
    try:
        result = userbackup.backup_user_banks(
            device, path, banks=banks, progress=progress
        )
    except userbackup.BackupRefused as exc:
        # The blank line ends the progress line the sweep was printing;
        # a path refused before any request has no line to end.
        if not existed:
            print("", file=sys.stderr)
        raise UsageError(str(exc), 1) from exc
    print("", file=sys.stderr)
    return result.count, result.outcome


def _captured_name(outcome: cap.CaptureOutcome, bank_id: str, slot: int) -> str:
    """What the destination holds now, from the backup just taken."""
    for captured in outcome.records:
        if (captured.slot.bank_id, captured.slot.number) == (bank_id, slot):
            return repr(_record_name(captured.body, captured.slot.kind))
    return "its current contents"


def _cmd_restore(args: argparse.Namespace, device: Any) -> int:
    """Write one record into a user slot. **Destructive.**

    The order is the fence: resolve and validate, back up every user bank,
    name what is about to be replaced, then send block by block and read
    each one back. A failed backup returns before the first DT1.
    """
    if not getattr(args, "yes", False):
        raise UsageError("restore requires --yes; nothing has been sent", 2)
    if device is None:
        print("error: restore needs a device (or --demo)", file=sys.stderr)
        return 1
    plan = _restore_plan(args)
    path = _backup_path(args)
    _apply_pace(device, args)
    count, outcome = _backup_user_banks(device, path)
    previous = _captured_name(outcome, plan.bank_id, plan.slot)
    name = _record_name(plan.body, plan.kind)
    print(f"backed up {count} user-bank record(s) to {path}")
    print(
        f"overwriting {restore.describe(plan.bank_id, plan.slot)} "
        f"({previous}) with {name!r}"
    )

    completed = 0

    def progress(done: int, total: int) -> None:
        nonlocal completed
        completed = done
        print(
            render.progress("block", done, total), end="", file=sys.stderr, flush=True
        )

    try:
        mismatched = device.write_record_blocks(
            plan.kind, plan.base, plan.body, on_progress=progress
        )
    except (Exception, KeyboardInterrupt) as exc:
        labels = [block.label for block in layouts.LAYOUTS[plan.kind].blocks]
        finished = ", ".join(labels[:completed]) or "none reported"
        possible = labels[completed] if completed < len(labels) else "unknown"
        print(
            f"\nWARNING: {restore.describe(plan.bank_id, plan.slot)} may be "
            f"partially overwritten. Blocks completed before failure: {finished}; "
            f"next block possibly attempted: {possible}. Sends are unacknowledged; "
            f"unconfirmed writes may not have landed. Backup: {path}. "
            f"Failure: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 130 if isinstance(exc, KeyboardInterrupt) else 1
    print("", file=sys.stderr)
    if mismatched:
        print(
            f"WARNING: {restore.describe(plan.bank_id, plan.slot)} may be "
            f"partially overwritten: {len(mismatched)} block(s) did not read "
            f"back as written: {', '.join(mismatched)}. The backup is at {path}.",
            file=sys.stderr,
        )
        return 1
    print(f"restored {name!r} into {restore.describe(plan.bank_id, plan.slot)}")
    return 0


# --- batch load ----------------------------------------------------------------

#: The record kinds a load into USER or R-USER can hold; anything else a
#: source holds is reported and ignored, never silently dropped.
_LOAD_KINDS = ("patch", "rhythm")

#: The one send pace proven on the maintainer's unit; the default when
#: ``--gap`` is not given, as in :func:`_apply_jv_pace`.
_LOAD_PACE = 0.1


def _load_item(
    body: bytes, kind: str, source_label: str, source_slot: int | None
) -> importplan.SourceItem:
    """One prepared record, its name decoded from its own body."""
    return importplan.SourceItem(
        kind=kind,
        body=body,
        name=str(libdb.CODEC.name(body, kind)).rstrip(),
        source_label=source_label,
        source_slot=source_slot,
    )


def _record_numbers(args: argparse.Namespace) -> list[int]:
    """The ``--record`` numbers given, repeatable and 1-based."""
    raw = getattr(args, "record", None)
    if raw is None:
        return []
    if isinstance(raw, int):
        return [raw]
    return [int(number) for number in raw]


def _load_items_from_file(
    args: argparse.Namespace, path: str
) -> tuple[importplan.SourceItem, ...]:
    """The usable records of one file, after any ``--record`` selection."""
    if os.path.isdir(path):
        raise UsageError(f"{path} is a directory, not a file", 1)
    try:
        source = importer.read_import(path)
    except (OSError, ValueError) as exc:
        raise UsageError(f"{path}: {exc}", 1) from exc
    usable = [record for record in source.records if record.kind in _LOAD_KINDS]
    ignored = len(source.records) - len(usable)
    if ignored:
        print(
            f"ignored {ignored} record(s) in {path} that are not patches or rhythms",
            file=sys.stderr,
        )
    numbers = _record_numbers(args)
    if numbers:
        chosen: list[importer.ImportedRecord] = []
        for number in numbers:
            if not 1 <= number <= len(usable):
                raise UsageError(
                    f"--record {number} is out of range: {path} holds "
                    f"{len(usable)} usable record(s) (patch or rhythm)"
                )
            chosen.append(usable[number - 1])
    else:
        chosen = usable
    if not chosen:
        raise UsageError(f"{path}: no patch or rhythm records to load", 1)
    return tuple(
        _load_item(bytes(record.body), record.kind, record.area_label, record.slot)
        for record in chosen
    )


def _load_items_from_library(
    args: argparse.Namespace,
) -> tuple[importplan.SourceItem, ...]:
    """The usable library rows named by repeatable ``--id``."""
    raw = getattr(args, "id", None) or []
    ids = [raw] if isinstance(raw, int) else list(raw)
    items: list[importplan.SourceItem] = []
    ignored = 0
    # Open the demo-safe capture target, not ``args.db`` directly: with
    # ``--demo`` and no explicit ``--db`` this reads the in-memory library
    # a demo run invents its data in, never the user's real library --
    # the same rule :func:`_capture_target` states. An explicit ``--db``
    # is still honoured, even in demo.
    with snapshot_store(_capture_target(args)) as store:
        for record_id in ids:
            row = _one_id(store, int(record_id))
            if row.kind not in _LOAD_KINDS:
                ignored += 1
                continue
            items.append(
                _load_item(
                    bytes(row.record), row.kind, row.source_label, row.source_slot
                )
            )
    if ignored:
        print(
            f"ignored {ignored} library record(s) that are not patches or rhythms",
            file=sys.stderr,
        )
    if not items:
        raise UsageError("no patch or rhythm records to load", 1)
    return tuple(items)


def _load_items(args: argparse.Namespace) -> tuple[importplan.SourceItem, ...]:
    """The prepared source records for a load, from ``--file`` or ``--id``."""
    if getattr(args, "record", None) and getattr(args, "id", None):
        raise UsageError(
            "--record picks record(s) inside --file; it has no meaning with --id"
        )
    file_path = getattr(args, "file", None)
    if file_path is not None:
        return _load_items_from_file(args, str(file_path))
    return _load_items_from_library(args)


def _parse_load_map(
    args: argparse.Namespace, items: Sequence[importplan.SourceItem]
) -> tuple[tuple[int, int], ...]:
    """The ``--map SRC:DST`` entries as ``(0-based source index, slot)`` pairs."""
    raw_entries = getattr(args, "map", None) or []
    if isinstance(raw_entries, str):
        raw_entries = [raw_entries]
    parsed: list[tuple[int, int]] = []
    for raw in raw_entries:
        text = str(raw)
        parts = text.split(":")
        if len(parts) != 2:
            raise UsageError(f"--map {text!r} is not SRC:DST")
        try:
            src, dst = int(parts[0]), int(parts[1])
        except ValueError as exc:
            raise UsageError(f"--map {text!r} is not SRC:DST") from exc
        if src < 1 or dst < 1:
            raise UsageError(f"--map {text!r}: SRC and DST are 1-based numbers")
        if src > len(items):
            raise UsageError(
                f"--map {text!r}: source record {src} is outside the "
                f"{len(items)} chosen source record(s)"
            )
        parsed.append((src - 1, dst))
    return tuple(parsed)


def _check_load_backup(args: argparse.Namespace, path: str) -> None:
    """Refuse a backup path that would be unsafe: the checks ``db-restore`` makes."""
    # A demo load/undo with no explicit --db targets ":memory:" (see
    # _capture_target): it invents its data and must not resolve to the
    # user's real library. The same applies to every load/undo target below.
    if os.path.abspath(path) == os.path.abspath(_capture_target(args)):
        raise UsageError(f"{path} is the library itself; a backup must be its own file")
    if os.path.exists(path):
        raise UsageError(f"{path} already exists; choose a fresh --backup path")
    folder = os.path.dirname(path) or "."
    if not os.path.isdir(folder):
        raise UsageError(f"{folder} is not a directory")


def _resolve_load_backup_path(args: argparse.Namespace) -> str:
    """The backup path to use: the one preflight checked, or a fresh checked one.

    If ``args`` carries a ``load_backup_path`` from preflight, that exact
    path is used rather than recomputing one (a recomputed stamped path
    would be a different file from the one that was checked). The check
    is repeated either way, so a path that has become unsafe since
    preflight -- or a handler reached with no preflight at all -- is
    still refused before anything is sent. Checking never creates the
    folder: a missing folder is a refusal, not a side effect.
    """
    cached = getattr(args, "load_backup_path", None)
    path = str(cached) if isinstance(cached, str) and cached else _backup_path(args)
    _check_load_backup(args, path)
    args.load_backup_path = path
    return path


def _load_plan_and_source(
    args: argparse.Namespace,
) -> tuple[importplan.SourceItem, ...]:
    """Prepare a load before any port opens, and cache it on ``args``.

    Reads and selects the source records, probes the target library,
    checks the backup path and parses any ``--map``. The plan refusals do
    not depend on the snapshot, so the selection is also planned here
    against an empty snapshot and any refused step (or a planner
    ``ValueError``, wrapped as ``UsageError(..., 2)`` by
    :func:`_build_load_plan`) is refused before any port opens or backup
    file is created. The handler still re-plans against the real snapshot
    the pre-write backup provides and keeps its own refusal check, so it
    does not depend on this preflight having run.
    """
    items = _load_items(args)
    args.load_items = items
    _probe_existing_target(_capture_target(args))
    _resolve_load_backup_path(args)
    args.load_map = (
        None if getattr(args, "whole", False) else _parse_load_map(args, items)
    )
    plan = _build_load_plan(args, items, importplan.Snapshot())
    if plan.refused:
        detail = "; ".join(
            f"slot {step.slot:03d} refused: {step.reason}" for step in plan.refused
        )
        raise UsageError(f"load refused; nothing was written: {detail}", 2)
    return items


def _preflight_load(args: argparse.Namespace) -> None:
    """Refuse an unconfirmed load, naming what it would overwrite.

    Without ``--yes`` the per-slot names cannot be shown yet: reading
    what a slot holds needs the unit, and the snapshot is taken only
    with the backup that precedes a confirmed write. That is stated
    plainly rather than guessed at from the library.
    """
    items = _load_plan_and_source(args)
    if getattr(args, "yes", False):
        return
    gap = getattr(args, "gap", None)
    pace = float(gap) if gap is not None else _LOAD_PACE
    slots = len(items) if getattr(args, "whole", False) else len(args.load_map or ())
    raise UsageError(
        f"this loads {len(items)} record(s) into {args.bank}: it would "
        f"overwrite {slots} slot(s) there, assuming the whole selection; "
        f"backup: {args.load_backup_path}; pacing {pace} s. The names in "
        "the slots it would replace cannot be shown yet, because reading "
        "them needs the unit (the snapshot is taken with the backup). "
        "Nothing has been sent. Re-run with --yes.",
        2,
    )


def _apply_load_pace(device: Any, args: argparse.Namespace) -> None:
    """Pace a load: ``--gap`` if given, else the one proven pace."""
    if getattr(args, "gap", None) is not None:
        _apply_pace(device, args)
        return
    pace = getattr(device, "pace", None)
    if pace is None:
        raise UsageError("this device has no settable send pace")
    pace(_LOAD_PACE)


def _destination_snapshot(
    outcome: cap.CaptureOutcome, bank_id: str
) -> importplan.Snapshot:
    """What the destination bank holds now, from the backup just taken."""
    names: dict[int, str] = {}
    bodies: dict[int, bytes] = {}
    for captured in outcome.records:
        if captured.slot.bank_id != bank_id:
            continue
        names[captured.slot.number] = str(
            libdb.CODEC.name(captured.body, captured.slot.kind)
        ).rstrip()
        bodies[captured.slot.number] = bytes(captured.body)
    return importplan.Snapshot(names=names, bodies=bodies)


def _build_load_plan(
    args: argparse.Namespace,
    items: Sequence[importplan.SourceItem],
    snapshot: importplan.Snapshot,
) -> importplan.LoadPlan:
    """Plan the prepared items into the destination bank, or refuse whole."""
    try:
        if getattr(args, "whole", False):
            return importplan.plan_whole(items, args.bank, snapshot)
        mapping = getattr(args, "load_map", None)
        if not isinstance(mapping, tuple):
            mapping = _parse_load_map(args, items)
        if not mapping:
            raise UsageError("choose --whole or at least one --map SRC:DST")
        return importplan.plan_map(items, args.bank, mapping, snapshot)
    except ValueError as exc:
        raise UsageError(str(exc), 2) from exc


def _print_load_plan(plan: importplan.LoadPlan) -> None:
    """The whole plan, before anything is sent: every step and its verdict."""
    for step in plan.steps:
        head = (
            f'slot {step.slot:03d} <- "{step.item.name}" (replaces "{step.replaces}")'
        )
        if step.state == "identical":
            print(f"{head} identical, skipped")
        elif step.state == "refused":
            print(f"{head} refused: {step.reason}")
        else:
            print(head)
    print(f"{len(plan.writing)} slot(s) will be overwritten in {plan.bank_id}")


def _report_load_outcome(outcome: userwrite.WriteOutcome, backup_path: str) -> None:
    """A write sweep's failures, mismatches and the partial-write warnings.

    Every failure gets its own partial-write warning, however many blocks
    were confirmed before it. ``write_record_blocks`` sends a block's DT1
    before it reads that block back, so a failure with zero blocks
    confirmed may already have sent the first block -- for a patch, the
    Common block carrying its name. Gating the warning on a non-zero
    confirmed count, or on an interrupt, would leave exactly that slot
    unwarned and, because only verified slots were recorded for undo,
    unrestorable.
    """
    for failure in outcome.failures:
        print(f"slot {failure.step.slot:03d}: {failure.reason}", file=sys.stderr)
    for result in outcome.written:
        if result.mismatched:
            print(
                f"slot {result.step.slot:03d}: blocks did not read back "
                f"identical: {', '.join(result.mismatched)}",
                file=sys.stderr,
            )
    if outcome.stopped_by_timeout:
        print(
            "stopped by timeout: the unit went silent; "
            f"{len(outcome.unattempted)} slot(s) not sent",
            file=sys.stderr,
        )
    if outcome.interrupted:
        print("interrupted", file=sys.stderr)
    if outcome.cancelled:
        print(
            f"cancelled after {outcome.attempted}/{outcome.planned} write(s)",
            file=sys.stderr,
        )
    for failure in outcome.failures:
        line = (
            f"WARNING: slot {failure.step.slot:03d} may be partially "
            "overwritten: its write was started and not confirmed"
        )
        if failure.blocks_confirmed:
            line += (
                f"; {failure.blocks_confirmed} block(s) confirmed before the failure"
            )
        line += f". Backup: {backup_path}"
        print(line, file=sys.stderr)


def _slots_in_write_order(plan: importplan.LoadPlan, slots: Sequence[int]) -> list[int]:
    """The given slots deduplicated, in the order ``plan.writing`` reaches them."""
    position = {step.slot: index for index, step in enumerate(plan.writing)}
    return sorted(set(slots), key=lambda slot: position.get(slot, len(position)))


def _started_slots(
    plan: importplan.LoadPlan, outcome: userwrite.WriteOutcome
) -> list[int]:
    """Every slot whose write was started, in write order, without duplicates.

    ``written`` and ``failures`` are each in attempt order but are not
    merged, so the combined set is ordered by each step's position in
    ``plan.writing``. A failed slot counts: its DT1 was sent before the
    read-back that failed, so it may be half-written and must be recorded
    for undo exactly like a verified one.
    """
    started = [result.step.slot for result in outcome.written] + [
        failure.step.slot for failure in outcome.failures
    ]
    return _slots_in_write_order(plan, started)


def _not_confirmed_slots(
    plan: importplan.LoadPlan, outcome: userwrite.WriteOutcome
) -> list[int]:
    """Started slots that were not confirmed, in write order."""
    unconfirmed = [failure.step.slot for failure in outcome.failures] + [
        result.step.slot for result in outcome.written if result.mismatched
    ]
    return _slots_in_write_order(plan, unconfirmed)


def _record_changed_slots(path: str, bank_id: str, slots: Sequence[int]) -> None:
    """Record which slots a load changed, beside its backup, for a later undo.

    A failure here is reported and does not undo a load that already
    landed; it only means the undo command is then unavailable for it.
    """
    message = userbackup.record_changed_slots(path, bank_id, slots)
    if message:
        print(message, file=sys.stderr)


def _writer_interrupted(
    plan: importplan.LoadPlan,
    path: str,
    started: Sequence[int],
    current_slot: int | None,
) -> int:
    """Report a writer that raised ``KeyboardInterrupt`` instead of returning.

    ``started`` is the slots the sweep actually started, tracked by the
    caller's progress callback (one entry per progress call) and passed
    in, rather than inferred from an attempt count minus one -- that
    inference assumed every earlier write in plan order had succeeded.
    The in-flight slot is recorded for undo together with the slots
    started before it, in write order and without duplicates: the
    interrupt can land after ``write_record_blocks`` returned, so that
    slot may be fully overwritten, and the undo re-plans against a fresh
    read of the unit, so a slot that was never written simply comes out
    ``identical`` and is skipped. Recording a started slot is always
    safe; omitting one can strand a damaged slot. The ``loaded`` count
    is the recorded count, so the two cannot disagree. Exit is 130 --
    the same verdict an interrupted outcome gets.

    When no progress call happened yet (``current_slot`` is ``None``
    and nothing was started) nothing was sent to any slot: say the
    interrupt came before any write started, name no slot as partially
    overwritten, and record nothing -- in particular no empty
    changed-slot record -- while still exiting 130.
    """
    skipped = len(plan.identical) + len(plan.refused)
    if current_slot is None and not started:
        print(
            "interrupted before any write started; nothing was written to any slot",
            file=sys.stderr,
        )
        print(f"loaded 0 of {len(plan.writing)}, skipped {skipped}")
        return 130
    slot = current_slot if current_slot is not None else started[-1]
    print(
        f"WARNING: slot {slot:03d} may be partially overwritten "
        f"(partially written). Backup: {path}",
        file=sys.stderr,
    )
    changed = _slots_in_write_order(plan, [*started, slot])
    _record_changed_slots(path, plan.bank_id, changed)
    print(f"loaded {len(changed)} of {len(plan.writing)}, skipped {skipped}")
    return 130


def _cmd_load(args: argparse.Namespace, device: Any) -> int:
    """Write a planned batch of records into a user bank. **Destructive.**

    The fence, in order: ``--yes`` (checked here too, not only in
    preflight), the backup path (the one preflight checked, or one
    computed and checked here when preflight did not run), pace, a full
    backup of the destination bank only, the plan against the snapshot
    that backup provides, the plan printed in full, then the writes --
    each verified block by block by read-back inside
    :func:`xv.userwrite.write` -- and finally every started slot
    recorded beside the backup: verified
    ones and failed ones alike, because a slot whose write was started
    may be half-written even when its read-back failed, and
    ``db-undo-load`` must be able to restore it. Every failure is warned
    about by name (:func:`_report_load_outcome`).

    Refusals are all-or-nothing, as they already are for
    ``db-undo-load``: a plan containing any refused step stops the whole
    run before the first DT1 is sent, not per slot. The backup has
    already been taken by then -- reading the destination bank is how
    the plan is built -- but nothing is written to the instrument.
    """
    if not getattr(args, "yes", False):
        raise UsageError("load requires --yes; nothing has been sent", 2)
    if device is None:
        print("error: load needs a device (or --demo)", file=sys.stderr)
        return 1
    cached = getattr(args, "load_items", None)
    if isinstance(cached, tuple):
        items = cast("tuple[importplan.SourceItem, ...]", cached)
    else:
        items = _load_items(args)
        args.load_items = items
    path = _resolve_load_backup_path(args)
    _apply_load_pace(device, args)
    count, backup_outcome = _backup_user_banks(device, path, banks=[args.bank])
    print(f"backed up {count} user-bank record(s) to {path}")
    snapshot = _destination_snapshot(backup_outcome, args.bank)
    plan = _build_load_plan(args, items, snapshot)
    _print_load_plan(plan)
    if plan.refused:
        print(
            f"{len(plan.refused)} record(s) refused; nothing was written",
            file=sys.stderr,
        )
        return 1
    if not plan.writing:
        print("every selected record is already in place; nothing was written")
        return 0
    started_slots: list[int] = []
    current_slot: int | None = None

    def progress(
        step: importplan.Step, count: int, planned: int, failures: int
    ) -> None:
        nonlocal current_slot
        started_slots.append(step.slot)
        current_slot = step.slot
        line = render.progress(f"{step.bank_id} {step.slot:03d}", count, planned)
        if failures:
            line += f"  failed {failures}"
        print(line, end="", file=sys.stderr, flush=True)

    try:
        outcome = userwrite.write(device, plan.steps, progress=progress)
    except KeyboardInterrupt:
        # xv.userwrite turns a device interrupt into an outcome; this is
        # the belt to that brace, for a writer that raises instead. The
        # in-flight slot may be half-written either way, so it is named
        # with the backup before anything else is reported.
        print("", file=sys.stderr)
        return _writer_interrupted(plan, path, started_slots, current_slot)
    print("", file=sys.stderr)
    _report_load_outcome(outcome, path)
    started = _started_slots(plan, outcome)
    _record_changed_slots(path, plan.bank_id, started)
    skipped = len(plan.identical) + len(plan.refused)
    line = f"loaded {len(started)} of {outcome.planned}, skipped {skipped}"
    not_confirmed = _not_confirmed_slots(plan, outcome)
    if not_confirmed:
        named = ", ".join(f"{slot:03d}" for slot in not_confirmed)
        line += f", {len(not_confirmed)} slot(s) not confirmed: {named}"
    print(line)
    if outcome.interrupted:
        return 130
    # ``plan.clean`` needs no test here: the refusal branch above has
    # already returned, so reaching this line means the plan was clean.
    return 0 if outcome.clean else 1


# --- undo a load ---------------------------------------------------------------


def _read_changed_slots(backup: str) -> tuple[str, tuple[int, ...]]:
    """The bank and slots a load run recorded beside its backup.

    The record is the ``<backup>.changed.json`` ``db-load`` writes, listing
    every slot whose write was started -- verified or not -- so a
    half-written slot can be restored. A
    missing or unreadable record cannot say which slots changed, so the
    backup cannot be undone slot-by-slot; a whole-bank restore is
    deliberately not offered here. A record of the wrong shape names the
    bad value rather than being guessed at.
    """
    changed_path = f"{backup}.changed.json"
    try:
        with open(changed_path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError) as exc:
        raise UsageError(
            f"{changed_path}: this file does not record which slots a load "
            f"changed ({exc}), so {backup} cannot be undone slot-by-slot; "
            "a whole-bank restore is deliberately not offered here",
            1,
        ) from exc
    if not isinstance(payload, dict):
        raise UsageError(
            f"{changed_path}: expected a record with bank and slots, not {payload!r}",
            1,
        )
    bank_raw = payload.get("bank")
    if bank_raw not in restore.DESTINATION_BANKS:
        raise UsageError(
            f"{changed_path}: bank {bank_raw!r} is not a destination bank "
            f"({', '.join(restore.DESTINATION_BANKS)})",
            1,
        )
    bank_id = str(bank_raw)
    slots_raw = payload.get("slots")
    if not isinstance(slots_raw, list) or not slots_raw:
        raise UsageError(
            f"{changed_path}: slots {slots_raw!r} is not a non-empty list "
            "of slot numbers",
            1,
        )
    bank = banks.bank(bank_id)
    first = bank.first_number
    last = first + bank.count - 1
    slots: list[int] = []
    for value in slots_raw:
        if isinstance(value, bool) or not isinstance(value, int):
            raise UsageError(
                f"{changed_path}: slot {value!r} is not a slot number for {bank_id}",
                1,
            )
        if not first <= value <= last:
            raise UsageError(
                f"{changed_path}: slot {value!r} is outside {bank_id} ({first}-{last})",
                1,
            )
        if value in slots:
            raise UsageError(
                f"{changed_path}: slot {value!r} is repeated in slots {slots_raw!r}",
                1,
            )
        slots.append(value)
    return bank_id, tuple(slots)


def _check_undo_backup_readable(backup: str) -> None:
    """Refuse a backup that is not a readable library, naming the error."""
    try:
        with snapshot_store(backup) as store:
            store.list_records()
    except (ValueError, sqlite3.Error, OSError, RuntimeError) as exc:
        raise UsageError(f"{backup} is not a readable library: {exc}", 1) from exc


def _undo_backup_rows(
    backup: str, bank_id: str, slots: Sequence[int]
) -> dict[int, syxdb.SyxRecord]:
    """Each listed slot's record in the backup, read read-only.

    A slot the backup does not hold for that bank is a refusal, not a
    silent skip: writing back a subset of what the record lists would
    leave the run half-undone while looking complete.
    """
    try:
        with snapshot_store(backup) as store:
            rows = store.list_records()
    except (ValueError, sqlite3.Error, OSError, RuntimeError) as exc:
        raise UsageError(f"{backup} is not a readable library: {exc}", 1) from exc
    by_slot: dict[int, syxdb.SyxRecord] = {}
    for row in rows:
        if row.source_label == bank_id and row.source_slot is not None:
            by_slot.setdefault(row.source_slot, row)
    result: dict[int, syxdb.SyxRecord] = {}
    for slot in slots:
        row = by_slot.get(slot)
        if row is None:
            raise UsageError(
                f"{backup} holds no {bank_id} slot {slot:03d} record; "
                f"slot {slot} is listed in the changed-slot record but "
                "cannot be restored from this backup",
                1,
            )
        result[slot] = row
    return result


def _undo_save_path(args: argparse.Namespace) -> str:
    """Where the undo's own pre-write backup goes: never a file in use."""
    explicit = getattr(args, "save", None)
    if explicit:
        return os.path.abspath(str(explicit))
    target = _capture_target(args)
    folder = (
        tempfile.gettempdir()
        if target == ":memory:"
        else os.path.dirname(os.path.abspath(target))
    )
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return os.path.join(folder, f"rxved-user-banks-{stamp}.db")


def _check_undo_save_path(args: argparse.Namespace, path: str, backup: str) -> None:
    """Refuse an unsafe ``--save`` path, as ``db-load`` checks ``--backup``."""
    if os.path.abspath(path) == os.path.abspath(_capture_target(args)):
        raise UsageError(f"{path} is the library itself; a backup must be its own file")
    if os.path.abspath(path) == os.path.abspath(backup):
        raise UsageError(
            f"{path} is the backup being undone from; the undo's own "
            "backup must be its own file"
        )
    if os.path.exists(path):
        raise UsageError(f"{path} already exists; choose a fresh --save path")
    folder = os.path.dirname(path) or "."
    if not os.path.isdir(folder):
        raise UsageError(f"{folder} is not a directory")


def _preflight_undo_load(args: argparse.Namespace) -> None:
    """Refuse an undo that cannot or must not run, before any port opens.

    The backup and its changed-slot record are read and checked here;
    without ``--yes`` the refusal names the backup, the bank and the
    slots, having sent nothing.
    """
    backup = str(args.backup)
    if os.path.isdir(backup):
        raise UsageError(f"{backup} is a directory, not a library file", 1)
    if not os.path.exists(backup):
        raise UsageError(f"{backup} does not exist", 1)
    _check_undo_backup_readable(backup)
    bank_id, slots = _read_changed_slots(backup)
    _undo_backup_rows(backup, bank_id, slots)
    _probe_existing_target(_capture_target(args))
    save_path = _undo_save_path(args)
    _check_undo_save_path(args, save_path, backup)
    args.undo_bank = bank_id
    args.undo_slots = slots
    args.undo_save_path = save_path
    if not getattr(args, "yes", False):
        named = ", ".join(f"{slot:03d}" for slot in slots)
        raise UsageError(
            f"this writes {backup} back into {bank_id} slot(s) {named}; "
            f"its own backup would go to {save_path}; nothing has been "
            "sent. Re-run with --yes.",
            2,
        )


def _undo_writer_stopped(
    plan: importplan.LoadPlan,
    path: str,
    started: Sequence[int],
    current_slot: int | None,
    exc: BaseException,
    failures_before_current: int = 0,
) -> int:
    """Report an undo writer that raised ``KeyboardInterrupt`` instead of returning.

    ``started`` is the tracked list of slots whose writes were started
    (appended in the caller's progress callback, as in ``_cmd_load``),
    not a count guessed at from an attempt number: ``writing[:attempted
    - 1]`` assumed every earlier write in plan order had succeeded, so
    one earlier failed write overcounted the restored slots by one.
    ``failures_before_current`` is the progress callback's failure
    count for the in-flight slot -- the failures already happened
    *before* it -- so the restored count is the started slots before
    the in-flight one, minus those failures: only what was actually
    written. The slot in flight may be half-written, so it is named
    with the save backup before anything else, and no changed-slot
    record is written for an undo. A timeout needs no such path here:
    ``xv.userwrite`` catches it itself and returns an outcome, whose
    failures :func:`_report_load_outcome` warns about unconditionally,
    naming this undo's own save backup.
    """
    reason = str(exc) or type(exc).__name__
    ordered = _slots_in_write_order(plan, started)
    if current_slot is None and not ordered:
        print(
            f"interrupted before any write started: {reason}",
            file=sys.stderr,
        )
        print(f"restored 0 of {len(plan.writing)} slot(s)")
        return 130
    slot = current_slot if current_slot is not None else ordered[-1]
    print(f"slot {slot:03d}: {reason}", file=sys.stderr)
    print(
        f"WARNING: slot {slot:03d} may be partially overwritten "
        f"(partially written). Backup: {path}",
        file=sys.stderr,
    )
    completed = [started_slot for started_slot in ordered if started_slot != slot]
    restored_count = max(len(completed) - failures_before_current, 0)
    print(f"restored {restored_count} of {len(plan.writing)} slot(s)")
    return 130


def _cmd_undo_load(args: argparse.Namespace, device: Any) -> int:
    """Write a load run's changed slots back from its backup. **Destructive.**

    An undo is itself a fenced write, like the load it reverses: it
    overwrites the slots a load changed, so whatever now holds them is
    backed up first, unconditionally, to the undo's own save file. The
    fence, in order: ``--yes`` (checked here too, not only in
    preflight), the bank named in the changed-slot record, pace, a
    backup of that bank only, the plan against the snapshot the backup
    provides, the plan printed in full, then the writes verified block
    by block by read-back inside :func:`xv.userwrite.write`.

    Anything the undo refuses -- a missing or malformed changed-slot
    record, a slot the backup does not hold, a plan with a refused step
    or no writing step -- is refused before the first DT1 is sent. The
    steps are built with :func:`xv.importplan.plan_map`, the planner a
    load uses, so an undo is validated by that one path (kind and bank
    match, slot range, width, seven-bit) rather than a second
    hand-rolled check. No ``.changed.json`` is written for the undo.
    A failed write -- a timeout included, which ``xv.userwrite`` returns
    as an outcome rather than raising -- is warned about by name by
    :func:`_report_load_outcome`, naming this undo's own save backup, so
    a slot whose write was started is never left silently half-written.
    """
    if not getattr(args, "yes", False):
        raise UsageError("undo requires --yes; nothing has been sent", 2)
    if device is None:
        print("error: undo needs a device (or --demo)", file=sys.stderr)
        return 1
    backup = str(args.backup)
    # Read the changed-slot record first, so the save backup below can
    # cover only the bank being written back, like a load's backup.
    bank_id, slots = _read_changed_slots(backup)
    _apply_load_pace(device, args)
    cached_save = getattr(args, "undo_save_path", None)
    save_path = (
        str(cached_save)
        if isinstance(cached_save, str) and cached_save
        else _undo_save_path(args)
    )
    _check_undo_save_path(args, save_path, backup)
    args.undo_save_path = save_path
    count, backup_outcome = _backup_user_banks(device, save_path, banks=[bank_id])
    print(f"backed up {count} user-bank record(s) to {save_path}")
    rows = _undo_backup_rows(backup, bank_id, slots)
    items: list[importplan.SourceItem] = []
    for slot in slots:
        row = rows[slot]
        items.append(
            _load_item(
                bytes(row.record),
                row.kind,
                row.source_label or bank_id,
                row.source_slot,
            )
        )
    snapshot = _destination_snapshot(backup_outcome, bank_id)
    try:
        plan = importplan.plan_map(
            items,
            bank_id,
            [(index, slot) for index, slot in enumerate(slots)],
            snapshot=snapshot,
        )
    except ValueError as exc:
        raise UsageError(str(exc), 1) from exc
    if plan.refused or not plan.writing:
        _print_load_plan(plan)
        if plan.refused:
            detail = "; ".join(
                f"slot {step.slot:03d} refused: {step.reason}" for step in plan.refused
            )
            raise UsageError(f"undo refused; nothing was written: {detail}", 1)
        named = ", ".join(f"{slot:03d}" for slot in slots)
        raise UsageError(
            f"undo refused; nothing was written: {bank_id} slot(s) {named} "
            "already hold the backed-up record(s), so there is no "
            "writing step",
            1,
        )
    _print_load_plan(plan)
    started_slots: list[int] = []
    current_slot: int | None = None
    failures_before_current = 0

    def progress(
        step: importplan.Step, count: int, planned: int, failures: int
    ) -> None:
        nonlocal current_slot, failures_before_current
        started_slots.append(step.slot)
        current_slot = step.slot
        failures_before_current = failures
        line = render.progress(f"{step.bank_id} {step.slot:03d}", count, planned)
        if failures:
            line += f"  failed {failures}"
        print(line, end="", file=sys.stderr, flush=True)

    try:
        outcome = userwrite.write(device, plan.steps, progress=progress)
    except KeyboardInterrupt as exc:
        print("", file=sys.stderr)
        return _undo_writer_stopped(
            plan,
            save_path,
            started_slots,
            current_slot,
            exc,
            failures_before_current,
        )
    print("", file=sys.stderr)
    _report_load_outcome(outcome, save_path)
    print(f"restored {len(outcome.written)} of {outcome.planned} slot(s)")
    if outcome.interrupted:
        return 130
    return 0 if outcome.clean else 1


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


def _add_gap_flag(sp: argparse.ArgumentParser, what: str) -> None:
    """The pace knob the device commands take, with the measured value."""
    sp.add_argument(
        "--gap",
        type=float,
        default=None,
        metavar="SECONDS",
        help=f"minimum gap between SysEx requests during {what} "
        f"(default: the bridge's 20 ms guess; 0.1 is the pace that "
        f"completed a sweep on the maintainer's unit)",
    )


def register(sub: Any) -> None:
    """Add the twelve ``db-*`` commands to the CLI's subparsers."""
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
    _add_gap_flag(sp, "the sweep")
    sp.set_defaults(handler=_cmd_capture, needs_device=True)

    sp = sub.add_parser(
        "db-restore",
        help="write one stored record into a user slot (overwrites it)",
    )
    syxdb.add_cli(sp, selection=False, policy=False, dry_run=False)
    source = sp.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--id",
        type=int,
        default=None,
        metavar="N",
        help="the library row to write",
    )
    source.add_argument(
        "--file",
        default=None,
        metavar="PATH",
        help="a file to take the record from instead of the library",
    )
    sp.add_argument(
        "--record",
        type=int,
        default=None,
        metavar="N",
        help="which record of --file to write, 1-based (default: the only one)",
    )
    sp.add_argument(
        "--bank",
        choices=list(restore.DESTINATION_BANKS),
        required=True,
        help="the user bank to overwrite",
    )
    sp.add_argument(
        "--slot",
        type=int,
        required=True,
        metavar="N",
        help="the 1-based display number to overwrite",
    )
    sp.add_argument(
        "--backup",
        default=None,
        metavar="PATH",
        help="where the full user-bank backup is written "
        "(default: beside the library, stamped)",
    )
    sp.add_argument(
        "--yes",
        action="store_true",
        help="confirm the overwrite; without it nothing is sent",
    )
    _add_gap_flag(sp, "the pre-write backup")
    sp.set_defaults(handler=_cmd_restore, needs_device=True)

    sp = sub.add_parser(
        "db-jv-import",
        help="convert JV-1080/2080 patches through the XV-2020 and store them",
    )
    add_import_flags(sp, dry_run=False, files=True, kind=False)
    sp.add_argument(
        "--yes",
        action="store_true",
        help="confirm; without it nothing is sent",
    )
    _add_gap_flag(sp, "the conversion")
    sp.set_defaults(handler=_cmd_jv_import, needs_device=True)

    sp = sub.add_parser(
        "db-load",
        help="write a planned batch of records into a user bank (overwrites it)",
    )
    syxdb.add_cli(sp, selection=False, policy=False, dry_run=False)
    source = sp.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--file",
        default=None,
        metavar="PATH",
        help="a file to take the records from instead of the library",
    )
    source.add_argument(
        "--id",
        type=int,
        action="append",
        default=[],
        metavar="N",
        help="a library row to load; repeat for more than one",
    )
    sp.add_argument(
        "--record",
        type=int,
        action="append",
        default=[],
        metavar="N",
        help="which record(s) of --file to load, 1-based; repeat for more "
        "(default: all)",
    )
    sp.add_argument(
        "--bank",
        choices=list(restore.DESTINATION_BANKS),
        required=True,
        help="the user bank to overwrite",
    )
    mode = sp.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--whole",
        action="store_true",
        help="load the chosen records into slots 1..N, in order",
    )
    mode.add_argument(
        "--map",
        action="append",
        default=[],
        metavar="SRC:DST",
        help="load chosen source record SRC (1-based) into slot DST; repeat for more",
    )
    sp.add_argument(
        "--yes",
        action="store_true",
        help="confirm the overwrite; without it nothing is sent",
    )
    _add_gap_flag(sp, "the load")
    sp.add_argument(
        "--backup",
        default=None,
        metavar="PATH",
        help="where the destination bank's backup is written "
        "(default: beside the library, stamped)",
    )
    sp.set_defaults(handler=_cmd_load, needs_device=True)

    sp = sub.add_parser(
        "db-undo-load",
        help="write a load run's changed slots back from its backup",
    )
    syxdb.add_cli(sp, selection=False, policy=False, dry_run=False)
    sp.add_argument(
        "backup",
        metavar="BACKUP",
        help="the backup file a db-load run wrote",
    )
    sp.add_argument(
        "--yes",
        action="store_true",
        help="confirm the overwrite; without it nothing is sent",
    )
    _add_gap_flag(sp, "the undo")
    sp.add_argument(
        "--save",
        default=None,
        metavar="PATH",
        help="where the undo's own backup of the changed bank is written "
        "before anything is sent (default: beside the library, stamped)",
    )
    sp.set_defaults(handler=_cmd_undo_load, needs_device=True)


# --- preflight and dispatch --------------------------------------------------


def preflight(args: argparse.Namespace) -> None:
    """Everything that can be refused before a port or library is opened."""
    command = args.command
    if command in (
        "db-capture",
        "db-restore",
        "db-jv-import",
        "db-load",
        "db-undo-load",
    ):
        gap = getattr(args, "gap", None)
        if gap is not None and not 0 <= gap <= 5:
            raise UsageError(f"--gap is 0-5 seconds, not {gap}")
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
        _probe_existing_target(_capture_target(args))
        try:
            _capture_notes(args)
        except (sqlite3.Error, RuntimeError, OSError) as exc:
            raise UsageError(str(exc)) from exc
    elif command == "db-jv-import":
        _preflight_jv_import(args)
    elif command == "db-load":
        _preflight_load(args)
    elif command == "db-undo-load":
        _preflight_undo_load(args)
    elif command == "db-import":
        for path in args.file:
            if os.path.isdir(path):
                raise UsageError(f"{path} is a directory, not a file")
    if command == "db-restore":
        plan = _restore_plan(args)
        args.restore_plan = plan
        if not args.yes:
            raise UsageError(
                f"this overwrites {restore.describe(plan.bank_id, plan.slot)} "
                f"with {_record_name(plan.body, plan.kind)!r}; nothing has "
                f"been sent. Re-run with --yes.",
                2,
            )
        path = _backup_path(args)
        if os.path.abspath(path) == os.path.abspath(_target_path(args.db)):
            raise UsageError(
                f"{path} is the library itself; a backup must be its own file"
            )
        if os.path.exists(path):
            raise UsageError(f"{path} already exists; choose a fresh --backup path")
        folder = os.path.dirname(path) or "."
        if not os.path.isdir(folder):
            raise UsageError(f"{folder} is not a directory")


def run(args: argparse.Namespace, device: Any = None) -> int:
    """Dispatch one parsed ``db-*`` command."""
    try:
        handler = args.handler
        if getattr(args, "needs_device", False):
            return int(handler(args, device) or 0)
        return int(handler(args) or 0)
    except sqlite3.Error as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
