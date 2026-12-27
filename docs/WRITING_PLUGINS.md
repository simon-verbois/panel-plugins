# Writing a Panel plugin

What to do, step by step, then what each category must implement. The reference for every type and method is the
`panel.sdk` package of Panel (and its `docs/PLUGINS.md`).

- [Where a plugin lives](#where-a-plugin-lives)
- [Common steps](#common-steps)
- [Source](#source) (catalogues and downloads)
- [Metadata](#metadata)
- [Translation](#translation) and [page translation](#page-translation)
- [Reading server](#reading-server)
- [Storage](#storage)
- [File processing](#file-processing)
- [Notification](#notification)
- [Authentication](#authentication)
- [Before releasing](#before-releasing)

## Where a plugin lives

| Kind | Where | Installed |
|---|---|---|
| Content source | `plugins/<id>/` in this repository | From the Marketplace |
| Built into Panel (every other category so far) | `src/panel/plugins/<name>/` in Panel: `plugin.py`, `descriptions.toml`, and an `__init__.py` with `PLUGINS = [MyPlugin]` | Ships with Panel |
| Third party, any category | Its own Python package with a `panel.plugins` entry point | pip requirement, git or wheel URL |

The id is stable for ever (instances and history refer to it) and ends with its role: `_source`, `_metadata`,
`_server`, `_storage`, `_processing`, `_notification`, `_authentication`, `_translation`, `_page_translation`.

## Common steps

### 1. Create the folder

```
plugins/example_source/
  pyproject.toml
  descriptions.toml          en = "..."  fr = "..."  (also de, es, it, pt, nl)
  README.md
  src/panel_example/__init__.py
  tests/test_plugin.py
```

```toml
[project]
name = "panel-example_source"
version = "1.0.0"                      # same as manifest.version
description = "One sentence."
authors = [{ name = "You" }]
dependencies = []                      # never "panel": the host provides it

[project.entry-points."panel.plugins"]
example_source = "panel_example:ExampleSource"     # the key is the folder name

[tool.panel]
name = "Example"
capabilities = ["source"]              # must match the interfaces of the class
api_versions = [1]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"

[tool.hatch.build.targets.wheel]
packages = ["src/panel_example"]
```

Add the plugin to the table of `README.md`.

### 2. Write the class

A plugin is `Plugin` plus one or more capability interfaces.

```python
class Config(PluginConfig):
    api_key: SecretStr = Field(description="Key from your account page")   # encrypted, never sent back
    include_mature: bool = Field(False, description="Include adult works")


class Example(Plugin, SourceProvider):
    manifest = PluginManifest(id="example_source", name="Example", version="1.0.0", description="...",
                              author="You", license="MIT", permissions=(Permission.NETWORK,))
    config_model = Config

    async def setup(self) -> None:          # once per instance
        self.ctx.http.set_rate_limit(2)

    async def test(self) -> TestResult:     # the "Test connection" button: make a real request
        ...

    async def teardown(self) -> None:       # close what setup opened
        ...
```

- `Field(description=...)`, defaults and `Literal` draw the settings form of the plugin's page: nothing to write in the UI.
- Renamed a setting? Override `Config.upgrade(cls, stored)` so that saved instances keep their value.
- `auto_instance = True` creates an instance on its own when the default settings are valid.

### 3. Use what Panel gives (`self.ctx`)

| | |
|---|---|
| `http` | Every request goes through it: retries, rate limit, SDK errors, hidden credentials. |
| `cache` | `get` / `set(key, value, ttl_seconds)` / `delete`, per instance. |
| `data_dir` | The only place to keep files. |
| `logger` | Shown in Activity & Logs. Never log a secret. |
| `emit(event, data)` | Publishes an event, prefixed with the plugin id. |

### 4. Rules that apply to all

- Only import `panel.sdk` (never `panel.core` or `panel.services`).
- Everything is `async`; wrap file and CPU work in `asyncio.to_thread`.
- Report failures with the SDK errors, never an empty result: `ConfigurationError`, `AuthenticationError`,
  `NotFoundError`, `RateLimitError`, `TemporaryError` (retried later), `QuotaExceededError`, `UnsupportedOperation`.
- Treat what a site or a file sends as untrusted: validate URLs, hosts and paths.

## Source

A catalogue Panel searches, follows and downloads from. Only download what you are allowed to acquire.

**Required**

| Method | Returns |
|---|---|
| `search(query, page=1, filters=None)` | `CatalogPage` of `CatalogEntry` |
| `get_work(remote_id)` | `RemoteWork` (the entry and its chapters) |
| `list_chapters(remote_id)` | `list[RemoteChapter]` |

**Fill in `RemoteChapter`**: `remote_id` (stable), `kind` (chapter, volume, one-shot), `number`, `volume`, `language`,
`published_at`, and `downloadable=False` for what is paid, locked or not out yet.

**Optional, by what the site offers**

| Set | Implement | For |
|---|---|---|
| `supports_download = True` | `download(work_id, chapter, dest_dir, progress)` | Imports |
| `supports_browse = True` (default) | `browse(kind, ...)` | Latest and popular shelves |
| | `resolve_url(url)` | Pasting the address of a work |
| | `suggest(query)` | Better matching of library series than a title search |
| `supports_options = True` | `options()`, `series_options()` | Letting the user choose a release |
| `finds_by_title = True` | `set_titles(remote_id, titles)` | Sources that only know titles |
| `image_referer`, `image_hosts` | | Covers on a CDN that blocks hotlinking |
| `external_downloads = True` | | `download` waits for another program (torrent client) |
| `consumes_downloads` (property) | | `download` removes the file from the source |

Also set `media_types` and `languages`.

**The test series.** Give every source one: it is what the "Test series" button of its page downloads, verifies and
deletes.

```python
fixture = SourceFixture(remote_id="...", title="...")
```

Pick a free, public, lasting work with a small first chapter, and run the button before releasing. Leave it out only
when the content depends on the user (a folder, a private server).

**`download`** writes into `dest_dir` (one file, or a folder of page images in reading order), calls
`await progress(done, total)` and returns `DownloadResult(path, format)`. Panel then checks, converts and imports it.

### Which way to fetch

| The site has | Use |
|---|---|
| A documented or public API | `self.ctx.http.get_json(...)`, `ctx.http.stream(...)` for big files |
| HTML pages, maybe behind a browser check | `WebSession(self.ctx).get(url)` from `panel.sdk.web` |
| A public image reader | `public_request` and `download_images(ctx, urls, domains, dest_dir, progress)` from `panel.sdk.reader` |
| Signatures or decryption done by its JavaScript | `JsSandbox(modules)` from `panel.sdk.sandbox`, with `await box.call(value)` |

`WebSession` and `public_request` connect like Chrome and fall back to FlareSolverr when Panel has its address. There is
no browser. `download_images` refuses hosts outside `domains` and anything that is not an image. The sandbox runs without
any permission: requests stay in Python.

### Skeleton

```python
from panel.sdk import (
    CatalogEntry, CatalogPage, DownloadResult, Plugin, PluginManifest, ProgressCallback,
    RemoteChapter, RemoteWork, SourceFixture, SourceProvider, TestResult,
)
from panel.sdk.reader import download_images


class ExampleSource(Plugin, SourceProvider):
    manifest = PluginManifest(id="example_source", name="Example", version="1.0.0")
    supports_download = True
    supports_browse = False
    fixture = SourceFixture(remote_id="1", title="A free work")

    async def setup(self) -> None:
        self.ctx.http.set_rate_limit(2)

    async def test(self) -> TestResult:
        page = await self.search("a")
        return TestResult(ok=True, message=f"{len(page.entries)} works found")

    async def search(self, query, *, page=1, filters=None) -> CatalogPage:
        data = await self.ctx.http.get_json("https://api.example.com/search", params={"q": query, "page": page})
        return CatalogPage(entries=[CatalogEntry(remote_id=str(w["id"]), title=w["title"]) for w in data], page=page)

    async def list_chapters(self, remote_id) -> list[RemoteChapter]:
        data = await self.ctx.http.get_json(f"https://api.example.com/works/{remote_id}/chapters")
        return [RemoteChapter(remote_id=str(c["id"]), number=str(c["number"]), language="en") for c in data]

    async def get_work(self, remote_id) -> RemoteWork:
        work = await self.ctx.http.get_json(f"https://api.example.com/works/{remote_id}")
        return RemoteWork(remote_id=remote_id, title=work["title"], chapters=await self.list_chapters(remote_id))

    async def download(self, work_id, chapter, dest_dir, progress: ProgressCallback) -> DownloadResult:
        urls = await self.ctx.http.get_json(f"https://api.example.com/chapters/{chapter.remote_id}/pages")
        return await download_images(self.ctx, urls, ("example.com",), dest_dir, progress, api=True)
```

## Metadata

**Required**: `search(MetadataQuery)` returning `MetadataCandidate`s, and `fetch(external_id, language=None)` returning a
`MetadataRecord`.

- Set `media_types`, `scopes` (`series`, `book`), `subject` (`work` or `author`) and `provided_fields`.
- `search` stays light: Panel scores the candidates itself (titles, author, year, ISBN).
- `fetch`: `series` for the work, `books` by volume or chapter number, `cross_ids` for other providers' ids.
  `score` from 0 to 100, `status` as `PublicationStatus`, HTML cleaned with `panel.sdk.utils.clean_description`.
- Words that depend on the language come from `panel.sdk.vocabulary`.

**Optional**, each with its `supports_...` flag: `index` (Discover), `editions`, `volume_chapters`, `characters`,
`supports_search_titles`. Without a flag: `lookup_isbn`, `parse_url`, `most_followed`.

## Translation

**Required**: `translate(texts, target_language, source_language=None)` returning one string per input, in order.

- Set `max_chars_per_request`; Panel splits the batches.
- `supported_languages()` is optional.
- A paid quota that ran out raises `QuotaExceededError`: Panel moves on to the next provider.

## Page translation

**Required**: `translate_pages(pages, dest_dir, request, progress)` returning a `PageTranslationResult`.

- `pages` are the images of one file in reading order. Never write over them; return only the changed ones, keyed by
  the original name.
- Set `source_languages` and `target_languages` (`en`, `fr`). `automatic`, `keep_originals`, `hours` and
  `detect_language` are optional.
- Follow `request.glossary` and `request.characters`; give back the `names` you met.
- `TemporaryError` when the service is unreachable. Any other error counts; a file is given up after three.

## Reading server

**Required**: `list_libraries()`, `list_series(library_id)`, `list_books(series_id)`.

- Declare `features` (`ServerFeature`) and implement only what you declare: `get_series`, `scan_library`,
  `update_series_metadata`, `update_book_metadata`, `upload_series_cover`, `upload_book_cover`, `list_trash`,
  `empty_trash`.
- `MetadataPatch.fields` uses Panel's field names; `None` clears a field; `lock` and `unlock` list fields.
- Return the series' folder in `path` and the server's locks in `locked_fields`, so that Panel can match and respect them.

## Storage

**Required**: `list`, `stat`, `read`, `write`, `put_file`, `move`, `delete`, with POSIX paths relative to the root.

- Refuse paths that leave the root.
- Implement `local_path(path)` when the files are on a mounted file system: scanning needs it.

## File processing

No method is required: implement what your `formats` allow among `inspect`, `read_metadata`, `write_metadata`, `pack`,
`extract_images` and `cover`.

- `priority`: lower runs first; raising `UnsupportedOperation` hands over to the next processor.
- `inspect` returns `valid=False` with an `error` for a damaged file.
- `write_metadata` does not rewrite a file when nothing changes.

## Notification

**Required**: `notify(NotificationEvent)`.

Derive the settings from `NotifierConfig`: Panel then filters on `events` (glob patterns) and `min_level`.

## Authentication

- `flow = "password"` (LDAP): `authenticate_password(username, password)`, returning an `ExternalIdentity` or `None`.
- `flow = "redirect"` (OpenID Connect): `authorization_url(redirect_uri, state)` and `complete(redirect_uri, params)`.
- `role_for(identity)` maps to `admin`, `editor` or `viewer`; `None` keeps the default.

## Before releasing

1. **Tests** without network, with `respx` (see any `plugins/*/tests`). Cover a refusal from the site, not only success.
   `testing/helpers.py` and `testing/flows.py` give a fake context and a real Panel core.
2. **New version** in `pyproject.toml` and `manifest.version` for every changed plugin, tests included.
3. **Changelog** note under `## [Unreleased]`.
4. `python3 scripts/build_index.py --dev`, then `scripts/check.sh` (needs `../panel` and Docker).
5. Try it: push to `main`, install it from the "Panel plugins (dev)" repository, run "Test connection" and, for a
   source, "Test series".
6. Release: `scripts/release.sh`.
