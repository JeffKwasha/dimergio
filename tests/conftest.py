import pytest

from dimergio import collector


@pytest.fixture(autouse=True)
def fast_fatrace_startup(monkeypatch):
    """Fake children cannot use the real startup grace; the suite must stay fast.

    raising=False lets the same tests run against the pre-fix tree, where the
    constant does not exist yet.
    """
    monkeypatch.setattr(collector, "FATRACE_STARTUP_GRACE", 0.05, raising=False)
