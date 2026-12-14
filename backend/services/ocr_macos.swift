import CoreGraphics
import Foundation
import ImageIO
import Vision

struct PageOutput: Encodable {
    let page: Int
    let text: String
    let confidence: Double
    let lines: Int
}

struct OcrOutput: Encodable {
    let engine: String
    let total_pages: Int
    let processed_pages: Int
    let pages: [PageOutput]
}

enum HelperError: Error, CustomStringConvertible {
    case usage
    case unreadableFile
    case unreadablePage

    var description: String {
        switch self {
        case .usage:
            return "Usage: ocr_helper <file_path> [max_pages]"
        case .unreadableFile:
            return "Cannot open file for OCR."
        case .unreadablePage:
            return "Cannot render PDF page."
        }
    }
}

func makeRequest() -> VNRecognizeTextRequest {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["ru-RU", "en-US"]
    request.usesLanguageCorrection = true
    return request
}

func upscaleIfSmall(_ image: CGImage) -> CGImage {
    let maxSide = max(image.width, image.height)
    if maxSide >= 1400 || maxSide <= 0 {
        return image
    }
    let scale = min(2.5, 1800.0 / Double(maxSide))
    let newW = max(1, Int(round(Double(image.width) * scale)))
    let newH = max(1, Int(round(Double(image.height) * scale)))
    let colorSpace = image.colorSpace ?? CGColorSpaceCreateDeviceRGB()
    let bitmapInfo = CGImageAlphaInfo.premultipliedLast.rawValue
    guard let ctx = CGContext(
        data: nil,
        width: newW,
        height: newH,
        bitsPerComponent: 8,
        bytesPerRow: 0,
        space: colorSpace.model == .rgb ? colorSpace : CGColorSpaceCreateDeviceRGB(),
        bitmapInfo: bitmapInfo
    ) else {
        return image
    }
    ctx.interpolationQuality = .high
    ctx.draw(image, in: CGRect(x: 0, y: 0, width: newW, height: newH))
    return ctx.makeImage() ?? image
}

func recognizeImage(_ image: CGImage, orientation: CGImagePropertyOrientation = .up) throws -> (String, Double, Int) {
    let prepared = orientation == .up ? upscaleIfSmall(image) : image
    let request = makeRequest()
    let handler = VNImageRequestHandler(cgImage: prepared, orientation: orientation, options: [:])
    try handler.perform([request])
    let observations = request.results ?? []
    var lines: [String] = []
    var confSum: Double = 0.0
    for obs in observations {
        if let candidate = obs.topCandidates(1).first {
            let trimmed = candidate.string.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty {
                lines.append(trimmed)
                confSum += Double(candidate.confidence)
            }
        }
    }
    let avgConf = lines.isEmpty ? 0.0 : confSum / Double(lines.count)
    return (lines.joined(separator: "\n"), avgConf, lines.count)
}

func recognizePDFPage(_ page: CGPDFPage) throws -> (String, Double, Int) {
    let box = page.getBoxRect(.cropBox)
    guard box.width > 0, box.height > 0 else {
        throw HelperError.unreadablePage
    }
    let rotation = abs(page.rotationAngle) % 180
    let width = rotation == 90 ? box.height : box.width
    let height = rotation == 90 ? box.width : box.height
    let targetLongSide: CGFloat = 2100.0
    let scale = min(max(targetLongSide / max(width, height), 1.0), 4.0)
    let rect = CGRect(x: 0, y: 0, width: round(width * scale), height: round(height * scale))
    guard let context = CGContext(
        data: nil,
        width: Int(rect.width),
        height: Int(rect.height),
        bitsPerComponent: 8,
        bytesPerRow: 0,
        space: CGColorSpaceCreateDeviceGray(),
        bitmapInfo: CGImageAlphaInfo.none.rawValue
    ) else {
        throw HelperError.unreadablePage
    }
    context.setFillColor(gray: 1.0, alpha: 1.0)
    context.fill(rect)
    context.concatenate(page.getDrawingTransform(.cropBox, rect: rect, rotate: 0, preserveAspectRatio: true))
    context.drawPDFPage(page)
    guard let image = context.makeImage() else {
        throw HelperError.unreadablePage
    }
    return try recognizeImage(image, orientation: .up)
}

func isPDFFile(_ url: URL) -> Bool {
    if url.pathExtension.lowercased() == "pdf" {
        return true
    }
    guard let handle = try? FileHandle(forReadingFrom: url) else {
        return false
    }
    defer { try? handle.close() }
    let header = handle.readData(ofLength: 5)
    return header == Data("%PDF-".utf8)
}

func run() throws {
    let args = CommandLine.arguments
    guard args.count >= 2 else {
        throw HelperError.usage
    }
    let url = URL(fileURLWithPath: args[1])
    let maxPages = max(1, min(args.count >= 3 ? (Int(args[2]) ?? 10) : 10, 30))

    if isPDFFile(url) {
        guard let pdf = CGPDFDocument(url as CFURL) else {
            throw HelperError.unreadableFile
        }
        let total = pdf.numberOfPages
        guard total > 0 else {
            throw HelperError.unreadableFile
        }
        let count = min(total, maxPages)
        var results = Array<PageOutput?>(repeating: nil, count: count)
        let lock = NSLock()
        DispatchQueue.concurrentPerform(iterations: count) { idx in
            autoreleasepool {
                let pageNumber = idx + 1
                guard let page = pdf.page(at: pageNumber) else {
                    return
                }
                if let (text, conf, lineCount) = try? recognizePDFPage(page) {
                    lock.lock()
                    results[idx] = PageOutput(page: pageNumber, text: text, confidence: conf, lines: lineCount)
                    lock.unlock()
                }
            }
        }
        let ordered = results.compactMap { $0 }
        let output = OcrOutput(
            engine: "Apple Vision OCR",
            total_pages: total,
            processed_pages: ordered.count,
            pages: ordered
        )
        let data = try JSONEncoder().encode(output)
        FileHandle.standardOutput.write(data)
        return
    }

    guard let source = CGImageSourceCreateWithURL(url as CFURL, nil),
          let cgImage = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
        throw HelperError.unreadableFile
    }
    var orientation: CGImagePropertyOrientation = .up
    if let props = CGImageSourceCopyPropertiesAtIndex(source, 0, nil) as? [CFString: Any],
       let raw = props[kCGImagePropertyOrientation] as? UInt32,
       let parsed = CGImagePropertyOrientation(rawValue: raw) {
        orientation = parsed
    }
    let (text, conf, lineCount) = try recognizeImage(cgImage, orientation: orientation)
    let output = OcrOutput(
        engine: "Apple Vision OCR",
        total_pages: 1,
        processed_pages: 1,
        pages: [PageOutput(page: 1, text: text, confidence: conf, lines: lineCount)]
    )
    let data = try JSONEncoder().encode(output)
    FileHandle.standardOutput.write(data)
}

do {
    try run()
} catch {
    fputs("OCR error: \(error)\n", stderr)
    exit(1)
}
