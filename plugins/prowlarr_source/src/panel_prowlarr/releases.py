"""What a release name says: title, volumes, language and format.

``"Yasuhisa.Hara.2006.Kingdom.T01-T69.FR.EPUB-TEAM"`` -> Kingdom, volumes 1 to 69, French, EPUB.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Any

from panel.sdk import FileFormat
from panel.sdk.utils import normalize_title
from panel.sdk.vocabulary import CHAPTER_WORDS, VOLUME_WORDS, pattern

#: Preferred first when a release offers several formats.
FORMATS = (FileFormat.CBZ, FileFormat.CBR, FileFormat.CB7, FileFormat.EPUB, FileFormat.PDF)

HEALTHY_SEEDERS = 5
#: Releases of this size are told apart only by steps of this many bytes (as Sonarr and Radarr do).
SIZE_STEP = 200 * 1024 * 1024
#: What Prowlarr gives an indexer nobody ranked.
DEFAULT_INDEXER_PRIORITY = 25

#: This parser only knows how French and English releases are written: ranges, tags, editions.
_LANGS = ("en", "fr")
_PREFIX = rf"(?:{pattern(VOLUME_WORDS, *_LANGS, plural=True)}|t|v)"
_NUMBER = r"[\s\[(]*(?:n?[#°])?\s*(\d{1,3})(?!\d)"
VOLUMES_RE = re.compile(
    rf"(?<![^\W_]){_PREFIX}{_NUMBER}"
    rf"(?:\s*(?:-|–|à|a|to|au|&|et)\s*{_PREFIX}?{_NUMBER}|\s+{_PREFIX}{_NUMBER})?",  # noqa: RUF001 (en dash in names)
    re.IGNORECASE,
)
_CHAPTER_WORD = pattern(CHAPTER_WORDS, *_LANGS, plural=True)
#: "Chapitres 1111 à 1137", "C0251": a lone C needs the three or four digits teams write.
CHAPTERS_RE = re.compile(
    rf"(?<![^\W_])(?:{_CHAPTER_WORD}|c(?=\d{{3,4}}(?!\d)))\s*(?:n?[#°])?\s*(\d{{1,4}})(?!\d)"
    rf"(?:\s*(?:-|–|à|a|to|au)\s*(?:{_CHAPTER_WORD}|c)?\s*(\d{{1,4}})(?!\d))?",  # noqa: RUF001 (en dash in names)
    re.IGNORECASE,
)
#: "(01-104)", "[1 à 41]": a bare range is only trusted between brackets.
_BARE_RANGE_RE = re.compile(r"[\[(](?:(\d{2,3})\s*-\s*(\d{2,3})|(\d{1,3})\s*à\s*(\d{1,3}))(?!\d)")
_INTEGRAL = r"(?:int[ée]gral\w*|compl[eè]te?)"
#: "Intégrale 27 tomes": how many volumes there are, hence which ones.
_COUNT_RE = re.compile(rf"(?:\b{_INTEGRAL}\W{{0,3}})?(?<![\w°#])(\d{{1,3}})\s+tomes\b(?!\s*\d)", re.IGNORECASE)
#: "Zetman.[INTEGRALE].FR": everything, but only its file list tells what.
_INTEGRAL_RE = re.compile(rf"\b{_INTEGRAL}\b", re.IGNORECASE)
_ARTICLE_RE = re.compile(r"^(.*?)\s*\((l'|le|la|les|the)\)\s*$", re.IGNORECASE)
#: Words around a title that say nothing about the work.
_NOISE = frozenset("fr vf french integral integrale int pack complet complete tome tomes manga ebook ebooks officiel officiels hs and et".split())
#: "Blacksad - Intégrale - T01" is an omnibus, not volume 1.
_OMNIBUS = frozenset({"integral", "integrale", "int"})
#: Words that make it another edition or another work, whoever wrote it.
_VARIANT = frozenset(
    "edition deluxe luxe perfect ultime ultimate star collector original originale colossale black super saga gaiden spin off side story stories "
    "zero roman novel light anthologie artbook guide fanbook color colour colored couleur couleurs".split()
)
_EXTENSION_RE = re.compile(r"\.(?:cb[zr7]|zip|rar|7z|epub|pdf)$", re.IGNORECASE)
_GROUP_RE = re.compile(r"\[[^\[\]]*\]|\([^()]*\)")
_LEADING_RE = re.compile(r"^\s*(?:mangas?|bd|comics?)\s*-\s*", re.IGNORECASE)
_EDITION_RE = re.compile(r"[\s-]*\b(?:[ée]dition originale)\s*$", re.IGNORECASE)
#: Colour editions are another work, even when only a tag or the team tells them apart.
_COLOUR_RE = re.compile(r"couleurs?\b|colou?r|chromatique", re.IGNORECASE)
#: So are the novels, often tagged "(Roman)" only.
_NOVEL_RE = re.compile(r"\b(?:roman|(?:light\W?)?novel)\b", re.IGNORECASE)
_TRIM = " -–:,|"  # noqa: RUF001 (en dash in names)
_YEAR = r"(?:19[5-9]\d|20[0-3]\d)"
_AUTHOR_YEAR_RE = re.compile(rf"^\S.*?\s{_YEAR}\s+(?=\S)")
_TRAILING_YEAR_RE = re.compile(rf"\s+{_YEAR}\s*$")
#: "(v01-v25) (Digital)": how English releases are written, and only them.
_ENGLISH_RE = re.compile(r"\bv\d{2,3}\b.*\(Digital\b", re.IGNORECASE)
_LANGUAGES = (
    (None, re.compile(r"\bmulti\b", re.IGNORECASE)),
    ("fr", re.compile(r"\b(?:fr|vf|vff|french|truefrench|fran[cç]ais)\b", re.IGNORECASE)),
    ("en", re.compile(r"\b(?i:eng|english)\b|\bEN\b")),
)


@dataclass(frozen=True)
class Release:
    guid: str
    name: str
    titles: tuple[str, ...]
    first: int
    last: int
    language: str | None
    format: FileFormat | None
    seeders: int
    indexer: str
    download_url: str = field(repr=False)  # carries the Prowlarr API key
    info_url: str | None = None
    published: str | None = None
    size: int | None = None
    #: What follows the title: volumes, author, year, format, team...
    tail: str = field(default="", repr=False)
    #: ``first`` and ``last`` are chapters, not volumes.
    chapters: bool = False
    #: A complete pack that does not say which volumes it holds.
    unnumbered: bool = False
    #: Volumes read in the file list of such a pack.
    listed: frozenset[int] = frozenset()
    #: Prowlarr's priority of the indexer: the lower, the better.
    priority: int = DEFAULT_INDEXER_PRIORITY
    #: Carries the title but looks like another edition (colours, Black Edition...): only offered for a manual choice.
    related: bool = False

    @property
    def numbers(self) -> frozenset[int]:
        return self.listed or frozenset(range(self.first, self.last + 1))

    def covers(self, number: int) -> bool:
        return number in self.numbers

    def matches(self, title: str) -> bool:
        wanted = _keys(title)
        return any("".join(_words(t)) in wanted for t in self.titles)

    @property
    def rank(self) -> tuple[Any, ...]:
        """Best release first, in the order Radarr and Sonarr compare: format, indexer priority, seeders, then size.

        Seeders count by order of magnitude (``round(log10)``: 4 to 31 are alike, 32 to 316 too), so that 184 or
        41 hardly matters when both are plentiful. A single volume comes before a pack of the same standing,
        then the larger release (steps of 200 MB), then the more seeded one.
        """
        fmt = FORMATS.index(self.format) if self.format in FORMATS else len(FORMATS)
        crowd = round(math.log10(self.seeders)) if self.seeders > 0 else 0
        pack = self.unnumbered or len(self.numbers) > 1
        return (fmt, self.priority, -crowd, pack, -((self.size or 0) // SIZE_STEP), -self.seeders)


def _words(title: str) -> list[str]:
    return normalize_title(title.replace("×", " x ")).split()  # noqa: RUF001 (SPY×FAMILY)


def _keys(title: str) -> set[str]:
    """How a title may be written in a release: spaces vary, and some teams drop accented letters ("Rincarne")."""
    plain = title.replace("×", " x ").replace("’", "'")  # noqa: RUF001
    return {key for t in (plain, re.sub(r"[^\x00-\x7f]", "", plain)) if (key := "".join(_words(t)))}


def releases_of(releases: list[Release], *titles: str, aliases: tuple[str, ...] | list[str] = ()) -> list[Release]:
    """The releases of exactly this work, whichever of its ``titles`` they use, or two at once ("Kimetsu no Yaiba | Demon Slayer").

    Some names glue the author to the title ("Zetman Masakazu Katsura", "Gege Akutami : Jujutsu
    Kaisen"). Extra words are accepted when the releases carrying the bare title also have them
    after the volume number: "Kingdom of Knowledge" is never "Kingdom". Another name of the work
    (``aliases``, the synonyms of its metadata) may also be glued to the title: "Red Eyes Sword Akame Ga Kill".
    """
    exact = [r for r in releases if any(r.matches(t) for t in titles)]
    seen = Counter(w for r in exact for w in set(_words(r.tail)))
    credited = {w for w, count in seen.items() if count >= max(2, len(exact) / 10) and len(w) > 1 and not w.isdigit()} - _VARIANT
    keys = {key for title in titles for key in _keys(title)}
    known_as = {key for alias in aliases for key in _keys(alias)}

    def is_work(release: Release, words: list[str]) -> bool:
        ignored = credited | (_NOISE if release.last != release.first else _NOISE - _OMNIBUS)
        for start in range(len(words)):
            for end in range(start + 1, len(words) + 1):
                if "".join(words[start:end]) not in keys:
                    continue
                rest = words[:start] + words[end:]
                left = "".join(w for w in rest if w not in ignored)
                if ignored.issuperset(rest) or left in keys or left in known_as:
                    return True
        return False

    return [r for r in releases if r in exact or any(is_work(r, _words(t)) for t in r.titles)]


def related_to(releases: list[Release], *titles: str) -> list[Release]:
    """Releases that carry the title inside a longer one: other editions, spin-offs, or the work under another name.

    ``releases_of`` refuses them, rightly, when Panel chooses alone. A person picking by hand may want one
    (the colour edition, say), as in Sonarr's and Radarr's interactive search that shows everything.
    """
    wanted = [words for t in titles if (words := _words(t))]

    def holds(words: list[str], inside: list[str]) -> bool:
        return any(inside[i : i + len(words)] == words for i in range(len(inside) - len(words) + 1))

    return [replace(r, related=True) for r in releases if any(holds(w, _words(t)) for t in r.titles for w in wanted)]


def _spaced(name: str) -> str:
    return re.sub(r"[._]", " ", _EXTENSION_RE.sub("", name.strip()))


def parse_volumes(name: str) -> tuple[int, int, int] | None:
    """``(first, last, offset)`` of the volume numbers in a name whose dots are already spaces."""
    if match := VOLUMES_RE.search(name):
        first = int(match.group(1))
        last = int(match.group(2) or match.group(3) or first)
    elif match := _BARE_RANGE_RE.search(name):
        first, last = int(match.group(1) or match.group(3)), int(match.group(2) or match.group(4))
    else:
        return None
    return first, last if last >= first else first, match.start()


def parse_chapters(name: str) -> tuple[int, int, int] | None:
    """``(first, last, offset)`` of the chapter numbers in a name whose dots are already spaces."""
    match = CHAPTERS_RE.search(name)
    if not match:
        return None
    first, last = int(match.group(1)), int(match.group(2) or match.group(1))
    if match.group(2) and re.fullmatch(_YEAR, match.group(2)) and first < 1000:
        last = first  # "Chapitre 236 - 2022"
    elif not match.group(2) and re.match(r"(?:\s|,)\d(?!\d)", name[match.end() :]):
        return None  # "C0105.5": a bonus, not chapter 105
    return first, max(first, last), match.start()


def file_chapters(name: str) -> tuple[int, int] | None:
    """Chapters of a file inside a torrent; a lone number is enough there when it is not a volume."""
    text = _spaced(name)
    if CHAPTERS_RE.search(text):
        return parsed[:2] if (parsed := parse_chapters(text)) else None
    if parse_volumes(text):
        return None
    numbers = re.findall(r"(?<!\d)\d{1,4}(?![^\W_])", re.sub(rf"\({_YEAR}\)", " ", text))
    return (int(numbers[-1]), int(numbers[-1])) if numbers else None


def file_volumes(name: str) -> tuple[int, int] | None:
    """Volumes of a file inside a torrent; a lone number is enough there ("Kingdom 12.cbz")."""
    text = _spaced(name)
    if parsed := parse_volumes(text):
        return parsed[0], parsed[1]
    bare = re.sub(rf"\b{_YEAR}\b", " ", _GROUP_RE.sub(" ", text))
    if re.search(rf"\b{_CHAPTER_WORD}\s*\d", bare, re.IGNORECASE):
        return None
    numbers = re.findall(r"(?<!\d)\d{1,3}(?![^\W_])", bare)
    return (int(numbers[-1]), int(numbers[-1])) if numbers else None


def _titles(prefix: str) -> tuple[str, ...]:
    prefix = _ARTICLE_RE.sub(r"\2 \1", prefix.rstrip(_TRIM + "[("))
    text = re.sub(r"[\[\](){}]", " ", _GROUP_RE.sub(" ", prefix))
    text = _EDITION_RE.sub("", _LEADING_RE.sub("", text).strip(_TRIM)).strip(_TRIM)
    titles = [text]
    if (stripped := _TRAILING_YEAR_RE.sub("", text)) != text:
        titles.insert(0, stripped)
    elif stripped := _AUTHOR_YEAR_RE.sub("", text):  # "Yasuhisa Hara 2006 Kingdom"
        if stripped != text:
            titles.insert(0, stripped)
    return tuple(re.sub(r"\s+", " ", t).strip(_TRIM) for t in titles if normalize_title(t))


def parse_release(item: dict[str, Any], default_language: str | None = None, priority: int = DEFAULT_INDEXER_PRIORITY) -> Release | None:
    """A torrent of volumes or chapters, or ``None`` for anything else (artbooks, Usenet...)."""
    name = str(item.get("title") or "")
    url = item.get("downloadUrl") or item.get("magnetUrl")
    text = _spaced(name)
    if item.get("protocol") != "torrent" or not url:
        return None
    fmt = next((f for f in FORMATS if re.search(rf"\b{f.value}\b", name, re.IGNORECASE)), None)
    count = _COUNT_RE.search(text)
    # The count is not a volume number: "Intégrale 74 Tomes [34 eBooks]".
    volumes = parse_volumes(text[: count.start()] + " " * len(count.group()) + text[count.end() :] if count else text)
    unnumbered = False
    chapters = parse_chapters(text)
    # "Les Amazones T01 Chapitre 1" is a volume, "Chapitres 1101 à 1110 (T109)" are chapters.
    if chapters and (volumes is None or chapters[2] < volumes[2]):
        if fmt is None:  # loose images
            return None
        first, last, offset = chapters
    elif volumes:
        chapters = None
        first, last, offset = volumes
        offset = min(offset, count.start()) if count else offset
    else:
        match = count or _INTEGRAL_RE.search(text)
        # Novels are sold complete too, and another edition may only be named after the volumes.
        if not match or fmt in (None, FileFormat.EPUB) or _VARIANT & set(_words(text[match.end() :])) or re.search(r"\bchap", text, re.IGNORECASE):
            return None
        unnumbered = count is None
        first, last, offset = (1, int(count.group(1)), count.start()) if count else (0, -1, match.start())
    titles = _titles(text[:offset])
    if not titles or last - first > (2000 if chapters else 300):
        return None
    if _COLOUR_RE.search(name) and not _COLOUR_RE.search(titles[0]):
        titles = tuple(f"{t} en couleurs" for t in titles)
    if _NOVEL_RE.search(text) and not _NOVEL_RE.search(titles[0]):
        titles = tuple(f"{t} (roman)" for t in titles)
    tail = text[offset:]
    language = next((code for code, pattern in _LANGUAGES if pattern.search(tail)), "en" if _ENGLISH_RE.search(text) else default_language)
    return Release(
        guid=str(item.get("guid") or url),
        name=name,
        titles=titles,
        first=first,
        last=last,
        language=language,
        format=fmt,
        seeders=int(item.get("seeders") or 0),
        priority=priority,
        indexer=str(item.get("indexer") or ""),
        download_url=str(url),
        info_url=item.get("infoUrl"),
        published=item.get("publishDate"),
        size=int(item.get("size") or 0) or None,
        tail=tail,
        unnumbered=unnumbered,
        chapters=chapters is not None,
    )
