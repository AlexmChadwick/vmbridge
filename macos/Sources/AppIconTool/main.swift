// make-app-icon <output.iconset>
//
// Draws the VMBridge app icon at every size an .icns needs. The mark is the
// site logo: a deep green square, a gold bar, and a cream V. It sits inside
// the macOS rounded-rect icon grid (padding around an 824pt squircle on a
// 1024 canvas). Run `iconutil -c icns <output.iconset>` afterwards.

import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers

let arguments = CommandLine.arguments
guard arguments.count == 2 else {
    FileHandle.standardError.write(Data("usage: make-app-icon <output.iconset>\n".utf8))
    exit(64)
}
let output = URL(fileURLWithPath: arguments[1], isDirectory: true)
do {
    try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
} catch {
    FileHandle.standardError.write(Data("make-app-icon: \(error.localizedDescription)\n".utf8))
    exit(73)
}

let sRGB = CGColorSpace(name: CGColorSpace.sRGB)!

func color(_ hex: UInt32, _ alpha: CGFloat = 1) -> CGColor {
    CGColor(
        srgbRed: CGFloat((hex >> 16) & 0xFF) / 255,
        green: CGFloat((hex >> 8) & 0xFF) / 255,
        blue: CGFloat(hex & 0xFF) / 255,
        alpha: alpha
    )
}

/// A squircle-ish rounded rectangle (continuous corners approximated with cubic curves).
func continuousRect(_ rect: CGRect, radius: CGFloat) -> CGPath {
    let path = CGMutablePath()
    let r = min(radius, min(rect.width, rect.height) / 2)
    // How far the curve starts from the corner (Apple's continuous corners reach ~1.528r).
    let k: CGFloat = 1.528
    let c: CGFloat = 0.67
    let minX = rect.minX, maxX = rect.maxX, minY = rect.minY, maxY = rect.maxY
    path.move(to: CGPoint(x: minX + r * k, y: minY))
    path.addLine(to: CGPoint(x: maxX - r * k, y: minY))
    path.addCurve(to: CGPoint(x: maxX, y: minY + r * k),
                  control1: CGPoint(x: maxX - r * k * (1 - c), y: minY),
                  control2: CGPoint(x: maxX, y: minY + r * k * (1 - c)))
    path.addLine(to: CGPoint(x: maxX, y: maxY - r * k))
    path.addCurve(to: CGPoint(x: maxX - r * k, y: maxY),
                  control1: CGPoint(x: maxX, y: maxY - r * k * (1 - c)),
                  control2: CGPoint(x: maxX - r * k * (1 - c), y: maxY))
    path.addLine(to: CGPoint(x: minX + r * k, y: maxY))
    path.addCurve(to: CGPoint(x: minX, y: maxY - r * k),
                  control1: CGPoint(x: minX + r * k * (1 - c), y: maxY),
                  control2: CGPoint(x: minX, y: maxY - r * k * (1 - c)))
    path.addLine(to: CGPoint(x: minX, y: minY + r * k))
    path.addCurve(to: CGPoint(x: minX + r * k, y: minY),
                  control1: CGPoint(x: minX, y: minY + r * k * (1 - c)),
                  control2: CGPoint(x: minX + r * k * (1 - c), y: minY))
    path.closeSubpath()
    return path
}

/// The site logo's "V", five columns by seven rows. Same bits as site/build_site.py.
let vGlyph = [
    "10001",
    "10001",
    "10001",
    "10001",
    "10001",
    "01010",
    "00100",
]

/// Draws the icon in a 1024×1024 design space (y up), scaled to `pixels`.
func drawIcon(pixels: Int) -> CGImage? {
    guard let ctx = CGContext(
        data: nil, width: pixels, height: pixels, bitsPerComponent: 8, bytesPerRow: 0,
        space: sRGB, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
    ) else { return nil }
    let scale = CGFloat(pixels) / 1024
    ctx.scaleBy(x: scale, y: scale)
    ctx.setShouldAntialias(true)
    ctx.interpolationQuality = .high

    // Body: the macOS icon grid's 824pt rounded square, with a soft drop shadow.
    let body = CGRect(x: 100, y: 100, width: 824, height: 824)
    let bodyPath = continuousRect(body, radius: 185)
    ctx.saveGState()
    ctx.setShadow(offset: CGSize(width: 0, height: -12 * scale), blur: 28 * scale, color: color(0x000000, 0.28))
    ctx.addPath(bodyPath)
    ctx.setFillColor(color(0x0E3B32))
    ctx.fillPath()
    ctx.restoreGState()

    ctx.saveGState()
    ctx.addPath(bodyPath)
    ctx.clip()
    ctx.setFillColor(color(0x0E3B32))
    ctx.fill(body)
    // Gold bar: 6/64 of the site square, across the top of the rounded rect.
    let barHeight = body.height * 6 / 64
    ctx.setFillColor(color(0xD4A84A))
    ctx.fill(CGRect(x: body.minX, y: body.maxY - barHeight, width: body.width, height: barHeight))
    // Cream V, the same 5×7 bitmap, scaled so each site pixel is 6/64 of the body.
    let cell = body.width * 6 / 64
    let glyphWidth = cell * 5
    let glyphHeight = cell * 7
    let originX = body.minX + (body.width - glyphWidth) / 2
    let originY = body.maxY - (body.height * 14 / 64) - glyphHeight
    ctx.setFillColor(color(0xF4EFE4))
    for (row, bits) in vGlyph.enumerated() {
        for (col, bit) in bits.enumerated() where bit == "1" {
            let y = originY + CGFloat(vGlyph.count - 1 - row) * cell
            ctx.fill(CGRect(x: originX + CGFloat(col) * cell, y: y, width: cell, height: cell))
        }
    }
    ctx.restoreGState()

    return ctx.makeImage()
}

func writePNG(_ image: CGImage, to url: URL) -> Bool {
    guard let destination = CGImageDestinationCreateWithURL(url as CFURL, UTType.png.identifier as CFString, 1, nil) else {
        return false
    }
    CGImageDestinationAddImage(destination, image, nil)
    return CGImageDestinationFinalize(destination)
}

let variants: [(name: String, pixels: Int)] = [
    ("icon_16x16", 16), ("icon_16x16@2x", 32),
    ("icon_32x32", 32), ("icon_32x32@2x", 64),
    ("icon_128x128", 128), ("icon_128x128@2x", 256),
    ("icon_256x256", 256), ("icon_256x256@2x", 512),
    ("icon_512x512", 512), ("icon_512x512@2x", 1024),
]

for variant in variants {
    guard let image = drawIcon(pixels: variant.pixels),
          writePNG(image, to: output.appendingPathComponent("\(variant.name).png")) else {
        FileHandle.standardError.write(Data("make-app-icon: couldn't draw \(variant.name)\n".utf8))
        exit(1)
    }
}
print(output.path)
