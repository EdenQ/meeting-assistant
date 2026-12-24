import Foundation

/// 同一時間只做一次的準備工作（fork design §F30.2）：做好過就直接給；正在做就一起等；都沒有才開始。
/// 工作不屬於任何一個等待的人：有人取消只有他自己離開，工作照樣做完。失敗時在等的人都收到同一個錯誤，下一次呼叫重新開始。
/// 只用 Foundation，check.sh #30 單獨編譯測試
final class ForkSingleFlight<Value: Sendable>: @unchecked Sendable {
    private let lock = NSLock()
    private var done: Value?
    private var running = false
    private var next = 0
    /// 拿到號碼、還沒開始等的人。取消可能比開始等更早到
    private var arriving: Set<Int> = []
    private var waiters: [Int: CheckedContinuation<Value, any Error>] = [:]

    #if DEBUG
    /// 失效對照：每次呼叫都自己做一次（修正前的行為）
    var disabled = false
    /// 正在等的人數（測試用）
    var waiting: Int { lock.withLock { waiters.count } }
    #endif

    func value(_ make: @escaping @Sendable () async throws -> Value) async throws -> Value {
        #if DEBUG
        if disabled { return try await make() }
        #endif
        let id = lock.withLock {
            next += 1
            arriving.insert(next)
            return next
        }
        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { join(id, $0, make) }
        } onCancel: {
            leave(id)
        }
    }

    private func join(_ id: Int, _ waiter: CheckedContinuation<Value, any Error>, _ make: @escaping @Sendable () async throws -> Value) {
        lock.lock()
        guard arriving.remove(id) != nil else {   // 開始等之前就取消了
            lock.unlock()
            return waiter.resume(throwing: CancellationError())
        }
        if let done {
            lock.unlock()
            return waiter.resume(returning: done)
        }
        waiters[id] = waiter
        let start = !running
        running = true
        lock.unlock()
        guard start else { return }
        Task.detached(priority: .userInitiated) {
            do { self.finish(.success(try await make())) } catch { self.finish(.failure(error)) }
        }
    }

    private func leave(_ id: Int) {
        let waiter = lock.withLock {
            arriving.remove(id)
            return waiters.removeValue(forKey: id)
        }
        waiter?.resume(throwing: CancellationError())
    }

    private func finish(_ result: Result<Value, any Error>) {
        let all = lock.withLock {
            running = false
            if case .success(let value) = result { done = value }
            defer { waiters = [:] }
            return Array(waiters.values)
        }
        all.forEach { $0.resume(with: result) }
    }
}
