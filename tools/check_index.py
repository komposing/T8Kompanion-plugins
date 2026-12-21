#!/usr/bin/env python3
"""CI check for the T8Kompanion plugin index (stand-alone: needs only jsonschema).

Fails when:
  - index.json does not validate against schema/plugin_index.v1.schema.json (t8k.plugin_index/1), or an
    id / version is listed twice, or a reviewed version lacks reviewer / reviewed_at;
  - a file listed in index.json is missing or its sha256 / size differ from the file in
    plugins/<id>/<version>/ (published versions never change: add a new version instead);
  - a plugins/<id>/<version>/plugin.json is missing, not JSON, or its id / version differ from the
    folder names, or plugins/<id>/listing.json is missing;
  - index.json.sig exists but is not one line of base64 for 64 bytes.

Version folders not yet in index.json are listed as pending (the operator runs
scripts/t8k_plugin_index.py build, review and sign from a T8Kompanion checkout); that is not a failure,
so authors' pull requests pass. The signature itself is verified by the app and by
`t8k_plugin_index.py verify` with the operator's public key.
"""
import base64
import binascii
import hashlib
import json
import os
import sys

import jsonschema

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP = {"__pycache__", ".DS_Store", "listing.json", ".t8k-marketplace.json"}


def files_of(folder):
    out = []
    for root, dirs, names in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if d not in SKIP and not d.startswith("."))
        for n in sorted(names):
            if n in SKIP or n.endswith((".pyc", ".pyo")) or n.startswith("."):
                continue
            full = os.path.join(root, n)
            with open(full, "rb") as f:
                data = f.read()
            out.append({"path": os.path.relpath(full, folder).replace("\\", "/"),
                        "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)})
    return sorted(out, key=lambda f: f["path"])


def main():
    problems, pending = [], []
    with open(os.path.join(ROOT, "schema", "plugin_index.v1.schema.json"), encoding="utf-8") as f:
        schema = json.load(f)
    with open(os.path.join(ROOT, "index.json"), encoding="utf-8") as f:
        ix = json.load(f)
    for e in jsonschema.Draft202012Validator(schema).iter_errors(ix):
        problems.append(f"index.json: {'/'.join(map(str, e.absolute_path))}: {e.message}")
    indexed = set()
    ids = [p.get("id") for p in ix.get("plugins", [])]
    problems += [f"index.json: plugin {i} listed twice" for i in sorted({i for i in ids if ids.count(i) > 1})]
    for p in ix.get("plugins", []):
        vers = [v.get("version") for v in p.get("versions", [])]
        problems += [f"index.json: {p.get('id')} {v} listed twice" for v in sorted({v for v in vers if vers.count(v) > 1})]
        for v in p.get("versions", []):
            indexed.add((p.get("id"), v.get("version")))
            folder = os.path.join(ROOT, "plugins", str(p.get("id")), str(v.get("version")))
            if not os.path.isdir(folder):
                problems.append(f"{p.get('id')} {v.get('version')}: folder plugins/{p.get('id')}/{v.get('version')} missing")
                continue
            disk = {f["path"]: f for f in files_of(folder)}
            for f in v.get("files", []):
                d = disk.get(f.get("path"))
                if d is None:
                    problems.append(f"{p['id']} {v['version']}: {f.get('path')} listed but missing")
                elif d["sha256"] != f.get("sha256") or d["size"] != f.get("size"):
                    problems.append(f"{p['id']} {v['version']}: {f['path']} sha256/size differ from index.json")
            extra = sorted(set(disk) - {f.get("path") for f in v.get("files", [])})
            if extra:
                problems.append(f"{p['id']} {v['version']}: files not in index.json: {', '.join(extra)}")
    pdir = os.path.join(ROOT, "plugins")
    for pid in sorted(os.listdir(pdir)) if os.path.isdir(pdir) else []:
        if pid.startswith(".") or not os.path.isdir(os.path.join(pdir, pid)):
            continue
        if not os.path.isfile(os.path.join(pdir, pid, "listing.json")):
            problems.append(f"plugins/{pid}: listing.json missing")
        for ver in sorted(os.listdir(os.path.join(pdir, pid))):
            vdir = os.path.join(pdir, pid, ver)
            if not os.path.isdir(vdir) or ver.startswith((".", "_")):
                continue
            try:
                with open(os.path.join(vdir, "plugin.json"), encoding="utf-8") as f:
                    m = json.load(f)
                if m.get("id") != pid or m.get("version") != ver:
                    problems.append(f"plugins/{pid}/{ver}/plugin.json: id/version is {m.get('id')}/{m.get('version')}")
                for k in ("name", "api_version", "entry"):
                    if not isinstance(m.get(k), str) or not m.get(k):
                        problems.append(f"plugins/{pid}/{ver}/plugin.json: {k} missing")
            except (OSError, ValueError) as e:
                problems.append(f"plugins/{pid}/{ver}/plugin.json: {e}")
            if (pid, ver) not in indexed:
                pending.append(f"{pid} {ver}")
    sig = os.path.join(ROOT, "index.json.sig")
    if os.path.isfile(sig):
        try:
            raw = base64.b64decode(open(sig, encoding="ascii").read().strip(), validate=True)
            if len(raw) != 64:
                problems.append("index.json.sig: not a 64-byte ed25519 signature")
        except (ValueError, binascii.Error, UnicodeDecodeError):
            problems.append("index.json.sig: not base64")
    for p in pending:
        print(f"pending (not in index.json yet; operator builds, reviews and signs): {p}")
    reviewed = sum(1 for p in ix.get("plugins", []) for v in p.get("versions", []) if v.get("reviewed"))
    print(f"index.json: {len(ix.get('plugins', []))} plugin(s), {len(indexed)} version(s), {reviewed} reviewed, "
          f"signature file {'present' if os.path.isfile(sig) else 'absent'}")
    for p in problems:
        print(f"::error::{p}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
