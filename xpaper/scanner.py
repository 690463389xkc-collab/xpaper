"""Keep the library in step with the PDFs on disk.

``scan`` walks the configured folders, reads PDFs it has not seen, follows files that
were moved or renamed, and forgets files that were deleted. ``resolve`` then verifies
DOI candidates online and fills in title, authors, journal, year and abstract.
Files are only ever read.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime

from . import extract, lookup, store

SKIP_DIRS = {"node_modules", "site-packages", "dist-packages", "_internal", "__pycache__", "Library",
             "venv", "env", "mpl-data"}
SKIP_SUFFIXES = (".app", ".photoslibrary", ".framework", ".bundle", ".xcodeproj", ".musiclibrary", ".tvlibrary")
CHUNK = 40

# Full scan: the whole user folder, iCloud Drive and connected disks, once, on request.
FULL_SKIP_TOP = {"Library", "Applications", "Applications (Parallels)", "Parallels", "miniconda3", "anaconda3",
                 "miniforge3", "mambaforge", "opt", "go",                                    # in the user folder
                 "System", "private", "usr", "bin", "sbin", "cores", "dev", "Volumes",       # on a bootable disk
                 "Backups.backupdb"}
FULL_SKIP_SUFFIXES = SKIP_SUFFIXES + (".pvm", ".vmwarevm", ".utm", ".sparsebundle", ".photoslibrary", ".lrlibrary")
SF_DATALESS = 0x40000000   # an iCloud file whose contents are not on this Mac; reading it would download it

_lock = threading.Lock()


def _quiet(*_args, **_kwargs):
    pass


def _walk(root: str, seen: dict) -> bool:
    """Collect PDFs below ``root`` into ``seen``. False when the folder cannot be read at all."""
    try:
        os.listdir(root)
    except OSError:
        return False
    for folder, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = [name for name in dirs
                   if not name.startswith(".") and name not in SKIP_DIRS and not name.endswith(SKIP_SUFFIXES)]
        for name in names:
            if not name.lower().endswith(".pdf") or name.startswith((".", "~$")):
                continue
            path = os.path.join(folder, name)
            try:
                info = os.stat(path)
            except OSError:
                continue
            if info.st_size >= 1024:
                seen[path] = info
    return True


def _born(info) -> str:
    stamp = getattr(info, "st_birthtime", None) or info.st_mtime
    return datetime.fromtimestamp(min(stamp, info.st_mtime)).astimezone().isoformat(timespec="seconds")


def _insert(conn, path: str, digest: str, info, hints: dict, as_paper: bool = False) -> str:
    twin = conn.execute("SELECT paper_id, role, pages, hints FROM files WHERE digest = ? AND path != ? LIMIT 1",
                        (digest, path)).fetchone()
    if twin:   # the same PDF saved in another folder
        store.put_file(conn, path, twin["paper_id"], digest, info.st_size, info.st_mtime,
                       twin["pages"], twin["role"], json.loads(twin["hints"]))
        return twin["paper_id"]
    fields = {
        "kind": "paper" if as_paper else hints["kind"],
        "title": hints["title"],
        "authors": hints["authors"],
        "year": hints["year"],
        "abstract": hints["abstract"],
        "locked": ["kind"] if as_paper else [],
    }
    paper_id = store.new_paper(conn, fields, _born(info))
    kept = {key: hints[key] for key in ("si", "only_doi", "dois", "arxiv", "head", "error")}
    store.put_file(conn, path, paper_id, digest, info.st_size, info.st_mtime, hints["pages"],
                   "si" if hints["si"] else "main", kept)
    return paper_id


def _read_into_library(todo: list, report, as_paper: bool = False, stop=None) -> int:
    """Read PDFs and file them; returns how many were done (fewer when stopped)."""
    done = 0
    for start in range(0, len(todo), CHUNK):
        if stop is not None and stop.is_set():
            return done
        chunk = todo[start:start + CHUNK]
        fresh = [item for item in chunk if not store.file_by_digest(item[1])]
        raws = extract.read_pdfs([path for path, _, _ in fresh])
        hints = {path: extract.analyse(raws.get(path) or {}, path) for path, _, _ in fresh}
        with store.write() as conn:
            for path, digest, info in chunk:
                _insert(conn, path, digest, info, hints.get(path) or extract.analyse({}, path), as_paper)
        done += len(chunk)
        report("read", min(start + CHUNK, len(todo)), len(todo))
    return done


def scan(report=None, online=None) -> dict:
    """Bring the library up to date. Returns counts of what changed."""
    report = report or _quiet
    with _lock:
        stats = _scan(report)
        wanted = store.settings()["online"] if online is None else online
        stats["resolved"] = resolve(report) if wanted else 0
        stats["linked"] = link_supplements()
        report("idle", 0, 0)
        return stats


def _scan(report) -> dict:
    report("walk", 0, 0)
    seen, blocked = {}, []
    for root in store.roots():
        if not _walk(root, seen):
            blocked.append(root.rstrip(os.sep) + os.sep)
    known = store.known_files()
    # A folder that cannot be read (permission not granted, disk not mounted) says nothing about its files.
    gone = {path for path in known
            if path not in seen and not path.startswith(tuple(blocked)) and not store.offline(path)
            and not os.path.exists(path)}
    changed = [path for path, info in seen.items()
               if path not in known or known[path]["size"] != info.st_size
               or abs(known[path]["mtime"] - info.st_mtime) > 0.001]
    stats = {"added": 0, "moved": 0, "removed": 0, "blocked": [store.tidy_path(root.rstrip(os.sep)) for root in blocked]}

    gone_by_digest = {}
    for path in gone:
        gone_by_digest.setdefault(known[path]["digest"], []).append(path)

    todo = []
    for path in changed:
        info = seen[path]
        try:
            digest = extract.digest(path, info.st_size)
        except OSError:
            continue
        if path in known and known[path]["digest"] == digest:      # touched, same content
            store.connect().execute("UPDATE files SET size = ?, mtime = ? WHERE path = ?",
                                    (info.st_size, info.st_mtime, path))
        elif gone_by_digest.get(digest) and path not in known:      # moved or renamed
            old = gone_by_digest[digest].pop()
            gone.discard(old)
            with store.write() as conn:
                conn.execute("UPDATE files SET path = ?, size = ?, mtime = ? WHERE path = ?",
                             (path, info.st_size, info.st_mtime, old))
            stats["moved"] += 1
        else:
            todo.append((path, digest, info))

    if todo:
        report("read", 0, len(todo))
        _read_into_library(todo, report)
        stats["added"] = len(todo)
    if gone or todo:
        with store.write() as conn:
            conn.executemany("DELETE FROM files WHERE path = ?", [(path,) for path in gone])
            store.drop_orphans(conn)
        stats["removed"] = len(gone)
    return stats


# ── full scan ───────────────────────────────────────────────────────────────

def full_scan_places() -> list:
    """The user folder, iCloud Drive (inside ~/Library) and every connected disk except Time Machine."""
    home_dir = os.path.expanduser("~")
    places = [home_dir]
    icloud = os.path.join(home_dir, "Library", "Mobile Documents")
    if os.path.isdir(icloud):
        places.append(icloud)
    try:
        volumes = sorted(os.listdir("/Volumes"))
    except OSError:
        volumes = []
    for name in volumes:
        volume = os.path.join("/Volumes", name)
        if name.startswith(".") or os.path.realpath(volume) == "/" or not os.path.ismount(volume):
            continue
        if name.startswith("Backups of") or os.path.exists(os.path.join(volume, "Backups.backupdb")):
            continue
        places.append(volume)
    return places


def _walk_everywhere(place: str, seen: dict, counter: dict, report, stop) -> bool:
    try:
        os.listdir(place)
    except OSError:
        return False
    for folder, dirs, names in os.walk(place, followlinks=False):
        if stop is not None and stop.is_set():
            break
        top = folder == place
        dirs[:] = [name for name in dirs
                   if not name.startswith(".") and name not in SKIP_DIRS and not name.endswith(FULL_SKIP_SUFFIXES)
                   and not (top and name in FULL_SKIP_TOP)]
        for name in names:
            if not name.lower().endswith(".pdf") or name.startswith((".", "~$")):
                continue
            path = os.path.join(folder, name)
            try:
                info = os.stat(path)
            except OSError:
                continue
            if info.st_size < 1024:
                continue
            if getattr(info, "st_flags", 0) & SF_DATALESS:
                counter["cloud"] += 1
                continue
            seen[path] = info
        counter["folders"] += 1
        if counter["folders"] % 400 == 0:
            report("full-walk", len(seen), counter["folders"])
    return True


def full_scan(report=None, online=None, stop=None, dry_run=False, places=None) -> dict:
    """Look once through the whole user folder, iCloud Drive and connected disks for PDFs.

    The scan folders from the settings are handled by the usual scan, which runs first. New PDFs found
    elsewhere are added and stay in the library while the file exists; files on a disk that is
    unplugged later are kept. iCloud files not downloaded to this Mac are counted, not downloaded.
    ``stop`` (a threading.Event) ends the scan early; ``dry_run`` only counts.
    """
    report = report or _quiet
    with _lock:
        if not dry_run:
            _scan(report)
        report("full-walk", 0, 0)
        seen, counter, blocked = {}, {"folders": 0, "cloud": 0}, []
        for place in places or full_scan_places():
            if not _walk_everywhere(place, seen, counter, report, stop):
                blocked.append(store.tidy_path(place))
            if stop is not None and stop.is_set():
                break
        known = store.known_files()
        known_real = {os.path.realpath(path) for path in known}
        root_prefixes = tuple(root.rstrip(os.sep) + os.sep for root in store.roots())
        new, real_seen = [], set()
        for path, info in seen.items():
            real = os.path.realpath(path)
            if path in known or real in known_real or real in real_seen or path.startswith(root_prefixes):
                continue
            real_seen.add(real)
            new.append((path, info))
        stats = {"found": len(seen), "new": len(new), "added": 0, "papers": 0, "cloud": counter["cloud"],
                 "folders": counter["folders"], "blocked": blocked, "stopped": bool(stop is not None and stop.is_set())}
        if dry_run:
            stats["where"] = {}
            for path, _info in new:
                where = os.path.dirname(store.tidy_path(path))
                stats["where"][where] = stats["where"].get(where, 0) + 1
            report("idle", 0, 0)
            return stats

        count = "SELECT COUNT(*) FROM papers WHERE kind = 'paper'"
        before = store.connect().execute(count).fetchone()[0]
        todo = []
        for path, info in new:
            if stop is not None and stop.is_set():
                break
            try:
                todo.append((path, extract.digest(path, info.st_size), info))
            except OSError:
                continue
        if todo:
            report("read", 0, len(todo))
            stats["added"] = _read_into_library(todo, report, stop=stop)
        wanted = store.settings()["online"] if online is None else online
        if wanted and not (stop is not None and stop.is_set()):
            resolve(report)
        link_supplements()
        stats["papers"] = store.connect().execute(count).fetchone()[0] - before
        stats["stopped"] = bool(stop is not None and stop.is_set())
        report("idle", 0, 0)
        return stats


# ── online metadata ─────────────────────────────────────────────────────────

def _fits(title: str, heads: list) -> bool:
    """Does a looked-up title head one of this entry's PDFs?"""
    if not any(head.strip() for head in heads):
        return True     # a scanned PDF with no text: nothing to check against
    for head in heads:
        page1, _, page2 = head.partition("\f")
        if extract.title_matches(title, page1[:2500]):
            return True
        if len(page1.strip()) < 1200 and extract.title_matches(title, page2):
            return True  # a short cover page in front of the article
    return False


def _candidates(conn, paper_id: str):
    dois, arxiv_id, heads, weak = [], "", [], True
    for row in conn.execute("SELECT hints FROM files WHERE paper_id = ? ORDER BY role, path", (paper_id,)):
        hints = json.loads(row["hints"])
        for doi in hints.get("dois") or []:
            if doi.lower() not in [known.lower() for known in dois]:
                dois.append(doi)
        arxiv_id = arxiv_id or hints.get("arxiv") or ""
        heads.append(hints.get("head") or "")
        weak = weak and bool(hints.get("only_doi"))
    return dois, arxiv_id, heads, weak


def _apply(conn, paper_id: str, record: dict, override: bool = False) -> None:
    row = conn.execute("SELECT locked, abstract FROM papers WHERE id = ?", (paper_id,)).fetchone()
    locked = set() if override else set(json.loads(row["locked"]))
    values = {
        "title": record["title"],
        "authors": json.dumps(record["authors"], ensure_ascii=False),
        "journal": record["journal"],
        "year": record["year"],
        "doi": record["doi"],
    }
    if record.get("abstract"):
        values["abstract"] = record["abstract"]
    values = {field: value for field, value in values.items() if field not in locked and value not in ("", None, "[]")}
    if override:
        kept = [field for field in json.loads(row["locked"]) if field not in values]
        values["locked"] = json.dumps(kept)
    sets = "".join(f"{field} = ?, " for field in values)
    conn.execute(f"UPDATE papers SET {sets}lookup = 'done', updated_at = ? WHERE id = ?",
                 (*values.values(), store.now(), paper_id))


def _merge_same_doi(conn) -> None:
    rows = conn.execute("SELECT lower(doi) AS doi, group_concat(id) AS ids FROM papers "
                        "WHERE doi != '' GROUP BY lower(doi) HAVING COUNT(*) > 1").fetchall()
    for row in rows:
        ids = row["ids"].split(",")
        ranked = conn.execute(
            f"SELECT id FROM papers WHERE id IN ({','.join('?' * len(ids))}) "
            "ORDER BY (locked != '[]') DESC, (note != '') DESC, added_at, id", ids).fetchall()
        target = ranked[0]["id"]
        for other in ranked[1:]:
            store.merge_papers(conn, other["id"], target)


def resolve(report=None) -> int:
    """Verify DOI candidates online and fill in metadata. Returns how many entries were filled in."""
    report = report or _quiet
    conn = store.connect()
    rows = conn.execute("SELECT id FROM papers WHERE kind = 'paper' AND lookup IN ('none', 'retry')").fetchall()
    pending = {row["id"]: _candidates(conn, row["id"]) for row in rows}
    with_ids = {pid: item for pid, item in pending.items() if item[0] or item[1]}
    weak = {pid for pid, item in pending.items() if item[3]}
    if not pending:
        return 0
    report("lookup", 0, len(with_ids))

    records, preprints, offline = {}, {}, False
    all_dois = list(dict.fromkeys(doi for dois, _, _, _ in with_ids.values() for doi in dois))
    arxiv_ids = list(dict.fromkeys(arxiv_id for _, arxiv_id, _, _ in with_ids.values() if arxiv_id))
    try:
        records = lookup.crossref(all_dois) if all_dois else {}
        preprints = lookup.arxiv(arxiv_ids) if arxiv_ids else {}
    except lookup.Offline:
        offline = True

    chosen = {}
    for paper_id, (dois, arxiv_id, heads, _) in with_ids.items():
        match = next((records[doi.lower()] for doi in dois
                      if doi.lower() in records and _fits(records[doi.lower()]["title"], heads)), None)
        if match is None and arxiv_id in preprints and _fits(preprints[arxiv_id]["title"], heads):
            match = preprints[arxiv_id]
        chosen[paper_id] = match

    abstracts = {}
    missing = [record["doi"] for record in chosen.values() if record and record["doi"] and not record["abstract"]]
    if missing:
        try:
            abstracts = lookup.openalex_abstracts(missing)
        except lookup.Offline:
            pass

    filled = 0
    with store.write() as conn:
        for paper_id in pending:
            record = chosen.get(paper_id)
            if record:
                record = {**record, "abstract": record["abstract"] or abstracts.get(record["doi"].lower(), "")}
                _apply(conn, paper_id, record)
                filled += 1
            elif offline and paper_id in with_ids:
                conn.execute("UPDATE papers SET lookup = 'retry' WHERE id = ?", (paper_id,))
            elif paper_id in weak:
                # Its only claim to being a paper was a DOI that turned out to belong to something it cites.
                name = conn.execute("SELECT path FROM files WHERE paper_id = ? ORDER BY path LIMIT 1",
                                    (paper_id,)).fetchone()
                title = os.path.splitext(os.path.basename(name["path"]))[0] if name else ""
                conn.execute("UPDATE papers SET lookup = 'miss', kind = 'other', title = ?, abstract = '', "
                             "authors = '[]', year = NULL WHERE id = ? AND locked = '[]'", (title, paper_id))
                conn.execute("UPDATE papers SET lookup = 'miss' WHERE id = ?", (paper_id,))
            else:
                conn.execute("UPDATE papers SET lookup = 'miss' WHERE id = ?", (paper_id,))
        _merge_same_doi(conn)
    report("lookup", len(with_ids), len(with_ids))
    return filled


def link_supplements() -> int:
    """Attach a supporting-information PDF to its article when the article's title heads it."""
    conn = store.connect()
    lonely = conn.execute(
        "SELECT p.id FROM papers p WHERE p.kind = 'paper' AND p.doi = '' "
        "AND EXISTS (SELECT 1 FROM files f WHERE f.paper_id = p.id) "
        "AND NOT EXISTS (SELECT 1 FROM files f WHERE f.paper_id = p.id AND f.role != 'si')").fetchall()
    if not lonely:
        return 0
    articles = [(extract.squash(row["title"]), row["id"]) for row in conn.execute(
        "SELECT p.id, p.title FROM papers p WHERE p.kind = 'paper' "
        "AND EXISTS (SELECT 1 FROM files f WHERE f.paper_id = p.id AND f.role = 'main')")]
    articles = [(title, paper_id) for title, paper_id in articles if len(title) >= 30]
    pairs = []
    for row in lonely:
        _, _, heads, _ = _candidates(conn, row["id"])
        top = extract.squash(" ".join(head.partition("\f")[0][:2000] for head in heads))
        matches = {paper_id for title, paper_id in articles if title in top and paper_id != row["id"]}
        if len(matches) == 1:
            pairs.append((row["id"], matches.pop()))
    if pairs:
        with store.write() as conn:
            for source, target in pairs:
                store.merge_papers(conn, source, target)
    return len(pairs)


def recheck(dry_run: bool = False, report=None) -> list:
    """Read the PDFs in "其他 PDF" again with the current rules, and move the ones that now clearly
    look like literature into the list. Entries the user moved there by hand stay, and so do those
    whose only evidence is a DOI that did not check out online. Returns [(id, title)]."""
    report = report or _quiet
    conn = store.connect()
    todo = []
    for row in conn.execute("SELECT id, locked FROM papers WHERE kind = 'other'").fetchall():
        if "kind" in json.loads(row["locked"]):
            continue
        paths = [f["path"] for f in conn.execute("SELECT path FROM files WHERE paper_id = ? ORDER BY role, path",
                                                 (row["id"],))]
        path = next((path for path in paths if os.path.exists(path)), None)
        if path:
            todo.append((row["id"], path))
    found = []
    with _lock:
        for start in range(0, len(todo), CHUNK):
            chunk = todo[start:start + CHUNK]
            raws = extract.read_pdfs([path for _, path in chunk])
            for paper_id, path in chunk:
                hints = extract.analyse(raws.get(path) or {}, path)
                if hints["kind"] == "paper" and not hints["only_doi"]:
                    found.append((paper_id, path, hints))
            report("read", min(start + CHUNK, len(todo)), len(todo))
        if found and not dry_run:
            with store.write() as conn:
                for paper_id, path, hints in found:
                    locked = set(json.loads(conn.execute("SELECT locked FROM papers WHERE id = ?",
                                                         (paper_id,)).fetchone()["locked"]))
                    values = {"kind": "paper", "title": hints["title"], "year": hints["year"],
                              "authors": json.dumps(hints["authors"], ensure_ascii=False), "abstract": hints["abstract"]}
                    values = {field: value for field, value in values.items() if field not in locked}
                    sets = "".join(f"{field} = ?, " for field in values)
                    conn.execute(f"UPDATE papers SET {sets}lookup = 'none', updated_at = ? WHERE id = ?",
                                 (*values.values(), store.now(), paper_id))
                    kept = {key: hints[key] for key in ("si", "only_doi", "dois", "arxiv", "head", "error")}
                    conn.execute("UPDATE files SET hints = ?, role = ? WHERE paper_id = ? AND digest = "
                                 "(SELECT digest FROM files WHERE path = ?)",
                                 (json.dumps(kept, ensure_ascii=False), "si" if hints["si"] else "main", paper_id, path))
        report("idle", 0, 0)
    return [(paper_id, hints["title"]) for paper_id, _path, hints in found]


# ── one file / one entry at a time (CLI, MCP, the app's buttons) ─────────────

def add(paths: list, online=None) -> list:
    """Register PDFs as literature right now, wherever they are. Returns their entries."""
    todo, resolved = [], []
    for raw in paths:
        path = os.path.abspath(os.path.expanduser(str(raw)))
        if not path.lower().endswith(".pdf"):
            raise store.XPaperError(f"不是 PDF 文件：{raw}")
        try:
            info = os.stat(path)
        except OSError:
            raise store.XPaperError(f"找不到文件：{raw}") from None
        resolved.append(path)
        todo.append((path, extract.digest(path, info.st_size), info))
    with _lock:
        known = store.known_files()
        new = [item for item in todo if item[0] not in known or known[item[0]]["digest"] != item[1]]
        _read_into_library(new, _quiet, as_paper=True)
        conn = store.connect()
        with store.write() as conn:
            marks = ",".join("?" * len(resolved))
            conn.execute(   # a PDF the scanner had filed under "other" becomes literature
                f"UPDATE papers SET kind = 'paper', locked = json_insert(locked, '$[#]', 'kind') "
                f"WHERE kind = 'other' AND id IN (SELECT paper_id FROM files WHERE path IN ({marks}))", resolved)
            conn.execute(f"UPDATE papers SET lookup = 'none' WHERE lookup = 'miss' AND doi = '' "
                         f"AND id IN (SELECT paper_id FROM files WHERE path IN ({marks}))", resolved)
        if store.settings()["online"] if online is None else online:
            resolve()
        link_supplements()
        marks = ",".join("?" * len(resolved))
        ids = [row["paper_id"] for row in store.connect().execute(
            f"SELECT DISTINCT paper_id FROM files WHERE path IN ({marks})", resolved)]
    return store.papers(ids)


def fetch(ref: str, doi: str = None, by_title: bool = False) -> dict:
    """Fill one entry from Crossref: by the DOI given, the one it has, or the ones found in its PDF.

    ``by_title`` searches Crossref for the entry's current title instead (the title is sent as a query).
    """
    paper = store.get_paper(ref)
    conn = store.connect()
    dois, arxiv_id, heads, _ = _candidates(conn, paper["id"])
    given = store.clean_doi(doi) if doi else ""
    tries = [given] if given else ([paper["doi"]] if paper["doi"] else dois)
    tries = [d for d in tries if not d.lower().startswith("10.48550/arxiv.")]
    if not tries and not arxiv_id and not by_title:
        raise store.XPaperError("这个 PDF 里没有找到 DOI；可以按标题查找，或手动填写 DOI 后再试")
    try:
        records = lookup.crossref(tries) if tries else {}
        trusted = bool(given or paper["doi"])
        record = next((records[d.lower()] for d in tries
                       if d.lower() in records and (trusted or _fits(records[d.lower()]["title"], heads))), None)
        if record is None and arxiv_id and not given:
            record = lookup.arxiv([arxiv_id]).get(arxiv_id)
        if record is None and by_title and not given:
            record = lookup.by_title(paper["title"])
            # Short titles are shared by unrelated works: an author's name has to appear in the PDF too.
            top = extract.squash(" ".join(heads))
            names = [extract.squash(name.split()[-1]) for name in (record or {}).get("authors", [])[:3] if name.split()]
            if record is None or (top and not any(len(name) >= 3 and name in top for name in names)):
                raise store.XPaperError("按标题没有查到对应的文献")
        if record is None:
            raise store.XPaperError("没有查到这个 DOI 对应的文献" if trusted else "PDF 里的 DOI 与这篇文章对不上")
        if not record["abstract"] and record["doi"]:
            record = {**record, "abstract": lookup.openalex_abstracts([record["doi"]]).get(record["doi"].lower(), "")}
    except lookup.Offline:
        raise store.XPaperError("现在连不上网络，稍后再试") from None
    with store.write() as conn:
        _apply(conn, paper["id"], record, override=True)
        _merge_same_doi(conn)
    row = store.connect().execute("SELECT id FROM papers WHERE lower(doi) = lower(?)", (record["doi"],)).fetchone()
    return store.get_paper(row["id"] if row and record["doi"] else paper["id"])
