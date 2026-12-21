# tgsearch — search your Telegram chats

**English** · [Русский](README.ru.md)

Finds words in chats exported from Telegram Desktop ("Export chat history").
It has a simple search window in your browser and a command-line mode.

- Reads both export formats: **HTML** and **JSON**. Works with a single chat, a whole account, or several exports at once.
- The interface is in **English and Russian**: switch with the RU / EN buttons on the search page.
- Runs on **macOS, Windows and Linux**. All it needs is Python 3.8+, with no extra libraries.
- Everything happens **on your computer**; your chats are never sent anywhere. The search window is a page at `127.0.0.1`, reachable only from this computer.

## Download

| System | Archive |
|---|---|
| **Windows** | [⬇ tgsearch-windows.zip](https://github.com/semenchikd231453454324/tgsearch/releases/latest/download/tgsearch-windows.zip) |
| **macOS** | [⬇ tgsearch-macos.zip](https://github.com/semenchikd231453454324/tgsearch/releases/latest/download/tgsearch-macos.zip) |
| **Linux** | [⬇ tgsearch-linux.tar.gz](https://github.com/semenchikd231453454324/tgsearch/releases/latest/download/tgsearch-linux.tar.gz) |

Unpack the archive and open `README_EN.txt` inside: it briefly explains what to do next.
All versions are on the [Releases](https://github.com/semenchikd231453454324/tgsearch/releases) page.

## Setup

1. Download the archive for your system (links above) and unpack it.
   Or use git: `git clone https://github.com/semenchikd231453454324/tgsearch.git`
2. Make sure you have Python 3:
   - **macOS**: usually already installed. If the first launch offers to install "command line developer tools", agree.
   - **Windows**: install it from [python.org/downloads](https://www.python.org/downloads/). During installation tick **Add python.exe to PATH**.
   - **Linux**: usually already installed (`python3`).

## How to export a chat

1. Open **Telegram Desktop** and the chat you need.
2. Click **⋮** (three dots, top right) → **"Export chat history"**.
3. Either format works: HTML or JSON ("machine-readable"). Photos and videos aren't needed for text search.
4. Put the resulting `ChatExport_…` folder next to `tgsearch.py`. The program will find it on its own.

You can add several exports, and the search covers all of them. Just don't keep two copies of the same chat, or every message will be found twice.

## Search window

| System | How to open |
|---|---|
| macOS | double-click `start-macos.command` |
| Windows | double-click `start-windows.bat` |
| Linux | `./start-linux.sh` |
| any system | `python3 tgsearch.py --gui` |

A console window opens (keep it open while you search) along with the search page in your browser.
To stop, close the console window.

Switch the page language with the **RU / EN** buttons in the top right corner; your choice is remembered.
At first the language follows your system settings.

On the page you can match any of the words, search whole words only, filter by sender or date range,
and show the messages around each match. The "open in chat" link takes you to that spot in the export itself (HTML format only).

**If your system won't let the file run:**

- **macOS**, "cannot verify the developer": open *System Settings → Privacy & Security* and click **"Open Anyway"** at the bottom. If it says you don't have permission, run `chmod +x start-macos.command` in Terminal in the program's folder. You can also skip that file: open Terminal in the program's folder and run `python3 tgsearch.py --gui`.
- **Windows**, "Windows protected your PC": click **"More info" → "Run anyway"**.

## How to search

| What to type | What it finds |
|---|---|
| `holiday beach` | messages that contain **both** words |
| `"happy birthday"` | the exact phrase (in quotes) |
| `work` | also "worked" and "homework": words are found inside longer words, which helps with different word endings |

Case doesn't matter. In Russian text, «е» and «ё» count as the same letter.

## Command line

On Windows, type `py` instead of `python3`.

```bash
python3 tgsearch.py holiday --lang en                        # find "holiday" (the export is found automatically)
python3 tgsearch.py ChatExport_2026-11-28 holiday --lang en  # search a specific export
python3 tgsearch.py holiday beach -a                         # any of the words
python3 tgsearch.py cat -w                                   # whole word only, not "category"
python3 tgsearch.py money -f Alice                           # only Alice's messages
python3 tgsearch.py meeting -C 3                             # plus 3 messages before and after
python3 tgsearch.py holiday --since 2024-01-01 --until 2024-12-31
python3 tgsearch.py holiday --count                          # stats: how many, from whom, by year
python3 tgsearch.py holiday -s results.html                  # save the results (.html or .txt)
python3 tgsearch.py                                          # question-and-answer mode, quit with q
```

The command line uses your system language. To always get English, add `--lang en`
or set the environment variable `TGSEARCH_LANG=en`.

| Option | What it does |
|---|---|
| `-a`, `--any` | any of the words is enough (by default all are required) |
| `-w`, `--word` | whole words only |
| `-x WORD`, `--not WORD` | skip messages containing this word |
| `--case` | case-sensitive search |
| `-r`, `--regex` | the query is a regular expression |
| `-f NAME`, `--from NAME` | only messages from this person (part of the name is enough) |
| `--chat CHAT` | only in this chat (for a full account export) |
| `--since DATE`, `--until DATE` | date range: `2024-01-31` or `31.01.2024` |
| `-C N`, `--context N` | show N messages before and after each match |
| `-l N`, `--limit N` | show at most N results |
| `--new` | newest first |
| `--count` | statistics only |
| `-s FILE`, `--save FILE` | save the results to `.txt` or `.html` (`.html` includes links to the original) |
| `--gui` | open the search window in the browser |
| `-p PATH`, `--path PATH` | the export path as a separate option |
| `--lang en` / `--lang ru` | interface language (by default the system language) |

Full help: `python3 tgsearch.py --help --lang en`.

### Where the program looks for an export

1. The path, if you gave one: an export folder, `result.json` or `messages.html`.
2. All exports in the folder next to `tgsearch.py`.
3. The newest `ChatExport_…` / `DataExport_…` folder in `Downloads/Telegram Desktop`.

## Building the release archives

```bash
python3 tools/build_archives.py
gh release create vX.Y dist/* --title "tgsearch X.Y" --notes "what's new"
```

## License

[MIT](LICENSE)
