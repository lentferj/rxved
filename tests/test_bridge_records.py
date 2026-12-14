# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  rxved contributors
#
# This file is part of rxved.
#
# rxved is free software: you can redistribute it and/or modify it under the
# terms of the GNU General Public License as published by the Free Software
# Foundation, either version 2 of the License, or (at your option) any later
# version.

"""read_record on the real bridge and the demo bridge."""

import threading

import pytest

from rxved import demo as demo_mod
from xv import bridge as b
from xv import layouts
from xv import messages as m


class CountingLock:
    def __init__(self) -> None:
        self.enters = 0
        self.exits = 0

    def __enter__(self):
        self.enters += 1
        return self

    def __exit__(self, *exc):
        self.exits += 1
        return False


class FakeBridge(b.XvBridge):
    def __init__(self, *, short=None, checksum=None):
        self._requests = []
        self._sent = []
        self._written = {}
        self.device_id = m.DEFAULT_DEVICE_ID
        self.short = set(short or ())
        self.checksum = set(checksum or ())

    def _send(self, frame):
        frame = bytes(frame)
        self._sent.append(frame)
        parsed = m.parse_dt1(frame)
        if parsed is not None:
            self._written[tuple(parsed.address)] = bytes(parsed.data)

    def request(self, address, size, *, timeout=None):
        addr = tuple(address)
        self._requests.append((addr, size, timeout))
        if addr in self.checksum:
            raise m.XvChecksumError(
                "bad checksum at " + ".".join(f"{x:02X}" for x in addr)
            )
        if addr in self.short:
            return bytes(size - 1 if size > 0 else 0)
        if addr in self._written:
            return bytes(self._written[addr][:size])
        seed = sum(addr) & 0x7F
        return bytes((seed + i) & 0x7F for i in range(size))


def _expected_for(blocks_with_addr):
    out = bytearray()
    for addr, size in blocks_with_addr:
        seed = sum(addr) & 0x7F
        out.extend((seed + i) & 0x7F for i in range(size))
    return bytes(out)


def _patch_body() -> bytes:
    total = layouts.LAYOUTS["patch"].total
    return bytes(i & 0x7F for i in range(total))


def test_xv_read_record_canonical_order_and_lock():
    bridge = FakeBridge()
    lock = CountingLock()
    base = (0x30, 0, 0, 0)
    kind = "patch"
    timeout = 1.25
    result = bridge.read_record(kind, base, timeout=timeout, lock=lock)

    layout = layouts.LAYOUTS[kind]
    expected_addrs = [m.address_add(base, block.offset) for block in layout.blocks]
    assert [r[0] for r in bridge._requests] == [tuple(a) for a in expected_addrs]
    assert [r[1] for r in bridge._requests] == [block.size for block in layout.blocks]
    assert all(r[2] == timeout for r in bridge._requests)
    expected_sizes = [block.size for block in layout.blocks]
    expected_pairs = [(tuple(a), sz) for a, sz in zip(expected_addrs, expected_sizes)]
    assert result == _expected_for(expected_pairs)
    assert lock.enters == len(layout.blocks)
    assert lock.exits == len(layout.blocks)


def test_xv_read_record_short_block_raises_device_error():
    base = (0x30, 0, 0, 0)
    kind = "patch"
    layout = layouts.LAYOUTS[kind]
    first_addr = m.address_add(base, layout.blocks[0].offset)
    bridge = FakeBridge(short={tuple(first_addr)})
    with pytest.raises(b.DeviceError):
        bridge.read_record(kind, base)


def test_xv_read_record_checksum_propagates():
    base = (0x30, 0, 0, 0)
    kind = "patch"
    layout = layouts.LAYOUTS[kind]
    first_addr = m.address_add(base, layout.blocks[0].offset)
    bridge = FakeBridge(checksum={tuple(first_addr)})
    with pytest.raises(m.XvChecksumError) as ei:
        bridge.read_record(kind, base)
    assert "bad checksum" in str(ei.value)


def test_xv_read_record_performance_matches_read_performance_blocks():
    base4 = (0x20, 0, 0, 0)
    base2 = (base4[0], base4[1])
    bridge = FakeBridge()
    record = bridge.read_record("performance", base4)
    blocks = bridge.read_performance_blocks(base2)
    from xv.params import PERFORMANCE_BLOCKS

    expected = b"".join(blocks[name] for name, _, _ in PERFORMANCE_BLOCKS)
    assert record == expected


def test_xv_read_record_unknown_kind_refused():
    bridge = FakeBridge()
    lock = CountingLock()
    with pytest.raises(ValueError):
        bridge.read_record("nope", (0x30, 0, 0, 0), lock=lock)
    assert bridge._requests == []
    assert lock.enters == 0


def test_xv_write_record_blocks_holds_lock_once_per_block():
    bridge = FakeBridge()
    lock = CountingLock()
    base = (0x30, 0, 0, 0)
    kind = "patch"
    body = _patch_body()
    result = bridge.write_record_blocks(kind, base, body, lock=lock)

    layout = layouts.LAYOUTS[kind]
    expected_addrs = [
        tuple(m.address_add(base, block.offset)) for block in layout.blocks
    ]
    assert lock.enters == len(layout.blocks)
    assert lock.exits == len(layout.blocks)
    assert len(bridge._sent) == len(layout.blocks)
    sent_addrs = []
    for frame in bridge._sent:
        parsed = m.parse_dt1(frame)
        assert parsed is not None
        sent_addrs.append(tuple(parsed.address))
    assert sent_addrs == expected_addrs
    assert [r[0] for r in bridge._requests] == expected_addrs
    assert result == []
    plain = FakeBridge()
    assert plain.write_record_blocks(kind, base, body) == result


def test_xv_write_record_blocks_without_lock_still_works():
    bridge = FakeBridge()
    base = (0x30, 0, 0, 0)
    kind = "patch"
    result = bridge.write_record_blocks(kind, base, _patch_body())

    layout = layouts.LAYOUTS[kind]
    expected_addrs = [
        tuple(m.address_add(base, block.offset)) for block in layout.blocks
    ]
    assert result == []
    assert len(bridge._sent) == len(layout.blocks)
    assert [r[0] for r in bridge._requests] == expected_addrs


def test_demo_read_record_deterministic_and_equal():
    base = (0x30, 0, 0, 0)
    a = demo_mod.DemoBridge().read_record("patch", base)
    b2 = demo_mod.DemoBridge().read_record("patch", base)
    assert a == b2


def test_demo_read_record_differs_past_name_for_two_slots():
    bridge = demo_mod.DemoBridge()
    r1 = bridge.read_record("patch", (0x30, 0, 0, 0))
    r2 = bridge.read_record("patch", (0x30, 1, 0, 0))
    assert r1[12:] != r2[12:]


def test_demo_read_record_records_calls():
    bridge = demo_mod.DemoBridge()
    base = (0x30, 2, 0, 0)
    bridge.read_record("patch", base)
    assert bridge.record_reads == [("patch", tuple(base))]


def test_demo_read_record_honours_lock():
    bridge = demo_mod.DemoBridge()
    lock = CountingLock()
    bridge.read_record("patch", (0x30, 0, 0, 0), lock=lock)
    assert lock.enters > 0
    assert lock.exits == lock.enters


def test_demo_read_record_no_select_or_write_side_effects():
    bridge = demo_mod.DemoBridge()
    before_selected = list(bridge.selected_log)
    before_raw = list(bridge.raw_log)
    before_edits = dict(bridge._part_edits)
    bridge.read_record("patch", (0x30, 0, 0, 0))
    assert bridge.selected_log == before_selected
    assert bridge.raw_log == before_raw
    assert bridge._part_edits == before_edits


def test_demo_read_record_unknown_kind_refused():
    bridge = demo_mod.DemoBridge()
    with pytest.raises(ValueError):
        bridge.read_record("nope", (0x30, 0, 0, 0))


def test_demo_performance_record_puts_a_name_in_the_common_block():
    bridge = demo_mod.DemoBridge()
    record = bridge.read_record("performance", (0x20, 0, 0, 0))
    name = record[:12].decode("ascii", errors="replace")
    assert any(char.isalpha() for char in name), name


def test_demo_write_record_blocks_honours_lock():
    bridge = demo_mod.DemoBridge()
    lock = CountingLock()
    base = (0x30, 0, 0, 0)
    body = _patch_body()
    assert bridge.write_record_blocks("patch", base, body, lock=lock) == []
    assert lock.enters == 1
    assert lock.exits == 1
    assert bridge.record_writes == [("patch", tuple(base))]
    assert bridge.read_record("patch", base) == body
