#!/usr/bin/env python3
"""isolation-check.py 本身的回歸測試（fork design §F0.3）。

在暫存資料夾建小的 git repo（基準 tag `base`：Sources/Probe.swift、Sources/Keep.swift、scripts/tool.sh），
每個情境改一份複本，用 `isolation-check.py --root <複本> --base base` 跑：
  - 正對照：沒改、只加 fork 的新檔、加了標記的接點 → exit 0
  - 負對照：沒標記的修改、已 stage 的改名（R100）、已 commit 的改名、改名又改內容、刪檔、換成連結（type change）、
    改名的上游腳本 → exit 1
  - 拿掉上游的程式（DF36）：登記檔、行、零殘留、--write、--register-removal
  - 由 fork 接管（ownedFiles，F28）：門檻、不能接管的檔、設計文件的清單，以及接管之後其他檢查照掃
  - git 沒列出行的改動（REV-STATS P2-1）：.gitattributes、NUL、textconv、git 看不到的改動都不能當成沒改
不碰專案的 repo、不改 git 設定（commit 用 -c 帶名字）。用法：python3 scripts/fork/isolation-check-test.py [-v]
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

# ISOLATION_CHECK=<別的版本的 isolation-check.py>：拿舊版跑同樣的情境，看舊版漏掉哪些
CHECK = os.environ.get('ISOLATION_CHECK') or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'isolation-check.py')
VERBOSE = '-v' in sys.argv


def each(fn, cases):
    """每個情境用自己的 repo、互不影響：8 個同時跑，照原本的順序印。fn 回傳 (對不對, 要印的行)；回傳失敗的個數"""
    failures = 0
    with ThreadPoolExecutor(8) as pool:
        for ok, out in pool.map(lambda c: fn(*c), cases):
            failures += not ok
            print('\n'.join(out))
    return failures


def details(out, ok, bad=()):
    """不符（或 -v）時列出檢查報的問題"""
    if ok and not VERBOSE:
        return []
    return ['       ' + l for l in [*bad, *([l for l in out.splitlines() if l.startswith('  - ')] or out.splitlines()[-3:])]]


def git(repo, *args):
    return subprocess.run(['git', '-c', 'user.name=isolation-test', '-c', 'user.email=isolation-test@example.invalid',
                           '-c', 'commit.gpgsign=false', '-c', 'tag.gpgsign=false', *args],
                          cwd=repo, capture_output=True, text=True, check=True).stdout


def mv(repo, src, dst):
    os.makedirs(os.path.dirname(os.path.join(repo, dst)), exist_ok=True)
    git(repo, 'mv', src, dst)


def write(repo, path, text):
    full = os.path.join(repo, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, 'w', encoding='utf-8') as fh:
        fh.write(text)


def make_base(root):
    repo = os.path.join(root, 'base')
    os.makedirs(repo)
    git(repo, 'init', '-q', '-b', 'main')
    write(repo, 'Sources/Probe.swift', 'func probe() {\n    print("keep")\n}\n' + ''.join(f'// line {i}\n' for i in range(20)))
    write(repo, 'Sources/Keep.swift', 'func keep() {}\n')
    write(repo, 'scripts/tool.sh', '#!/bin/sh\necho tool\n')
    manifest = {'upstream': {'base': {'tag': 'base'}}, 'rules': {},
                'features': {'F2': {'forkFiles': [], 'symbols': [], 'upstreamFiles': [], 'markers': []}}}
    write(repo, 'docs/fork/manifest.json', json.dumps(manifest, indent=2) + '\n')
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', 'base')
    git(repo, 'tag', 'base')
    return repo


def run(repo, *extra, **env):
    r = subprocess.run([sys.executable, CHECK, '--root', repo, '--base', 'base', *extra], capture_output=True, text=True, env={**os.environ, **env})
    return r.returncode, r.stdout + r.stderr


def scenario_clean(repo):
    pass


def scenario_new_fork_file(repo):
    write(repo, 'Sources/Shiyin/Fork/New.swift', 'func forkOnly() {}\n')
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', 'fork file')


def scenario_marked_hook(repo):
    path = os.path.join(repo, 'Sources/Probe.swift')
    text = open(path, encoding='utf-8').read().replace('    print("keep")\n', '    print("keep")\n    forkHook()   // MA-FORK(F2)\n')
    write(repo, 'Sources/Probe.swift', text)
    run(repo, '--write')   # manifest 的 markers 照程式寫，下一次不加參數的才是檢查


def scenario_many_hooks(repo):
    """2026-12-22 起不設行數上限（DF35）：120 行標了接點的改動照樣通過"""
    path = os.path.join(repo, 'Sources/Probe.swift')
    hooks = ''.join(f'    forkHook{i}()   // MA-FORK(F2)\n' for i in range(120))
    write(repo, 'Sources/Probe.swift', open(path, encoding='utf-8').read().replace('    print("keep")\n', '    print("keep")\n' + hooks))
    run(repo, '--write')


def scenario_unmarked_edit(repo):
    path = os.path.join(repo, 'Sources/Probe.swift')
    write(repo, 'Sources/Probe.swift', open(path, encoding='utf-8').read().replace('print("keep")', 'print("changed")'))


def scenario_staged_rename(repo):
    mv(repo, 'Sources/Probe.swift', 'Sources/Shiyin/Fork/Moved.swift')


def scenario_committed_rename(repo):
    mv(repo, 'Sources/Probe.swift', 'Sources/Shiyin/Fork/Moved.swift')
    git(repo, 'commit', '-q', '-m', 'move')


def scenario_rename_and_edit(repo):
    mv(repo, 'Sources/Probe.swift', 'Sources/Shiyin/Fork/Moved.swift')
    path = os.path.join(repo, 'Sources/Shiyin/Fork/Moved.swift')
    write(repo, 'Sources/Shiyin/Fork/Moved.swift', open(path, encoding='utf-8').read() + 'func extra() {}\n')
    git(repo, 'add', '-A')


def scenario_delete(repo):
    git(repo, 'rm', '-q', 'Sources/Keep.swift')
    git(repo, 'commit', '-q', '-m', 'delete')


def scenario_type_change(repo):
    os.remove(os.path.join(repo, 'Sources/Keep.swift'))
    os.makedirs(os.path.join(repo, 'Sources/Shiyin/Fork'), exist_ok=True)
    write(repo, 'Sources/Shiyin/Fork/Keep.swift', 'func keep() {}\n')
    os.symlink('Shiyin/Fork/Keep.swift', os.path.join(repo, 'Sources/Keep.swift'))
    git(repo, 'add', '-A')


def scenario_script_rename(repo):
    mv(repo, 'scripts/tool.sh', 'scripts/fork/tool.sh')
    git(repo, 'commit', '-q', '-m', 'move script')


UPSTREAM_DEBUG = '''enum DebugControl {
    static func handle(_ args: [String]) {
        guard let name = args.first else { return }
        switch name {
%s
        default: break
        }
    }
}
'''
FORK_DEBUG = '''enum ForkDebug {
    static let commands: Set<String> = [%s]
    static let shadowed: Set<String> = [%s]
    static func intercept(_ args: [String]) -> Bool { commands.contains(args[0]) }
}
'''
FORK_HANDLER = '''enum MuteDebug {
    static func handle(_ args: [String]) -> Bool {
        switch args[0] {
%s
        default: return false
        }
        return true
    }
}
'''


def debug_repo(root, name, upstream, handler='        case "micmute": break', commands=('micmute',), shadowed=(), edit=None):
    """上游 DebugControl 的 switch 本體是 upstream；fork 加接點、ForkDebug（commands、shadowed）、MuteDebug（handler）；
    edit 是 (上游的字, 換成什麼)：fork 改上游的 DebugControl，拿掉的行照規定登記"""
    repo = os.path.join(root, name)
    os.makedirs(repo)
    git(repo, 'init', '-q', '-b', 'main')
    write(repo, 'Sources/Shiyin/Debug/DebugControl.swift', UPSTREAM_DEBUG % upstream)
    manifest = {'upstream': {'base': {'tag': 'base'}}, 'rules': {},
                'features': {'F0': {'forkFiles': [], 'symbols': [], 'upstreamFiles': [], 'markers': [],
                                    'debugCommands': list(commands)}}}
    write(repo, 'docs/fork/manifest.json', json.dumps(manifest, indent=2) + '\n')
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', 'base')
    git(repo, 'tag', 'base')
    path = os.path.join(repo, 'Sources/Shiyin/Debug/DebugControl.swift')
    text = open(path, encoding='utf-8').read().replace('else { return }\n', 'else { return }\n        if ForkDebug.intercept(args) { return }   // MA-FORK(F0)\n', 1)
    if edit:
        assert text.count(edit[0]) == 1
        text = text.replace(*edit)
    write(repo, 'Sources/Shiyin/Debug/DebugControl.swift', text)
    quote = lambda xs: ', '.join(f'"{x}"' for x in xs)
    write(repo, 'Sources/Shiyin/Fork/Debug/ForkDebug.swift', FORK_DEBUG % (quote(commands), quote(shadowed)))
    write(repo, 'Sources/Shiyin/Fork/Mute/MuteDebug.swift', FORK_HANDLER % handler)
    if edit:
        run(repo, '--register-removal', 'F0', 'Sources/Shiyin/Debug/DebugControl.swift')
    run(repo, '--write')
    return repo


# (名稱, 上游 switch 的本體, 其他參數, 預期 exit)
DEBUG_CASES = [
    ('debug-ok', '        case "state": break', {}, 0),
    ('debug-shadowed-ok', '        case "state", "windowshot": break',
     {'handler': '        case "micmute", "windowshot": break', 'commands': ('micmute', 'windowshot'), 'shadowed': ('windowshot',)}, 0),
    ('debug-comment-only', '        // case "micmute": 以前的寫法\n        case "state": break /* "micmute" */', {}, 0),
    ('debug-where-ok', '        case "model" where args.count > 2: break', {}, 0),
    ('clash-spaced', '        case "state", "micmute": break', {}, 1),
    ('clash-compact', '        case "state","micmute": break', {}, 1),
    ('clash-multiline', '        case "state",\n             "micmute": break', {}, 1),
    ('clash-comment-between', '        case "state", /* 舊的 */ "micmute": break', {}, 1),
    ('clash-where', '        case "state", "micmute" where args.count > 1: break', {}, 1),
    ('clash-if-compare', '        case "state":\n            if name == "micmute" { break }', {}, 1),
    ('clash-unknown-pattern', '        case let x where x.hasPrefix("mic"): break', {}, 1),
    # REV-HK-2 P2-2：where 裡的閉包、三元運算不能讓掃描提早結束（Codex 的兩個反例在前兩個）
    ('clash-where-closure-ternary', '        case "state" where [true].contains { $0 ? true : false }: break\n        case "micmute": break', {}, 1),
    ('clash-where-iife-ternary', '        case "state" where { true ? true : false }(): break\n        case "micmute": break', {}, 1),
    ('clash-where-nested-closure', '        case "state" where [[1]].contains { $0.contains { $0 > 0 } }: break\n        case "micmute": break', {}, 1),
    ('clash-where-interpolation', '        case "state" where "\\(args.count > 1 ? 1 : 0)" == "1": break\n        case "micmute": break', {}, 1),
    ('clash-where-ternary-bare', '        case "state" where args.count > 1 ? true : false: break\n        case "micmute": break', {}, 1),
    ('clash-after-body-closure', '        case "state":\n            let f = { (x: Bool) -> Int in x ? 1 : 0 }\n            _ = f(true)\n        case "micmute": break', {}, 1),
    ('where-optional-chaining', '        case "state" where args.first?.isEmpty == false: break', {}, 1),
    ('switch-end-midline', '        case "state": break', {'handler': '        case "micmute":\n            switch args[0] { case "micmute": break; default: break }'}, 1),
    ('body-ternary-ok', '        case "state":\n            let x = args.count > 1 ? 1 : 0\n            _ = x', {}, 0),
    ('body-closure-ok', '        case "state":\n            let f = { (x: Bool) -> Int in x ? 1 : 0 }\n            _ = f(true)\n        case "info": break', {}, 0),
    ('where-dict-ok', '        case "state" where ["a": 1]["a"] == 1: break', {}, 0),
    # F28：接點行照讀。改過的那一行結尾是 {，不能當成少一個大括號；接點行裡的指令名稱也要算
    ('hook-open-brace-ok', '        case "state":\n            if args.count > 1 {\n                _ = 1\n            }\n        case "info": break',
     {'edit': ('            if args.count > 1 {', '            if args.count > 2 {   // MA-FORK(F0)')}, 0),
    ('clash-in-hook-line', '        case "state": break\n        case "info": break',
     {'edit': ('        case "info": break', '        case "micmute": break   // MA-FORK(F0)')}, 1),
    ('fork-compact-ok', '        case "state": break',
     {'handler': '        case "micmute","tagui": break', 'commands': ('micmute', 'tagui')}, 0),
    ('fork-spaced-unlisted', '        case "state": break', {'handler': '        case "micmute", "state": break'}, 1),
    ('fork-compact-unlisted', '        case "state": break', {'handler': '        case "micmute","state": break'}, 1),
    ('fork-multiline-unlisted', '        case "state": break', {'handler': '        case "micmute",\n             "state": break'}, 1),
    ('fork-unknown-pattern', '        case "state": break', {'handler': '        case "micmute": break\n        case let x where x.hasPrefix("ma"): break'}, 1),
]

CASES = [
    ('clean', scenario_clean, 0),
    ('new-fork-file', scenario_new_fork_file, 0),
    ('marked-hook', scenario_marked_hook, 0),
    ('many-hooks', scenario_many_hooks, 0),
    ('unmarked-edit', scenario_unmarked_edit, 1),
    ('staged-rename', scenario_staged_rename, 1),
    ('committed-rename', scenario_committed_rename, 1),
    ('rename-and-edit', scenario_rename_and_edit, 1),
    ('delete', scenario_delete, 1),
    ('type-change-symlink', scenario_type_change, 1),
    ('script-rename', scenario_script_rename, 1),
]


# ---------- F16 的靜態檢查（fork design §F16.7）：不經過 git，直接呼叫 check_voice_writes ----------
VOICE_CASES = [
    # (名稱, 檔, 內容, 預期抓到幾個)
    ('voice-call', 'Sources/Shiyin/Store/AppModel.swift', 'func f() { try db.learnVoiceprint(id, idx: 1, name: "A") }', 1),
    ('voice-multiline', 'Sources/Shiyin/Store/AppModel.swift', 'func f() { try db\n    .learnVoiceprint(id, idx: 1, name: "A") }', 1),
    ('voice-method-ref', 'Sources/Shiyin/Store/AppModel.swift', 'func f() { let g = db.learnVoiceprint }', 1),
    ('voice-store', 'Sources/Shiyin/Fork/X.swift', 'func f() { try AppDatabase.forkStoreVoiceprint(db, meetingId: 1, idx: 1, personId: 1) }', 1),
    ('voice-sql-lower', 'Sources/Shiyin/Fork/X.swift', 'func f() { try db.execute(sql: "insert into voiceprints (a) values (1)") }', 1),
    ('voice-sql-quoted', 'Sources/Shiyin/Fork/X.swift', 'func f() { try db.execute(sql: "INSERT OR REPLACE INTO \\"voiceprints\\" (a) VALUES (1)") }', 1),
    ('voice-sql-schema', 'Sources/Shiyin/Fork/X.swift', 'func f() { try db.execute(sql: """\n REPLACE INTO "main"."voiceprints" (a) VALUES (1)\n """) }', 1),
    ('voice-sql-bracket', 'Sources/Shiyin/Fork/X.swift', 'func f() { try db.execute(sql: "INSERT INTO [voiceprints] (a) VALUES (1)") }', 1),
    ('voice-sql-inline-comment', 'Sources/Shiyin/Fork/X.swift', 'func f() { try db.execute(sql: "INSERT /* 新樣本 */ INTO voiceprints (a) VALUES (1)") }', 1),
    ('voice-sql-line-comment', 'Sources/Shiyin/Fork/X.swift', 'func f() { try db.execute(sql: """\n INSERT -- 新樣本\n INTO voiceprints (a) VALUES (1)\n """) }', 1),
    ('voice-ok-comment', 'Sources/Shiyin/Fork/X.swift', '// db.learnVoiceprint(…)\nfunc f() { /* storeVoiceprint */ }', 0),
    ('voice-ok-string', 'Sources/Shiyin/Fork/X.swift', 'func f() { let s = "learnVoiceprint" }', 0),
    ('voice-ok-other-table', 'Sources/Shiyin/Fork/X.swift', 'func f() { try db.execute(sql: "INSERT INTO voiceprints_backup (a) VALUES (1); INSERT INTO ma_voiceprint_source (a) VALUES (1); INSERT INTO \\"main\\".\\"voiceprints_old\\" (a) VALUES (1)") }', 0),
    ('voice-ok-allowed', 'Sources/Shiyin/Fork/Voiceprints/LearnGate.swift', 'enum E { static func store() { try AppDatabase.forkStoreVoiceprint(db, meetingId: 1, idx: 1, personId: 1) } }', 0),
    ('voice-wrong-func', 'Sources/Shiyin/Fork/Voiceprints/LearnGate.swift', 'enum E { static func other() { try AppDatabase.forkStoreVoiceprint(db, meetingId: 1, idx: 1, personId: 1) } }', 1),
]


# ---------- 拿掉上游的程式（fork design §F0.3、DF36） ----------
# 字樣、檔名都是虛構的：這支測試也在 F27 零殘留的掃描範圍裡，不要寫真的字樣、也不要為它加例外
LINES = 'Sources/Lines.swift'    # 第 n 行是「let vn = n」，刪哪幾行一看就知道
BLOCKS = 'Sources/Blocks.swift'  # 前後都是相同的 }（GuideView 的形狀）：6-9 是要拿掉的區塊，3-5 是緊接在上面的另一段
BLOCKS_TEXT = '''func blocks() {
    if first { a() }
    if second {
        bravo(withTheSameLongArgumentList: true)
    }
    // RemovedFoo
    if third {
        delta(withTheSameLongArgumentList: true)
    }
}
'''
# -U0 時 git 先把檔尾相同的部分以 1024 位元組為單位略過，切點落在區塊最後那個 } 前面時，範圍就會往上偏一行：
# 從那個 } 到檔尾補成 1000 位元組，讓切點落在上一行相同的部分裡
BLOCKS_TEXT += '// tail ' + '-' * (1000 - len('    }\n}\n// tail \n')) + '\n'
BIG = 'Sources/Big.swift'        # 140 行：30% 是 42 行
SMALL = 'Sources/Small.swift'    # 60 行：30% 是 18 行，另一個條件是至少 40 行
DENIED = 'Sources/Shiyin/Capture/Recorder.swift'   # 在不能接管的清單裡，60 行
BYTES = 'scripts/bytes.sh'       # 第 2 行有一個不是 UTF-8 的位元組
MOVED = ''.join(f'// moved line {i}: some content that is long enough to be recognised\n' for i in range(30))


def removal_repo(root):
    repo = os.path.join(root, 'removal-base')
    os.makedirs(repo)
    git(repo, 'init', '-q', '-b', 'main')
    write(repo, LINES, ''.join(f'let v{i} = {i}\n' for i in range(1, 41)))
    write(repo, BLOCKS, BLOCKS_TEXT)
    write(repo, 'Sources/Gone.swift', MOVED)
    write(repo, 'Sources/Only.swift', 'let only = 1\nlet more = 2\n')
    write(repo, 'tools/helper.py', 'print("helper")\n')
    write(repo, BIG, ''.join(f'let b{i} = {i}\n' for i in range(1, 141)))
    write(repo, SMALL, ''.join(f'let s{i} = {i}\n' for i in range(1, 61)))
    write(repo, DENIED, ''.join(f'let r{i} = {i}\n' for i in range(1, 61)))
    os.makedirs(os.path.join(repo, 'scripts'))
    with open(os.path.join(repo, BYTES), 'wb') as fh:
        fh.write(b'let a = 1\nlet b = "\xff"\nlet c = 3\n')
    write(repo, 'Resources/icon.png', 'PNG\0old')
    write(repo, 'tools/other.py', 'print("other")\n')
    write(repo, 'scripts/windows/pack.ps1', '# RemovedFoo\n')
    write(repo, 'docs/fork/manifest.json', json.dumps({'upstream': {'base': {'tag': 'base'}}, 'rules': {}, 'features': {
        f: {'forkFiles': [], 'symbols': [], 'upstreamFiles': [], 'markers': []} for f in ('F2', 'F3')}}, indent=2) + '\n')
    git(repo, 'add', '-A')
    git(repo, 'commit', '-q', '-m', 'base')
    git(repo, 'tag', 'base')
    return repo


def read(repo, path):
    return open(os.path.join(repo, path), encoding='utf-8').read()


def edit(repo, path, drop=(), after=None, put=None):
    """拿掉基準的 drop 這幾行；after：{行號: 接在後面的文字}；put：{行號: 換成的文字}"""
    out = []
    for n, line in enumerate(git(repo, 'show', f'base:{path}').split('\n')[:-1], 1):
        if put and n in put:
            out.append(put[n])
        elif n not in drop:
            out.append(line)
        if after and n in after:
            out.append(after[n])
    write(repo, path, '\n'.join(out) + '\n')


def change(repo, fn):
    m = json.loads(read(repo, 'docs/fork/manifest.json'))
    fn(m['features'])
    write(repo, 'docs/fork/manifest.json', json.dumps(m, indent=2) + '\n')


def lines(repo, *items, fid='F2'):
    """手動寫登記，不靠 --register-removal：(檔, 起, 迄)"""
    def fn(feats):
        r = feats[fid].setdefault('removed', {}).setdefault('lines', [])
        for path, a, b in items:
            r.append({'file': path, 'base': f'{a}-{b}', 'first': git(repo, 'show', f'base:{path}').split('\n')[a - 1].strip()})
    change(repo, fn)


def removed(repo, fid='F2', **keys):
    change(repo, lambda feats: feats[fid].setdefault('removed', {}).update(keys))


def rm(repo, path):
    os.remove(os.path.join(repo, path))


HOOK = 'forkHook()   // MA-FORK(F2)'
HOOK3 = 'otherHook()   // MA-FORK(F3)'


def files_only(delete, listed, fid='F2'):
    def setup(repo):
        for path in delete:
            rm(repo, path)
        removed(repo, fid, files=listed)
    return setup


def r_two_features(repo):
    files_only(['Sources/Gone.swift'], ['Sources/Gone.swift'])(repo)
    removed(repo, 'F3', files=['Sources/Gone.swift'])


def r_moved(repo):
    mv(repo, 'Sources/Gone.swift', 'Sources/Shiyin/Fork/Moved.swift')
    removed(repo, files=['Sources/Gone.swift'])


def r_dir_instead(repo):
    rm(repo, 'Sources/Gone.swift')
    os.makedirs(os.path.join(repo, 'Sources/Gone.swift'))
    removed(repo, files=['Sources/Gone.swift'])


def r_file_and_lines(repo):
    files_only(['Sources/Gone.swift'], ['Sources/Gone.swift'])(repo)
    lines(repo, ('Sources/Gone.swift', 1, 2))


def cut(drop, *listed, after=None, put=None, path=LINES):
    """拿掉行、更新接點、登記 listed"""
    def setup(repo):
        edit(repo, path, drop, after, put)
        run(repo, '--write')
        if listed:
            lines(repo, *[(path, a, b) for a, b in listed])
    return setup


def r_wrong_first(repo):
    cut({5, 6}, (5, 6))(repo)
    change(repo, lambda feats: feats['F2']['removed']['lines'][0].update(first='let v6 = 6'))


def r_two_owners(repo):
    """上下兩個功能各登記相鄰的一段；git 報成一整段"""
    edit(repo, BLOCKS, set(range(3, 10)))
    lines(repo, (BLOCKS, 6, 9))
    lines(repo, (BLOCKS, 3, 5), fid='F3')


def r_overlap(repo):
    r_two_owners(repo)
    change(repo, lambda feats: feats['F3']['removed']['lines'][0].update(base='3-6'))


def r_unknown_key(repo):
    removed(repo, extra=[])


def absent(place, text='x RemovedFoo x\n', allow=()):
    def setup(repo):
        write(repo, place, text)
        removed(repo, absent=['RemovedFoo'], absentAllow=[{'file': f, 'text': w, 'why': '測試'} for f, w in allow])
        # 基準的 Blocks.swift 本來就有這個字樣：拿掉
        edit(repo, BLOCKS, set(range(6, 10)))
        lines(repo, (BLOCKS, 6, 9))
    return setup


def register(repo, *args):
    """跑 --register-removal，回傳 (exit, manifest 有沒有變, 輸出)"""
    before = read(repo, 'docs/fork/manifest.json')
    code, out = run(repo, '--register-removal', *args)
    return code, before != read(repo, 'docs/fork/manifest.json'), out


def expect(label, got, want):
    return [] if got == want else [f'{label}：{got}（預期 {want}）']


def r_write_keeps(repo):
    edit(repo, LINES, {5, 6})
    code, _ = run(repo, '--write')
    return expect('--write 也要報錯', code, 1) + expect('removed 沒被寫進去', '"removed"' in read(repo, 'docs/fork/manifest.json'), False)


def r_register(repo):
    edit(repo, LINES, {5, 6, 20})
    rm(repo, 'Sources/Gone.swift')
    rm(repo, 'tools/helper.py')
    code, changed, out = register(repo, 'F2', LINES, 'Sources/Gone.swift', 'tools/helper.py')
    f = json.loads(read(repo, 'docs/fork/manifest.json'))['features']['F2']
    bad = expect('exit、有寫', (code, changed), (0, True))
    bad += expect('範圍', [(e['base'], e['first']) for e in f['removed']['lines']], [('5-6', 'let v5 = 5'), ('20-20', 'let v20 = 20')])
    bad += expect('整個檔', f['removed']['files'], ['Sources/Gone.swift', 'tools/helper.py'])
    bad += expect('印出內容給審查看', 'let v6 = 6' in out, True)
    run(repo, '--write')   # 沒有接點、只有登記的檔不能被 --write 從 upstreamFiles 清掉
    return bad + expect('upstreamFiles', json.loads(read(repo, 'docs/fork/manifest.json'))['features']['F2']['upstreamFiles'], [LINES])


def r_register_other_hook(repo):
    """旁邊是別的功能的接點：只給檔名時不寫那一段，其他段照寫"""
    cut({5, 30}, after={4: HOOK3})(repo)
    code, changed, out = register(repo, 'F2', LINES)
    got = [e['base'] for e in json.loads(read(repo, 'docs/fork/manifest.json'))['features']['F2']['removed']['lines']]
    return expect('exit、有寫', (code, changed), (1, True)) + expect('只寫 30', got, ['30-30']) + expect('提示明寫範圍', f'{LINES}:5-5' in out, True)


def r_register_explicit(repo):
    bad = r_register_other_hook(repo)
    return bad + expect('明寫範圍', register(repo, 'F2', f'{LINES}:5-5')[:2], (0, True))


def r_register_rejects(repo):
    """參數不對：exit 2、manifest 不變（一個不對，其他對的也不寫）"""
    edit(repo, LINES, {5, 6})
    bad = []
    for args in (['F2'], ['F9', LINES], ['F2', 'Sources'], ['F2', 'Sources/'], ['F2', 'Sources/*.swift'], ['F2', f'{LINES}:5-7'], ['F2', f'{LINES}:6-5'],
                 ['F2', 'Sources/Only.swift'], ['F2', LINES, 'Sources/None.swift'], ['F2', 'tools/other.py']):
        bad += expect(' '.join(args), register(repo, *args)[:2], (2, False))
    lines(repo, (LINES, 5, 5), fid='F3')
    return bad + expect('別的功能登記過的行', register(repo, 'F2', f'{LINES}:5-6')[:2], (2, False))


# ---------- git 沒有列出行的改動（fork design §F0.3、REV-STATS P2-1） ----------
UNLISTED = f'{LINES}（基準第 5-6 行）：拿掉、換掉了上游的 2 行'
UNSEEN = f'{LINES}：內容跟基準不同，但 git diff 列出來的行對不起來'


def hidden(setup, says, attrs='', config=()):
    """改 .gitattributes、暫存 repo 自己的 git 設定，再做 setup；輸出要有 says（失敗的原因要對）"""
    def go(repo):
        if attrs:
            write(repo, '.gitattributes', attrs + '\n')
        for key, value in config:
            git(repo, 'config', key, value)
        bad = setup(repo) or []
        return bad + expect(f'輸出有「{says}」', says in run(repo)[1], True)
    return go


def nul(*listed):
    """刪 5-6，另一行（接點）裡有 NUL：git 把整個檔當成二進位檔"""
    return cut({5, 6}, *listed, put={30: 'let v30 = "\0"   // MA-FORK(F2)'})


def h_crlf(repo):
    path = os.path.join(repo, LINES)
    data = open(path, 'rb').read()
    with open(path, 'wb') as fh:
        fh.write(data.replace(b'\n', b'\r\n'))


def h_assume_unchanged(repo):
    git(repo, 'update-index', '--assume-unchanged', LINES)
    edit(repo, LINES, {5, 6})


def unseen_bytes(path, old, new):
    """git 看不到（assume-unchanged）的情況下換掉檔裡的位元組"""
    def setup(repo):
        git(repo, 'update-index', '--assume-unchanged', path)
        full = os.path.join(repo, path)
        data = open(full, 'rb').read()
        assert data.count(old) >= 1
        with open(full, 'wb') as fh:
            fh.write(new.join(data.rsplit(old, 1)))
    return setup


def h_write_refused(repo):
    """看不出行的時候 --write、--register-removal 都不能動 manifest（原本的接點不能被拿掉）"""
    cut((), after={4: HOOK})(repo)
    git(repo, 'commit', '-qam', 'hook')
    h_assume_unchanged(repo)
    before = read(repo, 'docs/fork/manifest.json')
    bad = expect('--write 的 exit', run(repo, '--write')[0], 1) + expect('manifest 不變', read(repo, 'docs/fork/manifest.json') == before, True)
    return bad + expect('--register-removal', register(repo, 'F2', LINES)[:2], (2, False))


def h_chmod(repo):
    os.chmod(os.path.join(repo, LINES), 0o755)


def h_chmod_and_cut(repo):
    h_chmod(repo)
    edit(repo, LINES, {5, 6})


def h_user_config(repo):
    """使用者的 git 設定、GIT_DIFF_OPTS 不影響結果：-U0 會把這個區塊報偏一行"""
    for key, value in (('diff.context', '0'), ('diff.interHunkContext', '9'), ('diff.algorithm', 'patience'), ('diff.indentHeuristic', 'false'),
                       ('diff.noprefix', 'true'), ('diff.suppressBlankEmpty', 'true'), ('diff.renames', 'copies'), ('color.ui', 'always')):
        git(repo, 'config', key, value)
    cut(set(range(6, 10)), (6, 9), path=BLOCKS)(repo)
    return expect('GIT_DIFF_OPTS=-u0', run(repo, GIT_DIFF_OPTS='-u0', GIT_EXTERNAL_DIFF='true')[0], 0)


def h_moved(repo):
    """標成 -diff 的檔搬走又大改：照樣認得出是搬家"""
    mv(repo, 'Sources/Gone.swift', 'Sources/Shiyin/Fork/Moved.swift')
    moved = read(repo, 'Sources/Shiyin/Fork/Moved.swift').split('\n')
    write(repo, 'Sources/Shiyin/Fork/Moved.swift', '\n'.join(moved[10:]))
    removed(repo, files=['Sources/Gone.swift'])


def s_last_newline(repo):
    """git 看得到的：最後一行換成沒有換行的接點，登記了就通過"""
    cut((), (40, 40), put={40: HOOK})(repo)
    write(repo, LINES, read(repo, LINES)[:-1])


def s_not_utf8(repo):
    """git 看得到的：不是 UTF-8 的那一行換成接點，照樣用指令登記得起來"""
    write(repo, BYTES, 'let a = 1\n' + HOOK + '\nlet c = 3\n')
    run(repo, '--write')
    return expect('--register-removal', register(repo, 'F2', BYTES)[:2], (0, True))


HIDDEN_CASES = [
    ('hidden-text', hidden(cut({5, 6}), UNLISTED), 1),
    ('hidden-attr-nodiff', hidden(cut({5, 6}), UNLISTED, '*.swift -diff'), 1),
    ('hidden-attr-binary', hidden(cut({5, 6}), UNLISTED, '*.swift binary'), 1),
    ('hidden-nul', hidden(nul(), UNLISTED), 1),
    ('hidden-driver-binary', hidden(cut({5, 6}), UNLISTED, '*.swift diff=q', [('diff.q.binary', 'true')]), 1),
    ('hidden-driver-textconv', hidden(cut({5, 6}), UNLISTED, '*.swift diff=q', [('diff.q.textconv', 'echo same #')]), 1),
    ('hidden-driver-command', hidden(cut({5, 6}), UNLISTED, '*.swift diff=q', [('diff.q.command', 'true')]), 1),
    ('hidden-assume-unchanged', hidden(h_assume_unchanged, UNSEEN), 1),
    # AR1 的小漏洞（F28）：舊版（ISOLATION_CHECK）都當成「只改了檔案權限」放行
    ('hidden-last-newline', hidden(unseen_bytes(LINES, b'let v40 = 40\n', b'let v40 = 40'), UNSEEN), 1),
    ('hidden-not-utf8', hidden(unseen_bytes(BYTES, b'\xff', b'\\xff'), f'{BYTES}：內容跟基準不同，但 git diff 列出來的行對不起來'), 1),
    ('hidden-filter', hidden(cut({5, 6}), UNSEEN, '*.swift filter=q', [('filter.q.clean', 'git cat-file blob base:%f')]), 1),
    ('hidden-crlf', hidden(h_crlf, UNSEEN, config=[('core.autocrlf', 'input')]), 1),
    ('hidden-write-refused', hidden(h_write_refused, UNSEEN), 1),
    ('hidden-cr-after-hook', hidden(cut((), after={4: HOOK + '\revil()'}), '加的這一行有 CR'), 1),
    ('hidden-moved', hidden(h_moved, '看起來是搬到', '*.swift -diff'), 1),
    ('hidden-rm-cached', hidden(lambda repo: git(repo, 'rm', '-q', '--cached', LINES) and None, '上游的檔被刪掉、搬走或改名了'), 1),
    ('hidden-chmod-and-cut', hidden(h_chmod_and_cut, UNLISTED), 1),
    ('hidden-absent-nul', hidden(absent('scripts/fork/x.sh', 'RemovedFoo\0\n'), 'scripts/fork/x.sh:1：還有'), 1),
    *[(f'hidden-absent-nul-{i}', hidden(absent(f'Resources/x{ext}', 'RemovedFoo\0\n'), f'Resources/x{ext}:1：還有'), 1)
      for i, ext in enumerate(('.html', '.sql', '.c', '.h', '.m', '.mm', '.strings', '.tsv', '.HTML', '.Swift'))],
    # 正常的情況照樣通過
    ('shown-last-newline', hidden(s_last_newline, 'PASS'), 0),
    ('shown-not-utf8', hidden(s_not_utf8, 'PASS'), 0),
    ('shown-attr-nodiff', hidden(cut({5, 6}, (5, 6)), 'PASS', '*.swift -diff'), 0),
    ('shown-attr-binary', hidden(cut({5, 6}, (5, 6), after={4: HOOK}), 'PASS', '*.swift binary'), 0),
    ('shown-nul', hidden(nul((5, 6), (30, 30)), 'PASS'), 0),
    ('shown-chmod', hidden(h_chmod, '只改了檔案權限'), 0),
    ('shown-icon', hidden(lambda repo: write(repo, 'Resources/icon.png', 'PNG\0new'), 'PASS'), 0),
    ('shown-absent-image', hidden(absent('Resources/icon.png', 'PNG\0RemovedFoo'), 'PASS'), 0),
    ('shown-user-config', hidden(h_user_config, 'PASS'), 0),
]


# ---------- 由 fork 接管（ownedFiles，fork design §F0.3、DF36） ----------
def design(*listed, fid='F2', heading='由 fork 接管的上游檔', fence=''):
    """設計文件：清單的前後都有別的段落，也提到同一個檔，都不能算"""
    items = '\n'.join(f'- `{p}`：版面重寫' for p in listed)
    return (f'# 設計\n\n## F1. 別的功能\n\n- `{BIG}`：只是提到\n\n## {fid}. 這個功能\n\n- `{BIG}`：只是提到\n\n'
            f'#### {heading}\n\n{fence}\n{items}\n{fence}\n\n#### 計算\n\n- `{BIG}`：只是提到\n\n## F99. 後面的功能\n\n- `{BIG}`：只是提到\n')


def fake(before='', item=None, heading='#### 由 fork 接管的上游檔', chapter='## F2. 這個功能', after='', lead=''):
    """設計文件只有一份清單，前後可以夾東西：看起來像清單、畫面上不是的都不能算。lead 在章的標題前面，before、after 夾著清單"""
    return f'# 設計\n\n{lead}{chapter}\n\n{before}{heading}\n\n{item or f"- `{BIG}`：版面重寫"}\n{after}\n'


def own(says, path=BIG, drop=range(1, 43), entries=None, doc=None, after=None, then=None, fid='F2'):
    """拿掉 drop、加一行沒標記的，登記接管、寫設計文件，再做 then；輸出要有 says（每一項，失敗的原因要對）"""
    def setup(repo):
        if drop is not None:
            edit(repo, path, set(drop), after={**{50: 'let added = 1'}, **(after or {})})
        change(repo, lambda feats: feats[fid].update(ownedFiles=[{'file': path, 'why': '版面重寫'}] if entries is None else entries))
        write(repo, 'docs/fork/design.md', design(path) if doc is None else doc)
        run(repo, '--write')
        bad = (then(repo) if then else None) or []
        out = run(repo)[1]
        for s in [says] if isinstance(says, str) else says:
            bad += expect(f'輸出有「{s}」', s in out, True)
        return bad
    return setup


def also_owned(fid):
    def then(repo):
        change(repo, lambda feats: feats[fid].update(ownedFiles=[{'file': BIG, 'why': '版面重寫'}]))
        write(repo, 'docs/fork/design.md', design(BIG) + design(BIG, fid=fid))
    return then


def put_line(path, n, text):
    """把現在的第 n 行換成 text"""
    def then(repo):
        rows = read(repo, path).split('\n')
        rows[n - 1] = text
        write(repo, path, '\n'.join(rows))
    return then


def o_other_hook_gone(repo):
    """接管的檔裡別的功能的接點被刪掉：manifest 還列著，看得出來"""
    write(repo, BIG, read(repo, BIG).replace('    ' + HOOK3 + '\n', ''))


def o_absent(repo):
    put_line(BIG, 20, '// RemovedFoo')(repo)
    removed(repo, absent=['RemovedFoo'])
    edit(repo, BLOCKS, set(range(6, 10)))
    lines(repo, (BLOCKS, 6, 9))


def o_write(repo):
    """--write 不動 ownedFiles、upstreamFiles 留著接管的檔；--register-removal 拒絕接管的檔"""
    before = json.loads(read(repo, 'docs/fork/manifest.json'))['features']['F2']['ownedFiles']
    bad = expect('--write 的 exit', run(repo, '--write')[0], 0)
    f = json.loads(read(repo, 'docs/fork/manifest.json'))['features']['F2']
    bad += expect('ownedFiles 不變', f['ownedFiles'], before) + expect('upstreamFiles', f['upstreamFiles'], [BIG])
    for args in (['F2', BIG], ['F2', f'{BIG}:1-5'], ['F3', BIG]):
        bad += expect('--register-removal ' + ' '.join(args), register(repo, *args)[:2], (2, False))
    return bad


def o_write_never_adds(repo):
    """寫在設計文件、也達到門檻，但 manifest 沒登記：--write 不會順手加上"""
    edit(repo, BIG, set(range(1, 43)))
    write(repo, 'docs/fork/design.md', design(BIG))
    bad = expect('--write 的 exit', run(repo, '--write')[0], 1)
    return bad + expect('沒有加上 ownedFiles', '"ownedFiles"' in read(repo, 'docs/fork/manifest.json'), False)


def o_symlink(repo):
    os.rename(os.path.join(repo, BIG), os.path.join(repo, 'Sources/Real.swift'))
    os.symlink('Real.swift', os.path.join(repo, BIG))


def o_chmod(repo):
    os.chmod(os.path.join(repo, BIG), 0o755)


def o_unseen(repo):
    git(repo, 'commit', '-qam', 'owned')
    git(repo, 'update-index', '--assume-unchanged', BIG)
    put_line(BIG, 20, 'let sneaky = 1')(repo)


NO_MARK, UNREGISTERED = '加的這一行沒有 MA-FORK 標記', f'{BIG}（基準第 1-42 行）'
VOICE_SQL = 'func f() { try db.execute(sql: "INSERT INTO voiceprints (a) VALUES (1)") }'
ITEM, HEAD = f'- `{BIG}`：版面重寫', '#### 由 fork 接管的上游檔'
# 畫面上不是正式清單的（REV-F28-1 P2-1 和同一類）
FAKES = [
    ('tilde', design(BIG, fence='~~~')),
    ('tilde-heading', fake('~~~text\n', after='~~~\n')),
    ('backtick-heading', fake('```text\n', after='```\n')),
    ('fence-indented', fake('   ~~~\n', heading='   ' + HEAD, item='   ' + ITEM, after='   ~~~\n')),
    ('fence-other-kind', fake('~~~\n```\n', after='~~~\n')),
    ('fence-shorter-close', fake('`````\n```\n', after='`````\n')),
    ('fence-close-with-text', fake('```\n``` 不是結尾\n', after='```\n')),
    ('fence-unclosed', fake('~~~\n')),
    ('fence-unclosed-earlier', fake(lead='## F1. 別的\n\n```\n\n')),
    ('fence-inline-code-first', fake('```a``` 是行內程式碼，不是圍欄\n\n```\n', after='```\n')),
    ('fence-after-literal', fake('    ```\n\n```\n', after='```\n')),   # 第一個是縮排的程式碼
    ('fence-in-list-ended', fake('- 項目\n\n  ```\n  內容\n\n```\n', after='```\n')),
    ('fence-after-list-mark', fake('- ```\n  內容\n  ```\n\n```\n', after='```\n')),
    ('indented-code', fake(item='    ' + ITEM)),
    ('indented-item', fake(item='  ' + ITEM)),
    ('tab-item', fake(item='\t' + ITEM)),
    ('indented-heading', fake(heading='    ' + HEAD)),
    ('html-comment', fake(item='<!--\n' + ITEM, after='-->\n')),
    ('html-comment-heading', fake('<!--\n', after='-->\n')),
    ('html-comment-chapter', fake(lead='<!--\n', after='-->\n')),
    ('html-comment-fence', fake('<!--\n```\n-->\n```\n', after='```\n')),
    ('html-comment-in-list', fake('- <!--\n  ```\n  -->\n\n```\n', after='```\n')),
    ('html-pre', fake('<pre>\n', after='</pre>\n')),
    ('html-details', fake('<details>\n', after='</details>\n')),
    ('quote', fake(item='> ' + ITEM)),
    ('quote-heading', fake(heading='> ' + HEAD)),
    ('other-content-first', fake(item='以前的寫法：\n\n' + ITEM)),
    ('other-bullet', fake(item='* ' + ITEM[2:])),
    ('strikethrough', fake(item=f'- ~~`{BIG}`~~：版面重寫')),
    ('fenced-chapter', fake(lead='## F1. 別的\n\n~~~\n', chapter='## F2. 例子\n~~~')),
    ('fenced-chapter-end', fake(lead='## F1. 別的\n\n```\n## F2. 例子\n```\n\n', chapter='### F1.1 別的')),
    ('indented-next-chapter', fake('  ## F3. 下一章\n\n')),
    ('tab-next-chapter', fake('##\tF3. 下一章\n\n')),
    ('underlined-next-chapter', fake('F3. 下一章\n---\n\n')),
    ('underlined-title', fake('另一份\n===\n\n')),
]
# 正式的清單，前面有各種正常的寫法
LISTS = [
    ('plain', fake()),
    ('blank-between', fake(item=f'- `{SMALL}`：另一個\n\n{ITEM}')),
    ('fences-before', fake(lead='## F1. 別的\n\n~~~text\n```\n## F3. 假的\n~~~\n\n````\n```\n<!--\n````\n\n')),
    ('fake-chapter-in-fence', fake('```\n## F3. 圍欄裡的假標題，不會讓這一章提早結束\n```\n\n')),
    ('fence-in-list', fake(lead='- 項目\n\n  ```json\n  "a": [\n  ]\n  ```\n\n      ```bash\n      x\n      ```\n\n')),
    ('html-after', fake(after='\n<!-- 後面的註解 -->\n')),
]
OWNED_CASES = [
    # 門檻：30% 以上而且至少 40 行，剛好在線上的算、少一行不算
    ('owned', own([f'接管 {BIG}：由 F2 接管：基準 140 行，拿掉、換掉 42 行（30.0%），加 1 行。版面重寫', 'PASS']), 0),
    ('owned-small', own('基準 60 行，拿掉、換掉 40 行（66.7%）', SMALL, range(1, 41)), 0),
    ('owned-below-percent', own(['沒達到接管的門檻', '拿掉、換掉 41 行（29.3%）', NO_MARK, '沒有登記在 removed.lines'], drop=range(1, 42)), 1),
    ('owned-below-lines', own(['沒達到接管的門檻', '拿掉、換掉 39 行（65.0%）', NO_MARK], SMALL, range(1, 40)), 1),
    ('owned-unchanged', own(['沒達到接管的門檻', '拿掉、換掉 0 行'], drop=None), 1),
    ('owned-only-chmod', own('沒達到接管的門檻', drop=None, then=o_chmod), 1),
    ('owned-only-added', own('拿掉、換掉 0 行', drop=(), after={3: '\n'.join(f'let x{i} = 1' for i in range(300))}), 1),
    # 不能接管、不在範圍、不在原來的路徑
    ('owned-denied', own(['不能接管：有別的檢查', NO_MARK], DENIED, range(1, 51)), 1),
    ('owned-not-in-base', own('不是檢查範圍裡的上游檔', entries=[{'file': 'Sources/None.swift', 'why': '測試'}], doc=design('Sources/None.swift')), 1),
    ('owned-out-of-scope', own('不是檢查範圍裡的上游檔', entries=[{'file': 'tools/helper.py', 'why': '測試'}], doc=design('tools/helper.py')), 1),
    ('owned-glob', own('不是檢查範圍裡的上游檔', entries=[{'file': 'Sources/*.swift', 'why': '測試'}], doc=design('Sources/*.swift')), 1),
    ('owned-gone', own(['不在原來的路徑', '沒有登記在 removed.files'], then=lambda repo: rm(repo, BIG)), 1),
    ('owned-gone-registered', own('不在原來的路徑', then=lambda repo: rm(repo, BIG) or removed(repo, files=[BIG])), 1),
    ('owned-moved', own('不在原來的路徑', then=lambda repo: mv(repo, BIG, 'Sources/Shiyin/Fork/Big.swift')), 1),
    ('owned-symlink', own(['不是一般檔了，不能接管', '換了類型'], then=o_symlink), 1),
    # 登記的格式、一個檔一個功能
    ('owned-no-why', own('都不能是空的', entries=[{'file': BIG}]), 1),
    ('owned-empty-why', own(['都不能是空的', NO_MARK], entries=[{'file': BIG, 'why': ' '}]), 1),
    ('owned-extra-key', own('都不能是空的', entries=[{'file': BIG, 'why': '測試', 'percent': '30'}]), 1),
    ('owned-not-a-list', own('要是陣列', entries={'file': BIG, 'why': '測試'}), 1),
    ('owned-two-features', own(['重複登記（F2 已經接管）', UNREGISTERED], then=also_owned('F3')), 1),
    ('owned-twice', own('重複登記', entries=[{'file': BIG, 'why': '一'}, {'file': BIG, 'why': '二'}]), 1),
    ('owned-with-lines', own('由 F2 接管（ownedFiles），不能再列它的行', then=lambda repo: lines(repo, (BIG, 1, 2))), 1),
    ('owned-with-other-lines', own('由 F2 接管（ownedFiles），不能再列它的行', then=lambda repo: lines(repo, (BIG, 1, 2), fid='F3')), 1),
    # 設計文件：只認那個功能那一章、固定標題底下的清單
    ('owned-design-missing', own(['沒有列在 docs/fork/design.md', UNREGISTERED], doc=design(SMALL)), 1),
    ('owned-design-no-file', own('沒有列在 docs/fork/design.md', then=lambda repo: rm(repo, 'docs/fork/design.md')), 1),
    ('owned-design-other-feature', own('沒有列在 docs/fork/design.md', doc=design(BIG, fid='F3')), 1),
    ('owned-design-longer-id', own('沒有列在 docs/fork/design.md', doc=design(BIG, fid='F22')), 1),
    ('owned-design-other-heading', own('沒有列在 docs/fork/design.md', doc=design(BIG, heading='由 fork 接管的上游檔（草稿）')), 1),
    ('owned-design-no-reason', own('沒有列在 docs/fork/design.md', doc=design(BIG).replace('：版面重寫', '：')), 1),
    ('owned-design-example', own('沒有列在 docs/fork/design.md', doc=design(BIG, fence='```')), 1),
    *[(f'owned-design-{name}', own(['沒有列在 docs/fork/design.md', UNREGISTERED], doc=doc), 1) for name, doc in FAKES],
    *[(f'owned-design-ok-{name}', own('PASS', doc=doc), 0) for name, doc in LISTS],
    # 只免標記和登記，其他照掃
    ('owned-other-file', own(NO_MARK, then=lambda repo: write(repo, SMALL, read(repo, SMALL) + 'let extra = 1\n')), 1),
    ('owned-absent', own('還有「RemovedFoo」', then=o_absent), 1),
    ('owned-voice', own('直接寫 voiceprints 的 SQL', then=put_line(BIG, 20, VOICE_SQL)), 1),
    ('owned-hook-kept', own('PASS', after={60: '    ' + HOOK3}), 0),
    ('owned-hook-gone', own('manifest 列了、程式裡找不到的接點：F3', after={60: '    ' + HOOK3}, then=o_other_hook_gone), 1),
    ('owned-hook-unlisted', own('程式裡有、manifest 沒列的接點', then=put_line(BIG, 20, HOOK3)), 1),
    ('owned-cr', own('加的這一行有 CR', then=put_line(BIG, 9, 'let a = 1\rlet b = 2')), 1),
    ('owned-unseen', own('git diff 列出來的行對不起來', then=o_unseen), 1),
    # 指令
    ('owned-write', own('PASS', then=o_write), 0),
    ('owned-write-never-adds', o_write_never_adds, 1),
]


# (名稱, 準備, 預期 exit)；準備可以回傳不符的清單
REMOVAL_CASES = [
    ('file-registered', files_only(['Sources/Gone.swift'], ['Sources/Gone.swift']), 0),
    ('file-outside-scope', files_only(['tools/helper.py'], ['tools/helper.py']), 0),
    ('file-outside-unlisted', files_only(['tools/helper.py'], []), 0),
    ('file-unregistered', files_only(['Sources/Gone.swift'], []), 1),
    ('file-still-there', files_only([], ['Sources/Gone.swift']), 1),
    ('file-now-directory', r_dir_instead, 1),
    ('file-not-in-base', files_only([], ['Sources/None.swift']), 1),
    ('file-directory', files_only(['tools/helper.py', 'tools/other.py'], ['tools/']), 1),
    ('file-glob', files_only(['tools/helper.py', 'tools/other.py'], ['tools/*.py']), 1),
    ('file-two-features', r_two_features, 1),
    ('file-moved', r_moved, 1),
    ('file-and-lines', r_file_and_lines, 1),
    ('lines-registered', cut({5, 6, 20}, (5, 6), (20, 20)), 0),
    ('lines-unregistered', cut({5, 6}), 1),
    ('lines-partly', cut({5, 6, 7}, (5, 6)), 1),
    ('lines-back-again', cut({5}, (5, 6)), 1),
    ('lines-wrong-first', r_wrong_first, 1),
    ('lines-bad-range', cut({5, 6}, (5, 6), (6, 5)), 1),
    ('lines-overlap', r_overlap, 1),
    # 緊接在純新增的接點旁邊誤刪：舊版（「同一處有接點就放行」）都會放行
    ('near-hook-1', cut({5}, after={4: HOOK3}), 1),
    ('near-hook-many', cut({5, 6, 7, 8}, after={4: HOOK3}), 1),
    ('near-hook-registered', cut({5}, (5, 5), after={4: HOOK3}), 0),
    ('swap-1-unregistered', cut((), put={5: HOOK}), 1),
    ('swap-1', cut((), (5, 5), put={5: HOOK}), 0),
    ('swap-3-unregistered', cut({6, 7}, put={5: HOOK}), 1),
    ('swap-3-partly', cut({6, 7}, (6, 7), put={5: HOOK}), 1),
    ('swap-3', cut({6, 7}, (5, 7), put={5: HOOK}), 0),
    ('same-braces', cut(set(range(6, 10)), (6, 9), path=BLOCKS), 0),
    ('same-braces-two-owners', r_two_owners, 0),
    ('absent-found', absent('Resources/x.txt'), 1),
    ('absent-readme', absent('README.md'), 1),
    ('absent-untracked-script', absent('scripts/fork/x.sh'), 1),
    ('absent-gone', absent('Resources/x.txt', 'removedfoo\n'), 0),
    ('absent-skipped-dirs', absent('windows/x.cs'), 0),
    ('absent-skipped-workflow', absent('.github/workflows/windows.yml'), 0),
    ('absent-workflow', absent('.github/workflows/release.yml'), 1),
    ('absent-allowed', absent('scripts/fork/x.sh', allow=[('scripts/fork/x.sh', 'RemovedFoo')]), 0),
    ('absent-allow-unused', absent('windows/x.cs', allow=[('scripts/fork/x.sh', 'RemovedFoo')]), 1),
    ('unknown-key', r_unknown_key, 1),
    ('write-keeps-removed', r_write_keeps, 1),
    ('register', r_register, 0),
    ('register-other-hook', r_register_other_hook, 1),
    ('register-explicit', r_register_explicit, 0),
    ('register-rejects', r_register_rejects, 1),
    *HIDDEN_CASES,
    *OWNED_CASES,
]


def removal_cases(root):
    base = removal_repo(root)

    def one(name, setup, expected):
        repo = os.path.join(root, 'removal-' + name)
        shutil.copytree(base, repo, symlinks=True)
        try:
            bad = setup(repo) or []
        except (KeyError, ValueError) as e:   # 舊版（ISOLATION_CHECK）沒有 --register-removal
            bad = [f'準備時出錯：{e!r}']
        code, out = run(repo)
        ok = code == expected and not bad and 'Traceback' not in out
        return ok, [f'{"ok  " if ok else "FAIL"} {name:<24} exit {code}（預期 {expected}）', *details(out, ok, bad)]
    return each(one, REMOVAL_CASES)


def load_check():
    import importlib.util
    spec = importlib.util.spec_from_file_location('isolation_check', CHECK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def not_ownable_paths():
    """不能接管的清單沒寫錯字：每個都是專案裡真的有、在檢查範圍裡的檔（只讀專案）"""
    mod = load_check()
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
    listed = getattr(mod, 'NOT_OWNABLE', set())
    bad = [p for p in sorted(listed) if not mod.in_scope(p) or not os.path.isfile(os.path.join(root, p))]
    ok = bool(listed) and not bad
    print(f'{"ok  " if ok else "FAIL"} not-ownable-paths        {len(listed)} 個{"，找不到：" + "、".join(bad) if bad else ""}')
    return not ok


def voice_cases(root):
    mod = load_check()
    failures = 0
    for name, rel, text, expected in VOICE_CASES:
        d = os.path.join(root, 'voice-' + name)
        write(d, rel, text.replace('\\n', '\n'))
        got = mod.check_voice_writes([rel], root=d)
        ok = len(got) == expected
        failures += not ok
        print(f'{"ok  " if ok else "FAIL"} {name:<22} 抓到 {len(got)}（預期 {expected}）')
        if VERBOSE or not ok:
            for line in got:
                print('       ' + line)
    return failures


def set_base_sha(repo, sha):
    path = os.path.join(repo, 'docs/fork/manifest.json')
    m = json.load(open(path, encoding='utf-8'))
    m['upstream']['base']['sha'] = sha
    write(repo, 'docs/fork/manifest.json', json.dumps(m, indent=2) + '\n')


def base_ok(repo):
    sha = git(repo, 'rev-parse', 'base^{commit}').strip()
    git(repo, 'update-ref', 'refs/upstream-tags/base', sha)
    set_base_sha(repo, sha)


def base_missing(repo):
    set_base_sha(repo, git(repo, 'rev-parse', 'base^{commit}').strip())


def base_other_commit(repo):
    sha = git(repo, 'rev-parse', 'base^{commit}').strip()
    set_base_sha(repo, sha)
    git(repo, 'commit', '-q', '--allow-empty', '-m', 'other')
    git(repo, 'update-ref', 'refs/upstream-tags/base', git(repo, 'rev-parse', 'HEAD').strip())


def base_short_sha(repo):
    sha = git(repo, 'rev-parse', 'base^{commit}').strip()
    git(repo, 'update-ref', 'refs/upstream-tags/base', sha)
    set_base_sha(repo, sha[:8])


# 不加 --base（預設的 refs/upstream-tags/<tag>）時，基準要存在、等於 manifest 的完整 sha（fork design §F0.6，FIX-ARCH2）
BASE_CASES = [
    ('base-ok', base_ok, 0),
    ('base-missing', base_missing, 1),
    ('base-other-commit', base_other_commit, 1),
    ('base-short-sha', base_short_sha, 1),
]


def main():
    failures = 0
    with tempfile.TemporaryDirectory(prefix='isolation-check-test-') as root:
        base = make_base(root)

        def plain(name, setup, expected):
            repo = os.path.join(root, name)
            shutil.copytree(base, repo, symlinks=True)
            setup(repo)
            status = git(repo, 'status', '--porcelain').strip().replace('\n', '; ')
            code, out = run(repo)
            ok = code == expected
            return ok, [f'{"ok  " if ok else "FAIL"} {name:<22} exit {code}（預期 {expected}）  git status: {status or "（乾淨）"}', *details(out, ok)]

        def debug(name, upstream, extra, expected):
            repo = debug_repo(root, name, upstream, **extra)
            code, out = run(repo)
            ok = code == expected
            return ok, [f'{"ok  " if ok else "FAIL"} {name:<22} exit {code}（預期 {expected}）', *details(out, ok)]

        def default_base(name, setup, expected):
            repo = os.path.join(root, name)
            shutil.copytree(base, repo, symlinks=True)
            setup(repo)
            r = subprocess.run([sys.executable, CHECK, '--root', repo], capture_output=True, text=True)
            ok = r.returncode == expected
            return ok, [f'{"ok  " if ok else "FAIL"} {name:<22} exit {r.returncode}（預期 {expected}）', *details(r.stdout + r.stderr, ok)]
        failures += each(plain, CASES) + each(debug, DEBUG_CASES) + each(default_base, BASE_CASES)
        failures += removal_cases(root)
        failures += voice_cases(root) + not_ownable_paths()
    total = 1 + len(CASES) + len(DEBUG_CASES) + len(BASE_CASES) + len(REMOVAL_CASES) + len(VOICE_CASES)
    print(f'\n{total - failures}/{total} 通過')
    sys.exit(1 if failures else 0)


if __name__ == '__main__':
    main()
