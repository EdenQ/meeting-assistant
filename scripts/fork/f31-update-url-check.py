#!/usr/bin/env python3
"""F31.4 清掉存著的舊 repo 更新網址（fork design §F31.3 第 3 點、§F31.8 AC-1，check.sh 第 31 項）。

  offline --out [--control]      不開 app：swiftc 編 ForkUpdateURL.swift，判斷的純函式照規格的表逐列測；--control 加失效對照
  seed <階段> --app --domain     app 關著時：在測試版的 Info.plist 寫入（或留空）內建的更新網址、重簽，測試網域存好更新網址
  app <階段> --ctl --pid --domain  測試版開著：核對設定、state 的更新網址、log

階段：builtin（內建新網址、存著舊網址 → 鍵不見了）、nobuiltin（沒有內建，跟自己在本機建的一樣 → 換成新網址）、
custom（存著自己的網址 → 不動）；builtin-off、nobuiltin-off 是用 -maUpdateURLOff YES 開的失效對照（舊網址要還在，判成不符）。
只寫測試 bundle id 的網域；正式網域只讀 updateURL，前後要相同。
exit 0 通過、1 不符、2 沒辦法跑。
"""
import argparse
import json
import plistlib
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / 'Sources/Shiyin/Fork/Update/ForkUpdateURL.swift'
PRODUCTION, KEY = 'com.weiwei.shiyin', 'updateURL'
FEED = '/releases/latest/download/shiyin-update.json'
OLD_REPO, NEW_REPO = 'https://github.com/EdenQ/Shiyin', 'https://github.com/' + json.loads((ROOT / 'docs/fork/manifest.json').read_text())['repository']
OLD, NEW, ISSUES, CUSTOM = OLD_REPO + FEED, NEW_REPO + FEED, NEW_REPO + '/issues', 'https://updates.example.com/shiyin-update.json'
LOG = 'update feed: removed the old repository URL'
TEST = PRODUCTION + '.macheck'
failed = []

# (名稱, 存的值, 內建的, 回報網址, 是不是 DEBUG, bundle id, 要的結果)
CASES = [
    ('舊網址、有內建', OLD, NEW, ISSUES, False, PRODUCTION, 'remove'),
    ('前後有空白、換行', f' \t{OLD}\n ', NEW, ISSUES, False, PRODUCTION, 'remove'),
    ('大小寫不同', OLD.replace('EdenQ/Shiyin', 'edenq/shiyin').replace('https', 'HTTPS'), NEW, ISSUES, False, PRODUCTION, 'remove'),
    ('舊網址、沒有內建', OLD, '', ISSUES, False, PRODUCTION, NEW),
    ('舊網址、內建只有空白', OLD, ' \n', ISSUES, False, PRODUCTION, NEW),
    ('舊網址、沒有內建的鍵', OLD, None, f' {ISSUES}\n', False, PRODUCTION, NEW),
    ('舊網址、內建的也是舊的', OLD, OLD + '\n', ISSUES, False, PRODUCTION, 'keep'),
    ('舊網址、沒有內建、回報網址也是舊的', OLD, '', OLD_REPO + '/issues', False, PRODUCTION, 'keep'),
    ('舊網址、沒有內建、回報網址不對', OLD, '', 'https://example.com/help', False, PRODUCTION, 'keep'),
    ('沒有存', None, NEW, ISSUES, False, PRODUCTION, 'keep'),
    ('存的是空的', '', NEW, ISSUES, False, PRODUCTION, 'keep'),
    ('存的是空的、沒有內建', '', '', ISSUES, False, PRODUCTION, 'keep'),
    ('存的已經是新的', NEW, NEW, ISSUES, False, PRODUCTION, 'keep'),
    ('自己的網址', CUSTOM, NEW, ISSUES, False, PRODUCTION, 'keep'),
    ('自己的網址、沒有內建', CUSTOM, '', ISSUES, False, PRODUCTION, 'keep'),
    ('測試用的 localhost', 'http://127.0.0.1:18765/good.json', NEW, ISSUES, False, PRODUCTION, 'keep'),
    ('舊 repo 的別的路徑', OLD_REPO + '/releases/download/v5.5.4/shiyin-update.json', NEW, ISSUES, False, PRODUCTION, 'keep'),
    ('舊網址後面多了東西', OLD + '?x=1', NEW, ISSUES, False, PRODUCTION, 'keep'),
    ('DEBUG、正式的 bundle id', OLD, NEW, ISSUES, True, PRODUCTION, 'keep'),
    ('DEBUG、正式的 bundle id、沒有內建', OLD, '', ISSUES, True, PRODUCTION, 'keep'),
    ('DEBUG、測試的 bundle id', OLD, NEW, ISSUES, True, TEST, 'remove'),
]
HARNESS = '''
import Foundation
enum Updater { static let urlKey = "updateURL" }
struct Case: Decodable { let stored, builtIn, issues, bundleId: String?; let isDebug: Bool }
@main struct Main {
    static func main() throws {
        let cases = try JSONDecoder().decode([Case].self, from: FileHandle.standardInput.readDataToEndOfFile())
        let out = cases.map { c -> String in
            switch ForkUpdateURL.action(stored: c.stored, builtIn: c.builtIn, issues: c.issues, isDebug: c.isDebug, bundleId: c.bundleId) {
            case .keep: return "keep"
            case .remove: return "remove"
            case .replace(let new): return new
            }
        }
        print(String(decoding: try JSONEncoder().encode(out), as: UTF8.self))
    }
}
'''


def check(name, ok, detail=''):
    print(f'{"PASS" if ok else "FAIL"} {name}' + (f'：{detail}' if detail else ''), flush=True)
    if not ok:
        failed.append(name)
    return ok


def stop(reason):
    print(f'停止：{reason}')
    sys.exit(2)


def run(*a, **k):
    return subprocess.run([str(x) for x in a], capture_output=True, text=True, **k)


def setting(domain):
    """存著的更新網址；沒有這個鍵是 None（跟空字串分開）"""
    p = run('/usr/bin/defaults', 'read', domain, KEY)
    if p.returncode == 0:
        return p.stdout[:-1]
    # 沒有這個鍵、沒有這個網域（macOS 27）、舊的寫法；其他訊息都算讀不到，不當成「沒有」
    said = p.stderr.strip()
    if said not in (f"Error: Could not find key '{KEY}' in domain '{domain}'.", f"Error: Domain '{domain}' not found.") \
            and not said.endswith(f'The domain/default pair of ({domain}, {KEY}) does not exist'):
        stop(f'讀不了 {domain} 的 {KEY}：{p.stderr.strip()}')
    return None


def decide(text, work):
    work.mkdir(parents=True, exist_ok=True)
    (work / 'ForkUpdateURL.swift').write_text(text)
    (work / 'Harness.swift').write_text(HARNESS)
    b = run('swiftc', '-swift-version', '5', '-parse-as-library', '-o', work / 'run', work / 'ForkUpdateURL.swift', work / 'Harness.swift')
    if b.returncode:
        stop(f'小程式編不起來：{b.stderr[-1500:]}')
    given = [dict(zip(('stored', 'builtIn', 'issues', 'isDebug', 'bundleId'), c[1:6])) for c in CASES]
    p = run(work / 'run', input=json.dumps(given))
    return json.loads(p.stdout)


def offline(out, control):
    text = SOURCE.read_text()
    updater = (ROOT / 'Sources/Shiyin/Services/Updater.swift').read_text()
    check('設定的鍵跟上游的 Updater.urlKey 一樣', f'static let urlKey = "{KEY}"' in updater)
    startup, model = (ROOT / 'Sources/Shiyin/Fork/ForkStartup.swift').read_text(), (ROOT / 'Sources/Shiyin/Store/AppModel.swift').read_text()
    check('在 ForkStartup.install 呼叫，早於自動檢查更新', re.search(r'^\s+ForkUpdateURL\.install\(\)', startup, re.M) is not None
          and 0 < model.find('ForkStartup.install(self)') < model.find('updater.scheduleAutomaticChecks()'))
    for case, got in zip(CASES, decide(text, out / 'offline')):
        check(f'離線：{case[0]} → {case[6]}', got == case[6], got)
    if not control:
        return
    breaks = {   # 每一種改壞，要有對應的那一列不符
        '不管是不是正式的 bundle id': ('if isDebug && bundleId == "com.weiwei.shiyin" { return .keep }', '', 'DEBUG、正式的 bundle id'),
        '只看開頭是不是舊 repo': ('trimmed(value).lowercased() == old.lowercased()', 'trimmed(value).lowercased().hasPrefix("https://github.com/edenq/shiyin/")', '舊 repo 的別的路徑'),
        '沒有內建時也刪掉': ('if !trimmed(builtIn).isEmpty { return .remove }', 'if true { return .remove }', '舊網址、沒有內建'),
        '不去空白': ('.trimmingCharacters(in: .whitespacesAndNewlines)', '', '前後有空白、換行'),
    }
    for n, (title, (a, b, row)) in enumerate(breaks.items()):
        if text.count(a) != 1:
            stop(f'ForkUpdateURL.swift 裡找不到「{a}」，失效對照要跟著改')
        got = dict(zip((c[0] for c in CASES), decide(text.replace(a, b), out / f'control{n}')))
        want = next(c[6] for c in CASES if c[0] == row)
        check(f'離線的失效對照：{title}，「{row}」判成不符', got[row] != want, f'{got[row]}（要 {want}）')


def seed(phase, app, domain, out):
    kind = phase.removesuffix('-off')
    path = app / 'Contents/Info.plist'
    info = plistlib.loads(path.read_bytes())
    if domain == PRODUCTION or info['CFBundleIdentifier'] != domain:
        stop(f'{app} 不是測試版（{info["CFBundleIdentifier"]}）')
    (out / 'production.json').write_text(json.dumps(setting(PRODUCTION)))
    info['ShiyinUpdateURL'] = '' if kind == 'nobuiltin' else NEW   # DEBUG 版原本是空的；builtin 跟發布的 DMG 一樣
    path.write_bytes(plistlib.dumps(info))
    signed = run('/usr/bin/codesign', '--force', '--sign', '-', '--identifier', domain, app)
    if signed.returncode:
        stop(f'重簽失敗：{signed.stderr}')
    value = CUSTOM if kind == 'custom' else OLD
    run('/usr/bin/defaults', 'write', domain, KEY, '-string', value)
    check(f'{phase}：測試網域存好更新網址', setting(domain) == value and info['ShiyinIssuesURL'] == ISSUES, value)


def app_phase(phase, ctl, pid, domain, out):
    kind, off = phase.removesuffix('-off'), phase.endswith('-off')
    path = out / f'state-{phase}.json'
    path.unlink(missing_ok=True)
    run(ctl, 'state', path)
    feed = ''
    for _ in range(50):
        time.sleep(0.1)
        try:
            feed = json.loads(path.read_text())['update']['feed']
            break
        except (OSError, ValueError, KeyError):
            pass
    stored, lines = setting(domain), []
    for _ in range(1 if kind == 'custom' or off else 5):   # log 要一下才查得到
        text = run('/usr/bin/log', 'show', '--last', '3m', '--info', '--style', 'compact', '--predicate',
                   f'processID == {pid} AND subsystem == "com.weiwei.shiyin" AND eventMessage CONTAINS "update feed"').stdout
        lines = [l for l in text.splitlines() if 'update feed' in l and 'Filtering' not in l]
        if lines:
            break
        time.sleep(1)
    want = {'builtin': (None, NEW, 1), 'nobuiltin': (NEW, NEW, 1), 'custom': (CUSTOM, CUSTOM, 0)}[kind]
    got = (stored, feed, len(lines))
    detail = f'存的 {stored!r}、state 的更新網址 {feed}、log {len(lines)} 行'
    if off:
        check(f'app 的失效對照（{kind}）：不呼叫時舊網址還在（判成不符）', got != want and got == (OLD, OLD, 0), detail)
    else:
        check(f'app（{kind}）：設定、更新網址、log 都對', got == want and all(LOG in l and 'http' not in l for l in lines), detail)
    run('/usr/bin/defaults', 'delete', domain, KEY)
    check('正式網域的更新網址前後相同', setting(PRODUCTION) == json.loads((out / 'production.json').read_text()))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('step', choices=['offline', 'seed', 'app'])
    ap.add_argument('phase', nargs='?', choices=['builtin', 'nobuiltin', 'custom', 'builtin-off', 'nobuiltin-off'])
    ap.add_argument('--out', type=Path, required=True)
    ap.add_argument('--app', type=Path)
    ap.add_argument('--ctl', type=Path)
    ap.add_argument('--pid', type=int)
    ap.add_argument('--domain')
    ap.add_argument('--control', action='store_true')
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    if a.step == 'offline':
        offline(a.out, a.control)
    elif not a.phase or not a.domain or not (a.app if a.step == 'seed' else a.ctl and a.pid):
        ap.error(f'{a.step} 的參數不對')
    elif a.step == 'seed':
        seed(a.phase, a.app, a.domain, a.out)
    else:
        app_phase(a.phase, a.ctl, a.pid, a.domain, a.out)
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
