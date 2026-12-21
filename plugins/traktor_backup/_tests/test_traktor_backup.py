"""Tests for Traktor Settings Backup with a fake app API and a fake home folder. No app, no network.

Run: python -m pytest plugins/traktor_backup/_tests
"""
import importlib.util
import json
import logging
import os
import sys
import threading

import pytest

_PDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VDIR = os.path.join(_PDIR, max((d for d in os.listdir(_PDIR) if d[0].isdigit()),
                               key=lambda v: tuple(int(x) for x in v.split("."))))


def load_plugin():
    spec = importlib.util.spec_from_file_location("t8k_plugin_traktor_backup_test", os.path.join(VDIR, "plugin.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeAPI:
    """Mirrors the app's allowed_path / open_file rules (t8ktagger/plugins.py)."""

    def __init__(self, data_dir, settings=None):
        manifest = json.load(open(os.path.join(VDIR, "plugin.json")))
        self.settings = {k: v.get("default") for k, v in manifest["settings"]["properties"].items()}
        self.settings.update(settings or {})
        self.fs = manifest["permissions"]["filesystem"]
        self.data_dir = str(data_dir)
        self.log = logging.getLogger("fake")
        self.menu, self.rows, self.hooks, self.jobs = {}, {}, {}, []

    def allowed_path(self, path):
        p = os.path.realpath(os.path.expanduser(path))
        for r in [self.data_dir] + [os.path.expanduser(x) for x in self.fs]:
            r = os.path.realpath(r)
            if p == r or p.startswith(r.rstrip(os.sep) + os.sep):
                return True
        return False

    def open_file(self, path, mode="r", **kw):
        if not self.allowed_path(path):
            raise PermissionError(path)
        return open(os.path.expanduser(path), mode, **kw)

    def add_menu_item(self, label, cb):
        self.menu[label] = cb

    def add_row_action(self, id, label, cb, enabled=None):
        self.rows[id] = cb

    def on(self, event, fn):
        self.hooks[event] = fn

    def start_job(self, name, fn, done=None, error=None):
        r = fn(lambda *a: None, threading.Event())
        self.jobs.append(r)
        if done:
            done(r)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    settings = tmp_path / "home" / "Documents" / "Native Instruments" / "Traktor 3.11.1" / "Settings"
    settings.mkdir(parents=True)
    (tmp_path / "data").mkdir()
    return tmp_path


def _names(data):
    return [(e["name"], e["sha256"][:8]) for e in json.load(open(os.path.join(data, "midi_devices.json")))]


def test_mapping_list_is_append_only_and_versions_changes(home):
    pl = load_plugin()
    api = FakeAPI(home / "data")
    s = home / "home" / "Documents" / "Native Instruments" / "Traktor 3.11.1" / "Settings"
    a = s / "S8.tsi"
    a.write_bytes(b"one")
    assert pl.backup_midi(api, [str(a)]) == 1
    assert pl.backup_midi(api, [str(a)]) == 0                 # unchanged: nothing new
    b = s / "X1.tsi"
    b.write_bytes(b"two")
    assert pl.backup_midi(api, [str(a), str(b)]) == 1
    a.write_bytes(b"one, edited")
    assert pl.backup_midi(api, [str(a), str(b)]) == 1         # 0.2.0: a changed mapping is copied again
    names = _names(api.data_dir)
    assert [n for n, _ in names] == ["S8.tsi", "X1.tsi", "S8.tsi"] and names[0][1] != names[2][1]
    assert len(os.listdir(os.path.join(api.data_dir, "midi"))) == 3


def test_qml_only_copied_when_changed_and_subpaths_kept(home, tmp_path):
    pl = load_plugin()
    api = FakeAPI(home / "data")
    q = home / "home" / "Documents" / "Native Instruments" / "qml"
    (q / "Screens" / "S8").mkdir(parents=True)
    (q / "Defines").mkdir()
    f = q / "Screens" / "S8" / "Deck.qml"
    g = q / "Defines" / "Deck.qml"                             # same name, other folder: no collision
    f.write_text("v1")
    g.write_text("d1")
    assert pl.backup_qml(api, [str(f), str(g)]) == 2
    assert pl.backup_qml(api, [str(f), str(g)]) == 0
    f.write_text("v2")
    assert pl.backup_qml(api, [str(f), str(g)]) == 1
    stamps = os.listdir(os.path.join(api.data_dir, "qml"))
    copied = sorted(n for s in stamps for n in os.listdir(os.path.join(api.data_dir, "qml", s)))
    assert "Screens__S8__Deck.qml" in copied and "Defines__Deck.qml" in copied


def test_files_outside_the_permission_are_skipped(home, tmp_path):
    pl = load_plugin()
    secret = tmp_path / "elsewhere"
    secret.mkdir()
    (secret / "id_rsa.tsi").write_bytes(b"secret")
    api = FakeAPI(home / "data", {"midi_glob": str(secret / "*.tsi")})
    pl.register(api)
    api.menu["Back up Traktor settings now"]()
    assert "1 file(s) outside the plugin's folders were skipped" in api.jobs[-1]
    assert not os.path.exists(os.path.join(api.data_dir, "midi"))


def test_default_globs_and_menu_run(home):
    pl = load_plugin()
    s = home / "home" / "Documents" / "Native Instruments" / "Traktor 3.11.1" / "Settings"
    (s / "Traktor Settings.tsi").write_bytes(b"<tsi/>")
    api = FakeAPI(home / "data")
    assert api.settings["midi_glob"] == "" and api.settings["qml_glob"] == ""
    pl.register(api)
    assert api.menu["Back up Traktor settings now"]() == "Traktor backup started"
    assert api.jobs[-1].startswith("Traktor backup: 1 new or changed mapping file(s)")
    assert "C:/Program Files/Native Instruments" in api.fs and "/Applications/Native Instruments" in api.fs


def test_keeps_history_from_the_draft_0_1_0(home):
    """0.1.0 wrote entries with source and sha256; an unchanged file is not copied again."""
    import hashlib
    pl = load_plugin()
    s = home / "home" / "Documents" / "Native Instruments" / "Traktor 3.11.1" / "Settings"
    a = s / "S8.tsi"
    a.write_bytes(b"one")
    old = [{"name": "S8.tsi", "first_seen": "2026-12-20T10:00:00Z", "sha256": hashlib.sha256(b"one").hexdigest(),
            "source": str(a), "copy": "midi/x__S8.tsi"}]
    json.dump(old, open(home / "data" / "midi_devices.json", "w"))
    api = FakeAPI(home / "data")
    assert pl.backup_midi(api, [str(a)]) == 0
    assert len(_names(api.data_dir)) == 1


def test_auto_check_runs_at_most_once_per_interval(home):
    pl = load_plugin()
    api = FakeAPI(home / "data", {"min_interval_min": 60})
    pl._state["last_auto"] = 0.0
    pl.register(api)
    api.hooks["scanned"]({"path": "/m/a.mp3"})
    api.hooks["scanned"]({"path": "/m/b.mp3"})
    assert len(api.jobs) == 1
