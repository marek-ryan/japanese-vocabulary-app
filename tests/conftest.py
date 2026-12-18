"""Shared fixtures.

Every test gets a throwaway home and data folder, and any exception that
reaches sys.excepthook fails the test. Toolkits report errors raised in
signal handlers and slots through that hook instead of raising them, which
is how dead buttons went unnoticed before.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import traceback
from datetime import datetime, timedelta
from pathlib import Path

import pytest

# Per-user folders for the whole run. matplotlib and GTK write their caches
# as they load and remember where, so these have to be in place before any
# test imports either. Each test still gets folders of its own from
# isolated_env.
RUN_HOME = Path(tempfile.mkdtemp(prefix="seito-tests-"))
for _name, _folder in {
    "HOME": "home",
    "USERPROFILE": "home",
    "XDG_DATA_HOME": "xdg/data",
    "XDG_CONFIG_HOME": "xdg/config",
    "XDG_CACHE_HOME": "xdg/cache",
    "XDG_STATE_HOME": "xdg/state",
    "LOCALAPPDATA": "localappdata",
    "MPLCONFIGDIR": "matplotlib",
}.items():
    (RUN_HOME / _folder).mkdir(parents=True, exist_ok=True)
    os.environ[_name] = str(RUN_HOME / _folder)
(RUN_HOME / "runtime").mkdir(mode=0o700)
os.environ["XDG_RUNTIME_DIR"] = str(RUN_HOME / "runtime")
# GSettings would otherwise start dconf, which writes to the runtime folder.
os.environ["GSETTINGS_BACKEND"] = "memory"
# A theme folder that never exists, so no test reads the desktop theme.
os.environ["THEME_CURRENT"] = str(RUN_HOME / "no-theme")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from seito.app import AppContext, seed_demo  # noqa: E402
from seito.session import Settings  # noqa: E402
from seito.sounds import Sounds  # noqa: E402
from seito.store import Store  # noqa: E402
from seito.words import WordList  # noqa: E402

START = datetime(2026, 10, 6, 9, 0, 0)


class FakeClock:
    """A clock the test moves by hand."""

    def __init__(self, start: datetime = START) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class FakeMonotonic:
    """A monotonic clock in seconds that the test moves by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def pytest_unconfigure(config: pytest.Config) -> None:
    shutil.rmtree(RUN_HOME, ignore_errors=True)


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point every per-user location at the test's temporary folder."""
    folders = {
        "HOME": "home",
        # Path.home() reads this one on Windows and ignores HOME.
        "USERPROFILE": "home",
        "XDG_DATA_HOME": "xdg/data",
        "XDG_CONFIG_HOME": "xdg/config",
        "XDG_CACHE_HOME": "xdg/cache",
        "XDG_STATE_HOME": "xdg/state",
        "LOCALAPPDATA": "localappdata",
        "TMPDIR": "tmp",
    }
    for name, folder in folders.items():
        path = tmp_path / folder
        path.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv(name, str(path))
    runtime = tmp_path / "xdg" / "runtime"
    runtime.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("SEITO_DATA_DIR", str(tmp_path / "seito-data"))
    monkeypatch.setenv("SDL_AUDIODRIVER", "dummy")
    monkeypatch.setenv("THEME_CURRENT", str(tmp_path / "no-theme"))
    # One font cache for the run, shared with the child processes.
    monkeypatch.setenv("MPLCONFIGDIR", str(RUN_HOME / "matplotlib"))
    monkeypatch.setattr("tempfile.tempdir", None)
    return tmp_path


@pytest.fixture(autouse=True)
def callback_errors(monkeypatch: pytest.MonkeyPatch):
    """Collect exceptions sent to sys.excepthook and fail the test on any."""
    caught: list[tuple] = []

    def hook(exc_type, exc, tb) -> None:
        caught.append((exc_type, exc, tb))

    monkeypatch.setattr(sys, "excepthook", hook)
    yield caught
    if caught:
        details = "".join(
            "".join(traceback.format_exception(*error)) for error in caught
        )
        pytest.fail(f"Exception in a callback:\n{details}")


@pytest.fixture(scope="session")
def words() -> WordList:
    return WordList.load()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def ticker() -> FakeMonotonic:
    return FakeMonotonic()


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    """A data folder that does not exist yet."""
    return tmp_path / "data"


@pytest.fixture
def store(data_dir: Path):
    store = Store(data_dir)
    yield store
    store.close()


@pytest.fixture
def ctx(words, store, clock, ticker, data_dir):
    """An AppContext on an empty data folder, silent, on the fake clocks."""
    context = AppContext(
        words=words,
        store=store,
        sounds=Sounds(enabled=False),
        settings=Settings(),
        clock=clock,
        ticker=ticker,
    )
    yield context
    context.close()


@pytest.fixture
def demo_ctx(ctx, clock):
    """Like ctx, with four weeks of generated history before today."""
    seed_demo(ctx.store, ctx.words, today=clock().date())
    ctx.demo = True
    return ctx
