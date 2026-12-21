# Contributing a plugin

1. Write a T8Kompanion **v2 plugin** (T8Kompanion `docs/plugins.md`): a folder with `plugin.json`
   (contract `plugin_manifest.v1`) and its entry module defining `register(api)`. Ask only for the
   permissions you use (`read_library`, `write_tags`, `network`, `filesystem`): users see them before
   install, and an update that asks for more is switched off until they agree again.
2. Fork this repository and add:
   - `plugins/<id>/listing.json`

     ```json
     {"author": "Your name", "homepage": "https://…", "tags": ["dj", "export"],
      "versions": {"1.0.0": {"min_app_version": "0.10.0", "changelog": "1.0.0: first release"}}}
     ```

   - `plugins/<id>/<version>/` with exactly the files to install. `plugin.json`'s `id` and `version`
     must equal the folder names. No `__pycache__`, no compiled files, no secrets, no binaries you
     cannot show the source of.
3. Open a pull request. **Do not edit `index.json` or `index.json.sig`.** The check reports your new
   version as *pending*; that is expected.
4. The operator reviews the code (what it reads, writes and sends), rebuilds `index.json` (every file
   pinned by sha256), marks the version reviewed, signs the index and merges.
5. A published version folder never changes. To fix something, add a new version folder and a
   changelog line in `listing.json`.

Put a `LICENSE` file in your plugin's version folder so users know the terms of your code.
