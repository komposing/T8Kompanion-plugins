"""Tests for the Ableton Link plugin: timing math, the Carabiner client against a fake Carabiner on
loopback (with a clock deliberately offset from ours), and the follower (start gate, drift, tempo
changes, readouts) with a fake app API. No app, no Carabiner, no network beyond 127.0.0.1.

Run: python -m pytest plugins/ableton-link/_tests
"""
import importlib.util
import json
import os
import socket
import sys
import threading
import time

import pytest

_PDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VDIR = os.path.join(_PDIR, max((d for d in os.listdir(_PDIR) if d[0].isdigit()),   # the newest version
                               key=lambda v: tuple(int(x) for x in v.split("."))))
sys.path.insert(0, VDIR)
import timing as tm  # noqa: E402
import carabiner as cb  # noqa: E402


def load_plugin():
    spec = importlib.util.spec_from_file_location("t8k_plugin_ableton_link_test", os.path.join(VDIR, "plugin.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


# timing --------------------------------------------------------------------------------------------

def test_readouts():
    assert tm.bar_beat_phase(0) == "1.1.00"
    assert tm.bar_beat_phase(9.5) == "3.2.50"
    assert tm.bar_beat_phase(3.999999) == "1.4.99"
    assert tm.bar_beat_phase(7, quantum=3) == "3.2.00"
    assert tm.timecode(0) == "00:00:00:00"
    assert tm.timecode(3661.52, 25) == "01:01:01:13"
    assert tm.timecode(59.99, 30) == "00:00:59:29"
    assert tm.timecode(86400 + 1, 24) == "00:00:01:00"
    assert tm.beats_to_seconds(8, 120) == 4.0


def test_timeline_bars_and_phase():
    t = tm.Timeline(bpm=120, start_us=1_000_000, quantum=4, phase_offset=1.0)
    assert t.beat_at(1_500_000) == 1.0 and t.time_at(1.0) == 1_500_000
    assert t.phase_at(t.time_at(5.0)) == 0.0                # bars start at beats 1, 5, 9...
    assert t.next_bar(t.time_at(5.0)) == 5.0
    assert t.next_bar(t.time_at(5.01)) == 9.0
    assert t.next_bar(t.time_at(4.9), min_lead_us=100_000) == 9.0   # 0.2 beats lead pushes past 5
    po = tm.phase_offset_from(tm.Timeline(120, 0, 4), link_us=t.time_at(6.0) - 1_000_000, link_phase=1.0)
    assert po == pytest.approx(1.0)


def test_clock_sync_prefers_the_shortest_round_trip():
    c = tm.ClockSync()
    c.add(10.0, 10.2, 5_000_000 + 10.1 * 1e6 + 50_000)      # slow: 200 ms, 50 ms off
    c.add(11.0, 11.001, 5_000_000 + 11.0005 * 1e6)          # fast and right
    assert c.offset_us == pytest.approx(5_000_000) and c.rtt_ms == pytest.approx(1.0)
    assert c.local_s(c.link_us(42.0)) == pytest.approx(42.0)


def test_follow_rate_folds_and_limits():
    assert tm.follow_rate(128, 124, 0.16)[0] == pytest.approx(128 / 124)
    r, f = tm.follow_rate(174, 87, 0.16)
    assert r == pytest.approx(1.0) and f == 174                  # double time
    r, f = tm.follow_rate(87, 172, 0.16)
    assert r == pytest.approx(87 / 86) and f == 86               # half time
    assert tm.follow_rate(128, 100, 0.16)[0] is None             # 28% off
    assert tm.follow_rate(0, 120, 0.16)[0] is None


def test_snap_start_and_expected_position():
    bar = 4 * 60000 / 120                                         # 2000 ms
    assert tm.snap_start(0, 120, 4, 0) == 0
    assert tm.snap_start(4900, 120, 4, 0) == 4000
    assert tm.snap_start(5300, 120, 4, 100) == 6100
    assert tm.snap_start(50, 120, 4, 300) == 300                  # never before the first bar
    assert tm.snap_start(1234, 0, 4, 0) == 1234                   # no BPM: unchanged
    assert tm.expected_position(4000, 8.0, 10.0, 120) == 4000 + bar / 2


def test_drift_control_judges_each_second_by_the_median():
    d = tm.DriftControl(cooldown_s=0, interval_s=1.0)
    d.reset(0.0)
    t = 0.0

    def second(errors):
        nonlocal t
        out = None
        for e in errors:
            t += 1.0 / len(errors)
            out = d.step_at(t, 1000, 1000 + e, 1.03) or out
        return out
    assert second([5, -12, 15, -15, 3] * 4) is None             # jitter inside the dead band: nothing
    kind, r = second([40, 55, -10, 45, 50] * 4)                   # median 45 ms ahead: one slower trim
    assert kind == "rate" and r < 1.03 and r >= 1.03 * 0.99
    acts = []
    for _ in range(3):                                            # far off: a seek only after two checks
        for e in [400, 410, 390, 405, 395] * 4:
            t += 0.05
            a = d.step_at(t, 1000, 1000 + e, 1.03)
            if a:
                acts.append((round(t, 2), a))
    assert [a for _, a in acts] == [("seek", 1000)] and acts[0][0] >= 4.0
    assert d.trim == 0.0 and d.target(1.03) == 1.03                 # the seek releases the trim


def test_drift_control_stays_quiet_under_windows_clock_jitter():
    import random
    rnd = random.Random(7)
    for jitter, limit in ((2, 2), (16, 2), (30, 12)):              # ±16 ms is Windows' clock step
        d = tm.DriftControl()
        d.reset(0.0)
        rate = base = 1.03
        changes = seeks = 0
        err = 0.0
        for i in range(1, 1201):                                  # 60 s of 50 ms ticks
            e = err + rnd.uniform(-jitter, jitter) + rnd.choice([0, 0, 0, 15.6, -15.6])
            act = d.step_at(i * 0.05, 0, e, base)
            if act and act[0] == "seek":
                seeks += 1
                err = 0.0
            elif act:
                changes += 1
                rate = act[1]
            err += (rate / base - 1) * 50
        assert changes <= limit and seeks == 0, (jitter, changes, seeks)   # 1.0.0: 100-630 a minute


def test_drift_control_corrects_a_real_drift():
    d = tm.DriftControl()
    d.reset(0.0)
    rate = base = 1.0
    err = 60.0                                                    # 60 ms ahead, plus a real 0.3% drift
    changes = 0
    for i in range(1, 2401):
        act = d.step_at(i * 0.05, 0, err, base)
        if act and act[0] == "rate":
            changes += 1
            rate = act[1]
        err += (rate / base - 1 + 0.003) * 50
    assert abs(err) < 40 and changes <= 15


# carabiner -------------------------------------------------------------------------------------------

def test_parse_message():
    k, d = cb.parse_message("status { :peers 2 :bpm 128.000000 :start 73743731220 :beat 597.737570 :playing true }")
    assert k == "status" and d == {"peers": 2.0, "bpm": 128.0, "start": 73743731220.0, "beat": 597.73757,
                                   "playing": True}
    assert cb.parse_message('version "1.1.6"') == ("version", {"value": "1.1.6"})
    assert cb.parse_message("bad-bpm 1000") == ("bad-bpm", {})
    assert cb.parse_message("phase-at-time { :when 5 :quantum 4.000000 :phase 1.25 }")[1]["phase"] == 1.25


class FakeCarabiner:
    """Carabiner on 127.0.0.1 with its own clock: link_us = monotonic_us + OFFSET. Tempo 125, beat 0 at
    START, phase offset 1.5 beats (bars at beats 1.5, 5.5, ...)."""
    OFFSET = 987_654_321.0

    def __init__(self, bpm=125.0, phase_offset=1.5):
        self.bpm, self.po = bpm, phase_offset
        self.start = time.monotonic() * 1e6 + self.OFFSET - 10e6
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        self.conns = []
        self.got = []
        threading.Thread(target=self._serve, daemon=True).start()

    def now(self):
        return time.monotonic() * 1e6 + self.OFFSET

    def beat(self, t):
        return (t - self.start) * self.bpm / 60e6

    def status(self):
        t = self.now()
        return f"status {{ :peers 1 :bpm {self.bpm:.6f} :start {int(self.start)} :beat {self.beat(t):.6f} }}\n"

    def _serve(self):
        try:
            c, _ = self.srv.accept()
        except OSError:
            return
        self.conns.append(c)
        f = c.makefile("r")
        for line in f:
            cmd = line.split()
            self.got.append(cmd[0] if cmd else "")
            if not cmd:
                continue
            if cmd[0] == "version":
                c.sendall(b'version "1.1.6"\n')
            elif cmd[0] == "status":
                time.sleep(0.0005)
                c.sendall(self.status().encode())
            elif cmd[0] == "phase-at-time":
                when, q = float(cmd[1]), float(cmd[2])
                c.sendall(f"phase-at-time {{ :when {int(when)} :quantum {q:.6f} :phase {(self.beat(when) - self.po) % q:.6f} }}\n".encode())
            elif cmd[0] == "bpm":
                self.bpm = float(cmd[1])
                c.sendall(self.status().encode())

    def close(self):
        for c in self.conns:
            c.close()
        self.srv.close()


def _until(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_client_learns_tempo_clock_and_bars_from_a_fake_carabiner():
    fake = FakeCarabiner()
    c = cb.LinkClient(port=fake.port, poll_s=0.05)
    c.start()
    try:
        assert _until(lambda: c.state().ready and c.state().statuses >= 5)
        st = c.state()
        assert st.connected and st.bpm == 125.0 and st.peers == 1 and st.version == "1.1.6"
        assert abs(st.offset_us - fake.OFFSET) < 3000                 # within 3 ms
        tl = st.timeline()
        bar = tl.next_bar(st.link_us(time.monotonic()))
        assert (fake.beat(tl.time_at(bar)) - 1.5) % 4 == pytest.approx(0, abs=0.01) or \
            (fake.beat(tl.time_at(bar)) - 1.5) % 4 == pytest.approx(4, abs=0.01)
        c.set_bpm(130)
        assert _until(lambda: c.state().bpm == 130.0)
    finally:
        c.stop()
        fake.close()


def test_client_refuses_a_remote_host_and_reports_an_absent_carabiner():
    with pytest.raises(ValueError, match="local"):
        cb.LinkClient(host="192.168.1.5")
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()                                                          # nothing listens there
    c = cb.LinkClient(port=port)
    c.start()
    try:
        assert _until(lambda: "not reachable" in c.state().error)
        assert not c.state().ready
    finally:
        c.stop()


# the follower ------------------------------------------------------------------------------------------

class FakePlayer:
    pitch_lock_available = True

    def __init__(self):
        self.calls, self._state, self._pos, self._rate = [], "stopped", 0, 1.0
        self.gate = None

    def set_start_gate(self, fn):
        self.gate = fn

    def state(self):
        return self._state

    def position_ms(self):
        return self._pos

    def rate(self):
        return self._rate

    def set_rate(self, r):
        self._rate = r
        self.calls.append(("rate", round(r, 6)))

    def set_pitch_lock(self, on):
        self.calls.append(("pitch", on))

    def seek(self, ms):
        self._pos = ms
        self.calls.append(("seek", ms))


class FakeApi:
    def __init__(self, settings=None, data_dir=None, library=None, nml_path=None):
        import logging
        import tempfile
        self.data_dir = data_dir or tempfile.mkdtemp()
        self.library = library or []
        self.nml_path = nml_path
        self.settings = {"follow": True, "quantum": 4, "latency_ms": 0, "max_rate_change": 16, "grid_offset_ms": 0,
                         "fps": 25, "keep_pitch": True, "host": "127.0.0.1", "port": 17000,
                         "use_traktor": bool(nml_path), "traktor_collection": nml_path or "", **(settings or {})}
        self.player = FakePlayer()
        self.log = logging.getLogger("test.link")
        self.rows = {"/a.mp3": {"bpm": "124"}, "/b.mp3": {"bpm": "100"}, "/c.mp3": {"bpm": ""}}
        self.menu, self.columns, self.fields, self.hooks, self.refreshed = [], [], [], [], 0

    def track(self, path):
        return self.rows.get(path)

    def tracks(self, **kw):
        return list(self.library)

    def allowed_path(self, path):
        return bool(self.nml_path) and os.path.abspath(path) == os.path.abspath(self.nml_path)

    def open_file(self, path, mode="r"):
        if not self.allowed_path(path):
            raise PermissionError(path)
        return open(path, mode)

    def refresh_columns(self, *a):
        self.refreshed += 1

    def add_menu_item(self, label, fn):
        self.menu.append((label, fn))

    def add_column(self, *a):
        self.columns.append(a)

    def add_search_field(self, *a, **kw):
        self.fields.append((a, kw))

    def register_integration(self, fn):
        self.integration = fn

    def on(self, ev, fn):
        self.hooks.append((ev, fn))

    def show_dialog(self, title, sections=None, actions=None, **kw):
        self.dialog = (title, sections, actions)


class FakeClient:
    """A LinkClient stand-in with a fixed timeline on our own clock (offset 0)."""

    def __init__(self, bpm=128.0, phase_offset=0.0, ready=True, **kw):
        self.st = cb.LinkState(connected=ready, bpm=bpm, start_us=0.0, peers=2, phase_offset=phase_offset,
                               clock_ready=ready, offset_us=0.0, quantum=4.0)
        self.started = self.stopped = 0

    def state(self):
        return self.st

    def start(self):
        self.started += 1

    def stop(self):
        self.stopped += 1


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def _set_bpm(client, clock, bpm):
    """A Link tempo change keeps the beat continuous: the timeline's start moves."""
    st = client.st
    b = st.timeline().beat_at(clock.t * 1e6)
    st.bpm, st.start_us = bpm, clock.t * 1e6 - b * 60e6 / bpm


def _follower(mod, settings=None, **client_kw):
    api = FakeApi(settings)
    client = FakeClient(**client_kw)
    clock = Clock(1000.0)
    f = mod.LinkFollower(api, client_factory=lambda **kw: client, clock=clock)
    f.client = client
    return f, api, client, clock


def test_gate_starts_on_the_next_bar_at_the_link_tempo():
    mod = load_plugin()
    f, api, client, clock = _follower(mod)
    g = f.gate(4900, "/a.mp3")
    tl = client.st.timeline()
    bar = tl.next_bar(clock.t * 1e6, mod.MIN_LEAD_S * 1e6)
    assert g["at"] == pytest.approx(tl.time_at(bar) / 1e6)
    assert (tl.beat_at(g["at"] * 1e6)) % 4 == pytest.approx(0, abs=1e-6)
    assert g["at"] - clock.t >= mod.MIN_LEAD_S
    assert g["position_ms"] == tm.snap_start(4900, 124, 4, 0) == 5806
    assert ("rate", round(128 / 124, 6)) in api.player.calls and ("pitch", True) in api.player.calls
    assert "Following: 124.000 BPM (BPM tag) at +3.23%" == f.note


def test_gate_with_latency_out_of_range_no_bpm_not_ready_and_off():
    mod = load_plugin()
    f, api, client, clock = _follower(mod, {"latency_ms": 40})
    g = f.gate(0, "/a.mp3")
    assert f.anchor["at"] == g["at"]
    assert client.st.timeline().beat_at((g["at"] + 0.040) * 1e6) % 4 == pytest.approx(0, abs=1e-6)
    g = f.gate(0, "/b.mp3")                                        # 100 vs 128: out of range
    assert g and "starts on the bar at its own tempo" in f.note and api.player.calls[-2] == ("rate", 1.0)
    assert f.anchor["bpm"] == 0.0 and f.tick() is None              # nothing to keep in sync
    g = f.gate(1234, "/c.mp3")
    assert g["position_ms"] == 1234 and "No BPM" in f.note
    client.st.clock_ready = False
    assert f.gate(0, "/a.mp3") is None and "not ready" in f.note
    client.st.clock_ready = True
    f.set_following(False)
    assert f.gate(0, "/a.mp3") is None


def test_tick_waits_out_the_start_then_corrects_and_stops_out_of_range():
    mod = load_plugin()
    f, api, client, clock = _follower(mod)
    g = f.gate(0, "/a.mp3")
    api.player._state = "playing"
    clock.t = g["at"] - 0.01
    assert f.tick() is None                                         # before the start bar
    tl = client.st.timeline

    def run(seconds, offset_ms):
        out = []
        for _ in range(int(seconds / 0.05)):
            clock.t += 0.05
            exp = tm.expected_position(0, f.anchor["beat"], tl().beat_at(clock.t * 1e6), 124)
            api.player._pos = exp + offset_ms
            r = f.tick()
            if r:
                out.append(r[0])
        return out
    assert run(2.5, 300) == []                                      # settling after the start: quiet
    assert run(5, 300) == ["seek"]                                  # 300 ms off two checks running: one seek
    calls = len(api.player.calls)
    assert run(3, 5) == [] and len(api.player.calls) == calls       # on the grid: no player calls at all
    acts = run(4.5, 50)
    assert 1 <= acts.count("rate") <= 2                             # ahead: a trim or two, not one per tick
    _set_bpm(client, clock, 130.0)                                  # still within 16%
    f.tick()
    assert f.anchor["rate"] == pytest.approx(130 / 124)
    _set_bpm(client, clock, 150.0)                                  # 21% off now
    kind, why = f.tick()
    assert kind == "stop" and f.anchor is None and api.player.calls[-1] == ("rate", 1.0)
    f.gate(0, "/a.mp3")
    f.on_state({"state": "paused"})
    assert f.anchor is None


def test_readouts_column_dialog_and_registration():
    mod = load_plugin()
    api = FakeApi()
    client = FakeClient(bpm=120.0)
    orig = mod.LinkFollower
    mod.LinkFollower = lambda a: orig(a, client_factory=lambda **kw: client, clock=Clock(1.0))
    try:
        mod.register(api)
    finally:
        mod.LinkFollower = orig
    f = mod._follower
    assert client.started == 1 and api.player.gate == f.gate
    assert {e for e, _ in api.hooks} == {"player_state", "player_track"}
    assert [m[0] for m in api.menu] == ["Ableton Link…", "Ableton Link: follow on/off", "Ableton Link: nudge this track…"]
    r = f.readouts()
    assert r["position"] == "1.3.00" and r["timecode"] == "00:00:01:00" and r["timecode_from"] == "Link bar 1"
    assert "120.00 BPM · 2 peer(s) · 1.3.00" in f.readout_line()
    assert f.column({"bpm": "124"}) == "-3.2%" and f.column({"bpm": "90"}) == "+33.3% ✕"
    assert f.column({"bpm": ""}) == "" and f.rate_for({"bpm": "60"}) == pytest.approx(0.0)
    assert api.menu[0][1]().startswith("120.00 BPM")
    title, sections, actions = api.dialog
    assert title == "Ableton Link" and [a["id"] for a in actions] == ["refresh", "follow", "reconnect"]
    rows = dict(sections[0]["rows"])
    assert rows["Position (bar.beat.phase)"] == "1.3.00" and rows["Tempo"] == "120.00 BPM"
    assert actions[1]["callback"](None).startswith("Not following") and not f.following
    assert "Ableton Link plugin" in api.integration()["facts"]
    mod.unregister(api)
    assert client.stopped == 1 and api.player.gate is None and mod._follower is None


def test_badge_text_states_and_app_without_badges():
    mod = load_plugin()
    f, api, client, clock = _follower(mod)
    sent = []
    api.player.set_badge = lambda text, state="ok", tooltip="", on_click=None: sent.append((text, state))
    f.update_badge()
    clock.t = 1000.0
    text, state = sent[-1]
    assert state == "ok" and text.startswith("LINK 128.00 · ") and text.count(".") == 2   # tempo · bar.beat
    f.update_badge()
    assert len(sent) == 1                                     # unchanged: not sent again
    f.gate(0, "/a.mp3")
    api.player._state = "playing"
    f.update_badge()
    assert sent[-1][0].endswith("+3.2%")                      # following: the rate shows
    f.set_following(False)
    assert sent[-1][1] == "off" and sent[-1][0].endswith("· off")
    client.st.clock_ready = False
    f.update_badge()
    assert sent[-1] == ("LINK …", "warn")
    client.st.connected = False
    f.update_badge()
    assert sent[-1] == ("LINK ✕", "warn")
    del api.player.set_badge                                  # app 0.13.0: no badge, no error
    f.update_badge(force=True)


# 1.1.0: Traktor beat grids and nudges ---------------------------------------------------------------

NML = """<?xml version="1.0" encoding="UTF-8" standalone="no" ?>
<NML VERSION="20"><HEAD COMPANY="www.native-instruments.com" PROGRAM="Traktor"></HEAD>
<COLLECTION ENTRIES="3">
<ENTRY TITLE="Gridded" ARTIST="A"><LOCATION DIR="/:Music/:" FILE="a.mp3" VOLUME="C:"></LOCATION>
<INFO PLAYTIME="300" FILESIZE="7000"></INFO><TEMPO BPM="123.998001" BPM_QUALITY="100.000000"></TEMPO>
<CUE_V2 NAME="AutoGrid" TYPE="4" START="312.5" LEN="0" REPEATS="-1" HOTCUE="0"></CUE_V2>
<CUE_V2 NAME="n.n." TYPE="0" START="60000" LEN="0" REPEATS="-1" HOTCUE="1"></CUE_V2></ENTRY>
<ENTRY TITLE="BPM only" ARTIST="B"><LOCATION DIR="/:Music/:" FILE="b.mp3" VOLUME="C:"></LOCATION>
<INFO PLAYTIME="200"></INFO><TEMPO BPM="127.5"></TEMPO></ENTRY>
<ENTRY TITLE="Elsewhere" ARTIST="C"><LOCATION DIR="/:Other/:" FILE="zzz.mp3" VOLUME="D:"></LOCATION>
<TEMPO BPM="140"></TEMPO><CUE_V2 TYPE="4" START="10"></CUE_V2></ENTRY>
</COLLECTION></NML>"""


def _grid_follower(mod, tmp_path, nml_text=NML, **kw):
    nml_path = tmp_path / "collection.nml"
    nml_path.write_text(nml_text, encoding="utf-8")
    lib = [{"path": "/a.mp3", "size": 7000 * 1024, "duration_s": 300}, {"path": "/b.mp3", "duration_s": 200}, {"path": "/c.mp3"}]
    api = FakeApi(library=lib, nml_path=str(nml_path), data_dir=str(tmp_path / "data"))
    os.makedirs(api.data_dir, exist_ok=True)
    api.rows = {"/a.mp3": {"bpm": "124"}, "/b.mp3": {"bpm": "128"}, "/c.mp3": {"bpm": "125"}}
    client = FakeClient(**kw)
    clock = Clock(1000.0)
    f = mod.LinkFollower(api, client_factory=lambda **k: client, clock=clock)
    f.client = client
    return f, api, client, clock


def test_traktor_grid_is_read_matched_and_used_by_the_gate(tmp_path):
    mod = load_plugin()
    f, api, client, clock = _grid_follower(mod, tmp_path)
    assert "3 in" not in f.grids.status
    st = f.grids.refresh(force=True)
    assert st.startswith("Traktor grids: 1 gridded, 2 with BPM, of 3"), st   # zzz.mp3 is not in the library
    g = f.grids.grid("/a.mp3", api.rows["/a.mp3"])
    assert g["bpm"] == pytest.approx(123.998001) and g["anchor_ms"] == 312.5 and g["source"] == "Traktor grid"
    g = f.grids.grid("/b.mp3", api.rows["/b.mp3"])
    assert g["bpm"] == 127.5 and g["anchor_ms"] == 0 and g["source"] == "Traktor BPM"
    assert f.grids.grid("/c.mp3", api.rows["/c.mp3"])["source"] == "BPM tag"
    out = f.gate(0, "/a.mp3")
    assert out["position_ms"] == 312                                # beat 1 of Traktor's grid, not 0
    assert f.anchor["track_bpm"] == pytest.approx(123.998001)
    assert f.anchor["rate"] == pytest.approx(128 / 123.998001)       # exact BPM: no slow drift
    assert "Traktor grid" in f.note
    bar = 4 * 60000 / 123.998001
    out = f.gate(20000, "/a.mp3")                                    # mid-track: the nearest grid bar
    assert (out["position_ms"] - 312.5) / bar == pytest.approx(round((20000 - 312.5) / bar), abs=0.001)


def test_nudges_are_saved_per_track_and_applied_live(tmp_path):
    mod = load_plugin()
    f, api, client, clock = _grid_follower(mod, tmp_path)
    f.grids.refresh(force=True)
    assert f.nudge(shift_ms=10).startswith("Start a track first")
    f.gate(0, "/a.mp3")
    api.player._state = "playing"
    api.player._pos = 1000
    msg = f.nudge(shift_ms=10)
    assert msg == "Nudge for this track: +10 ms" and ("seek", 1010) in api.player.calls
    f.nudge(shift_ms=10)
    msg = f.nudge(bpm_adjust=-0.01)
    assert msg == "Nudge for this track: +20 ms, -0.01 BPM"
    assert f.anchor["track_bpm"] == pytest.approx(123.988001)
    assert f.anchor["rate"] == pytest.approx(128 / 123.988001) and api.player.calls[-1][0] == "rate"
    with open(os.path.join(api.data_dir, "nudges.json"), encoding="utf-8") as fh:
        assert json.load(fh) == {"/a.mp3": {"shift_ms": 20.0, "bpm_adjust": -0.01}}
    g2 = mod.LinkFollower(api, client_factory=lambda **k: client, clock=clock)   # next session: remembered
    g2.client = client
    g2.grids.refresh(force=True)
    out = g2.gate(0, "/a.mp3")
    assert out["position_ms"] == 312 + 20 and g2.anchor["track_bpm"] == pytest.approx(123.988001)
    assert "Traktor grid + nudge" in g2.note
    assert f.nudge(reset=True) == "Nudge for this track: none"
    with open(os.path.join(api.data_dir, "nudges.json"), encoding="utf-8") as fh:
        assert json.load(fh) == {}


def test_a_broken_or_forbidden_collection_never_stops_the_plugin(tmp_path):
    mod = load_plugin()
    f, api, client, clock = _grid_follower(mod, tmp_path, nml_text="<NML><COLLECTION><ENTRY")
    assert f.grids.refresh(force=True).startswith("Traktor grids: NMLError")
    assert f.gate(0, "/a.mp3")["position_ms"] == 0 and "BPM tag" in f.note     # falls back to the tag
    api.nml_path = None                                                        # outside the allowed folders
    f.grids.request()
    assert "outside the folders" in f.grids.refresh()
    bomb = '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><NML></NML>'
    f2, *_ = _grid_follower(mod, tmp_path / "x" if (tmp_path / "x").mkdir() is None else tmp_path, nml_text=bomb)
    assert "NMLRefused" in f2.grids.refresh(force=True)
