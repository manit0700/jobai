"""LinkedIn files live under JOBAI_HOME, and the sign-in wait ends when the window closes (no real browser, no LinkedIn)."""
from __future__ import annotations

import os
import subprocess
import sys

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from jobai import home, linkedin


def test_linkedin_paths_follow_jobai_home():
    assert linkedin.HOME == home.jobai_home()
    assert linkedin.PROFILE_DIR == home.jobai_home() / "linkedin-profile"
    assert linkedin.STATE_PATH == home.jobai_home() / "linkedin-state.json"


def test_a_different_jobai_home_moves_the_browser_profile_and_state(tmp_path):
    code = ("from jobai import linkedin; print(linkedin.PROFILE_DIR); print(linkedin.STATE_PATH)")
    env = {"JOBAI_HOME": str(tmp_path / "h"), "PYTHONPATH": "src", "PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
           **{k: os.environ[k] for k in ("SYSTEMROOT",) if k in os.environ}}         # Windows: Python cannot start without SYSTEMROOT
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True, encoding="utf-8", errors="replace").stdout.split()
    assert out == [str(tmp_path / "h" / "linkedin-profile"), str(tmp_path / "h" / "linkedin-state.json")]


class FakeCtx:
    """A browser context whose window closes after `pages_for` waits, or which closes itself after `close_after` waits."""

    def __init__(self, pages_for=None, close_after=None):
        self.waits, self.pages_for, self.close_after = 0, pages_for, close_after

    def wait_for_event(self, name, timeout):
        assert name == "close" and timeout <= 1000
        self.waits += 1
        if self.close_after is not None and self.waits >= self.close_after:
            return None
        raise PlaywrightTimeoutError("no close yet")

    @property
    def pages(self):
        return ["page"] if self.pages_for is None or self.waits < self.pages_for else []


def test_closing_the_last_window_ends_the_wait():
    ctx = FakeCtx(pages_for=3)
    assert linkedin._wait_until_closed(ctx, deadline=10**12) is False
    assert ctx.waits == 3


def test_the_browser_closing_ends_the_wait():
    ctx = FakeCtx(close_after=2)
    assert linkedin._wait_until_closed(ctx, deadline=10**12) is True
    assert ctx.waits == 2


def test_the_deadline_ends_the_wait():
    ticks = iter(range(100))
    ctx = FakeCtx()
    assert linkedin._wait_until_closed(ctx, deadline=5, clock=lambda: next(ticks)) is False
    assert ctx.waits == 5
