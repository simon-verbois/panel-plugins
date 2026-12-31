# Changelog

Notes are added under "Unreleased" as the commits land. `scripts/release.sh` then
creates the dated section of the release, with a `YYYY.W.N` version (ISO year,
ISO week, release number within the week). A release without notes is refused.

## [Unreleased]

## [2026.53.1] — 2026-12-31

### Changed

- The marketplace moved to `github.com/verboiserie/panel-plugins`: plugin downloads use the new address.

## [2026.52.18] — 2026-12-27

### Documentation

- `docs/WRITING_PLUGINS.md`: how to write a plugin, and what each category must implement.

## [2026.52.17] — 2026-12-27

### Fixed

- MangaDraft 1.0.5: chapters download again, the site no longer serves an image without the size to send.
  Novels and works without chapters download too.

## [2026.52.16] — 2026-12-27

### Added

- MangaDot 1.0.0: browse and search for series, track chapters and standalone volumes, and download from the public reader. Includes a default series for the manual source test.

### Tests

- Local import 1.0.4: cover the source test safety flag in both copy and move modes.

## [2026.52.15] — 2026-12-27

### Added

- Each source with a public catalogue names a test series, used by the "Test series" button of its page in Panel (needs a
  Panel with that button): MangaDex, Atsumaru, MangaDraft, MangaFire, Prowlarr, SushiScan, Toonkotsu and WEBTOON.
- Local import: in "move" mode the manual test stops before downloading, so no file leaves the watched folder.

## [2026.52.14] — 2026-12-26

- MangaDex 1.0.4, SushiScan 1.1.8 and Toonkotsu 1.1.1: tests only, no change of behaviour.

- MangaFire 1.1.0: no longer needs Google Chrome. It calls the site's API, signed by the site's own script in Panel's JavaScript sandbox: faster, and chapters are read by the list. Requires Panel 2026.52.100 or later.
- ONO 1.0.3: description without the Google Chrome requirement.

## [2026.52.13] — 2026-12-26

- Toonkotsu 1.1.0: no longer needs Google Chrome. Its pages are read directly once FlareSolverr has passed the site's check. Requires Panel 2026.52.98 or later.

## [2026.52.12] — 2026-12-26

- New Toonkotsu plugin 1.0.0: English catalogue, chapter tracking and downloads from the public reader, with high-resolution pages stitched back together. Requires Panel 2026.52.93 or later.

## [2026.52.11] — 2026-12-26

- WEBTOON 1.0.3, SushiScan 1.1.7, MangaDraft 1.0.3 and Prowlarr 1.1.2 use the vocabulary shared by Panel (`panel.sdk.vocabulary`) to recognise volumes, chapters and statuses. Requires Panel 2026.52.93 or later.
- WEBTOON: finished series are recognised in Spanish and Indonesian too.
- Prowlarr: a file named "Chapitres 1 à 2" inside a pack is no longer taken for a volume.

## [2026.52.10] — 2026-12-26

- Changelog, scripts and CI are now entirely in English. No plugin changes.

## [2026.52.9] — 2026-12-26

- New MangaFire plugin 1.0.0: catalogue, chapters in six languages (French and English by default) and downloads from the public reader. Requires a version of Panel that can read pages drawn by JavaScript (2026.52.88 or later).

## [2026.52.8] — 2026-12-26

- Atsumaru 1.1.0: the "Authorized Works" list is gone, every series of the catalogue can be downloaded. The source is also offered for all the series of the library it knows.

## [2026.52.7] — 2026-12-26

- MangaDex 1.0.3: pages are read with the HTTP client again, like the rest of its API. With Chrome, some of the chapters failed with a 404. Requires Panel 2026.52.87 or later.

## [2026.52.6] — 2026-12-26

- Web sources and MangaDex images go through Chrome. These versions must be installed with a Panel that provides the new browser transport.

## [2026.52.5] — 2026-12-26

- Source identifiers use the `_source` suffix. Panel migrates existing installations.

- Each plugin provides its descriptions in Panel's seven languages for the Marketplace.
- The "MangaDex (chapters)" source is now called "MangaDex".

## [2026.52.4] — 2026-12-26

- Development repository: `index.dev.json` lists the plugins as they are on `main` on Forgejo, to try them in Panel without publishing a release to GitHub. It is regenerated at each release and is not sent to GitHub.

## [2026.52.3] — 2026-12-26

- Prowlarr 1.1.0: the plugin is called "Prowlarr" and also downloads with Transmission, Deluge 2 or rTorrent, in addition to qBittorrent. Existing settings are carried over.

## [2026.52.2] — 2026-12-26

- The sources leave Panel and arrive here: MangaDex (chapters), WEBTOON, ONO, MangaDraft, SushiScan, Atsumaru, Prowlarr, OPDS and local import.

## [2026.52.1] — 2026-12-26

- Repository created: `plugins/<id>/` structure, generated index, checks and publication to GitHub. No plugin yet.
