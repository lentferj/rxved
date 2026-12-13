<!--
SPDX-License-Identifier: GPL-2.0-or-later
SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
-->

# The SysEx library

rxved keeps a **computer-side library** of the XV-2020's own user-memory
records: patches, rhythm sets and performances. It is built on
`vinsynlib.syxdb` and the shared library browser, and it is a *library*,
not a librarian: nothing is selected, and nothing is written to stored
user memory except by `db-restore`, which puts **one** stored patch or
rhythm record into a user slot it names, and only after writing a full
backup of all three user banks to its own file. A pre-listen loads the
**temporary patch area** -- the edit buffer, discarded at power-off -- and
nothing else.

See `docs/RESOLUTION_NOTES.md` §14 for the evidence and decisions behind
the record layouts, and `TODO.md` items 8, 12 and 14-17 for what is still
open.

## What it is, and what it is not

The library holds native XV-2020 user-memory records. You can:

- import soundset files (`.syx`, `.mid`, `.sqs`); a file this build
  cannot read is refused by name and the rest of the batch is still
  imported, with exit code 1;
- capture the `USER`, `R-USER` and `P-USER` banks silently, with
  `db-capture --gap SECONDS` for a unit that stalls at the default
  20 ms pace;
- browse, search and annotate records;
- find duplicate groups, then merge or erase them;
- pre-listen a stored patch: `w` arms, `l` loads it into the temporary
  patch area (the edit buffer), every block is read back, and `p` plays a
  short phrase so it can be heard;
- write one stored patch or rhythm record back into a user slot, from the
  command line, with the destination backed up first.

It is **not** a hardware librarian. No sound is selected by the library,
and the TUI has no send path: `i` and `a` stay refused on the library
screen. A pre-listen is the one device write the TUI offers, and it is
bounded: the edit buffer, gated by `w`, verified block by block, and
replaced again by the next preview or power cycle. `db-restore` is the one device
write this wave adds, and it is fenced the way `perf-store` is: a full
user-bank backup is written and read back first (an incomplete backup is
a refusal, not a warning), the destination is named with the contents it
is about to lose, `--yes` is required, and every block is read back and
compared afterwards. A performance is not restorable this way -- it has
one writer already (`perf-restore`), and one writer per area is what keeps
the fence auditable.

Excluded from this wave: auto-preview on cursor moves (it would have to
send from the main thread), auditioning a rhythm set or a performance (no
temporary area exists for either), restoring the edit buffer a preview
replaced, sending from the TUI; restoring a performance from the
library; any write to the temporary
areas as a form of storage; preset and SRX "capture"; Roland XV Librarian
(`.xvl`) and `SVD` containers; JV-1080/2080-format data (model `6A`) and
other model IDs such as `00 6B`; splitting or reassembling one block
across several DT1 frames; export, bank building and dependency
relocation; a new SQLite schema.

## The three kinds

A record is the **concatenation of a kind's blocks in canonical table
order**. Widths are exact and distinct:

| Kind | Blocks | Record bytes |
|---|---:|---:|
| patch | 9 | 948 |
| rhythm | 92 | 17,282 |
| performance | 36 | 1,309 |

Device byte, addresses and checksums are **not** stored; a record is the
validated payload bytes only, and every byte must be 7-bit. A record is
complete only when every block is present exactly once at its exact size.

The layouts come from two independent sources that agree: the struct sizes
in Roland's XV-2020 editor script and the block sizes measured in
model-`00 10` dump files. Performance reuses rxved's existing
`PERFORMANCE_BLOCKS` table and is not copied.

## FX tier

The FX tier is **on**. A record carries MFX, Chorus and Reverb as separate
named blocks, and `fx_bytes` returns those three blocks (bytes 79-358 for a
patch, 18-297 for a rhythm set, 53-332 for a performance). The sound mask
is the name bits plus those FX bytes, so the family's tier wording holds
exactly:

- `full` means sound and FX identical (names ignored);
- `fx-only` means the same sound, with MFX/Chorus/Reverb settings differing.

There is **no remap tier** (`extra_mask = None`); no ROM-remap concept is
known for this unit. Identity is **literal**: tone wave numbers and SRX
references, and a performance's per-part patch selections, are compared as
bytes. Equal records do **not** imply equal sound on a unit with different
boards fitted.

## Areas and provenance

| Area | Kind | Provenance |
|---|---|---|
| `USER` | patch | `USER`, number 1-128 |
| `R-USER` | rhythm | `R-USER`, number 1-4 |
| `P-USER` | performance | `P-USER`, number 1-64 |
| temporary patch | patch | no slot, label `temporary patch` |
| temporary performance | performance | no slot, label `temporary performance` |

`source_slot` stores rxved's **display number** (1-based), the convention
favourites already key on. It is never a program change or a wire index.

Capture is **RQ1-only and silent**: it reads the three user banks and
nothing else. Preset and SRX banks are **not** capturable, because they
have no parameter-map addresses; reading one would mean selecting it and
reading the temporary area, which plays the instrument. That is deferred to
its own gated wave.

## Supported formats

- **Raw SysEx streams** (`.syx`) of XV-2020-model DT1 frames.
- **Standard MIDI Files** (`.mid`, `MThd`), via a bounded
  standard-library SysEx-event reader. The owner's real XV-format data is
  almost entirely inside SMF files, so this is required rather than
  optional. Delta times are not interpreted.
- **`.sqs` containers**, through `vinsynlib.sysex`.

Refused by name, before any database is opened:

- `XVLibrarianFile` (`.xvl`) — "Roland XV Librarian (.xvl) is not read";
- `SVD0` at offset 2 (`SVD`) — "Roland SVD is not read".

JV-1080/2080-format data (model `6A`) and other model IDs such as
`00 6B` are refused as a named unsupported issue that includes the model
ID; there is no conversion. Split or partial blocks are never reassembled:
an off-boundary offset or a wrong-sized block is a named issue.

## Command line

`--db PATH` goes **after** the subcommand; globals (`--demo`, `--port`,
`--favorites`, `--config`) go before it. Offline commands never construct
a bridge, even with `--scan`.

| Command | Notes |
|---|---|
| `db-import FILE...` | `--kind`, `--dry-run`, policy flags |
| `db-list` | `--kind`, `--order`, `--inactive`, selection flags |
| `db-fav` / `db-rate` / `db-tag` / `db-note ID` | needs an existing library; no creation |
| `db-dedupe` | `--report` (default) or `--discard` (local and permanent) |
| `db-capture` | repeated `--bank {USER,R-USER,P-USER}`, optional repeated `--slot N` (1-based) |

Exit codes:

- `0`: clean;
- `1`: any rejected frame or record, any rolled-back file, a failed dedupe
  discard, or a partial/cancelled capture;
- `2`: usage error or preflight refusal before MIDI or library access;
- `130`: interrupt.

Reports and dry runs use a read-only SQLite **backup snapshot**: open with
`mode=ro`, `Connection.backup`, then scratch. A dry run executes the same
policy walk, so within-run duplicates are detected. Live import parses every
file before opening the target; each file commits in its own transaction.

Preflight for `db-capture` runs before any port is opened: it validates
the selection; the target library via a snapshot plus a compatibility
check (known kinds, exact widths, 7-bit bytes); and the favourites snapshot
(a missing file means no notes; a broken file is exit 2).

Demo capture without `--db` targets `:memory:` and copies no annotations
unless `--favorites` was given. Annotations are copied from favourites
keyed `(bank_id, number)`: active entries as `favourite=True`, dormant
entries keep their rating, tags and note with `favourite=False`.

## Capture bounds

Lower bounds from MIDI's 3,125 B/s and the 12-byte DT1 overhead, labelled
as arithmetic, not measured (request latency excluded):

- one patch: 1,056 reply bytes, about 0.34 s; 128 patches: **at least
  43 s**;
- one rhythm set: 18,386 bytes, about 5.9 s; 4 sets: **at least 24 s**;
- one performance: 1,741 bytes, about 0.56 s; 64: **at least 36 s**.

Capturability caveats: whether the unit answers an RQ1 for a block over
128 bytes with one or several DT1 frames is not established (the files
show single frames, but they may have been written by other software); per-
request latency during a sweep is unmeasured.

## Terminal UI

`L` opens the library on the bank selected in the left pane. The store is
opened lazily and cached: owned when the app opens it, borrowed when
injected; a demo with no `--db` uses `:memory:`; `on_unmount` closes an
owned store, and `close_library()` is idempotent.

- `I`: file picker (`.syx`, `.mid`, `.sqs` first);
- `c`: capture;
- `D`: dedupe;
- `E`: erase;
- `i`, `l`, `a`, `p`, `w`: refused plainly, nothing persisted.

The capture modal owns the keys while it is open, and app keys do not fire
under it. The store is owned/borrowed and closes on unmount.

## Library backup advice

This is the computer's library, not a device backup. To back it up safely,
either quit all writers or use SQLite's online backup API. Do not copy only
a live WAL main file: a single-file copy of a live WAL database can be
inconsistent. Use `Connection.backup` (as the snapshot helper does) or
close the database first.

## Upstream candidates (future work, not delivered)

These have been reimplemented in two projects and belong in `vinsynlib`
later:

- the SMF SysEx reader;
- the keyboard file picker;
- `StagedCaptureSource` and the progress/cancel modal;
- snapshot helpers (`mode=ro` plus backup);
- the record-assembly-from-address-blocks pattern.
