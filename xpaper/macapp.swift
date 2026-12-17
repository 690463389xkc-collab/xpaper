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

// MARK: page colour (painted over the page on screen; the PDF is untouched)

private let pageColorKey = "readerPageColor"   // white, sepia, gray, dark or theme
private let themeChoiceKey = "themeChoice"     // the theme picked in 设置: light, sepia, dark, navy, forest or system
private let pageColors: [(name: String, label: String)] = [
    ("white", "白色"), ("sepia", "米色"), ("gray", "浅灰"), ("dark", "深色"), ("theme", "跟随主题"),
]
private let darkPaper = NSColor(srgbRed: 0.15, green: 0.15, blue: 0.15, alpha: 1)   // what white paper turns into

enum PageTone: Equatable {
    case plain              // as the PDF is
    case tint(NSColor)      // multiplied onto the page: the paper takes the colour, text stays dark
    case dark               // colours inverted (pictures too)
}

private func currentPageTone() -> PageTone {
    var name = UserDefaults.standard.string(forKey: pageColorKey) ?? "white"
    if name == "theme" {
        switch UserDefaults.standard.string(forKey: themeChoiceKey) ?? "light" {
        case "sepia": name = "sepia"
        case "dark", "navy", "forest": name = "dark"
        case "system": name = NSApp.effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua ? "dark" : "white"
        default: name = "white"
        }
    }
    switch name {
    case "sepia": return .tint(NSColor(srgbRed: 0.957, green: 0.925, blue: 0.847, alpha: 1))
    case "gray": return .tint(NSColor(white: 0.88, alpha: 1))
    case "dark": return .dark
    default: return .plain
    }
}

/// What one page shows, in page space.
struct OverlayPaint {
    var fills: [(NSRect, NSColor)] = []    // highlighted lines
    var badges: [(NSRect, NSColor)] = []   // a dot after a highlight that has a note
    var pins: [(NSRect, NSColor)] = []     // notes pinned at a point
    var isEmpty: Bool { fills.isEmpty && badges.isEmpty && pins.isEmpty }
}

/// One page's overlay: the page colour and the highlights and note icons, in one layer blended onto
/// the page (a second layer inside it would not blend with the page). PDFKit places it over the page
/// and scales it with the zoom. Nothing is added to the document, and PDFKit's own markup controls
/// never appear.
final class HighlightOverlay: NSView {
    let page: PDFPage
    let box: PDFDisplayBox
    var paint = OverlayPaint() { didSet { needsDisplay = true } }
    var tone: PageTone = .plain { didSet { if tone != oldValue { applyTone() } } }

    init(page: PDFPage, box: PDFDisplayBox, tone: PageTone) {
        self.page = page
        self.box = box
        self.tone = tone
        super.init(frame: .zero)
        wantsLayer = true
        applyTone()
    }

    required init?(coder: NSCoder) { nil }

    override func hitTest(_ point: NSPoint) -> NSView? { nil }   // clicks and selection go to the page

    /// Multiplied, like a highlighter: the paper takes the colour and text stays dark. A dark page is
    /// the difference from a light grey: white paper turns dark, black text light; so everything drawn
    /// on it goes in as the opposite colour.
    private func applyTone() {
        layer?.compositingFilter = CIFilter(name: tone == .dark ? "CIDifferenceBlendMode" : "CIMultiplyBlendMode")
        needsDisplay = true
    }

    override func draw(_ dirtyRect: NSRect) {
        let dark = tone == .dark
        switch tone {
        case .plain: break
        case .tint(let color): color.setFill(); bounds.fill()
        case .dark: darkPageInk.setFill(); bounds.fill()
        }
        guard !paint.isEmpty, let context = NSGraphicsContext.current?.cgContext else { return }
        func shown(_ color: NSColor) -> NSColor { dark ? opposite(color) : color }
        // Page space → the displayed box (crop, rotation) → this view's size.
        let area = page.bounds(for: box).applying(page.transform(for: box))
        guard area.width > 0, area.height > 0 else { return }
        context.scaleBy(x: bounds.width / area.width, y: bounds.height / area.height)
        context.translateBy(x: -area.minX, y: -area.minY)
        context.concatenate(page.transform(for: box))
        for (rect, color) in paint.fills {
            context.setFillColor(shown(dark ? color.blended(withFraction: 0.55, of: .black) ?? color : color).cgColor)
            context.fill(rect)
        }
        for (rect, color) in paint.badges {
            shown(dark ? color : color.blended(withFraction: 0.45, of: .black) ?? color).setFill()
            NSBezierPath(ovalIn: rect).fill()
        }
        for (rect, color) in paint.pins {
            let shape = NSBezierPath(roundedRect: rect, xRadius: rect.width * 0.2, yRadius: rect.width * 0.2)
            shown(color).setFill()
            shape.fill()
            shape.lineWidth = max(rect.width / 14, 0.8)
            shown(NSColor(white: 0.3, alpha: 1)).setStroke()
            shape.stroke()
            (dark ? noteGlyphLight : noteGlyph)?.draw(in: rect.insetBy(dx: rect.width * 0.22, dy: rect.width * 0.22),
                                                     from: .zero, operation: .sourceOver, fraction: 0.8)
        }
    }
}

/// The colour that, drawn on a dark page, shows as `color` over white paper. The difference is taken
/// in linear light, so this goes through the sRGB curve both ways.
private func opposite(_ color: NSColor) -> NSColor {
    guard let rgb = color.usingColorSpace(.sRGB) else { return color }
    func linear(_ value: CGFloat) -> CGFloat { value <= 0.04045 ? value / 12.92 : pow((value + 0.055) / 1.055, 2.4) }
    func encoded(_ value: CGFloat) -> CGFloat { value <= 0.0031308 ? value * 12.92 : 1.055 * pow(value, 1 / 2.4) - 0.055 }
    func flip(_ value: CGFloat) -> CGFloat { encoded(1 - linear(min(max(value, 0), 1))) }
    return NSColor(srgbRed: flip(rgb.redComponent), green: flip(rgb.greenComponent), blue: flip(rgb.blueComponent),
                   alpha: rgb.alphaComponent)
}
private let darkPageInk = opposite(darkPaper)   // white paper → darkPaper, black text → nearly white
private let darkSelection = opposite(NSColor(srgbRed: 0.22, green: 0.36, blue: 0.62, alpha: 1))   // shows as blue, not inverted to gold

/// The reader's PDF view: puts the highlight items at the top of the right-click menu.
final class ReaderPDFView: PDFView {
    weak var reader: Reader?

    // PDFKit hands clicks to its own inner views; a click on a note icon comes here instead.
    override func hitTest(_ point: NSPoint) -> NSView? {
        if let reader = reader, let container = superview, reader.hasNote(at: convert(point, from: container)) { return self }
        return super.hitTest(point)
    }

    override func mouseDown(with event: NSEvent) {
        if let reader = reader, reader.openNote(at: convert(event.locationInWindow, from: nil)) { return }
        super.mouseDown(with: event)
    }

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

private let pinSize: CGFloat = 16     // a note pinned at a point: icon size in page space
private let badgeSize: CGFloat = 8    // the dot at the end of a highlight that has a note
private let notesPanelKey = "readerNotesPanel"
private let noteGlyph = NSImage(systemSymbolName: "text.alignleft", accessibilityDescription: "批注")
private let noteGlyphLight = noteGlyph?.withSymbolConfiguration(.init(paletteColors: [.white]))   // drawn on dark pages

private func wrappingLabel(_ text: String, size: CGFloat, color: NSColor, lines: Int, width: CGFloat) -> NSTextField {
    let label = NSTextField(wrappingLabelWithString: text)
    label.font = .systemFont(ofSize: size)
    label.textColor = color
    label.isSelectable = false
    label.maximumNumberOfLines = lines
    label.cell?.truncatesLastVisibleLine = true
    label.preferredMaxLayoutWidth = width
    return label
}

/// A small window for writing a note. What is typed is kept when it closes: 完成, ⌘↩, Esc or a click elsewhere.
final class NoteEditor: NSViewController, NSPopoverDelegate {
    enum Result { case text(String), deleted }
    var finish: ((Result) -> Void)?
    weak var popover: NSPopover?

    private let quote: String
    private let initial: String
    private let canDelete: Bool
    private let scroll = NSTextView.scrollableTextView()
    private var textView: NSTextView { scroll.documentView as! NSTextView }
    private var deleted = false

    init(quote: String, text: String, canDelete: Bool) {
        self.quote = quote
        initial = text
        self.canDelete = canDelete
        super.init(nibName: nil, bundle: nil)
    }

    required init?(coder: NSCoder) { nil }

    override func loadView() {
        textView.isRichText = false
        textView.allowsUndo = true
        textView.font = .systemFont(ofSize: 13)
        textView.textContainerInset = NSSize(width: 4, height: 6)
        textView.string = initial
        scroll.borderType = .bezelBorder
        scroll.translatesAutoresizingMaskIntoConstraints = false

        var rows: [NSView] = []
        if !quote.isEmpty {
            rows.append(wrappingLabel("“\(quote)”", size: 12, color: .secondaryLabelColor, lines: 3, width: 296))
        }
        rows.append(scroll)
        let done = NSButton(title: "完成", target: self, action: #selector(done(_:)))
        done.keyEquivalent = "\r"
        done.keyEquivalentModifierMask = .command
        done.toolTip = "⌘↩"
        let bar = NSStackView()
        bar.translatesAutoresizingMaskIntoConstraints = false
        if canDelete { bar.addView(NSButton(title: "删除批注", target: self, action: #selector(remove(_:))), in: .leading) }
        bar.addView(done, in: .trailing)
        rows.append(bar)

        let stack = NSStackView(views: rows)
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 8
        stack.edgeInsets = NSEdgeInsets(top: 12, left: 12, bottom: 12, right: 12)
        NSLayoutConstraint.activate([
            stack.widthAnchor.constraint(equalToConstant: 320),
            scroll.widthAnchor.constraint(equalToConstant: 296),
            scroll.heightAnchor.constraint(equalToConstant: 120),
            bar.widthAnchor.constraint(equalToConstant: 296),
        ])
        stack.layoutSubtreeIfNeeded()
        preferredContentSize = stack.fittingSize
        view = stack
    }

    override func viewDidAppear() {
        super.viewDidAppear()
        view.window?.makeFirstResponder(textView)
        textView.setSelectedRange(NSRange(location: (textView.string as NSString).length, length: 0))
    }

    @objc private func done(_ sender: Any?) { popover?.performClose(sender) }

    @objc private func remove(_ sender: Any?) {
        deleted = true
        popover?.performClose(sender)
    }

    func popoverWillClose(_ notification: Notification) {
        let result: Result = deleted ? .deleted : .text(textView.string)
        let finish = self.finish
        self.finish = nil   // once only; also lets the popover and this editor go
        finish?(result)
    }
}

final class FlippedView: NSView {
    override var isFlipped: Bool { true }
}

/// The list beside the page: every highlight and note of the paper in reading order.
/// A click goes there; a double-click opens the note.
final class NotesPanel: NSView {
    struct Row { let id: Int; let page: Int; let color: NSColor; let quote: String; let note: String; let pinned: Bool }
    var onPick: ((Int, Bool) -> Void)?   // id, double-click

    private let list = NSStackView()
    private let header = NSTextField(labelWithString: "高亮与批注")

    override init(frame: NSRect) {
        super.init(frame: frame)
        header.font = .systemFont(ofSize: 12, weight: .semibold)
        header.textColor = .secondaryLabelColor
        list.orientation = .vertical
        list.alignment = .leading
        list.spacing = 0
        list.translatesAutoresizingMaskIntoConstraints = false
        let document = FlippedView()
        document.translatesAutoresizingMaskIntoConstraints = false
        document.addSubview(list)
        let scroll = NSScrollView()
        scroll.drawsBackground = false
        scroll.hasVerticalScroller = true
        scroll.autohidesScrollers = true
        scroll.documentView = document
        let line = NSBox()
        line.boxType = .separator
        for view in [line, header, scroll] as [NSView] {
            view.translatesAutoresizingMaskIntoConstraints = false
            addSubview(view)
        }
        let clip = scroll.contentView
        NSLayoutConstraint.activate([
            widthAnchor.constraint(equalToConstant: 270),
            line.leadingAnchor.constraint(equalTo: leadingAnchor),
            line.topAnchor.constraint(equalTo: topAnchor),
            line.bottomAnchor.constraint(equalTo: bottomAnchor),
            line.widthAnchor.constraint(equalToConstant: 1),
            header.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 14),
            header.topAnchor.constraint(equalTo: topAnchor, constant: 10),
            scroll.topAnchor.constraint(equalTo: header.bottomAnchor, constant: 6),
            scroll.leadingAnchor.constraint(equalTo: line.trailingAnchor),
            scroll.trailingAnchor.constraint(equalTo: trailingAnchor),
            scroll.bottomAnchor.constraint(equalTo: bottomAnchor),
            document.leadingAnchor.constraint(equalTo: clip.leadingAnchor),
            document.topAnchor.constraint(equalTo: clip.topAnchor),
            document.widthAnchor.constraint(equalTo: clip.widthAnchor),
            list.leadingAnchor.constraint(equalTo: document.leadingAnchor),
            list.trailingAnchor.constraint(equalTo: document.trailingAnchor),
            list.topAnchor.constraint(equalTo: document.topAnchor),
            list.bottomAnchor.constraint(equalTo: document.bottomAnchor),
        ])
    }

    required init?(coder: NSCoder) { nil }

    func show(_ rows: [Row]) {
        header.stringValue = rows.isEmpty ? "高亮与批注" : "高亮与批注  \(rows.count)"
        list.arrangedSubviews.forEach { $0.removeFromSuperview() }
        guard !rows.isEmpty else {
            let hint = wrappingLabel("还没有高亮或批注。\n选中文字后按 ⌃⌘H 高亮，⌃⌘N 高亮并批注；在页面空白处右键可以放一条批注。",
                                     size: 12, color: .secondaryLabelColor, lines: 0, width: 240)
            let holder = NSStackView(views: [hint])
            holder.edgeInsets = NSEdgeInsets(top: 4, left: 14, bottom: 4, right: 12)
            list.addArrangedSubview(holder)
            return
        }
        for row in rows {
            let view = NoteRow(row)
            view.onPick = { [weak self] id, double in self?.onPick?(id, double) }
            list.addArrangedSubview(view)
            view.widthAnchor.constraint(equalTo: list.widthAnchor).isActive = true
        }
    }
}

private final class NoteRow: NSView {
    let id: Int
    var onPick: ((Int, Bool) -> Void)?

    init(_ row: NotesPanel.Row) {
        id = row.id
        super.init(frame: .zero)
        let place = NSTextField(labelWithString: "第 \(row.page) 页" + (row.pinned ? " · 批注" : ""))
        place.font = .systemFont(ofSize: 11)
        place.textColor = .secondaryLabelColor
        let top = NSStackView(views: [NSImageView(image: swatch(row.color)), place])
        top.spacing = 5
        var parts: [NSView] = [top]
        if !row.quote.isEmpty { parts.append(wrappingLabel(row.quote, size: 12, color: .secondaryLabelColor, lines: 4, width: 240)) }
        if !row.note.isEmpty { parts.append(wrappingLabel(row.note, size: 13, color: .labelColor, lines: 8, width: 240)) }
        let stack = NSStackView(views: parts)
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 4
        stack.edgeInsets = NSEdgeInsets(top: 9, left: 14, bottom: 9, right: 12)
        let line = NSBox()
        line.boxType = .separator
        for view in [stack, line] as [NSView] {
            view.translatesAutoresizingMaskIntoConstraints = false
            addSubview(view)
        }
        NSLayoutConstraint.activate([
            stack.topAnchor.constraint(equalTo: topAnchor),
            stack.leadingAnchor.constraint(equalTo: leadingAnchor),
            stack.trailingAnchor.constraint(equalTo: trailingAnchor),
            line.topAnchor.constraint(equalTo: stack.bottomAnchor),
            line.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 14),
            line.trailingAnchor.constraint(equalTo: trailingAnchor),
            line.heightAnchor.constraint(equalToConstant: 1),
            line.bottomAnchor.constraint(equalTo: bottomAnchor),
        ])
        toolTip = "单击跳到这里，双击写批注"
    }

    required init?(coder: NSCoder) { nil }

    override func hitTest(_ point: NSPoint) -> NSView? { frame.contains(point) ? self : nil }   // the whole row is one button

    override func mouseDown(with event: NSEvent) { onPick?(id, event.clickCount >= 2) }
}

// MARK: - reader

/// One PDF in a tab: thumbnails, zoom, find, highlights and notes, and the page it was left on.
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
    private struct Mark {
        let id: Int
        let kind: String          // "highlight", or "note": pinned at a point
        var color: String
        var note: String
        let text: String          // the highlighted text
        let page: PDFPage
        let rects: [NSRect]       // page space: one per line, or the pinned point (zero size)
        let order: Int            // position in the page's text
        var isPin: Bool { kind == "note" }
    }
    private var marks: [Int: Mark] = [:]   // id in the library → where it is drawn
    private let notesPanel = NotesPanel()
    private var notePopover: NSPopover?
    private var panelPending = false
    private var overlays: [ObjectIdentifier: HighlightOverlay] = [:]   // per page on screen
    private var tone = currentPageTone()
    private var surround = NSColor.white   // the theme's background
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

        notesPanel.isHidden = !highlightsAvailable || !UserDefaults.standard.bool(forKey: notesPanelKey)
        notesPanel.onPick = { [weak self] id, edit in self?.reveal(id, edit: edit) }

        let stack = NSStackView(views: [thumbnails, pdfView, notesPanel])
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
        NotificationCenter.default.addObserver(self, selector: #selector(selectionChanged),
                                               name: .PDFViewSelectionChanged, object: pdfView)
        loadHighlights()
        refreshPanel()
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
        thumbnails.backgroundColor = background
        surround = background
        applyTone()
    }

    /// Paints the pages in the colour picked under 显示 → 页面颜色 (which can follow the theme).
    func applyTone() {
        tone = highlightsAvailable ? currentPageTone() : .plain
        for overlay in overlays.values { overlay.tone = tone }
        selectionChanged()
        let dark = window.effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
        // A light theme gets a slightly darker surround so the page edges show; dark pages a dark one.
        if dark { pdfView.backgroundColor = surround }
        else if tone == .dark { pdfView.backgroundColor = NSColor(srgbRed: 0.1, green: 0.1, blue: 0.1, alpha: 1) }
        else { pdfView.backgroundColor = surround.blended(withFraction: 0.07, of: .black) ?? surround }
    }

    /// A dark page inverts the selection too; it gets the colour that shows as the usual blue.
    @objc private func selectionChanged() {
        guard let selection = pdfView.currentSelection else { return }
        let wanted = tone == .dark ? darkSelection : nil
        if selection.color != wanted {
            selection.color = wanted
            pdfView.setCurrentSelection(selection, animate: false)
        }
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

    // MARK: highlights and notes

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
    @objc func xpHighlightAndNote(_ sender: Any?) { highlightSelection(lastColor, withNote: true) }
    @objc func xpRemoveHighlight(_ sender: Any?) { remove(marksInSelection()) }

    @objc func xpNotesPanel(_ sender: Any?) {
        notesPanel.isHidden.toggle()
        UserDefaults.standard.set(!notesPanel.isHidden, forKey: notesPanelKey)
        rebuildPanel()
    }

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
            self.refreshPanel()
        }
    }

    @objc private func removeMark(_ sender: NSMenuItem) { remove([sender.tag]) }
    @objc private func editMark(_ sender: NSMenuItem) { editNote(sender.tag) }

    @objc private func pinHere(_ sender: NSMenuItem) {
        guard let spot = sender.representedObject as? NSValue, let page = pdfView.document?.page(at: sender.tag) else { return }
        addPin(on: page, at: spot.pointValue)
    }

    func validateMenuItem(_ item: NSMenuItem) -> Bool {
        switch item.action {
        case #selector(xpHighlight(_:)), #selector(xpHighlightAndNote(_:)): return highlightsAvailable && hasSelection
        case #selector(xpRemoveHighlight(_:)): return !marksInSelection().isEmpty
        case #selector(xpNotesPanel(_:)):
            item.state = notesPanel.isHidden ? .off : .on
            return highlightsAvailable
        default: return true
        }
    }

    /// Right-click items: highlight the selected text; recolour, annotate or remove the highlight or note
    /// under the pointer; or pin a note on an empty spot.
    func contextItems(at point: NSPoint) -> [NSMenuItem] {
        var items: [NSMenuItem] = []
        guard highlightsAvailable else { return items }
        func entry(_ title: String, _ action: Selector?, tag: Int = 0) -> NSMenuItem {
            let item = NSMenuItem(title: title, action: action, keyEquivalent: "")
            item.target = self
            item.tag = tag
            return item
        }
        if hasSelection {
            let now = entry("高亮（\(highlightLabel(lastColor))）", #selector(xpHighlight(_:)))
            now.image = swatch(highlightColor(lastColor))
            let other = entry("用其他颜色高亮", nil)
            other.submenu = colorMenu(#selector(highlightIn(_:)), current: nil)
            items += [now, other, entry("高亮并批注…", #selector(xpHighlightAndNote(_:)))]
        }
        if let id = mark(at: point), let mark = marks[id] {
            if !items.isEmpty { items.append(.separator()) }
            let colors = entry(mark.isPin ? "颜色" : "高亮颜色", nil)
            colors.submenu = colorMenu(#selector(recolor(_:)), current: mark.color, tag: id)
            items += [entry(mark.note.isEmpty ? "添加批注…" : "编辑批注…", #selector(editMark(_:)), tag: id), colors,
                      entry(mark.isPin ? "删除批注" : "删除高亮", #selector(removeMark(_:)), tag: id)]
        } else if !hasSelection, let document = pdfView.document, let page = pdfView.page(for: point, nearest: false) {
            let here = entry("在这里添加批注…", #selector(pinHere(_:)), tag: document.index(for: page))
            here.representedObject = NSValue(point: pdfView.convert(point, to: page))
            items.append(here)
        }
        return items
    }

    func hasNote(at point: NSPoint) -> Bool { highlightsAvailable && icon(at: point) != nil }

    /// A click on a note icon opens the note (instead of starting a text selection).
    func openNote(at point: NSPoint) -> Bool {
        guard highlightsAvailable, let id = icon(at: point) else { return false }
        editNote(id)
        return true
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

    /// The selected text, one entry per page: line rectangles (PDF page space) and the text.
    private func selectionChunks() -> [(page: Int, rects: [[Double]], text: String)] {
        guard let document = pdfView.document, let selection = pdfView.currentSelection else { return [] }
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
        return pages.sorted { $0.key < $1.key }.map { (page: $0.key, rects: $0.value.rects, text: $0.value.text.joined(separator: " ")) }
    }

    private func highlightSelection(_ color: String, withNote: Bool = false) {
        let chunks = selectionChunks()
        guard let first = chunks.first, let page = pdfView.document?.page(at: first.page) else { return NSSound.beep() }
        guard withNote else {
            pdfView.clearSelection()
            return save(chunks, color: color, note: "")
        }
        let anchor = first.rects.map { NSRect(x: $0[0], y: $0[1], width: $0[2], height: $0[3]) }
            .reduce(NSRect.null) { $0.union($1) }
        showEditor(on: page, at: anchor, quote: chunks.map(\.text).joined(separator: " "), text: "",
                   canDelete: false) { [weak self] result in
            guard let self = self else { return }
            self.pdfView.clearSelection()
            if case .text(let note) = result { self.save(chunks, color: color, note: note) }
        }
    }

    /// Saves highlights (one per page); a note goes with the first.
    private func save(_ chunks: [(page: Int, rects: [[Double]], text: String)], color: String, note: String) {
        for (number, chunk) in chunks.enumerated() {
            let body: [String: Any] = ["path": path, "page": chunk.page, "rects": chunk.rects, "color": color,
                                       "text": chunk.text, "note": number == 0 ? note : ""]
            callServer("POST", "/api/highlights", body) { [weak self] reply, error in
                guard let self = self else { return }
                if let mark = reply?["highlight"] as? [String: Any] { self.draw(mark) } else { self.complain("高亮没有保存", error) }
            }
        }
    }

    /// A note pinned at a point of a page; saved only if something was written.
    private func addPin(on page: PDFPage, at spot: NSPoint) {
        guard let index = pdfView.document?.index(for: page) else { return }
        let color = lastColor
        let icon = NSRect(x: spot.x - pinSize / 2, y: spot.y - pinSize / 2, width: pinSize, height: pinSize)
        showEditor(on: page, at: icon, quote: "", text: "", canDelete: false) { [weak self] result in
            guard let self = self, case .text(let note) = result,
                  !note.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
            let body: [String: Any] = ["path": self.path, "page": index, "rects": [[Double(spot.x), Double(spot.y), 0, 0]],
                                       "color": color, "note": note, "kind": "note"]
            callServer("POST", "/api/highlights", body) { [weak self] reply, error in
                guard let self = self else { return }
                if let mark = reply?["highlight"] as? [String: Any] { self.draw(mark) } else { self.complain("批注没有保存", error) }
            }
        }
    }

    private func editNote(_ id: Int) {
        guard let mark = marks[id], let anchor = iconRect(mark) ?? mark.rects.first else { return }
        showEditor(on: mark.page, at: anchor, quote: mark.text, text: mark.note,
                   canDelete: mark.isPin || !mark.note.isEmpty) { [weak self] result in
            guard let self = self else { return }
            switch result {
            case .deleted:
                if mark.isPin { self.remove([id]) } else { self.saveNote(id, "") }
            case .text(let text):
                let text = text.trimmingCharacters(in: .whitespacesAndNewlines)
                guard text != self.marks[id]?.note else { return }
                if mark.isPin && text.isEmpty { self.remove([id]) } else { self.saveNote(id, text) }
            }
        }
    }

    private func saveNote(_ id: Int, _ text: String) {
        callServer("PATCH", "/api/highlights/\(id)", ["note": text]) { [weak self] reply, error in
            guard let self = self else { return }
            if let error = error { return self.complain("批注没有保存", error) }
            guard let page = self.marks[id]?.page else { return }
            self.marks[id]?.note = (reply?["highlight"] as? [String: Any])?["note"] as? String ?? text
            self.repaint(page)
            self.refreshPanel()
        }
    }

    private func showEditor(on page: PDFPage, at rect: NSRect, quote: String, text: String, canDelete: Bool,
                            then finish: @escaping (NoteEditor.Result) -> Void) {
        notePopover?.close()   // an open one keeps its text first
        let editor = NoteEditor(quote: quote, text: text, canDelete: canDelete)
        let popover = NSPopover()
        popover.behavior = .transient
        popover.contentViewController = editor
        popover.delegate = editor
        editor.popover = popover
        editor.finish = { [weak self, weak popover] result in
            if let self = self, self.notePopover === popover { self.notePopover = nil }
            finish(result)
        }
        notePopover = popover
        var anchor = pdfView.convert(rect, from: page).insetBy(dx: -2, dy: -2)
        if !pdfView.bounds.intersects(anchor) {   // scrolled away: bring it into view first
            pdfView.go(to: rect.insetBy(dx: -40, dy: -60), on: page)
            anchor = pdfView.convert(rect, from: page).insetBy(dx: -2, dy: -2)
        }
        popover.show(relativeTo: anchor.intersection(pdfView.bounds), of: pdfView, preferredEdge: .maxY)
    }

    private func loadHighlights() {
        guard highlightsAvailable else { return }
        let query = path.addingPercentEncoding(withAllowedCharacters: queryAllowed) ?? ""
        callServer("GET", "/api/highlights?path=" + query) { [weak self] reply, _ in
            (reply?["highlights"] as? [[String: Any]])?.forEach { self?.draw($0) }
        }
    }

    /// Shows one saved highlight or note (drawn on screen only; the file is never written).
    private func draw(_ data: [String: Any]) {
        guard let id = data["id"] as? Int, marks[id] == nil, let index = data["page"] as? Int,
              let page = pdfView.document?.page(at: index), let rects = data["rects"] as? [[Double]] else { return }
        let boxes = rects.filter { $0.count == 4 }.map { NSRect(x: $0[0], y: $0[1], width: $0[2], height: $0[3]) }
        guard let first = boxes.first else { return }
        marks[id] = Mark(id: id, kind: data["kind"] as? String ?? "highlight", color: data["color"] as? String ?? "yellow",
                         note: data["note"] as? String ?? "", text: data["text"] as? String ?? "",
                         page: page, rects: boxes, order: readingOrder(page, first))
        repaint(page)
        refreshPanel()
    }

    /// Where a spot falls in the page's text, for listing in reading order (two columns included).
    private func readingOrder(_ page: PDFPage, _ rect: NSRect) -> Int {
        for drop in stride(from: 0, through: 60, by: 4) {   // a pinned note may sit just above a line
            let index = page.characterIndex(at: NSPoint(x: rect.minX + 1, y: rect.midY - CGFloat(drop)))
            if index >= 0 { return index }
        }
        return Int.max
    }

    /// Where a mark's note icon sits (page space): a pinned note at its point, a highlight's note
    /// at the end of its first line.
    private func iconRect(_ mark: Mark) -> NSRect? {
        guard let first = mark.rects.first else { return nil }
        if mark.isPin {
            return NSRect(x: first.minX - pinSize / 2, y: first.minY - pinSize / 2, width: pinSize, height: pinSize)
        }
        guard !mark.note.isEmpty else { return nil }
        return NSRect(x: first.maxX + 1.5, y: first.maxY - badgeSize, width: badgeSize, height: badgeSize)
    }

    fileprivate func paint(for page: PDFPage) -> OverlayPaint {
        var paint = OverlayPaint()
        for mark in marks.values.filter({ $0.page == page }).sorted(by: { $0.id < $1.id }) {
            let color = highlightColor(mark.color)
            if !mark.isPin { paint.fills += mark.rects.map { ($0, color) } }
            if let icon = iconRect(mark) {
                if mark.isPin { paint.pins.append((icon, color)) } else { paint.badges.append((icon, color)) }
            }
        }
        return paint
    }

    /// Redraws a page's highlights if the page is on screen (otherwise its overlay is made with them).
    private func repaint(_ page: PDFPage) {
        overlays[ObjectIdentifier(page)]?.paint = paint(for: page)
    }

    /// Rebuilds the list beside the page once the current batch of changes is done.
    private func refreshPanel() {
        guard !panelPending else { return }
        panelPending = true
        DispatchQueue.main.async { [weak self] in
            self?.panelPending = false
            self?.rebuildPanel()
        }
    }

    private func rebuildPanel() {
        guard !notesPanel.isHidden, let document = pdfView.document else { return }
        let ordered = marks.values.sorted {
            let pages = (document.index(for: $0.page), document.index(for: $1.page))
            return pages.0 != pages.1 ? pages.0 < pages.1 : ($0.order, $0.id) < ($1.order, $1.id)
        }
        notesPanel.show(ordered.map {
            NotesPanel.Row(id: $0.id, page: document.index(for: $0.page) + 1, color: highlightColor($0.color),
                           quote: $0.text, note: $0.note, pinned: $0.isPin)
        })
    }

    /// From the list: go to a highlight or note; a double-click also opens its note.
    private func reveal(_ id: Int, edit: Bool) {
        guard let mark = marks[id] else { return }
        let area = ((iconRect(mark).map { [$0] } ?? []) + mark.rects).reduce(NSRect.null) { $0.union($1) }
        pdfView.go(to: area.insetBy(dx: -40, dy: -60), on: mark.page)
        if edit { DispatchQueue.main.async { self.editNote(id) } }
    }

    private func remove(_ ids: [Int]) {
        for id in ids {
            callServer("DELETE", "/api/highlights/\(id)") { [weak self] _, error in
                guard let self = self else { return }
                if let error = error, error != "not found" { return self.complain("没能删除", error) }
                if let gone = self.marks.removeValue(forKey: id) { self.repaint(gone.page) }
                self.refreshPanel()
            }
        }
    }

    /// The note icon under a point of the PDF view, if any.
    private func icon(at point: NSPoint) -> Int? {
        guard let page = pdfView.page(for: point, nearest: false) else { return nil }
        let spot = pdfView.convert(point, to: page)
        return marks.values.first { mark in
            mark.page == page && (iconRect(mark)?.insetBy(dx: -2, dy: -2).contains(spot) ?? false)
        }?.id
    }

    /// The note icon or highlight under a point of the PDF view, if any.
    private func mark(at point: NSPoint) -> Int? {
        if let id = icon(at: point) { return id }
        guard let page = pdfView.page(for: point, nearest: false) else { return nil }
        let spot = pdfView.convert(point, to: page)
        return marks.values.first { mark in
            !mark.isPin && mark.page == page && mark.rects.contains { $0.insetBy(dx: -1, dy: -1).contains(spot) }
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
            !mark.isPin && boxes.contains { $0.page == mark.page && mark.rects.contains(where: $0.box.intersects) }
        }.map(\.id).sorted()
    }

    private func complain(_ title: String, _ message: String?) {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = message ?? "XPaper 服务没有回应。"
        alert.beginSheetModal(for: window)
    }

    func windowWillClose(_ notification: Notification) {
        notePopover?.close()   // keeps what was typed
        NotificationCenter.default.removeObserver(self)
        onClose?(self)
    }

    // MARK: toolbar

    private let order: [NSToolbarItem.Identifier] = [
        .init("thumbs"), .init("zoomOut"), .init("zoomIn"), .init("fit"), .init("page"),
        .flexibleSpace, .init("highlight"), .init("notes"), .init("search"), .init("open"), .init("reveal"),
    ]

    private var shown: [NSToolbarItem.Identifier] {
        highlightsAvailable ? order : order.filter { !["highlight", "notes"].contains($0.rawValue) }
    }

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
        case "notes": return button("sidebar.right", "高亮与批注", #selector(xpNotesPanel(_:)))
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
        let overlay = HighlightOverlay(page: page, box: view.displayBox, tone: tone)
        overlay.paint = paint(for: page)
        overlays[ObjectIdentifier(page)] = overlay
        return overlay
    }

    func pdfView(_ pdfView: PDFView, willEndDisplayingOverlayView overlayView: NSView, for page: PDFPage) {
        if overlays[ObjectIdentifier(page)] === overlayView { overlays[ObjectIdentifier(page)] = nil }
    }
}

// MARK: - app

final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKScriptMessageHandler, NSMenuItemValidation {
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
            UserDefaults.standard.set(body["choice"] as? String ?? look, forKey: themeChoiceKey)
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

    /// 显示 → 页面颜色: for every reader tab, remembered.
    private func pageColorItem() -> NSMenuItem {
        let holder = NSMenuItem(title: "页面颜色", action: nil, keyEquivalent: "")
        let submenu = NSMenu(title: "页面颜色")
        for (index, entry) in pageColors.enumerated() {
            if index == pageColors.count - 1 { submenu.addItem(.separator()) }
            let choice = NSMenuItem(title: entry.label, action: #selector(pickPageColor(_:)), keyEquivalent: "")
            choice.target = self
            choice.representedObject = entry.name
            submenu.addItem(choice)
        }
        holder.submenu = submenu
        return holder
    }

    @objc private func pickPageColor(_ sender: NSMenuItem) {
        guard let name = sender.representedObject as? String else { return }
        UserDefaults.standard.set(name, forKey: pageColorKey)
        for reader in readers.values { reader.applyTone() }
    }

    func validateMenuItem(_ item: NSMenuItem) -> Bool {
        if item.action == #selector(pickPageColor(_:)) {
            item.state = (UserDefaults.standard.string(forKey: pageColorKey) ?? "white") == item.representedObject as? String ? .on : .off
            return highlightsAvailable   // painted in the page overlays (macOS 13 and later)
        }
        return true
    }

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
            item("高亮并批注…", #selector(Reader.xpHighlightAndNote(_:)), "n", [.command, .control]),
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
            item("高亮与批注", #selector(Reader.xpNotesPanel(_:)), "n", [.command, .option]),
            pageColorItem(),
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
