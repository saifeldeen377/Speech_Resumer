# Pure Python core for the Speech Resumer NVDA add-on.
# Tracks reading progress passively via calibrated timing + synthDoneSpeaking
# without modifying NVDA's speech sequence (zero impact on pronunciation).

from dataclasses import dataclass
import threading
import time


DEFAULT_MIN_CHARS = 18
DEFAULT_MIN_WORDS = 4
DEFAULT_MAX_HISTORY = 30
DEFAULT_CPS = 18.0
MIN_CALIBRATED_CPS = 6.0
MAX_CALIBRATED_CPS = 75.0
MAX_PLAUSIBLE_COMPLETION_CPS = 100.0
MIN_SYNTH_DONE_SECONDS = 0.20
NAV_CANCEL_WINDOW_SECONDS = 1.0
CTRL_CANCEL_WINDOW_SECONDS = 1.0
CHORD_CANCEL_WINDOW_SECONDS = 2.5
REWIND_SECONDS = 0.85
MIN_EFFECTIVE_SPEECH_SECONDS = 0.35


def snap_offset_to_word_start(text: str, offset: int) -> int:
    """Snap a character offset backward to the nearest word boundary."""
    if offset <= 0:
        return 0
    if offset >= len(text):
        return len(text)
    pos = offset
    # If inside a word, walk left until whitespace or start of string
    while pos > 0 and not text[pos - 1].isspace():
        pos -= 1
    # Skip leading spaces at the snapped boundary if we are not at 0
    while pos < len(text) and text[pos].isspace():
        pos += 1
    return pos if pos < len(text) else offset


@dataclass
class SpeechEntry:
    """Represents a substantial spoken sequence and its current character offset."""

    plain_text: str
    items: list
    total_chars: int
    char_offset: int = 0
    completed: bool = False
    awaiting_resume: bool = False
    paused_by_ctrl: bool = False
    parked_overwritten: bool = False
    just_resumed: bool = False


class SpeechResumerManager:
    """Passively tracks active speech progress and switches between interrupted texts."""

    def __init__(
        self,
        min_chars: int = DEFAULT_MIN_CHARS,
        min_words: int = DEFAULT_MIN_WORDS,
        max_history: int = DEFAULT_MAX_HISTORY,
        initial_cps: float = DEFAULT_CPS,
        ignored_command_types: tuple = (),
        lang_command_type=None,
        clock=None,
        return_to_end_on_new_item: bool = True,
    ):
        self._lock = threading.RLock()
        self.min_chars = min_chars
        self.min_words = min_words
        self.max_history = max_history
        self._initial_cps = initial_cps
        self._cps_by_key: dict[str, float] = {}
        self._calibrated_keys: set[str] = set()
        self._active_synth_key: str = "default"
        self._entry_synth_key: str = "default"
        self._ignored_command_types = ignored_command_types
        self._lang_command_type = lang_command_type
        self._clock = clock or time.monotonic
        self._return_to_end_on_new_item = bool(return_to_end_on_new_item)

        self._history: list[SpeechEntry] = []
        self._cursor: int = -1
        self._active_entry: SpeechEntry | None = None
        self._active_start_time: float | None = None
        self._active_base_offset: int = 0
        self._paused_since: float | None = None
        self._paused_accumulated: float = 0.0
        self._resuming_entry: SpeechEntry | None = None
        self._pending_pre_seq: tuple[str, list] | None = None
        self._nav_gesture_pending_at: float | None = None
        self._ctrl_modifier_pending_at: float | None = None
        self._chord_modifier_pending_at: float | None = None
        self._canceled_by_nav_entry: SpeechEntry | None = None
        self._pending_chord_canceled_entry: SpeechEntry | None = None
        self._pending_chord_canceled_at: float | None = None

    def _is_substantial(self, plain_text: str) -> bool:
        stripped = plain_text.strip()
        if len(stripped) < self.min_chars:
            return False
        return len(stripped.split()) >= self.min_words

    def _clean_items(self, sequence: list) -> tuple[str, list]:
        items: list = []
        text_parts: list[str] = []
        for item in sequence:
            if isinstance(item, str):
                items.append(item)
                text_parts.append(item)
            elif not (self._ignored_command_types and isinstance(item, self._ignored_command_types)):
                items.append(item)
        return "".join(text_parts), items

    def _elapsed_active_seconds(self, now: float) -> float:
        if self._active_start_time is None:
            return 0.0
        paused = self._paused_accumulated
        if self._paused_since is not None:
            paused += max(0.0, now - self._paused_since)
        return max(0.0, now - self._active_start_time - paused)

    def _is_nav_gesture_pending(self, now: float) -> bool:
        if self._nav_gesture_pending_at is None:
            return False
        return (now - self._nav_gesture_pending_at) <= NAV_CANCEL_WINDOW_SECONDS

    def _is_ctrl_modifier_pending(self, now: float) -> bool:
        if self._ctrl_modifier_pending_at is None:
            return False
        return (now - self._ctrl_modifier_pending_at) <= CTRL_CANCEL_WINDOW_SECONDS

    def _is_chord_modifier_pending(self, now: float) -> bool:
        if self._chord_modifier_pending_at is None:
            return False
        return (now - self._chord_modifier_pending_at) <= CHORD_CANCEL_WINDOW_SECONDS

    def _clear_pending_chord_locked(self) -> None:
        self._chord_modifier_pending_at = None
        self._pending_chord_canceled_entry = None
        self._pending_chord_canceled_at = None

    def _clear_active_tracking(self) -> None:
        self._active_entry = None
        self._active_start_time = None
        self._paused_since = None
        self._paused_accumulated = 0.0

    def _commit_active_progress(
        self,
        now: float,
        mark_awaiting_resume: bool,
        by_nav: bool = False,
        by_chord: bool = False,
        by_ctrl: bool = False,
    ) -> None:
        entry = self._active_entry
        if entry is None:
            return

        elapsed = self._elapsed_active_seconds(now)
        if elapsed >= MIN_EFFECTIVE_SPEECH_SECONDS:
            cps = self._cps_by_key.get(self._entry_synth_key, self._initial_cps)
            spoken = int(elapsed * cps)
            rewind = int(REWIND_SECONDS * cps)
            raw_offset = self._active_base_offset + max(0, spoken - rewind)
            raw_offset = max(0, min(raw_offset, max(0, entry.total_chars - 10)))
            entry.char_offset = snap_offset_to_word_start(entry.plain_text, raw_offset)
            # Only clear just_resumed on non-navigation pauses/interruptions (e.g. Ctrl),
            # not when pressing NVDA+Alt+Z/X canceled speech right before the script ran.
            if not by_nav and not by_chord:
                entry.just_resumed = False

        if mark_awaiting_resume and not entry.completed:
            entry.awaiting_resume = (
                elapsed >= MIN_EFFECTIVE_SPEECH_SECONDS
                or entry.char_offset > 0
                or entry.just_resumed
            )

        entry.paused_by_ctrl = bool(by_ctrl) and not entry.completed

        if by_nav:
            self._canceled_by_nav_entry = entry
            self._clear_pending_chord_locked()
        elif by_chord:
            self._pending_chord_canceled_entry = entry
            self._pending_chord_canceled_at = now
        else:
            self._canceled_by_nav_entry = None
            self._clear_pending_chord_locked()

        self._clear_active_tracking()

    def mark_nav_gesture_starting(self) -> None:
        """Record that our own navigation gesture is executing before NVDA cancels speech."""
        now = self._clock()
        with self._lock:
            self._nav_gesture_pending_at = now
            self._ctrl_modifier_pending_at = None

    def mark_ctrl_modifier_starting(self) -> None:
        """Record an explicit Ctrl press so NVDA+Alt+Z knows speech was paused intentionally."""
        now = self._clock()
        with self._lock:
            self._ctrl_modifier_pending_at = now
            self._clear_pending_chord_locked()
            self._canceled_by_nav_entry = None

    def mark_chord_modifier_starting(self) -> None:
        """Record a non-Ctrl modifier keydown (NVDA/Alt/Win) that may be starting our chord."""
        now = self._clock()
        with self._lock:
            self._chord_modifier_pending_at = now
            self._ctrl_modifier_pending_at = None

    def clear_pending_chord(self) -> None:
        """Clear pending chord state when another key (such as Down Arrow) executes."""
        with self._lock:
            self._clear_pending_chord_locked()
            self._canceled_by_nav_entry = None
            self._ctrl_modifier_pending_at = None

    def on_synth_changed(self, synth_key: str = "default") -> None:
        """Reset calibration for the newly selected synth so it re-measures immediately."""
        now = self._clock()
        normalized_key = synth_key or "default"
        with self._lock:
            if self._active_entry is not None:
                self._commit_active_progress(now, mark_awaiting_resume=True, by_nav=False)
            self._active_synth_key = normalized_key
            self._cps_by_key.pop(normalized_key, None)
            self._calibrated_keys.discard(normalized_key)

    def observe_pre_speech(self, sequence: list) -> None:
        """Capture clean pre-symbol-processed sequence before SpeechManager queueing."""
        with self._lock:
            if self._resuming_entry is not None:
                self._pending_pre_seq = None
                return
            self._pending_pre_seq = self._clean_items(sequence)

    def observe_speech_queued(
        self,
        sequence: list,
        is_interrupting: bool = False,
        synth_key: str | None = None,
    ) -> None:
        """Activate tracking only once NVDA actually queues the speech to the synth."""
        now = self._clock()
        with self._lock:
            if synth_key:
                self._active_synth_key = synth_key
            pending = self._pending_pre_seq
            self._pending_pre_seq = None

            if self._resuming_entry is not None:
                entry = self._resuming_entry
                entry.awaiting_resume = False
                entry.paused_by_ctrl = False
                entry.parked_overwritten = False
                entry.just_resumed = True
                self._canceled_by_nav_entry = None
                self._ctrl_modifier_pending_at = None
                self._clear_pending_chord_locked()
                self._active_entry = entry
                self._entry_synth_key = self._active_synth_key
                self._active_start_time = now
                self._active_base_offset = entry.char_offset
                self._paused_since = None
                self._paused_accumulated = 0.0
                return

            plain_text, items = (
                pending if pending is not None else self._clean_items(sequence)
            )
            self._canceled_by_nav_entry = None
            self._ctrl_modifier_pending_at = None

            if not self._is_substantial(plain_text):
                # Short UI items do not enter history, but if one uses NOW priority to
                # interrupt active speech without cancelSpeech, save active progress first.
                if is_interrupting:
                    self._clear_pending_chord_locked()
                    if self._active_entry is not None:
                        self._commit_active_progress(now, mark_awaiting_resume=True, by_nav=False)
                return

            self._clear_pending_chord_locked()
            if self._active_entry is not None:
                self._commit_active_progress(now, mark_awaiting_resume=True, by_nav=False)

            interrupted_entry = (
                self._history[self._cursor]
                if (self._return_to_end_on_new_item and 0 <= self._cursor < len(self._history) - 1)
                else None
            )

            normalized = " ".join(plain_text.split())
            for idx, existing in enumerate(list(self._history)):
                if " ".join(existing.plain_text.split()) == normalized:
                    self._history.pop(idx)
                    if self._cursor >= idx:
                        self._cursor -= 1
                    break

            if (
                interrupted_entry is not None
                and interrupted_entry in self._history
                and interrupted_entry is not self._history[-1]
            ):
                self._history.remove(interrupted_entry)
                self._history.append(interrupted_entry)

            entry = SpeechEntry(
                plain_text=plain_text,
                items=items,
                total_chars=len(plain_text),
                char_offset=0,
            )
            self._history.append(entry)
            if len(self._history) > self.max_history:
                overflow = len(self._history) - self.max_history
                self._history = self._history[overflow:]
                self._cursor = max(-1, self._cursor - overflow)

            if self._return_to_end_on_new_item or self._cursor >= len(self._history):
                self._cursor = len(self._history) - 1
            elif self._cursor < 0:
                self._cursor = 0
            else:
                self._history[self._cursor].just_resumed = False
                self._history[self._cursor].parked_overwritten = True

            self._active_entry = entry
            self._entry_synth_key = self._active_synth_key
            self._active_start_time = now
            self._active_base_offset = 0
            self._paused_since = None
            self._paused_accumulated = 0.0

    def observe_outgoing_sequence(
        self,
        sequence: list,
        is_interrupting: bool = False,
        synth_key: str | None = None,
    ) -> None:
        """Combined read-only observer for fallback hooks and unit tests."""
        self.observe_pre_speech(sequence)
        self.observe_speech_queued(
            sequence, is_interrupting=is_interrupting, synth_key=synth_key
        )

    def on_speech_paused(self, paused: bool) -> None:
        now = self._clock()
        with self._lock:
            if self._active_entry is None:
                return
            if paused:
                if self._paused_since is None:
                    self._paused_since = now
            else:
                if self._paused_since is not None:
                    self._paused_accumulated += max(0.0, now - self._paused_since)
                    self._paused_since = None

    def on_speech_canceled(self) -> None:
        now = self._clock()
        with self._lock:
            if self._active_entry is not None:
                by_nav = self._is_nav_gesture_pending(now)
                by_chord = (not by_nav) and self._is_chord_modifier_pending(now)
                by_ctrl = (
                    (not by_nav)
                    and (not by_chord)
                    and self._is_ctrl_modifier_pending(now)
                )
                self._ctrl_modifier_pending_at = None
                self._commit_active_progress(
                    now,
                    mark_awaiting_resume=True,
                    by_nav=by_nav,
                    by_chord=by_chord,
                    by_ctrl=by_ctrl,
                )

    def on_synth_done_speaking(self) -> None:
        now = self._clock()
        with self._lock:
            entry = self._active_entry
            if entry is None:
                return

            elapsed = self._elapsed_active_seconds(now)
            # Drivers like Vocalizer Expressive 2 notify synthDoneSpeaking during cancel()
            # synchronously right as new speech replaces old speech: ignore instantaneous signals.
            if elapsed < MIN_SYNTH_DONE_SECONDS:
                return

            remaining = max(0, entry.total_chars - self._active_base_offset)
            # If the remaining text could not physically have been spoken in this time,
            # speech was truncated silently rather than completed cleanly.
            if remaining >= 20 and (remaining / elapsed) > MAX_PLAUSIBLE_COMPLETION_CPS:
                self._commit_active_progress(now, mark_awaiting_resume=True, by_nav=False)
                return

            if elapsed >= 0.6 and remaining >= 20:
                measured_cps = remaining / elapsed
                clamped = max(MIN_CALIBRATED_CPS, min(MAX_CALIBRATED_CPS, measured_cps))
                key = self._entry_synth_key
                if key not in self._calibrated_keys:
                    self._cps_by_key[key] = clamped
                    self._calibrated_keys.add(key)
                else:
                    prev = self._cps_by_key.get(key, self._initial_cps)
                    self._cps_by_key[key] = (0.65 * prev) + (0.35 * clamped)

            entry.completed = True
            entry.awaiting_resume = False
            self._canceled_by_nav_entry = None
            self._clear_pending_chord_locked()
            self._clear_active_tracking()

            if entry in self._history:
                idx = self._history.index(entry)
                self._history.pop(idx)
                if not self._history:
                    self._cursor = -1
                elif self._cursor >= idx:
                    self._cursor = min(self._cursor - 1, len(self._history) - 1)
                elif self._cursor >= len(self._history):
                    self._cursor = len(self._history) - 1

    def _build_resume_sequence(self, entry: SpeechEntry) -> list:
        offset = max(0, min(entry.char_offset, max(0, entry.total_chars - 1)))
        seq: list = []
        pos = 0
        active_lang = None
        started = False

        for item in entry.items:
            if isinstance(item, str):
                end = pos + len(item)
                if not started:
                    if end <= offset:
                        pos = end
                        continue
                    local_offset = max(0, offset - pos)
                    local_offset = snap_offset_to_word_start(item, local_offset)
                    if active_lang is not None:
                        seq.append(active_lang)
                    tail = item[local_offset:]
                    if tail:
                        seq.append(tail)
                    started = True
                else:
                    seq.append(item)
                pos = end
            else:
                if self._lang_command_type and isinstance(item, self._lang_command_type):
                    active_lang = item
                    if started:
                        seq.append(item)
                elif started:
                    seq.append(item)

        if not seq:
            return list(entry.items)
        return seq

    def prepare_resume_previous(self) -> tuple[SpeechEntry, list] | None:
        """Select the previous interrupted text (or resume Ctrl-paused current) and build its sequence."""
        now = self._clock()
        with self._lock:
            self._nav_gesture_pending_at = None
            self._ctrl_modifier_pending_at = None
            chord_canceled = None
            if (
                self._pending_chord_canceled_entry is not None
                and self._pending_chord_canceled_at is not None
                and (now - self._pending_chord_canceled_at) <= CHORD_CANCEL_WINDOW_SECONDS
            ):
                chord_canceled = self._pending_chord_canceled_entry
            nav_canceled = self._canceled_by_nav_entry or chord_canceled
            self._canceled_by_nav_entry = None
            self._clear_pending_chord_locked()

            if not self._history:
                return None

            if self._cursor < 0 or self._cursor >= len(self._history):
                self._cursor = len(self._history) - 1

            active_entry = self._active_entry
            if active_entry is not None:
                self._commit_active_progress(now, mark_awaiting_resume=True, by_nav=True)

            current = self._history[self._cursor]
            was_actively_speaking = (active_entry is current) or (nav_canceled is current)

            # With multiple items in history, resume current only on explicit Ctrl pause
            # or when parked under a disabled return_to_end setting; otherwise step back
            # even if a silent UI noise/FocusLoss canceled current earlier.
            should_resume_current = (
                not was_actively_speaking
                and not current.just_resumed
                and (
                    current.paused_by_ctrl
                    or current.parked_overwritten
                    or (self._cursor == 0 and current.awaiting_resume)
                )
            )
            if should_resume_current:
                target_idx = self._cursor
            else:
                target_idx = self._cursor - 1

            if target_idx < 0:
                return None

            self._cursor = target_idx
            target = self._history[target_idx]
            return target, self._build_resume_sequence(target)

    def prepare_resume_next(self) -> tuple[SpeechEntry, list] | None:
        """Step forward in the interrupted speech stack and build the resume sequence."""
        now = self._clock()
        with self._lock:
            self._nav_gesture_pending_at = None
            self._ctrl_modifier_pending_at = None
            self._canceled_by_nav_entry = None
            self._clear_pending_chord_locked()

            if not self._history:
                return None

            if self._active_entry is not None:
                self._commit_active_progress(now, mark_awaiting_resume=True, by_nav=True)

            target_idx = self._cursor + 1
            if target_idx < 0 or target_idx >= len(self._history):
                return None

            self._cursor = target_idx
            target = self._history[target_idx]
            return target, self._build_resume_sequence(target)

    def begin_resuming(self, entry: SpeechEntry) -> None:
        with self._lock:
            self._resuming_entry = entry

    def end_resuming(self) -> None:
        with self._lock:
            self._resuming_entry = None

    @property
    def history(self) -> list[SpeechEntry]:
        with self._lock:
            return list(self._history)

    @property
    def cursor(self) -> int:
        with self._lock:
            return self._cursor

    @property
    def calibrated_cps(self) -> float:
        with self._lock:
            return self._cps_by_key.get(self._active_synth_key, self._initial_cps)

    @property
    def return_to_end_on_new_item(self) -> bool:
        with self._lock:
            return self._return_to_end_on_new_item

    def set_return_to_end_on_new_item(self, enabled: bool) -> None:
        with self._lock:
            self._return_to_end_on_new_item = bool(enabled)
