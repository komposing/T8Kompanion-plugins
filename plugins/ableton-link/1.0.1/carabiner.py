"""A small Carabiner client (https://github.com/Deep-Symmetry/carabiner): Ableton Link over a local
TCP socket, in pure Python. Carabiner embeds Ableton's Link library and must run on the same machine;
it only accepts loopback connections, and so does this client.

Protocol (Carabiner 1.1+): newline-terminated text commands; replies are `type { :key value ... }`
(edn maps) or a bare word for errors (bad-bpm, bad-time, ...). Times are microseconds on Link's clock.
Status updates also arrive unasked when the tempo, peers or transport change.

LinkClient runs one reader thread. Every poll_s it sends `status` (round trip -> clock offset, see
timing.ClockSync) and `phase-at-time` (-> where bars start). Everything it learns is in a LinkState
snapshot, read under a lock from any thread.
"""
from __future__ import annotations

import re
import socket
import threading
import time
from dataclasses import dataclass, field, replace

tm = globals().get("tm")                # plugin.py sets it before loading this file
if tm is None:                          # tests and scripts: plain import from this folder
    import timing as tm                 # type: ignore

LOOPBACK = ("127.0.0.1", "localhost", "::1")
_TOKEN = re.compile(r':([a-z-]+)\s+("(?:[^"\\]|\\.)*"|[^\s}]+)')


def parse_message(line: str) -> tuple[str, dict]:
    """'status { :peers 1 :bpm 120.000000 :start 7374 :beat 597.7 }' -> ("status", {...}).
    Numbers become floats, true/false booleans, "text" strings. An error word -> (word, {})."""
    line = line.strip()
    if not line:
        return "", {}
    head, _, rest = line.partition(" ")
    out: dict = {}
    if rest.startswith("{"):
        for k, v in _TOKEN.findall(rest):
            if v in ("true", "false"):
                out[k] = v == "true"
            elif v.startswith('"'):
                out[k] = v[1:-1]
            else:
                try:
                    out[k] = float(v)
                except ValueError:
                    out[k] = v
    elif rest.startswith('"'):
        out["value"] = rest.strip().strip('"')
    return head, out


@dataclass
class LinkState:
    connected: bool = False
    bpm: float = 0.0
    start_us: float = 0.0
    peers: int = 0
    playing: bool | None = None         # with start/stop sync only
    quantum: float = 4.0
    phase_offset: float | None = None   # None until a phase-at-time reply arrived
    clock_ready: bool = False
    offset_us: float = 0.0
    rtt_ms: float = 0.0
    version: str = ""
    error: str = ""
    updated: float = 0.0                # local monotonic of the last status
    statuses: int = 0
    log: list = field(default_factory=list)

    @property
    def ready(self) -> bool:
        return self.connected and self.bpm > 0 and self.clock_ready and self.phase_offset is not None

    def timeline(self) -> tm.Timeline:
        return tm.Timeline(self.bpm, self.start_us, self.quantum, self.phase_offset or 0.0)

    def link_us(self, local_s: float) -> float:
        return local_s * tm.US + self.offset_us

    def local_s(self, link_us: float) -> float:
        return (link_us - self.offset_us) / tm.US


class LinkClient:
    def __init__(self, host="127.0.0.1", port=17000, quantum=4.0, poll_s=1.0, clock=time.monotonic,
                 on_change=None, connect_timeout=1.0):
        if str(host) not in LOOPBACK:
            raise ValueError("Carabiner only accepts local connections: host must be 127.0.0.1 or localhost")
        self.host, self.port, self.poll_s, self.clock = str(host), int(port), float(poll_s), clock
        self.connect_timeout = connect_timeout
        self.on_change = on_change or (lambda state: None)
        self._lock = threading.Lock()
        self._state = LinkState(quantum=float(quantum))
        self._sync = tm.ClockSync()
        self._sock: socket.socket | None = None
        self._send_lock = threading.Lock()
        self._pending_status: list[float] = []      # local send times of status requests in flight
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # state
    def state(self) -> LinkState:
        with self._lock:
            return replace(self._state, log=list(self._state.log[-20:]))

    def _set(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                setattr(self._state, k, v)
            snap = replace(self._state, log=list(self._state.log[-20:]))
        try:
            self.on_change(snap)
        except Exception:
            pass

    def _note(self, msg: str) -> None:
        with self._lock:
            self._state.log.append(f"{time.strftime('%H:%M:%S')} {msg}")
            del self._state.log[:-50]

    # lifecycle
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self.run, name="carabiner", daemon=True)
        self._thread.start()

    def stop(self, timeout=2.0) -> None:
        self._stop.set()
        s = self._sock
        if s is not None:
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout)

    def run(self, cancel: threading.Event | None = None) -> None:
        """Connect, read and poll until stop() (or cancel is set); reconnects with a back-off."""
        backoff = 0.5
        while not self._stop.is_set() and not (cancel and cancel.is_set()):
            try:
                self._session(cancel)
                backoff = 0.5
            except OSError as e:
                self._set(connected=False, error=f"Carabiner not reachable on {self.host}:{self.port} ({e.strerror or e})")
            if self._stop.wait(backoff) or (cancel and cancel.is_set()):
                break
            backoff = min(backoff * 2, 5.0)
        self._set(connected=False)

    def _session(self, cancel) -> None:
        s = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
        s.settimeout(0.1)
        self._sock = s
        self._sync = tm.ClockSync()
        self._pending_status = []
        self._set(connected=True, error="", clock_ready=False, phase_offset=None)
        self._note("connected")
        buf = b""
        next_poll = 0.0
        try:
            self.send("version")
            while not self._stop.is_set() and not (cancel and cancel.is_set()):
                now = self.clock()
                if now >= next_poll:
                    self.poll()
                    next_poll = now + self.poll_s
                try:
                    chunk = s.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    raise ConnectionResetError(0, "Carabiner closed the connection")
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    self.handle(line.decode("utf-8", "replace"), self.clock())
        finally:
            self._sock = None
            try:
                s.close()
            except OSError:
                pass
            self._note("disconnected")

    # commands
    def send(self, cmd: str) -> bool:
        s = self._sock
        if s is None:
            return False
        with self._send_lock:
            try:
                s.sendall((cmd + "\n").encode("ascii"))
                return True
            except OSError:
                return False

    def poll(self) -> None:
        """A status (clock sample) and, once the clock is known, the phase for the quantum."""
        self._pending_status.append(self.clock())
        del self._pending_status[:-8]
        self.send("status")
        st = self.state()
        if st.clock_ready:
            self.send(f"phase-at-time {int(st.link_us(self.clock()))} {st.quantum:g}")

    def set_bpm(self, bpm: float) -> bool:
        return self.send(f"bpm {float(bpm):.6f}")

    # replies
    def handle(self, line: str, recv_s: float) -> None:
        kind, d = parse_message(line)
        if kind == "status":
            self._status(d, recv_s)
        elif kind == "phase-at-time" and {"when", "phase"} <= set(d):
            st = self.state()
            if st.bpm > 0:
                po = tm.phase_offset_from(st.timeline(), d["when"], d["phase"])
                self._set(phase_offset=po)
        elif kind == "version":
            self._set(version=d.get("value", ""))
        elif kind == "unsupported":                 # Carabiner before 1.1.0
            self._set(version="< 1.1.0")
        elif kind:
            self._note(f"Carabiner: {line.strip()[:80]}")

    def _status(self, d: dict, recv_s: float) -> None:
        bpm, start, beat = d.get("bpm"), d.get("start"), d.get("beat")
        if not isinstance(bpm, float) or not isinstance(start, float) or bpm <= 0:
            return
        kw = {"bpm": bpm, "start_us": start, "peers": int(d.get("peers") or 0), "updated": recv_s,
              "statuses": self.state().statuses + 1}
        if "playing" in d:
            kw["playing"] = bool(d["playing"])
        old = self.state()
        moved = abs(old.start_us - start) > 1 or abs(old.bpm - bpm) > 1e-6
        if self._pending_status and isinstance(beat, float):
            # Replies come in request order. A status pushed unasked while a request is in flight is
            # taken as its reply; on loopback that costs well under a millisecond of offset.
            sent = self._pending_status.pop(0)
            self._sync.add(sent, recv_s, start + beat * 60.0 * tm.US / bpm)
            kw.update(clock_ready=True, offset_us=self._sync.offset_us, rtt_ms=self._sync.rtt_ms)
        self._set(**kw)
        st = self.state()
        if st.clock_ready and (moved or st.phase_offset is None):   # the timeline moved: bars again
            self.send(f"phase-at-time {int(st.link_us(self.clock()))} {st.quantum:g}")
