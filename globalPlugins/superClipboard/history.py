# -*- coding: UTF-8 -*-
# Super Clipboard -- the clipboard history itself: entries, favorites, the size limit, duplicates, search, append, and the
# data that is saved to disk. Plain Python (no NVDA, no Windows), so that it can be tested on its own.
# Author: dharesh

import re
import time

try:
    import addonHandler
    addonHandler.initTranslation()
except ImportError:  # outside NVDA (tests)
    def _(text):
        return text

TEXT = "text"
FILES = "files"
IMAGE = "image"   # only the size is kept (images themselves are not stored in version 1)
KINDS = (TEXT, FILES, IMAGE)

DEFAULT_LIMIT = 100
MIN_LIMIT = 10
MAX_LIMIT = 500
MAX_ENTRY_CHARS = 1000000      # about 1 MB of text: a longer copy is announced but not stored
MAX_TOTAL_CHARS = 30000000     # all history entries together (favorites not counted); the oldest go first
FORMAT_NAME = "Super Clipboard history"
FORMAT_VERSION = 1
DAY = 86400.0

SEPARATORS = {"newline": "\r\n", "space": " "}   # append on the next line, or after one space

_SPACES = re.compile(r"\s+")
_IMAGE_SIZE = re.compile(r"^(\d+)x(\d+)$")


def clamp_limit(value):
    try:
        value = int(value)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    return max(MIN_LIMIT, min(MAX_LIMIT, value))


def basename(path):
    """The last part of a Windows path, also for a folder path ending in a backslash."""
    path = path.rstrip("\\/")
    return re.split(r"[\\/]", path)[-1] or path


class Entry:
    """One clipboard entry: a text, a list of copied files and folders, or the size of a copied image."""
    __slots__ = ("id", "kind", "text", "files", "created", "used", "cut", "app")

    def __init__(self, kind, text="", files=None, created=None, used=None, cut=False, app="", id=0):
        if kind not in KINDS:
            raise ValueError("unknown entry kind %r" % (kind,))
        now = time.time()
        self.id = id
        self.kind = kind
        self.text = text if kind != FILES else ""
        self.files = list(files or ()) if kind == FILES else []
        self.created = now if created is None else created
        self.used = self.created if used is None else used
        self.cut = bool(cut)      # files that were cut (they are always put back as a copy)
        self.app = app or ""      # program it was copied from, e.g. "notepad"

    @classmethod
    def from_text(cls, text, **kw):
        return cls(TEXT, text=text, **kw)

    @classmethod
    def from_files(cls, paths, **kw):
        return cls(FILES, files=paths, **kw)

    @classmethod
    def from_image(cls, width, height, **kw):
        return cls(IMAGE, text="%dx%d" % (width, height), **kw)

    def copy(self):
        return Entry(self.kind, text=self.text, files=self.files, created=self.created, used=self.used, cut=self.cut,
                     app=self.app, id=self.id)

    @property
    def content(self):
        """The entry as text: the text itself, or the paths one per line."""
        if self.kind == FILES:
            return "\r\n".join(self.files)
        return self.text

    @property
    def can_paste(self):
        return self.kind != IMAGE

    def key(self):
        """Two entries with the same key are duplicates."""
        if self.kind == FILES:
            return (FILES, tuple(p.lower() for p in self.files))
        return (self.kind, self.text)

    def size(self):
        return len(self.content)

    def image_size(self):
        m = _IMAGE_SIZE.match(self.text) if self.kind == IMAGE else None
        return (int(m.group(1)), int(m.group(2))) if m else (0, 0)

    def matches(self, terms):
        """True when every search term (already case-folded) occurs in the entry."""
        if not terms:
            return True
        hay = self.content.casefold() if self.kind != IMAGE else self.preview().casefold()
        return all(t in hay for t in terms)

    def preview(self, limit=80):
        """The start of the entry on one line, cut at a word boundary: what the list shows and what is spoken."""
        if self.kind == FILES:
            if not self.files:
                return _("Files: none")
            if self.cut:
                return _("Cut files: {n}, {name}").format(n=len(self.files), name=basename(self.files[0]))
            return _("Files: {n}, {name}").format(n=len(self.files), name=basename(self.files[0]))
        if self.kind == IMAGE:
            w, h = self.image_size()
            return _("Image {w} by {h}, not stored").format(w=w, h=h)
        flat = _SPACES.sub(" ", self.text).strip()
        if not flat:
            return _("Blank text")
        if len(flat) <= limit:
            return flat
        cut = flat[:limit]
        space = cut.rfind(" ")
        return cut[:space] if space > limit // 2 else cut

    def to_dict(self):
        d = {"id": self.id, "kind": self.kind, "created": round(self.created, 3), "used": round(self.used, 3)}
        if self.kind == FILES:
            d["files"] = list(self.files)
        else:
            d["text"] = self.text
        if self.cut:
            d["cut"] = True
        if self.app:
            d["app"] = self.app
        return d

    @classmethod
    def from_dict(cls, d):
        """Builds an entry from saved data; raises ValueError/TypeError/KeyError for anything malformed."""
        kind = d["kind"]
        if kind == FILES:
            files = d["files"]
            if not isinstance(files, list) or not files or not all(isinstance(p, str) and p for p in files):
                raise ValueError("bad file list")
            entry = cls(FILES, files=files)
        else:
            text = d["text"]
            if not isinstance(text, str):
                raise ValueError("bad text")
            entry = cls(kind, text=text)
        entry.id = int(d.get("id", 0))
        entry.created = float(d.get("created", time.time()))
        entry.used = float(d.get("used", entry.created))
        entry.cut = bool(d.get("cut", False))
        app = d.get("app", "")
        entry.app = app if isinstance(app, str) else ""
        return entry


def join_entries(old, new, separator):
    """The entry that results from adding `new` under `old` (append). Files plus files stay files (without repeating a
    path); anything else becomes text."""
    if old.kind == FILES and new.kind == FILES:
        seen = {p.lower() for p in old.files}
        files = list(old.files) + [p for p in new.files if p.lower() not in seen and not seen.add(p.lower())]
        return Entry(FILES, files=files, created=old.created, cut=old.cut and new.cut, app=old.app, id=old.id)
    # A line break at the end of the old text (Excel ends every copied cell with one) is not doubled.
    head = old.content.rstrip("\r\n") if separator else old.content
    return Entry(TEXT, text=head + separator + new.content, created=old.created, app=old.app, id=old.id)


class History:
    """The history (newest first, limited) and the favorites (newest first, never removed by the limit or by age).
    The two lists are independent: adding an entry to the favorites copies it there."""

    def __init__(self, limit=DEFAULT_LIMIT, max_age_days=0, clock=time.time):
        self.entries = []
        self.favorites = []
        self.limit = clamp_limit(limit)
        self.max_age_days = max(0, int(max_age_days or 0))
        self.clock = clock
        self._next_id = 1

    # ---- helpers ------------------------------------------------------------------------------------------------
    def _new_id(self):
        n = self._next_id
        self._next_id += 1
        return n

    def _list(self, favorites):
        return self.favorites if favorites else self.entries

    def set_limit(self, limit, max_age_days=None):
        self.limit = clamp_limit(limit)
        if max_age_days is not None:
            self.max_age_days = max(0, int(max_age_days or 0))
        return self.trim()

    def top(self):
        return self.entries[0] if self.entries else None

    def find(self, entry_id):
        """(entry, is_favorite_list) or (None, None)."""
        for favorites, lst in ((False, self.entries), (True, self.favorites)):
            for e in lst:
                if e.id == entry_id:
                    return e, favorites
        return None, None

    def get(self, entry_id):
        return self.find(entry_id)[0]

    def _drop_duplicates(self, lst, keep):
        key = keep.key()
        lst[:] = [e for e in lst if e is keep or e.key() != key]

    # ---- the history --------------------------------------------------------------------------------------------
    def add(self, entry):
        """Puts an entry at the top. The same content already in the history is moved to the top instead (it keeps its
        id and creation time). Returns the entry that is now at the top."""
        now = self.clock()
        key = entry.key()
        for i, e in enumerate(self.entries):
            if e.key() == key:
                del self.entries[i]
                e.used = now
                e.cut = entry.cut      # the last action counts: files copied after a cut are a copy now
                if entry.app:
                    e.app = entry.app
                self.entries.insert(0, e)
                self.trim()
                return e
        stored = entry.copy()
        stored.id = self._new_id()
        stored.created = stored.used = now
        self.entries.insert(0, stored)
        self.trim()
        return stored

    def append_to_top(self, entry, separator="\r\n"):
        """Adds `entry` under the top entry, which grows and stays one entry. Returns (top entry, True), or
        (top entry, False) when the history was empty (or the top entry was an image) and the entry was simply added."""
        top = self.top()
        if top is None or top.kind == IMAGE:
            return self.add(entry), False
        joined = join_entries(top, entry, separator)
        joined.used = self.clock()
        self.entries[0] = joined
        self._drop_duplicates(self.entries, joined)
        self.trim()
        return joined, True

    def remove(self, entry_id):
        for lst in (self.entries, self.favorites):
            for i, e in enumerate(lst):
                if e.id == entry_id:
                    del lst[i]
                    return True
        return False

    def edit(self, entry_id, text):
        """Replaces the text of an entry (history or favorite). Files and images cannot be edited."""
        entry, favorites = self.find(entry_id)
        if entry is None:
            raise KeyError(entry_id)
        if entry.kind != TEXT:
            raise ValueError("only text entries can be edited")
        entry.text = text
        self._drop_duplicates(self._list(favorites), entry)
        return entry

    def clear_history(self):
        n = len(self.entries)
        self.entries = []
        return n

    def trim(self, now=None):
        """Applies the age limit, the number limit and the total size limit to the history. Returns how many went."""
        before = len(self.entries)
        if self.max_age_days:
            oldest = (self.clock() if now is None else now) - self.max_age_days * DAY
            self.entries = [e for e in self.entries if e.used >= oldest]
        del self.entries[self.limit:]
        total = sum(e.size() for e in self.entries)
        while total > MAX_TOTAL_CHARS and len(self.entries) > 1:
            total -= self.entries.pop().size()
        return before - len(self.entries)

    # ---- favorites ----------------------------------------------------------------------------------------------
    def favorite_of(self, entry):
        key = entry.key()
        for f in self.favorites:
            if f.key() == key:
                return f
        return None

    def is_favorite(self, entry):
        return self.favorite_of(entry) is not None

    def add_favorite(self, entry):
        """Copies an entry into the favorites (at the top). Already there: it is moved to the top."""
        existing = self.favorite_of(entry)
        if existing is not None:
            self.favorites.remove(existing)
            self.favorites.insert(0, existing)
            return existing
        fav = entry.copy()
        fav.id = self._new_id()
        fav.created = fav.used = self.clock()
        self.favorites.insert(0, fav)
        return fav

    def new_favorite(self, text):
        return self.add_favorite(Entry.from_text(text))

    def remove_favorite(self, entry):
        fav = self.favorite_of(entry)
        if fav is None:
            return False
        self.favorites.remove(fav)
        return True

    def toggle_favorite(self, entry):
        """Returns True when the entry is now a favorite."""
        if self.remove_favorite(entry):
            return False
        self.add_favorite(entry)
        return True

    # ---- search -------------------------------------------------------------------------------------------------
    @staticmethod
    def terms(query):
        return [t for t in (query or "").casefold().split() if t]

    def search(self, query, favorites=False):
        terms = self.terms(query)
        return [e for e in self._list(favorites) if e.matches(terms)]

    # ---- saving and loading -------------------------------------------------------------------------------------
    def to_data(self, include_history=True):
        return {
            "format": FORMAT_NAME,
            "version": FORMAT_VERSION,
            "nextId": self._next_id,
            "history": [e.to_dict() for e in self.entries] if include_history else [],
            "favorites": [e.to_dict() for e in self.favorites],
        }

    def load_data(self, data, include_history=True):
        """Replaces the lists with saved data. Malformed entries are skipped. Returns (history, favorites, skipped)."""
        if not isinstance(data, dict) or data.get("format") != FORMAT_NAME:
            raise ValueError("not a Super Clipboard history")
        skipped = 0
        lists = {}
        used_ids = set()
        for name in ("history", "favorites"):
            items = data.get(name, [])
            if not isinstance(items, list):
                items, skipped = [], skipped + 1
            out = []
            seen = set()
            for d in items:
                try:
                    e = Entry.from_dict(d)
                    if e.kind == TEXT and len(e.text) > MAX_ENTRY_CHARS:
                        raise ValueError("too long")
                except (KeyError, TypeError, ValueError, AttributeError):
                    skipped += 1
                    continue
                if e.key() in seen:
                    skipped += 1
                    continue
                seen.add(e.key())
                out.append(e)
            lists[name] = out
        self.entries = lists["history"] if include_history else []
        self.favorites = lists["favorites"]
        # ids must be unique over both lists
        try:
            self._next_id = max(1, int(data.get("nextId", 1)))
        except (TypeError, ValueError):
            self._next_id = 1
        for e in self.entries + self.favorites:
            if e.id <= 0 or e.id in used_ids:
                e.id = 0
            else:
                used_ids.add(e.id)
                self._next_id = max(self._next_id, e.id + 1)
        for e in self.entries + self.favorites:
            if e.id == 0:
                e.id = self._new_id()
        self.trim()
        return len(self.entries), len(self.favorites), skipped


# ---------------------------------------------------------------------------------------------------------------------
# Words for the window and for speech
# ---------------------------------------------------------------------------------------------------------------------
_MONTHS = None


def _months():
    global _MONTHS
    if _MONTHS is None:
        _MONTHS = [_("Jan"), _("Feb"), _("Mar"), _("Apr"), _("May"), _("Jun"), _("Jul"), _("Aug"), _("Sep"), _("Oct"),
                   _("Nov"), _("Dec")]
    return _MONTHS


def clock_text(t):
    lt = time.localtime(t)
    hour = lt.tm_hour % 12 or 12
    return "%d:%02d %s" % (hour, lt.tm_min, "AM" if lt.tm_hour < 12 else "PM")


def time_text(t, now=None):
    """When an entry was copied: "10:42 AM" today, "yesterday 10:42 AM", "14 Oct 10:42 AM", "14 Oct 2025"."""
    now = time.time() if now is None else now
    lt, ln = time.localtime(t), time.localtime(now)
    if (lt.tm_year, lt.tm_yday) == (ln.tm_year, ln.tm_yday):
        return clock_text(t)
    yesterday = time.localtime(now - DAY)
    if (lt.tm_year, lt.tm_yday) == (yesterday.tm_year, yesterday.tm_yday):
        return _("yesterday {time}").format(time=clock_text(t))
    day = "%d %s" % (lt.tm_mday, _months()[lt.tm_mon - 1])
    if lt.tm_year != ln.tm_year:
        return "%s %d" % (day, lt.tm_year)
    return "%s %s" % (day, clock_text(t))


def entry_label(entry, favorite=False, missing=0):
    """One line of the list: the first words, "no longer there" when copied or cut files have gone from their place
    (missing = how many), and "favorite". NVDA adds "3 of 100" itself; no time, by request."""
    parts = [entry.preview()]
    if entry.kind == FILES and missing:
        if missing >= len(entry.files):
            parts.append(_("no longer there"))
        else:
            parts.append(_("{n} no longer there").format(n=missing))
    if favorite:
        parts.append(_("favorite"))
    return ", ".join(parts)


def entry_details(entry, exists=None):
    """The full text for the read-only box under the list. For files one path per line, with a note when a file is gone."""
    if entry.kind == FILES:
        lines = []
        for p in entry.files:
            if exists is not None and not exists(p):
                lines.append(_("{path} (no longer there)").format(path=p))
            else:
                lines.append(p)
        if entry.cut:
            lines.append(_("These were cut. They are put back as a copy."))
        return "\r\n".join(lines)
    if entry.kind == IMAGE:
        return entry.preview() + ". " + _("Images are not stored in this version, only their size.")
    return entry.text


def describe(entry):
    """For the log: what kind of entry and how big, never the text or the file names."""
    if entry is None:
        return "<nothing>"
    if entry.kind == FILES:
        return "<files: %d>" % len(entry.files)
    if entry.kind == IMAGE:
        return "<image %s>" % entry.text
    return "<text: %d chars, %d lines>" % (len(entry.text), entry.text.count("\n") + 1)
