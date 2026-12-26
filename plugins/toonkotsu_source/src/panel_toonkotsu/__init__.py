"""Toonkotsu's public catalogue, chapter lists and image reader.

The site checks its visitors with JavaScript and reloads once they pass, so its pages are opened in Panel's Chrome. Each page
carries the data it draws (the React Server Components payload of Next.js), which is what the plugin reads.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import re
import xml.etree.ElementTree as ElementTree
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any, ClassVar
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
    RemoteChapter,
    RemoteWork,
    SourceProvider,
    TestResult,
    UnsupportedOperation,
)
from panel.sdk.reader import allowed_url, get_public_response
from panel.sdk.utils import base_language, clean_description, format_number, unique
from panel.sdk.vocabulary import parse_status
from panel.sdk.web import chrome_run, json_ld, next_flight
from PIL import Image, UnidentifiedImageError

SITE = "https://toonkotsu.com"
IMAGES = "https://img.toonkotsu.com"
CACHE_SECONDS = 600
_ID = re.compile(r"[a-z0-9]{4,32}")
_PATH = re.compile(r"/(?:manga|read)/([a-z0-9]{4,32})(?:~[^/]*)?/?")
_COVER = re.compile(r"[\w.-]{1,120}")
_NUMBER = re.compile(r"\d+(\.\d+)?")
_SORTS = {BrowseKind.LATEST: "updated", BrowseKind.POPULAR: "follows", BrowseKind.NEW: "added"}
_TYPES = {"ja": MediaType.MANGA, "ko": MediaType.MANHWA, "zh": MediaType.MANHUA, "en": MediaType.COMIC}
_SUFFIXES = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif", "AVIF": ".avif"}
_MAX_PIXELS = 100_000_000

# Next.js empties its queue once the page is drawn, but keeps it: its presence tells the real page from a visitor check.
_PAGE = """async () => {
  for (const end = Date.now() + 30000; Date.now() < end;) {
    if (document.readyState === "complete" && self.__next_f) {
      return {
        html: document.documentElement.outerHTML,
        // The longest of the blocks of this shape: the others are placeholders.
        summary: [...document.querySelectorAll('[class*="max-w-[78ch]"]')].map((node) => node.innerText.trim())
          .reduce((longest, text) => text.length > longest.length ? text : longest, ""),
      };
    }
    await new Promise((done) => setTimeout(done, 100));
  }
  return null;
}"""


def _allowed(url: str) -> bool:
    # The last host serves Cloudflare's visitor check.
    return (urlsplit(url).hostname or "") in ("toonkotsu.com", "challenges.cloudflare.com")


def _value(flight: str, marker: str) -> Any | None:
    """The JSON value starting at the brace that ends ``marker``."""
    index = flight.find(marker)
    if index < 0:
        return None
    try:
        return json.JSONDecoder().raw_decode(flight, index + marker.rindex("{"))[0]
    except ValueError:
        return None


def _cover(work_id: str, name: Any) -> str | None:
    return f"{IMAGES}/api/cover/{work_id}/{name}?s=512" if isinstance(name, str) and _COVER.fullmatch(name) else None


def _entry(item: dict[str, Any]) -> CatalogEntry | None:
    work_id, title = str(item.get("id") or ""), item.get("title")
    if not _ID.fullmatch(work_id) or not title:
        return None
    return CatalogEntry(
        remote_id=work_id, title=title, url=f"{SITE}/manga/{work_id}", cover_url=_cover(work_id, item.get("cover")),
        media_type=_TYPES.get(str(item.get("originalLanguage") or "").split("-")[0]),
        status=parse_status(item.get("status")),
        authors=unique([*(item.get("authors") or []), *(item.get("artists") or [])]),
        alt_titles=unique(title for title in (item.get("altTitle"), item.get("native")) if title),
        genres=unique(item.get("tagNames") or []), language="en",
    )


def _date(value: Any) -> datetime | None:
    # Either an ISO date or a number of days since 1970.
    if isinstance(value, int):
        return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(days=value)
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _chapters(table: dict[str, Any], work_id: str) -> list[RemoteChapter]:
    """Decode the chapter table: ids are ``<index of the head>|<tail>``, groups are indexes in ``names``."""
    heads, names = table["heads"], table["names"]
    defaults = dict(table.get("fill") or [])
    chapters: dict[str, tuple[bool, RemoteChapter]] = {}
    for raw in table["chapters"]:
        row = {**defaults, **raw}
        index, _, tail = str(row["id"]).partition("|")
        remote_id = heads[int(index)] + tail
        number = str(row.get("number") or "")
        if not remote_id.startswith(f"{work_id}~") or not _NUMBER.fullmatch(number) or base_language(row.get("lang") or "en") != "en":
            continue
        number = format_number(number)
        preferred = not row.get("alt") and not row.get("external")
        # One release per number: the site's own choice, rather than the alternatives.
        if number in chapters and (chapters[number][0] or not preferred):
            continue
        groups = ", ".join(names[i] for i in row.get("groups") or [] if names[i] != "No group")
        volume = str(row.get("volume") or "")
        chapters[number] = preferred, RemoteChapter(
            remote_id=remote_id, kind=BookKind.CHAPTER, number=number, title=row.get("title") or None,
            volume=format_number(volume) if _NUMBER.fullmatch(volume) else None, language="en",
            published_at=_date(row.get("date")), scanlator_or_edition=groups or None,
            url=f"{SITE}/read/{remote_id}", downloadable=not row.get("external"), format=FileFormat.IMAGES,
        )
    return [chapter for _, chapter in chapters.values()]


def _stitch(content: bytes) -> bytes:
    """Put back together a page served as an SVG file of embedded strips."""
    try:
        root = ElementTree.fromstring(content)
        width, height = int(root.attrib["width"]), int(root.attrib["height"])
        if not 0 < width * height <= _MAX_PIXELS:
            raise ValueError("page size")
        page = Image.new("RGB", (width, height), "white")
        strips = root.findall("{http://www.w3.org/2000/svg}image")
        if not strips:
            raise ValueError("no strip")
        # The <use> elements only fill the seams under the strips, which overlap each other already.
        for strip in strips:
            header, _, data = strip.attrib["href"].partition(",")
            if not header.startswith("data:image/") or not header.endswith(";base64"):
                raise ValueError("strip source")
            with Image.open(BytesIO(base64.b64decode(data, validate=True))) as image:
                box = int(strip.attrib["x"]), int(strip.attrib["y"])
                if image.size != (int(strip.attrib["width"]), int(strip.attrib["height"])):
                    image = image.resize((int(strip.attrib["width"]), int(strip.attrib["height"])))
                page.paste(image.convert("RGB"), box)
    except (ElementTree.ParseError, KeyError, ValueError, binascii.Error, OSError, Image.DecompressionBombError) as exc:
        raise UnsupportedOperation("Toonkotsu returned a page that cannot be put back together") from exc
    out = BytesIO()
    page.save(out, format="WEBP", quality=85)
    return out.getvalue()


def _write_page(content: bytes, folder: Path, number: int) -> int:
    if content.lstrip().startswith(b"<svg"):
        content = _stitch(content)
    try:
        with Image.open(BytesIO(content)) as image:
            suffix = _SUFFIXES.get(image.format or "")
            image.verify()
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise UnsupportedOperation("Toonkotsu returned an invalid image") from exc
    if not suffix:
        raise UnsupportedOperation("Toonkotsu returned an unsupported image format")
    (folder / f"{number:05d}{suffix}").write_bytes(content)
    return len(content)


class ToonkotsuSource(Plugin, SourceProvider):
    manifest = PluginManifest(
        id="toonkotsu_source", name="Toonkotsu", version="1.0.0", author="Panel", homepage=SITE, license="MIT",
        description="Toonkotsu catalogue, chapter tracking and imports from its public reader.",
        permissions=(Permission.NETWORK, Permission.FILESYSTEM_WRITE), tags=("catalogue", "en"),
    )
    auto_instance = True
    supports_download: ClassVar = True
    media_types: ClassVar = frozenset({*_TYPES.values(), MediaType.WEBTOON})
    languages: ClassVar = frozenset({"en"})

    async def setup(self) -> None:
        self.ctx.http.set_rate_limit(3)
        # The cookies of the visit, so the site checks Chrome once rather than on every page.
        self._session: dict[str, Any] = {}

    async def _page(self, path: str) -> tuple[str, str, str]:
        """The document of a page, the data it carries and the summary it shows."""
        result = await chrome_run(self.ctx, SITE + path, _PAGE, allowed=_allowed, max_seconds=90, session=self._session)
        if not isinstance(result, dict):
            self._session.clear()
            raise PluginError("Toonkotsu did not display the expected page.")
        return result["html"], next_flight(result["html"]), result.get("summary") or ""

    async def _catalogue(self, params: dict[str, Any], page: int, filters: dict[str, Any] | None) -> CatalogPage:
        page = max(1, page)
        if (language := base_language((filters or {}).get("language"))) and language != "en":
            return CatalogPage(entries=[], page=page)
        # The site counts its pages from zero.
        if page > 1:
            params = {**params, "page": page - 1}
        _, flight, _ = await self._page("/browse?" + urlencode(params))
        data = _value(flight, '"result":{')
        if not data or "items" not in data:
            raise PluginError("Toonkotsu did not display its catalogue.")
        entries = [entry for item in data["items"] if (entry := _entry(item))]
        return CatalogPage(entries=entries, page=page, has_next=page < data.get("pages", 0))

    async def test(self) -> TestResult:
        page = await self.browse()
        return TestResult(ok=bool(page.entries), message=f"{len(page.entries)} titles found")

    async def search(self, query: str, *, page: int = 1, filters: dict[str, Any] | None = None) -> CatalogPage:
        if not query.strip():
            return CatalogPage(entries=[], page=page)
        return await self._catalogue({"q": query.strip()}, page, filters)

    async def browse(
        self, kind: BrowseKind = BrowseKind.LATEST, *, page: int = 1, filters: dict[str, Any] | None = None
    ) -> CatalogPage:
        return await self._catalogue({"sort": _SORTS[kind]}, page, filters)

    async def resolve_url(self, url: str) -> str | None:
        if not allowed_url(url, ("toonkotsu.com",)):
            return None
        match = _PATH.fullmatch(urlsplit(url).path)
        return match[1] if match else None

    async def get_work(self, remote_id: str) -> RemoteWork:
        if not _ID.fullmatch(remote_id):
            raise NotFoundError("Invalid Toonkotsu series ID")
        key = f"work:v1:{remote_id}"
        if (cached := await self.ctx.cache.get(key)) is not None:
            return RemoteWork.model_validate(cached)
        html, flight, summary = await self._page(f"/manga/{remote_id}")
        item = _value(flight, f'"manga":{{"id":"{remote_id}"')
        entry = _entry(item) if item else None
        if entry is None:
            if "NEXT_HTTP_ERROR_FALLBACK;404" in flight:
                raise NotFoundError("Toonkotsu series not found")
            raise PluginError("Toonkotsu did not display the series.")
        index, table = flight.find('"chapters":{"heads":'), None
        if index >= 0:
            table = json.JSONDecoder().raw_decode(flight, index + len('"chapters":'))[0]
        if table is None and item.get("chapters"):
            raise PluginError("Toonkotsu did not display the chapter list.")
        ld = next((block for block in json_ld(html) if block.get("@type") == "ComicSeries"), {})
        work = RemoteWork(
            **entry.model_dump(exclude={"alt_titles", "summary"}),
            alt_titles=unique([*entry.alt_titles, *(ld.get("alternateName") or [])]),
            summary=clean_description(summary or ld.get("description")) or None,
            chapters=_chapters(table, remote_id) if table else [],
        )
        await self.ctx.cache.set(key, work.model_dump(mode="json"), ttl_seconds=CACHE_SECONDS)
        return work

    async def list_chapters(self, remote_id: str) -> list[RemoteChapter]:
        return (await self.get_work(remote_id)).chapters

    async def download(
        self, work_id: str, chapter: RemoteChapter, dest_dir: Path, progress: ProgressCallback
    ) -> DownloadResult:
        # Only the pages of the asked chapter are requested: the site also links a decoy one that no reader opens.
        pattern = rf"{re.escape(work_id)}~[a-z0-9]+~[a-z0-9]+~[a-z0-9.-]+"
        if not _ID.fullmatch(work_id) or not re.fullmatch(pattern, chapter.remote_id):
            raise UnsupportedOperation("Invalid Toonkotsu chapter")
        _, flight, _ = await self._page(f"/read/{chapter.remote_id}")
        data = _value(flight, f'"chapter":{{"id":"{chapter.remote_id}"')
        if not data:
            raise NotFoundError("Toonkotsu chapter not found")
        total = data.get("pages")
        if data.get("external") or not isinstance(total, int) or not 0 < total <= 2000:
            raise UnsupportedOperation("This chapter cannot be read on Toonkotsu")
        # The reader announces the server its images redirect to.
        hosts = {urlsplit(url).hostname for url in re.findall(r':HC"(https://[^"/]+)"', flight)} - {None}

        def allowed(url: str) -> bool:
            parts = urlsplit(url)
            if parts.hostname == "img.toonkotsu.com":
                return allowed_url(url, ("img.toonkotsu.com",)) and parts.path.startswith(f"/api/page/{chapter.remote_id}/")
            return parts.hostname in hosts and allowed_url(url, (parts.hostname,))

        folder = dest_dir / "pages"
        await asyncio.to_thread(folder.mkdir, parents=True, exist_ok=True)
        done = 0
        for number in range(1, total + 1):
            response = await get_public_response(
                self.ctx, f"{IMAGES}/api/page/{chapter.remote_id}/data/{number - 1}", {"Referer": f"{SITE}/"}, allowed=allowed,
            )
            if response.status_code != 200:
                raise UnsupportedOperation("Toonkotsu refused to serve a page")
            done += await asyncio.to_thread(_write_page, response.content, folder, number)
            await progress(done, done if number == total else None)
        return DownloadResult(path=folder, format=FileFormat.IMAGES, pages=total)
