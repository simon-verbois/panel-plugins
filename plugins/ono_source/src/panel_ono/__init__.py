"""ONO (ono.live) catalogue: French webtoons and manga, release tracking and calendar.

ONO sits behind an AWS WAF JavaScript challenge: enable **use FlareSolverr** on the
instance. Panel then reuses the clearance cookies for direct requests.

Series pages embed their data (Next.js server components): title, summary, authors,
genres, tags, status, published episodes and *upcoming episodes with their release
date*, which feed Panel's calendar. Free episodes can be imported when ONO grants
access to its anonymous reader.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlparse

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
    PluginManifest,
    ProgressCallback,
    PublicationStatus,
    RemoteChapter,
    RemoteWork,
    SourceProvider,
    TestResult,
    UnsupportedOperation,
)
from panel.sdk.reader import ANONYMOUS, download_images
from panel.sdk.utils import normalize_title
from panel.sdk.web import ChallengeSolverConfig, WebSession, find_all, json_object_at, next_flight
from pydantic import Field

SITE = "https://www.ono.live"
CONTENT_TYPES = {"WEBTOON": MediaType.WEBTOON, "MANGA": MediaType.MANGA, "COMICS": MediaType.COMIC, "BD": MediaType.BD}
STATUS = {"ONGOING": PublicationStatus.ONGOING, "COMPLETED": PublicationStatus.ENDED, "FINISHED": PublicationStatus.ENDED, "HIATUS": PublicationStatus.HIATUS}
_SERIES_URL = re.compile(r"ono\.live/([a-z-]+)/([a-z0-9-]+)", re.I)
_WORK_ID = re.compile(r"(?:webtoon|manga|bd|comics)/([a-z0-9-]+)")
_READING_QUERY = """
query PublicReadingSession($slug: String!, $num: String!) {
  startReadingSessionBySlugAndNum(input: {slug: $slug, num: $num}) {
    __typename
    ... on SessionStarted { publicationMetadata { pages } }
  }
}
"""


class Config(ChallengeSolverConfig):
    use_flaresolverr: bool = Field(True, description="ono.live requires solving an AWS WAF challenge")
    solver_wait_seconds: int = Field(10, ge=0, le=60, description="Seconds FlareSolverr waits for the AWS WAF challenge to complete")
    catalogue_ttl_hours: int = Field(6, ge=1, description="How long the series index used for searches is cached")


def _date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        pass
    try:  # "Tue Dec 01 2026 23:00:00 GMT+0000 (Coordinated Universal Time)"
        return parsedate_to_datetime(re.sub(r"\s*\(.*\)$", "", value).replace("GMT", "").strip() + " +0000")
    except (TypeError, ValueError):
        return None


def parse_listing(page: str) -> list[CatalogEntry]:
    """Series cards of ranking / calendar pages."""
    flight = next_flight(page) or page
    entries: dict[str, CatalogEntry] = {}
    for kind, slug, rest in find_all(r'"href":"/([a-z-]+)/([a-z0-9-]+)"(.{0,1500})', flight):
        if kind not in ("webtoon", "manga", "bd", "comics") or slug in entries:
            continue
        cover = (re.search(r'url\((https://catalog\.ono\.live/[^)]+)\)', rest) or [None, None])[1]
        title = (re.search(r'"aria-label":"(.*?) - ONO', rest) or re.search(r'"alt":"([^"]+)"', rest) or [None, None])[1]
        if not title:
            continue
        entries[slug] = CatalogEntry(
            remote_id=f"{kind}/{slug}",
            title=title,
            url=f"{SITE}/{kind}/{slug}",
            cover_url=cover,
            media_type=CONTENT_TYPES.get(kind.upper(), MediaType.WEBTOON),
            language="fr",
        )
    # Home / calendar pages embed plain JSON objects describing each series.
    for raw in find_all(r'\{[^{}]*"slug":"[a-z0-9-]+"[^{}]*\}', flight):
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        slug, title, content_type = item.get("slug"), item.get("title"), item.get("contentType")
        if not (slug and title and content_type) or slug in entries:
            continue
        kind = "webtoon" if content_type == "WEBTOON" else content_type.lower()
        entries[slug] = CatalogEntry(
            remote_id=f"{kind}/{slug}",
            title=title,
            url=f"{SITE}/{kind}/{slug}",
            cover_url=item.get("imageUrl") or item.get("thumbnail"),
            media_type=CONTENT_TYPES.get(content_type, MediaType.WEBTOON),
            language="fr",
            genres=[item["genre"]] if item.get("genre") else [],
        )
    return list(entries.values())


def parse_series(page: str, remote_id: str) -> RemoteWork:
    flight = next_flight(page)
    series = json_object_at(flight, "series")
    if not isinstance(series, dict) or not series.get("title"):
        raise NotFoundError(f"No series data found on {SITE}/{remote_id}")
    language = ((series.get("language") or {}).get("label") or "fr").lower()
    chapters: list[RemoteChapter] = []
    kind = BookKind.EPISODE if series.get("contentType") == "WEBTOON" else BookKind.CHAPTER
    for element in series.get("seriesElements") or []:
        free = str(element.get("price")) == "0" and not any(
            element.get(key) for key in ("locked", "isLocked", "isPremium", "waitAndRead", "isWaitAndRead")
        )
        chapters.append(
            RemoteChapter(
                remote_id=element["id"],
                kind=kind,
                number=str(element.get("num")) if element.get("num") is not None else None,
                title=element.get("title"),
                language=language,
                url=f"{SITE}/{remote_id}",
                downloadable=free and element.get("num") is not None,
                format=FileFormat.IMAGES if free else None,
                quality={"price": element.get("price"), "free": free},
            )
        )
    for element in series.get("upcomingSeriesElements") or []:
        chapters.append(
            RemoteChapter(
                remote_id=element["id"],
                kind=kind,
                number=str(element.get("num")) if element.get("num") is not None else None,
                title=element.get("title"),
                language=language,
                published_at=_date(element.get("releaseDate")),
                url=f"{SITE}/{remote_id}",
                downloadable=False,
                quality={"upcoming": True},
            )
        )
    authors = [c.get("name") for c in series.get("contributors") or [] if c.get("name")]
    return RemoteWork(
        remote_id=remote_id,
        title=series["title"],
        url=f"{SITE}/{remote_id}",
        cover_url=series.get("cover"),
        media_type=CONTENT_TYPES.get(series.get("contentType") or "", MediaType.WEBTOON),
        language=language,
        authors=authors,
        genres=[g.get("label") for g in series.get("genres") or [] if g.get("label")],
        status=STATUS.get(series.get("publicationStatus") or "", PublicationStatus.UNKNOWN),
        summary=series.get("summary") or series.get("punchline"),
        chapters=chapters,
    )


class OnoSource(Plugin, SourceProvider):
    manifest = PluginManifest(
        id="ono_source",
        name="ONO",
        version="1.0.1",
        description="ONO (ono.live) French webtoon & manga catalogue: rankings, series metadata, new and upcoming episodes. Requires FlareSolverr (AWS WAF).",
        author="Panel",
        homepage="https://www.ono.live/",
        license="MIT",
        permissions=(Permission.NETWORK, Permission.FILESYSTEM_WRITE),
        tags=("webtoon", "catalogue", "fr"),
    )
    config_model = Config
    media_types: ClassVar = frozenset({MediaType.WEBTOON, MediaType.MANGA, MediaType.MANHWA})
    languages: ClassVar = frozenset({"fr"})
    supports_download: ClassVar = True
    supports_browse: ClassVar = True

    config: Config

    async def setup(self) -> None:
        self.ctx.http.set_rate_limit(1)
        self.web = WebSession(self.ctx, self.config, wait_seconds=self.config.solver_wait_seconds)

    async def test(self) -> TestResult:
        page = await self.browse(BrowseKind.POPULAR)
        return TestResult(ok=bool(page.entries), message=f"{len(page.entries)} series in the ONO ranking")

    async def _index(self) -> list[CatalogEntry]:
        cached = await self.ctx.cache.get("index")
        if cached:
            return [CatalogEntry.model_validate(e) for e in cached]
        entries: dict[str, CatalogEntry] = {}
        for path in ("/classement-webtoon/tout", "/calendrier-webtoon", "/"):
            try:
                for entry in parse_listing(await self.web.get(SITE + path)):
                    entries.setdefault(entry.remote_id, entry)
            except NotFoundError:
                continue
        values = list(entries.values())
        await self.ctx.cache.set("index", [e.model_dump(mode="json") for e in values], ttl_seconds=self.config.catalogue_ttl_hours * 3600)
        return values

    async def search(self, query: str, *, page: int = 1, filters: dict[str, Any] | None = None) -> CatalogPage:
        needle = normalize_title(query)
        entries = [e for e in await self._index() if needle in normalize_title(e.title) or needle.replace(" ", "-") in e.remote_id]
        return CatalogPage(entries=entries, page=1, has_next=False)

    async def browse(self, kind: BrowseKind = BrowseKind.LATEST, *, page: int = 1, filters: dict[str, Any] | None = None) -> CatalogPage:
        path = "/classement-webtoon/tout" if kind == BrowseKind.POPULAR else "/calendrier-webtoon"
        return CatalogPage(entries=parse_listing(await self.web.get(SITE + path)), page=1, has_next=False)

    async def resolve_url(self, url: str) -> str | None:
        if "ono.live" not in urlparse(url).netloc:
            return None
        match = _SERIES_URL.search(url)
        return f"{match.group(1)}/{match.group(2)}" if match else None

    async def get_work(self, remote_id: str) -> RemoteWork:
        return parse_series(await self.web.get(f"{SITE}/{remote_id}"), remote_id)

    async def list_chapters(self, remote_id: str) -> list[RemoteChapter]:
        return (await self.get_work(remote_id)).chapters

    async def download(self, work_id: str, chapter: RemoteChapter, dest_dir: Path, progress: ProgressCallback) -> DownloadResult:
        work = _WORK_ID.fullmatch(work_id)
        if not work or not chapter.downloadable or not chapter.quality.get("free") or not chapter.number:
            raise UnsupportedOperation("This ONO episode is unavailable for anonymous reading")
        response = await self.ctx.http.post(
            "https://ws.ono.live/graphql",
            json={
                "query": _READING_QUERY,
                "operationName": "PublicReadingSession",
                "variables": {"slug": work.group(1), "num": chapter.number},
            },
            headers={**ANONYMOUS, "Origin": SITE, "Accept": "application/json"},
            follow_redirects=False,
        )
        if response.status_code != 200 or "json" not in response.headers.get("content-type", ""):
            raise UnsupportedOperation("The ONO reader refused access")
        result = response.json()
        payload = ((result.get("data") or {}).get("startReadingSessionBySlugAndNum") or {})
        if payload.get("__typename") != "SessionStarted":
            raise UnsupportedOperation("ONO did not grant an anonymous reading session")
        pages = (payload.get("publicationMetadata") or {}).get("pages")
        if not isinstance(pages, list) or not all(isinstance(url, str) for url in pages):
            raise UnsupportedOperation("ONO did not return a readable page list")
        return await download_images(self.ctx.http, pages, ("ono.live", "cloudfront.net"), dest_dir, progress)
