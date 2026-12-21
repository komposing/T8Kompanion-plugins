"""Traktor Set Post Draft: drafts a social post from a finished Traktor recording.

Draft only: nothing is posted anywhere (no network permission). Every Traktor folder and file is
checked with api.allowed_path and opened through api.open_file, so the manifest's filesystem
folders are the only ones read.

History files are read with xml.parsers.expat, which the frozen app bundles (xml.etree is not
bundled). A document with a DOCTYPE or entity declaration is refused, as in the Traktor plugin.
"""
import os
import re
import time
from xml.parsers import expat

STATE = {"seen": {}, "drafted": set(), "last_draft": "", "last_session": None}


def _s(api):
    return api.settings


def _expand(p):
    return os.path.expanduser(str(p or ""))


def _exts(api):
    raw = str(_s(api).get("extensions", ".wav,.mp3,.flac,.aiff"))
    return tuple(e.strip().lower() for e in raw.split(",") if e.strip())


def _listdir(api, folder):
    """Names in folder, or [] when it is missing or outside the plugin's filesystem folders."""
    if not folder or not api.allowed_path(folder):
        if folder:
            api.log.warning("folder outside the plugin's filesystem permission: %s", folder)
        return []
    try:
        return os.listdir(folder)
    except OSError:
        return []


def _ni_roots():
    home = os.path.expanduser("~")
    return [os.path.join(home, "Documents", "Native Instruments"),
            os.path.join(home, "OneDrive", "Documents", "Native Instruments")]


def _version_key(name):
    return tuple(int(x) for x in re.findall(r"\d+", name))


def _history_folder(api):
    """The setting, or the newest <Native Instruments>/Traktor */History folder."""
    configured = _expand(_s(api).get("history_folder"))
    if configured:
        return configured
    found = []
    for root in _ni_roots():
        for name in _listdir(api, root):
            d = os.path.join(root, name, "History")
            if name.lower().startswith("traktor") and os.path.isdir(d):
                found.append((_version_key(name), d))
    return max(found)[1] if found else ""


def _recordings(api):
    folder = _expand(_s(api).get("recordings_folder"))
    out = []
    for name in _listdir(api, folder):
        if name.lower().endswith(_exts(api)):
            full = os.path.join(folder, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            out.append((full, st.st_size, st.st_mtime))
    return out


class _Refused(Exception):
    pass


def _refuse(*_a):
    raise _Refused("DTD or entity declarations are not allowed")


def parse_history(data):
    """Tolerant read of a Traktor history .nml (bytes): list of (artist, title) in play order.

    Play order comes from the history playlist (ENTRY > PRIMARYKEY KEY=...), mapped to the
    COLLECTION entries by their LOCATION (VOLUME + DIR + FILE, Traktor's track key); without a
    playlist, the collection's order is used. Unreadable or refused input gives []."""
    by_key, in_order, keys = {}, [], []
    state = {"in_coll": False, "entry": None}

    def start(name, attrs):
        if name == "COLLECTION":
            state["in_coll"] = True
        elif name == "ENTRY" and state["in_coll"]:
            state["entry"] = {"artist": (attrs.get("ARTIST") or "").strip(),
                              "title": (attrs.get("TITLE") or "").strip(), "key": ""}
        elif name == "LOCATION" and state["entry"] is not None:
            state["entry"]["key"] = (attrs.get("VOLUME") or "") + (attrs.get("DIR") or "") + (attrs.get("FILE") or "")
        elif name == "PRIMARYKEY":
            keys.append(attrs.get("KEY") or "")

    def end(name):
        if name == "COLLECTION":
            state["in_coll"] = False
        elif name == "ENTRY" and state["entry"] is not None:
            e, state["entry"] = state["entry"], None
            if e["artist"] or e["title"]:
                pair = (e["artist"], e["title"])
                in_order.append(pair)
                if e["key"]:
                    by_key[e["key"]] = pair

    p = expat.ParserCreate()
    p.StartDoctypeDeclHandler = _refuse
    p.EntityDeclHandler = _refuse
    p.UnparsedEntityDeclHandler = _refuse
    p.ExternalEntityRefHandler = _refuse
    p.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    p.StartElementHandler = start
    p.EndElementHandler = end
    try:
        p.Parse(data, True)
    except (expat.ExpatError, _Refused, ValueError):
        return []
    played = [by_key[k] for k in keys if k in by_key]
    return played or in_order


def _history_entries(api, path):
    if not api.allowed_path(path):
        return []
    try:
        with api.open_file(path, "rb") as fh:
            return parse_history(fh.read())
    except OSError:
        return []


def _find_history(api, end_ts):
    folder = _history_folder(api)
    window = int(_s(api).get("match_window_minutes", 30)) * 60
    best = None
    for name in _listdir(api, folder):
        if not name.lower().endswith(".nml"):
            continue
        full = os.path.join(folder, name)
        try:
            dist = abs(os.stat(full).st_mtime - end_ts)
        except OSError:
            continue
        if dist <= window and (best is None or dist < best[0]):
            best = (dist, full)
    return best[1] if best else None


def _phrases(api):
    out = {}
    for pair in str(_s(api).get("genre_phrases", "")).split(","):
        if "=" in pair:
            k, v = pair.split("=", 1)
            out[k.strip().lower()] = v.strip()
    return out


def _lookup(api, artist, title):
    """Find a library row by artist + title (read_library)."""
    try:
        rows = api.tracks(text=title)
    except Exception:
        return None
    a, t = artist.lower(), title.lower()
    for r in rows:
        if (r.get("artist") or "").lower() == a and (r.get("title") or "").lower() == t:
            return r
    return None


def _clean(text):
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _flavour(api, row):
    if not row:
        return ""
    genre = _clean(row.get("genre"))
    comment = _clean(row.get("comment_text"))
    phrase = _phrases(api).get(genre.lower(), genre)
    bits = [b for b in (phrase, comment) if b]
    return " - ".join(bits)


def build_draft(api, pairs, session_name):
    limit = int(_s(api).get("max_tracks_in_post", 8))
    lines = []
    for artist, title in pairs[:limit]:
        row = _lookup(api, artist, title)
        label = (artist + " - " + title).strip(" -")
        flavour = _flavour(api, row)
        lines.append("- " + label + ((" (" + flavour + ")") if flavour else ""))
    more = len(pairs) - limit
    head = "Fresh set in the bag: " + session_name + "."
    body = "\n".join(lines)
    tail = ("\n...and " + str(more) + " more.") if more > 0 else ""
    tags = str(_s(api).get("hashtags", "")).strip()
    return head + "\n\nA few of the tracks:\n" + body + tail + ("\n\n" + tags if tags else "")


def draft_for_recording(api, rec_path, end_ts):
    hist = _find_history(api, end_ts)
    if not hist:
        return None, "No history file within the match window for " + os.path.basename(rec_path)
    pairs = _history_entries(api, hist)
    if not pairs:
        return None, "History file had no readable tracks: " + os.path.basename(hist)
    name = os.path.splitext(os.path.basename(rec_path))[0]
    return build_draft(api, pairs, name), ""


def _show(api, title, text):
    api.show_dialog(title, text=text, actions=[
        {"id": "close", "label": "Close", "callback": lambda dlg: dlg.close()}])


def _save(api, name, text):
    try:
        out = os.path.join(api.data_dir, re.sub(r"[^A-Za-z0-9._-]+", "_", name) + ".txt")
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(text)
    except OSError as exc:
        api.log.warning("could not save draft: %s", exc)


def _deliver(api, full, mtime):
    """Draft one recording, save and show it. Returns (drafted?, reason)."""
    STATE["drafted"].add(full)
    text, why = draft_for_recording(api, full, mtime)
    if not text:
        api.log.info("no draft for %s: %s", full, why)
        return False, why
    STATE["last_draft"] = text
    STATE["last_session"] = full
    _save(api, os.path.basename(full), text)
    _show(api, "Post draft: " + os.path.basename(full), text)
    return True, ""


def check_once(api, now=None):
    """One pass for "Check recordings now": draft the newest finished recording (unchanged for
    settle_seconds by its modification time) that has no draft yet."""
    now = time.time() if now is None else now
    settle = int(_s(api).get("settle_seconds", 60))
    done = [r for r in _recordings(api) if now - r[2] >= settle and r[0] not in STATE["drafted"]]
    if not done:
        return {"drafts": 0, "message": "No finished recording without a draft"}
    full, _size, mtime = max(done, key=lambda r: r[2])
    ok, why = _deliver(api, full, mtime)
    return {"drafts": 1 if ok else 0, "message": "Draft ready" if ok else why}


def watch(progress, cancel):
    """Background job: recordings already in the folder when the job starts are left alone;
    a new or growing one is drafted once it has stayed the same size for settle_seconds."""
    api = _API[0]
    poll = max(5, int(_s(api).get("poll_seconds", 20)))
    settle = int(_s(api).get("settle_seconds", 60))
    now = time.time()
    for full, size, mtime in _recordings(api):
        STATE["seen"].setdefault(full, (size, now))
        if now - mtime >= settle:
            STATE["drafted"].add(full)
    found = 0
    while not cancel.is_set():
        now = time.time()
        recs = _recordings(api)
        progress(0, "Watching " + str(len(recs)) + " recording(s)")
        for full, size, mtime in recs:
            prev = STATE["seen"].get(full)
            if prev is None or prev[0] != size:
                STATE["seen"][full] = (size, now)
                continue
            if now - prev[1] >= settle and full not in STATE["drafted"]:
                if _deliver(api, full, mtime)[0]:
                    found += 1
        cancel.wait(poll)
    return {"drafts": found}


def _on_done(result):
    if _API[0]:
        _API[0].log.info("traktor_post_draft job ended: %s", result)


def _menu_last(api):
    def run():
        recs = sorted(_recordings(api), key=lambda r: r[2], reverse=True)
        if STATE["last_draft"] and (not recs or recs[0][0] == STATE["last_session"]):
            _show(api, "Last post draft", STATE["last_draft"])
            return "Showing the last draft"
        if not recs:
            return "No recordings found in the recordings folder"
        full, _size, mtime = recs[0]
        ok, why = _deliver(api, full, mtime)
        return "Draft ready" if ok else why
    return run


def _menu_check(api):
    def run():
        api.start_job("Check recordings", lambda p, c: check_once(api), done=_on_done)
        return "Checking recordings..."
    return run


def _row_action(api):
    def run(paths):
        pairs = []
        for p in paths:
            row = api.track(p)
            if row and (row.get("artist") or row.get("title")):
                pairs.append((row.get("artist") or "", row.get("title") or ""))
        if not pairs:
            return "No tracks with artist/title in the selection"
        text = build_draft(api, pairs, "selected tracks")
        _show(api, "Post draft: selection", text)
        return "Draft ready for " + str(len(pairs)) + " track(s)"
    return run


_API = [None]


def register(api):
    _API[0] = api
    api.add_menu_item("Draft post from last session", _menu_last(api))
    api.add_menu_item("Check recordings now", _menu_check(api))
    api.add_row_action("draft_selection", "Draft post from selection", _row_action(api))
    api.register_job("watch", "Watch Traktor recordings", watch,
                     summary="Poll the recordings folder; when a new recording is finished, draft a post "
                             "from its session (draft only, nothing is posted).",
                     needs=("read_library", "filesystem"), done=_on_done)


def unregister(api):
    STATE["seen"].clear()
    _API[0] = None
