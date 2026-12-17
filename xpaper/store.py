"""The library itself: one SQLite file shared by the app, the CLI and the MCP server.

A *paper* is one entry in the list. It owns one or more *files* (the same article
saved in two folders, or an article plus its supporting information) and belongs to
any number of *categories*. PDFs themselves are never moved, renamed or deleted.
Standard library only.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path


class XPaperError(Exception):
    """A problem worth showing to the user as-is."""


KINDS = ("paper", "other")          # "other": a PDF that is not literature (slides, forms, figures…)
TEXT_FIELDS = ("title", "journal", "doi", "abstract", "note")
EDITABLE = TEXT_FIELDS + ("authors", "year", "kind")
LOCKABLE = ("title", "authors", "journal", "year", "doi", "abstract", "kind")
DEFAULT_SETTINGS = {"roots": ["~/Desktop", "~/Downloads", "~/Documents"], "online": True, "theme": "light",
                    "update_auto": True}
THEMES = ("light", "sepia", "dark", "navy", "forest", "system")   # see web/style.css

SCHEMA = """
CREATE TABLE IF NOT EXISTS papers (
    id         TEXT PRIMARY KEY,
    kind       TEXT NOT NULL DEFAULT 'paper',
    title      TEXT NOT NULL DEFAULT '',
    authors    TEXT NOT NULL DEFAULT '[]',
    journal    TEXT NOT NULL DEFAULT '',
    year       INTEGER,
    doi        TEXT NOT NULL DEFAULT '',
    abstract   TEXT NOT NULL DEFAULT '',
    note       TEXT NOT NULL DEFAULT '',
    locked     TEXT NOT NULL DEFAULT '[]',   -- fields edited by hand; never overwritten automatically
    lookup     TEXT NOT NULL DEFAULT 'none', -- none | retry | done | miss
    starred    INTEGER NOT NULL DEFAULT 0,
    added_at   TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
    path     TEXT PRIMARY KEY,
    paper_id TEXT NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    digest   TEXT NOT NULL,
    size     INTEGER NOT NULL,
    mtime    REAL NOT NULL,
    pages    INTEGER,
    role     TEXT NOT NULL DEFAULT 'main',   -- main | si
    hints    TEXT NOT NULL DEFAULT '{}'      -- what was read from the PDF (DOI candidates, first-page text)
);
CREATE INDEX IF NOT EXISTS files_paper ON files(paper_id);
CREATE INDEX IF NOT EXISTS files_digest ON files(digest);
CREATE TABLE IF NOT EXISTS categories (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE
);
CREATE TABLE IF NOT EXISTS paper_categories (
    paper_id    TEXT NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
    PRIMARY KEY (paper_id, category_id)
);
-- Highlights made in the app's reader. Kept here, never written into the PDF. Keyed by the file's
-- content, so every copy of the same PDF shows them, and they survive moves.
CREATE TABLE IF NOT EXISTS highlights (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    digest  TEXT NOT NULL,
    page    INTEGER NOT NULL,                -- 0-based
    rects   TEXT NOT NULL,                   -- [[x, y, width, height], ...] in PDF page space, one per line
    color   TEXT NOT NULL DEFAULT 'yellow',
    text    TEXT NOT NULL DEFAULT '',        -- the highlighted text
    created TEXT NOT NULL,
    note    TEXT NOT NULL DEFAULT '',        -- the reader's own comment
    kind    TEXT NOT NULL DEFAULT 'highlight' -- 'highlight', or 'note': a comment pinned at a point (rects: [[x, y, 0, 0]])
);
CREATE INDEX IF NOT EXISTS highlights_digest ON highlights(digest);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT OR IGNORE INTO meta(key, value) VALUES ('rev', '0');
"""

_local = threading.local()


def home() -> Path:
    return Path(os.environ.get("XPAPER_HOME") or (Path.home() / ".xpaper"))


def db_path() -> Path:
    return home() / "library.db"


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    """One connection per thread."""
    target = str(db_path())
    conn = getattr(_local, "conn", None)
    if conn is not None and getattr(_local, "target", None) == target:
        return conn
    home().mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(SCHEMA)
    _migrate(conn)
    _local.conn, _local.target = conn, target
    return conn


def _migrate(conn) -> None:
    """Bring a library made by an older version up to date."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(papers)")}
    if "starred" not in columns:
        try:
            conn.execute("ALTER TABLE papers ADD COLUMN starred INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError:   # another process added it first
            pass
    columns = {row[1] for row in conn.execute("PRAGMA table_info(highlights)")}
    for column, kind in (("note", "TEXT NOT NULL DEFAULT ''"), ("kind", "TEXT NOT NULL DEFAULT 'highlight'")):
        if column not in columns:
            try:
                conn.execute(f"ALTER TABLE highlights ADD COLUMN {column} {kind}")
            except sqlite3.OperationalError:
                pass


@contextmanager
def write():
    """A write transaction; bumps the revision the app watches. Nests safely."""
    conn = connect()
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'rev'")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def revision() -> int:
    return int(connect().execute("SELECT value FROM meta WHERE key = 'rev'").fetchone()[0])


# ── settings ────────────────────────────────────────────────────────────────

def settings() -> dict:
    row = connect().execute("SELECT value FROM meta WHERE key = 'settings'").fetchone()
    saved = json.loads(row[0]) if row else {}
    return {**DEFAULT_SETTINGS, **saved}


def save_settings(**changes) -> dict:
    current = settings()
    if "roots" in changes:
        roots = []
        for raw in changes["roots"] or []:
            text = str(raw).strip()
            if not text:
                continue
            folder = Path(text).expanduser()
            if not folder.is_absolute():
                raise XPaperError(f"请填写完整路径：{text}")
            if not folder.is_dir():
                raise XPaperError(f"找不到这个文件夹：{text}")
            roots.append(tidy_path(str(folder)))
        current["roots"] = list(dict.fromkeys(roots))
    if "online" in changes:
        current["online"] = bool(changes["online"])
    if "theme" in changes:
        if changes["theme"] not in THEMES:
            raise XPaperError("主题只能是 " + "、".join(THEMES))
        current["theme"] = changes["theme"]
    if "update_auto" in changes:
        current["update_auto"] = bool(changes["update_auto"])
    with write() as conn:
        conn.execute("INSERT INTO meta(key, value) VALUES ('settings', ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (json.dumps(current, ensure_ascii=False),))
    return current


def roots() -> list:
    return [str(Path(root).expanduser()) for root in settings()["roots"]]


def tidy_path(path: str) -> str:
    """/Users/me/Desktop/x → ~/Desktop/x, for display and for portable settings."""
    home_dir = str(Path.home())
    return "~" + path[len(home_dir):] if path == home_dir or path.startswith(home_dir + os.sep) else path


def place(path: str, root_list=None) -> str:
    """The folder a file is filed under in the sidebar: the first folder below a scan root."""
    for root in root_list if root_list is not None else roots():
        if path.startswith(root.rstrip(os.sep) + os.sep):
            parts = path[len(root.rstrip(os.sep)) + 1:].split(os.sep)
            return parts[0] if len(parts) > 1 else os.path.basename(root.rstrip(os.sep))
    return os.path.basename(os.path.dirname(path))


def offline(path: str) -> bool:
    """A file on an external disk that is not connected now: nothing can be said about it."""
    if not path.startswith("/Volumes/"):
        return False
    parts = path.split(os.sep)            # ['', 'Volumes', name, ...]
    return len(parts) > 3 and not os.path.exists(os.sep.join(parts[:3]))   # an ejected disk's folder goes away


def unreadable_roots() -> tuple:
    """Scan folders this process may not read (macOS permission not granted, disk not mounted).

    Nothing can be said about files below them, so they are never reported as missing.
    """
    blocked = []
    for root in roots():
        try:
            os.listdir(root)
        except OSError:
            blocked.append(root.rstrip(os.sep) + os.sep)
    return tuple(blocked)


# ── reading ─────────────────────────────────────────────────────────────────

def _paper(row, files, categories, root_list, blocked=()) -> dict:
    return {
        "id": row["id"],
        "kind": row["kind"],
        "title": row["title"],
        "authors": json.loads(row["authors"] or "[]"),
        "journal": row["journal"],
        "year": row["year"],
        "doi": row["doi"],
        "abstract": row["abstract"],
        "note": row["note"],
        "starred": bool(row["starred"]),
        "categories": sorted(categories, key=str.casefold),
        "files": [{
            "path": f["path"],
            "name": os.path.basename(f["path"]),
            "folder": tidy_path(os.path.dirname(f["path"])),
            "place": place(f["path"], root_list),
            "role": f["role"],
            "pages": f["pages"],
            "offline": offline(f["path"]),
            "missing": not offline(f["path"]) and not f["path"].startswith(blocked) and not os.path.exists(f["path"]),
        } for f in files],
        "added_at": row["added_at"],
        "updated_at": row["updated_at"],
    }


def papers(ids=None) -> list:
    """Every entry (or just ``ids``), newest first."""
    conn = connect()
    where, args = "", []
    if ids is not None:
        ids = list(ids)
        if not ids:
            return []
        where = f" WHERE id IN ({','.join('?' * len(ids))})"
        args = ids
    rows = conn.execute("SELECT * FROM papers" + where + " ORDER BY added_at DESC, id", args).fetchall()
    file_where = where.replace("id IN", "paper_id IN")
    files, cats = {}, {}
    for f in conn.execute("SELECT path, paper_id, role, pages FROM files" + file_where
                          + " ORDER BY role, path", args):
        files.setdefault(f["paper_id"], []).append(f)
    for link in conn.execute(
            "SELECT pc.paper_id, c.name FROM paper_categories pc JOIN categories c ON c.id = pc.category_id"
            + file_where.replace("paper_id IN", "pc.paper_id IN"), args):
        cats.setdefault(link["paper_id"], []).append(link["name"])
    root_list, blocked = roots(), unreadable_roots()
    return [_paper(row, files.get(row["id"], []), cats.get(row["id"], []), root_list, blocked) for row in rows]


def resolve_id(ref: str) -> str:
    """Accept a full id or an unambiguous prefix of one."""
    ref = (ref or "").strip().lower()
    if not ref:
        raise XPaperError("缺少文献 id")
    rows = connect().execute("SELECT id FROM papers WHERE id LIKE ? LIMIT 3", (ref + "%",)).fetchall()
    if not rows:
        raise XPaperError(f"没有 id 为 {ref} 的文献")
    exact = [row["id"] for row in rows if row["id"] == ref]
    if exact:
        return exact[0]
    if len(rows) > 1:
        raise XPaperError(f"id 前缀 {ref} 对应多篇文献，请写完整")
    return rows[0]["id"]


def get_paper(ref: str) -> dict:
    return papers([resolve_id(ref)])[0]


def categories() -> list:
    rows = connect().execute(
        "SELECT c.id, c.name, COUNT(p.id) AS count FROM categories c "
        "LEFT JOIN paper_categories pc ON pc.category_id = c.id "
        "LEFT JOIN papers p ON p.id = pc.paper_id AND p.kind = 'paper' "
        "GROUP BY c.id ORDER BY c.name COLLATE NOCASE").fetchall()
    return [dict(row) for row in rows]


def library() -> dict:
    return {"papers": papers(), "categories": categories(), "settings": settings(), "rev": revision()}


def _haystack(paper: dict) -> str:
    parts = [paper["title"], " ".join(paper["authors"]), paper["journal"], str(paper["year"] or ""),
             paper["doi"], paper["abstract"], paper["note"], " ".join(paper["categories"])]
    parts += [f["path"] for f in paper["files"]]
    return " ".join(parts).casefold()


def search(query: str = "", category: str = None, uncategorized: bool = False, place_name: str = None,
           kind: str = "paper", no_abstract: bool = False, starred: bool = False, limit: int = None) -> list:
    """Filter the library. Every word of ``query`` must appear somewhere in an entry."""
    words = (query or "").casefold().split()
    wanted = category.casefold() if category else None
    found = []
    for paper in papers():
        if kind and paper["kind"] != kind:
            continue
        if wanted and wanted not in [name.casefold() for name in paper["categories"]]:
            continue
        if uncategorized and paper["categories"]:
            continue
        if no_abstract and paper["abstract"]:
            continue
        if starred and not paper["starred"]:
            continue
        if place_name and place_name not in [f["place"] for f in paper["files"]]:
            continue
        if words:
            hay = _haystack(paper)
            if not all(word in hay for word in words):
                continue
        found.append(paper)
        if limit and len(found) >= limit:
            break
    return found


# ── editing ─────────────────────────────────────────────────────────────────

def clean_authors(value) -> list:
    if value is None:
        return []
    if isinstance(value, str):
        value = re.split(r"\s*[;\n；]\s*", value) if re.search(r"[;\n；]", value) else re.split(r"\s*[,，]\s*", value)
    if not isinstance(value, (list, tuple)):
        raise XPaperError("作者应为列表，或用分号隔开的文字")
    return [re.sub(r"\s+", " ", str(name)).strip() for name in value if str(name).strip()]


def clean_doi(value) -> str:
    text = str(value or "").strip()
    text = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", text, flags=re.I)
    return text.rstrip(".,;")


def _clean(field: str, value):
    if field == "authors":
        return json.dumps(clean_authors(value), ensure_ascii=False)
    if field == "year":
        if value in (None, ""):
            return None
        try:
            year = int(value)
        except (TypeError, ValueError):
            raise XPaperError("年份应为数字") from None
        if not 1500 <= year <= 2200:
            raise XPaperError("年份不合理")
        return year
    if field == "kind":
        if value not in KINDS:
            raise XPaperError("kind 只能是 paper 或 other")
        return value
    if field == "doi":
        return clean_doi(value)
    text = str(value or "")
    if field in ("title", "journal"):
        text = re.sub(r"\s+", " ", text)
    return text.strip()


def update_paper(ref: str, by_hand: bool = True, **changes) -> dict:
    """Change fields of one entry. Fields changed by hand are locked against automatic updates."""
    paper_id = resolve_id(ref)
    unknown = set(changes) - set(EDITABLE)
    if unknown:
        raise XPaperError(f"不能修改的字段：{', '.join(sorted(unknown))}")
    if not changes:
        raise XPaperError("没有要修改的内容")
    values = {field: _clean(field, value) for field, value in changes.items()}
    if "title" in values and not values["title"]:
        raise XPaperError("标题不能为空")
    with write() as conn:
        row = conn.execute("SELECT locked FROM papers WHERE id = ?", (paper_id,)).fetchone()
        locked = set(json.loads(row["locked"]))
        if by_hand:
            locked |= {field for field in values if field in LOCKABLE}
        else:
            values = {field: value for field, value in values.items() if field not in locked}
        sets = ", ".join(f"{field} = ?" for field in values)
        if sets:
            conn.execute(f"UPDATE papers SET {sets}, locked = ?, updated_at = ? WHERE id = ?",
                         (*values.values(), json.dumps(sorted(locked)), now(), paper_id))
        if values.get("kind") == "paper":   # newly counted as literature: worth looking up
            conn.execute("UPDATE papers SET lookup = 'none' WHERE id = ? AND doi = '' AND lookup = 'miss'", (paper_id,))
    return get_paper(paper_id)


def set_starred(refs, starred: bool = True) -> list:
    """Star entries, or take the star away."""
    ids = [resolve_id(ref) for ref in refs]
    if not ids:
        raise XPaperError("没有指定文献")
    with write() as conn:
        conn.executemany("UPDATE papers SET starred = ? WHERE id = ?", [(int(bool(starred)), paper_id) for paper_id in ids])
    return papers(ids)


def delete_paper(ref: str) -> dict:
    """Forget an entry whose PDFs are gone. Entries with a file on disk can only be hidden."""
    paper = get_paper(ref)
    if any(not f["missing"] for f in paper["files"]):
        raise XPaperError("这篇文献的 PDF 还在磁盘上；可以把它移出文献列表（kind=other），不会删除文件")
    with write() as conn:
        conn.execute("DELETE FROM papers WHERE id = ?", (paper["id"],))
    return paper


# ── categories ──────────────────────────────────────────────────────────────

def _category_name(name) -> str:
    text = re.sub(r"\s+", " ", str(name or "")).strip()
    if not text:
        raise XPaperError("分类名不能为空")
    if len(text) > 60:
        raise XPaperError("分类名太长（最多 60 个字符）")
    return text


def _category_id(conn, name: str, create: bool = False):
    row = conn.execute("SELECT id FROM categories WHERE name = ?", (name,)).fetchone()
    if row:
        return row["id"]
    if not create:
        raise XPaperError(f"没有名为“{name}”的分类")
    return conn.execute("INSERT INTO categories(name) VALUES (?)", (name,)).lastrowid


def add_category(name) -> list:
    name = _category_name(name)
    with write() as conn:
        if conn.execute("SELECT 1 FROM categories WHERE name = ?", (name,)).fetchone():
            raise XPaperError(f"分类“{name}”已存在")
        conn.execute("INSERT INTO categories(name) VALUES (?)", (name,))
    return categories()


def rename_category(old, new) -> list:
    old, new = _category_name(old), _category_name(new)
    with write() as conn:
        category = _category_id(conn, old)
        clash = conn.execute("SELECT id FROM categories WHERE name = ? AND id != ?", (new, category)).fetchone()
        if clash:  # renaming onto an existing category merges the two
            conn.execute("INSERT OR IGNORE INTO paper_categories(paper_id, category_id) "
                         "SELECT paper_id, ? FROM paper_categories WHERE category_id = ?", (clash["id"], category))
            conn.execute("DELETE FROM categories WHERE id = ?", (category,))
        else:
            conn.execute("UPDATE categories SET name = ? WHERE id = ?", (new, category))
    return categories()


def delete_category(name) -> list:
    """Remove a category. The papers in it stay in the library."""
    name = _category_name(name)
    with write() as conn:
        conn.execute("DELETE FROM categories WHERE id = ?", (_category_id(conn, name),))
    return categories()


def check_categories(names) -> list:
    """Clean category names and make sure each one exists.

    An unknown name is refused rather than quietly created: it is usually an old name of a
    category the user has since renamed, or a near-duplicate. The error names the close ones.
    """
    names = [_category_name(name) for name in names]
    existing = [row["name"] for row in connect().execute("SELECT name FROM categories ORDER BY name")]
    known = {item.lower() for item in existing}          # names are case-insensitive
    for name in names:
        if name.lower() in known:
            continue
        close = [item for item in existing if item in name or name in item]
        close += [item for item in difflib.get_close_matches(name, existing, n=3, cutoff=0.5) if item not in close]
        hint = ("相近的分类：" + "、".join(f"“{item}”" for item in close[:3]) + "。") if close else ""
        raise XPaperError(f"没有“{name}”这个分类。{hint}确实要新建的话请明确指定"
                          f"（命令行加 --new，MCP 传 create: true）。")
    return names


def categorize(refs, add=(), remove=(), replace=None, create=False) -> list:
    """Put papers into / take them out of categories, by name.

    ``replace`` sets the exact list of categories instead. Unknown names are refused
    unless ``create`` is true (see check_categories).
    """
    ids = [resolve_id(ref) for ref in refs]
    if not ids:
        raise XPaperError("没有指定文献")
    wanted = replace if replace is not None else add
    add = [_category_name(name) for name in wanted] if create else check_categories(wanted)
    remove = [_category_name(name) for name in remove]
    with write() as conn:
        add_ids = [_category_id(conn, name, create=create) for name in add]
        for paper_id in ids:
            if replace is not None:
                conn.execute("DELETE FROM paper_categories WHERE paper_id = ?", (paper_id,))
            for name in remove:
                row = conn.execute("SELECT id FROM categories WHERE name = ?", (name,)).fetchone()
                if row:
                    conn.execute("DELETE FROM paper_categories WHERE paper_id = ? AND category_id = ?",
                                 (paper_id, row["id"]))
            for category in add_ids:
                conn.execute("INSERT OR IGNORE INTO paper_categories(paper_id, category_id) VALUES (?, ?)",
                             (paper_id, category))
    return papers(ids)


# ── used by the scanner ─────────────────────────────────────────────────────

# ── highlights (the app's reader) ───────────────────────────────────────────
# Single statements outside write(): a highlight does not change the list, so the page need not reload.

HIGHLIGHT_COLORS = ("yellow", "green", "blue", "pink")
HIGHLIGHT_KINDS = ("highlight", "note")
NOTE_LIMIT = 20000


def _digest_of(path: str) -> str:
    row = connect().execute("SELECT digest FROM files WHERE path = ?", (str(path),)).fetchone()
    if not row:
        raise XPaperError("这个文件不在文献库里")
    return row["digest"]


def _highlight(row) -> dict:
    return {"id": row["id"], "kind": row["kind"], "page": row["page"], "rects": json.loads(row["rects"]),
            "color": row["color"], "text": row["text"], "note": row["note"], "created": row["created"]}


def _note_text(note) -> str:
    text = str(note or "").strip()
    if len(text) > NOTE_LIMIT:
        raise XPaperError(f"批注太长（最多 {NOTE_LIMIT} 字）")
    return text


def highlights(path: str) -> list:
    rows = connect().execute("SELECT * FROM highlights WHERE digest = ? ORDER BY page, id",
                             (_digest_of(path),)).fetchall()
    return [_highlight(row) for row in rows]


def add_highlight(path: str, page, rects, color: str = "yellow", text: str = "", note: str = "",
                  kind: str = "highlight") -> dict:
    """A highlight (one rectangle per line) or, with kind='note', a comment pinned at one point."""
    if color not in HIGHLIGHT_COLORS:
        raise XPaperError("高亮颜色只能是 " + "、".join(HIGHLIGHT_COLORS))
    if kind not in HIGHLIGHT_KINDS:
        raise XPaperError("批注类型只能是 " + "、".join(HIGHLIGHT_KINDS))
    try:
        page = int(page)
        boxes = [[float(value) for value in rect] for rect in rects]
    except (TypeError, ValueError):
        raise XPaperError("高亮的位置不对") from None
    if page < 0 or not boxes or any(len(box) != 4 for box in boxes) or (kind == "note" and len(boxes) != 1):
        raise XPaperError("高亮的位置不对")
    note = _note_text(note)
    if kind == "note" and not note:
        raise XPaperError("批注是空的")
    conn = connect()
    cursor = conn.execute(
        "INSERT INTO highlights(digest, page, rects, color, text, created, note, kind) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (_digest_of(path), page, json.dumps(boxes), color, str(text or "")[:4000], now(), note, kind))
    return _highlight(conn.execute("SELECT * FROM highlights WHERE id = ?", (cursor.lastrowid,)).fetchone())


def update_highlight(highlight_id, color=None, note=None) -> dict:
    """Change the colour and/or the comment of a highlight or pinned note."""
    changes = {}
    if color is not None:
        if color not in HIGHLIGHT_COLORS:
            raise XPaperError("高亮颜色只能是 " + "、".join(HIGHLIGHT_COLORS))
        changes["color"] = color
    if note is not None:
        changes["note"] = _note_text(note)
    if not changes:
        raise XPaperError("没有要改的内容")
    conn = connect()
    sets = ", ".join(f"{column} = ?" for column in changes)
    if conn.execute(f"UPDATE highlights SET {sets} WHERE id = ?", (*changes.values(), int(highlight_id))).rowcount == 0:
        raise LookupError(highlight_id)
    return _highlight(conn.execute("SELECT * FROM highlights WHERE id = ?", (int(highlight_id),)).fetchone())


def delete_highlight(highlight_id) -> None:
    if connect().execute("DELETE FROM highlights WHERE id = ?", (int(highlight_id),)).rowcount == 0:
        raise LookupError(highlight_id)


def known_files() -> dict:
    rows = connect().execute("SELECT path, paper_id, digest, size, mtime, role FROM files").fetchall()
    return {row["path"]: dict(row) for row in rows}


def file_by_digest(digest: str):
    row = connect().execute("SELECT path, paper_id, role, pages, hints FROM files WHERE digest = ? LIMIT 1",
                            (digest,)).fetchone()
    return dict(row) if row else None


def new_paper(conn, fields: dict, added_at: str) -> str:
    paper_id = secrets.token_hex(4)
    while conn.execute("SELECT 1 FROM papers WHERE id = ?", (paper_id,)).fetchone():
        paper_id = secrets.token_hex(4)
    conn.execute(
        "INSERT INTO papers(id, kind, title, authors, journal, year, abstract, locked, added_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (paper_id, fields.get("kind", "paper"), fields.get("title", ""),
         json.dumps(fields.get("authors", []), ensure_ascii=False), fields.get("journal", ""),
         fields.get("year"), fields.get("abstract", ""), json.dumps(fields.get("locked", [])),
         added_at, now()))
    return paper_id


def put_file(conn, path: str, paper_id: str, digest: str, size: int, mtime: float,
             pages=None, role: str = "main", hints: dict = None) -> None:
    conn.execute(
        "INSERT INTO files(path, paper_id, digest, size, mtime, pages, role, hints) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(path) DO UPDATE SET paper_id = excluded.paper_id, digest = excluded.digest, "
        "size = excluded.size, mtime = excluded.mtime, pages = excluded.pages, role = excluded.role, "
        "hints = excluded.hints",
        (path, paper_id, digest, size, mtime, pages, role, json.dumps(hints or {}, ensure_ascii=False)))


def drop_orphans(conn) -> int:
    """Remove entries that have no file left, unless the user put work into them."""
    rows = conn.execute(
        "SELECT p.id FROM papers p WHERE NOT EXISTS (SELECT 1 FROM files f WHERE f.paper_id = p.id) "
        "AND p.note = '' AND p.locked = '[]' AND p.starred = 0 "
        "AND NOT EXISTS (SELECT 1 FROM paper_categories pc WHERE pc.paper_id = p.id)").fetchall()
    conn.executemany("DELETE FROM papers WHERE id = ?", [(row["id"],) for row in rows])
    return len(rows)


def merge_papers(conn, source: str, target: str) -> None:
    """Fold ``source`` into ``target``: files, categories and notes move over."""
    if source == target:
        return
    conn.execute("UPDATE files SET paper_id = ? WHERE paper_id = ?", (target, source))
    conn.execute("INSERT OR IGNORE INTO paper_categories(paper_id, category_id) "
                 "SELECT ?, category_id FROM paper_categories WHERE paper_id = ?", (target, source))
    old, new = (conn.execute("SELECT note, added_at, starred FROM papers WHERE id = ?", (ref,)).fetchone()
                for ref in (source, target))
    note = "\n".join(text for text in (new["note"], old["note"]) if text)
    conn.execute("UPDATE papers SET note = ?, added_at = ?, starred = ?, updated_at = ? WHERE id = ?",
                 (note, min(old["added_at"], new["added_at"]), max(old["starred"], new["starred"]), now(), target))
    conn.execute("DELETE FROM papers WHERE id = ?", (source,))
