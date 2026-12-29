import SwiftUI

@main
struct PhotoCullApp: App {
    @StateObject private var card = Card()

    var body: some Scene {
        WindowGroup {
            ContentView()
                .environmentObject(card)
                .preferredColorScheme(.dark)
                .onAppear { card.start() }
        }
    }
}
