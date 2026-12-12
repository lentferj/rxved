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

"""Invented bytes for the sysex-library tests.

Everything here is made up: names are the caller's own invented
strings (``"Invented"`` by default) and every other byte is a fixed
deterministic pattern, seven-bit by construction. No manufacturer's
patch, rhythm or performance names appear, per CLAUDE.md -- and the
pattern is deliberately bland, because a fixture that looks like a
real dump teaches the tests to expect one.
"""

from __future__ import annotations

from xv import messages
from xv.layouts import KINDS, LAYOUTS, Block

__all__ = [
    "block_for",
    "dt1_frame",
    "frames_for_record",
    "record_for",
]


def _layout(kind: str, wanted_label: str | None = None) -> tuple[Block, ...]:
    layout = LAYOUTS.get(kind)
    if layout is None:
        known = ", ".join(KINDS)
        raise ValueError(f"unknown record kind {kind!r}; known kinds: {known}")
    if wanted_label is not None and all(
        block.label != wanted_label for block in layout.blocks
    ):
        labels = ", ".join(block.label for block in layout.blocks)
        raise ValueError(
            f"kind {kind!r} has no block {wanted_label!r}; blocks: {labels}"
        )
    return layout.blocks


def _pattern(seed: int, block_index: int, size: int) -> bytes:
    return bytes(
        ((seed % 128) + block_index * 31 + offset * 7) % 128 for offset in range(size)
    )


def block_for(kind: str, label: str, *, name: str = "Invented", seed: int = 0) -> bytes:
    """One invented block, exact size and seven-bit throughout.

    The Common block (the first block of every kind) carries ``name``
    in its first twelve bytes, space-padded the way the instrument
    pads them; every other byte is the fixed pattern for ``seed``.
    """
    blocks = _layout(kind, label)
    for index, block in enumerate(blocks):
        if block.label == label:
            break
    else:  # pragma: no cover -- _layout already refused the label
        raise ValueError(f"kind {kind!r} has no block {label!r}")
    data = bytearray(_pattern(seed, index, block.size))
    if index == 0:
        data[: messages.PATCH_NAME_LEN] = messages.encode_name(
            name, messages.PATCH_NAME_LEN
        )
    return bytes(data)


def record_for(
    kind: str,
    name: str = "Invented",
    seed: int = 0,
    *,
    overrides: dict[str, bytes] | None = None,
) -> bytes:
    """One invented record: the layout's blocks concatenated in order.

    ``overrides`` replaces whole blocks by label, and is refused
    unless each replacement is that block's exact size and seven-bit
    -- the point of the fixture is bytes the library should accept.
    """
    blocks = _layout(kind)
    chosen: dict[str, bytes] = {}
    for label, data in (overrides or {}).items():
        block = next(item for item in blocks if item.label == label)
        candidate = bytes(data)
        if len(candidate) != block.size:
            raise ValueError(
                f"override for {kind} {label} is {len(candidate)} bytes, "
                f"expected {block.size}"
            )
        if any(byte & 0x80 for byte in candidate):
            raise ValueError(f"override for {kind} {label} is not seven-bit")
        chosen[label] = candidate
    return b"".join(
        chosen.get(block.label, block_for(kind, block.label, name=name, seed=seed))
        for block in blocks
    )


def dt1_frame(
    base: tuple[int, int, int, int],
    data: bytes,
    *,
    device: int = 0x10,
    model: tuple[int, int] = (0, 0x10),
    command: int = messages.CMD_DT1,
) -> bytes:
    """One invented DT1 frame, checksum included, seven-bit checked."""
    payload_data = [int(byte) for byte in data]
    for byte in payload_data:
        if not 0 <= byte <= 0x7F:
            raise ValueError(f"data byte {byte} is outside the 7-bit range")
    payload = list(messages.pack_address(base)) + payload_data
    return (
        bytes(
            (
                messages.SYSEX_START,
                messages.ROLAND_ID,
                device,
                model[0],
                model[1],
                command,
            )
        )
        + bytes(payload)
        + bytes((messages.checksum(payload), messages.SYSEX_END))
    )


def frames_for_record(
    kind: str,
    base: tuple[int, int, int, int],
    *,
    name: str = "Invented",
    seed: int = 0,
    device: int = 0x10,
) -> list[bytes]:
    """The DT1 frames of one invented record at record base ``base``."""
    blocks = _layout(kind)
    frames: list[bytes] = []
    for block in blocks:
        address = messages.address_add(base, block.offset)
        frames.append(
            dt1_frame(
                address,
                block_for(kind, block.label, name=name, seed=seed),
                device=device,
            )
        )
    return frames
