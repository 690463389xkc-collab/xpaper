"""Look a DOI up online: title, authors, journal, year, abstract.

Only DOIs and arXiv ids are ever sent, in batches, to Crossref, OpenAlex and arXiv.
Nothing about the user or their files leaves the machine. Standard library only.
"""
from __future__ import annotations

import html
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from . import __version__

HEADERS = {"User-Agent": f"XPaper/{__version__} (local literature manager)", "Accept": "application/json"}
SAFE_DOI = re.compile(r"^10\.\d{4,9}/[A-Za-z0-9._\-/:()]+$")
BATCH = 40


class Offline(Exception):
    """The network (or the service) could not be reached; try again later."""


def _fetch(url: str, timeout: float = 25) -> bytes:
    last = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=timeout) as reply:
                return reply.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return b""
            last = exc
            if exc.code not in (429, 500, 502, 503, 504):
                break
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
        time.sleep(1.5 * (attempt + 1))
    raise Offline(str(last))


def _json(url: str):
    body = _fetch(url)
    try:
        return json.loads(body) if body else None
    except json.JSONDecodeError:
        return None


def _plain(markup: str) -> str:
    """Crossref titles and abstracts carry HTML / JATS markup, sometimes pretty-printed."""
    text = markup or ""
    text = re.sub(r"<jats:title>.*?</jats:title>", " ", text, flags=re.S)
    # Whitespace with a line break around sub/superscripts is layout, not a space…
    text = re.sub(r"\s*\n\s*(<(?:jats:)?su[bp]>)", r"\1", text)
    # …unless an ordinary word follows ("LiCoO<sub>2</sub>\n cathodes").
    text = re.sub(r"(</(?:jats:)?su[bp]>)\s*\n\s*(?=[A-Za-z][a-z]{2,})", r"\1 ", text)
    text = re.sub(r"(</(?:jats:)?su[bp]>)\s*\n\s*", r"\1", text)
    text = re.sub(r"</?(?:jats:)?(?:p|sec|title|br)\b[^>]*>", " ", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return re.sub(r"^(?:abstract|summary)\s*[:.]?\s+(?=[A-Z])", "", text, flags=re.I)


def _crossref_record(item: dict) -> dict:
    title = _plain((item.get("title") or [""])[0])
    subtitle = _plain((item.get("subtitle") or [""])[0])
    if subtitle and subtitle.lower() not in title.lower():
        title = f"{title}: {subtitle}"
    authors = []
    for person in item.get("author") or []:
        name = " ".join(part for part in (person.get("given"), person.get("family")) if part) or person.get("name")
        if name:
            authors.append(re.sub(r"\s+", " ", name).strip())
    year = None
    for key in ("issued", "published", "published-print", "published-online", "created"):
        parts = (item.get(key) or {}).get("date-parts") or [[None]]
        if parts and parts[0] and parts[0][0]:
            year = int(parts[0][0])
            break
    return {
        "doi": item.get("DOI", ""),
        "title": title,
        "authors": authors,
        "journal": _plain((item.get("container-title") or [""])[0]),
        "year": year,
        "abstract": _plain(item.get("abstract", "")),
    }


def crossref(dois: list) -> dict:
    """lower-cased DOI → record, for every DOI Crossref knows."""
    found = {}
    easy = [doi for doi in dois if SAFE_DOI.match(doi)]
    for start in range(0, len(easy), BATCH):
        chunk = easy[start:start + BATCH]
        wanted = ",".join("doi:" + urllib.parse.quote(doi, safe="/:.-_()") for doi in chunk)
        data = _json("https://api.crossref.org/works?rows=100"
                     "&select=DOI,title,subtitle,author,container-title,issued,published,abstract,type"
                     "&filter=" + wanted)
        for item in ((data or {}).get("message") or {}).get("items") or []:
            if item.get("DOI") and item.get("title"):
                found[item["DOI"].lower()] = _crossref_record(item)
    for doi in [doi for doi in dois if not SAFE_DOI.match(doi)][:10]:
        data = _json("https://api.crossref.org/works/" + urllib.parse.quote(doi, safe="/"))
        item = (data or {}).get("message") or {}
        if item.get("DOI") and item.get("title"):
            found[doi.lower()] = _crossref_record(item)
    return found


def openalex_abstracts(dois: list) -> dict:
    """lower-cased DOI → abstract, where OpenAlex has one."""
    found = {}
    easy = [doi for doi in dois if SAFE_DOI.match(doi) and "|" not in doi and "," not in doi]
    for start in range(0, len(easy), BATCH):
        chunk = easy[start:start + BATCH]
        url = ("https://api.openalex.org/works?per-page=100&select=doi,abstract_inverted_index&filter=doi:"
               + "|".join(urllib.parse.quote(doi, safe="/:.-_()") for doi in chunk))
        for work in (_json(url) or {}).get("results") or []:
            index = work.get("abstract_inverted_index") or {}
            if not index or not work.get("doi"):
                continue
            words = sorted((position, word) for word, positions in index.items() for position in positions)
            text = _plain(" ".join(word for _, word in words))
            if len(text) >= 150:
                found[re.sub(r"^https?://doi\.org/", "", work["doi"]).lower()] = text
    return found


def arxiv(ids: list) -> dict:
    """arXiv id → record."""
    found = {}
    atom = "{http://www.w3.org/2005/Atom}"
    for start in range(0, len(ids), BATCH):
        chunk = ids[start:start + BATCH]
        body = _fetch("https://export.arxiv.org/api/query?max_results=100&id_list=" + ",".join(chunk))
        try:
            feed = ET.fromstring(body) if body else None
        except ET.ParseError:
            feed = None
        for entry in feed.findall(atom + "entry") if feed is not None else []:
            ref = (entry.findtext(atom + "id") or "").rsplit("/abs/", 1)[-1]
            ref = re.sub(r"v\d+$", "", ref)
            title = re.sub(r"\s+", " ", entry.findtext(atom + "title") or "").strip()
            if not ref or not title or title.lower() == "error":
                continue
            found[ref] = {
                "doi": "10.48550/arXiv." + ref,
                "title": title,
                "authors": [re.sub(r"\s+", " ", a.findtext(atom + "name") or "").strip()
                            for a in entry.findall(atom + "author")],
                "journal": "arXiv",
                "year": int((entry.findtext(atom + "published") or "0000")[:4]) or None,
                "abstract": re.sub(r"\s+", " ", entry.findtext(atom + "summary") or "").strip(),
            }
    return found


def by_title(title: str):
    """The Crossref record whose title is ``title``, or None. Sends the title as a search query."""
    wanted = re.sub(r"[^a-z0-9]+", "", title.lower())
    if len(wanted) < 15:
        return None
    data = _json("https://api.crossref.org/works?rows=5"
                 "&select=DOI,title,subtitle,author,container-title,issued,published,abstract,type"
                 "&query.bibliographic=" + urllib.parse.quote(title[:300]))
    for item in ((data or {}).get("message") or {}).get("items") or []:
        if not item.get("title"):
            continue
        record = _crossref_record(item)
        got = re.sub(r"[^a-z0-9]+", "", record["title"].lower())
        short, long = sorted((wanted, got), key=len)
        if short and short in long and len(short) >= 0.8 * len(long):
            return record
    return None
