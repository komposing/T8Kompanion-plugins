"""Example v2 plugin (0.8.0). Copy the folder into <config folder>/plugins/ and enable it in
Settings → Plugins. Reference: docs/plugins.md."""
import os
import time

from t8ktagger import central as cen

_edits = []


def folder_of(row):
    """Column and search field value: the track's folder name (central: the path_rel folder)."""
    p = row.get("path_rel") if cen.is_key(row.get("path", "")) else row.get("path", "")
    return os.path.basename(os.path.dirname(p or "")) if p else ""


def register(api):
    def count(paths):
        rows = [api.track(p) for p in paths]
        mb = sum((r or {}).get("size") or 0 for r in rows) / (1 << 20)
        return f"{len(paths)} track(s), {mb:.1f} MB"

    def local_only(paths):
        if not paths:
            return "select tracks"
        return True if all(not cen.is_key(p) for p in paths) else "local tracks only"

    api.add_row_action("count", "Count and size (example)", count, enabled=local_only)
    api.add_column("folder", "Folder", folder_of)
    api.add_filter("has_comment", "Has comment", lambda row: bool((row.get("comment_text") or "").strip()))
    api.add_search_field("folder", folder_of)

    def playlists():
        n = int(api.settings.get("playlist_size", 2))
        rows = api.tracks(show="local")
        first = [{"path": r["path"], "artist": r["artist"], "title": r["title"]} for r in rows[:n]]
        unscored = [{"audio_md5": r["audio_md5"]} for r in rows if r.get("score") is None]
        missing = [{"artist": "Nobody", "title": "Not here", "meta": {"bpm": 124}}]
        return [{"id": "first", "name": "First tracks", "kind": "playlist", "tracks": first + missing},
                {"id": "unscored", "name": "Unscored", "kind": "playlist", "tracks": unscored}]

    api.add_data_source("playlists", "Example playlists", playlists)

    def job(progress, cancel):
        steps = int(api.settings.get("job_steps", 5))
        for i in range(steps):
            if cancel.is_set():
                return i
            progress(100 * (i + 1) // steps, f"step {i + 1} of {steps}")
            time.sleep(0.01)
        return steps

    api.add_menu_item("Run the example job", lambda: api.start_job("Example job", job) and "Example job started")
    api.on("edited", lambda path, changes: _edits.append((path, dict(changes))))


def unregister(api):
    _edits.clear()
