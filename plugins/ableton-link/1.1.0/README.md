# Ableton Link for T8Kompanion Tagger

Follows an [Ableton Link](https://www.ableton.com/link/) session from the Tagger's player. Needs app
**0.13.0** or later (plugins API 2.2).

## What it does

- **Starts on the bar.** Play, a double-click, the next track and the end of a track all start on the next bar of the Link session. The status bar shows *Starting in 0.82 s*, and pressing Play again cancels.
- **Matches the tempo.** The player's rate is set so the track's BPM (the library's `bpm` tag) matches the session. Half and double time count, so an 87 BPM track follows a 174 session at its own speed. *Keep pitch* holds the key.
- **Stays on the grid.** The drift is judged every 2 seconds from the median of the readings, so clock jitter cancels out. Only a real drift is corrected: with a tiny tempo trim (0.1% steps, at most ±1%) that is then held, or with a seek when the drift stays above *Re-sync by seeking above* for two checks in a row. That's a few changes a minute at most, so the audio stays clean (1.0.1; 1.0.0 trimmed every 50 ms and glitched). The dialog shows the last drift and how many rate changes there were.
- **Tempo changes are followed** while they stay within *Largest tempo change*. Past that, the track goes back to its own tempo and the dialog says why.
- **Tracks with no BPM, or too far off,** still start on the bar, at their own tempo.

## Beat grids (1.1.0)

Following is only as tight as the plugin's knowledge of each track: its exact BPM and where beat 1 is.

1. **Traktor's beat grid.** The plugin reads `collection.nml` (read-only: the newest Traktor folder under Documents/Native Instruments, or the path in its settings). It re-reads the file when Traktor saves it and matches entries to your library by path, else by file name and size. From that it takes the exact BPM (127.998, not "128", which would drift about 30 ms a minute) and the grid marker, so every new track starts with its downbeat on the Link bar.
2. **Your nudge** (Plugins → Ableton Link: nudge this track…) for tracks Traktor hasn't gridded, or to fine-tune by ear:
   - **Earlier / Later 10 ms** moves the beat.
   - **BPM ±0.01** fixes a slow drift.
   - Nudges apply at once while the track plays and are saved for that track (`plugin_data/ableton-link/nudges.json`).
3. **The BPM tag**, with beat 1 at *First downbeat*, as in 1.0.

The dialog shows each track's grid source: Traktor grid, Traktor BPM, BPM tag, or "+ nudge".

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
- `filesystem` (1.1.0): reads Traktor's `collection.nml` under Documents/Native Instruments (also OneDrive's) or ~/Music. It never writes there. Because this permission is new in 1.1.0, updating switches the plugin off until you look at the permissions and switch it on again.

It never writes tags or files.

## Limits

- One steady tempo per track: Traktor's first grid marker and its BPM. Tracks with tempo changes, or several grid markers, follow the first.
- **The first beat of a new track needs app 0.14.1.** Older apps drop the start position while the file is still loading, so the first beat lands late until a catch-up seek a few seconds in.
- How tightly it locks depends on the audio backend's position reports. The drift control smooths them; expect a few milliseconds.
- It follows Link and never leads it: it doesn't change the session tempo, and it doesn't send start/stop.
