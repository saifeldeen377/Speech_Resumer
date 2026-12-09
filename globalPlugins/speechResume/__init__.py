# NVDA Add-on: Speech Resumer
# Passively saves interruption offsets of spoken texts without touching NVDA pronunciation.

import json
import wx

import addonHandler
import config
import globalPluginHandler
import gui
from gui.settingsDialogs import NVDASettingsDialog, SettingsPanel
import inputCore
import speech
import synthDriverHandler
import tones
import winUser
from globalCommands import SCRCAT_SPEECH
from logHandler import log
from scriptHandler import script
from speech.commands import CallbackCommand, IndexCommand, LangChangeCommand

CONFIG_SECTION = "Speech_Resumer"
SETTING_RETURN_TO_END = "returnToEndOnNewItem"
SETTING_CALIBRATIONS = "calibratedCpsMap"

_ACTIVE_MANAGER = None

_CHORD_CANCEL_VK_CODES = frozenset(
    getattr(winUser, name)
    for name in ("VK_MENU", "VK_LMENU", "VK_RMENU", "VK_LWIN", "VK_RWIN")
    if hasattr(winUser, name)
)
_CTRL_VK_CODES = frozenset(
    getattr(winUser, name)
    for name in ("VK_CONTROL", "VK_LCONTROL", "VK_RCONTROL")
    if hasattr(winUser, name)
)

try:
    from speech.priorities import Spri
    NOW_PRIORITY = Spri.NOW
except ImportError:
    NOW_PRIORITY = None

try:
    from eventHandler import FocusLossCancellableSpeechCommand
except ImportError:
    FocusLossCancellableSpeechCommand = ()

from .resumeCore import SpeechResumerManager

try:
    addonHandler.initTranslation()
except Exception:
    _ = lambda x: x


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
    scriptCategory = SCRCAT_SPEECH

    def __init__(self, *args, **kwargs):
        global _ACTIVE_MANAGER
        super().__init__(*args, **kwargs)
        config.conf.spec[CONFIG_SECTION] = {
            SETTING_RETURN_TO_END: "boolean(default=True)",
            SETTING_CALIBRATIONS: "string(default='')",
        }
        ignored = tuple(
            cmd for cmd in (CallbackCommand, IndexCommand, FocusLossCancellableSpeechCommand)
            if isinstance(cmd, type)
        )
        return_to_end = bool(config.conf[CONFIG_SECTION][SETTING_RETURN_TO_END])
        saved_calibrations = self._load_calibrations()
        self._manager = SpeechResumerManager(
            ignored_command_types=ignored,
            lang_command_type=LangChangeCommand,
            index_command_type=IndexCommand,
            return_to_end_on_new_item=return_to_end,
            initial_calibrations=saved_calibrations,
        )
        _ACTIVE_MANAGER = self._manager
        if SpeechResumerSettingsPanel not in NVDASettingsDialog.categoryClasses:
            NVDASettingsDialog.categoryClasses.append(SpeechResumerSettingsPanel)
        self._using_profile_switch = False
        profile_ext = getattr(config, "post_configProfileSwitch", None)
        if profile_ext is not None and hasattr(profile_ext, "register"):
            profile_ext.register(self._onConfigProfileSwitch)
            self._using_profile_switch = True
        self._suppress_cancel = False
        self._using_pre_speech_ext = False
        self._using_queued_ext = False
        self._using_filter_ext = False
        self._using_cancel_ext = False
        self._using_pause_ext = False
        self._using_index_ext = False
        self._using_done_ext = False
        self._using_synth_changed_ext = False
        self._using_gesture_decider = False

        extensions = getattr(speech, "extensions", None)
        if (
            extensions is not None
            and hasattr(extensions, "pre_speech")
            and hasattr(extensions, "pre_speechQueued")
        ):
            extensions.pre_speech.register(self._onPreSpeech)
            extensions.pre_speechQueued.register(self._onPreSpeechQueued)
            self._using_pre_speech_ext = True
            self._using_queued_ext = True
        elif extensions is not None and hasattr(extensions, "filter_speechSequence"):
            extensions.filter_speechSequence.register(self._onFilterSpeechSequence)
            self._using_filter_ext = True
        else:
            self._oldSpeak = speech.speech.speak
            speech.speech.speak = self._patchedSpeak

        if extensions is not None and hasattr(extensions, "pre_speechCanceled"):
            extensions.pre_speechCanceled.register(self._onPreSpeechCanceled)
            self._using_cancel_ext = True
        else:
            self._oldCancel = speech.cancelSpeech
            speech.cancelSpeech = self._patchedCancel

        if extensions is not None and hasattr(extensions, "post_speechPaused"):
            extensions.post_speechPaused.register(self._onPostSpeechPaused)
            self._using_pause_ext = True

        index_ext = getattr(synthDriverHandler, "synthIndexReached", None)
        if index_ext is not None and hasattr(index_ext, "register"):
            index_ext.register(self._onSynthIndexReached)
            self._using_index_ext = True

        done_ext = getattr(synthDriverHandler, "synthDoneSpeaking", None)
        if done_ext is not None and hasattr(done_ext, "register"):
            done_ext.register(self._onSynthDoneSpeaking)
            self._using_done_ext = True

        synth_changed_ext = getattr(synthDriverHandler, "synthChanged", None)
        if synth_changed_ext is not None and hasattr(synth_changed_ext, "register"):
            synth_changed_ext.register(self._onSynthChanged)
            self._using_synth_changed_ext = True

        gesture_decider = getattr(inputCore, "decide_executeGesture", None)
        if gesture_decider is not None and hasattr(gesture_decider, "register"):
            gesture_decider.register(self._onDecideExecuteGesture)
            self._using_gesture_decider = True

    def terminate(self, *args, **kwargs):
        extensions = getattr(speech, "extensions", None)
        if self._using_pre_speech_ext and extensions is not None:
            try:
                extensions.pre_speech.unregister(self._onPreSpeech)
            except Exception:
                log.debugWarning("speechResumer: failed to unregister pre_speech", exc_info=True)
        if self._using_queued_ext and extensions is not None:
            try:
                extensions.pre_speechQueued.unregister(self._onPreSpeechQueued)
            except Exception:
                log.debugWarning("speechResumer: failed to unregister pre_speechQueued", exc_info=True)
        if self._using_filter_ext and extensions is not None:
            try:
                extensions.filter_speechSequence.unregister(self._onFilterSpeechSequence)
            except Exception:
                log.debugWarning("speechResumer: failed to unregister filter_speechSequence", exc_info=True)
        elif hasattr(self, "_oldSpeak"):
            speech.speech.speak = self._oldSpeak

        if self._using_cancel_ext and extensions is not None:
            try:
                extensions.pre_speechCanceled.unregister(self._onPreSpeechCanceled)
            except Exception:
                log.debugWarning("speechResumer: failed to unregister pre_speechCanceled", exc_info=True)
        elif hasattr(self, "_oldCancel"):
            speech.cancelSpeech = self._oldCancel

        if self._using_pause_ext and extensions is not None:
            try:
                extensions.post_speechPaused.unregister(self._onPostSpeechPaused)
            except Exception:
                log.debugWarning("speechResumer: failed to unregister post_speechPaused", exc_info=True)

        if self._using_index_ext:
            index_ext = getattr(synthDriverHandler, "synthIndexReached", None)
            if index_ext is not None and hasattr(index_ext, "unregister"):
                try:
                    index_ext.unregister(self._onSynthIndexReached)
                except Exception:
                    log.debugWarning("speechResumer: failed to unregister synthIndexReached", exc_info=True)

        if self._using_done_ext:
            done_ext = getattr(synthDriverHandler, "synthDoneSpeaking", None)
            if done_ext is not None and hasattr(done_ext, "unregister"):
                try:
                    done_ext.unregister(self._onSynthDoneSpeaking)
                except Exception:
                    log.debugWarning("speechResumer: failed to unregister synthDoneSpeaking", exc_info=True)

        if self._using_synth_changed_ext:
            synth_changed_ext = getattr(synthDriverHandler, "synthChanged", None)
            if synth_changed_ext is not None and hasattr(synth_changed_ext, "unregister"):
                try:
                    synth_changed_ext.unregister(self._onSynthChanged)
                except Exception:
                    log.debugWarning("speechResumer: failed to unregister synthChanged", exc_info=True)

        if self._using_gesture_decider:
            gesture_decider = getattr(inputCore, "decide_executeGesture", None)
            if gesture_decider is not None and hasattr(gesture_decider, "unregister"):
                try:
                    gesture_decider.unregister(self._onDecideExecuteGesture)
                except Exception:
                    log.debugWarning("speechResumer: failed to unregister decide_executeGesture", exc_info=True)

        self._save_calibrations()

        global _ACTIVE_MANAGER
        if _ACTIVE_MANAGER is self._manager:
            _ACTIVE_MANAGER = None

        if SpeechResumerSettingsPanel in NVDASettingsDialog.categoryClasses:
            try:
                NVDASettingsDialog.categoryClasses.remove(SpeechResumerSettingsPanel)
            except ValueError:
                pass

        if self._using_profile_switch:
            profile_ext = getattr(config, "post_configProfileSwitch", None)
            if profile_ext is not None and hasattr(profile_ext, "unregister"):
                try:
                    profile_ext.unregister(self._onConfigProfileSwitch)
                except Exception:
                    log.debugWarning("speechResumer: failed to unregister post_configProfileSwitch", exc_info=True)

        super().terminate(*args, **kwargs)

    def _onConfigProfileSwitch(self, *args, **kwargs):
        try:
            self._manager.set_return_to_end_on_new_item(
                bool(config.conf[CONFIG_SECTION][SETTING_RETURN_TO_END])
            )
        except Exception:
            log.debugWarning("speechResumer: error syncing settings after profile switch", exc_info=True)

    def _onDecideExecuteGesture(self, gesture=None, **kwargs):
        try:
            if gesture is not None:
                bound = gesture.script
                if getattr(bound, "__self__", None) is self:
                    self._manager.mark_nav_gesture_starting()
                elif getattr(gesture, "isModifier", False):
                    vk = getattr(gesture, "vkCode", None)
                    if vk in _CTRL_VK_CODES:
                        self._manager.mark_ctrl_modifier_starting()
                    elif getattr(gesture, "isNVDAModifierKey", False) or vk in _CHORD_CANCEL_VK_CODES:
                        self._manager.mark_chord_modifier_starting()
                    else:
                        self._manager.clear_pending_chord()
                else:
                    self._manager.clear_pending_chord()
        except Exception:
            log.debugWarning("speechResumer: error inspecting gesture", exc_info=True)
        return True

    def _load_calibrations(self):
        try:
            raw = config.conf[CONFIG_SECTION][SETTING_CALIBRATIONS]
            if not raw:
                return {}
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception:
            log.debugWarning("speechResumer: failed to load saved calibrations", exc_info=True)
            return {}

    def _save_calibrations(self):
        try:
            data = self._manager.export_calibrations()
            if data:
                config.conf[CONFIG_SECTION][SETTING_CALIBRATIONS] = json.dumps(data, ensure_ascii=True)
        except Exception:
            log.debugWarning("speechResumer: failed to save calibrations", exc_info=True)

    def _current_synth_key(self):
        try:
            synth = synthDriverHandler.getSynth()
            if synth is None:
                return "default"
            name = getattr(synth, "name", "") or "unknown"
            speech_sec = config.conf["speech"] if "speech" in config.conf else None
            synth_sec = speech_sec[name] if (speech_sec is not None and name in speech_sec) else None

            live_voice = getattr(synth, "voice", None)
            live_rate = getattr(synth, "rate", None)
            live_boost = getattr(synth, "rateBoost", None)

            cfg_voice = synth_sec["voice"] if (synth_sec is not None and "voice" in synth_sec) else ""
            cfg_rate = synth_sec["rate"] if (synth_sec is not None and "rate" in synth_sec) else ""
            cfg_boost = synth_sec["rateBoost"] if (synth_sec is not None and "rateBoost" in synth_sec) else False

            voice = cfg_voice if live_voice is None else live_voice
            rate = cfg_rate if live_rate is None else live_rate
            rate_boost = cfg_boost if live_boost is None else live_boost
            return f"{name}|{voice}|{rate}|{int(bool(rate_boost))}"
        except Exception:
            return "default"

    def _onSynthChanged(self, synth=None, **kwargs):
        try:
            self._manager.on_synth_changed(self._current_synth_key())
        except Exception:
            log.debugWarning("speechResumer: error handling synthChanged", exc_info=True)

    def _onPreSpeech(self, speechSequence=None, **kwargs):
        if speechSequence is None:
            return
        try:
            self._manager.observe_pre_speech(speechSequence)
        except Exception:
            log.error("speechResumer: error observing pre_speech", exc_info=True)

    def _onPreSpeechQueued(self, speechSequence=None, priority=None, **kwargs):
        if speechSequence is None:
            return
        try:
            is_interrupting = (NOW_PRIORITY is not None and priority == NOW_PRIORITY)
            self._manager.observe_speech_queued(
                speechSequence,
                is_interrupting=is_interrupting,
                synth_key=self._current_synth_key(),
            )
        except Exception:
            log.error("speechResumer: error observing pre_speechQueued", exc_info=True)

    def _onFilterSpeechSequence(self, speechSequence, *args, **kwargs):
        try:
            priority = kwargs.get("priority")
            is_interrupting = (NOW_PRIORITY is not None and priority == NOW_PRIORITY)
            self._manager.observe_outgoing_sequence(
                speechSequence,
                is_interrupting=is_interrupting,
                synth_key=self._current_synth_key(),
            )
        except Exception:
            log.error("speechResumer: error observing speech sequence", exc_info=True)
        return speechSequence

    def _patchedSpeak(self, sequence, *args, **kwargs):
        self._onFilterSpeechSequence(sequence, *args, **kwargs)
        return self._oldSpeak(sequence, *args, **kwargs)

    def _onPreSpeechCanceled(self, *args, **kwargs):
        if self._suppress_cancel:
            return
        try:
            self._manager.on_speech_canceled()
        except Exception:
            log.error("speechResumer: error handling speech cancellation", exc_info=True)

    def _patchedCancel(self, *args, **kwargs):
        self._onPreSpeechCanceled()
        return self._oldCancel(*args, **kwargs)

    def _onPostSpeechPaused(self, switch=False, *args, **kwargs):
        try:
            self._manager.on_speech_paused(bool(switch))
        except Exception:
            log.error("speechResumer: error handling speech pause", exc_info=True)

    def _onSynthIndexReached(self, synth=None, index=None, **kwargs):
        if index is None:
            return
        try:
            self._manager.on_synth_index_reached(index)
        except Exception:
            log.debugWarning("speechResumer: error handling synthIndexReached", exc_info=True)

    def _onSynthDoneSpeaking(self, *args, **kwargs):
        try:
            if self._manager.on_synth_done_speaking():
                self._save_calibrations()
        except Exception:
            log.error("speechResumer: error handling synthDoneSpeaking", exc_info=True)

    def _speak_resumed(self, entry, seq):
        self._suppress_cancel = True
        try:
            speech.cancelSpeech()
        finally:
            self._suppress_cancel = False

        self._manager.begin_resuming(entry)
        try:
            speech.speak(seq)
        finally:
            self._manager.end_resuming()

    @script(
        description=_("Resume the previous interrupted speech from where it stopped."),
        gesture="kb:NVDA+alt+z",
    )
    def script_resumePrevious(self, gesture):
        result = self._manager.prepare_resume_previous()
        if result is None:
            tones.beep(220, 80)
            return
        entry, seq = result
        self._speak_resumed(entry, seq)

    @script(
        description=_("Resume the next interrupted speech from where it stopped."),
        gesture="kb:NVDA+alt+x",
    )
    def script_resumeNext(self, gesture):
        result = self._manager.prepare_resume_next()
        if result is None:
            tones.beep(220, 80)
            return
        entry, seq = result
        self._speak_resumed(entry, seq)


class SpeechResumerSettingsPanel(SettingsPanel):
    title = _("Speech_Resumer")

    def makeSettings(self, settingsSizer):
        helper = gui.guiHelper.BoxSizerHelper(self, sizer=settingsSizer)
        self.returnToEndCheckBox = helper.addItem(
            wx.CheckBox(
                self,
                label=_("Return to the end of history when a new item is spoken"),
            )
        )
        self.returnToEndCheckBox.SetValue(
            bool(config.conf[CONFIG_SECTION][SETTING_RETURN_TO_END])
        )

    def onSave(self):
        enabled = bool(self.returnToEndCheckBox.GetValue())
        config.conf[CONFIG_SECTION][SETTING_RETURN_TO_END] = enabled
        if _ACTIVE_MANAGER is not None:
            _ACTIVE_MANAGER.set_return_to_end_on_new_item(enabled)
