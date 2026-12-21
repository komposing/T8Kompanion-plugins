"""Traktor Settings Backup (plugins API 2): backs up Traktor settings and controller mapping files
(.tsi) and custom S8 QML files into the plugin's data folder.

  * Mapping files: an append-only list (midi_devices.json). A file is copied when it is first seen
    and again whenever its content changes; entries are never removed.
  * QML files: copied into a timestamped folder when a file's SHA-256 changed since the last backup.

Sources are only read, never modified. Every source file is checked with api.allowed_path and read
through api.open_file, so only the manifest's folders are read, whatever the glob settings say.
"""
import glob
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone

_state = {"last_auto": 0.0}

QML_DEFAULTS = {
    "win": ["C:/Program Files/Native Instruments/Traktor Pro */Resources64/qml/**/*.qml"],
    "darwin": ["/Applications/Native Instruments/Traktor Pro */Traktor*.app/Contents/Resources/qml/**/*.qml"],
}
MIDI_DEFAULTS = ["~/Documents/Native Instruments/Traktor */Settings/*.tsi",
                 "~/OneDrive/Documents/Native Instruments/Traktor */Settings/*.tsi"]


def _platform():
    return "win" if sys.platform.startswith("win") else "darwin" if sys.platform == "darwin" else "other"


def _patterns(value, defaults):
    """A setting's glob patterns (separated by ;), or the defaults when it is empty."""
    pats = [p.strip() for p in str(value or "").split(";") if p.strip()]
    return pats or list(defaults)


def find_files(api, patterns):
    """Files matching the patterns that the plugin may read. Returns (allowed, refused_count)."""
    allowed, refused = [], 0
    for pat in patterns:
        for f in glob.glob(os.path.expanduser(pat), recursive=True):
            if not os.path.isfile(f):
                continue
            if api.allowed_path(f):
                allowed.append(f)
            else:
                refused += 1
    return sorted(set(allowed)), refused


def _read(api, path):
    with api.open_file(path, "rb") as f:
        return f.read()


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def backup_midi(api, files):
    """Append new or changed mapping files to the list and copy them. Returns the number added."""
    data_dir = api.data_dir
    list_path = os.path.join(data_dir, "midi_devices.json")
    entries = _load_json(list_path, [])
    latest = {}
    for e in entries:
        latest[e.get("source") or e.get("name")] = e.get("sha256")
    added = 0
    for src in sorted(files):
        try:
            data = _read(api, src)
        except OSError as exc:
            api.log.warning("mapping backup skipped %s: %s", src, exc)
            continue
        digest = hashlib.sha256(data).hexdigest()
        name = os.path.basename(src)
        if latest.get(src) == digest:          # 0.1.0 entries carry source too, so their history counts
            continue
        dest = os.path.join(data_dir, "midi", "%s__%s" % (digest[:8], name))
        try:
            _write(dest, data)
        except OSError as exc:
            api.log.warning("mapping copy failed %s: %s", src, exc)
            continue
        entries.append({"name": name, "first_seen": _now(), "sha256": digest,
                        "source": src, "copy": os.path.relpath(dest, data_dir)})
        latest[src] = digest
        added += 1
    if added:
        _save_json(list_path, entries)
    return added


def _qml_rel(src):
    """Path below the qml folder (whole sub-path, so same-named files do not collide)."""
    norm = src.replace("\\", "/")
    i = norm.lower().rfind("/qml/")
    rel = norm[i + 5:] if i >= 0 else os.path.basename(norm)
    return rel.replace("/", "__")


def backup_qml(api, files):
    """Copy QML files whose content changed since the last backup. Returns the number copied."""
    data_dir = api.data_dir
    index_path = os.path.join(data_dir, "qml_index.json")
    index = _load_json(index_path, {})
    changed = []
    for src in sorted(files):
        try:
            data = _read(api, src)
        except OSError as exc:
            api.log.warning("QML backup skipped %s: %s", src, exc)
            continue
        digest = hashlib.sha256(data).hexdigest()
        if index.get(src) != digest:
            changed.append((src, digest, data))
    if not changed:
        return 0
    root = os.path.join(data_dir, "qml", datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S"))
    copied = 0
    for src, digest, data in changed:
        try:
            _write(os.path.join(root, _qml_rel(src)), data)
        except OSError as exc:
            api.log.warning("QML copy failed %s: %s", src, exc)
            continue
        index[src] = digest
        copied += 1
    _save_json(index_path, index)
    return copied


def run_backup(api, progress=None, cancel=None):
    cfg = api.settings
    midi_files, midi_refused = find_files(api, _patterns(cfg.get("midi_glob"), MIDI_DEFAULTS))
    qml_files, qml_refused = find_files(api, _patterns(cfg.get("qml_glob"), QML_DEFAULTS.get(_platform(), [])))
    if progress:
        progress(10, "Checking mapping files")
    new_midi = backup_midi(api, midi_files)
    if cancel is not None and cancel.is_set():
        return "Cancelled after the mapping check (%d new)" % new_midi
    if progress:
        progress(60, "Checking QML files")
    new_qml = backup_qml(api, qml_files)
    if progress:
        progress(100, "Done")
    msg = "Traktor backup: %d new or changed mapping file(s), %d changed QML file(s) (%d/%d files seen)" % (
        new_midi, new_qml, len(midi_files), len(qml_files))
    if midi_refused or qml_refused:
        msg += "; %d file(s) outside the plugin's folders were skipped" % (midi_refused + qml_refused)
    return msg


def register(api):
    def start(name):
        api.start_job(name, lambda p, c: run_backup(api, p, c),
                      done=lambda r: api.log.info(r),
                      error=lambda m: api.log.error("Backup failed: %s", m))

    def menu_cb():
        start("Traktor backup")
        return "Traktor backup started"

    api.add_menu_item("Back up Traktor settings now", menu_cb)
    api.add_row_action("backup_now", "Back up Traktor settings", lambda paths: menu_cb())

    def on_scanned(row):
        cfg = api.settings
        if not cfg.get("auto_check", True):
            return
        interval = int(cfg.get("min_interval_min", 60)) * 60
        now = time.time()
        if now - _state["last_auto"] < interval:
            return
        _state["last_auto"] = now
        start("Traktor backup (auto)")

    api.on("scanned", on_scanned)
