"""OPDS 1.2 (Atom) and OPDS 2.0 (JSON) feed parsing into one neutral model."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import quote, urljoin
from xml.etree import ElementTree as ET

ATOM = "{http://www.w3.org/2005/Atom}"
DC = "{http://purl.org/dc/terms/}"
DC11 = "{http://purl.org/dc/elements/1.1/}"
OPENSEARCH = "{http://a9.com/-/spec/opensearch/1.1/}"
ACQUISITION = "http://opds-spec.org/acquisition"
IMAGE_RELS = (
    "http://opds-spec.org/image",
    "http://opds-spec.org/cover",
    "http://opds-spec.org/image/thumbnail",
)

MIME_FORMATS = {
    "application/vnd.comicbook+zip": "cbz",
    "application/x-cbz": "cbz",
    "application/zip": "cbz",
    "application/x-zip-compressed": "cbz",
    "application/vnd.comicbook-rar": "cbr",
    "application/x-cbr": "cbr",
    "application/x-rar-compressed": "cbr",
    "application/vnd.rar": "cbr",
    "application/x-cb7": "cb7",
    "application/x-7z-compressed": "cb7",
    "application/epub+zip": "epub",
    "application/pdf": "pdf",
}
#: Preferred acquisition formats, best first.
FORMAT_PREFERENCE = ["cbz", "epub", "pdf", "cbr", "cb7"]


def format_for_mime(mime: str | None) -> str | None:
    if not mime:
        return None
    return MIME_FORMATS.get(mime.split(";", 1)[0].strip().lower())


@dataclass
class Acquisition:
    href: str
    mime: str | None = None
    rel: str = ACQUISITION
    title: str | None = None

    @property
    def format(self) -> str | None:
        return format_for_mime(self.mime)


@dataclass
class Entry:
    id: str
    title: str
    authors: list[str] = field(default_factory=list)
    summary: str | None = None
    language: str | None = None
    updated: datetime | None = None
    cover: str | None = None
    categories: list[str] = field(default_factory=list)
    acquisitions: list[Acquisition] = field(default_factory=list)
    #: Link to a sub-feed (navigation entry, or a series' feed).
    navigation: str | None = None
    #: Link to the full entry document (OPDS 1 ``type=entry``).
    alternate: str | None = None
    series: str | None = None
    position: str | None = None

    def best_acquisition(self) -> Acquisition | None:
        def rank(a: Acquisition) -> int:
            fmt = a.format
            return FORMAT_PREFERENCE.index(fmt) if fmt in FORMAT_PREFERENCE else len(FORMAT_PREFERENCE)

        candidates = [a for a in self.acquisitions if a.rel in (ACQUISITION, f"{ACQUISITION}/open-access")]
        candidates = candidates or self.acquisitions
        return min(candidates, key=rank) if candidates else None


@dataclass
class Feed:
    url: str
    title: str = ""
    entries: list[Entry] = field(default_factory=list)
    links: list[dict[str, str]] = field(default_factory=list)

    def link(self, *rels: str, mime_contains: str | None = None) -> dict[str, str] | None:
        for link in self.links:
            if link.get("rel") in rels and (
                mime_contains is None or mime_contains in (link.get("type") or "")
            ):
                return link
        return None


def parse_feed(url: str, content: bytes, content_type: str | None = None) -> Feed:
    text_start = content.lstrip()[:1]
    if (content_type and "json" in content_type) or text_start in (b"{", b"["):
        return parse_opds2(url, json.loads(content))
    return parse_atom(url, content)


# --------------------------------------------------------------------------- #
# OPDS 1.x (Atom)
# --------------------------------------------------------------------------- #


def _atom_links(base: str, element: ET.Element) -> list[dict[str, str]]:
    links = []
    for link in element.findall(f"{ATOM}link"):
        href = link.get("href")
        if not href:
            continue
        links.append(
            {
                "href": urljoin(base, href),
                "rel": link.get("rel") or "alternate",
                "type": link.get("type") or "",
                "title": link.get("title") or "",
            }
        )
    return links


def parse_atom(url: str, content: bytes) -> Feed:
    root = ET.fromstring(content)
    if root.tag == f"{ATOM}entry":
        return Feed(url=url, title=root.findtext(f"{ATOM}title", ""), entries=[_atom_entry(url, root)])
    feed = Feed(url=url, title=(root.findtext(f"{ATOM}title") or "").strip(), links=_atom_links(url, root))
    feed.entries = [_atom_entry(url, element) for element in root.findall(f"{ATOM}entry")]
    return feed


def _atom_entry(base: str, element: ET.Element) -> Entry:
    links = _atom_links(base, element)
    entry = Entry(
        id=(element.findtext(f"{ATOM}id") or "").strip(),
        title=(element.findtext(f"{ATOM}title") or "").strip(),
        authors=[
            (a.findtext(f"{ATOM}name") or "").strip()
            for a in element.findall(f"{ATOM}author")
            if a.findtext(f"{ATOM}name")
        ],
        summary=(element.findtext(f"{ATOM}summary") or element.findtext(f"{ATOM}content") or "").strip()
        or None,
        language=element.findtext(f"{DC}language") or element.findtext(f"{DC11}language"),
        updated=_parse_time(element.findtext(f"{ATOM}updated") or element.findtext(f"{DC}issued")),
        categories=[
            c.get("label") or c.get("term") or ""
            for c in element.findall(f"{ATOM}category")
            if c.get("label") or c.get("term")
        ],
    )
    for link in links:
        rel, mime = link["rel"], link["type"]
        if rel.startswith(ACQUISITION):
            entry.acquisitions.append(
                Acquisition(href=link["href"], mime=mime or None, rel=rel, title=link["title"] or None)
            )
        elif rel in IMAGE_RELS[:2] and not entry.cover:
            entry.cover = link["href"]
        elif rel == IMAGE_RELS[2] and not entry.cover:
            entry.cover = link["href"]
        elif "type=entry" in mime and rel == "alternate":
            entry.alternate = link["href"]
        elif "application/atom+xml" in mime and not entry.navigation:
            entry.navigation = link["href"]
    if not entry.id:
        entry.id = entry.alternate or entry.navigation or entry.title
    return entry


# --------------------------------------------------------------------------- #
# OPDS 2.0 (JSON)
# --------------------------------------------------------------------------- #


def _json_links(base: str, links: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    out = []
    for link in links or []:
        if not link.get("href"):
            continue
        rels = link.get("rel") or "alternate"
        for rel in rels if isinstance(rels, list) else [rels]:
            out.append(
                {
                    "href": urljoin(base, link["href"]),  # also fine for templated hrefs
                    "rel": rel,
                    "type": link.get("type") or "",
                    "title": link.get("title") or "",
                    "templated": "true" if link.get("templated") else "",
                }
            )
    return out


def _contributors(value: Any) -> list[str]:
    items = value if isinstance(value, list) else [value] if value else []
    out = []
    for item in items:
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict) and item.get("name"):
            name = item["name"]
            out.append(name if isinstance(name, str) else next(iter(name.values()), ""))
    return [n for n in out if n]


def _localized(value: Any) -> str:
    if isinstance(value, dict):
        return str(next(iter(value.values()), ""))
    return str(value or "")


def parse_opds2(url: str, data: dict[str, Any]) -> Feed:
    feed = Feed(
        url=url,
        title=_localized((data.get("metadata") or {}).get("title")),
        links=_json_links(url, data.get("links")),
    )
    if (
        "publications" not in data
        and "navigation" not in data
        and "groups" not in data
        and data.get("metadata")
        and data.get("links")
    ):
        # A single publication document.
        feed.entries.append(_json_publication(url, data))
        return feed
    sections = [data] + list(data.get("groups") or [])
    for section in sections:
        for nav in section.get("navigation") or []:
            if nav.get("href"):
                href = urljoin(url, nav["href"])
                feed.entries.append(
                    Entry(id=href, title=_localized(nav.get("title")) or href, navigation=href)
                )
        for publication in section.get("publications") or []:
            feed.entries.append(_json_publication(url, publication))
    return feed


def _json_publication(base: str, publication: dict[str, Any]) -> Entry:
    meta = publication.get("metadata") or {}
    links = _json_links(base, publication.get("links"))
    belongs = (meta.get("belongsTo") or {}).get("series")
    series = belongs[0] if isinstance(belongs, list) and belongs else belongs
    entry = Entry(
        id=str(meta.get("identifier") or ""),
        title=_localized(meta.get("title")),
        authors=_contributors(meta.get("author")),
        summary=meta.get("description"),
        language=meta.get("language") if isinstance(meta.get("language"), str) else None,
        updated=_parse_time(meta.get("modified") or meta.get("published")),
        categories=[
            _localized(s.get("name") if isinstance(s, dict) else s) for s in meta.get("subject") or []
        ]
        if isinstance(meta.get("subject"), list)
        else [],
        series=_localized(series.get("name"))
        if isinstance(series, dict)
        else (series if isinstance(series, str) else None),
        position=str(series.get("position"))
        if isinstance(series, dict) and series.get("position") is not None
        else None,
    )
    for image in publication.get("images") or []:
        if image.get("href"):
            entry.cover = urljoin(base, image["href"])
            break
    for link in links:
        if link["rel"].startswith(ACQUISITION):
            entry.acquisitions.append(
                Acquisition(
                    href=link["href"], mime=link["type"] or None, rel=link["rel"], title=link["title"] or None
                )
            )
        elif link["rel"] == "self":
            entry.alternate = link["href"]
        elif "opds+json" in link["type"] and not entry.navigation:
            entry.navigation = link["href"]
    if not entry.id:
        entry.id = entry.alternate or entry.title
    return entry


# --------------------------------------------------------------------------- #
# Search templates
# --------------------------------------------------------------------------- #


def expand_template(template: str, values: dict[str, str]) -> str:
    """Minimal URI template expansion (``{var}``, ``{?a,b}``, OpenSearch ``{var?}``)."""

    def replace(match: re.Match[str]) -> str:
        expr = match.group(1)
        if expr.startswith("?") or expr.startswith("&"):
            names = [n.strip() for n in expr[1:].split(",")]
            pairs = [f"{n}={quote(values[n], safe='')}" for n in names if values.get(n)]
            return (expr[0] + "&".join(pairs)) if pairs else ""
        name = expr.rstrip("?").split(":")[-1]  # OpenSearch: {searchTerms}, {startPage?}, {atom:author?}
        return quote(values.get(name, ""), safe="")

    return re.sub(r"\{([^}]+)\}", replace, template)


def opensearch_template(content: bytes) -> str | None:
    root = ET.fromstring(content)
    best = None
    for url in root.iter(f"{OPENSEARCH}Url"):
        mime = url.get("type") or ""
        template = url.get("template")
        if not template:
            continue
        if "atom+xml" in mime or "opds" in mime:
            return template
        best = best or template
    return best


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
