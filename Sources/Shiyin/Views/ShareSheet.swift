import SwiftUI

/// 分享視窗（R125.11、design §99.4；彈窗的樣子照 §80）：用 email 寄出。
/// 由 fork 接管（F28，fork design §F28.4）：上游透過企業伺服器分享的名單、連結、期限拿掉了，只留這一頁
struct ShareSheet: View {
    @Environment(AppModel.self) private var model
    @Environment(\.dismiss) private var dismiss
    let meetingId: Int64

    init(meetingId: Int64) { self.meetingId = meetingId }

    @State private var emailItems = EmailAttachment.saved
    /// 正在做附件（關掉視窗時一起取消）
    @State private var emailing = false
    /// 打開時算一次：有沒有會議紀錄、.shiyin 那一項的字（錄音的大小）
    @State private var hasNotes = true
    @State private var packageLabel = String(localized: "整場會議（.shiyin，對方有拾音才能匯入）")

    private var meeting: Meeting? { model.detail?.meeting.id == meetingId ? model.detail?.meeting : (try? model.db.meeting(meetingId)) }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            SheetHeader(title: String(localized: "分享「\(meeting?.displayTitle ?? "")」"))
            emailView
            if model.shareBusy, let progress = model.shareProgress {
                HStack(spacing: 10) {
                    ProgressView(value: progress).frame(maxWidth: .infinity)
                    Text("\(Int(progress * 100))%").font(.caption).monospacedDigit().foregroundStyle(.secondary)
                    Button("取消") { model.shareTask?.cancel() }.buttonStyle(.link)
                }
            }
            emailFooter
        }
        .sheetChrome()
        .frame(width: 520)
        .onDisappear { if emailing { model.shareTask?.cancel() } }
        .task {
            hasNotes = meeting?.notes?.isEmpty == false
            packageLabel = Self.packageLabel(meeting)
        }
    }

    // MARK: 用 email 寄出（R125.11）

    private func available(_ item: EmailAttachment) -> Bool { !item.needsNotes || hasNotes }
    private var chosenAttachments: Set<EmailAttachment> { emailItems.filter(available) }

    @ViewBuilder private var emailView: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("用 email 寄出").font(.callout).foregroundStyle(.secondary)
            Text("拾音做好附件、打開你的郵件 app 的新郵件，收件人自己填、自己按寄出。")
                .font(.caption).foregroundStyle(.tertiary).fixedSize(horizontal: false, vertical: true)
            ForEach(EmailAttachment.allCases) { item in
                Toggle(item == .pdf ? String(localized: "會議紀錄（PDF）") : item == .docx ? String(localized: "會議紀錄（Word）") : packageLabel, isOn: Binding(
                    get: { emailItems.contains(item) && available(item) },
                    set: { on in
                        if on { emailItems.insert(item) } else { emailItems.remove(item) }
                        EmailAttachment.saved = emailItems
                    }))
                    .toggleStyle(.checkbox).disabled(!available(item))
            }
            if !hasNotes { Text("這場還沒有會議紀錄").font(.caption).foregroundStyle(.secondary) }
        }
        Button("存成檔案或用其他方式分享…") {
            dismiss()
            model.exportInitialItem = .package
            model.openExportSheet()
        }
        .buttonStyle(.link)
    }

    private static func packageLabel(_ meeting: Meeting?) -> String {
        guard let meeting, meeting.hasAudio,
              let size = (try? FileManager.default.attributesOfItem(atPath: meeting.audioURL.path))?[.size] as? NSNumber
        else { return String(localized: "整場會議（.shiyin，對方有拾音才能匯入）") }
        return String(localized: "整場會議（.shiyin，約 \(ByteCountFormatter.string(fromByteCount: size.int64Value, countStyle: .file))，對方有拾音才能匯入）")
    }

    private func writeEmail() {
        let items = chosenAttachments
        emailing = true
        model.shareTask = Task {
            let opened = await model.emailShare(meetingId, items: items)
            emailing = false
            if opened { dismiss() }
        }
    }

    private var emailFooter: some View {
        HStack(spacing: 10) {
            Spacer()
            Button("取消") {
                if emailing { model.shareTask?.cancel() }
                dismiss()
            }
            .buttonStyle(SheetPillButtonStyle(.secondary))
            .keyboardShortcut(.cancelAction)
            Button("寫 email…") { writeEmail() }
                .buttonStyle(SheetPillButtonStyle(.primary))
                .keyboardShortcut(.defaultAction)
                .disabled(model.shareBusy || chosenAttachments.isEmpty)
        }
    }
}

/// 伺服器給的時間（ISO 8601、UTC）換成這台電腦的日期
enum ShareDate {
    static func day(_ stamp: String) -> String {
        let parser = ISO8601DateFormatter()
        parser.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        guard let date = parser.date(from: stamp) ?? ISO8601DateFormatter().date(from: stamp) else { return stamp }
        return DateText.string(date)
    }
}
