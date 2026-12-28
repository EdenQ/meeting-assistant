import AppKit
import Foundation

/// 分享視窗開著的會議（design §99.4）。這個檔由 fork 接管（F28，fork design §F28.4）：只留「用 email 寄出」
struct ShareTarget: Identifiable, Equatable {
    var meetingId: Int64
    var id: Int64 { meetingId }
}

// MARK: 用 email 寄出（R125.11、design §99.4、D225）

/// 附件的種類：會議紀錄 PDF、Word，整場會議 .shiyin
enum EmailAttachment: String, CaseIterable, Identifiable {
    case pdf, docx, shiyin
    var id: String { rawValue }
    var needsNotes: Bool { self != .shiyin }

    /// 上次勾的（AppSettings.emailShareItems），沒存過是只有 PDF
    static var saved: Set<EmailAttachment> {
        get {
            guard let raw = UserDefaults.standard.stringArray(forKey: AppSettings.emailShareItems) else { return [.pdf] }
            return Set(raw.compactMap(EmailAttachment.init(rawValue:)))
        }
        set { UserDefaults.standard.set(allCases.filter(newValue.contains).map(\.rawValue), forKey: AppSettings.emailShareItems) }
    }
}

/// 郵件的主旨、內文（跟著介面語言；Windows 的 EmailDraft 一樣的字）
enum EmailDraft {
    static let siteURL = "https://shiyin.weibuilds.com"   // l10n-skip

    static func subject(_ meeting: Meeting) -> String { meeting.displayTitle }

    static func body(_ meeting: Meeting, package: Bool) -> String {
        var text = String(localized: "附件是「\(meeting.displayTitle)」（\(meeting.meetingDate)）的會議紀錄。")
        if package {
            text += "\n\n" + String(localized: ".shiyin 用拾音打開可以匯入整場會議（逐字稿、錄音、說話者）。還沒有拾音：\(siteURL)")
        }
        return text
    }

    /// 附件太大的提醒（很多信箱收不了超過 20 MB 的信）
    static let warnBytes: Int64 = 20 * 1_000_000
}

extension AppModel {
    /// 正在做另一場的附件時不開始（先說，不要等使用者選完才沒反應）
    private func shareIsBusy() -> Bool {
        guard shareBusy else { return false }
        errorMessage = String(localized: "正在傳另一場會議，等它完成再試一次")
        return true
    }

    /// 做附件：tmp/email-<uuid>/ 裡用匯出的檔名；會議紀錄 PDF、Word、封包都同匯出
    func emailAttachments(_ meetingId: Int64, items: Set<EmailAttachment>, progress: (@Sendable (Double) -> Void)? = nil) async throws -> [URL] {
        guard let meeting = try db.meeting(meetingId) else { throw ExportError.meetingGone }
        let dir = Paths.tmpDir.appendingPathComponent("email-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let ordered = EmailAttachment.allCases.filter(items.contains)
        var files: [URL] = []
        for (index, item) in ordered.enumerated() {
            let (exportItem, format): (ExportItem, String) = switch item {
            case .pdf: (.notes, "pdf")
            case .docx: (.notes, "docx")
            case .shiyin: (.package, "shiyin")
            }
            let url = dir.appendingPathComponent(suggestedFilename(exportItem, format: format, meeting: meeting))
            let base = Double(index) / Double(ordered.count), span = 1 / Double(ordered.count)
            try await export(exportItem, format: format, times: true, speakers: true, meetingId: meetingId, to: url) { value in progress?(base + span * value) }
            files.append(url)
        }
        progress?(1)
        return files
    }

    /// 「寫 email…」：做附件、太大先問，打開郵件 app 的新郵件；回傳有沒有打開（取消、失敗是 false）
    @discardableResult
    func emailShare(_ meetingId: Int64, items: Set<EmailAttachment>) async -> Bool {
        guard !shareIsBusy(), !items.isEmpty, let meeting = try? db.meeting(meetingId) else { return false }
        shareBusy = true
        shareProgress = 0
        defer { shareBusy = false; shareProgress = nil }
        let files: [URL]
        do {
            files = try await emailAttachments(meetingId, items: items) { [weak self] value in Task { @MainActor in self?.shareProgress = value } }
        } catch is CancellationError {
            return false
        } catch {
            errorMessage = error.localizedDescription
            return false
        }
        // 做附件時關掉了分享視窗（取消、✕、Esc）：不問、不開郵件 app
        if Task.isCancelled { return false }
        let bytes = files.reduce(Int64(0)) { $0 + (((try? FileManager.default.attributesOfItem(atPath: $1.path))?[.size] as? NSNumber)?.int64Value ?? 0) }
        if bytes > EmailDraft.warnBytes {
            let alert = NSAlert()
            alert.messageText = String(localized: "附件有 \(ByteCountFormatter.string(fromByteCount: bytes, countStyle: .file))，很多信箱收不了超過 20 MB 的信")
            alert.informativeText = String(localized: "可以不附 .shiyin（錄音在裡面）。")
            alert.addButton(withTitle: String(localized: "照樣寫 email"))
            alert.addButton(withTitle: String(localized: "取消"))
            guard alert.runModal() == .alertFirstButtonReturn else { return false }
        }
        let body = EmailDraft.body(meeting, package: items.contains(.shiyin))
        let payload: [Any] = [body] + files
        if let service = NSSharingService(named: .composeEmail), service.canPerform(withItems: payload) {
            service.subject = EmailDraft.subject(meeting)
            service.perform(withItems: payload)
        } else {
            NSWorkspace.shared.activateFileViewerSelecting(files)
            noticeMessage = String(localized: "找不到郵件 app，附件在這個資料夾，可以拖進郵件裡")
        }
        return true
    }
}
