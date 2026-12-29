import SwiftUI
import UniformTypeIdentifiers

struct ContentView: View {
    @EnvironmentObject private var card: Card
    @State private var choosing = false
    @State private var shown: Int?

    var body: some View {
        NavigationStack {
            Group {
                if card.status == .none { welcome } else { photos }
            }
            .navigationTitle("Photo Cull test")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                if card.status != .none {
                    ToolbarItem(placement: .topBarLeading) { Button("Other card") { choosing = true } }
                    ToolbarItem(placement: .topBarTrailing) { ShareLink("Report", item: card.report) }
                }
            }
        }
        .sheet(isPresented: $choosing) {
            FolderPicker { card.open($0, remember: true) }.ignoresSafeArea()
        }
        .fullScreenCover(item: Binding(get: { shown.map(Shown.init) }, set: { shown = $0?.id })) {
            Viewer(photos: card.scan.photos, index: $0.id)
        }
        #if targetEnvironment(simulator)
        .onChange(of: card.scan.photos.count) { count in
            if count > 0, let n = ProcessInfo.processInfo.environment["OPEN_PHOTO"].flatMap(Int.init) { shown = n }
        }
        #endif
    }

    private struct Shown: Identifiable { let id: Int }

    private var welcome: some View {
        VStack(alignment: .leading, spacing: 20) {
            Text("Plug in the SD card, then choose it.").font(.title2.bold())
            Text("Tap the card's name under Browse, then Open at the top. You don't need to go into DCIM.")
                .foregroundStyle(.secondary)
            Button { choosing = true } label: {
                Text("Choose the SD card").font(.headline).frame(maxWidth: .infinity, minHeight: 44)
            }
            .buttonStyle(.borderedProminent)
        }
        .padding(24)
    }

    private var photos: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 6) {
                status
                if card.drops > 0 { Text("Lost the card \(card.drops) time\(card.drops == 1 ? "" : "s") so far").foregroundStyle(.orange) }
                if card.status != .reading {
                    Text("\(card.scan.photos.count) photos, read in \(card.scan.seconds, specifier: "%.1f") s")
                    ForEach(card.scan.folders, id: \.name) { Text("\($0.name): \($0.photos)").foregroundStyle(.secondary) }
                    if card.scan.photos.isEmpty {
                        Text("No photos found in there. Tap Report and send it, so it can be fixed.").foregroundStyle(.orange)
                    }
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(16)
            LazyVGrid(columns: [GridItem(.adaptive(minimum: 110), spacing: 3)], spacing: 3) {
                ForEach(Array(card.scan.photos.enumerated()), id: \.element.id) { n, photo in
                    Button { shown = n } label: { Thumb(photo: photo) }.accessibilityLabel(photo.name)
                }
            }
        }
    }

    @ViewBuilder private var status: some View {
        switch card.status {
        case .reading: HStack { ProgressView(); Text("Reading the card") }.font(.headline)
        case .lost: Label("The card is gone. Waiting for it to come back.", systemImage: "exclamationmark.triangle.fill").font(.headline).foregroundStyle(.orange)
        default: Label("Card connected", systemImage: "checkmark.circle.fill").font(.headline).foregroundStyle(.green)
        }
    }
}

struct Thumb: View {
    let photo: Photo
    @State private var image: UIImage?

    var body: some View {
        Color(white: 0.12)
            .aspectRatio(1, contentMode: .fit)
            .overlay { if let image { Image(uiImage: image).resizable().scaledToFill() } }
            .clipped()
            .contentShape(Rectangle())
            .task(id: photo.id) { image = await Loader.small.picture(photo, side: 360) }
    }
}

struct Viewer: View {
    let photos: [Photo]
    @State var index: Int
    @State private var image: UIImage?
    @State private var info = ""
    @EnvironmentObject private var card: Card
    @Environment(\.dismiss) private var dismiss

    var body: some View {
        let photo = photos[index]
        VStack(spacing: 0) {
            HStack {
                VStack(alignment: .leading) {
                    Text("\(photo.name)  \(index + 1) of \(photos.count)").font(.headline)
                    Text("\(photo.folder)  \(photo.kinds)  \(info)").font(.footnote).foregroundStyle(.secondary)
                }
                Spacer()
                Button("Close") { dismiss() }.frame(minHeight: 44)
            }
            .padding(.horizontal, 16)
            ZStack {
                Color.black
                if let image { Image(uiImage: image).resizable().scaledToFit() }
            }
            .contentShape(Rectangle())
            .gesture(DragGesture(minimumDistance: 25).onEnded { move in go(move.translation.width < 0 ? 1 : -1) })
        }
        .background(.black)
        .task(id: index) {
            let start = Date()
            let picture = await Loader.large.picture(photo, side: 1800)
            if Task.isCancelled { return }
            let ms = Int(Date().timeIntervalSince(start) * 1000)
            image = picture
            info = picture == nil ? "could not be shown" : "\(ms) ms"
            card.note("\(photo.name).\(photo.main.pathExtension) \(info)")
            if index + 1 < photos.count { _ = await Loader.large.picture(photos[index + 1], side: 1800) }
        }
    }

    private func go(_ step: Int) {
        if photos.indices.contains(index + step) { index += step }
    }
}

struct FolderPicker: UIViewControllerRepresentable {
    let chosen: (URL) -> Void

    func makeUIViewController(context: Context) -> UIDocumentPickerViewController {
        let picker = UIDocumentPickerViewController(forOpeningContentTypes: [.folder])
        picker.delegate = context.coordinator
        return picker
    }
    func updateUIViewController(_ controller: UIDocumentPickerViewController, context: Context) {}
    func makeCoordinator() -> Coordinator { Coordinator(chosen: chosen) }

    final class Coordinator: NSObject, UIDocumentPickerDelegate {
        let chosen: (URL) -> Void
        init(chosen: @escaping (URL) -> Void) { self.chosen = chosen }
        func documentPicker(_ controller: UIDocumentPickerViewController, didPickDocumentsAt urls: [URL]) {
            if let url = urls.first { chosen(url) }
        }
    }
}
