# Ableton Link for T8Kompanion Tagger

Follows an [Ableton Link](https://www.ableton.com/link/) session from the Tagger's player. Needs app
**0.13.0** or later (plugins API 2.2).

## What it does

- **Starts on the bar.** Play, a double-click, the next track and the end of a track all start on the next bar of the Link session. The status bar shows *Starting in 0.82 s*, and pressing Play again cancels.
- **Matches the tempo.** The player's rate is set so the track's BPM (the library's `bpm` tag) matches the session. Half and double time count, so an 87 BPM track follows a 174 session at its own speed. *Keep pitch* holds the key.
- **Stays on the grid.** The drift is judged every 2 seconds from the median of the readings, so clock jitter cancels out. Only a real drift is corrected: with a tiny tempo trim (0.1% steps, at most ±1%) that is then held, or with a seek when the drift stays above *Re-sync by seeking above* for two checks in a row. That's a few changes a minute at most, so the audio stays clean (1.0.1; 1.0.0 trimmed every 50 ms and glitched). The dialog shows the last drift and how many rate changes there were.
- **Tempo changes are followed** while they stay within *Largest tempo change*. Past that, the track goes back to its own tempo and the dialog says why.
- **Tracks with no BPM, or too far off,** still start on the bar, at their own tempo.

## Readouts

**In the player bar** (app 0.13.1 or later): a badge next to the time, e.g. `LINK 125.00 · 17.3 · +4.2%` (session tempo, bar.beat, and the rate while following). Green while following, grey with Follow off, amber while it's connecting or lining up with Link. Hover for details; tap for the dialog.

Tools → Plugins → **Ableton Link…** opens a dialog. **Refresh** updates it, and it also has **Follow on/off** and **Reconnect**.

| Readout | Meaning |
|---|---|
| Tempo, Peers | the Link session |
| Position (bar.beat.phase) | Link's timeline, e.g. `17.3.50` (bar 17, beat 3, half way), for the quantum you set |
| Timecode | `HH:MM:SS:FF` at 24, 25 or 30 fps, counted from the bar where the playing track started (otherwise from Link bar 1), at the session tempo. Link carries no SMPTE time: this is derived from the beat timeline |
| Clock round trip | the TCP round trip to Carabiner used to line up the clocks (well under a millisecond locally) |

The **Link rate** column shows how far each track is from the session tempo (`+3.2%`, or `✕` when it is out of range). The **`link_fit`** search field finds tracks that fit: `link_fit<=4` matches tracks within 4%.

## Setup

1. Download **Carabiner** for your system from [its releases](https://github.com/Deep-Symmetry/carabiner/releases) and run it. It listens on 127.0.0.1:17000. Carabiner embeds Ableton's Link library; this plugin doesn't, and it is pure Python.
2. Install this plugin from the Marketplace, look at its permissions, and switch it on in Settings → Plugins.
3. Join the same Link session in Live, Traktor or any other Link app. Set **Beats per bar** to the same quantum (4 in most sets).
4. Raise **Output latency** until the kick lands with the other apps. Bluetooth audio needs a lot more than wired audio.

## Permissions

- `control_player`: starts the player on the bar and sets its rate. Switching the plugin off puts the rate back to 1.0.
- `read_library`: reads each track's BPM.
- `network`: a TCP connection to **127.0.0.1 only**, to Carabiner. Any other host is refused.

It never writes tags or files.

## Limits

- The track's grid is assumed to start at *First downbeat*, the same for every track, and to keep a steady tempo. There is no per-track beat grid yet.
- How tightly it locks depends on the audio backend's position reports. The drift control smooths them; expect a few milliseconds.
- It follows Link and never leads it: it doesn't change the session tempo, and it doesn't send start/stop.
