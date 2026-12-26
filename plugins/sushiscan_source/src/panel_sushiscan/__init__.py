"""SushiScan's French catalogue, release listings and public image reader."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import quote, unquote, urljoin, urlsplit

from bs4 import BeautifulSoup, Tag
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
from panel.sdk.reader import ANONYMOUS, allowed_url, download_images, get_public_response
from panel.sdk.types import COMIC_LIKE
from panel.sdk.utils import format_number, normalize_title, unique
from panel.sdk.web import ChallengeSolverConfig, WebSession, is_challenge

SITE = "https://sushiscan.net"
CATALOGUE = f"{SITE}/catalogue/"
_SLUG = re.compile(r"[\w-]{1,250}")
_CARDS = ".listupd .bsx, .listo .bsx, .utao .imgu"
_READER = re.compile(r"\bts_reader\.run\(\s*")
_IMAGE_DOMAINS = ("sushiscan.net",)
_RELEASE = re.compile(r"^(volume|vol\.?|tome|chapitre|chapter|ch\.?)\s*(\d+(?:[.,]\d+)?)(?!\d)", re.I)
_ORDERS = {BrowseKind.LATEST: "update", BrowseKind.POPULAR: "popular", BrowseKind.NEW: "latest"}
_TYPES = {
    "manga": MediaType.MANGA,
    "global manga": MediaType.MANGA,
    "manhwa": MediaType.MANHWA,
    "manhua": MediaType.MANHUA,
    "webtoon": MediaType.WEBTOON,
    "comics": MediaType.COMIC,
    "anime comics": MediaType.COMIC,
    "bd": MediaType.BD,
    "novel": MediaType.NOVEL,
}
_STATUSES = {
    "en cours": PublicationStatus.ONGOING,
    "termine": PublicationStatus.ENDED,
    "en pause": PublicationStatus.HIATUS,
    "abandonne": PublicationStatus.ABANDONED,
}
_MONTHS = "janvier fevrier mars avril mai juin juillet aout septembre octobre novembre decembre".split()


def _site_url(href: str) -> str | None:
    try:
        parts = urlsplit(urljoin(SITE + "/", href))
    except ValueError:
        return None
    if not href or parts.scheme != "https" or parts.netloc.lower() != "sushiscan.net":
        return None
    return parts._replace(fragment="").geturl()


def _slug(url: str) -> str | None:
    if match := re.fullmatch(r"/catalogue/([^/]+)/?", urlsplit(url).path):
        candidate = unquote(match[1])
        if _SLUG.fullmatch(candidate):
            return candidate
    return None


def _text(node: Tag | None) -> str:
    return node.get_text(" ", strip=True) if node else ""


def _cover(container: Tag | BeautifulSoup, selector: str) -> str | None:
    image = container.select_one(selector)
    if not image:
        return None
    for attr in ("data-src", "data-lazy-src", "src"):
        href = urljoin(SITE + "/", str(image.get(attr, ""))) if image.get(attr) else ""
        if urlsplit(href).scheme == "https":
            return href
    return None


def _catalogue(document: BeautifulSoup, page: int) -> CatalogPage:
    entries: dict[str, CatalogEntry] = {}
    for card in document.select(_CARDS):
        for anchor in card.select("a[href]"):
            url = _site_url(str(anchor["href"]))
            slug = _slug(url) if url else None
            title = str(
                anchor.get("title") or _text(anchor.select_one(".tt, h2, h3")) or _text(anchor)
            ).strip()
            if slug and title and slug not in entries:
                entries[slug] = CatalogEntry(
                    remote_id=slug,
                    title=title,
                    url=url,
                    cover_url=_cover(card, "img"),
                    media_type=_TYPES.get(normalize_title(_text(card.select_one(".type, .typez")))),
                    language="fr",
                )
    return CatalogPage(
        entries=list(entries.values()),
        page=page,
        has_next=document.select_one(".pagination a.next, .hpage a.r, a[rel=next]") is not None,
    )


def _date(node: Tag | None) -> datetime | None:
    value = str(node.get("datetime") or _text(node)) if node else ""
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except ValueError:
        pass
    match = re.fullmatch(r"(\d{1,2})(?:er)? ([a-z]+) (\d{4})", normalize_title(value))
    if match and match[2] in _MONTHS:
        try:
            return datetime(int(match[3]), _MONTHS.index(match[2]) + 1, int(match[1]), tzinfo=UTC)
        except ValueError:
            pass
    return None


def _chapters(document: BeautifulSoup, work_url: str, *, image_releases: bool) -> list[RemoteChapter]:
    chapters: dict[str, RemoteChapter] = {}
    for row in document.select("#chapterlist li, .bxcl li, .cl li, li:has(.chbox):has(.eph-num)"):
        anchor = row.select_one("a[href]")
        if anchor is None or not (url := _site_url(str(anchor["href"]))):
            continue
        path = urlsplit(url).path.rstrip("/")
        if not path or path == urlsplit(work_url).path.rstrip("/") or path in chapters:
            continue
        title = _text(row.select_one(".chapternum, .eph-num, .lch a")) or _text(anchor)
        match = _RELEASE.match(title)
        if match:
            kind = BookKind.VOLUME if match[1].lower().startswith(("vol", "tome")) else BookKind.CHAPTER
            number = format_number(match[2].replace(",", "."))
        else:
            label = normalize_title(title)
            if label in {"one shot", "oneshot"}:
                kind, number = BookKind.ONESHOT, None
            elif label.startswith(("hors serie", "special", "bonus")):
                kind, number = BookKind.SPECIAL, None
            else:
                continue
        chapters[path] = RemoteChapter(
            remote_id=path,
            title=title,
            kind=kind,
            number=number,
            volume=number if kind == BookKind.VOLUME else None,
            language="fr",
            url=url,
            published_at=_date(row.select_one("time[datetime], .chapterdate")),
            downloadable=image_releases,
            format=FileFormat.IMAGES if image_releases else None,
        )
    return list(chapters.values())


def _is_reader_image(url: str) -> bool:
    if not allowed_url(url, _IMAGE_DOMAINS):
        return False
    parts = urlsplit(url)
    if parts.hostname == "sushiscan.net":
        return parts.path.startswith("/wp-content/uploads/")
    return True


def _reader_images(document: BeautifulSoup, reader_url: str) -> list[str]:
    for script in document.find_all("script"):
        text = script.string or ""
        if match := _READER.search(text):
            try:
                reader, _ = json.JSONDecoder().raw_decode(text, match.end())
            except ValueError:
                break
            if (
                not isinstance(reader, dict)
                or reader.get("protected") is not False
                or reader.get("unlock_token")
            ):
                raise UnsupportedOperation("SushiScan did not expose a public image reader")
            sources = reader.get("sources")
            if reader.get("is_novel") or not isinstance(sources, list):
                break
            sources = [source for source in sources if isinstance(source, dict)]
            default = reader.get("defaultSource")
            selected = (
                sources[0]
                if len(sources) == 1
                else next((source for source in sources if default and source.get("source") == default), {})
            )
            images = selected.get("images")
            if (
                not isinstance(images, list)
                or not images
                or any(not isinstance(page, str) or not page for page in images)
            ):
                break
            try:
                urls = [urljoin(reader_url, page) for page in images]
            except ValueError:
                break
            if len(set(urls)) == len(urls) and all(_is_reader_image(url) for url in urls):
                return urls
            break
    raise UnsupportedOperation("SushiScan did not expose a complete public page list")


class SushiScanConfig(ChallengeSolverConfig):
    """Pages are solved through FlareSolverr when the site shows an anti-bot challenge."""


class SushiScanSource(Plugin, SourceProvider):
    manifest = PluginManifest(
        id="sushiscan_source",
        name="SushiScan",
        version="1.1.4",
        description="French SushiScan catalogue, release tracking and public image downloads.",
        author="Panel",
        homepage=CATALOGUE,
        license="MIT",
        permissions=(Permission.NETWORK, Permission.FILESYSTEM_WRITE),
        tags=("catalogue", "fr"),
    )
    config_model = SushiScanConfig
    config: SushiScanConfig
    auto_instance = True
    media_types: ClassVar = frozenset(_TYPES.values())
    languages: ClassVar = frozenset({"fr"})
    supports_download: ClassVar = True
    # The site's uploads answer 403 without a sushiscan.net Referer: covers go through Panel's image proxy.
    image_referer: ClassVar = f"{SITE}/"
    image_hosts: ClassVar = _IMAGE_DOMAINS

    async def setup(self) -> None:
        self.ctx.http.set_rate_limit(2)
        self.web = WebSession(self.ctx, self.config)

    async def _get(self, url: str, *, params: dict[str, str | int] | None = None) -> BeautifulSoup:
        headers = await self.web.clearance_headers()
        response = await self.ctx.http.get(url, params=params, headers=headers or None, raise_for_status=False)
        if self.web.blocked(response.status_code, response.text) and self.config.solver_url(self.ctx):
            # Cloudflare challenge: FlareSolverr loads the page in a browser, later requests reuse its cookies.
            return BeautifulSoup(await self.web.solve(url, params=params), "html.parser")
        if response.status_code == 403:
            raise PluginError("SushiScan refused access to its catalogue (HTTP 403).", status_code=403)
        if response.status_code == 404:
            raise NotFoundError("SushiScan page not found", status_code=404)
        if not response.is_success or not _site_url(str(response.url)):
            raise PluginError("SushiScan did not return a catalogue page.", status_code=response.status_code)
        document = BeautifulSoup(response.text, "html.parser")
        if is_challenge(response.text) or document.select_one("#challenge-form, #cf-error-details"):
            raise PluginError("SushiScan returned an access verification page.")
        return document

    async def test(self) -> TestResult:
        page = await self.browse()
        return TestResult(
            ok=bool(page.entries),
            message=f"{len(page.entries)} titles found"
            if page.entries
            else "No SushiScan catalogue entries recognised",
        )

    async def search(
        self, query: str, *, page: int = 1, filters: dict[str, Any] | None = None
    ) -> CatalogPage:
        if not query.strip() or (filters or {}).get("language") not in (None, "fr"):
            return CatalogPage(entries=[], page=page)
        document = await self._get(f"{SITE}/page/{page}/", params={"s": query.strip()})
        return _catalogue(document, page)

    async def browse(
        self, kind: BrowseKind = BrowseKind.LATEST, *, page: int = 1, filters: dict[str, Any] | None = None
    ) -> CatalogPage:
        if (filters or {}).get("language") not in (None, "fr"):
            return CatalogPage(entries=[], page=page)
        document = await self._get(CATALOGUE, params={"page": page, "order": _ORDERS[kind]})
        return _catalogue(document, page)

    async def resolve_url(self, url: str) -> str | None:
        return _slug(normalized) if url.startswith("https://") and (normalized := _site_url(url)) else None

    async def get_work(self, remote_id: str) -> RemoteWork:
        if not _SLUG.fullmatch(remote_id):
            raise NotFoundError("Invalid SushiScan series ID")
        work_url = CATALOGUE + quote(remote_id) + "/"
        document = await self._get(work_url)
        title = _text(document.select_one("h1.entry-title"))
        if not title:
            raise NotFoundError("SushiScan series title not found")
        info = {}
        for row in document.select(".infotable tr"):
            cells = row.find_all(["td", "th"], recursive=False)
            if len(cells) >= 2:
                info[normalize_title(_text(cells[0]))] = _text(cells[-1])
        media_type = _TYPES.get(normalize_title(info.get("type", "")))
        return RemoteWork(
            remote_id=remote_id,
            title=title,
            url=work_url,
            cover_url=_cover(document, ".infomanga div[itemprop=image] img, .thumb img"),
            media_type=media_type,
            status=_STATUSES.get(normalize_title(info.get("statut", ""))),
            language="fr",
            authors=unique([info.get("auteur")]),
            alt_titles=unique(
                [
                    info.get("nom alternatif")
                    or _text(document.select_one(".alternative, .alter, .seriestualt"))
                ]
            ),
            genres=unique(_text(node) for node in document.select(".gnr a, .mgen a, .seriestugenre a")),
            summary=_text(document.select_one(".desc, .entry-content[itemprop=description]")) or None,
            chapters=_chapters(document, work_url, image_releases=media_type in COMIC_LIKE),
        )

    async def list_chapters(self, remote_id: str) -> list[RemoteChapter]:
        return (await self.get_work(remote_id)).chapters

    async def download(
        self, work_id: str, chapter: RemoteChapter, dest_dir: Path, progress: ProgressCallback
    ) -> DownloadResult:
        current = next(
            (entry for entry in await self.list_chapters(work_id) if entry.remote_id == chapter.remote_id),
            None,
        )
        if current is None or not current.downloadable or not current.url:
            raise UnsupportedOperation("This image release is not listed for the SushiScan series")
        response = await get_public_response(self.ctx.http, current.url, ANONYMOUS, allowed=lambda url: _site_url(url) is not None)
        if response.status_code != 200:
            raise UnsupportedOperation("SushiScan did not serve the public reader")
        reader_url = str(response.url)
        urls = _reader_images(BeautifulSoup(response.text, "html.parser"), reader_url)
        return await download_images(
            self.ctx.http, urls, _IMAGE_DOMAINS, dest_dir, progress, referer=reader_url, redirect_allowed=_is_reader_image
        )
