# Speech_Resumer

An NVDA add-on that saves your reading position whenever spoken texts are interrupted, without modifying NVDA's speech sequence or synthesizer pronunciation, and lets you resume and navigate interrupted speech streams.

- **Author:** Saif Aldeen
- **Version:** 1.1.1
- **NVDA Compatibility:** 2023.3 or later (last tested on 2026.3.1)
- **Package:** `Speech_Resumer-1.1.1.nvda-addon`

## Features

- **Pronunciation-safe tracking:** Passively observes speech timing, native `IndexCommand` markers (`synthIndexReached`), and completion events without modifying the speech sequence or injecting callbacks.
- **Interrupted speech stack:** Tracks up to 30 interrupted texts (at least 18 characters and 4 words), filtering out short UI noise like buttons and timestamps.
- **Context-aware resume:**
  - Press `Ctrl` to stop reading, then press `NVDA+Alt+Z` to resume that same text from where you stopped.
  - Interrupted by another text or pressing `NVDA+Alt+Z` during reading saves your current progress and jumps straight back to the previous interrupted text.
  - If a short text (too short for history, e.g. a button label or timestamp) interrupts reading, it is treated exactly like an explicit `Ctrl` pause: `NVDA+Alt+Z` continues the interrupted text from where it stopped instead of stepping back.
  - Press `NVDA+Alt+X` to step forward again.
- **Word-boundary buffer & text-aware pacing:** Resumes 0.90 seconds before the conservatively estimated stop offset (snapped backward to the nearest word start), accounting for expanded symbols/emojis and ignoring combining diacritics (tashkeel).
- **Persistent per-synthesizer calibration:** Measures and saves both speaking speed and punctuation pause duration independently per synthesizer, voice, and speech rate across restarts.

## Default Shortcuts

Reassignable in NVDA **Input Gestures** under the **Speech** category:

- `NVDA+Alt+Z`: Resume previous interrupted text (or resume current `Ctrl`-paused text)
- `NVDA+Alt+X`: Resume next interrupted text

## Settings

In NVDA **Settings -> Speech_Resumer**:

- **Return to the end of history when a new item is spoken** (enabled by default): Moves the history cursor to the newest item whenever new substantial speech is queued; uncheck to keep browsing from your current cursor position.

## Development & Tests

```powershell
python -m unittest discover -s tests -v
```

## License

GNU General Public License v2.0 or later (`GPL-2.0-or-later`) — see [LICENSE](LICENSE).
