#!/usr/bin/env python3
"""說話者辨識的模型：還在下載時轉錄不當機、缺檔只補那一個（requirements F30、fork design §F30.5）。check.sh #30 依序跑：

  fetch   --cache <資料夾>            測試用的模型：第一次從 Hugging Face 下載（約 36 MB）、逐檔核對大小和雜湊，之後重複用
  offline --out                       不開 app：swiftc 編 ForkSingleFlight.swift、ForkModelBundle.swift；--control 加失效對照
  launch-args                         開 DEBUG 版要多加的參數：不開首次使用的引導（它一打開就自己下載模型，時間不固定）
  port                                印一個沒人用的埠；DEBUG 版用 REGISTRY_URL=http://127.0.0.1:<埠> 啟動，伺服器由下面各段自己開關
  race    <SHIYIN_HOME> <shiyinctl>   下載停在一半時錄音、轉錄、取消、重試；放行後完成，每個檔只下載一次
  seed    <SHIYIN_HOME> stuck|offline app 關著時弄成缺檔（stuck 另外把轉錄的工作改成「意外結束 2 次」的失敗）
  stuck   <SHIYIN_HOME> <shiyinctl>   按重試：轉錄完成、只補缺的那一個
  offline-app <SHIYIN_HOME> <shiyinctl>  連不上時重新辨識說話者明確失敗、不當機；連得上後再試成功

app 內的幾段都要 --cache --port --pid --out。race 加 --expect-crash 是負對照（對修正前的版本，會讓 DEBUG 版當掉，check.sh 不跑）。
exit 0 通過、1 不符、2 沒辦法跑。
"""
import argparse
import hashlib
import json
import os
import shutil
import socket
import sqlite3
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
FOLDER = 'models/fluidaudio/speaker-diarization'
HOLD_DIARIZER, HOLD_RECHECK = 'Embedding.mlmodelc/model.mil', 'wespeaker_v2.mlmodelc/model.mil'
MESSAGE = '說話者辨識的模型下載不了'
PLDA, BROKEN = 'plda-parameters.json', '{"broken": true}'   # 檔案在、不是空的，內容讀不起來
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
                self.send((hub.files / name).read_bytes(), 'application/octet-stream')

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
        let disabled = CommandLine.arguments.contains("--disabled"), dir = URL(fileURLWithPath: CommandLine.arguments[1])
        var out: [String: Any] = [:]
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
            let names = ((try? FileManager.default.contentsOfDirectory(atPath: dir.path)) ?? []).sorted()
            out["incomplete"] = ForkModelBundle.incomplete(names + ["gone.mlmodelc", "gone.json"], in: dir)
            out["removed"] = (try? ForkModelBundle.removeIncomplete(names, in: dir)) ?? ["error"]
            out["left"] = ((try? FileManager.default.contentsOfDirectory(atPath: dir.path)) ?? []).sorted()
        }
        print(String(decoding: try! JSONSerialization.data(withJSONObject: out, options: .sortedKeys), as: UTF8.self))
    }
}
'''


def offline(out, control):
    work = out / 'offline'
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    (work / 'main.swift').write_text(HARNESS)
    (work / 'main.swift').rename(work / 'Harness.swift')   # 有 @main 不能叫 main.swift
    source = ROOT / 'Sources/Shiyin/Fork/Transcribe'
    exe = work / 'harness'
    r = subprocess.run(['swiftc', '-swift-version', '5', '-D', 'DEBUG', '-parse-as-library', '-o', str(exe), str(work / 'Harness.swift'),
                        str(source / 'ForkSingleFlight.swift'), str(source / 'ForkModelBundle.swift')], capture_output=True, text=True)
    if r.returncode:
        stop('離線的小程式編不起來：' + r.stderr[-1500:])
    models = work / 'models'

    def bundle(name, skip=(), empty=(), extra=()):
        for f in ('analytics/coremldata.bin', 'weights/weight.bin', 'coremldata.bin', 'metadata.json', 'model.mil', *extra):
            if f in skip:
                continue
            p = models / name / f
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b'' if f in empty else b'x')
    bundle('good.mlmodelc')
    bundle('good-no-metadata.mlmodelc', skip=['metadata.json', 'analytics/coremldata.bin'])
    bundle('bad-model.mlmodelc', skip=['model.mil'])
    bundle('bad-weights.mlmodelc', skip=['weights/weight.bin'])
    bundle('bad-core.mlmodelc', skip=['coremldata.bin'])
    bundle('bad-empty.mlmodelc', empty=['model.mil'])
    bundle('bad-partial.mlmodelc', extra=['weights/weight.bin.partial'])
    (models / 'good.json').write_text('{}')
    (models / 'bad.json').write_text('')
    bad = ['bad-core.mlmodelc', 'bad-empty.mlmodelc', 'bad-model.mlmodelc', 'bad-partial.mlmodelc', 'bad-weights.mlmodelc', 'bad.json']

    def run(*a):
        p = subprocess.run([str(exe), str(models), *a], capture_output=True, text=True, timeout=60)
        if p.returncode:
            stop(f'離線的小程式結束不正常（exit {p.returncode}）：{p.stderr[-500:]}', 1)
        return json.loads(p.stdout)

    def once(d):
        return d['together'] == {'made': 1, 'values': 1, 'again': 1}
    d = run()
    (out / 'offline.json').write_text(json.dumps(d, indent=1))
    check('離線：同時 20 個只做一次，做好之後直接給', once(d), str(d['together']))
    c = d['cancelOne']
    check('離線：開始工作的那一個取消，馬上離開、另一個照常拿到', c['cancelled'] and c['left'] < 0.5 and c['other'] == 7 and c['made'] == 1, str(c))
    check('離線：全部的人都取消，工作照樣做完、下次直接給', d['cancelAll'] == {'ended': 1, 'next': 8, 'made': 1}, str(d['cancelAll']))
    check('離線：呼叫之前就取消，丟取消、不卡住', d['cancelledBefore'] == {'cancelled': True, 'waiting': 0}, str(d['cancelledBefore']))
    check('離線：失敗時在等的人都收到，再試一次成功', d['failure'] == {'errors': 5, 'retry': 2, 'made': 2}, str(d['failure']))
    check('離線：取消和完成同時發生 300 次，每個人都有結果', d['stress'] == 1200, str(d['stress']))
    check('離線：各種缺檔都認得', d['incomplete'] == bad + ['gone.mlmodelc', 'gone.json'], str(d['incomplete']))
    check('離線：只刪缺檔的，完整的留著', d['removed'] == bad and d['left'] == ['good-no-metadata.mlmodelc', 'good.json', 'good.mlmodelc'],
          f'留著 {d["left"]}')
    if control:
        d = run('--disabled')
        check('離線的失效對照：每次各自準備時做 20 次以上（第一條判成不符）', not once(d) and d['together']['made'] >= 20, str(d['together']))


# ---------------- app 內 ----------------

class App:
    def __init__(self, a):
        self.home, self.ctl_path, self.pid, self.out = a.paths[0], a.paths[1], a.pid, a.out
        self.hub = Hub(a.cache, a.port)
        self.folder = self.home / FOLDER

    def ctl(self, *a):
        subprocess.run([str(self.ctl_path), *map(str, a)], check=True, stdout=subprocess.DEVNULL)

    def alive(self):
        exe = subprocess.run(['ps', '-o', 'comm=', '-p', str(self.pid)], capture_output=True, text=True).stdout.strip()
        return exe.endswith('/Contents/MacOS/Shiyin')

    def wait(self, what, ok, timeout=60, crash_ok=False):
        """等到 ok() 成立；DEBUG 版當掉就馬上停下來，不等到逾時"""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if not self.alive():
                if crash_ok:
                    return False
                stop(f'等「{what}」時 DEBUG 版當掉了（pid {self.pid} 不在了）', 1)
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
    on_disk = [(app.folder / name / f).is_file() for f in ('coremldata.bin', 'weights/weight.bin', 'model.mil')]
    check('這時的檔案正是修正前會當掉的樣子（有 coremldata.bin、沒有 model.mil）', on_disk == [True, True, False], str(on_disk))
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
    twice = sorted({f for f in hub.asked if hub.asked.count(f) > 1})
    check('每個檔只下載一次', not twice and not hub.other, f'共 {len(hub.asked)} 個；重複 {twice}；其他要求 {hub.other[:3]}')
    check('模型齊全', not complete(app), str(complete(app)))
    app.wait('錄音檔壓縮', lambda: app.job(meeting, 'compress')['status'] == 'done', 30)   # 轉錄完 app 會把 WAV 壓成 m4a（上游的功能）
    after = app.audio()
    check('轉錄完錄音檔還在、長度一樣', abs(after['seconds'] - before['seconds']) < 0.3, f'{before["seconds"]} → {after["seconds"]} 秒')


def seed(home, kind, out):
    folder = home / FOLDER
    target = {'stuck': HOLD_RECHECK, 'offline': HOLD_DIARIZER}[kind]
    (folder / target).unlink()
    if kind == 'stuck':
        (folder / PLDA).write_text(BROKEN)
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
    check('缺的檔補回來，模型齊全', not complete(app), str(complete(app)))
    now = app.files()
    changed = [k for k, v in rest.items() if now.get(k) != v]
    check('其他模型的檔都沒被動過（inode、修改時間、內容）', not changed, str(changed[:5]))
    others = [f for f in app.hub.asked if f.split('/')[0] not in names]
    check(f'只下載 {"、".join(names)}', app.hub.asked and not others and not app.hub.other, f'{len(app.hub.asked)} 個檔；其他 {others[:5]}')


def stuck(app):
    meeting = app.meeting()['id']
    before = app.audio()
    check('重開後工作還是失敗的狀態', app.job(meeting, 'transcribe').get('status') == 'failed')
    check('缺檔時「說話者辨識模型」顯示還沒下載', app.diarizer() == 'missing', app.diarizer())
    app.ctl('diarizer')
    check('內容壞掉、連不上：下載失敗', app.wait('下載失敗', lambda: app.diarizer().startswith('failed'), 40) and MESSAGE in app.diarizer(), app.diarizer())
    check('壞掉的那個檔放回原處', (app.folder / PLDA).is_file() and (app.folder / PLDA).read_text() == BROKEN)
    app.hub.open()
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


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('step', choices=['fetch', 'offline', 'launch-args', 'port', 'race', 'seed', 'stuck', 'offline-app'])
    ap.add_argument('paths', nargs='*', type=Path)
    ap.add_argument('--out', type=Path)
    ap.add_argument('--cache', type=Path)
    ap.add_argument('--port', type=int)
    ap.add_argument('--pid', type=int)
    ap.add_argument('--control', action='store_true')
    ap.add_argument('--expect-crash', action='store_true')
    a = ap.parse_args()
    if a.step == 'launch-args':
        return print('-hasCompletedOnboarding <true/> -hasSeenGuide <true/>')
    if a.step == 'port':
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            return print(s.getsockname()[1])
    in_app = a.step in ('race', 'stuck', 'offline-app')
    if (a.step != 'fetch' and not a.out) or (a.step == 'fetch' or in_app) and not a.cache \
            or in_app and not (len(a.paths) == 2 and a.port and a.pid) or a.step == 'seed' and len(a.paths) != 2:
        ap.error(f'{a.step} 的參數不對')
    if a.out:
        a.out.mkdir(parents=True, exist_ok=True)
    if a.step == 'fetch':
        fetch(a.cache)
    elif a.step == 'offline':
        offline(a.out, a.control)
    elif a.step == 'seed':
        seed(a.paths[0], str(a.paths[1]), a.out)
    else:
        app = App(a)
        {'race': lambda: race(app, a.expect_crash), 'stuck': lambda: stuck(app), 'offline-app': lambda: offline_app(app)}[a.step]()
        if not a.expect_crash:
            check('最後 app 還在', app.alive())
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
