#if DEBUG
import AppKit

/// fork 的 DEBUG 指令（fork design §F0.1：新的一律 `ma` 開頭，4.x 就有的照舊）。上游 DebugControl 的 switch 之前先交給 `intercept`
/// （`// MA-FORK(F0)`，§F0.7）；`state` 的輸出在上游的 `return out` 前由 `augmentState` 補上 fork 的欄位
@MainActor
enum ForkDebug {
    /// fork 的頂層 DEBUG 指令（fork design §F0.7）。isolation-check 核對：等於 manifest 的 debugCommands（單字的）、
    /// 等於各 *Debug.swift 頂層 switch 的名稱，跟上游 DebugControl 的 case 只在 `shadowed` 重疊
    static let commands: Set<String> = [
        "windowshot", "mawindowshot",                                          // F0
        "tagspeaker", "tagui", "addparticipant", "applytags", "speakertags",  // F2
        "copysection", "topicsegments", "topicscroll", "topiccollapse",       // F4
        "mabackup",                                                            // F10
        "maisland",                                                            // F11
        "mavoice",                                                             // F12
        "malearn",                                                             // F16
        "maimport",                                                            // F17
        "maaudio",                                                             // F18
        "masubprocess",                                                        // F19
        "maquiet",                                                             // F20
        "mareviewqueue",                                                       // F21
        "matapidle",                                                           // F22
        "maoutput",                                                            // F24
        "mastartmic",                                                          // F25
        "maopenurl",                                                           // F28
        "macheckupdate",                                                       // F32
    ]

    /// 跟上游同名、fork 要蓋過的指令：
    /// `windowshot <輸出.png> [main|popover]` 是 4.x 的 fork 寫法，上游 5.0 另有 `windowshot <視窗 id> <輸出.png>`；
    /// 5.0.1 的 fork 那一段排在上游的前面，所以一直是 fork 的寫法（測試腳本照這個用）。不改名（fork design §F0.1 第 6 點）
    static let shadowed: Set<String> = ["windowshot"]

    /// 上游 DebugControl 的 switch 之前先問這裡（`// MA-FORK(F0)`，fork design §F0.7）：fork 的指令在這裡做完、回 true；
    /// 其他回 false，照上游原樣（不認得的由上游記「unknown」）。F3 的 `hotkey mute` 在 5.5.1 拿掉（DF18）
    static func intercept(_ args: [String], model: AppModel) -> Bool {
        guard let name = args.first else { return false }
        guard commands.contains(name) else { return false }
        return handle(args, model: model)
    }

    static func handle(_ args: [String], model: AppModel) -> Bool {
        guard !args.isEmpty else { return false }
        return general(args, model: model) || speakerTags(args, model: model) || notes(args, model: model) || backup(args, model: model) || island(args, model: model) || voiceprints(args, model: model) || voiceLearn(args, model: model) || importGuard(args, model: model) || micDownmix(args, model: model) || subprocess(args, model: model) || quietRecording(args, model: model) || reviewQueue(args, model: model) || tapIdle(args, model: model) || outputRestart(args, model: model) || startMicPaused(args, model: model)
    }

    static func augmentState(_ out: inout [String: Any], model: AppModel) {
        speakerTagsState(&out, model: model)
        notesState(&out, model: model)
        backupState(&out, model: model)
    }

    private static func general(_ args: [String], model: AppModel) -> Bool {
        switch args[0] {
        case "windowshot":   // windowshot <輸出.png> [main|popover]：app 自己把視窗畫成圖片，不需要螢幕錄製權限（4.x 就有的名字）
            let popover = args.count > 2 && args[2] == "popover"
            let window = NSApp.windows.last { $0.isVisible && (popover ? $0.className.contains("Popover") : $0.identifier?.rawValue == "main") }
            if let view = window?.contentView?.superview ?? window?.contentView, let rep = picture(of: view) {
                try? rep.representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: args[1]))
            }
        case "mawindowshot":   // mawindowshot <輸出.png> <island|sheet|視窗的 identifier、標題或類別名稱的一部分>：app 自己把那個視窗畫成圖片
            // （錄音島 R81 看 F3.7 的靜音顯示、設定的預覽看 F3 的開關）；不需要螢幕錄製權限
            guard args.count > 2 else { return true }
            let key = args[2]
            let window = NSApp.windows.first { w in
                w.isVisible && (key == "island" ? w is IslandPanel : key == "sheet" ? w.sheetParent != nil
                    : (w.identifier?.rawValue ?? "").contains(key) || w.title.contains(key) || w.className.contains(key))
            }
            guard let view = window?.contentView, let rep = picture(of: view) else { return true }
            try? rep.representation(using: .png, properties: [:])?.write(to: URL(fileURLWithPath: args[1]))
        case "maopenurl":   // maopenurl <網址>：對自己送系統打開網址用的 Apple Event，走 AppDelegate.application(_:open:)，跟真的點連結一樣（fork design §F28.8）
            guard args.count > 1 else { return true }
            ForkDebugLinks.open(args[1])
        case "macheckupdate":   // 按下選單列「檢查更新…」那一項（checkupdate 只叫 Updater.check，沒有對話框）
            let title = String(localized: "檢查更新…")
            for menu in (NSApp.mainMenu?.items ?? []).compactMap(\.submenu) {
                menu.update()
                if let index = menu.items.firstIndex(where: { $0.title == title }) { menu.performActionForItem(at: index); return true }
            }
            log.error("macheckupdate: no such menu item")
        default:
            return false
        }
        return true
    }

    /// app 自己把元件畫成圖。側欄的清單（NSTableView）底下是毛玻璃材質，整個視窗一起畫時那一塊是空的：
    /// 有這種清單時先鋪視窗的底色，再把看得到的每一列另外畫上去（選到的那一列只少了底色，字都在）
    private static func picture(of view: NSView) -> NSBitmapImageRep? {
        guard let whole = view.bitmapImageRepForCachingDisplay(in: view.bounds) else { return nil }
        view.cacheDisplay(in: view.bounds, to: whole)
        func tables(_ v: NSView) -> [NSTableView] { v.isHidden ? [] : ((v as? NSTableView).map { [$0] } ?? []) + v.subviews.flatMap(tables) }
        let lists = tables(view).filter { !$0.visibleRect.isEmpty && $0.enclosingScrollView?.drawsBackground != true }
        guard !lists.isEmpty,
              let output = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: whole.pixelsWide, pixelsHigh: whole.pixelsHigh, bitsPerSample: 8,
                                            samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)
        else { return whole }
        output.size = view.bounds.size
        NSGraphicsContext.saveGraphicsState()
        defer { NSGraphicsContext.restoreGraphicsState() }
        NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: output)
        view.effectiveAppearance.performAsCurrentDrawingAppearance {
            NSColor.windowBackgroundColor.setFill()
            NSRect(origin: .zero, size: view.bounds.size).fill()
        }
        whole.draw(in: NSRect(origin: .zero, size: view.bounds.size), from: .zero, operation: .sourceOver, fraction: 1, respectFlipped: false, hints: nil)
        for list in lists {
            let rows = list.rows(in: list.visibleRect)
            for index in rows.lowerBound..<rows.upperBound {
                for cell in list.rowView(atRow: index, makeIfNecessary: false)?.subviews ?? [] where !(cell is NSVisualEffectView) && !cell.isHidden {
                    guard let rep = cell.bitmapImageRepForCachingDisplay(in: cell.bounds) else { continue }
                    cell.cacheDisplay(in: cell.bounds, to: rep)
                    var frame = cell.convert(cell.bounds, to: view)
                    if view.isFlipped { frame.origin.y = view.bounds.height - frame.maxY }   // 圖的原點在左下
                    rep.draw(in: frame, from: .zero, operation: .sourceOver, fraction: 1, respectFlipped: false, hints: nil)
                }
            }
        }
        return output
    }

    /// 同上游 DebugControl 的 write（那份是 private）
    static func write(_ object: [String: Any], to path: String) {
        // 寫不進 JSON 的值（無限大、NaN）JSONSerialization 會丟 Objective-C 例外、整個 app 當掉：先檢查，寫不進去就不寫
        guard JSONSerialization.isValidJSONObject(object),
              let data = try? JSONSerialization.data(withJSONObject: object, options: [.prettyPrinted, .sortedKeys]) else { return }
        try? data.write(to: URL(fileURLWithPath: path))
    }
}
#endif

/// `-debugQuietPrompts YES`（DEBUG 版）：驗證時不要跳出系統的通知詢問、通知（fork design §F0.1），內容照樣記在 recent。
/// 上游 Notifier.post 的接點；正式版一律 false
enum ForkDebugPrompts {
    static var quiet: Bool {
        #if DEBUG
        UserDefaults.standard.bool(forKey: "debugQuietPrompts")
        #else
        false
        #endif
    }
}
