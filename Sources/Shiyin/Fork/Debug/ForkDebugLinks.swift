#if DEBUG
import AppKit
import os

/// 從系統真正的入口打開連結、測試時不搶到前面（fork design §F28.8）。
/// 單獨一個檔：#32C 要把它放進拿掉之前的版本，證明同一套測法在舊版真的會失敗
@MainActor
enum ForkDebugLinks {
    private static var installed = false

    /// 對自己送系統打開網址用的 Apple Event，走 AppDelegate.application(_:open:)，跟真的點連結一樣，也不會交給正式的 app
    static func open(_ url: String) {
        let event = NSAppleEventDescriptor(eventClass: AEEventClass(kInternetEventClass), eventID: AEEventID(kAEGetURL),
                                           targetDescriptor: NSAppleEventDescriptor(processIdentifier: ProcessInfo.processInfo.processIdentifier),
                                           returnID: AEReturnID(kAutoGenerateReturnID), transactionID: AETransactionID(kAnyTransactionID))
        event.setParam(NSAppleEventDescriptor(string: url), forKeyword: AEKeyword(keyDirectObject))
        do {
            _ = try event.sendEvent(options: [.noReply, .neverInteract], timeout: 5)
            log.info("maopenurl: sent")
        } catch {
            log.error("maopenurl: \(error.localizedDescription, privacy: .public)")
        }
    }

    /// `-maNoActivate YES`：NSApp.activate() 不做事，打開連結的測試不會把測試版拉到使用者面前。只有 DEBUG 版、只有帶了參數才換
    static func install() {
        guard !installed, UserDefaults.standard.bool(forKey: "maNoActivate") else { return }
        installed = true
        let plain: @convention(block) (NSApplication) -> Void = { _ in }
        let forced: @convention(block) (NSApplication, Bool) -> Void = { _, _ in }
        for (name, block) in [("activate", plain as Any), ("activateIgnoringOtherApps:", forced as Any)] {
            guard let method = class_getInstanceMethod(NSApplication.self, NSSelectorFromString(name)) else { continue }
            method_setImplementation(method, imp_implementationWithBlock(block))
        }
        log.info("maNoActivate: activation disabled")
    }
}
#endif
