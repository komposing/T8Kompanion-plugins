"""Copied from the Traktor Pro plugin 1.1.0 (same author) for the Ableton Link plugin; adds grid_ms
(the first beat-grid marker, CUE_V2 TYPE 4 START). Read-only.

Traktor NML reading for the Traktor plugin: pure functions, no app imports, no writes.

parse(stream) reads a collection.nml (or an exported playlist / history .nml) with a streaming expat
parser: no tree is built, so a large collection costs memory per track only. A document with a DOCTYPE,
an entity declaration or an external entity is refused (NMLRefused) before any entity can expand, the
same rule as defusedxml's forbid_dtd. Only xml.parsers.expat is used: it is in the frozen app's bundle
(xml.etree is not).

Also here: LOCATION -> absolute path, the Traktor MUSICAL_KEY table (Camelot, Open Key, name), path
normalisation for matching, collection discovery, and matching Traktor entries to library rows.
"""
from __future__ import annotations

import glob
import os
import re
import unicodedata
from xml.parsers import expat

CHUNK = 1 << 20   # bytes fed to expat per step (progress and cancel are checked between steps)


class NMLError(Exception):
    """The file is not a readable NML."""


class NMLRefused(NMLError):
    """The file declares a DOCTYPE or entities (XML bomb / external entity protection)."""


class Cancelled(Exception):
    pass


# keys -------------------------------------------------------------------------------------------
# Traktor MUSICAL_KEY VALUE 0-23: 0-11 major from C, 12-23 minor from C.
_NAMES = ["C", "Db", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]
_CAMELOT_MAJOR = [8, 3, 10, 5, 12, 7, 2, 9, 4, 11, 6, 1]
_CAMELOT_MINOR = [5, 12, 7, 2, 9, 4, 11, 6, 1, 8, 3, 10]


def key_info(value) -> dict:
    """MUSICAL_KEY VALUE -> {"camelot": "8A", "open_key": "1m", "name": "Am"}; {} when unknown."""
    try:
        v = int(str(value).strip())
    except (TypeError, ValueError):
        return {}
    if not 0 <= v <= 23:
        return {}
    minor = v >= 12
    n = (_CAMELOT_MINOR if minor else _CAMELOT_MAJOR)[v % 12]
    return {"camelot": f"{n}{'A' if minor else 'B'}", "open_key": f"{(n - 8) % 12 + 1}{'m' if minor else 'd'}",
            "name": _NAMES[v % 12] + ("m" if minor else "")}


def key_from_text(text: str) -> dict:
    """INFO KEY text (Traktor writes e.g. "8A" or "Am") -> key_info, {} when not understood."""
    t = (text or "").strip()
    m = re.fullmatch(r"(1[0-2]|[1-9])([ABab])", t)
    if m:
        n, minor = int(m.group(1)), m.group(2).upper() == "A"
        table = _CAMELOT_MINOR if minor else _CAMELOT_MAJOR
        return key_info(table.index(n) + (12 if minor else 0))
    m = re.fullmatch(r"([A-Ga-g])([#b]?)(m?)", t)
    if m:
        name = m.group(1).upper() + m.group(2)
        name = {"C#": "Db", "D#": "Eb", "Gb": "F#", "G#": "Ab", "A#": "Bb"}.get(name, name)
        if name in _NAMES:
            return key_info(_NAMES.index(name) + (12 if m.group(3) else 0))
    return {}


# paths ------------------------------------------------------------------------------------------

def is_drive(volume: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z]:", volume or ""))


def location_key(volume: str, dir_: str, file: str) -> str:
    """Traktor's own track key (PRIMARYKEY KEY in playlists): VOLUME + DIR + FILE."""
    return f"{volume or ''}{dir_ or ''}{file or ''}"


def location_path(volume: str, dir_: str, file: str, boot_volumes=("Macintosh HD",)) -> str:
    """LOCATION -> absolute path. DIR uses "/:" as its separator. A drive volume ("C:") gives a
    Windows path; a macOS boot volume gives a path from "/"; any other volume /Volumes/<volume>/..."""
    parts = [p for p in (dir_ or "").split("/:") if p]
    if file:
        parts.append(file)
    vol = volume or ""
    if is_drive(vol):
        return vol[0].upper() + ":\\" + "\\".join(parts)
    if vol.startswith("\\\\") or vol.startswith("//"):        # a network share written as the volume
        return vol.rstrip("\\/") + "\\" + "\\".join(parts)
    if not vol or vol in boot_volumes or vol == "/":
        return "/" + "/".join(parts)
    return "/Volumes/" + vol + "/" + "/".join(parts)


def key_to_path(key: str, boot_volumes=("Macintosh HD",)) -> str:
    """A PRIMARYKEY KEY ("C:/:Users/:dj/:a.mp3") -> absolute path, like location_path."""
    i = key.find("/:")
    if i < 0:
        return key
    vol, rest = key[:i], key[i:]
    j = rest.rfind("/:")
    return location_path(vol, rest[:j + 2], rest[j + 2:], boot_volumes)


def norm_path(p: str) -> str:
    """Path form used for matching: NFC, forward slashes, no duplicate or trailing slash, case folded
    (Windows and default macOS volumes are case-insensitive), a drive letter as "c:"."""
    p = unicodedata.normalize("NFC", str(p or "")).replace("\\", "/")
    unc = p.startswith("//")
    p = re.sub(r"/+", "/", p).rstrip("/")
    return ("/" + p if unc else p).casefold()


def norm_variants(p: str) -> list[str]:
    """norm_path plus the form without a leading /Volumes/<name> (a boot volume Traktor names that
    the setting does not list), so both spellings meet."""
    n = norm_path(p)
    out = [n]
    m = re.match(r"/volumes/[^/]+(/.*)$", n)
    if m:
        out.append(m.group(1))
    return out


def base_name(p: str) -> str:
    return unicodedata.normalize("NFC", re.split(r"[\\/]", str(p or ""))[-1]).casefold()


# dates and numbers ------------------------------------------------------------------------------

def iso_date(s: str) -> str:
    """Traktor "2023/1/4" -> "2023-01-04"; "" when absent or unreadable."""
    m = re.fullmatch(r"\s*(\d{4})/(\d{1,2})/(\d{1,2})\s*", s or "")
    return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else ""


def _num(s, cast=float):
    try:
        return cast(float(str(s).strip()))
    except (TypeError, ValueError):
        return None


def stars(ranking) -> int:
    """INFO RANKING 0-255 (51 per star) -> 0-5 stars."""
    r = _num(ranking, int)
    return 0 if not r or r < 0 else min(5, int(round(r / 51)))


# parsing ----------------------------------------------------------------------------------------

def _refuse(*_a):
    raise NMLRefused("DOCTYPE or entity declarations are not allowed in an NML file")


def _entry(attrs: dict) -> dict:
    return {"title": attrs.get("TITLE", ""), "artist": attrs.get("ARTIST", ""), "album": "",
            "audio_id": attrs.get("AUDIO_ID", ""), "volume": "", "dir": "", "file": "", "key": "",
            "path": "", "bitrate": None, "genre": "", "comment": "", "rating": 0, "play_count": 0,
            "last_played": "", "import_date": "", "playtime": None, "filesize_kb": None, "bpm": None,
            "musical_key": None, "camelot": "", "open_key": "", "key_name": "", "key_text": "",
            "cues": 0, "hotcues": 0, "grid": 0, "grid_ms": None, "loudness": {}}


class _Reader:
    def __init__(self, boot_volumes):
        self.boot = tuple(boot_volumes)
        self.version = ""
        self.program = ""
        self.entries: list[dict] = []
        self.playlists: list[dict] = []
        self.stack: list[str] = []
        self.nodes: list[dict] = []          # NODE stack: {"type", "name"}
        self.entry: dict | None = None       # current COLLECTION/ENTRY
        self.pl: dict | None = None          # current playlist
        self.pl_item: dict | None = None     # current PLAYLIST/ENTRY

    def start(self, name, attrs):
        parent = self.stack[-1] if self.stack else ""
        self.stack.append(name)
        if name == "NML":
            self.version = attrs.get("VERSION", "")
        elif name == "HEAD":
            self.program = attrs.get("PROGRAM", "")
        elif name == "ENTRY" and parent == "COLLECTION":
            self.entry = _entry(attrs)
        elif self.entry is not None and parent == "ENTRY":
            self._entry_child(name, attrs)
        elif name == "NODE":
            self.nodes.append({"type": attrs.get("TYPE", ""), "name": attrs.get("NAME", "")})
        elif name == "PLAYLIST" and self.nodes:
            node = self.nodes[-1]
            folders = [n["name"] for n in self.nodes[:-1] if n["name"] != "$ROOT"]
            self.pl = {"name": node["name"], "folder": folders, "uuid": attrs.get("UUID", ""),
                       "type": attrs.get("TYPE", "LIST"), "keys": [], "history": []}
        elif name == "ENTRY" and parent == "PLAYLIST" and self.pl is not None:
            self.pl_item = {}
        elif name == "PRIMARYKEY" and self.pl_item is not None:
            self.pl_item["key"] = attrs.get("KEY", "")
        elif name == "EXTENDEDDATA" and self.pl_item is not None:
            self.pl_item["ext"] = {k.lower(): v for k, v in attrs.items()}

    def _entry_child(self, name, a):
        e = self.entry
        if name == "LOCATION":
            e["volume"], e["dir"], e["file"] = a.get("VOLUME", ""), a.get("DIR", ""), a.get("FILE", "")
            e["key"] = location_key(e["volume"], e["dir"], e["file"])
            e["path"] = location_path(e["volume"], e["dir"], e["file"], self.boot)
        elif name == "ALBUM":
            e["album"] = a.get("TITLE", "")
        elif name == "INFO":
            br = _num(a.get("BITRATE"), int)
            e["bitrate"] = br // 1000 if br and br > 1000 else br
            e["genre"], e["comment"] = a.get("GENRE", ""), a.get("COMMENT", "")
            e["rating"] = stars(a.get("RANKING"))
            e["play_count"] = _num(a.get("PLAYCOUNT"), int) or 0
            e["last_played"], e["import_date"] = iso_date(a.get("LAST_PLAYED", "")), iso_date(a.get("IMPORT_DATE", ""))
            e["playtime"] = _num(a.get("PLAYTIME_FLOAT")) or _num(a.get("PLAYTIME"))
            e["filesize_kb"] = _num(a.get("FILESIZE"), int)
            e["key_text"] = a.get("KEY", "")
        elif name == "TEMPO":
            e["bpm"] = _num(a.get("BPM"))
        elif name == "MUSICAL_KEY":
            e["musical_key"] = _num(a.get("VALUE"), int)
        elif name == "LOUDNESS":
            e["loudness"] = {k.lower(): _num(v) for k, v in a.items() if _num(v) is not None}
        elif name == "CUE_V2":
            if a.get("TYPE") == "4":
                e["grid"] += 1
                st = _num(a.get("START"))           # ableton-link: the grid anchor (a downbeat), ms
                if st is not None and (e["grid_ms"] is None or st < e["grid_ms"]):
                    e["grid_ms"] = st
            else:
                e["cues"] += 1
                h = _num(a.get("HOTCUE"), int)
                if h is not None and h >= 0:
                    e["hotcues"] += 1

    def end(self, name):
        self.stack.pop()
        parent = self.stack[-1] if self.stack else ""
        if name == "ENTRY" and parent == "COLLECTION" and self.entry is not None:
            e = self.entry
            k = key_info(e["musical_key"]) if e["musical_key"] is not None else {}
            k = k or key_from_text(e["key_text"])
            e["camelot"], e["open_key"], e["key_name"] = k.get("camelot", ""), k.get("open_key", ""), k.get("name", "")
            if e["key"]:
                self.entries.append(e)
            self.entry = None
        elif name == "ENTRY" and parent == "PLAYLIST" and self.pl_item is not None:
            if self.pl_item.get("key"):
                self.pl["keys"].append(self.pl_item["key"])
                ext = self.pl_item.get("ext") or {}
                if ext.get("extendedtype") == "HistoryData":
                    self.pl["history"].append({"key": self.pl_item["key"], "deck": ext.get("deck", ""),
                                               "date": _hist_date(ext.get("startdate", "")),
                                               "start_s": _num(ext.get("starttime"), int)})
            self.pl_item = None
        elif name == "PLAYLIST" and self.pl is not None:
            self.playlists.append(self.pl)
            self.pl = None
        elif name == "NODE" and self.nodes:
            self.nodes.pop()


def _hist_date(v: str) -> str:
    """EXTENDEDDATA STARTDATE is an integer: year << 16 | month << 8 | day."""
    n = _num(v, int)
    if not n:
        return ""
    y, m, d = n >> 16, (n >> 8) & 0xFF, n & 0xFF
    return f"{y:04d}-{m:02d}-{d:02d}" if 1 <= m <= 12 and 1 <= d <= 31 else ""


def parse(stream, total: int = 0, progress=None, cancel=None, boot_volumes=("Macintosh HD",)) -> dict:
    """Read an NML from a binary stream. progress(done_bytes, total) between chunks; cancel() -> True
    stops with Cancelled. Returns {"version", "program", "entries": [...], "playlists": [...]}."""
    r = _Reader(boot_volumes)
    p = expat.ParserCreate()
    p.StartDoctypeDeclHandler = _refuse
    p.EntityDeclHandler = _refuse
    p.UnparsedEntityDeclHandler = _refuse
    p.ExternalEntityRefHandler = _refuse
    p.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    p.StartElementHandler = r.start
    p.EndElementHandler = r.end
    p.buffer_text = True
    done = 0
    try:
        while True:
            if cancel and cancel():
                raise Cancelled()
            chunk = stream.read(CHUNK)
            if not chunk:
                p.Parse(b"", True)
                break
            p.Parse(chunk, False)
            done += len(chunk)
            if progress:
                progress(done, total)
    except expat.ExpatError as e:
        raise NMLError(f"not a readable NML file: {e}") from None
    if r.version == "" and not r.entries and not r.playlists:
        raise NMLError("not a Traktor NML file (no NML element)")
    return {"version": r.version, "program": r.program, "entries": r.entries, "playlists": r.playlists}


# discovery --------------------------------------------------------------------------------------

def _version_tuple(folder: str) -> tuple:
    m = re.search(r"(\d+(?:\.\d+)*)\s*$", os.path.basename(folder))
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


def ni_roots(home: str | None = None) -> list[str]:
    """Native Instruments folders under Documents (Windows %USERPROFILE%\\Documents, macOS
    ~/Documents, OneDrive-redirected Documents on Windows)."""
    home = home or os.path.expanduser("~")
    return [os.path.join(home, "Documents", "Native Instruments"),
            os.path.join(home, "OneDrive", "Documents", "Native Instruments")]


def find_collections(home: str | None = None) -> list[str]:
    """Every <Native Instruments>/Traktor */collection.nml, newest version folder first (ties: newest
    file first)."""
    found = []
    for root in ni_roots(home):
        for d in glob.glob(os.path.join(glob.escape(root), "Traktor*")):
            f = os.path.join(d, "collection.nml")
            if os.path.isfile(f):
                found.append(f)
    return sorted(set(found), key=lambda f: (_version_tuple(os.path.dirname(f)), os.path.getmtime(f)), reverse=True)


def history_files(collection: str, limit: int = 100) -> list[str]:
    """<Traktor folder>/History/*.nml, newest first, at most limit."""
    d = os.path.join(os.path.dirname(collection), "History")
    files = [f for f in glob.glob(os.path.join(glob.escape(d), "*.nml")) if os.path.isfile(f)]
    return sorted(files, key=os.path.getmtime, reverse=True)[:max(0, int(limit))]


# matching ---------------------------------------------------------------------------------------

class Matcher:
    """Traktor entries -> library rows: normalised absolute path first, then file name plus size
    (Traktor's FILESIZE is in KiB) or duration (within 1.5 s). audio_md5 is never available: Traktor
    keeps no audio hash in the NML (its AUDIO_ID is a fingerprint the app does not compute)."""

    def __init__(self, rows):
        self.by_norm: dict[str, str] = {}
        self.by_name: dict[str, list[dict]] = {}
        for r in rows:
            p = r.get("path") or ""
            if not p or p.startswith("central:"):
                continue
            for n in norm_variants(p):
                self.by_norm.setdefault(n, p)
            self.by_name.setdefault(base_name(p), []).append(
                {"path": p, "size": r.get("size"), "duration_s": r.get("duration_s")})

    def match(self, e: dict) -> tuple[str | None, str]:
        """(library path or None, how: "path" / "name+size" / "name+duration" / "")."""
        for n in norm_variants(e.get("path") or ""):
            if n in self.by_norm:
                return self.by_norm[n], "path"
        cands = self.by_name.get(base_name(e.get("file") or e.get("path") or ""), [])
        kb = e.get("filesize_kb")
        if kb:
            hits = [c for c in cands if c["size"] and abs(c["size"] / 1024 - kb) <= 1]
            if len(hits) == 1:
                return hits[0]["path"], "name+size"
        dur = e.get("playtime")
        if dur:
            hits = [c for c in cands if c["duration_s"] and abs(c["duration_s"] - dur) <= 1.5]
            if len(hits) == 1:
                return hits[0]["path"], "name+duration"
        return None, ""
