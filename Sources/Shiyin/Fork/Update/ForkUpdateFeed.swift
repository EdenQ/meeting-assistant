import Foundation

/// 更新網址從哪裡來（requirements F32、fork design §F32）：正式版只用建置時寫進 Info.plist 的 `ShiyinUpdateURL`；
/// DEBUG 版先看設定 `updateURL`，測試更新時指到本機的伺服器（`setupdateurl`）。
/// 以前設定頁可以自己填，正式版也先看設定：填錯就再也收不到更新，所以拿掉。存著的值不讀、也不刪
enum ForkUpdateFeed {
    /// - Parameter stored: 設定裡存的。正式版不會去讀它（autoclosure 沒有被呼叫），不是讀了再丟掉
    static func url(stored: @autoclosure () -> String?, builtIn: String?) -> String {
        #if DEBUG
        let custom = trimmed(stored())
        if !custom.isEmpty { return custom }
        #endif
        return trimmed(builtIn)
    }

    private static func trimmed(_ value: String?) -> String { (value ?? "").trimmingCharacters(in: .whitespacesAndNewlines) }
}
