# Traktor Settings Backup (plugins API 2, app 0.10.0+)

Backs up Traktor's settings and controller mapping files (`.tsi`) and your custom S8 QML files into the plugin's data folder. It only reads Traktor's files and never changes them. No library, tag or network access.

## What it saves (in the plugin data folder)
- `midi_devices.json`: an append-only list of mapping files, with time, SHA-256, source and copy. A file is added when first seen and again whenever its content changes. Entries are never removed.
- `midi/`: a copy of each listed version (`<sha8>__<name>.tsi`).
- `qml/<timestamp>/`: copies of QML files that changed since the last backup.
- `qml_index.json`: the last known hash per QML file.

## Folders it may read
`~/Documents/Native Instruments`, `~/OneDrive/Documents/Native Instruments`, and Traktor's program folder: `C:/Program Files/Native Instruments` (Windows) or `/Applications/Native Instruments` (macOS). Files matched by the glob settings outside these folders are skipped and counted in the result.

## Settings
Leave the globs empty for the defaults: mappings in `Documents/Native Instruments/Traktor */Settings/*.tsi`; QML in `Traktor Pro */Resources64/qml` (Windows) or `Traktor*.app/Contents/Resources/qml` (macOS). Several patterns can be separated by `;`.

## Run
Plugins > Traktor Settings Backup > **Back up Traktor settings now**, the row menu's **Back up Traktor settings**, and (optionally) an automatic check after library scans, at most once per `min_interval_min`.

## Known limits
Backups are never pruned. Traktor Settings.tsi changes often, so it gets a new copy each time it changed between checks.
