"""Synthesize the answer sounds into seito/sounds.

late.wav is written directly. correct.mp3 and incorrect.mp3 are encoded
with ffmpeg (libmp3lame), so ffmpeg has to be on PATH.
"""

from __future__ import annotations

import math
import random
import subprocess
import tempfile
import wave
from array import array
from dataclasses import dataclass
from pathlib import Path

SOUNDS_DIR = Path(__file__).resolve().parent.parent / "seito" / "sounds"

TUNING = 441.0  # A4
NOTE_STEPS = {"C": -9, "D": -7, "E": -5, "F": -4, "G": -2, "A": 0, "B": 2}


def hz(note: str) -> float:
    """Frequency of a note name such as "A4", "Bb4" or "F#2"."""
    step = NOTE_STEPS[note[0]] + note.count("#") - note.count("b")
    octave = int(note.lstrip("ABCDEFG#b"))
    return TUNING * 2 ** ((step + 12 * (octave - 4)) / 12)


def gain(db: float) -> float:
    return 10 ** (db / 20)


@dataclass
class Timbre:
    partials: dict[float, float]  # frequency multiple -> level in dB
    attack: float = 0.01  # raised-cosine rise, seconds
    decay: float = 1.0  # time constant while the note is held
    release: float = 0.05  # time constant after the note ends
    damping: float = 0.0  # extra decay rate per partial number, 1/s
    smooth_release: bool = False  # cosine fade over `release` instead
    detune: float = 0.0  # cents between the two voices of each partial


@dataclass
class Note:
    start: float
    length: float
    pitches: tuple[float, ...]
    level: float = 0.0
    decay: float | None = None
    release: float | None = None
    hold: float = 0.0  # seconds at full level before the decay starts


def envelope(t: float, note: Note, timbre: Timbre) -> float:
    rise = 1.0
    if t < timbre.attack:
        rise = 0.5 - 0.5 * math.cos(math.pi * t / timbre.attack)
    body = math.exp(-max(0.0, t - note.hold) / (note.decay or timbre.decay))
    if t > note.length:
        release = note.release or timbre.release
        past = t - note.length
        if timbre.smooth_release:
            body *= 0.5 + 0.5 * math.cos(math.pi * min(past / release, 1.0))
        else:
            body *= math.exp(-past / release)
    return rise * body


def play(buf: list[float], rate: int, notes: list[Note], timbre: Timbre,
         level: float = 0.0, seed: int = 1) -> None:
    rng = random.Random(seed)
    nyquist = rate / 2
    for note in notes:
        tail = note.release or timbre.release
        if not timbre.smooth_release:
            tail *= 7
        first = int(note.start * rate)
        count = min(int((note.length + tail) * rate), len(buf) - first)
        env = [envelope(i / rate, note, timbre) for i in range(count)]
        for pitch in note.pitches:
            for multiple, db in timbre.partials.items():
                freq = pitch * multiple
                if freq >= nyquist * 0.95:
                    continue
                amp = gain(level + note.level + db)
                damp = timbre.damping * multiple / rate
                voices = [freq]
                if timbre.detune:
                    spread = 2 ** (timbre.detune / 2400)
                    voices = [freq / spread, freq * spread]
                    amp /= math.sqrt(2)
                for voice in voices:
                    step = 2 * math.pi * voice / rate
                    phase = rng.uniform(0, 2 * math.pi)
                    for i in range(count):
                        buf[first + i] += (amp * env[i] * math.exp(-damp * i)
                                           * math.sin(phase + step * i))


def noise(buf: list[float], rate: int, start: float, length: float,
          level: float, low: float, high: float, fade: float,
          seed: int = 7) -> None:
    """Band-limited noise with a raised-cosine fade in and out."""
    rng = random.Random(seed)
    hp = math.exp(-2 * math.pi * low / rate)
    lp = 1 - math.exp(-2 * math.pi * high / rate)
    amp = gain(level)
    first = int(start * rate)
    count = min(int(length * rate), len(buf) - first)
    ramp = max(1, int(fade * rate))
    prev_in = prev_hp = smooth = 0.0
    for i in range(count):
        white = rng.uniform(-1, 1)
        prev_hp = hp * (prev_hp + white - prev_in)
        prev_in = white
        smooth += lp * (prev_hp - smooth)
        edge = min(i, count - 1 - i, ramp) / ramp
        buf[first + i] += amp * smooth * (0.5 - 0.5 * math.cos(math.pi * edge))


def normalize(buf: list[float], peak_db: float) -> list[float]:
    scale = gain(peak_db) / max(abs(s) for s in buf)
    return [s * scale for s in buf]


def write_wav(path: Path, samples: list[float], rate: int) -> None:
    pcm = array("h", (max(-32768, min(32767, round(s * 32767)))
                      for s in samples))
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(pcm.tobytes())


def write_mp3(path: Path, samples: list[float], rate: int,
              bitrate: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "tone.wav"
        write_wav(source, samples, rate)
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(source),
             "-c:a", "libmp3lame", "-b:a", bitrate,
             "-map_metadata", "-1", "-fflags", "+bitexact",
             "-flags:a", "+bitexact", str(path)],
            check=True,
        )


def chord(*names: str) -> tuple[float, ...]:
    return tuple(hz(name) for name in names)


LEAD = Timbre(
    partials={1: 0, 2: -14, 3: -18, 4: -7, 5: -22, 6: -6, 8: -9,
              10: -14, 12: -18},
    attack=0.008, decay=0.35, release=0.03, damping=0.4, detune=8,
)
BASS = Timbre(partials={1: 0, 2: -10, 3: -20}, attack=0.01, decay=0.6,
              release=0.05)

F_MAJOR = chord("F4", "A4", "C5", "F5")
AB_MAJOR = chord("Ab4", "C5", "Eb5", "Ab5")


def correct(rate: int = 11025, samples: int = 31727) -> list[float]:
    """Rising jingle that ends on an F major chord."""
    buf = [0.0] * samples
    melody = [
        Note(0.070, 0.135, chord("C4")),
        Note(0.205, 0.135, chord("F4")),
        Note(0.340, 0.130, chord("C4")),
        Note(0.470, 0.265, chord("C4", "Bb4"), level=-3, decay=0.12),
        Note(0.735, 0.135, chord("A4")),
        Note(0.870, 0.260, F_MAJOR, level=-6, decay=0.1),
        Note(1.130, 0.265, chord("G4"), decay=0.19),
        Note(1.395, 0.400, chord("Eb4"), decay=2.0),
        Note(1.795, 0.390, AB_MAJOR, level=-4, decay=2.0),
        Note(2.185, 0.120, F_MAJOR, level=-4, release=0.03),
        Note(2.185, 0.120, F_MAJOR, level=-12, decay=5.0, release=0.32),
    ]
    bass = [
        Note(0.070, 0.400, chord("C2")),
        Note(0.470, 0.265, chord("Bb2"), level=-3, decay=0.15),
        Note(0.735, 0.135, chord("A2"), level=-3),
        Note(0.870, 0.260, chord("F2"), decay=0.12),
        Note(1.130, 0.265, chord("G2"), decay=0.2),
        Note(1.395, 0.400, chord("Eb2")),
        Note(1.795, 0.390, chord("Gb2")),
        Note(2.185, 0.120, chord("F2"), release=0.15),
    ]
    play(buf, rate, melody, LEAD, seed=5)
    play(buf, rate, bass, BASS, level=-0.5, seed=6)
    return normalize(buf, -14.6)


BUZZ = Timbre(
    partials={1: 0, 2: -12, 3: -8, 4: -16, 5: -20, 6: -22, 7: -24,
              **{k: -30 - 9 * math.log2(k / 8) for k in range(8, 80)}},
    attack=0.006, decay=1.0, release=0.01,
)
DRONE = Timbre(
    partials={1: 0, 2: -14, 3: -20, 4: -22, 5: -32, 6: -23, 7: -28},
    attack=0.02, decay=0.3, release=0.012,
)


def incorrect(rate: int = 22050, samples: int = 19631) -> list[float]:
    """Low buzz that steps down and settles on a fading drone."""
    buf = [0.0] * samples
    steps = [
        Note(0.022, 0.090, (129.7,)),
        Note(0.117, 0.140, (97.8,), level=-1.5),
        Note(0.262, 0.150, (165.8,)),
    ]
    play(buf, rate, steps, BUZZ, seed=5)
    drone = Note(0.022, 0.760, (65.3,), level=4, hold=0.5)
    play(buf, rate, [drone], DRONE, seed=6)
    noise(buf, rate, 0.04, 0.15, -12, 800, 6000, 0.04)
    return normalize(buf, -14.5)


SWELL = Timbre(partials={1: 0}, attack=0.25, decay=60.0, release=0.2,
               smooth_release=True)
SWELLS = [
    (0.06, 0, {675: -10, 792: -3, 1012: 0, 1185: -2, 1350: -4, 2030: -16,
             3036: -16, 5400: -17}),
    (0.49, 1.5, {637: -13, 745: -7, 956: -1, 1118: 0, 1275: -4, 2235: -12,
             2980: -16, 4476: -13}),
    (0.94, -4, {704: -6, 889: -2, 1055: 0, 1184: -3, 2110: -13, 3576: -14,
             4221: -16, 5402: -16}),
    (1.39, -3.5, {675: -13, 840: 0, 1011: -1, 1119: -1, 1349: -4, 1679: -14,
             2798: -15, 3380: -10}),
]


def late(rate: int = 11025, samples: int = 19976) -> list[float]:
    """Four soft chime swells."""
    buf = [0.0] * samples
    for n, (start, level, partials) in enumerate(SWELLS):
        notes = [Note(start, 0.25, (freq,), level=db)
                 for freq, db in partials.items()]
        play(buf, rate, notes, SWELL, level=level, seed=55 + n)
        noise(buf, rate, start, 0.45, level - 6, 300, 5500, 0.22,
              seed=65 + n)
    floor = Note(0.0, samples / rate, (340.0, 395.0, 670.0), level=-24)
    play(buf, rate, [floor], Timbre({1: 0}, attack=0.05, decay=60.0), seed=75)
    return normalize(buf, -10.0)


def main() -> None:
    SOUNDS_DIR.mkdir(parents=True, exist_ok=True)
    write_mp3(SOUNDS_DIR / "correct.mp3", correct(), 11025, "32k")
    write_mp3(SOUNDS_DIR / "incorrect.mp3", incorrect(), 22050, "96k")
    write_wav(SOUNDS_DIR / "late.wav", late(), 11025)


if __name__ == "__main__":
    main()
