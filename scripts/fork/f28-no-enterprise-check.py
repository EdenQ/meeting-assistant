#!/usr/bin/env python3
"""F28 移除企業伺服器（requirements F28、fork design §F28.8 的 #32；check.sh 第 32 項，32C、32S 要指定才跑）。

  offline --out [--control]   不開 app：swiftc 編 ForkRetiredSettings.swift，判斷的純函式逐列測；再用一個測試網域真的跑 install()
                              （沒有視窗的小程式），看磁碟上的值、啟動參數、說明只出現一次；--control 加失效對照
  build <app>… [--old]        建置結果沒有伺服器的型別、字串；--old 是拿掉之前的 app，要都找得到（負對照）
  mcp --app --out [--old]     Shiyin --mcp（不開視窗）：以前被公司關掉過，照本機的開關
  prepare --out               假的 claude、codex、agy，讀圖的小程式，一段錄音
  phases                      印出要開 app 的階段，照順序
  launch-args <階段> --out    那一段要多帶的啟動參數
  seed <階段> --home --out    app 關著時：換好家目錄、測試網域
  app <階段> --home --ctl --pid --out   測試版開著：操作、核對
  after <階段> --home --out   關掉之後：核對磁碟上的設定
  patch-old <原始碼>          拿掉之前的版本加上 maopenurl（32C）
  clean                       清空測試網域

只寫測試網域（com.weiwei.shiyin.macheck 開頭），跑完刪掉；正式網域不讀不寫。整理工具都是假的，不連網、不讀鑰匙圈。
exit 0 通過、1 不符、2 沒辦法跑。
"""
import argparse
import hashlib
import json
import plistlib
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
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


expected = ''   # 失效對照裡預期的不符，印成別的字，看 log 才不會當成真的 FAIL


def check(name, ok, detail=''):
    print(f'{"PASS" if ok else expected or "FAIL"} {name}' + (f'：{detail}' if detail and not ok else ''), flush=True)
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


def saved(domain=DOMAIN):
    p = run('/usr/bin/defaults', 'export', domain, '-')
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


# ---------- 要開 app 的步驟（fork design §F28.8 第 1～6 步；check.sh 負責開、關 DEBUG 版） ----------
TEST = PRODUCTION + '.macheck'
TOOLS = ('claude', 'codex', 'agy')
FAKE = '''#!/bin/sh
# F28 的假整理工具（check.sh 第 32 項）：被叫到就記一行；只記前兩個參數，不記內容
echo "${0##*/} $1 $2" >> "${0%/*}/calls.log"
[ "$1" = auth ] && { echo '{"loggedIn": true, "authMethod": "fake"}'; exit 0; }
[ "$1" = login ] && { echo 'Logged in using fake'; exit 0; }
cat > /dev/null
echo 'fake tool' >&2; exit 1
'''
ACCOUNT = json.dumps({'email': 'user@example.com', 'name': 'User', 'serverName': 'Example', 'engine': 'breeze', 'llm': True, 'mcp': False}).encode()
QUOTA = '這個月的額度用完了'
SHARED = {'shared_from': 'https://shiyin.example.com', 'shared_id': 'ab' * 16, 'notes_by': 'enterprise'}
LINK_ID = 'cd' * 16
NO_TOOL, CLI_TOOL = ['不整理'], ['Claude']
BASE_ARGS = {'hasCompletedOnboarding': True, 'hasSeenGuide': True, 'maNoActivate': True, 'mcpEnabled': False, 'autoDetectLanguage': False, 'diarize': False}
RETIRED_OFF = {'maRetiredSettingsOff': True}
# 階段 → (磁碟上的設定, 這次多帶的啟動參數, 磁碟上要變成的, 要不要先放一個排隊的整理)；saved-again 接著 saved 的家目錄和設定
PHASES = {
    'base': ({P: 'none'}, {}, {}, False),
    'saved': ({**OLD, 'enterpriseServerAccount': ACCOUNT}, {}, {P: 'none', E: 'qwen', 'settingsPage': 'provider'}, True),
    'saved-again': (None, {}, {}, False),
    'engine-none': ({P: 'none', E: 'server'}, {}, {E: 'breeze'}, False),
    'engine-bad': ({P: 'none', E: 'server', L: 'someday'}, {}, {E: 'breeze'}, False),
    'args': ({P: 'codex', E: 'qwen'}, {P: 'enterprise', E: 'server'}, {}, True),
    'layer1': ({P: 'enterprise', E: 'server'}, RETIRED_OFF, {}, True),
    'layer1-random': ({P: 'someday', E: 'someday'}, RETIRED_OFF, {}, True),
    'layer1-control': ({P: 'enterprise', E: 'server'}, {**RETIRED_OFF, 'maRetiredProviderOff': True}, {}, True),
    'detect': ({E: 'breeze'}, {}, {}, True),
    'old': ({P: 'none', E: 'system'}, {}, {}, False),
    'import': ({P: 'none', E: 'system'}, {}, {}, False),
}
# 只有 32C、32S 用
EXTRA_PHASES = {'old-links': ({P: 'none', E: 'system'}, {}, {}, False), 'shots': ({P: 'none', E: 'breeze'}, {}, {}, False)}
GONE_TYPES = ['EnterpriseServer', 'ServerTranscriber', 'CompanyGlossary', 'CloudService', 'X-Shiyin-Workspace']
GONE_TEXTS = re.compile("企業伺服器|企业服务器|nterprise server|公司的伺服器|公司的服务器|company['’]s server|雲端|云端|Shiyin Cloud|與我分享|與我共享|從連結匯入|从链接导入")
OCR = '''
import AppKit
import Vision
// 圖片的文字和位置（左上原點、0～1）。app 自己畫的圖沒有底色，深色、淺色模式的字顏色相反：白底、黑底各讀一次
struct Item: Encodable { let text: String, x, y, w: Double }
let source = NSBitmapImageRep(data: try Data(contentsOf: URL(fileURLWithPath: CommandLine.arguments[1])))!.cgImage!
var pages: [[Item]] = []
for gray in [1.0, 0.0] {
    let context = CGContext(data: nil, width: source.width, height: source.height, bitsPerComponent: 8, bytesPerRow: 0,
                            space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
    let all = CGRect(x: 0, y: 0, width: source.width, height: source.height)
    context.setFillColor(CGColor(gray: gray, alpha: 1)); context.fill(all); context.draw(source, in: all)
    let request = VNRecognizeTextRequest()
    request.recognitionLanguages = ["zh-Hant", "en-US"]; request.recognitionLevel = .accurate; request.usesLanguageCorrection = false
    try VNImageRequestHandler(cgImage: context.makeImage()!).perform([request])
    pages.append((request.results ?? []).map { r in
        let b = r.boundingBox
        return Item(text: r.topCandidates(1)[0].string, x: b.minX, y: 1 - b.midY, w: b.width)
    })
}
print(String(decoding: try JSONEncoder().encode(pages), as: UTF8.self))
'''


def table(app, lang):
    """編好的 .strings 可能是文字或二進位，交給 plutil 讀"""
    p = subprocess.run(['plutil', '-convert', 'json', '-o', '-', str(app / f'Contents/Resources/{lang}.lproj/Localizable.strings')], capture_output=True)
    return json.loads(p.stdout) if p.returncode == 0 else {}


def bundle(apps, old):
    """建置結果；old：拿掉之前的 app，每一項都要找得到（負對照）"""
    for app in apps:
        contents, label = app / 'Contents', app.parent.name
        info, binary = plistlib.loads((contents / 'Info.plist').read_bytes()), (contents / 'MacOS/Shiyin').read_bytes()
        found = [w for w in GONE_TYPES if w.encode() in binary]
        check(f'{label}：執行檔裡{"找得到" if old else "沒有"}拿掉的型別', len(binary) > 1_000_000 and found == (GONE_TYPES if old else []), f'{len(binary):,} 位元組；找到 {found}')
        for lang in ('zh-Hant', 'zh-Hans', 'en'):
            strings = table(app, lang)
            left = [k for k, v in strings.items() if GONE_TEXTS.search(k + '\n' + str(v))]
            check(f'{label}：{lang} 的字串表{"找得到" if old else "沒有"}伺服器、雲端的字', len(strings) >= 1000 and bool(left) == old, f'共 {len(strings)} 條；{len(left)} 條：{[k[:16] for k in left[:4]]}')
        if not old:
            schemes = [s for t in info.get('CFBundleURLTypes', []) for s in t.get('CFBundleURLSchemes', [])]
            check(f'{label}：Info.plist 還有 shiyin 這個網址', schemes == ['shiyin'], str(schemes))


def prepare(out):
    """假的整理工具、讀圖的小程式、一段真的有人說話的錄音"""
    tools = out / 'tools'
    tools.mkdir(parents=True, exist_ok=True)
    for name in TOOLS:
        (tools / name).write_text(FAKE)
        (tools / name).chmod(0o755)
    (out / 'ocr.swift').write_text(OCR)
    b = run('swiftc', '-O', '-o', out / 'ocr', out / 'ocr.swift')
    if b.returncode:
        stop(f'讀圖的小程式編不起來：{b.stderr[-800:]}')
    words = '大家好，今天討論產品的上線時程。設計稿下週三完成，測試要三天，月底以前發布。'
    if run('/usr/bin/say', '-v', 'Meijia', '-o', out / 'talk.aiff', words * 2).returncode:
        run('/usr/bin/say', '-o', out / 'talk.aiff', words * 2)
    a = run('/usr/bin/afconvert', '-f', 'm4af', '-d', 'aac', out / 'talk.aiff', out / 'talk.m4a')
    check('假的整理工具、讀圖的小程式、錄音準備好了', a.returncode == 0 and (out / 'talk.m4a').stat().st_size > 10_000, a.stderr[-200:])


def launch_args(phase, out):
    values = {**BASE_ARGS, **{**PHASES, **EXTRA_PHASES}[phase][1], 'debugToolDirectory': out / 'tools'}
    return ' '.join(f'-{k} {f"<{str(v).lower()}/>" if isinstance(v, bool) else v}' for k, v in values.items())


def connect(home, write=False):
    db = sqlite3.connect(f'file:{home / "shiyin.sqlite"}?mode={"rw" if write else "ro"}', uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def query(home, sql, *a):
    with closing(connect(home)) as db:
        return [dict(r) for r in db.execute(sql, a)]


def meeting(home, language='zh'):
    return query(home, 'SELECT * FROM meetings WHERE language = ? ORDER BY id LIMIT 1', language)[0]


def shared_fields(home):
    return [{k: m[k] for k in SHARED} for m in [meeting(home)]] + query(home, 'SELECT meeting_id, server, share_id, created_at FROM meeting_shares')


def job(home, language, kind):
    rows = query(home, 'SELECT * FROM jobs WHERE meeting_id = ? AND kind = ? ORDER BY id DESC LIMIT 1', meeting(home, language)['id'], kind)
    return rows[0] if rows else {}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def reset_domain(domain, values):
    if domain != TEST:
        stop(f'{domain} 不是測試網域')
    run('/usr/bin/defaults', 'delete', domain)
    if not values:   # delete 只清內容，會留下空的網域檔；再刪一次 defaults 會回報失敗（check.sh 的收尾）
        (Path.home() / f'Library/Preferences/{domain}.plist').unlink(missing_ok=True)
    else:
        path = Path(tempfile.mkstemp(suffix='.plist')[1])
        path.write_bytes(plistlib.dumps(values))
        run('/usr/bin/defaults', 'import', domain, path)
        path.unlink()
    if saved(domain) != values:
        stop(f'寫不進測試網域 {domain}')


def add_job(db, language, kind, status, payload=None, error=None, error_kind=None):
    mid, at = db.execute('SELECT id, created_at FROM meetings WHERE language = ? ORDER BY id LIMIT 1', (language,)).fetchone()
    db.execute('INSERT INTO jobs (meeting_id, kind, status, payload, error, error_kind, created_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
               (mid, kind, status, payload, error, error_kind, at, at if status == 'failed' else None))
    return mid


def seed(phase, home, domain, out):
    """app 關著時：家目錄換成 base 那次的複本（或空的），測試網域換成這一段要的設定"""
    if not home.name.startswith('home-') or home.resolve() == (Path.home() / 'Library/Application Support/Shiyin').resolve():
        stop(f'{home} 不像這次的暫存家目錄')
    (out / 'tools/calls.log').unlink(missing_ok=True)
    disk, _, _, queued = {**PHASES, **EXTRA_PHASES}[phase]
    if disk is None:
        return
    shutil.rmtree(home, ignore_errors=True)
    if phase in ('base', 'import', 'old-links'):
        home.mkdir(parents=True)
    else:
        shutil.copytree(out / 'template', home)
    reset_domain(domain, disk)
    if phase in ('base', 'import', 'old-links'):
        return
    with closing(connect(home, True)) as db, db:
        if queued:
            add_job(db, 'zh', 'summarize', 'queued')
        if phase in ('old', 'shots'):
            mid = db.execute("SELECT id FROM meetings WHERE language = 'zh' ORDER BY id LIMIT 1").fetchone()[0]
            db.execute('UPDATE meetings SET shared_from = ?, shared_id = ?, notes_by = ? WHERE id = ?', (*SHARED.values(), mid))
            if phase == 'old':
                db.execute("INSERT INTO meeting_shares VALUES (?, 'https://shiyin.example.com', ?, '2026-12-01T00:00:00Z')", (mid, 'ef' * 16))
                add_job(db, 'zh', 'transcribe', 'queued', json.dumps({'remoteId': 'remote-1'}))
                add_job(db, 'en', 'summarize', 'failed', error=QUOTA, error_kind='LLMError.quota')
    if phase == 'saved':
        (home / 'enterprise-glossary.json').write_text(json.dumps({'terms': ['Example']}))
        (out / 'glossary.sha').write_text(digest(home / 'enterprise-glossary.json'))


class Server:
    """本機的測試伺服器：只記下誰連進來，不回應（舊版才不會跳出要人按的視窗）"""
    def __init__(self):
        self.hits, self.sock = [], socket.create_server(('127.0.0.1', 0))
        self.url = f'http://127.0.0.1:{self.sock.getsockname()[1]}'
        self.held = []
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            c, _ = self.sock.accept()
            self.held.append(c)
            c.settimeout(3)
            try:
                self.hits.append(c.recv(200).split(b'\r\n')[0].decode(errors='replace'))
            except OSError:
                self.hits.append('（連進來，沒有送要求）')


class App:
    def __init__(self, a):
        self.home, self.run_ctl, self.pid, self.out = a.home, a.ctl, a.pid, a.out
        self.shots = a.out / 'shots'
        self.shots.mkdir(exist_ok=True)

    def ctl(self, *args):
        p = run(self.run_ctl, *args)
        if p.returncode:
            stop(f'shiyinctl {args[0]} 失敗：{p.stderr[-200:]}')

    def output(self, name, *args, path=None):
        """送指令、等它寫出 JSON"""
        path = path or self.out / f'{name}.json'
        path.unlink(missing_ok=True)
        self.ctl(name, *args, path)
        for _ in range(100):
            time.sleep(0.1)
            try:
                return json.loads(path.read_text())
            except (OSError, ValueError):
                pass
        stop(f'{name} 沒有寫出結果（DEBUG 版還在嗎？pid {self.pid}）')

    def state(self):
        return self.output('state')

    def wait(self, ok, seconds=20):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                if ok():
                    return True
            except (IndexError, KeyError, sqlite3.OperationalError):
                pass
            time.sleep(0.3)
        return False

    def calls(self):
        path = self.out / 'tools/calls.log'
        return path.read_text().splitlines() if path.exists() else []

    def read(self, name, command, *key):
        """app 自己把視窗畫成圖，再讀圖上的字；回傳白底、黑底各一份"""
        png = self.shots / f'{name}.png'
        png.unlink(missing_ok=True)
        self.ctl(command, png, *key)
        for _ in range(50):
            time.sleep(0.2)
            if png.exists() and png.stat().st_size:
                break
        else:
            stop(f'畫不出 {name}')
        time.sleep(0.3)
        p = run(self.out / 'ocr', png)
        return json.loads(p.stdout) if p.returncode == 0 else stop(f'讀不了 {png.name}：{p.stderr[-200:]}')

    def page(self, name, *preview):
        """設定、引導的一頁：開在桌面層（被所有視窗蓋住），讀完關掉"""
        window = 'onboarding-preview' if preview[0] == 'onboarding' else 'settings-preview'
        self.ctl('preview', *preview)
        time.sleep(4)
        try:
            return self.read(name, 'mawindowshot', window)
        finally:
            self.ctl('closewindow', window)


def row(pages, label):
    """設定頁右邊那一欄裡，跟 label 同一列的字"""
    for items in pages:
        for a in items:
            if label in a['text'] and a['x'] > 0.27:
                return ' '.join(b['text'] for b in sorted(items, key=lambda b: b['x']) if b['x'] >= a['x'] and abs(b['y'] - a['y']) < 0.015)
    return ''


def text(pages):
    return '\n'.join(b['text'] for items in pages for b in items)


def tool_page(app, name, want, *preview):
    """設定的「整理工具」那一列選的是什麼"""
    got = row(app.page(name, *preview), '整理工具')
    cli = [w for w in ('Claude', 'Codex', 'Antigravity') if w in got]
    return check(f'{name}：設定頁的「整理工具」是{want[0]}', all(w in got for w in want) and (want != NO_TOOL or not cli), got or '讀不到那一列')


def onboarding_page(app, name, cli):
    got = text(app.page(name, 'onboarding', '1'))
    has_cli, has_none = 'claude CLI' in got or 'Claude Code' in got, '只要逐字稿' in got
    return check(f'{name}：引導的「整理工具」{"選中 Claude" if cli else "是不整理，沒有選中 CLI"}', (has_cli, has_none) == (cli, not cli), got[:200])


def no_network(app):
    """引導頁一打開就會下載模型：改到沒有人聽的埠，馬上失敗（說話者辨識的模型由 REGISTRY_URL 擋）"""
    for model in re.search(r'enum Model: String[^{]*\{\s*case ([^\n]+)', (SRC / 'Services/ModelStore.swift').read_text())[1].split(', '):
        app.ctl('modelurl', model, 'http://127.0.0.1:9/none')


def summarize_result(app, provider, called):
    """啟動時就排隊的整理做完了，以及整理工具是什麼、假的 CLI 有沒有被叫到"""
    done = app.wait(lambda: job(app.home, 'zh', 'summarize').get('status') in ('failed', 'done'), 40)
    j = job(app.home, 'zh', 'summarize')
    got = app.output('summarizer')
    calls = app.calls()
    check(f'整理工具是 {provider}', got['provider'] == provider, got['provider'])
    check('排隊的整理有跑過', done, str(j))
    check(f'假的 CLI {"被叫去整理" if called else "一次都沒有被叫到"}', any(not c.split()[1:2] == ['auth'] for c in calls) if called else not calls, str(calls))
    if not called:
        check('排隊的整理停在「不整理」', j.get('status') == 'failed' and '不整理' in (j.get('error') or ''), str(j.get('error')))


def content(home, mid):
    """會議的內容（不含 id、時間戳記）"""
    m = query(home, 'SELECT * FROM meetings WHERE id = ?', mid)[0]
    return {'title': m['title'], 'date': m['meeting_date'], 'participants': m['participants'], 'language': m['language'], 'userNotes': m['user_notes'],
            'notes': json.loads(m['notes']) if m['notes'] else None,
            'segments': query(home, "SELECT start, end, text, speaker FROM segments WHERE meeting_id = ? AND kind = 'final' ORDER BY seq", mid),
            'speakers': query(home, 'SELECT idx, name FROM speakers WHERE meeting_id = ? ORDER BY idx', mid),
            'bookmarks': query(home, 'SELECT time, label FROM bookmarks WHERE meeting_id = ? ORDER BY time', mid)}


def app_base(app):
    tools = app.state()['tools']
    paths = {'claude': (tools.get('claude') or {}).get('path'), 'codex': (tools.get('codex') or {}).get('path'), 'agy': tools.get('agy')}
    if paths != {n: str(app.out / 'tools' / n) for n in TOOLS}:   # 之後每一段都靠它：不是假的就整個停下來
        stop(f'app 找到的整理工具不是假的，不能繼續：{paths}')
    check('app 找到的 claude、codex、agy 都是假的', True)
    app.ctl('seedfixtures', ROOT / 'shared/golden/fixtures.json', 'zh', 'en', 'ja')
    if not app.wait(lambda: len(query(app.home, 'SELECT id FROM meetings')) == 3):
        stop('示範會議放不進去')
    time.sleep(1)
    zh = meeting(app.home)
    shutil.copy(app.out / 'talk.m4a', app.home / 'audio' / zh['audio_file'])
    app.ctl('reload')
    (app.out / 'packages').mkdir(exist_ok=True)
    # 有錄音有紀錄（zh）、沒有錄音檔（en）、沒有會議紀錄（ja，視窗裡只能勾 .shiyin）
    for language, items in (('zh', 'pdf,docx,shiyin'), ('en', 'pdf,docx,shiyin'), ('ja', 'shiyin')):
        old = set((app.home / 'tmp').glob('email-*'))
        path = app.out / f'email-{language}.json'
        got = app.output('shareemail', meeting(app.home, language)['id'], items, path=path)
        made = [f for d in set((app.home / 'tmp').glob('email-*')) - old for f in d.iterdir()]
        heads = {f.suffix[1:]: f.read_bytes()[:4] for f in made}
        want = {'pdf': b'%PDF', 'docx': b'PK\x03\x04', 'shiyin': b'PK\x03\x04'}
        check(f'email 的附件（{language}）', heads == {k: want[k] for k in items.split(',')} and all(f['bytes'] > 500 for f in got.get('files', [])), f'{got.get("error", "")} {sorted(heads)}')
        for f in made:
            if f.suffix == '.shiyin':
                shutil.copy(f, app.out / f'packages/{language}.shiyin')


def app_saved(app):
    app.wait(lambda: app.state()['errorMessage'])
    s = app.state()
    check('說明出現，兩句中間空一行', s['errorMessage'] == TOOL + '\n\n' + ENGINE, s['errorMessage'])
    check('轉錄引擎換回以前的本機引擎', s['transcriptionEngine'] == 'qwen', s['transcriptionEngine'])
    summarize_result(app, 'none', False)
    want, now = {**PHASES['saved'][0], P: 'none', E: 'qwen'}, saved(TEST)
    check('打開設定之前，其他的鍵都沒有動', all(now.get(k) == v for k, v in want.items()), str(sorted(k for k, v in want.items() if now.get(k) != v)))
    # preview 後面給不認得的字：用存著的頁面打開（帳號那一頁不在了）；設定視窗一開就把停著的那一頁記下來
    tool_page(app, 'saved-page', NO_TOOL, 'saved')
    check('舊的公司詞彙表檔不動', digest(app.home / 'enterprise-glossary.json') == (app.out / 'glossary.sha').read_text())


def app_saved_again(app):
    time.sleep(3)
    s = app.state()
    check('重開後說明不再出現', s['errorMessage'] == '', s['errorMessage'])
    check('重開後還是不整理、qwen', (app.output('summarizer')['provider'], s['transcriptionEngine']) == ('none', 'qwen'))
    check('重開後假的 CLI 沒有被叫到', not app.calls(), str(app.calls()))


def app_engine(app):
    app.wait(lambda: app.state()['errorMessage'])
    s = app.state()
    check('沒有可用的引擎紀錄：換成 breeze，說明只有轉錄那一句', (s['errorMessage'], s['transcriptionEngine']) == (ENGINE, 'breeze'), f'{s["errorMessage"]}、{s["transcriptionEngine"]}')


def app_args(app):
    summarize_result(app, 'none', False)
    s = app.state()
    check('這次用本機引擎，沒有說明', (s['errorMessage'], s['transcriptionEngine']) == ('', 'breeze'), f'{s["errorMessage"]}、{s["transcriptionEngine"]}')


def app_layer1(app, phase):
    summarize_result(app, 'none', False)
    no_network(app)
    tool_page(app, f'{phase}-provider', NO_TOOL, 'settings', 'provider')
    engine = row(app.page(f'{phase}-transcription', 'settings', 'transcription'), '正式轉錄')
    check(f'{phase}：設定頁的「正式轉錄」是 Breeze', 'Breeze' in engine, engine or '讀不到那一列')
    onboarding_page(app, f'{phase}-onboarding', False)
    time.sleep(2)
    check(f'{phase}：打開設定、引導之後，假的 CLI 還是沒有被叫到', not app.calls(), str(app.calls()))


def app_layer1_control(app):
    """失效對照：第 1 層也關掉，上面的三種檢查要各自判成不符"""
    global expected
    before, expected = len(failed), '（預期的不符）'
    summarize_result(app, 'none', False)
    no_network(app)
    tool_page(app, 'control-provider', NO_TOOL, 'settings', 'provider')
    onboarding_page(app, 'control-onboarding', False)
    got, failed[before:], expected = failed[before:], [], ''
    for name in ('整理工具是 none', '假的 CLI 一次都沒有被叫到', 'control-provider', 'control-onboarding'):
        check(f'失效對照：第 1 層關掉時「{name}」判成不符', any(f.startswith(name) for f in got), str(got))


def app_detect(app):
    summarize_result(app, 'claude', True)
    no_network(app)
    tool_page(app, 'detect-provider', CLI_TOOL, 'settings', 'provider')
    onboarding_page(app, 'detect-onboarding', True)
    check('沒存過時，設定頁照舊檢查登入', any(c.startswith('claude auth') for c in app.calls()), str(app.calls()))


def app_old(app):
    done = app.wait(lambda: job(app.home, 'zh', 'transcribe').get('status') in ('done', 'failed'), 120)
    j, zh, en = job(app.home, 'zh', 'transcribe'), meeting(app.home), meeting(app.home, 'en')
    check('payload 有 remoteId 的轉錄在這台 Mac 做完', done and j['status'] == 'done' and zh['transcribed_with'] == 'system', f'{j.get("status")}、{j.get("error")}、{zh["transcribed_with"]}')
    want = [SHARED, {'meeting_id': zh['id'], 'server': 'https://shiyin.example.com', 'share_id': 'ef' * 16, 'created_at': '2026-12-01T00:00:00Z'}]
    check('轉錄完，別人分享的欄位都在', shared_fields(app.home) == want, str(shared_fields(app.home)))
    app.ctl('info', zh['id'], '改過的標題', zh['meeting_date'], zh['participants'])
    check('改標題有存進去', app.wait(lambda: meeting(app.home)['title'] == '改過的標題'))
    check('改標題後，別人分享的欄位都在', shared_fields(app.home) == want, str(shared_fields(app.home)))

    app.ctl('select', en['id'])
    check('額度用完的舊失敗顯示「整理失敗」', app.wait(lambda: (s := app.state())['selection'] == en['id'] and s.get('detailStatus') == '整理失敗'), str(app.state().get('detailStatus')))
    shown = text(app.read('old-quota', 'windowshot', 'main'))
    check('會議頁顯示原本的訊息', '額度用完' in shown, shown[:300])
    links(app, en['id'], zh['id'])
    jobs = len(query(app.home, 'SELECT id FROM jobs'))
    app.ctl('retry', en['id'])
    check('按重試：照現在的整理工具說明原因', app.wait(lambda: '不整理' in app.state()['errorMessage']), app.state()['errorMessage'])
    check('按重試：沒有多排工作，假的 CLI 沒有被叫到', len(query(app.home, 'SELECT id FROM jobs')) == jobs and not app.calls(), str(app.calls()))


def send_links(app, server):
    base = urllib.parse.quote(server.url, safe='')
    app.ctl('maopenurl', f'shiyin://share?server={base}')
    time.sleep(2)
    incomplete = app.state()
    app.ctl('maopenurl', f'shiyin://join?server={base}')
    app.ctl('maopenurl', f'shiyin://share?server={base}&id={LINK_ID}')
    time.sleep(3)
    return incomplete


def links(app, current, target):
    server = Server()
    incomplete, s = send_links(app, server), app.state()
    check('以前的邀請、分享連結：沒有連到伺服器', not server.hits, str(server.hits))
    check('以前的連結：沒有訊息，選取的會議不變', (incomplete['errorMessage'], s['errorMessage'], s['selection']) == ('', '', current), f'{s["errorMessage"]}、{s["selection"]}')
    app.ctl('maopenurl', f'shiyin://open?meeting={target}')   # 正對照：證明 maopenurl 真的有送到
    check('shiyin://open 照舊打開那一場', app.wait(lambda: app.state()['selection'] == target), str(app.state()['selection']))
    asn = run('/usr/bin/lsappinfo', 'front').stdout.strip()
    front = run('/usr/bin/lsappinfo', 'info', '-only', 'pid', asn).stdout
    pid = re.search(r'pid"?\s*=\s*(\d+)', front)
    check('測試版沒有跑到最前面', pid is not None and int(pid[1]) != app.pid, front.strip()[:200])


def app_old_links(app):
    """負對照：拿掉之前的版本，同一套測法要看得到連線和訊息"""
    server = Server()
    incomplete = send_links(app, server)
    app.wait(lambda: len(server.hits) >= 2, 10)
    check('負對照：舊版收到不完整的分享連結，有錯誤訊息', bool(incomplete['errorMessage']), incomplete['errorMessage'])
    check('負對照：舊版的邀請連結會連線', any('/info' in h for h in server.hits), str(server.hits))
    check('負對照：舊版的分享連結會連線', any(LINK_ID in h for h in server.hits), str(server.hits))


def app_import(app):
    source = app.out / 'template'
    for n, language in enumerate(('zh', 'en', 'ja'), 1):
        app.ctl('import', app.out / f'packages/{language}.shiyin')
        if not check(f'{language}.shiyin 匯入另一個家目錄', app.wait(lambda: len(query(app.home, 'SELECT id FROM meetings')) == n), app.state()['errorMessage']):
            continue
        time.sleep(1)
        a, b = content(source, meeting(source, language)['id']), content(app.home, meeting(app.home, language)['id'])
        diff = [k for k in a if a[k] != b[k]]
        check(f'{language}：匯入的內容跟原本相同', not diff, '、'.join(diff))
    new = app.home / 'audio' / meeting(app.home)['audio_file']
    check('錄音也一起匯入', new.is_file() and digest(new) == digest(app.out / 'talk.m4a'))


def app_shots(app, lang):
    """要人看一眼的畫面（AC-11）；app 自己畫，不用螢幕錄製權限"""
    app.ctl('select', meeting(app.home)['id'])
    app.ctl('tab', 'summary')
    app.ctl('windowlevel', 'main', 'desktop')   # 拉高才看得到最下面的「由…整理」；放到桌面層，不蓋住使用者的視窗
    app.ctl('windowsize', '1200', '1500')
    time.sleep(3)
    app.read(f'main-{lang}', 'windowshot', 'main')
    app.ctl('sidebar', 'glossary')
    time.sleep(2)
    app.read(f'glossary-{lang}', 'windowshot', 'main')
    app.ctl('sidebar', 'meetings')
    for n in range(10):
        page = app.page(f'settings-{n}-{lang}', 'settings', str(n))
        if n == 0:   # 側欄每一頁都讀得到，才能說沒有「帳號」
            side = [b['text'] for items in page for b in items if b['x'] < 0.25]
            want = ('整理工具', '範本', '錄音', '轉錄', '模型與空間', '說話者', '詞彙表', '一般', '工具', '檢查與更新') if lang == 'zh' else \
                ('Summarizer', 'Templates', 'Recording', 'Transcription', 'Models & Storage', 'Speakers', 'Glossary', 'General', 'Tools', 'Status & Updates')
            missing = [w for w in want if not any(w in t for t in side)]   # 「AI 工具」只比後半：讀圖會把大寫 I 認成小寫 l
            check(f'{lang}：設定的側欄十頁都在，沒有「帳號」', not missing and not any('帳號' in t or 'Account' in t for t in side), f'少了 {missing}；{side}')
    no_network(app)
    for n in range(3):
        app.page(f'onboarding-{n}-{lang}', 'onboarding', str(n))
    app.ctl('shareopensheet', meeting(app.home)['id'])
    time.sleep(2)
    app.read(f'share-{lang}', 'mawindowshot', 'sheet')
    app.ctl('openwindow', 'guide')
    for _ in range(10):   # 馬上放到桌面層：停在一般視窗層會擋到使用者，滑鼠經過也會捲到它
        time.sleep(0.2)
        app.ctl('windowlevel', 'guide', 'desktop')
    top = [b['text'] for items in app.read(f'guide-{lang}', 'mawindowshot', 'guide') for b in items if b['y'] < 0.25]
    title = '使用說明' if lang == 'zh' else 'Guide'
    check(f'{lang}：使用說明從最上面開始', any(title in t for t in top), str(top))
    app.ctl('closewindow', 'guide')
    check(f'{lang}：畫面拍好了，請看一眼', True)


def after(phase, home, domain, out):
    """關掉之後核對磁碟上的設定；base 另外留一份家目錄給後面用"""
    disk, _, changed, _ = {**PHASES, **EXTRA_PHASES}[phase]
    if phase == 'saved-again':
        disk, changed = PHASES['saved'][0], PHASES['saved'][2]
    now, want = saved(domain), {**disk, **changed}
    wrong = {k: now.get(k) for k in set(want) | {P, E} if now.get(k) != want.get(k)}
    check(f'{phase}：關掉後磁碟上的設定', not wrong, f'不符：{sorted(wrong.items(), key=str)}')
    if phase == 'base':
        with closing(connect(home, True)) as db:
            db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        shutil.rmtree(out / 'template', ignore_errors=True)
        shutil.copytree(home, out / 'template')


def mcp(app, domain, out, blocked):
    """以前被公司關掉 MCP 的登入資料還在：照本機的開關。用 --mcp 直接問，不會開視窗"""
    home = out / 'home-mcp'
    shutil.rmtree(home, ignore_errors=True)
    shutil.copytree(out / 'template', home)
    title = meeting(home, 'en')['title']
    asks = [('list_meetings', {}), ('search_meetings', {'query': 'SendGrid'}), ('get_transcript', {'meeting_id': meeting(home, 'en')['id']})]
    lines = [{'jsonrpc': '2.0', 'id': 0, 'method': 'initialize', 'params': {'protocolVersion': '2025-06-18'}}, {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}]
    lines += [{'jsonrpc': '2.0', 'id': i + 2, 'method': 'tools/call', 'params': {'name': n, 'arguments': a}} for i, (n, a) in enumerate(asks)]
    for enabled in (True, False):
        reset_domain(domain, {'mcpEnabled': enabled, 'enterpriseServerAccount': ACCOUNT})
        p = run(app / 'Contents/MacOS/Shiyin', '--mcp', input='\n'.join(map(json.dumps, lines)) + '\n', timeout=60,
                env={'HOME': str(Path.home()), 'PATH': '/usr/bin:/bin', 'SHIYIN_HOME': str(home)})
        replies = {m.get('id'): m.get('result', {}) for m in map(json.loads, filter(None, p.stdout.splitlines()))}
        tools = replies.get(1, {}).get('tools', [])
        answers = [((replies.get(i + 2, {}).get('content') or [{}])[0].get('text', ''), replies.get(i + 2, {}).get('isError')) for i in range(len(asks))]
        read = title in answers[0][0] and all('SendGrid' in t for t, _ in answers[1:]) and not any(e for _, e in answers)
        refused = all(e for _, e in answers)
        if enabled:
            name = '負對照：舊版照登入資料擋下來' if blocked else 'MCP：本機開著就能列、搜尋、讀會議，不管以前公司關過'
            check(name, p.returncode == 0 and len(tools) >= 5 and (refused and not read if blocked else read), str([(t[:60], e) for t, e in answers]))
        else:
            check('MCP：本機關著就拒絕', p.returncode == 0 and refused and (blocked or all('turned off' in t and 'Let AI tools read meetings" in Shiyin › Settings › AI Tools (AI 工具)' in t for t, _ in answers)), str([(t[:60], e) for t, e in answers]))
    reset_domain(domain, {})
    shutil.rmtree(home)


def patch_old(src):
    """拿掉之前的原始碼（暫存的複本）加上同一個 maopenurl、不搶前景的開關，其他不動"""
    links = 'Sources/Shiyin/Fork/Debug/ForkDebugLinks.swift'
    shutil.copy(ROOT / links, src / links)
    for name, old, new in (
            ('ForkDebug.swift', '        "windowshot", "mawindowshot",', '        "windowshot", "mawindowshot", "maopenurl",'),
            ('ForkDebug.swift', '        case "mawindowshot":', '        case "maopenurl": ForkDebugLinks.open(args[1])\n        case "mawindowshot":'),
            ('../ForkStartup.swift', '    static func install(_ model: AppModel) {\n', '    static func install(_ model: AppModel) {\n        #if DEBUG\n        ForkDebugLinks.install()\n        #endif\n')):
        path = src / 'Sources/Shiyin/Fork/Debug' / name
        body = path.read_text()
        if body.count(old) != 1:
            stop(f'{name} 裡找不到「{old.strip()}」，負對照要跟著改')
        path.write_text(body.replace(old, new))
    print('舊版的暫存複本加好 maopenurl')


APP_STEPS = {'base': app_base, 'saved': app_saved, 'saved-again': app_saved_again, 'engine-none': app_engine, 'engine-bad': app_engine, 'args': app_args,
             'layer1': lambda a: app_layer1(a, 'layer1'), 'layer1-random': lambda a: app_layer1(a, 'layer1-random'), 'layer1-control': app_layer1_control,
             'detect': app_detect, 'old': app_old, 'old-links': app_old_links, 'import': app_import}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('step', choices=['offline', 'build', 'prepare', 'phases', 'launch-args', 'seed', 'app', 'after', 'mcp', 'patch-old', 'clean'])
    ap.add_argument('names', nargs='*')
    ap.add_argument('--out', type=Path)
    ap.add_argument('--home', type=Path)
    ap.add_argument('--ctl', type=Path)
    ap.add_argument('--app', type=Path)
    ap.add_argument('--pid', type=int)
    ap.add_argument('--domain', default=TEST)
    ap.add_argument('--lang', default='zh')
    ap.add_argument('--control', action='store_true')
    ap.add_argument('--old', action='store_true', help='build、mcp：對象是拿掉之前的版本，要判成不符（負對照）')
    a = ap.parse_intermixed_args()   # 選項可以寫在路徑、階段的前面
    phase = a.names[0] if a.names else ''
    if a.step in ('launch-args', 'seed', 'app', 'after') and phase not in {**PHASES, **EXTRA_PHASES}:
        ap.error(f'不認得的階段：{phase or "（沒有給）"}')
    if a.step in ('build', 'patch-old') and not a.names:
        ap.error(f'{a.step} 要給路徑')
    needs = {'offline': ['out'], 'prepare': ['out'], 'launch-args': ['out'], 'seed': ['out', 'home'], 'app': ['out', 'home', 'ctl', 'pid'], 'after': ['out', 'home'], 'mcp': ['out', 'app']}
    if missing := [n for n in needs.get(a.step, []) if getattr(a, n) is None]:
        ap.error(f'{a.step} 要給 --' + '、--'.join(missing))
    if a.out:
        a.out = a.out.resolve()
        a.out.mkdir(parents=True, exist_ok=True)
    if a.step == 'phases':
        return print(' '.join(PHASES))
    if a.step == 'launch-args':
        return print(launch_args(phase, a.out))
    if a.step == 'clean':
        return reset_domain(a.domain, {})
    if a.step == 'patch-old':
        return patch_old(Path(phase))
    if a.step == 'seed':
        return seed(phase, a.home, a.domain, a.out)
    if a.step == 'offline':
        offline(a.out, a.control)
    elif a.step == 'build':
        bundle([Path(n) for n in a.names], a.old)
    elif a.step == 'prepare':
        prepare(a.out)
    elif a.step == 'app':
        app_shots(App(a), a.lang) if phase == 'shots' else APP_STEPS[phase](App(a))
    elif a.step == 'after':
        after(phase, a.home, a.domain, a.out)
    elif a.step == 'mcp':
        mcp(a.app, a.domain, a.out, a.old)
    print(f'{len(failed)} 項不符' if failed else '全部通過')
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
