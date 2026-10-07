"""The progress chart: success per session over time.

Builds a bare matplotlib Figure. Each UI wraps it in its own canvas, so no
pyplot window is ever created and closing the app ends the process.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, time, timedelta

from matplotlib import font_manager
from matplotlib.dates import (
    DAILY,
    AutoDateLocator,
    ConciseDateFormatter,
    date2num,
    num2date,
)
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from matplotlib.text import Text
from matplotlib.ticker import FixedLocator, PercentFormatter

from seito.store import Mode, SessionRecord


@dataclass(frozen=True)
class Theme:
    surface: str
    ink: str
    muted: str
    grid: str
    axis: str
    line: str
    modes: dict[Mode, str]


LIGHT = Theme(
    surface="#fcfcfb",
    ink="#0b0b0b",
    muted="#52514e",
    grid="#e1e0d9",
    axis="#c3c2b7",
    line="#c3c2b7",
    modes={
        Mode.SRS: "#2a78d6",
        Mode.RANGE: "#eb6834",
        Mode.DIFFICULT: "#1baf7a",
    },
)
DARK = Theme(
    surface="#1a1a19",
    ink="#ffffff",
    muted="#c3c2b7",
    grid="#2c2c2a",
    axis="#383835",
    line="#52514e",
    modes={
        Mode.SRS: "#3987e5",
        Mode.RANGE: "#d95926",
        Mode.DIFFICULT: "#199e70",
    },
)

MODE_NAMES = {
    Mode.SRS: "SRS",
    Mode.RANGE: "Range",
    Mode.DIFFICULT: "Difficult",
}
# A second cue besides colour, so modes stay apart for colour-blind readers.
MODE_MARKERS = {Mode.SRS: "o", Mode.RANGE: "s", Mode.DIFFICULT: "D"}
# Room for one date label, so narrow windows get fewer ticks.
INCHES_PER_TICK = 0.75
# The chart covers this many days up to the latest session, so old
# sessions, such as imported ones, don't squeeze recent study into a corner.
# The history table still lists every session.
CHART_DAYS = 60


class _FittingDateLocator(AutoDateLocator):
    """AutoDateLocator that asks for fewer ticks on a narrow axis.

    The figure is resized by the window long after it is built, so the
    tick count is worked out from the axis width each time it is drawn.
    """

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)
        # Steps of 4, 5 and 10 days too, so a month on a narrow axis still
        # gets three or four ticks instead of jumping to one every 14 days.
        self.intervald[DAILY] = [1, 2, 3, 4, 5, 7, 10, 14, 21]

    def __call__(self) -> Sequence[float]:
        axes = self.axis.axes
        inches = axes.get_window_extent().width / axes.figure.dpi
        fits = max(4, min(8, int(inches / INCHES_PER_TICK)))
        self.maxticks = dict.fromkeys(self.maxticks, fits)
        return super().__call__()


class _DayFormatter(ConciseDateFormatter):
    """Dates as "Sep 15", so no tick depends on another for its month.

    The year goes beside the axis, both years when the ticks span two.
    """

    def __init__(self, locator: AutoDateLocator) -> None:
        super().__init__(locator)
        # Index 2 is the level used when the ticks are days apart.
        self.formats[2] = "%b %d"
        self.zero_formats[2] = "%b %d"
        self.offset_formats[2] = "%Y"
        self._years: list[int] = []

    def format_ticks(self, values: Sequence[float]) -> list[str]:
        self._years = sorted({num2date(value).year for value in values})
        return super().format_ticks(values)

    def get_offset(self) -> str:
        offset = super().get_offset()
        if offset and len(self._years) > 1:
            return f"{self._years[0]}-{self._years[-1]}"
        return offset


def _day_of(moment: datetime) -> datetime:
    """Midnight of the day `moment` falls on, where that day's tick is."""
    return datetime.combine(moment.date(), time())


def usable_font(family: str | None) -> str | None:
    """`family` if matplotlib has it, else None for its own default.

    Asked with fallback turned off, so a missing font is not logged as a
    warning on every draw.
    """
    if not family:
        return None
    try:
        font_manager.findfont(
            font_manager.FontProperties(family=family),
            fallback_to_default=False,
        )
    except ValueError:
        return None
    return family


def _use_font(figure: Figure, family: str) -> None:
    for text in figure.findobj(Text):
        text.set_fontfamily(family)
    # Tick labels are made when the figure is drawn.
    for axes in figure.axes:
        axes.tick_params(labelfontfamily=family)


def build_progress_figure(
    records: Sequence[SessionRecord],
    *,
    dark: bool = False,
    background: str | None = None,
    font: str | None = None,
) -> Figure:
    """Plot each session's success rate against the day it finished.

    Args:
        records: sessions in any order; rows without answers are skipped,
            and so are sessions more than CHART_DAYS before the latest.
        dark: use the dark palette.
        background: colour behind the plot, to blend with the window.
        font: the interface's font family, used when matplotlib has it.
    """
    figure = _plot(records, DARK if dark else LIGHT, background)
    family = usable_font(font)
    if family is not None:
        _use_font(figure, family)
    return figure


def _plot(
    records: Sequence[SessionRecord], theme: Theme, background: str | None,
) -> Figure:
    surface = background or theme.surface
    figure = Figure(figsize=(8, 3.6), layout="constrained")
    figure.set_facecolor(surface)
    axes = figure.add_subplot()
    axes.set_facecolor(surface)

    # Sorted by the full time so a day's sessions join up in order, then
    # placed on their day: a session at 23:50 belongs to that date's tick,
    # not next to the following one.
    answered = sorted(
        (record for record in records if record.accuracy is not None),
        key=lambda record: record.finished,
    )
    if answered:
        since = answered[-1].finished.date() - timedelta(days=CHART_DAYS)
        answered = [
            record for record in answered if record.finished.date() > since
        ]
    points = [
        (_day_of(record.finished), record.accuracy, record.mode)
        for record in answered
    ]

    for side in ("top", "right"):
        axes.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        axes.spines[side].set_color(theme.axis)
    axes.tick_params(colors=theme.muted, labelcolor=theme.muted)
    axes.grid(axis="y", color=theme.grid, linewidth=0.75)
    axes.set_axisbelow(True)
    axes.set_ylim(-5, 105)
    axes.yaxis.set_major_locator(FixedLocator([0, 25, 50, 75, 100]))
    axes.yaxis.set_major_formatter(PercentFormatter(decimals=0))
    axes.set_title(
        "Success per session", color=theme.ink, loc="left", fontsize=11,
    )

    if not points:
        axes.set_xticks([])
        axes.text(
            0.5, 0.5, "No sessions yet",
            transform=axes.transAxes, ha="center", va="center",
            color=theme.muted, fontsize=11,
        )
        return figure

    times = [point[0] for point in points]
    scores = [point[1] for point in points]
    axes.plot(
        times, scores,
        color=theme.line, linewidth=1.5, solid_joinstyle="round", zorder=2,
    )
    present = [mode for mode in Mode if any(p[2] is mode for p in points)]
    for mode in present:
        axes.plot(
            [p[0] for p in points if p[2] is mode],
            [p[1] for p in points if p[2] is mode],
            linestyle="none",
            marker=MODE_MARKERS[mode],
            markersize=7,
            markerfacecolor=theme.modes[mode],
            markeredgecolor=surface,
            markeredgewidth=1.5,
            zorder=3,
        )

    # Not snapped to multiples within the month, so the ticks are evenly
    # spaced instead of jumping from the 29th to the 1st.
    locator = _FittingDateLocator(
        minticks=2, maxticks=8, interval_multiples=False,
    )
    axes.xaxis.set_major_locator(locator)
    axes.xaxis.set_major_formatter(_DayFormatter(locator))
    axes.xaxis.get_offset_text().set_color(theme.muted)
    first, last = times[0], times[-1]
    if last - first < timedelta(days=2):
        # One or two days: show a few days around them instead of letting
        # matplotlib zoom into minutes or decades. Ticks count from the left
        # edge, so starting two days early puts one on the first day.
        low, high = first - timedelta(days=2), last + timedelta(days=2)
    else:
        pad = (last - first) * 0.04
        low, high = first - pad, last + pad
    axes.set_xlim(date2num(low), date2num(high))

    if len(present) > 1:
        handles = [
            Line2D(
                [], [],
                linestyle="none",
                marker=MODE_MARKERS[mode],
                markersize=7,
                markerfacecolor=theme.modes[mode],
                markeredgecolor=surface,
                label=MODE_NAMES[mode],
            )
            for mode in present
        ]
        # Below the axis, so it can't run into the title in a narrow window.
        figure.legend(
            handles=handles,
            loc="outside lower center",
            ncols=len(handles),
            frameon=False,
            labelcolor=theme.muted,
            handletextpad=0.3,
            columnspacing=1.2,
        )
    return figure
