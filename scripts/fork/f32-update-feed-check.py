#!/usr/bin/env python3
"""F32 更新網址從哪裡來（fork design §F32.4 AC-1、AC-2，check.sh 第 31 項）。不開 app。

用 swiftc 把 ForkUpdateFeed.swift 編兩次，存的、內建的網址各種組合逐列測：
  - 不帶 DEBUG（正式版）：一律用內建的，而且沒有去讀存的值；-O 也編一次，跟正式版一樣有最佳化
  - 帶 -D DEBUG：先用存的，沒有或只有空白才用內建的
也核對原始碼：Updater.feedURLString 只接到 ForkUpdateFeed；除了它和 DEBUG 的 setupdateurl，沒有別的地方用那個設定。
--control 加負對照：拿掉 #if DEBUG、不管存的值、或把讀設定的地方加回來，都要判成不符。
用法：python3 scripts/fork/f32-update-feed-check.py --out <資料夾> [--control]
exit 0 通過、1 不符、2 沒辦法跑。
"""
import argparse
import json
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCES = ROOT / 'Sources/Shiyin'
FEED, UPDATER = SOURCES / 'Fork/Update/ForkUpdateFeed.swift', SOURCES / 'Services/Updater.swift'
BUILT = 'https://github.com/Example/NewRepo/releases/latest/download/shiyin-update.json'
OTHER, LOCAL = 'https://updates.example.com/shiyin-update.json', 'http://127.0.0.1:18765/good.json'
# (名稱, 存的, 內建的, 正式版要的, DEBUG 版要的)
CASES = [
    ('沒有存、有內建', None, BUILT, BUILT, BUILT),
    ('存的是空的、有內建', '', BUILT, BUILT, BUILT),
    ('存的只有空白、有內建', ' \t\n', BUILT, BUILT, BUILT),
    ('存了別的網址、有內建', OTHER, BUILT, BUILT, OTHER),
    ('存了測試用的本機網址、有內建', LOCAL, BUILT, BUILT, LOCAL),
    ('存的前後有空白、有內建', f' {OTHER}\n', BUILT, BUILT, OTHER),
    ('存的跟內建的一樣', BUILT, BUILT, BUILT, BUILT),
    ('內建的前後有空白', None, f' {BUILT}\n', BUILT, BUILT),
    ('存了別的網址、沒有內建', OTHER, None, '', OTHER),
    ('存了別的網址、內建是空的', OTHER, '', '', OTHER),
    ('存了別的網址、內建只有空白', OTHER, ' \n', '', OTHER),
    ('都沒有', None, None, '', ''),
    ('都是空的', '', '', '', ''),
    ('都只有空白', ' ', '\t', '', ''),
]
HARNESS = '''
import Foundation
struct Case: Decodable { let stored, builtIn: String? }
struct Answer: Encodable { let url: String; let reads: Int }
@main struct Main {
    static func main() throws {
        let cases = try JSONDecoder().decode([Case].self, from: FileHandle.standardInput.readDataToEndOfFile())
        let out = cases.map { c -> Answer in
            var reads = 0
            func stored() -> String? { reads += 1; return c.stored }
            let url = ForkUpdateFeed.url(stored: stored(), builtIn: c.builtIn)
            return Answer(url: url, reads: reads)
        }
        print(String(decoding: try JSONEncoder().encode(out), as: UTF8.self))
    }
}
'''
RELEASE, OPTIMIZED, DEBUG = [], ['-O'], ['-D', 'DEBUG']
failed = []


def check(name, ok, detail=''):
    print(f'{"PASS" if ok else "FAIL"} {name}' + (f'：{detail}' if detail else ''), flush=True)
    if not ok:
        failed.append(name)


def stop(reason):
    print(f'停止：{reason}')
    sys.exit(2)


def answers(text, flags, work):
    """編好、逐列問；回傳 [(網址, 讀了幾次存的值)]"""
    work.mkdir(parents=True, exist_ok=True)
    (work / 'ForkUpdateFeed.swift').write_text(text)
    (work / 'Harness.swift').write_text(HARNESS)
    b = subprocess.run(['swiftc', '-swift-version', '5', '-parse-as-library', *flags, '-o', str(work / 'run'),
                        str(work / 'ForkUpdateFeed.swift'), str(work / 'Harness.swift')], capture_output=True, text=True)
    if b.returncode:
        raise RuntimeError(f'小程式編不起來：{b.stderr[-1500:]}')
    p = subprocess.run([str(work / 'run')], input=json.dumps([{'stored': c[1], 'builtIn': c[2]} for c in CASES]), capture_output=True, text=True)
    if p.returncode:
        raise RuntimeError(f'小程式跑不起來：{p.stderr[-500:]}')
    return [(a['url'], a['reads']) for a in json.loads(p.stdout)]


def code_only(text):
    """去掉註解。這幾個檔的字串裡沒有前面是空白的 //，網址的 :// 不受影響"""
    return re.sub(r'(^|\s)//[^\n]*', r'\1', text)


def source_problems(files):
    """{路徑: 內容} → 原始碼不對的地方"""
    bad = []
    updater = code_only(files['Services/Updater.swift'])
    body = re.search(r'static var feedURLString: String \{(.*?)\n    \}', updater, re.S)
    want = ('ForkUpdateFeed.url(stored: UserDefaults.standard.string(forKey: urlKey), '
            'builtIn: Bundle.main.object(forInfoDictionaryKey: "ShiyinUpdateURL") as? String)')
    if not body or body.group(1).strip() != want:
        bad.append('Updater.feedURLString 不是只接到 ForkUpdateFeed')
    if 'static let urlKey = "updateURL"' not in updater:
        bad.append('Updater.urlKey 改了')
    # 用到那個設定的地方：Updater 裡是宣告和 feedURLString 各一次，另外只有 DEBUG 的 setupdateurl
    uses = {}
    for path, text in files.items():
        text = code_only(text)
        n = len(re.findall(r'\burlKey\b' if path == 'Services/Updater.swift' else r'\bUpdater\.urlKey\b', text))
        n += len(re.findall(r'"updateURL"', text)) - (path == 'Services/Updater.swift')
        if n:
            uses[path] = n
    if uses != {'Services/Updater.swift': 2, 'Debug/DebugControl.swift': 1}:
        bad.append(f'用到設定 updateURL 的地方不對：{uses}')
    control = files['Debug/DebugControl.swift']
    if not control.lstrip().startswith('#if DEBUG') and '#if DEBUG' not in control[:control.find('Updater.urlKey')]:
        bad.append('setupdateurl 不在 #if DEBUG 裡')
    return bad


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', type=Path, required=True)
    ap.add_argument('--control', action='store_true')
    a = ap.parse_args()
    text = FEED.read_text()
    files = {str(p.relative_to(SOURCES)): p.read_text() for p in sorted(SOURCES.rglob('*.swift'))}
    jobs = {'正式版': (text, RELEASE, False), '正式版（-O）': (text, OPTIMIZED, False), 'DEBUG 版': (text, DEBUG, True)}
    controls = {}
    if a.control:
        gate, custom = re.search(r'^ *#if DEBUG\n(.*?)^ *#endif\n', text, re.S | re.M), 'if !custom.isEmpty { return custom }'
        if not gate or text.count(custom) != 1:
            stop('ForkUpdateFeed.swift 的寫法變了，負對照要跟著改')
        controls = {
            '拿掉 #if DEBUG，正式版': (text.replace(gate.group(0), gate.group(1)), RELEASE, False),
            '讀了再丟掉，正式版': (text.replace(gate.group(0), '        _ = stored()\n' + gate.group(0)), RELEASE, False),
            '不管存的值，DEBUG 版': (text.replace(custom, ''), DEBUG, True),
        }
    everything = {**jobs, **controls}
    with ThreadPoolExecutor(3) as pool:
        futures = {name: pool.submit(answers, job[0], job[1], a.out / f'build{n}') for n, (name, job) in enumerate(everything.items())}
        try:
            got = {name: f.result() for name, f in futures.items()}
        except (RuntimeError, OSError, ValueError) as e:
            stop(e)
    for name, (_, _, debug) in jobs.items():
        for case, (url, reads) in zip(CASES, got[name]):
            want = case[4 if debug else 3]
            check(f'{name}：{case[0]}', url == want and (debug or reads == 0), f'{url or "沒有網址"}' + ('' if debug else f'，讀設定 {reads} 次'))
    problems = source_problems(files)
    check('原始碼：feedURLString 只接到 ForkUpdateFeed，沒有別的地方讀那個設定', not problems, '；'.join(problems))
    every = {c[0] for c in CASES}
    stored_url = {c[0] for c in CASES if c[3] != c[4]}   # 存了別的網址的那幾列
    want = {'拿掉 #if DEBUG，正式版': (stored_url, every), '讀了再丟掉，正式版': (set(), every), '不管存的值，DEBUG 版': (stored_url, set())}
    for name, (_, _, debug) in controls.items():
        url = {c[0] for c, g in zip(CASES, got[name]) if g[0] != c[4 if debug else 3]}
        read = {c[0] for c, g in zip(CASES, got[name]) if g[1] and not debug}
        check(f'負對照：{name}判成不符', (url, read) == want[name] and bool(url or read),
              f'網址不對 {len(url)} 列（要 {len(want[name][0])}）、不該讀設定卻讀了 {len(read)} 列（要 {len(want[name][1])}）')
    if a.control:
        settings = files['Views/SettingsView.swift'] + '\n@AppStorage(Updater.urlKey) private var updateURL = ""\n'
        old = files['Services/Updater.swift'].replace('ForkUpdateFeed.url(stored: ', 'pick(')
        check('負對照：設定頁又用那個設定判成不符', bool(source_problems({**files, 'Views/SettingsView.swift': settings})))
        check('負對照：Updater 不經過 ForkUpdateFeed 判成不符', bool(source_problems({**files, 'Services/Updater.swift': old})))
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
