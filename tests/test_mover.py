"""Tests for the mover module."""

from dimergio.model import fmt_bytes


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
