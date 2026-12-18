import SwiftUI

/// License, third-party notices, and the privacy note. Opened from Settings.
struct LegalSheet: View {
    @Environment(\.dismiss) private var dismiss
    @State private var document = LegalDocument.license

    var body: some View {
        VStack(spacing: 0) {
            HStack(alignment: .center, spacing: 12) {
                Text("Acknowledgements and Legal")
                    .font(.headline)
                    .lineLimit(1)
                    .accessibilityAddTraits(.isHeader)
                Spacer(minLength: 12)
                Button("Done") { dismiss() }
                    .keyboardShortcut(.cancelAction)
                    .help("Close")
            }
            .padding(.horizontal, 20)
            .padding(.top, 16)
            .padding(.bottom, 8)

            Picker("Document", selection: $document) {
                ForEach(LegalDocument.allCases) { item in
                    Text(item.title).tag(item)
                }
            }
            .pickerStyle(.segmented)
            .labelsHidden()
            .accessibilityLabel("Legal document")
            .padding(.horizontal, 20)
            .padding(.bottom, 12)

            Divider()

            ScrollView {
                Text(document.body)
                    .font(.callout)
                    .textSelection(.enabled)
                    .frame(maxWidth: .infinity, alignment: .topLeading)
                    .padding(20)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
            .clipped()

            Divider()
            VStack(spacing: 8) {
                Link("View on GitHub", destination: Brand.repositoryURL)
                Text(Brand.trademarkNotice)
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                    .multilineTextAlignment(.center)
            }
            .padding()
        }
        .frame(width: 680, height: 560)
    }
}

enum LegalDocument: String, CaseIterable, Identifiable {
    case license
    case notices
    case privacy

    var id: String { rawValue }

    var title: String {
        switch self {
        case .license: "MIT License"
        case .notices: "Third-Party Notices"
        case .privacy: "Privacy"
        }
    }

    var body: String {
        switch self {
        case .license:
            LegalDocuments.text(named: "LICENSE")
        case .notices:
            LegalDocuments.text(named: "THIRD_PARTY_NOTICES")
                + "\n\n"
                + LegalDocuments.text(named: "MIT-upstream")
        case .privacy:
            LegalDocuments.text(named: "PRIVACY")
        }
    }
}

/// Shipped copies live in Contents/Resources (Bundle.main). A debug `swift run`
/// keeps them in the Swift package resource bundle. The release app does not
/// touch that bundle: its lookup aborts when the bundle was not copied beside
/// the executable.
enum LegalDocuments {
    static func text(named name: String) -> String {
        if let text = load(from: .main, name: name) {
            return text
        }
        #if DEBUG
        if let text = load(from: .module, name: name) {
            return text
        }
        #endif
        return "\(name) is not in this copy of VMBridge."
    }

    private static func load(from bundle: Bundle, name: String) -> String? {
        let url = bundle.url(forResource: name, withExtension: "txt")
            ?? bundle.url(forResource: name, withExtension: nil)
        guard let url, let text = try? String(contentsOf: url, encoding: .utf8) else {
            return nil
        }
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : text
    }
}
