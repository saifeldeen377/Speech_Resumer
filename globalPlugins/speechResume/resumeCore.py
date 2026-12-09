# Pure Python core for the Speech Resumer NVDA add-on.
# Tracks reading progress passively via per-synth calibrated CPS + pause duration,
# cost-weighted text mapping, native synthIndexReached events, and synthDoneSpeaking
# without modifying NVDA's speech sequence.

from dataclasses import dataclass, field
import threading
import time
import unicodedata


DEFAULT_MIN_CHARS = 18
DEFAULT_MIN_WORDS = 4
DEFAULT_MAX_HISTORY = 30
DEFAULT_CPS = 18.0
DEFAULT_PAUSE_SECONDS = 0.12
MIN_CALIBRATED_CPS = 6.0
MAX_CALIBRATED_CPS = 75.0
MIN_PAUSE_SECONDS = 0.0
MAX_PAUSE_SECONDS = 0.50
MAX_PLAUSIBLE_COMPLETION_CPS = 100.0
MIN_SYNTH_DONE_SECONDS = 0.20
NAV_CANCEL_WINDOW_SECONDS = 1.0
CTRL_CANCEL_WINDOW_SECONDS = 1.0
CHORD_CANCEL_WINDOW_SECONDS = 2.5
REWIND_SECONDS = 0.90
STARTUP_LATENCY_SECONDS = 0.20
PACE_SAFETY_FACTOR = 0.90
MIN_EFFECTIVE_SPEECH_SECONDS = 0.35
MAX_STORED_CALIBRATIONS = 50
# Delay allowed between a speech cancellation and the short utterance that caused it.
SHORT_TEXT_RESUME_WINDOW_SECONDS = 2.0

_MAJOR_PAUSE_CHARS = frozenset(".!?؟؛…")
_MINOR_PAUSE_CHARS = frozenset(",،:")
_ZERO_WIDTH_CHARS = frozenset("\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\ufeff")
_TATWEEL_CHAR = "\u0640"


def _is_zero_duration_char(ch: str) -> bool:
    """Return True for combining diacritics (tashkeel), tatweel, and zero-width marks."""
    if ch == _TATWEEL_CHAR or ch in _ZERO_WIDTH_CHARS:
        return True
    return unicodedata.category(ch).startswith("M")


def _compute_raw_cost_and_pause_prefixes(text: str) -> tuple[list[float], list[float]]:
    """Compute cumulative effective letter/space cost and normalized punctuation-pause units."""
    n = len(text)
    cost_prefix = [0.0] * (n + 1)
    pause_prefix = [0.0] * (n + 1)
    if n == 0:
        return cost_prefix, pause_prefix

    # Find last non-whitespace index so trailing punctuation at end-of-utterance adds no mid-speech pause.
    last_content_idx = -1
    for idx in range(n - 1, -1, -1):
        if not text[idx].isspace():
            last_content_idx = idx
            break

    total_cost = 0.0
    total_pauses = 0.0
    in_newline_run = False
    in_punct_run = False

    for i, ch in enumerate(text):
        has_more_content = i < last_content_idx
        if ch == "\r":
            # Ignore CR in CRLF; treat standalone CR like a single space break.
            if i + 1 < n and text[i + 1] == "\n":
                pass
            elif not in_newline_run:
                total_cost += 1.0
                in_newline_run = True
            in_punct_run = False
        elif ch == "\n":
            # Newlines in continuous speech act as word separators without punctuation pause.
            if not in_newline_run:
                total_cost += 1.0
                in_newline_run = True
            in_punct_run = False
        elif _is_zero_duration_char(ch):
            pass
        elif ch.isspace():
            total_cost += 1.0
            in_newline_run = False
            in_punct_run = False
        elif ch in _MAJOR_PAUSE_CHARS and has_more_content and (i + 1 < n and text[i + 1].isspace()):
            total_cost += 1.0
            if not in_punct_run:
                total_pauses += 1.0
                in_punct_run = True
            in_newline_run = False
        elif ch in _MINOR_PAUSE_CHARS and has_more_content and (i + 1 < n and text[i + 1].isspace()):
            total_cost += 1.0
            if not in_punct_run:
                total_pauses += 0.45
                in_punct_run = True
            in_newline_run = False
        else:
            total_cost += 1.0
            in_newline_run = False
            in_punct_run = False
        cost_prefix[i + 1] = total_cost
        pause_prefix[i + 1] = total_pauses

    return cost_prefix, pause_prefix


def _sequence_cost_pauses_and_indices(
    items: list,
    lang_command_type=None,
    index_command_type=None,
) -> tuple[float, float, list[tuple[int, int]]]:
    """Return effective character cost, pause units, and (raw_char_offset, index_value) pairs."""
    total_cost = 0.0
    total_pauses = 0.0
    index_points: list[tuple[int, int]] = []
    raw_pos = 0
    seen_text = False
    last_lang = None

    str_indices = [idx for idx, item in enumerate(items) if isinstance(item, str) and item]
    last_str_idx = str_indices[-1] if str_indices else -1

    for idx, item in enumerate(items):
        if isinstance(item, str):
            if item:
                c_pref, p_pref = _compute_raw_cost_and_pause_prefixes(item)
                total_cost += c_pref[-1]
                total_pauses += p_pref[-1]
                raw_pos += len(item)
                if item.strip():
                    seen_text = True
        elif index_command_type is not None and isinstance(item, index_command_type):
            index_val = getattr(item, "index", None)
            if isinstance(index_val, int):
                index_points.append((raw_pos, index_val))
        elif lang_command_type is not None and isinstance(item, lang_command_type):
            lang = getattr(item, "lang", None)
            if lang != last_lang:
                if seen_text and idx < last_str_idx:
                    total_pauses += 1.0
                last_lang = lang

    return total_cost, total_pauses, index_points


def _build_entry_profiles_and_indices(
    plain_text: str,
    plain_items: list,
    queued_plain_text: str,
    queued_items: list,
    lang_command_type=None,
    index_command_type=None,
) -> tuple[list[float], list[float], dict[int, int], list[tuple[int, int]]]:
    """Build scaled cost_prefix, pause_prefix for plain_text and map native IndexCommands."""
    n = len(plain_text)
    if n == 0:
        return [0.0], [0.0], {}, []

    plain_str_items = [item for item in plain_items if isinstance(item, str)]
    queued_str_items = [item for item in queued_items if isinstance(item, str)]
    queued_cost, queued_pauses, queued_indices = _sequence_cost_pauses_and_indices(
        queued_items, lang_command_type=lang_command_type, index_command_type=index_command_type
    )

    # Align character cost per string chunk when chunk counts match (expanding emojis/symbols locally),
    # otherwise scale uniformly from overall queued_cost / plain_cost.
    if plain_str_items and len(plain_str_items) == len(queued_str_items):
        cost_prefix = [0.0] * (n + 1)
        pause_prefix = [0.0] * (n + 1)
        run_cost = 0.0
        run_pause = 0.0
        pos = 0
        seen_text = False
        last_lang = None
        str_cursor = 0
        non_empty_indices = [idx for idx, it in enumerate(plain_items) if isinstance(it, str) and it]
        last_str_item_idx = non_empty_indices[-1] if non_empty_indices else -1

        for idx, item in enumerate(plain_items):
            if isinstance(item, str):
                q_str = queued_str_items[str_cursor]
                str_cursor += 1
                p_c_pref, p_p_pref = _compute_raw_cost_and_pause_prefixes(item)
                q_c_pref, _ = _compute_raw_cost_and_pause_prefixes(q_str)
                p_seg_cost = p_c_pref[-1]
                q_seg_cost = q_c_pref[-1]
                if p_seg_cost > 0 and q_seg_cost > 0:
                    ratio = max(0.75, min(6.0, q_seg_cost / p_seg_cost))
                else:
                    ratio = 1.0
                for j in range(1, len(item) + 1):
                    cost_prefix[pos + j] = run_cost + (p_c_pref[j] * ratio)
                    pause_prefix[pos + j] = run_pause + p_p_pref[j]
                run_cost = cost_prefix[pos + len(item)]
                run_pause = pause_prefix[pos + len(item)]
                pos += len(item)
                if item.strip():
                    seen_text = True
            elif lang_command_type is not None and isinstance(item, lang_command_type):
                lang = getattr(item, "lang", None)
                if lang != last_lang:
                    if seen_text and idx < last_str_item_idx:
                        run_pause += 1.0
                    last_lang = lang
        if pos < n:
            tail_c, tail_p = _compute_raw_cost_and_pause_prefixes(plain_text[pos:])
            for j in range(1, len(tail_c)):
                cost_prefix[pos + j] = run_cost + tail_c[j]
                pause_prefix[pos + j] = run_pause + tail_p[j]
    else:
        raw_cost_pref, pause_prefix = _compute_raw_cost_and_pause_prefixes(plain_text)
        plain_cost, plain_pauses, _ = _sequence_cost_pauses_and_indices(
            plain_items, lang_command_type=lang_command_type
        )
        if plain_cost > 0 and queued_cost > 0:
            ratio = max(0.75, min(6.0, queued_cost / plain_cost))
        else:
            ratio = 1.0
        cost_prefix = [val * ratio for val in raw_cost_pref]
        if queued_pauses > pause_prefix[-1] and plain_pauses == pause_prefix[-1] and pause_prefix[-1] > 0:
            p_ratio = min(2.0, queued_pauses / pause_prefix[-1])
            pause_prefix = [val * p_ratio for val in pause_prefix]

    # Map any native IndexCommands from queued_plain_text back onto plain_text offsets.
    index_offsets: dict[int, int] = {}
    sorted_points: list[tuple[int, int]] = []
    q_len = len(queued_plain_text)
    if queued_indices:
        for q_pos, idx_val in queued_indices:
            if queued_plain_text == plain_text or q_len <= 0:
                mapped = max(0, min(n, q_pos))
            else:
                mapped = max(0, min(n, int(round((q_pos / q_len) * n))))
            index_offsets[idx_val] = mapped
            sorted_points.append((mapped, idx_val))
        sorted_points.sort(key=lambda pair: pair[0])

    return cost_prefix, pause_prefix, index_offsets, sorted_points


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


def _parse_synth_key(synth_key: str) -> tuple[str, str, float | None, str]:
    parts = synth_key.split("|")
    if len(parts) < 4:
        return (synth_key, "", None, "")
    name, voice, rate_str, boost = parts[0], parts[1], parts[2], parts[3]
    try:
        rate_val = float(rate_str) if rate_str != "" else None
    except ValueError:
        rate_val = None
    return (name, voice, rate_val, boost)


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
    cost_prefix: list[float] = field(default_factory=list)
    pause_prefix: list[float] = field(default_factory=list)
    total_cost: float = 0.0
    total_pauses: float = 0.0
    index_offsets: dict[int, int] = field(default_factory=dict)
    sorted_index_points: list[tuple[int, int]] = field(default_factory=list)

    def __post_init__(self):
        if not self.cost_prefix or not self.pause_prefix:
            raw_c, raw_p = _compute_raw_cost_and_pause_prefixes(self.plain_text)
            if not self.cost_prefix:
                self.cost_prefix = raw_c
            if not self.pause_prefix:
                self.pause_prefix = raw_p
        self.total_cost = self.cost_prefix[-1] if self.cost_prefix else float(self.total_chars)
        self.total_pauses = self.pause_prefix[-1] if self.pause_prefix else 0.0


class SpeechResumerManager:
    """Passively tracks active speech progress and switches between interrupted texts."""

    def __init__(
        self,
        min_chars: int = DEFAULT_MIN_CHARS,
        min_words: int = DEFAULT_MIN_WORDS,
        max_history: int = DEFAULT_MAX_HISTORY,
        initial_cps: float = DEFAULT_CPS,
        initial_pause_seconds: float = DEFAULT_PAUSE_SECONDS,
        ignored_command_types: tuple = (),
        lang_command_type=None,
        index_command_type=None,
        clock=None,
        return_to_end_on_new_item: bool = True,
        initial_calibrations: dict | None = None,
    ):
        self._lock = threading.RLock()
        self.min_chars = min_chars
        self.min_words = min_words
        self.max_history = max_history
        self._initial_cps = initial_cps
        self._initial_pause_seconds = initial_pause_seconds
        self._cps_by_key: dict[str, float] = {}
        self._pause_by_key: dict[str, float] = {}
        self._calibrated_keys: set[str] = set()
        self._pause_calibrated_keys: set[str] = set()
        if initial_calibrations:
            self.import_calibrations(initial_calibrations)
        self._active_synth_key: str = "default"
        self._entry_synth_key: str = "default"
        self._ignored_command_types = ignored_command_types
        self._lang_command_type = lang_command_type
        self._index_command_type = index_command_type
        self._clock = clock or time.monotonic
        self._return_to_end_on_new_item = bool(return_to_end_on_new_item)

        self._history: list[SpeechEntry] = []
        self._cursor: int = -1
        self._active_entry: SpeechEntry | None = None
        self._active_start_time: float | None = None
        self._active_base_offset: int = 0
        self._active_base_cost: float = 0.0
        self._active_base_pauses: float = 0.0
        self._entry_resume_floor_offset: int = 0
        self._active_has_index_anchor: bool = False
        self._active_next_index_offset: int | None = None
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
        self._pending_short_resume_entry: SpeechEntry | None = None
        self._pending_short_resume_at: float | None = None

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

    def _raw_items_with_indices(self, sequence: list) -> tuple[str, list]:
        items: list = []
        text_parts: list[str] = []
        for item in sequence:
            if isinstance(item, str):
                items.append(item)
                text_parts.append(item)
            elif self._index_command_type is not None and isinstance(item, self._index_command_type):
                items.append(item)
            elif not (self._ignored_command_types and isinstance(item, self._ignored_command_types)):
                items.append(item)
        return "".join(text_parts), items

    def _effective_cps_for_key(self, synth_key: str) -> float:
        if synth_key in self._cps_by_key:
            return self._cps_by_key[synth_key]

        # If a brand-new slower rate on the same synth+voice hasn't been calibrated yet,
        # avoid jumping up to a faster calibrated speed or overshooting with default 18.0.
        name, voice, rate, boost = _parse_synth_key(synth_key)
        if rate is not None:
            slower_upper_cps: list[float] = []
            for key, cps_val in self._cps_by_key.items():
                k_name, k_voice, k_rate, k_boost = _parse_synth_key(key)
                if (
                    k_name == name
                    and k_voice == voice
                    and k_boost == boost
                    and k_rate is not None
                    and k_rate > rate
                ):
                    slower_upper_cps.append(cps_val)
            if slower_upper_cps:
                return max(MIN_CALIBRATED_CPS, min(self._initial_cps, min(slower_upper_cps)))

        return self._initial_cps

    def _effective_pause_for_key(self, synth_key: str) -> float:
        if synth_key in self._pause_by_key:
            return self._pause_by_key[synth_key]

        # Inherit measured pause duration from another rate of the same synth+voice if available.
        name, voice, rate, boost = _parse_synth_key(synth_key)
        best_diff: float | None = None
        best_pause: float | None = None
        for key, pause_val in self._pause_by_key.items():
            k_name, k_voice, k_rate, k_boost = _parse_synth_key(key)
            if k_name == name and k_voice == voice and k_boost == boost:
                if rate is not None and k_rate is not None:
                    diff = abs(rate - k_rate)
                    if best_diff is None or diff < best_diff:
                        best_diff = diff
                        best_pause = pause_val
                elif best_pause is None:
                    best_pause = pause_val
        if best_pause is not None:
            return best_pause

        return self._initial_pause_seconds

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
        self._active_base_offset = 0
        self._active_base_cost = 0.0
        self._active_base_pauses = 0.0
        self._entry_resume_floor_offset = 0
        self._active_has_index_anchor = False
        self._active_next_index_offset = None
        self._paused_since = None
        self._paused_accumulated = 0.0

    def _cost_and_pauses_at_offset(self, entry: SpeechEntry, offset: int) -> tuple[float, float]:
        if not entry.cost_prefix:
            return float(max(0, offset)), 0.0
        clamped = max(0, min(offset, len(entry.cost_prefix) - 1))
        pause_val = entry.pause_prefix[clamped] if entry.pause_prefix else 0.0
        return entry.cost_prefix[clamped], pause_val

    def _seconds_at_offset(self, entry: SpeechEntry, offset: int, cps: float, pause_sec: float) -> float:
        cost_val, pause_val = self._cost_and_pauses_at_offset(entry, offset)
        return (cost_val / cps) + (pause_val * pause_sec)

    def _offset_for_seconds(self, entry: SpeechEntry, target_seconds: float, cps: float, pause_sec: float) -> int:
        if entry.total_chars <= 0 or target_seconds <= 0.0:
            return 0
        lo, hi = 0, entry.total_chars
        best = 0
        while lo <= hi:
            mid = (lo + hi) // 2
            sec = self._seconds_at_offset(entry, mid, cps, pause_sec)
            if sec <= target_seconds:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        return max(0, min(best, entry.total_chars))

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
        if elapsed >= MIN_EFFECTIVE_SPEECH_SECONDS or self._active_has_index_anchor:
            cps = self._effective_cps_for_key(self._entry_synth_key)
            pause_sec = self._effective_pause_for_key(self._entry_synth_key)
            effective_elapsed = (
                elapsed
                if self._active_has_index_anchor
                else max(0.0, elapsed - STARTUP_LATENCY_SECONDS)
            )
            delta_seconds = (effective_elapsed * PACE_SAFETY_FACTOR) - REWIND_SECONDS
            if not self._active_has_index_anchor:
                delta_seconds = max(0.0, delta_seconds)

            base_seconds = (self._active_base_cost / cps) + (self._active_base_pauses * pause_sec)
            floor_seconds = self._seconds_at_offset(entry, self._entry_resume_floor_offset, cps, pause_sec)
            target_seconds = max(floor_seconds, base_seconds + delta_seconds)
            raw_offset = self._offset_for_seconds(entry, target_seconds, cps, pause_sec)

            max_offset = max(0, entry.total_chars - 10)
            if self._active_next_index_offset is not None:
                max_offset = min(max_offset, self._active_next_index_offset)
            raw_offset = max(0, min(raw_offset, max_offset))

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
                or self._active_has_index_anchor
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
        """Commit active speech under previous synth and switch to the new synth's saved calibration."""
        now = self._clock()
        normalized_key = synth_key or "default"
        with self._lock:
            if self._active_entry is not None:
                self._commit_active_progress(now, mark_awaiting_resume=True, by_nav=False)
            self._active_synth_key = normalized_key

    def on_synth_index_reached(self, index: int) -> None:
        """Passively anchor active speech progress when a native NVDA IndexCommand is reached."""
        if not isinstance(index, int):
            return
        now = self._clock()
        with self._lock:
            entry = self._active_entry
            if entry is None or index not in entry.index_offsets:
                return
            anchor_offset = entry.index_offsets[index]
            if anchor_offset < self._entry_resume_floor_offset:
                return
            self._active_base_offset = anchor_offset
            self._active_base_cost, self._active_base_pauses = self._cost_and_pauses_at_offset(
                entry, anchor_offset
            )
            self._active_start_time = now
            self._active_has_index_anchor = True
            self._paused_accumulated = 0.0
            if self._paused_since is not None:
                self._paused_since = now

            next_offset = None
            for pt_offset, _ in entry.sorted_index_points:
                if pt_offset > anchor_offset:
                    next_offset = pt_offset
                    break
            self._active_next_index_offset = next_offset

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
            short_cancel_entry = self._pending_short_resume_entry
            short_cancel_at = self._pending_short_resume_at
            self._pending_short_resume_entry = None
            self._pending_short_resume_at = None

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
                self._active_base_cost, self._active_base_pauses = self._cost_and_pauses_at_offset(
                    entry, entry.char_offset
                )
                self._entry_resume_floor_offset = entry.char_offset
                self._active_has_index_anchor = False
                self._active_next_index_offset = None
                self._paused_since = None
                self._paused_accumulated = 0.0
                return

            queued_plain_text, queued_items_raw = self._raw_items_with_indices(sequence)
            plain_text, items = (
                pending if pending is not None else self._clean_items(sequence)
            )
            self._canceled_by_nav_entry = None
            self._ctrl_modifier_pending_at = None

            if not self._is_substantial(plain_text):
                # Short UI items do not enter history. When one of them interrupts active
                # speech, treat it exactly like an explicit Ctrl pause: NVDA+Alt+Z must
                # resume the interrupted text on the next press instead of stepping back.
                if is_interrupting:
                    self._clear_pending_chord_locked()
                if self._active_entry is not None:
                    # No cancel hook fired first: commit the active entry ourselves.
                    if is_interrupting:
                        self._commit_active_progress(
                            now,
                            mark_awaiting_resume=True,
                            by_ctrl=bool(plain_text.strip()),
                        )
                elif (
                    short_cancel_entry is not None
                    and short_cancel_at is not None
                    and plain_text.strip()
                    and not short_cancel_entry.completed
                    and (now - short_cancel_at) <= SHORT_TEXT_RESUME_WINDOW_SECONDS
                ):
                    # Real NVDA cancels speech inside speak() before queueing a NOW-priority
                    # sequence, so the entry was already committed by on_speech_canceled.
                    short_cancel_entry.paused_by_ctrl = True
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

            cost_prefix, pause_prefix, index_offsets, sorted_points = _build_entry_profiles_and_indices(
                plain_text=plain_text,
                plain_items=items,
                queued_plain_text=queued_plain_text,
                queued_items=queued_items_raw,
                lang_command_type=self._lang_command_type,
                index_command_type=self._index_command_type,
            )

            entry = SpeechEntry(
                plain_text=plain_text,
                items=items,
                total_chars=len(plain_text),
                char_offset=0,
                cost_prefix=cost_prefix,
                pause_prefix=pause_prefix,
                index_offsets=index_offsets,
                sorted_index_points=sorted_points,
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
            self._active_base_cost = 0.0
            self._active_base_pauses = 0.0
            self._entry_resume_floor_offset = 0
            self._active_has_index_anchor = False
            self._active_next_index_offset = (
                sorted_points[0][0] if sorted_points else None
            )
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
                if by_nav or by_chord or by_ctrl:
                    self._pending_short_resume_entry = None
                    self._pending_short_resume_at = None
                else:
                    # The cancel may be the prelude to a short UI utterance (e.g. a button
                    # label or a timestamp). Remember the entry so observe_speech_queued can
                    # classify the interruption once the following sequence is known.
                    self._pending_short_resume_entry = self._active_entry
                    self._pending_short_resume_at = now
                self._commit_active_progress(
                    now,
                    mark_awaiting_resume=True,
                    by_nav=by_nav,
                    by_chord=by_chord,
                    by_ctrl=by_ctrl,
                )

    def on_synth_done_speaking(self) -> bool:
        """Handle natural utterance completion; returns True if synth CPS or pause calibration changed."""
        now = self._clock()
        calibration_updated = False
        with self._lock:
            entry = self._active_entry
            if entry is None:
                return False

            elapsed = self._elapsed_active_seconds(now)
            # Drivers like Vocalizer Expressive 2 notify synthDoneSpeaking during cancel()
            # synchronously right as new speech replaces old speech: ignore instantaneous signals.
            if elapsed < MIN_SYNTH_DONE_SECONDS:
                return False

            remaining_cost = max(0.0, entry.total_cost - self._active_base_cost)
            remaining_pauses = max(0.0, entry.total_pauses - self._active_base_pauses)
            remaining_chars = max(0, entry.total_chars - self._active_base_offset)
            # If the remaining text could not physically have been spoken in this time,
            # speech was truncated silently rather than completed cleanly.
            if (remaining_chars >= 20 or remaining_cost >= 20.0) and (
                max(remaining_cost, float(remaining_chars)) / elapsed
            ) > MAX_PLAUSIBLE_COMPLETION_CPS:
                self._commit_active_progress(now, mark_awaiting_resume=True, by_nav=False)
                return False

            if elapsed >= 0.6 and remaining_cost >= 20.0:
                key = self._entry_synth_key
                cur_pause = self._effective_pause_for_key(key)
                speech_only_elapsed = max(0.45 * elapsed, elapsed - (remaining_pauses * cur_pause))

                # If synth already has a calibrated CPS and this utterance includes punctuation pauses,
                # measure how long this specific synthesizer actually pauses per mark.
                if key in self._calibrated_keys and remaining_pauses >= 1.0:
                    prev_cps = self._cps_by_key[key]
                    predicted_speech = remaining_cost / prev_cps
                    residual_pause = (elapsed - predicted_speech) / remaining_pauses
                    clamped_pause = max(MIN_PAUSE_SECONDS, min(MAX_PAUSE_SECONDS, residual_pause))
                    if key not in self._pause_calibrated_keys:
                        self._pause_by_key[key] = clamped_pause
                        self._pause_calibrated_keys.add(key)
                    else:
                        p_alpha = min(0.40, max(0.20, remaining_pauses / 6.0))
                        self._pause_by_key[key] = ((1.0 - p_alpha) * cur_pause) + (p_alpha * clamped_pause)
                    cur_pause = self._pause_by_key[key]
                    speech_only_elapsed = max(0.45 * elapsed, elapsed - (remaining_pauses * cur_pause))
                    calibration_updated = True

                # Update CPS primarily when pauses don't dominate, or after adjusting for learned pause time.
                if remaining_pauses < 1.0 or speech_only_elapsed >= 0.6:
                    measured_cps = remaining_cost / speech_only_elapsed
                    clamped = max(MIN_CALIBRATED_CPS, min(MAX_CALIBRATED_CPS, measured_cps))
                    if key not in self._calibrated_keys:
                        self._cps_by_key[key] = clamped
                        self._calibrated_keys.add(key)
                    else:
                        prev = self._cps_by_key.get(key, self._initial_cps)
                        # Give stronger weight when there were few pauses so punctuation noise doesn't bias CPS.
                        base_alpha = min(0.35, max(0.15, elapsed / 10.0))
                        alpha = base_alpha if remaining_pauses < 1.0 else (base_alpha * 0.5)
                        blended = ((1.0 - alpha) * prev) + (alpha * clamped)
                        self._cps_by_key[key] = min(blended, prev * 1.20)
                    calibration_updated = True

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

            return calibration_updated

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

    def export_calibrations(self) -> dict[str, dict[str, float]]:
        with self._lock:
            keys = list(dict.fromkeys(list(self._cps_by_key.keys()) + list(self._pause_by_key.keys())))
            keys = keys[-MAX_STORED_CALIBRATIONS:]
            out: dict[str, dict[str, float]] = {}
            for key in keys:
                entry: dict[str, float] = {}
                if key in self._cps_by_key:
                    entry["cps"] = round(self._cps_by_key[key], 3)
                if key in self._pause_by_key:
                    entry["pause"] = round(self._pause_by_key[key], 4)
                if entry:
                    out[key] = entry
            return out

    def import_calibrations(self, data: dict) -> None:
        if not isinstance(data, dict):
            return
        with self._lock:
            for key, val in data.items():
                if not isinstance(key, str) or not key:
                    continue
                if isinstance(val, dict):
                    if "cps" in val:
                        try:
                            num = float(val["cps"])
                            clamped = max(MIN_CALIBRATED_CPS, min(MAX_CALIBRATED_CPS, num))
                            self._cps_by_key[key] = clamped
                            self._calibrated_keys.add(key)
                        except (TypeError, ValueError):
                            pass
                    if "pause" in val:
                        try:
                            p_num = float(val["pause"])
                            p_clamped = max(MIN_PAUSE_SECONDS, min(MAX_PAUSE_SECONDS, p_num))
                            self._pause_by_key[key] = p_clamped
                            self._pause_calibrated_keys.add(key)
                        except (TypeError, ValueError):
                            pass
                else:
                    try:
                        num = float(val)
                        clamped = max(MIN_CALIBRATED_CPS, min(MAX_CALIBRATED_CPS, num))
                        self._cps_by_key[key] = clamped
                        self._calibrated_keys.add(key)
                    except (TypeError, ValueError):
                        continue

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
            return self._effective_cps_for_key(self._active_synth_key)

    @property
    def calibrated_pause_seconds(self) -> float:
        with self._lock:
            return self._effective_pause_for_key(self._active_synth_key)

    @property
    def return_to_end_on_new_item(self) -> bool:
        with self._lock:
            return self._return_to_end_on_new_item

    def set_return_to_end_on_new_item(self, enabled: bool) -> None:
        with self._lock:
            self._return_to_end_on_new_item = bool(enabled)
