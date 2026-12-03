import pytest

from dimergio import collector


@pytest.fixture(autouse=True)
def fast_fatrace_startup(monkeypatch):
    """Fake children cannot use the real startup grace; the suite must stay fast.

    raising=False so the red step (collector.py stashed) fails tests, not
    the fixture.
    """
    monkeypatch.setattr(collector, "FATRACE_STARTUP_GRACE", 0.05, raising=False)
