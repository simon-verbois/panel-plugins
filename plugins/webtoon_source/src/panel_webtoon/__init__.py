"""WEBTOON (webtoons.com) catalogue: search, browse, series details and episode tracking.

Panel tracks WEBTOON series and can import pages exposed by the anonymous web reader.

* Search / browse parse the public pages (``/search``, ``/originals``, ``/ranking``).
* Episodes come from the JSON endpoint used by the mobile site
  (``m.webtoons.com/api/v1/{webtoon|canvas}/{title_no}/episodes``).
* Remote ids are the series list path, e.g. ``fr/fantasy/tower-of-god/list?title_no=1832``.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, ClassVar, Literal
from urllib.parse import parse_qs, urljoin, urlparse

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
    SourceFixture,
    SourceProvider,
    TestResult,
    UnsupportedOperation,
)
from panel.sdk.plugin import PluginConfig
from panel.sdk.reader import allowed_url, download_images, public_request
from panel.sdk.vocabulary import CHAPTER_WORDS, EPISODE_WORDS, parse_status, pattern
from panel.sdk.web import WebSession, find, find_all, html_text, meta
from pydantic import Field

SITE = "https://www.webtoons.com"
MOBILE_API = "https://m.webtoons.com/api/v1"
LANGUAGES = {"en": "en", "fr": "fr", "es": "es", "de": "de", "id": "id", "th": "th", "zh-hant": "zh-hant"}
_LIST_PATH = re.compile(r"(?:https?://(?:www|m)\.webtoons\.com/)?/?([a-z-]+/[a-z0-9-]+/[^/?#]+/list\?title_no=\d+)", re.I)
_EPISODE_NUMBER = re.compile(rf"(?<![^\W_])(?:{pattern(EPISODE_WORDS)}|{pattern(CHAPTER_WORDS)}|#)\.?\s*(\d+(?:\.\d+)?)", re.I)


class Config(PluginConfig):
    language: Literal["en", "fr", "es", "de", "id", "th", "zh-hant"] = Field("fr", description="Catalogue language")
    include_canvas: bool = Field(False, description="Include CANVAS (self-published) series in searches")


def list_path(url_or_id: str) -> str | None:
    match = _LIST_PATH.search(url_or_id)
    return match.group(1) if match else None


def title_no(remote_id: str) -> str:
    match = re.search(r"title_no=(\d+)", remote_id)
    if not match:
        raise NotFoundError(f"Invalid WEBTOON id: {remote_id}")
    return match.group(1)


def is_canvas(remote_id: str) -> bool:
    return "/canvas/" in f"/{remote_id}" or "/challenge/" in f"/{remote_id}"


def parse_cards(page: str) -> list[CatalogEntry]:
    """Series cards used by search, originals and ranking pages."""
    entries: list[CatalogEntry] = []
    seen: set[str] = set()
    for href, body in find_all(r'<a href="([^"]*list\?title_no=\d+)"[^>]*>(.*?)</a>', page):
        remote_id = list_path(href)
        if not remote_id or remote_id in seen:
            continue
        title = html_text(find(r'<(?:strong|p) class="(?:title|subj)">(.*?)</(?:strong|p)>', body))
        if not title:
            title = html_text(find(r'alt="([^"]+)"', body))
        if not title:
            continue
        seen.add(remote_id)
        author = html_text(find(r'<div class="author">(.*?)</div>', body))
        genre = html_text(find(r'<div class="genre[^"]*">(.*?)</div>', body))
        entries.append(
            CatalogEntry(
                remote_id=remote_id,
                title=title,
                url=f"{SITE}/{remote_id}",
                cover_url=find(r'<img[^>]+src="([^"]+)"', body),
                media_type=MediaType.WEBTOON,
                language=remote_id.split("/", 1)[0],
                authors=[a.strip() for a in author.split("/") if a.strip()] if author else [],
                genres=[genre] if genre else [],
            )
        )
    return entries


def parse_series(page: str, remote_id: str) -> RemoteWork:
    title = html_text(find(r'<h1 class="subj[^"]*">(.*?)</h1>', page)) or meta(page, "og:title") or remote_id
    summary = html_text(find(r'<p class="summary">(.*?)</p>', page)) or meta(page, "og:description")
    genres = [html_text(g) for g in find_all(r'<h2 class="genre[^"]*">(.*?)</h2>', page)]
    author_block = find(r'<div class="author_area">(.*?)</div>', page) or ""
    author_block = re.sub(r"<button.*?</button>", "", author_block, flags=re.S)
    authors = [a.strip(" .…") for a in re.split(r"[,/\n]", html_text(author_block))]
    authors = list(dict.fromkeys(a for a in authors if a and a.lower() not in ("author info", "infos auteur")))
    day_info = find(r'<p class="day_info">(.*?)</p>', page) or ""
    # A running series shows its release day instead of a status; Indonesian pages only mark finished ones with an icon.
    status = parse_status(html_text(day_info)) or (PublicationStatus.ENDED if "ico_completed" in day_info else PublicationStatus.ONGOING)
    return RemoteWork(
        remote_id=remote_id,
        title=title,
        url=f"{SITE}/{remote_id}",
        cover_url=meta(page, "og:image"),
        media_type=MediaType.WEBTOON,
        language=remote_id.split("/", 1)[0],
        authors=authors,
        genres=genres,
        status=status,
        summary=summary,
    )


def parse_episodes(data: dict[str, Any], language: str | None) -> list[RemoteChapter]:
    chapters: list[RemoteChapter] = []
    for item in (data.get("result") or {}).get("episodeList") or []:
        episode_no = item.get("episodeNo")
        if episode_no is None:
            continue
        title = item.get("episodeTitle") or ""
        # The position in the list is reliable; the displayed number may restart per season.
        published = item.get("exposureDateMillis")
        url = urljoin(SITE, item["viewerLink"]) if item.get("viewerLink") else None
        downloadable = bool(url and allowed_url(url, ("webtoons.com",))) and not any(
            item.get(flag) for flag in ("isLocked", "isPaid", "isFastPass", "isAdPass", "isDailyPass", "appOnly")
        )
        chapters.append(
            RemoteChapter(
                remote_id=str(episode_no),
                kind=BookKind.EPISODE,
                number=str(episode_no),
                title=title,
                language=language,
                published_at=datetime.fromtimestamp(published / 1000, UTC) if published else None,
                url=url,
                downloadable=downloadable,
                format=FileFormat.IMAGES if downloadable else None,
                quality={"displayed_number": (_EPISODE_NUMBER.search(title) or [None, None])[1]} if title else {},
            )
        )
    return chapters


class _ViewerImages(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "img":
            return
        attributes = dict(attrs)
        url = attributes.get("data-url")
        if "_images" in (attributes.get("class") or "").split() and url:
            self.urls.append(urljoin(SITE, url.strip()))


class WebtoonSource(Plugin, SourceProvider):
    manifest = PluginManifest(
        id="webtoon_source",
        name="WEBTOON",
        version="1.0.4",
        description="WEBTOON catalogue, episode tracking and imports from the public web reader.",
        author="Panel",
        homepage="https://www.webtoons.com/",
        license="MIT",
        permissions=(Permission.NETWORK, Permission.FILESYSTEM_WRITE),
        tags=("webtoon", "catalogue"),
    )
    config_model = Config
    auto_instance = True
    media_types: ClassVar = frozenset({MediaType.WEBTOON, MediaType.MANHWA})
    languages: ClassVar = frozenset(LANGUAGES)
    supports_download: ClassVar = True
    fixture = SourceFixture(remote_id="fr/fantasy/tower-of-god/list?title_no=1832", title="Tower of God")
    supports_browse: ClassVar = True
    image_referer: ClassVar = "https://www.webtoons.com/"
    image_hosts: ClassVar = ("pstatic.net",)

    config: Config

    async def setup(self) -> None:
        self.ctx.http.set_rate_limit(2)
        self.web = WebSession(self.ctx)

    async def _page(self, url: str, params: dict[str, Any] | None = None) -> str:
        return await self.web.get(url, params=params)

    def _language(self, filters: dict[str, Any] | None) -> str:
        language = (filters or {}).get("language") or self.config.language
        return language if language in LANGUAGES else self.config.language

    async def test(self) -> TestResult:
        page = await self.browse(BrowseKind.POPULAR)
        return TestResult(ok=bool(page.entries), message=f"{len(page.entries)} series in the {self.config.language} ranking")

    async def search(self, query: str, *, page: int = 1, filters: dict[str, Any] | None = None) -> CatalogPage:
        language = self._language(filters)
        params = {"keyword": query}
        if page > 1:
            params["page"] = str(page)
        html_page = await self._page(f"{SITE}/{language}/search", params)
        entries = parse_cards(html_page)
        if not self.config.include_canvas:
            entries = [e for e in entries if not is_canvas(e.remote_id)]
        return CatalogPage(entries=entries, page=page, has_next=False)

    async def browse(self, kind: BrowseKind = BrowseKind.LATEST, *, page: int = 1, filters: dict[str, Any] | None = None) -> CatalogPage:
        language = self._language(filters)
        if kind == BrowseKind.POPULAR:
            html_page = await self._page(f"{SITE}/{language}/ranking")
        else:
            html_page = await self._page(f"{SITE}/{language}/originals", {"sortOrder": "UPDATE"})
        return CatalogPage(entries=parse_cards(html_page), page=1, has_next=False)

    async def resolve_url(self, url: str) -> str | None:
        if "webtoons.com" not in urlparse(url).netloc:
            return None
        return list_path(url)

    async def get_work(self, remote_id: str) -> RemoteWork:
        path = list_path(remote_id) or remote_id
        page = await self._page(f"{SITE}/{path}")
        work = parse_series(page, path)
        work.chapters = await self.list_chapters(path)
        return work

    async def list_chapters(self, remote_id: str) -> list[RemoteChapter]:
        kind = "canvas" if is_canvas(remote_id) else "webtoon"
        response = await public_request(
            self.ctx, f"{MOBILE_API}/{kind}/{title_no(remote_id)}/episodes",
            params={"pageSize": 30000},
            headers={"Referer": "https://m.webtoons.com/"},
        )
        return parse_episodes(response.json(), remote_id.split("/", 1)[0])

    async def download(self, work_id: str, chapter: RemoteChapter, dest_dir: Path, progress: ProgressCallback) -> DownloadResult:
        current = next((item for item in await self.list_chapters(work_id) if item.remote_id == chapter.remote_id), None)
        if not current or not current.downloadable or not current.url:
            raise UnsupportedOperation("The WEBTOON episode is unavailable in the public reader")
        viewer = urlparse(current.url)
        query = parse_qs(viewer.query)
        if not viewer.path.endswith("/viewer") or query.get("title_no") != [title_no(work_id)] or query.get("episode_no") != [current.remote_id]:
            raise UnsupportedOperation("WEBTOON returned an invalid episode URL")
        response = await public_request(self.ctx, current.url)
        if response.status_code != 200:
            raise UnsupportedOperation("The WEBTOON web reader refused access")
        parser = _ViewerImages()
        parser.feed(response.text)
        return await download_images(
            self.ctx, parser.urls, self.image_hosts, dest_dir, progress,
            referer=f"{viewer.scheme}://{viewer.netloc}/",
        )
