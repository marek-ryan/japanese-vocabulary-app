"""Where Seito finds its bundled files and keeps the learner's data."""

from __future__ import annotations

import os
import sys
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
WORDS_CSV = PACKAGE_DIR / "data" / "words.csv"
SOUNDS_DIR = PACKAGE_DIR / "sounds"

DATA_DIR_ENV = "SEITO_DATA_DIR"
DB_NAME = "seito.db"
LEGACY_DIR_NAME = "legacy"


def platform_data_dir() -> Path:
    """Return the per-user data folder the platform expects."""
    home = Path.home()
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        root = Path(base) if base else home / "AppData" / "Local"
    elif sys.platform == "darwin":
        root = home / "Library" / "Application Support"
    else:
        # The XDG spec says relative values must be ignored.
        base = os.environ.get("XDG_DATA_HOME", "")
        root = Path(base) if os.path.isabs(base) else home / ".local" / "share"
    return root / "seito"


def resolve_data_dir(override: str | os.PathLike[str] | None = None) -> Path:
    """Pick the data folder: --data-dir, then SEITO_DATA_DIR, then default.

    Nothing is created here. The store makes the folder on its first write.
    An empty `override` is refused rather than read as "not given", so a
    script passing an unset variable never lands in the real profile.
    """
    if override is not None:
        if not os.fspath(override).strip():
            raise ValueError("the data folder can't be an empty path")
        return Path(override).expanduser().resolve()
    from_env = os.environ.get(DATA_DIR_ENV)
    if from_env:
        return Path(from_env).expanduser().resolve()
    return platform_data_dir()
