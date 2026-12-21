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
    """The track position nearest position_ms that starts a bar of the track's grid (beat 1 at
    grid_offset_ms), never negative and never before the grid's first bar."""
    if track_bpm <= 0:
        return max(0, int(position_ms))
    bar_ms = quantum * 60000.0 / track_bpm
    n = round((position_ms - grid_offset_ms) / bar_ms)
    p = grid_offset_ms + max(0, n) * bar_ms
    return max(0, int(round(p)))


class DriftControl:
    """Keeps a following player on the Link grid. expected_ms is where the track should be (from Link
    beats since the anchor bar, at the folded track BPM); actual_ms is the player's position. A small
    error is trimmed with the rate (proportional, smoothed, ±trim), a large one is a seek."""

    def __init__(self, deadband_ms=8.0, seek_ms=120.0, gain_per_s=0.5, max_trim=0.02, smooth=0.3):
        self.deadband_ms, self.seek_ms = deadband_ms, seek_ms
        self.gain, self.max_trim, self.smooth = gain_per_s, max_trim, smooth
        self.err = 0.0

    def reset(self) -> None:
        self.err = 0.0

    def step(self, expected_ms: float, actual_ms: float, base_rate: float) -> tuple[str, float]:
        """("seek", position) or ("rate", rate)."""
        e = actual_ms - expected_ms               # > 0: ahead
        if abs(e) >= self.seek_ms:
            self.reset()
            return "seek", expected_ms
        self.err = self.smooth * e + (1 - self.smooth) * self.err
        if abs(self.err) <= self.deadband_ms:
            return "rate", base_rate
        trim = max(-self.max_trim, min(self.max_trim, -self.gain * self.err / 1000.0))
        return "rate", base_rate * (1.0 + trim)


def expected_position(anchor_pos_ms: float, anchor_beat: float, beat_now: float, track_bpm: float) -> float:
    """Track position after (beat_now - anchor_beat) Link beats, the track running at its own grid."""
    return anchor_pos_ms + (beat_now - anchor_beat) * 60000.0 / track_bpm
