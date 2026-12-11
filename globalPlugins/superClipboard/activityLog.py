# -*- coding: UTF-8 -*-
# Super Clipboard -- the log file "Super Clipboard log.txt" in <Documents>\Super Clipboard.
# One line per event: copy, cut, append, paste, skip and why, own changes, saving and loading. It NEVER contains the
# clipboard text or file names: every entry is only described (kind, number of characters and lines, number of files).
# It is the file to send when reporting a problem.
#
# Every file starts with a system-information header (add-on, NVDA, Windows, this add-on's settings). Past ~5 MB it is
# renamed to "Super Clipboard log (previous).txt" and a new one is started. A line that repeats very often within a few
# seconds is written only the first times, followed by one REPEAT line with the count, so a runaway loop cannot fill
# the disk. Nothing is written on secure screens; logging can be switched off in the settings.
# Author: dharesh

import os
import sys
import threading
import time

try:
    import globalVars
except ImportError:  # tests
    globalVars = None

FOLDER_NAME = "Super Clipboard"
LOG_NAME = "Super Clipboard log.txt"
_MAX_BYTES = 5 * 1024 * 1024
_REPEAT_LIMIT = 30
_REPEAT_WINDOW = 5.0
_NEVER_THROTTLED = ("START", "CONFIG", "REPEAT", "LOAD", "STOP")

_lock = threading.Lock()
_path = None
_folder = None
_headerWritten = False
_enabled = True
_settings = None        # () -> mapping, for the header
_repeats = {}
_lastSweep = 0.0


def _documentsFolder():
    """The user's real Documents folder (follows OneDrive redirection)."""
    try:
        import ctypes
        # FOLDERID_Documents {FDD39AD0-238F-46AF-ADB4-6C85480369C7}
        guid = (ctypes.c_ubyte * 16)(0xD0, 0x9A, 0xD3, 0xFD, 0x8F, 0x23, 0xAF, 0x46,
                                      0xAD, 0xB4, 0x6C, 0x85, 0x48, 0x03, 0x69, 0xC7)
        out = ctypes.c_wchar_p()
        if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(out)) == 0:
            path = out.value
            ctypes.windll.ole32.CoTaskMemFree(out)
            if path:
                return path
    except Exception:
        pass
    return os.path.join(os.path.expanduser("~"), "Documents")


def folder():
    """<Documents>\\Super Clipboard (also where "Save as a text file" puts its files); created when needed."""
    global _folder
    if _folder is None:
        config_path = getattr(getattr(globalVars, "appArgs", None), "configPath", None)
        for base in (_documentsFolder(), config_path, os.environ.get("TEMP")):
            if not base:
                continue
            candidate = os.path.join(base, FOLDER_NAME)
            try:
                os.makedirs(candidate, exist_ok=True)
                _folder = candidate
                break
            except OSError:
                continue
    return _folder


def logPath():
    global _path
    if _path is None:
        base = folder()
        _path = os.path.join(base, LOG_NAME) if base else None
    return _path


def isSecure():
    try:
        return bool(globalVars.appArgs.secure)
    except Exception:
        return False


def setEnabled(value):
    global _enabled
    _enabled = bool(value)


def setSettingsSource(getter):
    global _settings
    _settings = getter


def _addonVersion():
    manifest = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "manifest.ini")
    with open(manifest, encoding="utf-8") as f:
        for line in f:
            if line.lower().startswith("version"):
                return line.split("=", 1)[1].strip()
    return "unknown"


def _systemInfoLines():
    lines = []

    def add(label, getter):
        try:
            value = getter()
        except Exception as e:
            value = "<unavailable: %r>" % (e,)
        lines.append("  %s: %s" % (label, value))

    import platform
    lines.append("--- This add-on ---")
    add("Add-on version", _addonVersion)
    add("Add-on folder", lambda: os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
    lines.append("--- NVDA ---")

    def nvdaVersion():
        import buildVersion
        return buildVersion.version
    add("NVDA version", nvdaVersion)
    add("NVDA config folder", lambda: globalVars.appArgs.configPath)
    add("Python", lambda: "%s %s" % (sys.version.split()[0], platform.architecture()[0]))

    def language():
        import languageHandler
        return "NVDA %s, Windows %s" % (languageHandler.getLanguage(), languageHandler.getWindowsLanguage())
    add("Language", language)

    def layout():
        import config
        return config.conf["keyboard"]["keyboardLayout"]
    add("Keyboard layout", layout)
    lines.append("--- Windows ---")

    def windows():
        v = sys.getwindowsversion()
        return "%d.%d.%d %s" % (v.major, v.minor, v.build, platform.machine())
    add("Windows", windows)

    def winHistory():
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Clipboard") as key:
                return "on" if winreg.QueryValueEx(key, "EnableClipboardHistory")[0] else "off"
        except FileNotFoundError:
            return "not set (Windows default: off)"
    add("Windows clipboard history (Win+V)", winHistory)

    def addons():
        import addonHandler
        return "; ".join("%s %s%s" % (a.name, a.version, " [disabled]" if getattr(a, "isDisabled", False) else "")
                         for a in addonHandler.getAvailableAddons())
    add("Add-ons", addons)
    lines.append("--- This add-on's settings ---")

    def ours():
        if _settings is None:
            return "?"
        s = dict(_settings())
        return ", ".join(
            "%s=%r" % (k, "(set)" if "apikey" in k.lower() and s[k] else "(not set)" if "apikey" in k.lower() else s[k])
            for k in sorted(s)
        )
    add("Settings", ours)
    return lines


def _header():
    lines = ["=" * 78,
             time.strftime("Super Clipboard log -- session started %Y-%m-%d %H:%M:%S"),
             "Send this whole file when reporting a problem.",
             "This log does NOT contain any clipboard text or file name; each entry is only described (kind and size).",
             "=" * 78]
    try:
        lines.extend(_systemInfoLines())
    except Exception as e:
        lines.append("  <system information failed: %r>" % (e,))
    lines.append("=" * 78)
    return "\n".join(lines) + "\n"


def _stamp():
    t = time.time()
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) + ".%03d" % (int(t * 1000) % 1000)


def _throttle(category, message):
    """(allowed, due): due = the REPEAT summaries of bursts that have ended."""
    global _lastSweep
    now = time.monotonic()
    due = []
    if now - _lastSweep > 1.0:
        _lastSweep = now
        for key, entry in list(_repeats.items()):
            if now - entry[0] > _REPEAT_WINDOW:
                if entry[2]:
                    due.append((key, entry[2]))
                del _repeats[key]
        if len(_repeats) > 2000:
            _repeats.clear()
    if category in _NEVER_THROTTLED:
        return True, due
    key = (category, message[:200])
    entry = _repeats.get(key)
    if entry is None or now - entry[0] > _REPEAT_WINDOW:
        if entry is not None and entry[2]:
            due.append((key, entry[2]))
        _repeats[key] = [now, 1, 0]
        return True, due
    entry[1] += 1
    if entry[1] > _REPEAT_LIMIT:
        entry[2] += 1
        return False, due
    return True, due


def _append(path, text):
    with open(path, "a", encoding="utf-8") as f:
        f.write(text)


def _emit(category, message):
    global _headerWritten
    with _lock:
        allowed, due = _throttle(category, message)
        lines = ["[%s] the next %d identical lines within %.0f s were not written: %s" % (k[0], n, _REPEAT_WINDOW, k[1])
                 for k, n in due]
        path = logPath()
        if path is None:
            return
        try:
            if os.path.getsize(path) > _MAX_BYTES:
                old = path[:-4] + " (previous).txt"
                if os.path.exists(old):
                    os.remove(old)
                os.replace(path, old)
                _headerWritten = False
        except OSError:
            pass
        out = []
        if not _headerWritten:
            _headerWritten = True
            out.append(_header())
        stamp = _stamp()
        thread = threading.current_thread().name[:12]
        for line in lines:
            out.append("%s [%s] %-8s %s\n" % (stamp, thread, "REPEAT", line))
        if allowed:
            out.append("%s [%s] %-8s %s\n" % (stamp, thread, category, message))
        if out:
            _append(path, "".join(out))


def write(category, message):
    """Never raises: logging must not be able to break the add-on."""
    try:
        if not _enabled or isSecure():
            return
        _emit(category, message)
    except Exception:
        pass


def writeException(category, message):
    import traceback
    write(category, "%s\n%s" % (message, traceback.format_exc()))
