// pdfmeta: reads PDF paths from stdin (one per line) and prints one JSON object per
// line with the page count, the document attributes, the text of the first pages and
// the font-size runs of page 1 (used to guess the title). Compiled on first use.

import Foundation
import PDFKit

let maxPages = 3
let maxChars = 16000
let maxRuns = 400

func clean(_ value: Any?) -> String? {
    guard let text = value as? String else { return nil }
    let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
    return trimmed.isEmpty ? nil : trimmed
}

func describe(_ path: String) -> [String: Any] {
    var out: [String: Any] = ["path": path]
    guard let document = PDFDocument(url: URL(fileURLWithPath: path)) else {
        out["error"] = "unreadable"
        return out
    }
    out["pages"] = document.pageCount
    if document.isLocked {
        out["error"] = "locked"
        return out
    }
    if let attributes = document.documentAttributes {
        if let v = clean(attributes[PDFDocumentAttribute.titleAttribute]) { out["title"] = v }
        if let v = clean(attributes[PDFDocumentAttribute.authorAttribute]) { out["author"] = v }
        if let v = clean(attributes[PDFDocumentAttribute.subjectAttribute]) { out["subject"] = v }
        if let v = clean(attributes[PDFDocumentAttribute.creatorAttribute]) { out["creator"] = v }
        if let v = attributes[PDFDocumentAttribute.keywordsAttribute] as? [String] {
            out["keywords"] = v.joined(separator: ", ")
        } else if let v = clean(attributes[PDFDocumentAttribute.keywordsAttribute]) {
            out["keywords"] = v
        }
    }

    var pages: [String] = []
    var total = 0
    for index in 0..<min(document.pageCount, maxPages) {
        guard total < maxChars, let page = document.page(at: index), let text = page.string else {
            pages.append("")
            continue
        }
        let piece = String(text.prefix(maxChars - total))
        total += piece.count
        pages.append(piece)
    }
    out["text"] = pages

    if let page = document.page(at: 0), let styled = page.attributedString, styled.length > 0 {
        var runs: [[String: Any]] = []
        let whole = NSRange(location: 0, length: min(styled.length, 6000))
        styled.enumerateAttribute(.font, in: whole) { value, range, stop in
            let size = (value as? NSFont)?.pointSize ?? 0
            let text = styled.attributedSubstring(from: range).string
            runs.append(["s": (Double(size) * 10).rounded() / 10, "t": text])
            if runs.count >= maxRuns { stop.pointee = true }
        }
        out["runs"] = runs
    }
    return out
}

while let line = readLine(strippingNewline: true) {
    if line.isEmpty { continue }
    var result: [String: Any] = ["path": line, "error": "failed"]
    autoreleasepool { result = describe(line) }
    if let data = try? JSONSerialization.data(withJSONObject: result, options: []),
       let text = String(data: data, encoding: .utf8) {
        print(text)
    } else {
        print("{\"error\":\"encode\"}")
    }
    fflush(stdout)
}
