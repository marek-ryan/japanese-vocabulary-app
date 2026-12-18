"""Seito's colors, and how they follow the desktop theme.

Both interfaces draw with the same named tokens: Seito's own light or dark
set, or that set matched to the desktop theme picker. The picker renders
the active theme into a folder: $THEME_CURRENT when set, otherwise
~/.local/state/theme/current, a link it flips on a switch. Its colors.json
holds the theme's mode and a "ui" object of #rrggbb roles. Under the base
theme (genfukei), or without a usable file, Seito keeps its own look.
No toolkit here, so both interfaces read it.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from seito.store import Mode

VERSION = 1
# The picker's base theme: apps keep their own look under it.
BASE_THEME = "genfukei"
ROLES = (
    "bg", "shade", "surface", "surface_alt", "raised", "tile", "hover",
    "selection", "frame", "border", "border_inactive", "text", "text_bright",
    "dim", "muted", "subtle", "accent", "accent_deep", "accent_dark",
    "on_accent", "highlight", "secondary", "error",
)
# WCAG AA for body text.
LEGIBLE = 4.5
# Wait after the theme folder changes before reading it: the picker writes
# in several steps.
SETTLE_MS = 200
_HEX = re.compile(r"#[0-9A-Fa-f]{6}")

TOKENS_LIGHT = {
    "window": "#f6f6f8",
    "surface": "#ffffff",
    "raised": "#ececf1",
    "text": "#1f1f24",
    "muted": "#5d5d68",
    "border": "#e0e0e6",
    "divider": "#cfcfd8",
    "accent_bg": "#3d47c9",
    "on_accent": "#ffffff",
    "accent": "#3640b8",
    "accent_tint": "#ecedfb",
    "right": "#1e7a46",
    "right_tint": "#e7f4ec",
    "wrong": "#c01c28",
    "wrong_tint": "#fbe9ea",
    "late": "#9a5b00",
    "late_tint": "#fbf1e1",
    "toggle_on": "#ffffff",
    "toggle_text": "#3640b8",
    "shade": "rgba(31, 31, 36, 0.10)",
    # An empty bubble of the session card.
    "slot": "#e9e9e9",
}
TOKENS_DARK = {
    "window": "#1b1b20",
    "surface": "#25252c",
    "raised": "#2f2f37",
    "text": "#ececf1",
    "muted": "#a4a4b0",
    "border": "#34343d",
    "divider": "#45454f",
    "accent_bg": "#5660e0",
    "on_accent": "#ffffff",
    "accent": "#9aa2ff",
    "accent_tint": "#2a2c4a",
    "right": "#5fd38d",
    "right_tint": "#1d3328",
    "wrong": "#ff7b85",
    "wrong_tint": "#3d2025",
    "late": "#f0b350",
    "late_tint": "#3a2d16",
    "toggle_on": "#464652",
    "toggle_text": "#b3baff",
    "shade": "rgba(0, 0, 0, 0.35)",
    "slot": "#18181d",
}
# The app icon's square and glyph, the same in every theme.
ICON_BG = "#e94560"
ICON_FG = "#ffffff"
# The color token for each labels.answer_state.
STATE_COLORS = {
    "correct": "right", "again": "accent", "wrong": "wrong", "late": "late",
}

# The ui role each token follows under a desktop theme. Right, late and
# the shadow keep Seito's own colors.
THEME_ROLES = {
    "window": "bg",
    "surface": "surface",
    "raised": "surface_alt",
    "text": "text",
    "muted": "dim",
    "border": "border",
    "divider": "frame",
    "accent_bg": "accent",
    "accent": "accent",
    "toggle_on": "selection",
    "toggle_text": "accent",
    "wrong": "error",
    "slot": "shade",
}
# How far a token moves from Seito's own color to the theme's: accents and
# the error color in full, everything else a tint, so the page stays
# Seito's own gray with the theme in the accents.
ACCENT_STRENGTH = 1.0
BASE_STRENGTH = 0.2
ACCENT_TOKENS = ("accent_bg", "accent", "toggle_text", "wrong")
# Tints by the color each is blended toward from the surface, by about
# the share the built-in dark tints carry over theirs.
TINT_SHARE = 0.16
TINTS = {
    "accent_tint": "accent",
    "right_tint": "right",
    "wrong_tint": "wrong",
    "late_tint": "late",
}


@dataclass(frozen=True)
class Palette:
    name: str
    dark: bool
    # Only the roles that hold a valid color; the rest keep Seito's own.
    ui: dict[str, str]


@dataclass(frozen=True)
class ChartColors:
    surface: str
    muted: str
    grid: str
    axis: str
    line: str
    modes: dict[Mode, str]


# The line joining the chart's points: CHART_LINE_SHARE of the way from the
# card to the muted text, so it reads but stays quieter than the markers.
CHART_LINE_SHARE = 0.6
CHART_LIGHT = ChartColors(
    surface="#fcfcfb",
    muted=TOKENS_LIGHT["muted"],
    grid="#e1e0d9",
    axis="#c3c2b7",
    line="#9e9ea4",
    modes={
        Mode.SRS: "#3d47c9",
        Mode.RANGE: "#eb6834",
        Mode.DIFFICULT: "#1baf7a",
    },
)
CHART_DARK = ChartColors(
    surface="#1a1a19",
    muted=TOKENS_DARK["muted"],
    grid="#2c2c2a",
    axis="#383835",
    line="#71717b",
    modes={
        Mode.SRS: "#7c84f0",
        Mode.RANGE: "#d95926",
        Mode.DIFFICULT: "#199e70",
    },
)


def current_dir() -> Path:
    """The rendered theme folder."""
    return Path(
        os.environ.get("THEME_CURRENT")
        or Path.home() / ".local/state/theme/current"
    )


def desktop_palette() -> Palette | None:
    """The desktop theme's ui colors and mode, or None to keep Seito's own."""
    try:
        data = json.loads((current_dir() / "colors.json").read_text())
        if data["version"] != VERSION or data["name"] == BASE_THEME:
            return None
        if data["mode"] not in ("dark", "light"):
            return None
        ui = data["ui"]
        colors = {
            role: ui[role].lower()
            for role in ROLES
            if isinstance(ui.get(role), str) and _HEX.fullmatch(ui[role])
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if not colors:
        return None
    return Palette(name=str(data["name"]), dark=data["mode"] == "dark", ui=colors)


def tokens(dark: bool, palette: Palette | None = None) -> dict[str, str]:
    """The tokens to draw with: matched to `palette` when there is one,
    whose own mode then wins over `dark`, else Seito's own set."""
    if palette is not None:
        return themed_tokens(palette)
    return dict(TOKENS_DARK if dark else TOKENS_LIGHT)


def chart_colors(dark: bool, palette: Palette | None = None) -> ChartColors:
    """The progress chart's colors, matched to `palette` like the tokens."""
    if palette is None:
        return CHART_DARK if dark else CHART_LIGHT
    own = CHART_DARK if palette.dark else CHART_LIGHT
    themed = themed_tokens(palette)
    modes = dict(own.modes)
    modes[Mode.SRS] = themed["accent"]
    if "highlight" in palette.ui:
        modes[Mode.RANGE] = palette.ui["highlight"]
    return ChartColors(
        surface=themed["surface"], muted=themed["muted"],
        grid=themed["border"], axis=themed["divider"],
        line=blend(themed["surface"], themed["muted"], CHART_LINE_SHARE),
        modes=modes,
    )


def themed_tokens(palette: Palette) -> dict[str, str]:
    """Seito's own tokens for the theme's mode, moved toward its ui roles.

    Accent tokens take the theme's color in full, the rest BASE_STRENGTH of
    the way. Text that would read under LEGIBLE on a background it sits on
    steps toward the theme's text_bright, or keeps Seito's own color; the
    theme's error is taken only when it reads as it is. Empty slots stand
    off the card at least as much as in Seito's own look.
    """
    own = TOKENS_DARK if palette.dark else TOKENS_LIGHT
    ui = palette.ui
    themed = dict(own)
    for token, role in THEME_ROLES.items():
        if role not in ui:
            continue
        strength = ACCENT_STRENGTH if token in ACCENT_TOKENS else BASE_STRENGTH
        themed[token] = blend(own[token], ui[role], strength)

    bright = ui.get("text_bright", themed["text"])
    pages = [themed["window"], themed["surface"], themed["raised"]]
    for token, backgrounds, toward in (
        ("text", pages, bright),
        ("muted", pages, bright),
        ("accent", [themed["surface"]], bright),
        # Toward itself: the theme's error as it is, or Seito's own.
        ("wrong", [themed["surface"]], themed["wrong"]),
        ("toggle_text", [themed["toggle_on"]], bright),
    ):
        tinted = f"{token}_tint" in TINTS
        themed[token] = legible(
            themed[token], backgrounds, toward,
            tint_over=themed["surface"] if tinted else None,
        ) or own[token]
    for tint, color in TINTS.items():
        themed[tint] = blend(themed["surface"], themed[color], TINT_SHARE)

    # Text on the accent fill: the theme's on_accent, bg or text, or
    # Seito's own, whichever reads first; the best of them otherwise.
    fill = themed["accent_bg"]
    choices = [ui[role] for role in ("on_accent", "bg", "text") if role in ui]
    choices.append(own["on_accent"])
    themed["on_accent"] = next(
        (color for color in choices if contrast(color, fill) >= LEGIBLE),
        max(choices, key=lambda color: contrast(color, fill)),
    )
    themed["slot"] = _visible_slot(themed, own)
    return themed


def _visible_slot(themed: dict[str, str], own: dict[str, str]) -> str:
    """An empty slot that stands off the card as much as Seito's own does:
    darker toward black first, else lighter toward the text."""
    needed = contrast(own["slot"], own["surface"])
    card = themed["surface"]
    for toward in ("#000000", themed["text"]):
        for step in range(11):
            candidate = blend(themed["slot"], toward, step / 10)
            if contrast(candidate, card) >= needed:
                return candidate
    return own["slot"]


def _rgb(color: str) -> tuple[int, int, int]:
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


def blend(base: str, toward: str, share: float) -> str:
    """base moved `share` of the way to `toward`, both #rrggbb."""
    return "#" + "".join(
        f"{round(a + (b - a) * share):02x}"
        for a, b in zip(_rgb(base), _rgb(toward))
    )


def _luminance(color: str) -> float:
    def linear(channel: int) -> float:
        value = channel / 255
        return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4

    r, g, b = (linear(channel) for channel in _rgb(color))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(first: str, second: str) -> float:
    """The WCAG contrast ratio of two colors, 1 to 21."""
    light, dark = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


def legible(
    color: str, backgrounds: list[str], toward: str,
    tint_over: str | None = None,
) -> str | None:
    """color, or the least step of it toward `toward` that reads on every
    background, and on its own tint over `tint_over` when given; None when
    even `toward` falls short."""
    for step in range(11):
        candidate = blend(color, toward, step / 10)
        behind = list(backgrounds)
        if tint_over is not None:
            behind.append(blend(tint_over, candidate, TINT_SHARE))
        if all(contrast(candidate, back) >= LEGIBLE for back in behind):
            return candidate
    return None
