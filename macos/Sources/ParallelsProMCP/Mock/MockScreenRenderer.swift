import CoreGraphics
import CoreText
import Foundation
import ImageIO
import UniformTypeIdentifiers

/// Draws a believable guest desktop (Windows 11, Ubuntu or macOS) for the mock's
/// `GET /screen`, with a live clock and a moving pointer so the 1-second refresh shows.
enum MockScreenRenderer {
    static func jpeg(family: String, vmName: String, width: Int, time: Date) -> Data? {
        let width = max(320, min(width, 1920))
        let height = width * 10 / 16
        guard let context = CGContext(
            data: nil, width: width, height: height, bitsPerComponent: 8, bytesPerRow: 0,
            space: CGColorSpace(name: CGColorSpace.sRGB)!,
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
        ) else { return nil }

        // Draw in a 1280×800 top-left-origin canvas, scaled to the requested size.
        let scale = CGFloat(width) / 1280
        context.translateBy(x: 0, y: CGFloat(height))
        context.scaleBy(x: scale, y: -scale)
        let canvas = Canvas(context: context)

        switch family {
        case "windows": drawWindows(canvas, time: time)
        case "macos": drawMac(canvas, time: time)
        default: drawUbuntu(canvas, time: time)
        }
        drawPointer(canvas, time: time)

        guard let image = context.makeImage() else { return nil }
        let data = NSMutableData()
        guard let destination = CGImageDestinationCreateWithData(data, UTType.jpeg.identifier as CFString, 1, nil) else {
            return nil
        }
        CGImageDestinationAddImage(destination, image, [kCGImageDestinationLossyCompressionQuality: 0.82] as CFDictionary)
        guard CGImageDestinationFinalize(destination) else { return nil }
        return data as Data
    }

    // MARK: Scenes

    private static func drawWindows(_ c: Canvas, time: Date) {
        c.linearGradient(CGRect(x: 0, y: 0, width: 1280, height: 800), from: 0x0B2A66, to: 0x2A7BE4)
        c.radialGlow(center: CGPoint(x: 820, y: 330), radius: 420, color: 0x8CC8FF, alpha: 0.55)
        c.radialGlow(center: CGPoint(x: 700, y: 420), radius: 260, color: 0xFFFFFF, alpha: 0.25)

        // PowerShell window
        let window = CGRect(x: 150, y: 110, width: 700, height: 420)
        c.shadow(window, radius: 14)
        c.roundedRect(window, radius: 10, color: 0x0C0C0C)
        c.roundedRect(CGRect(x: window.minX, y: window.minY, width: window.width, height: 36), radius: 10, color: 0x2B2B2B, squareBottom: true)
        c.text("Windows PowerShell", at: CGPoint(x: window.minX + 16, y: window.minY + 11), size: 13, color: 0xE6E6E6)
        for (index, glyph) in ["–", "□", "✕"].enumerated() {
            c.text(glyph, at: CGPoint(x: window.maxX - 110 + CGFloat(index) * 38, y: window.minY + 9), size: 14, color: 0xCFCFCF)
        }
        let lines: [(String, UInt32)] = [
            ("PS C:\\src\\app> npm test", 0xF2F2F2),
            ("", 0),
            ("> app@1.4.0 test", 0xBFBFBF),
            ("> vitest run", 0xBFBFBF),
            ("", 0),
            (" ✓ src/utils.test.ts  (12 tests)  48ms", 0x5FD38D),
            (" ✓ src/render.test.ts  (34 tests)  211ms", 0x5FD38D),
            (" ✗ src/api.test.ts  (2 failed)", 0xFF6B6B),
            ("", 0),
            (" Test Files  1 failed | 2 passed (3)", 0xF2F2F2),
            ("      Tests  2 failed | 46 passed (48)", 0xF2F2F2),
            ("", 0),
            ("PS C:\\src\\app> ", 0xF2F2F2),
        ]
        var y = window.minY + 56
        for (line, color) in lines {
            if !line.isEmpty { c.text(line, at: CGPoint(x: window.minX + 18, y: y), size: 14, color: color, monospaced: true) }
            y += 22
        }
        if Int(time.timeIntervalSince1970 * 2) % 2 == 0 {
            c.fill(CGRect(x: window.minX + 150, y: y - 22, width: 9, height: 18), color: 0xF2F2F2)
        }

        // Taskbar
        c.fill(CGRect(x: 0, y: 752, width: 1280, height: 48), color: 0x1F1F1F, alpha: 0.92)
        let icons: [UInt32] = [0x3A96DD, 0xE6E6E6, 0xF4C542, 0x2BB673, 0x111111, 0x3B82F6]
        for (index, color) in icons.enumerated() {
            let x = 640 - CGFloat(icons.count) * 24 + CGFloat(index) * 48 + 8
            c.roundedRect(CGRect(x: x, y: 760, width: 32, height: 32), radius: 7, color: color, alpha: index == 1 ? 0.25 : 1)
        }
        c.text(clock(time, format: "h:mm a"), at: CGPoint(x: 1170, y: 761), size: 12, color: 0xFFFFFF)
        c.text(clock(time, format: "M/d/yyyy"), at: CGPoint(x: 1166, y: 778), size: 12, color: 0xFFFFFF)
    }

    private static func drawUbuntu(_ c: Canvas, time: Date) {
        c.linearGradient(CGRect(x: 0, y: 0, width: 1280, height: 800), from: 0x2C001E, to: 0xC7432B, diagonal: true)
        c.radialGlow(center: CGPoint(x: 1000, y: 650), radius: 380, color: 0xE95420, alpha: 0.6)

        // Top bar and dock
        c.fill(CGRect(x: 0, y: 0, width: 1280, height: 28), color: 0x111111)
        c.text("Activities", at: CGPoint(x: 14, y: 7), size: 13, color: 0xFFFFFF)
        c.text(clock(time, format: "MMM d  HH:mm:ss"), at: CGPoint(x: 580, y: 7), size: 13, color: 0xFFFFFF)
        c.fill(CGRect(x: 0, y: 28, width: 68, height: 772), color: 0x1D1D1D, alpha: 0.88)
        let icons: [UInt32] = [0xE95420, 0x2E7DD7, 0x77216F, 0x4CAF50, 0x333333, 0xF5B000]
        for (index, color) in icons.enumerated() {
            c.roundedRect(CGRect(x: 12, y: 48 + CGFloat(index) * 60, width: 44, height: 44), radius: 10, color: color)
        }

        // Terminal
        let window = CGRect(x: 190, y: 100, width: 720, height: 430)
        c.shadow(window, radius: 16)
        c.roundedRect(window, radius: 12, color: 0x300A24)
        c.roundedRect(CGRect(x: window.minX, y: window.minY, width: window.width, height: 38), radius: 12, color: 0x2B2B2B, squareBottom: true)
        c.text("alex@ubuntu: ~", at: CGPoint(x: window.midX - 52, y: window.minY + 12), size: 13, color: 0xEDEDED)
        let lines: [(String, UInt32)] = [
            ("alex@ubuntu:~$ sudo systemctl reload nginx", 0xFFFFFF),
            ("alex@ubuntu:~$ systemctl is-active nginx", 0xFFFFFF),
            ("active", 0x8AE234),
            ("alex@ubuntu:~$ curl -sI http://localhost | head -2", 0xFFFFFF),
            ("HTTP/1.1 200 OK", 0x8AE234),
            ("Server: nginx/1.24.0 (Ubuntu)", 0xD3D7CF),
            ("alex@ubuntu:~$ apt list --upgradable 2>/dev/null | wc -l", 0xFFFFFF),
            ("4", 0xD3D7CF),
            ("alex@ubuntu:~$ ", 0xFFFFFF),
        ]
        var y = window.minY + 58
        for (line, color) in lines {
            c.text(line, at: CGPoint(x: window.minX + 18, y: y), size: 14, color: color, monospaced: true)
            y += 24
        }
        if Int(time.timeIntervalSince1970 * 2) % 2 == 0 {
            c.fill(CGRect(x: window.minX + 152, y: y - 24, width: 9, height: 18), color: 0xFFFFFF)
        }
    }

    private static func drawMac(_ c: Canvas, time: Date) {
        c.linearGradient(CGRect(x: 0, y: 0, width: 1280, height: 800), from: 0x1E3C72, to: 0xF2A65A)
        c.radialGlow(center: CGPoint(x: 400, y: 600), radius: 420, color: 0xFFC48C, alpha: 0.5)
        c.fill(CGRect(x: 0, y: 0, width: 1280, height: 26), color: 0xFFFFFF, alpha: 0.35)
        c.text("Finder    File    Edit    View    Go    Window    Help", at: CGPoint(x: 40, y: 6), size: 13, color: 0x111111)
        c.text(clock(time, format: "EEE MMM d  h:mm a"), at: CGPoint(x: 1110, y: 6), size: 13, color: 0x111111)
        c.roundedRect(CGRect(x: 380, y: 724, width: 520, height: 64), radius: 18, color: 0xFFFFFF, alpha: 0.4)
        let icons: [UInt32] = [0x2E8BFA, 0x34C759, 0xFF9F0A, 0xFF375F, 0x5E5CE6, 0x8E8E93, 0x30B0C7]
        for (index, color) in icons.enumerated() {
            c.roundedRect(CGRect(x: 398 + CGFloat(index) * 70, y: 734, width: 46, height: 46), radius: 11, color: color)
        }
    }

    private static func drawPointer(_ c: Canvas, time: Date) {
        let t = time.timeIntervalSince1970
        let point = CGPoint(x: 640 + 230 * cos(t / 2.2), y: 400 + 140 * sin(t / 1.7))
        let path = CGMutablePath()
        path.move(to: point)
        path.addLine(to: CGPoint(x: point.x, y: point.y + 22))
        path.addLine(to: CGPoint(x: point.x + 6, y: point.y + 17))
        path.addLine(to: CGPoint(x: point.x + 10, y: point.y + 26))
        path.addLine(to: CGPoint(x: point.x + 14, y: point.y + 24))
        path.addLine(to: CGPoint(x: point.x + 10, y: point.y + 15))
        path.addLine(to: CGPoint(x: point.x + 17, y: point.y + 15))
        path.closeSubpath()
        c.context.addPath(path)
        c.context.setFillColor(Canvas.color(0xFFFFFF))
        c.context.setStrokeColor(Canvas.color(0x000000))
        c.context.setLineWidth(1.4)
        c.context.drawPath(using: .fillStroke)
    }

    private static func clock(_ date: Date, format: String) -> String {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = format
        return formatter.string(from: date)
    }
}

/// Small drawing helpers over a top-left-origin CGContext.
private struct Canvas {
    let context: CGContext

    static func color(_ hex: UInt32, alpha: CGFloat = 1) -> CGColor {
        CGColor(
            srgbRed: CGFloat((hex >> 16) & 0xFF) / 255,
            green: CGFloat((hex >> 8) & 0xFF) / 255,
            blue: CGFloat(hex & 0xFF) / 255,
            alpha: alpha
        )
    }

    func fill(_ rect: CGRect, color hex: UInt32, alpha: CGFloat = 1) {
        context.setFillColor(Self.color(hex, alpha: alpha))
        context.fill(rect)
    }

    func roundedRect(_ rect: CGRect, radius: CGFloat, color hex: UInt32, alpha: CGFloat = 1, squareBottom: Bool = false) {
        context.saveGState()
        context.addPath(CGPath(roundedRect: rect, cornerWidth: radius, cornerHeight: radius, transform: nil))
        if squareBottom {
            context.addRect(CGRect(x: rect.minX, y: rect.midY, width: rect.width, height: rect.height / 2))
        }
        context.setFillColor(Self.color(hex, alpha: alpha))
        context.fillPath()
        context.restoreGState()
    }

    func shadow(_ rect: CGRect, radius: CGFloat) {
        context.saveGState()
        context.setShadow(offset: CGSize(width: 0, height: 8), blur: radius * 2, color: Self.color(0x000000, alpha: 0.45))
        context.addPath(CGPath(roundedRect: rect, cornerWidth: 10, cornerHeight: 10, transform: nil))
        context.setFillColor(Self.color(0x000000))
        context.fillPath()
        context.restoreGState()
    }

    func linearGradient(_ rect: CGRect, from: UInt32, to: UInt32, diagonal: Bool = false) {
        guard let gradient = CGGradient(
            colorsSpace: CGColorSpace(name: CGColorSpace.sRGB),
            colors: [Self.color(from), Self.color(to)] as CFArray,
            locations: [0, 1]
        ) else { return }
        let end = diagonal ? CGPoint(x: rect.maxX, y: rect.maxY) : CGPoint(x: rect.minX, y: rect.maxY)
        context.saveGState()
        context.clip(to: rect)
        context.drawLinearGradient(gradient, start: rect.origin, end: end, options: [])
        context.restoreGState()
    }

    func radialGlow(center: CGPoint, radius: CGFloat, color hex: UInt32, alpha: CGFloat) {
        guard let gradient = CGGradient(
            colorsSpace: CGColorSpace(name: CGColorSpace.sRGB),
            colors: [Self.color(hex, alpha: alpha), Self.color(hex, alpha: 0)] as CFArray,
            locations: [0, 1]
        ) else { return }
        context.drawRadialGradient(gradient, startCenter: center, startRadius: 0, endCenter: center, endRadius: radius, options: [])
    }

    func text(_ string: String, at point: CGPoint, size: CGFloat, color hex: UInt32, monospaced: Bool = false) {
        let font: CTFont = monospaced
            ? CTFontCreateWithName("Menlo" as CFString, size, nil)
            : CTFontCreateUIFontForLanguage(.system, size, nil) ?? CTFontCreateWithName("Helvetica" as CFString, size, nil)
        let attributes: [NSAttributedString.Key: Any] = [
            NSAttributedString.Key(kCTFontAttributeName as String): font,
            NSAttributedString.Key(kCTForegroundColorAttributeName as String): Self.color(hex),
        ]
        let line = CTLineCreateWithAttributedString(NSAttributedString(string: string, attributes: attributes))
        context.saveGState()
        // Text draws upright in a flipped context only if flipped back locally.
        context.textMatrix = .identity
        context.translateBy(x: point.x, y: point.y + CTFontGetAscent(font))
        context.scaleBy(x: 1, y: -1)
        context.textPosition = .zero
        CTLineDraw(line, context)
        context.restoreGState()
    }
}
