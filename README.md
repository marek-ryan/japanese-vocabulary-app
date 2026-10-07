# Seito

Desktop app for learning the 1,000 most common Japanese words. It shows a word in English, you type it in Japanese, and spaced repetition decides when each word comes back. Seito (生徒) means student.

![A session: the start screen, a right answer, a wrong one with the correct form shown large, then the results](images/gtk-light-session.gif)

It runs on Linux with GTK 4 and libadwaita and on Windows with Qt. Progress stays on the machine in one SQLite file.

## What it does

![Start screen with today's reviews and new words, the three kinds of session and the groups new words come from](images/gtk-light-start.png)

- The words are a list of the 1,000 most common Japanese words, most common first, in five groups of 200: Beginner (1-200), Elementary, Intermediate, Advanced and Expert (801-1000).
- **Spaced repetition** (SRS) asks the reviews due today first, then fills the session with new words from the groups you tick, most common first. It starts at most 10 new words a day. Words first met in a drill count towards the 10 and come back for review the next day, so a long drill of new words fills the next few sessions with reviews. A session is 20 words by default, anything from 1 to 100.
- **Word range** drills any stretch of the list by rank, for example 1 to 50, both ends included, in random order.
- **Difficult words** drills the words you get right less than 70% of the time, in random order. When there are more than fit in a session, the weakest are picked. The first answer to each word counts towards its accuracy, so practice can take it off the list.
- Type the answer in kana or kanji and press Enter. The next word shows straight away. The previous one stays on screen with its correct form, in large type if you got it wrong.
- A missed word comes back three words later, until it is typed right. Only the first try at a word counts for its schedule.
- Katakana counts for a word written in hiragana, full-width and half-width characters count the same, and spaces around the answer are ignored. An empty Enter does nothing.
- Some prompts fit more than one word, and any of them is right: "who" takes 誰 (だれ) or どなた, "breakfast" 朝ご飯 or 朝食. Spaced repetition never puts two such words in one session. Typing the other word moves the asked word's schedule only while the other one hasn't been studied, so in the end each word is learned by typing it.
- Stop ends a session early and keeps the answers so far. Closing the window in the middle of a session does the same.
- A sound plays for each right and wrong answer, and a new one cuts off the last. Without an audio device Seito stays silent.
- Progress shows the words studied, mastered (review gap of 21 days or more), due and difficult, a chart of every session's success rate, and the session history. The chart follows the light or dark theme.

![Progress in dark mode: the counts, success per session marked by kind of session, and the history](images/gtk-dark-progress.png)

## How it works

### Scheduling

SM-2, counted in calendar days:

- The first right answer makes a word due again in 1 day, the second in 6. After that the interval is multiplied by the word's ease and rounded up, up to 365 days.
- Ease starts at 2.5. A right answer leaves it where it is (SM-2 quality 4), so intervals don't run away.
- A wrong answer starts the word over: due tomorrow, ease down by 0.2, never below 1.3.
- A word is due for the whole of its day, so a morning session finds everything due that day.
- Range and difficult drills only move words that are new or already due. Extra practice never pushes a review further out. In a difficult drill the first answer to each of the other words still counts towards its accuracy.

### One core, two front ends

- The core in `seito/` is plain Python: the word list, scheduling, sessions, storage, the chart and the import. It needs matplotlib, plus pygame-ce or pygame for the sounds (`python-pygame` on Arch).
- On Linux the window is GTK 4 with libadwaita (`ui_gtk.py`). On Windows, and on Linux without GTK 4, it is PySide6 (`ui_qt.py`). `--ui gtk` or `--ui qt` picks one. They share their wording through `labels.py`.
- Both put the chart in their own matplotlib canvas and never use pyplot, so closing the window ends the process, Progress open or not.
- An error in a button handler shows up in a dialog instead of leaving the button dead. A data folder that can't be read or saved to is reported the same way.
- Closing the window, Ctrl+C or a SIGTERM from a logout all save the session in progress.

![The Qt version, here on Linux, after a wrong answer](images/qt-light-wrong.png)

### Where progress is kept

- Progress, the session history and the last settings are in `seito.db` in the user data folder:
  - Linux: `$XDG_DATA_HOME/seito`, by default `~/.local/share/seito`
  - Windows: `%LOCALAPPDATA%\seito`
  - macOS: `~/Library/Application Support/seito`
- `--data-dir DIR` or the `SEITO_DATA_DIR` variable points it somewhere else. The folder is only made on the first save.
- In the GTK version, starting Seito again on the same folder brings up the window already open. Another folder gets a window of its own.

### Progress from the old version

The old versions kept progress in `data/words.db` and `data/user_data.csv` inside the clone. Copy that `data/` folder somewhere outside the clone before updating it, since the new version no longer tracks those files. Then point Seito at the copy:

```sh
python main.py --import-from path/to/old/data --dry-run   # report only
python main.py --import-from path/to/old/data
```

- The files are copied to `legacy/<date>-<time>/` in the data folder and each copy is checked against its original by SHA-256. Only the copies are read, and the data folder has to be outside the old one.
- Words are matched by their Japanese and English, so they survive the reading fixes in the list. A word that matches nothing is not imported: it is listed in the report, noted in `seito.db` and kept in the legacy copy.
- Old sessions keep their kind: range drill, spaced repetition or difficult words. A date or number that can't be read, or a `user_data.csv` that isn't UTF-8, stops the import before your progress is changed; the copies stay in `legacy/`.
- The old app raised a word's ease on every right answer. The import lowers it to the starting 2.5 and caps review gaps at 365 days, as for any other word.
- If the old app stopped in the middle of a write, its `words.db-journal` is copied too, and the import reads `words.db` as it was last saved, the way SQLite would restore it. The old folder and the kept copies stay as they were.
- A data folder takes one import. Running it again changes nothing.

## Try it

```sh
python main.py --demo
```

The demo makes four weeks of made-up study history in a temporary folder and deletes it on exit. It never reads or writes your own progress. The screenshots are from the demo, and `scripts/make_screenshots.py` takes them again.

## Install

From a clone of the repo.

**Arch** uses the system Python, no pip:

```sh
sudo pacman -S --needed python-gobject python-cairo gtk4 libadwaita python-matplotlib python-pygame noto-fonts-cjk
python main.py
```

**Debian 13+ and Ubuntu 24.04+:**

```sh
sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1 python3-venv
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python main.py
```

**Fedora:**

```sh
sudo dnf install python3-gobject python3-cairo gtk4 libadwaita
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

**Linux without GTK 4:** `pip install PySide6-Essentials` in the venv. Seito then falls back to Qt by itself, and `--ui qt` forces it.

With a venv, run the commands in this README with `.venv/bin/python` (`.venv\Scripts\python` on Windows) in place of `python`.

Kana and kanji need a Japanese font. On Linux that is `noto-fonts-cjk` (Arch), `fonts-noto-cjk` (Debian, Ubuntu) or `google-noto-sans-cjk-fonts` (Fedora). Seito asks for the Japanese forms by name, so kanji are not drawn from a Chinese or Korean font.

## Japanese input

- Linux: fcitx5 or IBus with Mozc (`fcitx5-mozc`, `ibus-mozc`).
- The PySide6 wheel from pip has an input plugin for IBus but not for fcitx5, so the Qt version on Linux needs IBus.
- Windows: the Microsoft IME. Add Japanese under Settings, Time & language.
- With an IME the first Enter confirms the conversion and the second one submits the answer.

## Tests

```sh
pytest
```

From the repo root, with pytest installed: `python-pytest` on Arch, `.venv/bin/pip install pytest` in a venv. The core tests cover the word list, scheduling, sessions, storage, the import and the command line. The Qt tests run the real window offscreen, whatever `QT_QPA_PLATFORM` the desktop sets, and send Japanese the way an IME does, as input method commits. Without PySide6 they are skipped.

The GTK tests click and type through XTest, so they need an X server:

```sh
xvfb-run -a -s "-screen 0 1400x1000x24" env GDK_BACKEND=x11 pytest tests/test_ui_gtk.py
```

Every test gets its own home and data folders in a temp dir, and an exception in any button handler fails it. CI runs the core and Qt tests on Ubuntu and Windows, and the GTK tests on Ubuntu under Xvfb.

`python scripts/check_buttons.py` starts the real app on its own Xvfb displays and clicks through every control of both versions with XTest, at two screen sizes. It needs Xvfb, dbus-daemon, python-xlib and Pillow (`pip install python-xlib pillow`).

## Limits

- Developed and tested on Linux. Windows runs the same Qt code and its tests run in CI, but it hasn't been tried by hand yet. macOS should work through Qt too and has not been tried.

## Licence

MIT
