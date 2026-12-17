# XPaper

这台 Mac 上所有文献 PDF 的一张清单，不管文件在哪个文件夹、来自哪次对话。

- 自动查找 `~/Desktop`、`~/Downloads`、`~/Documents` 里的 PDF（含子文件夹），每分钟检查一次新文件
- 从 PDF 里读出 DOI，联网补全标题、作者、期刊、年份和摘要；没有 DOI 的用首页内容识别
- 同一篇文章的多份副本、正文和 SI 合并成一条
- 讲义、表格、图片导出等不是文献的 PDF 放在“其他 PDF”，不混进列表
- 分类自己建，一篇可以属于多个分类；重要的加星标
- 应用内直接阅读 PDF，每篇一个标签页，记住读到的页；可以高亮（四种颜色）和写批注，页面可换成米色、浅灰或深色
- 需要时手动全盘扫描：用户文件夹、iCloud 云盘、移动硬盘
- 只读取 PDF，不移动、不改名、不删除，高亮和批注也存在 XPaper 里而不写进 PDF；文件挪了位置会自动跟上
- 可以在 Claude 对话里管理（skill / MCP / 命令行）

## 安装

需要 macOS 12 以上、Python 3.9 以上，以及 Apple 命令行开发者工具（编译窗口应用和读取 PDF 的小工具用）：

```bash
xcode-select --install          # 已装过会提示 already installed
git clone https://github.com/690463389xkc-collab/xpaper.git ~/xpaper
cd ~/xpaper
bin/xpaper install-app          # 生成 /Applications/XPaper.app
```

然后在启动台或聚焦搜索里打开 **XPaper**。第一次打开时 macOS 会询问是否允许访问桌面、下载、文稿文件夹，需要允许；之后会先扫描一遍，文献多时要几分钟。

应用直接运行这个文件夹里的代码，所以文件夹不要删。移动了文件夹，或 `git pull` 更新了 `macapp.swift` 后，重新运行 `bin/xpaper install-app`（macOS 会再问一次文件夹权限）。

也可以不装应用，直接在浏览器里用：

```bash
bin/xpaper serve --open
```

## 界面

| 操作 | 方式 |
| --- | --- |
| 看摘要 | 点列表里的文献 |
| 阅读 PDF | 双击，或回车，或右侧“阅读”：在应用里开一个标签页 |
| 阅读时 | `⌘F` 文中查找（`⌘G` / `⇧⌘G` 上下一处），`⌘=` / `⌘-` 缩放，`⌘0` 适合宽度，`⌥⌘T` 缩略图，`⌘W` 关闭标签页 |
| 高亮 | 选中文字后按 `⌃⌘H`、点工具栏的荧光笔，或右键“高亮”；工具栏荧光笔右侧的箭头选颜色。在高亮上右键可换颜色或删除。高亮按文件内容保存，同一篇的各个副本都能看到（需要 macOS 13 以上） |
| 批注 | 选中文字后按 `⌃⌘N`（高亮并批注），或在高亮上右键“添加批注”；在页面空白处右键“在这里添加批注”。有批注的高亮后面有个圆点，点它或点空白处的批注图标就能查看、修改、删除；`⌘↩` 或点别处保存 |
| 批注列表 | 工具栏右侧的侧栏按钮或 `⌥⌘N`：按阅读顺序列出这篇的全部高亮和批注，单击跳到那里，双击写批注 |
| 页面颜色 | 菜单栏“显示 → 页面颜色”：白色、米色、浅灰、深色（深底浅字，图片颜色也会反过来），或跟随主题（护眼米色主题用米色，深色类主题用深色）。只改屏幕上的显示，不改 PDF |
| 用别的应用打开 | 右侧“用默认应用打开”，或阅读时 `⇧⌘O` |
| 找到文件所在位置 | 右侧“在 Finder 中显示” |
| 搜索 | `⌘F` 或 `/`，多个词同时匹配标题、作者、摘要、文件名 |
| 归类 | 右侧“＋ 分类”，或把文献拖到左侧分类上 |
| 星标 | 点标题旁的 ☆，或按 `S`；左侧“星标”里看全部 |
| 多选 | `⌘` / `⇧` 点击 |
| 改标题、作者、摘要 | 右侧“编辑信息” |
| 信息不对或不全 | “联网更新信息”；没有 DOI 时是“按标题联网查找” |
| 不是文献 | “移出文献列表”（文件不动，进“其他 PDF”） |
| 增减扫描的文件夹 | 左下角“设置” |
| 配色主题 | 左下角“设置”里的“外观”：浅色、护眼米色、深色、深蓝、墨绿、跟随系统 |
| 全盘扫描 | “设置”里的“全盘扫描”：找出常用文件夹以外的 PDF（含 iCloud 云盘、移动硬盘），可随时停止 |
| 更新 | 有新版本时左下角出现“有新版本 x.y.z”，点开后“立即更新”；也可在“设置”里手动检查 |
| 新收录的文献 | 右下角提示框列出，点标题查看，× 关闭；不关会一直保留 |

## 在 Claude 里管理

```bash
bin/xpaper install-skill      # Claude Code：写入 ~/.claude/skills/xpaper/SKILL.md
bin/xpaper mcp-config         # Claude Desktop 聊天模式：打印 MCP 配置片段
```

之后可以直接说“把刚下载的这几篇归到锂电池”“找一下之前那篇讲固态电解质界面的综述”“给没有摘要的文献补上摘要”。
Claude 下载文献后会自动登记进来。

## 命令行

```bash
bin/xpaper list solid electrolyte         # 搜索；--category / --uncategorized / --starred / --place / --no-abstract / --json
bin/xpaper show <id>                      # 详情和摘要
bin/xpaper add ~/Downloads/x.pdf --category "锂电池"
bin/xpaper tag <id> <id> --add "分类" --remove "旧分类"
bin/xpaper categories
bin/xpaper category add|rename|rm "名称" ["新名称"]
bin/xpaper set <id> --title "…" --year 2025
bin/xpaper fetch <id> [--doi 10.x/y | --by-title]
bin/xpaper star <id> <id>                 # unstar 反向
bin/xpaper hide <id>                      # unhide 反向
bin/xpaper open <id> [--reveal]
bin/xpaper scan
bin/xpaper fullscan [--dry-run]          # 全盘扫描；--dry-run 只列出会新收录的文件
bin/xpaper theme sepia                    # light / sepia / dark / navy / forest / system，不带参数显示当前主题
```

## 全盘扫描

- 范围：整个用户文件夹、iCloud 云盘、接着的移动硬盘和网络盘。
- 跳过：`~/Library`、应用程序、conda 等环境、虚拟机、照片图库、时间机器备份，以及 iCloud 里还没下载到本机的文件（不会触发下载）。
- 找到的 PDF 和自动扫描的一样处理：已在库里的副本合并，不是文献的进“其他 PDF”。
- 移动硬盘拔掉后，上面的文献保留在库里，标为“所在的硬盘没有连接”。
- 全盘扫描找到的文件被删除，会自动从列表去掉（有分类、星标或备注的保留，标为“文件已不在这个位置”）；挪到自动扫描的文件夹以外的地方，要再全盘扫描一次才能接上。

## 更新

- 打开 XPaper 时自动检查有没有新版本，每天最多一次，只访问 GitHub；“设置”里可以关掉。
- “立即更新”用 git 从本仓库取回新版本的发布标签，快进 XPaper 文件夹后重新载入；文献库、分类、星标和设置不受影响。如果这次更新改动了窗口程序，XPaper 会关闭、重新生成后再打开，macOS 会再问一次文件夹权限。
- 需要是用 `git clone` 装的，且文件夹里没有手动改过的文件；否则在 XPaper 文件夹里手动更新：

```bash
git pull
bin/xpaper install-app
```

- 从 1.0.0 升级时还没有这个功能，需要手动更新这一次。

## 数据和联网

- 文献库是 `~/.xpaper/library.db`（SQLite）；删掉它再打开应用会重新扫描，但分类和备注会丢。
- 联网只发送 DOI 和 arXiv 编号（给 Crossref、OpenAlex、arXiv）。“按标题联网查找”会把那一篇的标题作为搜索词发给 Crossref。可在“设置”里关闭自动联网。
- 检查更新只请求 GitHub 上本仓库的最新发布信息，不带任何文献内容；GitHub 能看到 IP 地址和 XPaper 版本号。
- 本地服务只监听 `127.0.0.1:3778`，拒绝来自其他网站的请求。日志在 `~/.xpaper/server.log`。
- 只依赖 Python 3.9+ 和 macOS 自带的 PDFKit（读取 PDF 的小工具首次使用时用 `swiftc` 编译，需要 Apple 命令行开发者工具）。

## 许可证

MIT，见 [LICENSE](LICENSE)。

## 结构

```
bin/xpaper             启动脚本
xpaper/store.py        文献库（SQLite）
xpaper/extract.py      读 PDF：DOI、标题、摘要
xpaper/pdfmeta.swift   调用 PDFKit 取文字的小工具
xpaper/lookup.py       Crossref / OpenAlex / arXiv 查询
xpaper/scanner.py      扫描文件夹、跟踪移动和删除、合并副本与 SI
xpaper/updates.py      检查和安装更新
xpaper/server.py       本地 HTTP 服务 + 后台扫描
xpaper/web/            界面
xpaper/cli.py          命令行
xpaper/mcp_server.py   MCP 服务（stdio）
xpaper/skill/SKILL.md  Claude Code skill 模板
xpaper/macapp.py       生成 XPaper.app
xpaper/macapp.swift    窗口应用源码（WKWebView 文献库 + PDFKit 阅读器）
```
