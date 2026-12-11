# -*- coding: UTF-8 -*-
# Super Clipboard -- the window "Clipboard history" (standard wx controls only, in this Tab order): Show (Clipboard
# history or Favorites), Search, the list of entries, the full text of the chosen entry (read-only, line by line), and
# the buttons. The list is a Windows list view (as in Explorer), so NVDA itself says "3 of 12" for each entry. The Applications key or
# Shift+F10 on an entry opens the same actions as a menu (like a context menu).
# Keys: Enter paste, Control+C copy, F2 edit, Delete delete, Control+Tab History/Favorites, Escape close.
# Author: dharesh

import os
import re
import threading

import addonHandler
import gui
import winUser
import wx
from gui import guiHelper
from logHandler import log

from . import activityLog
from . import gemini
from . import history as H
from . import recorder as R
from . import winclip
from . import say_soon     # messages after a key must come after NVDA's own stop of speech

addonHandler.initTranslation()

_dialog = None
_gemini_dialog = None
_URL = re.compile(r"(https?://[^\s<>\"']+|www\.[^\s<>\"']+)", re.I)


def gone(path):
    """True when a file or folder is no longer at its place. Only local drives are checked: a network path could make
    the window wait."""
    return winclip.is_local(path) and not os.path.exists(path)


def show(plugin, favorites, target):
    """Opens the window, or brings it back to the front when it is already open."""
    global _dialog
    if _dialog is not None:
        try:
            if target and target != _dialog.GetHandle():
                _dialog.target = target
            _dialog.set_view(favorites)
            if _dialog.IsIconized():
                _dialog.Iconize(False)
            _dialog.Raise()
            _dialog.search.SetFocus()
            return
        except RuntimeError:        # the wx window is already gone
            _dialog = None
    gui.mainFrame.prePopup()
    try:
        _dialog = ClipboardDialog(gui.mainFrame, plugin, favorites, target)
        _dialog.Show()
    finally:
        gui.mainFrame.postPopup()
    activityLog.write("WINDOW", "opened (%s)" % ("favorites" if favorites else "history"))


def show_gemini(plugin, target, context_text=None, auto_prompt=None):
    """Opens the Gemini chat window, or brings it back to the front when it is already open."""
    global _gemini_dialog
    if _gemini_dialog is not None:
        try:
            if target and target != _gemini_dialog.GetHandle():
                _gemini_dialog.target = target
            if context_text is not None:
                _gemini_dialog.load_context(context_text, reset=bool(auto_prompt))
            if _gemini_dialog.IsIconized():
                _gemini_dialog.Iconize(False)
            _gemini_dialog.Raise()
            if auto_prompt:
                _gemini_dialog.send_prompt(auto_prompt)
            else:
                _gemini_dialog.prompt.SetFocus()
            return
        except RuntimeError:
            _gemini_dialog = None
    gui.mainFrame.prePopup()
    try:
        _gemini_dialog = GeminiChatDialog(gui.mainFrame, plugin, target, context_text=context_text,
                                          auto_prompt=auto_prompt)
        _gemini_dialog.Show()
    finally:
        gui.mainFrame.postPopup()
    activityLog.write("WINDOW", "Gemini chat opened")


def close_all():
    global _dialog, _gemini_dialog
    for dlg in (_dialog, _gemini_dialog):
        if dlg is not None:
            try:
                dlg.Destroy()
            except RuntimeError:
                pass
    _dialog = None
    _gemini_dialog = None


def first_url(text):
    m = _URL.search(text or "")
    if not m:
        return None
    url = m.group(1).rstrip(".,;:!?)]}")
    return url if url.lower().startswith("http") else "http://" + url


def file_name_for(entry):
    """A safe file name from the first words of an entry."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", entry.preview(40))
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name or _("Clipboard entry")


def paste_entry(plugin, entry, target):
    """Puts the entry on the clipboard, goes back to the program the window was opened from and presses Control+V."""
    from . import send_key, when_keys_released
    r = plugin.recorder
    try:
        stored, missing = r.put_on_clipboard(entry)
    except FileNotFoundError:
        say_soon(_("These files are no longer there. Nothing was pasted."))
        return
    except ValueError:
        say_soon(_("Only the size of this image was kept, so it cannot be pasted."))
        return
    except Exception:
        log.error("Super Clipboard: could not put the entry on the clipboard", exc_info=True)
        activityLog.writeException("ERROR", "paste from the window: could not write the clipboard")
        say_soon(_("The clipboard is busy. Please try again."))
        return
    note = _("{n} of the files are no longer there").format(n=missing) if missing else None
    if not target or not winclip.IsWindow(target):
        r.say(R.COPIED, stored.preview(60), note=_("the program you came from is closed"), command=True)
        return
    state = {"tries": 0}

    def send():
        send_key("control+v")
        activityLog.write("PASTE", "%s pasted from the window" % H.describe(stored))
        if r.app_announces() and not note:
            return              # Word says Paste itself
        r.say(R.PASTED, stored.preview(60), note=note, command=True)

    def step():
        if winUser.getForegroundWindow() == target:
            wx.CallLater(120, when_keys_released, send,
                         lambda: r.say(R.COPIED, note=_("release the keys, then press Control plus V"), command=True))
            return
        state["tries"] += 1
        if state["tries"] == 4:
            try:
                winUser.setForegroundWindow(target)
            except Exception:
                pass
        if state["tries"] < 40:
            wx.CallLater(50, step)
        else:
            activityLog.write("PASTE", "could not return to the program; the entry is on the clipboard")
            r.say(R.COPIED, note=_("press Control plus V to paste it"), command=True)
    wx.CallLater(50, step)


class TextDialog(wx.Dialog):
    """Edit an entry or type a new favorite. Tab goes to OK; Control+Enter is OK as well."""

    def __init__(self, parent, title, text=""):
        super().__init__(parent, title=title)
        main = wx.BoxSizer(wx.VERTICAL)
        helper = guiHelper.BoxSizerHelper(self, orientation=wx.VERTICAL)
        self.edit = helper.addLabeledControl(_("&Text:"), wx.TextCtrl, style=wx.TE_MULTILINE | wx.TE_RICH2,
                                             size=(560, 220))
        self.edit.SetValue(text)
        helper.addDialogDismissButtons(self.CreateButtonSizer(wx.OK | wx.CANCEL))
        main.Add(helper.sizer, border=guiHelper.BORDER_FOR_DIALOGS, flag=wx.ALL | wx.EXPAND)
        main.Fit(self)
        self.SetSizer(main)
        self.Bind(wx.EVT_CHAR_HOOK, self.onCharHook)
        self.edit.SetFocus()
        self.CentreOnScreen()

    def onCharHook(self, evt):
        if evt.GetKeyCode() in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER) and evt.ControlDown():
            self.EndModal(wx.ID_OK)
            return
        evt.Skip()

    def value(self):
        """The text with Windows line ends (the edit box gives plain line feeds)."""
        return self.edit.GetValue().replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")


class ClipboardDialog(wx.Dialog):
    COUNT_DELAY_MS = 600

    def __init__(self, parent, plugin, favorites, target):
        super().__init__(parent, title=_("Favorites") if favorites else _("Clipboard history"),
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self.plugin = plugin
        self.recorder = plugin.recorder
        self.history = plugin.history
        self.target = target
        self.favorites = bool(favorites)
        self.shown = []
        self._count_timer = None
        main = wx.BoxSizer(wx.VERTICAL)
        helper = guiHelper.BoxSizerHelper(self, orientation=wx.VERTICAL)
        self.viewChoice = helper.addLabeledControl(_("Sho&w:"), wx.Choice, choices=[_("Clipboard history"), _("Favorites")])
        self.search = helper.addLabeledControl(_("&Search:"), wx.TextCtrl, style=wx.TE_PROCESS_ENTER)
        self.list = helper.addLabeledControl(_("&Entries:"), wx.ListCtrl, size=(620, 280),
                                             style=wx.LC_REPORT | wx.LC_SINGLE_SEL | wx.LC_NO_HEADER)
        self.list.InsertColumn(0, _("Entry"), width=600)
        self.details = helper.addLabeledControl(_("Full &text:"), wx.TextCtrl,
                                                style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_RICH2, size=(620, 160))
        row1 = guiHelper.ButtonHelper(wx.HORIZONTAL)
        self.pasteButton = row1.addButton(self, label=_("&Paste"))
        self.copyButton = row1.addButton(self, label=_("&Copy"))
        self.appendButton = row1.addButton(self, label=_("&Append"))
        self.favoriteButton = row1.addButton(self, label=_("Add to &favorites"))
        self.editButton = row1.addButton(self, label=_("Ed&it"))
        self.deleteButton = row1.addButton(self, label=_("&Delete"))
        self.moreButton = row1.addButton(self, label=_("&More actions"))
        helper.addItem(row1)
        row2 = guiHelper.ButtonHelper(wx.HORIZONTAL)
        self.askGeminiButton = row2.addButton(self, label=_("Ask &Gemini"))
        self.newFavoriteButton = row2.addButton(self, label=_("&New favorite"))
        self.clearButton = row2.addButton(self, label=_("Clear clipboard &history"))
        self.closeButton = row2.addButton(self, id=wx.ID_CLOSE, label=_("Close"))
        helper.addItem(row2)
        main.Add(helper.sizer, border=guiHelper.BORDER_FOR_DIALOGS, flag=wx.ALL | wx.EXPAND, proportion=1)
        self.SetSizer(main)
        main.Fit(self)
        self.SetEscapeId(wx.ID_CLOSE)

        self.viewChoice.Bind(wx.EVT_CHOICE, lambda evt: self.set_view(self.viewChoice.GetSelection() == 1))
        self.search.Bind(wx.EVT_TEXT, self.onSearchText)
        self.search.Bind(wx.EVT_TEXT_ENTER, lambda evt: self.focus_list())
        self.list.Bind(wx.EVT_LIST_ITEM_SELECTED, lambda evt: self.update_details())
        self.list.Bind(wx.EVT_LIST_ITEM_ACTIVATED, lambda evt: self.safe(self.paste))   # double click (Enter: onCharHook)
        self.list.Bind(wx.EVT_CONTEXT_MENU, self.onContextMenu)
        self.Bind(wx.EVT_CHAR_HOOK, self.onCharHook)
        for button, action in ((self.pasteButton, self.paste), (self.copyButton, self.copy),
                               (self.appendButton, lambda: self.append(None)), (self.favoriteButton, self.toggle_favorite),
                               (self.editButton, self.edit), (self.deleteButton, self.delete),
                               (self.moreButton, self.more), (self.askGeminiButton, lambda: self.ask_gemini(None)),
                               (self.newFavoriteButton, self.new_favorite),
                               (self.clearButton, self.clear_history)):
            button.Bind(wx.EVT_BUTTON, lambda evt, a=action: self.safe(a))
        self.closeButton.Bind(wx.EVT_BUTTON, lambda evt: self.Close())
        self.Bind(wx.EVT_CLOSE, self.onClose)

        self.recorder.listeners.append(self.on_history_changed)
        self.viewChoice.SetSelection(1 if self.favorites else 0)
        self.refresh(index=0)
        self.CentreOnScreen()
        self.search.SetFocus()

    # ---- helpers ------------------------------------------------------------------------------------------------
    def safe(self, action):
        try:
            action()
        except Exception:
            log.error("Super Clipboard: window action failed", exc_info=True)
            activityLog.writeException("ERROR", "window action failed")
            say_soon(_("That did not work. Details are in the Super Clipboard log."))

    def selected_index(self):
        return self.list.GetFirstSelected()

    def select(self, i):
        self.list.Select(i)
        self.list.Focus(i)

    def current(self):
        i = self.selected_index()
        return self.shown[i] if 0 <= i < len(self.shown) else None

    def view_name(self):
        return _("Favorites") if self.favorites else _("Clipboard history")

    def refresh(self, keep_id=None, index=None):
        """Fills the list for the current view and search. The selection stays on the same entry (keep_id, by default
        the selected one), else on the same position."""
        cur = self.current()
        old_index = self.selected_index()
        if keep_id is None and cur is not None:
            keep_id = cur.id
        self.shown = self.history.search(self.search.GetValue(), favorites=self.favorites)
        fav_keys = {f.key() for f in self.history.favorites} if not self.favorites else set()
        self.list.DeleteAllItems()
        for i, e in enumerate(self.shown):
            missing = sum(1 for p in e.files if gone(p)) if e.kind == H.FILES else 0
            self.list.InsertItem(i, H.entry_label(e, favorite=e.key() in fav_keys, missing=missing))
        if self.shown:
            ids = [e.id for e in self.shown]
            if index is None:
                index = ids.index(keep_id) if keep_id in ids else max(0, min(old_index, len(ids) - 1))
            self.select(min(index, len(ids) - 1))
        self.update_details()

    def update_details(self):
        e = self.current()
        if e is None:
            self.details.SetValue(_("No entries.") if not self.search.GetValue().strip() else _("No results."))
        else:
            self.details.SetValue(H.entry_details(e, exists=lambda p: not gone(p)))
        has = e is not None
        for b in (self.pasteButton, self.copyButton, self.appendButton, self.favoriteButton, self.deleteButton,
                  self.moreButton):
            b.Enable(has)
        self.askGeminiButton.Enable(has and e.can_paste)
        self.editButton.Enable(has and e.kind == H.TEXT)
        if self.favorites:
            self.favoriteButton.SetLabel(_("Remove from &favorites"))
        else:
            self.favoriteButton.SetLabel(_("Remove from &favorites") if has and self.history.is_favorite(e)
                                         else _("Add to &favorites"))

    def on_history_changed(self):
        try:
            self.refresh()
        except RuntimeError:        # the window is closing
            pass

    def set_view(self, favorites, announce=False):
        favorites = bool(favorites)
        if favorites != self.favorites:
            self.favorites = favorites
            self.viewChoice.SetSelection(1 if favorites else 0)
            self.SetTitle(self.view_name())
            self.refresh(index=0)
        if announce:
            n = len(self.shown)
            count_text = _("1 entry") if n == 1 else _("{n} entries").format(n=n)
            say_soon(_("{view}, {count}").format(view=self.view_name(), count=count_text))

    def focus_list(self):
        if self.shown and self.selected_index() < 0:
            self.select(0)
            self.update_details()
        self.list.SetFocus()

    # ---- events -------------------------------------------------------------------------------------------------
    def onSearchText(self, evt):
        self.refresh(index=0)
        if self._count_timer is not None:
            self._count_timer.Stop()
        self._count_timer = wx.CallLater(self.COUNT_DELAY_MS, self.say_count)

    def say_count(self):
        self._count_timer = None
        try:
            if not self.search.HasFocus():
                return
        except RuntimeError:
            return
        n = len(self.shown)
        say_soon(_("No results") if n == 0 else _("1 result") if n == 1 else _("{n} results").format(n=n))

    def onCharHook(self, evt):
        key = evt.GetKeyCode()
        focus = self.FindFocus()
        ctrl, shift, alt = evt.ControlDown(), evt.ShiftDown(), evt.AltDown()
        if key == wx.WXK_TAB and ctrl and not alt:
            self.set_view(not self.favorites, announce=True)
            return
        if focus is self.search and key in (wx.WXK_DOWN, wx.WXK_NUMPAD_DOWN) and not (ctrl or shift or alt):
            self.focus_list()
            return
        if focus is self.list and not alt:
            if key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER) and not (ctrl or shift):
                self.safe(self.paste)
                return
            if key in (wx.WXK_DELETE, wx.WXK_NUMPAD_DELETE) and not (ctrl or shift):
                self.safe(self.delete)
                return
            if key == wx.WXK_F2 and not (ctrl or shift):
                self.safe(self.edit)
                return
            if key == ord("C") and ctrl and not shift:
                self.safe(self.copy)
                return
        evt.Skip()

    def onContextMenu(self, evt):
        self.safe(self.more)

    def onClose(self, evt):
        global _dialog
        try:
            self.recorder.listeners.remove(self.on_history_changed)
        except ValueError:
            pass
        if self._count_timer is not None:
            self._count_timer.Stop()
        if _dialog is self:
            _dialog = None
        activityLog.write("WINDOW", "closed")
        self.Destroy()

    # ---- actions ------------------------------------------------------------------------------------------------
    def paste(self):
        e = self.current()
        if e is None:
            return
        if not e.can_paste:
            say_soon(_("Only the size of this image was kept, so it cannot be pasted."))
            return
        plugin, target = self.plugin, self.target
        self.Close()
        wx.CallAfter(paste_entry, plugin, e, target)

    def copy(self):
        self.recorder.cancel_pending_key()
        e = self.current()
        if e is None:
            return
        if not e.can_paste:
            say_soon(_("Only the size of this image was kept, so it cannot be copied."))
            return
        try:
            stored, missing = self.recorder.put_on_clipboard(e)
        except FileNotFoundError:
            say_soon(_("These files are no longer there. Nothing was copied."))
            return
        self.refresh(keep_id=stored.id)
        note = _("{n} of the files are no longer there").format(n=missing) if missing else None
        self.recorder.say(R.COPIED, stored.preview(60), note=note, command=True)

    def append(self, separator):
        e = self.current()
        if e is None:
            return
        if e.kind == H.IMAGE:
            self.recorder.say(R.NOT_APPENDED, note=_("an image cannot be appended"), command=True)
            return
        stored = self.recorder.append_entry(e, separator)     # None: the separator of the settings
        if stored is None and self.history.top() is not None and self.history.top().key() == e.key():
            say_soon(_("This is the current clipboard entry. Choose another entry to append to it."))

    def toggle_favorite(self):
        e = self.current()
        if e is None:
            return
        if self.favorites:
            self.history.remove(e.id)
            self.recorder.changed()
            say_soon(_("Removed from favorites"))
            return
        now_favorite = self.history.toggle_favorite(e)
        self.recorder.changed()
        say_soon(_("Added to favorites") if now_favorite else _("Removed from favorites"))

    def edit(self):
        e = self.current()
        if e is None:
            return
        if e.kind != H.TEXT:
            say_soon(_("Only text entries can be edited."))
            return
        dlg = TextDialog(self, _("Edit entry"), e.text)
        try:
            if dlg.ShowModal() != wx.ID_OK:
                return
            text = dlg.value()
        finally:
            dlg.Destroy()
        if not text.strip():
            say_soon(_("The text is empty. The entry was not changed."))
            return
        if len(text) > H.MAX_ENTRY_CHARS:
            say_soon(_("This text is too long."))
            return
        try:
            self.history.edit(e.id, text)
        except KeyError:
            say_soon(_("This entry is no longer in the list."))
            return
        if self.history.top() is e:
            self.recorder.top_is_clipboard = False
        activityLog.write("ACTION", "entry edited %s" % H.describe(e))
        self.recorder.changed()
        say_soon(_("Changed"))

    def delete(self):
        e = self.current()
        if e is None:
            return
        self.history.remove(e.id)
        activityLog.write("ACTION", "entry deleted from the %s" % ("favorites" if self.favorites else "history"))
        self.recorder.changed()
        say_soon(_("Deleted"))

    def new_favorite(self):
        dlg = TextDialog(self, _("New favorite"))
        try:
            if dlg.ShowModal() != wx.ID_OK:
                return
            text = dlg.value()
        finally:
            dlg.Destroy()
        if not text.strip():
            return
        fav = self.history.new_favorite(text)
        self.favorites = True
        self.viewChoice.SetSelection(1)
        self.SetTitle(self.view_name())
        self.search.ChangeValue("")
        self.recorder.changed()
        self.refresh(keep_id=fav.id)
        self.list.SetFocus()
        say_soon(_("Added to favorites"))

    def clear_history(self):
        n = len(self.history.entries)
        if not n:
            say_soon(_("The clipboard history is already empty."))
            return
        answer = wx.MessageBox(_("Delete all {n} entries of the clipboard history? The favorites are kept.").format(n=n),
                               _("Clear clipboard history"), wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING, self)
        if answer != wx.YES:
            return
        self.history.clear_history()
        activityLog.write("ACTION", "history cleared (%d entries)" % n)
        self.recorder.changed()
        say_soon(_("Clipboard history cleared"))

    def save_as_file(self):
        e = self.current()
        if e is None:
            return
        if e.kind == H.IMAGE:
            say_soon(_("Only the size of this image was kept, so it cannot be saved."))
            return
        folder = activityLog.folder()
        if not folder:
            say_soon(_("The Documents folder could not be found."))
            return
        base = file_name_for(e)
        path = os.path.join(folder, base + ".txt")
        n = 2
        while os.path.exists(path):
            path = os.path.join(folder, "%s (%d).txt" % (base, n))
            n += 1
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            f.write(e.content)
        activityLog.write("ACTION", "entry saved as a text file %s" % H.describe(e))
        say_soon(_("Saved as {name} in Documents, Super Clipboard").format(name=os.path.basename(path)))

    def open_link(self):
        e = self.current()
        url = first_url(e.content) if e is not None and e.kind == H.TEXT else None
        if not url:
            say_soon(_("There is no web address in this entry."))
            return
        os.startfile(url)
        say_soon(_("Opening the link"))

    def ask_gemini(self, prompt=None):
        e = self.current()
        if e is None:
            return
        if not e.can_paste:
            say_soon(_("Only the size of this image was kept, so it cannot be sent to Gemini."))
            return
        plugin, target, text = self.plugin, self.target, e.content
        self.Close()
        wx.CallAfter(show_gemini, plugin, target, context_text=text, auto_prompt=prompt)

    def more(self):
        """The entry menu (Applications key, Shift+F10, More actions)."""
        e = self.current()
        if e is None:
            say_soon(_("No entries."))
            return
        items = []
        if e.can_paste:
            items += [(_("&Paste"), self.paste), (_("&Copy"), self.copy)]
            items += [(_("Append on a new &line"), lambda: self.append(H.SEPARATORS["newline"])),
                      (_("Append after a &space"), lambda: self.append(H.SEPARATORS["space"]))]
            items += [(_("Ask &Gemini..."), lambda: self.ask_gemini(None)),
                      (_("Gemini: &Summarize"), lambda: self.ask_gemini(gemini.QUICK_PROMPTS["summarize"])),
                      (_("Gemini: &Explain"), lambda: self.ask_gemini(gemini.QUICK_PROMPTS["explain"])),
                      (_("Gemini: &Translate to English"), lambda: self.ask_gemini(gemini.QUICK_PROMPTS["translate"])),
                      (_("Gemini: Fix &grammar"), lambda: self.ask_gemini(gemini.QUICK_PROMPTS["fixGrammar"]))]
        if self.favorites:
            items.append((_("Remove from &favorites"), self.toggle_favorite))
        else:
            items.append((_("Remove from &favorites") if self.history.is_favorite(e) else _("Add to &favorites"),
                          self.toggle_favorite))
        if e.kind == H.TEXT:
            items.append((_("Ed&it"), self.edit))
        items.append((_("&Delete"), self.delete))
        if e.can_paste:
            items.append((_("Save as a te&xt file"), self.save_as_file))
        if e.kind == H.TEXT and first_url(e.text):
            items.append((_("&Open link"), self.open_link))
        menu = wx.Menu()
        for label, action in items:
            item = menu.Append(wx.ID_ANY, label)
            menu.Bind(wx.EVT_MENU, lambda evt, a=action: self.safe(a), item)
        self.list.PopupMenu(menu)
        menu.Destroy()


class GeminiChatDialog(wx.Dialog):
    """Accessible Gemini AI chatbot dialog inside Super Clipboard."""

    def __init__(self, parent, plugin, target, context_text=None, auto_prompt=None):
        super().__init__(parent, title=_("Super Clipboard - Gemini Chat"),
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self.plugin = plugin
        self.recorder = plugin.recorder
        self.target = target
        self.session = gemini.ChatSession(context_text=context_text)
        self.client = gemini.GeminiClient()
        self._busy = False
        self._req_id = 0

        main = wx.BoxSizer(wx.VERTICAL)
        helper = guiHelper.BoxSizerHelper(self, orientation=wx.VERTICAL)
        self.contextBox = helper.addLabeledControl(
            _("Clipboard &context:"), wx.TextCtrl, style=wx.TE_READONLY, size=(640, -1))
        self.transcript = helper.addLabeledControl(
            _("&Conversation:"), wx.TextCtrl,
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_RICH2, size=(640, 260))
        self.prompt = helper.addLabeledControl(
            _("&Message (Enter sends, Shift+Enter new line):"), wx.TextCtrl,
            style=wx.TE_MULTILINE | wx.TE_PROCESS_ENTER, size=(640, 90))

        row1 = guiHelper.ButtonHelper(wx.HORIZONTAL)
        self.sendButton = row1.addButton(self, label=_("&Send"))
        self.attachButton = row1.addButton(self, label=_("&Attach clipboard"))
        self.copyReplyButton = row1.addButton(self, label=_("&Copy last reply"))
        self.pasteReplyButton = row1.addButton(self, label=_("&Paste last reply"))
        helper.addItem(row1)

        row2 = guiHelper.ButtonHelper(wx.HORIZONTAL)
        self.clearButton = row2.addButton(self, label=_("C&lear chat"))
        self.closeButton = row2.addButton(self, id=wx.ID_CLOSE, label=_("Close"))
        helper.addItem(row2)

        main.Add(helper.sizer, border=guiHelper.BORDER_FOR_DIALOGS, flag=wx.ALL | wx.EXPAND, proportion=1)
        self.SetSizer(main)
        main.Fit(self)
        self.SetEscapeId(wx.ID_CLOSE)

        self.sendButton.Bind(wx.EVT_BUTTON, lambda evt: self.on_send())
        self.attachButton.Bind(wx.EVT_BUTTON, lambda evt: self.attach_clipboard())
        self.copyReplyButton.Bind(wx.EVT_BUTTON, lambda evt: self.copy_reply())
        self.pasteReplyButton.Bind(wx.EVT_BUTTON, lambda evt: self.paste_reply())
        self.clearButton.Bind(wx.EVT_BUTTON, lambda evt: self.clear_chat())
        self.closeButton.Bind(wx.EVT_BUTTON, lambda evt: self.Close())
        self.Bind(wx.EVT_CHAR_HOOK, self.onCharHook)
        self.Bind(wx.EVT_CLOSE, self.onClose)

        self._refresh_ui()
        self.CentreOnScreen()
        if auto_prompt:
            self.send_prompt(auto_prompt)
        else:
            self.prompt.SetFocus()

    def _context_summary(self):
        text = self.session.context_text
        if not text:
            return _("None (general chat)")
        flat = " ".join(text.split())
        if len(flat) > 120:
            flat = flat[:117] + "..."
        return _("{chars} chars: {preview}").format(chars=len(text), preview=flat)

    def _refresh_ui(self):
        self.contextBox.SetValue(self._context_summary())
        has_reply = bool(self.session.last_reply())
        self.sendButton.Enable(not self._busy)
        self.attachButton.Enable(not self._busy)
        self.clearButton.Enable(not self._busy)
        self.copyReplyButton.Enable(has_reply and not self._busy)
        self.pasteReplyButton.Enable(has_reply and not self._busy)
        self.attachButton.SetLabel(_("Clear &attachment") if self.session.context_text else _("&Attach clipboard"))

    def load_context(self, text, reset=False):
        if reset:
            self._req_id += 1
            self.session.clear(keep_context=False)
            self.transcript.SetValue("")
        self.session.set_context(text)
        self._refresh_ui()

    def attach_clipboard(self):
        if self.session.context_text:
            self.session.set_context("")
            self._refresh_ui()
            say_soon(_("Clipboard attachment cleared"))
            return
        text = self.plugin._current_clipboard_context()
        if not text:
            say_soon(_("There is no text or file path on the clipboard to attach."))
            return
        self.session.set_context(text)
        self._refresh_ui()
        say_soon(_("Clipboard attached"))

    def onCharHook(self, evt):
        key = evt.GetKeyCode()
        focus = self.FindFocus()
        if focus is self.prompt and key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER) and not evt.ShiftDown() and not evt.AltDown():
            self.on_send()
            return
        evt.Skip()

    def on_send(self):
        if self._busy:
            return
        text = self.prompt.GetValue().strip()
        if not text:
            say_soon(_("Please type a message first."))
            return
        self.send_prompt(text)

    def send_prompt(self, text):
        if self._busy:
            return
        from . import gemini_settings
        cfg = gemini_settings()
        if not (cfg["apiKey"] or "").strip():
            say_soon(_("No Gemini API key is set. Open NVDA menu, Preferences, Settings, Super Clipboard to add it."))
            return
        try:
            api_msgs, display_prompt, api_prompt = self.session.pending_api_messages(text)
        except gemini.GeminiError as e:
            say_soon(str(e))
            return
        self._busy = True
        self._req_id += 1
        req_id = self._req_id
        self.prompt.ChangeValue("")
        self._refresh_ui()
        say_soon(_("Asking Gemini..."))
        activityLog.write("GEMINI", "request sent (%d messages, model=%s)" % (len(api_msgs), cfg["model"]))

        def worker():
            reply = None
            err = None
            try:
                reply = self.client.ask(
                    api_msgs,
                    api_key=cfg["apiKey"],
                    model=cfg["model"],
                    system_instruction=cfg["systemPrompt"],
                    should_cancel=lambda: req_id != self._req_id,
                )
            except Exception as e:
                err = str(e)
            wx.CallAfter(self._on_reply, req_id, display_prompt, api_prompt, reply, err)

        threading.Thread(target=worker, name="superClipboardGemini", daemon=True).start()

    def _on_reply(self, req_id, display_prompt, api_prompt, reply, err):
        if req_id != self._req_id:
            return
        try:
            if not self:
                return
        except RuntimeError:
            return
        self._busy = False
        if err:
            self.prompt.ChangeValue(display_prompt)
            self._refresh_ui()
            activityLog.write("ERROR", "Gemini request failed: %s" % err)
            say_soon(err)
            self.prompt.SetFocus()
            return
        self.session.commit_turn(display_prompt, api_prompt, reply)
        transcript_text = self.session.format_transcript()
        self.transcript.SetValue(transcript_text)
        marker = "\r\nGemini:\r\n"
        pos = transcript_text.rfind(marker)
        if pos >= 0:
            self.transcript.SetInsertionPoint(pos + len(marker))
        self._refresh_ui()
        activityLog.write("GEMINI", "reply received (%d chars)" % len(reply))
        self.transcript.SetFocus()
        say_soon(reply)

    def copy_reply(self):
        reply = self.session.last_reply()
        if not reply:
            return
        try:
            stored, _missing = self.recorder.put_on_clipboard(H.Entry.from_text(reply))
        except Exception:
            log.error("Super Clipboard: could not copy Gemini reply", exc_info=True)
            say_soon(_("Could not copy the reply."))
            return
        self.recorder.say(R.COPIED, stored.preview(60), command=True)

    def paste_reply(self):
        reply = self.session.last_reply()
        if not reply:
            return
        plugin, target = self.plugin, self.target
        self.Close()
        wx.CallAfter(paste_entry, plugin, H.Entry.from_text(reply), target)

    def clear_chat(self):
        self._req_id += 1
        self._busy = False
        self.session.clear(keep_context=False)
        self.transcript.SetValue("")
        self.prompt.ChangeValue("")
        self._refresh_ui()
        self.prompt.SetFocus()
        say_soon(_("Chat cleared"))

    def onClose(self, evt):
        global _gemini_dialog
        self._req_id += 1
        if _gemini_dialog is self:
            _gemini_dialog = None
        activityLog.write("WINDOW", "Gemini chat closed")
        self.Destroy()
