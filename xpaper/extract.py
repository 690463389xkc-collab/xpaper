"""Read what a PDF says about itself: DOI candidates, a title, an abstract.

Text comes from macOS's own PDFKit through a tiny Swift helper (``pdfmeta.swift``)
that is compiled once into ~/.xpaper/bin. Everything here works offline; the DOI
candidates are verified online later (see ``lookup.py``).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import unicodedata
from pathlib import Path

from . import store

SWIFT_SOURCE = Path(__file__).with_name("pdfmeta.swift")

DOI = re.compile(r"10\.\d{4,9}/[^\s\"<>⟩〉，。；]+")
# The article's own DOI as recorded in the PDF's metadata (not the links to cited papers).
META_DOI = re.compile(
    rb"(?:<(?:prism|pdfx|crossmark):doi>\s*|(?:prism|pdfx|crossmark):doi\s*=\s*\"|<dc:identifier>\s*(?:doi:\s*)?"
    rb"|/WPS-ARTICLEDOI\s*\(|/doi\s*\(\s*(?:doi:\s*)?)(10\.\d{4,9}/[^\s<>\"')]+)",
    re.I)
ARXIV = re.compile(r"arXiv:\s*(\d{4}\.\d{4,5})(?:v\d+)?", re.I)
SPRINGER_NAME = re.compile(r"^(s\d{5}-\d{3}-\d{5}-[0-9a-z])(?:[ _(].*)?$", re.I)
# File names that publishers derive from the DOI: old ACS (ja00814a035) and old Springer (BF01009265).
LEGACY_NAMES = [(re.compile(r"^([a-z]{2}\d{5}[a-z]\d{3})$", re.I), "10.1021/"), (re.compile(r"^(BF\d{8})$", re.I), "10.1007/")]
# "Supporting Information" as the heading of a first page. It must start a line: publishers print
# the same words inside the link bar of the article itself.
SI_TEXT = re.compile(r"^[ \t]*(?:electronic\s+)?(?:support(?:ing|ed)\s+information|supplementa(?:ry|l)\s+"
                     r"(?:information|materials?|data|notes?|figures?|tables?|file|text|online)|"
                     r"supplementary\b|peer\s+review\s+file)", re.I | re.M)
SI_NAME = re.compile(r"(?:^|[_\-\s.(])(?:si|sup|supp|suppl|supporting|supplementary|esm|moesm\d*|mmc\d+|sapp|"
                     r"peer[_\-\s]?review)(?:[_\-\s.)\d]|$)", re.I)
SI_PREFIX = re.compile(r"^(?:(?:electronic\s+)?(?:supporting|supplementary|supplemental)\s+(?:information|materials?|data)"
                       r"|peer\s+review\s+file)\s*(?:for|to)?\s*[:\-—–]?\s*", re.I)
ABSTRACT_START = re.compile(r"(?:^|\n)[ \t]*(?:a\s?b\s?s\s?t\s?r\s?a\s?c\s?t|summary|摘\s*要)[ \t]*[:：.\-—–]?[ \t]*\n?", re.I)
ABSTRACT_END = re.compile(
    r"\n[ \t]*(?:key\s?words?|index terms|关键词|(?:1\.?|I\.?)?\s*introduction|引\s*言|■|©|copyright|"
    r"received[:\s]|cite this|broader context|new concepts|significance statement|main\s*\n|"
    r"1\s+[A-Z][a-z]+)", re.I)
NOT_A_TITLE = re.compile(
    r"^(?:research\s+)?(?:articles?|letters?|communications?|reviews?|papers?|perspectives?|full\s+papers?|"
    r"original\s+(?:research|article)s?|open\s+access|check\s+for\s+updates|view\s+article\s+online|"
    r"accepted\s+manuscript|supporting\s+information|supplementa(?:ry|l)\s+\w+|www\.[\w.\-/]+|"
    r"contents\s+lists?\s+available.*|journal\s+homepage.*|cite\s+this.*|downloaded\s+.*|"
    r"this\s+(?:article|journal|is)\s+.*|rsc\.li.*|pubs\.acs\.org.*|https?://.*)$", re.I)
BAD_INFO_TITLE = re.compile(
    r"^(?:untitled.*|title|powerpoint\s+presentation|slide\s*\d*|microsoft\s+word.*|document\d*|"
    r"no\s+job\s+name|print|.*\.(?:pdf|docx?|pptx?|indd|tex|dvi|qxd|fm|eps|ai))$", re.I)
PAPER_SIGNS = [
    re.compile(r"\babstract\b|a b s t r a c t|摘\s*要", re.I),
    re.compile(r"\bintroduction\b|引\s*言", re.I),
    re.compile(r"\breferences\b|参考文献", re.I),
    re.compile(r"\bkey\s?words?\b|关键词", re.I),
    re.compile(r"\breceived\b.{0,80}\b(?:accepted|revised|published)\b", re.I | re.S),
    re.compile(r"\bet al\b", re.I),
    re.compile(r"\bjournal\b|\bproceedings\b|\bletters\b|\bchem\.|\bphys\.|\bsoc\.", re.I),
]
# Conference papers often carry no DOI. They count when page 1 has the shape of a paper (an
# "Abstract" heading, then a numbered introduction) and the venue line such papers print.
NUMBERED_INTRO = re.compile(r"(?:^|\n)[ \t]*(?:1\.?|I\.)[ \t]*introduction\b", re.I)
VENUE_LINE = re.compile(
    r"\b\d{1,2}(?:st|nd|rd|th)\s+(?:annual\s+)?(?:international\s+)?(?:conference|symposium|workshop)\b"
    r"|\bproceedings of the\b|\bpublished as a conference paper\b"
    r"|\b(?:NeurIPS|NIPS|ICML|ICLR|CVPR|ICCV|ECCV|ACL|EMNLP|NAACL|AAAI|IJCAI|KDD|SIGIR)\s*['’]?(?:19|20)?\d{2}\b")
VENUE_YEAR = re.compile(r"\b(?:conference|proceedings|symposium|workshop)\b[^\n]{0,80}?\b((?:19|20)\d{2})\b", re.I)


# ── the Swift helper ────────────────────────────────────────────────────────

def helper():
    """Path of the compiled PDF reader, building it on first use. None without a Swift compiler."""
    tag = hashlib.sha1(SWIFT_SOURCE.read_bytes()).hexdigest()[:10]
    folder = store.home() / "bin"
    target = folder / f"pdfmeta-{tag}"
    if target.exists():
        return str(target)
    try:
        if subprocess.run(["xcode-select", "-p"], capture_output=True).returncode != 0:
            return None
    except OSError:
        return None
    folder.mkdir(parents=True, exist_ok=True)
    scratch = folder / f"pdfmeta-{tag}.{os.getpid()}.tmp"
    built = subprocess.run(
        ["xcrun", "swiftc", "-O", "-swift-version", "5", "-module-cache-path", str(folder / "module-cache"),
         "-o", str(scratch), str(SWIFT_SOURCE)], capture_output=True, text=True)
    if built.returncode != 0:
        scratch.unlink(missing_ok=True)
        return None
    os.replace(scratch, target)
    for old in folder.glob("pdfmeta-*"):
        if old != target and old.is_file():
            old.unlink(missing_ok=True)
    return str(target)


def _run(tool: str, paths: list, timeout: float) -> dict:
    found = {}
    try:
        done = subprocess.run([tool], input="\n".join(paths) + "\n", stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, encoding="utf-8", errors="replace", timeout=timeout)
        output = done.stdout
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout or ""
        if isinstance(output, bytes):
            output = output.decode("utf-8", "replace")
    except OSError:
        output = ""
    for line in output.splitlines():
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict) and item.get("path"):
            found[item["path"]] = item
    return found


def read_pdfs(paths: list) -> dict:
    """path → raw facts from PDFKit. A PDF that hangs or crashes the reader only loses itself."""
    paths = [path for path in paths if "\n" not in path]
    tool = helper()
    if not tool:
        return {path: {"path": path, "error": "no-reader"} for path in paths}
    found = _run(tool, paths, timeout=20 + 6 * len(paths))
    for path in paths:
        if path not in found:
            found[path] = _run(tool, [path], timeout=40).get(path) or {"path": path, "error": "timeout"}
    return found


def digest(path: str, size: int) -> str:
    """A fast fingerprint: file size plus the first and last 256 KB."""
    block = 256 * 1024
    sha = hashlib.sha1(str(size).encode())
    with open(path, "rb") as handle:
        sha.update(handle.read(block))
        if size > 2 * block:
            handle.seek(size - block)
            sha.update(handle.read(block))
        elif size > block:
            sha.update(handle.read())
    return sha.hexdigest()


# ── small text tools ────────────────────────────────────────────────────────

def squash(text: str) -> str:
    """Lowercase letters and digits only, so line breaks, hyphens and ligatures stop mattering."""
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in text.lower() if ch.isalnum())


def one_line(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def title_matches(title: str, text: str) -> bool:
    """Is ``title`` what ``text`` (the top of a first page) is headed with?"""
    flat = squash(text)
    if not flat:
        return False
    whole = squash(title)
    if len(whole) >= 12 and whole in flat:
        return True
    words = [squash(word) for word in re.split(r"[^\w]+", unicodedata.normalize("NFKD", title))]
    words = [word for word in words if len(word) >= 4] or [word for word in words if word]
    if len(words) < 2:
        return False
    hits = sum(1 for word in words if word in flat)
    return hits / len(words) >= 0.8


def _clean_doi(raw: str) -> str:
    doi = raw.strip().rstrip(".,;:'\"*†‡")
    while doi and doi[-1] in ")]}" and doi.count("(") < doi.count(")") + doi.count("]") + doi.count("}"):
        doi = doi[:-1].rstrip(".,;:")
    return doi


def _dois_in(text: str) -> list:
    found = []
    for match in DOI.finditer(text):
        doi = _clean_doi(match.group(0))
        found.append(doi)
        if match.end() < len(text) and text[match.end()] == "\n":   # a DOI wrapped onto the next line
            more = re.match(r"[A-Za-z0-9./_\-()]+", text[match.end() + 1:])
            if more and len(more.group(0)) <= 24:
                found.append(_clean_doi(match.group(0) + more.group(0)))
    return found


LINK_DOI = re.compile(rb"/URI\s*\(https?://(?:dx\.)?doi\.org/(10\.\d{4,9}/[^\s<>\"')]+)\)", re.I)


def _metadata_dois(path: str) -> tuple:
    """(DOIs recorded as the document's own, DOIs that links in the file point to)."""
    block = 768 * 1024
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as handle:
            data = handle.read(block)
            if size > 2 * block:
                handle.seek(size - block)
                data += handle.read(block)
            elif size > block:
                data += handle.read()
    except OSError:
        return [], []
    own = [_clean_doi(match.decode("latin-1")) for match in META_DOI.findall(data)]
    linked = [_clean_doi(match.decode("latin-1")) for match in LINK_DOI.findall(data)]
    return own, linked[:4]


# ── guesses from the page itself ────────────────────────────────────────────

def _title_from_runs(runs: list) -> str:
    """The largest heading-like text block near the top of page 1."""
    blocks = []
    for index, run in enumerate(runs):
        size, text = run.get("s", 0), run.get("t", "")
        if not text.strip():
            if blocks:
                blocks[-1][1] += text
            continue
        if blocks:
            main = blocks[-1][0]
            if abs(size - main) <= 0.7:
                blocks[-1][1] += text
                continue
            if size < main and len(text.strip()) <= 8:   # a sub/superscript inside a heading
                ahead = next((r for r in runs[index + 1:index + 4] if r.get("t", "").strip()), None)
                closing = re.fullmatch(r"[\d.+\-−xyzδ]{1,4}", text.strip()) and len(one_line(blocks[-1][1])) >= 12
                if (ahead and abs(ahead.get("s", 0) - main) <= 0.7) or closing:
                    blocks[-1][1] += text
                    continue
        blocks.append([size, text])

    best = None
    for position, (size, text) in enumerate(blocks[:80]):
        text = one_line(text)
        cjk = sum(1 for ch in text if "一" <= ch <= "鿿")
        if not (12 <= len(text) <= 320 or cjk >= 5):
            continue
        if len(text.split()) < 3 and cjk < 5:
            continue
        if NOT_A_TITLE.match(text) or sum(ch.isalpha() for ch in text) < 0.6 * len(text):
            continue
        score = size + (1.5 if len(text.split()) >= 5 or cjk >= 8 else 0) - 0.02 * position
        if best is None or score > best[0]:
            best = (score, text)
    return best[1] if best else ""


def _abstract_from(text: str) -> str:
    start = ABSTRACT_START.search(text)
    if not start:
        return ""
    body = text[start.end():start.end() + 4500]
    end = ABSTRACT_END.search(body, 150)
    if end:
        body = body[:end.start()]
    body = re.sub(r"(\w)-\n(\w)", r"\1\2", body)
    body = one_line(body)
    if len(body) > 3000:
        cut = body.rfind(". ", 0, 3000)
        body = body[:cut + 1] if cut > 800 else body[:3000]
    return body if len(body) >= 150 else ""


def _info_title(raw: dict) -> str:
    title = one_line(raw.get("title", ""))
    if len(title) < 8 or BAD_INFO_TITLE.match(title):
        return ""
    if " " not in title and any(ch.isdigit() for ch in title):   # a file or job number
        return ""
    return title


def _info_authors(raw: dict) -> list:
    text = one_line(raw.get("author", ""))
    if not text or len(text) < 4 or re.fullmatch(r"[\w.\-]+", text):   # "admin", a user name…
        return []
    names = [name.strip() for name in re.split(r"\s*;\s*|\s+and\s+|\s*,\s*(?=[A-ZÀ-ÖØ-ÞĀ-ſ][a-zß-öø-ÿĀ-ſ])", text)
             if name.strip()]
    return names[:40]


def analyse(raw: dict, path: str) -> dict:
    """Turn the reader's raw output into what the library stores for a file."""
    pages = raw.get("pages") or 0
    texts = raw.get("text") or []
    page1 = texts[0] if texts else ""
    page2 = texts[1] if len(texts) > 1 else ""
    everything = "\n".join(texts)
    name = os.path.splitext(os.path.basename(path))[0]

    candidates, strong = [], False
    own, linked = _metadata_dois(path)
    for doi in own + _dois_in(page1):
        candidates.append(doi)
        strong = True
    if pages >= 3 and not candidates:        # a cover page in front of the article
        found = _dois_in(page2)
        candidates += found
        strong = bool(found)
    springer = SPRINGER_NAME.match(name)
    if springer:
        candidates += ["10.1038/" + springer.group(1).lower(), "10.1007/" + springer.group(1).lower()]
        strong = True
    candidates += linked      # e.g. a publisher's cover page that links to the article; never evidence alone
    for pattern, prefix in LEGACY_NAMES:
        legacy = pattern.match(name)
        if legacy:
            candidates.append(prefix + legacy.group(1))
    seen, dois = set(), []
    for doi in candidates:
        if doi.lower() not in seen and len(doi) > 9:
            seen.add(doi.lower())
            dois.append(doi)
    dois = dois[:8]

    arxiv = ARXIV.search(page1)
    is_si = bool(SI_TEXT.search(page1[:400])) or bool(SI_NAME.search(name))

    signs = [bool(sign.search(everything)) for sign in PAPER_SIGNS]
    looks = pages >= 3 and sum(signs) >= 3 and (signs[0] or signs[4])
    looks = looks or (pages >= 3 and bool(VENUE_LINE.search(page1)) and bool(ABSTRACT_START.search(page1))
                      and bool(NUMBERED_INTRO.search(page1 + "\n" + page2)))
    attached = is_si and pages >= 2 and len(everything.strip()) > 400
    kind = "paper" if strong or arxiv or attached or looks else "other"
    # A DOI on the first page is the only evidence: it must check out online, or this is not literature.
    only_doi = kind == "paper" and not (arxiv or attached or looks)

    title = ""
    if kind == "paper":
        title = _title_from_runs(raw.get("runs") or []) or _info_title(raw)
        stripped = SI_PREFIX.sub("", title).strip()
        title = stripped if len(stripped) >= 12 else ("" if stripped != title else title)
    title = title or name

    year = None
    stamp = re.search(r"(?:©|\(c\)|copyright|published|received|accepted)[^\n]{0,40}?((?:19|20)\d{2})", page1, re.I)
    stamp = stamp or VENUE_YEAR.search(page1)
    if stamp and kind == "paper":
        year = int(stamp.group(1))

    return {
        "pages": pages,
        "kind": kind,
        "si": is_si,
        "only_doi": only_doi,
        "dois": dois,
        "arxiv": arxiv.group(1) if arxiv else "",
        "title": title[:400],
        "authors": _info_authors(raw) if kind == "paper" and not is_si else [],
        "year": year,
        "abstract": _abstract_from(page1 + "\n" + page2) if kind == "paper" else "",
        "head": (page1[:3000] + "\f" + page2[:1500]) if kind == "paper" else "",
        "error": raw.get("error", ""),
    }
