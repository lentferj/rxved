# ruff: noqa: S101
"""C1: does the XV-2020 accept a JV-1080 patch at the JV temporary address?

Throwaway; not part of rxved. Usage:
    c1.py PORT JV_SYX XVL BASELINE_DB [--send]

Without --send nothing touches the unit: frames are built and self-checked.
With --send: snapshot the XV edit buffer, send ONE JV patch (5 frames) to the
JV-1080 *temporary* patch (03 00 xx 00, JV-1080 OM p. 150), 100 ms apart, read
the XV edit buffer back, restore the snapshot, verify. Prints booleans and
byte offsets only, never patch names.
"""

from __future__ import annotations

import sys
import time

from vinsynlib import sysex

from xv import importer, messages as m
from xv import syxdb as libdb

PORT, JV_SYX, XVL, BASELINE = sys.argv[1:5]
SEND = "--send" in sys.argv

JV_MODEL = 0x6A
JV_TEMP_PATCH = 0x03  # JV-1080 OM p. 150: "03 00 00 00  Patch mode temporary patch"
JV_USER_PATCH = 0x11  # "11 00 00 00  User patch USER:001" -- never sent here


def jv_frame(address, data, device=0x10) -> bytes:
    payload = list(address) + list(data)
    return bytes(
        (0xF0, 0x41, device, JV_MODEL, 0x12, *payload, m.checksum(payload), 0xF7)
    )


# Self-check against the manual's own worked example (OM p. 150):
#   F0 41 10 6A 12 01 00 00 28 06 51 F7   (checksum 51H)
example = jv_frame((0x01, 0x00, 0x00, 0x28), (0x06,))
assert example == bytes.fromhex("f041106a1201000028065 1f7".replace(" ", "")), (
    example.hex()
)
print("frame builder matches the JV-1080 manual's worked example")

with open(JV_SYX, "rb") as handle:
    data = handle.read()
frames = [f.data for f in sysex.split_frames_resync(data).frames]
first = [f for f in frames if f[6] == 0x00 and f[5] == JV_USER_PATCH][:5]
assert len(first) == 5, len(first)
sizes = [len(f) - 11 for f in first]
assert sizes == [72, 129, 129, 129, 129], sizes
print(
    "patch 1 of the file: 5 frames, data sizes",
    sizes,
    "(Common 72, Tones 129: OM pp. 152-153)",
)

test = []
for f in first:
    assert f[3] == JV_MODEL and f[4] == 0x12 and f[5] == JV_USER_PATCH
    address = (JV_TEMP_PATCH, f[6], f[7], f[8])
    test.append(jv_frame(address, f[9:-2], device=f[2]))
for f in test:
    assert m.checksum(list(f[5:-2])) == f[-2]
print("test frames:", [" ".join(f"{b:02X}" for b in f[5:9]) for f in test])
assert all(f[5] == JV_TEMP_PATCH for f in test) and not any(
    f[5] == JV_USER_PATCH for f in test
)
print("no frame addresses the JV user area")

xvl = importer.read_import(XVL)
reference = xvl.records[0].body
print("reference: entry 1 of the vendor's .xvl,", len(reference), "bytes")

if not SEND:
    print("dry run; nothing sent")
    sys.exit(0)

from xv import bridge as b  # noqa: E402

device = b.XvBridge.standard(PORT, device_id=17)
device.pace(0.1)
ok = True
try:
    snapshot = bytes(
        device.read_record("patch", m.temporary_patch_address(), timeout=5)
    )
    print("snapshot of the XV edit buffer:", len(snapshot), "bytes")
    device._drain()
    for index, frame in enumerate(test, start=1):
        device._send(frame)
        time.sleep(0.1)
        print("sent JV frame", index, "of 5")
    time.sleep(0.5)
    # Anything the unit sent back (an error, an echo) is evidence too.
    replies = []
    while True:
        message = device._in.get_message()
        if message is None:
            break
        replies.append(bytes(message[0]))
    print(
        "unsolicited replies after the send:",
        len(replies),
        [r[:8].hex(" ") for r in replies[:3]],
    )

    after = bytes(device.read_record("patch", m.temporary_patch_address(), timeout=5))
    changed = after != snapshot
    print("edit buffer changed by the JV frames:", changed)
    if changed:
        diff = [i for i in range(len(after)) if after[i] != snapshot[i]]
        print("  bytes differing from the snapshot:", len(diff))
        print("  name field equals the reference's:", after[:12] == reference[:12])
        print("  equals the vendor's .xvl entry 1 in full:", after == reference)
        refdiff = [i for i in range(len(after)) if after[i] != reference[i]]
        print("  bytes differing from the vendor's entry:", len(refdiff), refdiff[:20])
finally:
    try:
        mismatched = device.load_temporary_patch(snapshot)
        back = bytes(
            device.read_record("patch", m.temporary_patch_address(), timeout=5)
        )
        print("snapshot restored; mismatched blocks:", mismatched or "none")
        print("edit buffer equals the snapshot again:", back == snapshot)
        ok &= back == snapshot
    except Exception as exc:  # noqa: BLE001 - report whatever happened
        print("RESTORE FAILED:", type(exc).__name__, exc)
        ok = False
    device.close()

# Stored memory untouched? Full paced capture compared with the verified backup.
from xv import capture as cap  # noqa: E402

device = b.XvBridge.standard(PORT, device_id=17)
device.pace(0.1)
try:
    outcome = cap.capture(device, cap.selection(cap.CAPTURABLE_BANKS))
finally:
    device.close()
store = libdb.store(BASELINE)
try:
    base = {
        (str(r.source_label), int(r.source_slot or 0)): bytes(r.record)
        for r in store.list_records()
    }
finally:
    store.close()
now = {(c.slot.bank_id, c.slot.number): c.body for c in outcome.records}
differs = sorted(k for k in base if base[k] != now.get(k))
print(
    "final capture:",
    len(now),
    "slots read,",
    len(outcome.failures),
    "failed;",
    "slots differing from the baseline:",
    differs or "none",
)
ok &= not differs and not outcome.failures and len(now) == len(base)
print(
    "RESULT:", "stored memory unchanged, buffer restored" if ok else "CHECK THE ABOVE"
)
sys.exit(0 if ok else 1)
