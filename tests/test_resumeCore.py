import os
import sys
import unittest

sys.path.insert(
    0,
    os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "globalPlugins", "speechResume")
    ),
)

from resumeCore import SpeechResumerManager, snap_offset_to_word_start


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


class TestSpeechResumerCore(unittest.TestCase):
    def _make_manager(self, clock=None):
        clk = clock or FakeClock()
        return SpeechResumerManager(
            ignored_command_types=(FakeForeignCallback,),
            lang_command_type=FakeLangCmd,
            clock=clk,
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

    def test_trailing_short_timestamp_does_not_trap_previous_on_post2(self):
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

        res = mgr.prepare_resume_previous()
        self.assertIsNotNone(res)
        self.assertEqual(res[0].plain_text, post1)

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

    def test_non_ctrl_ui_cancellation_does_not_trap_resume_previous_on_post2(self):
        clock = FakeClock()
        mgr = self._make_manager(clock)
        post1 = "منشور أول طويل سابق في السجل يجب العودة إليه عند الضغط على اختصار الرجوع."
        post2 = "منشور ثانٍ طويل انقطع بصوت أو عنصر واجهة قصير دون ضغط زر كنترول."

        self._speak_via_nvda_hooks(mgr, [post1])
        clock.advance(2.0)
        mgr.clear_pending_chord()
        mgr.on_speech_canceled()
        self._speak_via_nvda_hooks(mgr, [post2])
        clock.advance(1.8)

        # Short UI / FocusLoss cancels post2 without Ctrl being pressed
        mgr.clear_pending_chord()
        mgr.on_speech_canceled()
        self._speak_via_nvda_hooks(mgr, ["Menu"])

        # Pressing NVDA+Alt+Z must step back to post1 (never re-read/jump inside post2)
        mgr.mark_chord_modifier_starting()
        mgr.on_speech_canceled()
        mgr.mark_nav_gesture_starting()
        res = mgr.prepare_resume_previous()
        self.assertIsNotNone(res)
        self.assertEqual(res[0].plain_text, post1)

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


if __name__ == "__main__":
    unittest.main()
