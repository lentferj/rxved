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

"""convert_jv_patch on the real bridge, against fake ports.

On invented bytes only: a fake out-port records every send and answers
each XV RQ1 with the block of an invented 948-byte patch, queued on a
fake in-port -- the same shape as the fake in test_bridge_records.py,
but through the real send/receive path rather than around it.
"""

from collections import deque

import pytest

from rxved_fixtures import jv_patch_frames, record_for
from xv import bridge as b
from xv import jv
from xv import layouts
from xv import messages as m
from xv import records


class RecordingLock:
    def __init__(self, events=None):
        self.enters = 0
        self.exits = 0
        self._events = events

    def __enter__(self):
        self.enters += 1
        if self._events is not None:
            self._events.append(("lock-enter", None))
        return self

    def __exit__(self, *exc):
        self.exits += 1
        if self._events is not None:
            self._events.append(("lock-exit", None))
        return False


class FakeIn:
    """A queue shaped like the tuple rtmidi's get_message returns."""

    def __init__(self):
        self.queue = deque()

    def get_message(self):
        if self.queue:
            return self.queue.popleft()
        return None

    def enqueue(self, frame):
        self.queue.append((bytes(frame), 0.0))


class FakeOut:
    """Record sends; answer each temporary-patch RQ1 from ``body``.

    ``echo_frames`` are queued ahead of every DT1 reply, as a MIDI-thru
    echo of the JV frames would be -- after the request's drain, so the
    read itself has to skip them.
    """

    def __init__(self, inbox, body, *, events=None, echo_frames=()):
        self._inbox = inbox
        self._events = events
        self._echo_frames = tuple(echo_frames)
        self.sent = []
        self._by_address = {}
        offset = 0
        base = m.temporary_patch_address()
        for block in layouts.LAYOUTS["patch"].blocks:
            address = m.address_add(base, block.offset)
            self._by_address[tuple(address)] = body[offset : offset + block.size]
            offset += block.size
        if offset != len(body):
            raise ValueError(f"fake body is {len(body)} bytes, blocks total {offset}")

    def send_message(self, message):
        frame = bytes(message)
        self.sent.append(frame)
        if self._events is not None:
            self._events.append(("send", frame))
        if not self._is_xv_rq1(frame):
            return
        for echo in self._echo_frames:
            self._inbox.enqueue(echo)
        address = tuple(frame[6:10])
        self._inbox.enqueue(m.dt1(address, self._by_address[address], device=0x10))

    @staticmethod
    def _is_xv_rq1(frame):
        return (
            len(frame) >= 10
            and frame[0] == m.SYSEX_START
            and tuple(frame[3:5]) == m.MODEL_ID
            and frame[5] == m.CMD_RQ1
        )


class FakeBridge(b.XvBridge):
    def __init__(self, body, *, events=None, echo_frames=()):
        self._inbox = FakeIn()
        self._outbox = FakeOut(
            self._inbox, body, events=events, echo_frames=echo_frames
        )
        super().__init__(self._outbox, self._inbox, device_id=0x10)


def _patch():
    frames = jv_patch_frames((0x11, 0, 0, 0), "Quartz Kettle")
    result = jv.assemble(
        [
            records.FrameInput(frame=f, location=f"frame {i}", ordinal=i)
            for i, f in enumerate(frames, 1)
        ]
    )
    assert result.issues == ()
    assert len(result.patches) == 1
    return result.patches[0]


def _body():
    body = record_for("patch", "Quartz Kettle", seed=3)
    assert len(body) == 948
    return body


def _install_sleep_recorder(monkeypatch, events=None):
    sleeps = []

    def record(seconds):
        sleeps.append(seconds)
        if events is not None:
            events.append(("sleep", seconds))

    monkeypatch.setattr(b.time, "sleep", record)
    return sleeps


def test_sends_five_jv_frames_then_reads_temporary_patch(monkeypatch):
    _install_sleep_recorder(monkeypatch)
    body = _body()
    bridge = FakeBridge(body)
    patch = _patch()
    expected_frames = jv.conversion_frames(patch, device=bridge.device_id)

    result = bridge.convert_jv_patch(patch)

    assert result == body
    assert len(result) == 948
    sent = bridge._outbox.sent
    assert sent[:5] == list(expected_frames)
    assert [tuple(frame[5:9]) for frame in sent[:5]] == list(jv.CONVERSION_ADDRESSES)
    assert all(frame[5] != 0x11 for frame in sent[:5])
    rq1s = sent[5:]
    blocks = layouts.LAYOUTS["patch"].blocks
    assert len(rq1s) == len(blocks)
    base = m.temporary_patch_address()
    assert tuple(base) == (0x1F, 0, 0, 0)
    for frame, block in zip(rq1s, blocks, strict=True):
        assert tuple(frame[3:5]) == m.MODEL_ID
        assert frame[5] == m.CMD_RQ1
        assert tuple(frame[6:10]) == tuple(m.address_add(base, block.offset))


def test_pacing_sleeps_before_first_rq1(monkeypatch):
    events = []
    _install_sleep_recorder(monkeypatch, events)
    bridge = FakeBridge(_body(), events=events)

    bridge.convert_jv_patch(_patch())

    sleeps_before_rq1 = []
    for kind, value in events:
        if kind == "send" and tuple(value[3:5]) == m.MODEL_ID:
            assert value[5] == m.CMD_RQ1
            break
        if kind == "sleep":
            sleeps_before_rq1.append(value)
    assert sleeps_before_rq1 == [0.1] * 5 + [0.5]
    assert bridge.JV_FRAME_GAP == 0.1
    assert bridge.JV_SETTLE == 0.5


def test_jv_echo_before_replies_does_not_break_read(monkeypatch):
    _install_sleep_recorder(monkeypatch)
    body = _body()
    patch = _patch()
    echo_frames = jv.conversion_frames(patch, device=0x10)
    bridge = FakeBridge(body, echo_frames=echo_frames)

    result = bridge.convert_jv_patch(patch)

    assert result == body


def test_check_conversion_frames_failure_sends_nothing(monkeypatch):
    _install_sleep_recorder(monkeypatch)
    bridge = FakeBridge(_body())

    def refuse(frames):
        raise ValueError("refused by test double")

    monkeypatch.setattr(jv, "check_conversion_frames", refuse)
    with pytest.raises(ValueError, match="refused by test double"):
        bridge.convert_jv_patch(_patch())
    assert bridge._outbox.sent == []


def test_lock_is_entered_around_the_sends(monkeypatch):
    events = []
    _install_sleep_recorder(monkeypatch, events)
    body = _body()
    bridge = FakeBridge(body, events=events)
    lock = RecordingLock(events)

    result = bridge.convert_jv_patch(_patch(), lock=lock)

    assert result == body
    assert lock.enters >= 1
    assert lock.exits == lock.enters
    enter_index = next(
        index for index, (kind, _) in enumerate(events) if kind == "lock-enter"
    )
    exit_index = next(
        index
        for index in range(enter_index + 1, len(events))
        if events[index][0] == "lock-exit"
    )
    jv_send_indices = [
        index
        for index, (kind, value) in enumerate(events)
        if kind == "send" and value[3] == jv.JV_MODEL
    ]
    assert len(jv_send_indices) == 5
    assert all(enter_index < index < exit_index for index in jv_send_indices)
