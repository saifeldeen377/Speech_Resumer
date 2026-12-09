import os
import sys
import unittest

sys.path.insert(
    0,
    os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "globalPlugins", "speechResume")
    ),
)

from resumeCore import SpeechEntry, SpeechResumerManager, snap_offset_to_word_start


class FakeClock:
    def __init__(self, start=100.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeLangCmd:
    def __init__(self, lang):
        self.lang = lang

    def __eq__(self, other):
        return isinstance(other, FakeLangCmd) and self.lang == other.lang


class FakeForeignCallback:
    def __init__(self, label):
        self.label = label


class FakeIndexCmd:
    def __init__(self, index):
        self.index = index


class TestSpeechResumerCore(unittest.TestCase):
    def _make_manager(self, clock=None, initial_calibrations=None):
        clk = clock or FakeClock()
        return SpeechResumerManager(
            ignored_command_types=(FakeForeignCallback, FakeIndexCmd),
            lang_command_type=FakeLangCmd,
            index_command_type=FakeIndexCmd,
            clock=clk,
            initial_calibrations=initial_calibrations,
        )

    def _speak_via_nvda_hooks(self, mgr, seq, paused_before_speak=False, is_interrupting=False):
        """Simulate NVDA's real pre_speech -> (optional paused cancel) -> pre_speechQueued flow."""
        mgr.observe_pre_speech(seq)
        if paused_before_speak:
            mgr.on_speech_canceled()
        mgr.observe_speech_queued(seq, is_interrupting=is_interrupting)

    def test_sequence_is_never_mutated(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)
        original = [FakeLangCmd("ar"), "هذا نص عربي طويل جداً للتأكد من أن الإضافة لا تغير ترتيب الكلام أبداً."]
        snapshot = list(original)
        self._speak_via_nvda_hooks(mgr, original)
        self.assertEqual(original, snapshot)

    def test_inputmanager_cancel_before_script_still_goes_back_to_post1(self):
        """Regression test for real NVDA: InputManager calls cancelSpeech() right before NVDA+Alt+Z runs."""
        clock = FakeClock()
        mgr = self._make_manager(clock)
        post1 = "منشور أول طويل جداً يتحدث عن البرمجة والصوتيات والعمل الحر على الإنترنت وفيه كلام كثير."
        post2 = "منشور ثانٍ طويل أيضاً يتحدث عن المواصلات العامة والعمل والذهاب والعودة كل يوم."

        # Read post1 for 2.5s -> interrupted by arrow down (cancelSpeech -> speak post2)
        self._speak_via_nvda_hooks(mgr, [post1])
        clock.advance(2.5)
        mgr.on_speech_canceled()
        self._speak_via_nvda_hooks(mgr, [post2])
        self.assertEqual(len(mgr.history), 2)
        self.assertEqual(mgr.cursor, 1)
        self.assertGreater(mgr.history[0].char_offset, 0)

        # Listen to post2 for 1.8s, then press NVDA+Alt+Z!
        # In NVDA, InputManager calls mark_nav_gesture_starting -> cancelSpeech BEFORE script_resumePrevious!
        clock.advance(1.8)
        mgr.mark_nav_gesture_starting()
        mgr.on_speech_canceled()

        res1 = mgr.prepare_resume_previous()
        self.assertIsNotNone(res1)
        entry1, seq1 = res1
        self.assertEqual(entry1.plain_text, post1)
        self.assertEqual(mgr.cursor, 0)
        resumed1 = "".join(x for x in seq1 if isinstance(x, str))
        self.assertTrue(post1.endswith(resumed1))
        self.assertLess(len(resumed1), len(post1))
        # Post2 stop point must ALSO be saved for NVDA+Alt+X!
        self.assertGreater(mgr.history[1].char_offset, 0)

        # Start resuming post1, listen 1.0s, press NVDA+Alt+X (with NVDA cancelSpeech beforehand) -> returns to post2!
        mgr.begin_resuming(entry1)
        self._speak_via_nvda_hooks(mgr, seq1)
        mgr.end_resuming()
        clock.advance(1.0)

        mgr.mark_nav_gesture_starting()
        mgr.on_speech_canceled()
        res2 = mgr.prepare_resume_next()
        self.assertIsNotNone(res2)
        entry2, seq2 = res2
        self.assertEqual(entry2.plain_text, post2)
        self.assertEqual(mgr.cursor, 1)
        resumed2 = "".join(x for x in seq2 if isinstance(x, str))
        self.assertTrue(post2.endswith(resumed2))

    def test_ctrl_pause_resumes_current_then_second_press_steps_back(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)
        post1 = "أول منشور طويل في التليجرام سأتوقف عنده وأنتقل إلى المنشور التالي."
        post2 = "ثاني منشور طويل في التليجرام أوقفته بالضغط على زر كنترول ثم أردت العودة للأول."

        self._speak_via_nvda_hooks(mgr, [post1])
        clock.advance(2.0)
        mgr.on_speech_canceled()

        self._speak_via_nvda_hooks(mgr, [post2])
        clock.advance(2.0)
        # User manually presses Ctrl (explicit Ctrl pause)
        mgr.mark_ctrl_modifier_starting()
        mgr.on_speech_canceled()

        # First NVDA+Alt+Z (even though NVDA calls cancelSpeech on idle) resumes post2!
        mgr.mark_nav_gesture_starting()
        mgr.on_speech_canceled()
        res_a = mgr.prepare_resume_previous()
        self.assertEqual(res_a[0].plain_text, post2)

        mgr.begin_resuming(res_a[0])
        self._speak_via_nvda_hooks(mgr, res_a[1])
        mgr.end_resuming()

        # Even after 1.5s of resuming post2, pressing NVDA+Alt+Z steps BACK to post1 (never trapped on post2)!
        clock.advance(1.5)
        mgr.mark_nav_gesture_starting()
        mgr.on_speech_canceled()
        res_b = mgr.prepare_resume_previous()
        self.assertIsNotNone(res_b)
        self.assertEqual(res_b[0].plain_text, post1)
        self.assertEqual(mgr.cursor, 0)

    def test_vocalizer_spurious_done_speaking_on_cancel_does_not_delete_history(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)
        post1 = "هذا نص أول طويل يتكون من عدة جمل للتأكد من عدم حذفه عند استدعاء إلغاء الصوت."
        post2 = "هذا نص ثانٍ طويل قاطع الأول بشكل فوري وسينتج عنه حدث انتهاء صوتي مبكر جداً من المحرك."

        self._speak_via_nvda_hooks(mgr, [post1])
        clock.advance(2.0)

        # post2 queues and immediately Vocalizer.cancel() notifies synthDoneSpeaking 1ms later
        self._speak_via_nvda_hooks(mgr, [post2], is_interrupting=True)
        clock.advance(0.002)
        mgr.on_synth_done_speaking()

        # Both entries must stay intact and cursor stays on active post2
        self.assertEqual(len(mgr.history), 2)
        self.assertEqual(mgr.cursor, 1)

        # Even if a 100+ char text gets a truncated doneSpeaking after 0.4s (>100 cps), commit instead of deleting!
        clock.advance(0.4)
        mgr.on_synth_done_speaking()
        self.assertEqual(len(mgr.history), 2)

    def test_short_interrupting_now_speech_saves_active_and_survives_done(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)
        post1 = "منشور أول طويل جداً سيقاطعه إشعار صوتي قصير من النظام بأولوية فورية."

        self._speak_via_nvda_hooks(mgr, [post1])
        clock.advance(2.2)

        # Short interrupting speech with NOW priority, followed by synthDoneSpeaking
        self._speak_via_nvda_hooks(mgr, ["تم الإرسال"], is_interrupting=True)
        clock.advance(0.6)
        mgr.on_synth_done_speaking()

        self.assertEqual(len(mgr.history), 1)
        self.assertGreater(mgr.history[0].char_offset, 0)
        res = mgr.prepare_resume_previous()
        self.assertIsNotNone(res)
        self.assertEqual(res[0].plain_text, post1)

    def test_trailing_short_timestamp_resumes_interrupted_post2(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)
        post1 = "منشور أول طويل قاطعه الانتقال إلى المنشور الثاني الذي يتبعه وقت قصير."
        post2 = "منشور ثانٍ طويل بدأ قراءته للتو ثم تبعه طابع زمني قصير جداً."

        self._speak_via_nvda_hooks(mgr, [post1])
        clock.advance(2.0)
        mgr.on_speech_canceled()

        self._speak_via_nvda_hooks(mgr, [post2])
        clock.advance(0.1)
        mgr.on_speech_canceled()
        self._speak_via_nvda_hooks(mgr, ["20:14"])

        # The timestamp is not stored, but it interrupted post2 like a Ctrl pause would,
        # so NVDA+Alt+Z must continue post2 instead of jumping back to post1.
        res = mgr.prepare_resume_previous()
        self.assertIsNotNone(res)
        self.assertEqual(res[0].plain_text, post2)
        self.assertEqual(mgr.cursor, 1)

    def test_pause_time_is_excluded_and_cps_calibrates(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)
        initial_cps = mgr.calibrated_cps

        calibration_text = "هذا نص طويل لاختبار المعايرة التلقائية لسرعة القارئ بدقة عالية جداً."
        self._speak_via_nvda_hooks(mgr, [calibration_text])
        clock.advance(3.0)
        mgr.on_synth_done_speaking()
        self.assertNotEqual(mgr.calibrated_cps, initial_cps)
        self.assertEqual(len(mgr.history), 0)

        long_text = "منشور طويل سيتم إيقافه مؤقتاً بزر شيفت لمدة عشر ثوانٍ ثم استئنافه ثم قطعه."
        self._speak_via_nvda_hooks(mgr, [long_text])
        clock.advance(1.5)
        mgr.on_speech_paused(True)
        clock.advance(10.0)
        mgr.on_speech_paused(False)
        mgr.on_speech_canceled()
        self.assertLess(mgr.history[0].char_offset, 20)

    def test_preserves_language_command_and_strips_foreign_callbacks(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)
        seq_in = [
            FakeLangCmd("ar"),
            "هذا نص عربي طويل في البداية للتجربة، ",
            FakeForeignCallback("say-all:lineReached"),
            FakeLangCmd("en"),
            "and this continues in English for a long enough sentence to resume accurately.",
        ]
        self._speak_via_nvda_hooks(mgr, seq_in)
        clock.advance(4.0)
        mgr.on_speech_canceled()

        res = mgr.prepare_resume_previous()
        self.assertIsNotNone(res)
        _, seq_out = res
        self.assertEqual(seq_out[0], FakeLangCmd("en"))
        self.assertFalse(any(isinstance(x, FakeForeignCallback) for x in seq_out))

    def test_paused_before_speak_does_not_cancel_new_entry(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)
        post1 = "النص الأول الطويل الذي كان متوقفاً مؤقتاً قبل أن ينتقل المستخدم للنص الثاني."
        post2 = "النص الثاني الطويل الذي بدأ أثناء وجود إيقاف مؤقت في NVDA ويجب حفظه."

        self._speak_via_nvda_hooks(mgr, [post1])
        clock.advance(2.0)
        # NVDA was paused -> speak(post2) calls cancelSpeech between pre_speech and pre_speechQueued
        self._speak_via_nvda_hooks(mgr, [post2], paused_before_speak=True)

        self.assertEqual(len(mgr.history), 2)
        self.assertEqual(mgr.cursor, 1)
        clock.advance(1.5)
        mgr.mark_nav_gesture_starting()
        mgr.on_speech_canceled()
        res = mgr.prepare_resume_previous()
        self.assertEqual(res[0].plain_text, post1)

    def test_finishing_resumed_post1_allows_next_to_resume_post2(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)
        post1 = "منشور أول متوسط الطول سيتم استئنافه ثم الاستماع إليه حتى نهايته الكاملة."
        post2 = "منشور ثانٍ طويل قاطع المنشور الأول ويجب الوصول إليه بزر التالي بعد انتهاء الأول."

        self._speak_via_nvda_hooks(mgr, [post1])
        clock.advance(1.5)
        mgr.on_speech_canceled()
        self._speak_via_nvda_hooks(mgr, [post2])
        clock.advance(2.0)

        mgr.mark_nav_gesture_starting()
        mgr.on_speech_canceled()
        entry1, seq1 = mgr.prepare_resume_previous()
        self.assertEqual(entry1.plain_text, post1)

        mgr.begin_resuming(entry1)
        self._speak_via_nvda_hooks(mgr, seq1)
        mgr.end_resuming()
        clock.advance(4.0)
        mgr.on_synth_done_speaking()

        res_next = mgr.prepare_resume_next()
        self.assertIsNotNone(res_next)
        self.assertEqual(res_next[0].plain_text, post2)
        self.assertGreater(res_next[0].char_offset, 0)

    def test_nvda_plus_alt_chord_modifiers_cancel_speech_still_goes_back_on_first_press(self):
        """Real NVDA cancels speech when NVDA or Alt modifier goes down 200ms before Z."""
        clock = FakeClock()
        mgr = self._make_manager(clock)
        post1 = "منشور أول طويل كنت أقرأه ثم انتقلت إلى المنشور الثاني دون الضغط على كنترول."
        post2 = "منشور ثانٍ طويل أقرأه الآن وعند الضغط على الاختصار مرة واحدة يجب الرجوع للأول فوراً."

        self._speak_via_nvda_hooks(mgr, [post1])
        clock.advance(2.0)
        mgr.clear_pending_chord()
        mgr.on_speech_canceled()
        self._speak_via_nvda_hooks(mgr, [post2])
        clock.advance(1.8)

        # User presses NVDA key (cancels post2!), then 150ms later presses Alt, then 150ms later presses Z!
        mgr.mark_chord_modifier_starting()
        mgr.on_speech_canceled()
        clock.advance(0.15)
        mgr.mark_chord_modifier_starting()
        mgr.on_speech_canceled()
        clock.advance(0.15)
        mgr.mark_nav_gesture_starting()
        mgr.on_speech_canceled()

        res = mgr.prepare_resume_previous()
        self.assertIsNotNone(res)
        self.assertEqual(res[0].plain_text, post1)
        self.assertEqual(mgr.cursor, 0)
        # post2's progress must be saved so NVDA+Alt+X returns right where user left it
        self.assertGreater(mgr.history[1].char_offset, 0)

    def test_ctrl_followed_quickly_by_nvda_alt_resumes_ctrl_paused_text_on_first_press(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)
        post1 = "منشور أول طويل في السجل يجب عدم الذهاب إليه عندما يضغط المستخدم كنترول."
        post2 = "منشور ثانٍ طويل أوقفه المستخدم بكنترول متعمداً ليكمل نفس النص بالضغط مرة واحدة."

        self._speak_via_nvda_hooks(mgr, [post1])
        clock.advance(2.0)
        mgr.clear_pending_chord()
        mgr.on_speech_canceled()
        self._speak_via_nvda_hooks(mgr, [post2])
        clock.advance(1.8)

        # User presses Ctrl intentionally -> clears any chord state and cancels speech
        mgr.mark_ctrl_modifier_starting()
        mgr.on_speech_canceled()
        clock.advance(0.25)

        # User presses NVDA + Alt + Z -> first press MUST resume post2!
        mgr.mark_chord_modifier_starting()
        mgr.on_speech_canceled()
        clock.advance(0.1)
        mgr.mark_chord_modifier_starting()
        mgr.on_speech_canceled()
        clock.advance(0.1)
        mgr.mark_nav_gesture_starting()
        mgr.on_speech_canceled()

        res = mgr.prepare_resume_previous()
        self.assertIsNotNone(res)
        self.assertEqual(res[0].plain_text, post2)
        self.assertEqual(mgr.cursor, 1)

    def test_stay_at_cursor_when_return_to_end_on_new_item_is_disabled(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)
        mgr.set_return_to_end_on_new_item(False)

        post1 = "منشور أول طويل كنت أتصفحه وأعود إليه باستمرار من منتصف القراءة."
        post2 = "منشور ثانٍ طويل ظهر في السجل وبعده انتقلت لمراجعة المنشور الأول."
        post3 = "منشور ثالث جديد نطقه قارئ الشاشة أثناء وقوفي في أول السجل."

        self._speak_via_nvda_hooks(mgr, [post1])
        clock.advance(2.0)
        mgr.clear_pending_chord()
        mgr.on_speech_canceled()
        self._speak_via_nvda_hooks(mgr, [post2])
        clock.advance(2.0)

        # User steps back to post1 (cursor = 0) and pauses it
        mgr.mark_chord_modifier_starting()
        mgr.on_speech_canceled()
        mgr.mark_nav_gesture_starting()
        res_back = mgr.prepare_resume_previous()
        self.assertEqual(res_back[0].plain_text, post1)
        self.assertEqual(mgr.cursor, 0)

        mgr.begin_resuming(res_back[0])
        self._speak_via_nvda_hooks(mgr, res_back[1])
        mgr.end_resuming()
        clock.advance(1.5)
        mgr.clear_pending_chord()
        mgr.on_speech_canceled()

        # New item post3 speaks: cursor MUST stay at 0 (post1), NOT jump to end (post3)!
        self._speak_via_nvda_hooks(mgr, [post3])
        self.assertEqual(len(mgr.history), 3)
        self.assertEqual(mgr.cursor, 0)
        clock.advance(1.0)

        # Pressing NVDA+Alt+Z saves post3 and resumes post1 (at cursor 0), not post2!
        mgr.mark_chord_modifier_starting()
        mgr.on_speech_canceled()
        mgr.mark_nav_gesture_starting()
        res_keep = mgr.prepare_resume_previous()
        self.assertIsNotNone(res_keep)
        self.assertEqual(res_keep[0].plain_text, post1)
        self.assertEqual(mgr.cursor, 0)

        # Pressing NVDA+Alt+X steps forward from post1 -> post2 -> post3 cleanly
        res_next1 = mgr.prepare_resume_next()
        self.assertEqual(res_next1[0].plain_text, post2)
        res_next2 = mgr.prepare_resume_next()
        self.assertEqual(res_next2[0].plain_text, post3)

    def test_second_interruption_after_returning_to_post1_returns_to_post1_not_skipping(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)
        post1 = "منشور أول طويل كنت أقرأه قبل أول مقاطعة ثم عدت إليه بالاختصار."
        post2 = "منشور ثانٍ طويل سبب المقاطعة الأولى ثم انتقلت منه رجوعاً للأول."
        post3 = "منشور ثالث طويل قاطع المنشور الأول بعد الرجوع إليه ويجب العودة للأول مباشرة."

        self._speak_via_nvda_hooks(mgr, [post1])
        clock.advance(2.0)
        mgr.clear_pending_chord()
        mgr.on_speech_canceled()
        self._speak_via_nvda_hooks(mgr, [post2])
        clock.advance(1.8)

        # First return: Post2 -> Post1
        mgr.mark_chord_modifier_starting()
        mgr.on_speech_canceled()
        mgr.mark_nav_gesture_starting()
        entry1, seq1 = mgr.prepare_resume_previous()
        self.assertEqual(entry1.plain_text, post1)
        mgr.begin_resuming(entry1)
        self._speak_via_nvda_hooks(mgr, seq1)
        mgr.end_resuming()
        clock.advance(1.8)

        # Second interruption: Post3 interrupts Post1
        mgr.clear_pending_chord()
        mgr.on_speech_canceled()
        self._speak_via_nvda_hooks(mgr, [post3])
        clock.advance(1.8)

        # Pressing NVDA+Alt+Z must return directly to Post1 (not skip to Post2 or stay in Post3)
        mgr.mark_chord_modifier_starting()
        mgr.on_speech_canceled()
        mgr.mark_nav_gesture_starting()
        res_second = mgr.prepare_resume_previous()
        self.assertIsNotNone(res_second)
        self.assertEqual(res_second[0].plain_text, post1)

        # Pressing NVDA+Alt+Z once more steps back to Post2
        mgr.begin_resuming(res_second[0])
        self._speak_via_nvda_hooks(mgr, res_second[1])
        mgr.end_resuming()
        clock.advance(0.6)
        mgr.mark_chord_modifier_starting()
        mgr.on_speech_canceled()
        mgr.mark_nav_gesture_starting()
        res_older = mgr.prepare_resume_previous()
        self.assertIsNotNone(res_older)
        self.assertEqual(res_older[0].plain_text, post2)

    def test_short_ui_text_after_cancel_resumes_interrupted_post2_like_ctrl(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)
        post1 = "منشور أول طويل سابق في السجل يجب ألا نذهب إليه قبل استكمال المنشور الثاني."
        post2 = "منشور ثانٍ طويل انقطع بصوت قصير من واجهة النظام دون ضغط زر كنترول."

        self._speak_via_nvda_hooks(mgr, [post1])
        clock.advance(2.0)
        mgr.clear_pending_chord()
        mgr.on_speech_canceled()
        self._speak_via_nvda_hooks(mgr, [post2])
        clock.advance(1.8)

        # Short UI text ("Menu") is not stored in history and cancels post2 without Ctrl.
        # Real NVDA cancels first and then queues the label with NOW priority.
        mgr.clear_pending_chord()
        mgr.on_speech_canceled()
        self._speak_via_nvda_hooks(mgr, ["Menu"], is_interrupting=True)

        # First NVDA+Alt+Z must continue post2 from where it stopped, like a Ctrl pause.
        mgr.mark_chord_modifier_starting()
        mgr.on_speech_canceled()
        mgr.mark_nav_gesture_starting()
        mgr.on_speech_canceled()
        res = mgr.prepare_resume_previous()
        self.assertIsNotNone(res)
        self.assertEqual(res[0].plain_text, post2)
        self.assertEqual(mgr.cursor, 1)
        self.assertGreater(res[0].char_offset, 0)
        resumed = "".join(x for x in res[1] if isinstance(x, str))
        self.assertTrue(post2.endswith(resumed))
        self.assertLess(len(resumed), len(post2))

        # Once resumed and interrupted again, the next press steps back to post1.
        mgr.begin_resuming(res[0])
        self._speak_via_nvda_hooks(mgr, res[1])
        mgr.end_resuming()
        clock.advance(1.5)
        mgr.mark_chord_modifier_starting()
        mgr.on_speech_canceled()
        mgr.mark_nav_gesture_starting()
        mgr.on_speech_canceled()
        res_back = mgr.prepare_resume_previous()
        self.assertIsNotNone(res_back)
        self.assertEqual(res_back[0].plain_text, post1)
        self.assertEqual(mgr.cursor, 0)

    def test_short_now_priority_speech_without_cancel_hook_resumes_interrupted_text(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)
        post1 = "منشور أول طويل سابق في السجل قبل المنشور الذي سنقاطعه بنص قصير جداً."
        post2 = "منشور ثانٍ طويل سيُقاطَع بإشعار قصير بأولوية فورية دون حدث إلغاء منفصل."

        self._speak_via_nvda_hooks(mgr, [post1])
        clock.advance(2.0)
        mgr.clear_pending_chord()
        mgr.on_speech_canceled()
        self._speak_via_nvda_hooks(mgr, [post2])
        clock.advance(1.6)

        # Short NOW-priority text queued while post2 is still the active entry.
        self._speak_via_nvda_hooks(mgr, ["تم النسخ"], is_interrupting=True)
        clock.advance(0.5)
        mgr.on_synth_done_speaking()

        res = mgr.prepare_resume_previous()
        self.assertIsNotNone(res)
        self.assertEqual(res[0].plain_text, post2)
        self.assertEqual(mgr.cursor, 1)
        self.assertGreater(res[0].char_offset, 0)

    def test_short_non_interrupting_speech_does_not_mark_active_entry_as_paused(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)
        post1 = "منشور أول طويل سيستمر في القراءة بينما يُضاف نص قصير إلى قائمة الانتظار."

        self._speak_via_nvda_hooks(mgr, [post1])
        clock.advance(1.2)

        # A short item appended (not NOW) while post1 is still speaking must not
        # pretend post1 was paused; tracking of the long text simply continues.
        self._speak_via_nvda_hooks(mgr, ["حسناً"], is_interrupting=False)
        clock.advance(0.6)

        entry = mgr.history[0]
        self.assertFalse(entry.paused_by_ctrl)
        self.assertFalse(entry.awaiting_resume)

    def test_synth_switch_triggers_fresh_recalibration_per_engine(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)

        # Calibrate fast Vocalizer voice (~34.5 cps -> 69 chars in 2.0s)
        sample = "هذا نص طويل لاختبار المعايرة التلقائية لسرعة القارئ بدقة عالية جداً."
        mgr.observe_pre_speech([sample])
        mgr.observe_speech_queued([sample], synth_key="vocalizer_expressive2|Ava|55|0")
        clock.advance(2.0)
        mgr.on_synth_done_speaking()
        fast_cps = mgr.calibrated_cps
        self.assertGreater(fast_cps, 30.0)

        # Switch to Fasih -> resets calibration instead of reusing fast Vocalizer speed
        mgr.on_synth_changed("fasih|bassel|50|0")
        self.assertEqual(mgr.calibrated_cps, 18.0)

        # First completed sentence on Fasih re-measures cleanly (~13.8 cps -> 69 chars in 5.0s)
        mgr.observe_pre_speech([sample])
        mgr.observe_speech_queued([sample], synth_key="fasih|bassel|50|0")
        clock.advance(5.0)
        mgr.on_synth_done_speaking()
        slow_cps = mgr.calibrated_cps
        self.assertLess(slow_cps, 15.0)

        # Rate change via Synth Settings Ring gets its own independent measurement key
        mgr.observe_pre_speech([sample])
        mgr.observe_speech_queued([sample], synth_key="fasih|bassel|80|0")
        self.assertEqual(mgr.calibrated_cps, 18.0)

    def test_snap_offset_to_word_start(self):
        txt = "hello world testing"
        self.assertEqual(snap_offset_to_word_start(txt, 8), 6)
        self.assertEqual(snap_offset_to_word_start(txt, 0), 0)

    def test_native_index_commands_anchor_progress_and_start_before_mark(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)
        part1 = "الجملة الأولى الطويلة التي سيقرؤها المستخدم أولاً ثم ينتقل بعدها إلى ما يليها. "
        part2 = "الجملة الثانية المتوسطة في المنتصف قبل العلامة الثانية تماماً. "
        part3 = "الجملة الثالثة الأخيرة التي يجب ألا يتجاوزها التقدير قبل وصول علامتها."
        seq = [part1, FakeIndexCmd(101), part2, FakeIndexCmd(102), part3]
        snapshot = list(seq)

        self._speak_via_nvda_hooks(mgr, seq)
        self.assertEqual(seq, snapshot)

        # Even if clock runs long before index 102 is reached, offset cannot overshoot past index 102!
        mgr.on_synth_index_reached(101)
        clock.advance(8.0)
        mgr.on_speech_canceled()
        res1 = mgr.prepare_resume_previous()
        self.assertIsNotNone(res1)
        entry1, resumed_seq1 = res1
        self.assertLessEqual(entry1.char_offset, len(part1) + len(part2))
        self.assertFalse(any(isinstance(x, FakeIndexCmd) for x in resumed_seq1))

        # Resume from start on a fresh utterance, hit index 102, and stop right away (0.2s):
        # must rewind slightly BEFORE index 102 (protecting against buffer lead), not skip part3!
        mgr2 = self._make_manager(clock)
        self._speak_via_nvda_hooks(mgr2, seq)
        clock.advance(2.0)
        mgr2.on_synth_index_reached(102)
        clock.advance(0.2)
        mgr2.on_speech_canceled()
        res2 = mgr2.prepare_resume_previous()
        self.assertIsNotNone(res2)
        idx102_offset = len(part1) + len(part2)
        self.assertLess(res2[0].char_offset, idx102_offset)
        self.assertGreater(res2[0].char_offset, len(part1) // 2)

    def test_tashkeel_diacritics_do_not_inflate_calibrated_cps(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)
        # Heavily vocalized Arabic (~2x raw Unicode length due to harakat)
        vocalized = "اَلْحَمْدُ لِلَّهِ رَبِّ الْعَالَمِينَ وَالصَّلَاةُ وَالسَّلَامُ عَلَى أَشْرَفِ الْمُرْسَلِينَ."
        self._speak_via_nvda_hooks(mgr, [vocalized])
        clock.advance(3.5)
        mgr.on_synth_done_speaking()
        # Spoken letters + spaces is ~53, so CPS should stay realistic (< 20), NOT spiked to ~28!
        self.assertLess(mgr.calibrated_cps, 20.0)

    def test_symbol_and_emoji_expansion_prevents_skipping_following_text(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)
        pre = ["😊🔥👍 هذه الجملة المهمة جداً تأتي بعد الرموز مباشرة ولا يجب أن يقفز القارئ فوقها أبداً."]
        queued = [
            "وجه مبتسم بعينين ضاحكتين نار مشتعلة علامة إعجاب هذه الجملة المهمة جداً تأتي بعد الرموز مباشرة ولا يجب أن يقفز القارئ فوقها أبداً."
        ]
        mgr.observe_pre_speech(pre)
        mgr.observe_speech_queued(queued, synth_key="vocalizer|Tarik|50|0")
        clock.advance(2.5)
        mgr.on_speech_canceled()

        res = mgr.prepare_resume_previous()
        self.assertIsNotNone(res)
        # Should rewind well before the middle of the Arabic sentence since the expanded emojis took time.
        self.assertLess(res[0].char_offset, 25)

    def test_calibrations_persist_across_synth_switches_and_restarts_and_slower_rate(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)
        sample = "هذا نص طويل لاختبار حفظ المعايرة التلقائية لسرعة كل محرك وصوت بدقة عالية جداً."

        # Fast Vocalizer (~35 cps)
        mgr.observe_pre_speech([sample])
        mgr.observe_speech_queued([sample], synth_key="vocalizer|Tarik|60|0")
        clock.advance(2.1)
        mgr.on_synth_done_speaking()
        voc_cps = mgr.calibrated_cps
        self.assertGreater(voc_cps, 30.0)

        # Switch to slow Fasih (~13 cps)
        mgr.on_synth_changed("fasih|khaled|50|0")
        mgr.observe_pre_speech([sample])
        mgr.observe_speech_queued([sample], synth_key="fasih|khaled|50|0")
        clock.advance(5.5)
        mgr.on_synth_done_speaking()
        fasih_cps = mgr.calibrated_cps
        self.assertLess(fasih_cps, 15.0)

        # Switch back to Vocalizer -> preserves calibrated speed instead of resetting!
        mgr.on_synth_changed("vocalizer|Tarik|60|0")
        self.assertAlmostEqual(mgr.calibrated_cps, voc_cps, places=2)

        # Lowering rate on Fasih (50 -> 30) conservatively caps initial guess below 18.0
        mgr.on_synth_changed("fasih|khaled|30|0")
        self.assertLessEqual(mgr.calibrated_cps, fasih_cps)

        # Export and restore into a brand new manager (simulating NVDA restart)
        saved = mgr.export_calibrations()
        mgr_restarted = self._make_manager(clock, initial_calibrations=saved)
        mgr_restarted.on_synth_changed("fasih|khaled|50|0")
        self.assertAlmostEqual(mgr_restarted.calibrated_cps, fasih_cps, places=2)
        mgr_restarted.on_synth_changed("vocalizer|Tarik|60|0")
        self.assertAlmostEqual(mgr_restarted.calibrated_cps, voc_cps, places=2)

    def test_newlines_do_not_add_extra_pause_cost_unlike_punctuation(self):
        with_newlines = "السطر الأول\r\nالسطر الثاني\nالسطر الثالث"
        with_spaces = "السطر الأول السطر الثاني السطر الثالث"
        with_period = "السطر الأول. السطر الثاني. السطر الثالث"

        e_nl = SpeechEntry(plain_text=with_newlines, items=[with_newlines], total_chars=len(with_newlines))
        e_sp = SpeechEntry(plain_text=with_spaces, items=[with_spaces], total_chars=len(with_spaces))
        e_pt = SpeechEntry(plain_text=with_period, items=[with_period], total_chars=len(with_period))

        self.assertEqual(e_nl.total_cost, e_sp.total_cost)
        self.assertEqual(e_nl.total_pauses, 0.0)
        self.assertGreater(e_pt.total_pauses, e_nl.total_pauses)

    def test_per_synth_pause_duration_calibrates_automatically(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)

        plain_sentence = "هذا نص طويل لاختبار سرعة النطق الخالصة بدون علامات ترقيم داخلية أبداً."
        punct_sentence = "جملة أولى طويلة نوعاً ما. جملة ثانية طويلة أيضاً! جملة ثالثة. جملة رابعة. جملة خامسة."

        # Synth A: 20 cps, long ~0.35s punctuation pauses
        mgr.observe_pre_speech([plain_sentence])
        mgr.observe_speech_queued([plain_sentence], synth_key="fasih|khaled|50|0")
        clock.advance(len(plain_sentence) / 20.0)
        mgr.on_synth_done_speaking()

        mgr.observe_pre_speech([punct_sentence])
        mgr.observe_speech_queued([punct_sentence], synth_key="fasih|khaled|50|0")
        e_punct = mgr.history[-1]
        clock.advance((e_punct.total_cost / 20.0) + (e_punct.total_pauses * 0.35))
        mgr.on_synth_done_speaking()
        fasih_pause = mgr.calibrated_pause_seconds
        self.assertGreater(fasih_pause, 0.25)

        # Synth B: 40 cps, tiny ~0.04s punctuation pauses
        mgr.on_synth_changed("espeak|ar|70|0")
        mgr.observe_pre_speech([plain_sentence])
        mgr.observe_speech_queued([plain_sentence], synth_key="espeak|ar|70|0")
        clock.advance(len(plain_sentence) / 40.0)
        mgr.on_synth_done_speaking()

        mgr.observe_pre_speech([punct_sentence])
        mgr.observe_speech_queued([punct_sentence], synth_key="espeak|ar|70|0")
        e_punct2 = mgr.history[-1]
        clock.advance((e_punct2.total_cost / 40.0) + (e_punct2.total_pauses * 0.04))
        mgr.on_synth_done_speaking()
        espeak_pause = mgr.calibrated_pause_seconds
        self.assertLess(espeak_pause, 0.08)

        # Persistence restores both CPS and learned pause durations per synth
        saved = mgr.export_calibrations()
        mgr2 = self._make_manager(clock, initial_calibrations=saved)
        mgr2.on_synth_changed("fasih|khaled|50|0")
        self.assertAlmostEqual(mgr2.calibrated_pause_seconds, fasih_pause, places=3)
        mgr2.on_synth_changed("espeak|ar|70|0")
        self.assertAlmostEqual(mgr2.calibrated_pause_seconds, espeak_pause, places=3)


if __name__ == "__main__":
    unittest.main()
