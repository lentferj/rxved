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

"""The codec against the store: names, digests, tiers and validation."""

import hashlib

import pytest
from vinsynlib import devchecks
from vinsynlib.syxdb import full_digest, sound_digest, tier

from rxved_fixtures import record_for
from xv import layouts, syxdb
from xv.codec import XvCodec

CODEC = XvCodec()


def changed(record: bytes, offset: int) -> bytes:
    """One byte changed, still seven-bit."""
    data = bytearray(record)
    data[offset] = (data[offset] + 1) % 128
    return bytes(data)


class TestName:
    def test_name_keeps_its_padding(self):
        record = record_for("patch", name="Ab")
        name = CODEC.name(record, "patch")
        assert name == "Ab          "
        assert len(name) == 12

    def test_leading_spaces_survive(self):
        record = record_for("patch", name="  Ab")
        assert CODEC.name(record, "patch") == "  Ab        "

    def test_every_kind_names_from_byte_zero(self):
        for kind in layouts.KINDS:
            assert CODEC.name(record_for(kind, name="Kind"), kind) == ("Kind        ")

    def test_out_of_range_name_bytes_become_dots(self):
        record = bytearray(record_for("patch", name="Ab"))
        record[1] = 0x07
        assert CODEC.name(bytes(record), "patch")[:2] == "A."


class TestDigests:
    def test_rename_changes_full_digest_not_sound_digest(self):
        first = record_for("patch", name="First")
        second = record_for("patch", name="Second")
        assert full_digest(first) != full_digest(second)
        assert sound_digest(first, "patch", CODEC) == sound_digest(
            second, "patch", CODEC
        )

    def test_golden_digests_computed_with_hashlib(self):
        record = record_for("patch")
        # Golden SHA-256 values, written as integers so the test is not a
        # second implementation of the digest: compare the raw digest.
        expected_full = (
            (0x992F6A18F1B82FF2 << 192)
            | (0x29F81BF12BC6D24A << 128)
            | (0xE617456875C7D538 << 64)
            | 0x01C8C95C2FE7A14D
        )
        assert hashlib.sha256(record).digest() == expected_full.to_bytes(32, "big")
        assert full_digest(record) == hashlib.sha256(record).hexdigest()
        masked = bytearray(record)
        for index in list(range(0, 12)) + list(range(79, 359)):
            masked[index] = 0
        expected_sound = (
            (0x1EFB287E23756398 << 192)
            | (0x4926D128BA59AB46 << 128)
            | (0xFC0BB1E697C28F6E << 64)
            | 0xE7C99328DC1F6DE6
        )
        assert hashlib.sha256(bytes(masked)).digest() == expected_sound.to_bytes(
            32, "big"
        )
        assert (
            sound_digest(record, "patch", CODEC)
            == hashlib.sha256(bytes(masked)).hexdigest()
        )

    def test_fx_only_change_tiers_fx_only(self):
        record = record_for("patch")
        fx_changed = changed(record, 79)  # first MFX byte
        assert sound_digest(record, "patch", CODEC) == sound_digest(
            fx_changed, "patch", CODEC
        )
        assert tier(record, fx_changed, CODEC, kind="patch") == "fx-only"

    def test_tone_change_is_a_different_sound(self):
        record = record_for("patch")
        # Byte 400 is inside Tone 1 (79 + 145 + 52 + 83 + 41 = 400).
        tone_changed = changed(record, 400)
        assert sound_digest(record, "patch", CODEC) != sound_digest(
            tone_changed, "patch", CODEC
        )
        with pytest.raises(ValueError, match="sounds differ"):
            tier(record, tone_changed, CODEC, kind="patch")

    def test_identical_records_tier_full(self):
        record = record_for("rhythm", seed=3)
        assert tier(record, record, CODEC, kind="rhythm") == "full"

    def test_fx_bytes_are_the_effect_blocks(self):
        record = record_for("patch", seed=2)
        assert CODEC.fx_bytes(record, "patch") == record[79:359]
        rhythm = record_for("rhythm", seed=2)
        assert CODEC.fx_bytes(rhythm, "rhythm") == rhythm[18:298]
        perf = record_for("performance", seed=2)
        assert CODEC.fx_bytes(perf, "performance") == perf[53:333]

    def test_no_extra_tier(self):
        for kind in layouts.KINDS:
            assert CODEC.extra_mask(kind) is None
            assert CODEC.extra_mask_for(record_for(kind), kind) is None

    def test_check_codec_is_clean(self):
        assert devchecks.check_codec(CODEC) == []


class TestValidation:
    def test_high_bit_rejected_even_with_a_supplied_name(self):
        record = bytearray(record_for("patch"))
        record[100] = 0x80
        store = syxdb.store(":memory:")
        try:
            with pytest.raises(ValueError):
                store.insert_record(bytes(record), kind="patch", name="Named")
        finally:
            store.close()

    def test_every_digest_path_validates(self):
        record = bytearray(record_for("patch"))
        record[500] = 0xFF
        with pytest.raises(ValueError):
            CODEC.name(bytes(record), "patch")
        with pytest.raises(ValueError):
            CODEC.sound_mask_for(bytes(record), "patch")
        with pytest.raises(ValueError):
            CODEC.fx_bytes(bytes(record), "patch")
        with pytest.raises(ValueError):
            sound_digest(bytes(record), "patch", CODEC)

    def test_wrong_width_and_unknown_kind_rejected(self):
        with pytest.raises(ValueError):
            CODEC.name(record_for("patch")[:-1], "patch")
        with pytest.raises(ValueError):
            CODEC.sound_mask_for(record_for("patch"), "nope")
        with pytest.raises(ValueError):
            CODEC.fx_bytes(record_for("patch"), "nope")
        with pytest.raises(ValueError):
            CODEC.sound_mask("nope")


class TestStore:
    def test_memory_round_trip(self):
        store = syxdb.store(":memory:")
        try:
            record = record_for("patch", name="Stored")
            record_id = store.insert_record(
                record,
                kind="patch",
                source_kind="test",
                source_slot=9,
                source_label="USER",
            )
            row = store.get(record_id)
            assert row.record == record
            assert row.name == "Stored"
            assert row.source_slot == 9
            assert row.source_label == "USER"
            assert row.full_digest == full_digest(record)
        finally:
            store.close()

    def test_reopen_round_trip(self, tmp_path):
        path = str(tmp_path / "library.db")
        record = record_for("performance", name="Kept", seed=4)
        store = syxdb.store(path)
        record_id = store.insert_record(record, kind="performance", source_slot=None)
        store.close()

        reopened = syxdb.store(path)
        try:
            row = reopened.get(record_id)
            assert row.record == record
            assert row.kind == "performance"
            assert row.name == "Kept"
            assert reopened.count() == 1
        finally:
            reopened.close()

    def test_path_refusals(self):
        with pytest.raises(ValueError):
            syxdb.store(b"/tmp/library.db")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            syxdb.store("")

    def test_binding(self):
        assert syxdb.APP_NAME == "rxved"
        bound = syxdb.bind()
        assert bound.app_name == "rxved"
        assert bound.codec is syxdb.CODEC
        assert syxdb.default_path() == bound.default_path()
        assert syxdb.default_path().endswith("sysex-library.db")
        assert set(syxdb.CODEC.kinds) == set(layouts.KINDS)
        for kind, spec in syxdb.CODEC.kinds.items():
            assert spec.name == kind
            assert spec.record_bytes == layouts.LAYOUTS[kind].total
