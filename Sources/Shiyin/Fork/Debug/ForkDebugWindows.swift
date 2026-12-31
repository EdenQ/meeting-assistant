#if DEBUG
import AppKit

/// `-maInvisibleWindows YES`：這個測試版的每一個視窗、對話框都全透明、滑鼠點不到（fork design §F32.4）。
/// 會跳出對話框的測試不會出現在使用者的畫面上、不會被當成真的點；視窗照樣排版，windowshot、mawindowshot 照樣畫得出來。
/// 只有 DEBUG 版、只有帶了參數才換；要早於第一個視窗（`ForkStartup.install`）
@MainActor
enum ForkDebugWindows {
    private static var installed = false
    private typealias Create = @convention(c) (UnsafeMutableRawPointer, Selector, NSRect, UInt, UInt, ObjCBool) -> UnsafeMutableRawPointer?
    private typealias SetAlpha = @convention(c) (UnsafeMutableRawPointer, Selector, CGFloat) -> Void

    static func install() {
        guard !installed, UserDefaults.standard.bool(forKey: "maInvisibleWindows") else { return }
        installed = true
        let alpha = NSSelectorFromString("setAlphaValue:"), create = NSSelectorFromString("initWithContentRect:styleMask:backing:defer:")
        guard let setter = class_getInstanceMethod(NSWindow.self, alpha), let maker = class_getInstanceMethod(NSWindow.self, create) else {
            log.error("maInvisibleWindows: no such method")
            return
        }
        // 之後誰要改透明度（出現的動畫）都改成 0
        let setAlpha = unsafeBitCast(method_getImplementation(setter), to: SetAlpha.self)
        let forced: @convention(block) (UnsafeMutableRawPointer, CGFloat) -> Void = { window, _ in setAlpha(window, alpha, 0) }
        method_setImplementation(setter, imp_implementationWithBlock(forced))
        // 每一個視窗（NSPanel、對話框也是）都從這個 init 建立；用指標傳，不動它的 retain count
        let original = unsafeBitCast(method_getImplementation(maker), to: Create.self)
        let made: @convention(block) (UnsafeMutableRawPointer, NSRect, UInt, UInt, ObjCBool) -> UnsafeMutableRawPointer? = { me, rect, style, backing, later in
            guard let pointer = original(me, create, rect, style, backing, later) else { return nil }
            MainActor.assumeIsolated { hide(Unmanaged<NSWindow>.fromOpaque(pointer).takeUnretainedValue()) }
            return pointer
        }
        method_setImplementation(maker, imp_implementationWithBlock(made))
        NSApplication.shared.windows.forEach(hide)
        log.info("maInvisibleWindows: windows are transparent")
    }

    private static func hide(_ window: NSWindow) {
        window.alphaValue = 0
        window.ignoresMouseEvents = true
    }
}
#endif
