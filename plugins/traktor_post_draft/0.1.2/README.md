# Traktor Set Post Draft (plugins API 2.1, app 0.10.0+)

Watches Traktor's recording folder. When a recording has not changed for `settle_seconds`, it finds the Traktor history file closest in time, reads the tracks in play order, looks each one up in your library and drafts a short social post, using genre and comment as flavour. **It never posts anything**: it has no network permission. The draft is shown in a dialog and saved as a .txt file in the plugin's data folder.

## Install
Install it from the **Marketplace** page, then switch it on in Settings > Plugins. It reads only `~/Music/Traktor/Recordings` (Traktor's default recordings folder) and inside `~/Documents/Native Instruments` and `~/OneDrive/Documents/Native Instruments`, and reads your library (no tag writes). If Traktor records somewhere else, point `recordings_folder` inside one of those folders. Folders outside them are refused and logged.

## Run
- **Plugins > Traktor Set Post Draft > Draft post from last session**: drafts for the newest recording, or shows the last draft if it is for that recording.
- **Check recordings now**: drafts the newest finished recording that has no draft yet.
- **Row menu > Draft post from selection**: a draft from any selected tracks.
- Background: start the `watch` job (the in-app agent can also propose it; it needs your double confirmation). Recordings already in the folder when the job starts are left alone.

## Settings
`history_folder` empty means the newest `Native Instruments/Traktor */History`. `genre_phrases` maps genre codes to words, e.g. `DG-Mid=mid-tempo grooves`; unmapped codes are used as they are.

## Check before relying on it
The history parser is tolerant but not verified against every Traktor version. Compare the first draft with one real session.
