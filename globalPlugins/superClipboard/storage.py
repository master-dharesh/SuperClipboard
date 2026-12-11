# -*- coding: UTF-8 -*-
# Super Clipboard -- the history file. The data is JSON, protected with Windows DPAPI (only this Windows user can read it),
# written atomically (a new file replaces the old one in one step) with the previous file kept as a backup.
# A damaged file is set aside (history.corrupt) and the backup is used instead; the add-on never stops working because
# of its file. Needs no NVDA (only ctypes on Windows), so it is tested on its own.
# Author: dharesh

import ctypes
import json
import os
import threading
from ctypes import wintypes

MAGIC = b"SUPCLIP1\n"
ENTROPY = b"Super Clipboard history"
FILE_NAME = "history.dat"
BACKUP_NAME = "history.bak"
CORRUPT_NAME = "history.corrupt"


class StoreError(Exception):
    pass


# ---------------------------------------------------------------------------------------------------------------------
# DPAPI (CryptProtectData / CryptUnprotectData, scope: the current Windows user)
# ---------------------------------------------------------------------------------------------------------------------
class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


_CRYPTPROTECT_UI_FORBIDDEN = 0x1
_crypt = None


def _api():
    global _crypt
    if _crypt is None:
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        for name in ("CryptProtectData", "CryptUnprotectData"):
            f = getattr(crypt32, name)
            f.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob), ctypes.c_void_p,
                          ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
            f.restype = wintypes.BOOL
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p
        _crypt = (crypt32, kernel32)
    return _crypt


def _blob(data):
    buf = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _crypt_call(name, data):
    crypt32, kernel32 = _api()
    inp, keep1 = _blob(data)
    ent, keep2 = _blob(ENTROPY)
    out = _Blob()
    if not getattr(crypt32, name)(ctypes.byref(inp), None, ctypes.byref(ent), None, None, _CRYPTPROTECT_UI_FORBIDDEN,
                                  ctypes.byref(out)):
        raise StoreError("%s failed (Windows error %d)" % (name, ctypes.get_last_error()))
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


def protect(data):
    return _crypt_call("CryptProtectData", data)


def unprotect(blob):
    return _crypt_call("CryptUnprotectData", blob)


# ---------------------------------------------------------------------------------------------------------------------
# The file
# ---------------------------------------------------------------------------------------------------------------------
class Store:
    """Reads and writes the history file in `folder`. protect/unprotect can be replaced (tests)."""

    def __init__(self, folder, protect=protect, unprotect=unprotect):
        self.folder = folder
        self.path = os.path.join(folder, FILE_NAME)
        self.backup = os.path.join(folder, BACKUP_NAME)
        self.corrupt = os.path.join(folder, CORRUPT_NAME)
        self._protect = protect
        self._unprotect = unprotect
        self._lock = threading.Lock()

    def encode(self, data):
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return MAGIC + self._protect(raw)

    def decode(self, blob):
        if not blob.startswith(MAGIC):
            raise StoreError("not a Super Clipboard file")
        try:
            raw = self._unprotect(blob[len(MAGIC):])
        except StoreError:
            raise
        except Exception as e:
            raise StoreError("could not unprotect: %r" % (e,))
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            raise StoreError("damaged content: %s" % e.__class__.__name__)
        if not isinstance(data, dict):
            raise StoreError("damaged content: not an object")
        return data

    def write(self, blob):
        """Writes the encoded data: a temporary file first, then the old file becomes the backup and the new one takes
        its place. A crash at any moment leaves either the new file, the old file or the backup."""
        with self._lock:
            os.makedirs(self.folder, exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(blob)
                f.flush()
                os.fsync(f.fileno())
            if os.path.exists(self.path):
                os.replace(self.path, self.backup)
            os.replace(tmp, self.path)

    def save(self, data):
        self.write(self.encode(data))

    def _read(self, path):
        with open(path, "rb") as f:
            return self.decode(f.read())

    def load(self):
        """Returns (data, status, problem). status: "missing" (no file yet), "ok", "backup" (the main file was damaged
        or missing and the backup was used), "corrupt" (nothing readable; data is None). problem describes the damage
        (never the content) or is None."""
        with self._lock:
            problem = None
            if os.path.exists(self.path):
                try:
                    return self._read(self.path), "ok", None
                except (OSError, StoreError) as e:
                    problem = "main file: %s" % e
                    try:
                        os.replace(self.path, self.corrupt)  # keep it for a look later; never overwrite it with new data
                    except OSError:
                        pass
            if os.path.exists(self.backup):
                try:
                    data = self._read(self.backup)
                    return data, "backup", problem or "main file missing"
                except (OSError, StoreError) as e:
                    problem = (problem + "; " if problem else "") + "backup: %s" % e
            if problem:
                return None, "corrupt", problem
            return None, "missing", None

    def delete_all(self):
        with self._lock:
            for p in (self.path, self.backup, self.path + ".tmp"):
                try:
                    os.remove(p)
                except OSError:
                    pass


class Saver:
    """Saves a moment after the last change, in a background thread (DPAPI and disk must not slow NVDA down).
    schedule(ms, fn) returns an object with cancel(); get_data() returns the dict to save."""

    DELAY_MS = 1500

    def __init__(self, store, get_data, schedule, log=None):
        self.store = store
        self.get_data = get_data
        self.schedule = schedule
        self.log = log or (lambda category, message: None)
        self._timer = None
        self._thread = None
        self._pending = False

    def request(self):
        self._pending = True
        if self._timer is not None:
            self._timer.cancel()
        self._timer = self.schedule(self.DELAY_MS, self._save_now)

    def _save_now(self):
        self._timer = None
        if not self._pending:
            return
        self._pending = False
        try:
            data = self.get_data()
        except Exception as e:
            self.log("ERROR", "could not collect the data to save: %r" % (e,))
            return
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(5)
        self._thread = threading.Thread(target=self._write, args=(data,), name="superClipboardSave", daemon=True)
        self._thread.start()

    def _write(self, data):
        try:
            self.store.save(data)
            self.log("SAVE", "history file written: %d history, %d favorites" % (len(data.get("history", ())),
                                                                                 len(data.get("favorites", ()))))
        except Exception as e:
            self.log("ERROR", "could not write the history file: %r" % (e,))

    def flush(self):
        """Writes at once (NVDA is closing)."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(5)
        if self._pending:
            self._pending = False
            try:
                self._write(self.get_data())
            except Exception as e:
                self.log("ERROR", "could not save on exit: %r" % (e,))
