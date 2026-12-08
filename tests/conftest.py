from __future__ import annotations

import sys
from pathlib import Path
from typing import Callable

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from dance_github.adapter import DanceGitHub  # noqa: E402
from fake_github import FakeGitHub  # noqa: E402


class FakeTime:
    """A clock that only moves when something sleeps. Hooks fire at set times."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []
        self.hooks: list[tuple[float, Callable[[], None]]] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds
        due = [h for h in self.hooks if h[0] <= self.now]
        self.hooks = [h for h in self.hooks if h[0] > self.now]
        for _, fn in sorted(due, key=lambda h: h[0]):
            fn()

    def at(self, offset: float, fn: Callable[[], None]) -> None:
        self.hooks.append((self.now + offset, fn))


@pytest.fixture
def gh() -> FakeGitHub:
    fake = FakeGitHub()
    fake.add_file("README.md", "# Widgets\n\nWidgets are small.\n")
    fake.add_file("src/app.py", "print('hello')\n")
    fake.add_file("bin/run.sh", "#!/bin/sh\necho run\n", mode="100755")
    return fake


@pytest.fixture
def ftime() -> FakeTime:
    return FakeTime()


@pytest.fixture
def dance(gh: FakeGitHub, ftime: FakeTime) -> DanceGitHub:
    return DanceGitHub(gh, gh.full, runtime_name="claude-code", sleep=ftime.sleep, clock=ftime.clock, poll_interval=5)
