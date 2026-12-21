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
import json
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
nml = _load("nml")

TICK_S = 0.05
MIN_LEAD_S = 0.15            # never schedule a start sooner than this
NOT_READY = "Link is not ready"


def parse_bpm(row) -> float:
    try:
        v = float(str((row or {}).get("bpm") or "").replace(",", "."))
    except ValueError:
        return 0.0
    return v if 20.0 <= v <= 400.0 else 0.0


class GridSource:
    """Each track's beat grid: exact BPM and a downbeat position (ms).

    Order: the operator's nudge for the track (data_dir/nudges.json: bpm_adjust, shift_ms), on top of
    Traktor's grid from collection.nml (TEMPO BPM and the first CUE_V2 TYPE 4 marker; read-only,
    re-read when the file changes), else the library's BPM tag with beat 1 at the "First downbeat"
    setting."""

    def __init__(self, api, clock=time.monotonic):
        self.api, self.clock = api, clock
        self.by_path: dict[str, tuple[float, float]] = {}   # library path -> (bpm, grid_ms)
        self.status = "Traktor grids: not loaded yet"
        self.source_file = ""
        self._sig = None
        self._checked = 0.0
        self._lock = threading.Lock()
        self.nudges = self._read_nudges()

    # Traktor
    def collection(self) -> str:
        p = str(self.api.settings.get("traktor_collection") or "").strip()
        if p:
            return os.path.expanduser(p)
        found = nml.find_collections()
        return found[0] if found else ""

    def refresh(self, force: bool = False) -> str:
        """Re-read collection.nml when it changed (checked at most once a minute). Background thread."""
        if not self.api.settings.get("use_traktor", True):
            with self._lock:
                self.by_path, self.status = {}, "Traktor grids: off (setting)"
            return self.status
        now = self.clock()
        if not force and now - self._checked < 60:
            return self.status
        self._checked = now
        path = self.collection()
        if not path:
            self.status = "Traktor grids: no collection.nml found (set its path in the plugin settings)"
            return self.status
        if not self.api.allowed_path(path):
            self.status = f"Traktor grids: {path} is outside the folders this plugin may read"
            return self.status
        try:
            st = os.stat(path)
        except OSError as e:
            self.status = f"Traktor grids: cannot read {path} ({e.strerror or e})"
            return self.status
        sig = (path, st.st_mtime, st.st_size)
        if sig == self._sig and not force:
            return self.status
        try:
            with self.api.open_file(path, "rb") as f:
                doc = nml.parse(f, st.st_size, boot_volumes=(str(self.api.settings.get("mac_boot_volume") or "Macintosh HD"),))
            rows = self.api.tracks()
        except Exception as e:                       # a broken or locked file never stops the plugin
            self.status = f"Traktor grids: {type(e).__name__}: {e}"
            return self.status
        m = nml.Matcher(rows)
        out, gridded = {}, 0
        for e in doc["entries"]:
            if not e.get("bpm"):
                continue
            p, _how = m.match(e)
            if p:
                out[p] = (float(e["bpm"]), float(e["grid_ms"]) if e.get("grid_ms") is not None else None)
                gridded += e.get("grid_ms") is not None
        with self._lock:
            self.by_path, self._sig, self.source_file = out, sig, path
            self.status = f"Traktor grids: {gridded} gridded, {len(out)} with BPM, of {len(doc['entries'])} in {os.path.basename(os.path.dirname(path))}"
        return self.status

    def request(self) -> str:
        """Re-read on the next background tick (never on the GUI thread: a collection can be large)."""
        self._checked, self._sig = 0.0, None
        return "Re-reading Traktor's collection…"

    # nudges
    def _nudge_file(self) -> str:
        return os.path.join(self.api.data_dir, "nudges.json")

    def _read_nudges(self) -> dict:
        try:
            with open(self._nudge_file(), encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_nudges(self) -> None:
        tmp = self._nudge_file() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.nudges, f, indent=1, sort_keys=True)
        os.replace(tmp, self._nudge_file())

    def nudge(self, path: str, shift_ms: float = 0.0, bpm_adjust: float = 0.0, reset: bool = False) -> dict:
        n = {} if reset else dict(self.nudges.get(path) or {})
        n["shift_ms"] = round(float(n.get("shift_ms", 0)) + shift_ms, 1)
        n["bpm_adjust"] = round(float(n.get("bpm_adjust", 0)) + bpm_adjust, 3)
        if not n["shift_ms"] and not n["bpm_adjust"]:
            self.nudges.pop(path, None)
        else:
            self.nudges[path] = n
        self._save_nudges()
        return n

    # lookup
    def grid(self, path, row) -> dict:
        """{"bpm", "anchor_ms", "source", "shift_ms", "bpm_adjust"}; bpm 0 when nothing is known."""
        with self._lock:
            t = self.by_path.get(path) if path else None
        n = self.nudges.get(path) or {} if path else {}
        if t:
            bpm, anchor = t[0], (t[1] if t[1] is not None else float(self.api.settings.get("grid_offset_ms") or 0))
            source = "Traktor grid" if t[1] is not None else "Traktor BPM"
        else:
            bpm, anchor, source = parse_bpm(row), float(self.api.settings.get("grid_offset_ms") or 0), "BPM tag"
        if bpm:
            bpm += float(n.get("bpm_adjust", 0))
        if n:
            source += " + nudge"
        return {"bpm": bpm, "anchor_ms": anchor, "source": source,
                "shift_ms": float(n.get("shift_ms", 0)), "bpm_adjust": float(n.get("bpm_adjust", 0))}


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
        self.grids = GridSource(api, clock)
        self.track_path = None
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
            g = self.grids.grid(path, row)
            track_bpm = g["bpm"]
            self.track_path = path
            rate, folded = 1.0, 0.0
            if track_bpm:
                r, f = tm.follow_rate(st.bpm, track_bpm, self.max_change)
                if r is None:
                    self.note = (f"{track_bpm:g} BPM is more than ±{self.max_change * 100:g}% from Link "
                                 f"{st.bpm:.2f}: starts on the bar at its own tempo")
                else:
                    rate, folded = r, f
                    self.note = f"Following: {track_bpm:.3f} BPM ({g['source']}) at {(rate - 1) * 100:+.2f}%"
            else:
                self.note = "No BPM on this track: starts on the bar at its own tempo"
            now = self.clock()
            tl = st.timeline()
            lead = max(MIN_LEAD_S, self.latency_s + 0.05)
            bar = tl.next_bar(st.link_us(now), lead * tm.US)
            at = st.local_s(tl.time_at(bar)) - self.latency_s
            pos = int(position_ms or 0)
            if folded:
                pos = tm.snap_start(pos, folded, self.quantum, g["anchor_ms"]) + int(round(g["shift_ms"]))
                pos = max(0, pos)
            self._safe(lambda: self.api.player.set_rate(rate))
            if self.api.player.pitch_lock_available:
                self._safe(lambda: self.api.player.set_pitch_lock(bool(self.s("keep_pitch", True))))
            self.anchor = {"beat": bar, "pos": pos, "bpm": folded, "track_bpm": track_bpm,
                           "rate": rate, "link_bpm": st.bpm, "at": at, "source": g["source"]}
            self.drift = tm.DriftControl(seek_ms=float(self.s("drift_seek_ms", 150)))
            self.drift.reset(at)                    # quiet while playback settles after the start
            return {"at": at, "position_ms": pos}

    def nudge(self, shift_ms: float = 0.0, bpm_adjust: float = 0.0, reset: bool = False) -> str:
        """Fine-tune the playing (or last started) track, saved for next time. shift_ms > 0 plays the
        track that much further ahead (its beats are heard earlier)."""
        path = self.track_path
        if not path:
            return "Start a track first (the nudge is saved per track)"
        with self._lock:
            old = self.grids.nudges.get(path) or {}
            n = self.grids.nudge(path, shift_ms, bpm_adjust, reset)
            a = self.anchor
            if a and a["bpm"]:
                d_shift = n.get("shift_ms", 0) - float(old.get("shift_ms", 0)) if not reset else -float(old.get("shift_ms", 0))
                d_bpm = n.get("bpm_adjust", 0) - float(old.get("bpm_adjust", 0)) if not reset else -float(old.get("bpm_adjust", 0))
                if d_bpm:                                # the track's tempo changes: so does the rate
                    k = a["bpm"] / a["track_bpm"] if a["track_bpm"] else 1.0
                    st = self.link()
                    beat_now = st.timeline().beat_at(st.link_us(self.clock() + self.latency_s)) if st.ready else a["beat"]
                    a["pos"] = tm.expected_position(a["pos"], a["beat"], beat_now, a["bpm"])
                    a["beat"] = beat_now
                    a["track_bpm"] += d_bpm
                    a["bpm"] = a["track_bpm"] * k
                    a["rate"] = (a["link_bpm"] / a["bpm"]) if a["bpm"] else 1.0
                    self._set_rate(self.drift.target(a["rate"]))
                if d_shift:
                    a["pos"] += d_shift
                    self._safe(lambda: self.api.player.seek(int(max(0, self.api.player.position_ms() + d_shift))))
                self.drift.reset(self.clock())
        bits = []
        if n.get("shift_ms"):
            bits.append(f"{n['shift_ms']:+g} ms")
        if n.get("bpm_adjust"):
            bits.append(f"{n['bpm_adjust']:+g} BPM")
        return "Nudge for this track: " + (", ".join(bits) if bits else "none")

    def on_state(self, snap) -> None:
        if (snap or {}).get("state") in ("paused", "stopped"):
            with self._lock:
                self.anchor = None

    def on_track(self, _path) -> None:
        with self._lock:
            self.anchor = None

    def _tick_loop(self) -> None:
        try:
            self.grids.refresh(force=True)
        except Exception:
            self.api.log.exception("Traktor grid read failed")
        while not self._stop.wait(TICK_S):
            try:
                self.grids.refresh()
            except Exception:
                self.api.log.exception("Traktor grid read failed")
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
                       grid_source=a.get("source", ""),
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
        tb = self.grids.grid((row or {}).get("path"), row)["bpm"]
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
        play += [["Track BPM", f"{r['track_bpm']:.3f} ({r.get('grid_source', '')})"], ["Rate", f"{r['rate']:.4f}"],
                 ["Drift (last second)", "–" if r.get("drift_ms") is None else f"{r['drift_ms']:+.0f} ms"],
                 ["Rate changes", str(r.get("rate_changes", 0))]]
    if r["note"]:
        play.append(["Last start", r["note"]])
    play.append(["Beat grids", f.grids.status])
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

    def nudge_dialog(_paths=None):
        g = f.grids.grid(f.track_path, api.track(f.track_path) if f.track_path else None) if f.track_path else None
        rows = [["Track", os.path.basename(f.track_path or "") or "none started yet"]]
        if g:
            rows += [["Grid", g["source"]], ["BPM", f"{g['bpm']:.3f}" if g["bpm"] else "unknown"],
                     ["Downbeat", f"{g['anchor_ms']:.0f} ms"], ["Nudge", f"{g['shift_ms']:+g} ms, {g['bpm_adjust']:+g} BPM"]]
        api.show_dialog("Ableton Link: nudge this track", sections=[
            {"title": "Playing track", "rows": rows},
            {"title": "How", "text": "Kick late against the other Link apps: Earlier. Kick early: Later. "
                                     "Drifting slowly behind: BPM -0.01 (ahead: +0.01). Saved per track and "
                                     "used every time it starts."}], actions=[
            {"id": "earlier", "label": "Earlier 10 ms", "callback": lambda dlg: f.nudge(shift_ms=10)},
            {"id": "later", "label": "Later 10 ms", "callback": lambda dlg: f.nudge(shift_ms=-10)},
            {"id": "slower", "label": "BPM -0.01", "callback": lambda dlg: f.nudge(bpm_adjust=-0.01)},
            {"id": "faster", "label": "BPM +0.01", "callback": lambda dlg: f.nudge(bpm_adjust=0.01)},
            {"id": "reset", "label": "Reset track", "callback": lambda dlg: f.nudge(reset=True)},
            {"id": "reload", "label": "Re-read Traktor",
             "callback": lambda dlg: f.grids.request()},
        ])
        return "Nudge this track: Earlier/Later shift the beat, BPM ±0.01 fixes a slow drift"

    api.add_menu_item("Ableton Link: nudge this track…", nudge_dialog)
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
