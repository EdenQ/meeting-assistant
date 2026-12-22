#!/usr/bin/env python3
"""使用統計拿掉了（requirements F27、fork design §F27.6）。check.sh #29 依序跑這幾步：

  build <app> …              建置結果：Info.plist 沒有統計網址的鍵，en、zh-Hant、zh-Hans 的字串表沒有統計的字串，執行檔裡沒有統計的型別、檔名
  seed <SHIYIN_HOME> --out   app 還沒開：放一份舊版讀得懂、昨天有數字的 usage.json，修改時間設成一天前
  launch-args                印出開 DEBUG 版要多加的參數（把舊版的統計關掉：舊版關著時，啟動 60 秒後會清空、重寫 usage.json）
  wait <SHIYIN_HOME> --out --pid <DEBUG 版 pid>    等 90 秒，usage.json 的內容、修改時間都不能變
  record <SHIYIN_HOME> <shiyinctl> --out           沒放檔案的家目錄：模擬錄音、存檔後，不能產生 usage.json

負對照（實作 F27 時跑一次）：對拿掉之前的版本跑，build、wait 都要不符。
exit 0 通過、1 不符、2 沒辦法跑。
"""
import argparse
import datetime
import hashlib
import json
import math
import os
import plistlib
import sqlite3
import struct
import subprocess
import sys
import time
import uuid
import wave
from pathlib import Path

NAME = 'usage.json'
WAIT = 90          # 舊版第一次檢查在啟動 60 秒後
LANGS = ('en', 'zh-Hant', 'zh-Hans')
failed = []


def check(name, ok, detail=''):
    print(f'{"PASS" if ok else "FAIL"} {name}' + (f'：{detail}' if detail else ''), flush=True)
    if not ok:
        failed.append(name)


def build(apps):
    for app in apps:
        contents = Path(app) / 'Contents'
        label = Path(app).parent.name
        info = plistlib.loads((contents / 'Info.plist').read_bytes())
        check(f'{label}：Info.plist 沒有統計網址的鍵', 'CFBundleIdentifier' in info and 'ShiyinUsageURL' not in info)
        for lang in LANGS:
            # 編好的 .strings 可能是文字或二進位，交給 plutil 讀
            out = subprocess.run(['plutil', '-convert', 'json', '-o', '-', str(contents / f'Resources/{lang}.lproj/Localizable.strings')],
                                 capture_output=True)
            table = json.loads(out.stdout) if out.returncode == 0 else {}
            # 拿掉的 7 條：6 條有「匿名」兩個字（別的字串都沒用到），另一條是「詳細…」
            left = [k for k in table if '匿名' in k or k == '詳細…']
            check(f'{label}：{lang} 的字串表沒有統計的字串', len(table) > 500 and not left, f'共 {len(table)} 條；留著的 {[k[:20] for k in left]}')
        binary = (contents / 'MacOS/Shiyin').read_bytes()
        found = [w for w in ('UsageStats', NAME) if w.encode() in binary]
        check(f'{label}：執行檔裡沒有統計的型別、檔名', len(binary) > 1_000_000 and not found, f'{len(binary):,} 位元組；找到 {found}')


def digest(path):
    st = path.stat()
    return {'sha256': hashlib.sha256(path.read_bytes()).hexdigest(), 'mtime': st.st_mtime_ns, 'inode': st.st_ino}


def seed(home, out):
    path = home / NAME
    yesterday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()   # 舊版只留最近 4 天，日期不能寫死
    store = {'installId': str(uuid.uuid4()), 'days': {yesterday: {'meetingsRecorded': 2, 'recordedSeconds': 600}}, 'sent': []}
    path.write_text(json.dumps(store))
    before = time.time() - 86_400
    os.utime(path, (before, before))
    (out / 'seed.json').write_text(json.dumps(digest(path)))
    check(f'放好昨天（{yesterday}）有數字的 {NAME}', path.exists())


def wait(home, out, pid):
    path, before = home / NAME, json.loads((out / 'seed.json').read_text())
    print(f'等 {WAIT} 秒，確認舊的 {NAME} 沒有被改（舊版啟動 60 秒後會重寫）', flush=True)
    end = time.monotonic() + WAIT
    while (left := end - time.monotonic()) > 0:
        time.sleep(min(15, left))
        print(f'  還剩 {max(0, round(end - time.monotonic()))} 秒', flush=True)
    alive = subprocess.run(['ps', '-o', 'comm=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
    check('等完時 DEBUG 版還開著（不然等於沒測）', alive.endswith('/Contents/MacOS/Shiyin'), alive or '不在了')
    if not path.exists():
        return check(f'舊的 {NAME} 還在', False)
    after = digest(path)
    try:
        days = f'days 有 {len(json.loads(path.read_text())["days"])} 天'
    except (ValueError, KeyError):
        days = '讀不出 days'
    check(f'舊的 {NAME} 內容、修改時間都沒變', after == before, f'內容{"沒變" if after["sha256"] == before["sha256"] else "變了"}、'
          f'修改時間{"沒變" if after["mtime"] == before["mtime"] else "變了"}；{days}')


def saved(home):
    with sqlite3.connect(f'file:{home / "shiyin.sqlite"}?mode=ro', uri=True) as db:
        return db.execute("SELECT count(*) FROM meetings WHERE audio_file != ''").fetchone()[0]


def record(home, ctl, out):
    def send(*a):
        subprocess.run([str(ctl), *map(str, a)], check=True, stdout=subprocess.DEVNULL)
    sim, rate = out / 'tone.wav', 16_000
    with wave.open(str(sim), 'wb') as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(b''.join(struct.pack('<h', int(6000 * math.sin(2 * math.pi * 440 * i / rate))) for i in range(20 * rate)))
    check(f'開始前沒有 {NAME}', not (home / NAME).exists())
    before = saved(home)
    send('record-sim', sim, 1, 0)
    time.sleep(8)
    send('record', 'stop')
    end = time.monotonic() + 30
    while saved(home) == before and time.monotonic() < end:
        time.sleep(0.5)
    check('模擬錄音有存檔', saved(home) == before + 1, f'{before} → {saved(home)} 場')
    time.sleep(3)
    check(f'錄音存檔後沒有產生 {NAME}', not (home / NAME).exists())


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('step', choices=['build', 'seed', 'launch-args', 'wait', 'record'])
    ap.add_argument('paths', nargs='*', type=Path)
    ap.add_argument('--out', type=Path)
    ap.add_argument('--pid', type=int)
    a = ap.parse_args()
    if a.step == 'launch-args':
        return print('-usageStats NO')
    want = {'build': len(a.paths) >= 1, 'seed': len(a.paths) == 1 and a.out, 'wait': len(a.paths) == 1 and a.out and a.pid,
            'record': len(a.paths) == 2 and a.out}
    if not want[a.step]:
        ap.error(f'{a.step} 的參數不對')
    if a.out:
        a.out.mkdir(parents=True, exist_ok=True)
    if a.step == 'build':
        build(a.paths)
    elif a.step == 'seed':
        seed(a.paths[0], a.out)
    elif a.step == 'wait':
        wait(a.paths[0], a.out, a.pid)
    else:
        record(a.paths[0], a.paths[1], a.out)
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
