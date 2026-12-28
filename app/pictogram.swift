// Draws the app icon: the cast symbol in white on a plain background. bouw.sh puts castIcon from main.swift in front of this.
let sizes = [16, 32, 128, 256, 512].flatMap { [($0, 1), ($0, 2)] }
for (points, scale) in sizes {
    let px = points * scale, s = CGFloat(px) / 1024
    let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: px, pixelsHigh: px, bitsPerSample: 8, samplesPerPixel: 4,
                               hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    NSColor(srgbRed: 0.10, green: 0.35, blue: 0.86, alpha: 1).setFill()
    NSBezierPath(roundedRect: NSRect(x: 100 * s, y: 100 * s, width: 824 * s, height: 824 * s), xRadius: 185 * s, yRadius: 185 * s).fill()
    let white = NSImage(size: NSSize(width: 484, height: 396), flipped: false) { r in
        castIcon(playing: false).draw(in: r)
        NSColor.white.set()
        r.fill(using: .sourceAtop)
        return true
    }
    white.draw(in: NSRect(x: 270 * s, y: 314 * s, width: 484 * s, height: 396 * s))
    let name = "icon_\(points)x\(points)\(scale == 2 ? "@2x" : "").png"
    try! rep.representation(using: .png, properties: [:])!.write(to: URL(fileURLWithPath: CommandLine.arguments[1] + "/" + name))
}
