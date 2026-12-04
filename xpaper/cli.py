"""Command line: everything the app can do, for the terminal and for Claude."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from . import __version__, scanner, store

SKILL_SOURCE = Path(__file__).with_name("skill") / "SKILL.md"


def _launcher() -> list:
    """The command that runs this checkout: [python, bin/xpaper]."""
    return [sys.executable, str(Path(__file__).resolve().parent.parent / "bin" / "xpaper")]


def _brief(paper: dict) -> dict:
    return {
        "id": paper["id"],
        "title": paper["title"],
        "first_author": paper["authors"][0] if paper["authors"] else "",
        "journal": paper["journal"],
        "year": paper["year"],
        "doi": paper["doi"],
        "categories": paper["categories"],
        "starred": paper["starred"],
        "has_abstract": bool(paper["abstract"]),
        "files": [f["path"] for f in paper["files"]],
    }


def _line(paper: dict) -> str:
    who = paper["authors"][0].split()[-1] if paper["authors"] else "-"
    cats = f"  [{', '.join(paper['categories'])}]" if paper["categories"] else ""
    star = "★ " if paper["starred"] else ""
    return f"{paper['id']}  {paper['year'] or '----'}  {who:<14.14}  {star}{paper['title'][:96]}{cats}"


def _show(paper: dict) -> str:
    lines = [f"id        {paper['id']}" + ("" if paper["kind"] == "paper" else "   (其他 PDF，不在文献列表里)"),
             f"标题      {paper['title']}"]
    if paper["authors"]:
        lines.append(f"作者      {', '.join(paper['authors'])}")
    source = " · ".join(str(part) for part in (paper["journal"], paper["year"]) if part)
    if source:
        lines.append(f"出处      {source}")
    if paper["doi"]:
        lines.append(f"DOI       {paper['doi']}")
    lines.append(f"分类      {', '.join(paper['categories']) or '（未分类）'}")
    if paper["starred"]:
        lines.append("星标      ★")
    for item in paper["files"]:
        flag = "  [附件]" if item["role"] == "si" else ""
        gone = "  [文件已不在]" if item["missing"] else ""
        lines.append(f"文件      {item['path']}{flag}{gone}")
    if paper["note"]:
        lines.append(f"备注      {paper['note']}")
    lines.append("")
    lines.append(paper["abstract"] or "（暂无摘要）")
    return "\n".join(lines)


def _print(args, papers: list) -> None:
    if getattr(args, "json", False):
        print(json.dumps([_brief(paper) for paper in papers], ensure_ascii=False, indent=1))
    else:
        for paper in papers:
            print(_line(paper))
        print(f"\n{len(papers)} 条")


# ── commands ────────────────────────────────────────────────────────────────

def cmd_serve(args):
    from . import server

    server.serve(port=args.port, open_browser=args.open, verbose=args.verbose)


def cmd_scan(args):
    def report(phase, done, total):
        if phase == "read" and total:
            print(f"\r读取 {done}/{total}", end="", file=sys.stderr, flush=True)
        elif phase == "lookup" and not done:
            print("\n联网补全信息…", file=sys.stderr, flush=True)

    stats = scanner.scan(report, online=False if args.offline else None)
    print(f"新增 {stats['added']} 个 PDF，移动 {stats['moved']}，移除 {stats['removed']}，"
          f"补全 {stats['resolved']} 篇，关联附件 {stats['linked']} 个")
    for root in stats["blocked"]:
        print(f"无法读取：{root}")


def cmd_fullscan(args):
    def report(phase, done, total):
        if phase == "full-walk" and total:
            print(f"\r已查看 {total} 个文件夹，找到 {done} 个 PDF", end="", file=sys.stderr, flush=True)
        elif phase == "read" and total:
            print(f"\r读取新 PDF {done}/{total}          ", end="", file=sys.stderr, flush=True)
        elif phase == "lookup" and not done:
            print("\n联网补全信息…", file=sys.stderr, flush=True)

    print("查找：" + "、".join(store.tidy_path(place) for place in scanner.full_scan_places()), file=sys.stderr)
    stats = scanner.full_scan(report, online=False if args.offline else None, dry_run=args.dry_run)
    print(file=sys.stderr)
    if args.dry_run:
        print(f"共 {stats['found']} 个 PDF，其中 {stats['new']} 个不在文献库、也不在常规扫描的文件夹里：")
        for where, count in sorted(stats["where"].items(), key=lambda item: -item[1])[:40]:
            print(f"  {count:>5}  {where}")
    else:
        print(f"共 {stats['found']} 个 PDF；新加入 {stats['added']} 个，其中文献 {stats['papers']} 篇")
    if stats["cloud"]:
        print(f"{stats['cloud']} 个 iCloud 文件没有下载到这台 Mac，跳过（在访达里下载后再扫描即可）")
    for place in stats["blocked"]:
        print(f"无法读取：{place}")


def cmd_list(args):
    papers = store.search(" ".join(args.query), category=args.category, uncategorized=args.uncategorized,
                          place_name=args.place, kind="other" if args.other else "paper",
                          no_abstract=args.no_abstract, starred=args.starred, limit=args.limit)
    _print(args, papers)


def cmd_show(args):
    paper = store.get_paper(args.id)
    print(json.dumps(paper, ensure_ascii=False, indent=1) if args.json else _show(paper))


def cmd_add(args):
    if args.category and not args.new:
        store.check_categories(args.category)      # refuse a wrong name before registering anything
    papers = scanner.add(args.paths, online=False if args.offline else None)
    ids = [paper["id"] for paper in papers]
    if args.category:
        papers = store.categorize(ids, add=args.category, create=args.new)
    if args.note:
        papers = [store.update_paper(paper_id, note=args.note) for paper_id in ids]
    for paper in papers:
        print(_show(paper) if not args.json else json.dumps(paper, ensure_ascii=False, indent=1))
        print()


def cmd_set(args):
    changes = {field: getattr(args, field) for field in ("title", "authors", "journal", "year", "doi", "abstract", "note")
               if getattr(args, field) is not None}
    if args.abstract_file:
        changes["abstract"] = sys.stdin.read() if args.abstract_file == "-" else Path(args.abstract_file).read_text("utf-8")
    print(_show(store.update_paper(args.id, **changes)))


def cmd_tag(args):
    if not args.add and not args.remove:
        raise store.XPaperError("用 --add 或 --remove 指定分类")
    _print(args, store.categorize(args.ids, add=args.add or [], remove=args.remove or [], create=args.new))


def cmd_categories(args):
    for item in store.categories():
        print(f"{item['count']:>4}  {item['name']}")


def cmd_category(args):
    if args.action == "add":
        store.add_category(args.name)
    elif args.action == "rm":
        store.delete_category(args.name)
    else:
        if not args.new_name:
            raise store.XPaperError("rename 需要新名称")
        store.rename_category(args.name, args.new_name)
    cmd_categories(args)


def cmd_hide(args):
    kind = "other" if args.command == "hide" else "paper"
    for ref in args.ids:
        print(_line(store.update_paper(ref, kind=kind)))


def cmd_star(args):
    for paper in store.set_starred(args.ids, starred=args.command == "star"):
        print(_line(paper))


def cmd_fetch(args):
    print(_show(scanner.fetch(args.id, doi=args.doi, by_title=args.by_title)))


def cmd_open(args):
    paper = store.get_paper(args.id)
    target = next((item for item in paper["files"] if not item["missing"]), None)
    if not target:
        raise store.XPaperError("这篇文献的 PDF 已不在磁盘上")
    subprocess.run(["/usr/bin/open", "-R", target["path"]] if args.reveal else ["/usr/bin/open", target["path"]], check=False)
    print(target["path"])


def cmd_rm(args):
    paper = store.delete_paper(args.id)
    print(f"已从列表删除：{paper['title']}")


def cmd_roots(args):
    current = store.settings()["roots"]
    if args.action == "add":
        current = store.save_settings(roots=current + [args.path])["roots"]
    elif args.action == "rm":
        wanted = store.tidy_path(os.path.abspath(os.path.expanduser(args.path)))
        current = store.save_settings(roots=[root for root in current if root != wanted])["roots"]
    print("\n".join(current))


def cmd_theme(args):
    theme = store.save_settings(theme=args.theme)["theme"] if args.theme else store.settings()["theme"]
    print({"light": "浅色", "sepia": "护眼米色", "dark": "深色", "navy": "深蓝", "forest": "墨绿",
           "system": "跟随系统"}.get(theme, theme))


def cmd_mcp(args):
    from . import mcp_server

    mcp_server.serve()


def cmd_mcp_config(args):
    command = _launcher()
    print(json.dumps({"mcpServers": {"xpaper": {"command": command[0], "args": command[1:] + ["mcp"]}}},
                     ensure_ascii=False, indent=2))


def cmd_install_skill(args):
    target = Path(args.dir).expanduser() if args.dir else Path.home() / ".claude" / "skills" / "xpaper"
    target.mkdir(parents=True, exist_ok=True)
    command = " ".join(_launcher())
    (target / "SKILL.md").write_text(SKILL_SOURCE.read_text("utf-8").replace("{{XPAPER}}", command), "utf-8")
    print(f"已写入 {target / 'SKILL.md'}")


def cmd_install_app(args):
    from . import macapp

    app = macapp.install(_launcher(), directory=args.dir)
    print(f"已生成 {app}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="xpaper", description="One plain list of every paper PDF on this Mac.")
    parser.add_argument("--version", action="version", version=f"xpaper {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="run the app at http://localhost:3778")
    p.add_argument("--port", type=int, default=3778)
    p.add_argument("--open", action="store_true", help="open it in the browser")
    p.add_argument("--verbose", action="store_true")
    p.set_defaults(run=cmd_serve)

    p = sub.add_parser("scan", help="look for new, moved and deleted PDFs now")
    p.add_argument("--offline", action="store_true", help="do not look anything up online")
    p.set_defaults(run=cmd_scan)

    p = sub.add_parser("fullscan", help="look once through the whole user folder, iCloud Drive and connected disks")
    p.add_argument("--dry-run", action="store_true", help="only count what would be added")
    p.add_argument("--offline", action="store_true", help="do not look anything up online")
    p.set_defaults(run=cmd_fullscan)

    p = sub.add_parser("list", help="search the library")
    p.add_argument("query", nargs="*", help="words that must all appear (title, authors, abstract, file name…)")
    p.add_argument("--category")
    p.add_argument("--uncategorized", action="store_true")
    p.add_argument("--place", help="top-level folder name, as in the sidebar")
    p.add_argument("--no-abstract", action="store_true", help="only entries without an abstract")
    p.add_argument("--other", action="store_true", help="list PDFs that are not literature instead")
    p.add_argument("--starred", action="store_true", help="only starred entries")
    p.add_argument("--limit", type=int)
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=cmd_list)

    p = sub.add_parser("show", help="everything about one entry, abstract included")
    p.add_argument("id")
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=cmd_show)

    p = sub.add_parser("add", help="register PDFs as literature right away")
    p.add_argument("paths", nargs="+")
    p.add_argument("--category", action="append", help="put them in this existing category (repeatable)")
    p.add_argument("--new", action="store_true", help="create --category names that do not exist yet")
    p.add_argument("--note")
    p.add_argument("--offline", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=cmd_add)

    p = sub.add_parser("set", help="edit an entry")
    p.add_argument("id")
    for field in ("title", "authors", "journal", "year", "doi", "abstract", "note"):
        p.add_argument("--" + field)
    p.add_argument("--abstract-file", help="read the abstract from a file, or - for stdin")
    p.set_defaults(run=cmd_set)

    p = sub.add_parser("tag", help="put entries into / take them out of categories")
    p.add_argument("ids", nargs="+")
    p.add_argument("--add", action="append", help="an existing category (see `categories`)")
    p.add_argument("--remove", action="append")
    p.add_argument("--new", action="store_true", help="create --add names that do not exist yet")
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=cmd_tag)

    p = sub.add_parser("categories", help="list categories")
    p.set_defaults(run=cmd_categories)

    p = sub.add_parser("category", help="add, rename or remove a category")
    p.add_argument("action", choices=("add", "rename", "rm"))
    p.add_argument("name")
    p.add_argument("new_name", nargs="?")
    p.set_defaults(run=cmd_category)

    for name, text in (("hide", "move entries out of the literature list (files are untouched)"),
                       ("unhide", "move PDFs into the literature list")):
        p = sub.add_parser(name, help=text)
        p.add_argument("ids", nargs="+")
        p.set_defaults(run=cmd_hide)

    for name, text in (("star", "star entries"), ("unstar", "take the star away")):
        p = sub.add_parser(name, help=text)
        p.add_argument("ids", nargs="+")
        p.set_defaults(run=cmd_star)

    p = sub.add_parser("fetch", help="fill an entry from Crossref")
    p.add_argument("id")
    p.add_argument("--doi", help="use this DOI")
    p.add_argument("--by-title", action="store_true", help="search Crossref for the entry's title")
    p.set_defaults(run=cmd_fetch)

    p = sub.add_parser("open", help="open an entry's PDF")
    p.add_argument("id")
    p.add_argument("--reveal", action="store_true", help="show it in Finder instead")
    p.set_defaults(run=cmd_open)

    p = sub.add_parser("rm", help="forget an entry whose PDF is gone")
    p.add_argument("id")
    p.set_defaults(run=cmd_rm)

    p = sub.add_parser("roots", help="folders that are scanned")
    p.add_argument("action", nargs="?", choices=("add", "rm"))
    p.add_argument("path", nargs="?")
    p.set_defaults(run=cmd_roots)

    p = sub.add_parser("theme", help="show or set the app's look: light, sepia, dark, navy, forest or system")
    p.add_argument("theme", nargs="?", choices=store.THEMES)
    p.set_defaults(run=cmd_theme)

    p = sub.add_parser("mcp", help="run the MCP server (stdio)")
    p.set_defaults(run=cmd_mcp)
    p = sub.add_parser("mcp-config", help="print the MCP configuration snippet")
    p.set_defaults(run=cmd_mcp_config)
    p = sub.add_parser("install-skill", help="write the Claude Code skill")
    p.add_argument("--dir")
    p.set_defaults(run=cmd_install_skill)
    p = sub.add_parser("install-app", help="build XPaper.app (macOS)")
    p.add_argument("--dir")
    p.set_defaults(run=cmd_install_app)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        args.run(args)
    except store.XPaperError as exc:
        print(f"xpaper: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0
