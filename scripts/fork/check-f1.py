#!/usr/bin/env python3
"""scripts/fork/check.sh 的 #4 F1（名稱、回報問題的網址、圖示；fork design §F0.4、§F1）。

  - repo 的 Resources/AppIcon.icns 的 sha256 等於 manifest F1.iconSha256（合併上游時圖示衝突一律保留 fork 的）
  - repo 的 Info.plist 的 ShiyinIssuesURL 等於 manifest F1.infoPlistKeys
  - 「關於 MA」、更新說明選段落的接點還在（ShiyinApp 的 ForkAppMenuCommands〔MA-FORK(F0)，裡面放 BrandAboutCommand，fork design §F10.6〕、
    ReleaseNotes 的 Brand.releaseParagraph〔MA-FORK(F7)〕）
  - --app：建好的 app 的 icns、ShiyinIssuesURL 也一樣，Info.plist 有 MABrand
  - 寫到 repo 的地方都跟 manifest 的 repository 一樣（fork design §F31.3）：Info.plist 的回報網址、mac-release.yml 的更新網址和發布前的檢查、
    兩份 README 的 Releases 連結和 git clone；--app 有內建更新網址時也是這個 repo 的。要改名：改 manifest，跑這支，照它列的改
用法：python3 scripts/fork/check-f1.py [--app <App.app>]…
每一行 PASS／FAIL；有 FAIL 時 exit 1。
"""
import argparse
import hashlib
import json
import plistlib
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument('--app', type=Path, action='append', default=[])
args = ap.parse_args()
MANIFEST = json.loads((ROOT / 'docs/fork/manifest.json').read_text())
F1, REPO = MANIFEST['features']['F1'], MANIFEST['repository']
FEED = '/releases/latest/download/shiyin-update.json'
fails = 0


def check(ok, message):
    global fails
    print(('PASS ' if ok else 'FAIL ') + message)
    fails += not ok


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else '（沒有檔案）'


want_icon = F1.get('iconSha256', '')
check(bool(want_icon) and sha(ROOT / 'Resources/AppIcon.icns') == want_icon,
      f'Resources/AppIcon.icns 的 sha256 = manifest F1.iconSha256（{want_icon[:12]}…）')
plist = plistlib.loads((ROOT / 'Resources/Info.plist').read_bytes())
for key, value in F1['infoPlistKeys'].items():
    check(plist.get(key) == value, f'Resources/Info.plist {key} = {value}（{plist.get(key)}）')
check(plist.get('ShiyinIssuesURL') == f'https://github.com/{REPO}/issues', f'Resources/Info.plist 的 ShiyinIssuesURL 是 {REPO} 的（{plist.get("ShiyinIssuesURL")}）')
release = '\n'.join(l.split(' #')[0].rstrip() for l in (ROOT / '.github/workflows/mac-release.yml').read_text().splitlines() if not l.lstrip().startswith('#'))
# 舊 tag 裡的 release.yml 會直接公開；預設分支有同名的檔，就能手動選舊 tag 執行它（§F31.1）。site、upstream-watch 也是拿掉的
workflows = {p.name: p.read_text() for p in (ROOT / '.github/workflows').iterdir()}
check(set(workflows) == {'fork-check.yml', 'mac-release.yml', 'release-windows.yml', 'windows-gpu-pack.yml', 'windows.yml'}, f'.github/workflows 只有現在用的 5 個，沒有 release.yml（{sorted(workflows)}）')
writers = sorted(n for n, t in workflows.items() if re.search(r'(?m)^\s*(contents:\s*write|permissions:\s*write-all)\b', t))
check(writers == ['mac-release.yml', 'release-windows.yml', 'windows-gpu-pack.yml'], f'能寫 repo 的 workflow 只有 3 個（{writers}）')
feeds = re.findall(r'SHIYIN_UPDATE_URL\S* .*|vars\.SHIYIN_UPDATE_URL', release)
check(feeds == ['SHIYIN_UPDATE_URL: https://github.com/${{ github.repository }}' + FEED], f'mac-release.yml 的更新網址從 github.repository 組出來，不用 vars（{feeds}）')
steps = [release.find(s) for s in ('scripts/make-dmg.sh', 'scripts/fork/check-release.sh out "$GITHUB_REPOSITORY"', 'actions/upload-artifact', 'scripts/fork/create-release.sh out', 'gh release create')]
check(-1 not in steps and steps == sorted(steps), f'mac-release.yml 建置之後、上傳和建立 Release 之前跑 check-release.sh（{steps}）')
for name in ('README.md', '.github/README.md'):
    text = (ROOT / name).read_text()
    links = re.findall(r'\[Releases\]\((\S+?)\)', text)
    clones = re.findall(r'^git clone (\S+)\ncd (\S+)$', text, re.M)
    check(links and set(links) == {f'https://github.com/{REPO}/releases'}, f'{name} 的 Releases 連結是 {REPO} 的（{links}）')
    check(clones == [(f'https://github.com/{REPO}.git', REPO.split('/')[1])], f'{name} 的 git clone、cd 是 {REPO} 的（{clones}）')
hooks = {
    'Sources/Shiyin/App/ShiyinApp.swift': r'^\s*ForkAppMenuCommands\(model: model\)\s*// MA-FORK\(F0\)',
    'Sources/Shiyin/Fork/ForkStartup.swift': r'^\s*BrandAboutCommand\(\)',
    'Sources/Shiyin/Fork/Brand.swift': r'orderFrontStandardAboutPanel\(options: Brand\.aboutName',
}
for path, pattern in hooks.items():
    text = (ROOT / path).read_text() if (ROOT / path).exists() else ''
    check(re.search(pattern, text, re.M) is not None, f'{path} 有「關於 MA」的接點（/{pattern}/）')
notes = next(ROOT.glob('Sources/Shiyin/*/ReleaseNotes.swift'), None)
count = len(re.findall(r'let picked = Brand\.releaseParagraph\(paragraphs, english: english\)\s*// .*MA-FORK\(F7\)', notes.read_text())) if notes else 0
check(count == 1, f'ReleaseNotes 選中文、英文段落的 MA-FORK(F7) 接點（Brand.releaseParagraph，§F0.7 第五次整併；{count}）')

for app in args.app:
    info = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
    check(sha(app / 'Contents/Resources/AppIcon.icns') == want_icon, f'{app.parent.name}：AppIcon.icns 的 sha256 = fork 的')
    for key, value in F1['infoPlistKeys'].items():
        check(info.get(key) == value, f'{app.parent.name}：Info.plist {key} = {value}（{info.get(key)}）')
    feed = info.get('ShiyinUpdateURL', '')   # 本機建的沒有，發布的才有
    check(feed in ('', f'https://github.com/{REPO}{FEED}'), f'{app.parent.name}：內建的更新網址是 {REPO} 的，或沒有（{feed or "沒有"}）')
    check(isinstance(info.get('MABrand'), dict) and bool(info['MABrand']), f'{app.parent.name}：Info.plist 有 MABrand')

sys.exit(1 if fails else 0)
