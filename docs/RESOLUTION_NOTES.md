<!--
SPDX-License-Identifier: GPL-2.0-or-later
SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
-->

# Resolution notes

*How* things were resolved, and where every transcribed number came from.
`TODO.md` tracks *what* is still open.

---

## §1 — Sources, and which one wins

Four kinds of source, in descending order of authority for the data rxved
carries.

**1. Roland Supplemental Note SN 132 v3.00 (Summer 2007), "Selecting
Internal and SRX-Series Sounds Via MIDI".**
The authority for the entire SRX allocation: every board's Bank Select MSB,
LSB range and program-change range in one table. Supersedes the individual
card manuals, and corrected two readings taken from them (§4).
Local copy: `~/Dokumente/SYNTHS/XV2020/roland_srx_selecting_sounds_via_midi.pdf`

**2. The Roland XV-2020 Editor for Windows (2006).**
`XV-2020Editor.exe`, 1 609 728 bytes, from the `XVEditor` install. Carries
the preset and GM name tables as fixed-width binary records — the same
12-byte width the device stores them in — so names come out byte-exact,
including apostrophes that a PDF text layer mangles. The GM records also
carry their own MSB/LSB/PC, so that mapping is *read*, not inferred. Layout
in §3.
Local copy: `~/.wine64_roland/drive_c/Program Files (x86)/Roland/XVEditor/`

Also ships `Script/XV-2020EditorScript.xml`, 1.7 MB of panel and parameter
definitions. **Not used yet**, and the obvious source for a future editor —
see TODO.

**3. The XV-2020 Owner's Manual (Roland Corporation, 2003), 169 pp.**
The authority for the SysEx protocol (MIDI Implementation, pp. 140–146) and
the internal Bank Select map (pp. 40–41, p. 136). Also the only source for
the performance and rhythm-set name lists.
Local copy: `~/Seafile/Bibliothek/Handbücher/Audio-Daws_and_Plugins/Synthesizer/XV-2020_OM.pdf`

**4. The XV-2020 Patch Listing** (Roland Corporation U.S. Faxback #10688,
2003). The only source for the USER bank's factory contents — the editor
reads those from the device and so embeds no copy.
Local copy: `~/Dokumente/SYNTHS/XV2020/xv2020patch.pdf`

**The hardware outranks all four** for anything it can be asked, which is
the user banks and the device's identity. See §6.

---

## §2 — The SysEx protocol

From the Owner's Manual, MIDI Implementation chapter:

```
F0 41 dev 00 10 11 aa bb cc dd ss ss ss ss sum F7    RQ1  (Data Request, p. 145)
F0 41 dev 00 10 12 aa bb cc dd <data …>       sum F7    DT1  (Data Set,     p. 145)
```

- `41` Roland; `00 10` the XV-2020 model ID; `dev` the device ID.
- Addresses are **four bytes, 7 bits each, base 128**. `00 7F 00 00` plus
  `00 01 00 00` is `01 00 00 00`, not `00 80 00 00`. Ordinary integer
  addition is wrong for any offset that crosses a byte.
- The **checksum covers the address as well as the data**: it is the value
  that makes address + data + checksum come to zero mod 128. A data-only
  checksum produces the machine's "Checksum error" (p. 118), which the
  manual lists as distinct from a malformed message — so the display tells
  you which mistake you made.
- **A request the device cannot serve is answered with silence**: "if the
  conditions are not met, nothing is transmitted." A timeout therefore
  carries no diagnostic information at all.

Top-level address map (p. 146), the part rxved uses:

| Address       | What                                        |
|---------------|---------------------------------------------|
| `01 00 00 00` | Setup                                       |
| `02 00 00 00` | System                                      |
| `10 00 00 00` | Temporary Performance                       |
| `1F 00 00 00` | Temporary Patch/Rhythm (Patch mode)         |
| `20 00 00 00` … `20 3F 00 00` | User Performance 1–64       |
| `30 00 00 00` … `30 7F 00 00` | User Patch 1–128            |
| `40 00 00 00` … `40 30 00 00` | User Rhythm 1–4 (step 16!)  |

Patch Name is 12 bytes at Patch Common offset `00 00`, ASCII 32–127,
space-padded (p. 149).

**Note what is not there: the preset banks.** They are ROM and have no
addresses. This is the single fact that shapes rxved's design — see §5.

---

## §3 — Mining the editor binary

Located by structure rather than by hardcoded offsets, so the extractor
survives a different build and fails loudly instead of reading stale bytes.

**Preset patch table** — the longest run of `[12 printable ASCII][NUL][byte]`
records in the file. Exactly 512 of them, which split cleanly into PST-A,
PST-B, PST-C and PST-D at 128-record boundaries; every boundary was checked
against the manual's printed lists and matched. The trailing byte is a
category index, 1-based, into the "Choosing Patches by Category" table on
OM p. 37 (PNO, EP, KEY, … CMB — 38 categories).

**GM tables** — records of `[MSB][LSB][PC][12 name][NUL]`, 16 bytes,
identified by their own MSB byte. 256 records at MSB 121 (GM2 patches) and
9 at MSB 120 (GM2 rhythm sets). Because each record states its LSB and
program change, the split of the 256 GM patches into a capital-sound bank
and nine variation banks is read off the data rather than assumed, and the
nine drum kits' non-contiguous program changes (1, 9, 17, 25, 26, 33, 41,
49, 57 — note 25 and 26 adjacent) come straight out.

**What could not be mined: the rhythm-set and performance name tables.**
Both are in the binary, but the linker **pools identical string constants**,
and three of the eight internal kit names are also performance names. The
rhythm table's entries are therefore shared with the performance table's and
the run is not contiguous, so reading order off the pool would be guesswork.
Taken from the manual instead. Recorded here so nobody tries again.

---

## §4 — The SRX allocation, and two wrong turns

**Wrong turn 1.** The XV-2020's own manual prints the LSB column for "EXP-A"
and "EXP-B" as `0-` — declining to say — and defers to the card. rxved first
modelled that as EXP-A = LSB 0, EXP-B = LSB 1. A guess, and wrong.

**Wrong turn 2.** The SRX-07 and SRX-08 manuals gave real numbers (LSB
11–14 and 15–18), four apart, suggesting four LSBs per card. Extrapolating
that backwards puts the early cards at negative LSBs, so the model was
rebuilt from five individual card manuals — right about those five, wrong
about the shape.

**Resolution: SN 132 has the whole series in one table.** The scheme is a
running allocation: each board gets as many consecutive LSBs as its patch
count needs at 128 per LSB, and its rhythm LSB is its *first* patch LSB
under MSB 92 instead of 93.

| Board | Patch LSBs | Patches | Rhythm LSB | Sets |
|-------|------------|---------|------------|------|
| SRX-01 | 0            | 41  | 0  | 79 |
| SRX-02 | 1            | 50  | —  | —  |
| SRX-03 | 2            | 128 | 2  | 12 |
| SRX-04 | 3            | 128 | —  | —  |
| SRX-05 | 4–6          | 312 | 4  | 34 |
| SRX-06 | 7–10         | 449 | 7  | 5  |
| SRX-07 | 11–14        | 475 | 11 | 11 |
| SRX-08 | 15–18        | 448 | 15 | 21 |
| SRX-09 | 19–22        | 414 | 19 | 12 |
| SRX-10 | 23           | 100 | —  | —  |
| SRX-11 | 24           | 42  | —  | —  |
| SRX-12 | **26**       | 105 | —  | —  |
| SRX-97 | 97           | 12  | —  | —  |
| SRX-98 | 98           | 78  | —  | —  |

Two things to keep:

- **LSB 25 is assigned to nothing.** SRX-11 ends at 24 and SRX-12 starts at
  26. That hole is why this is a transcribed table and not a function of the
  board number: any formula fitted to the low boards puts SRX-12 at 25, and
  a wrong LSB does not fail loudly — it selects a different board's patch,
  or nothing.
- SN 132 **corrected two readings** taken from the individual manuals:
  SRX-02 has 50 patches (not a full 128), and SRX-08 has 21 rhythm sets (not
  the 12 a truncated PDF column suggested).

The individual SRX patch listings (Faxback-style PDFs, as opposed to the
owner's manuals) carry **names but no Bank Select data at all** — worth
knowing before opening one hoping for a table.

---

## §5 — Why reading a preset name plays the instrument

The preset banks have no addresses (§2), so there is no read that reaches
them. The only route is:

1. Select the patch (Bank Select MSB, LSB, then Program Change — in that
   order; the device latches the bank on the program change).
2. Read the Temporary Patch area at `1F 00 00 00`.

That changes what the synth is sounding. Hence:

- `scan_bank()` is never called implicitly, confirms in the TUI, and needs
  `--yes` on the command line.
- Cursor movement in the browser sends nothing. This is enforced by a test
  (`tests/test_app.py::TestCursorIsSilent`), because it is the property that
  decides whether the tool can be left open next to a running sequencer.

**The settle problem.** A program change loads a patch and its four tones
from ROM. Reading the temporary area too early returns the *previous*
patch — not an error, just every name attached to the wrong slot number,
silently and plausibly. `SELECT_GAP` (60 ms) is a **guess**; the manual's
only timing figure is 20 ms between Roland's own outgoing packets, which is
not a floor for us. So `scan_bank()` does not rely on the gap alone: a name
equal to the previous slot's is re-read up to three times. Imperfect — two
adjacent slots that genuinely share a name will retry and then correctly
keep the duplicate — but it fails towards slowness rather than towards quiet
corruption. Measuring the real settle time is a TODO.

---

## §6 — The 2026-09-11 hardware session

Against the author's XV-2020 over USB (ALSA client 68, `Roland XV-2020 MIDI
1`), device ID 17.

**Identity.** A broadcast Universal Identity Request returned exactly the
documented bytes: `F0 7E 10 06 02 41 10 01 00 03 00 00 00 00 F7`. Family
`10 01`, family number `00 03`. Family alone is not enough to identify the
model — `10 01` is shared across the XV/JV line — so rxved matches the
family *number* too, or it would adopt an XV-3080 on the same chain.

**The device-ID bug.** `device_id_byte()` accepted "either" a panel number
(17–32) or a wire byte (`0x10`–`0x1F`) and passed the latter through. Those
ranges **overlap for 17–31**, so panel "17" became `0x11`. Every RQ1 went to
a device that was not there, and the XV-2020's answer to that is silence —
indistinguishable from powered-off, wrong-port, or busy. Every synthetic
test passed, because they all shared the same wrong convention.

Fixed by making the two directions strictly typed: `device_id_byte()` takes
panel numbers only and rejects 16; `rq1`/`dt1` validate a wire byte and
never convert. Regression tests in
`tests/test_messages.py::TestDeviceId`, including one asserting that `rq1`
preserves every wire byte from `0x10` to `0x1F`.

**What the fix confirmed, all at once.** With the right device ID, a Data
Request at `30 00 00 00` for 12 bytes returned a Data Set carrying that
address and a legible name — so the frame layout, model ID, base-128
addressing, checksum-over-address-and-data, and the User Patch address map
are all confirmed together. All 128 User Patch names then read back in
order.

The machine's USER bank holds a third-party analogue soundset, not the
factory contents — which is exactly the case the printed-versus-live name
distinction in `xv/catalog.py` exists for. Every one of the 128 slots was
reported as differing from the printed list, correctly.

---

## §7 — Catalog extraction results

`tools/extract_catalog.py` currently produces **1045 names across 22 banks**:
PST-A/B/C/D (128 each, with category tags), GM and its nine variation banks
(256 total), the nine GM2 rhythm sets, the three internal rhythm-set banks,
the three performance banks, and USER's factory contents.

Three bugs found and fixed while building it, all of the
silently-drops-data kind:

- `$` in the entry regex without `re.MULTILINE` is end-of-*string*, not
  end-of-line, so every entry that ended its line — the whole rightmost
  column, 31 of 128 — vanished.
- The performance table was anchored on the phrase "Performance List", whose
  first occurrence in the document is the table-of-contents entry, 9000
  lines before the table. Anchored on the table's own column header instead.
- One record in the editor's own GM table carries the wrong Bank Select LSB,
  which cost a name — see §7b.

The extractor leaves a bank **out entirely** rather than shipping a partial
one, on the grounds that a browser showing 60% of a bank's names with no
indication which 40% are missing is worse than one showing none.

---

## §7b — The editor's GM table has one wrong Bank Select LSB

**Resolved 2026-09-11.** The GM banks were already being filled, from the
256-record table described in §3 — but one of the 256 names never reached
the catalog.

The table is in program order with a program's variations grouped after it,
and each record's second byte is its Bank Select LSB. For one program, two
consecutive records claim the *same* LSB. That cannot be true of the
instrument: a Bank Select triple selects one sound, so two sounds on one
triple means one of them is unreachable. `xv.catalog` keys its entries on
bank and number, so the second record simply replaced the first, and the
first sound lost its name.

Nothing downstream could have noticed. The row was written to
`catalog.json`, so the extractor's own "wrote N names" count was unchanged;
the loss happened at load, and a missing name in a bank of 128 looks exactly
like the many GM variation slots that legitimately have none.

**The manual settles it.** The OM's GM patch list prints an LSB column, and
for that program it gives three variations — LSB 0, 1 and 2 — so the second
of the pair is LSB 2 and the editor's byte is wrong. The correction lives in
`GM_LSB_FIXES` in `tools/extract_catalog.py`, keyed on the claimed LSB and
program change rather than on the name: nothing in rxved's source is then a
copy of Roland's list, and a build of the editor that fixes the byte
produces no second record and never reaches the correction.

Two guards now make this class of fault loud rather than silent:

- `read_gm_patches()` refuses any collision not in `GM_LSB_FIXES`, and its
  message says which triple collided and where to look it up.
- `check_no_duplicates()` runs over **every** bank before the catalog is
  written, so no reader — the SRX ones included — can lose a name this way
  again.

`tests/test_extract.py` covers both against synthetic tables. The GM banks
now hold all 256 GM2 patches (128 capital sounds plus 128 variations spread
over GM-1…GM-9) and all nine GM2 rhythm sets.

---

## §8 — Two receive channels, not one (2026-09-11)

rxved originally sent every Bank Select and Program Change on one configured
channel. That is wrong, and wrong in the quietest possible way.

The XV-2020 has **two** independent receive-channel settings in System
Common (OM p. 147, panel description p. 94):

| Offset | Parameter | Range | Encoding |
|--------|-----------|-------|----------|
| `02 00 00 09` | Performance Control Channel | 0–16 | 0–15 = channels 1–16, **16 = OFF** |
| `02 00 00 0B` | Patch Receive Channel | 0–15 | channels 1–16 |

Patches and rhythm sets arrive on the second; performances on the first. A
performance select sent to the patch channel is not rejected — it is
ignored, and the synth carries on playing what it was playing, which is
indistinguishable from rxved having sent nothing at all.

**Read off the author's machine**, single-byte read at `02 00 00 09` and a
32-byte block read of System Common, which agree:

```
System Common 00 00..00 1F:
00 04 00 00 40 7F 01 00 01 0E 10 00 40 40 40 40 ...
                           ^^    ^^
                     09 = 0E     0B = 00
```

- Performance Control Channel `0E` = 14 → **channel 15**
- Patch Receive Channel `00` = 0 → **channel 1**

Note that 15 is *not* the factory default of 16, so "just default to 16"
would also have been wrong on this machine. Reading beats guessing, and the
read is one round trip and makes no sound.

The block read is worth keeping as a habit: it is what confirms the
single-byte read landed where the map says rather than somewhere merely
plausible.

Implemented as `XvBridge.system_channels()` / `use_system_channels()`, with
`select()` choosing per slot kind and refusing outright when the control
channel is OFF. The demo bridge answers with the factory defaults (1 and 16)
rather than one channel for both, so the two-channel behaviour cannot pass a
test by accident.

**Not resolved by this**: whether a performance select on the right channel
actually works. The channel is now right; the rest of the triple is still
part of TODO item 1.

---

## §9 — Bank Select is per channel, and the mode decides what that means

rxved's first version had one send channel and one idea of "the current
patch". Both are wrong, and the correction came from a user observation
("MIDI PC/LSB is per MIDI channel") that the manual, the web and the
hardware all confirm.

### What the mode changes

Setup `01 00 00 00` offset `00 00` is **Sound Mode**: PATCH, PERFORM, GM1,
GM2, GS. It decides what a Bank Select and Program Change on a given
channel do:

* **PATCH** — single-timbral. Only the Patch Receive Channel selects
  anything; a Bank/PC on any other channel is ignored in silence.
* **PERFORM** — 16 parts, each with its own Receive Channel *and* its own
  patch. A Bank/PC on a part's channel selects that part's patch. The whole
  performance is selected on the Performance Control Channel, a third
  setting again (§8).
* **GM1 / GM2 / GS** — multitimbral under the respective standard.

Sound On Sound and Roland's own documentation agree: Performance mode is
what makes it a 16-part module, and Patch mode is one sound on one channel.

### The read-back

The Setup block is 15 bytes (`00 00 00 0F`) and is exactly the read-back
this project needed, in rxved's own terms:

| Offset | Parameter |
|--------|-----------|
| `00 00` | Sound Mode (1–5) |
| `00 04`–`00 06` | Performance Bank Select MSB / LSB / Program Number |
| `00 07`–`00 09` | Patch Bank Select MSB / LSB / Program Number |

Per-part state is in Temporary Performance, `10 00 <20+n-1> 00` — offset
`00 00` Receive Channel, `00 04`–`00 06` that part's Bank MSB / LSB / PC.

### Parts share channels

Read off the machine, in the performance it had loaded:

```
part  rxCh  MSB  LSB   PC
   1     1   87   65   83
   2     1   87   67  124
   3     1   87   65   60
   4     4   87   64    0     ... parts 4-16 each on their own channel
```

**Parts 1, 2 and 3 all listen on channel 1.** That is a layer, and it is
normal. So "what is on channel N" is a *list*, and a Program Change sent
there moves every part on it at once. `DeviceState.parts_on()` returns a
list for this reason, and the UI says "layered, so a Program Change here
moves all 3" rather than naming one part and being quietly wrong about the
other two.

### Also read: the machine was in PATCH mode

Sound Mode came back as 1 = PATCH, with the Patch Receive Channel on 1 and
the Performance Control Channel on 15. So the original assumption — one
channel, one patch — happened to be *harmless* on this machine in this mode,
and would have broken the moment it was switched to PERFORM. Worth recording
as the kind of bug that hides behind a lucky configuration.

---

## §9b — The Sound Mode is writable, and only one axis of it is

§9 reads the mode and stops there. This records what happened when we tried
writing it, which the address map permits and nothing official does.

**Setup `01 00 00 00` offset `00 00` is Sound Mode, `0000 0aaa`, 1–5: PATCH,
PERFORM, GM1, GM2, GS** (OM p. 149). A DT1 there — one byte, one offset,
nothing else in the block touched — reached the mode on *every* value:

| Sent | Synth reported |
|------|----------------|
| `F0 41 10 00 10 12 01 00 00 00 01 7E F7` | 1 = PATCH |
| `F0 41 10 00 10 12 01 00 00 00 02 7D F7` | 2 = PERFORM |
| `F0 41 10 00 10 12 01 00 00 00 03 7C F7` | 3 = GM1 |
| `F0 41 10 00 10 12 01 00 00 00 04 7B F7` | 4 = GM2 |
| `F0 41 10 00 10 12 01 00 00 00 05 7A F7` | 5 = GS |

Written and read back on hardware at device ID 17, each confirmed by a second
independent read, the mode set at the front panel first so the write had
something to prove against. **GS took as well**, which is the surprising one:
OM p. 96 describes GS as entered by *receiving* a GS Reset MIDI message, and
it made no difference.

Two things make this worth recording rather than just doing:

1. **The editor cannot do it.** `soundMode` appears exactly once in
   `XV-2020EditorScript.xml` — as a struct field — and no control anywhere
   references it. The XV Editor reads the mode to know which UI to draw and
   has no way to change it. That is a capability the official tooling does
   not expose at all, and it was verified against the script rather than
   assumed.
2. **The manual never says it can be done either.** Mode changes are
   described purely as front-panel operations (OM p. 39). The parameter map
   is the only source that permits it, and it does not mark the byte `<*>`,
   the map's own marker for "ignored when the XV-2020 received them". Map
   says yes, marker absent — that combination is the whole argument.

### Only one axis of "mode" is addressable

OM p. 39 lists **ten** modes, and it is tempting to read the five SysEx
values as a subset of them. They are a different axis entirely. p. 39's ten
are *which sound* × *panel state*:

| | Play | Edit | Part Play |
|---|---|---|---|
| **Patch** | ● | ● | — |
| **Rhythm** | ● | ● | — |
| **Performance** | ● | ● | ● |
| **GM** | ● | ● | — |
| **DEMO** | ● | — | — |

The SysEx parameter carries only the left column's Patch, Performance and GM
rows — as PATCH, PERFORM and GM1/GM2 — plus GS, which p. 39 does not show as
a mode at all. Of the ten:

- **Edit mode** (VOLUME+VALUE) — no address anywhere in the map.
- **Performance Part Play** (rotating [PART]) — likewise unmapped.
- **DEMO** (CATEGORY/BANK) — no Sound Mode value exists for it.
- **Rhythm Play / Rhythm Edit** — Patch mode plus a rhythm-set bank select
  (MSB 86, §11). That is ordinary Bank Select and Program Change, which rxved
  already sends; no mode write is involved.

So a write to this byte sets the **sound mode** and nothing else. It cannot
reach Edit, Part Play or DEMO by any route, and any later claim that rxved
"switches the operation mode" should be read as this axis only.

### Why rxved still does not send it

Every write rxved makes goes to **Temporary Performance** (`10 00 …`), the
edit buffer a power cycle or a load discards. This byte is global machine
state: it changes what the box *is*, not what is in a buffer, and Sound Mode
is the byte that decides whether rxved's sixteen part parameters mean
anything at all. A mode write arriving from the part table would be
indistinguishable in kind from an offset edit and categorically different in
effect.

A mode change is also not free. Entering GM or GM2 **initialises the sound
generator** (OM p. 96), GM settings have no user memory, and the XV Editor
cannot edit parameters in GM mode at all. PERFORM is cheap; GM is not.

The capability is now proven and one `rxvcli` verb away. It stays unbuilt
until asked for, and if built it should be an explicit verb that prints the
current mode before sending — never a key in the part table.

*(Superseded 2026-10-09: it was asked for, and built. `M` in the browser and
`rxvcli mode` both set it; see TODO item 13. The "not Temporary Performance"
reservation above is the one that still holds, which is why the hardware
suite exercises the write with a restore rather than leaving the machine
wherever the assertions happened to stop.)*

---

## §10 — Every Bank Select triple confirmed on hardware (2026-09-11)

TODO item 1 is closed for patches. Each triple was sent on the Patch Receive
Channel and the Setup block read back immediately:

| Sent | MSB | LSB | PC | Synth reported |
|------|-----|-----|----|----------------|
| PST-B 029 | 87 | 65 | 28 | PST-B 029 |
| PST-A 001 | 87 | 64 | 0 | PST-A 001 |
| GM 001 | 121 | 0 | 0 | GM 001 |
| PST-D 128 | 87 | 67 | 127 | PST-D 128 |
| USER 064 | 87 | 0 | 63 | USER 064 |

This settles three things at once:

1. **The MSB/LSB map is right** for USER, all four preset banks and GM.
2. **The 0-based/1-based split is right.** PST-B 029 goes out as program
   change 28 and the synth reports itself on 029. That is the single
   numbering trap this project was built around, and it now has evidence
   rather than an argument.
3. **The read-back works**, which is what makes the rest of the verification
   cheap — any triple can now be checked without a human reading the front
   panel.

Still not confirmed: performances (they need a mode switch and the control
channel), rhythm sets, and the whole SRX table.

---

## §11 — Expansion-board names, and four ways a column parse goes wrong

`tools/extract_catalog.py --srx CARD=PDF` reads a board's patch list out of
its owner's manual: 475 names for SRX-07 and 448 for SRX-08, with
categories, split across the LSB pages that actually select them.

The parse is one regex per row and it took four corrections, each of which
had produced complete, plausible, wrong output:

**The manuals contain more than one patch list.** One for the Fantom/XV/
JUNO-G family and another for the RD series, MC-909 and G-70 — and they are
*different patches*. SRX-05 number 298 is "OldSkool FX" in the first and
"Noise Cycle" in the second. Parsing is now scoped to the section headed for
the XV series.

**Column separators are not consistent.** SRX-05 leaves one space after the
number, SRX-07 row 34 leaves one before the category ("3 (1) EL.PIANO"),
others leave one after the name. Every separator had to become `\s+`.

**Which needs a constraint to stay safe**, and the one that works is that a
name may contain a single space but never two, while a column gap is always
at least two. Without it, row 34 read as the name "Heavens Tine 3 (1)
EL.PIANO 124 FuzzheadSRX" carrying the *next* row's voice count and
category.

**Validating after matching does not work.** `finditer` consumes what a
match covers, so rejecting a bad match does not make the engine try a better
one — it moves past, and the row is lost. SRX-07 row 40 reads "Clav 1 SRX
2 KEYBOARDS", whose shortest parse is name "Clav", voices 1, category "SRX".
The fix is to build the real category names into the pattern as an
alternation: "SRX" is then not a category, so the engine backtracks to name
"Clav 1 SRX", voices 2, category "KEYBOARDS" by itself.

### The two boards spell tempo differently, and say so

SRX-07's phrase-loop patches print a recommended tempo in its own column —
`453  Pursuit 90   (90)   2  BEAT&GROOVE` — and its footnote reads "the
numbers **in parenthesis following** the Patch name". SRX-08 prints
`37  BAD 88   3  BEAT&GROOVE` and its footnote reads "the numbers
**included in** the Patch name".

So "BAD 88" is the whole name and "(90)" is not. The two readings look
inconsistent and are correct, which is only knowable from the footnotes.

### Cross-check

The separate Faxback patch listings agree on 421 of 475 SRX-07 names and 396
of 448 for SRX-08. The disagreements are all explained:

* the listings truncate to a narrower column ("Tenamos L" for "Tenamos
  L100");
* SRX-08's tempo suffix is absent from them ("BAD" for "BAD 88");
* and a handful are genuine Roland renames between revisions — "TouchRhdsSRX"
  became "Touch EP SRX", "Cool Rhodes" became "Cool EP 2". The owner's manual
  is the later document and the one whose names the device displays, so it
  wins.

### Names-only listings are a fallback, and a lossy one

Roland also published a one-page "Patch Listing" per board: names, no voice
count, no category, no Bank Select. `--srx-list` reads them, and they are
the only source for boards whose owner's manual is not to hand.

They are less reliable than they look, and **the failure is not detectable
from the sheet alone**. SRX-06's listing numbers a page-break artefact as
patch 271 ("271. No."), so the 179 names after it each land on the patch
before them -- and the sheet still parses as a complete, gapless 1..449,
ending at 450 for a 449-patch board. That was caught only because SRX-06
also has a manual to disagree with.

An automatic check on "numbers past the documented count" was tried and
removed: SRX-01's sheet prints its 79 rhythm sets in the right-hand columns,
so it legitimately numbers far past its 41 patches, and no threshold
separates that from a genuine off-by-one. The tool now simply reports which
boards came from a listing, and says they are unverified.

Read from owner's manuals, with categories: SRX-02 (50), SRX-05 (312),
SRX-06 (449), SRX-07 (475), SRX-08 (448). Read from listings, names only:
SRX-01 (41), SRX-03 (128), SRX-09 (414). No source yet: SRX-04, 10, 11, 12,
97, 98.

### The XV-2020 has two expansion slots, not one

Recorded because an earlier note in `xv/banks.py` said one, and reasoned
from it. The manual is explicit: "You can install **up to two** SRX Series
Wave Expansion Boards" (OM p. 7), and it calls them Wave Expansion Board A
and B throughout — which is what the "EXP-A"/"EXP-B" in its Bank Select
table means. Roland's own compatibility guide lists the XV-2020 as 2 SRX
slots alongside the XV-3080 and XV-88.

This changes nothing in the bank table, and the reason is worth keeping:
**the LSB identifies the board, not the slot**. SN 132 says so outright —
"Expansion-board sounds are properly found and selected no matter where your
expansion boards are installed" — so an SRX-07 answers on LSB 11-14 in
either slot, and rxved never needs to know which slot holds what. EXP-A and
EXP-B are front-panel labels only.

### SRX-10, and a third class of source

SRX-10 had no document at all — only a screen capture of its Patch List
page. `--srx-names` reads a hand-written `number, name, category` table for
exactly this case, and `SRX-10-names.txt` holds the transcription.

Its header reads "(BANK SELECT MSB:93; LSB:23)" and it runs to 100 patches,
which is a third independent confirmation of SN 132's row for that board and
of rxved's table.

**This is the least trustworthy route in the pipeline and was marked as
such.** Everything else is read out of a file Roland shipped and most of it
is checked against a second one; this had been through a human eye. The
count is still checked against the board's documented total, so a missing or
duplicated row is caught — but a mistyped *name* on the right number would
pass silently, and nothing in the project could have found it.

**Settled afterwards: SRX-10_OM.pdf turned up and all 100 transcribed names
matched it exactly**, and the manual agrees every patch on the board is
AC.BRASS. rxved now reads the manual, and `SRX-10-names.txt` is kept only as
the record of that comparison. Worth keeping in mind what it does and does
not show: the transcription route can be accurate, and it was unverifiable
until something arrived to verify it. That is the argument for a document,
not against transcription.

### The second-list trap is in the listings too

`read_srx_list` did not scope to the XV section -- only the manual parser
did -- and it happened to work because every sheet to hand prints the XV
list first. SRX-04 showed that is luck, not a rule: its sheet carries an
"RD-700 Patch List:" straight after the XV one, and the two differ from
patch 98 ("Harp StrPad" against "Spec/Pizz"). Both readers now share
`_xv_section`, which also learned the sheets' own heading style
("XV-Series Patch List:" as well as "For Fantom series/XV series/...").

And a limit worth knowing: SRX-11's manual prints its two lists **side by
side**, both headings on one line and both tables sharing every line after
it. No line-based split separates those, and what keeps the XV reading is
only that its column is the left-hand one. For SRX-11 the two lists are
identical so nothing turns on it — but a board that differed *and* was set
side by side would need column-aware parsing, not line-aware.

Coverage: SRX-01 through SRX-11 complete (2587 patches); SRX-12, 97 and 98
have no source yet.

### A board can offer fewer patches to an XV than to a Fantom

SRX-12's manual prints its patch list three times, and they are not the same
length: 105 patches for the Fantom-X/S and JUNO-G, **50** for the XV series,
105 again for the RD series. The 55 the XV list leaves out are the
velocity-switched "/Bite ... Pk4Mt" patches.

So the extractor reporting "55 of 105 not parsed" for SRX-12 is the document
speaking, not a parse failure, and the tool now says which it thinks it is:
a scattering of gaps is a parse that missed rows, a clean tail to the end is
usually a list that stops early.

`xv/banks.py` keeps SRX-12 at 105 because SN 132 is the authority on what
the Bank Select map reaches and it names the XV-2020 among the hosts.
Whether an XV-2020 actually sounds patches 51-105 is untested and there is
no board here to test with.

### And the heading match had to get stricter

SRX-12 also broke `_xv_section`, which accepted any heading naming XV,
Fantom, JUNO-G or MX-200 -- on the reasoning that the XV heading names those
alongside it. True of every other board, and false here: SRX-12 prints "For
Fantom-X series/Fantom-S series/JUNO-G" **first** and "For Fantom
(FA-76)/XV series/MX-200" second, so the loose pattern matched the Fantom-X
list. It now requires "XV" and nothing else.

### Every board from its manual, and what the manuals caught

Owner's manuals arrived for SRX-01, 03, 04, 09 and 10, so no board is read
from a Faxback sheet or a transcription any more. All twelve now carry
categories: 2637 patches.

Replacing the weaker sources found three defects, none of which was visible
from the weaker source alone:

**Names beginning with a number were being truncated.** `_SRX_LIST_ROW` let
a digit *inside* a name start a row, so "106.   12 String" read as number
12, name "String". Five SRX-09 names lost their leading number this way, and
SRX-01's "OthrCym Menu" lost its last letter. Found by diffing SRX-09's
manual against its sheet. The number must now start a column — line start,
or after a two-space gap.

**A footnote was ending a patch list.** `_LIST_HEADING` was case-insensitive,
so any prose line beginning "for" looked like a host heading. SRX-04's
footnote, "for some of the patches. As a result, if your sound
generator...", ended its list at 64 of 128. Only noticed because that
board's sheet had already given a verified 128. "For" is now
case-sensitive and must be followed by a capital.

**Some manuals name no host at all.** SRX-03 sets its XV and RD tables side
by side under a bare "Patch List (1)", so the only heading naming XV is the
*rhythm* section further down, and scoping to it found zero patches.
`read_srx` now falls back to the whole document when the scoped section is
empty — only on empty, because "whichever yields more" would take SRX-12's
105-patch Fantom-X list over its 50-patch XV one.

And SRX-04's manual confirms the XV/RD difference the sheet showed: its
Patch List (1) and (2) are both for the XV series and run to 128, with the
RD-700 list separate.

### SN 132 lists boards this machine cannot play

`xv/banks.py` carried SRX-97 and SRX-98 as browsable banks because SN 132
lists them. That was wrong, and the mistake is worth naming: **SN 132 is a
MIDI-selection guide for the whole SRX series across every host that takes
one.** It says what Bank Select reaches a board, not whether a given machine
can use it. Reading a per-host compatibility claim out of it was reading
something that is not there.

SRX-98 "Analog Essentials" settles itself. Its manual:

> The SRX-98 is compatible with following Roland products. **No other
> products can be used.**
> Fantom-X6/X7/X8/XR/Xa · JUNO-G · Fantom-S/S88 · Fantom (FA-76) ·
> XV-5080/5050

The XV-2020 is not in that list and does not appear anywhere in the manual.
Both are late "Special SRX Board" promotional releases -- SRX-98 is marked
"not for sale" -- and SRX-97 "Jon Lord's Rock Organ" is the same series, with
no listing found naming the XV-2020 either. Its manual is not to hand, so
that one is inference and is flagged as such in the code rather than stated.

Both keep their row in `SRX_CARDS`, because the row is right for the hosts
that *can* use them, and both are excluded from `BANKS`: a browser slot this
machine can never address is worse than no slot.

The same question is worth asking of the rest, and there the answer is
recorded: every board from SRX-01 to SRX-12 has a manual whose patch list is
headed "For ... XV series ...", which is a per-board statement that it works
here. That is the test 97 and 98 fail.

### Rhythm sets

174 kits across the seven boards that have them, read from the same manuals
as their patches — no extra argument, since a board's Rhythm Set List is in
its own owner's manual.

Rows are the same shape as a names-only patch listing, a number and a name.
What identifies the table is its Bank Select line: **rhythm sets are MSB 92
where patches are 93**, which is what separates the two in a manual printing
both.

The section has to be bounded at the far end as well, and that is the part
worth stating. What follows a Rhythm Set List is the Rhythm Set Key Assign
chart — page after page of small numbers beside short names, which would
have supplied as many convincing "kits" as the count demanded, and every one
of them wrong. `_AFTER_RHYTHM` stops the read there.

Counts came out exactly right for all seven (79, 12, 34, 5, 11, 21, 12), and
SRX-01 is the one worth having checked: its 79 kits are printed as four
sub-groups (Drum Kit, Kick, Snare, Hi Hat) numbered straight through, and
the readings at every group boundary — 1, 25, 36, 62 — match the manual.

---

## §12 — "It only sounds on channel 1"

**Answered 2026-09-11, against the hardware,** with `rxvcli multi`. Two
causes were present at once, and either one alone produces the symptom:

- **Sound mode was PATCH.** Single-timbral: only the Patch Receive Channel
  sounds and the Performance Parts are not consulted at all. Every part
  parameter reads back perfectly normal in this state, which is what makes
  it hard to spot — nothing looks wrong because nothing is wrong, the parts
  simply are not in use.
- **Parts 4–16 had Receive Switch off** in the loaded performance, and parts
  1–3 all sit on channel 1 as a layer. So switching to PERFORM would have
  changed nothing observable.

The second is the one that matters for the report's design. The first
version returned early in Patch mode, reasoning that the parts are not in
use so there is nothing to say about them. Against this machine that would
have sent somebody to change the mode and left them with the same symptom
and no further information. Both halves are now reported together.

### The advice was unfollowable

The first version said to "check MUTE on the panel". The XV-2020 has no
panel to check: it is a half-rack module with a three-digit LED and four
controls. **OM p. 116, "List of Parameters That Can Be Affected Using the
XV-2020", is the authority** on what those controls reach, and it is short.

Reachable on the module: sound mode ([VALUE] until the right indicator
lights), Part Level, Part Pan/Tune/Output/Voice Reserve/sends, Part Type,
and a part's Receive Channel ([PATCH RX CH]/[PART]).

**Not reachable on the module: Receive Switch, Mute Switch, Solo Part
Select.** Those can only be set from the XV-2020 Editor or over SysEx —
which also answers how a machine ends up in this state without its owner
remembering doing it at the front panel. They could not have done it there.
(Not reachable on the *module* is a different claim from not being in the
address map; see §12b, where the second claim turned out to be wrong.)

### What rxved can and cannot do about it

Both, now. The multi-mode screen reads every part's MIDI settings and
effects routing and writes twelve of those parameters into Temporary
Performance. See §12b for the correction that made the Mute Switch readable.

---

## §12b — The Mute Switch is in the address map after all

**Corrected 2026-09-11.** §12 above, the silence report, and the README all
stated that the Mute Switch was absent from the parameter address map and
could therefore never be read over MIDI. That was wrong.

It is **Performance Part offset `00 1B`** (OM p. 146), sitting between
Keyboard Fade Width Upper (`00 1A`) and Part Dry Send Level (`00 1C`), with
values `0 — 1` reading "OFF, MUTE".

**How the error happened, because the shape of it is worth remembering.**
The search that produced the claim looked for the string "Mute" in the
address-map pages. The manual sets that map in two columns, and
`pdftotext -layout` interleaves them: the offset column of the right-hand
table lands tens of characters away from its own parameter name, and rows
get split across what look like unrelated lines. "Mute Switch" was there the
whole time, in a line that began with the tail of another table's row. A
negative result from that search was read as evidence of absence when it was
only evidence that a two-column PDF had been searched one line at a time.

The general lesson for this project, which reads most of its facts out of
PDFs: **a "not in the document" conclusion from a layout-mangled text dump
is not a finding.** Confirm a negative by reading the surrounding block, not
by grepping the whole file. Every other "X is not in the map" claim in these
notes was re-checked after this.

### What the block actually holds

Read in one 33-byte request per part, `10 00 <20+n-1> 00`:

| Offset | Parameter |
|---|---|
| `00 00` | Receive Channel |
| `00 01` | Receive Switch |
| `00 04`–`00 06` | Patch Bank Select MSB / LSB / Program Number |
| `00 07` | Part Level |
| `00 1B` | **Mute Switch** |
| `00 1C`–`00 1E` | Dry / Chorus / Reverb send levels |
| `00 1F` | Part Output Assign (0–13) |
| `00 20` | Part Output MFX Select (0–2) |

Output Assign and Output MFX Select both list values the manual marks
`<*>`, which its own legend defines as **"ignored when the XV-2020 received
them"** — this box has one stereo pair and one MFX where its siblings have
eight and three. rxved names them with a trailing star rather than hiding
them: a performance written on a bigger XV can carry one, and "output 6"
explains a silent part where a blank does not.

So there are six readable causes of a silent part, not four: Patch mode,
Solo Part Select, Receive Switch off, Mute on, Level 0, and every send at 0.

---

## §12c — Performance MIDI: the switches that gate what rxved sends

**Read against hardware 2026-09-11**, after the user pointed at OM p. 70ff.

The Performance chapter distinguishes two kinds of per-voice parameter, and
the address map follows it:

- `#` — **per part**. Receive Channel, Receive Switch, Mute, levels, sends,
  routing. Block `10 00 <20+n-1> 00`, one per part.
- `+` — **per MIDI channel**. Receive Program Change, Receive Bank Select,
  Bender, Poly/Channel Pressure, Modulation, Volume, Pan, Expression,
  Hold-1, Phase Lock, Velocity Curve. Block `10 00 <10+channel> 00`, one per
  channel, 12 bytes.

Two parts sharing a channel share the second set. rxved shows them on each
part's row anyway, because the question being asked is "will a select aimed
at this part land", and the answer genuinely is the same for both.

### Why these two bytes outrank everything else on that screen

rxved's entire output is Bank Select plus Program Change. Offsets `00 00`
and `00 01` decide whether the channel acts on either:

- **Receive Program Change off** — a select does nothing.
- **Receive Bank Select off** — the Bank Select bytes are dropped and the
  Program Change *still lands*, in whatever bank the part was already on.

The second is the worse failure and the one worth wording carefully. It does
not look like a failure: the part changes patch, promptly, to the wrong one.
Neither case produces any response from the synth, so no amount of care in
rxved can detect it after the fact — it can only be read beforehand, which
is what this now does.

The report puts channel findings **first**, ahead of anything about
audibility: a part can be perfectly audible and still ignore every select
aimed at it.

### On the author's machine

All 16 channels accept both, so this diagnoses nothing there today. It was
still worth reading: "nothing is in the way" is only useful as a statement
if the alternative was detectable.

---

## §13 — The editor script is a second source, and rxved agrees with it

**Done 2026-09-11.** Closes TODO 7.

`Script/XV-2020EditorScript.xml`, which ships with the XV-2020 Editor for
Windows, is Roland's own parameter map in machine-readable form: 50
`<structType>` definitions giving every parameter's offset within its block,
its size, its range and its default, plus `<struct>` instances binding those
types to base addresses. 2075 addresses in all.

This is exactly the second source §12b said was missing. Every offset in
`xv/bridge.py` was transcribed by hand from a PDF whose parameter map is set
in two columns, and reading that PDF one line at a time produced a
confidently wrong claim about the Mute Switch. `tools/check_editor_map.py`
compares the two.

**The result: rxved agrees with Roland on all of it** — 42 offsets across
Performance Part, Performance MIDI, Performance Common, Setup and System
Common; all 33 write ranges in both allowlists; and all four block sizes.
Including offset `00 1B`, the Mute Switch, which this tool would have found
in seconds.

### Notation traps in the script, both of which give plausible wrong numbers

- **Sizes are hex, in two notations.** Most blocks write `31`, which is
  0x31 = 49; Setup writes `00 0F`, address-shaped, which is 15. Read as
  decimal the first gives 31 — a believable number, an 18-byte short read,
  and a corrupted performance if that block is later written back.
- **Offsets are two-byte addresses**, `00 1B`, not the decimal 27 they
  resemble once a naive parser has joined them.

### What else is in there, unused

The script also carries the per-part temporary patch and rhythm addresses
(`11 00 00 00` for part 1 through `14 60 00 00` for part 16), the whole
Patch and Rhythm parameter set, defaults for everything, and string tables.

**What is *not* in it: any address outside the temporary areas.** There is
no `20 nn` anywhere in the file. The editor's map covers Setup, System, the
temporary performance, the temporary patches and rhythms, and nothing else —
so the script cannot tell us how its WRITE button stores into user memory.
That remains the open question of §12/TODO 11, and `rxvcli perf-verify` is
still the way to settle it.

---

## §14 — SysEx library wave (2026-12-13)

This records the evidence and decisions behind the computer-side library of
native XV-2020 user-memory records (patches, rhythm sets, performances). It
is a documentation wave only: no hardware was driven by it, and nothing
here claims a byte was confirmed against a unit.

### 14.1 File-structure evidence (counts and model IDs only)

Inspected in place under the owner's soundset folder; nothing was copied
and no names are reproduced. Structure only:

- `.mid` (SMF, `MThd`): 31 files. SysEx events only as complete `F0`
  events, no `F7` continuations; every event payload ends `F7`; 0 checksum
  failures in 27,204 events.
  - model `00 10` (XV-2020): 20 files — 9 × 1152 events at `30 …`
    (128 user patches × 9 blocks); 8 × 368 events at `40 …` (4 rhythm
    sets × 92 blocks); 3 partial patch dumps (684, 2 × 1143 events).
  - model `6A` (JV-1080/2080): 10 files — JV patch layout (common plus
    four tones).
  - model `00 6B`: 1 file — 9 blocks per patch, but Chorus 84 bytes and
    Tone 154 bytes: a different layout.
- `.syx`: 2 files, both model `6A` (JV): 640 frames = 128 × (common + 4
  tones).
- `.xvl`: 3 files, magic `XVLibrarianFile0000`, 0 embedded `F0 41`.
- `.svd`: 10 files, magic `SVD0` at offset 2, chunk tags such as
  `PATa`/`PRFa`, 0 embedded `F0 41`.

Conclusion: without SMF support the library would import none of the
owner's XV-format data, so the SMF reader is required rather than
optional (decision D3, project-local now, upstream later).

### 14.2 Block-size agreement (two independent sources)

Payload sizes measured in every model-`00 10` dump agree with the
`<structType size>` values in Roland's `XV-2020EditorScript.xml` (base 128).
That script is the same file `tools/check_editor_map.py` already uses as a
cross-check, installed under the Wine path noted in §1.

- patch: Common 79 · MFX 145 · Chorus 52 · Reverb 83 · TMT 41 · Tone 1-4
  137 each → 948 bytes in 9 blocks;
- rhythm: Common 18 · MFX 145 · Chorus 52 · Reverb 83 · 88 tones from
  `00 10 00`, stride `00 02 00` (base 128, so tone 57 is `01 00 00`,
  tone 88 is `01 3E 00`), 193 each → 17,282 bytes in 92 blocks;
- performance: exactly rxved's existing `xv.params.PERFORMANCE_BLOCKS`:
  Common 53 · MFX 145 · Chorus 52 · Reverb 83 · MIDI 1-16 12 each ·
  Part 1-16 49 each → 1,309 bytes in 36 blocks.

The editor script's whole-struct extents match: Patch `27 09`, Rhythm
`01 3F 41`, Performance `2F 31`. The MFX, Chorus and Reverb sizes match
the performance table rxved already uses on hardware.

What is not established (and is stated as such in code and docs): whether
the XV-2020 answers an RQ1 for a 145- or 193-byte block with one DT1
frame or several (the files show single frames, but they may have been
written by other software); whether a model-`00 10` dump made on another
`00 10` instrument loads unchanged on an XV-2020; and per-request latency
during a capture sweep.

### 14.3 Corrected block-offset shape

Block selectors live in bytes 3-4, not byte 2, because byte 2 is the slot.
A user address is `<area> <slot> <block-hi> <block-lo>` (how
`xv.messages.user_patch_address` builds a Common address and how
`XvBridge.read_performance_blocks` builds every performance block address
from a two-byte base plus `PERFORMANCE_BLOCKS`' sub-address). So a block
offset relative to its record base is `(0, 0, hi, lo)`, and the rhythm
tones' third-byte stride carries into byte 3 past tone 56 (tone 57 is
`(0, 1, 0, 0)`) without ever reaching the next rhythm slot, whose byte 2
steps by `0x10`. Putting the block selector in byte 2 instead would make
block addresses collide across slots — USER slot 2's Tone 3 would share an
address with slot 4's Tone 2, slot 6's Tone 1 and slot 38's Common — and no
address lookup could tell them apart.

Performance blocks are derived from `xv.params.PERFORMANCE_BLOCKS`, never
copied, so the two stay in agreement.

### 14.4 Decisions

- **D1, FX tier: on.** XV records carry MFX, Chorus and Reverb as separate
  named blocks. `fx_bytes` returns those three blocks (bytes 79-358 for a
  patch, 18-297 for a rhythm set, 53-332 for a performance); the sound mask
  is the name bits plus those FX bytes. Resulting tier wording: `full` means
  sound and FX identical (names ignored); `fx-only` means same sound, FX
  settings differ. No remap tier (`extra_mask = None`): no ROM-remap
  concept is known for this unit.
- **D2, performance kind: in.** Silently readable; its block table is
  already used on hardware by `perf-backup` and the store backup. No local
  file evidence, so it receives synthetic tests only.
- **D3, SMF reader location: project-local** (`xv/smf.py`), upstream later,
  since this wave authorises no vinsynlib change. Required here because the
  owner's real XV-format data is almost entirely inside SMF files.
- **D4, temporary areas: accepted** — `1F 00` (patch) and `10 00`
  (performance) as slotless records, because single-sound exports commonly
  target them. The alternative (counting them as "outside record areas") is
  still defensible.
- Identity is literal: tone wave numbers and SRX references, and a
  performance's per-part patch selections, are compared as bytes. Equal
  records do not imply equal sound on a unit with different boards fitted.

### 14.5 SMF requirement

The owner's real XV-format data is almost entirely inside SMF files (§14.1).
The reader is bounded and standard-library only: validates `MThd` (length ≥ 6,
extra header bytes skipped; formats 0, 1, 2 read), walks chunks by declared
length with bounds checks, skips unknown chunk types, caps variable-length
quantities at 4 bytes, honours running status, handles SysEx continuation
and escape events, and stops a track on a malformed event without touching
earlier tracks. No MIDI timing is interpreted. Upstream candidate for
`vinsynlib.sysex` later, not this wave.

### 14.6 Synthetic vs. observed in files

- Observed in files: counts, model IDs, magic bytes, chunk tags, frame
  completeness, checksum pass rate, block sizes, rhythm-tone offsets and
  stride, editor-script struct sizes and extents, SMF chunk/event grammar.
- Derived/transcribed: the block tables, area bases, slot stepping, record
  widths, FX ranges, name position (first 12 bytes), sound-mask layout.
- Synthetic only: performance records have no local file evidence and are
  tested with invented bytes; all test fixtures are invented (demo word
  pool); golden digests are computed from invented bytes.
- Nothing in this wave was run against a unit, and no byte offset here is
  claimed as hardware-confirmed. Hardware-touching follow-ups are listed in
  TODO items 14-17.

### 14.7 Open bench questions

- Single vs split DT1 replies for blocks over 128 bytes (TODO 14).
- Cross-model `00 10` compatibility (TODO 15).
- Capture latency (TODO 16).
- Gated preset capture by selection (TODO 17).

## §15 — Capture pacing, measured the hard way (2026-12-13)

**What was done.** A full read of the three user banks (`USER` 128,
`R-USER` 4, `P-USER` 64) against the maintainer's XV-2020, through
`rxvcli db-capture` and a one-off fill script that uses the same
`XvBridge.read_record` calls.

**What happened, in order.** Every run used the default 2 s per-request
timeout unless stated. "Wedged" means the unit still answered a universal
Identity Request (`F0 7E 10 ...`, device byte `0x10`) but ignored every
Roland RQ1 -- temporary patch, user patch, rhythm, performance and Setup,
including a 4-byte one.

| run | pace | outcome |
| --- | --- | --- |
| sweep 1 | 20 ms | 99 slots read, then silence at `30 62 26 00`; 29 unattempted |
| slot 99 alone, ~1 min later | 20 ms | read correctly |
| slots 100-128 | 20 ms | 4 slots read, then silence at `30 67 00 00` |
| fill attempt, new process | 20 ms | wedged: every slot failed |
| after a power cycle | 20 ms | 10 slots read, then silence at `USER 114` |
| fill attempt, new process | 20 ms | wedged: every slot failed |
| after a power cycle | 100 ms | `USER 114-120` read, unit still answering |
| same session, continued | 100 ms | `USER 121-128` read; all 196 records now held |
| a fresh full sweep, later | 100 ms | all 196 slots in one session, exit 0 |

**What it means.**

- The wedge is a *state*, not per-address and not random loss: after it
  begins, every RQ1 in every area times out, while Identity still answers.
  A fresh port handle in a new process did **not** clear it; a power cycle
  did. Whether the state also clears after a long idle is not established
  -- one retry about a minute after the first stall succeeded, and one
  retry several minutes after the second did not.
- **The pace is the lever.** At 20 ms the unit wedged in three separate
  runs, after roughly 37, 95 and 892 requests since the last successful
  period. At 100 ms, 15 consecutive slots (135 requests, about 13 KB of
  replies) completed without incident, and a later full sweep read all
  196 slots (3,824 requests) in one session at the same pace, exit 0.
  100 ms is therefore **sufficient for a full sweep on this unit**, which
  is what `db-restore --gap 0.1` now relies on.
- **Two independent captures agree.** The full sweep was repeated on a
  later day at 100 ms: all 196 slots, byte-for-byte identical to the
  first file. Nothing about the reads was unstable across sessions, which
  also matches the user memory surviving the power cycles.
- The cause is **not identified**. A saturated MIDI output buffer, a
  firmware latch, or a USB-MIDI hiccup all fit; the protocol cannot tell
  them apart, and this note does not pick one.
- `db-restore` refuses a backup with any failure or unattempted slot, so
  none of the partial sweeps could have served as a safety net. That
  refusal is deliberately strict and was exercised here for real.
- **Consequence for `db-restore`:** its mandatory full backup would have
  run at the bridge's 20 ms pace and could not be expected to complete on
  this unit. `XvBridge.pace()` and `--gap SECONDS` on `db-capture` and
  `db-restore` now let the caller state the pace; whether `--gap 0.1`
  carries a whole 196-slot sweep is the next thing to measure.
- A capture that abandons a whole bank after one timeout is honest but
  expensive: the retries cost about 25 extra reads here.

## §16 — The first hardware write (2026-12-13)

**What was run.** `rxvcli db-restore --id 1 --bank USER --slot 1
--gap 0.1 --yes`, with the source record taken from a paced full capture
of the same unit. The record was written back over the slot it came from,
so the bytes could not change; the point was to prove the path, not to
move a sound.

**What happened, in order.**

1. Preflight resolved the source and the destination slot and refused to
   continue without `--yes`; no port was opened before that.
2. All three user banks were read into a fresh backup file at 100 ms
   pacing: 196 slots, no stall, exit 0 from that step.
3. The destination was named with the name the backup held:
   `overwriting USER slot 001 ('Analogue!') with 'Analogue!'`.
4. Nine DT1 frames went out, one per block, each followed by an RQ1
   read-back. All nine matched.
5. The command exited 0. An independent `read_record` of `USER 001`
   afterwards returned 948 bytes equal to the library row.

**What it establishes.**

- A DT1 to a user patch block address writes that block, and the user
  patch area's block addresses in `xv.layouts` are right for a write as
  well as a read.
- The read-back comparison is not vacuous: it compares what the unit
  returns with what was sent, per block.
- A full backup at 100 ms fits in one session, so the fence's first step
  is achievable on this unit.

**Three more restores, the same day.** Each one took its own 196-slot
backup at 100 ms first (exit 0), named its destination, and verified every
block:

1. `USER 001`'s record written over `USER 002`, whose content **differed**:
   nine blocks, all read back, and `USER 001` re-read unchanged afterwards.
2. `USER 002`'s own record written back into `USER 002`: nine blocks, all
   read back, slot equal to the pre-test content again.
3. `R-USER 001` written back into `R-USER 001`: **92 blocks**, all read
   back. This is the first time the rhythm block table was used as a
   writer, and the first rhythm write of any kind.

**What it establishes.**

- A DT1 to a user patch block address writes that block, and the user
  patch area's block addresses in `xv.layouts` are right for a write as
  well as a read.
- The read-back comparison is not vacuous: it compares what the unit
  returns with what was sent, per block.
- Overwriting a slot with different content works, and the original can be
  put back from the backup: the change, the verification and the undo all
  behaved.
- The rhythm writer works: 92 blocks to `R-USER`, each read back.
- A full backup at 100 ms fits in one session, so the fence's first step
  is achievable on this unit.

**What it does not establish.**

- Nothing about how the unit *sounds* while a slot it is playing is
  overwritten. The writes are to stored memory; the edit buffer was not
  inspected before or after.
- No write timing was measured beyond "it completed". Each run was
  dominated by its 196-slot backup (about ten minutes at 100 ms); the
  nine- or ninety-two-block write itself is seconds.
- Performances are not restored through this path at all; `perf-restore`
  owns them.
- The cause of the 20 ms stall in §15 is still unknown; `--gap 0.1` is a
  workaround that held for five runs, not an explanation.

## §17 — Pre-listening a record (2026-12-13)

**What a preview is.** One stored patch is loaded into the **temporary
patch area** (`1F 00 00 00`) -- the edit buffer, the same place the XV-2020
Editor writes a parameter and the place the multi-mode screen already
writes six. Every block is then read back and compared. Nothing stored is
written, and a power cycle discards the buffer.

**Where the shape comes from.** `tg500ed`'s `Tg500LibraryPreviewer`
(`tg500ed/screens/library_send.py`): a gated load into a non-store buffer,
a read-back verdict (verified / mismatch / refused / failed), an audition
only when the caller asks for it, and a gate that starts locked. The
shared `vinsynlib.ui.library` already defines that seam, so rxved supplies
an adapter rather than a screen.

**Where rxved differs.**

- The carrier is DT1 to the temporary patch address, not a bulk dump to a
  memory type; the XV-2020 map has no "edit buffer" memory type.
- A rhythm set and a performance are **refused**: this unit publishes no
  temporary area for either, and inventing one would write something that
  is heard as a different kind of thing.
- The load is not snapshotted. The buffer's previous contents are gone
  after a preview, which is also true of `tg500ed`'s preview; it is stated
  rather than avoided.
- The audition is the same idea -- a short phrase with note-offs and All
  Notes Off in a `finally` -- but its notes and velocity are the bridge's
  own constants, not a UI setting.

**What was run on the unit (2026-12-13).** A one-off script -- not the
TUI -- snapshotted the edit buffer (948 bytes), loaded one stored patch
through `load_temporary_patch`, read every block back (no mismatches), read
the buffer again and found it equal to the library record, auditioned one
phrase, then loaded the snapshot back and found the buffer equal to it
again. So the load, the read-back and the audition all do what this section
says they do.

The script snapshotted and restored because **the feature does not**: a
preview in the TUI leaves the buffer holding the previewed patch. That
difference is the point to keep in mind, not a discrepancy in the result.

**What is not established.** A preview while the unit is in PERFORM mode:
the temporary patch area is what PATCH mode plays, and whether a load is
audible in PERFORM mode has not been tried. The fixed audition phrase is
played on the bridge's channel, so a patch whose receive channel differs
will load and verify but not sound through that phrase.

## §18 — `.xvl` libraries, and what a JV-1080 frame is (2026-12-13)

**Why this was looked at.** Importing three purchased soundsets failed. Each
download carried a JV-1080 `.syx` and an XV `.xvl` of the same patches, and
rxved refused both: the `.syx` as "model 6A 12" and the `.xvl` by name.

**The `.xvl` format is measured, not documented.** Roland publishes no
specification; the shape below is read from three real files (a 128-entry, a
65-entry and a 38-entry patch library) and from nothing else:

- a 160-byte header: `XVLibrarianFile0000`, space padded, then the entry count
  as a big-endian 32-bit number at 0x20 (`0x80`, `0x41`, `0x26` in the three);
- `count` entries of 2,040 bytes: a 4-byte big-endian length (2,036 in every
  entry seen), a 948-byte patch in the block order of `xv.layouts`, and a
  1,088-byte tail that is seven-bit throughout and holds no text. The tail's
  meaning is unknown and it is not imported;
- the file size is exactly 160 + 2,040 x count in all three.

**The evidence that the 948 bytes are XV patches, not something shaped like
them:** every body passes `validate_record`, and 65 of the 128 entries of one
file are byte-for-byte identical, as whole 948-byte records, to patches read
off the owner's own XV-2020 with `db-capture` -- the same 65 are in the
"best of" file. So the file stores finished XV-2020 records.

**What it does not establish.** Whether a rhythm or performance library has
the same header (no sample), what the tail is, and whether a file from
another Librarian version differs: the version string `0000` is the only one
seen, and anything else is refused.

**What a JV-1080 frame is.** From the JV-1080 Owner's Manual (Roland, 1994),
Roland Exclusive messages and address map, pp. 149-153: the model ID is the
single byte `6A`; a patch is a Common block of 72 bytes and four Tone blocks
of 129; the temporary patch is `03 00 00 00` and user patch 1 is
`11 00 00 00`. The XV-2020's Common is 79 bytes and its Tones 137, with the
effects in separate blocks, so the two cannot be related by changing a
header. A frame reads as `F0 41 dev 6A 12 <address> <data> sum F7`: the
`12` after `6A` is the command, which is what the old "6A 12" named as if it
were part of the model.

**What the Roland software does with JV data.** Tried by the owner in the XV
Librarian on 2026-12-13: Import SMF of a known XV file worked; Import SMF
of a JV-format `.MID`, and Open SVD File of an XP-format `.SVD`, both
failed. Its manual and strings name no JV or XP model and its MIDI model ID is
`00 10` only. So the Librarian does not convert JV data. The JV-1080 manual
(p. 31) says the JV-1080 itself converts JV-80/880/90/1000 card data, which
shows Roland built converters into later models; it does not say the XV-2020
converts JV-1080 data, and nothing here has tried that on the unit.

**Consequences in the code.** A model ID is read as leading zero bytes plus one
(`xv.records.roland_model`); foreign frames are reported once per model with a
count; `.xvl` patch libraries are imported with the entry number as the slot
and `XVL` as the label; a refused file names an `.xvl` beside it. All three
purchased soundsets import through their `.xvl`.

## §19 — The XV-2020 converts JV-1080 patches itself (2026-12-13)

**The question.** §18 left open whether the XV-2020 accepts JV-1080 data.
The Roland XV Librarian does not (it refused a JV `.MID` and an XP `.SVD`).

**The experiment** (`tools/jv_probe.py`, one patch, once). The XV edit buffer
(`1F 00 00 00`, 948 bytes) was read as a snapshot. Patch 1 of a JV-1080
soundset -- five DT1 frames, Common 72 bytes and four Tones of 129 -- was
re-addressed from the JV user area (`11 00 xx 00`) to the JV-1080's
**temporary patch** (`03 00 xx 00`, JV-1080 Owner's Manual p. 150) with
checksums recomputed, keeping model `6A`, and sent 100 ms apart. No frame
addressed the JV user area, so no stored memory could be hit. The builder was
first checked against the manual's own worked example (p. 150, checksum 51H).

**What happened.**

- The XV edit buffer changed: 87 of 948 bytes differ from the snapshot.
- Its name field equals the JV patch's, and **all 948 bytes equal entry 1 of the
  vendor's `.xvl` for the same patch, with zero differing bytes.** So the unit
  converts a JV-1080 patch into an XV-2020 patch by itself, and the vendor's
  `.xvl` is that conversion.
- The snapshot was loaded back and read back equal; a full 196-slot capture at
  100 ms afterwards matched the verified backup on every slot, 0 failed.

**What it establishes.** Model-`6A` DT1 to `03 00 xx 00` is accepted by the
XV-2020 and converted in the temporary patch area. The conversion includes the
effects (the XV's separate MFX, Chorus and Reverb blocks came out equal to the
vendor's). The edit buffer is bounded storage, so this is not a fence
operation.

**What it does not establish.**

- One patch, once. Whether *every* JV patch converts, including ones that use
  SR-JV80 expansion waves, is untested. A patch that depends on a board the
  unit lacks may convert but sound wrong; the bytes would still verify.
- Nothing about JV rhythm sets or performances. Their JV addresses (`02 09 00
  00`, `02 00 00 00`) are different areas, and the XV-2020 publishes no
  temporary area for either kind (§17), so they are not attempted.
- Six frames arrived from the unit after the send, the first an `RQ1`-shaped
  message for `1F 00 00 00` and the rest our own JV frames. The likeliest
  reading is that the input port echoes our own output, but it was not
  isolated and is not relied on.
- Whether a *stored* slot can be written the same way (JV user-area
  addresses) was deliberately not tried: that would write user memory.

## §20 — Importing JV-1080 patches through the unit (2026-12-13)

**Basis.** §19 proved the conversion itself: sending the five DT1 frames
of one JV-1080 patch (model ID `6A`, re-addressed to the JV-1080 temporary
patch at `03 00 xx 00`) made the XV-2020 convert it, and reading the XV
temporary patch (`1F 00 00 00`, 948 bytes) gave bytes identical to the
vendor's own `.xvl` conversion of the same patch. This section records
how that one-off probe becomes a feature, as implemented on
`feature/jv-import`. Subsequent hardware checks at 100 ms matched 128
DonSolaris patches against their companion library and 38 Headwall
patches against its BestOf library, byte for byte. The Headwall comparison
used a separate probe, not the CLI. The buffer read back restored.

Headwall's 74-byte Common matches a JV-2080-compatible layout. Its final
two bytes must be preserved: trimming them changed the converted result.
The model ID alone does not distinguish the source instrument. A third-party
JV-2080 parameter map describes offsets 72 and 73 as clock source and patch
category; this attribution has not been checked against the original manual:
https://github.com/tgoelles/jv2080-max-for-live/blob/main/device/jv2080_params.js

**`xv/jv.py` (pure).** JV DT1 recognition: model `6A`, one byte (JV-1080
Owner's Manual p. 149). Patch assembly accepts only the JV user patch
area (`11 nn 00 00`) and the patch-mode temporary area (`03 00 00 00`) —
Common 72 or 74 bytes at `00 00`, Tones 129 bytes at `10 00`, `12 00`, `14 00`
and `16 00` (OM pp. 150-153). Other JV areas (performances `10 00-1F`,
rhythm sets `10 40/41`, system `00`) are counted, not assembled.
`conversion_frames()` re-addresses a patch to exactly five allowlisted
addresses — `03 00 00 00`, `03 00 10 00`, `03 00 12 00`, `03 00 14 00`,
`03 00 16 00` — and refuses anything else before a byte could be sent,
because a DT1 to `11 nn` would overwrite the XV's stored user memory.
The manual's worked example (OM p. 150: `F0 41 10 6A 12 01 00 00 28 06 51
F7`, checksum `51H`) is a unit test. Tones whose Wave Group (tone byte
`01`, OM p. 152) is not INT are flagged: they may convert, but may sound
different on an XV-2020 without that PCM card or expansion.

**`xv/importer.py`.** A JV file still imports nothing offline. Its
report instead says how many patches are convertible through a
connected unit and how many performances and rhythm sets are not.

**`XvBridge.convert_jv_patch()`.** Sends the five frames with at least
0.1 s between them, waits a settle of 0.5 s — a guess copied from the
§19 probe, not a measurement — and reads `1F 00 00 00` back. Reads
filter by XV model and address, so the JV echo seen in §19 (6
unsolicited messages) cannot satisfy a read. This is a third bounded
write to the edit buffer, besides the preview and the multi-mode part
parameters; nothing stored is addressed.

**`xv/jvconvert.py`.** Snapshots the edit buffer first: a failed
snapshot means nothing is sent. Per patch it converts and checks that
the converted name equals the JV name — a mismatch is that patch
failed. A timeout stops the sweep (the §15 stall: a silent unit is not
pushed further), and a cancel is honoured between patches. The snapshot
is always restored in `finally` and verified by reading back, with a
failed restore reported separately. Default pace 0.1 s — the only pace
proven on this unit (20 ms wedged it, §15).

**CLI.** `rxvcli db-jv-import FILE... --yes [--gap S]` is a separate
command so that `db-import` keeps never opening a port. Without `--yes`
it states what would be sent and exits 2. Stored records carry
`source_kind` "jv", the JV slot, and the label "JV USER" or "JV TEMP"
for the source area; flagged patches get a note.

**TUI.** The library's `I` on a JV file offers conversion only when a
unit is connected and the write gate (`w`) is armed, after a confirm,
with the capture progress modal. Results are staged through the normal
duplicate policy.

**Still unestablished.**

- A full Headwall CLI conversion using the updated parser, followed by
  a 196-slot capture compared with the verified backup.
- How flagged non-INT patches sound — the bytes can verify while the
  sound differs (§19).
- JV performances and rhythm sets: not converted, refused by name.
- Whether the 0.5 s settle can be shorter.

## §21 — Loading records into the user banks (2026-12-14)

**What this is.** A batch load: stored patch and rhythm records are
written into the `USER` or `R-USER` bank slots, taken from library
records (`--id N`) or file records (`--file PATH` plus `--record N`),
mapped by `--whole` or `--map SRC:DST`. It is modelled on the import
flow of the sibling project tg500ed. Performances are not written by
it at all; `perf-store` and `perf-restore` remain the only `P-USER`
writers.

**Where it sits.** `rxvcli db-load` is a new command; `rxvcli
db-undo-load BACKUP --yes` is the way back, writing only the slots a
load run changed (the run records them in a `<backup>.changed.json`
file beside the backup).

**The command.** `rxvcli db-load (--file PATH [--record N ...] | --id N ...) --bank USER|R-USER (--whole | --map SRC:DST ...) --yes [--gap SECONDS] [--backup PATH] [--db PATH]`

- Without `--yes` it prints the full plan -- one line per destination
  slot, naming the record going in and the name it will replace -- and
  exits 2 having sent nothing.
- Refusals, before anything is sent: a bank that is not `USER` or
  `R-USER`; a patch aimed at `R-USER` or a rhythm set at `USER`; two
  records aimed at one slot; a slot outside the bank; a record of the
  wrong width.
- It takes a full backup of only the bank being written -- the 128
  `USER` slots for a `USER` load, the 4 `R-USER` slots for an `R-USER`
  load -- to its own file before the first write, and refuses if that
  backup is incomplete. (`db-restore` is unchanged: it still backs up
  all three user banks.)
- After that backup, the fence's names are checked against what the
  backup holds, per slot; a slot that changed since the names were
  read stops the load before anything is written.
- Each destination is verified by reading every block back; a block
  that does not match is reported, not claimed as written.
- Records identical to what a slot already holds are skipped, and said
  to be identical. That state can only be known with bodies rather
  than names, so it is decided after the backup, in the worker.
- The default pace is 0.1 s per message (`--gap`), the only pace proven
  on the maintainer's unit.
- Exit codes: 0 complete, 1 partial or a block that did not verify, 2
  usage, 130 interrupt. An interrupt mid-record reports that the slot
  may be partially written, and names the backup.

**The TUI.** The library screen's `i` (send) hands the rows on screen
to the load flow instead of refusing; a second binding on the same
screen loads a file directly, without importing it into the library
first. Pressing `i`/`o` reads names only for the destination bank --
one request per slot (128 for `USER`, 4 for `R-USER`), the same read
the startup name read uses -- before the mapping screen opens. Both
open the same mapping screen: one row per source record
with `#`, name, target slot, state (`free`/`overwrites`/`identical`/
`refused`) and what the target currently holds; `space` assigns,
digits then `enter` type a slot, `u` unassigns, `A` assigns all,
`ctrl+s` accepts. Then a separate fence screen lists every slot that
will be overwritten, with the name it holds; `a` arms, `w` fires,
and moving the cursor or pressing any other key disarms. After the
backup the fence's names are checked against what the backup holds,
per slot, and a slot that changed since the names were read stops the
load before anything is written. A slot's `identical` state can only
be known with bodies, so it is decided after the backup, in the
worker: the fence therefore may list a slot that is then skipped as
identical, never fewer slots than will be written. The write
runs in a worker that does MIDI only, with the progress modal and
`Esc` cancelling after the record in flight; the run ends with a
report modal naming what was written, what did not verify, the backup
path and the undo command.

**The fence wording (proposal for CLAUDE.md).** "The third fenced
user-memory write is a batch load: `rxvcli db-load`, its TUI
mapping-and-fence flow, and `db-undo-load` for the way back. All of
them take a full backup of the bank they write first, name every
destination they overwrite by its current name, verify every block by
read-back, and are never one keystroke from the browser. Adding a
fourth remains a decision to make deliberately."

**Still unestablished.**

- The feature has not been run against the hardware.
- A capture of the bank written after a load-and-undo cycle is still
  to be compared with the verified backup.
- The "identical" check compares bytes only, so a record that differs
  only in a name field is a write, not a skip.

**Addendum 2026-12-14: read cost.** The TUI load used to read the
whole destination bank before showing the mapping screen -- for a
patch, 9 requests per slot, 1,152 for `USER` -- and then took a full
backup of all three user banks (`USER` 1,152 requests, `R-USER` 368,
`P-USER` about 2,300). At the 0.1 s pace that is roughly two minutes
plus roughly six minutes. Those are estimates -- request count times
the gap, not measured -- and are labelled as such here and in
`docs/LIBRARY.md`.

Now pressing `i`/`o` reads names only for the destination bank: one
request per slot (`USER` 128, `R-USER` 4), the same read the startup
name read uses. A slot's `identical` state -- the new record is
byte-for-byte what the slot holds -- can only be known with bodies, so
it is decided after the backup, in the worker: the fence therefore
may list a slot that is then skipped as identical, never fewer slots
than will be written. The backup covers only the bank being written
(a `USER` load backs up the 128 `USER` slots; an `R-USER` load the 4
`R-USER` slots); `db-undo-load` backs up only the bank its record
names, and still reads older three-bank backups. `db-restore` is
unchanged and still backs up all three banks. After the backup the
fence's names are checked against what the backup holds, per slot; a
slot that changed since the names were read stops the load before
anything is written.

The rationale is the fence rule itself, restated for a load: the
**destination** is read in full and saved first. The destination of a
load is the bank written, so `P-USER`'s performances do not belong in
a patch load's backup. The 0.1 s gap is unchanged -- 20 ms wedged the
unit (§15), and the true minimum is unmeasured (TODO 16). The hardware
timing of the names read and the narrower backup is not yet measured
on the unit (TODO 21).
