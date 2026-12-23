import CoreML
import FluidAudio
import Foundation
import os

/// 說話者辨識的模型：所有入口共用一次準備，缺檔的只補那一個（requirements F30、fork design §F30）。
/// 下載交給 FluidAudio 的 `ModelHub.download`；檢查、載入自己做，因為 FluidAudio 的 `load`、`prepareModels`、`downloadIfNeeded`
/// 不檢查缺檔（CoreML 會讓 app 當掉），載入失敗時還會刪掉整個資料夾
enum ForkDiarizerModels {
    /// 短句再確認（上游 R34）用的模型；欄位名稱跟 FluidAudio 的 `DiarizerModels` 一樣，接點只換一行
    struct Recheck: @unchecked Sendable {
        let embeddingModel: MLModel
    }

    enum Failure: LocalizedError {
        case download(String)
        case incomplete

        var errorDescription: String? {
            switch self {
            case .download(let reason): String(localized: "說話者辨識的模型下載不了：\(reason)")
            case .incomplete: String(localized: "說話者辨識的模型下載後還是缺檔，請稍後再試一次")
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

    /// 兩組模型都完整，而且是這一版 FluidAudio 要的版本
    static var isInstalled: Bool { missing(diarizerItems + [recheckItem]).isEmpty }

    /// 說話者辨識的模型。沒有就下載；已經有人在準備就一起等
    static func diarizer() async throws -> OfflineDiarizerModels {
        try await diarizerFlight.value {
            let started = Date()
            try await ensure(diarizerItems)
            let models = OfflineDiarizerModels(
                segmentationModel: try await loaded(Names.segmentationFile) { try model($0, .all) },
                fbankModel: try await loaded(Names.fbankFile) { try model($0, .cpuOnly) },   // FluidAudio：FBank 在 CPU 最快
                embeddingModel: try await loaded(Names.embeddingFile) { try model($0, .all) },
                pldaRhoModel: try await loaded(Names.pldaRhoFile) { try model($0, .all) },
                pldaPsi: try await loaded(Names.pldaParameters, pldaPsi),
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
            return Recheck(embeddingModel: try await loaded(recheckItem) { try model($0, .all) })
        }
    }

    /// 引導、設定頁的「下載」：兩組都要好才算裝好；少一組就丟錯誤，按了可以再試
    static func prepareAll() async throws {
        _ = try await Diarizer.prepare()
        _ = try await SpeakerRecheck.prepare()
    }

    // MARK: 檔案

    /// FluidAudio 在下載**之前**就寫好的版本標記：只說明是哪一版，不表示檔案都在
    private static var revisionMatches: Bool {
        let marker = try? String(contentsOf: folder.appendingPathComponent(".fluidaudio-revision"), encoding: .utf8)
        return marker?.trimmingCharacters(in: .whitespacesAndNewlines) == Repo.diarizer.revision
    }

    private static func missing(_ items: [String]) -> [String] {
        revisionMatches ? ForkModelBundle.incomplete(items, in: folder) : items
    }

    /// 都完整就不連網路；不完整的只刪那一個再下載
    private static func ensure(_ items: [String]) async throws {
        let wanted = missing(items)
        guard !wanted.isEmpty else { return }
        // 標記不對（舊版留下的）不先刪：下載時 FluidAudio 會逐檔核對、只換不對的
        let removed = revisionMatches ? try ForkModelBundle.removeIncomplete(items, in: folder) : []
        log.info("diarizer models: downloading \(wanted.joined(separator: ", "), privacy: .public), removed \(removed.count, privacy: .public) incomplete")
        try await download(items)
    }

    /// FluidAudio 跳過已經有的檔，只抓缺的
    private static func download(_ items: [String]) async throws {
        do {
            try await ModelHub.download(.diarizer, to: folder.deletingLastPathComponent(), variant: "offline", additionalModelNames: Set(items))
        } catch {
            log.error("diarizer models: download failed: \(error.localizedDescription, privacy: .public)")
            throw Failure.download(error.localizedDescription.trimmingCharacters(in: CharacterSet(charactersIn: "。. ")))   // l10n-skip
        }
        guard missing(items).isEmpty else { throw Failure.incomplete }
    }

    // MARK: 載入

    /// 檔案齊全卻讀不起來（內容壞了）：移開、重新下載、再讀一次；下載不了就放回去，說下載不了
    private static func loaded<T>(_ name: String, _ read: (URL) throws -> T) async throws -> T {
        let item = folder.appendingPathComponent(name)
        do {
            return try read(item)
        } catch {
            log.error("diarizer models: cannot load \(name, privacy: .public): \(error.localizedDescription, privacy: .public)")
            let fm = FileManager.default
            let temp = try Paths.makeTempDirectory()
            defer { try? fm.removeItem(at: temp) }
            let aside = temp.appendingPathComponent(name)
            try fm.moveItem(at: item, to: aside)
            do {
                try await download([name])
            } catch let failure {
                try? fm.removeItem(at: item)
                try fm.moveItem(at: aside, to: item)
                log.error("diarizer models: put \(name, privacy: .public) back: \(failure.localizedDescription, privacy: .public)")
                throw failure
            }
            return try read(item)
        }
    }

    /// 跟 FluidAudio 的 `ModelHub.loadModels` 同樣的設定
    private static func model(_ url: URL, _ units: MLComputeUnits) throws -> MLModel {
        let configuration = MLModelConfiguration()
        configuration.computeUnits = units
        configuration.allowLowPrecisionAccumulationOnGPU = true
        return try MLModel(contentsOf: url, configuration: configuration)
    }

    /// `plda-parameters.json` 裡的 psi（base64 的 Float32），分群用
    private static func pldaPsi(_ url: URL) throws -> [Double] {
        struct File: Decodable {
            struct Tensor: Decodable { let data_base64: String }
            let tensors: [String: Tensor]
        }
        let file = try JSONDecoder().decode(File.self, from: Data(contentsOf: url))
        guard let data = file.tensors["psi"].flatMap({ Data(base64Encoded: $0.data_base64, options: .ignoreUnknownCharacters) }),
              data.count >= 4 else { throw CocoaError(.fileReadCorruptFile) }
        return data.withUnsafeBytes { bytes in
            (0..<data.count / 4).map { Double(bytes.loadUnaligned(fromByteOffset: $0 * 4, as: Float.self)) }
        }
    }
}
