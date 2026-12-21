"""Tests for Traktor Set Post Draft with a fake app API and a fake home folder. No app, no network.

Run: python -m pytest plugins/traktor_post_draft/_tests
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

HISTORY = b"""<?xml version="1.0" encoding="UTF-8" standalone="no" ?>
<NML VERSION="19"><HEAD COMPANY="www.native-instruments.com" PROGRAM="Traktor"></HEAD>
<COLLECTION ENTRIES="3">
<ENTRY TITLE="Second" ARTIST="Bee"><LOCATION DIR="/:Music/:" FILE="b.mp3" VOLUME="C:"></LOCATION></ENTRY>
<ENTRY TITLE="First" ARTIST="Ay"><LOCATION DIR="/:Music/:" FILE="a.mp3" VOLUME="C:"></LOCATION></ENTRY>
<ENTRY TITLE="Third" ARTIST="Cee"><LOCATION DIR="/:Music/:" FILE="c.mp3" VOLUME="C:"></LOCATION></ENTRY>
</COLLECTION>
<PLAYLISTS><NODE TYPE="FOLDER" NAME="$ROOT"><SUBNODES COUNT="1"><NODE TYPE="PLAYLIST" NAME="HistoryPlaylist">
<PLAYLIST ENTRIES="3" TYPE="LIST">
<ENTRY><PRIMARYKEY TYPE="TRACK" KEY="C:/:Music/:a.mp3"></PRIMARYKEY></ENTRY>
<ENTRY><PRIMARYKEY TYPE="TRACK" KEY="C:/:Music/:b.mp3"></PRIMARYKEY></ENTRY>
<ENTRY><PRIMARYKEY TYPE="TRACK" KEY="C:/:Music/:c.mp3"></PRIMARYKEY></ENTRY>
</PLAYLIST></NODE></SUBNODES></NODE></PLAYLISTS></NML>
"""


def load_plugin():
    spec = importlib.util.spec_from_file_location("t8k_plugin_traktor_post_draft_test",
                                                  os.path.join(VDIR, "plugin.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeAPI:
    """Mirrors the app's allowed_path / open_file rules (t8ktagger/plugins.py)."""

    def __init__(self, data_dir, settings, rows=()):
        manifest = json.load(open(os.path.join(VDIR, "plugin.json")))
        self.settings = {k: v.get("default") for k, v in manifest["settings"]["properties"].items()}
        self.settings.update(settings)
        self.fs = manifest["permissions"]["filesystem"]
        self.data_dir = str(data_dir)
        self.rows = list(rows)
        self.dialogs, self.jobs, self.menu, self.row_actions, self.job_specs = [], [], {}, {}, {}
        self.log = logging.getLogger("fake")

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

    def tracks(self, text=""):
        return [r for r in self.rows if text.lower() in (r["title"] or "").lower()]

    def track(self, path):
        return next((r for r in self.rows if r["path"] == path), None)

    def show_dialog(self, title, text=None, actions=None, **kw):
        self.dialogs.append((title, text))

    def add_menu_item(self, label, cb):
        self.menu[label] = cb

    def add_row_action(self, id, label, cb, enabled=None):
        self.row_actions[id] = cb

    def register_job(self, id, label, fn, **kw):
        self.job_specs[id] = fn

    def start_job(self, name, fn, done=None, error=None):
        result = fn(lambda *a: None, threading.Event())
        self.jobs.append(result)
        if done:
            done(result)
        return object()


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    ni = tmp_path / "Documents" / "Native Instruments"
    (ni / "Traktor Recordings").mkdir(parents=True)
    for v in ("Traktor 3.9.0", "Traktor 3.11.1"):
        (ni / v / "History").mkdir(parents=True)
    (tmp_path / "data").mkdir()
    return tmp_path


ROWS = [{"path": "/m/a.mp3", "artist": "Ay", "title": "First", "genre": "DG-Mid", "comment_text": "8 rolling"},
        {"path": "/m/b.mp3", "artist": "Bee", "title": "Second", "genre": "TR-Hi", "comment_text": ""}]


def _session(home, rec_name="set1.wav", age=600):
    ni = home / "Documents" / "Native Instruments"
    rec_dir = home / "Music" / "Traktor" / "Recordings"            # Traktor's default (0.1.2 default)
    rec_dir.mkdir(parents=True, exist_ok=True)
    rec = rec_dir / rec_name
    rec.write_bytes(b"RIFF")
    hist = ni / "Traktor 3.11.1" / "History" / "history_2026y12m20d_22h00m00s.nml"
    hist.write_bytes(HISTORY)
    t = os.path.getmtime(rec) - age
    os.utime(rec, (t, t))
    os.utime(hist, (t + 30, t + 30))
    return str(rec)


def test_parse_history_play_order():
    pl = load_plugin()
    assert pl.parse_history(HISTORY) == [("Ay", "First"), ("Bee", "Second"), ("Cee", "Third")]
    assert pl.parse_history(b"not xml") == []
    flat = b'<NML><COLLECTION><ENTRY ARTIST="X" TITLE="Y"/></COLLECTION></NML>'
    assert pl.parse_history(flat) == [("X", "Y")]


def test_newest_traktor_history_folder(home):
    pl = load_plugin()
    api = FakeAPI(home / "data", {})
    assert pl._history_folder(api).endswith(os.path.join("Traktor 3.11.1", "History"))


def test_check_now_drafts_finished_recording(home):
    pl = load_plugin()
    _session(home)
    api = FakeAPI(home / "data", {"genre_phrases": "DG-Mid=mid-tempo grooves"}, ROWS)
    pl.register(api)
    assert api.menu["Check recordings now"]() == "Checking recordings..."
    assert api.jobs[-1]["drafts"] == 1
    title, text = api.dialogs[-1]
    assert title == "Post draft: set1.wav"
    assert "Fresh set in the bag: set1." in text
    assert text.index("Ay - First (mid-tempo grooves - 8 rolling)") < text.index("Bee - Second (TR-Hi)")
    assert "- Cee - Third\n" in text
    assert os.path.isfile(os.path.join(api.data_dir, "set1.wav.txt"))
    api.menu["Check recordings now"]()                      # already drafted: nothing new
    assert api.jobs[-1]["drafts"] == 0


def test_folder_outside_permission_is_refused(home, tmp_path):
    pl = load_plugin()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "x.wav").write_bytes(b"RIFF")
    api = FakeAPI(home / "data", {"recordings_folder": str(outside)})
    assert pl._recordings(api) == []


def test_watch_ignores_old_recordings_and_drafts_new(home):
    pl = load_plugin()
    _session(home, "old.wav")
    api = FakeAPI(home / "data", {"settle_seconds": 10}, ROWS)
    pl.register(api)
    cancel = threading.Event()
    clock = [os.path.getmtime(_session(home, "new.wav", age=0))]
    pl.time.time = lambda: clock[0]
    try:
        steps = [0]

        def step(*a):
            clock[0] += 15
            steps[0] += 1
            if steps[0] >= 4:
                cancel.set()
        cancel.wait = lambda s: step()
        result = api.job_specs["watch"](lambda *a: None, cancel)
    finally:
        pl.time.time = __import__("time").time
    assert result["drafts"] == 1
    assert [d[0] for d in api.dialogs] == ["Post draft: new.wav"]


def test_row_action(home):
    pl = load_plugin()
    api = FakeAPI(home / "data", {"hashtags": ""}, ROWS)
    pl.register(api)
    assert api.row_actions["draft_selection"](["/m/a.mp3", "/m/b.mp3"]) == "Draft ready for 2 track(s)"
    assert api.dialogs[-1][1].endswith("- Bee - Second (TR-Hi)")


def test_loads_without_xml_etree(monkeypatch):
    """The frozen app bundles xml.parsers.expat but not xml.etree (0.1.0 failed: No module named xml.etree)."""
    import builtins
    real_import = builtins.__import__

    def guarded(name, *a, **kw):
        if name == "xml.etree" or name.startswith("xml.etree."):
            raise ModuleNotFoundError("No module named 'xml.etree'")
        return real_import(name, *a, **kw)
    for m in [m for m in sys.modules if m.startswith("xml.etree")]:
        monkeypatch.delitem(sys.modules, m)
    monkeypatch.setattr(builtins, "__import__", guarded)
    pl = load_plugin()
    assert pl.parse_history(HISTORY) == [("Ay", "First"), ("Bee", "Second"), ("Cee", "Third")]


def test_dtd_and_entities_are_refused():
    pl = load_plugin()
    bomb = (b'<?xml version="1.0"?><!DOCTYPE NML [<!ENTITY a "aaaaaaaaaa">]>'
            b'<NML><COLLECTION><ENTRY ARTIST="&a;" TITLE="t"/></COLLECTION></NML>')
    assert pl.parse_history(bomb) == []


def test_default_recordings_folder_is_traktors_music_folder(home):
    """0.1.2: Traktor's default ~/Music/Traktor/Recordings is allowed and is the default setting."""
    pl = load_plugin()
    rec = home / "Music" / "Traktor" / "Recordings"
    rec.mkdir(parents=True)
    (rec / "2026-12-21_22h.wav").write_bytes(b"RIFF")
    api = FakeAPI(home / "data", {})
    assert api.settings["recordings_folder"] == "~/Music/Traktor/Recordings"
    assert [os.path.basename(r[0]) for r in pl._recordings(api)] == ["2026-12-21_22h.wav"]
    assert not api.allowed_path(str(home / "Music" / "Other"))
