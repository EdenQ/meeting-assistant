#!/usr/bin/env python3
"""發布檢查和憑證匯出的負對照（fork design §F31.8 AC-4，check.sh 第 31 項）。

  - check-release.sh：做假的小 app（執行檔什麼都不做，Info.plist 是這個 checkout 的），用這台電腦的簽章憑證簽、包成 DMG。對的要通過；
    臨時簽章、更新網址空的或是別的 repo、回報網址是別的 repo、版本、build 號、json、檔案不對、.app 是連結、bundle id 不對，各自只在那一項失敗。都不能留下掛載的磁碟。
    查不到掛載、卸載不了、暫存刪不掉、輸出沒有人收，都不能 exit 0
  - export-signing-cert.sh：security、gh、openssl 都是假的（不碰真的憑證）。匯出失敗、設 secret 失敗、沒給 repo、被中斷、印不出位置和密碼，都沒有留下 .p12、
    沒有印出密碼；上游原本的版本做失效對照
簽章用 build-app.sh 自己的那一段（取出來跑）：跟每次建置一樣，簽的時候暫時把簽章的鑰匙圈加進搜尋清單、簽完還原；不匯出私鑰。
用法：python3 scripts/fork/f31-release-check-test.py --out <資料夾>
exit 0 通過、1 不符、2 沒辦法跑（例如這台電腦沒有簽章憑證）。
"""
import argparse
import hashlib
import json
import os
import plistlib
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPO, OTHER = 'Example/NewRepo', 'Example/OldRepo'
FEED = '/releases/latest/download/shiyin-update.json'
INFO = plistlib.loads((ROOT / 'Resources/Info.plist').read_bytes())
VERSION, BUILD, BUNDLE = INFO['CFBundleShortVersionString'], INFO['CFBundleVersion'], INFO['CFBundleIdentifier']
PASSWORD = 'FAKE-P12-PASSWORD'
failed = []


def check(name, ok, detail=''):
    print(f'{"PASS" if ok else "FAIL"} {name}' + (f'：{detail}' if detail else ''), flush=True)
    if not ok:
        failed.append(name)


def stop(reason):
    print(f'停止：{reason}')
    sys.exit(2)


def run(*a, **k):
    return subprocess.run([str(x) for x in a], capture_output=True, text=True, **k)


# ---------------- check-release.sh ----------------

def make_apps(work):
    """名稱 → app。只差 Info.plist 或簽章"""
    binary = work / 'Shiyin'
    built = run('xcrun', 'clang', '-arch', 'arm64', '-x', 'c', '-', '-o', binary, input='int main(void) { return 0; }\n')
    if built.returncode:
        stop(f'做不出假的執行檔：{built.stderr}')
    good = {'ShiyinUpdateURL': f'https://github.com/{REPO}{FEED}', 'ShiyinIssuesURL': f'https://github.com/{REPO}/issues'}
    changes = {'good': {}, 'adhoc': {}, 'tampered': {}, 'no-feed': {'ShiyinUpdateURL': ''}, 'other-feed': {'ShiyinUpdateURL': f'https://github.com/{OTHER}{FEED}'},
               'other-issues': {'ShiyinIssuesURL': f'https://github.com/{OTHER}/issues'}, 'version': {'CFBundleShortVersionString': '0.0.1'}, 'build': {'CFBundleVersion': '1'},
               'bundle-id': {'CFBundleIdentifier': 'com.example.other'}}
    apps = {}
    for name, change in changes.items():
        app = apps[name] = work / 'apps' / name / 'Meeting Assistant.app'
        (app / 'Contents/MacOS').mkdir(parents=True)
        shutil.copy(binary, app / 'Contents/MacOS/Shiyin')
        (app / 'Contents/Info.plist').write_bytes(plistlib.dumps({**INFO, **good, **change, 'CFBundleExecutable': 'Shiyin'}))
    text = (ROOT / 'scripts/build-app.sh').read_text()
    part = re.search(r'^SIGN_DIR=.*?^sign\(\) \{\n.*?^\}\n', text, re.S | re.M)
    if not part:
        stop('build-app.sh 裡找不到簽章的那一段')
    script = work / 'sign.sh'
    script.write_text('#!/bin/bash\nset -euo pipefail\n' + part.group(0) + '[ -n "$IDENTITY" ] || exit 3\n'
                      f'for app in "$@"; do sign --identifier {BUNDLE} "$app"; done\n')
    signed = run('/bin/bash', script, *(a for n, a in apps.items() if n != 'adhoc'))
    if signed.returncode:
        stop('這台電腦沒有信任的簽章憑證，測不了「同一張憑證」' if signed.returncode == 3 else f'簽章失敗：{signed.stderr[-500:]}')
    p = run('/usr/bin/codesign', '--force', '--sign', '-', '--identifier', BUNDLE, f'-r=designated => identifier "{BUNDLE}"', apps['adhoc'])   # 跟 build-app.sh 沒有憑證時一樣
    if p.returncode:
        stop(f'臨時簽章失敗：{p.stderr}')
    apps['link'] = work / 'apps/link/Meeting Assistant.app'   # 連到外面那個對的 app：不看是不是連結的話，每一項都會通過
    apps['link'].parent.mkdir()
    apps['link'].symlink_to(apps['good'])
    (apps['tampered'] / 'Contents/Resources').mkdir()
    (apps['tampered'] / 'Contents/Resources/extra.txt').write_text('簽完才放進來的')
    return apps


def make_out(work, name, app):
    """跟 mac-release.yml 的 out/ 一樣：DMG 和 shiyin-update.json"""
    stage, out = work / 'stage' / name, work / 'out' / name
    out.mkdir(parents=True)
    stage.mkdir(parents=True)
    if app.is_symlink():
        (stage / app.name).symlink_to(os.readlink(app))
    else:
        run('/usr/bin/ditto', app, stage / app.name)
    (stage / 'Applications').symlink_to('/Applications')
    dmg = out / f'Shiyin-{VERSION}.dmg'
    for attempt in range(3):
        p = run('/usr/bin/hdiutil', 'create', '-volname', f'MA {name}', '-srcfolder', stage, '-fs', 'HFS+', '-format', 'UDZO', '-ov', dmg)
        if p.returncode == 0:
            break
        time.sleep(2)
    else:
        stop(f'做不出 DMG（{name}）：{p.stderr}')
    write_json(out)
    return out


def write_json(out, **change):
    dmg = out / f'Shiyin-{VERSION}.dmg'
    (out / 'shiyin-update.json').write_text(json.dumps({'version': VERSION, 'url': dmg.name, 'sha256': hashlib.sha256(dmg.read_bytes()).hexdigest(), 'notes': '', **change}))


def release_checks(work):
    root = work / 'root'   # check-release.sh 從自己的位置找 Info.plist、manifest
    for path in ('scripts/fork/check-release.sh', 'Resources/Info.plist', 'docs/fork/manifest.json'):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / path, root / path)
    apps = make_apps(work)
    with ThreadPoolExecutor(4) as pool:
        outs = dict(zip(apps, pool.map(lambda n: make_out(work, n, apps[n]), apps)))

    def copy(name, change):
        outs[name] = work / 'out' / name
        shutil.copytree(outs['good'], outs[name])
        change(outs[name])
    dmg = f'Shiyin-{VERSION}.dmg'
    copy('json-sha', lambda o: write_json(o, sha256='0' * 64))
    copy('json-version', lambda o: write_json(o, version='0.0.1'))
    copy('json-url', lambda o: write_json(o, url=f'https://example.com/{dmg}'))
    copy('no-json', lambda o: (o / 'shiyin-update.json').unlink())
    copy('no-dmg', lambda o: (o / dmg).unlink())
    copy('extra', lambda o: (o / 'notes.txt').write_text('多的檔'))
    copy('broken-dmg', lambda o: ((o / dmg).write_bytes(b'not a disk image'), write_json(o)))
    cert = '跟以前的版本同一張憑證'
    cases = {   # 名稱 → (說明, 要失敗的那幾項的開頭)
        'good': ('同一張憑證、都對', []), 'adhoc': ('臨時簽章', [cert]), 'tampered': ('簽完又改過', ['簽章完整', cert]),
        'no-feed': ('更新網址是空的', ['app 的更新網址']), 'other-feed': ('更新網址是別的 repo', ['app 的更新網址']),
        'other-issues': ('回報網址是別的 repo', ['app 的回報問題網址']), 'version': ('app 的版本不同', ['app 的版本']), 'build': ('build 號不同', ['app 的 build 號']),
        'bundle-id': ('bundle id 不同', ['app 的 bundle id']), 'link': ('.app 是連結', ['DMG 裡的 app 不是實體資料夾']),
        'json-sha': ('json 的 SHA-256 不對', ['json 的 sha256']), 'json-version': ('json 的版本不對', ['json 的 version']), 'json-url': ('json 的 url 不是只有檔名', ['json 的 url']),
        'no-json': ('少了 json', ['剛好兩個檔', '少了檔']), 'no-dmg': ('少了 DMG', ['剛好兩個檔', '少了檔']), 'extra': ('多一個檔', ['剛好兩個檔']), 'broken-dmg': ('DMG 打不開', ['打不開'])}

    def leftovers(temp):
        return os.listdir(temp) or mounts(temp)

    def mounts(temp):
        return [l for l in run('/sbin/mount').stdout.splitlines() if str(temp.resolve()) in l]

    def place(label, **fakes):
        """(暫存資料夾, 環境)；fakes 是放在 PATH 最前面的假指令"""
        temp, bindir = work / 'tmp' / label, work / 'bin' / label
        temp.mkdir(parents=True)
        bindir.mkdir(parents=True)
        for command, body in fakes.items():
            (bindir / command).write_text('#!/bin/bash\n' + body + '\n')
            (bindir / command).chmod(0o755)
        return temp, {**os.environ, 'TMPDIR': str(temp), 'PATH': f'{bindir}:{os.environ["PATH"]}'}

    def one(name, repo=REPO):
        temp, env = place(f'{name}-{repo.split("/")[1]}')
        p = run(root / 'scripts/fork/check-release.sh', outs[name], repo, env=env)
        left = leftovers(temp)
        return p.returncode, [l[5:] for l in p.stdout.splitlines() if l.startswith('FAIL ')], left, p.stdout + p.stderr
    with ThreadPoolExecutor(4) as pool:
        results = dict(zip(cases, pool.map(one, cases)))
    for name, (title, wants) in cases.items():
        code, fails, left, text = results[name]
        ok = code == (1 if wants else 0) and len(fails) == len(wants) and all(f.startswith(w) for f, w in zip(fails, wants))
        check(f'check-release：{title} → {"失敗" if wants else "通過"}，沒有留下掛載的磁碟', ok and not left, f'exit {code}；{fails if ok else text[-1500:]}；留下 {left}')
    code, fails, left, _ = one('good', OTHER)
    check('check-release：給別的 repo 名稱，更新網址和回報網址都不符', code == 1 and len(fails) == 2 and not left, str([f[:12] for f in fails]))

    # 檔案都對，但清理沒辦法確認：不能 exit 0，也不能說可以發布
    broken = {'mount-fail': ('查不到掛載（mount 失敗、沒有輸出）', {'mount': 'exit 2'}, 'FAIL 查不到掛載的磁碟'),
              'mount-partial': ('查不到掛載（mount 只印了一部分就失敗）', {'mount': '/sbin/mount | head -1; exit 2'}, 'FAIL 查不到掛載的磁碟'),
              'mount-empty': ('查不到掛載（mount 沒有輸出）', {'mount': 'exit 0'}, 'FAIL 查不到掛載的磁碟'),
              'detach-fail': ('卸載不了', {'hdiutil': '[ "$1" != detach ] || exit 1; exec /usr/bin/hdiutil "$@"'}, 'FAIL 卸載不了'),
              'rmdir-fail': ('暫存資料夾刪不掉', {'rmdir': 'exit 1'}, 'FAIL 刪不掉暫存資料夾')}

    def broken_one(label):
        temp, env = place(label, **broken[label][1])
        out = shutil.copytree(outs['good'], work / 'out' / label)   # 同時掛同一個 DMG 會互相影響，各用一份
        p = run(root / 'scripts/fork/check-release.sh', out, REPO, env=env)
        still = mounts(temp)
        for folder in temp.iterdir():   # 這個測試自己掛的，收乾淨
            if still:
                run('/usr/bin/hdiutil', 'detach', '-force', folder)
        return p.returncode, p.stdout, still, mounts(temp)
    with ThreadPoolExecutor(5) as pool:
        for label, (code, text, still, after) in zip(broken, pool.map(broken_one, broken)):
            title, _, want = broken[label]
            check(f'check-release：檔案都對，但{title} → 失敗', code == 1 and want in text and '可以發布' not in text and bool(still) == (label == 'detach-fail') and not after,
                  f'exit {code}；{text.strip().splitlines()[-1][:60]}；還掛著 {len(still)}')

    # 印到一半沒有人收（DMG 已經掛載）：SIGPIPE 和「忽略 SIGPIPE、寫入失敗」都要卸載、不能 exit 0
    for title, default in (('SIGPIPE', True), ('寫入失敗', False)):
        temp, env = place(f'closed-{default}')
        p = subprocess.Popen([root / 'scripts/fork/check-release.sh', outs['good'], REPO], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, restore_signals=default)
        for line in p.stdout:
            if 'DMG 裡的 app 個數' in line.decode():
                break
        mounted = bool(mounts(temp))
        p.stdout.close()
        code = p.wait(60)
        check(f'check-release：掛載之後輸出沒有人收（{title}）→ 不是 0，已經卸載', mounted and code != 0 and not leftovers(temp), f'exit {code}；掛載過 {mounted}；留下 {leftovers(temp)}')
    codes = [run(root / 'scripts/fork/check-release.sh', *a).returncode for a in ([], [outs['good']], [outs['good'], 'NewRepo'], [work / 'nowhere', REPO])]
    check('check-release：參數不對是 exit 2', codes == [2] * 4, str(codes))


# ---------------- export-signing-cert.sh ----------------

FAKES = {
    # export：先寫出檔再決定成不成功，跟真的中途失敗一樣留下東西
    'security': '''if [ "$1" = export ]; then
  while [ $# -gt 0 ]; do [ "$1" = -o ] && out="$2"; shift; done
  echo FAKE-PRIVATE-KEY > "$out"; stat -f '%Lp' "$out" > "$FAKE/mode"
  [ -z "${SLOW:-}" ] || { touch "$FAKE/exporting"; sleep 5; }
  [ -z "${BAD_EXPORT:-}" ] || exit 1
fi''',
    'gh': '''echo "$*" >> "$FAKE/gh.log"; cat >> "$FAKE/gh.stdin"; n=$(($(cat "$FAKE/n" 2>/dev/null || echo 0) + 1)); echo $n > "$FAKE/n"
[ "$n" != "${BAD_GH:-}" ]''',
    'openssl': f'echo {PASSWORD}',
    'mktemp': '/usr/bin/mktemp -d "$FAKE/tmp/export.XXXXXX"',
}


def export_checks(work):
    upstream = run('git', '-C', ROOT, 'show', 'refs/upstream-tags/v5.5.0:scripts/export-signing-cert.sh')
    if upstream.returncode:
        stop('拿不到上游原本的 export-signing-cert.sh（refs/upstream-tags/v5.5.0）')
    old = work / 'export-old.sh'
    old.write_text(upstream.stdout)
    n = 0

    def once(args, script=ROOT / 'scripts/export-signing-cert.sh', interrupt=None, output=None, **env):
        """(exit, 輸出, 留下的檔, gh 的參數, 假資料夾)。interrupt：匯出到一半送的訊號。output：'closed' 沒有人收、'closed-ignored' 同樣但忽略 SIGPIPE、
        數字是寫到第幾個位元組就失敗（輸出是檔案，用 RLIMIT_FSIZE，跟磁碟滿了一樣）"""
        nonlocal n
        n += 1
        home = work / f'export{n}'
        signing = home / 'Library/Application Support/ShiyinSigning'
        signing.mkdir(parents=True)
        (signing / 'password').write_text('x')
        (signing / 'shiyin-signing.keychain-db').write_text('x')
        (home / 'tmp').mkdir()
        (home / 'bin').mkdir()
        for name, body in FAKES.items():
            (home / 'bin' / name).write_text('#!/bin/bash\n' + body + '\n')
            (home / 'bin' / name).chmod(0o755)
        limit = output if isinstance(output, int) else None

        def prepare():
            signal.signal(signal.SIGINT, signal.SIG_DFL)   # 在背景跑時會繼承「忽略 SIGINT」
            if limit:
                signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
                resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
        target = subprocess.PIPE
        if limit:
            target = open(home / 'stdout', 'w+b')
        elif output:
            reader, target = os.pipe()
            os.close(reader)
        p = subprocess.Popen(['/bin/bash', str(script), *args], stdout=target, stderr=subprocess.DEVNULL if output else subprocess.STDOUT, text=True, start_new_session=True,
                             restore_signals=output is None or output == 'closed', preexec_fn=prepare,
                             env={'PATH': f'{home / "bin"}:/usr/bin:/bin', 'HOME': str(home), 'FAKE': str(home), **env})
        if interrupt:
            for _ in range(100):
                if (home / 'exporting').exists():
                    break
                time.sleep(0.05)
            os.killpg(p.pid, interrupt)   # 只有這個測試自己開的程序群組，跟按 Ctrl-C 一樣
        text = p.communicate(timeout=30)[0] or ''
        if limit:
            target.seek(0)
            text = target.read().decode(errors='replace')
            target.close()
        elif output:
            os.close(target)
        log = home / 'gh.log'
        return p.returncode, text, sorted(f.name for f in (home / 'tmp').rglob('*') if f.is_file()), log.read_text() if log.exists() else '', home
    to = ['--to-github', REPO]
    code, text, left, gh, home = once(to)
    check('export：設好兩個 secret，沒有留下 .p12、沒有印出密碼', code == 0 and not left and PASSWORD not in text and gh.count(f'--repo {REPO}') == 2
          and PASSWORD not in gh and PASSWORD in (home / 'gh.stdin').read_text(), text.strip())
    check('export：匯出的檔只有自己能讀', (home / 'mode').read_text().strip() == '600', (home / 'mode').read_text().strip())
    for title, args, kw in (('匯出失敗', to, {'BAD_EXPORT': '1'}), ('設第一個 secret 失敗', to, {'BAD_GH': '1'}), ('設第二個 secret 失敗', to, {'BAD_GH': '2'}),
                            ('按 Ctrl-C', to, {'interrupt': signal.SIGINT, 'SLOW': '1'}), ('匯出到一半收到 SIGTERM', to, {'interrupt': signal.SIGTERM, 'SLOW': '1'}),
                            ('匯出到一半視窗關掉（SIGHUP）', [], {'interrupt': signal.SIGHUP, 'SLOW': '1'}), ('輸出沒有人收', to, {'output': 'closed'}),
                            ('不加參數、輸出沒有人收（SIGPIPE）', [], {'output': 'closed'}), ('不加參數、輸出沒有人收（忽略 SIGPIPE）', [], {'output': 'closed-ignored'}),
                            ('不加參數、匯出失敗', [], {'BAD_EXPORT': '1'})):
        code, text, left, gh, home = once(args, **kw)
        check(f'export：{title}，不是 0、沒有留下 .p12、沒有印出密碼', code != 0 and (home / 'mode').exists() and not left and PASSWORD not in text, f'exit {code}；留下 {left}')
    for args in (['--to-github'], ['--to-github', 'meeting-assistant'], ['--to-github', REPO, 'x'], ['--to-githb', REPO], ['--help']):
        code, text, left, gh, home = once(args)
        check(f'export：參數不對（{" ".join(args)}），還沒碰憑證就停', code == 2 and not left and not (home / 'mode').exists() and PASSWORD not in text, f'exit {code}')
    code, text, left, gh, home = once([])
    check('export：不加參數，照舊留著檔、印出位置和密碼', code == 0 and left == ['shiyin-signing.p12'] and PASSWORD in text and not gh)
    # 位置印得出來、密碼只寫了一半：檔案打不開，也不能留
    half = len(text.split('密碼：')[0].encode()) + len('密碼：'.encode()) + len(PASSWORD) // 2
    code, text, left, gh, home = once([], output=half)
    check('export：不加參數、密碼寫到一半失敗，不是 0、沒有留下 .p12', code != 0 and '已匯出' in text and PASSWORD not in text and not left, f'exit {code}；留下 {left}')
    early = work / 'export-early.sh'   # 失效對照：先決定留檔再印
    current = (ROOT / 'scripts/export-signing-cert.sh').read_text()
    keep = next(l for l in current.splitlines(True) if l.startswith('  KEEP=1'))
    early.write_text(current.replace(keep, '').replace('  echo "已匯出', keep + '  echo "已匯出'))
    lost = [once([], script=early, output='closed')[2], once([], script=early, output='closed-ignored')[2], once([], script=early, output=half)[2]]
    check('export 的失效對照：先決定留檔再印，印不出來時會留下 .p12（判成不符）', all(lost), str(lost))
    lost = [once(to, script=old, BAD_EXPORT='1')[2], once(to, script=old, BAD_GH='1')[2], once(['--to-github'], script=old)[2]]
    check('export 的失效對照：上游原本的版本，匯出失敗、設 secret 失敗、沒給 repo 都會留下 .p12（判成不符）', all(lost), str(lost))
    check('export 的失效對照：上游原本的版本打錯參數會印出密碼（判成不符）', PASSWORD in once(['--help'], script=old)[1])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', type=Path, required=True)
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    before = run('security', 'list-keychains', '-d', 'user').stdout
    with tempfile.TemporaryDirectory(prefix='f31-', dir=a.out.resolve()) as tmp:
        export_checks(Path(tmp))
        release_checks(Path(tmp))
    check('鑰匙圈的搜尋清單跟開始前一樣', run('security', 'list-keychains', '-d', 'user').stdout == before)
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
