# Seito

Desktop app for learning the 1,000 most common Japanese words. It shows a word in English, you type it in Japanese, and spaced repetition decides when each word comes back. Seito (生徒) means student.

![A session: the start screen, a right answer, a wrong one with the correct form shown large, then the results](images/gtk-light-session.gif)

It runs on Linux with GTK 4 and libadwaita, and on Windows with Qt. Progress stays on the machine in one SQLite file.

## What it does

- Five groups of 200 by frequency: Beginner (1-200), Elementary, Intermediate, Advanced and Expert (801-1000).
- **Spaced repetition** (SRS) asks today's reviews first, then new words from the checked groups, most common first, at most 10 new a day. A session is 20 words by default, 1 to 100.
- **Word range** drills any stretch of the list by rank, both ends included, in random order.
- **Difficult words** drills the words you get right less than 70% of the time, the weakest when they don't all fit.
- Type the answer in kana or kanji and press Enter. The previous word stays on screen with its correct form, in large type if you got it wrong.
- A missed word comes back after two to seven others until it is typed right. Only the first try each day is graded.
- The timer is off by default and works in all three modes. Each word gets 15 seconds on Easy, 10 on Medium (the default) or 5 on Hard.
- When the time runs out the answer counts as late and the word comes back like a missed one. Late answers are counted apart from mistakes but never as right, so a word you keep running out of time on ends up among the difficult words.
- Hiragana and katakana count the same, as do full-width and half-width characters.
- Some prompts fit more than one word: "who" takes 誰 or どなた. Either counts as right, but if you typed the other one, the asked word comes back until you type it.
- Stop ends a session early and keeps the answers so far, as does closing the window.
- A sound plays for each right, wrong and late answer.
- Words lists every word with its status, accuracy, next review and ease. Search takes kanji, kana, English or a rank, and the list filters by status and group.
- Progress shows the words studied, mastered (review gap of 21 days or more), due and difficult, overall accuracy, a chart of each session's success rate and the full session history with mistakes and late answers.

![Progress in dark mode: the counts, success per session marked by kind of session, and the history](images/gtk-dark-progress.png)

## How it works

### Scheduling

SM-2, counted in calendar days:

- The first right answer makes a word due again in 1 day, the second in 6. After that the interval is multiplied by the word's ease and rounded up, up to 365 days.
- Ease starts at 2.5. A right answer leaves it where it is (SM-2 quality 4), so intervals don't run away.
- A wrong answer starts the word over: ease down by 0.2, never below 1.3. It stays due today until it is typed right, then it is due tomorrow.
- A late answer does the same, but leaves its ease alone.
- A word still not typed right by midnight is an ordinary review the next day.
- Range and difficult drills only move words that are new or already due. Extra practice never pushes a review further out.

### One core, two front ends

- The core in `seito/` is plain Python: the word list, scheduling, sessions, storage, the chart and the import. It needs matplotlib, plus pygame-ce or pygame for the sounds (`python-pygame` on Arch).
- On Linux the window is GTK 4 with libadwaita (`ui_gtk.py`). On Windows, and on Linux without GTK 4.12 and libadwaita 1.5, it is PySide6 (`ui_qt.py`). `--ui gtk` or `--ui qt` picks one.

![The Qt version, here on Linux, after a wrong answer](images/qt-light-wrong.png)

### Where progress is kept

- Progress, the session history and the last settings are in `seito.db` in the user data folder:
  - Linux: `$XDG_DATA_HOME/seito`, by default `~/.local/share/seito`
  - Windows: `%LOCALAPPDATA%\seito`
  - macOS: `~/Library/Application Support/seito`
- `--data-dir DIR` or the `SEITO_DATA_DIR` variable points it somewhere else.

## Try it

```sh
python main.py --demo
```

The demo makes four weeks of made-up study history in a temporary folder and deletes it on exit. It never reads or writes your own progress. The screenshots are from the demo.

## Install

```sh
git clone https://github.com/marek-ryan/japanese-vocabulary-app
cd japanese-vocabulary-app
```

**Arch** uses the system Python, no pip:

```sh
sudo pacman -S --needed python-gobject python-cairo gtk4 libadwaita \
    python-matplotlib python-pygame noto-fonts-cjk
python main.py
```

**Debian 13+ and Ubuntu 24.04+:**

```sh
sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1 \
    python3-venv fonts-noto-cjk
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python main.py
```

**Fedora:**

```sh
sudo dnf install python3-gobject python3-cairo gtk4 libadwaita \
    google-noto-sans-cjk-fonts
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python main.py
```

**Windows**, Python 3.10 or newer:

```bat
py -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\pythonw main.py
```

`pythonw` starts it without a console window.

**Older Linux** (Debian 12, Ubuntu 22.04, or no GTK 4) gets the Qt version:

```sh
sudo apt install python3-venv libxcb-cursor0 fonts-noto-cjk
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt "PySide6-Essentials!=6.12.0"
.venv/bin/python main.py
```

PySide6 6.12.0 crashes on Python 3.10 and 3.11 on Linux, so pip skips it.

In a venv, run the commands in this README with `.venv/bin/python` (`.venv\Scripts\python` on Windows) in place of `python`.

## Japanese input

- Linux: fcitx5 or IBus with Mozc (`fcitx5-mozc`, `ibus-mozc`).
- The PySide6 wheel from pip has an input plugin for IBus but not for fcitx5, so the Qt version on Linux needs IBus.
- Windows: the Microsoft IME. Add Japanese under Settings, Time & language.
- With an IME the first Enter confirms the conversion and the second one submits the answer.

## Coming from the old version

The old app kept progress in `data/words.db` and `data/user_data.csv` inside its clone. Copy `data/` out of the old clone before updating it, then:

```sh
python main.py --import-from path/to/old/data --dry-run   # report only
python main.py --import-from path/to/old/data
```

The import copies the files first and reads only the copies, so the old folder is never changed. Words whose readings were corrected keep their progress. A data folder takes one import.

## Tests

With pytest installed (`python-pytest` on Arch, `.venv/bin/pip install pytest` in a venv). The GTK tests also need Xvfb (`xorg-server-xvfb` on Arch, `xvfb` on Debian and Ubuntu):

```sh
python -m pytest
xvfb-run -a -s "-screen 0 1400x1000x24" \
    env GDK_BACKEND=x11 python -m pytest tests/test_ui_gtk.py
```

CI runs them on Ubuntu and Windows.

## Limits

- Developed and tested on Linux. Windows runs the same Qt code and its tests run in CI, but it hasn't been tried by hand yet. macOS should work through Qt too and has not been tried.

## License

MIT
