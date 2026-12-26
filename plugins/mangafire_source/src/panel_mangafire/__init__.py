"""MangaFire's public catalogue, chapter lists and image reader.

The site is a JavaScript application: its pages are opened in Panel's Chrome, and the plugin reads what they display.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, ClassVar, Literal
from urllib.parse import urlencode, urlsplit

from panel.sdk import (
    BookKind,
    BrowseKind,
    CatalogEntry,
    CatalogPage,
    DownloadResult,
    FileFormat,
    MediaType,
    NotFoundError,
    Permission,
    Plugin,
    PluginError,
    PluginManifest,
    ProgressCallback,
    PublicationStatus,
    RemoteChapter,
    RemoteWork,
    SourceProvider,
    TestResult,
    UnsupportedOperation,
)
from panel.sdk.plugin import PluginConfig
from panel.sdk.reader import allowed_url, download_images
from panel.sdk.utils import base_language, clean_description, format_number, unique
from panel.sdk.web import chrome_run
from pydantic import Field

SITE = "https://mangafire.to"
CACHE_SECONDS = 600
_IMAGE_HOST = re.compile(r"[a-z0-9-]+\.mfcdn\d*\.xyz")
_WORK = re.compile(r"/title/([a-z0-9]+)(?:-[^/]*)?(?:/.*)?")
_CHAPTER = re.compile(r"/title/([a-z0-9]+)(?:-[^/]*)?/chapter/([a-z0-9]+)/?")
_ID = re.compile(r"[a-z0-9]{1,40}")
_LABEL = re.compile(r"Ch\.\s*(\d+(?:\.\d+)?)", re.I)
_VOLUME = re.compile(r"Vol\.?\s*(\d+(?:\.\d+)?)", re.I)
_SORTS = {BrowseKind.LATEST: "chapter_updated_at:desc", BrowseKind.POPULAR: "follows_total:desc", BrowseKind.NEW: "created_at:desc"}
_TYPES = {"manga": MediaType.MANGA, "manhwa": MediaType.MANHWA, "manhua": MediaType.MANHUA, "comic": MediaType.COMIC}
_STATUSES = {
    "releasing": PublicationStatus.ONGOING,
    "finished": PublicationStatus.ENDED,
    "on hiatus": PublicationStatus.HIATUS,
    "discontinued": PublicationStatus.ABANDONED,
}
#: The site's language filter, by the code Panel uses.
Language = Literal["en", "fr", "es", "es-la", "pt-br", "ja"]
_LANGUAGES: dict[str, str] = {
    "en": "English", "fr": "French", "es": "Spanish", "es-la": "Spanish (LATAM)", "pt-br": "Portuguese (Br)", "ja": "Japanese",
}
#: The flag displayed before each chapter is what tells its language.
_FLAGS = {"gb": "en", "fr": "fr", "es": "es", "mx": "es-la", "br": "pt-br", "jp": "ja"}
_FLAG = re.compile(r"/([a-z]{2})\.png$")

_WAIT = """
  const wait = async (read, timeout = 20000) => {
    for (const end = Date.now() + timeout; Date.now() < end;) {
      const value = read();
      if (value) return value;
      await new Promise((done) => setTimeout(done, 100));
    }
    return null;
  };
  const text = (node) => (node ? node.textContent.trim() : "");
  // The number after the current one: the "Next page" button disappears before the last page.
  const nextPage = () => {
    const current = document.querySelector('nav.pagination [aria-current="page"]');
    const next = current?.nextElementSibling;
    return next?.classList.contains("pagination__page") ? next : null;
  };
"""

_CATALOGUE = "async () => {" + _WAIT + """
  const rows = () => [...document.querySelectorAll("a.manga-row")];
  const empty = () => /No titles match/.test(document.body.innerText);
  if (!(await wait(() => rows().length || empty()))) return null;
  return {
    next: !!nextPage(),
    rows: rows().map((row) => ({
      path: row.getAttribute("href"),
      title: text(row.querySelector(".manga-row__title")),
      meta: text(row.querySelector(".manga-row__meta")),
      cover: row.querySelector("img")?.getAttribute("src") || null,
    })),
  };
}"""

_TITLE = "async (languages) => {" + _WAIT + """
  const missing = () => /Title not found/.test(document.body.innerText);
  if (!(await wait(() => document.querySelector("h1.hero__title") || missing()))) return null;
  if (missing()) return { missing: true };
  const all = (selector) => [...document.querySelectorAll(selector)].map(text);
  const work = {
    title: text(document.querySelector("h1.hero__title")),
    alt: text(document.querySelector(".hero__alt-text")).split(" / "),
    cover: document.querySelector(".hero__img")?.getAttribute("src") || null,
    badges: all(".hero__badges .badge"),
    authors: all('.hero__credits a[href*="authors="]'),
    genres: all('.detail__facets a.chip[href*="genres_in="], .detail__facets a.chip[href*="demographics="]').slice(0, 12),
    summary: text(document.querySelector(".synopsis__text")),
    chapters: [],
  };
  const rows = () => [...document.querySelectorAll("a.chapter__num")];
  const none = () => !rows().length && /No chapters/i.test(document.body.innerText);
  if (!(await wait(() => rows().length || none()))) return work;
  const page = () => rows().map((row) => row.getAttribute("href")).join();
  // Clicks, then waits until the list has changed and holds still.
  const change = async (act) => {
    const before = page();
    act();
    await wait(() => page() !== before && rows().length, 8000);
    let last = null;
    await wait(() => { const now = page(); const still = now === last; last = now; return still; }, 3000);
  };
  // The menu listens to the pointer, not only to clicks.
  const press = (node) => {
    for (const type of ["pointerdown", "mousedown", "pointerup", "mouseup", "click"]) {
      node.dispatchEvent(new (type.startsWith("pointer") ? PointerEvent : MouseEvent)(type, { bubbles: true, cancelable: true, view: window }));
    }
  };
  const toggle = () => document.querySelector('button[aria-label^="Language:"]');
  const options = () => [...document.querySelectorAll(".dropdown__option")];
  if (!toggle()) return { ...work, incomplete: true };
  toggle().click();
  await wait(() => options().length, 3000);
  const offered = options().map(text);
  toggle().click();
  await wait(() => !options().length, 3000);
  for (const name of languages.filter((name) => offered.includes(name))) {
    toggle().click();
    await wait(() => options().length, 3000);
    const option = options().find((node) => text(node) === name);
    if (option) await change(() => press(option));
    if (toggle().getAttribute("aria-label") !== `Language: ${name}`) return { ...work, incomplete: true };
    for (let guard = 0; guard < 400; guard++) {
      for (const row of rows()) {
        work.chapters.push({
          flag: row.querySelector("img.flag")?.getAttribute("src") || "", path: row.getAttribute("href"), label: text(row.querySelector(".chapter__label")),
          volume: text(row.querySelector(".chapter__vol")), title: text(row.querySelector(".chapter__name")),
        });
      }
      const next = nextPage();
      if (!next) break;
      const before = page();
      await change(() => next.click());
      if (page() === before) return { ...work, incomplete: true };
    }
  }
  return work;
}"""

# The reader keeps a few pages in the document: go through them all and note the address of each one.
_READER = "async () => {" + _WAIT + """
  const gone = () => /Chapter not found|\\b404\\b/.test(document.body.innerText);
  const steps = () => [...document.querySelectorAll(".reader-progress__segment")];
  if (!(await wait(() => (steps().length && document.querySelector(".reader-page")) || gone()))) return null;
  if (!steps().length) return { missing: true };
  const pages = {};
  const collect = () => {
    for (const image of document.querySelectorAll(".reader-page img.reader-page__image")) {
      const number = /^Page (\\d+)$/.exec(image.alt);
      if (number && image.src) pages[number[1]] = image.src;
    }
  };
  const total = steps().length;
  for (let number = 1; number <= total; number++) {
    collect();
    if (pages[number]) continue;
    steps()[number - 1]?.click();
    document.querySelector(`.reader-page[data-index="${number - 1}"]`)?.scrollIntoView();
    if (!(await wait(() => { collect(); return pages[number]; }, 15000))) break;
  }
  return { total, pages };
}"""


def _allowed(url: str) -> bool:
    parts = urlsplit(url)
    host = parts.hostname or ""
    return host in ("mangafire.to", "s.mfcdn.nl") or (bool(_IMAGE_HOST.fullmatch(host)) and parts.path.startswith("/mf/"))


def _match(pattern: re.Pattern[str], url: str) -> re.Match[str] | None:
    if url.startswith("/"):
        return pattern.fullmatch(url)
    if not allowed_url(url, ("mangafire.to",)):
        return None
    return pattern.fullmatch(urlsplit(url).path)


def _cover(value: Any) -> str | None:
    return value.replace("@100.webp", ".webp") if isinstance(value, str) and allowed_url(value, ("mfcdn.nl",)) else None


def _entry(row: dict[str, Any]) -> CatalogEntry | None:
    match = _match(_WORK, row.get("path") or "")
    if not match or not row.get("title"):
        return None
    kind = (row.get("meta") or "").split("·")[0].strip().lower()
    return CatalogEntry(
        remote_id=match[1], title=row["title"], url=f"{SITE}/title/{match[1]}", cover_url=_cover(row.get("cover")), media_type=_TYPES.get(kind),
    )


def _chapters(rows: list[dict[str, Any]], work_id: str) -> list[RemoteChapter]:
    chapters: dict[tuple[str, str], RemoteChapter] = {}
    for row in rows:
        match, label = _match(_CHAPTER, row["path"] or ""), _LABEL.search(row["label"] or "")
        flag = _FLAG.search(row["flag"])
        language = _FLAGS.get(flag[1]) if flag else None
        if not match or match[1] != work_id or not label or not language:
            continue
        number = format_number(label[1])
        volume = _VOLUME.search(row["volume"] or "")
        # Several versions of a chapter may be listed: the first one is the site's own choice.
        chapters.setdefault((language, number), RemoteChapter(
            remote_id=match[2], kind=BookKind.CHAPTER, number=number, title=row["title"] or None,
            volume=format_number(volume[1]) if volume else None, language=language,
            url=f"{SITE}/title/{work_id}/chapter/{match[2]}", downloadable=True, format=FileFormat.IMAGES,
        ))
    return list(chapters.values())


class MangaFireConfig(PluginConfig):
    languages: list[Language] = Field(
        ["fr", "en"],
        description="Languages of the chapters to list. Panel then keeps those of the languages wanted for each series.",
    )


class MangaFireSource(Plugin, SourceProvider):
    manifest = PluginManifest(
        id="mangafire_source", name="MangaFire", version="1.0.0", author="Panel", homepage=SITE, license="MIT",
        description="MangaFire catalogue, chapter tracking in several languages and imports from its public reader.",
        permissions=(Permission.NETWORK, Permission.FILESYSTEM_WRITE), tags=("catalogue", "en", "fr"),
    )
    config_model = MangaFireConfig
    config: MangaFireConfig
    auto_instance = True
    supports_download: ClassVar = True
    media_types: ClassVar = frozenset({*_TYPES.values(), MediaType.WEBTOON})
    languages: ClassVar = frozenset(_LANGUAGES)

    async def setup(self) -> None:
        self.ctx.http.set_rate_limit(4)

    async def _run(self, path: str, script: str, arg: Any = None, *, max_seconds: float = 60) -> dict[str, Any]:
        result = await chrome_run(self.ctx, SITE + path, script, arg, allowed=_allowed, max_seconds=max_seconds)
        if not isinstance(result, dict):
            raise PluginError("MangaFire did not display the expected page.")
        return result

    async def _catalogue(self, params: dict[str, Any], page: int, filters: dict[str, Any] | None) -> CatalogPage:
        page = max(1, page)
        if (language := base_language((filters or {}).get("language"))) and language not in {base_language(v) for v in self.config.languages}:
            return CatalogPage(entries=[], page=page)
        data = await self._run("/browse?" + urlencode({**params, "page": page}), _CATALOGUE)
        entries = {entry.remote_id: entry for row in data["rows"] if (entry := _entry(row))}
        return CatalogPage(entries=list(entries.values()), page=page, has_next=data["next"])

    async def test(self) -> TestResult:
        page = await self.browse()
        return TestResult(ok=bool(page.entries), message=f"{len(page.entries)} titles found")

    async def search(self, query: str, *, page: int = 1, filters: dict[str, Any] | None = None) -> CatalogPage:
        if not query.strip():
            return CatalogPage(entries=[], page=page)
        return await self._catalogue({"keyword": query.strip(), "sort": "relevance:desc"}, page, filters)

    async def browse(
        self, kind: BrowseKind = BrowseKind.LATEST, *, page: int = 1, filters: dict[str, Any] | None = None
    ) -> CatalogPage:
        return await self._catalogue({"sort": _SORTS[kind]}, page, filters)

    async def resolve_url(self, url: str) -> str | None:
        return match[1] if url.startswith("https://") and (match := _match(_WORK, url)) else None

    async def get_work(self, remote_id: str) -> RemoteWork:
        if not _ID.fullmatch(remote_id):
            raise NotFoundError("Invalid MangaFire series ID")
        languages = list(dict.fromkeys(self.config.languages))
        key = f"work:v1:{remote_id}:{','.join(languages)}"
        if (cached := await self.ctx.cache.get(key)) is not None:
            return RemoteWork.model_validate(cached)
        # A long series spreads its chapters over many pages.
        data = await self._run(f"/title/{remote_id}", _TITLE, [_LANGUAGES[code] for code in languages], max_seconds=240)
        if data.get("missing"):
            raise NotFoundError("MangaFire series not found")
        if data.get("incomplete"):
            raise PluginError("MangaFire did not display the whole chapter list.")
        badges = [badge.lower() for badge in data["badges"]]
        work = RemoteWork(
            remote_id=remote_id, title=data["title"], url=f"{SITE}/title/{remote_id}", cover_url=_cover(data["cover"]),
            alt_titles=unique(title.strip() for title in data["alt"] if title.strip()), authors=unique(data["authors"]),
            genres=unique(data["genres"]), summary=clean_description(data["summary"]) or None,
            media_type=next((_TYPES[badge] for badge in badges if badge in _TYPES), None),
            status=next((_STATUSES[badge] for badge in badges if badge in _STATUSES), None),
            chapters=_chapters(data["chapters"], remote_id),
        )
        await self.ctx.cache.set(key, work.model_dump(mode="json"), ttl_seconds=CACHE_SECONDS)
        return work

    async def list_chapters(self, remote_id: str) -> list[RemoteChapter]:
        return (await self.get_work(remote_id)).chapters

    async def download(
        self, work_id: str, chapter: RemoteChapter, dest_dir: Path, progress: ProgressCallback
    ) -> DownloadResult:
        if not _ID.fullmatch(work_id) or not _ID.fullmatch(chapter.remote_id):
            raise UnsupportedOperation("Invalid MangaFire chapter")
        data = await self._run(f"/title/{work_id}/chapter/{chapter.remote_id}", _READER, max_seconds=180)
        if data.get("missing"):
            raise NotFoundError("MangaFire chapter not found")
        pages = data["pages"]
        urls = [pages.get(str(number)) for number in range(1, data["total"] + 1)]
        if not urls or any(not url or not _IMAGE_HOST.fullmatch(urlsplit(url).hostname or "") for url in urls):
            raise PluginError("MangaFire did not display every page of this chapter.")
        hosts = tuple({urlsplit(url).hostname or "" for url in urls})
        return await download_images(self.ctx, urls, hosts, dest_dir, progress, referer=f"{SITE}/")
