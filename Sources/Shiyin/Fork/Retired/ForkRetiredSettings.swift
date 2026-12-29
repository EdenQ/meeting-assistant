import Foundation

/// 拿掉的整理工具、轉錄引擎留在設定裡的舊值（requirements F28.6、F28.7、fork design §F28.5）。
/// 不處理的話，`enterprise` 會變成「沒選過」，整理就悄悄改用這台 Mac 上的 Claude、Codex 送出去
enum ForkRetiredSettings {
    /// 存的值換成整理工具，要換的地方都經過這裡。沒選過是 nil（呼叫的地方照舊自動找 CLI）；不認得的一律「不整理」
    static func provider(_ stored: String?) -> LLMProvider? {
        guard let stored, !stored.isEmpty else { return nil }
        if let known = LLMProvider(rawValue: stored) { return known }
        #if DEBUG
        if UserDefaults.standard.bool(forKey: "maRetiredProviderOff") { return nil }   // 失效對照：回到「沒選過」，照舊自動找 CLI（fork design §F28.8）
        #endif
        return LLMProvider.none   // 不能只寫 .none：回傳型別是 Optional，會變成 nil（自動找 CLI）
    }

    /// 「由 … 整理」的名稱：以前由公司整理的會議照舊寫「公司的模型」，其他不認得的寫原本的值
    static func notesLabel(_ by: String) -> String {
        LLMProvider(rawValue: by)?.shortLabel ?? (by == "enterprise" ? String(localized: "公司的模型") : by)
    }

    /// 啟動時要改寫的設定；nil 是不用改
    struct Change: Equatable {
        var provider: String?
        var engine: String?
    }

    /// saved 是存在磁碟上的設定，不含啟動參數
    static func change(saved: [String: Any], isDebug: Bool, bundleId: String?) -> Change {
        var change = Change()
        // 測試版不能改到使用者正式的設定（同 ForkUpdateURL）
        if isDebug && bundleId == "com.weiwei.shiyin" { return change }
        if saved[AppSettings.providerKey] as? String == "enterprise" { change.provider = LLMProvider.none.rawValue }
        if saved[AppSettings.transcriptionEngineKey] as? String == "server" {
            // 上游登入時記下的本機引擎
            let local = saved["accountLocalEngine"] as? String ?? ""
            change.engine = ["breeze", "qwen", "system"].contains(local) ? local : "breeze"
        }
        return change
    }

    /// 改了之後跟使用者說的話；沒改是 nil
    static func notice(_ change: Change) -> String? {
        var lines: [String] = []
        if change.provider != nil { lines.append(String(localized: "之前選的整理工具已經移除，先改成「不整理」。要自動整理，請到「設定 → 整理工具」選一個。")) }
        if change.engine != nil { lines.append(String(localized: "轉錄改在這台 Mac 上做。")) }
        return lines.isEmpty ? nil : lines.joined(separator: "\n\n")
    }

    /// 在 `ForkStartup.install` 呼叫，早於第一個工作。改過之後值就不是舊的了，所以只會說一次
    @MainActor
    static func install(_ model: AppModel) {
        let defaults = UserDefaults.standard
        #if DEBUG
        if defaults.bool(forKey: "maRetiredSettingsOff") { return }   // 只測 provider(_:) 那一層（fork design §F28.8）
        let isDebug = true
        #else
        let isDebug = false
        #endif
        guard let bundleId = Bundle.main.bundleIdentifier else { return }
        // 只看磁碟上的：string(forKey:) 會讀到啟動參數，拿來改寫會蓋掉使用者原本存的
        let change = change(saved: defaults.persistentDomain(forName: bundleId) ?? [:], isDebug: isDebug, bundleId: bundleId)
        if let provider = change.provider { defaults.set(provider, forKey: AppSettings.providerKey) }
        if let engine = change.engine { defaults.set(engine, forKey: AppSettings.transcriptionEngineKey) }
        guard let notice = notice(change) else { return }
        log.notice("retired settings: summarizer \(change.provider ?? "unchanged", privacy: .public), engine \(change.engine ?? "unchanged", privacy: .public)")
        model.errorMessage = notice
    }
}
