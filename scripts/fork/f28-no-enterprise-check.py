#!/usr/bin/env python3
"""F28 移除企業伺服器：設定裡的舊值不能悄悄改送到別的服務（requirements F28.6、F28.7、fork design §F28.5、§F28.8 #32 第 0 步）。

  offline --out [--control]   不開 app：swiftc 編 ForkRetiredSettings.swift，判斷的純函式逐列測；再用一個測試網域真的跑 install()
                              （沒有視窗的小程式），看磁碟上的值、啟動參數、說明只出現一次；--control 加失效對照

只寫自己的測試網域，跑完刪掉；正式網域不讀不寫。要開 app 的步驟在第 4 個提交加（§F28.9）。
exit 0 通過、1 不符、2 沒辦法跑。
"""
import argparse
import json
import plistlib
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / 'Sources/Shiyin'
SOURCE = SRC / 'Fork/Retired/ForkRetiredSettings.swift'
PRODUCTION = 'com.weiwei.shiyin'
DOMAIN = PRODUCTION + '.macheck.f28offline'
P, E, L = 'llmProvider', 'transcriptionEngine', 'accountLocalEngine'
TOOL = '之前選的整理工具已經移除，先改成「不整理」。要自動整理，請到「設定 → 整理工具」選一個。'
ENGINE = '轉錄改在這台 Mac 上做。'
KNOWN = ['claude', 'codex', 'antigravity', 'anthropic', 'openai', 'gemini', 'openaiCompatible', 'none']
failed = []

# 存的值 → 整理工具；None 是「沒選過，照舊自動找」
PROVIDERS = [('沒存過', None, None), ('空字串', '', None)] + [(f'認得的 {k}', k, k) for k in KNOWN] + [
    ('enterprise', 'enterprise', 'none'), ('亂寫的值', 'someday', 'none'), ('大小寫不對', 'Claude', 'none'), ('只有空白', ' ', 'none')]

# (名稱, 磁碟上的設定, 是不是 DEBUG, bundle id, 要的 [整理工具, 引擎]；None 是不用改)
CHANGES = [
    ('整理工具是 enterprise', {P: 'enterprise'}, False, PRODUCTION, ['none', None]),
    ('不認得的整理工具不改寫', {P: 'someday'}, False, PRODUCTION, [None, None]),
    ('都沒存過', {}, False, PRODUCTION, [None, None]),
    ('兩項都是現在的', {P: 'codex', E: 'qwen', L: 'breeze'}, False, PRODUCTION, [None, None]),
    ('兩項都要改', {P: 'enterprise', E: 'server', L: 'qwen'}, False, PRODUCTION, ['none', 'qwen']),
    ('不自動換回登入以前的整理工具', {P: 'enterprise', 'accountPreviousProvider': 'claude'}, False, PRODUCTION, ['none', None]),
    ('引擎 server、以前是 breeze', {E: 'server', L: 'breeze'}, False, PRODUCTION, [None, 'breeze']),
    ('引擎 server、以前是 qwen', {E: 'server', L: 'qwen'}, False, PRODUCTION, [None, 'qwen']),
    ('引擎 server、以前是 system', {E: 'server', L: 'system'}, False, PRODUCTION, [None, 'system']),
    ('引擎 server、沒記以前的', {E: 'server'}, False, PRODUCTION, [None, 'breeze']),
    ('引擎 server、以前也是 server', {E: 'server', L: 'server'}, False, PRODUCTION, [None, 'breeze']),
    ('引擎 server、以前的亂寫', {E: 'server', L: 'someday'}, False, PRODUCTION, [None, 'breeze']),
    ('不認得的引擎不改寫', {E: 'someday', L: 'qwen'}, False, PRODUCTION, [None, None]),
    ('DEBUG、正式的 bundle id', {P: 'enterprise', E: 'server', L: 'qwen'}, True, PRODUCTION, [None, None]),
    ('DEBUG、測試的 bundle id', {P: 'enterprise', E: 'server', L: 'qwen'}, True, DOMAIN, ['none', 'qwen']),
]
NOTICES = [('都沒改', [None, None], None), ('只改整理工具', ['none', None], TOOL), ('只改轉錄', [None, 'qwen'], ENGINE),
           ('兩項都改', ['none', 'breeze'], TOOL + '\n\n' + ENGINE)]

OLD = {P: 'enterprise', E: 'server', L: 'qwen', 'accountPreviousProvider': 'claude', 'settingsPage': 'enterprise',
       'enterpriseServerURL': 'https://shiyin.example.com', 'enterpriseModel': 'm', 'cloudWorkspace': 'w', 'accountPromptShown': 'YES'}
ARGS = ['-llmProvider', 'enterprise', '-transcriptionEngine', 'server']
# (名稱, 磁碟上的設定, 啟動參數, 跑完要改掉的, 第一次的說明, 讀出來的整理工具)；每一組連跑兩次，第二次不能再有說明
INSTALLS = [
    ('舊設定存在磁碟上', OLD, [], {P: 'none', E: 'qwen'}, TOOL + '\n\n' + ENGINE, 'none'),
    ('只有啟動參數帶舊值', {P: 'codex', E: 'qwen'}, ARGS, {}, None, 'none'),
    ('亂寫的值', {P: 'someday', E: 'breeze'}, [], {}, None, 'none'),
    ('沒存過', {}, [], {}, None, None),
    ('關掉啟動時的整理，只剩讀的時候擋', {P: 'enterprise', E: 'server'}, ['-maRetiredSettingsOff', 'YES'], {}, None, 'none'),
]

HARNESS = '''
import Foundation
import os
let log = Logger(subsystem: "%(domain)s", category: "f28")
@MainActor final class AppModel { var errorMessage: String? }
enum AppSettings { static let providerKey = "llmProvider", transcriptionEngineKey = "transcriptionEngine" }
enum LLMProvider: String, CaseIterable {
    %(cases)s
    var shortLabel: String { "label:" + rawValue }
}
struct ChangeCase: Decodable { let saved: [String: String]; let isDebug: Bool; let bundleId: String }
struct Input: Decodable { let providers: [String?], changes: [ChangeCase], notices: [[String?]], labels: [String] }
struct Output: Encodable { let providers: [String?], changes: [[String?]], notices: [String?], labels: [String], known: [String] }
struct Installed: Encodable { let notice: String?, provider: String? }
@main struct Main {
    @MainActor static func main() throws {
        func show(_ value: some Encodable) throws { print(String(decoding: try JSONEncoder().encode(value), as: UTF8.self)) }
        if CommandLine.arguments.contains("install") {
            let model = AppModel()
            ForkRetiredSettings.install(model)
            UserDefaults.standard.synchronize()
            return try show(Installed(notice: model.errorMessage,
                                      provider: ForkRetiredSettings.provider(UserDefaults.standard.string(forKey: AppSettings.providerKey))?.rawValue))
        }
        let input = try JSONDecoder().decode(Input.self, from: FileHandle.standardInput.readDataToEndOfFile())
        try show(Output(
            providers: input.providers.map { ForkRetiredSettings.provider($0)?.rawValue },
            changes: input.changes.map { c in
                let change = ForkRetiredSettings.change(saved: c.saved, isDebug: c.isDebug, bundleId: c.bundleId)
                return [change.provider, change.engine]
            },
            notices: input.notices.map { ForkRetiredSettings.notice(.init(provider: $0[0], engine: $0[1])) },
            labels: input.labels.map(ForkRetiredSettings.notesLabel),
            known: LLMProvider.allCases.map(\\.rawValue)))
    }
}
'''


def check(name, ok, detail=''):
    print(f'{"PASS" if ok else "FAIL"} {name}' + (f'：{detail}' if detail and not ok else ''), flush=True)
    if not ok:
        failed.append(name)
    return ok


def stop(reason):
    print(f'停止：{reason}')
    sys.exit(2)


def run(*a, **k):
    return subprocess.run([str(x) for x in a], capture_output=True, text=True, **k)


def build(text, work):
    """編成有自己 bundle id 的小程式：UserDefaults.standard 就是測試網域"""
    work.mkdir(parents=True, exist_ok=True)
    found = re.findall(r'^    (case claude\b[^\n/]*)', (SRC / 'Notes/LLMClient.swift').read_text(), re.M)
    if len(found) != 1:
        stop('LLMClient.swift 裡找不到整理工具的清單')
    (work / 'ForkRetiredSettings.swift').write_text(text)
    (work / 'Harness.swift').write_text(HARNESS % {'cases': found[0], 'domain': DOMAIN})
    (work / 'Info.plist').write_bytes(plistlib.dumps({'CFBundleIdentifier': DOMAIN, 'CFBundleName': 'f28offline'}))
    b = run('swiftc', '-swift-version', '5', '-parse-as-library', '-D', 'DEBUG', '-o', work / 'run',
            '-Xlinker', '-sectcreate', '-Xlinker', '__TEXT', '-Xlinker', '__info_plist', '-Xlinker', work / 'Info.plist',
            work / 'ForkRetiredSettings.swift', work / 'Harness.swift')
    return work / 'run' if b.returncode == 0 else stop(f'小程式編不起來：{b.stderr[-1500:]}')


def pure(program):
    """{列的名稱: (結果, 要的)}"""
    p = run(program, input=json.dumps({
        'providers': [r[1] for r in PROVIDERS], 'notices': [r[1] for r in NOTICES], 'labels': ['claude', 'enterprise', 'someday'],
        'changes': [{'saved': r[1], 'isDebug': r[2], 'bundleId': r[3]} for r in CHANGES]}))
    if p.returncode:
        stop(f'小程式跑不起來：{p.stderr[-500:]}')
    out = json.loads(p.stdout)
    rows = {'認得的整理工具跟這份清單一樣': (out['known'], KNOWN),
            '「由 … 整理」的名稱': (out['labels'], ['label:claude', '公司的模型', 'someday'])}
    rows.update({f'讀：{r[0]}': (got, r[2]) for r, got in zip(PROVIDERS, out['providers'])})
    rows.update({f'啟動時要改：{r[0]}': (got, r[4]) for r, got in zip(CHANGES, out['changes'])})
    rows.update({f'說明：{r[0]}': (got, r[2]) for r, got in zip(NOTICES, out['notices'])})
    return rows


def saved():
    p = run('/usr/bin/defaults', 'export', DOMAIN, '-')
    return plistlib.loads(p.stdout.encode()) if p.returncode == 0 else {}


def clean():
    run('/usr/bin/defaults', 'delete', DOMAIN)
    (Path.home() / f'Library/Preferences/{DOMAIN}.plist').unlink(missing_ok=True)


def installed(program):
    """在測試網域真的跑 install()，每一組兩次"""
    rows = {}
    try:
        for name, disk, args, changed, notice, provider in INSTALLS:
            clean()
            for key, value in disk.items():
                run('/usr/bin/defaults', 'write', DOMAIN, key, '-string', value)
            if saved() != disk:
                stop(f'寫不進測試網域 {DOMAIN}')
            runs = [json.loads(run(program, 'install', *args).stdout) for _ in range(2)]
            rows[f'install：{name}'] = ([saved(), [r.get('notice') for r in runs], [r.get('provider') for r in runs]],
                                       [{**disk, **changed}, [notice, None], [provider] * 2])
    finally:
        clean()
    return rows


def offline(out, control):
    text = SOURCE.read_text()
    # 換整理工具、引擎的地方有沒有漏接（§F28.5 的表）；新的接點要先進那張表
    parses = sorted((str(p.relative_to(SRC)), a) for p in SRC.rglob('*.swift')
                    for a in re.findall(r'LLMProvider\(rawValue: ((?:[^()]|\([^()]*\))*)\)', p.read_text()))
    check('只有這些地方直接把字換成整理工具', parses == sorted([
        ('Debug/DebugControl.swift', 'args[1]'), ('Debug/DebugControl.swift', 'args[1]'), ('Debug/DebugControl.swift', 'args[1]'),
        ('Fork/Retired/ForkRetiredSettings.swift', 'by'), ('Fork/Retired/ForkRetiredSettings.swift', 'stored'),
        ('Views/OnboardingView.swift', '$0'), ('Views/SettingsView.swift', 'provider')]), str(parses))
    sites = {'Services/JobRunner.swift': ['static var chosenProvider: LLMProvider? { ForkRetiredSettings.provider(d.string(forKey: providerKey)) }',
                                          'return ["breeze", "qwen", "system"].contains(value) ? value : "breeze"'],
             'Views/SettingsView.swift': ['if let stored = ForkRetiredSettings.provider(storedProvider) { return stored.rawValue }',
                                          'Picker("正式轉錄", selection: Binding(get: { AppSettings.transcriptionEngine }, set: { engine = $0 }))'],
             'Views/OnboardingView.swift': ['switch ForkRetiredSettings.provider(storedProvider) ?? (claude != nil',
                                            'guard let current = ForkRetiredSettings.provider(storedProvider) ?? Optional(AppSettings.detectedProvider),'],
             'Fork/Notes/NotesListViews.swift': ['ForkRetiredSettings.notesLabel(by)']}
    for name, lines in sites.items():
        body = (SRC / name).read_text()
        for line in lines:
            check(f'{name} 的接點：{line[:46]}…', body.count(line) == 1)
    settings = (SRC / 'Services/JobRunner.swift').read_text()
    check('設定的鍵跟 AppSettings 一樣', all(f'static let {k}Key = "{v}"' in settings for k, v in (('provider', P), ('transcriptionEngine', E))))
    # 工作的迴圈是 Task，要等 AppModel.start() 整個跑完才會開始；start() 不是 async，中間不會讓出去
    startup, model = (SRC / 'Fork/ForkStartup.swift').read_text(), (SRC / 'Store/AppModel.swift').read_text()
    start = re.search(r'^    func start\(\) \{\n(.*?)^    \}\n', model, re.M | re.S)
    check('在 ForkStartup.install 呼叫，早於第一個工作', re.search(r'^\s+ForkRetiredSettings\.install\(model\)', startup, re.M) is not None
          and start is not None and 'ForkStartup.install(self)' in start[1] and 'runner.start()' in start[1]
          and re.search(r'func start\(\) \{.*?Task \{ await loop\(lane\) \}', settings, re.S) is not None)
    strings = json.loads((ROOT / 'Resources/Localizable.xcstrings').read_text())['strings']
    check('說明有英文和簡體', all(strings.get(k, {}).get('localizations', {}).get(lang, {}).get('stringUnit', {}).get('value')
                          for k in (TOOL, ENGINE) for lang in ('en', 'zh-Hans')))
    # 失效對照：每一種改壞，要有對應的那一列不符
    breaks = {
        '不認得就當成沒選過': ('return LLMProvider.none ', 'return nil ', ['讀：enterprise', '讀：亂寫的值', 'install：只有啟動參數帶舊值']),
        '寫成 .none（Optional 的 nil）': ('return LLMProvider.none ', 'return .none ', ['讀：enterprise']),
        '不管是不是正式的 bundle id': ('if isDebug && bundleId == "com.weiwei.shiyin" { return change }', '', ['啟動時要改：DEBUG、正式的 bundle id']),
        '不檢查以前的引擎': ('["breeze", "qwen", "system"].contains(local) ? local : "breeze"', 'local', ['啟動時要改：引擎 server、以前的亂寫']),
        '改寫時連啟動參數一起看': ('defaults.persistentDomain(forName: bundleId) ?? [:]', 'defaults.dictionaryRepresentation()', ['install：只有啟動參數帶舊值']),
    } if control else {}
    texts = {'offline': text}
    for n, (title, (a, b, _)) in enumerate(breaks.items()):
        if text.count(a) != 1:
            stop(f'ForkRetiredSettings.swift 裡找不到「{a}」，失效對照要跟著改')
        texts[f'control{n}'] = text.replace(a, b)
    with ThreadPoolExecutor(4) as pool:
        programs = dict(zip(texts, pool.map(lambda kv: build(kv[1], out / 'f28' / kv[0]), texts.items())))
    for name, (got, want) in {**pure(programs['offline']), **installed(programs['offline'])}.items():
        check(name, got == want, f'{got}（要 {want}）')
    for n, (title, (_, _, names)) in enumerate(breaks.items()):
        program = programs[f'control{n}']
        rows = {**pure(program), **(installed(program) if any(x.startswith('install') for x in names) else {})}
        for name in names:
            got, want = rows[name]
            check(f'失效對照：{title}，「{name}」判成不符', got != want, f'{got}')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('step', choices=['offline'])
    ap.add_argument('--out', type=Path, required=True)
    ap.add_argument('--control', action='store_true')
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    offline(a.out, a.control)
    print(f'{len(failed)} 項不符' if failed else '全部通過')
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
