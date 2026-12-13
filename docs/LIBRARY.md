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
the record layouts, §§19-20 for JV-1080 conversion, and `TODO.md` items
8, 12, 14-17 and 20 for what is still open.

## What it is, and what it is not

The library holds native XV-2020 user-memory records. You can:

- import soundset files (`.syx`, `.mid`, `.sqs`, `.xvl`); a file this build
  cannot read is refused by name and the rest of the batch is still
  imported, with exit code 1;
- convert JV-1080 patches through a connected XV-2020 into the library
  (see "Converting JV-1080 patches through the unit" below); JV
  performances and rhythm sets are not converted;
- capture the `USER`, `R-USER` and `P-USER` banks silently, with
  `db-capture --gap SECONDS` for a unit that stalls at the default
  20 ms pace;
- browse, search and annotate records;
- review a scrollable report after each TUI import or capture, including
  the names and reasons for skipped duplicates;
- find duplicate groups, then merge or erase them;
- pre-listen a stored patch: `w` arms, `l` loads it into the temporary
  patch area (the edit buffer), every block is read back, and `p` plays a
  short phrase so it can be heard;
- write one stored patch or rhythm record back into a user slot, from the
  command line, with the destination backed up first.

It is **not** a hardware librarian. No sound is selected by the library,
and the TUI has no send path: `i` and `a` stay refused on the library
screen. A pre-listen and a JV-1080 conversion are the device writes the
TUI offers, and both are bounded to temporary areas: a pre-listen writes
the edit buffer, gated by `w`, verified block by block, and replaced
again by the next preview or power cycle; a conversion goes through the
JV temporary patch area and restores the edit buffer afterwards (see
"Converting JV-1080 patches through the unit" below). `db-restore` is
the one device write this wave adds, and it is fenced the way
`perf-store` is: a full
user-bank backup is written and read back first (an incomplete backup is
a refusal, not a warning), the destination is named with the contents it
is about to lose, `--yes` is required, and every block is read back and
compared afterwards. A performance is not restorable this way -- it has
one writer already (`perf-restore`), and one writer per area is what keeps
the fence auditable.

Excluded from this wave: auto-preview on cursor moves (it would have to
send from the main thread), auditioning a rhythm set or a performance (no
temporary area exists for either), restoring the edit buffer a preview
replaced, sending a selected sound from the TUI; restoring a performance
from the library; any write to the temporary areas as a form of storage;
preset and SRX "capture"; the Roland `SVD` container; `.xvl` libraries of
anything but patches; JV-1080 performances and rhythm sets, and other
model IDs such as `00 6B`; splitting or reassembling one block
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
- **`.xvl` patch libraries** (`XVLibrarianFile`), the Roland XV Librarian's
  own file. The format is **measured, not documented**: a 160-byte header,
  then 2,040-byte entries each holding one 948-byte patch and 1,088 bytes
  whose meaning is unknown and that are not imported. The size must equal
  the header plus the declared count of whole entries and every entry's
  declared length must be 2,036, or the file (or that entry) is refused by
  name. Each patch is checked like any other record. Entries are numbered
  from 1 as the stored slot, under the label `XVL`: a position in the
  library, not a unit slot. Only patch libraries have been measured; a
  rhythm or performance library has another entry width and is refused by
  its size. See `docs/RESOLUTION_NOTES.md` §18.

Refused by name, before any database is opened:

- `SVD0` at offset 2 (`SVD`) — "Roland SVD is not read", with the way
  round it (open it in Roland's XV Librarian and save as `.xvl`). The
  Librarian does not open XP-series SVD files either, so that route only
  works for SVD files it accepts.

Data of **another Roland model** is refused as one named issue per model,
never one per frame. A Roland model ID is any leading `00` bytes plus one
more, so the JV-1080's is the single byte `6A` (JV-1080 Owner's Manual
p. 149) and the XV-2020's the two bytes `00 10`; the byte after is the
command. When a refused file has an `.xvl` beside it, the report names it
as a suggestion (that the two hold the same sounds is not checked). A
JV-1080 file imports nothing offline either, but its report says how many
patches it holds that are convertible through a connected unit and how
many performances and rhythm sets are not convertible — see "Converting
JV-1080 patches through the unit" below. Split or partial blocks are
never reassembled: an off-boundary offset or a wrong-sized block is a
named issue.

## Converting JV-1080 patches through the unit

A JV-1080 `.syx` or `.mid` file holds JV-format data (Roland model
`6A`). `db-import` stays offline and never opens a port, so it imports
nothing from such a file. Its report instead says how many JV-1080
patches the file holds and that they are convertible through a
connected unit, plus how many performances and rhythm sets it holds
that are not convertible.

Only patches are converted; JV performances and rhythm sets are not,
and are named in the report. The conversion is done by the connected
XV-2020 itself:

```sh
rxvcli db-jv-import FILE... --yes [--gap SECONDS] [--db PATH] [duplicate-policy flags as db-import]
```

`db-jv-import` needs a connected unit, or `--demo`, which fakes the
conversion with invented bytes and opens no port. Without `--yes` it
reads the files, prints what would be sent — the number of patches and
a rough duration — and exits 2 having sent nothing.

How a patch is converted:

1. The edit buffer (the temporary patch) is read and kept first.
2. Each JV patch's five frames are sent to the JV-1080 temporary patch
   area (`03 00 xx 00`) — never to the JV user area (`11 nn`), which on
   this unit would overwrite stored user memory. The unit converts it.
3. rxved reads the converted XV patch back, checks that its name
   matches, and stores it in the library with source `jv`, the JV slot
   number and the label `JV USER` (or `JV TEMP`).
4. At the end the saved edit buffer is written back and verified. A
   failed restore is reported as a warning; unsaved edits in the edit
   buffer are lost only if that restore fails.

Pace matters. Messages go out at a default 0.1 s between them
(`--gap`), the only pace proven on the maintainer's unit; faster pacing
has wedged the unit until a power cycle. Allow about 2 s per patch —
roughly 4-5 minutes for 128 patches.

A timeout stops the run: the unit is not pushed further, and patches
already converted are still stored. Exit code is 1 for a partial run
or a failed restore, 0 when the run is complete, 2 for a usage error,
and 130 on Ctrl-C (the buffer restore still runs).

A patch whose tones use a non-INT wave group (a PCM card or an
expansion board) is still converted, but gets a note in the library:
it may sound different on an XV-2020 without that waveform.

In the TUI, `I` on a JV file offers the conversion only when a unit is
connected and the write gate (`w`) is armed. A confirmation says how
many patches there are and roughly how long they will take; the capture
progress window shows progress, and Esc/`q` cancels after the patch in
flight — the buffer is restored either way. Converted patches are
staged like an import and go through the same duplicate handling.
Without a unit, the screen explains instead and, if an `.xvl` sits
beside the file, suggests importing that instead.

Hardware batch validation is still open (TODO 20).

## Command line

`--db PATH` goes **after** the subcommand; globals (`--demo`, `--port`,
`--favorites`, `--config`) go before it. Offline commands never construct
a bridge, even with `--scan`.

| Command | Notes |
|---|---|
| `db-import FILE...` | `--kind`, `--dry-run`, policy flags |
| `db-jv-import FILE...` | `--yes`, `--gap SECONDS`, `--db PATH`, policy flags; needs a connected unit or `--demo` (see above) |
| `db-list` | `--kind`, `--order`, `--inactive`, selection flags |
| `db-fav` / `db-rate` / `db-tag` / `db-note ID` | needs an existing library; no creation |
| `db-dedupe` | `--report` (default) or `--discard` (local and permanent) |
| `db-capture` | repeated `--bank {USER,R-USER,P-USER}`, optional repeated `--slot N` (1-based) |

Exit codes:

- `0`: clean;
- `1`: any rejected frame or record, any rolled-back file, a failed dedupe
  discard, a partial/cancelled capture, or a partial JV conversion or a
  failed JV edit-buffer restore;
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

The screen shows its own key legend along the bottom, so the keys need not be
remembered. It lists only keys that do something here, and a test checks every
entry against the real bindings:

- `I`: file picker (`.syx`, `.mid`, `.sqs`, `.xvl` first; on a JV-1080
  file, offers conversion when a unit is connected and `w` is armed —
  see "Converting JV-1080 patches through the unit" above);
- `c`: capture; `D`: dedupe; `E`: erase;
- `w` arms previews, `l` loads the highlighted patch into the edit buffer,
  `p` auditions it (see "Pre-listen" in `docs/RESOLUTION_NOTES.md` §17);
- `f`, `*`, `t`, `n`, `/`, `V`, `v`, `s`: favourite, rating, tags, note,
  search, rating filter, view, sort;
- `i` (send) and `a` (auto-preview): refused plainly, nothing persisted, and
  therefore not in the legend.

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
