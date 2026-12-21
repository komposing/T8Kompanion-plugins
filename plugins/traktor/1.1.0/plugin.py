"""Traktor Pro plugin (plugins v2, read-only). Reference: plugins/traktor/README.md, docs/plugins.md.

Reads Traktor's collection.nml (plus exported playlist .nml files and the History folder), matches its
tracks to the library, and adds: a data source "Traktor playlists" (playlists are ordered: the track
list shows their #), columns (Traktor BPM, Key, Rating, Play count, Last played, Cues), search fields
tk_rating: tk_plays: tk_played: tk_key: tk_bpm: tk_playlist:, a filter "In a Traktor playlist", row
actions "Show Traktor info" and "Reload Traktor collection", a background reload job (a declared job
the in-app agent may start or cancel), and integration() for the agent (counts only).

Plugins API 2.1 (app 0.10.0) is used when the app offers it (api.api_level): typed search fields
(tk_bpm>=120, tk_bpm:120..130, tk_rating>=4, tk_plays:0, tk_played:last:30d, tk_key:8A), the app's
dialog for Show Traktor info, refresh_columns after a reload, ordered playlists and register_job. On an
older app (API 2.0) it falls back to the 0.9.0 behaviour: text tokens (tk_bpm:>=120, deprecated) and its
own read-only window.
Nothing here writes to a Traktor file; files are opened through api.open_file (the manifest's folders).
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import os
import sys
import threading
import time

_NML_MOD = __name__ + "_nml"


def _load_nml():
    spec = importlib.util.spec_from_file_location(
        _NML_MOD, os.path.join(os.path.dirname(os.path.abspath(__file__)), "nml.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_NML_MOD] = mod
    spec.loader.exec_module(mod)
    return mod


nml = _load_nml()

CHECK_EVERY_S = 30          # mtime check throttle for column / filter / data source use
PLAYS_TOKENS = 200          # tk_plays:>=N works up to this N
BPM_LO, BPM_HI = 40, 250    # tk_bpm:>=N / <=N work for N in this range
CACHE_VERSION = 1
CAMELOT = tuple(f"{n}{m}" for n in range(1, 13) for m in "AB")   # tk_key enum values (API 2.1)
DIALOGS: list = []          # open info dialogs (kept so they are not garbage collected)
STATE = None                # the loaded plugin's Traktor object (integration() reads it)


class Traktor:
    def __init__(self, api):
        self.api = api
        self.data: dict | None = None
        self.error = ""
        self.job = None
        self.lock = threading.Lock()
        self.last_check = 0.0
        self.memo: dict[str, str | None] = {}
        self.tokens: dict[tuple, str] = {}
        self.v21 = _api_level(api) >= (2, 1)

    # settings and files -------------------------------------------------------------------------
    @property
    def boot(self) -> tuple:
        return (str(self.api.settings.get("mac_boot_volume") or "Macintosh HD"), "Macintosh HD")

    def collection_path(self) -> str | None:
        p = str(self.api.settings.get("collection") or "").strip()
        if p:
            return os.path.expanduser(p)
        found = nml.find_collections()
        return found[0] if found else None

    def extra_paths(self) -> list[str]:
        raw = str(self.api.settings.get("extra_nml") or "")
        return [os.path.expanduser(x.strip()) for x in raw.replace("\n", ";").split(";") if x.strip()]

    def history_paths(self, collection: str) -> list[str]:
        if not self.api.settings.get("include_history", True):
            return []
        return nml.history_files(collection, int(self.api.settings.get("history_limit", 100) or 0))

    @staticmethod
    def sig(path: str) -> list:
        st = os.stat(path)
        return [path, st.st_mtime_ns, st.st_size]

    def watched(self) -> list:
        """Signatures of the collection and the extra files ([] entries for missing files)."""
        out = []
        c = self.collection_path()
        for p in ([c] if c else []) + self.extra_paths():
            try:
                out.append(self.sig(p))
            except OSError:
                out.append([p, None, None])
        return out

    def read_nml(self, path: str, progress=None, cancel=None) -> dict:
        """Parse one NML through api.open_file, cached in data_dir by path + mtime + size."""
        if not self.api.allowed_path(path):
            raise PermissionError(f"{path} is outside the plugin's folders (Documents/Native Instruments, ~/Music)")
        s = self.sig(path)
        cdir = os.path.join(self.api.data_dir, "nml-cache")
        os.makedirs(cdir, exist_ok=True)
        cfile = os.path.join(cdir, hashlib.sha1(os.path.normcase(os.path.abspath(path)).encode("utf-8")).hexdigest() + ".json")
        want = {"v": CACHE_VERSION, "sig": s[1:], "boot": list(self.boot)}
        try:
            with open(cfile, encoding="utf-8") as f:
                cached = json.load(f)
            if {k: cached.get(k) for k in want} == want:
                if progress:
                    progress(s[2], s[2])
                return cached["data"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
        with self.api.open_file(path, "rb") as f:
            data = nml.parse(f, s[2], progress, cancel, self.boot)
        tmp = cfile + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(dict(want, data=data), f)
        os.replace(tmp, cfile)
        return data

    # loading ------------------------------------------------------------------------------------
    def load(self, progress=None, cancel=None) -> dict:
        """Read everything and match it to the library; replaces self.data at the end (atomically)."""
        progress = progress or (lambda pct, msg="": None)
        is_cancelled = (lambda: cancel.is_set()) if cancel is not None else (lambda: False)
        coll = self.collection_path()
        if not coll or not os.path.isfile(coll):
            raise FileNotFoundError("Traktor collection.nml not found" + (f": {coll}" if coll else
                                    " (set it in Settings → Plugins → Traktor Pro)"))
        warnings: list[str] = []
        progress(0, "reading collection.nml")
        main = self.read_nml(coll, lambda d, t: progress(int(70 * d / max(t, 1)), "reading collection.nml"),
                             is_cancelled)
        entries: dict[str, dict] = {}
        for e in main["entries"]:
            entries.setdefault(e["key"], e)
        playlists, history, exports = [], [], []
        for pl in main["playlists"]:
            kind = "history" if _is_history(pl) else "playlist"
            if kind == "history" and not self.api.settings.get("include_history", True):
                continue
            (history if kind == "history" else playlists).append(dict(pl, kind=kind, source="collection"))
        extras = [(p, "export") for p in self.extra_paths()] + [(p, "history") for p in self.history_paths(coll)]
        for i, (p, kind) in enumerate(extras):
            if is_cancelled():
                raise nml.Cancelled()
            progress(70 + int(20 * i / max(len(extras), 1)), f"reading {os.path.basename(p)}")
            try:
                d = self.read_nml(p, None, is_cancelled)
            except nml.Cancelled:
                raise
            except Exception as ex:
                warnings.append(f"{os.path.basename(p)}: {ex}")
                continue
            for e in d["entries"]:
                entries.setdefault(e["key"], e)
            stem = os.path.splitext(os.path.basename(p))[0]
            if kind == "history":
                keys = [k for pl in d["playlists"] for k in pl["keys"]]
                plays = [h for pl in d["playlists"] for h in pl["history"]]
                history.append({"name": stem, "folder": ["History"], "uuid": "", "type": "LIST", "keys": keys,
                                "history": plays, "kind": "history", "source": "history_file"})
            else:
                pls = d["playlists"] or [{"name": stem, "folder": [], "uuid": "", "type": "LIST",
                                          "keys": [e["key"] for e in d["entries"]], "history": []}]
                for pl in pls:
                    exports.append(dict(pl, folder=["Exported", stem] + pl["folder"], kind="export", source="export"))
        if is_cancelled():
            raise nml.Cancelled()
        progress(90, "matching to the library")
        try:
            rows = self.api.tracks(show="local")
        except Exception as ex:
            rows = []
            warnings.append(f"library not readable: {ex}")
        m = nml.Matcher(rows)
        lib_of, key_of, how = {}, {}, {"path": 0, "name+size": 0, "name+duration": 0}
        found = [(k, *m.match(e)) for k, e in entries.items()]
        for k, lp, h in sorted(found, key=lambda x: x[2] != "path"):   # exact paths claim a file first
            if lp and lp not in key_of:
                lib_of[k], key_of[lp] = lp, k
                how[h] += 1
        all_pl = playlists + exports
        in_pl = {k for pl in all_pl for k in pl["keys"]}
        names: dict[str, list[str]] = {}
        for pl in all_pl + history:
            label = " / ".join(pl["folder"] + [pl["name"]])
            for k in dict.fromkeys(pl["keys"]):
                names.setdefault(k, []).append(label)
        by_norm, by_name = {}, {}
        for k, e in entries.items():
            for n in nml.norm_variants(e["path"]):
                by_norm.setdefault(n, k)
            by_name.setdefault(nml.base_name(e["path"]), []).append(k)
        data = {"collection": coll, "watched": self.watched(), "version": main["version"], "entries": entries,
                "playlists": playlists, "exports": exports, "history": history, "lib_of": lib_of,
                "key_of": key_of, "how": how, "in_playlists": in_pl, "playlists_of": names,
                "by_norm": by_norm, "by_name": by_name, "warnings": warnings,
                "extra_files": len(self.extra_paths()), "loaded_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        with self.lock:
            self.data, self.error = data, ""
            self.memo, self.tokens = {}, {}
        progress(100, f"{len(entries)} tracks, {len(lib_of)} matched, {len(all_pl)} playlists")
        return data

    def run_job(self, progress, cancel):
        """The reload job's body (the declared job "reload" on API 2.1, start_job before)."""
        try:
            return self.load(progress, cancel)
        except nml.Cancelled:
            return None

    def job_failed(self, msg):
        self.error = msg

    def job_done(self, data):
        if data is not None and self.v21:
            self.api.refresh_columns()      # redraw the Traktor columns with the new values

    def start_reload(self, why: str = "reload"):
        """The background job (progress, Cancel jobs). One at a time."""
        if self.job is not None and self.job.state in ("queued", "running"):
            return self.job
        self.api.log.info("Traktor collection: %s", why)
        if self.v21:
            self.job = self.api.start_registered_job("reload")
        else:
            self.job = self.api.start_job("Traktor collection", self.run_job, done=self.job_done,
                                          error=self.job_failed)
        return self.job

    def stale(self) -> bool:
        d = self.data
        return d is None or d["watched"] != self.watched()

    def check(self, force: bool = False):
        """Reload when the NML files changed (auto_reload), at most every CHECK_EVERY_S unless forced."""
        now = time.monotonic()
        if not force and now - self.last_check < CHECK_EVERY_S:
            return None
        self.last_check = now
        if not self.api.settings.get("auto_reload", True) or self.data is None:
            return None
        try:
            changed = self.stale()
        except Exception:
            return None
        return self.start_reload("collection changed") if changed else None

    def ensure(self) -> dict | None:
        """The loaded data; loads now (caller's thread) when nothing is loaded yet."""
        if self.data is None:
            try:
                self.load()
            except Exception as ex:
                self.error = f"{type(ex).__name__}: {ex}"
                raise
        else:
            self.check()
        return self.data

    # lookups ------------------------------------------------------------------------------------
    def key_for(self, row: dict) -> str | None:
        d = self.data
        if d is None:
            return None
        p = row.get("path") or ""
        if not p or p.startswith("central:"):
            return None
        if p in d["key_of"]:
            return d["key_of"][p]
        if p in self.memo:
            return self.memo[p]
        k = None
        for n in nml.norm_variants(p):
            if n in d["by_norm"]:
                k = d["by_norm"][n]
                break
        if k is None:
            cands = [d["entries"][x] for x in d["by_name"].get(nml.base_name(p), [])]
            size, dur = row.get("size"), row.get("duration_s")
            hits = [e for e in cands if size and e.get("filesize_kb") and abs(size / 1024 - e["filesize_kb"]) <= 1]
            if len(hits) != 1:
                hits = [e for e in cands if dur and e.get("playtime") and abs(dur - e["playtime"]) <= 1.5]
            k = hits[0]["key"] if len(hits) == 1 else None
        self.memo[p] = k
        return k

    def entry(self, row: dict) -> dict | None:
        self.check()
        k = self.key_for(row)
        return self.data["entries"].get(k) if k and self.data else None

    # values -------------------------------------------------------------------------------------
    def col_bpm(self, row):
        e = self.entry(row)
        return f"{e['bpm']:6.2f}" if e and e.get("bpm") else ""

    def col_key(self, row):
        e = self.entry(row)
        return f"{e['camelot']:>3}" if e and e.get("camelot") else ""

    def col_rating(self, row):
        e = self.entry(row)
        return "★" * e["rating"] + "☆" * (5 - e["rating"]) if e and e.get("rating") else ""

    def col_plays(self, row):
        e = self.entry(row)
        return f"{e['play_count']:5d}" if e else ""

    def col_played(self, row):
        e = self.entry(row)
        return e.get("last_played") or "" if e else ""

    def col_cues(self, row):
        e = self.entry(row)
        if not e:
            return ""
        return f"{e['cues']:3d}" + (f" ({e['hotcues']} hot)" if e["hotcues"] else "")

    def _tok(self, name, e, build):
        k = (name, e["key"])
        v = self.tokens.get(k)
        if v is None:
            v = self.tokens[k] = build(e)
        return v

    def sf_rating(self, row):
        e = self.entry(row)
        if not e:
            return ""
        return self._tok("rating", e, lambda e: f"{e['rating']}/5 " + ("★" * e["rating"] or "unrated") + " "
                         + " ".join(f">={i}" for i in range(1, e["rating"] + 1)))

    def sf_plays(self, row):
        e = self.entry(row)
        if not e:
            return ""
        n = e["play_count"]
        return self._tok("plays", e, lambda e: ("never " if n == 0 else "played ")
                         + " ".join(f">={i}" for i in range(0, min(n, PLAYS_TOKENS) + 1)))

    def sf_played(self, row):
        e = self.entry(row)
        return (e.get("last_played") or "never") if e else ""

    def sf_key(self, row):
        e = self.entry(row)
        if not e or not e.get("camelot"):
            return ""
        long = e["key_name"].rstrip("m") + (" minor" if e["key_name"].endswith("m") else " major")
        return f"[{e['camelot']}] [{e['open_key']}] {e['key_name']} {long}"

    # typed search values (API 2.1): numbers, a date, an enum, and a text form for words
    def tv_bpm(self, row):
        e = self.entry(row)
        return e.get("bpm") if e else None

    def tv_rating(self, row):
        e = self.entry(row)
        return e["rating"] if e else None

    def tt_rating(self, row):
        e = self.entry(row)
        return (f"{e['rating']}/5 " + ("★" * e["rating"] or "unrated")) if e else ""

    def tv_plays(self, row):
        e = self.entry(row)
        return e["play_count"] if e else None

    def tt_plays(self, row):
        e = self.entry(row)
        return ("never" if e["play_count"] == 0 else "played") if e else ""

    def tv_played(self, row):
        e = self.entry(row)
        return (e.get("last_played") or None) if e else None

    def tv_key(self, row):
        e = self.entry(row)
        return (e.get("camelot") or None) if e else None

    def sf_bpm(self, row):
        e = self.entry(row)
        if not e or not e.get("bpm"):
            return ""

        def build(e):
            b = e["bpm"]
            lo = [f">={i}" for i in range(BPM_LO, min(int(math.floor(b)), BPM_HI) + 1)]
            hi = [f"<={i}" for i in range(max(int(math.ceil(b)), BPM_LO), BPM_HI + 1)]
            return f"{b:.2f} " + " ".join(lo + hi)
        return self._tok("bpm", e, build)

    def sf_playlist(self, row):
        self.check()
        k = self.key_for(row)
        return " | ".join(self.data["playlists_of"].get(k, [])) if k and self.data else ""

    def in_playlist(self, row) -> bool:
        self.check()
        k = self.key_for(row)
        return bool(k and self.data and k in self.data["in_playlists"])

    # data source --------------------------------------------------------------------------------
    def _ref(self, key: str, pos: int) -> dict:
        d = self.data
        lib = d["lib_of"].get(key)
        e = d["entries"].get(key)
        path = lib or (e["path"] if e else nml.key_to_path(key, self.boot))
        return {"path": path, "meta": {"traktor_key": key, "position": pos, "matched": bool(lib)}}

    def collections(self) -> list[dict]:
        d = self.ensure()
        out = [{"id": "collection", "name": "Traktor collection (all tracks)", "kind": "collection",
                "tracks": [self._ref(k, i) for i, k in enumerate(d["entries"])],
                "meta": {"source": "traktor", "entries": len(d["entries"]), "matched": len(d["lib_of"])}}]
        for group in ("playlists", "exports", "history"):
            for i, pl in enumerate(d[group]):
                pid = pl.get("uuid") or hashlib.sha1(
                    ("/".join(pl["folder"] + [pl["name"]]) + group).encode("utf-8")).hexdigest()[:16]
                refs = [self._ref(k, j) for j, k in enumerate(pl["keys"])]
                meta = {"source": "traktor", "folder": pl["folder"], "entries": len(refs),
                        "matched": sum(1 for r in refs if r["meta"]["matched"]), "order": i, "from": pl["source"]}
                if pl["history"]:
                    meta["plays"] = pl["history"]
                out.append({"id": f"{group}:{pid}", "name": " / ".join(pl["folder"] + [pl["name"]]),
                            "kind": pl["kind"], "tracks": refs, "meta": meta, "ordered": True})
        return out

    # info ---------------------------------------------------------------------------------------
    def info_fields(self, e: dict) -> list:
        return [(k, str(v)) for k, v in [("File", e["path"])] + self._facts(e)]

    def _facts(self, e: dict) -> list:
        return [(k, v) for k, v in (
            ("Album", e["album"]), ("Genre", e["genre"]), ("Comment", e["comment"]),
            ("BPM", f"{e['bpm']:.2f}" if e.get("bpm") else ""),
            ("Key", " / ".join(x for x in (e["camelot"], e["open_key"], e["key_name"]) if x)),
            ("Rating", "★" * e["rating"] if e["rating"] else "unrated"), ("Play count", e["play_count"]),
            ("Last played", e["last_played"] or "never"), ("Imported", e["import_date"]),
            ("Length", _mmss(e["playtime"])), ("Bitrate", f"{e['bitrate']} kbps" if e.get("bitrate") else ""),
            ("Cues", f"{e['cues']} ({e['hotcues']} hot cues, {e['grid']} grid markers)"),
            ("Loudness", ", ".join(f"{k} {v:.2f} dB" for k, v in sorted(e["loudness"].items()))))
            if v not in ("", None)]

    @staticmethod
    def heading(e: dict) -> str:
        return f"{e['artist']} - {e['title']}".strip(" -") or e["file"]

    def info_text(self, path: str) -> str:
        e = self.entry(self.row_of(path))
        if not e:
            return f"{os.path.basename(path)}: not in the Traktor collection"
        lines = [self.heading(e), "", f"File: {e['path']}"]
        lines += [f"{k}: {v}" for k, v in self._facts(e)]
        pls = self.data["playlists_of"].get(e["key"], [])
        lines += ["", f"Playlists ({len(pls)}):"] + [f"  {x}" for x in pls] if pls else ["", "In no playlist"]
        return "\n".join(lines)

    def show_info(self, paths: list[str]) -> str:
        if self.data is None:
            return "Traktor collection not loaded yet" + (f": {self.error}" if self.error else "")
        texts = [self.info_text(p) for p in paths[:5]]
        if self.v21:
            self.api.show_dialog("Traktor info", sections=self.info_sections(paths[:5], len(paths)),
                                 actions=[{"id": "reload", "label": "Reload collection",
                                           "callback": lambda _dlg: self.reload_from_dialog()}])
        else:
            text = ("\n\n" + "-" * 40 + "\n\n").join(texts)
            if len(paths) > 5:
                text += f"\n\n(and {len(paths) - 5} more)"
            _dialog("Traktor info", text)
        return texts[0].splitlines()[0] if len(paths) == 1 else f"Traktor info for {min(len(paths), 5)} track(s)"

    def info_sections(self, paths: list[str], total: int) -> list[dict]:
        """show_dialog sections: per track its fields, then its playlists."""
        out = []
        for p in paths:
            e = self.entry(self.row_of(p))
            if not e:
                out.append({"title": os.path.basename(p), "text": "Not in the Traktor collection"})
                continue
            pls = self.data["playlists_of"].get(e["key"], [])
            out.append({"title": self.heading(e), "rows": self.info_fields(e)})
            out.append({"title": f"Playlists ({len(pls)})" if pls else "In no playlist",
                        "rows": [(str(i + 1), x) for i, x in enumerate(pls)]})
        if total > len(paths):
            out.append({"title": "", "text": f"(and {total - len(paths)} more)"})
        return out

    def reload_from_dialog(self) -> str:
        self.start_reload("reload asked (info dialog)")
        return "Reloading the Traktor collection…"

    def info_enabled(self, paths):
        if not paths:
            return "select tracks"
        if self.data is None:
            return "Traktor collection not loaded" + (f" ({self.error})" if self.error else "")
        return True if any(self.key_for(self.row_of(p)) for p in paths) else "not in the Traktor collection"

    def row_of(self, path: str) -> dict:
        try:
            return self.api.track(path) or {"path": path}
        except Exception:
            return {"path": path}

    # agent --------------------------------------------------------------------------------------
    def summary(self) -> dict:
        d = self.data
        if d is None:
            return {"state": "error" if self.error else "not_loaded", "tracks": 0, "matched": 0, "unmatched": 0,
                    "playlists": 0, "history_sessions": 0}
        n = len(d["entries"])
        return {"state": "loaded", "tracks": n, "matched": len(d["lib_of"]), "unmatched": n - len(d["lib_of"]),
                "matched_by": dict(d["how"]), "playlists": len(d["playlists"]) + len(d["exports"]),
                "exported_playlists": len(d["exports"]), "history_sessions": len(d["history"]),
                "tracks_in_playlists": len(d["in_playlists"]), "nml_version": d["version"],
                "warnings": len(d["warnings"]), "loaded_at": d["loaded_at"]}


def _is_history(pl: dict) -> bool:
    names = [x.casefold().lstrip("_$") for x in pl["folder"] + [pl["name"]]]
    return bool(pl.get("history")) or any(n.startswith("history") for n in names)


def _mmss(s) -> str:
    if not s:
        return ""
    s = int(round(s))
    return f"{s // 60}:{s % 60:02d}"


def _api_level(api) -> tuple:
    try:
        return tuple(int(x) for x in str(getattr(api, "api_level", "") or api.api_version).split(".")[:2])
    except (TypeError, ValueError):
        return (2,)


def _dialog(title: str, text: str) -> bool:
    """API 2.0 fallback (apps before 0.10.0, which have no api.show_dialog): a read-only text window
    when the plugin runs inside the window (GUI thread); else nothing. Not modal."""
    try:
        from PySide6.QtCore import QThread
        from PySide6.QtWidgets import QApplication, QDialog, QDialogButtonBox, QPlainTextEdit, QVBoxLayout
    except Exception:
        return False
    app = QApplication.instance()
    if app is None or QThread.currentThread() is not app.thread():
        return False
    dlg = QDialog(app.activeWindow())
    dlg.setWindowTitle(title)
    lay = QVBoxLayout(dlg)
    ed = QPlainTextEdit(text)
    ed.setReadOnly(True)
    f = ed.font()
    f.setPointSizeF(max(f.pointSizeF(), 11))   # touch: readable, flickable text
    ed.setFont(f)
    lay.addWidget(ed)
    bb = QDialogButtonBox(QDialogButtonBox.Close)
    bb.button(QDialogButtonBox.Close).setMinimumHeight(48)
    bb.rejected.connect(dlg.close)
    lay.addWidget(bb)
    dlg.resize(640, 560)
    dlg.finished.connect(lambda *_: DIALOGS.remove(dlg) if dlg in DIALOGS else None)
    DIALOGS.append(dlg)
    dlg.show()
    return True


def integration() -> dict:
    """For the in-app agent (t8k_agent.v1 context.integration {source, facts}): counts only, never the
    collection, no paths or names. Registered with api.register_integration (plugins API, app 0.9.0+)."""
    counts = STATE.summary() if STATE is not None else {"state": "not_loaded"}
    return {"source": "traktor", "facts": json.dumps(counts, sort_keys=True, separators=(",", ":"))}


def register(api):
    global STATE
    t = STATE = Traktor(api)
    api.add_column("bpm", "Traktor BPM", t.col_bpm)
    api.add_column("key", "Key (Camelot)", t.col_key)
    api.add_column("rating", "Rating", t.col_rating)
    api.add_column("plays", "Play count", t.col_plays)
    api.add_column("played", "Last played", t.col_played)
    api.add_column("cues", "Cues", t.col_cues)
    if t.v21:      # typed fields: tk_bpm>=120, tk_bpm:120..130, tk_played:last:30d, tk_key:8A
        api.add_search_field("tk_rating", t.tv_rating, type="number", text=t.tt_rating)
        api.add_search_field("tk_plays", t.tv_plays, type="number", text=t.tt_plays)
        api.add_search_field("tk_played", t.tv_played, type="date", text=t.sf_played)
        api.add_search_field("tk_key", t.tv_key, type="enum", values=CAMELOT, text=t.sf_key)
        api.add_search_field("tk_bpm", t.tv_bpm, type="number")
        api.register_job("reload", "Traktor collection", t.run_job,
                         summary="Reload Traktor's collection.nml, exported playlists and history (read-only).",
                         needs=("read_library", "filesystem"), done=t.job_done, error=t.job_failed)
    else:          # API 2.0: text tokens (the 0.9.0 forms, deprecated)
        api.add_search_field("tk_rating", t.sf_rating)
        api.add_search_field("tk_plays", t.sf_plays)
        api.add_search_field("tk_played", t.sf_played)
        api.add_search_field("tk_key", t.sf_key)
        api.add_search_field("tk_bpm", t.sf_bpm)
    api.add_search_field("tk_playlist", t.sf_playlist)
    api.add_filter("in_playlist", "In a Traktor playlist", t.in_playlist)
    api.add_data_source("playlists", "Traktor playlists", t.collections)
    api.add_row_action("info", "Show Traktor info", t.show_info, enabled=t.info_enabled)

    def reload_action(_paths=None):
        t.start_reload("reload asked")
        return "Reloading the Traktor collection…"
    api.add_row_action("reload", "Reload Traktor collection", reload_action, enabled=lambda paths: True)
    api.add_menu_item("Reload Traktor collection", reload_action)
    api.on("pulled", lambda summary: t.check(force=True))   # the pull interval drives the mtime check
    if hasattr(api, "register_integration"):                # app 0.9.0+: context for the in-app agent
        api.register_integration(integration)
    if t.collection_path():
        t.start_reload("plugin loaded")
    else:
        t.error = "Traktor collection.nml not found"
        api.log.info("no Traktor collection.nml found; set it in Settings → Plugins → Traktor Pro")


def unregister(api):
    global STATE
    if STATE is not None and STATE.job is not None:
        STATE.job.cancel()
    STATE = None
    sys.modules.pop(_NML_MOD, None)
