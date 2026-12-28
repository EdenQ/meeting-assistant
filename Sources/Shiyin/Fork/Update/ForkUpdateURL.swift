import Foundation
import os

/// 清掉設定「更新網址」存著的舊 repo 網址，改用 app 內建的（requirements F31.4、fork design §F31.3 第 3 點）。
/// 設定優先於內建的網址：不清掉的話，舊 repo 封存之後就再也看不到新版，畫面上卻寫「已是最新版本」
enum ForkUpdateURL {
    enum Action: Equatable {
        case keep, remove
        case replace(String)
    }

    static let old = "https://github.com/EdenQ/Shiyin/releases/latest/download/shiyin-update.json"
    private static let log = Logger(subsystem: "com.weiwei.shiyin", category: "updater")

    /// 只動正好是舊網址的；使用者自己填的其他網址都不動
    static func action(stored: String?, builtIn: String?, issues: String?, isDebug: Bool, bundleId: String?) -> Action {
        // 測試版不能改到使用者正式的設定（正式版可能還是 5.5.4，只認得舊 repo）
        if isDebug && bundleId == "com.weiwei.shiyin" { return .keep }
        guard isOld(stored), !isOld(builtIn) else { return .keep }
        if !trimmed(builtIn).isEmpty { return .remove }
        // 自己在本機建的版本沒有內建的網址，刪掉就不能更新了：從「回報問題」的網址組出同一個 repo 的
        let page = trimmed(issues), suffix = "/issues"
        guard page.hasSuffix(suffix) else { return .keep }
        let new = page.dropLast(suffix.count) + "/releases/latest/download/shiyin-update.json"
        return isOld(String(new)) ? .keep : .replace(String(new))
    }

    /// 每次啟動都看，不記「做過了」。在 `ForkStartup.install` 呼叫，早於自動檢查更新
    static func install() {
        #if DEBUG
        if UserDefaults.standard.bool(forKey: "maUpdateURLOff") { return }   // check.sh #31 的失效對照
        let isDebug = true
        #else
        let isDebug = false
        #endif
        let defaults = UserDefaults.standard
        let action = action(stored: defaults.string(forKey: Updater.urlKey),
                            builtIn: Bundle.main.object(forInfoDictionaryKey: "ShiyinUpdateURL") as? String,
                            issues: Bundle.main.object(forInfoDictionaryKey: "ShiyinIssuesURL") as? String,
                            isDebug: isDebug, bundleId: Bundle.main.bundleIdentifier)
        switch action {
        case .keep: return
        case .remove: defaults.removeObject(forKey: Updater.urlKey)
        case .replace(let new): defaults.set(new, forKey: Updater.urlKey)
        }
        log.notice("update feed: removed the old repository URL")
    }

    private static func trimmed(_ value: String?) -> String { (value ?? "").trimmingCharacters(in: .whitespacesAndNewlines) }
    private static func isOld(_ value: String?) -> Bool { trimmed(value).lowercased() == old.lowercased() }
}
