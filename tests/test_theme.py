import json

import pytest

from seito import theme
from seito.store import Mode

# A dark theme in the shape the picker writes, with a navy surface and a
# blue accent, like the one that turned the whole first version blue.
NIGHT = {
    "bg": "#1a1b26", "shade": "#16161e", "surface": "#1f2335",
    "surface_alt": "#24283b", "raised": "#1e2030", "selection": "#283457",
    "frame": "#3b4261", "border": "#2f344d", "text": "#c0caf5",
    "text_bright": "#dde3fa", "dim": "#a9b1d6", "accent": "#7aa2f7",
    "on_accent": "#1a1b26", "highlight": "#ff9e64", "error": "#f7768e",
}
DAY = {
    "bg": "#faf4ed", "shade": "#dfdad9", "surface": "#fffaf3",
    "surface_alt": "#f2e9e1", "selection": "#dfdad9", "frame": "#cecacd",
    "border": "#e4dfde", "text": "#575279", "text_bright": "#26233a",
    "dim": "#797593", "accent": "#286983", "on_accent": "#fffaf3",
    "error": "#b4637a",
}
# Where each token's text sits, as the interfaces draw it.
BACKGROUNDS = {
    "text": ("window", "surface", "raised"),
    "muted": ("window", "surface", "raised"),
    "accent": ("surface", "accent_tint"),
    "wrong": ("surface", "wrong_tint"),
    "toggle_text": ("toggle_on",),
    "on_accent": ("accent_bg",),
}


def write_theme(folder, **fields):
    data = {"version": 1, "name": "night", "mode": "dark", "ui": NIGHT}
    data.update(fields)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "colors.json").write_text(json.dumps(data))
    return folder


@pytest.fixture
def folder(tmp_path, monkeypatch):
    path = tmp_path / "theme"
    monkeypatch.setenv("THEME_CURRENT", str(path))
    return path


def palette(ui=None, dark=True):
    return theme.Palette(name="test", dark=dark, ui=dict(NIGHT if ui is None else ui))


def assert_readable(tokens):
    for token, backgrounds in BACKGROUNDS.items():
        for background in backgrounds:
            ratio = theme.contrast(tokens[token], tokens[background])
            assert ratio >= theme.LEGIBLE, (token, background, ratio)


# --- Reading the picker's file ---------------------------------------------


def test_no_theme_folder_keeps_seitos_own(folder):
    assert theme.desktop_palette() is None


def test_tests_never_see_the_desktop_theme():
    assert theme.current_dir().name == "no-theme"
    assert theme.desktop_palette() is None


def test_default_folder_is_under_home(monkeypatch, tmp_path):
    monkeypatch.delenv("THEME_CURRENT")
    monkeypatch.setattr(theme.Path, "home", lambda: tmp_path)
    assert theme.current_dir() == tmp_path / ".local/state/theme/current"


def test_a_theme_is_read_with_its_mode(folder):
    write_theme(folder, name="night", mode="light")
    found = theme.desktop_palette()
    assert found == theme.Palette(name="night", dark=False, ui=NIGHT)


def test_the_pickers_base_theme_is_matched_too(folder):
    write_theme(folder, name="genfukei")
    found = theme.desktop_palette()
    assert found == theme.Palette(name="genfukei", dark=True, ui=NIGHT)


@pytest.mark.parametrize(
    "fields",
    [{"version": 2}, {"mode": "dim"}, {"mode": None}, {"ui": "#ffffff"},
     {"ui": ["#ffffff"]}],
    ids=["version", "mode", "no-mode", "ui-string", "ui-list"],
)
def test_unusable_files_keep_seitos_own(folder, fields):
    write_theme(folder, **fields)
    assert theme.desktop_palette() is None


def test_broken_json_keeps_seitos_own(folder):
    folder.mkdir()
    (folder / "colors.json").write_text("{not json")
    assert theme.desktop_palette() is None


@pytest.mark.parametrize(
    "data",
    [{"version": 1}, {"version": 1, "mode": "dark", "ui": NIGHT}],
    ids=["only-version", "no-name"],
)
def test_missing_keys_keep_seitos_own(folder, data):
    folder.mkdir()
    (folder / "colors.json").write_text(json.dumps(data))
    assert theme.desktop_palette() is None


def test_only_valid_colors_are_kept(folder):
    write_theme(folder, ui={
        "accent": "#7AA2F7", "surface": "1f2335", "text": "#c0caf5ff",
        "error": 12, "bg": None, "unknown": "#000000",
    })
    assert theme.desktop_palette().ui == {"accent": "#7aa2f7"}


@pytest.mark.parametrize(
    "ui", [{}, {"accent": "7aa2f7", "surface": None}],
    ids=["empty", "invalid"],
)
def test_a_file_without_a_usable_color_keeps_seitos_own(folder, ui):
    # Its mode alone would still switch light to dark and redo the tints.
    write_theme(folder, ui=ui)
    assert theme.desktop_palette() is None


# --- Strength rule ----------------------------------------------------------


def test_own_tokens_without_a_theme():
    assert theme.tokens(dark=False) == theme.TOKENS_LIGHT
    assert theme.tokens(dark=True) == theme.TOKENS_DARK
    assert set(theme.TOKENS_LIGHT) == set(theme.TOKENS_DARK)
    # A copy, so a caller can't change Seito's own colors.
    theme.tokens(dark=True)["text"] = "#000000"
    assert theme.TOKENS_DARK["text"] == "#ececf1"


def test_own_tokens_are_readable():
    assert_readable(theme.TOKENS_LIGHT)
    assert_readable(theme.TOKENS_DARK)


def test_the_themes_mode_wins():
    assert theme.tokens(dark=False, palette=palette())["window"] == (
        theme.themed_tokens(palette())["window"]
    )
    light = theme.tokens(dark=True, palette=palette(DAY, dark=False))
    assert light["right"] == theme.TOKENS_LIGHT["right"]


def test_accents_take_the_theme_in_full():
    tokens = theme.themed_tokens(palette())
    assert tokens["accent_bg"] == tokens["accent"] == NIGHT["accent"]
    assert tokens["on_accent"] == NIGHT["on_accent"]


@pytest.mark.parametrize(
    ("token", "role"),
    [("window", "bg"), ("surface", "surface"), ("raised", "surface_alt"),
     ("border", "border"), ("divider", "frame"), ("toggle_on", "selection")],
)
def test_the_rest_takes_a_tint_of_the_theme(token, role):
    tokens = theme.themed_tokens(palette())
    own = theme.TOKENS_DARK[token]
    assert tokens[token] == theme.blend(own, NIGHT[role], theme.BASE_STRENGTH)
    assert tokens[token] != NIGHT[role]


def test_the_page_stays_gray_under_a_blue_theme():
    tokens = theme.themed_tokens(palette())
    for token in ("window", "surface", "raised"):
        red, _green, blue = theme._rgb(tokens[token])
        assert blue - red <= 12, (token, tokens[token])


def test_right_and_late_keep_seitos_own():
    tokens = theme.themed_tokens(palette())
    assert tokens["right"] == theme.TOKENS_DARK["right"]
    assert tokens["late"] == theme.TOKENS_DARK["late"]


def test_a_partial_theme_keeps_seitos_own_for_the_rest():
    tokens = theme.themed_tokens(palette({"accent": "#7aa2f7"}))
    assert tokens["accent"] == "#7aa2f7"
    for token in ("window", "surface", "text", "muted", "wrong"):
        assert tokens[token] == theme.TOKENS_DARK[token]


def test_tints_are_laid_over_the_themed_surface():
    tokens = theme.themed_tokens(palette())
    for tint, color in theme.TINTS.items():
        assert tokens[tint] == theme.blend(
            tokens["surface"], tokens[color], theme.TINT_SHARE,
        )


def test_chart_colors_follow_the_tokens():
    assert theme.chart_colors(dark=False) is theme.CHART_LIGHT
    assert theme.chart_colors(dark=True) is theme.CHART_DARK
    colors = theme.chart_colors(dark=False, palette=palette())
    tokens = theme.themed_tokens(palette())
    assert (colors.surface, colors.muted) == (
        tokens["surface"], tokens["muted"],
    )
    assert colors.modes[Mode.SRS] == NIGHT["accent"]
    assert colors.modes[Mode.RANGE] == NIGHT["highlight"]
    assert colors.modes[Mode.DIFFICULT] == theme.CHART_DARK.modes[Mode.DIFFICULT]


@pytest.mark.parametrize(
    ("dark", "ui"), [(False, None), (True, None), (True, NIGHT), (False, DAY)],
    ids=["light", "dark", "themed-dark", "themed-light"],
)
def test_the_chart_line_reads_but_stays_below_the_markers(dark, ui):
    found = None if ui is None else palette(ui, dark)
    colors = theme.chart_colors(dark, found)
    tokens = theme.tokens(dark, found)
    surface, muted = tokens["surface"], tokens["muted"]
    assert colors.muted == muted
    assert colors.line == theme.blend(surface, muted, theme.CHART_LINE_SHARE)
    line = theme.contrast(colors.line, surface)
    assert line >= 2.5
    for color in colors.modes.values():
        assert line < theme.contrast(color, surface), color


# --- Contrast guard ---------------------------------------------------------


@pytest.mark.parametrize(
    ("ui", "dark"), [(NIGHT, True), (DAY, False)], ids=["dark", "light"],
)
def test_themed_text_is_readable(ui, dark):
    assert_readable(theme.themed_tokens(palette(ui, dark)))


def test_dim_text_steps_toward_the_bright_text():
    ui = {**NIGHT, "dim": "#3b4261"}
    tokens = theme.themed_tokens(palette(ui))
    own = theme.blend(theme.TOKENS_DARK["muted"], ui["dim"], theme.BASE_STRENGTH)
    assert tokens["muted"] != own
    assert tokens["muted"] == theme.legible(
        own,
        [tokens["window"], tokens["surface"], tokens["raised"]],
        ui["text_bright"],
    )
    assert_readable(tokens)


def test_an_accent_nothing_can_save_falls_back_to_seitos_own():
    ui = {**NIGHT, "accent": "#1f2335", "text_bright": "#1f2335"}
    tokens = theme.themed_tokens(palette(ui))
    assert tokens["accent"] == theme.TOKENS_DARK["accent"]
    # The fill still takes the theme; its text picks whatever reads on it.
    assert tokens["accent_bg"] == "#1f2335"
    assert theme.contrast(tokens["on_accent"], "#1f2335") >= theme.LEGIBLE


def test_a_readable_error_is_taken_in_full():
    ui = {**NIGHT, "error": "#ff9eae"}
    assert theme.themed_tokens(palette(ui))["wrong"] == "#ff9eae"


def test_an_unreadable_error_keeps_seitos_own():
    ui = {**NIGHT, "error": "#5a2030"}
    assert theme.themed_tokens(palette(ui))["wrong"] == theme.TOKENS_DARK["wrong"]


def test_legible_steps_until_the_text_reads():
    assert theme.legible("#ffffff", ["#000000"], "#000000") == "#ffffff"
    stepped = theme.legible("#333333", ["#000000"], "#ffffff")
    assert stepped not in (None, "#333333")
    assert theme.contrast(stepped, "#000000") >= theme.LEGIBLE
    assert theme.legible("#333333", ["#000000"], "#222222") is None


# --- Session strip ----------------------------------------------------------


@pytest.mark.parametrize(
    ("ui", "dark"),
    [(NIGHT, True), (DAY, False),
     ({**NIGHT, "shade": NIGHT["surface"]}, True),
     ({**DAY, "shade": DAY["surface"]}, False),
     ({**NIGHT, "surface": "#000000", "shade": "#000000"}, True)],
    ids=["dark", "light", "dark-flat", "light-flat", "black"],
)
def test_empty_slots_stay_visible_on_the_card(ui, dark):
    tokens = theme.themed_tokens(palette(ui, dark))
    own = theme.TOKENS_DARK if dark else theme.TOKENS_LIGHT
    needed = theme.contrast(own["slot"], own["surface"])
    assert theme.contrast(tokens["slot"], tokens["surface"]) >= needed


def test_answer_states_have_a_color():
    assert set(theme.STATE_COLORS.values()) <= set(theme.TOKENS_DARK)
