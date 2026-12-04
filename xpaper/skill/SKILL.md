---
name: xpaper
description: The user's literature library, XPaper — one list of every paper PDF on their Mac, wherever the file lives. Use it (1) right after you download or save any paper PDF, to register it so the user can find it later without digging through the conversation; (2) before downloading a paper, to check whether it is already on disk; (3) whenever the user asks to find, open, sort, categorise, annotate or tidy their papers ("之前下载的那篇…", "把这几篇归到…类", "文献库", "找一下关于…的文献", "补一下摘要").
---

# XPaper

XPaper keeps one list of all paper PDFs on this Mac. It scans the user's folders by
itself, reads title / authors / abstract from each PDF and by DOI, and shows them in
an app the user browses. It only reads PDFs: it never moves, renames or deletes them.
Use the CLI below; never edit the database by hand. Changes show up in the app at once.

```bash
{{XPAPER}} list 固态电解质 interface           # search: every word must match (title, authors, abstract, file name…)
{{XPAPER}} list --category "催化" --json       # filters: --category, --uncategorized, --starred, --place <folder>, --no-abstract, --limit N
{{XPAPER}} show <id>                           # full details: abstract, DOI, file paths
{{XPAPER}} add "/abs/path/a.pdf" "/abs/path/b.pdf" --category "锂电池" --note "为 xx 课题下载"
{{XPAPER}} tag <id> <id> … --add "分类名" --remove "旧分类"
{{XPAPER}} categories                          # all categories with counts — run before add/tag; names change
{{XPAPER}} tag <id> --add "新分类" --new          # --new (also on add) only to create a category that does not exist
{{XPAPER}} category add|rename|rm "名称" ["新名称"]
{{XPAPER}} set <id> --title "…" --authors "A; B" --journal "…" --year 2025 --doi 10.x/y --note "…"
{{XPAPER}} set <id> --abstract-file -          # abstract from stdin (use for long text)
{{XPAPER}} fetch <id> [--doi 10.x/y | --by-title]   # refill title/authors/abstract from Crossref
{{XPAPER}} star <id> …                         # 星标 (the user's important papers); unstar <id> reverses it
{{XPAPER}} hide <id> …                         # not literature → "其他 PDF"; unhide <id> reverses it
{{XPAPER}} open <id> [--reveal]                # open the PDF in the default PDF app, or show it in Finder
{{XPAPER}} scan                                # pick up new / moved / deleted PDFs now
{{XPAPER}} fullscan [--dry-run]                # whole home folder + iCloud Drive + external disks; slow, only when asked
{{XPAPER}} theme [light|sepia|dark|navy|forest|system]   # 浅色 / 护眼米色 / 深色 / 深蓝 / 墨绿 / 跟随系统 (switches at once)
```

## How to use it

- **After downloading a paper PDF, always run `add` on it** with the absolute path, and
  give it a category that matches the project or topic. Run `categories` right before
  and copy a current name: the user renames categories in the app, so names from
  earlier conversations or notes go stale. An unknown name is refused (the error lists
  close ones); add `--new` only when the user wants a new category. Then tell the user
  in one line that it is in XPaper.
- **Before downloading**, `list` for the title or DOI. If it is already there, point the
  user to it (or `open` it) instead of downloading again.
- Save downloaded PDFs somewhere lasting (the project folder or ~/Downloads), not in a
  temporary directory: XPaper links to the file where it is.
- Ids are 8 hex characters; an unambiguous prefix works. Take them from `list`.
- When the user asks to organise papers by topic, read titles and abstracts with
  `list --json` / `show`, propose the categories briefly, then apply with `tag`.
- A paper can be in several categories. Removing a category never removes papers.
- If an entry has a wrong or missing title/abstract, try `fetch` first; if that fails,
  read the PDF yourself and fix it with `set`. Fields set this way are kept as you
  wrote them.
- Star only when the user asks; a star is theirs to set. "我标星的那几篇" → `list --starred`.
- Run `fullscan` only when the user asks to look for papers outside the usual folders; it takes
  minutes. `--dry-run` first lists what it would add. If the app is open, the user can also
  start it in 设置 → 全盘扫描 and watch progress there.
- `hide` only takes a PDF out of the literature list. Never delete the user's PDF files
  as part of managing the library.
- To show the app: `open -a XPaper`, or `{{XPAPER}} serve --open` (http://localhost:3778).
