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
from xv import importer, jv, jvconvert, layouts, records, restore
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
#: writes a single record back into a user slot, and one converts JV-1080
#: patches through the edit buffer.
DEVICE_COMMANDS: tuple[str, ...] = ("db-capture", "db-restore", "db-jv-import")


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
    target = _target_path(args.db)
    folder = (
        tempfile.gettempdir()
        if target == ":memory:"
        else os.path.dirname(os.path.abspath(target))
    )
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return os.path.join(folder, f"rxved-user-banks-{stamp}.db")


def _backup_user_banks(device: Any, path: str) -> tuple[int, cap.CaptureOutcome]:
    """Read all three user banks into ``path`` before anything is written.

    Unconditional and first, as the fence requires: a store that cannot be
    undone is not one this program performs. An incomplete sweep is a
    refusal -- not a warning -- because a backup with holes in it would
    leave the very slots a restore is about to overwrite unprotected.
    """
    if os.path.exists(path):
        raise UsageError(f"{path} already exists; choose a fresh --backup path")
    selection = cap.selection(cap.CAPTURABLE_BANKS)

    def progress(
        slot: Any, attempted: int, planned: int, failures: int, unattempted: int
    ) -> None:
        line = render.progress(
            f"backup {slot.bank_id} {slot.number:03d}", attempted, planned
        )
        if failures or unattempted:
            line += f"  failed {failures}, unattempted {unattempted}"
        print(line, end="", file=sys.stderr, flush=True)

    outcome = cap.capture(device, selection, progress=progress)
    print("", file=sys.stderr)
    if outcome.cancelled:
        raise UsageError(
            f"backup cancelled after {outcome.attempted}/{outcome.planned} "
            f"request(s); nothing was written to the instrument",
            1,
        )
    if outcome.failures or outcome.unattempted or not outcome.records:
        details = "; ".join(
            f"{failure.slot}: {failure.reason}" for failure in outcome.failures
        )
        raise UsageError(
            f"backup incomplete ({len(outcome.failures)} failed, "
            f"{len(outcome.unattempted)} unattempted); nothing was written "
            f"to the instrument" + (f": {details}" if details else ""),
            1,
        )
    store = libdb.store(path)
    count = 0
    written = False
    try:
        with store.transaction():
            for captured in outcome.records:
                slot = captured.slot
                store.insert_record(
                    captured.body,
                    kind=slot.kind,
                    source_kind="device",
                    source_path="",
                    source_slot=slot.number,
                    source_label=slot.bank_id,
                )
        count = store.count()
        written = True
    except (sqlite3.Error, ValueError, KeyError) as exc:
        raise UsageError(f"backup could not be written to {path}: {exc}", 1) from exc
    finally:
        # Closed before the half-written file is removed: a Windows host
        # will not unlink a file that is still open.
        store.close()
        if not written:
            with contextlib.suppress(OSError):
                os.unlink(path)
    return count, outcome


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
    """Add the ten ``db-*`` commands to the CLI's subparsers."""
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


# --- preflight and dispatch --------------------------------------------------


def preflight(args: argparse.Namespace) -> None:
    """Everything that can be refused before a port or library is opened."""
    command = args.command
    if command in ("db-capture", "db-restore", "db-jv-import"):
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
