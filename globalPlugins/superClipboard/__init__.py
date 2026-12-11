# -*- coding: UTF-8 -*-
# Super Clipboard -- an NVDA add-on that keeps the last 100 clipboard entries (texts and copied files) with search,
# favorites and append, and says what happened: Copied, Cut, Pasted, Appended, Nothing copied.
# This file connects the plain-Python parts (history, storage, recorder, winclip) to NVDA: keys, the watching of
# Control+C / X / V, speech, the settings panel and the window.
# Author: dharesh

import os

import addonHandler
import api
import config
import controlTypes
import globalPluginHandler
import globalVars
import gui
import inputCore
import queueHandler
import textInfos
import tones
import ui
import winUser
import wx
from gui import guiHelper, settingsDialogs
from keyboardHandler import KeyboardInputGesture
from logHandler import log
from scriptHandler import script

from . import activityLog
from . import gemini
from . import history as H
from . import recorder as R
from . import storage
from . import winclip

addonHandler.initTranslation()

CATEGORY = _("Super Clipboard")
SECTION = "superClipboard"
SEPARATOR_KEYS = ("newline", "space")
NEW_LINE = H.SEPARATORS["newline"]
SPACE = H.SEPARATORS["space"]
# The two append keys. They are bound when the plugin starts (not in @script), so that the setting "swap the append
# keys" can give each key to the other command; Input gestures then shows the keys where they really are.
# In the laptop layout NVDA+A and NVDA+Shift+A are NVDA's say all keys, so J is used there.
FIRST_APPEND_KEYS = ("kb(desktop):NVDA+a", "kb(laptop):NVDA+j")
SECOND_APPEND_KEYS = ("kb(desktop):NVDA+shift+a", "kb(laptop):NVDA+shift+j")

config.conf.spec[SECTION] = {
    "maxEntries": "integer(default=100, min=10, max=500)",
    "announce": "option('speech', 'tone', 'off', default='speech')",
    "sayWords": "boolean(default=False)",
    "announcePaste": "boolean(default=True)",
    "announceNothing": "boolean(default=True)",
    "appendSeparator": "option('newline', 'space', default='newline')",
    "swapAppendKeys": "boolean(default=False)",
    "storeCopiedFiles": "boolean(default=False)",
    "storeCutFiles": "boolean(default=False)",
    "keepHistory": "boolean(default=True)",
    "maxAgeDays": "integer(default=0, min=0, max=3650)",
    "ignoredApps": "string(default='')",
    "logEnabled": "boolean(default=True)",
    "geminiApiKey": "string(default='')",
    "geminiModel": "string(default='gemini-4-hydrogen')",
    "geminiSystemPrompt": "string(default='')",
}


def conf():
    return config.conf[SECTION]


def settings():
    c = conf()
    return {k: c[k] for k in R.DEFAULTS}


def gemini_settings():
    c = conf()
    return {
        "apiKey": c["geminiApiKey"],
        "model": c["geminiModel"] or gemini.DEFAULT_MODEL,
        "systemPrompt": c["geminiSystemPrompt"],
    }


# ---------------------------------------------------------------------------------------------------------------------
# What the recorder needs from NVDA: a timer, speech, the focus
# ---------------------------------------------------------------------------------------------------------------------
class _Timer:
    def __init__(self, ms, fn):
        self._timer = wx.CallLater(max(1, int(ms)), self._run, fn)

    @staticmethod
    def _run(fn):
        try:
            fn()
        except Exception:
            log.error("Super Clipboard: timer callback failed", exc_info=True)
            activityLog.writeException("ERROR", "timer callback failed")

    def cancel(self):
        try:
            self._timer.Stop()
        except Exception:
            pass


def schedule(ms, fn):
    return _Timer(ms, fn)


SAY_DELAY_MS = 100


def say_soon(text):
    """Speaks a message just after NVDA's own reaction to the key that caused it. For a key without an NVDA command
    (Control+V, Delete, Enter or Space on a button) NVDA puts "stop speech" on its event queue; a message spoken at
    once was cut off by it ("Pasted" was never heard, while its tone was). So the message goes on the same queue,
    a moment later, and always comes after that stop."""
    wx.CallLater(SAY_DELAY_MS, queueHandler.queueFunction, queueHandler.eventQueue, ui.message, text)


def speak(text, tone):
    if tone:
        tones.beep(*tone)       # tones are not stopped by NVDA, they play at once
    if text:
        say_soon(text)


def focus_info():
    try:
        obj = api.getFocusObject()
        app = obj.appModule.appName if obj.appModule else ""
        password = controlTypes.State.PROTECTED in obj.states or obj.role == controlTypes.Role.PASSWORDEDIT
        return R.FocusInfo(app, password)
    except Exception:
        return R.FocusInfo()


# The keys that are watched (never blocked): virtual key code -> {modifiers: (kind, say "Nothing copied" when nothing
# changed)}. Shift+Delete deletes files in Explorer and Control+Insert is rare, so they never say "Nothing copied".
_VK_C, _VK_X, _VK_V, _VK_INSERT, _VK_DELETE = 0x43, 0x58, 0x56, 0x2D, 0x2E
_WATCHED = {
    _VK_C: {("control",): (R.KEY_COPY, True)},
    _VK_X: {("control",): (R.KEY_CUT, True)},
    _VK_V: {("control",): (R.KEY_PASTE, False)},
    _VK_INSERT: {("control",): (R.KEY_COPY, False), ("shift",): (R.KEY_PASTE, False)},
    _VK_DELETE: {("shift",): (R.KEY_CUT, False)},
}


def key_kind(gesture):
    """(kind, check_nothing) for a watched key, else None. Uses the virtual key code, so it works with any keyboard
    language (with a Hindi layout the character of the C key is not "c")."""
    table = _WATCHED.get(getattr(gesture, "vkCode", None))
    if not table:
        return None
    mods = tuple(sorted(m.lower() for m in getattr(gesture, "modifierNames", ()) or ()))
    return table.get(mods)


def when_keys_released(fn, on_timeout=None, waited=0):
    """Runs fn() once Shift, Control, Alt and Windows are all released (checked every 30 ms, for at most 2 seconds)."""
    if not winclip.modifiers_down():
        fn()
    elif waited >= 2000:
        if on_timeout is not None:
            on_timeout()
    else:
        wx.CallLater(30, when_keys_released, fn, on_timeout, waited + 30)


def send_key(name):
    KeyboardInputGesture.fromName(name).send()


def in_browse_mode():
    """True on a web page, PDF and the like while NVDA is in browse mode (not focus mode)."""
    try:
        ti = api.getFocusObject().treeInterceptor
        return ti is not None and not getattr(ti, "passThrough", True)
    except Exception:
        return False


def browse_mode_selection():
    """In browse mode (web pages, PDF): the selected text, "" when nothing is selected. None outside browse mode,
    where the application's own selection is copied with Control+C instead."""
    try:
        obj = api.getFocusObject()
        ti = obj.treeInterceptor
        if ti is None or getattr(ti, "passThrough", True):
            return None
        info = ti.makeTextInfo(textInfos.POSITION_SELECTION)
        return "" if info.isCollapsed else info.text
    except Exception:
        return None


# ---------------------------------------------------------------------------------------------------------------------
# The settings panel: NVDA menu, Preferences, Settings, Super Clipboard
# ---------------------------------------------------------------------------------------------------------------------
class SuperClipboardSettingsPanel(settingsDialogs.SettingsPanel):
    title = _("Super Clipboard")

    def makeSettings(self, settingsSizer):
        from gui import nvdaControls
        helper = guiHelper.BoxSizerHelper(self, sizer=settingsSizer)
        c = conf()
        self.sizeSpin = helper.addLabeledControl(_("Number of entries to keep in the clipboard &history (10 to 500):"),
                                                 nvdaControls.SelectOnFocusSpinCtrl, min=H.MIN_LIMIT, max=H.MAX_LIMIT,
                                                 initial=c["maxEntries"])
        choices = [_("Say it: Copied, Cut, Pasted, Appended"), _("Only a short tone"), _("Nothing")]
        self.announceChoice = helper.addLabeledControl(_("When something is copied, cut or pasted, &tell me:"), wx.Choice,
                                                       choices=choices)
        self.announceChoice.SetSelection(R.ANNOUNCE.index(c["announce"]) if c["announce"] in R.ANNOUNCE else 0)
        self.wordsCheck = helper.addItem(wx.CheckBox(self, label=_("Also say the first &words of what was copied")))
        self.wordsCheck.SetValue(c["sayWords"])
        self.pasteCheck = helper.addItem(wx.CheckBox(self, label=_("Say &Pasted when Control plus V is pressed")))
        self.pasteCheck.SetValue(c["announcePaste"])
        self.nothingCheck = helper.addItem(wx.CheckBox(
            self, label=_("Say Nothing copied when Control plus C or Control plus X did &not copy anything")))
        self.nothingCheck.SetValue(c["announceNothing"])
        separators = [_("On a new line"), _("After a space")]
        self.sepChoice = helper.addLabeledControl(_("Append &mode adds each copy:"), wx.Choice, choices=separators)
        self.sepChoice.SetSelection(SEPARATOR_KEYS.index(c["appendSeparator"]) if c["appendSeparator"] in SEPARATOR_KEYS else 0)
        self.swapCheck = helper.addItem(wx.CheckBox(self, label=_(
            "&Swap the append keys: NVDA plus A adds after a space, NVDA plus Shift plus A adds on a new line"
            " (laptop layout: NVDA plus J and NVDA plus Shift plus J)")))
        self.swapCheck.SetValue(c["swapAppendKeys"])
        self.copiedFilesCheck = helper.addItem(wx.CheckBox(
            self, label=_("Save the paths of &copied files and folders in the clipboard history")))
        self.copiedFilesCheck.SetValue(c["storeCopiedFiles"])
        self.cutFilesCheck = helper.addItem(wx.CheckBox(
            self, label=_("Save the paths of c&ut files and folders in the clipboard history (after they are pasted, the list says no longer there)")))
        self.cutFilesCheck.SetValue(c["storeCutFiles"])
        self.keepCheck = helper.addItem(wx.CheckBox(
            self, label=_("Do not d&elete clipboard history on restart (favorites never deleted)")))
        self.keepCheck.SetValue(c["keepHistory"])
        self.ageSpin = helper.addLabeledControl(_("Delete clipboard history entries older than this many &days (0 = never):"),
                                                nvdaControls.SelectOnFocusSpinCtrl, min=0, max=3650,
                                                initial=c["maxAgeDays"])
        self.ignoreEdit = helper.addLabeledControl(
            _("Do not save copies from these p&rograms (names separated by commas, for example keepass, 1password):"),
            wx.TextCtrl)
        self.ignoreEdit.SetValue(c["ignoredApps"])
        self.logCheck = helper.addItem(wx.CheckBox(
            self, label=_("Write a &log file for troubleshooting (it never contains the copied text)")))
        self.logCheck.SetValue(c["logEnabled"])
        folderButton = helper.addItem(wx.Button(self, label=_("Open the log f&older")))
        folderButton.Bind(wx.EVT_BUTTON, self.onOpenFolder)
        self.geminiKeyEdit = helper.addLabeledControl(
            _("Gemini &API key (for the Gemini chatbot):"),
            wx.TextCtrl, style=wx.TE_PASSWORD)
        self.geminiKeyEdit.SetValue(c["geminiApiKey"])
        self.geminiModelCombo = helper.addLabeledControl(
            _("Gemini &model:"),
            wx.ComboBox, choices=list(gemini.MODELS), style=wx.CB_DROPDOWN)
        self.geminiModelCombo.SetValue(c["geminiModel"] or gemini.DEFAULT_MODEL)
        self.geminiPromptEdit = helper.addLabeledControl(
            _("Gemini system &instructions (optional):"),
            wx.TextCtrl)
        self.geminiPromptEdit.SetValue(c["geminiSystemPrompt"])

    def onOpenFolder(self, evt):
        path = activityLog.folder()
        if path:
            os.startfile(path)

    def onSave(self):
        c = conf()
        c["maxEntries"] = int(self.sizeSpin.GetValue())
        c["announce"] = R.ANNOUNCE[max(0, self.announceChoice.GetSelection())]
        c["sayWords"] = self.wordsCheck.GetValue()
        c["announcePaste"] = self.pasteCheck.GetValue()
        c["announceNothing"] = self.nothingCheck.GetValue()
        c["appendSeparator"] = SEPARATOR_KEYS[max(0, self.sepChoice.GetSelection())]
        c["swapAppendKeys"] = self.swapCheck.GetValue()
        c["storeCopiedFiles"] = self.copiedFilesCheck.GetValue()
        c["storeCutFiles"] = self.cutFilesCheck.GetValue()
        c["keepHistory"] = self.keepCheck.GetValue()
        c["maxAgeDays"] = int(self.ageSpin.GetValue())
        c["ignoredApps"] = self.ignoreEdit.GetValue().strip()
        c["logEnabled"] = self.logCheck.GetValue()
        c["geminiApiKey"] = self.geminiKeyEdit.GetValue().strip()
        c["geminiModel"] = gemini.sanitize_model(self.geminiModelCombo.GetValue())
        c["geminiSystemPrompt"] = self.geminiPromptEdit.GetValue().strip()
        if _plugin is not None:
            _plugin.apply_settings()


# ---------------------------------------------------------------------------------------------------------------------
# The plugin
# ---------------------------------------------------------------------------------------------------------------------
_plugin = None


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
    POLL_MS = 1000          # safety check of the clipboard sequence number (WM_CLIPBOARDUPDATE does the real work)
    POLL_MS_NO_LISTENER = 250
    PAUSED_REMINDER_MS = 3000   # after NVDA's own start-up speech

    def __init__(self):
        super().__init__()
        global _plugin
        self.recorder = None
        self.history = None
        self.window = None
        self._poll = None
        self._report_wrapper = None
        if globalVars.appArgs.secure:
            return          # sign-in and other secure screens: nothing is recorded
        activityLog.setSettingsSource(settings)
        activityLog.setEnabled(conf()["logEnabled"])
        c = conf()
        self.history = H.History(limit=c["maxEntries"], max_age_days=c["maxAgeDays"])
        self.store = storage.Store(os.path.join(globalVars.appArgs.configPath, "superClipboard"))
        self._load()
        self.window = winclip.ClipboardWindow(self._on_update)
        listening = False
        try:
            listening = self.window.create()
        except Exception:
            log.error("Super Clipboard: could not create the clipboard window", exc_info=True)
            activityLog.writeException("ERROR", "could not create the clipboard window")
        self.clip = winclip.WindowsClipboard(self.window)
        self.saver = storage.Saver(self.store, self._data, schedule, log=activityLog.write)
        self.recorder = R.Recorder(self.history, self.clip, schedule, speak, settings, saver=self.saver,
                                   log=activityLog.write, focus=focus_info)
        if self._load_status_needs_save:
            self.saver.request()
        self._start_poll(self.POLL_MS if listening else self.POLL_MS_NO_LISTENER)
        inputCore.decide_executeGesture.register(self._decide)
        self._hook_nvda_reports()
        settingsDialogs.NVDASettingsDialog.categoryClasses.append(SuperClipboardSettingsPanel)
        self._bind_append_keys()
        if os.path.exists(self._pause_file()):
            # a pause stays until the user resumes; say it once after NVDA has started, so that it is not forgotten
            self.recorder.paused = True
            wx.CallLater(self.PAUSED_REMINDER_MS, self._announce_startup_pause)
        _plugin = self
        activityLog.write("START", "Super Clipboard started: clipboard listener %s, %d history entries, %d favorites"
                          % ("on" if listening else "NOT available (checking every 0.25 s)", len(self.history.entries),
                             len(self.history.favorites)))

    def _announce_startup_pause(self):
        if self.recorder is not None and self.recorder.paused:
            say_soon(_("Clipboard history is paused"))

    # ---- the history file ---------------------------------------------------------------------------------------
    def _load(self):
        self._load_status_needs_save = False
        keep = conf()["keepHistory"]
        try:
            data, status, problem = self.store.load()
        except Exception:
            log.error("Super Clipboard: could not read the history file", exc_info=True)
            activityLog.writeException("ERROR", "could not read the history file")
            return
        if problem:
            log.warning("Super Clipboard: history file problem: %s" % problem)
        if data is None:
            activityLog.write("LOAD", "history file %s%s" % (status, ": " + problem if problem else ""))
            return
        try:
            n_hist, n_fav, skipped = self.history.load_data(data, include_history=keep)
        except Exception as e:
            activityLog.write("LOAD", "history file not usable: %s" % e.__class__.__name__)
            return
        activityLog.write("LOAD", "history file %s: %d history, %d favorites, %d damaged entries skipped%s"
                          % (status, n_hist, n_fav, skipped, "; " + problem if problem else ""))
        # rewrite the file when it came from the backup, had damaged entries, or still holds a history not to be kept
        self._load_status_needs_save = status == "backup" or skipped > 0 or (not keep and bool(data.get("history")))

    def _pause_file(self):
        """An empty file "paused" in the add-on's data folder: there while the clipboard history is paused, so that the
        pause also lasts over an NVDA or computer restart (written at once, a crash cannot lose it)."""
        return os.path.join(self.store.folder, "paused")

    def _save_pause(self, paused):
        path = self._pause_file()
        try:
            if paused:
                os.makedirs(self.store.folder, exist_ok=True)
                open(path, "w").close()
            elif os.path.exists(path):
                os.remove(path)
        except OSError:
            activityLog.writeException("ERROR", "could not save the pause")

    def _data(self):
        return self.history.to_data(include_history=conf()["keepHistory"])

    def _bind_append_keys(self):
        """NVDA+A (laptop: NVDA+J) appends on a new line and NVDA+Shift+A (NVDA+Shift+J) after a space, or the other
        way round when the setting says so. Only the add-on's own default keys move; keys the user set in Input
        gestures stay as they were set."""
        for identifier in FIRST_APPEND_KEYS + SECOND_APPEND_KEYS:
            try:
                self.removeGestureBinding(identifier)
            except Exception:       # LookupError: not bound yet
                pass
        swap = conf()["swapAppendKeys"]
        new_line_keys, space_keys = (SECOND_APPEND_KEYS, FIRST_APPEND_KEYS) if swap else (FIRST_APPEND_KEYS, SECOND_APPEND_KEYS)
        for identifier in new_line_keys:
            self.bindGesture(identifier, "appendOnNewLine")
        for identifier in space_keys:
            self.bindGesture(identifier, "appendWithSpace")

    def apply_settings(self):
        c = conf()
        self._bind_append_keys()
        activityLog.setEnabled(c["logEnabled"])
        removed = self.history.set_limit(c["maxEntries"], c["maxAgeDays"])
        activityLog.write("CONFIG", "settings saved: %s" % ", ".join("%s=%r" % kv for kv in sorted(settings().items())))
        if self.recorder is not None:
            if removed:
                activityLog.write("CONFIG", "%d old entries removed by the new limits" % removed)
            self.recorder.changed()

    # ---- watching the clipboard and the keys --------------------------------------------------------------------
    def _on_update(self):
        if self.recorder is not None:
            self.recorder.on_update()

    def _start_poll(self, ms):
        plugin = self

        class _Poll(wx.Timer):
            def Notify(self):
                try:
                    r = plugin.recorder
                    if r is not None and r._debounce is None and r.clip.sequence() != r.last_seq:
                        r.on_update()
                except Exception:
                    pass
        self._poll = _Poll()
        self._poll.Start(ms)

    def _decide(self, gesture):
        """Called by NVDA for every key press (on the keyboard hook thread): only notes copy, cut and paste keys and
        hands them to the main thread. Always returns True: the key goes on to the application as usual."""
        try:
            found = key_kind(gesture)
            if found is not None:
                wx.CallAfter(self._on_key, *found)
        except Exception:
            pass
        return True

    def _on_key(self, kind, check_nothing):
        if self.recorder is None:
            return
        if in_browse_mode():
            # NVDA handles these keys itself in browse mode: Control+C says "Copied to clipboard" or "No selection",
            # and Control+V pastes nothing on a page. The add-on adds nothing there (it still records the copy).
            if kind == R.KEY_PASTE:
                return
            check_nothing = False
        self.recorder.on_key(kind, check_nothing)

    def _hook_nvda_reports(self):
        """NVDA itself says "Copied to clipboard" and the text for some copies (browse mode Control+C, review cursor
        copy). NVDA's own behaviour is never changed: its message is always spoken. The add-on only notices it, so that
        it does not say "Copied" a second time for the same copy."""
        original = getattr(ui, "reportTextCopiedToClipboard", None)
        if original is None:
            return
        plugin = self

        def reportTextCopiedToClipboard(*args, **kwargs):
            try:
                if plugin.recorder is not None:
                    plugin.recorder.note_nvda_report()
            except Exception:
                pass
            return original(*args, **kwargs)
        reportTextCopiedToClipboard._superClipboardOriginal = original
        ui.reportTextCopiedToClipboard = reportTextCopiedToClipboard
        self._report_wrapper = reportTextCopiedToClipboard

    def _unhook_nvda_reports(self):
        w = self._report_wrapper
        if w is not None and getattr(ui, "reportTextCopiedToClipboard", None) is w:
            ui.reportTextCopiedToClipboard = w._superClipboardOriginal
        self._report_wrapper = None

    def terminate(self):
        global _plugin
        try:
            settingsDialogs.NVDASettingsDialog.categoryClasses.remove(SuperClipboardSettingsPanel)
        except (ValueError, AttributeError):
            pass
        if self.recorder is None:
            return
        try:
            inputCore.decide_executeGesture.unregister(self._decide)
        except Exception:
            pass
        self._unhook_nvda_reports()
        if self._poll is not None:
            self._poll.Stop()
            self._poll = None
        from . import window
        window.close_all()
        self.recorder.shutdown()
        self.saver.flush()
        if self.window is not None:
            self.window.destroy()
        activityLog.write("STOP", "Super Clipboard stopped")
        self.recorder = None
        _plugin = None

    # ---- commands -----------------------------------------------------------------------------------------------
    def _ready(self):
        if self.recorder is None:
            ui.message(_("Super Clipboard does not work on secure screens."))
            return False
        return True

    def _open(self, favorites):
        if not self._ready():
            return
        from . import window
        target = winUser.getForegroundWindow()
        wx.CallAfter(window.show, self, favorites, target)

    def _append_selection(self, separator):
        if not self._ready():
            return
        r = self.recorder
        if r.paused:
            r.say(R.NOT_APPENDED, note=_("the clipboard history is paused"), command=True)
            return
        text = browse_mode_selection()
        if text is not None:
            if text:
                r.append_text(text, separator)
            else:
                r.say(R.NOTHING_SELECTED, command=True)
            return
        def copy():
            r.arm_append(separator)
            send_key("control+c")
        when_keys_released(copy, lambda: r.say(R.NOT_APPENDED, note=_("release the keys and try again"), command=True))

    def _open_gemini(self, context_text=None, auto_prompt=None):
        if not self._ready():
            return
        from . import window
        target = winUser.getForegroundWindow()
        wx.CallAfter(window.show_gemini, self, target, context_text=context_text, auto_prompt=auto_prompt)

    def _current_clipboard_context(self):
        try:
            snap = self.clip.read()
        except Exception:
            snap = None
        if snap is not None and not snap.empty and not snap.excluded:
            if snap.text is not None:
                return snap.text
            if snap.files:
                return "\r\n".join(snap.files)
        top = self.history.top() if self.history is not None else None
        if top is not None and top.can_paste:
            return top.content
        return ""

    # ---- keys with a default gesture, in the order of the help --------------------------------------------------
    @script(description=_("Opens the clipboard history. Type to search, press Enter to paste the chosen entry"),
            category=CATEGORY, gesture="kb:NVDA+shift+h")
    def script_openHistory(self, gesture):
        self._open(favorites=False)

    @script(description=_("Opens the Gemini AI chatbot window"),
            category=CATEGORY, gesture="kb:NVDA+shift+g")
    def script_openGeminiChat(self, gesture):
        self._open_gemini()

    # NVDA+A / NVDA+Shift+A (laptop: J): bound in _bind_append_keys, which can swap them
    @script(description=_("Copies the selected text and adds it on a new line under the last clipboard entry"),
            category=CATEGORY)
    def script_appendOnNewLine(self, gesture):
        self._append_selection(NEW_LINE)

    @script(description=_("Copies the selected text and adds it after a space to the last clipboard entry"),
            category=CATEGORY)
    def script_appendWithSpace(self, gesture):
        self._append_selection(SPACE)

    @script(description=_("Turns append mode on or off. While it is on, every copy is added to the last clipboard entry"),
            category=CATEGORY, gesture="kb:NVDA+control+shift+a", speakOnDemand=True)
    def script_toggleAppendMode(self, gesture):
        if not self._ready():
            return
        on = self.recorder.toggle_append_mode()
        ui.message(_("Append mode on") if on else _("Append mode off"))

    @script(description=_("Pauses the clipboard history, so that copies are not saved in it, for example while you copy passwords. Press again to save copies again"),
            category=CATEGORY, gesture="kb:NVDA+shift+p", speakOnDemand=True)
    def script_togglePause(self, gesture):
        if not self._ready():
            return
        paused = self.recorder.toggle_pause()
        self._save_pause(paused)
        ui.message(_("Clipboard history paused. Copies are not saved.") if paused
                   else _("Clipboard history on. Copies are saved again."))

    # ---- commands without a default gesture (Input gestures lists them; the user can give them a key) --------------
    @script(description=_("Opens the clipboard window on the favorites"), category=CATEGORY)
    def script_openFavorites(self, gesture):
        self._open(favorites=True)

    @script(description=_("Says whether the clipboard history is on or paused, whether append mode is on, and how many entries there are"),
            category=CATEGORY, speakOnDemand=True)
    def script_reportStatus(self, gesture):
        if self._ready():
            ui.message(self.recorder.status())

    @script(description=_("Opens the Gemini AI chatbot with the current clipboard text attached"),
            category=CATEGORY)
    def script_askGeminiClipboard(self, gesture):
        if not self._ready():
            return
        self._open_gemini(context_text=self._current_clipboard_context())
