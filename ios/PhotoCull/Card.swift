import Foundation
import UIKit

private let rawTypes: Set<String> = ["cr3", "cr2", "raf", "nef"]
private let jpgTypes: Set<String> = ["jpg", "jpeg"]

func isRaw(_ url: URL) -> Bool { rawTypes.contains(url.pathExtension.lowercased()) }

/// A RAW and a JPG with the same name are one photo.
struct Photo: Identifiable {
    let id: String
    let name: String
    let folder: String
    var files: [URL]
    var date: Date

    var main: URL { files.first(where: isRaw) ?? files[0] }
    var kinds: String { files.map { $0.pathExtension.uppercased() }.sorted().joined(separator: " + ") }
}

struct Scan {
    var photos: [Photo] = []
    var folders: [(name: String, photos: Int)] = []
    var files = 0
    var seconds = 0.0
    var usedCoordinator = false
    var found = true
    var problems: [String] = []
}

/// The folder chosen in Files, read where it is. Nothing gets copied to the phone.
@MainActor
final class Card: ObservableObject {
    enum Status { case none, reading, ready, lost }

    @Published private(set) var status = Status.none
    @Published private(set) var scan = Scan()
    @Published private(set) var drops = 0
    @Published private(set) var lines: [String] = []

    private var root: URL?
    private var hasAccess = false
    private var watcher: Task<Void, Never>?
    private let bookmark = "card"

    func start() {
        guard root == nil else { return }
        #if targetEnvironment(simulator)
        if let path = ProcessInfo.processInfo.environment["CARD_PATH"] {
            open(URL(fileURLWithPath: path, isDirectory: true), remember: false)
            return
        }
        #endif
        if let url = remembered() { open(url, remember: false) }
    }

    func open(_ url: URL, remember: Bool) {
        if hasAccess { root?.stopAccessingSecurityScopedResource() }
        root = url
        hasAccess = url.startAccessingSecurityScopedResource()
        note("opened \(url.lastPathComponent), access \(hasAccess ? "yes" : "no")")
        if remember {
            do {
                UserDefaults.standard.set(try url.bookmarkData(), forKey: bookmark)
            } catch {
                note("could not remember the card: \(error.localizedDescription)")
            }
        }
        read()
        watch()
    }

    private func remembered() -> URL? {
        guard let data = UserDefaults.standard.data(forKey: bookmark) else { return nil }
        var stale = false
        return try? URL(resolvingBookmarkData: data, bookmarkDataIsStale: &stale)
    }

    private func read() {
        guard let folder = root else { return }
        status = .reading
        Task {
            let result = await Task.detached(priority: .userInitiated) { readFolder(folder) }.value
            guard folder == root else { return }
            scan = result
            status = result.found ? .ready : .lost
            note("\(result.files) files, \(result.photos.count) photos in \(String(format: "%.2f", result.seconds)) s\(result.usedCoordinator ? ", second try" : "")")
            result.problems.prefix(5).forEach { note($0) }
        }
    }

    /// Looks every two seconds if the card is still there.
    private func watch() {
        watcher?.cancel()
        watcher = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 2_000_000_000)
                guard let folder = self?.root else { return }
                let there = await Task.detached { hasFiles(folder) }.value
                if Task.isCancelled { return }
                self?.saw(there)
            }
        }
    }

    private func saw(_ there: Bool) {
        if there, status == .lost {
            note("card is back")
            if scan.photos.isEmpty { read() } else { status = .ready }
        } else if !there, status == .ready {
            drops += 1
            status = .lost
            note("card lost")
        } else if !there, status == .lost, let again = remembered() {
            // After it was plugged in again it needs access again, and it can be in another place.
            let access = again.startAccessingSecurityScopedResource()
            let back = hasFiles(again)
            if access { again.stopAccessingSecurityScopedResource() }
            if back { open(again, remember: false) }
        }
    }

    func note(_ line: String) {
        lines.append("\(Date().formatted(date: .omitted, time: .standard))  \(line)")
    }

    var report: String {
        let folders = scan.folders.map { "\($0.name): \($0.photos)" }.joined(separator: ", ")
        return (["Photo Cull test 0.1, iOS \(UIDevice.current.systemVersion)", "folders: \(folders)", "card lost \(drops) times"] + lines).joined(separator: "\n")
    }
}

/// True if the folder can be opened and has something in it.
func hasFiles(_ folder: URL) -> Bool {
    guard let dir = opendir(folder.path) else { return false }
    defer { closedir(dir) }
    var entries = 0
    while readdir(dir) != nil {
        entries += 1
        if entries > 2 { return true } // the first two are "." and ".."
    }
    return false
}

func readFolder(_ folder: URL) -> Scan {
    let start = Date()
    var scan = list(folder)
    if scan.files == 0 {
        var error: NSError?
        NSFileCoordinator().coordinate(readingItemAt: folder, options: [], error: &error) { url in
            let again = list(url)
            scan.usedCoordinator = true
            if again.files > 0 {
                scan = again
                scan.usedCoordinator = true
            }
        }
        if let error { scan.problems.append(error.localizedDescription) }
    }
    scan.found = scan.files > 0 || hasFiles(folder)
    scan.seconds = Date().timeIntervalSince(start)
    return scan
}

private func list(_ folder: URL) -> Scan {
    var scan = Scan()
    var problems: [String] = []
    var photos: [String: Photo] = [:]
    let walker = FileManager.default.enumerator(
        at: folder, includingPropertiesForKeys: [.contentModificationDateKey], options: [.skipsHiddenFiles]
    ) { url, error in
        problems.append("\(url.lastPathComponent): \(error.localizedDescription)")
        return true
    }
    while let url = walker?.nextObject() as? URL {
        let kind = url.pathExtension.lowercased()
        guard !url.lastPathComponent.hasPrefix("."), rawTypes.contains(kind) || jpgTypes.contains(kind) else { continue }
        scan.files += 1
        let parent = url.deletingLastPathComponent()
        let name = url.deletingPathExtension().lastPathComponent
        let id = parent.path + "/" + name.uppercased()
        if photos[id] != nil {
            photos[id]?.files.append(url)
        } else {
            let date = (try? url.resourceValues(forKeys: [.contentModificationDateKey]))?.contentModificationDate ?? .distantPast
            photos[id] = Photo(id: id, name: name, folder: parent.lastPathComponent, files: [url], date: date)
        }
    }
    scan.photos = photos.values.sorted { $0.date == $1.date ? $0.name > $1.name : $0.date > $1.date }
    scan.folders = Dictionary(grouping: scan.photos, by: \.folder).map { (name: $0.key, photos: $0.value.count) }.sorted { $0.name < $1.name }
    scan.problems = problems
    return scan
}
