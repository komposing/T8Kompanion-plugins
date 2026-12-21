# T8Kompanion community plugins

The plugin index for the **Marketplace** page of T8Kompanion Tagger (app 0.11.0 and later). The app reads
`index.json` and its detached ed25519 signature `index.json.sig` from this **public** repository,
read-only, over HTTPS (`https://raw.githubusercontent.com/komposing/T8Kompanion-plugins/main/index.json`),
and installs a plugin only when:

1. the signature verifies against a key the user trusts (`marketplace.trusted_keys` in the app),
2. the version is **reviewed** (`reviewed: true`, reviewer, date),
3. every file matches the sha256 and size pinned in `index.json`.

Installed plugins start **switched off**; they run only after the user switches them on in
Settings → Plugins, having seen the permissions they ask for.

## Layout

```
index.json                       t8k.plugin_index/1 (schema/plugin_index.v1.schema.json); built by the operator
index.json.sig                   ed25519 signature of index.json (operator only; not in this seed)
plugins/<id>/listing.json        author, homepage, tags, per version: min_app_version, changelog
plugins/<id>/<version>/          exactly the files that get installed (plugin.json and code)
plugins/<id>/_tests/             optional tests, run by CI, never installed (folders starting with _ are skipped)
schema/                          copy of contracts/plugin_index.v1.schema.json from T8Kompanion
tools/check_index.py             the CI check (schema, pinned sha256, folder rules)
```

`.gitattributes` turns off line-ending conversion: files are pinned byte for byte.

**Ableton Link** 1.0.0 (`ableton-link`, plugins API 2.2, app 0.13.0+) follows a Link session through
Carabiner. Its version asks for `control_player`, a permission apps before 0.13.0 don't know: they
refuse the whole index if it lists it, so rebuild the index with it only once every machine runs 0.13.0.

Seed plugins: **Traktor Pro** 1.1.0 (`traktor`), **Example plugin (v2)** 1.0.0 (`t8k-example-v2`) and
**Export selection to CSV (example)** 1.0.0 (`t8k-example-csv`). They are listed unreviewed until the
operator reviews them, and the index is unsigned until the operator signs it, so the app shows them but
does not install them yet.

## Adding a plugin

See [CONTRIBUTING.md](CONTRIBUTING.md). In short: add `plugins/<id>/listing.json` and
`plugins/<id>/<version>/`, open a pull request, do not touch `index.json` or `index.json.sig`.

## Review and sign (operator)

From a T8Kompanion checkout (`scripts/t8k_plugin_index.py`, needs its `requirements.txt`), with this
repository checked out beside it:

```
# once: the signing key, OUTSIDE any repository; the public key goes into each app's trusted keys
python scripts/t8k_plugin_index.py keygen --out ~/.t8k/marketplace_ed25519.pem

# each release, after merging plugin pull requests
python scripts/t8k_plugin_index.py build  --root ../T8Kompanion-plugins
python scripts/t8k_plugin_index.py review --root ../T8Kompanion-plugins <id> <version> --reviewer "<name>"
python scripts/t8k_plugin_index.py sign   --root ../T8Kompanion-plugins --key ~/.t8k/marketplace_ed25519.pem
python scripts/t8k_plugin_index.py verify --root ../T8Kompanion-plugins --trusted ed25519:<public key>
git add -A && git commit -m "Index: <what changed>" && git push
```

`build` keeps a review only while a version's files stay byte-identical. Sign again after every `build`
or `review`. Never commit the private key. Full flow: T8Kompanion `docs/marketplace.md`.
