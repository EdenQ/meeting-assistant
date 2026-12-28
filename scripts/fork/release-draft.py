#!/usr/bin/env python3
"""記下驗過的草稿 Release，公開前讀回核對（fork design §F31.3 第 2 點、AC-16）。只讀 GitHub，不公開、不改任何東西。

  record <owner/repo> <tag> <提交的完整 SHA> <資料夾> <記錄檔>   這個 tag 剛好一個 Release、是草稿，檔案跟資料夾裡驗過的一樣，tag 指到這個提交，才寫記錄
  verify <owner/repo> <記錄檔>                                  跟記錄完全一樣才印出公開的指令（用草稿的 ID，不會公開到另一個同名的草稿）
  verify <owner/repo> <記錄檔> --published                       公開後核對：內容跟記錄一樣、不是草稿、是 latest
exit 0 相符、1 不符或查不到、2 參數不對
"""
import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path


def fail(why):
    print(f'FAIL {why}')
    sys.exit(1)


def api(path, jq, *options):
    p = subprocess.run(['gh', 'api', *options, path, '--jq', jq], capture_output=True, text=True)
    if p.returncode:
        fail(f'查不到 {path}：{p.stderr.strip()[:300]}')
    try:
        return [json.loads(line) for line in p.stdout.splitlines() if line.strip()]
    except ValueError:
        fail(f'{path} 的回應看不懂')


def one(path, jq):
    found = api(path, jq)
    if len(found) != 1:
        fail(f'{path} 的回應看不懂')
    return found[0]


def read(repo, tag):
    """GitHub 上現在的樣子：(Release 的狀態, 要跟記錄一樣的內容)"""
    releases = [r for r in api(f'repos/{repo}/releases?per_page=100', '.[]', '--paginate') if r['tag_name'] == tag]
    if len(releases) != 1:
        fail(f'{tag} 有 {len(releases)} 個 Release（含草稿），要剛好 1 個')
    r = releases[0]
    bad = [a['name'] for a in r['assets'] if a.get('state') != 'uploaded' or not re.fullmatch(r'sha256:[0-9a-f]{64}', a.get('digest') or '')]
    if bad:
        fail(f'還沒傳完，或 GitHub 沒有給 SHA-256：{"、".join(bad)}')
    ref = one(f'repos/{repo}/git/ref/tags/{tag}', '.object')
    commit = one(f'repos/{repo}/git/tags/{ref["sha"]}', '.object') if ref['type'] == 'tag' else ref
    if commit['type'] != 'commit':
        fail(f'{tag} 沒有指到提交')
    return r['draft'], {'repo': repo, 'tag': tag, 'id': r['id'], 'title': r['name'], 'notes': r['body'], 'tagObject': ref['sha'], 'commit': commit['sha'],
                        'files': {a['name']: a['digest'][7:] for a in r['assets']}}


def record(a):
    if not re.fullmatch(r'[0-9a-f]{40}', a.commit) or not a.folder.is_dir():
        print('提交要完整的 40 個字，資料夾要存在')
        sys.exit(2)
    a.out.unlink(missing_ok=True)   # 失敗時不能留著上一次的記錄
    draft, now = read(a.repo, a.tag)
    local = {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in a.folder.iterdir()}
    want = {f'Shiyin-{a.tag[1:]}.dmg', 'shiyin-update.json'}
    if set(local) != want:
        fail(f'資料夾裡是 {sorted(local)}，要剛好是 {sorted(want)}')
    if not draft:
        fail(f'{a.tag} 已經公開了，不是草稿')
    if now['files'] != local:
        fail(f'GitHub 上的檔跟驗過的不一樣：{now["files"]}，驗過的是 {local}')
    if now['commit'] != a.commit:
        fail(f'{a.tag} 指到 {now["commit"]}，要是 {a.commit}')
    a.out.write_text(json.dumps(now, ensure_ascii=False, indent=2) + '\n')
    print(f'PASS 記下草稿 {now["id"]}（{a.tag}，{a.commit[:8]}）：{a.out}')


def verify(a):
    try:
        old = json.loads(a.out.read_text())
        tag = old['tag']
    except (OSError, ValueError, KeyError, TypeError):
        fail(f'讀不到記錄檔 {a.out}')
    draft, now = read(a.repo, tag)
    changed = [k for k in now if now[k] != old.get(k)]
    if changed:
        fail('跟記錄不一樣：' + '；'.join(f'{k} 記的是 {str(old.get(k))[:120]}，現在是 {str(now[k])[:120]}' for k in changed))
    if draft == a.published:
        fail(f'{tag} 還是草稿' if draft else f'{tag} 已經公開了，不是草稿')
    if a.published:
        latest = one(f'repos/{a.repo}/releases/latest', '{id, tag_name}')
        if latest['id'] != now['id']:
            fail(f'latest 是 {latest["tag_name"]}，不是 {tag}')
        print(f'PASS {tag} 已經公開、是 latest，內容跟記錄一樣')
        return
    print(f'PASS {tag} 的草稿跟記錄一樣。使用者同意後，公開的指令是：')
    print(f'gh api -X PATCH repos/{a.repo}/releases/{now["id"]} -F draft=false -f make_latest=true')


def main():
    def repo(s):
        if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', s):
            raise argparse.ArgumentTypeError('要是 owner/repo')
        return s

    def tag(s):
        if not re.fullmatch(r'v\d+\.\d+\.\d+', s):
            raise argparse.ArgumentTypeError('要是 vX.Y.Z')
        return s
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(required=True)
    r = sub.add_parser('record')
    r.add_argument('repo', type=repo)
    r.add_argument('tag', type=tag)
    r.add_argument('commit')
    r.add_argument('folder', type=Path)
    r.add_argument('out', type=Path)
    r.set_defaults(run=record)
    v = sub.add_parser('verify')
    v.add_argument('repo', type=repo)
    v.add_argument('out', type=Path)
    v.add_argument('--published', action='store_true')
    v.set_defaults(run=verify)
    a = ap.parse_args()
    a.run(a)


if __name__ == '__main__':
    main()
