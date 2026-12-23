import Foundation

/// CoreML 模型的檔案齊不齊（fork design §F30.2）。缺 `model.mil` 時 CoreML 不丟錯誤、直接讓 app 當掉，所以載入前一定要先看。
/// 只用 Foundation，check.sh #30 單獨編譯測試
enum ForkModelBundle {
    /// 載入要用到的檔。`metadata.json`、`analytics/` 用不到，FluidAudio 又排在 `model.mil` 前面下載，不列
    static let parts = ["coremldata.bin", "model.mil", "weights/weight.bin"]

    /// `.mlmodelc`：每個檔都在、不是空的，沒有下載到一半的 `.partial`；其他的檔：在、不是空的
    static func isComplete(_ item: URL) -> Bool {
        guard item.pathExtension == "mlmodelc" else { return hasContent(item) }
        guard parts.allSatisfy({ hasContent(item.appendingPathComponent($0)) }) else { return false }
        let files = FileManager.default.enumerator(atPath: item.path)?.compactMap { $0 as? String } ?? []
        return !files.contains { $0.hasSuffix(".partial") }
    }

    /// `items` 裡不完整的（包括整個不在的），照給的順序
    static func incomplete(_ items: [String], in folder: URL) -> [String] {
        items.filter { !isComplete(folder.appendingPathComponent($0)) }
    }

    /// 只刪不完整的那幾個，完整的不動；回傳刪了哪些
    @discardableResult
    static func removeIncomplete(_ items: [String], in folder: URL) throws -> [String] {
        let broken = incomplete(items, in: folder).filter { FileManager.default.fileExists(atPath: folder.appendingPathComponent($0).path) }
        for name in broken { try FileManager.default.removeItem(at: folder.appendingPathComponent(name)) }
        return broken
    }

    private static func hasContent(_ file: URL) -> Bool {
        var isDirectory: ObjCBool = false
        guard FileManager.default.fileExists(atPath: file.path, isDirectory: &isDirectory), !isDirectory.boolValue else { return false }
        return ((try? FileManager.default.attributesOfItem(atPath: file.path))?[.size] as? NSNumber)?.int64Value ?? 0 > 0
    }
}
