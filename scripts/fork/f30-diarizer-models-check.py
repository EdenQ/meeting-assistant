#!/usr/bin/env python3
"""說話者辨識的模型：還在下載時轉錄不當機、缺檔和壞掉的只換那一個、換不成不會少檔（requirements F30、fork design §F30.5）。check.sh #30 依序跑：

  fetch   --cache <資料夾>            測試用的模型：第一次從 Hugging Face 下載（約 36 MB）、逐檔核對大小和雜湊，之後重複用
  offline --out --cache               不開 app：swiftc 編 ForkSingleFlight.swift、ForkModelBundle.swift，核對雜湊表；--control 加失效對照
  launch-args                         開 DEBUG 版要多加的參數：不開首次使用的引導（它一打開就自己下載模型，時間不固定）
  port                                印一個沒人用的埠；DEBUG 版用 REGISTRY_URL=http://127.0.0.1:<埠> 啟動，伺服器由下面各段自己開關
  race    <SHIYIN_HOME> <shiyinctl>   下載停在一半時錄音、轉錄、取消、重試；放行後完成，每個檔只下載一次
  seed    <SHIYIN_HOME> stuck|offline|interrupt|noswap  app 關著時弄成缺檔、壞檔（stuck 另外把轉錄的工作改成「意外結束 2 次」的失敗）
  stuck   <SHIYIN_HOME> <shiyinctl>   按重試：轉錄完成、只補缺的那一個
  offline-app <SHIYIN_HOME> <shiyinctl>  連不上時重新辨識說話者明確失敗、不當機；連得上後再試成功
  interrupt <SHIYIN_HOME> <shiyinctl>  換壞掉的模型、下載停住時直接結束 app（這支自己送 SIGKILL）：原本的檔還在
  resume  <SHIYIN_HOME> <shiyinctl>   重開後原本的檔還在；換版本時下載失敗、換不上、下載的內容不對，都一個檔沒少；model.mil 是亂碼時不當掉、換好
  noswap  <SHIYIN_HOME> <shiyinctl>   app 用 -maDebugNoSwap YES 開（當成 exFAT）：說換不了、寫出位置；log 沒有路徑（F31.9）

app 內的幾段都要 --cache --port --pid --app（測試版的 .app）--out。race 加 --expect-crash 是負對照（對修正前的版本，會讓 DEBUG 版當掉，check.sh 不跑）。
exit 0 通過、1 不符、2 沒辦法跑。
"""
import argparse
import atexit
import base64
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPO = 'FluidInference/speaker-diarization-coreml'
REVISION = 'df2625ac79a7ac6b65ad868fee6d80f320da4232'   # FluidAudio 0.17.7 的 Repo.diarizer.revision
# 說話者辨識 4 個、短句再確認 1 個；pyannote_segmentation 只有修正前的版本會要
BUNDLES = ('Segmentation', 'FBank', 'Embedding', 'PldaRho', 'wespeaker_v2', 'pyannote_segmentation')
USED = BUNDLES[:5]
FILES = ('analytics/coremldata.bin', 'coremldata.bin', 'model.mil', 'weights/weight.bin')   # 載入要用到的
FOLDER = 'models/fluidaudio/speaker-diarization'
MARKER = '.fluidaudio-revision'
BAD_CORE, BAD_MIL, BAD_MIL2 = 'Embedding.mlmodelc/coremldata.bin', 'Embedding.mlmodelc/model.mil', 'wespeaker_v2.mlmodelc/model.mil'
HOLD_DIARIZER, HOLD_RECHECK = 'Embedding.mlmodelc/model.mil', 'wespeaker_v2.mlmodelc/model.mil'
MESSAGE, INCOMPLETE = '說話者辨識的模型下載不了', '說話者辨識的模型下載後還是不完整'
CANNOT = '這個磁碟的格式又不能安全地換掉它'
KEEPSAKE = FOLDER + '-new'   # 假裝是使用者放在旁邊的備份，不能動
GONE = 'DEBUG 版意外結束或無法確認身分'
PLDA, BROKEN = 'plda-parameters.json', '{"broken": true}'   # 檔案在、不是空的，內容讀不起來
EXTRA = {'config.json', 'provenance.json', 'xvector-transform.json'}   # 下載器附帶抓的小檔，app 不用、不搬到原處（§F30.2）
SPEECH = 'Good morning everyone. Let us start with the schedule for next week, and then we can talk about the budget.'
failed = []


def check(name, ok, detail=''):
    print(f'{"PASS" if ok else "FAIL"} {name}' + (f'：{detail}' if detail else ''), flush=True)
    if not ok:
        failed.append(name)
    return bool(ok)


def stop(reason, code=2):
    print(f'FAIL {reason}', flush=True)
    sys.exit(code)


def same_app(pid, app):
    """這個 pid 還是這個 app 的執行檔（同 check-lib.sh 的 owned_pid）"""
    return subprocess.run(['ps', '-o', 'comm=', '-p', str(pid)], capture_output=True, text=True).stdout.strip() == f'{app}/Contents/MacOS/Shiyin'


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# ---------------- 模型的快取 ----------------

def intact(path, item):
    if not path.is_file() or path.stat().st_size != item['size']:
        return False
    data = path.read_bytes()
    if 'lfs' in item:
        return hashlib.sha256(data).hexdigest() == item['lfs']['oid']
    return hashlib.sha1(b'blob %d\0' % len(data) + data).hexdigest() == item['oid']


def curl(url, output):   # python.org 的 Python 沒有系統的憑證，用 curl
    return subprocess.run(['/usr/bin/curl', '-fsSL', '--retry', '3', '-m', '300', '-o', str(output), url]).returncode == 0


def wanted(tree):
    files = [i for i in tree if i['type'] == 'file']
    return [i for i in files if i['path'].split('.mlmodelc/')[0] in BUNDLES and '.mlmodelc/' in i['path']
            or '/' not in i['path'] and i['path'].endswith('.json')]


def fetch(cache):
    folder = cache / REVISION
    folder.mkdir(parents=True, exist_ok=True)
    listing = folder / 'tree.json'
    if not listing.exists():
        temp = folder / 'tree.tmp'
        if not curl(f'https://huggingface.co/api/models/{REPO}/tree/{REVISION}?recursive=true', temp):
            stop('拿不到 Hugging Face 的檔案清單（第一次跑要網路）')
        temp.rename(listing)
    items = wanted(json.loads(listing.read_text()))
    bad = [i for i in items if not intact(folder / 'files' / i['path'], i)]
    if bad:
        print(f'下載測試用的模型：{len(bad)} 個檔、{sum(i["size"] for i in bad) / 1e6:.0f} MB', flush=True)
    for item in bad:
        path = folder / 'files' / item['path']
        path.parent.mkdir(parents=True, exist_ok=True)
        curl(f'https://huggingface.co/{REPO}/resolve/{REVISION}/{item["path"]}', path)
    check('測試用的模型齊全（大小、雜湊）', len(items) == 6 * 5 + 4 and all(intact(folder / 'files' / i['path'], i) for i in items),
          f'{len(items)} 個檔，這次下載 {len(bad)} 個')


# ---------------- 假的 Hugging Face ----------------

class Hub:
    """tree、resolve 兩個 API；hold 裡的檔停住，release 後才送"""

    def __init__(self, cache, port):
        self.files = cache / REVISION / 'files'
        self.items = wanted(json.loads((cache / REVISION / 'tree.json').read_text()))
        self.port, self.holds, self.asked, self.other = port, {}, [], []
        self.missing, self.junk = set(), set()   # 清單照給，檔案給 404（missing 是 None 時全部）；大小一樣的亂碼
        hub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *_):
                pass

            def send(self, body, kind, code=200):
                self.send_response(code)
                self.send_header('Content-Type', kind)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

            def do_GET(self):
                path = self.path.split('?')[0]
                tree, resolve = f'/api/models/{REPO}/tree/{REVISION}', f'/{REPO}/resolve/{REVISION}/'
                if path == tree or path.startswith(tree + '/'):
                    return self.send(json.dumps(hub.listing(path[len(tree) + 1:])).encode(), 'application/json')
                name = path[len(resolve):]
                if not path.startswith(resolve) or not any(i['path'] == name for i in hub.items):
                    hub.other.append(path)
                    return self.send(b'not found', 'text/plain', 404)
                hub.asked.append(name)
                if name in hub.holds:
                    hub.holds[name].wait(180)
                if hub.missing is None or name in hub.missing:
                    return self.send(b'not found', 'text/plain', 404)
                data = (hub.files / name).read_bytes()
                self.send(b'\1' * len(data) if name in hub.junk else data, 'application/octet-stream')

        self.handler = Handler
        self.server = None

    def listing(self, folder):
        prefix = folder + '/' if folder else ''
        out, seen = [], set()
        for i in sorted(self.items, key=lambda i: ('/' not in i['path'][len(prefix):], i['path'])):   # 資料夾在前，同 Hugging Face
            if not i['path'].startswith(prefix):
                continue
            rest = i['path'][len(prefix):]
            if '/' in rest:
                name = prefix + rest.split('/')[0]
                if name not in seen:
                    seen.add(name)
                    out.append({'type': 'directory', 'path': name, 'size': 0, 'oid': ''})
            else:
                out.append(i)
        return out

    def open(self):
        ThreadingHTTPServer.allow_reuse_address = True
        ThreadingHTTPServer.daemon_threads = True
        self.server = ThreadingHTTPServer(('127.0.0.1', self.port), self.handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def hold(self, name):
        self.holds[name] = threading.Event()

    def release(self, name):
        self.holds[name].set()


# ---------------- 離線 ----------------

HARNESS = r'''
import Foundation
struct Bad: Error {}
final class Counter: @unchecked Sendable {
    private let lock = NSLock(); private var n = 0
    @discardableResult func add() -> Int { lock.withLock { n += 1; return n } }
    var value: Int { lock.withLock { n } }
}
func until(_ what: () -> Bool) async { for _ in 0..<500 where !what() { try? await Task.sleep(nanoseconds: 10_000_000) } }
@main struct Main {
    static func main() async {
        let args = CommandLine.arguments, disabled = args.contains("--disabled")
        var out: [String: Any] = [:]
        if args[1] == "files" || args[1] == "replace" {
            let table = try! JSONDecoder().decode([String: String].self, from: Data(contentsOf: URL(fileURLWithPath: args[2])))
            let bundle = ForkModelBundle(sha256: table), folder = URL(fileURLWithPath: args[3])
            let names = Set(table.keys.map { $0.split(separator: "/")[0] }.map(String.init)).sorted()
            if args[1] == "replace" { out = await replace(bundle, names, folder, source: URL(fileURLWithPath: args[4]), what: args[5], old: args.contains("--old")) }
            else { out = ["files": names.filter { bundle.hasFiles($0, in: folder) }, "intact": names.filter { bundle.isIntact($0, in: folder) }] }
            print(String(decoding: try! JSONSerialization.data(withJSONObject: out, options: .sortedKeys), as: UTF8.self))
            return
        }
        if args[1] == "wait" { try? await Task.sleep(nanoseconds: 60_000_000_000); return }
        if args[1] == "message" {
            print(Plda.Failure.cannotSwap(names: Array(args[3...]), folder: args[2]).errorDescription ?? "")
            return
        }
        if args[1] == "psi" {
            for path in args[2...] { out[URL(fileURLWithPath: path).lastPathComponent] = (try? Plda.pldaPsi(in: URL(fileURLWithPath: path)))?.count ?? -1 }
            print(String(decoding: try! JSONSerialization.data(withJSONObject: out, options: .sortedKeys), as: UTF8.self))
            return
        }
        do {   // 同時 20 個
            let flight = ForkSingleFlight<Int>(), made = Counter()
            flight.disabled = disabled
            let all = (0..<20).map { _ in Task { try await flight.value { let n = made.add(); try await Task.sleep(nanoseconds: 300_000_000); return n } } }
            var got: Set<Int> = []
            for t in all { if let v = try? await t.value { got.insert(v) } }
            let again = try? await flight.value { made.add() }
            out["together"] = ["made": made.value, "values": got.count, "again": again ?? -1]
        }
        if !disabled {
            do {   // 第一個（開始工作的）取消：馬上離開，其他人照常
                let flight = ForkSingleFlight<Int>(), gate = Counter(), made = Counter()
                let make: @Sendable () async throws -> Int = { made.add(); while gate.value == 0 { try await Task.sleep(nanoseconds: 5_000_000) }; return 7 }
                let first = Task { try await flight.value(make) }
                await until { flight.waiting == 1 }
                let second = Task { try await flight.value(make) }
                await until { flight.waiting == 2 }
                let started = Date()
                first.cancel()
                var cancelled = false
                do { _ = try await first.value } catch is CancellationError { cancelled = true } catch {}
                let left = Date().timeIntervalSince(started)
                gate.add()
                out["cancelOne"] = ["cancelled": cancelled, "left": left, "other": (try? await second.value) ?? -1, "made": made.value]
            }
            do {   // 全部取消：工作照樣做完、留著
                let flight = ForkSingleFlight<Int>(), gate = Counter(), made = Counter(), ended = Counter()
                let make: @Sendable () async throws -> Int = { made.add(); while gate.value == 0 { try await Task.sleep(nanoseconds: 5_000_000) }; ended.add(); return 8 }
                let all = (0..<3).map { _ in Task { try await flight.value(make) } }
                await until { flight.waiting == 3 }
                all.forEach { $0.cancel() }
                for t in all { _ = try? await t.value }
                gate.add()
                await until { ended.value == 1 }
                out["cancelAll"] = ["ended": ended.value, "next": (try? await flight.value(make)) ?? -1, "made": made.value]
            }
            do {   // 呼叫之前就取消了
                let flight = ForkSingleFlight<Int>(), made = Counter()
                let t = Task { () -> Bool in
                    while !Task.isCancelled { await Task.yield() }
                    do { _ = try await flight.value { made.add() }; return false } catch is CancellationError { return true } catch { return false }
                }
                t.cancel()
                out["cancelledBefore"] = ["cancelled": await t.value, "waiting": flight.waiting]
            }
            do {   // 失敗：在等的人都收到，下一次重新開始
                let flight = ForkSingleFlight<Int>(), made = Counter()
                let make: @Sendable () async throws -> Int = { let n = made.add(); try await Task.sleep(nanoseconds: 200_000_000); if n == 1 { throw Bad() }; return n }
                let all = (0..<5).map { _ in Task { try await flight.value(make) } }
                var errors = 0
                for t in all { do { _ = try await t.value } catch is Bad { errors += 1 } catch {} }
                out["failure"] = ["errors": errors, "retry": (try? await flight.value(make)) ?? -1, "made": made.value]
            }
            do {   // 取消和完成搶著發生：每個人都要有結果，不能重複、不能漏（漏了會卡住，重複會當掉）
                var results = 0
                for i in 0..<300 {
                    let flight = ForkSingleFlight<Int>()
                    let all = (0..<4).map { _ in Task { try await flight.value { await Task.yield(); return i } } }
                    all[i % 4].cancel()
                    for t in all { _ = await t.result; results += 1 }
                }
                out["stress"] = results
            }
        }
        print(String(decoding: try! JSONSerialization.data(withJSONObject: out, options: .sortedKeys), as: UTF8.self))
    }
}

/// 換檔：download 照 FluidAudio 跳過已經有的檔；what 決定在哪一步出事
func replace(_ bundle: ForkModelBundle, _ names: [String], _ folder: URL, source: URL, what: String, old: Bool) async -> [String: Any] {
    let fm = FileManager.default, home = folder.deletingLastPathComponent()
    let broken = names.filter { !bundle.isIntact($0, in: folder) }, bad = what == "one" ? Array(broken.prefix(1)) : broken
    let fetched = Counter()
    func fetch(_ target: URL) throws {
        for (n, path) in bundle.sha256.keys.sorted().enumerated() {
            if n == 3, what == "readonly" { try fm.setAttributes([.posixPermissions: 0o555], ofItemAtPath: folder.path) }
            if n == 6, what == "kill-download" { kill(getpid(), SIGKILL) }
            if n == 6, what == "download" || what == "revision" { throw Bad() }
            let to = target.appendingPathComponent(path)
            if fm.fileExists(atPath: to.path) { continue }
            fetched.add()
            try fm.createDirectory(at: to.deletingLastPathComponent(), withIntermediateDirectories: true)
            if what == "content" { try Data("junk".utf8).write(to: to) } else { try fm.copyItem(at: source.appendingPathComponent(path), to: to) }
        }
        if what == "locked" {
            try Data().write(to: target.appendingPathComponent("locked"))
            try fm.setAttributes([.immutable: true], ofItemAtPath: target.appendingPathComponent("locked").path)
        }
    }
    func load(_ name: String, _ from: URL) throws {   // 像 CoreML：內容不對就丟錯誤
        let files = bundle.sha256.keys.filter { $0 == name || $0.hasPrefix(name + "/") }
        guard files.allSatisfy({ (try? String(contentsOf: from.appendingPathComponent($0), encoding: .utf8))?.hasPrefix("good") == true }) else { throw Bad() }
        if what == "load" { throw Bad() }
        if what == "kill-load" { kill(getpid(), SIGKILL) }
    }
    if what == "kill-swap" {   // 第一個換上之後馬上結束
        let first = folder.appendingPathComponent(bad[0])
        Thread.detachNewThread { while (try? String(contentsOf: first, encoding: .utf8))?.hasPrefix("good") != true {}; kill(getpid(), SIGKILL) }
    }
    do {
        if old {   // cd7b6cc8：版本不符先清空；讀不起來的先移到開機會清的 tmp/，下載不了再放回去
            if what == "revision" { try fm.removeItem(at: folder); try fetch(folder) }
            for name in bad {
                do { try load(name, folder) } catch {
                    let temp = home.appendingPathComponent("tmp/\(UUID().uuidString)")
                    try fm.createDirectory(at: temp, withIntermediateDirectories: true)
                    defer { try? fm.removeItem(at: temp) }
                    try fm.moveItem(at: folder.appendingPathComponent(name), to: temp.appendingPathComponent(name))
                    do { try fetch(folder) } catch {
                        try? fm.removeItem(at: folder.appendingPathComponent(name))
                        try fm.moveItem(at: temp.appendingPathComponent(name), to: folder.appendingPathComponent(name))
                        throw error
                    }
                    try load(name, folder)
                }
            }
        } else {
            try await bundle.replace(bad, keeping: names.filter { !bad.contains($0) }, in: folder,
                                     download: {
                                         FileHandle.standardError.write(Data("staging=\($0.path)\n".utf8))
                                         try fetch($0.appendingPathComponent(folder.lastPathComponent))
                                     }, load: load)
        }
        return ["ok": true, "fetched": fetched.value]
    } catch {
        let e = error as? ForkModelBundle.CannotSwap
        return ["ok": false, "fetched": fetched.value, "error": "\(error)", "names": e?.names ?? [], "folder": e?.folder ?? ""]
    }
}
"""PSI"""
'''


# ---------------- 離線：換檔 ----------------

def tree(folder):
    return {str(p.relative_to(folder)): p.read_text() for p in sorted(folder.rglob('*'))
            if p.is_file() and not p.name.startswith('._')} if folder.exists() else {}   # ._：exFAT 上放延伸屬性的


NAMES = ['a.mlmodelc', 'b.mlmodelc', 'c.json', 'd.mlmodelc']
PATHS = [f'{n}/{f}' for n in NAMES if n.endswith('.mlmodelc') for f in FILES] + ['c.json']


def swap(exe, home, what, *a, folder=None):
    folder = folder or home / 'models'
    p = subprocess.run([str(exe), 'replace', str(home / 'table.json'), str(folder), str(home / 'source'), what, *a],
                       capture_output=True, text=True, timeout=60)
    if folder.exists():
        folder.chmod(0o755)
    shutil.rmtree(home / 'tmp', ignore_errors=True)   # 下次開 app 會清
    # 系統的 TemporaryItems 不能列出內容，只能用小程式回報的確切路徑找
    staged = [Path(l[8:]) for l in p.stderr.splitlines() if l.startswith('staging=')]
    left = [d for d in staged if d.exists()]
    for d in left:
        subprocess.run(['/usr/bin/chflags', '-R', 'nouchg', str(d)])
        shutil.rmtree(d)
    return {**(json.loads(p.stdout) if p.returncode == 0 else {'killed': -p.returncode}), 'staged': len(staged), 'left': len(left), 'dirs': [d.name for d in staged]}


def swap_home(home, paths, bad):
    shutil.rmtree(home, ignore_errors=True)
    for root in ('source', 'models'):
        for p in paths:
            f = home / root / p
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(('old ' if root == 'models' and p.split('/')[0] in bad else 'good ') + p)
    (home / 'table.json').write_text(json.dumps({p: sha256(home / 'source' / p) for p in paths}))
    return home


def swap_checks(exe, work, control):
    """各種出事的時機：原本的檔都還在；接著照常再做一次會成功、不留暫存"""
    def once(what, old=False):
        """(原件還在, 說明)"""
        home = swap_home(work / f'{what}{"-old" if old else ""}', PATHS, NAMES if what == 'revision' else ['b.mlmodelc', 'c.json'])
        before, inode = tree(home / 'models'), (home / 'models/a.mlmodelc/model.mil').stat().st_ino
        r = swap(exe, home, what, *(['--old'] if old else []))
        kept = tree(home / 'models') == before
        if old:
            return kept, str(r)
        killed = what.startswith('kill')
        failed_ = r.get('killed') == 9 if killed else r.get('ok') is False
        again = swap(exe, home, 'ok')
        fine = again.get('ok') and (again['staged'], again['left']) == (1, 0) and tree(home / 'models') == tree(home / 'source')
        same = what == 'revision' or (home / 'models/a.mlmodelc/model.mil').stat().st_ino == inode
        return kept and failed_ and (r['staged'], r['left']) == (1, int(killed)) and fine and same, f'{r}；原件還在 {kept}、再做一次 {again}、好的沒動 {same}'

    cases = {'kill-download': '下載中 app 被關掉', 'kill-load': '驗證新檔時 app 被關掉', 'readonly': '換上（舊做法：放回）失敗', 'download': '下載失敗',
             'content': '下載的內容不對', 'load': '新的檔載入失敗', 'revision': '換版本，清單拿到、檔案下載失敗'}
    for what, title in cases.items():
        ok, detail = once(what)
        check(f'離線換檔：{title}，原本的檔都在、再試成功', ok, detail)
    if control:
        for what, title in cases.items():
            if what != 'download':   # 舊做法這一種本來就會放回去
                ok, detail = once(what, old=True)
                check(f'離線換檔的負對照：舊做法遇到「{title}」會少檔（判成不符）', not ok, detail)
    home = swap_home(work / 'locked', PATHS, ['c.json'])
    r = swap(exe, home, 'locked')
    name, log = (r['dirs'] or ['-'])[0], ''
    for _ in range(5):   # log 要一下才查得到
        log = subprocess.run(['/usr/bin/log', 'show', '--last', '1m', '--style', 'compact', '--predicate', f'subsystem == "com.weiwei.shiyin" AND eventMessage CONTAINS "{name}"'],
                             capture_output=True, text=True).stdout
        if 'not removed' in log:
            break
        time.sleep(1)
    check('離線換檔：暫存刪不掉時照樣換好，log 有一條', r.get('ok') and tree(home / 'models') == tree(home / 'source') and r['left'] == 1 and log.count('not removed') == 1,
          f'{r}；{log.strip().splitlines()[-1:]}')
    many = [f'{n:03}.json' for n in range(400)]
    for _ in range(5):   # 換到一半：結束的時機不固定，沒打中就再來
        home = swap_home(work / 'kill-swap', many, many)
        swap(exe, home, 'kill-swap')
        now = tree(home / 'models')
        new = sum(v.startswith('good') for v in now.values())
        if 0 < new < len(many):
            break
    whole = sorted(now) == many and all(v in (f'good {k}', f'old {k}') for k, v in now.items())
    again = swap(exe, home, 'ok')
    check('離線換檔：換到一半 app 被關掉，每一個不是舊的就是新的，再做一次補完', 0 < new < len(many) and whole and again.get('ok')
          and (again['staged'], again['left']) == (1, 0) and tree(home / 'models') == tree(home / 'source'), f'{len(many)} 個換了 {new} 個；{again}')


def exfat_checks(exe, unguarded, work):
    """不支援對調的磁碟：第一次安裝照常；原處有壞的就不下載、不動。經過符號連結（使用者把 models 連到別的磁碟）"""
    home, image, mount = swap_home(work, PATHS, []), work / 'exfat.dmg', work / 'mnt'
    mount.mkdir()
    for a in (['create', '-quiet', '-size', '20m', '-fs', 'ExFAT', '-volname', 'F30TEST', str(image)],
              ['attach', '-quiet', '-nobrowse', '-mountpoint', str(mount), str(image)]):
        if subprocess.run(['/usr/bin/hdiutil', *a]).returncode:
            return check('exFAT 的測試映像', False, f'hdiutil {a[0]} 失敗')
    try:
        (mount / 'disk').mkdir()
        (home / 'link').symlink_to(mount / 'disk')
        folder = home / 'link/models'
        (home / 'direct').symlink_to(mount / 'disk/models')   # 模型的資料夾自己就是連結

        def installed(r):
            return r.get('ok') and tree(folder) == tree(home / 'source') and (r['staged'], r['left']) == (1, 0)
        r = swap(exe, home, 'ok', folder=folder)
        check('exFAT：第一次安裝成功、不留暫存', installed(r), str(r))
        for path in ('b.mlmodelc/model.mil', 'c.json'):
            (folder / path).write_text('old ' + path)
        before = tree(folder)
        for title, at in (('', folder), ('（資料夾自己是連結）', home / 'direct')):
            r = swap(exe, home, 'ok', folder=at)
            check(f'exFAT{title}：原處有壞掉的，不下載、說換不了、一個檔都沒變', r.get('ok') is False and 'CannotSwap' in r['error'] and (r['fetched'], r['staged']) == (0, 0)
                  and tree(folder) == before, str(r))
        if unguarded:
            r = swap(unguarded, home, 'ok', folder=folder)
            check('exFAT 的負對照：拿掉檢查就會白白下載、說不出原因（判成不符）', r.get('ok') is False and 'CannotSwap' not in r['error'] and r['fetched'] > 0, str(r))
        subprocess.run(['/bin/rm', '-rf', str(folder) + '/'], check=True)   # exFAT 的 ._ 檔會跟著消失，shutil.rmtree 會出錯
        r = swap(exe, home, 'ok', folder=folder)
        check('exFAT：刪掉壞的再試就成功', installed(r), str(r))

        # 模型的資料夾自己是連結：照訊息做一遍，和照舊的訊息做（負對照）
        link, target = home / 'direct', mount / 'disk/models'

        def follow(how):
            """(裝在原本的位置、連結還在、好的沒動, 說明)"""
            subprocess.run(['/bin/rm', '-rf', str(target), str(mount / 'moved'), str(link)], check=True)
            link.symlink_to(target)
            for p in PATHS:
                (target / p).parent.mkdir(parents=True, exist_ok=True)
                (target / p).write_text(('old ' if p in ('b.mlmodelc/model.mil', 'c.json') else 'good ') + p)
                os.utime(target / p, (1_700_000_000, 1_700_000_000))   # 重新下載的不會是這個時間
            one, r = swap(exe, home, 'one', folder=link), swap(exe, home, 'ok', folder=link)
            told = r['names'] == one['names'] == ['b.mlmodelc', 'c.json'] and not Path(r['folder']).is_symlink() and os.path.samefile(r['folder'], target)
            if how == 'message':
                (mount / 'moved').mkdir()
                for n in r['names']:
                    os.rename(Path(r['folder']) / n, mount / 'moved' / n)
            else:
                subprocess.run(['/bin/rm', '-rf', str({'link': link, 'folder': target}[how])], check=True)
            again = swap(exe, home, 'ok', folder=link)
            same = all((target / p).exists() and (target / p).stat().st_mtime == 1_700_000_000 for p in PATHS if p.split('/')[0] in ('a.mlmodelc', 'd.mlmodelc'))
            placed, linked = tree(target) == tree(home / 'source'), link.is_symlink() and os.readlink(link) == str(target)
            if link.exists() and not link.is_symlink():
                shutil.rmtree(link)
            return bool(told and again.get('ok') and placed and linked and same), f'說 {r["names"]} {told}；再試 {again.get("ok")} {again.get("error", "")[:90]}、裝在原本的位置 {placed}、連結還在 {linked}、好的沒動 {same}'
        ok, detail = follow('message')
        check('exFAT（資料夾自己是連結）：照訊息移走壞掉的再下載，裝在原本的位置、連結還在、好的沒動', ok, detail)
        if unguarded:
            for how, title in (('link', '畫面上的連結'), ('folder', '連到的資料夾')):
                ok, detail = follow(how)
                check(f'exFAT 的負對照：照舊的訊息刪掉{title}（判成不符）', not ok, detail)
    finally:
        for a in ([], ['-force']):
            if subprocess.run(['/usr/bin/hdiutil', 'detach', '-quiet', *a, str(mount)]).returncode == 0:
                break
            time.sleep(1)
        gone = not os.path.ismount(mount)
        check('exFAT 的測試映像已卸載', gone)
        if gone:
            image.unlink()


def identity_checks(exe, work, control):
    """中止 app 之前認的是完整路徑：另一個資料夾裡同樣結尾的執行檔不算"""
    mine, other = work / 'mine.app', work / 'other.app'
    path = other / 'Contents/MacOS/Shiyin'
    path.parent.mkdir(parents=True)
    shutil.copy(exe, path)
    p = subprocess.Popen([str(path), 'wait'])
    try:
        time.sleep(0.5)
        check('中止前核對完整路徑：別的資料夾裡的不算、自己的算', same_app(p.pid, other) and not same_app(p.pid, mine))
        if control:
            exe_ = subprocess.run(['ps', '-o', 'comm=', '-p', str(p.pid)], capture_output=True, text=True).stdout.strip()
            check('負對照：只看結尾會認錯', exe_.endswith('/Contents/MacOS/Shiyin'))
    finally:
        p.kill()
        p.wait()


def table_of(text):
    return dict(re.findall(r'"([^"]+)": "([0-9a-f]{64})"', text))


def offline(out, cache, control):
    work = out / 'offline'
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    source = ROOT / 'Sources/Shiyin/Fork/Transcribe'
    text = (source / 'ForkDiarizerModels.swift').read_text()
    psi = re.search(r'    private static func pldaPsi\(in .*?\n    }\n', text, re.S)   # 這個檔要 FluidAudio 才編得起來，只取這一個函式
    guards = ('        guard data.count == 512 else { throw CocoaError(.fileReadCorruptFile) }\n', '        guard psi.allSatisfy(\\.isFinite) else { throw CocoaError(.fileReadCorruptFile) }\n')
    if not psi or any(g not in psi.group(0) for g in guards):
        stop('ForkDiarizerModels.swift 裡找不到 pldaPsi，或它的檢查改了')
    failure = re.search(r'    enum Failure: LocalizedError \{\n.*?\n    }\n', text, re.S)
    if not failure:
        stop('ForkDiarizerModels.swift 裡找不到 Failure')
    harness = HARNESS.replace('"""PSI"""', 'enum Plda {\n    enum Names { static let pldaParameters = "%s" }\n%s%s}' % (PLDA, failure.group(0), psi.group(0).replace('private ', '')))
    plain = (source / 'ForkModelBundle.swift').read_text()
    unguarded = re.sub(r'        if occupied, .*?\n        }\n', '', plain, flags=re.S)
    if unguarded == plain:
        stop('ForkModelBundle.swift 裡找不到「磁碟不支援對調」的檢查')
    nopsi = harness.replace(guards[0], '').replace(guards[1], '').replace('(0..<128)', '(0..<data.count / 4)')
    builds = {}   # 同時編：正常的；失效對照（psi 不檢查、不看磁碟支不支援對調）
    for name, code, bundle_ in [('main', harness, plain)] + ([('control', nopsi, unguarded)] if control else []):
        (work / name).mkdir()
        (work / name / 'Harness.swift').write_text(code)   # 有 @main，不能叫 main.swift
        (work / name / 'ForkModelBundle.swift').write_text(bundle_)
        exe = work / name / 'run'
        builds[exe] = subprocess.Popen(['swiftc', '-swift-version', '5', '-D', 'DEBUG', '-parse-as-library', '-o', str(exe), str(work / name / 'Harness.swift'),
                                        str(work / name / 'ForkModelBundle.swift'), str(source / 'ForkSingleFlight.swift')],
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for b in builds.values():
        log = b.communicate()[0]
        if b.returncode:
            stop(f'離線的小程式編不起來：{log[-1500:]}')
    exe, control_exe = [*builds, None][:2]
    models = work / 'models'

    def bundle(name, skip=(), **contents):
        for f in (*FILES, 'metadata.json'):
            p = models / name / f
            p.parent.mkdir(parents=True, exist_ok=True)
            if f not in skip:
                p.write_text(contents.get(f.split('/')[-1].split('.')[0], 'x'))
    bundle('good.mlmodelc')
    bundle('good-no-metadata.mlmodelc', skip=['metadata.json'])
    (models / 'good.json').write_text('x')
    missing = {f'bad-{n}.mlmodelc': f for n, f in enumerate(FILES)}
    for name, f in missing.items():
        bundle(name, skip=[f])
    bundle('bad-empty.mlmodelc', model='')
    bundle('bad-content.mlmodelc', model='y')
    (models / 'bad-content.json').write_text('y')
    items = [*missing, 'good.mlmodelc', 'good-no-metadata.mlmodelc', 'bad-empty.mlmodelc', 'bad-content.mlmodelc']
    x = hashlib.sha256(b'x').hexdigest()
    (work / 'table.json').write_text(json.dumps({**{f'{n}/{f}': x for n in items for f in FILES}, 'good.json': x, 'bad-content.json': x, 'gone.json': x}))

    def run(*a):
        p = subprocess.run([str(exe), *map(str, a)], capture_output=True, text=True, timeout=60)
        if p.returncode:
            stop(f'離線的小程式結束不正常（exit {p.returncode}）：{p.stderr[-500:]}', 1)
        return json.loads(p.stdout)

    def once(d):
        return d['together'] == {'made': 1, 'values': 1, 'again': 1}
    d = run('flight')
    (out / 'offline.json').write_text(json.dumps(d, indent=1))
    check('離線：同時 20 個只做一次，做好之後直接給', once(d), str(d['together']))
    c = d['cancelOne']
    check('離線：開始工作的那一個取消，馬上離開、另一個照常拿到', c['cancelled'] and c['left'] < 0.5 and c['other'] == 7 and c['made'] == 1, str(c))
    check('離線：全部的人都取消，工作照樣做完、下次直接給', d['cancelAll'] == {'ended': 1, 'next': 8, 'made': 1}, str(d['cancelAll']))
    check('離線：呼叫之前就取消，丟取消、不卡住', d['cancelledBefore'] == {'cancelled': True, 'waiting': 0}, str(d['cancelledBefore']))
    check('離線：失敗時在等的人都收到，再試一次成功', d['failure'] == {'errors': 5, 'retry': 2, 'made': 2}, str(d['failure']))
    check('離線：取消和完成同時發生 300 次，每個人都有結果', d['stress'] == 1200, str(d['stress']))
    d = run('files', work / 'table.json', models)
    good = ['good-no-metadata.mlmodelc', 'good.json', 'good.mlmodelc']
    check('離線：各種缺檔、空檔、內容不對都認得', d['intact'] == good, f'內容對的 {d["intact"]}')
    check('離線：設定頁用的只看檔案在不在', d['files'] == sorted([*good, 'bad-content.json', 'bad-content.mlmodelc']), str(d['files']))
    # 雜湊表：要剛好是載入用到的檔，跟核對過的測試模型一樣
    files = cache / REVISION / 'files'
    real = {f'{b}.mlmodelc/{f}': sha256(files / f'{b}.mlmodelc' / f) for b in USED for f in FILES} | {PLDA: sha256(files / PLDA)}
    table = table_of(text)
    check('離線：程式裡的雜湊表跟這一版的模型一樣', table == real, f'{len(table)} 個檔；不同 {sorted(set(table.items()) ^ set(real.items()))[:4]}')
    if control:
        line = next(l for l in text.splitlines(True) if BAD_MIL in l)
        check('離線的負對照：雜湊表少一行、錯一個字都判成不符', table_of(text.replace(line, '')) != real != table_of(text.replace(real[PLDA], real[PLDA][::-1])))
    # PLDA 的 psi
    def plda(name, values, extra=b''):
        (work / 'psi' / name).mkdir(parents=True)
        (work / 'psi' / name / PLDA).write_text(json.dumps({'tensors': {} if values is None else {
            'psi': {'data_base64': base64.b64encode(struct.pack(f'<{len(values)}f', *values) + extra).decode()}}}))
    for name, values in {'ok': [1.0] * 128, 'short': [1.0] * 127, 'nan': [1.0] * 127 + [float('nan')], 'inf': [float('inf')] + [1.0] * 127, 'none': None}.items():
        plda(name, values)
    plda('tail', [1.0] * 128, b'xyz')
    cases = [work / 'psi' / n for n in ('ok', 'short', 'nan', 'inf', 'none', 'tail')]
    d = run('psi', files, *cases)
    want = {'files': 128, 'ok': 128, 'short': -1, 'nan': -1, 'inf': -1, 'none': -1, 'tail': -1}
    check('離線：PLDA 的 psi 要剛好 512 個位元組、都是有限的數', d == want, str(d))
    if control:
        d = json.loads(subprocess.run([str(control_exe), 'psi', str(files), *map(str, cases)], capture_output=True, text=True, timeout=60).stdout)
        check('離線的負對照：拿掉檢查就收下 127 個、NaN、無限大、多 3 個位元組', d != want and d['short'] == 127 and d['nan'] == d['inf'] == d['tail'] == 128, str(d))
    said = [subprocess.run([str(exe), 'message', '/Volumes/X/models', *n], capture_output=True, text=True, timeout=60).stdout.strip() for n in (['a.mlmodelc'], ['a.mlmodelc', 'c.json'])]
    check('離線：換不了的訊息有實際的位置、每一個要移走的，說資料夾和連結留著', '「/Volumes/X/models」，只移走裡面的 a.mlmodelc，資料夾和連結都留著' in said[0]
          and '只移走裡面的 a.mlmodelc、c.json，資料夾' in said[1], said[1])
    swap_checks(exe, work / 'swap', control)
    exfat_checks(exe, control_exe, work / 'exfat')
    identity_checks(exe, work / 'identity', control)
    if control:
        d = run('flight', '--disabled')
        check('離線的失效對照：每次各自準備時做 20 次以上（第一條判成不符）', not once(d) and d['together']['made'] >= 20, str(d['together']))


# ---------------- app 內 ----------------

class App:
    def __init__(self, a):
        self.home, self.ctl_path, self.pid, self.app, self.out = a.paths[0], a.paths[1], a.pid, a.app, a.out
        self.hub = Hub(a.cache, a.port)
        self.folder = self.home / FOLDER
        # app 把這次用的暫存資料夾名稱寫進 log（系統的 TemporaryItems 不能列出內容）
        temp = subprocess.run(['getconf', 'DARWIN_USER_TEMP_DIR'], capture_output=True, text=True, check=True).stdout.strip()
        self.temp, self.log = Path(temp, 'TemporaryItems'), self.out / f'{a.step}-log.txt'
        self.logger = subprocess.Popen(['/usr/bin/log', 'stream', '--level', 'info', '--style', 'compact', '--predicate',
                                        f'processID == {a.pid} AND subsystem == "com.weiwei.shiyin"' + ('' if a.step == 'noswap' else ' AND category == "transcribe"')],
                                       stdout=self.log.open('w'), stderr=subprocess.DEVNULL)
        atexit.register(self.logger.kill)
        time.sleep(2)   # log stream 要一下才接上

    def ctl(self, *a):
        subprocess.run([str(self.ctl_path), *map(str, a)], check=True, stdout=subprocess.DEVNULL)

    def alive(self):
        return same_app(self.pid, self.app)

    def staged(self):
        """這一段用過的暫存資料夾，照順序"""
        return [self.temp / n for n in re.findall(r'staging (NSIRD_\S+)', self.log.read_text(errors='replace'))]

    def clean(self, at_least=1):
        """真的用過暫存（log 有名稱），而且都刪掉了"""
        self.wait('log 的暫存名稱', lambda: len(self.staged()) >= at_least, 5)
        return len(self.staged()) >= at_least and not [d for d in self.staged() if d.exists()]

    def wait(self, what, ok, timeout=60, crash_ok=False):
        """等到 ok() 成立；DEBUG 版不見就馬上停下來，不等到逾時"""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if not self.alive():
                if crash_ok:
                    return False
                stop(f'等「{what}」時 {GONE}（pid {self.pid}）', 1)
            try:
                if ok():
                    return True
            except (KeyError, IndexError, TypeError, ValueError, sqlite3.OperationalError):
                pass
            time.sleep(0.2)
        return False

    def state(self):
        path = self.out / 'state.json'
        path.unlink(missing_ok=True)
        self.ctl('state', path)
        for _ in range(50):
            time.sleep(0.1)
            try:
                return json.loads(path.read_text())
            except (OSError, ValueError):
                pass
        return {}

    def diarizer(self):
        def find(x):
            if isinstance(x, dict):
                if isinstance(x.get('diarizer'), str):
                    return x['diarizer']
                x = list(x.values())
            return next((r for r in map(find, x) if r), None) if isinstance(x, list) else None
        return find(self.state()) or ''

    def db(self, sql, *a):
        with sqlite3.connect(f'file:{self.home / "shiyin.sqlite"}?mode=ro', uri=True) as db:
            db.row_factory = sqlite3.Row
            return db.execute(sql, a).fetchall()

    def job(self, meeting, kind):
        rows = self.db('SELECT * FROM jobs WHERE meeting_id = ? AND kind = ? ORDER BY id DESC LIMIT 1', meeting, kind)
        return dict(rows[0]) if rows else {}

    def diarizing(self):
        return any('辨識說話者' in r['stage'] for r in self.state()['running'])

    def record(self):
        sim = self.out / 'talk.wav'   # 要有人說話：沒有說話聲時辨識本身就失敗。系統的合成語音，兩個聲音輪流
        with wave.open(str(sim), 'wb') as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(16_000)
            for voice in ('Daniel', 'Samantha') * 3:
                part = self.out / f'{voice}.wav'
                if not part.exists():
                    subprocess.run(['/usr/bin/say', '-v', voice, '-o', str(part), '--data-format=LEI16@16000', SPEECH], check=True)
                with wave.open(str(part)) as r:
                    w.writeframes(r.readframes(r.getnframes()))
        self.ctl('record-sim', sim, 2, 0)
        time.sleep(9)   # 2 倍速錄約 18 秒；5 秒以內的錄音不辨識說話者
        self.ctl('record', 'stop')
        self.wait('錄音存檔', lambda: self.meeting(), 30)
        meeting = self.meeting()
        if not meeting:
            stop('模擬錄音沒有存檔', 1)
        return meeting['id']

    def meeting(self):
        rows = self.db("SELECT * FROM meetings WHERE audio_file != '' ORDER BY id DESC LIMIT 1")
        return dict(rows[0]) if rows else None

    def audio(self):
        name = self.meeting()['audio_file']
        path = next(p for p in (self.home / 'audio' / name, self.home / name) if p.exists())
        info = subprocess.run(['/usr/bin/afinfo', str(path)], capture_output=True, text=True).stdout
        seconds = next((float(l.split(':')[1].split()[0]) for l in info.splitlines() if 'estimated duration' in l), 0)
        return {'sha256': sha256(path), 'seconds': round(seconds, 1)}

    def retry(self, meeting):
        self.ctl('select', meeting)
        time.sleep(1)
        self.ctl('retry', meeting)

    def files(self):
        return snapshot(self.folder)


def snapshot(folder):
    out = {}
    for p in sorted(folder.rglob('*')):
        if p.is_file():
            st = p.stat()
            out[str(p.relative_to(folder))] = [st.st_ino, st.st_mtime_ns, sha256(p)]
    return out


def damage(path):
    path.write_bytes(b'\1' * path.stat().st_size)


def complete(app):
    """app 用到的模型都在、跟來源一模一樣"""
    return [i['path'] for i in app.hub.items if (i['path'] == PLDA or i['path'].split('.mlmodelc/')[0] in USED)
            and (not (app.folder / i['path']).is_file() or sha256(app.folder / i['path']) != sha256(app.hub.files / i['path']))]


def race(app, expect_crash):
    check('一開始還沒有模型', app.diarizer() == 'missing', app.diarizer())
    app.ctl('diarizer')   # 同引導打開時、設定頁的「下載」
    check('連不上時下載失敗、app 還在', app.wait('下載失敗', lambda: app.diarizer().startswith('failed'), 40), app.diarizer())
    hub = app.hub
    if not expect_crash:
        hub.hold(HOLD_DIARIZER)
    hub.hold(HOLD_RECHECK)
    hub.open()
    app.ctl('diarizer')
    first = HOLD_RECHECK if expect_crash else HOLD_DIARIZER
    if not check(f'背景下載停在 {first}（其他檔都有，模型還不能用）', app.wait('下載停住', lambda: first in hub.asked, 40), f'要了 {hub.asked[-3:]}、其他 {hub.other[:3]}、{app.diarizer()}'):
        return
    name = first.split('/')[0]
    if not expect_crash:
        app.wait('log 的暫存名稱', lambda: len(app.staged()) == 2, 5)   # 第一次連不上、這一次
    place = app.folder if expect_crash else [app.folder.parent, *app.staged()][-1] / app.folder.name
    on_disk = [(place / name / f).is_file() for f in ('coremldata.bin', 'weights/weight.bin', 'model.mil')]
    check('這時的檔案正是修正前會當掉的樣子（有 coremldata.bin、沒有 model.mil）', on_disk == [True, True, False], str(on_disk))
    if not expect_crash:
        check('下載到一半的在旁邊，不在模型的資料夾裡', not app.folder.exists())
    meeting = app.record()
    before = app.audio()
    check('錄音存好了', before['seconds'] >= 6, str(before['seconds']) + ' 秒')
    if expect_crash:
        crashed = not app.wait('修正前的版本當掉', lambda: False, 90, crash_ok=True) and not app.alive()
        check('負對照：修正前的版本當掉了', crashed)
        check('當掉之後錄音檔還在、內容一樣', app.audio() == before, f'{before["seconds"]} 秒')
        job = app.job(meeting, 'transcribe')
        return check('當掉時正在轉錄', job.get('status') == 'running', job.get('status', ''))
    check('轉錄等在辨識說話者', app.wait('辨識說話者', app.diarizing, 60))
    time.sleep(3)
    check('等的時候 app 還在', app.alive())
    app.ctl('cancel', meeting)
    # 上游的轉錄走到辨識說話者時不能中斷（TranscriptionPipeline 沒有把取消傳進去）：工作先標成已取消，轉錄線做完這一步才接下一個
    check('取消轉錄：工作馬上變成已取消', app.wait('取消', lambda: app.job(meeting, 'transcribe')['status'] == 'cancelled', 5))
    check('取消之後錄音檔沒有變', app.audio() == before)
    check('取消不影響引導的下載', app.diarizer().startswith('downloading') and hub.asked.count(HOLD_DIARIZER) == 1, app.diarizer())
    app.retry(meeting)
    check('按重試：排了新的工作', app.wait('重試', lambda: app.job(meeting, 'transcribe')['status'] in ('queued', 'running'), 10)
          and hub.asked.count(HOLD_DIARIZER) == 1)
    hub.release(HOLD_DIARIZER)
    check(f'接著停在 {HOLD_RECHECK}', app.wait('第二次停住', lambda: HOLD_RECHECK in hub.asked, 90))
    time.sleep(3)
    check('停在第二個時 app 還在', app.alive())
    hub.release(HOLD_RECHECK)
    check('放行後轉錄完成', app.wait('轉錄完成', lambda: app.job(meeting, 'transcribe')['status'] == 'done', 90), str(app.job(meeting, 'transcribe').get('error')))
    check('引導的下載也完成', app.wait('下載完成', lambda: app.diarizer() == 'installed', 30), app.diarizer())
    twice = sorted({f for f in hub.asked if hub.asked.count(f) > 1 and f not in EXTRA})
    check('每個模型檔只下載一次', not twice and not hub.other, f'共 {len(hub.asked)} 個；重複 {twice}；其他要求 {hub.other[:3]}')
    check('模型齊全，沒有留下暫存', not complete(app) and app.clean(), str(complete(app)))
    app.wait('錄音檔壓縮', lambda: app.job(meeting, 'compress')['status'] == 'done', 30)   # 轉錄完 app 會把 WAV 壓成 m4a（上游的功能）
    after = app.audio()
    check('轉錄完錄音檔還在、長度一樣', abs(after['seconds'] - before['seconds']) < 0.3, f'{before["seconds"]} → {after["seconds"]} 秒')


def seed(home, kind, out):
    folder = home / FOLDER
    if kind in ('interrupt', 'noswap'):
        damage(folder / BAD_CORE)
        (out / f'seed-{kind}.json').write_text(json.dumps(snapshot(folder)))
        return check(f'弄壞 {BAD_CORE}（大小不變）', True)
    target = {'stuck': HOLD_RECHECK, 'offline': HOLD_DIARIZER}[kind]
    (folder / target).unlink()
    if kind == 'stuck':
        (folder / PLDA).write_text(BROKEN)
        (home / KEEPSAKE / folder.name).mkdir(parents=True)
        (home / KEEPSAKE / folder.name / PLDA).write_text('mine')
        (home / KEEPSAKE / 'note.txt').write_text('mine')
        (out / 'keepsake.json').write_text(json.dumps(snapshot(home / KEEPSAKE)))
    rest = {k: v for k, v in snapshot(folder).items() if not k.startswith(target.split('/')[0]) and (kind, k) != ('stuck', PLDA)}
    (out / f'seed-{kind}.json').write_text(json.dumps(rest))
    if kind == 'stuck':
        with sqlite3.connect(home / 'shiyin.sqlite') as db:
            n = db.execute("UPDATE jobs SET status = 'failed', crashes = 2, error = '執行這個工作時拾音意外結束了 2 次' "
                           "WHERE id = (SELECT max(id) FROM jobs WHERE kind = 'transcribe')").rowcount
        check('轉錄的工作改成「意外結束 2 次」的失敗', n == 1)
    check(f'缺 {target}，其他 {len(rest)} 個檔記下來', not (folder / target).exists() and (folder / '.fluidaudio-revision').exists())


def repaired(app, kind, *names):
    rest = json.loads((app.out / f'seed-{kind}.json').read_text())
    check('缺的檔補回來，模型齊全，沒有留下暫存', not complete(app) and app.clean(), str(complete(app)))
    now = app.files()
    changed = [k for k, v in rest.items() if now.get(k) != v]
    check('其他模型的檔都沒被動過（inode、修改時間、內容）', not changed, str(changed[:5]))
    others = [f for f in app.hub.asked if f.split('/')[0] not in names and f not in EXTRA]
    check(f'只下載 {"、".join(names)}', app.hub.asked and not others and not app.hub.other, f'{len(app.hub.asked)} 個檔；其他 {others[:5]}')


def stuck(app):
    meeting = app.meeting()['id']
    before = app.audio()
    check('重開後工作還是失敗的狀態', app.job(meeting, 'transcribe').get('status') == 'failed')
    check('缺檔時「說話者辨識模型」顯示還沒下載', app.diarizer() == 'missing', app.diarizer())
    app.ctl('diarizer')
    check('內容壞掉、連不上：下載失敗', app.wait('下載失敗', lambda: app.diarizer().startswith('failed'), 40) and MESSAGE in app.diarizer(), app.diarizer())
    check('壞掉的那個檔還在原處', (app.folder / PLDA).is_file() and (app.folder / PLDA).read_text() == BROKEN)
    app.hub.missing = {HOLD_RECHECK}
    app.hub.open()
    app.ctl('diarizer')
    check('短句再確認的下載不了：設定頁說下載失敗', app.wait('下載失敗', lambda: app.diarizer().startswith('failed'), 60) and MESSAGE in app.diarizer(), app.diarizer())
    n = app.hub.asked.count(HOLD_RECHECK)
    check('按一次「下載」只試一輪', n == 1, f'{HOLD_RECHECK} 要了 {n} 次')
    app.hub.missing = set()
    old = app.job(meeting, 'transcribe')['id']
    app.retry(meeting)
    check('按重試：轉錄完成', app.wait('重試的轉錄', lambda: app.job(meeting, 'transcribe')['id'] != old
                                and app.job(meeting, 'transcribe')['status'] == 'done', 120), str(app.job(meeting, 'transcribe').get('error')))
    repaired(app, 'stuck', 'wespeaker_v2.mlmodelc', PLDA)
    check('錄音檔沒有變', app.audio() == before)


def offline_app(app):
    meeting = app.meeting()['id']
    before = app.audio()
    rest = json.loads((app.out / 'seed-offline.json').read_text())
    app.ctl('rediarize', meeting, 'auto')
    check('連不上時重新辨識說話者：工作失敗', app.wait('重新辨識失敗', lambda: app.job(meeting, 'rediarize')['status'] == 'failed', 60),
          app.job(meeting, 'rediarize').get('status', ''))
    error = app.job(meeting, 'rediarize').get('error') or ''
    check('失敗的原因寫清楚', MESSAGE in error, error)
    app.ctl('diarizer')
    check('設定頁按下載也失敗、不顯示裝好', app.wait('下載失敗', lambda: app.diarizer().startswith('failed'), 40) and MESSAGE in app.diarizer(), app.diarizer())
    now = app.files()
    check('連不上時其他模型一個都沒少', not [k for k, v in rest.items() if now.get(k) != v])
    app.hub.hold(HOLD_DIARIZER)
    app.hub.open()
    app.ctl('rediarize', meeting, 'auto')
    check('連得上之後同一個 app 再試一次：等下載', app.wait('再試一次的下載', lambda: HOLD_DIARIZER in app.hub.asked, 30))
    app.ctl('cancel', meeting)   # 這條路會取消等待的人（上游 JobRunner.rediarize 有 cancelAction）
    check('下載停住時取消重新辨識：馬上離開', app.wait('取消', lambda: app.job(meeting, 'rediarize')['status'] == 'cancelled'
                                         and not app.state()['running'], 5))
    old = app.job(meeting, 'rediarize')['id']
    app.ctl('rediarize', meeting, 'auto')
    time.sleep(2)
    app.hub.release(HOLD_DIARIZER)
    check('取消沒有中斷下載：再排一次，放行後成功，那個檔只要過一次', app.wait('再試一次', lambda: app.job(meeting, 'rediarize')['id'] != old
                                             and app.job(meeting, 'rediarize')['status'] == 'done', 90)
          and app.hub.asked.count(HOLD_DIARIZER) == 1, str(app.job(meeting, 'rediarize').get('error')))
    app.ctl('diarizer')
    check('設定頁再按下載：裝好', app.wait('裝好', lambda: app.diarizer() == 'installed', 30), app.diarizer())
    repaired(app, 'offline', 'Embedding.mlmodelc')
    check('錄音檔沒有變', app.audio() == before)


def interrupt(app):
    orig = json.loads((app.out / 'seed-interrupt.json').read_text())
    app.hub.hold(BAD_CORE)
    app.hub.open()
    app.ctl('diarizer')
    check(f'下載停在 {BAD_CORE}', app.wait('下載停住', lambda: BAD_CORE in app.hub.asked, 40))
    if not app.alive():
        stop(GONE, 1)
    os.kill(app.pid, signal.SIGKILL)   # 伺服器還停著：app 沒有機會收拾
    for _ in range(50):
        if not app.alive():
            break
        time.sleep(0.1)
    check('app 結束了', not app.alive())
    left = [d for d in app.staged() if d.exists()]
    check('暫存在系統的資料夾裡', len(left) == 1, str([d.name for d in left]))
    # 不刪：macOS 不讓別的程式刪 app 的暫存（Operation not permitted），由系統清理
    now = app.files()
    check('換到一半被關掉：原本的檔都在原處', now == orig, f'不同 {[k for k in orig if now.get(k) != orig[k]][:5]}')


def resume(app):
    orig, hub = json.loads((app.out / 'seed-interrupt.json').read_text()), app.hub
    now = app.files()
    check('重開之後（清過 tmp/）原本的檔都還在', now == orig, f'不同 {[k for k in orig if now.get(k) != orig[k]][:5]}')
    hub.open()

    def fails(title, message, *broken, marker=REVISION, during=None):
        """弄壞幾個檔、按下載：要失敗，原處一個檔都沒變"""
        app.folder.mkdir(parents=True, exist_ok=True)
        for i in hub.items:   # 每一種都從齊全的開始，不受前一種影響
            path = app.folder / i['path']
            if (i['path'] == PLDA or i['path'].split('.mlmodelc/')[0] in USED) and not (path.is_file() and sha256(path) == sha256(hub.files / i['path'])):
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(hub.files / i['path'], path)
        (app.folder / MARKER).write_text(marker + '\n')
        for name in broken:
            damage(app.folder / name)
        before = app.files()
        hub.asked.clear()
        n = len(app.staged())
        app.ctl('diarizer')
        if during:
            during()
        failed_ = app.wait('下載失敗', lambda: app.diarizer().startswith('failed'), 60)
        check(f'{title}：說失敗', failed_ and message in app.diarizer() and hub.asked, app.diarizer())
        now = app.files()
        check(f'{title}：原本的檔一個都沒變、不留暫存', now == before and app.clean(n + 1), f'不同 {[k for k in before if now.get(k) != before[k]][:5]}')

    hub.missing = None
    fails('換版本，清單拿到、檔案下載失敗', MESSAGE, 'FBank.mlmodelc/weights/weight.bin', marker='0' * 40)
    hub.missing = set()
    hub.holds[BAD_CORE] = threading.Event()

    def lock():
        app.wait('下載停住', lambda: BAD_CORE in hub.asked, 40)
        app.folder.chmod(0o555)
        hub.release(BAD_CORE)
    try:
        fails('換不上（資料夾不能改）', '', BAD_CORE, during=lock)
    finally:
        app.folder.chmod(0o755)
    hub.junk = {BAD_CORE}
    fails('下載回來大小對、內容不對', INCOMPLETE, BAD_CORE)
    hub.junk = set()

    # 換版本換到一半：第一組換好、第二組下載不了。兩個 model.mil 都是亂碼，直接交給 CoreML 會讓 app 當掉
    for name in (BAD_MIL, BAD_MIL2):
        damage(app.folder / name)
    (app.folder / MARKER).write_text('0' * 40 + '\n')
    first, second = BAD_MIL.split('/')[0], BAD_MIL2.split('/')[0]

    def others():
        return {k: v for k, v in app.files().items() if k.split('/')[0] not in (first, second, MARKER)}

    def group(name):
        return {k: v for k, v in app.files().items() if k.startswith(name)}
    rest, broken = others(), group(second)
    n = len(app.staged())
    hub.asked.clear()
    hub.missing = {f'{second}/{f}' for f in FILES}
    app.ctl('diarizer')
    check('換版本換到一半：說下載失敗、不當掉', app.wait('下載失敗', lambda: app.diarizer().startswith('failed'), 60) and MESSAGE in app.diarizer(), app.diarizer())
    check('換版本換到一半：第一組換好，第二組原樣留著，標記沒改，不留暫存', not [f for f in complete(app) if not f.startswith(second)] and group(second) == broken
          and (app.folder / MARKER).read_text().strip() == '0' * 40 and others() == rest and app.clean(n + 2), str(complete(app)))
    hub.asked.clear()
    hub.missing = set()
    app.ctl('diarizer')
    check('再試：裝好', app.wait('裝好', lambda: app.diarizer() == 'installed', 60), app.diarizer())
    check('再試：只補第二組，標記更新，其他沒動，不留暫存', not complete(app) and (app.folder / MARKER).read_text().strip() == REVISION and others() == rest
          and app.clean(n + 3) and {f.split('/')[0] for f in hub.asked} - EXTRA == {second}, f'要了 {sorted({f.split("/")[0] for f in hub.asked})}')
    meeting, before = app.meeting()['id'], app.audio()
    app.ctl('rediarize', meeting, 'auto')
    check('換好之後重新辨識說話者成功', app.wait('重新辨識', lambda: app.job(meeting, 'rediarize')['status'] == 'done', 60), str(app.job(meeting, 'rediarize').get('error')))
    check('錄音檔沒有變', app.audio() == before)


def noswap(app):
    """磁碟不能換模型（F31.9、AC-11）：畫面寫出實際位置；三條會用到模型的路，log 都沒有路徑"""
    meeting, before, folder = app.meeting()['id'], app.audio(), str(app.folder.resolve())
    said = lambda text: CANNOT in text and 'Embedding.mlmodelc' in text and f'「{folder}」' in text
    app.ctl('diarizer')
    check('設定頁按下載：說換不了，寫出位置和要移走的', app.wait('下載失敗', lambda: app.diarizer().startswith('failed'), 40) and said(app.diarizer()), app.diarizer())
    app.ctl('rediarize', meeting, 'auto')
    check('重新辨識說話者：失敗，一樣寫出位置', app.wait('重新辨識失敗', lambda: app.job(meeting, 'rediarize')['status'] == 'failed', 60)
          and said(app.job(meeting, 'rediarize')['error'] or ''), str(app.job(meeting, 'rediarize').get('error')))
    old = app.job(meeting, 'transcribe')['id']
    app.ctl('retranscribe', meeting)   # retry 只重跑失敗的
    check('重新轉錄：照舊完成，只是沒有分說話者', app.wait('重新轉錄', lambda: app.job(meeting, 'transcribe')['id'] != old
                                             and app.job(meeting, 'transcribe')['status'] == 'done', 120), str(app.job(meeting, 'transcribe').get('error')))
    orig = json.loads((app.out / 'seed-noswap.json').read_text())
    check('原本的檔一個都沒變，錄音檔也沒變', app.files() == orig and app.audio() == before)
    text = lambda: app.log.read_text(errors='replace')
    app.wait('log', lambda: 'diarization failed' in text(), 10)
    time.sleep(2)
    lines = [l for l in text().splitlines() if 'com.weiwei.shiyin' in l]
    refused = [l for l in lines if 'not replaced: CannotSwap Embedding.mlmodelc' in l]
    check('log 有換不成的紀錄和模型的檔名（三次）、有辨識失敗的紀錄', len(refused) >= 3 and any('diarization failed' in l for l in lines), f'{len(refused)} 次；共 {len(lines)} 行')
    leaks = [l for l in lines if any(p in l for p in (str(app.home), str(app.home.resolve()), folder, FOLDER, '/Users/'))]
    check('log 沒有任何一行寫出路徑', bool(lines) and not leaks, f'{len(leaks)} 行：{[l.split("] ", 1)[-1][:40] for l in leaks[:5]]}')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('step', choices=['fetch', 'offline', 'launch-args', 'port', 'race', 'seed', 'stuck', 'offline-app', 'interrupt', 'resume', 'noswap'])
    ap.add_argument('paths', nargs='*', type=Path)
    ap.add_argument('--out', type=Path)
    ap.add_argument('--cache', type=Path)
    ap.add_argument('--port', type=int)
    ap.add_argument('--pid', type=int)
    ap.add_argument('--app', type=Path)
    ap.add_argument('--control', action='store_true')
    ap.add_argument('--expect-crash', action='store_true')
    a = ap.parse_args()
    if a.step == 'launch-args':
        return print('-hasCompletedOnboarding <true/> -hasSeenGuide <true/>')
    if a.step == 'port':
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            return print(s.getsockname()[1])
    in_app = a.step in ('race', 'stuck', 'offline-app', 'interrupt', 'resume', 'noswap')
    if (a.step != 'fetch' and not a.out) or (a.step in ('fetch', 'offline') or in_app) and not a.cache \
            or in_app and not (len(a.paths) == 2 and a.port and a.pid and a.app) or a.step == 'seed' and len(a.paths) != 2:
        ap.error(f'{a.step} 的參數不對')
    if a.out:
        a.out.mkdir(parents=True, exist_ok=True)
    if a.step == 'fetch':
        fetch(a.cache)
    elif a.step == 'offline':
        offline(a.out, a.cache, a.control)
    elif a.step == 'seed':
        seed(a.paths[0], str(a.paths[1]), a.out)
    else:
        app = App(a)
        {'race': lambda: race(app, a.expect_crash), 'stuck': lambda: stuck(app), 'offline-app': lambda: offline_app(app),
         'interrupt': lambda: interrupt(app), 'resume': lambda: resume(app), 'noswap': lambda: noswap(app)}[a.step]()
        if not a.expect_crash and a.step != 'interrupt':
            check('最後 app 還在', app.alive())
        if a.step in ('stuck', 'offline-app', 'interrupt', 'resume', 'noswap'):
            check('旁邊使用者自己的資料夾沒有動過', snapshot(app.home / KEEPSAKE) == json.loads((a.out / 'keepsake.json').read_text()))
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
