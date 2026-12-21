"""Example v2 plugin (0.11.0): the v1 example's "Export selection to CSV" through the v2 API. It is the
second example in the community marketplace seed. Reference: docs/plugins.md."""
import csv
import os

COLS = ["path", "artist", "title", "genre", "score", "comment_text", "audio_md5", "tag_md5"]


def export_csv(api, paths):
    rows = [r for r in (api.track(p) for p in paths) if r]
    out = os.path.join(api.data_dir, "selection.csv")
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(COLS)
        for r in rows:
            w.writerow([r.get(c, "") for c in COLS])
    return f"Exported {len(rows)} row(s) to {out}"


def register(api):
    api.add_row_action("export_csv", "Export selection to CSV", lambda paths: export_csv(api, paths),
                       enabled=lambda paths: True if paths else "select tracks")
