"""Ableton Link timing for the T8Kompanion plugin: pure functions, no I/O, no app imports.

Clocks: "local" is time.monotonic() in seconds; "link" is Link's clock in microseconds as Carabiner
reports it. Carabiner's clock is not guaranteed to be ours, so the plugin estimates the offset
(link_us = local_s * 1e6 + offset_us) from status replies (see ClockSync).

A Link timeline is (bpm, start_us): beat(t) = (t - start_us) * bpm / 60e6. Bars come from Link's
phase for the session quantum, which Carabiner reports with phase-at-time; phase_offset is the local
beat at which a bar starts, modulo the quantum.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

US = 1_000_000.0


@dataclass
class Timeline:
    bpm: float
    start_us: float          # link time of beat 0
    quantum: float = 4.0
    phase_offset: float = 0.0    # local beats: bars start where (beat - phase_offset) % quantum == 0

    def beat_at(self, link_us: float) -> float:
        return (link_us - self.start_us) * self.bpm / (60.0 * US)

    def time_at(self, beat: float) -> float:
        return self.start_us + beat * 60.0 * US / self.bpm

    def phase_at(self, link_us: float) -> float:
        return (self.beat_at(link_us) - self.phase_offset) % self.quantum

    def bar_beat(self, link_us: float) -> float:
        """The beat counted from bar 1 (bar-aligned), so bar = floor(x / quantum) + 1."""
        return self.beat_at(link_us) - self.phase_offset

    def next_bar(self, link_us: float, min_lead_us: float = 0.0) -> float:
        """The beat (local numbering) of the first bar start at or after link_us + min_lead_us."""
        b = self.beat_at(link_us + min_lead_us) - self.phase_offset
        n = math.ceil(b / self.quantum - 1e-9) * self.quantum
        return n + self.phase_offset


def phase_offset_from(timeline: Timeline, link_us: float, link_phase: float) -> float:
    """Carabiner said the phase at link_us is link_phase: where do bars start in our beat numbering?"""
    return (timeline.beat_at(link_us) - link_phase) % timeline.quantum


class ClockSync:
    """Offset between local monotonic seconds and Link microseconds from request/reply pairs: the reply
    to a status sent at local s0 and received at s1 says the Link time "now" (start + beat * 60e6 /
    bpm). The sample with the smallest round trip among the last `window` wins (the NTP rule)."""

    def __init__(self, window: int = 20):
        self.window = window
        self.samples: list[tuple[float, float]] = []     # (rtt_s, offset_us)

    def add(self, sent_s: float, recv_s: float, link_now_us: float) -> None:
        rtt = max(0.0, recv_s - sent_s)
        mid = (sent_s + recv_s) / 2.0
        self.samples.append((rtt, link_now_us - mid * US))
        del self.samples[:-self.window]

    @property
    def ready(self) -> bool:
        return bool(self.samples)

    @property
    def offset_us(self) -> float:
        return min(self.samples)[1] if self.samples else 0.0

    @property
    def rtt_ms(self) -> float:
        return min(self.samples)[0] * 1000.0 if self.samples else 0.0

    def link_us(self, local_s: float) -> float:
        return local_s * US + self.offset_us

    def local_s(self, link_us: float) -> float:
        return (link_us - self.offset_us) / US


# readouts -----------------------------------------------------------------------------------------

def bar_beat_phase(bar_beat: float, quantum: float = 4.0) -> str:
    """Link position as bar.beat.hundredths (1-based bar and beat): 17.3.50."""
    q = max(1, int(round(quantum)))
    b = max(0.0, bar_beat)
    bar = int(b // q) + 1
    within = b - (bar - 1) * q
    beat = int(within) + 1
    hund = int((within - int(within)) * 100)
    if beat > q:                    # float edge: 3.99999 -> next bar
        bar, beat, hund = bar + 1, 1, 0
    return f"{bar}.{beat}.{hund:02d}"


def timecode(seconds: float, fps: float = 25.0) -> str:
    """HH:MM:SS:FF at a whole frame rate (24, 25, 30; non-drop), wrapped at 24 h."""
    f = int(round(fps)) if fps and fps > 0 else 25
    frames = int(max(0.0, seconds) * f + 1e-6) % (86400 * f)
    t, ff = divmod(frames, f)
    return f"{t // 3600:02d}:{t // 60 % 60:02d}:{t % 60:02d}:{ff:02d}"


def beats_to_seconds(beats: float, bpm: float) -> float:
    return beats * 60.0 / bpm if bpm > 0 else 0.0


# following ----------------------------------------------------------------------------------------

def follow_rate(link_bpm: float, track_bpm: float, max_change: float) -> tuple[float | None, float]:
    """The playback rate that brings track_bpm to link_bpm, allowing half or double time (a 87 BPM
    track follows a 174 session at rate 1.0). Returns (rate or None when the nearest fold is further
    than max_change (a fraction, 0.16 = ±16%), the track BPM the rate refers to after folding)."""
    if not (link_bpm and track_bpm) or link_bpm <= 0 or track_bpm <= 0:
        return None, track_bpm
    best = None
    for k in (0.5, 1.0, 2.0):
        r = link_bpm / (track_bpm * k)
        if best is None or abs(r - 1.0) < abs(best[0] - 1.0):
            best = (r, track_bpm * k)
    r, folded = best
    if abs(r - 1.0) > max_change + 1e-9:
        return None, folded
    return r, folded


def snap_start(position_ms: float, track_bpm: float, quantum: float, grid_offset_ms: float) -> int:
    """The track position nearest position_ms that starts a bar of the track's grid. grid_offset_ms is
    any downbeat of the grid (Traktor's grid marker can sit anywhere in the track): bars before it count
    too, so the result is the nearest bar start at or after 0."""
    if track_bpm <= 0:
        return max(0, int(position_ms))
    bar_ms = quantum * 60000.0 / track_bpm
    n = round((position_ms - grid_offset_ms) / bar_ms)
    p = grid_offset_ms + n * bar_ms
    while p < 0:
        p += bar_ms
    return max(0, int(round(p)))


class DriftControl:
    """Keeps a following player on the Link grid without disturbing the audio (1.0.1).

    Every rate change with pitch lock rebuilds the backend's time-stretcher, and position readings
    jitter by several ms (15.6 ms steps on Windows with Python 3.12). 1.0.0 trimmed the rate on every
    50 ms tick and changed it hundreds of times a minute, which was audible. Now:
    - errors (actual - expected track ms, > 0 = ahead) are collected each tick and judged every
      `interval_s` (2 s) by their median, so jitter cancels out;
    - the trim is adjusted step by step from the median error and its speed (ms per second, from
      the previous median), at most ±max_trim, quantised to `step`, and only sent when it changes;
    - while the error is inside `deadband_ms` and hardly moving (`hold_ms_per_s`), the trim is held,
      so a steady drift settles on a constant trim instead of toggling it;
    - a seek needs |median| >= seek_ms in two evaluations in a row (about 4 s), then `cooldown_s` of
      quiet.
    """

    def __init__(self, deadband_ms=25.0, seek_ms=150.0, gain_per_s=0.3, max_trim=0.01, step=0.001,
                 interval_s=2.0, cooldown_s=3.0, min_samples=5, speed_gain=0.5, hold_ms_per_s=5.0):
        # tuned in simulation (Windows-like ±16 ms jitter: no changes in 2 min; ±30 ms: ~4 a minute;
        # a real 0.2-0.3% drift is held within ~15 ms with ~3 changes a minute)
        self.deadband_ms, self.seek_ms, self.gain, self.max_trim = deadband_ms, seek_ms, gain_per_s, max_trim
        self.speed_gain, self.hold = speed_gain, hold_ms_per_s
        self.step, self.interval_s, self.cooldown_s, self.min_samples = step, interval_s, cooldown_s, min_samples
        self.reset()

    def reset(self, now: float | None = None) -> None:
        self.samples: list[float] = []
        self.window_start = now
        self.quiet_until = now + self.cooldown_s if now is not None else None
        self.far = 0
        self.trim = 0.0
        self.last_median = None

    def target(self, base_rate: float) -> float:
        return base_rate * (1.0 + self.trim)

    def step_at(self, now: float, expected_ms: float, actual_ms: float, base_rate: float):
        """Feed one reading. Returns None (nothing to do), ("rate", r) or ("seek", position)."""
        if self.quiet_until is not None and now < self.quiet_until:
            return None
        if self.window_start is None:
            self.window_start = now
        self.samples.append(actual_ms - expected_ms)
        if now - self.window_start < self.interval_s or len(self.samples) < self.min_samples:
            return None
        xs = sorted(self.samples)
        n = len(xs)
        med = xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2.0
        dt = max(1e-3, now - self.window_start)
        speed = 0.0 if self.last_median is None else (med - self.last_median) / dt   # ms per second
        self.samples, self.window_start, self.last_median = [], now, med
        if abs(med) >= self.seek_ms:
            self.far += 1
            if self.far >= 2:
                self.reset(now)
                return "seek", expected_ms
            return None
        self.far = 0
        if abs(med) <= self.deadband_ms and abs(speed) <= self.hold:
            return None                                   # on the grid and steady: hold the trim
        raw = self.trim - (self.gain * med + self.speed_gain * speed) / 1000.0
        raw = max(-self.max_trim, min(self.max_trim, raw))
        new = round(raw / self.step) * self.step
        if abs(new - self.trim) < self.step / 2:
            return None
        self.trim = new
        return "rate", self.target(base_rate)


def expected_position(anchor_pos_ms: float, anchor_beat: float, beat_now: float, track_bpm: float) -> float:
    """Track position after (beat_now - anchor_beat) Link beats, the track running at its own grid."""
    return anchor_pos_ms + (beat_now - anchor_beat) * 60000.0 / track_bpm
