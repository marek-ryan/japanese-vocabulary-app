# Seito

Desktop app for learning the 1,000 most common Japanese words. It shows a word in English, you type it in Japanese, and spaced repetition decides when each word comes back. Seito (生徒) means student.

![A session: the start screen, a right answer, a wrong one with the typed answer in red, then the results](images/gtk-dark-session.gif)

Runs on Linux and Windows. Progress stays on your machine in one SQLite file.

## What it does

- Five groups of 200 words, ranked by how common they are: Beginner (1-200), Elementary, Intermediate, Advanced and Expert (801-1000).
- Three study modes:
  - **Spaced repetition** (SRS) starts with the words due today, then adds up to 10 new words a day from the groups you tick, most common first. Sessions are 20 words by default, 1 to 100.
  - **Word range** drills any part of the list in random order, for example words 31 to 50, both ends included.
  - **Difficult words** drills the words you get right less than 70% of the time. If too many qualify, it takes the weakest.
- One window holds the start, study and results pages. The start page puts today's due and new counts and the last sessions beside the study options. While you study, the prompt runs across the top, with the previous word and this session's tally under it. The results page lists every word you missed and shows each word of the session with its reading.
- Type the answer in kana or kanji and press Enter. Hiragana and katakana count the same, as do full-width and half-width characters. The previous word stays on screen in large type with its reading, your answer and a short verdict. After a wrong answer, what you typed is in red.
- A word you get wrong is asked again two to seven words later and keeps coming back until you type it right. Only your first try at a word each day counts toward its schedule and its accuracy.
- Some prompts have more than one right answer: "who" takes 誰 or どなた, and either is accepted. If you typed the one the prompt was not asking for, the asked word comes back until you type it.
- An optional timer works in all three modes: 15 seconds a word on Easy, 10 on Medium (the default) or 5 on Hard. It starts switched off.
- When time runs out the answer counts as late, and the word comes back like a wrong one. Late answers never count as right, so words you are too slow on end up among the difficult words.
- A sound plays for each right, wrong and late answer. Stopping early or closing the window keeps the answers given so far.
- The **Words** screen lists every word with its status (new, learning, due, difficult or mastered), accuracy, next review and ease (how fast its review gap grows). Search takes kanji, kana, English or a rank. A row of buttons picks studied, due, difficult, mastered, new or all words, and a menu narrows them to one group.
- The **Progress** screen shows how many words are studied, mastered, due and difficult, the overall accuracy and the number of late answers. A chart under them tracks each session's success rate, and the history below lists every session with its mistakes and late answers. A word counts as mastered once its review gap is 21 days or more.
- On Linux the colors match the desktop theme when a theme picker writes it as `colors.json` into `$THEME_CURRENT`, by default `~/.local/state/theme/current`. Accents take the theme's colors in full and everything else only a tint of them, and a theme switch shows at once. Without that file, and on Windows, Seito keeps its own light and dark colors.

![The Words screen: the demo's studied words with their status, accuracy and next review](images/gtk-dark-words.png)

## Try it

```sh
python main.py --demo
```

The demo fills a temporary folder with four weeks of made-up study history and deletes it on exit, leaving your own progress alone. The screenshots are from it.

![Progress: the counts, success per session marked by kind of session, and the history](images/gtk-dark-progress.png)

## How scheduling works

The schedule is SM-2, counted in calendar days.

- Right answers make a word due again in 1 day, then 6, then the last gap times its ease, up to 365 days.
- A wrong answer starts the word over and lowers its ease, so its gaps grow more slowly. A late answer starts it over and leaves the ease alone.
- Either way the word stays due today until you type it right, then it is due tomorrow.
- Range and difficult drills only reschedule words that are new or already due, so extra practice does not delay a review.

![The Qt version, here on Linux, after a wrong answer](images/qt-dark-wrong.png)

## Where progress is kept

- Progress, history and the last settings live in `seito.db` in the user data folder:
  - Linux: `$XDG_DATA_HOME/seito`, by default `~/.local/share/seito`
  - Windows: `%LOCALAPPDATA%\seito`
  - macOS: `~/Library/Application Support/seito`
- `--data-dir DIR` or the `SEITO_DATA_DIR` variable points it somewhere else.

## Install

On Linux the window is GTK 4 with libadwaita. Windows, and Linux without GTK 4.12 and libadwaita 1.5 or newer, get the Qt version (PySide6). `--ui gtk` or `--ui qt` picks one.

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

**Older Linux** (Debian 12, Ubuntu 22.04 or no GTK 4) gets the Qt version:

```sh
sudo apt install python3-venv libxcb-cursor0 fonts-noto-cjk
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt "PySide6-Essentials!=6.12.0"
.venv/bin/python main.py
```

In a venv, run the commands in this README with `.venv/bin/python` (`.venv\Scripts\python` on Windows) in place of `python`.

## Japanese input

- Linux: fcitx5 or IBus with Mozc (`fcitx5-mozc`, `ibus-mozc`). The Qt version on Linux needs IBus, since PySide6 from pip does not work with fcitx5.
- Windows: the Microsoft IME. Add Japanese under Settings, Time & language.
- With an IME the first Enter confirms the conversion and the second one submits the answer.

## Limits

- Developed on Linux. Windows runs the same Qt code and macOS should too, but neither has been tried by hand yet.

## Coming from the old version

If you used the old version, copy the `data/` folder out of its clone before updating it, then run:

```sh
python main.py --import-from path/to/old/data --dry-run   # report only
python main.py --import-from path/to/old/data
```

The old files are left as they are, and each data folder can take only one import.

## License

MIT
