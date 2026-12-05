"""Tests for the mover module."""

from dimergio.model import fmt_bytes, fmt_si


class TestFmtBytes:
    def test_bytes(self):
        assert fmt_bytes(500) == "500B"

    def test_kb(self):
        assert fmt_bytes(2048) == "2KB"

    def test_mb(self):
        assert fmt_bytes(5 * 1024 * 1024) == "5MB"

    def test_gb(self):
        assert fmt_bytes(3 * 1024 * 1024 * 1024) == "3.0GB"

    def test_edge_zero(self):
        assert fmt_bytes(0) == "0B"

    def test_edge_one(self):
        assert fmt_bytes(1) == "1B"


class TestFmtSi:
    def test_small_counts_are_plain(self):
        assert fmt_si(0) == "0"
        assert fmt_si(999) == "999"

    def test_thousands(self):
        assert fmt_si(1000) == "1.0K"
        assert fmt_si(2400) == "2.4K"
        assert fmt_si(999_949) == "999.9K"

    def test_millions_billions_trillions(self):
        assert fmt_si(1_500_000) == "1.5M"
        assert fmt_si(2_500_000_000) == "2.5B"
        assert fmt_si(3_000_000_000_000) == "3.0T"
