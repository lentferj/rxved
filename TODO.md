<!--
SPDX-License-Identifier: GPL-2.0-or-later
SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
-->

# TODO

*What* is open. `docs/RESOLUTION_NOTES.md` tracks *how* to resolve each item.

## Status, 2026-09-11 (first session)

The browser exists and works, against the demo synth and against real
hardware. 187 tests, all passing, all synthetic.

What that means honestly: **the protocol layer and the patch Bank Select
map are confirmed; rhythm sets, performances and SRX are not.** One hardware session established that the frame layout, the
model ID, the base-128 addressing, the checksum rule and the User Patch
address map are all right — they were confirmed together by a single
successful read, and then by 128 of them. It established nothing at all
about whether MSB 87 / LSB 65 / PC 28 actually selects Preset B patch 29,
because rxved has never been asked to select anything on the hardware and
have the result confirmed. That is item 1 below and it is the largest open
question in the project.

The other thing worth knowing before anything else: **the SRX Bank Select
allocation is settled** and does not need re-deriving. It took three
attempts (a guess, a wrong extrapolation from two card manuals, and finally
Roland's own series-wide table) and the answer is written down in
RESOLUTION_NOTES §4 with its source, precisely so nobody spends an evening
on it again.

---

## 1. Bank Select triples — patches CONFIRMED, the rest still open

**Status:** partly resolved 2026-09-11. See RESOLUTION_NOTES §10.

Confirmed on hardware by sending each triple and reading the Setup block
back: USER, PST-A, PST-B, PST-D and GM all land exactly where `xv/banks.py`
says, **and the 0-based/1-based split is right** — PST-B 029 goes out as
program change 28 and the synth reports itself on 029.

The read-back makes the remaining checks cheap, since they no longer need
anybody watching the front panel. Still unconfirmed:

- **Rhythm sets** (MSB 86 / 120). Includes item 3's open question about
  whether the preset rhythm banks hold 4 or 2.
- **The GM2 rhythm program numbers** around the non-contiguous gap — 25 and
  26 are adjacent where the rest are eight apart.
- **Performances.** These need the synth put into PERFORM mode and a select
  on the Performance Control Channel; the channel is now read rather than
  guessed (item 4) but the triple itself is untested.
- **The whole SRX table** — item 5.

## 2. `SELECT_GAP` and `SEND_GAP` are guesses

**Status:** open. Blocked on: hardware.

Both constants in `xv/bridge.py` are labelled as guesses at the point of
use, unlike the sibling s3ked's, which are measured. The manual's only
timing figure is 20 ms between Roland's own outgoing packets, which is not a
floor for ours.

`SELECT_GAP` (60 ms) is the one that bites: it gates how long `scan_bank()`
waits after a program change before reading the temporary area, and if it is
too short the failure is **silent** — every name attached to the wrong slot.
`scan_bank()` guards against that by re-reading when a name repeats, which
is a mitigation and not a measurement.

Procedure: walk the gap down, scan a preset bank at each value, and compare
against the printed list for that bank. The first value at which any name
lands on the wrong number is the floor.

## 3. Preset rhythm banks: is it 4 sets or 2?

**Status:** open. Blocked on: hardware, or a better source.

The same manual gives two answers. OM p. 40 says Preset Rhythm A and B hold
001–004. The p. 136 table says "001 - 002" in its number column and
"001 - 004" in the group column of the same row. rxved uses 4, matching
p. 40 and matching the Rhythm Set List (pp. 130–133), which prints four
named kits per preset group.

Resolvable in a minute at the machine: select preset rhythm A 003 and 004
and see whether anything happens.

## 4. Performances need their own MIDI channel — FIXED 2026-09-11

**Status:** resolved. It was a real bug.

The XV-2020 receives patches and rhythm sets on the **Patch Receive
Channel** and performances on the **Performance Control Channel** (OM p. 94)
— two independent settings. rxved sent everything on one configured channel,
so a performance select went to the wrong channel and was **ignored without
complaint**, which looks exactly like rxved having sent nothing.

Confirmed by reading System Common off the machine (RESOLUTION_NOTES §8):
this XV-2020 receives patches on **channel 1** and performances on
**channel 15** — so the default would have been wrong, and so would the
"just use 16" guess this item originally suggested, since 16 is only the
factory default and this machine has been changed.

Fixed: `XvBridge.system_channels()` reads both at
`02 00 00 09`/`02 00 00 0B`, `use_system_channels()` caches them at startup
(one silent round trip), and `select()` picks the right one per slot kind.
With the control channel OFF it refuses rather than sending into the void.
`rxvcli channels` prints both.

**Still unverified:** that selecting a performance on channel 15 actually
changes this synth's performance. The channel is now right; whether the rest
of the triple is remains part of item 1.

## 5b. SRX-97's compatibility is inferred, not established

**Status:** open, minor.

SRX-98 is excluded from the bank table on the authority of its own manual
("No other products can be used", XV-2020 absent). SRX-97 is excluded on the
strength of being the same "Special SRX Board" series with no listing naming
the XV-2020 — its manual has not been read. If it turns up and does name the
XV-2020, flip `xv2020=True` on that row.

## 5. SRX: nothing has been tested, and one board is fitted

**Status:** open. Blocked on: hardware.

The whole SRX table (RESOLUTION_NOTES §4) is transcribed and untested. The
author's machine has a board in it; `rxvcli probe-srx --yes` should identify
which LSBs answer, and that result should be checked against the table.

Note the probe's own limit, which is stated in its docstring and worth
repeating: the device answers an unsupported Bank Select by **staying where
it was**, so "no change" is the only signal available, and an LSB missing
from the result is not proof the board lacks it.

## 6. The catalog has no SRX names — DONE for the boards with a manual

**Status:** resolved for SRX-07 and SRX-08; open for the rest.

`tools/extract_catalog.py --srx CARD=PDF` reads a board's patch list out of
its owner's manual, with categories, and files each patch under the LSB page
that selects it. Cross-checked against the separate Faxback listings; the
disagreements are all explained in RESOLUTION_NOTES §11.

Any other board needs only its owner's manual — the Faxback-style "patch
listing" PDFs carry no Voices or Category column and no Bank Select data, so
they do not work as input.

## 6b. The remaining boards (original item)

**Status:** open. Not blocked — just work.

`tools/extract_catalog.py` covers the internal banks and GM. The SRX patch
listings the author has (SRX-02, -05, -06, -07, -08) are parseable Faxback
PDFs in the same format as the XV-2020 patch listing, so the existing entry
parser should mostly work; what they lack is Bank Select data, which is
already in `xv/banks.py` from SN 132, so the two only need joining on the
patch number.

Done: all twelve usable boards are read from their own owner's manuals, with
categories, plus 174 rhythm-set names from the same files. 2637 patches.

## 7. The editor's parameter XML — DONE 2026-09-11

**Status:** done as a cross-check. `tools/check_editor_map.py` reads
`XVEditor/Script/XV-2020EditorScript.xml` — Roland's own parameter map, 2075
addresses with sizes, ranges and defaults — and compares it against every
offset rxved uses.

**rxved agrees with it on all of them:** 42 offsets across five blocks, 33
write ranges, four block sizes. See RESOLUTION_NOTES §13.

It is a *cross-check, not a source*: disagreements are reported and never
applied, because the right response to one is to read the manual's own block
carefully rather than believe whichever file was opened last.

Still open from this file, if an editor ever grows further: the whole Patch
and Rhythm parameter set is in there, along with the per-part temporary
patch addresses. What is **not** in it is any address outside the temporary
areas — no `20 nn` anywhere — so it says nothing about how the editor's
WRITE stores into user memory. That is item 11.

## 8. Soundset files (`.syx`, `.xvl`) — partly read

**Status:** partly resolved 2026-12-13. The library now reads raw SysEx
streams (`.syx`), Standard MIDI Files (`.mid`, `MThd`) and MidiQuest
containers (`.sqs`, through vinsynlib). See `docs/LIBRARY.md`.

**`.xvl` patch libraries are read** (2026-12-13), in the shape measured on
three real files (`docs/RESOLUTION_NOTES.md` §18). Still open: the meaning of
the 1,088 bytes after each patch (not imported), `.xvl` libraries of
rhythm sets and performances (no sample, so no measured entry width), and
the `SVD` container, which carries no SysEx frames and is refused by name.
`.syx`/`.mid`/`.sqs`/`.xvl` are done.

## 9. The per-platform data directory is untested off Linux

**Status:** open. Minor, and cheap to close.

`rxved/favorites.py` picks `%LOCALAPPDATA%` on Windows and
`~/Library/Application Support` on macOS, and the choice of Local over
Roaming on Windows is a deliberate one (a roaming profile copies files
wholesale at logon and logoff, which is a good way to corrupt a SQLite
database). All of it is covered by tests that patch `sys.platform`, so the
*logic* is pinned — but no rxved process has ever actually started on either
platform, and `python-rtmidi` and `textual` bring their own questions there.

## 10. Favourites cannot yet be exported

**Status:** open. Minor.

The database is the user's own work and currently only leaves the machine as
a SQLite file. `rxvcli fav` prints a table; a `--json` or `--csv` flag would
make it scriptable, and an importer would make the file portable between
machines.

## 11 — Why only channel 1 sounds

**Status:** answered 2026-09-11 against the hardware. Two causes at once:
the sound mode is PATCH (single-timbral), **and** parts 4-16 in the loaded
performance have Receive Switch off. See docs/RESOLUTION_NOTES.md §12.

What remains open is whether rxved should be able to *fix* it. Receive
Switch is not among the parameters the module itself can reach (OM p. 116),
so the only routes are the XV-2020 Editor or a SysEx write to Temporary
Performance. rxved is read-only by policy. Writing offset `00 01` of a part
touches the edit buffer rather than stored memory, but it is still a write,
and CLAUDE.md requires any such thing behind an arm-then-fire screen that is
never key-bound. Not built; the user's call.

**Superseded notes below.**

The `m` (multi-mode setup) window was written for this and has not yet been
run against the synth. Press `m` and read the report.

The likely answer is that nothing is muted: the synth was observed in
**PATCH** sound mode, which is single-timbral — only the Patch Receive
Channel sounds and the Performance Parts are not in use. PERFORM mode is
what makes it multitimbral.

**Correction:** an earlier version of this item said the Mute Switch was
absent from the parameter address map and could never be read. That was
wrong. It is Performance Part offset `00 1B` (OM p. 146), and rxved now
reads and writes it along with the send levels and output routing. Every
readable cause of a silent part is now covered.


## 12. The MidiQuest `.sqs` format — read through vinsynlib for the library

**Status:** partly resolved 2026-12-13. The library reads `.sqs`
containers through `vinsynlib.sysex` (shared work, not five copies). See
`docs/LIBRARY.md`.

The owner's instrument folders hold `.sqs` files alongside the `.syx`
dumps. They are **MidiQuest's** own bank format, not the instrument's: an
IFF-style chunked file with `LIST`, `FORM`, `BANK`, `CHNL`, `SHDR`,
`FILE`, `TRAN`, `RECV`, `XTRA`, `MPIN`, `MPOT`, `BODY`, `AUDI`,
`BDEF` and `TDEF` chunks, sizes big-endian, and contents that are not
simply the raw SysEx.

The same format turns up for **every** instrument in the collection, so
decoding it once would serve rxved, kwsed, p2ked, x5ded and nanosyned
alike. Worth doing as shared work rather than five times over.

**Blocked on:** nothing but the decoding. Nothing here depends on it.


## 13 — Sound Mode is writable, and rxved now sends it

**Status:** built 2026-10-09. `M` in the browser and `rxvcli mode` both set
it, through a list marking the current mode.

The capability was proven on hardware first -- Setup `01 00 00 00` offset
`00 00` is Sound Mode, 1-5 (PATCH, PERFORM, GM1, GM2, GS), and a DT1 there
reached the mode on every value, each confirmed by a read-back with the mode
set at the front panel first. The official XV Editor has no control for it:
`soundMode` appears exactly once in `XV-2020EditorScript.xml`, as a struct
field, and no control references it. docs/RESOLUTION_NOTES.md §9b has the
whole write-up, including why this is only one axis of mode -- Edit, Part
Play and DEMO have no address in the map at all.

`m` was already multi-mode setup, so the key is `M`, matching the family's
shift-pair convention (`C` categories, `W` the store screen). GM1, GM2 and GS
are armed before they are fired, because they initialise the sound generator
and have no user memory (OM p. 96) -- the store screen's arm-then-fire rule,
applied to the only other write in the program.

Not built, and still worth having: nothing on screen shows the mode changing
under you. The state is re-read after a write, but the result is a status line
rather than anything visible.

## 14. Single vs split DT1 replies for blocks over 128 bytes

**Status:** open. Blocked on: hardware or a better source.

The owner's files show single DT1 frames for 145- and 193-byte blocks, but
those files may have been written by other software. Whether the XV-2020
answers an RQ1 for such a block with one frame or several is not
established. The library refuses to reassemble split or partial blocks, so
a split reply would be reported as an issue rather than stored.

## 15. Cross-model `00 10` compatibility

**Status:** open. Blocked on: hardware.

Whether a model-`00 10` dump made on one `00 10` instrument loads unchanged
on an XV-2020 is not established. The library stores the bytes literally and
makes no conversion.

## 16. Capture latency

**Status:** partly answered 2026-12-13 on hardware. Still open: the cause
of the stall, a pace proven safe for a full sweep, and recovery.

At the bridge's 20 ms pace the unit stalled in three separate runs: it
kept answering a universal Identity Request but ignored every Roland RQ1,
and a fresh port handle did not clear it -- a power cycle did. At 100 ms,
15 consecutive slots (135 requests, about 13 KB of replies) read cleanly
and the unit stayed alive. The pace is the lever; the *cause* is not
established and the notes do not pick one.

Open, in order:

- **a per-request pace `xv.capture` can raise.** Done 2026-12-13:
  `XvBridge.pace()` and `--gap SECONDS` on `db-capture` and `db-restore`.
- **a per-slot retry instead of abandoning the bank** on one timeout.
- **what the message should say** to a user whose unit stalls mid-backup.
  It must list the possible causes rather than pick one, and it must not
  suggest a power cycle as if that were known to be the fix.
- **a full 196-slot sweep at 100 ms.** Done 2026-12-13: `db-capture
  --gap 0.1` read all three banks in one session (196 records, exit 0) and
  the unit stayed alive. Two captures taken hours apart agree byte for
  byte on all 196 slots, which is also the first cross-check that the
  record reads are stable.

Evidence: `docs/RESOLUTION_NOTES.md` §15.

## 17. Preset capture by selection (gated)

**Status:** open. Blocked on: a design decision and hardware.

Preset and SRX banks have no parameter-map addresses, so reading them means
selecting each patch and reading the temporary patch area, which plays the
instrument. Deferred to its own gated wave; not part of this library.

## 18. Restoring one record into a user slot — `db-restore`

**Status:** done 2026-12-13 and run against the hardware (five restores). The backup half is
`db-capture`; together they are the "back up the banks, then write" pair.

`rxvcli db-restore` writes one stored patch or rhythm record into a user
slot. The order is the fence in `CLAUDE.md`, in the CLI's spelling:

1. the source (`--id` from the library, or `--file` plus `--record`) is
   parsed and checked **before** a port is opened: exact width, seven-bit,
   kind matching the destination bank, slot in range;
2. all three user banks (`USER`, `R-USER`, `P-USER`, 196 slots) are read
   into a fresh backup file; any failure, cancelling or gate stops the
   command before the first DT1, and the half-written backup is removed;
3. the destination is named with the name the backup says it holds now;
4. blocks are sent in layout order and each is read back and compared;
   mismatches are reported by block label and the command exits 1.

Open, in the order they should be closed:

- **run five times on the unit.** A no-op patch restore; `USER 001`'s
  record written over `USER 002` (content *changed*), verified, then
  `USER 002`'s own record written back as an undo; and `R-USER 001` into
  `R-USER 001` (92 blocks, the first rhythm write). Every run took a
  196-slot backup at `--gap 0.1` first, and every block of every write
  read back. See `docs/RESOLUTION_NOTES.md` §16.
- **not established:** how the unit sounds while a slot it is playing is
  overwritten (only stored memory was inspected), and write timing (each
  run was dominated by its ten-minute backup).
- **no TUI path.** `XvLibraryScreen.action_send` still refuses. A screen
  would need the arm-then-fire modal from `CLAUDE.md`, and it must not be
  one keystroke from the browser.
- **no performance restore from the library.** `perf-restore` owns that
  area; `xv.restore.plan` refuses a performance by name rather than adding
  a second writer.
- **two block writers.** `XvBridge.write_record_blocks` (patch, rhythm) and
  `XvBridge.write_performance_blocks` (performance) loop over the same
  layout table. They are kept apart on purpose for now, so each area has
  exactly one writer; a later change could make one delegate to the other.
- **the mandatory backup is slow, and needs `--gap`.** 3,824 requests for
  one patch write. At the bridge's 20 ms pace this unit stalls part-way
  (TODO 16), so on hardware the backup needs `--gap 0.1`; a full sweep at
  that pace has not been timed yet. A stall still means a refusal and a
  partial backup file, which is the fence working.
- **a `--backup` path that already holds a verified full dump** of the
  same session is refused, on purpose, because the fence asks for the
  destination to be backed up first. If paced capture lands, that refusal
  becomes a speed problem rather than a correctness one, and can be
  revisited then.

**Fixed 2026-12-13:** one unreadable container used to abort a `db-import`
batch -- `db-import dir/*.syx dir/*.xvl` stopped at the `.xvl`, so later
files were never read. The refusal is now per file: the file is named,
the rest of the batch is imported, and the exit code is 1. Found by
running `db-import` over a directory that mixed `.syx` and `.xvl`.

## 19. Pre-listening a library record

**Status:** done 2026-12-13 in the TUI, verified once on the unit. Modelled
on `tg500ed`'s preview seam (gated load into the non-store buffer, read-back
verdict, optional audition).

The library screen's `w` arms previews, `l` loads the highlighted patch
into the temporary patch area (`1F 00 00 00`, the edit buffer) and reads
every block back, and `p` auditions a short phrase. A locked gate sends
nothing. `visible-refusals`: `i` (send) and `a` (auto-preview) stay
refused.

Open, in order:

- **run once on the unit.** A throwaway script snapshotted the edit
  buffer, loaded a stored patch (nine blocks, all read back), audited the
  read-back against the library record, auditioned a phrase, and restored
  the snapshot, which read back equal. The TUI path itself drives the
  same calls; the script snapshotted because the feature does not.
- **untested: a preview in PERFORM mode.** The temporary patch area is
  what PATCH mode plays; whether a load is audible in PERFORM mode has
  not been tried.
- **no restore of the buffer it replaced.** The load overwrites unsaved
  edits, exactly as `tg500ed`'s preview does. Reading the buffer first and
  offering to put it back is the honest fix if that matters.
- **no rhythm or performance preview.** Neither has a temporary area in
  this unit's map, so `xv.preview.plan` refuses them by name. A rhythm
  set could only be previewed by borrowing a user slot, which is a stored
  write and belongs behind the arm-then-fire fence, not behind `w`.
- **auto-preview stays off.** A cursor move would have to send from the
  main thread; the worker seam would need to debounce and cancel first.
- **the audition is fixed.** One C major arpeggio, no note choice, no
  channel selection in the UI: it plays the bridge's channel.

## 20. Importing JV-1080 patches through the unit

**Status:** JV-1080 and JV-2080-compatible parsing and conversion (see
`docs/RESOLUTION_NOTES.md` §20). Full Headwall CLI validation remains open.

Open, in order:

- **the 128-patch batch on hardware.** Four checks: a DonSolaris `.syx`
  against its vendor `.xvl`, expecting identical bytes; Headwall's 38 in
  its BestOf `.xvl`; SoundArtMedia `AMB_COL1.MID` name checks; and a full
  196-slot capture after each run compared with the verified backup.
- **how flagged non-INT patches sound.** Conversion verifies the bytes,
  not the sound, on a unit without that PCM card or expansion.
- **JV performances and rhythm sets.** Not converted; refused by name.
- **whether the 0.5 s settle can be shorter.** It is a guess copied from
  the §19 probe, not a measurement.

## 21. Loading library and file records into the user banks

**Status:** implemented (offline parts and the CLI/TUI flows); hardware
validation open.

`rxvcli db-load` writes stored patch or rhythm records into the `USER`
or `R-USER` bank slots, taken from the library or from a file, mapped by
`--whole` or `--map SRC:DST`. It takes a full backup of only the bank
being written first -- the 128 `USER` slots for a `USER` load, the 4
`R-USER` slots for an `R-USER` load (`db-restore` still backs up all
three user banks) -- refuses what it must refuse (a bank other than
`USER` or `R-USER`; a patch aimed at `R-USER` or a rhythm set at
`USER`; two records aimed at one slot; a slot outside the bank; a
record of the wrong width), skips records identical to what a slot
already holds, verifies every block by read-back, and
`rxvcli db-undo-load BACKUP --yes` writes back only the slots the run
changed, backing up only the bank its record names (older three-bank
backups still read). The library screen's `i`/`o` reads names only for
the destination bank -- one request per slot, the same read the
startup name read uses -- and `i` and its file binding open the same
mapping-and-fence flow in the TUI. Performances are not written by it
at all.

Open, in order:

- **run against the hardware.** The feature has not been run against
  the hardware; a capture of the bank written after a load-and-undo
  cycle is still to be compared with the verified backup.
- **the hardware timing of the names read and the narrower backup is
  not yet measured on the unit.** The saving against the old
  whole-bank read (9 requests per patch slot, 1,152 for `USER`) and
  the old three-bank backup is an estimate only -- request count times
  the 0.1 s gap, roughly two minutes plus roughly six minutes -- not
  measured.
- **the "identical" check compares bytes only**, so a record that
  differs only in a name field is a write, not a skip.
- **performances, deliberately out of scope.** An XV performance names
  its patches by Bank Select MSB/LSB + Program Change, so a
  performance pointing at USER patches breaks when those patches
  land in different slots.
