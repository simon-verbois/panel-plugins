# Panel plugins

Plugin repository for [Panel](https://github.com/simon-verbois/panel). Add it from **System → Marketplace → Repositories** with:

```
https://github.com/simon-verbois/panel-plugins
```

## Plugins

The content sources of Panel. Only download content you are allowed to acquire.

| Id | Source |
|---|---|
| `atsumaru_source` | Atsumaru |
| `localimport_source` | Local import folder |
| `mangadex_source` | MangaDex chapters |
| `mangadot_source` | MangaDot public chapters and standalone volumes |
| `mangadraft_source` | MangaDraft public chapters |
| `mangafire_source` | MangaFire public reader |
| `ono_source` | ONO public chapters |
| `opds_source` | OPDS 1.2 and 2.0 catalogues |
| `prowlarr_source` | Prowlarr torrent indexers, downloading with qBittorrent, Transmission, Deluge 2 or rTorrent |
| `sushiscan_source` | SushiScan public reader |
| `toonkotsu_source` | Toonkotsu public reader |
| `webtoon_source` | WEBTOON public chapters |

The web readers need Panel 2026.52.100 or later, and a FlareSolverr instance for the sites that check their visitors. OPDS, Prowlarr and local import keep their existing transports.

## Layout

```
repository.json            name, description and public URL of the repository
index.json                 generated at each release; the file Panel reads
CHANGELOG.md
plugins/
  <id>/                    one folder per plugin, named after its id
    pyproject.toml
    descriptions.toml      optional Marketplace descriptions by language
    README.md
    src/panel_<id>/__init__.py
    tests/                 optional, no network access (use respx)
```

## Add a plugin

`plugins/<id>/pyproject.toml`:

```toml
[project]
name = "panel-<id>"
version = "1.0.0"                      # same as manifest.version
description = "One sentence."
authors = [{ name = "You" }]
dependencies = []                      # never "panel": the host provides it

[project.entry-points."panel.plugins"]
<id> = "panel_<id>:MyPlugin"           # one plugin per folder

[tool.panel]
name = "My plugin"
capabilities = ["source"]
api_versions = [1]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/panel_<id>"]
```

The class is written against `panel.sdk` only, and sends HTTP requests through `self.ctx.http`. What to do and what
each category must implement: [Writing a Panel plugin](docs/WRITING_PLUGINS.md).

Add a `descriptions.toml` file in the plugin's folder to translate its Marketplace description.
Panel uses the current interface language and falls back to the index's default description.
The generator takes that default from `en` if present, or from `[project].description` in `pyproject.toml`.

```toml
en = "Searches and downloads books from a catalogue."
fr = "Recherche et télécharge des livres depuis un catalogue."
```

Do not edit `index.json` by hand. A modified plugin must get a new version, otherwise the release is refused.

## Create your own repository

Any HTTP location serving an `index.json` works:

```json
{
  "schema": 1,
  "name": "My repository",
  "plugins": [
    {
      "id": "my-source", "name": "My source", "version": "1.0.0", "description": "Searches a catalogue.",
      "descriptions": { "fr": "Recherche dans un catalogue." },
      "capabilities": ["source"], "api_versions": [1],
      "install": "https://example.org/my-source-1.0.0-py3-none-any.whl"
    }
  ]
}
```

`install` is a wheel URL, a source archive URL (with `#subdirectory=…` if needed) or a pip requirement.

## Checks and releases

```bash
scripts/check.sh                       # needs Docker and Panel's sources (../panel or PANEL_SOURCE)
```

Releases use `YYYY.W.N` tags.
