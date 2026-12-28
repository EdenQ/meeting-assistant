import CryptoKit
import Foundation
import os

/// 模型的檔案齊不齊、內容對不對，和安全地換掉壞的（fork design §F30.2）。缺 `model.mil`、或它的內容壞掉時，CoreML 不丟錯誤、
/// 直接讓 app 當掉（§F30.3 的表），所以交給 CoreML 之前一定要先過 `isIntact`。
/// 只用系統的框架，check.sh #30 單獨編譯測試
struct ForkModelBundle {
    /// 下載回來的檔缺了，或內容不對
    struct Damaged: Error { let name: String }
    /// 原處有壞掉的，磁碟又不支援對調（例如 exFAT）：不能保證換不成時原件還在，所以不換。
    /// `folder` 是解開連結後的實際位置，`names` 是裡面所有內容不對的（不只這一次要換的），使用者移走它們就能重新下載
    struct CannotSwap: Error { let names: [String]; let folder: String }

    private static let log = Logger(subsystem: "com.weiwei.shiyin", category: "transcribe")

    /// 載入要用到的檔：相對路徑（`X.mlmodelc/model.mil`、`x.json`）→ SHA-256
    let sha256: [String: String]

    /// 檔都在、不是空的；只看檔案資訊，給設定頁用
    func hasFiles(_ item: String, in folder: URL) -> Bool {
        every(item) { path, _ in
            let info = try? FileManager.default.attributesOfItem(atPath: folder.appendingPathComponent(path).path)
            return info?[.type] as? FileAttributeType == .typeRegular && (info?[.size] as? NSNumber)?.int64Value ?? 0 > 0
        }
    }

    /// 檔都在、內容也對
    func isIntact(_ item: String, in folder: URL) -> Bool {
        every(item) { path, expected in
            guard let data = try? Data(contentsOf: folder.appendingPathComponent(path), options: .mappedIfSafe) else { return false }
            return SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined() == expected
        }
    }

    private func every(_ item: String, _ ok: (String, String) -> Bool) -> Bool {
        let files = sha256.filter { $0.key == item || $0.key.hasPrefix(item + "/") }
        return !files.isEmpty && files.allSatisfy(ok)
    }

    /// 把 `folder` 裡壞的 `bad` 換成好的：在系統給的暫存資料夾備齊（好的 `good` 複製過去，`download` 補其他的），
    /// 核對內容、`load` 試著載入，全部成功才一個一個換上。在那之前原處都不動，所以中途被關掉、任何一步失敗都不會少檔。
    /// 暫存資料夾跟 `folder` 同一個磁碟、每次都是新的，結束時只刪這一個；中途被關掉留下的由系統清理
    func replace(_ bad: [String], keeping good: [String], in folder: URL,
                 download: (URL) async throws -> Void, load: (String, URL) throws -> Void) async throws {
        let fm = FileManager.default
        let parent = folder.deletingLastPathComponent()
        try fm.createDirectory(at: parent, withIntermediateDirectories: true)
        let occupied = bad.contains { fm.fileExists(atPath: folder.appendingPathComponent($0).path) }
        let place = (fm.fileExists(atPath: folder.path) ? folder : parent).resolvingSymlinksInPath()   // 使用者可能把資料夾連到別的磁碟
        if occupied, try !Self.canSwap(place) {
            let names = Set(sha256.keys.map { String($0.prefix { $0 != "/" }) }).sorted()
            throw CannotSwap(names: names.filter { fm.fileExists(atPath: folder.appendingPathComponent($0).path) && !isIntact($0, in: folder) },
                             folder: place.path)
        }
        let staging = try fm.url(for: .itemReplacementDirectory, in: .userDomainMask, appropriateFor: place, create: true)
        defer {
            do { try fm.removeItem(at: staging) } catch {
                let e = error as NSError
                Self.log.error("diarizer models: staging \(staging.lastPathComponent, privacy: .public) not removed: \(e.domain, privacy: .public) \(e.code)")
            }
        }
        let staged = staging.appendingPathComponent(folder.lastPathComponent, isDirectory: true)
        try fm.createDirectory(at: staged, withIntermediateDirectories: true)
        for name in good { try fm.copyItem(at: folder.appendingPathComponent(name), to: staged.appendingPathComponent(name)) }
        try await download(staging)
        for name in bad {
            guard isIntact(name, in: staged) else { throw Damaged(name: name) }
            try load(name, staged)
        }
        try fm.createDirectory(at: folder, withIntermediateDirectories: true)
        for name in bad { try Self.put(staged.appendingPathComponent(name), at: folder.appendingPathComponent(name)) }
    }

    private static func canSwap(_ place: URL) throws -> Bool {
        #if DEBUG
        if UserDefaults.standard.bool(forKey: "maDebugNoSwap") { return false }   // check.sh #30：當成不支援對調的磁碟
        #endif
        return try place.resourceValues(forKeys: [.volumeSupportsSwapRenamingKey]).volumeSupportsSwapRenaming != false
    }

    /// 新舊對調（`RENAME_SWAP`）是一次完成的：任何時候被中斷，原處不是舊的就是新的。失敗時原處沒變
    private static func put(_ new: URL, at place: URL) throws {
        let fm = FileManager.default
        guard fm.fileExists(atPath: place.path) else { return try fm.moveItem(at: new, to: place) }
        guard renamex_np(new.path, place.path, UInt32(RENAME_SWAP)) == 0 else { throw NSError(domain: NSPOSIXErrorDomain, code: Int(errno)) }
    }
}
