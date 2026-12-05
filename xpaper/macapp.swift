// XPaper for macOS: a plain native window around the local web app, plus a PDF reader.
//
// Compiled by `xpaper install-app`. On launch it starts the XPaper server (unless one
// is already running), shows the library in its own window, and stops the server it
// started when the app quits. Papers open in reader tabs next to the library (PDFKit).

import Cocoa
import PDFKit
import WebKit

private let info = Bundle.main.infoDictionary ?? [:]
private let serverCommand = info["XPaperCommand"] as? [String] ?? []
private let port = info["XPaperPort"] as? Int ?? 3778
private let pageURL = URL(string: "http://localhost:\(port)/")!
private let probeURL = URL(string: "http://127.0.0.1:\(port)/api/ping")!
private let logURL = FileManager.default.homeDirectoryForCurrentUser
    .appendingPathComponent(".xpaper").appendingPathComponent("server.log")
private let themeKey = "theme"             // light, dark or system: the window appearance the page asked for
private let backgroundKey = "background"   // the page colour of the theme, as CSS rgb()
private let pagesKey = "readerPages"       // last page read, per PDF path
private let tabGroup = "XPaper"

/// "rgb(18, 28, 40)" → a colour.
private func cssColor(_ text: String?) -> NSColor? {
    guard let text = text else { return nil }
    let numbers = text.components(separatedBy: CharacterSet(charactersIn: "0123456789.").inverted).compactMap(Double.init)
    guard numbers.count >= 3 else { return nil }
    return NSColor(srgbRed: numbers[0] / 255, green: numbers[1] / 255, blue: numbers[2] / 255, alpha: 1)
}

private func appearance(for look: String) -> NSAppearance? {
    switch look {
    case "dark": return NSAppearance(named: .darkAqua)
    case "system": return nil
    default: return NSAppearance(named: .aqua)
    }
}

// MARK: - highlights (kept in the library by the XPaper server, never written into the PDF)

private let highlightColorKey = "highlightColor"   // the colour picked last
private let highlightColors: [(name: String, label: String, color: NSColor)] = [
    ("yellow", "黄色", NSColor(srgbRed: 1.00, green: 0.89, blue: 0.40, alpha: 1)),   // multiplied onto the page
    ("green", "绿色", NSColor(srgbRed: 0.72, green: 0.91, blue: 0.62, alpha: 1)),
    ("blue", "蓝色", NSColor(srgbRed: 0.66, green: 0.82, blue: 1.00, alpha: 1)),
    ("pink", "粉色", NSColor(srgbRed: 1.00, green: 0.72, blue: 0.84, alpha: 1)),
]

private func highlightColor(_ name: String) -> NSColor {
    (highlightColors.first { $0.name == name } ?? highlightColors[0]).color
}

private func highlightLabel(_ name: String) -> String {
    (highlightColors.first { $0.name == name } ?? highlightColors[0]).label
}

/// A small round colour sample for menus.
private func swatch(_ color: NSColor) -> NSImage {
    NSImage(size: NSSize(width: 12, height: 12), flipped: false) { rect in
        color.setFill()
        NSBezierPath(ovalIn: rect.insetBy(dx: 1, dy: 1)).fill()
        return true
    }
}

private let queryAllowed = CharacterSet(charactersIn:
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~/")

/// One JSON request to the XPaper server. `done` runs on the main thread with the reply, or with an error message.
private func callServer(_ method: String, _ route: String, _ body: [String: Any]? = nil,
                        _ done: @escaping ([String: Any]?, String?) -> Void) {
    guard let url = URL(string: "http://127.0.0.1:\(port)\(route)") else { return done(nil, "地址不对") }
    var request = URLRequest(url: url)
    request.httpMethod = method
    request.timeoutInterval = 10
    request.cachePolicy = .reloadIgnoringLocalCacheData
    if method != "GET" {   // the server takes changes only as JSON
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONSerialization.data(withJSONObject: body ?? [:])
    }
    URLSession.shared.dataTask(with: request) { data, response, error in
        let reply = data.flatMap { try? JSONSerialization.jsonObject(with: $0) } as? [String: Any]
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        DispatchQueue.main.async {
            if status == 200, let reply = reply {
                done(reply, nil)
            } else if let message = reply?["error"] as? String {
                done(nil, message)
            } else {
                done(nil, error.map { "连不上 XPaper 服务（\($0.localizedDescription)）" } ?? "XPaper 服务出错（\(status)）")
            }
        }
    }.resume()
}

/// Highlights need PDFKit's page overlays (macOS 13 and later).
private var highlightsAvailable: Bool {
    if #available(macOS 13, *) { return true }
    return false
}

/// Paints one page's highlights. PDFKit places it over the page and scales it with the zoom.
/// Highlights are not PDF annotations: nothing is added to the document, and PDFKit's own
/// markup controls never appear.
final class HighlightOverlay: NSView {
    let page: PDFPage
    let box: PDFDisplayBox
    var paint: [(NSRect, NSColor)] = [] { didSet { needsDisplay = true } }

    init(page: PDFPage, box: PDFDisplayBox) {
        self.page = page
        self.box = box
        super.init(frame: .zero)
        wantsLayer = true
        layer?.compositingFilter = CIFilter(name: "CIMultiplyBlendMode")   // like a highlighter: text stays dark
    }

    required init?(coder: NSCoder) { nil }

    override func hitTest(_ point: NSPoint) -> NSView? { nil }   // clicks and selection go to the page

    override func draw(_ dirtyRect: NSRect) {
        guard !paint.isEmpty, let context = NSGraphicsContext.current?.cgContext else { return }
        // Page space → the displayed box (crop, rotation) → this view's size.
        let shown = page.bounds(for: box).applying(page.transform(for: box))
        guard shown.width > 0, shown.height > 0 else { return }
        context.scaleBy(x: bounds.width / shown.width, y: bounds.height / shown.height)
        context.translateBy(x: -shown.minX, y: -shown.minY)
        context.concatenate(page.transform(for: box))
        for (rect, color) in paint {
            context.setFillColor(color.cgColor)
            context.fill(rect)
        }
    }
}

/// The reader's PDF view: puts the highlight items at the top of the right-click menu.
final class ReaderPDFView: PDFView {
    weak var reader: Reader?

    override func menu(for event: NSEvent) -> NSMenu? {
        let base = super.menu(for: event)
        let ours = reader?.contextItems(at: convert(event.locationInWindow, from: nil)) ?? []
        guard !ours.isEmpty else { return base }
        let menu = NSMenu()
        ours.forEach(menu.addItem)
        if let base = base, !base.items.isEmpty {
            menu.addItem(.separator())
            for item in base.items { menu.addItem(item.copy() as! NSMenuItem) }
        }
        return menu
    }
}

// MARK: - reader

/// One PDF in a tab: thumbnails, zoom, find, highlights, and the page it was left on.
final class Reader: NSObject, NSWindowDelegate, NSToolbarDelegate, NSMenuItemValidation {
    let path: String
    let window: NSWindow
    var onClose: ((Reader) -> Void)?

    private let pdfView = ReaderPDFView()
    private let thumbnails = PDFThumbnailView()
    private let pageLabel = NSTextField(labelWithString: "")
    private var searchItem: NSSearchToolbarItem?
    private var matches: [PDFSelection] = []
    private var matchIndex = 0
    private var matchText = ""
    private struct Mark { let id: Int; var color: String; let page: PDFPage; let rects: [NSRect] }
    private var marks: [Int: Mark] = [:]   // highlight id in the library → where it is drawn
    private var overlays: [ObjectIdentifier: HighlightOverlay] = [:]   // per page on screen
    private var highlightItem: NSMenuToolbarItem?

    init?(path: String, title: String) {
        guard let document = PDFDocument(url: URL(fileURLWithPath: path)), !document.isLocked else { return nil }
        self.path = path
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1100, height: 800),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        super.init()

        pdfView.reader = self
        if #available(macOS 13, *) { pdfView.pageOverlayViewProvider = self }   // before the document is set
        pdfView.document = document
        pdfView.autoScales = true
        pdfView.displayMode = .singlePageContinuous
        pdfView.displaysPageBreaks = true
        pdfView.pageShadowsEnabled = true

        thumbnails.pdfView = pdfView
        thumbnails.thumbnailSize = NSSize(width: 110, height: 150)
        thumbnails.isHidden = true
        thumbnails.translatesAutoresizingMaskIntoConstraints = false
        thumbnails.widthAnchor.constraint(equalToConstant: 150).isActive = true

        let stack = NSStackView(views: [thumbnails, pdfView])
        stack.orientation = .horizontal
        stack.spacing = 0
        stack.distribution = .fill
        pdfView.setContentHuggingPriority(.defaultLow, for: .horizontal)

        pageLabel.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
        pageLabel.textColor = .secondaryLabelColor

        window.title = title.isEmpty ? (path as NSString).lastPathComponent : title
        window.subtitle = (path as NSString).lastPathComponent
        window.tabbingIdentifier = tabGroup
        window.tabbingMode = .preferred
        window.isReleasedWhenClosed = false
        window.titlebarAppearsTransparent = true
        window.contentView = stack
        window.delegate = self

        let toolbar = NSToolbar(identifier: "XPaperReader")
        toolbar.delegate = self
        toolbar.displayMode = .iconOnly
        window.toolbar = toolbar
        window.toolbarStyle = .unified

        NotificationCenter.default.addObserver(self, selector: #selector(pageChanged),
                                               name: .PDFViewPageChanged, object: pdfView)
        loadHighlights()
    }

    /// Back to the page it was left on (after the tab is on screen, so the layout is known).
    func restorePage() {
        let saved = (UserDefaults.standard.dictionary(forKey: pagesKey) as? [String: Int])?[path] ?? 0
        if saved > 0, let page = pdfView.document?.page(at: saved) {
            pdfView.go(to: page)
        }
        pageChanged()
    }

    func style(_ appearance: NSAppearance?, _ background: NSColor) {
        window.appearance = appearance
        window.backgroundColor = background
        let dark = window.effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
        // Pages are white; a light theme gets a slightly darker surround so their edges show.
        pdfView.backgroundColor = dark ? background : background.blended(withFraction: 0.07, of: .black) ?? background
        thumbnails.backgroundColor = background
    }

    // MARK: actions (menu items reach these through the responder chain: the window's delegate)

    @objc func xpZoomIn(_ sender: Any?) { pdfView.zoomIn(sender) }
    @objc func xpZoomOut(_ sender: Any?) { pdfView.zoomOut(sender) }
    @objc func xpFitWidth(_ sender: Any?) { pdfView.autoScales = true }
    @objc func xpThumbnails(_ sender: Any?) { thumbnails.isHidden.toggle() }
    @objc func xpFind(_ sender: Any?) { searchItem?.beginSearchInteraction() }
    @objc func xpFindNext(_ sender: Any?) { step(1) }
    @objc func xpFindPrevious(_ sender: Any?) { step(-1) }
    @objc func xpOpenElsewhere(_ sender: Any?) { NSWorkspace.shared.open(URL(fileURLWithPath: path)) }
    @objc func xpReveal(_ sender: Any?) { NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)]) }

    @objc private func search(_ sender: NSSearchField) {
        let text = sender.stringValue.trimmingCharacters(in: .whitespaces)
        if text.isEmpty {
            matches = []
            matchText = ""
            pdfView.highlightedSelections = nil
            pageChanged()
            return
        }
        if text != matchText {
            matchText = text
            matches = pdfView.document?.findString(text, withOptions: [.caseInsensitive, .diacriticInsensitive]) ?? []
            for match in matches { match.color = NSColor.systemYellow.withAlphaComponent(0.45) }
            pdfView.highlightedSelections = matches
            matchIndex = -1
        }
        // Return goes to the next match, Shift-Return to the previous one.
        step(NSApp.currentEvent?.modifierFlags.contains(.shift) == true ? -1 : 1)
    }

    private func step(_ delta: Int) {
        guard !matches.isEmpty else {
            if !matchText.isEmpty { NSSound.beep() }
            pageChanged()
            return
        }
        matchIndex = (matchIndex + delta + matches.count) % matches.count
        let match = matches[matchIndex]
        pdfView.setCurrentSelection(match, animate: true)
        pdfView.go(to: match)
        pageChanged()
    }

    @objc private func pageChanged() {
        guard let document = pdfView.document, let page = pdfView.currentPage else { return }
        let index = document.index(for: page)
        var text = "\(index + 1) / \(document.pageCount)"
        if !matchText.isEmpty {
            text += matches.isEmpty ? "  ·  没有找到" : "  ·  第 \(matchIndex + 1)/\(matches.count) 处"
        }
        pageLabel.stringValue = text
        var pages = UserDefaults.standard.dictionary(forKey: pagesKey) as? [String: Int] ?? [:]
        pages[path] = index
        UserDefaults.standard.set(pages, forKey: pagesKey)
    }

    // MARK: highlights

    private var lastColor: String {
        get { UserDefaults.standard.string(forKey: highlightColorKey) ?? "yellow" }
        set {
            UserDefaults.standard.set(newValue, forKey: highlightColorKey)
            refreshHighlightItem()
        }
    }

    private var hasSelection: Bool {
        !(pdfView.currentSelection?.string ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    @objc func xpHighlight(_ sender: Any?) { highlightSelection(lastColor) }
    @objc func xpRemoveHighlight(_ sender: Any?) { remove(marksInSelection()) }

    /// A colour from a menu: remembered, and used on the selected text if there is any.
    @objc private func highlightIn(_ sender: NSMenuItem) {
        guard let color = sender.representedObject as? String else { return }
        lastColor = color
        if hasSelection { highlightSelection(color) }
    }

    @objc private func recolor(_ sender: NSMenuItem) {
        guard let color = sender.representedObject as? String, let mark = marks[sender.tag] else { return }
        callServer("PATCH", "/api/highlights/\(mark.id)", ["color": color]) { [weak self] _, error in
            guard let self = self else { return }
            if let error = error { return self.complain("没能改颜色", error) }
            self.marks[mark.id]?.color = color
            self.repaint(mark.page)
        }
    }

    @objc private func removeMark(_ sender: NSMenuItem) { remove([sender.tag]) }

    func validateMenuItem(_ item: NSMenuItem) -> Bool {
        switch item.action {
        case #selector(xpHighlight(_:)): return highlightsAvailable && hasSelection
        case #selector(xpRemoveHighlight(_:)): return !marksInSelection().isEmpty
        default: return true
        }
    }

    /// Right-click items: highlight the selected text, or recolour / remove the highlight under the pointer.
    func contextItems(at point: NSPoint) -> [NSMenuItem] {
        var items: [NSMenuItem] = []
        guard highlightsAvailable else { return items }
        if hasSelection {
            let now = NSMenuItem(title: "高亮（\(highlightLabel(lastColor))）", action: #selector(xpHighlight(_:)), keyEquivalent: "")
            now.image = swatch(highlightColor(lastColor))
            now.target = self
            let other = NSMenuItem(title: "用其他颜色高亮", action: nil, keyEquivalent: "")
            other.submenu = colorMenu(#selector(highlightIn(_:)), current: nil)
            items += [now, other]
        }
        if let id = mark(at: point), let mark = marks[id] {
            if !items.isEmpty { items.append(.separator()) }
            let colors = NSMenuItem(title: "高亮颜色", action: nil, keyEquivalent: "")
            colors.submenu = colorMenu(#selector(recolor(_:)), current: mark.color, tag: id)
            let remove = NSMenuItem(title: "删除高亮", action: #selector(removeMark(_:)), keyEquivalent: "")
            remove.tag = id
            remove.target = self
            items += [colors, remove]
        }
        return items
    }

    private func colorMenu(_ action: Selector, current: String?, tag: Int = 0) -> NSMenu {
        let menu = NSMenu()
        for entry in highlightColors {
            let item = NSMenuItem(title: entry.label, action: action, keyEquivalent: "")
            item.image = swatch(entry.color)
            item.representedObject = entry.name
            item.tag = tag
            item.target = self
            item.state = entry.name == current ? .on : .off
            menu.addItem(item)
        }
        return menu
    }

    private func refreshHighlightItem() {
        guard let item = highlightItem else { return }
        item.toolTip = "用\(highlightLabel(lastColor))高亮所选文字（⌃⌘H）；点箭头换颜色"
        item.menu = colorMenu(#selector(highlightIn(_:)), current: lastColor)
    }

    private func highlightSelection(_ color: String) {
        guard let document = pdfView.document, let selection = pdfView.currentSelection else { return NSSound.beep() }
        // One saved highlight per page, one rectangle per line (PDF page space).
        var pages: [Int: (rects: [[Double]], text: [String])] = [:]
        for line in selection.selectionsByLine() {
            for page in line.pages {
                let box = line.bounds(for: page)
                guard box.width > 0.5, box.height > 0.5 else { continue }
                let index = document.index(for: page)
                pages[index, default: ([], [])].rects.append([box.minX, box.minY, box.width, box.height].map { Double($0) })
                if let text = line.string { pages[index, default: ([], [])].text.append(text) }
            }
        }
        guard !pages.isEmpty else { return NSSound.beep() }
        pdfView.clearSelection()
        for (index, entry) in pages.sorted(by: { $0.key < $1.key }) {
            let body: [String: Any] = ["path": path, "page": index, "rects": entry.rects, "color": color,
                                       "text": entry.text.joined(separator: " ")]
            callServer("POST", "/api/highlights", body) { [weak self] reply, error in
                guard let self = self else { return }
                if let mark = reply?["highlight"] as? [String: Any] { self.draw(mark) } else { self.complain("高亮没有保存", error) }
            }
        }
    }

    private func loadHighlights() {
        guard highlightsAvailable else { return }
        let query = path.addingPercentEncoding(withAllowedCharacters: queryAllowed) ?? ""
        callServer("GET", "/api/highlights?path=" + query) { [weak self] reply, _ in
            (reply?["highlights"] as? [[String: Any]])?.forEach { self?.draw($0) }
        }
    }

    /// Shows one saved highlight (drawn on screen only; the file is never written).
    private func draw(_ data: [String: Any]) {
        guard let id = data["id"] as? Int, marks[id] == nil, let index = data["page"] as? Int,
              let page = pdfView.document?.page(at: index), let rects = data["rects"] as? [[Double]] else { return }
        let boxes = rects.filter { $0.count == 4 }.map { NSRect(x: $0[0], y: $0[1], width: $0[2], height: $0[3]) }
        marks[id] = Mark(id: id, color: data["color"] as? String ?? "yellow", page: page, rects: boxes)
        repaint(page)
    }

    fileprivate func paint(for page: PDFPage) -> [(NSRect, NSColor)] {
        marks.values.filter { $0.page == page }.sorted { $0.id < $1.id }
            .flatMap { mark in mark.rects.map { ($0, highlightColor(mark.color)) } }
    }

    /// Redraws a page's highlights if the page is on screen (otherwise its overlay is made with them).
    private func repaint(_ page: PDFPage) {
        overlays[ObjectIdentifier(page)]?.paint = paint(for: page)
    }

    private func remove(_ ids: [Int]) {
        for id in ids {
            callServer("DELETE", "/api/highlights/\(id)") { [weak self] _, error in
                guard let self = self else { return }
                if let error = error, error != "not found" { return self.complain("没能删除高亮", error) }
                if let gone = self.marks.removeValue(forKey: id) { self.repaint(gone.page) }
            }
        }
    }

    /// The highlight under a point of the PDF view, if any.
    private func mark(at point: NSPoint) -> Int? {
        guard let page = pdfView.page(for: point, nearest: false) else { return nil }
        let spot = pdfView.convert(point, to: page)
        return marks.values.first { mark in
            mark.page == page && mark.rects.contains { $0.insetBy(dx: -1, dy: -1).contains(spot) }
        }?.id
    }

    /// Highlights that overlap the selected text.
    private func marksInSelection() -> [Int] {
        guard hasSelection, let selection = pdfView.currentSelection else { return [] }
        var boxes: [(page: PDFPage, box: NSRect)] = []
        for line in selection.selectionsByLine() {
            for page in line.pages { boxes.append((page, line.bounds(for: page))) }
        }
        return marks.values.filter { mark in
            boxes.contains { $0.page == mark.page && mark.rects.contains(where: $0.box.intersects) }
        }.map(\.id).sorted()
    }

    private func complain(_ title: String, _ message: String?) {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = message ?? "XPaper 服务没有回应。"
        alert.beginSheetModal(for: window)
    }

    func windowWillClose(_ notification: Notification) {
        NotificationCenter.default.removeObserver(self)
        onClose?(self)
    }

    // MARK: toolbar

    private let order: [NSToolbarItem.Identifier] = [
        .init("thumbs"), .init("zoomOut"), .init("zoomIn"), .init("fit"), .init("page"),
        .flexibleSpace, .init("highlight"), .init("search"), .init("open"), .init("reveal"),
    ]

    private var shown: [NSToolbarItem.Identifier] { highlightsAvailable ? order : order.filter { $0.rawValue != "highlight" } }

    func toolbarDefaultItemIdentifiers(_ toolbar: NSToolbar) -> [NSToolbarItem.Identifier] { shown }
    func toolbarAllowedItemIdentifiers(_ toolbar: NSToolbar) -> [NSToolbarItem.Identifier] { shown }

    func toolbar(_ toolbar: NSToolbar, itemForItemIdentifier id: NSToolbarItem.Identifier,
                 willBeInsertedIntoToolbar flag: Bool) -> NSToolbarItem? {
        func button(_ symbol: String, _ label: String, _ action: Selector) -> NSToolbarItem {
            let item = NSToolbarItem(itemIdentifier: id)
            item.label = label
            item.paletteLabel = label
            item.toolTip = label
            item.image = NSImage(systemSymbolName: symbol, accessibilityDescription: label)
            item.isBordered = true
            item.target = self
            item.action = action
            return item
        }
        switch id.rawValue {
        case "thumbs": return button("sidebar.left", "缩略图", #selector(xpThumbnails(_:)))
        case "zoomOut": return button("minus.magnifyingglass", "缩小", #selector(xpZoomOut(_:)))
        case "zoomIn": return button("plus.magnifyingglass", "放大", #selector(xpZoomIn(_:)))
        case "fit": return button("arrow.left.and.right", "适合宽度", #selector(xpFitWidth(_:)))
        case "open": return button("arrow.up.forward.app", "用默认应用打开", #selector(xpOpenElsewhere(_:)))
        case "reveal": return button("folder", "在 Finder 中显示", #selector(xpReveal(_:)))
        case "highlight":
            let item = NSMenuToolbarItem(itemIdentifier: id)
            item.label = "高亮"
            item.paletteLabel = "高亮"
            item.image = NSImage(systemSymbolName: "highlighter", accessibilityDescription: "高亮")
            item.showsIndicator = true
            item.target = self
            item.action = #selector(xpHighlight(_:))
            highlightItem = item
            refreshHighlightItem()
            return item
        case "page":
            let item = NSToolbarItem(itemIdentifier: id)
            item.label = "页码"
            item.view = pageLabel
            return item
        case "search":
            let item = NSSearchToolbarItem(itemIdentifier: id)
            item.label = "查找"
            item.searchField.placeholderString = "在文中查找"
            item.searchField.sendsWholeSearchString = true
            item.searchField.target = self
            item.searchField.action = #selector(search(_:))
            searchItem = item
            return item
        default: return nil
        }
    }
}

@available(macOS 13, *)
extension Reader: PDFPageOverlayViewProvider {
    func pdfView(_ view: PDFView, overlayViewFor page: PDFPage) -> NSView? {
        let overlay = HighlightOverlay(page: page, box: view.displayBox)
        overlay.paint = paint(for: page)
        overlays[ObjectIdentifier(page)] = overlay
        return overlay
    }

    func pdfView(_ pdfView: PDFView, willEndDisplayingOverlayView overlayView: NSView, for page: PDFPage) {
        if overlays[ObjectIdentifier(page)] === overlayView { overlays[ObjectIdentifier(page)] = nil }
    }
}

// MARK: - app

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKScriptMessageHandler {
    private var window: NSWindow!
    private var webView: WKWebView!
    private var server: Process?
    private var readers: [String: Reader] = [:]
    private var look = UserDefaults.standard.string(forKey: themeKey) ?? "light"
    private var background = cssColor(UserDefaults.standard.string(forKey: backgroundKey))

    // MARK: lifecycle

    func applicationDidFinishLaunching(_ notification: Notification) {
        buildMenu()
        buildWindow()
        probe { [weak self] running in
            guard let self = self else { return }
            if running {
                self.webView.load(URLRequest(url: pageURL))
            } else {
                self.startServer()
                self.waitForServer(attempt: 0)
            }
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func applicationWillTerminate(_ notification: Notification) {
        // Only stop the server this app started; leave one started elsewhere alone.
        if let server = server, server.isRunning { server.terminate() }
    }

    // Closing the library closes the app, reader tabs included.
    func windowWillClose(_ notification: Notification) {
        if (notification.object as? NSWindow) === window { NSApp.terminate(nil) }
    }

    // MARK: server

    private func probe(_ done: @escaping (Bool) -> Void) {
        var request = URLRequest(url: probeURL)
        request.timeoutInterval = 1
        request.cachePolicy = .reloadIgnoringLocalCacheData
        URLSession.shared.dataTask(with: request) { _, response, _ in
            let running = (response as? HTTPURLResponse)?.statusCode == 200
            DispatchQueue.main.async { done(running) }
        }.resume()
    }

    private func startServer() {
        guard let executable = serverCommand.first else {
            return fail("应用里没有记录 XPaper 的位置，请重新运行 xpaper install-app。")
        }
        let files = FileManager.default
        try? files.createDirectory(at: logURL.deletingLastPathComponent(), withIntermediateDirectories: true)
        if !files.fileExists(atPath: logURL.path) { files.createFile(atPath: logURL.path, contents: nil) }

        let process = Process()
        process.executableURL = URL(fileURLWithPath: executable)
        process.arguments = Array(serverCommand.dropFirst()) + ["serve", "--port", String(port)]
        process.standardInput = FileHandle.nullDevice
        if let log = try? FileHandle(forWritingTo: logURL) {
            log.seekToEndOfFile()
            process.standardOutput = log
            process.standardError = log
        }
        do {
            try process.run()
            server = process
        } catch {
            fail("无法启动 XPaper 服务：" + error.localizedDescription)
        }
    }

    private func waitForServer(attempt: Int) {
        guard let server = server else { return }
        // Long enough for the user to answer macOS's folder-access question after a rebuild.
        if !server.isRunning || attempt > 600 {   // 600 × 0.2 s = 2 min
            return fail("XPaper 服务没有启动成功。如果移动过 XPaper 文件夹，请重新运行 xpaper install-app。\n详情见 ~/.xpaper/server.log")
        }
        probe { [weak self] running in
            guard let self = self else { return }
            if running {
                self.webView.load(URLRequest(url: pageURL))
            } else {
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) { self.waitForServer(attempt: attempt + 1) }
            }
        }
    }

    private func fail(_ message: String) {
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = "XPaper 无法打开"
        alert.informativeText = message
        alert.runModal()
        NSApp.terminate(nil)
    }

    // MARK: window

    private func buildWindow() {
        let configuration = WKWebViewConfiguration()
        configuration.userContentController.add(self, name: "xpaper")   // folder picker, theme, reader, relaunch
        // Tells the page what this build of the app can do (older builds do not set it).
        configuration.userContentController.addUserScript(WKUserScript(
            source: "window.xpaperNative = { relaunch: true };", injectionTime: .atDocumentStart, forMainFrameOnly: true))

        webView = WKWebView(frame: .zero, configuration: configuration)
        webView.navigationDelegate = self

        window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1320, height: 820),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered, defer: false)
        window.title = "XPaper"
        window.titlebarAppearsTransparent = true   // the title bar takes the theme's page colour
        window.tabbingIdentifier = tabGroup
        window.delegate = self
        window.isReleasedWhenClosed = false
        window.minSize = NSSize(width: 900, height: 520)
        window.contentView = webView
        applyLook()
        // Shown while the server starts, so a dark theme does not flash white.
        let shade = UserDefaults.standard.string(forKey: backgroundKey)?.filter { "rgb(), .0123456789".contains($0) }
        let blank = shade.map { "html{background:\($0)}" }
            ?? "html{background:#fff}@media (prefers-color-scheme: dark){html{background:#1e1e1e}}"
        webView.loadHTMLString("<html><style>\(blank)</style></html>", baseURL: nil)
        window.makeFirstResponder(webView)
        window.center()
        window.setFrameAutosaveName("XPaperMainWindow")
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    private func applyLook() {
        let chosen = appearance(for: look)
        window.appearance = chosen
        let fallback = NSColor(name: nil) { appearance in
            appearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua ? NSColor(white: 0.118, alpha: 1) : .white
        }
        window.backgroundColor = background ?? fallback
        for reader in readers.values { reader.style(chosen, background ?? fallback) }
    }

    func userContentController(_ userContentController: WKUserContentController,
                               didReceive message: WKScriptMessage) {
        guard let body = message.body as? [String: Any], let action = body["action"] as? String else { return }
        switch action {
        case "theme":
            look = body["theme"] as? String ?? "light"
            UserDefaults.standard.set(look, forKey: themeKey)
            if let text = body["background"] as? String, let color = cssColor(text) {
                background = color
                UserDefaults.standard.set(text, forKey: backgroundKey)
            }
            applyLook()
        case "read":
            if let path = body["path"] as? String { openReader(path, title: body["title"] as? String ?? "") }
        case "pickFolder":
            pickFolder()
        case "relaunch":
            relaunch(rebuild: body["rebuild"] as? Bool ?? false)
        default:
            break
        }
    }

    private func openReader(_ path: String, title: String) {
        if let open = readers[path] {
            open.window.makeKeyAndOrderFront(nil)
            return
        }
        guard FileManager.default.fileExists(atPath: path) else { return NSSound.beep() }
        guard let reader = Reader(path: path, title: title) else {
            // Password-protected or unreadable here: let the default app deal with it.
            NSWorkspace.shared.open(URL(fileURLWithPath: path))
            return
        }
        reader.style(appearance(for: look), window.backgroundColor)
        reader.onClose = { [weak self] closed in self?.readers[closed.path] = nil }
        readers[path] = reader
        (window.tabbedWindows?.last ?? window).addTabbedWindow(reader.window, ordered: .above)
        reader.window.makeKeyAndOrderFront(nil)
        DispatchQueue.main.async { reader.restorePage() }
    }

    /// After an update: quit, let a helper rebuild this app from the updated folder if asked, and open it again.
    private func relaunch(rebuild: Bool) {
        let script = [
            "pid=\"$1\"; rebuild=\"$2\"; app=\"$3\"; shift 3",
            "while kill -0 \"$pid\" 2>/dev/null; do sleep 0.2; done",
            "echo \"relaunch $(date): rebuild=$rebuild\"",
            "if [ \"$rebuild\" = 1 ]; then \"$@\" install-app --dir \"$(dirname \"$app\")\" || echo 'rebuild failed'; fi",
            "open \"$app\"",
        ].joined(separator: "\n")
        let helper = Process()
        helper.executableURL = URL(fileURLWithPath: "/bin/sh")
        helper.arguments = ["-c", script, "xpaper-relaunch", String(ProcessInfo.processInfo.processIdentifier),
                            rebuild ? "1" : "0", Bundle.main.bundlePath] + serverCommand
        helper.standardInput = FileHandle.nullDevice
        if let log = try? FileHandle(forWritingTo: logURL) {
            log.seekToEndOfFile()
            helper.standardOutput = log
            helper.standardError = log
        }
        do {
            try helper.run()
        } catch {
            let alert = NSAlert()
            alert.messageText = "无法重新打开 XPaper"
            alert.informativeText = "请退出后手动重新打开。"
                + (rebuild ? "这次更新需要先在 XPaper 文件夹里运行 bin/xpaper install-app。" : "")
            alert.runModal()
            return
        }
        NSApp.terminate(nil)
    }

    private func pickFolder() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        panel.prompt = "添加"
        panel.beginSheetModal(for: window) { [weak self] response in
            guard response == .OK, let path = panel.url?.path,
                  let data = try? JSONSerialization.data(withJSONObject: [path]),
                  let json = String(data: data, encoding: .utf8) else { return }
            self?.webView.evaluateJavaScript("window.xpaperPicked && window.xpaperPicked(\(json)[0])")
        }
    }

    @objc private func reload() {
        if webView.url?.host == nil { webView.load(URLRequest(url: pageURL)) } else { webView.reload() }
    }

    // Anything that is not the library itself opens in the real browser.
    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if let url = navigationAction.request.url, let host = url.host,
           host != "localhost", host != "127.0.0.1" {
            NSWorkspace.shared.open(url)
            decisionHandler(.cancel)
        } else {
            decisionHandler(.allow)
        }
    }

    // MARK: menu

    private func buildMenu() {
        let bar = NSMenu()
        func menu(_ title: String, _ items: [NSMenuItem]) {
            let holder = NSMenuItem()
            let submenu = NSMenu(title: title)
            items.forEach(submenu.addItem)
            holder.submenu = submenu
            bar.addItem(holder)
        }
        func item(_ title: String, _ action: Selector, _ key: String, _ modifiers: NSEvent.ModifierFlags = .command) -> NSMenuItem {
            let entry = NSMenuItem(title: title, action: action, keyEquivalent: key)
            entry.keyEquivalentModifierMask = modifiers
            return entry
        }

        menu("XPaper", [
            item("关于 XPaper", #selector(NSApplication.orderFrontStandardAboutPanel(_:)), ""),
            .separator(),
            item("隐藏 XPaper", #selector(NSApplication.hide(_:)), "h"),
            item("退出 XPaper", #selector(NSApplication.terminate(_:)), "q"),
        ])
        // Reader items have no target: they reach the reader tab in front and stay disabled in the
        // library, so the library page keeps its own ⌘F.
        menu("编辑", [   // also needed for ⌘C / ⌘V / ⌘Z inside the page's text fields
            item("撤销", Selector(("undo:")), "z"),
            item("重做", Selector(("redo:")), "z", [.command, .shift]),
            .separator(),
            item("剪切", #selector(NSText.cut(_:)), "x"),
            item("拷贝", #selector(NSText.copy(_:)), "c"),
            item("粘贴", #selector(NSText.paste(_:)), "v"),
            item("全选", #selector(NSText.selectAll(_:)), "a"),
            .separator(),
            item("在文中查找", #selector(Reader.xpFind(_:)), "f"),
            item("查找下一个", #selector(Reader.xpFindNext(_:)), "g"),
            item("查找上一个", #selector(Reader.xpFindPrevious(_:)), "g", [.command, .shift]),
            .separator(),
            item("高亮所选文字", #selector(Reader.xpHighlight(_:)), "h", [.command, .control]),
            item("删除所选文字上的高亮", #selector(Reader.xpRemoveHighlight(_:)), ""),
        ])
        let reloadItem = item("重新载入文献库", #selector(reload), "r")
        reloadItem.target = self
        menu("显示", [
            reloadItem,
            .separator(),
            item("放大", #selector(Reader.xpZoomIn(_:)), "="),
            item("缩小", #selector(Reader.xpZoomOut(_:)), "-"),
            item("适合宽度", #selector(Reader.xpFitWidth(_:)), "0"),
            item("缩略图", #selector(Reader.xpThumbnails(_:)), "t", [.command, .option]),
            .separator(),
            item("用默认应用打开", #selector(Reader.xpOpenElsewhere(_:)), "o", [.command, .shift]),
            item("在 Finder 中显示", #selector(Reader.xpReveal(_:)), "r", [.command, .shift]),
        ])
        menu("窗口", [
            item("最小化", #selector(NSWindow.performMiniaturize(_:)), "m"),
            item("关闭标签页", #selector(NSWindow.performClose(_:)), "w"),
            .separator(),
            item("上一个标签页", #selector(NSWindow.selectPreviousTab(_:)), "{"),   // ⇧⌘[
            item("下一个标签页", #selector(NSWindow.selectNextTab(_:)), "}"),       // ⇧⌘]
        ])
        NSApp.mainMenu = bar
    }
}

let delegate = AppDelegate()
NSApplication.shared.delegate = delegate
NSApplication.shared.run()
