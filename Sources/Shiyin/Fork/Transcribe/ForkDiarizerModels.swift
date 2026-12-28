import CoreML
import FluidAudio
import Foundation
import os

/// 說話者辨識的模型：所有入口共用一次準備，缺檔、壞掉的只換那一個（requirements F30、fork design §F30）。
/// 下載交給 FluidAudio 的 `ModelHub.download`；檢查、換上、載入自己做，因為 FluidAudio 的 `load`、`prepareModels`、`downloadIfNeeded`
/// 不檢查缺檔（CoreML 會讓 app 當掉），載入失敗時還會刪掉整個資料夾
enum ForkDiarizerModels {
    /// 短句再確認（上游 R34）用的模型；欄位名稱跟 FluidAudio 的 `DiarizerModels` 一樣，接點只換一行
    struct Recheck: @unchecked Sendable {
        let embeddingModel: MLModel
    }

    enum Failure: LocalizedError {
        case download(String)
        case incomplete
        case cannotSwap(names: [String], folder: String)

        var errorDescription: String? {
            switch self {
            case .download(let reason): String(localized: "說話者辨識的模型下載不了：\(reason)")
            case .incomplete: String(localized: "說話者辨識的模型下載後還是不完整，請稍後再試一次")
            case .cannotSwap(let names, let folder):
                String(localized: "說話者辨識的模型有壞掉的，這個磁碟的格式又不能安全地換掉它。請打開「\(folder)」，只移走裡面的 \(names.joined(separator: String(localized: "、")))，資料夾和連結都留著，再下載一次")
            }
        }
    }

    private static let log = Logger(subsystem: "com.weiwei.shiyin", category: "transcribe")
    private static let diarizerFlight = ForkSingleFlight<OfflineDiarizerModels>()
    private static let recheckFlight = ForkSingleFlight<Recheck>()

    private typealias Names = ModelNames.OfflineDiarizer
    private static let diarizerItems = [Names.segmentationFile, Names.fbankFile, Names.embeddingFile, Names.pldaRhoFile, Names.pldaParameters]
    private static let recheckItem = ModelNames.Diarizer.embeddingFile
    private static var folder: URL { SpeakerRecheck.modelsDirectory }

    /// `Repo.diarizer.revision` 這一版的檔（FluidAudio 0.17.7）。更新 FluidAudio 換了版本要一起改（fork design §F30.7），check.sh #30 會核對
    private static let bundle = ForkModelBundle(sha256: [
        "Segmentation.mlmodelc/analytics/coremldata.bin": "64265f8e7ad41a5f68d630c15288c2499cca5892ad49e20096819cdeac004cdb",
        "Segmentation.mlmodelc/coremldata.bin": "ea51481b8bd3e496ad3cf16f066ddaa37f20e8772eaac76b3393c28de20e06bc",
        "Segmentation.mlmodelc/model.mil": "d37e4ce30b406a6b34f765f769b9baed3178cc0c2b2e299c641daa43a052dd3f",
        "Segmentation.mlmodelc/weights/weight.bin": "c3189a64946c75bc24fcb98afe89ad78c52bdbadfdf65e857fb1b81e2cc9fbb2",
        "FBank.mlmodelc/analytics/coremldata.bin": "0e8bd3a8b82ac123580989f490e4d9245127c535857630b543311268accc3f0a",
        "FBank.mlmodelc/coremldata.bin": "57ac436bb0671cbb5527a339134d695f752eb77f7a18966b93c6835335595759",
        "FBank.mlmodelc/model.mil": "27aaeb21569e81bdbe2eef87789f50a37cfea800039bd134448a9417de2f30ed",
        "FBank.mlmodelc/weights/weight.bin": "9e83fdd3ea78064b078069e4d9141603c61c47a27fd19e7e3142ff7476f8db36",
        "Embedding.mlmodelc/analytics/coremldata.bin": "8d6706436639b53830b4dbe8aaf9c9a843f7f582d63e16f3cb8bb7c6ccd58682",
        "Embedding.mlmodelc/coremldata.bin": "4a705bac27d151d9642f37609296042a15602a42253039e0921dc9e75da7e004",
        "Embedding.mlmodelc/model.mil": "22fa958aef72a561c21f874a07cbdcd30fdf40ee961c0bc2fb67c119273b46d3",
        "Embedding.mlmodelc/weights/weight.bin": "99356b2985b8d43880a657024d941d450b38820451ccff903f76ed4e52d1868b",
        "PldaRho.mlmodelc/analytics/coremldata.bin": "8940ea6044dbcbefa22da8cc41e0b485e1fb5ed89aecaf37c6e0c483a97ddcd7",
        "PldaRho.mlmodelc/coremldata.bin": "4d9741477f721c79b09fcdfe455110c4b7d4272e2de3496bf1729d966d3ee418",
        "PldaRho.mlmodelc/model.mil": "83aee2e5310d19b5f202aea97d07a0e12102556d1b32ef3ed08b36f7f9725041",
        "PldaRho.mlmodelc/weights/weight.bin": "80f7d229202636d372428c90596f11a91545f07da77259f07153aaf225914a36",
        "wespeaker_v2.mlmodelc/analytics/coremldata.bin": "d2b1fcde6121aea3ff0e14c1dc50d09dacb0314a2e89156353c31804230a422f",
        "wespeaker_v2.mlmodelc/coremldata.bin": "6feb2472a71fa9d8a84020c85206138a4f6261c565c9884bf518d59dd5838da7",
        "wespeaker_v2.mlmodelc/model.mil": "2850f775d6ba659f01f616fed77ce6a45a25de3eb7e4bf3a4b07b658be4e13dd",
        "wespeaker_v2.mlmodelc/weights/weight.bin": "34004f6798d35cad7071e2fdc67e63faaa782f53697e1cb49bcb452cf81ae151",
        "plda-parameters.json": "38ee28d4269c076cef254ee760bbd811f0738a92e0f01f9699ad372828c5de8f",
    ])

    /// 設定頁、環境檢查用：兩組的檔都在，而且核對過是這一版（不重算內容）
    static var isInstalled: Bool { revisionMatches && (diarizerItems + [recheckItem]).allSatisfy { bundle.hasFiles($0, in: folder) } }

    /// 說話者辨識的模型。沒有就下載；已經有人在準備就一起等
    static func diarizer() async throws -> OfflineDiarizerModels {
        try await diarizerFlight.value {
            let started = Date()
            try await ensure(diarizerItems)
            let models = OfflineDiarizerModels(
                segmentationModel: try model(Names.segmentationFile, in: folder),
                fbankModel: try model(Names.fbankFile, in: folder),
                embeddingModel: try model(Names.embeddingFile, in: folder),
                pldaRhoModel: try model(Names.pldaRhoFile, in: folder),
                pldaPsi: try pldaPsi(in: folder),
                compilationDuration: Date().timeIntervalSince(started))
            log.info("diarizer models ready in \(Date().timeIntervalSince(started), format: .fixed(precision: 1), privacy: .public)s")
            return models
        }
    }

    /// 短句再確認的聲紋模型。先等 `diarizer()` 成功：同一個資料夾不能同時有兩個下載
    static func recheck() async throws -> Recheck {
        try await recheckFlight.value {
            _ = try await diarizer()
            try await ensure([recheckItem])
            let models = Recheck(embeddingModel: try model(recheckItem, in: folder))
            // 兩組都核對過了才寫版本標記
            if !revisionMatches { try? Data((Repo.diarizer.revision + "\n").utf8).write(to: marker, options: .atomic) }
            return models
        }
    }

    /// 引導、設定頁的「下載」：兩組都要好才算裝好；少一組就丟錯誤，按了可以再試。
    /// 不經過 `Diarizer.prepare()`：它先試一次短句再確認、失敗不說，再試就連續等兩輪
    static func prepareAll() async throws {
        _ = try await recheck()
    }

    // MARK: 檔案

    /// 跟 FluidAudio 的標記同樣的檔名、格式（退回舊版的 app 也看得懂）。只給 `isInstalled` 看，載入前一律核對內容
    private static var marker: URL { folder.appendingPathComponent(".fluidaudio-revision") }
    private static var revisionMatches: Bool {
        (try? String(contentsOf: marker, encoding: .utf8))?.trimmingCharacters(in: .whitespacesAndNewlines) == Repo.diarizer.revision
    }

    /// 內容都對就不連網路；不對的那幾個下載、驗證好才換上
    private static func ensure(_ items: [String]) async throws {
        let bad = items.filter { !bundle.isIntact($0, in: folder) }
        guard !bad.isEmpty else { return }
        log.info("diarizer models: replacing \(bad.joined(separator: ", "), privacy: .public)")
        // 下載器一定會要說話者辨識的那一組，好的都要先放過去才不會重新下載
        let good = (diarizerItems + [recheckItem]).filter { !bad.contains($0) && bundle.isIntact($0, in: folder) }
        do {
            try await bundle.replace(bad, keeping: good, in: folder, download: { staging in
                log.info("diarizer models: staging \(staging.lastPathComponent, privacy: .public)")   // check.sh #30 靠這一行找暫存資料夾
                try await download(items, to: staging)
            }, load: tryLoading)
        } catch {
            // 路徑可能帶使用者名稱，log 只公開種類和模型的檔名（F31.9）
            switch error {
            case let e as ForkModelBundle.Damaged:
                log.error("diarizer models: not replaced: Damaged \(e.name, privacy: .public)")
                throw Failure.incomplete
            case let e as ForkModelBundle.CannotSwap:
                log.error("diarizer models: not replaced: CannotSwap \(e.names.joined(separator: ", "), privacy: .public)")
                throw Failure.cannotSwap(names: e.names, folder: e.folder)
            default:
                log.error("diarizer models: not replaced: \(error.logSummary, privacy: .public) \(String(describing: error), privacy: .private)")
                throw error
            }
        }
    }

    /// FluidAudio 跳過已經有的檔，只抓缺的
    private static func download(_ items: [String], to staging: URL) async throws {
        do {
            try await ModelHub.download(.diarizer, to: staging, variant: "offline", additionalModelNames: Set(items))
        } catch {
            throw Failure.download(error.localizedDescription.trimmingCharacters(in: CharacterSet(charactersIn: "。. ")))   // l10n-skip
        }
    }

    // MARK: 載入

    /// 換上之前試一次
    private static func tryLoading(_ name: String, in folder: URL) throws {
        if name == Names.pldaParameters { _ = try pldaPsi(in: folder) } else { _ = try model(name, in: folder) }
    }

    /// 跟 FluidAudio 的 `ModelHub.loadModels` 同樣的設定；FBank 在 CPU 最快
    private static func model(_ name: String, in folder: URL) throws -> MLModel {
        let configuration = MLModelConfiguration()
        configuration.computeUnits = name == Names.fbankFile ? .cpuOnly : .all
        configuration.allowLowPrecisionAccumulationOnGPU = true
        return try MLModel(contentsOf: folder.appendingPathComponent(name), configuration: configuration)
    }

    /// `plda-parameters.json` 裡的 psi（base64 的 128 個 Float32），分群用。個數不對時 FluidAudio 會默默改用全部是 1 的值，所以在這裡擋
    private static func pldaPsi(in folder: URL) throws -> [Double] {
        struct File: Decodable {
            struct Tensor: Decodable { let data_base64: String }
            let tensors: [String: Tensor]
        }
        let file = try JSONDecoder().decode(File.self, from: Data(contentsOf: folder.appendingPathComponent(Names.pldaParameters)))
        let data = file.tensors["psi"].flatMap { Data(base64Encoded: $0.data_base64, options: .ignoreUnknownCharacters) } ?? Data()
        guard data.count == 512 else { throw CocoaError(.fileReadCorruptFile) }
        let psi = data.withUnsafeBytes { bytes in
            (0..<128).map { Double(bytes.loadUnaligned(fromByteOffset: $0 * 4, as: Float.self)) }
        }
        guard psi.allSatisfy(\.isFinite) else { throw CocoaError(.fileReadCorruptFile) }
        return psi
    }
}
