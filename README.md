# Speech_Resumer

An NVDA add-on that saves your reading position whenever spoken texts are interrupted, without modifying NVDA's speech sequence or synthesizer pronunciation, and lets you resume and navigate interrupted speech streams.

- **Author:** Saif Aldeen
- **Version:** 1.0
- **NVDA Compatibility:** 2023.3 or later (last tested on 2026.3.1)
- **Package:** `Speech_Resumer-1.0.nvda-addon`

## Features

- **Pronunciation-safe tracking:** Passively observes speech timing and synthesizer events without splitting strings or injecting mid-utterance callbacks.
- **Interrupted speech stack:** Tracks up to 30 interrupted texts (at least 18 characters and 4 words), filtering out short UI noise like buttons and timestamps.
- **Context-aware resume:**
  - Press `Ctrl` to stop reading, then press `NVDA+Alt+Z` to resume that same text from where you stopped.
  - Interrupted by another text or pressing `NVDA+Alt+Z` during reading saves your current progress and jumps straight back to the previous interrupted text.
  - Press `NVDA+Alt+X` to step forward again.
- **Word-boundary buffer:** Resumes 0.85 seconds before the estimated stop offset, snapped backward to the nearest word start.
- **Per-synthesizer calibration:** Measures actual speaking speed independently per synthesizer, voice, and speech rate, and recalibrates automatically when switching synthesizers.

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

GNU General Public License v3.0 or later (`GPL-3.0-or-later`) — see [LICENSE](LICENSE).
