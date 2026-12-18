"""Synthesize the answer sounds into seito/sounds.

late.wav is written directly. correct.mp3 and incorrect.mp3 are encoded
with ffmpeg (libmp3lame), so ffmpeg has to be on PATH. NumPy is installed
with matplotlib from requirements.txt.
"""

from __future__ import annotations

import subprocess
import wave
from pathlib import Path

import numpy as np

SOUNDS_DIR = Path(__file__).resolve().parent.parent / "seito" / "sounds"
RATE = 11025


def pcm(samples: np.ndarray) -> bytes:
    return np.round(np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes()


def write_wav(path: Path, samples: np.ndarray) -> None:
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes(pcm(samples))


def encode(samples: np.ndarray, rate: int, bitrate: str, path: Path | None = None) -> bytes:
    """Mono MP3 without metadata, returned as bytes or written to path with a Xing header."""
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "s16le", "-ar", str(rate), "-ac", "1",
         "-i", "-", "-map_metadata", "-1", "-fflags", "+bitexact", "-flags:a", "+bitexact",
         "-id3v2_version", "0", "-write_xing", "1" if path else "0",
         "-c:a", "libmp3lame", "-b:a", bitrate, "-f", "mp3", str(path or "-")],
        input=pcm(samples), stdout=subprocess.PIPE, check=True,
    ).stdout


# Correct answer. Times are in ms, pitches in Hz and levels in dB.
# An outline is a list of (ms, dB) points.
Outline = tuple[tuple[float, float], ...]
Chord = tuple[tuple[float, ...], ...]


def contour(attack: float, gate: float, release: float, sustain: float = 0) -> Outline:
    return ((0, -16), (attack, 0), (gate, sustain), (gate + release, -36))


class Jingle:
    """Additive voices with a little pitch movement and optional beating."""

    def __init__(self) -> None:
        self.mix = np.zeros(30628)
        self.rng = np.random.default_rng(20)

    def tone(self, start: float, hz: float, db: float, outline: Outline, vibrato: float,
             spread: float = 0, beat: float | None = None, phase: float = 0) -> None:
        first = round(start * RATE / 1000)
        end = round((start + outline[-1][0]) * RATE / 1000)
        voice = self.mix[first:end]
        t = np.arange(len(voice)) / RATE
        angle = 2 * np.pi * t
        theta = phase + hz * angle + self.rng.uniform(0, 2 * np.pi)
        if vibrato:
            theta += vibrato * np.sin(9 * angle + self.rng.uniform(0, 2 * np.pi))
        if beat is not None:
            theta -= 0.29 * spread * angle
            signal = (np.sin(theta) + 0.56 * np.sin(theta + spread * angle + beat)) / 1.1
        elif spread:
            offset = self.rng.uniform(0, 2 * np.pi)
            signal = (np.sin(theta) + 0.43 * np.sin(theta + spread * angle + offset)) / 1.08
        else:
            signal = np.sin(theta)
        level = np.interp(t * 1000, *zip(*outline))
        voice += signal * 10 ** ((db + level) / 20)


# Start, pitch, octave-down strike level and phase, soft return level.
STRIKES = (
    (21, 262.5, -10.8, 0.88, -22.0), (150, 350.1, -13.0, -0.46, -20.1),
    (285, 262.25, -12.2, -3.46, -16.2), (416, 468.2, -15.4, -0.85, -19.1),
    (684, 441.6, -16.6, -0.04, -20.1), (814, 350.2, -13.0, -1.42, -22.2),
    (1075, 393.1, -13.4, 2.02, -21.1), (1345, 312, -13.4, 1.92, None),
    (1741, 371, -17.6, 1.86, None), (2134, 350, -13.8, -0.68, -19.6),
)

# Gate, release, fundamental level, lower third harmonic level, treble trim,
# sixth harmonic detuning, then (level, beat phase) for harmonics 2, 4, 6, 8.
LEAD = (
    (105, 600, -18.4, -21.3, -0.2, 8,
     (-29.6, 2.86), (-26.2, 0.99), (-14.4, 1.02), (-27.4, 0.27)),
    (103, 104, -15.9, -22.4, -0.8, -6,
     (-22.6, -3.54), (-23.3, -2.19), (-18.7, 0.2), (-28.4, -0.49)),
    (99, None, -13.6, -26.5, 0.0, 5,
     (-29.0, 2.93), (-29.3, -1.92), (-15.3, -0.45), (-21.8, 0.69)),
    (94, 176, -22.3, -27.8, -0.6, 5,
     (-22.7, -3.26), (-18.4, -1.55), (-16.6, -1.89), (-21.5, -0.92)),
    (105, 314, -16.4, -34.6, -1.9, 8,
     (-21.9, -3.48), (-23.7, 2.75), (-15.3, 1.45), (-30.5, -0.7)),
    (90, 368, -25.1, -23.1, 0.3, 7,
     (-30.6, -0.94), (-27.4, 0.13), (-15.6, -0.3), (-24.6, 2.33)),
    (116, 316, -15.0, -27.1, -2.0, -8,
     (-24.6, -3.0), (-25.9, 2.83), (-14.2, 0.34), (-23.7, 1.0)),
    (354, None, -11.7, -30.0, 0.8, -6,
     (-28.2, 0.36), (-19.5, -0.61), (-14.2, -0.06), (-25.0, 0.06)),
)

# Partial ratios and levels for the bright sustain, strike and echo.
SHIMMER = (
    (2.5, -37), (3, -34), (3.5, -39), (4.5, -39), (5, -37), (5.5, -39),
    (6.5, -41), (7, -41), (7.5, -41), (9, -43), (10, -31), (12, -34),
    (14, -36), (16, -39), (18, -39), (20, -39),
)
EDGE = (
    (2, -21), (3.25, -27), (3.75, -29), (5.5, -30), (7.25, -30),
    (9, -35), (10.75, -38), (13, -25), (15, -28),
)
ECHO = (
    (0.5, -42), (1.5, -44), (2, -44), (4, -44), (6, -36), (8, -45),
    (10, -55), (12, -55), (14, -55),
)


def lead_note(jingle: Jingle, i: int, start: float, hz: float) -> None:
    gate, release, main, third, trim, spread, *pairs = LEAD[i]
    bright = contour(16, gate - 6, 29, -3)
    ring = contour(10, gate, 23, -9)
    if i == 2:  # C rings under the B flat
        body = ((0, -16), (23, 0), (93, 0), (153, -10), (654, -36))
    elif i == 7:  # held E flat
        body = ((0, -20), (31, 0), (165, -5), (360, -5), (720, -36))
        ring = ((0, -16), (10, 0), (86, -9), (350, -12), (370, -36))
    else:
        body = contour(16, gate, release)
    jingle.tone(start, hz, main, body, 0.072)
    jingle.tone(start, hz * 1.5, third, contour(9, gate, 47, -9), 0.18)
    voices = ((2, bright, 0.11, 3), (4, bright, 0.18, -4),
              (6, ring, 0.18, spread), (8, bright, 0.24, -6))
    for (multiple, shape, vibrato, width), (db, beat) in zip(voices, pairs):
        jingle.tone(start, hz * multiple, db, shape, vibrato, width, beat)
    for multiple, db in SHIMMER:
        if hz * multiple < 5450:
            jingle.tone(start, hz * multiple, db + trim, bright, 0.34)


def jingle_melody(jingle: Jingle) -> None:
    hit = ((0, -22), (15, 0), (26, 0), (48, -18), (130, -36))
    for i, (start, hz, level, phase, tap) in enumerate(STRIKES):
        jingle.tone(start, hz / 2, level, hit, 0.18, phase=phase)
        if tap is not None:
            jingle.tone(start, hz / 2, tap, ((64, -26), (101, 0), (150, -36)), 0)
        if i < len(LEAD):
            lead_note(jingle, i, start, hz)
        for multiple, db in EDGE:
            if hz * multiple < 5450:
                jingle.tone(start, hz * multiple, db, contour(5, 16, 30), 0.34)
        if i < len(LEAD):
            for multiple, db in ECHO:
                if hz * multiple < 5100:
                    jingle.tone(start, hz * multiple, db, contour(114, 232, 470, -2), 0.64, 8)


# Overlapping bass notes as start, pitch, level, phase and outline, with a second
# swell on the opening C.
LOW_C = ((0, -17), (24, 2), (65, -4), (150, 0), (310, 0), (414, -7), (650, -6), (1200, -28))
JINGLE_BASS = (
    (28, 65.4, -19.9, -0.01, LOW_C),
    (158, 87.6, -20.1, 0.21, contour(24, 112, 400)),
    (421, 117, -21.1, 0.89, contour(24, 121, 857)),
    (697, 110.5, -24.2, 0, contour(24, 100, 310)),
    (835, 87.4, -13.2, -1.06, contour(24, 65, 382)),
    (1104, 97.8, -12.2, -2.71, contour(24, 47, 451)),
    (1364, 77.9, -14.7, -0.07, contour(51, 361, 840)),
    (1755, 92.87, -11.8, -1.66, contour(24, 351, 124)),
    (2147, 87.5, -7.3, 1.01, contour(30, 137, 94, -9)),
    (2180, 43.8, -21.8, -0.04, contour(24, 41, 981)),
)
JINGLE_BASS_OVERTONES = ((156, -27.3), (185.6, -30.6), (278.5, -31.6), (371, -30.0),
                         (742, -33.6), (928, -33.2), (1113, -35.1))
JINGLE_BASS_TAIL = ((78, -32.1, 1.22), (92, -24.1, 2.1))  # pitch, level, phase


def jingle_bass(jingle: Jingle) -> None:
    for start, hz, db, phase, shape in JINGLE_BASS:
        jingle.tone(start, hz, db, shape, 0.12, phase=phase)
    for hz, db in JINGLE_BASS_OVERTONES:
        slow = hz == 156
        jingle.tone(1350 if slow else 1753, hz, db, contour(203 if slow else 40, 340, 65), 0.23)
    for hz, db, phase in JINGLE_BASS_TAIL:
        jingle.tone(2230, hz, db, ((0, -15), (160, 0), (337, -14), (555, -19)), 0, phase=phase)


# Chord tones and their overtones, with level, beat phase and optional accent level.
AB_MAJOR = (
    (312, -20.7, -1.9), (417, -23.2, -3.08), (525, -18.1, 1.57),
    (624, -19.0, -0.51, -10.9), (833, -20.6, 0.11), (1049.5, -20.2, 0.48),
    (1248, -14.8, 1.11, -34.0), (1666, -25.4, 1.02), (1872, -24.9, -0.26, -20.6),
    (2100, -22.1, 0.65), (2496, -17.1, 2.39), (3149, -23.4, 2.2, -13.9),
    (3333, -34.8, -2.07), (3744, -25.2, -1.92, -24.8), (4199, -34.4, -2.01),
)
F_MAJOR = (
    (350, -23.7, 0.88), (441, -22.5, 1.28), (524.6, -17.6, -1.8),
    (700, -17.2, -1.8), (883, -28.0, -1.33), (1050, -15.2, -4.33),
    (1325, -33.9, 0.02), (1400, -18.8, -1.68), (1766, -27.5, -1.75),
    (2100, -20.3, -3.81), (2649, -30.5, -1.33), (2801, -19.7, -2.1),
    (3150, -19.0, -3.89, -11.9), (3533, -29.1, -1.8), (4201, -22.3, -1.59),
)


def chord_voice(chord: Chord, hz: float) -> tuple[Outline, float]:
    """Amplitude outline and beating rate in Hz."""
    if chord is F_MAJOR:
        if hz == 700:
            return contour(14, 79, 320, -2), 5
        if hz < 800:
            return ((0, -20), (31, 0), (96, 0), (184, -13), (545, -36)), 5
        return contour(12, 92, 33, -3), 5

    if 525 <= hz < 1248:
        return ((0, -12), (17, -2), (104, -6), (345, 0), (435, -36)), 3.5
    width = 3.5 if hz <= 1248 else 6
    if hz in (2496, 3744):
        width = 4.5
    sustain = 0 if hz in (1666, 2100, 3333, 4199) else -7
    return contour(15, 350, 28, sustain), width


def jingle_chords(jingle: Jingle) -> None:
    for start, chord, echo in ((1741, AB_MAJOR, -12.2), (2134, F_MAJOR, -22.5)):
        for hz, db, beat, *accent in chord:
            shape, width = chord_voice(chord, hz)
            jingle.tone(start, hz, db, shape, 0.12, width, beat)
            if accent:
                jingle.tone(start, hz, accent[0], contour(8, 24, 36, -4), 0.33)
            if hz > 500:
                jingle.tone(start, hz, db + echo, contour(161, 345, 1040, -4), 0.31, -6)
    for hz in (4992, 4166, 3122, 2940, 2808, 936, 1560, 2184):
        jingle.tone(1741, hz, -38.8, contour(15, 350, 28, -7), 0.56)
    for hz in (3500, 4410, 4900, 3062, 1750, 2620):
        jingle.tone(2134, hz, -36.5, contour(12, 92, 33, -3), 0.48)


def correct() -> np.ndarray:
    """Bright rising phrase over a rounded bass, ending in F major."""
    jingle = Jingle()
    jingle_melody(jingle)
    jingle_bass(jingle)
    jingle_chords(jingle)
    t = np.arange(len(jingle.mix)) * 1000 / RATE
    hiss = jingle.rng.standard_normal(len(t))
    level = sum(10 ** (np.interp(t - start, (-1, 1, 47, 670), (-72, 2, -6, -43)) / 20)
                for start, *_ in STRIKES)
    for i in range(1, len(hiss)):
        hiss[i] += 0.62 * hiss[i - 1]
    return jingle.mix + 0.02617 * hiss * level


def write_jingle(path: Path) -> None:
    """Grainy 8-bit tone with a low bitrate first pass."""
    samples = np.round(np.clip(correct(), -1, 127 / 128) * 128) / 128
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "mp3", "-i", "-", "-f", "f32le", "-"],
        input=encode(samples, RATE, "16k"), stdout=subprocess.PIPE, check=True,
    ).stdout
    # Leave room for the decoder's 529 samples of delay.
    samples = np.frombuffer(raw, "<f4")[529:]
    encode(samples * 0.205, RATE, "32k", path)


# Incorrect answer. Times are in seconds, pitches in Hz and levels in dB.
BuzzNote = tuple[float, float, float, float, tuple[float, ...], float]

BUZZ_RATE = 22050
BUZZ_LENGTH = 0.897      # s
MAX_PARTIAL_HZ = 5000.0  # partials above this are left out


def ramp(t: np.ndarray, t0: float, length: float) -> np.ndarray:
    """Raised-cosine fade from zero to one."""
    x = np.clip((t - t0) / max(length, 1e-4), 0.0, 1.0)
    return 0.5 - 0.5 * np.cos(np.pi * x)


def buzz_partials(phase: np.ndarray, f0: float | np.ndarray,
                  levels_db: np.ndarray) -> np.ndarray:
    """Sum harmonics with fixed or time-varying levels."""
    out = np.zeros(phase.shape)
    for h, lv in enumerate(levels_db, 1):
        if h * np.max(f0) > MAX_PARTIAL_HZ:
            break
        out += 10 ** (np.asarray(lv) / 20) * np.sin(h * phase)
    return out


# Start and end in s, pitch, slope in dB/s, levels of harmonics 1 to 6
# and level of the seventh, where the treble starts to roll off.
NOTE_1 = (0.0536, 0.1608, 129.04, -55.84,
          (-0.8656, -17.41, -7.48, -29.9, -22.91, -26.18), -31.65)
NOTE_2 = (0.1755, 0.3199, 97.8, -32.4,
          (-3.28, -9.71, -15.26, -15.8, -35.5, -35.48), -31.99)
NOTE_3 = (0.3126, 0.4943, 82.89, -37.74,
          (-5.09, -0.944, -23.72, -21.11, -26.69, -23.42), -29.52)
NOTE_ATTACK = 0.0159   # s, raised cosine
NOTE_RELEASE = 0.0268  # s, raised cosine ending at the note's end
ROLLOFF = 19.03        # dB per octave above harmonic 7

# Extra partial under each note, gliding through its pitch at the note's midpoint.
GROWL_1 = (100.63, -8.72)
GROWL_2 = (157.76, -25.39)  # near the sum tone of note 2 and the bass
GROWL_3 = (107.58, -8.36)
GROWL_DRIFT = 99.07         # Hz/s


def buzz_note_levels(harm: tuple[float, ...], h7: float) -> np.ndarray:
    n = int(MAX_PARTIAL_HZ // 60)
    hi = h7 - ROLLOFF * np.log2(np.arange(7, n + 1) / 7)
    return np.concatenate([np.asarray(harm, float), hi])


def buzz_note(t: np.ndarray, note: BuzzNote, growl: tuple[float, float]) -> np.ndarray:
    start, end, f0, slope, harm, h7 = note
    env = (ramp(t, start, NOTE_ATTACK) * (1 - ramp(t, end - NOTE_RELEASE, NOTE_RELEASE))
           * 10 ** (slope * np.clip(t - start, 0, None) / 20))
    phase = 2 * np.pi * f0 * t
    tone = buzz_partials(phase, f0, buzz_note_levels(harm, h7))
    fq, lv = growl
    mid = (start + end) / 2
    glide = fq * t + 0.5 * GROWL_DRIFT * (t - mid) ** 2
    tone += 10 ** (lv / 20) * np.sin(2 * np.pi * glide + 1.0)
    return env * tone


BASS_PITCH = (0.4952, 61.67, 65.32)     # step s, Hz before, Hz after
BASS_START = 0.0531                     # s
BASS_LEVEL = -11.03                     # dB under the melody
BASS_SWELL = (0.4478, 0.5171, 0.7408)   # start s, peak s, peak level dB
BASS_DECAY = 32.74                      # dB/s after the swell peak
# Start s, fade dB/s, depth dB of the fast fade, then dB/s of the ring after it.
BASS_RELEASE = (0.7932, 439.84, 29.2, 280)
# Bass harmonic levels, crossfaded from the melody to the swell and release.
BASS_HARM_EARLY = (-17.58, -14.83, -24.09)
BASS_HARM_PEAK = (-16.6, -26.88, -28.37, -32.2, -28.34, -28.81, -39.14)
BASS_HARM_END = (-12.47, -15.98, -17.08, -33.01, -19.15, -26.74, -33.76)


def buzz_bass(t: np.ndarray) -> np.ndarray:
    step, f_lo, f_hi = BASS_PITCH
    f0 = np.where(t < step, f_lo, f_hi)
    phase = 2 * np.pi * np.cumsum(f0) / BUZZ_RATE

    sw0, sw1, peak = BASS_SWELL
    rel0, fade, depth, ring = BASS_RELEASE
    end_db = peak - BASS_DECAY * (rel0 - sw1)
    level = np.interp(t, (sw0, sw1, rel0), (BASS_LEVEL, peak, end_db))
    knee = rel0 + depth / fade
    level -= fade * np.clip(t - rel0, 0, knee - rel0) + ring * np.clip(t - knee, 0, None)
    env = ramp(t, BASS_START, NOTE_ATTACK) * 10 ** (level / 20)

    n = int(MAX_PARTIAL_HZ // 60)
    tail = -ROLLOFF * np.log2(np.arange(9, n + 1) / 8)
    early = np.concatenate([(0.0, *BASS_HARM_EARLY),
                            BASS_HARM_EARLY[-1] - ROLLOFF * np.log2(np.arange(5, n + 1) / 4)])
    mid = np.concatenate([(0.0, *BASS_HARM_PEAK), BASS_HARM_PEAK[-1] + tail])
    final = np.concatenate([(0.0, *BASS_HARM_END), BASS_HARM_END[-1] + tail])
    w = np.interp(t, (sw0, sw1, rel0), (0.0, 1.0, 2.0))
    a = np.clip(w, 0, 1)[None]
    b = np.clip(w - 1, 0, 1)[None]
    levels = early[:, None] * (1 - a) + mid[:, None] * a
    levels = levels * (1 - b) + final[:, None] * b
    return env * buzz_partials(phase, f0, levels)


NOISE_LEVEL = (-43.11, -56.2)  # dB relative to melody and bass
NOISE_CUTOFF = 1562.41         # Hz, one-pole lowpass
# Short, low-pitched noise bursts as (center s, level dB), one at the first note change.
BURSTS = ((0.1525, -12),)
BURST_LENGTH = 0.0523          # s
BURST_CUTOFF = 900             # Hz, two one-pole lowpasses in a row
BUZZ_SEED = 7


def lowpass(x: np.ndarray, cutoff: float) -> np.ndarray:
    """One-pole lowpass, output scaled to unit RMS."""
    k = np.exp(-2 * np.pi * cutoff / BUZZ_RATE)
    y = np.empty_like(x)
    acc = 0.0
    for i, v in enumerate(x):
        acc = (1 - k) * v + k * acc
        y[i] = acc
    return y / np.std(y)


def buzz_noise(t: np.ndarray, melody: np.ndarray, bass: np.ndarray) -> np.ndarray:
    n = np.random.default_rng(BUZZ_SEED).standard_normal(len(t))
    y = lowpass(n, NOISE_CUTOFF)
    # Noise follows the 10 ms moving RMS of each voice.
    w = np.ones(int(0.010 * BUZZ_RATE)) / int(0.010 * BUZZ_RATE)
    env = sum(10 ** (lv / 20) * np.sqrt(np.convolve(v ** 2, w, mode="same"))
              for lv, v in zip(NOISE_LEVEL, (melody, bass)))
    half = BURST_LENGTH / 2
    burst = sum(10 ** (level / 20) * ramp(t, center - half, half) * (1 - ramp(t, center, half))
                for center, level in BURSTS)
    return env * y + burst * lowpass(lowpass(n, BURST_CUTOFF), BURST_CUTOFF)


def biquad(x: np.ndarray, b: list[float], a: list[float]) -> np.ndarray:
    b0, b1, b2 = (v / a[0] for v in b)
    a1, a2 = a[1] / a[0], a[2] / a[0]
    y = np.empty_like(x)
    x1 = x2 = y1 = y2 = 0.0
    for i, xi in enumerate(x):
        yi = b0 * xi + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
        x2, x1, y2, y1 = x1, xi, y1, yi
        y[i] = yi
    return y


def lufs(x: np.ndarray) -> float:
    """ITU BS.1770 integrated loudness (K-weighting, 400 ms blocks, -70/-10 gates)."""
    g = 10 ** (4 / 40)
    w0 = 2 * np.pi * 1500 / BUZZ_RATE
    c, al = np.cos(w0), np.sin(w0) / np.sqrt(2)
    s = 2 * np.sqrt(g) * al
    x = biquad(x, [g * ((g + 1) + (g - 1) * c + s), -2 * g * ((g - 1) + (g + 1) * c),
                   g * ((g + 1) + (g - 1) * c - s)],
               [(g + 1) - (g - 1) * c + s, 2 * ((g - 1) - (g + 1) * c), (g + 1) - (g - 1) * c - s])
    w0 = 2 * np.pi * 38 / BUZZ_RATE
    c, al = np.cos(w0), np.sin(w0)
    x = biquad(x, [(1 + c) / 2, -(1 + c), (1 + c) / 2], [1 + al, -2 * c, 1 - al])
    z = x ** 2
    n, step = int(0.4 * BUZZ_RATE), int(0.1 * BUZZ_RATE)
    blocks = np.array([z[i:i + n].mean() for i in range(0, len(z) - n + 1, step)])
    lk = -0.691 + 10 * np.log10(blocks + 1e-20)
    keep = lk > -70
    keep &= lk > -0.691 + 10 * np.log10(blocks[keep].mean()) - 10
    return -0.691 + 10 * np.log10(blocks[keep].mean())


TARGET_LUFS = -26.0  # BS.1770 integrated loudness of the finished file
MP3_DELAY = 1105     # samples of LAME encoder and decoder delay
MP3_GAIN_DB = 0.72   # the 96 kbps encode comes out this much quieter


def incorrect() -> np.ndarray:
    """Three descending notes over a bass that swells and steps up."""
    t = np.arange(round(BUZZ_LENGTH * BUZZ_RATE)) / BUZZ_RATE
    melody = (buzz_note(t, NOTE_1, GROWL_1) + buzz_note(t, NOTE_2, GROWL_2)
              + buzz_note(t, NOTE_3, GROWL_3))
    bass = buzz_bass(t)
    mix = melody + bass + buzz_noise(t, melody, bass)
    mix *= 10 ** ((TARGET_LUFS - lufs(mix)) / 20)
    return mix[MP3_DELAY:] * 10 ** (MP3_GAIN_DB / 20)


# Late answer. Outlines and bends are in ms, pitches in Hz and levels in dB.
# Pitch bend per timbre as (ms, thousandths of the pitch).
BENDS = (
    ((0, -9), (65, -4), (128, 6), (173, 3), (198, 10), (239, 2),
     (326, -4), (382, -3), (450, 3), (530, 0)),
    ((0, 0), (200, 1), (245, 5.6), (320, -3), (375, -2), (440, 4), (510, 0)),
    ((0, 1), (125, 1.3), (200, 5.8), (244, 0), (290, 0), (332, -4), (419, 0)),
    ((0, 8), (110, 18), (157, 10), (198, 14), (247, 3), (291, -1), (347, -6),
     (384, -4), (420, 0)),
)


def chime_shimmer(start: float, rise: float, peak: float, hold: float, sustain: float,
                  end: float) -> Outline:
    return ((start, -38), (rise, -10), (peak, 0), (hold, sustain), (end, -35))


# Outline per timbre for each of the first four harmonics, then the shimmer and accent.
EARLY = ((0, -29), (45, -3), (248, 0), (363, 0), (442, -28))
CHIMES = (
    (EARLY,
     ((0, -26), (55, -17.8), (132, 0), (187, -6), (351, -3.6), (427, -28)),
     ((0, -37), (116, -15.9), (195, -4.9), (266, -0.8), (310, 0), (357, -3.8),
      (430, -21.3), (645, -29)),
     ((50, -40), (174, -7.9), (205, -7), (268, 0), (311, -0.4), (353, -7.1), (436, -32)),
     chime_shimmer(93, 174, 243, 339, -1.8, 423),
     chime_shimmer(89, 153, 217, 266, -2.8, 357)),
    (EARLY,
     ((0, -37), (198, -19.1), (276, 0), (382, -1.3), (457, -19.6), (641, -37)),
     ((110, -39), (218, -15.7), (313, -0.8), (350, 0), (393, -2.1), (462, -17.9), (604, -36)),
     chime_shimmer(160, 260, 347, 389, -2, 520),
     chime_shimmer(141, 282, 347, 367, 0, 458),
     chime_shimmer(114, 177, 235, 260, 0.9, 379)),
    (EARLY,
     ((0, -25), (132, -35), (175, 0), (220, -4.7), (284, -3.3), (360, -6), (440, -26)),
     ((0, -37), (130, -22.5), (196, -4.8), (281, 0), (323, 1.1), (361, -2.5),
      (423, -19.3), (664, -28)),
     chime_shimmer(0, 54, 206, 277, -1.9, 440),
     chime_shimmer(62, 185, 282, 335, 0, 439),
     chime_shimmer(76, 172, 246, 309, -1.4, 454)),
    (EARLY,
     EARLY,
     ((82, -40), (145, -20.6), (191, -6), (299, 0), (355, -1.2), (405, -6.4),
      (460, -19.9), (642, -31)),
     ((75, -38), (160, -8.3), (221, 0), (316, 0), (366, -6), (488, -31)),
     chime_shimmer(100, 175, 236, 341, -2.4, 463),
     chime_shimmer(129, 208, 302, 354, -4.3, 427)),
)
# Harmonics that take the accent outline, per timbre.
ACCENTS = ((6, 11, 13, 16), (6, 9), (6, 12), (6, 8, 15, 17, 18))

# Harmonic levels per timbre. The higher harmonics fold back into the treble at this rate.
CHIME_LEVELS = (
    (-45.2, -31.1, -22.6, -25.9, -48.5, -38.5, -45.3, -54, -38.8, -45, -41.1, -44.6,
     -41.6, -46.7, -48, -36.1, -41.1, -50.1, -45.2, -45.2),
    (-41.2, -25, -21.8, -40.3, -37.8, -50.4, -38.5, -44, -41.4, -43.5, -37.8, -36.1,
     -41.8, -37.5, -45.4, -38.9, -42.6, -53.7),
    (-45.8, -24.2, -21.1, -42, -37.6, -31.6, -53.8, -37.2, -45.5, -41.6, -40.6, -36.4,
     -50.4, -50.5, -41.2, -39.7, -42.9, -36.6, -46.2, -44.1),
    (-49.4, -46.4, -25, -27.4, -47.4, -39.1, -41.4, -41.9, -48.7, -41.8, -40.8, -40.7,
     -43.1, -45.2, -38.1, -44.8, -40.9, -42.6, -44.8, -42.2, -51.7, -44.5, -50.4, -52.9),
)

# Two notes per swell, each as pitch, timbre index and level.
SWELLS = (
    ((337.55, 0, 0), (395.1, 1, 0)),
    ((318.72, 0, 0.8), (372.91, 2, -0.8)),
    ((352, 2, -4.7), (296.5, 3, -3.2)),
    ((337.55, 0, -4.6), (280, 3, -0.6)),
)


def chime(rng: np.random.Generator, time: np.ndarray, hz: float, color: int,
          level: float) -> np.ndarray:
    """A gentle pitch bend under independently swelling harmonics."""
    ms = time * 1000
    bend = np.interp(ms, *zip(*BENDS[color]))
    phase = 2 * np.pi * hz * np.cumsum(1 + bend * 0.001) / RATE
    phase -= phase[round(-time[0] * RATE)]
    voice = np.zeros_like(time)
    for h, db in enumerate(CHIME_LEVELS[color], 1):
        group = 5 if h in ACCENTS[color] else min(h - 1, 4)
        shape = CHIMES[color][group]
        active = (ms >= 0) & (ms <= shape[-1][0])
        u = ms[active]
        angle = h * phase[active] + rng.uniform(0, 2 * np.pi)
        if h == 2 and color == 0:
            angle += 0.47 * np.exp(-((u - 148) / 27) ** 2)
        if h == 2 and color == 2:
            angle -= 0.96 * np.exp(-((u - 154) / 35) ** 2)
        if h > 4:
            angle += 0.21 * np.sin(2 * np.pi * 12 * time[active] + rng.uniform(0, 2 * np.pi))
        env = np.interp(u, *zip(*shape))
        voice[active] += 10 ** ((db + level + env) / 20) * np.sin(angle)
    return voice


def late() -> np.ndarray:
    """Four soft, overlapping chime swells."""
    rng = np.random.default_rng(26)
    t = np.arange(19976) / RATE
    sound = (0.002 / 3) * np.sin(2 * np.pi * 60 * t + 0.182)
    for i, pair in enumerate(SWELLS):
        for note in pair:
            sound += chime(rng, t - 0.45 * i, *note)

    breath = rng.standard_normal(len(t))
    for i, db in enumerate((-42.5, -39.4, -42.8, -41.4)):
        shape = np.interp((t - 0.45 * i) * 1000, (-1, 80, 170, 267, 340, 425, 570),
                          (-38, -28, -10, 0, -4, -28, -46))
        sound += breath * 10 ** ((db + shape) / 20)

    for i, pair in enumerate(SWELLS):
        time = t - 0.45 * i
        tail = np.interp(time * 1000, (0, 296, 420, 525, 650, 1020), (-60, -21, -1, 0, -4, -27))
        for hz, color, level in pair:
            for h, decay in ((2, -21.9), (3, -32.1), (4, -23.1), (6, -20.7)):
                db = CHIME_LEVELS[color][h - 1] + level + decay
                phase = 2 * np.pi * hz * h * time + rng.uniform(0, 2 * np.pi)
                phase += 0.8 * np.sin(2 * np.pi * 5 * time)
                sound += 10 ** ((db + tail) / 20) * np.sin(phase)
    # Coarse quantization before the final gain.
    return np.round(sound * 384) / 376


def main() -> None:
    SOUNDS_DIR.mkdir(parents=True, exist_ok=True)
    write_jingle(SOUNDS_DIR / "correct.mp3")
    (SOUNDS_DIR / "incorrect.mp3").write_bytes(encode(incorrect(), BUZZ_RATE, "96k"))
    write_wav(SOUNDS_DIR / "late.wav", late())


if __name__ == "__main__":
    main()
