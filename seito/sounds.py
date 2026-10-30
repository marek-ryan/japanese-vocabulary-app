"""Answer sounds through pygame's mixer.

Sound is optional. Without pygame, an audio device or a readable file the
app runs silently.
"""

from __future__ import annotations

import logging
import os
import warnings
from pathlib import Path
from typing import Any

from seito.paths import SOUNDS_DIR

CORRECT_FILE = "correct.mp3"
INCORRECT_FILE = "incorrect.mp3"
LATE_FILE = "late.wav"

log = logging.getLogger(__name__)


def _import_pygame() -> Any:
    os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
    # SDL would otherwise take over SIGINT and SIGTERM, so Ctrl+C, kill or
    # a logout could no longer end the app and save the running session.
    os.environ.setdefault("SDL_NO_SIGNAL_HANDLERS", "1")
    with warnings.catch_warnings():
        # Some distro builds warn about missing AVX2 on import.
        warnings.simplefilter("ignore", RuntimeWarning)
        import pygame
    return pygame


class Sounds:
    """Plays the correct, incorrect and late sounds, one at a time."""

    def __init__(
        self, directory: Path = SOUNDS_DIR, enabled: bool = True,
    ) -> None:
        self._mixer: Any = None
        self._channel: Any = None
        self._sounds: dict[str, Any] = {}
        if enabled:
            self._start(directory)

    @property
    def available(self) -> bool:
        """True if the mixer started and at least one sound loaded."""
        return self._channel is not None and bool(self._sounds)

    def _start(self, directory: Path) -> None:
        try:
            pygame = _import_pygame()
            pygame.mixer.init()
        except Exception as error:  # ImportError, pygame.error, no device
            log.warning("Sound is off: %s", error)
            return
        self._mixer = pygame.mixer
        # A reserved channel means each new sound cuts off the previous one.
        pygame.mixer.set_reserved(1)
        self._channel = pygame.mixer.Channel(0)
        for name in (CORRECT_FILE, INCORRECT_FILE, LATE_FILE):
            try:
                self._sounds[name] = pygame.mixer.Sound(str(directory / name))
            except (pygame.error, FileNotFoundError) as error:
                log.warning("Can't load %s: %s", name, error)

    def _play(self, name: str) -> None:
        sound = self._sounds.get(name)
        if sound is None or self._channel is None:
            return
        self._channel.play(sound)

    def play_correct(self) -> None:
        self._play(CORRECT_FILE)

    def play_incorrect(self) -> None:
        self._play(INCORRECT_FILE)

    def play_late(self) -> None:
        self._play(LATE_FILE)

    def close(self) -> None:
        """Release the audio device."""
        if self._mixer is not None:
            self._channel.stop()
            self._sounds.clear()
            self._mixer.quit()
            self._mixer = None
            self._channel = None
