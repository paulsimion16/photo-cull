import ImageIO
import UIKit

/// Reads the picture a camera already put inside its RAW files, so only a small part of the file is needed.
enum Pictures {
    static func load(_ url: URL, side: Int) -> UIImage? {
        if isRaw(url), let (jpeg, turn) = try? inside(url), let image = decode(jpeg, side: side, turn: turn) { return image }
        guard let source = CGImageSourceCreateWithURL(url as CFURL, [kCGImageSourceShouldCache: false] as CFDictionary) else { return nil }
        let always = isRaw(url) ? kCGImageSourceCreateThumbnailFromImageIfAbsent : kCGImageSourceCreateThumbnailFromImageAlways
        return shrink(source, side: side, how: always).map { UIImage(cgImage: $0) }
    }

    private static func inside(_ url: URL) throws -> (Data, Int)? {
        let file = try FileHandle(forReadingFrom: url)
        defer { try? file.close() }
        switch url.pathExtension.lowercased() {
        case "cr3": return try canon(file)
        case "raf": return try fuji(file)
        default: return nil
        }
    }

    /// CR3 is a list of boxes. The preview has its own, before the sensor data.
    private static func canon(_ file: FileHandle) throws -> (Data, Int)? {
        var at = 0, turn = 1
        for _ in 0..<12 {
            guard let head = try read(file, at, 16), head.count == 16 else { return nil }
            var size = number(head, 0), body = at + 8
            if size == 1 { size = number(head, 8) << 32 | number(head, 12); body = at + 16 }
            guard size >= 8 else { return nil }
            switch text(head, 4) {
            case "moov":
                if let moov = try read(file, body, min(size, 16384)), let spot = moov.range(of: Data("CMT1".utf8)) {
                    turn = orientation(Data(moov[spot.upperBound...]))
                }
            case "uuid":
                if let box = try read(file, body + 24, 24), box.count == 24, text(box, 4) == "PRVW" {
                    let length = number(box, 20)
                    guard length < 20_000_000, let jpeg = try read(file, body + 48, length) else { return nil }
                    return (jpeg, turn)
                }
            case "mdat": return nil
            default: break
            }
            at += size
        }
        return nil
    }

    private static func fuji(_ file: FileHandle) throws -> (Data, Int)? {
        guard let head = try read(file, 0, 92), head.count == 92, text(head, 0) == "FUJI" else { return nil }
        let length = number(head, 88)
        guard length < 40_000_000, let jpeg = try read(file, number(head, 84), length) else { return nil }
        return (jpeg, 1) // this JPEG knows its own orientation
    }

    private static func orientation(_ tiff: Data) -> Int {
        guard tiff.count > 10, tiff[0] == 0x49 else { return 1 }
        func short(_ i: Int) -> Int { i + 1 < tiff.count ? Int(tiff[i]) | Int(tiff[i + 1]) << 8 : 0 }
        let ifd = short(4) | short(6) << 16
        for n in 0..<min(short(ifd), 64) where short(ifd + 2 + n * 12) == 0x112 { return short(ifd + 2 + n * 12 + 8) }
        return 1
    }

    private static func decode(_ jpeg: Data, side: Int, turn: Int) -> UIImage? {
        guard let source = CGImageSourceCreateWithData(jpeg as CFData, nil),
              let image = shrink(source, side: side, how: kCGImageSourceCreateThumbnailFromImageAlways) else { return nil }
        let turns: [Int: UIImage.Orientation] = [3: .down, 6: .right, 8: .left]
        return UIImage(cgImage: image, scale: 1, orientation: turns[turn] ?? .up)
    }

    private static func shrink(_ source: CGImageSource, side: Int, how: CFString) -> CGImage? {
        CGImageSourceCreateThumbnailAtIndex(source, 0, [
            how: true, kCGImageSourceCreateThumbnailWithTransform: true,
            kCGImageSourceShouldCacheImmediately: true, kCGImageSourceThumbnailMaxPixelSize: side,
        ] as CFDictionary)
    }

    private static func read(_ file: FileHandle, _ at: Int, _ count: Int) throws -> Data? {
        try file.seek(toOffset: UInt64(at))
        return try file.read(upToCount: count).map { Data($0) }
    }

    private static func number(_ data: Data, _ at: Int) -> Int { data[at..<at + 4].reduce(0) { $0 << 8 | Int($1) } }
    private static func text(_ data: Data, _ at: Int) -> String { String(decoding: data[at..<at + 4], as: UTF8.self) }
}

/// One picture at a time, so a slow card isn't asked for everything at once.
actor Loader {
    static let small = Loader(), large = Loader()
    private let cache = NSCache<NSString, UIImage>()

    init() { cache.countLimit = 400 }

    func picture(_ photo: Photo, side: Int) -> UIImage? {
        let key = "\(photo.id)|\(side)" as NSString
        if let ready = cache.object(forKey: key) { return ready }
        if Task.isCancelled { return nil }
        guard let image = Pictures.load(photo.main, side: side) else { return nil }
        cache.setObject(image, forKey: key)
        return image
    }
}
