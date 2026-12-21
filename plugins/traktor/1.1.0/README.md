# Traktor Pro plugin (`traktor`, plugins v2, 1.1.0)

1.1.0 (app 0.10.0, plugins API 2.1): typed search fields (`tk_bpm>=120`, `tk_bpm:120..130`,
`tk_played:last:30d`, `tk_key:8A`), Show Traktor info in the app's own dialog, the Traktor columns
redraw after a reload, playlists are ordered (a **#** column), and the reload is a declared job the
in-app agent can start or cancel. On an app before 0.10.0 it behaves as 1.0.0.

Shows what Traktor Pro knows about your tracks inside T8Kompanion Tagger: playlists, history, BPM, key,
rating, play count, last played and cue points. **Read-only**: it never writes to a Traktor file, and it
does not edit tags (`write_tags` is false).

## Install

Copy this folder (`plugins/traktor/`, with `plugin.json`, `plugin.py` and `nml.py`) into the app's plugin
folder (Windows `%APPDATA%\T8KTagger\plugins\traktor\`, Linux `~/.config/T8KTagger/plugins/traktor/`) or
add its parent folder to `plugins_v2.dirs`. Then switch it on in **Settings → Plugins** after checking
its permissions. The frozen builds (0.9.0 and later) bundle this plugin, switched off until you enable it.

Permissions: `read_library` (to match Traktor tracks to library tracks), `filesystem` (the folders
below), no `network`, no `write_tags`.

| Folder the plugin may read | Why |
|---|---|
| `~/Documents/Native Instruments` | Traktor's own folders (Windows `%USERPROFILE%\Documents\…`, macOS `~/Documents/…`) |
| `~/OneDrive/Documents/Native Instruments` | Windows with Documents redirected to OneDrive |
| `~/Music` | exported playlist `.nml` files you keep with your music |

A file elsewhere is refused (the API enforces the manifest's folders); copy it into one of these.

## Where the collection is found

Empty **collection.nml** setting: the newest `Documents/Native Instruments/Traktor <version>/collection.nml`
(highest version number in the folder name; ties by the newest file). Windows:
`%USERPROFILE%\Documents\Native Instruments\Traktor 3.11.1\collection.nml`; macOS:
`~/Documents/Native Instruments/Traktor 3.11.1/collection.nml`.

Settings (**Settings → Plugins → Traktor Pro**, stored in `plugins_v2.settings.traktor`):

| Setting | Default | |
|---|---|---|
| `collection` | empty (newest, as above) | path of `collection.nml` |
| `extra_nml` | empty | exported playlist `.nml` files, separated by `;` |
| `include_history` | on | history playlists of the collection and the `History` folder's session files |
| `history_limit` | 100 | newest History files read |
| `mac_boot_volume` | `Macintosh HD` | volume name Traktor writes for the macOS start-up disk (its tracks are under `/`) |
| `auto_reload` | on | reload when an NML file's modification time or size changes |

## What it adds

| Where | What |
|---|---|
| Tools → Plugins → Data sources → **Traktor playlists** | the whole collection, every playlist (named `Folder / Sub / Playlist`, nested folders kept), exported playlists (`Exported / <file> / …`) and history sessions (`History / …`). **Show in track list** filters the table to one of them; playlists, exported playlists and history sessions are *ordered* (API 2.1): the table shows their **#** and sorts by it (**↺ Playlist order** sorts by it again after you sort by another column). Each reference carries `meta.position` (Traktor's order) and `meta.traktor_key`; the collection's `meta` has its folder path, entry and matched counts, and history sessions the plays (deck, date, start time) |
| Columns | **Traktor BPM**, **Key (Camelot)**, **Rating** (★), **Play count**, **Last played**, **Cues** (cue points without grid markers, and hot cues). Numbers are padded so the text sort orders them |
| Filter bar | **In a Traktor playlist** (a collection or exported playlist; history does not count) |
| Search | `tk_rating:` `tk_plays:` `tk_played:` `tk_key:` `tk_bpm:` `tk_playlist:` (below) |
| Row menu → Plugins | **Show Traktor info** (the app's dialog with every field and the numbered playlists the track is in, and **Reload collection**), **Reload Traktor collection** (also under Tools → Plugins) |
| Status bar | the background job *Traktor collection* (progress, **Cancel jobs**); after it the Traktor columns redraw |
| In-app agent | functions `plugin.traktor.job_reload` (*Start: Traktor collection*) and `plugin.traktor.job_reload_cancel`: risk plugin, confirmed twice (offered while the plugin is enabled; it needs `read_library` and `filesystem`, which the manifest grants) |

Search fields (API 2.1, app 0.10.0) are typed:

| Field | Type | Queries |
|---|---|---|
| `tk_bpm` | number | `tk_bpm>=120`, `tk_bpm:120..130`, `tk_bpm:120-130`, `tk_bpm<100`, `-tk_bpm>0` (no BPM) |
| `tk_rating` | number (0–5 stars; 0 = unrated) | `tk_rating>=4`, `tk_rating:4`, `tk_rating:0`; words: `tk_rating:unrated`, `tk_rating:4/5` |
| `tk_plays` | number | `tk_plays>=10`, `tk_plays:0`, `tk_plays:5..20`; words: `tk_plays:never`, `tk_plays:played` |
| `tk_played` | date (last played) | `tk_played:2026-12`, `tk_played:2026`, `tk_played>=2026-11-01`, `tk_played:2026-01..2026-03`, `tk_played:last:30d`; word: `tk_played:never` |
| `tk_key` | enum (Camelot `1A`…`12B`) | `tk_key:8A`, `tk_key:8A,9A`; words (substring of `[8A] [1m] Am A minor`): `tk_key:[1m]`, `tk_key:"A minor"`, `tk_key:Am` |
| `tk_playlist` | text | `tk_playlist:friday` (in a playlist whose `Folder / Name` contains the text) |

**Deprecated (still read):** the 1.0.0 token forms with the operator after the colon — `tk_bpm:>=120
tk_bpm:<=130`, `tk_rating:>=4`, `tk_plays:>=10` — mean the same as `tk_bpm>=120` etc. (no 40–250 / 200
limits any more), and `tk_key:[8A]` still finds the exact key. On an app before 0.10.0 (API 2.0) the
plugin registers the 1.0.0 text tokens instead, where only those forms work.

## How tracks are matched

1. **Path**: LOCATION (`VOLUME`, `DIR` with Traktor's `/:` separators, `FILE`) becomes an absolute path
   (`C:` volumes give `C:\…`; the macOS boot volume gives `/…`; other volumes `/Volumes/<name>/…`) and is
   compared normalised: Unicode NFC, `/` separators, case-insensitive, and with or without a leading
   `/Volumes/<name>`. An exact path claims a library file before any fallback.
2. **File name + size**: Traktor's `FILESIZE` (KiB) within 1 KiB of the file's size, only if one file fits.
3. **File name + duration**: `PLAYTIME_FLOAT` within 1.5 s of the file's duration, only if one file fits.

Traktor keeps no audio hash in the NML (its `AUDIO_ID` is a fingerprint the app does not compute), so
`audio_md5` matching is not possible. Unmatched tracks are counted (Show Traktor info, the integration
summary) and stay unresolved in the data source.

## Loading, cache, reload

The first load starts as a background job when the plugin is switched on. NML files are read with a
streaming expat parser (no tree in memory); a file with a DOCTYPE or entity declarations is refused
(protection against XML bombs and external entities), and a malformed file is reported, not loaded.
Parsed results are cached in the plugin's data folder (`plugin_data/traktor/nml-cache/`) by path,
modification time and size, so an unchanged collection loads at once. With `auto_reload` the files are
checked on every central pull (the `pulled` event, i.e. the pull interval) and at most every 30 s while
the columns, filters or data source are used; a change starts the job again.

## For the in-app agent

`integration()` in `plugin.py` returns `{"source": "traktor", "facts": "<JSON>"}` — the shape of
`context.integration` in `contracts/t8k_agent.v1.schema.json`. The facts are counts only (`state`,
`tracks`, `matched`, `unmatched`, `matched_by`, `playlists`, `exported_playlists`, `history_sessions`,
`tracks_in_playlists`, `nml_version`, `warnings`, `loaded_at`): no paths, names or collection. The plugin
registers it with `api.register_integration(integration)` (plugins API v2, app 0.9.0+); the app sends it to
the in-app agent in the Integration and Diagnose modes. Since 1.1.0 the agent may also propose
reloading (or cancelling a reload of) the collection: the declared job `reload`.

## Tests

`tests/test_traktor_plugin.py` (fixtures in `tests/fixtures/traktor/`): parsing (Windows and macOS
volumes, unicode, missing fields, nested folders, history, exported playlists, a malformed file, an XML
bomb and an external entity), keys, paths, matching, columns, search fields, filter, data source, row
actions, job progress and cancel, mtime reload, cache, permissions, the integration summary, a clean
load / unload in the plugin host, that no Traktor file is ever written, and (1.1.0) the typed fields,
the API 2.0 fallback, the info dialog, the column refresh after a reload, the agent job and the ordered
playlists.
