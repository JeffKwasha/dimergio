from pathlib import Path

import pytest

from dimergio import collector
from dimergio.model import Branch, Pool


def make_collector(tmp_path: Path, **kw) -> collector.Collector:
    pool = Pool(
        mount=tmp_path / "pool",
        name="TEST",
        branches=[Branch(path=tmp_path / "a", device="dm-0", rotational=True)],
    )
    kw.setdefault("no_interactive", True)
    return collector.Collector(pool=pool, data_path=tmp_path / "pool", **kw)


@pytest.fixture(autouse=True)
def fast_fatrace_startup(monkeypatch):
    """Fake children cannot use the real startup grace; the suite must stay fast.

    raising=False so the red step (collector.py stashed) fails tests, not
    the fixture.
    """
    monkeypatch.setattr(collector, "FATRACE_STARTUP_GRACE", 0.05, raising=False)


@pytest.fixture(autouse=True)
def no_fatrace_copy(monkeypatch):
    """No test may accidentally resolve the capability copy; copy tests make
    their own under tmp_path.

    raising=False so the red step (collector.py stashed) fails tests, not
    the fixture.
    """
    monkeypatch.setattr(
        collector, "FATRACE_COPY", Path("/nonexistent/dimergio-fatrace"), raising=False
    )
