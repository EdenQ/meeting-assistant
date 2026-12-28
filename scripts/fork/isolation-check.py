#!/usr/bin/env python3
"""fork 功能隔離的檢查（fork design §F0.2、§F0.3）。

上游檔（上游 tag 裡就有的檔）裡 fork 改動的每一行都要是接點：
  - 加的每一行同一行要有 `MA-FORK(F#)`（Swift `// MA-FORK(F#)`、腳本 `# MA-FORK(F#)`）；接點的範圍就是那一行。
  - 拿掉或換掉上游的每一行都要登記在 manifest 的 features.F#.removed.lines（基準的行號），旁邊有接點也一樣；
    整個刪掉的上游檔登記在 removed.files。登記要跟實際完全一致，多的、少的都算錯（DF36）。
  - removed.absent 的字樣不能再出現（零殘留）。
  - 大改的檔可以登記在 ownedFiles、由 fork 接管：只免「加的行要標記」「拿掉的行要登記」，條件見 read_owned（DF36、F28）。
  - 行數不設上限（2026-12-22 起，fork design DF35）：輸出照樣列出上游程式、腳本裡 fork 的行數給審查參考。
manifest.json 列的 fork 檔要存在、符號要找得到宣告、markers 要跟程式裡實際的接點一致（多的、少的都算錯）。

用法：
  python3 scripts/fork/isolation-check.py            # 檢查（exit 1 表示有問題）
  python3 scripts/fork/isolation-check.py --write    # 照程式裡實際的接點重寫 manifest 的 markers、upstreamFiles（行號）
                                                     # （不會動 removed、ownedFiles：不小心刪掉的上游程式不會被順手登記）
  python3 scripts/fork/isolation-check.py --register-removal <F#> <檔>[:<起>-<迄>] …
                                                     # 把列出來的檔裡還沒登記的刪除寫進 F# 的 removed，並印出來給審查看；
                                                     # 參數不對 exit 2、manifest 不變；有要明寫範圍的 exit 1
  python3 scripts/fork/isolation-check.py --base <ref>   # 預設 refs/upstream-tags/<manifest upstream.base.tag>
  python3 scripts/fork/isolation-check.py --root <repo>  # 檢查別的 repo（isolation-check-test.py 的測試資料用）
上游的檔被搬走、改名、換類型（例如換成連結）都算拿掉：比對一律 --no-renames（改名變成刪舊的、加新的），
另外直接核對基準裡每個在檢查範圍的上游檔現在還在、還是一般檔。
內容跟基準不同的檔一定要看得出是哪幾行：強制文字比對，再用基準的內容驗算；對不起來就失敗，不當成「加 0、減 0」。
"""
import argparse
import functools
import hashlib
import json
import os
import re
import subprocess
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
MANIFEST = os.path.join(ROOT, 'docs', 'fork', 'manifest.json')
MARKER = re.compile(r'MA-FORK\((F[0-9]+|DF[0-9]+)\)')
# 上游的程式：算行數、一定要全部是接點
CODE = re.compile(r'^(Sources/.*\.swift|Package\.swift)$')
# 上游的腳本：一定要全部是接點，不算進程式的行數
SCRIPTS = re.compile(r'^scripts/[^/]+\.(sh|swift)$|^scripts/dev/[^/]+\.(sh|swift)$')
# 不檢查的上游檔（理由寫在 fork design §F0.3）：文件、翻譯表、圖示、Info.plist 由 brand.py 管；CLAUDE.md、README 是說明
SKIP_NOTE = '文件、README、CLAUDE.md、翻譯表、Info.plist、圖示、.github 不在檢查範圍（fork design §F0.3）'


# GIT_DIFF_OPTS 會蓋掉 -U1；GIT_EXTERNAL_DIFF 會換掉整個 diff
GIT_ENV = {k: v for k, v in os.environ.items() if k not in ('GIT_DIFF_OPTS', 'GIT_EXTERNAL_DIFF')}


def git_bytes(*args):
    return subprocess.run(['git', '--no-replace-objects', *args], cwd=ROOT, env=GIT_ENV, capture_output=True, check=True).stdout


def text_of(data):
    """不轉換換行（CR 要留著看得到）；不是 UTF-8 的位元組寫成 \\xNN"""
    return data.decode('utf-8', 'backslashreplace')


def git(*args):
    return text_of(git_bytes(*args))


@functools.lru_cache(maxsize=None)
def base_blobs(base):
    """基準裡的檔 → blob 的 id"""
    entries = [e.split('\t', 1) for e in git('ls-tree', '-r', '-z', base).split('\0') if e]
    return {path: meta.split()[2] for meta, path in entries}


def upstream_files(base):
    return set(base_blobs(base))


def read_bytes(path):
    with open(os.path.join(ROOT, path), 'rb') as fh:
        return fh.read()


def same_content(base, path):
    """硬碟上的內容跟基準的 blob 相同。自己算 blob 的 id，不問 git（assume-unchanged、filter、換行轉換會讓 git 看不到改動）"""
    data, want = read_bytes(path), base_blobs(base)[path]
    return (hashlib.sha256 if len(want) == 64 else hashlib.sha1)(b'blob %d\0' % len(data) + data).hexdigest() == want


def git_changes(base):
    """{檔: 狀態}，git 認為跟基準不同的檔（還沒 commit、已 stage 的也算），不含新增的檔（新增的檔都是 fork 自己的）。
    --no-renames：改名一定變成 D（舊路徑）＋ A，舊路徑才會被檢查；M 包括只改權限；T 是換了類型（一般檔換成連結）"""
    out = git('diff', '--name-status', '-z', '--no-color', '--no-renames', '--no-ext-diff', '--diff-filter=MDT', base, '--').split('\0')
    return dict(zip(out[1::2], out[::2]))


class Unreadable(Exception):
    """內容跟基準不同，但看不出是哪幾行"""


def split_lines(data):
    """位元組 → 一行一行，換行留在行尾（最後一行可能沒有）"""
    parts = data.split(b'\n')
    return [p + b'\n' for p in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def segments(base, path):
    """回傳一處一處的改動 [(刪掉的 [(基準的行號, 內容)], 加的 [(現在的行號, 內容)])]；中間隔了沒改的行就是另一處。
    -U1 不用 -U0：刪掉的區塊前後有相同的行時，-U0 會把範圍報偏一行（fork design §F0.3）。
    選項都寫明，不受本機 gitconfig、.gitattributes 影響；--text：標成 binary、-diff 或內容有 NUL 的也列出行"""
    out = git_bytes('diff', '-U1', '--text', '--no-textconv', '--no-ext-diff', '--no-color', '--no-renames', '--indent-heuristic',
                    '--diff-algorithm=myers', base, '--', path)
    result, cur, last, old, new, inside = [], None, None, 0, 0, False   # 行先留原始的位元組（含換行），驗算過才轉成文字
    for line in out.split(b'\n'):
        m = re.match(rb'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@', line)
        if m:
            old, new, inside, cur, last = int(m.group(1)), int(m.group(3)), True, None, None
        elif not inside:   # 檔頭
            continue
        elif line.startswith(b'\\'):   # 「\ No newline at end of file」：講的是上一行
            if last:
                last[-1] = (last[-1][0], last[-1][1][:-1])
        elif line[:1] in (b'+', b'-'):
            if cur is None:
                cur = ([], [])
                result.append(cur)
            if line[:1] == b'-':
                last = cur[0]
                last.append((old, line[1:] + b'\n'))
                old += 1
            else:
                last = cur[1]
                last.append((new, line[1:] + b'\n'))
                new += 1
        else:
            cur = last = None
            old += 1
            new += 1
    verify(base, path, result)
    return [tuple([(n, text_of(x[:-1] if x.endswith(b'\n') else x)) for n, x in side] for side in seg) for seg in result]


def verify(base, path, segs):
    """驗算：基準的內容照 segs 拿掉、加上，要跟硬碟上的位元組完全相同（檔尾有沒有換行、不是 UTF-8 的位元組都算）；不同就丟 Unreadable"""
    before = split_lines(git_bytes('cat-file', 'blob', base_blobs(base)[path]))
    minus = dict(x for m, _ in segs for x in m)
    plus = dict(x for _, p in segs for x in p)
    kept = iter([x for n, x in enumerate(before, 1) if n not in minus])
    built = [plus[n] if n in plus else next(kept, b'') for n in range(1, len(before) - len(minus) + len(plus) + 1)]
    if b''.join(built) != read_bytes(path) or any(not n <= len(before) or before[n - 1] != x for n, x in minus.items()):
        raise Unreadable(f'{path}：內容跟基準不同，但 git diff 列出來的行對不起來，看不出改了什麼'
                         '（可能是 assume-unchanged、skip-worktree、filter 屬性或換行轉換），不能當成沒改')


def in_scope(path):
    return bool(CODE.match(path) or SCRIPTS.match(path))


def base_lines(base, path):
    return git('cat-file', 'blob', base_blobs(base)[path]).split('\n')


def spans(numbers):
    """行號 → 連續的範圍 [(起, 迄)]"""
    out = []
    for n in sorted(numbers):
        if out and n == out[-1][1] + 1:
            out[-1] = (out[-1][0], n)
        else:
            out.append((n, n))
    return out


def show_spans(numbers):
    return '、'.join(f'{a}-{b}' for a, b in spans(numbers))


def hook_code(text):
    """接點那一行去掉行尾的接點註解，manifest 用來對照"""
    m = MARKER.search(text)
    code = text[:m.start()] if m else text
    code = re.sub(r'\s*(//|#)\s*(l10n-skip\s*)?$', '', code.rstrip()).strip()
    return code


# ---------- 由 fork 接管的上游檔（ownedFiles，fork design §F0.3、DF36） ----------
OWN_PERCENT, OWN_LINES = 30, 40   # 基準的行拿掉、換掉這麼多才能接管（兩個都要）
OWN_HEADING = '由 fork 接管的上游檔'
# 不能接管：有專門的檢查靠它的接點、原始碼或函式位置。以後有新的檢查指定某個上游檔時，一起加進來
NOT_OWNABLE = {
    'Sources/Shiyin/App/ShiyinApp.swift', 'Sources/Shiyin/Capture/AudioSources.swift', 'Sources/Shiyin/Capture/Recorder.swift',
    'Sources/Shiyin/Debug/DebugControl.swift', 'Sources/Shiyin/Debug/GoldenDump.swift', 'Sources/Shiyin/Services/GlobalHotKey.swift',
    'Sources/Shiyin/Services/Subprocess.swift', 'Sources/Shiyin/Services/Updater.swift', 'Sources/Shiyin/Store/AppDatabase.swift',
    'Sources/Shiyin/Store/AppModel.swift', 'Sources/Shiyin/Store/Voiceprints.swift', 'Sources/Shiyin/Transcribe/SpeakerRecheck.swift',
    'Sources/Shiyin/Services/ReleaseNotes.swift', 'scripts/build-app.sh', 'scripts/export-signing-cert.sh', 'scripts/make-dmg.sh',
}


def owned_paths(f):
    """manifest 一個功能登記接管的路徑（格式不對的略過，由 read_owned 報）"""
    entries = f.get('ownedFiles')
    return [e['file'] for e in entries if isinstance(e, dict) and isinstance(e.get('file'), str)] if isinstance(entries, list) else []


FENCE = re.compile(r'( {0,3})(`{3,}|~{3,})(.*)')
LIST_MARK = r'(?:(?:[-*+]|\d{1,9}[.)])[ \t]+)'


def owned_in_design(fid):
    """docs/fork/design.md 核准接管的檔：回傳 (路徑, 從第幾行起看不準、不再算（沒有就是 0）)。只認一種固定的寫法，全部頂格：
      「## F#. …」那一章 → 剛好是 OWN_HEADING 的標題 → 緊接著的「- `完整路徑`：理由」，一行一個，中間可以空行；
      出現別的內容清單就結束（縮排的程式碼、引用、註解、內文都是「別的內容」）。
    這不是完整的 Markdown 解析，只要求一件事：畫面上不是正式清單的，不能算。圍欄照開頭的種類和長度找結尾，沒關就到檔尾；
    標題多認幾種（縮排、===、---），只會讓章提早結束；看不準的（圍欄外的 HTML、清單記號後面的圍欄、縮排比開頭少的圍欄內容）
    從那一行起都不算"""
    try:
        text = open(os.path.join(ROOT, 'docs', 'fork', 'design.md'), encoding='utf-8').read()
    except FileNotFoundError:
        return set(), 0
    out, chapter, listing, fence = set(), False, False, None
    for n, line in enumerate(text.split('\n'), 1):
        if fence:
            indent, char, length = fence
            if line.strip(' \t') and len(line.expandtabs(4)) - len(line.expandtabs(4).lstrip(' ')) < indent:
                return out, n   # 清單項目裡的圍欄，項目結束就跟著結束；也可能是頂層的圍欄，分不出來
            if re.fullmatch(rf' {{0,3}}{re.escape(char)}{{{length},}}[ \t]*', line):
                fence = None
        elif (m := FENCE.fullmatch(line)) and not (m[2][0] == '`' and '`' in m[3]):
            fence, listing = (len(m[1]), m[2][0], len(m[2])), False
        elif re.match(rf' {{0,3}}(?:{LIST_MARK}*<|{LIST_MARK}+(?:```|~~~))', line):
            return out, n
        elif re.match(r' {0,3}#{1,6}(?:[ \t]|$)', line):
            if re.match(r' {0,3}#{1,2}(?:[ \t]|$)', line):
                chapter = line.startswith(f'## {fid}.')
            listing = chapter and re.fullmatch(rf'#{{3,6}} {re.escape(OWN_HEADING)}', line) is not None
        elif re.fullmatch(r' {0,3}(?:=+|-+)[ \t]*', line):   # 上一行可能是標題
            chapter = listing = False
        elif listing and line.strip(' \t'):
            m = re.match(r'- `([^`]+)`：\s*\S', line)
            listing = m is not None
            if m:
                out.add(m[1])
    return out, 0


def read_owned(manifest, base):
    """回傳 ({檔: (F#, 理由)}, 問題)。條件有一個不成立就不算接管（照一般的檔逐行檢查）；
    檔還在不在、拿掉的比例由 analyze 用現在的內容核對"""
    up, owned, problems, first = upstream_files(base), {}, [], {}
    for fid, f in manifest['features'].items():
        if 'ownedFiles' not in f:
            continue
        where, (design, unsure) = f'manifest {fid}.ownedFiles', owned_in_design(fid)
        if not isinstance(f['ownedFiles'], list):
            problems.append(f'{where}：要是陣列')
            continue
        for e in f['ownedFiles']:
            if not isinstance(e, dict) or set(e) != {'file', 'why'} or not all(isinstance(v, str) and v.strip() for v in e.values()):
                problems.append(f'{where}：每一筆要有 file、why，都不能是空的：{e}')
                continue
            path, bad = e['file'], []
            if path not in up or not in_scope(path):
                bad.append(f'{where}：{path} 不是檢查範圍裡的上游檔（一個檔一筆完整路徑，不收資料夾、萬用字元）')
            if path in NOT_OWNABLE:
                bad.append(f'{where}：{path} 不能接管：有別的檢查靠它的接點或原始碼（isolation-check.py 的 NOT_OWNABLE）')
            if path not in design:
                bad.append(f'{where}：{path} 沒有列在 docs/fork/design.md「## {fid}.」那一章的「{OWN_HEADING}」底下（標題後面緊接著，一行「- `完整路徑`：理由」'
                           + (f'；第 {unsure} 行起看不準、不算，見 owned_in_design）' if unsure else '）'))
            if path in first:
                bad.append(f'{where}：{path} 重複登記（{first[path]} 已經接管）')
                owned.pop(path, None)
            first.setdefault(path, fid)
            problems += bad
            if not bad:
                owned[path] = (fid, e['why'])
    return owned, problems


def analyze(base, owned=None):
    """owned：read_owned 的結果，只有這裡用它免掉標記和登記；其他檢查（零殘留、DEBUG 指令、聲紋寫入、接點核對）照掃。
    回傳 (每個改過的上游檔, 問題, 接點, 不見了的上游檔, {檔: {基準的行號: 內容}}（拿掉、換掉的行）, 有沒有看不出行的檔)"""
    up, changes, owned = upstream_files(base), git_changes(base), owned or {}
    report, problems, markers, removed, unreadable = [], [], [], {}, False
    # 不靠 diff 的偵測：基準裡在檢查範圍的上游檔，每個都要還在、還是一般檔（不見了的由 check_removed 核對登記）
    gone, changed_type = set(), set()
    for path in sorted(up):
        if not in_scope(path):
            continue
        full = os.path.join(ROOT, path)
        if os.path.islink(full) or (os.path.exists(full) and not os.path.isfile(full)):
            problems.append(f'{path}：上游的檔換了類型（不是一般檔了）')
            changed_type.add(path)
        elif not os.path.exists(full) or changes.get(path) == 'D':   # 檔還在、git 裡沒有了：git rm --cached、只改大小寫的改名
            gone.add(path)
    for path in sorted(set(owned) & (gone | changed_type)):
        problems.append(f'manifest {owned[path][0]}.ownedFiles：{path} 不在原來的路徑、或不是一般檔了，不能接管（刪掉的登記在 removed.files）')
    for path in sorted(up):
        if not in_scope(path) or path in gone or path in changed_type or (path not in changes and path not in owned and same_content(base, path)):
            continue
        added, features, minus_all, note = 0, {}, {}, ''
        try:
            segs = segments(base, path)
        except Unreadable as e:
            problems.append(str(e))
            unreadable = True
            continue
        exempt = False   # 達到門檻才免標記、免登記；沒達到就照一般的檔，下面會逐行列出來
        if path in owned:
            total, cut = len(split_lines(git_bytes('cat-file', 'blob', base_blobs(base)[path]))), sum(len(minus) for minus, _ in segs)
            exempt = cut >= OWN_LINES and cut * 100 >= total * OWN_PERCENT
            ratio = f'基準 {total} 行，拿掉、換掉 {cut} 行（{cut * 100 / max(total, 1):.1f}%）'
            if exempt:
                note = f'由 {owned[path][0]} 接管：{ratio}，加 {sum(len(plus) for _, plus in segs)} 行。{owned[path][1]}'
            else:
                problems.append(f'manifest {owned[path][0]}.ownedFiles：{path} 沒達到接管的門檻（{OWN_PERCENT}% 以上而且至少 {OWN_LINES} 行）：{ratio}，改回逐行登記')
        for minus, plus in segs:
            added += len(plus)
            minus_all.update(minus)
            for n, text in plus:
                if '\r' in text:
                    problems.append(f'{path}:{n}：加的這一行有 CR（Swift 會當成換行，後面的程式不在接點那一行）：{text.strip()[:100]!r}')
                m = MARKER.search(text)
                if not m and exempt:
                    continue
                if not m:
                    problems.append(f'{path}:{n}：加的這一行沒有 MA-FORK 標記：{text.strip()[:100]}')
                    continue
                features[m.group(1)] = features.get(m.group(1), 0) + 1
                markers.append({'feature': m.group(1), 'file': path, 'line': n, 'hook': hook_code(text)})
        if minus_all and not exempt:
            removed[path] = minus_all
        report.append({'file': path, 'kind': 'code' if CODE.match(path) else 'script', 'added': added,
                       'deleted': len(minus_all), 'features': features, 'owned': note, 'note': '' if segs else '只改了檔案權限（內容相同）'})
    return report, problems, markers, gone, removed, unreadable


# 零殘留一定要看的副檔名：裡面有 NUL 也不能當成二進位檔略過
ALWAYS_TEXT = re.compile(r'\.(swift|sh|py|json|xcstrings|plist|ya?ml|md|txt|html|sql|c|h|mm?|strings|tsv)$', re.I)
REMOVED_KEYS = {'files', 'lines', 'absent', 'absentAllow'}
# 零殘留的範圍（fork design §F0.3）：Mac 的原始碼、資源、腳本、workflow、兩份 README
ABSENT_SCOPE = re.compile(r'^(Sources/|Package\.swift$|Resources/|fork/|scripts/(?!windows/)|'
                          r'\.github/workflows/(?!(release-windows|windows|windows-gpu-pack)\.yml$)|README\.md$|\.github/README\.md$)')


def check_removed(manifest, base, gone, removed):
    """fork design §F0.3、DF36：拿掉的上游檔、行都要登記，登記要跟實際完全一致；absent 的字樣要是 0 筆。
    回傳 (問題, {檔: 登記了幾行}, {F#: 摘要})"""
    problems, per_file, summary = [], {}, {}
    up = upstream_files(base)
    files_by, lines_by = {}, {}   # 檔 → F#；檔 → {行號: F#}
    absent = []                   # (F#, 字樣)
    allow = {}                    # (檔, 字樣) → F#
    entries = []
    taken = {p: fid for fid, f in manifest['features'].items() for p in owned_paths(f)}
    for fid, f in manifest['features'].items():
        r = f.get('removed')
        if r is None:
            continue
        if not isinstance(r, dict) or set(r) - REMOVED_KEYS or not all(isinstance(v, list) for v in r.values()):
            problems.append(f'manifest {fid}.removed：只能有 {"、".join(sorted(REMOVED_KEYS))}，都是陣列')
            continue
        info = summary[fid] = {'files': [], 'lines': {}, 'absent': 0}
        for path in r.get('files', []):
            if not isinstance(path, str) or path not in up:
                problems.append(f'manifest {fid}.removed.files：{path} 不是基準裡的檔（一個檔一筆完整路徑，不收資料夾、萬用字元）')
                continue
            if path in files_by:
                problems.append(f'manifest {fid}.removed.files：{path} 重複登記（{files_by[path]} 已經有）')
                continue
            files_by[path] = fid
            info['files'].append(path)
            if os.path.lexists(os.path.join(ROOT, path)):
                problems.append(f'manifest {fid}.removed.files：{path} 還在（登記了刪掉，但檔案、連結或資料夾還在）')
        entries += [(fid, e) for e in r.get('lines', [])]
        for word in r.get('absent', []):
            if not isinstance(word, str) or not word.strip():
                problems.append(f'manifest {fid}.removed.absent：有空的或不是文字的字樣')
            else:
                absent.append((fid, word))
                info['absent'] += 1
        for a in r.get('absentAllow', []):
            if not isinstance(a, dict) or set(a) != {'file', 'text', 'why'} or not all(isinstance(v, str) and v.strip() for v in a.values()):
                problems.append(f'manifest {fid}.removed.absentAllow：每一筆要有 file、text、why：{a}')
            else:
                allow[(a['file'], a['text'])] = fid

    for path in sorted(gone - set(files_by)):
        problems.append(f'{path}：上游的檔被刪掉、搬走或改名了，沒有登記在 removed.files')
    if files_by:   # 搬家不算刪除
        out = git('diff', '--name-status', '-z', '--no-color', '--find-renames=50%', '-l0', '--no-ext-diff', '--diff-filter=R', base, '--').split('\0')
        for old, new in zip(out[1::3], out[2::3]):
            if old in files_by:
                problems.append(f'manifest {files_by[old]}.removed.files：{old} 看起來是搬到 {new}，不是刪掉')

    cache = {}
    for fid, e in entries:
        where = f'manifest {fid}.removed.lines'
        if not isinstance(e, dict) or set(e) != {'file', 'base', 'first'} or not all(isinstance(v, str) for v in e.values()):
            problems.append(f'{where}：每一筆要有 file、base、first：{e}')
            continue
        path, m = e['file'], re.fullmatch(r'([1-9]\d*)-([1-9]\d*)', e['base'])
        if path not in up or not in_scope(path):
            problems.append(f'{where}：{path} 不是檢查範圍裡的上游檔')
            continue
        if path in files_by:
            problems.append(f'{where}：{path} 整個檔已經登記在 {files_by[path]} 的 removed.files，不能再列它的行')
            continue
        if path in taken:
            problems.append(f'{where}：{path} 由 {taken[path]} 接管（ownedFiles），不能再列它的行，把這幾筆拿掉')
            continue
        if path not in cache:
            cache[path] = base_lines(base, path)
        text = cache[path]
        if not m or not int(m.group(1)) <= int(m.group(2)) <= len(text):
            problems.append(f'{where}：{path} 的 base 不對：{e["base"]}（要是基準裡的「起-迄」）')
            continue
        a, b = int(m.group(1)), int(m.group(2))
        if text[a - 1].strip() != e['first']:
            problems.append(f'{where}：{path} {e["base"]} 的 first 跟基準第 {a} 行不同（基準是：{text[a - 1].strip()[:80]}）')
        mine = lines_by.setdefault(path, {})
        clash = sorted(n for n in range(a, b + 1) if n in mine)
        if clash:
            problems.append(f'{where}：{path} {e["base"]} 跟 {mine[clash[0]]} 登記的範圍重疊（{show_spans(clash)}）')
        for n in range(a, b + 1):
            mine.setdefault(n, fid)
    for path in sorted(set(lines_by) | set(removed)):
        listed, actual = lines_by.get(path, {}), removed.get(path, {})
        for a, b in spans(set(actual) - set(listed)):
            problems.append(f'{path}（基準第 {a}-{b} 行）：拿掉、換掉了上游的 {b - a + 1} 行，沒有登記在 removed.lines：{actual[a].strip()[:80]}')
        if path not in gone:
            for a, b in spans(set(listed) - set(actual)):
                problems.append(f'manifest {listed[a]}.removed.lines：{path} 的 {a}-{b} 還在（登記了拿掉，但沒有拿掉或又加回來了）')
        per_file[path] = len(set(listed) & set(actual))
        for n, fid in listed.items():
            summary[fid]['lines'][path] = summary[fid]['lines'].get(path, 0) + 1

    # 零殘留：git 追蹤的和還沒 add 的檔都看；分大小寫；有 NUL 的當成二進位檔不看（ALWAYS_TEXT 除外）
    used = set()
    if absent:
        for path in sorted(set(git('ls-files', '-z', '-co', '--exclude-standard').split('\0'))):
            full = os.path.join(ROOT, path)
            if not ABSENT_SCOPE.match(path) or os.path.islink(full) or not os.path.isfile(full):
                continue
            data = read_bytes(path)
            if b'\0' in data and not ALWAYS_TEXT.search(path):
                continue
            for fid, word in absent:
                needle = word.encode('utf-8')
                if needle not in data:
                    continue
                if (path, word) in allow:
                    used.add((path, word))
                    continue
                at = [i for i, line in enumerate(data.split(b'\n'), 1) if needle in line]
                problems.append(f'{path}:{at[0] if at else 1}：還有「{word}」（{fid} 已經拿掉，共 {len(at)} 行；真的要留的寫進 removed.absentAllow）')
    for key in sorted(set(allow) - used):
        problems.append(f'manifest {allow[key]}.removed.absentAllow：{key[0]} 的「{key[1]}」用不到了，拿掉這筆例外')
    return problems, per_file, summary


def print_removed(summary, clean):
    """真的拿掉功能的各自一段；只是把上游的行換成接點的合成一行，不要蓋過重點。數量是 0 的不印"""
    swapped = []
    for fid, info in summary.items():
        total = sum(info['lines'].values())
        if not (info['files'] or info['absent']):
            if total:
                swapped.append(f'{fid} {total}')
            continue
        code = [p for p in info['files'] if CODE.match(p)]
        parts = [f'程式檔 {len(code)} 個'] * bool(code) + [f'其他檔 {len(info["files"]) - len(code)} 個'] * (len(info['files']) > len(code))
        parts += [f'{len(info["lines"])} 個檔裡的 {total} 行'] * bool(total)
        words = f'；零殘留：{info["absent"]} 個字樣' + ('都是 0 筆' if clean else '（結果見下面的問題）') if info['absent'] else ''
        print(f'{fid} 拿掉上游：{"、".join(parts) or "沒有檔、行"}{words}')
        for p in info['files']:
            print(f'    刪掉 {p}')
        for p, n in sorted(info['lines'].items()):
            print(f'    {n:>4} 行 {p}')
    if swapped:
        print('換成接點的上游行（已登記）：' + '、'.join(swapped))


def register_removal(manifest, base, fid, targets):
    """--register-removal：只處理列出來的檔。參數有任何不對就 exit 2，manifest 不變"""
    def reject(why):
        print(f'沒有登記，manifest 不變：{why}')
        sys.exit(2)
    feats = manifest['features']
    if fid not in feats:
        reject(f'{fid} 不在 manifest 的 features')
    if not targets:
        reject('要列出檔案（<檔> 或 <檔>:<起>-<迄>），沒有「全部登記」')
    up = upstream_files(base)
    listed, listed_files, taken = {}, set(), {p: other for other, f in feats.items() for p in owned_paths(f)}
    for other, f in feats.items():
        r = f.get('removed') or {}
        listed_files |= set(r.get('files', []))
        for e in r.get('lines', []):
            a, b = map(int, e['base'].split('-'))
            listed.setdefault(e['file'], {}).update({n: other for n in range(a, b + 1)})
    new_files, new_lines, skipped = [], {}, []   # new_lines：檔 → {行號: 內容}
    for target in targets:
        m = re.fullmatch(r'(.*):([1-9]\d*)-([1-9]\d*)', target)
        path, want = (m.group(1), range(int(m.group(2)), int(m.group(3)) + 1)) if m else (target, None)
        if path not in up:
            reject(f'{path} 不是基準裡的檔（一個檔一個完整路徑，不收資料夾、萬用字元）')
        if path in taken:
            reject(f'{path} 由 {taken[path]} 接管（ownedFiles），不用登記；不接管了就先把那一筆拿掉')
        if path in listed_files or path in new_files:
            reject(f'{path} 已經登記在 removed.files')
        full = os.path.join(ROOT, path)
        if not os.path.lexists(full):
            if want is not None:
                reject(f'{path} 整個檔都不在了，不用給範圍')
            if path in listed:
                reject(f'{path} 整個檔都不在了，但 {"、".join(sorted(set(listed[path].values())))} 還登記了它的行：先把那些 removed.lines 移除')
            new_files.append(path)
            continue
        if not in_scope(path) or os.path.islink(full) or not os.path.isfile(full):
            reject(f'{path} 還在，而且不是檢查範圍裡的一般檔')
        have, picked = listed.get(path, {}), {}
        try:
            segs = segments(base, path)
        except Unreadable as e:
            reject(str(e))
        gone = {n: text for minus, _ in segs for n, text in minus}
        if want is not None:
            if not want or [n for n in want if n not in gone]:
                reject(f'{target}：範圍裡有沒被拿掉的行（實際拿掉的：{show_spans(gone) or "沒有"}）')
            others = {have[n] for n in want if n in have and have[n] != fid}
            if others:
                reject(f'{target}：範圍裡有 {"、".join(sorted(others))} 已經登記的行')
            picked = {n: gone[n] for n in want if n not in have}
        else:
            for minus, plus in segs:
                left = {n: text for n, text in minus if n not in have}
                near = {m.group(1) for _, text in plus for m in [MARKER.search(text)] if m} - {fid}
                if left and near:
                    skipped.append((path, left, near))
                else:
                    picked.update(left)
        if not picked and not any(s[0] == path for s in skipped):
            reject(f'{target}：沒有還沒登記的刪除')
        new_lines.setdefault(path, {}).update(picked)

    r = feats[fid].setdefault('removed', {}) if new_files or any(new_lines.values()) else {}
    for path in new_files:
        r.setdefault('files', []).append(path)
        print(f'{fid} 登記刪掉整個檔：{path}')
    if new_files:
        r['files'].sort()
    for path, picked in new_lines.items():
        for a, b in spans(picked):
            r.setdefault('lines', []).append({'file': path, 'base': f'{a}-{b}', 'first': picked[a].strip()})
            print(f'{fid} 登記 {path} {a}-{b}（{b - a + 1} 行）：')
            for n in range(a, b + 1):
                print(f'    {n:>5} - {picked[n]}')
    if 'lines' in r:
        r['lines'].sort(key=lambda e: (e['file'], int(e['base'].split('-')[0])))
    if r:
        set_upstream_files(feats[fid], [m['file'] for m in feats[fid].get('markers', [])])
        save_manifest(manifest)
    for path, left, near in skipped:
        print(f'沒有登記 {path} 的 {show_spans(left)}：旁邊是別的功能的接點（{"、".join(sorted(near))}）。確定是 {fid} 拿掉的，就明寫範圍，例如 {path}:{spans(left)[0][0]}-{spans(left)[0][1]}')
        for n, text in sorted(left.items()):
            print(f'    {n:>5} - {text}')
    sys.exit(1 if skipped else 0)


def declared(symbol, files):
    """符號的宣告找得到（`Type.member` 只看最後一段）"""
    name = re.escape(symbol.split('.')[-1])
    pattern = re.compile(rf'\b(func|var|let|struct|enum|class|protocol|case|typealias|extension)\s+{name}\b|\bstatic\s+(let|var|func)\s+{name}\b')
    for path in files:
        try:
            if pattern.search(open(os.path.join(ROOT, path), encoding='utf-8').read()):
                return True
        except (FileNotFoundError, IsADirectoryError, UnicodeDecodeError):
            continue
    return False


def all_sources():
    files = [p for p in git('ls-files', '-z', 'Sources').split('\0') if p.endswith('.swift')]
    # 還沒 add 的新檔也算
    for dirpath, _, names in os.walk(os.path.join(ROOT, 'Sources', 'Shiyin', 'Fork')):
        for n in names:
            if n.endswith('.swift'):
                rel = os.path.relpath(os.path.join(dirpath, n), ROOT)
                if rel not in files:
                    files.append(rel)
    return files


def swift_tokens(text):
    """Swift 的詞彙切分（夠 check_debug_commands 用）：跳過 // 和可巢狀的 /* */ 註解；字串（一般、\"\"\"、#\"…\"#）
    整個當一個 token，值是 None 表示有插值或跳脫字元（不是單純的字面值）。回傳 [(種類, 值, 行號)]，種類是 str、id、p（符號）"""
    toks, i, n, line = [], 0, len(text), 1
    while i < n:
        c = text[i]
        if c == '\n':
            line += 1
            i += 1
        elif c.isspace():
            i += 1
        elif text.startswith('//', i):
            j = text.find('\n', i)
            i = n if j < 0 else j
        elif text.startswith('/*', i):
            depth, j = 1, i + 2
            while j < n and depth:
                if text.startswith('/*', j):
                    depth, j = depth + 1, j + 2
                elif text.startswith('*/', j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            line += text.count('\n', i, j)
            i = j
        elif c == '"' or (c == '#' and re.match(r'#+"', text[i:])):
            start = i
            hashes = len(re.match(r'#*', text[i:]).group(0))
            i += hashes
            multi = text.startswith('"""', i)
            quote = '"""' if multi else '"'
            i += len(quote)
            close = quote + '#' * hashes
            esc = '\\' + '#' * hashes
            plain, body = True, []
            while i < n and not text.startswith(close, i):
                if text.startswith(esc, i):
                    plain = False
                    i += len(esc)
                    if i < n and text[i] == '(':   # 插值：跳過對應的括號（裡面可能有字串）
                        depth, i = 1, i + 1
                        while i < n and depth:
                            if text[i] == '"':
                                j = i + 1
                                while j < n and text[j] != '"':
                                    j += 2 if text[j] == '\\' else 1
                                i = j + 1
                                continue
                            depth += {'(': 1, ')': -1}.get(text[i], 0)
                            i += 1
                    else:
                        i += 1
                elif text[i] == '\n' and not multi:
                    break   # 沒有收尾的字串：當成不是字面值
                else:
                    body.append(text[i])
                    i += 1
            i += len(close)
            line_at = line
            line += text.count('\n', start, i)
            toks.append(('str', ''.join(body) if plain and not multi else None, line_at))
        elif c.isalpha() or c == '_':
            m = re.match(r'[A-Za-z_][A-Za-z0-9_]*', text[i:])
            toks.append(('id', m.group(0), line))
            i += len(m.group(0))
        elif c.isdigit():
            m = re.match(r'[0-9][0-9A-Za-z_.]*', text[i:])
            toks.append(('num', m.group(0), line))
            i += len(m.group(0))
        elif text.startswith('==', i):
            toks.append(('p', '==', line))
            i += 2
        else:
            toks.append(('p', c, line))
            i += 1
    return toks


# 指令名稱所在的運算式：`switch name {`、`switch args[0] {`、`switch args.first {`、`name == "x"`、`args[0] == "x"`
SUBJECTS = [[('id', 'name')], [('id', 'args'), ('p', '['), ('num', '0'), ('p', ']')], [('id', 'args'), ('p', '.'), ('id', 'first')]]
# `case` 前面是這些時，是條件裡的 `if case`、`guard case`、`for case`，不是 switch 的標籤
NOT_LABEL = {'if', 'guard', 'while', 'for', ',', '&&', '||'}


def command_names(path, text):
    """fork design §F0.7：從一個 Swift 檔找出當成 DEBUG 指令名稱比對的字面值。
    - 主旨是 SUBJECTS 的 switch，最外層每個 case 的 pattern（逗號分隔、可跨行、有沒有空白都一樣）
    - SUBJECTS == "字面值"、"字面值" == SUBJECTS（檔裡任何地方）
    最外層的 pattern 只接受字串字面值（可以帶 where，字面值照樣算，寧可多算）；其他寫法（let、運算式、有插值的字串）
    回報成問題要人工核對，不默默少算。回傳 (名稱集合, 問題清單)"""
    toks = swift_tokens(text)
    names, problems = set(), []
    rel = os.path.relpath(path, ROOT)

    def at(i, seq):
        return [(k, v) for k, v, _ in toks[i:i + len(seq)]] == seq

    def subject_len(i):
        for seq in SUBJECTS:
            if at(i, seq):
                return len(seq)
        return 0

    for i, (kind, val, ln) in enumerate(toks):
        if kind == 'p' and val == '==':
            left = next((len(s) for s in SUBJECTS if i >= len(s) and at(i - len(s), s)), 0)
            if left and i + 1 < len(toks) and toks[i + 1][0] == 'str':
                if toks[i + 1][1] is None:
                    problems.append(f'{rel}:{ln}：指令名稱跟不是單純字面值的字串比對，要人工核對（fork design §F0.7）')
                else:
                    names.add(toks[i + 1][1])
            elif i > 0 and toks[i - 1][0] == 'str' and subject_len(i + 1):
                if toks[i - 1][1] is None:
                    problems.append(f'{rel}:{ln}：指令名稱跟不是單純字面值的字串比對，要人工核對（fork design §F0.7）')
                else:
                    names.add(toks[i - 1][1])
        if not (kind == 'id' and val == 'switch'):
            continue
        k = subject_len(i + 1)
        if not k or not at(i + 1 + k, [('p', '{')]):
            continue
        # switch 的本體：大括號深度 1 的 case 是最外層的標籤
        src_lines = text.split('\n')

        def indent(line_no):
            raw = src_lines[line_no - 1] if 0 < line_no <= len(src_lines) else ''
            return len(raw) - len(raw.lstrip(' \t'))

        j, depth = i + 2 + k, 1
        while j < len(toks) and depth:
            kind2, val2, ln2 = toks[j]
            if kind2 == 'p' and val2 in '{}':
                depth += 1 if val2 == '{' else -1
                if depth == 0:
                    # 結尾的合理性：switch 的 } 要自己在一行的開頭、縮排跟 switch 那一行一樣。
                    # 不是的話，可能是裡面的結構讓掃描提早結束，後面的 case 會漏掉
                    first_on_line = toks[j - 1][2] < ln2
                    if not (first_on_line and src_lines[ln2 - 1].lstrip().startswith('}') and indent(ln2) == indent(ln)):
                        problems.append(f'{rel}:{ln}：DEBUG 指令 switch 的結尾（第 {ln2} 行）看起來不對，可能提早結束、漏掉後面的 case，要人工核對（fork design §F0.7）')
                j += 1
                continue
            if depth == 1 and kind2 == 'id' and val2 == 'case' and not (j > 0 and toks[j - 1][1] in NOT_LABEL):
                # 收到同一層的冒號為止：小括號、中括號、大括號（where 裡的閉包）裡的冒號、逗號都不算
                items, cur, nest, closed, j = [], [], 0, False, j + 1
                while j < len(toks):
                    t = toks[j]
                    if t[0] == 'p' and t[1] in '([{':
                        nest += 1
                    elif t[0] == 'p' and t[1] in ')]}':
                        nest -= 1
                        if nest < 0:
                            break
                    elif t[0] == 'p' and t[1] in ':,' and nest == 0:
                        items.append(cur)
                        cur = []
                        if t[1] == ':':
                            closed = True
                            break
                        j += 1
                        continue
                    cur.append(t)
                    j += 1
                if not closed:
                    problems.append(f'{rel}:{ln2}：DEBUG 指令 switch 的 case 找不到結尾的冒號，要人工核對（fork design §F0.7）')
                    if cur:
                        items.append(cur)
                for item in items:
                    ok = item and item[0][0] == 'str' and item[0][1] is not None and (len(item) == 1 or item[1][1] == 'where')
                    # where 條件裡有閉包（{）或 ?（三元運算、optional chaining）時，冒號可能屬於條件本身，
                    # 這裡不完整解析 Swift：一律要人工核對，不繼續猜
                    tricky = ok and len(item) > 1 and any(t[0] == 'p' and t[1] in '{}?' for t in item[2:])
                    if ok and not tricky:
                        names.add(item[0][1])
                    else:
                        if ok:
                            names.add(item[0][1])
                        shown = ' '.join('"…"' if t[0] == 'str' else t[1] for t in item)[:60]
                        why = 'where 條件裡有閉包或 ?，冒號可能屬於條件本身' if tricky else '不是字串字面值'
                        problems.append(f'{rel}:{ln2}：DEBUG 指令 switch 最外層的 case {why}（{shown}），看不出會不會撞名，要人工核對（fork design §F0.7）')
                j += 1 if closed else 0   # 沒收到冒號就停在原地，讓外層照常算大括號
                continue
            j += 1
        if depth:
            problems.append(f'{rel}:{ln}：DEBUG 指令 switch 找不到結尾的大括號，要人工核對（fork design §F0.7）')
    return names, problems


def check_debug_commands(manifest):
    """fork design §F0.7：ForkDebug.intercept 在上游 switch 之前接 fork 的指令，名稱不能跟上游撞（shadowed 除外）。
    上游 DebugControl、fork 的 *Debug.swift 用同一套規則（command_names）收集指令名稱。
    沒有 ForkDebug.swift 的 repo（isolation-check-test 的小 repo）不檢查"""
    fork_debug = os.path.join(ROOT, 'Sources', 'Shiyin', 'Fork', 'Debug', 'ForkDebug.swift')
    upstream = os.path.join(ROOT, 'Sources', 'Shiyin', 'Debug', 'DebugControl.swift')
    if not (os.path.isfile(fork_debug) and os.path.isfile(upstream)):
        return []
    problems = []
    src = open(fork_debug, encoding='utf-8').read()

    def literal(name):
        m = re.search(r'static let ' + name + r': Set<String> = \[(.*?)\]', src, re.S)
        if not m:
            return None
        toks = swift_tokens(m.group(1))
        if any(t[0] == 'str' and t[1] is None for t in toks) or any(t[0] not in ('str',) and t[1] != ',' for t in toks):
            return None
        return {t[1] for t in toks if t[0] == 'str'}

    commands, shadowed = literal('commands'), literal('shadowed')
    if commands is None or shadowed is None:
        return ['ForkDebug.swift 找不到 commands 或 shadowed 的清單，或清單裡不是單純的字串字面值（fork design §F0.7）']
    # manifest 的 debugCommands：單字的才是 fork 自己的頂層指令；多字的（「hotkey mute」）是上游指令的子指令，
    # 第一個字（hotkey）是 intercept 會比對、但交給上游的名稱
    all_listed = [c for f in manifest['features'].values() for c in (f.get('debugCommands') or [])]
    listed = {c for c in all_listed if ' ' not in c}
    sub_parents = {c.split()[0] for c in all_listed if ' ' in c}
    if listed != commands:
        problems.append(f'ForkDebug.commands 跟 manifest 的 debugCommands 不同：只在程式 {sorted(commands - listed)}、只在 manifest {sorted(listed - commands)}')
    found = set()
    for dirpath, _, files in os.walk(os.path.join(ROOT, 'Sources', 'Shiyin', 'Fork')):
        for name in sorted(files):
            if name.endswith('Debug.swift'):
                path = os.path.join(dirpath, name)
                got, bad = command_names(path, open(path, encoding='utf-8').read())
                found |= got
                problems += bad
    if found - sub_parents != commands:
        problems.append(f'ForkDebug.commands 跟 Fork/*Debug.swift 比對的指令不同：只在清單 {sorted(commands - found)}、只在程式 {sorted(found - sub_parents - commands)}')
    # fork 的接點行（intercept）不算上游的指令；換成空行，行號照舊
    up_lines = ['' if 'MA-FORK' in l else l for l in open(upstream, encoding='utf-8').read().splitlines()]
    up_cases, bad = command_names(upstream, '\n'.join(up_lines))
    problems += bad
    if not up_cases:
        problems.append('上游 DebugControl 找不到 DEBUG 指令的 switch（switch name／args[0]／args.first），看不出會不會撞名（fork design §F0.7）')
    clash = (commands & up_cases) - shadowed
    if clash:
        problems.append(f'fork 的 DEBUG 指令跟上游 DebugControl 同名（會被 ForkDebug.intercept 先接走）：{sorted(clash)}')
    missing = shadowed - up_cases
    if missing:
        problems.append(f'ForkDebug.shadowed 列的指令上游已經沒有了：{sorted(missing)}（拿掉或改回一般指令）')
    lost = sub_parents - up_cases
    if lost:
        problems.append(f'manifest 的子指令（例如 hotkey mute）所屬的上游指令已經沒有了：{sorted(lost)}')
    return problems


def check_manifest(manifest, markers):
    problems, warnings = [], []
    feats = manifest['features']
    sources = all_sources()
    for fid, f in feats.items():
        for path in f.get('forkFiles', []):
            if not os.path.exists(os.path.join(ROOT, path)):
                problems.append(f'manifest {fid}.forkFiles：{path} 不存在')
        for sym in f.get('symbols', []):
            if not declared(sym, sources):
                problems.append(f'manifest {fid}.symbols：找不到 {sym} 的宣告')
        for path in f.get('upstreamFiles', []):
            if not os.path.exists(os.path.join(ROOT, path)):
                problems.append(f'manifest {fid}.upstreamFiles：{path} 不存在')
    actual = {(m['feature'], m['file'], m['hook']): m['line'] for m in markers}
    listed = {}
    for fid, f in feats.items():
        for m in f.get('markers', []):
            listed[(fid, m['file'], m['hook'])] = m.get('line')
    for key in sorted(set(actual) - set(listed)):
        problems.append(f'程式裡有、manifest 沒列的接點：{key[0]} {key[1]}:{actual[key]} {key[2][:80]}')
    for key in sorted(set(listed) - set(actual)):
        problems.append(f'manifest 列了、程式裡找不到的接點：{key[0]} {key[1]} {key[2][:80]}')
    for key in sorted(set(listed) & set(actual)):
        if listed[key] != actual[key]:
            warnings.append(f'行號變了（--write 更新）：{key[0]} {key[1]} {listed[key]} → {actual[key]}')
    unknown = sorted({m['feature'] for m in markers} - set(feats))
    for fid in unknown:
        problems.append(f'接點標的功能 {fid} 不在 manifest 的 features')
    return problems, warnings


def set_upstream_files(f, marker_files):
    """上游檔：有接點的檔、登記了拿掉幾行的檔、接管的檔（另外列的資源檔照留）"""
    files = sorted(set(marker_files) | set(owned_paths(f)) | {e['file'] for e in (f.get('removed') or {}).get('lines', [])})
    if files:
        others = [p for p in f.get('upstreamFiles', []) if not in_scope(p)]
        f['upstreamFiles'] = files + others


def save_manifest(manifest):
    with open(MANIFEST, 'w', encoding='utf-8') as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)
        fh.write('\n')


def write_manifest(manifest, markers):
    """只更新 markers、upstreamFiles；永遠不動 removed、ownedFiles（fork design §F0.3）"""
    for fid, f in manifest['features'].items():
        mine = [m for m in markers if m['feature'] == fid]
        if mine or 'markers' in f:
            f['markers'] = [{'file': m['file'], 'line': m['line'], 'hook': m['hook']} for m in mine]
        set_upstream_files(f, [m['file'] for m in mine])
    save_manifest(manifest)


# ---------- F16：生產程式不准繞過學習入口（fork design §F16.7） ----------
VOICE_IDS = re.compile(r'^(learnVoiceprint|storeVoiceprint|forkStoreVoiceprint)$')
VOICE_SQL = re.compile(r"(?i)\b(?:INSERT|REPLACE)\s+(?:OR\s+\w+\s+)?INTO\s+(?:[\"`\[]?main[\"`\]]?\s*\.\s*)?[\"`\[]?voiceprints[\"`\]]?(?![\w])")
# (種類, 檔, 所在的函式)：只限這些宣告或呼叫位置，不豁免整個檔
VOICE_ALLOW = {
    ('learnVoiceprint', 'Sources/Shiyin/Store/Voiceprints.swift', 'learnVoiceprint'),        # 上游宣告（舊路徑）
    ('learnVoiceprint', 'Sources/Shiyin/Debug/GoldenDump.swift', 'database'),               # 標準答案的 case "learnVoiceprint"
    ('storeVoiceprint', 'Sources/Shiyin/Store/Voiceprints.swift', 'learnVoiceprint'),
    ('storeVoiceprint', 'Sources/Shiyin/Store/Voiceprints.swift', 'storeVoiceprint'),
    ('storeVoiceprint', 'Sources/Shiyin/Store/Voiceprints.swift', 'forkStoreVoiceprint'),
    ('forkStoreVoiceprint', 'Sources/Shiyin/Store/Voiceprints.swift', 'forkStoreVoiceprint'),
    ('forkStoreVoiceprint', 'Sources/Shiyin/Fork/Voiceprints/LearnGate.swift', 'store'),
    ('sql', 'Sources/Shiyin/Store/Voiceprints.swift', 'storeVoiceprint'),
    ('sql', 'Sources/Shiyin/Store/Voiceprints.swift', 'enrollVoiceprint'),
}


def voice_scan(text):
    """Swift 原始碼 → [(種類 id|str, 值, 行號, 所在的函式)]。跳過註解；字串（含多行、插值）整個當一個 str，值是字面的內文；
    所在的函式用大括號的深度追蹤（func 名稱之後的第一個 { 是它的本體）"""
    out, i, n, line, depth, stack, pending = [], 0, len(text), 1, 0, [], None

    def where():
        return stack[-1][0] if stack else None
    while i < n:
        c = text[i]
        if c == '\n':
            line += 1
            i += 1
        elif c.isspace():
            i += 1
        elif text.startswith('//', i):
            j = text.find('\n', i)
            i = n if j < 0 else j
        elif text.startswith('/*', i):
            d, j = 1, i + 2
            while j < n and d:
                if text.startswith('/*', j):
                    d, j = d + 1, j + 2
                elif text.startswith('*/', j):
                    d, j = d - 1, j + 2
                else:
                    j += 1
            line += text.count('\n', i, j)
            i = j
        elif c == '"' or (c == '#' and re.match(r'#+"', text[i:])):
            start = i
            hashes = len(re.match(r'#*', text[i:]).group(0))
            i += hashes
            quote = '"""' if text.startswith('"""', i) else '"'
            i += len(quote)
            close = quote + '#' * hashes
            j = i
            while True:
                j = text.find(close, j)
                if j < 0 or hashes or quote == '"""':
                    break
                k, bs = j - 1, 0
                while k >= i and text[k] == '\\':
                    bs, k = bs + 1, k - 1
                if bs % 2 == 0:
                    break
                j += 1
            j = n if j < 0 else j
            body = text[i:j] if hashes else text[i:j].replace('\\"', '"')   # 一般字串的 \" 還原成引號
            out.append(('str', body, line, where()))
            line += text.count('\n', start, j)
            i = j + len(close)
        elif c.isalpha() or c == '_':
            word = re.match(r'[^\W\d]\w*', text[i:]).group(0)
            if out and out[-1][0] == 'id' and out[-1][1] == 'func':
                pending = word
                out.append(('id', word, line, word))
            else:
                out.append(('id', word, line, where()))
            i += len(word)
        elif c == '{':
            depth += 1
            if pending:
                stack.append((pending, depth))
                pending = None
            i += 1
        elif c == '}':
            if stack and stack[-1][1] == depth:
                stack.pop()
            depth -= 1
            i += 1
        else:
            i += 1
    return out


def check_voice_writes(files=None, root=None):
    root = root or ROOT
    problems = []
    for rel in files if files is not None else all_sources():
        try:
            text = open(os.path.join(root, rel), encoding='utf-8').read()
        except OSError:
            continue
        for kind, value, ln, func in voice_scan(text):
            if kind == 'id' and VOICE_IDS.match(value):
                if (value, rel, func) not in VOICE_ALLOW:
                    problems.append(f'{rel}:{ln}：{value} 只能在學習入口用（所在：{func or "最外層"}；fork design §F16.7）')
            elif kind == 'str' and VOICE_SQL.search(re.sub(r'--[^\n]*', ' ', re.sub(r'(?s)/\*.*?\*/', ' ', value))):   # SQL 註解先拿掉
                if ('sql', rel, func) not in VOICE_ALLOW:
                    problems.append(f'{rel}:{ln}：直接寫 voiceprints 的 SQL 只能在上游的存樣本原語（所在：{func or "最外層"}；fork design §F16.7）')
    return problems


def verify_base(base, want):
    """預設的基準（refs/upstream-tags/<tag>）一定要存在、解出來等於 manifest 的完整 sha（fork design §F0.6、DF35）：
    上游的同名 tag 已經改指到別的 commit，被重抓、蓋掉時不能默默拿錯的基準比"""
    if not isinstance(want, str) or not re.fullmatch(r'[0-9a-f]{40}', want):
        sys.exit(f'FAIL：manifest 的 upstream.base.sha 不是完整的 SHA（40 位小寫十六進位）：{want!r}')
    r = subprocess.run(['git', 'rev-parse', '--verify', '-q', f'{base}^{{commit}}'], cwd=ROOT, capture_output=True, text=True)
    got = r.stdout.strip()
    if r.returncode != 0 or not got:
        sys.exit(f'FAIL：基準 {base} 不存在（本機：git update-ref {base} {want}；CI 由 fork-check 從 checkout 的歷史建）')
    if got != want:
        sys.exit(f'FAIL：基準 {base} 指到 {got}，跟 manifest 的 upstream.base.sha {want} 不同')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--base')
    ap.add_argument('--write', action='store_true')
    ap.add_argument('--register-removal', nargs='+', metavar=('F#', '檔'))
    ap.add_argument('--root')
    args = ap.parse_args()
    if args.root:
        global ROOT, MANIFEST
        ROOT = os.path.abspath(args.root)
        MANIFEST = os.path.join(ROOT, 'docs', 'fork', 'manifest.json')
    manifest = json.load(open(MANIFEST, encoding='utf-8'))
    base = args.base or f"refs/upstream-tags/{manifest['upstream']['base']['tag']}"
    if not args.base:
        verify_base(base, manifest['upstream']['base'].get('sha'))
    if args.register_removal:
        if args.write:
            ap.error('--register-removal 不能跟 --write 一起用')
        register_removal(manifest, base, args.register_removal[0], args.register_removal[1:])
    owned, oproblems = read_owned(manifest, base)
    report, problems, markers, gone, removed, unreadable = analyze(base, owned)
    problems = oproblems + problems
    if args.write and unreadable:   # 那個檔的接點讀不到，寫了會把它們從 manifest 拿掉
        print('沒有寫 manifest：\n' + '\n'.join('  - ' + p for p in problems))
        sys.exit(1)
    if args.write:
        write_manifest(manifest, markers)
        manifest = json.load(open(MANIFEST, encoding='utf-8'))
    mproblems, warnings = check_manifest(manifest, markers)
    problems += mproblems
    rproblems, per_file, summary = check_removed(manifest, base, gone, removed)
    problems += rproblems
    problems += check_debug_commands(manifest)
    problems += check_voice_writes()

    print(f'基準：{base}')
    print(f'{"上游檔":<48} {"種類":<6} {"加":>4} {"減":>4} {"登記拿掉":>4}  接點（依功能）')
    code_total = 0
    for r in report:
        feats = '、'.join(f'{k} {v}' for k, v in sorted(r['features'].items()))
        print(f'{r["file"]:<48} {r["kind"]:<6} {r["added"]:>4} {r["deleted"]:>4} {per_file.get(r["file"], 0):>8}  {feats}{r["note"]}')
        if r['kind'] == 'code':
            code_total += r['added']
    script_total = sum(r['added'] for r in report if r['kind'] == 'script')
    print(f'上游程式裡 fork 的行數：{code_total}（不設上限）；上游腳本：{script_total}')
    print(f'接點：{len(markers)} 個；{SKIP_NOTE}')
    for r in report:
        if r['owned']:
            print(f'接管 {r["file"]}：{r["owned"]}')
    print_removed(summary, not any('：還有「' in p for p in rproblems))
    for w in warnings:
        print('注意：' + w)
    if problems:
        print(f'\n有 {len(problems)} 個問題：')
        for p in problems:
            print('  - ' + p)
        sys.exit(1)
    print('PASS：上游檔裡加的行都是 MA-FORK 接點、拿掉的行和檔都登記了，manifest 的檔、符號、接點都對得上'
          + ('（接管的檔不用逐行標記、登記）' if owned else ''))


if __name__ == '__main__':
    main()
