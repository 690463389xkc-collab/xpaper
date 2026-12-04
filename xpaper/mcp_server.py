"""A tiny MCP server (stdio, newline-delimited JSON-RPC) so Claude can manage the
library from a conversation. Standard library only."""
from __future__ import annotations

import json
import subprocess
import sys

from . import __version__, scanner, store

PROTOCOL_VERSION = "2025-06-18"

INSTRUCTIONS = (
    "XPaper is the user's literature library: one list of every paper PDF on their Mac, wherever the file "
    "lives. Whenever you download or save a paper PDF for the user, register it with add_papers (and put it "
    "in a fitting category) so they can find it later without going back to the conversation. Before "
    "re-downloading a paper, search_papers first. XPaper never moves, renames or deletes PDF files."
)

_ids = {"type": "array", "items": {"type": "string"}, "description": "Entry ids (8 hex characters)"}
_names = {"type": "array", "items": {"type": "string"}}

TOOLS = [
    {
        "name": "search_papers",
        "description": "Search the literature library. Every word of the query must appear in an entry's title, "
                       "authors, journal, abstract, note, categories or file path. Returns compact entries; "
                       "use get_paper for the abstract and file locations.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Words to look for; omit to list everything"},
                "category": {"type": "string", "description": "Only this category"},
                "uncategorized": {"type": "boolean", "description": "Only entries with no category"},
                "folder": {"type": "string", "description": "Only PDFs under this top-level folder (as in the sidebar)"},
                "no_abstract": {"type": "boolean", "description": "Only entries that have no abstract yet"},
                "starred": {"type": "boolean", "description": "Only entries the user starred"},
                "other_pdfs": {"type": "boolean", "description": "List PDFs that are not counted as literature instead"},
                "limit": {"type": "integer", "description": "Maximum number of entries (default 50)"},
            },
        },
    },
    {
        "name": "get_paper",
        "description": "Everything about one entry: title, authors, journal, year, DOI, abstract, note, "
                       "categories and where its PDF files are on disk.",
        "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
    },
    {
        "name": "add_papers",
        "description": "Register PDF files as literature right away (absolute paths). Title, authors and abstract "
                       "are filled in automatically from the PDF and by DOI. Call this after downloading a paper.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "paths": {"type": "array", "items": {"type": "string"}, "description": "Absolute paths of PDF files"},
                "categories": {**_names, "description": "Existing categories to put them in (call list_categories "
                                                        "first; the user renames them). Unknown names are refused."},
                "create": {"type": "boolean", "description": "Create category names that do not exist yet. "
                                                             "Only when the user wants a new category."},
                "note": {"type": "string", "description": "A note, e.g. why it was downloaded"},
            },
            "required": ["paths"],
        },
    },
    {
        "name": "update_paper",
        "description": "Correct an entry's details. Only the fields you pass are changed. kind 'other' moves it "
                       "out of the literature list (the file is untouched); 'paper' moves it in.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "title": {"type": "string"},
                "authors": {"type": "array", "items": {"type": "string"}},
                "journal": {"type": "string"},
                "year": {"type": "integer"},
                "doi": {"type": "string"},
                "abstract": {"type": "string"},
                "note": {"type": "string"},
                "kind": {"type": "string", "enum": ["paper", "other"]},
                "starred": {"type": "boolean", "description": "Star the entry (true) or take the star away (false)"},
            },
            "required": ["id"],
        },
    },
    {
        "name": "categorize",
        "description": "Put entries into categories and/or take them out. Use the current names from "
                       "list_categories (the user renames categories); an unknown name is refused unless create "
                       "is true. An entry can be in several categories.",
        "inputSchema": {
            "type": "object",
            "properties": {"ids": _ids, "add": {**_names, "description": "Existing category names to add"},
                           "remove": {**_names, "description": "Category names to remove"},
                           "create": {"type": "boolean", "description": "Create add names that do not exist yet. "
                                                                        "Only when the user wants a new category."}},
            "required": ["ids"],
        },
    },
    {
        "name": "list_categories",
        "description": "All categories with the number of papers in each.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "manage_category",
        "description": "Create, rename or delete a category. Renaming onto an existing name merges the two. "
                       "Deleting a category never deletes papers; confirm with the user first unless they asked.",
        "inputSchema": {
            "type": "object",
            "properties": {"action": {"type": "string", "enum": ["create", "rename", "delete"]},
                           "name": {"type": "string"}, "new_name": {"type": "string"}},
            "required": ["action", "name"],
        },
    },
    {
        "name": "fetch_metadata",
        "description": "Fill an entry's title, authors, journal, year and abstract from Crossref: by the DOI you "
                       "give, by the DOI it already has, or (by_title) by searching for its current title.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "doi": {"type": "string"}, "by_title": {"type": "boolean"}},
            "required": ["id"],
        },
    },
    {
        "name": "scan_library",
        "description": "Look for new, moved and deleted PDFs in the scanned folders now. With full, look once "
                       "through the whole user folder, iCloud Drive and connected disks (takes minutes; runs in "
                       "the XPaper app when it is open, so the user sees the progress there).",
        "inputSchema": {"type": "object", "properties": {
            "full": {"type": "boolean", "description": "Full scan; only when the user asks for it"}}},
    },
    {
        "name": "open_paper",
        "description": "Open an entry's PDF on the user's Mac, or reveal it in Finder.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "reveal": {"type": "boolean", "description": "Show in Finder instead"}},
            "required": ["id"],
        },
    },
]


def _brief(paper: dict) -> dict:
    return {
        "id": paper["id"],
        "title": paper["title"],
        "first_author": paper["authors"][0] if paper["authors"] else "",
        "journal": paper["journal"],
        "year": paper["year"],
        "categories": paper["categories"],
        "starred": paper["starred"],
        "has_abstract": bool(paper["abstract"]),
        "folder": paper["files"][0]["place"] if paper["files"] else "",
    }


def _ask_app(path: str) -> bool:
    """Hand a request to the running XPaper app, if there is one."""
    import urllib.request

    request = urllib.request.Request("http://127.0.0.1:3778" + path, data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=2) as reply:
            return reply.status == 200
    except OSError:
        return False


def _call(name: str, args: dict):
    if name == "search_papers":
        found = store.search(args.get("query", ""), category=args.get("category"),
                             uncategorized=bool(args.get("uncategorized")), place_name=args.get("folder"),
                             kind="other" if args.get("other_pdfs") else "paper",
                             no_abstract=bool(args.get("no_abstract")), starred=bool(args.get("starred")))
        limit = int(args.get("limit") or 50)
        return {"total": len(found), "papers": [_brief(paper) for paper in found[:limit]]}
    if name == "get_paper":
        return store.get_paper(args.get("id"))
    if name == "add_papers":
        create = bool(args.get("create"))
        if args.get("categories") and not create:
            store.check_categories(args["categories"])   # refuse a wrong name before registering anything
        papers = scanner.add(args.get("paths") or [])
        ids = [paper["id"] for paper in papers]
        if args.get("categories"):
            store.categorize(ids, add=args["categories"], create=create)
        if args.get("note"):
            for paper_id in ids:
                store.update_paper(paper_id, note=args["note"])
        return store.papers(ids)
    if name == "update_paper":
        changes = {key: args[key] for key in store.EDITABLE if key in args}
        if not changes and "starred" not in args:
            raise store.XPaperError("nothing to change")
        if "starred" in args:
            store.set_starred([args.get("id")], bool(args["starred"]))
        return store.update_paper(args.get("id"), **changes) if changes else store.get_paper(args.get("id"))
    if name == "categorize":
        papers = store.categorize(args.get("ids") or [], add=args.get("add") or [], remove=args.get("remove") or [],
                                  create=bool(args.get("create")))
        return [{"id": paper["id"], "title": paper["title"], "categories": paper["categories"]} for paper in papers]
    if name == "list_categories":
        return store.categories()
    if name == "manage_category":
        action = args.get("action")
        if action == "create":
            return store.add_category(args.get("name"))
        if action == "rename":
            return store.rename_category(args.get("name"), args.get("new_name"))
        if action == "delete":
            return store.delete_category(args.get("name"))
        raise store.XPaperError("action must be create, rename or delete")
    if name == "fetch_metadata":
        return scanner.fetch(args.get("id"), doi=args.get("doi") or None, by_title=bool(args.get("by_title")))
    if name == "scan_library":
        if not args.get("full"):
            return scanner.scan()
        if _ask_app("/api/fullscan"):
            return {"started": "full scan running in the XPaper app; new papers appear there as they are found"}
        return scanner.full_scan()
    if name == "open_paper":
        paper = store.get_paper(args.get("id"))
        target = next((item for item in paper["files"] if not item["missing"]), None)
        if not target:
            raise store.XPaperError("the PDF is no longer on disk")
        subprocess.run(["/usr/bin/open", "-R", target["path"]] if args.get("reveal") else ["/usr/bin/open", target["path"]],
                       check=False)
        return {"opened": target["path"]}
    raise store.XPaperError(f"unknown tool {name!r}")


def _handle(message: dict):
    method = message.get("method")
    params = message.get("params") or {}
    if method == "initialize":
        return {
            "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "xpaper", "version": __version__},
            "instructions": INSTRUCTIONS,
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        try:
            result = _call(params.get("name"), params.get("arguments") or {})
        except store.XPaperError as exc:
            return {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True}
        text = json.dumps(result, ensure_ascii=False, indent=1)
        return {"content": [{"type": "text", "text": text}], "isError": False}
    raise LookupError(method)


def _send(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def serve() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            _send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            continue
        if not isinstance(message, dict) or "id" not in message:
            continue  # notifications need no reply
        try:
            _send({"jsonrpc": "2.0", "id": message["id"], "result": _handle(message)})
        except LookupError:
            _send({"jsonrpc": "2.0", "id": message["id"],
                   "error": {"code": -32601, "message": f"method not found: {message.get('method')}"}})
        except Exception as exc:  # never crash the host's connection
            _send({"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32603, "message": str(exc)}})
