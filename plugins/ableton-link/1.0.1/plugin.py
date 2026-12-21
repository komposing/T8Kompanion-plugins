"""Ableton Link for T8Kompanion Tagger (plugins API 2.2, app 0.13.0).

Follow Link: when the app starts playback (Play, next track, end of track), the plugin's start gate
moves the start to the next bar of the Link session and sets the player's rate so the track's BPM
matches the session tempo (half and double time allowed). While the track plays, a drift control
keeps it on the grid with small rate trims, or a seek when it is far off.

Readouts (Tools → Plugins → Ableton Link…): tempo, peers, position as bar.beat.phase and as
HH:MM:SS:FF, clock round trip, the playing track's BPM and rate. A "Link rate" column and a typed
search field `link_fit` (`link_fit<=4`: tracks within 4% of the session tempo) help pick tracks.

Link is reached through Carabiner (https://github.com/Deep-Symmetry/carabiner), a small open-source
program that embeds Ableton's Link library and serves it on 127.0.0.1:17000. Run it next to the app.
This plugin is pure Python and only ever connects to the local machine.
"""
from __future__ import annotations

import importlib.util
import os
import sys
import threading
import time

_DIR = os.path.dirname(os.path.abspath(__file__))


def _load(name: str, inject: dict | None = None):
    modname = f"{__name__}_{name}"
    spec = importlib.util.spec_from_file_location(modname, os.path.join(_DIR, name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    for k, v in (inject or {}).items():
        setattr(mod, k, v)
    sys.modules[modname] = mod
    spec.loader.exec_module(mod)
    return mod


tm = _load("timing")
cb = _load("carabiner", {"tm": tm})

TICK_S = 0.05
MIN_LEAD_S = 0.15            # never schedule a start sooner than this
NOT_READY = "Link is not ready"


def parse_bpm(row) -> float:
    try:
        v = float(str((row or {}).get("bpm") or "").replace(",", "."))
    except ValueError:
        return 0.0
    return v if 20.0 <= v <= 400.0 else 0.0


class LinkFollower:
    """Everything the plugin does, apart from registering it with the app (testable with a fake api
    and a fake client)."""

    def __init__(self, api, client_factory=None, clock=time.monotonic):
        self.api, self.clock = api, clock
        self.client_factory = client_factory or (lambda **kw: cb.LinkClient(**kw))
        self.client = None
        self.following = bool(self.s("follow", True))
        self.anchor: dict | None = None
        self.note = ""
        self.drift = tm.DriftControl()
        self.rate_changes = 0       # 1.0.1: shown in the dialog; a few per minute at most
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._ticker: threading.Thread | None = None
        self._last_bpm = 0.0
        self.on_badge_click = None  # set by register: opens the dialog
        self._badge_sent = None
        self._badge_ticks = 0

    # settings
    def s(self, key, default=None):
        v = (self.api.settings or {}).get(key)
        return default if v is None or v == "" else v

    @property
    def quantum(self) -> float:
        return float(self.s("quantum", 4))

    @property
    def latency_s(self) -> float:
        return float(self.s("latency_ms", 0)) / 1000.0

    @property
    def max_change(self) -> float:
        return float(self.s("max_rate_change", 16)) / 100.0

    # lifecycle
    def start(self) -> None:
        self.client = self.client_factory(host=str(self.s("host", "127.0.0.1")), port=int(self.s("port", 17000)),
                                          quantum=self.quantum, on_change=self._link_changed)
        self.client.start()
        self._stop.clear()
        self._ticker = threading.Thread(target=self._tick_loop, name="ableton-link-follow", daemon=True)
        self._ticker.start()

    def stop(self) -> None:
        self._stop.set()
        if self.client is not None:
            self.client.stop()
        if self._ticker is not None and self._ticker is not threading.current_thread():
            self._ticker.join(1.0)

    def reconnect(self) -> str:
        self.stop()
        self.anchor = None
        self.start()
        return "Reconnecting to Carabiner…"

    def link(self):
        return self.client.state() if self.client is not None else cb.LinkState()

    def _link_changed(self, st) -> None:
        if st.bpm and abs(st.bpm - self._last_bpm) > 0.005:     # the Link rate column follows the tempo
            self._last_bpm = st.bpm
            try:
                self.api.refresh_columns()
            except Exception:
                pass

    # following
    def set_following(self, on: bool) -> str:
        with self._lock:
            self.following = bool(on)
            if not on and self.anchor is not None:
                self.anchor = None
                self._safe(lambda: self.api.player.set_rate(1.0))
        self._safe(lambda: self.update_badge(force=True))
        return "Following Link" if on else "Not following Link (rate back to 1.0)"

    def _safe(self, fn):
        try:
            return fn()
        except Exception as e:
            self.api.log.warning("player call failed: %s", e)
            return None

    def gate(self, position_ms, path):
        """The app is about to start playback: start on the next Link bar, at the Link tempo."""
        with self._lock:
            self.anchor = None
            if not self.following:
                return None
            st = self.link()
            if not st.ready:
                self.note = NOT_READY + (f": {st.error}" if st.error else " (waiting for Carabiner)") + "; played now"
                return None
            row = self.api.track(path) if path else None
            track_bpm = parse_bpm(row)
            rate, folded = 1.0, 0.0
            if track_bpm:
                r, f = tm.follow_rate(st.bpm, track_bpm, self.max_change)
                if r is None:
                    self.note = (f"{track_bpm:g} BPM is more than ±{self.max_change * 100:g}% from Link "
                                 f"{st.bpm:.2f}: starts on the bar at its own tempo")
                else:
                    rate, folded = r, f
                    self.note = f"Following: {track_bpm:g} BPM at {(rate - 1) * 100:+.2f}%"
            else:
                self.note = "No BPM on this track: starts on the bar at its own tempo"
            now = self.clock()
            tl = st.timeline()
            lead = max(MIN_LEAD_S, self.latency_s + 0.05)
            bar = tl.next_bar(st.link_us(now), lead * tm.US)
            at = st.local_s(tl.time_at(bar)) - self.latency_s
            pos = int(position_ms or 0)
            if folded:
                pos = tm.snap_start(pos, folded, self.quantum, float(self.s("grid_offset_ms", 0)))
            self._safe(lambda: self.api.player.set_rate(rate))
            if self.api.player.pitch_lock_available:
                self._safe(lambda: self.api.player.set_pitch_lock(bool(self.s("keep_pitch", True))))
            self.anchor = {"beat": bar, "pos": pos, "bpm": folded, "track_bpm": track_bpm,
                           "rate": rate, "link_bpm": st.bpm, "at": at}
            self.drift = tm.DriftControl(seek_ms=float(self.s("drift_seek_ms", 150)))
            self.drift.reset(at)                    # quiet while playback settles after the start
            return {"at": at, "position_ms": pos}

    def on_state(self, snap) -> None:
        if (snap or {}).get("state") in ("paused", "stopped"):
            with self._lock:
                self.anchor = None

    def on_track(self, _path) -> None:
        with self._lock:
            self.anchor = None

    def _tick_loop(self) -> None:
        while not self._stop.wait(TICK_S):
            try:
                self.tick()
            except Exception:
                self.api.log.exception("follow tick failed")
            self._badge_ticks += 1
            if self._badge_ticks % 4 == 0:                    # the badge: at most 5 updates a second
                try:
                    self.update_badge()
                except Exception:
                    self.api.log.exception("badge update failed")

    def badge(self):
        """(text, state, tooltip) for the player bar (app 0.13.1+)."""
        st = self.link()
        if not st.connected:
            return "LINK ✕", "warn", (st.error or "Not connected to Carabiner") + " · tap for details"
        if not st.ready:
            return "LINK …", "warn", "Connected to Carabiner, lining up the clocks and bars"
        r = self.readouts()
        pos = r["position"].rsplit(".", 1)[0]                   # bar.beat (the phase moves too fast)
        if not self.following:
            return f"LINK {st.bpm:.2f} · {pos} · off", "off", "Follow Link is off · tap for details"
        a = self.anchor
        if a and a["bpm"] and self.api.player.state() == "playing":
            text = f"LINK {st.bpm:.2f} · {pos} · {(self.api.player.rate() - 1) * 100:+.1f}%"
        else:
            text = f"LINK {st.bpm:.2f} · {pos}"
        tip = (f"{st.bpm:.2f} BPM · {st.peers} peer(s) · {r['position']} · {r['timecode']}"
               + (f" · {self.note}" if self.note else "") + " · tap for details")
        return text, "ok", tip

    def update_badge(self, force: bool = False) -> None:
        if not hasattr(self.api.player, "set_badge"):          # app 0.13.0 has no badge
            return
        b = self.badge()
        if b != self._badge_sent or force:
            self._badge_sent = b
            self.api.player.set_badge(b[0], b[1], tooltip=b[2], on_click=self.on_badge_click)

    def tick(self):
        """One drift step: returns ("seek", ms), ("rate", r), ("stop", reason) or None."""
        with self._lock:
            a = self.anchor
            if not self.following or a is None or not a["bpm"]:
                return None
            st = self.link()
            if not st.ready or self.api.player.state() != "playing":
                return None
            if abs(st.bpm - a["link_bpm"]) > 1e-6:            # the session tempo moved
                r, f = tm.follow_rate(st.bpm, a["track_bpm"], self.max_change)
                if r is None or abs(f - a["bpm"]) > 1e-9:
                    self.anchor = None
                    self.note = f"Link moved to {st.bpm:.2f} BPM, out of range for this track: stopped following"
                    self._safe(lambda: self.api.player.set_rate(1.0))
                    return ("stop", self.note)
                a["rate"], a["link_bpm"] = r, st.bpm
                self._set_rate(self.drift.target(r))           # one change for the new tempo
            now = self.clock()
            beat_now = st.timeline().beat_at(st.link_us(now + self.latency_s))
            if beat_now < a["beat"]:
                return None                                    # not started yet
            expected = tm.expected_position(a["pos"], a["beat"], beat_now, a["bpm"])
            actual = self.api.player.position_ms()
            act = self.drift.step_at(now, expected, actual, a["rate"])
            if act is None:
                return None
            kind, v = act
            if kind == "seek":
                self._safe(lambda: self.api.player.seek(int(v)))
                if abs(self.api.player.rate() - a["rate"]) > 1e-6:
                    self._set_rate(a["rate"])                  # the trim is released with the seek
                return ("seek", int(v))
            self._set_rate(v)
            return ("rate", v)

    def _set_rate(self, r: float) -> None:
        self.rate_changes += 1
        self._safe(lambda: self.api.player.set_rate(r))

    # readouts
    def readouts(self) -> dict:
        st = self.link()
        out = {"connected": st.connected, "peers": st.peers, "bpm": st.bpm, "error": st.error,
               "version": st.version, "rtt_ms": st.rtt_ms, "following": self.following, "note": self.note,
               "position": "–", "timecode": "–", "playing_link": st.playing}
        if st.ready:
            now_us = st.link_us(self.clock())
            tl = st.timeline()
            bb = tl.bar_beat(now_us)
            out["position"] = tm.bar_beat_phase(bb, self.quantum)
            a = self.anchor
            beats = tl.beat_at(now_us) - a["beat"] if a else bb      # since the start bar, else since bar 1
            out["timecode"] = tm.timecode(tm.beats_to_seconds(beats, st.bpm), int(self.s("fps", 25)))
            out["timecode_from"] = "start bar" if a else "Link bar 1"
        a = self.anchor
        if a:
            out.update(track_bpm=a["track_bpm"], rate=self.api.player.rate(), rate_changes=self.rate_changes,
                       drift_ms=self.drift.last_median)
        return out

    def readout_line(self) -> str:
        r = self.readouts()
        if not r["connected"]:
            return r["error"] or "Not connected to Carabiner"
        return (f"{r['bpm']:.2f} BPM · {r['peers']} peer(s) · {r['position']} · {r['timecode']}"
                + (f" · rate {r['rate']:.4f}" if r.get("rate") else ""))

    def rate_for(self, row):
        """Column / search: how far the track is from the session tempo (folded), or None."""
        st = self.link()
        tb = parse_bpm(row)
        if not (st.bpm and tb):
            return None
        r, f = tm.follow_rate(st.bpm, tb, 1.0)
        return None if r is None else (r - 1.0) * 100.0

    def column(self, row) -> str:
        p = self.rate_for(row)
        if p is None:
            return ""
        return f"{p:+.1f}%" + ("" if abs(p) <= self.max_change * 100 else " ✕")


def _sections(f: LinkFollower) -> list:
    r = f.readouts()
    link = [["Carabiner", ("connected" + (f" ({r['version']})" if r["version"] else "")) if r["connected"]
             else (r["error"] or "not connected")]]
    if r["connected"]:
        link += [["Tempo", f"{r['bpm']:.2f} BPM" if r["bpm"] else "–"], ["Peers", str(r["peers"])],
                 ["Position (bar.beat.phase)", r["position"]],
                 [f"Timecode ({r.get('timecode_from', '')})", r["timecode"]],
                 ["Clock round trip", f"{r['rtt_ms']:.2f} ms"]]
        if r["playing_link"] is not None:
            link.append(["Link transport", "playing" if r["playing_link"] else "stopped"])
    play = [["Follow Link", "on" if r["following"] else "off"]]
    if r.get("track_bpm"):
        play += [["Track BPM", f"{r['track_bpm']:g}"], ["Rate", f"{r['rate']:.4f}"],
                 ["Drift (last second)", "–" if r.get("drift_ms") is None else f"{r['drift_ms']:+.0f} ms"],
                 ["Rate changes", str(r.get("rate_changes", 0))]]
    if r["note"]:
        play.append(["Last start", r["note"]])
    return [{"title": "Link", "rows": link}, {"title": "Player", "rows": play},
            {"title": "How", "text": "Run Carabiner (github.com/Deep-Symmetry/carabiner) on this computer, then "
                                     "press Play: the track starts on the next bar at the session tempo. "
                                     "Refresh updates the readouts."}]


_follower: LinkFollower | None = None


def register(api):
    global _follower
    f = _follower = LinkFollower(api)

    def show(_paths=None):
        api.show_dialog("Ableton Link", sections=_sections(f), actions=[
            {"id": "refresh", "label": "Refresh", "callback": lambda dlg: f.readout_line()},
            {"id": "follow", "label": "Follow on/off", "callback": lambda dlg: f.set_following(not f.following)},
            {"id": "reconnect", "label": "Reconnect", "callback": lambda dlg: f.reconnect()},
        ])
        return f.readout_line()

    api.add_menu_item("Ableton Link…", show)
    api.add_menu_item("Ableton Link: follow on/off", lambda: f.set_following(not f.following))
    api.add_column("link_rate", "Link rate", f.column)
    api.add_search_field("link_fit", lambda row: None if f.rate_for(row) is None else round(abs(f.rate_for(row)), 2),
                         type="number")
    api.register_integration(lambda: {"facts": f"Ableton Link plugin: {f.readout_line()}; "
                                               f"follow {'on' if f.following else 'off'}. {f.note}".strip()})
    api.on("player_state", f.on_state)
    api.on("player_track", f.on_track)
    api.player.set_start_gate(f.gate)
    f.on_badge_click = show
    f.start()
    f._safe(lambda: f.update_badge(force=True))


def unregister(api):
    global _follower
    if _follower is not None:
        _follower.stop()
        _follower = None
    api.player.set_start_gate(None)
    if hasattr(api.player, "set_badge"):
        api.player.set_badge(None)
