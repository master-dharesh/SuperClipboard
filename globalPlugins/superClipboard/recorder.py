# -*- coding: UTF-8 -*-
# Super Clipboard -- what happens when the clipboard changes or a copy, cut or paste key is pressed: what is recorded, what
# is said (Copied, Cut, Appended, Pasted, Nothing copied), append, pause, and the add-on's own clipboard changes.
# No NVDA and no Windows here: the clipboard, the timer, speech, the settings and the focus are passed in, so the whole
# behaviour is tested with fakes (tests/test_recorder.py).
# Author: dharesh

import collections
import os
import re
import time

from .history import (DEFAULT_LIMIT, FILES, IMAGE, MAX_ENTRY_CHARS, SEPARATORS, Entry, describe)

try:
    import addonHandler
    addonHandler.initTranslation()
except ImportError:  # outside NVDA (tests)
    def _(text):
        return text

# keys the user pressed (watched, never blocked)
KEY_COPY = "copy"
KEY_CUT = "cut"
KEY_PASTE = "paste"

# what is announced
COPIED = "copied"
CUT = "cut"
APPENDED = "appended"
PASTED = "pasted"
NOTHING = "nothing"                  # Control+C / Control+X did not change the clipboard
EMPTY = "empty"                      # paste key with an empty clipboard
NOTHING_SELECTED = "nothingSelected" # the append command found nothing to copy
NOT_APPENDED = "notAppended"         # the append command copied something that cannot be appended (with a note)

STYLES = ("word", "words", "tone", "off")
ANNOUNCE = ("speech", "tone", "off")    # the setting; with sayWords it gives the style
TONES = {COPIED: (880, 40), CUT: (660, 40), APPENDED: (1100, 60), PASTED: (520, 40), NOTHING: (220, 120),
         EMPTY: (220, 120), NOTHING_SELECTED: (220, 120), NOT_APPENDED: (220, 120)}

DEFAULTS = {
    "maxEntries": DEFAULT_LIMIT,
    "announce": "speech",
    "sayWords": False,
    "announcePaste": True,
    "announceNothing": True,
    "appendSeparator": "newline",
    "swapAppendKeys": False,     # NVDA+A after a space and NVDA+Shift+A on a new line (the plugin binds the keys)
    "storeCopiedFiles": False,   # paths of copied files and folders (off: only "Copied" is said)
    "storeCutFiles": False,      # paths of cut files and folders (they usually move away when pasted)
    "keepHistory": True,
    "maxAgeDays": 0,
    "ignoredApps": "",
    "logEnabled": True,
}

# Programs that say Copy, Cut and Paste themselves (Microsoft Word 365 does, through its own accessibility messages,
# found in the speech log of 30 Oct 2026). There the add-on does not say Copied, Cut or Pasted a second time; Appended,
# Nothing copied and Nothing to paste are still said (Word says nothing for them). One program only, by the user's
# choice: other programs are added when they turn out to do the same.
SELF_ANNOUNCING_APPS = frozenset({"winword"})


def _words():
    return {
        COPIED: _("Copied"),
        CUT: _("Cut"),
        APPENDED: _("Appended"),
        PASTED: _("Pasted"),
        NOTHING: _("Nothing copied"),
        EMPTY: _("Nothing to paste, the clipboard is empty"),
        NOTHING_SELECTED: _("Nothing selected, nothing appended"),
        NOT_APPENDED: _("Not appended"),
    }


def spoken(action, detail=None, note=None, style="word", command=False):
    """(text, tone) for an announcement. style: "word" (Copied), "words" (Copied, and the first words), "tone" (only a
    short tone), "off". A command the user gave (append, paste from the window) is always answered in words."""
    if not command:
        if style == "off":
            return None, None
        if style == "tone":
            return None, TONES.get(action)
    parts = [_words()[action]]
    if style == "words" and detail:
        parts.append(detail)
    if note:
        parts.append(note)
    return ", ".join(parts), None


def parse_names(text):
    """The ignore list: "KeePass.exe, 1password; bitwarden" -> {"keepass", "1password", "bitwarden"}."""
    names = set()
    for part in re.split(r"[,;\n]+", text or ""):
        name = part.strip().lower()
        if name.endswith(".exe"):
            name = name[:-4]
        if name:
            names.add(name)
    return names


class FocusInfo:
    __slots__ = ("app", "password")

    def __init__(self, app="", password=False):
        self.app = app or ""
        self.password = bool(password)


class Recorder:
    DEBOUNCE_MS = 120        # some programs (Word, Excel) set the clipboard several times in a row
    NOTHING_MS = 500         # after Control+C / Control+X: no change within this time = "Nothing copied"
    KEY_SECONDS = 1.5        # a change this soon after the key belongs to the key (Cut or Copied)
    APPEND_MS = 1000         # the append command waits this long for the copy it asked for
    REPEAT_SECONDS = 1.0     # the same content set again this soon, without a key, is the same copy
    NVDA_REPORT_SECONDS = 1.0
    RETRY_MS = 40
    RETRIES = 8

    def __init__(self, history, clipboard, schedule, speak, settings, saver=None, log=None, focus=None,
                 mono=time.monotonic, exists=os.path.exists):
        self.history = history
        self.clip = clipboard
        self.schedule = schedule      # schedule(ms, fn) -> object with cancel()
        self.speak = speak            # speak(text or None, tone or None)
        self.settings = settings      # () -> mapping with the keys of DEFAULTS
        self.saver = saver
        self.log = log or (lambda category, message: None)
        self.focus = focus or FocusInfo
        self.mono = mono
        self.exists = exists
        self.paused = False
        self.append_mode = False
        self.listeners = []           # called after every change of the history (the window refreshes itself)
        self.own_seqs = collections.deque(maxlen=8)
        self.last_seq = self._sequence()
        self.top_is_clipboard = False  # the top entry is what is on the clipboard now
        self._key = None
        self._nothing_timer = None
        self._debounce = None
        self._retries = 0
        self._append = None           # separator of the append command that waits for its copy
        self._append_timer = None
        self._append_waits = 0
        self._nvda_report_at = -100.0
        self._last = (None, -100.0)

    # ---- small helpers ------------------------------------------------------------------------------------------
    def _s(self):
        s = dict(DEFAULTS)
        try:
            s.update(self.settings())
        except Exception:
            pass
        return s

    def _sequence(self):
        try:
            return self.clip.sequence()
        except Exception:
            return 0

    def _separator(self):
        return SEPARATORS.get(self._s()["appendSeparator"], "\r\n")

    @staticmethod
    def _cancel(timer):
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def style(self):
        s = self._s()
        if s["announce"] == "speech":
            return "words" if s["sayWords"] else "word"
        return s["announce"] if s["announce"] in STYLES else "word"

    def say(self, action, detail=None, note=None, command=False):
        text, tone = spoken(action, detail, note, self.style(), command)
        if text or tone:
            self.speak(text, tone)

    def changed(self):
        """The history changed: save soon and let the window refresh."""
        if self.saver is not None:
            self.saver.request()
        for fn in list(self.listeners):
            try:
                fn()
            except Exception as e:
                self.log("ERROR", "listener failed: %r" % (e,))

    def _own(self, seq):
        self.own_seqs.append(seq)
        self.last_seq = seq

    def app_announces(self, focus=None):
        """True in a program that says Copy, Cut and Paste itself (see SELF_ANNOUNCING_APPS)."""
        try:
            if focus is None:
                focus = self.focus()
            return focus.app in SELF_ANNOUNCING_APPS
        except Exception:
            return False

    def note_nvda_report(self):
        """NVDA itself says "Copied to clipboard" and the text (browse mode Control+C, review cursor copy). That is
        NVDA's own behaviour and stays as it is; the add-on only records the copy and does not say "Copied" again."""
        self._nvda_report_at = self.mono()

    # ---- keys ---------------------------------------------------------------------------------------------------
    def on_key(self, kind, check_nothing=True):
        """A copy, cut or paste key was pressed (it still goes to the program as usual)."""
        if kind == KEY_PASTE:
            self._paste_key()
            return
        now = self.mono()
        self._key = (kind, now)
        self._cancel(self._nothing_timer)
        self._nothing_timer = None
        if check_nothing and self._s()["announceNothing"]:
            seq = self._sequence()
            self._nothing_timer = self.schedule(self.NOTHING_MS, lambda: self._check_nothing(seq, now))

    def _check_nothing(self, seq, when):
        self._nothing_timer = None
        if self._key is None or self._key[1] != when:
            return          # the change came and took the key
        if self._sequence() != seq or self._debounce is not None:
            return          # a change is on its way
        if self._append is not None:
            return          # the append command reports itself
        self._key = None
        self.log("NOTHING", "the clipboard did not change after the key")
        self.say(NOTHING)

    def cancel_pending_key(self):
        """Cancels any waiting copy/cut key and its 'Nothing copied' check."""
        self._key = None
        self._cancel(self._nothing_timer)
        self._nothing_timer = None

    def _take_key(self, now):
        key, self._key = self._key, None
        self._cancel(self._nothing_timer)
        self._nothing_timer = None
        if key is not None and now - key[1] <= self.KEY_SECONDS:
            return key[0]
        return None

    def _paste_key(self):
        s = self._s()
        if not s["announcePaste"]:
            return
        try:
            empty = self.clip.is_empty()
        except Exception:
            empty = False
        if empty:
            self.log("PASTE", "paste key, the clipboard is empty")
            self.say(EMPTY)
            return
        top = self.history.top()
        current = top is not None and self.top_is_clipboard and self._sequence() == self.last_seq and not self.paused
        self.log("PASTE", "paste key %s" % (describe(top) if current else "<not in the history>"))
        if self.app_announces():
            self.log("QUIET", "the program says Paste itself; not said twice")
            return
        self.say(PASTED, top.preview(60) if current else None)

    # ---- clipboard changes --------------------------------------------------------------------------------------
    def on_update(self):
        """Windows says the clipboard changed. Handled a moment later, once the program has finished writing."""
        self._cancel(self._debounce)
        self._debounce = self.schedule(self.DEBOUNCE_MS, self._process)

    def _process(self):
        self._debounce = None
        seq = self._sequence()
        if seq == self.last_seq:
            return
        if seq in self.own_seqs:
            self.last_seq = seq
            self.log("OWN", "the add-on's own clipboard change, not recorded again")
            return
        try:
            snap = self.clip.read()
        except Exception as e:
            if self._retries < self.RETRIES:
                self._retries += 1
                self._debounce = self.schedule(self.RETRY_MS, self._process)
                return
            self._retries = 0
            self.last_seq = seq
            self.top_is_clipboard = False
            self.log("ERROR", "could not read the clipboard after %d tries: %s" % (self.RETRIES + 1, e.__class__.__name__))
            key = self._take_key(self.mono())
            if key is not None:
                self.say(CUT if key == KEY_CUT else COPIED)
            return
        self._retries = 0
        self.last_seq = snap.seq or seq
        self._handle(snap)

    def _skip_reason(self, snap, cut=False, focus=None):
        """(reason for the log, note to say) when the content must not be recorded, else (None, None)."""
        s = self._s()
        if self.paused:
            return "the clipboard history is paused", None
        if snap.excluded:
            return snap.excluded, None
        if focus is None:
            focus = self.focus()
        ignored = parse_names(s["ignoredApps"])
        if ignored and (snap.owner_app in ignored or focus.app in ignored):
            return "program in the ignore list", None
        if focus.password:
            return "copied from a password field", None
        if snap.files is not None:
            if cut and not s["storeCutFiles"]:
                return "paths of cut files are not saved (setting)", None
            if not cut and not s["storeCopiedFiles"]:
                return "paths of copied files are not saved (setting)", None
        too_long = snap.too_long or (len(snap.text) if snap.text is not None and len(snap.text) > MAX_ENTRY_CHARS else 0)
        if too_long:
            return "too long (%d characters)" % too_long, _("too long to keep in the history")
        if snap.text is None and snap.files is None and not snap.image:
            return "no text, files or image on the clipboard", None
        return None, None

    def _entry(self, snap, cut, focus=None):
        app = snap.owner_app or (focus.app if focus is not None else self.focus().app)
        if snap.files is not None:
            return Entry.from_files(snap.files, cut=cut, app=app)
        if snap.text is not None:
            return Entry.from_text(snap.text, app=app)
        return Entry.from_image(snap.image[0], snap.image[1], app=app)

    @staticmethod
    def _would_exceed_max(top, entry, sep):
        if top is None or top.kind == IMAGE or entry.kind == IMAGE:
            return False
        if top.kind == FILES and entry.kind == FILES:
            return False
        head = top.content.rstrip("\r\n") if sep else top.content
        return len(head) + len(sep) + len(entry.content) > MAX_ENTRY_CHARS

    def _handle(self, snap):
        now = self.mono()
        if snap.empty:
            self.top_is_clipboard = False
            self.log("EMPTY", "the clipboard was emptied")
            return      # a waiting key or append stays: the program may write in a second step
        key = self._take_key(now)
        sep = self._take_append()
        append = sep is not None
        cut = key == KEY_CUT or snap.moved
        word = CUT if cut else COPIED
        focus = self.focus()
        reason, note = self._skip_reason(snap, cut, focus=focus)
        if reason:
            self.top_is_clipboard = False
            self.log("SKIP", "%s, not recorded" % reason)
            if append:
                self.say(NOT_APPENDED, note=note, command=True)
            elif note is None and now - self._nvda_report_at <= self.NVDA_REPORT_SECONDS:
                self.log("QUIET", "NVDA said Copied itself (its own message is kept); not said twice")
            elif note is None and self.app_announces(focus):
                self.log("QUIET", "the program says Copy or Cut itself; not said twice")
            else:
                self.say(word, note=note)
            return
        entry = self._entry(snap, cut, focus=focus)
        joining = (append or self.append_mode) and entry.kind != IMAGE
        if not joining and key is None and self._last[0] == entry.key() and now - self._last[1] <= self.REPEAT_SECONDS:
            self.top_is_clipboard = self.history.top() is not None and self.history.top().key() == entry.key()
            self.log("REPEAT", "the same content was set again, counted once")
            return
        note = None
        if append and entry.kind == IMAGE:
            stored, action, note = self.history.add(entry), word, _("an image cannot be appended")
            self.top_is_clipboard = True
        elif joining:
            used_sep = sep if append else self._separator()
            if self._would_exceed_max(self.history.top(), entry, used_sep):
                stored, action = self.history.add(entry), word
                if append:
                    note = _("too long to append")
                self.top_is_clipboard = True
            else:
                stored, joined = self.history.append_to_top(entry, used_sep)
                action = APPENDED if joined else word
                self.top_is_clipboard = self._write_back(stored) if joined else True
        else:
            stored, action = self.history.add(entry), word
            self.top_is_clipboard = True
        self._last = (stored.key(), now)
        source = "append command" if append else "append mode" if joining else "key" if key else "no key (menu or program)"
        self.log(action.upper(), "%s, %s, from %s" % (describe(entry), source, entry.app or "?"))
        self.changed()
        if action in (COPIED, CUT) and not append and now - self._nvda_report_at <= self.NVDA_REPORT_SECONDS:
            self.log("QUIET", "NVDA said Copied itself (its own message is kept); not said twice")
            return
        if action in (COPIED, CUT) and not append and self.app_announces(focus):
            self.log("QUIET", "the program says Copy or Cut itself; not said twice")
            return
        self.say(action, entry.preview(60), note=note, command=append)

    def _write_back(self, entry):
        """Puts the grown entry on the clipboard, so that a paste gives all of it."""
        try:
            seq = self.clip.write_files(entry.files) if entry.kind == FILES else self.clip.write_text(entry.content)
        except Exception as e:
            self.log("ERROR", "could not put the appended entry on the clipboard: %s" % e.__class__.__name__)
            return False
        self._own(seq)
        return True

    # ---- append ---------------------------------------------------------------------------------------------------
    def arm_append(self, separator=None):
        """The append command is about to send Control+C: the next clipboard change is added under the top entry,
        after `separator` (default: the one in the settings)."""
        self._cancel(self._append_timer)
        self._append = self._separator() if separator is None else separator
        self._append_waits = 0
        self._append_timer = self.schedule(self.APPEND_MS, self._append_timeout)

    def _take_append(self):
        """The separator of the waiting append command (and it stops waiting), or None."""
        sep, self._append = self._append, None
        self._cancel(self._append_timer)
        self._append_timer = None
        return sep

    def _append_timeout(self):
        self._append_timer = None
        if self._append is None:
            return
        if (self._sequence() != self.last_seq or self._debounce is not None) and self._append_waits < 2:
            self._append_waits += 1      # the copy is on its way: wait a little longer
            self._append_timer = self.schedule(300, self._append_timeout)
            return
        self._append = None
        self.log("APPEND", "the append command copied nothing")
        self.say(NOTHING_SELECTED, command=True)

    def append_text(self, text, separator=None, app=""):
        """Appends text that NVDA read itself (the selection in browse mode)."""
        focus = self.focus()
        ignored = parse_names(self._s()["ignoredApps"])
        if focus.password:
            self.log("SKIP", "append command from a password field")
            self.say(NOT_APPENDED, command=True)
            return None
        if ignored and (app in ignored or focus.app in ignored):
            self.log("SKIP", "append command from a program in the ignore list")
            self.say(NOT_APPENDED, command=True)
            return None
        if len(text) > MAX_ENTRY_CHARS:
            self.log("SKIP", "append command text too long (%d characters)" % len(text))
            self.say(NOT_APPENDED, note=_("too long to keep in the history"), command=True)
            return None
        return self._append_entry(Entry.from_text(text, app=app or focus.app), separator)

    def append_entry(self, entry, separator=None):
        """The window's Append: adds an entry of the list under the current (top) entry. None when it is the top entry."""
        top = self.history.top()
        if top is not None and top.key() == entry.key():
            return None
        return self._append_entry(entry.copy(), separator)

    def _append_entry(self, entry, separator=None):
        if entry.kind == IMAGE:
            self.say(NOT_APPENDED, note=_("an image cannot be appended"), command=True)
            return None
        if self.paused:
            self.log("SKIP", "append command while the clipboard history is paused")
            self.say(NOT_APPENDED, note=_("the clipboard history is paused"), command=True)
            return None
        used_sep = self._separator() if separator is None else separator
        if self._would_exceed_max(self.history.top(), entry, used_sep):
            self.log("SKIP", "append command result too long")
            self.say(NOT_APPENDED, note=_("too long to keep in the history"), command=True)
            return None
        stored, joined = self.history.append_to_top(entry, used_sep)
        self.top_is_clipboard = self._write_back(stored)
        if self.top_is_clipboard:
            self._last = (stored.key(), self.mono())
        self.log("APPENDED" if joined else "COPIED", "%s by command" % describe(entry))
        self.changed()
        self.say(APPENDED if joined else COPIED, entry.preview(60), command=True)
        return stored

    # ---- the window's copy and paste ------------------------------------------------------------------------------
    def put_on_clipboard(self, entry):
        """Puts an entry on the clipboard and moves it to the top of the history. Files are always put back as a copy,
        without the ones that no longer exist. Returns (entry now at the top, number of missing files).
        Raises ValueError for an image and FileNotFoundError when none of the files exists."""
        self.cancel_pending_key()
        if entry.kind == IMAGE:
            raise ValueError("an image entry has no content")
        missing = 0
        if entry.kind == FILES:
            present = [p for p in entry.files if self.exists(p)]
            missing = len(entry.files) - len(present)
            if not present:
                raise FileNotFoundError("none of the files exists")
            entry = Entry.from_files(present, app=entry.app)
            seq = self.clip.write_files(present)
        else:
            seq = self.clip.write_text(entry.text)
        self._own(seq)
        stored = self.history.add(entry)
        self.top_is_clipboard = True
        self.log("COPY", "%s put on the clipboard from the window%s" % (describe(stored), ", %d file(s) missing" % missing if missing else ""))
        self.changed()
        return stored, missing

    # ---- switches -------------------------------------------------------------------------------------------------
    def toggle_pause(self):
        self.paused = not self.paused
        self.log("PAUSE", "clipboard history paused" if self.paused else "clipboard history on again")
        return self.paused

    def toggle_append_mode(self):
        self.append_mode = not self.append_mode
        self.log("APPEND", "append mode on" if self.append_mode else "append mode off")
        return self.append_mode

    def status(self):
        n_entries = len(self.history.entries)
        n_favorites = len(self.history.favorites)
        parts = [_("Clipboard history paused") if self.paused else _("Clipboard history on"),
                 _("append mode on") if self.append_mode else _("append mode off"),
                 _("1 entry") if n_entries == 1 else _("{n} entries").format(n=n_entries),
                 _("1 favorite") if n_favorites == 1 else _("{n} favorites").format(n=n_favorites)]
        return ", ".join(parts)

    def shutdown(self):
        for t in (self._nothing_timer, self._debounce, self._append_timer):
            self._cancel(t)
        self._nothing_timer = self._debounce = self._append_timer = None
        self.listeners = []
