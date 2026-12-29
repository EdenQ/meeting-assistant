#!/usr/bin/env python3
"""check.sh 自己的負對照（fork design §F0.4「check.sh 自己的測試」；REVIEW-3a P2-1～P2-3、P3-1）。

source scripts/fork/check-lib.sh，在暫存資料夾放假的 defaults、lsof、ps（PATH 最前面）呼叫裡面的函式：
不讀寫真的設定、不碰任何資料庫、不送訊號。plutil 用系統的（只檢查暫存檔）。
用法：python3 scripts/fork/check-test.py [-v]；全部符合 exit 0，否則 exit 1。
"""
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIB = ROOT / 'scripts/fork/check-lib.sh'
REAL = '/Users/someone/Library/Application Support/Shiyin'

STUBS = {
    # defaults：STUB_DEFAULTS = ok | notplist | fail | absent
    'defaults': r'''#!/bin/bash
mode="${STUB_DEFAULTS:-fail}"
case "$1" in
  export)
    case "$mode" in
      ok) printf '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n<plist version="1.0"><dict><key>a</key><string>b</string></dict></plist>\n' > "$3"; exit 0;;
      notplist) echo 'not a plist' > "$3"; exit 0;;
      absent) echo "Error: Domain '$2' not found." >&2; exit 1;;
      *) echo 'Could not export domain: Operation not permitted' >&2; exit 1;;
    esac;;
  read)
    case "$mode" in
      absent) echo "Error: Domain '$2' not found." >&2; exit 1;;
      ok) echo '{ a = b; }'; exit 0;;
      *) echo 'cfprefsd error' >&2; exit 1;;
    esac;;
esac
exit 1
''',
    # lsof：印 STUB_LSOF_FILE 的內容，exit STUB_LSOF_EXIT
    'lsof': r'''#!/bin/bash
[ -n "${STUB_LSOF_FILE:-}" ] && cat "$STUB_LSOF_FILE"
exit "${STUB_LSOF_EXIT:-0}"
''',
    # 有狀態的 defaults（python）：STUB_STORE/<網域>.json 存值，每次呼叫記在 STUB_LOG。測正式網域不被改寫、測試網域被清掉
    'sdefaults': r'''#!/usr/bin/python3
import json, os, plistlib, sys
store, log = os.environ['STUB_STORE'], os.environ['STUB_LOG']
open(log, 'a').write(json.dumps(sys.argv[1:]) + '\n')
cmd, domain = sys.argv[1], sys.argv[2]
path = os.path.join(store, domain + '.json')
if cmd == 'read' and os.environ.get('STUB_READ_ERROR'):   # cfprefsd 之類的錯誤：不是「不存在」
    sys.exit('cfprefsd: connection interrupted')
# 指定 read 的 stdout／stderr／exit（STUB_READ_DOMAIN 沒給時只套用在測試網域）：測「不存在」的嚴格比對
if cmd == 'read' and 'STUB_READ_STDERR' in os.environ and domain == os.environ.get('STUB_READ_DOMAIN', 'com.weiwei.shiyin.macheck'):
    sys.stdout.write(os.environ.get('STUB_READ_STDOUT', '')); sys.stderr.write(os.environ['STUB_READ_STDERR'])
    sys.exit(int(os.environ.get('STUB_READ_EXIT', '1')))
if cmd == 'export' and os.environ.get('STUB_EXPORT_EXIT'):
    sys.exit(int(os.environ['STUB_EXPORT_EXIT']))
if cmd == 'delete' and os.environ.get('STUB_DELETE_EXIT'):
    sys.exit(int(os.environ['STUB_DELETE_EXIT']))
data = json.load(open(path)) if os.path.exists(path) else None
if cmd == 'export':
    if data is None:
        sys.exit("Error: Domain '%s' not found." % domain)
    plistlib.dump(data, open(sys.argv[3], 'wb')); sys.exit(0)
if cmd == 'read':
    if data is None:
        sys.exit("Error: Domain '%s' not found." % domain)
    if len(sys.argv) > 3:
        if sys.argv[3] not in data: sys.exit('does not exist')
        print(data[sys.argv[3]]); sys.exit(0)
    print(data); sys.exit(0)
if cmd == 'write':
    data = data or {}; data[sys.argv[3]] = sys.argv[-1]; json.dump(data, open(path, 'w')); sys.exit(0)
if cmd == 'delete':
    if data is None: sys.exit(1)
    if len(sys.argv) > 3: data.pop(sys.argv[3], None); json.dump(data, open(path, 'w'))
    else: os.remove(path)
    sys.exit(0)
sys.exit(1)
''',
    # lsregister：只記下呼叫
    'lsregister': r'''#!/bin/bash
echo "lsregister $*" >> "$STUB_LOG"
exit "${STUB_LSREG_EXIT:-0}"
''',
    # rm：參數含 STUB_RM_FAIL 時失敗（檔留著），其他交給真的 rm
    'rm': r'''#!/bin/bash
if [ -n "${STUB_RM_FAIL:-}" ]; then for a in "$@"; do case "$a" in *"$STUB_RM_FAIL"*) echo "rm: $a: Operation not permitted" >&2; exit 1;; esac; done; fi
exec /bin/rm "$@"
''',
    # xcrun：編 check-handlers.swift 時照 STUB_HELPER 做出假的 helper（fail-compile／fail-run／incomplete／ok）
    'xcrun': r'''#!/bin/bash
out=""; prev=""; for a in "$@"; do [ "$prev" = -o ] && out="$a"; prev="$a"; done
case "${STUB_HELPER:-ok}" in
  fail-compile) echo "error: forced compile failure" >&2; exit 42;;
  fail-run) printf '#!/bin/bash\necho broken >&2; exit 3\n' > "$out";;
  incomplete) printf '#!/bin/bash\nprintf "scheme-default\\t/x.app\\n"\n' > "$out";;
  *) printf '#!/bin/bash\nprintf "scheme-default\\t/x.app\\ntype-default\\t/x.app\\n"\n' > "$out";;
esac
chmod +x "$out"
''',
    # ps -o comm= -p <pid>：印 STUB_PS_COMM；空的時候等於 pid 不在
    'ps': r'''#!/bin/bash
[ -n "${STUB_PS_COMM:-}" ] || exit 1
echo "$STUB_PS_COMM"
''',
}


class Lib(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix='check-test '))   # 路徑有空白
        cls.bin = cls.tmp / 'bin'
        cls.bin.mkdir()
        for name, body in STUBS.items():
            (cls.bin / name).write_text(body)
            (cls.bin / name).chmod(0o755)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def call(self, func, *args, **env):
        e = {'PATH': f'{self.bin}:/usr/bin:/bin', 'HOME': str(self.tmp), **env}
        p = subprocess.run(['/bin/bash', '-c', f'. "{LIB}"; {func} "$@"', 'check-test', *map(str, args)],
                           capture_output=True, text=True, env=e)
        return p.returncode, p.stdout + p.stderr

    # ---------- P2-1 設定快照 ----------
    def test_snapshot_ok(self):
        out = self.tmp / 'ok.plist'
        code, msg = self.call('defaults_snapshot', out, STUB_DEFAULTS='ok')
        self.assertEqual(code, 0, msg)
        self.assertIn(b'<plist', out.read_bytes())

    def test_snapshot_export_failure_is_failure(self):
        out = self.tmp / 'fail.plist'
        code, msg = self.call('defaults_snapshot', out, STUB_DEFAULTS='fail')
        self.assertEqual(code, 1, msg)
        self.assertFalse(out.exists(), '失敗時不能留下（空的）快照檔')

    def test_snapshot_not_plist_is_failure(self):
        out = self.tmp / 'bad.plist'
        code, msg = self.call('defaults_snapshot', out, STUB_DEFAULTS='notplist')
        self.assertEqual(code, 1, msg)
        self.assertFalse(out.exists())

    def test_snapshot_absent_domain_is_explicit(self):
        out = self.tmp / 'absent.plist'
        code, msg = self.call('defaults_snapshot', out, STUB_DEFAULTS='absent')
        self.assertEqual(code, 0, msg)
        self.assertEqual(out.read_text(), 'MA-CHECK: domain absent\n')

    def test_absent_and_empty_are_different(self):
        """網域不存在跟拿到一個空 plist 不能被當成一樣"""
        a, b = self.tmp / 'a1.plist', self.tmp / 'a2.plist'
        self.call('defaults_snapshot', a, STUB_DEFAULTS='absent')
        self.call('defaults_snapshot', b, STUB_DEFAULTS='ok')
        self.assertNotEqual(a.read_bytes(), b.read_bytes())

    # ---------- P2-2 資料庫 ----------
    def lsof(self, *paths, exit=0):
        f = self.tmp / f'lsof-{len(list(self.tmp.glob("lsof-*")))}.txt'
        f.write_text(''.join(['p123\n'] + [f'fcwd\nn{x}\n' for x in paths]))
        return {'STUB_LSOF_FILE': str(f), 'STUB_LSOF_EXIT': str(exit)}

    def verify(self, home, *paths, exit=0):
        return self.call('verify_db_files', 123, home, REAL, **self.lsof(*paths, exit=exit))

    HOME = '/Users/someone/Library/Caches/ShiyinBuild/check/run 1/home-zh-Hant'   # 暫存 home 也有空白

    def test_only_temp_passes(self):
        h = self.HOME
        code, msg = self.verify(h, '/usr/lib/dyld', f'{h}/shiyin.sqlite', f'{h}/shiyin.sqlite-wal', f'{h}/shiyin.sqlite-shm')
        self.assertEqual(code, 0, msg)

    def test_only_real_fails(self):
        code, msg = self.verify(self.HOME, f'{REAL}/shiyin.sqlite', f'{REAL}/shiyin.sqlite-wal')
        self.assertEqual(code, 1, msg)
        self.assertIn('Application Support/Shiyin/shiyin.sqlite', msg, '要印出完整路徑')

    def test_both_fail(self):
        h = self.HOME
        code, msg = self.verify(h, f'{h}/shiyin.sqlite', f'{REAL}/shiyin.sqlite')
        self.assertEqual(code, 1, msg)
        self.assertIn(f'{REAL}/shiyin.sqlite', msg)

    def test_real_wal_only_fails(self):
        h = self.HOME
        code, msg = self.verify(h, f'{h}/shiyin.sqlite', f'{REAL}/shiyin.sqlite-wal')
        self.assertEqual(code, 1, msg)

    def test_other_real_file_fails(self):
        h = self.HOME
        code, msg = self.verify(h, f'{h}/shiyin.sqlite', f'{REAL}/audio/1.m4a')
        self.assertEqual(code, 1, msg)

    def test_other_home_database_fails(self):
        h = self.HOME
        code, msg = self.verify(h, f'{h}/shiyin.sqlite', '/tmp/other home/shiyin.sqlite')
        self.assertEqual(code, 1, msg)

    def test_prefix_lookalike_home_fails(self):
        """home-zh-Hant2 不是 home-zh-Hant 底下"""
        h = self.HOME
        code, msg = self.verify(h, f'{h}/shiyin.sqlite', f'{h}2/shiyin.sqlite')
        self.assertEqual(code, 1, msg)

    def test_temp_missing_fails(self):
        code, msg = self.verify(self.HOME, '/usr/lib/dyld')
        self.assertEqual(code, 1, msg)

    def test_lsof_failure_fails(self):
        h = self.HOME
        code, msg = self.verify(h, f'{h}/shiyin.sqlite', exit=1)
        self.assertEqual(code, 1, msg)

    def test_lsof_empty_fails(self):
        code, msg = self.call('verify_db_files', 123, self.HOME, REAL, STUB_LSOF_FILE='/dev/null')
        self.assertEqual(code, 1, msg)

    # ---------- P2-3 品牌比對 ----------
    def test_compare_status(self):
        for c, want_code, want in ((0, 0, 'PASS'), (1, 4, '需人工'), (2, 1, 'FAIL'), (3, 1, 'FAIL'), (127, 1, 'FAIL')):
            code, msg = self.call('compare_status', c)
            self.assertEqual((code, msg.strip()), (want_code, want), f'compare exit {c}')

    def test_brand_compare_invalid_base_is_2(self):
        """真的 brand.py：基準不是有效的 app（缺 Info.plist）時 exit 2，不是 1（差異）"""
        bad = self.tmp / 'invalid-base.app'
        bad.mkdir(exist_ok=True)
        p = subprocess.run([sys.executable, str(ROOT / 'scripts/fork/brand.py'), 'compare', bad, bad],
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        code, msg = self.call('compare_status', p.returncode)
        self.assertEqual((code, msg.strip()), (1, 'FAIL'))

    # ---------- P3-1 --only ----------
    def test_only_validation(self):
        for value, want in (('999', 2), ('', 2), (',', 2), ('3,999', 2), ('3 5', 2), ('3,I1,S', 0),
                            (',3,5,', 0), ('T', 0), ('13', 0), ('14', 0), ('15', 0), ('16', 0), ('17', 0), ('18', 0), ('19', 0), ('20', 0), ('21', 0), ('22', 0), ('23', 0), ('24', 0), ('25', 0), ('26', 0), ('27', 0), ('28', 0), ('29', 0), ('30', 0), ('31', 0), ('32', 0), ('32C', 0), ('32,32S', 0), ('32c', 2), ('33', 2)):
            code, msg = self.call('validate_only', value)
            self.assertEqual(code, want, f'--only {value!r}：{msg}')

    def test_on_demand_items(self):
        """32C、32S 沒寫在 --only 就不跑，完整模式也不跑；寫了才跑（fork design §F28.8）"""
        want = re.search(r'^want\(\) \{.*?^\}\n', (ROOT / 'scripts/fork/check.sh').read_text(), re.S | re.M)[0]
        for mode, only, item, code in (('full', '', '32', 0), ('full', '', '32C', 1), ('full', '', '32S', 1), ('quick', '', '32', 1),
                                       ('quick', '', '32C', 1), ('full', ',32C,', '32C', 0), ('full', ',32C,', '32', 1), ('full', ',32,32S,', '32S', 0)):
            p = subprocess.run(['/bin/bash', '-c', f'{want}MODE={mode}; ONLY="{only}"; want {item}'])
            self.assertEqual(p.returncode, code, f'{mode} --only {only!r} 的 {item}')

    # ---------- P2-4：DEBUG 版用測試 id；正式網域分不出來源的變更不改寫、不刪 ----------
    def stateful(self):
        store, sbin = Path(tempfile.mkdtemp(dir=self.tmp)), Path(tempfile.mkdtemp(dir=self.tmp))
        log = store / 'calls.log'
        shutil.copy(self.bin / 'sdefaults', sbin / 'defaults')
        shutil.copy(self.bin / 'rm', sbin / 'rm')
        env = {'PATH': f'{sbin}:/usr/bin:/bin', 'HOME': str(store / 'home'), 'STUB_STORE': str(store),
               'STUB_LOG': str(log), 'MA_LSREGISTER': str(self.bin / 'lsregister')}
        def sh(script, **extra):
            p = subprocess.run(['/bin/bash', '-c', f'. "{LIB}"; {script}'], capture_output=True, text=True, env={**env, **extra})
            return p.returncode, p.stdout + p.stderr
        def domain(name):
            f = store / f'{name}.json'
            return json.loads(f.read_text()) if f.exists() else None
        def put(name, data):
            (store / f'{name}.json').write_text(json.dumps(data))
        def calls():
            return [json.loads(x) if x.startswith('[') else x for x in log.read_text().splitlines()] if log.exists() else []
        return store, sh, domain, put, calls

    def end_of_run(self, sh, store):
        # check.sh 結束時做的事：清測試網域、拿結束的快照、比對（#12）
        return sh(f'cleanup_test_domain com.weiwei.shiyin.macheck; defaults_snapshot "{store}/after.plist" && '
                  f'snapshot_diff "{store}/before.plist" "{store}/after.plist"')

    def assert_production_untouched_by_check(self, calls):
        bad = [c for c in calls if isinstance(c, list) and c[0] in ('write', 'delete') and c[1] == 'com.weiwei.shiyin']
        self.assertEqual(bad, [], f'檢查不能寫、刪正式網域：{bad}')

    def test_user_changes_existing_value_is_kept(self):
        store, sh, domain, put, calls = self.stateful()
        put('com.weiwei.shiyin', {'NSWindow Frame main': '274 187 1180 780 0 0 1728 1084 ', 'llmProvider': 'claude'})
        self.assertEqual(sh(f'defaults_snapshot "{store}/before.plist"')[0], 0)
        put('com.weiwei.shiyin.macheck', {'NSWindow Frame main': '-1550 172 1180 780 -1920 37 1920 1050 ', 'settingsPage': 'recording'})
        # 檢查中使用者自己移動了正式 app 的主視窗
        user = '10 20 1180 780 -1920 37 1920 1050 '
        put('com.weiwei.shiyin', {'NSWindow Frame main': user, 'llmProvider': 'claude'})
        code, msg = self.end_of_run(sh, store)
        self.assertEqual(code, 1, msg)
        self.assertIn('NSWindow Frame main', msg, '#12 要列出不同的鍵')
        self.assertEqual(domain('com.weiwei.shiyin')['NSWindow Frame main'], user, '使用者的值要原樣留著')
        self.assertIsNone(domain('com.weiwei.shiyin.macheck'), '測試網域要清掉')
        self.assert_production_untouched_by_check(calls())

    def test_user_creates_new_key_is_kept(self):
        store, sh, domain, put, calls = self.stateful()
        put('com.weiwei.shiyin', {'llmProvider': 'claude'})
        self.assertEqual(sh(f'defaults_snapshot "{store}/before.plist"')[0], 0)
        put('com.weiwei.shiyin', {'llmProvider': 'claude', 'settingsPage': 'models'})   # 使用者中途打開設定的「模型」頁
        code, msg = self.end_of_run(sh, store)
        self.assertEqual(code, 1, msg)
        self.assertIn('settingsPage', msg)
        self.assertEqual(domain('com.weiwei.shiyin').get('settingsPage'), 'models', '使用者建立的鍵不能被刪')
        self.assert_production_untouched_by_check(calls())

    def test_unchanged_production_passes(self):
        store, sh, domain, put, calls = self.stateful()
        put('com.weiwei.shiyin', {'llmProvider': 'claude'})
        sh(f'defaults_snapshot "{store}/before.plist"')
        put('com.weiwei.shiyin.macheck', {'settingsPage': 'recording'})   # 只有測試網域被寫
        code, msg = self.end_of_run(sh, store)
        self.assertEqual(code, 0, msg)
        self.assertIsNone(domain('com.weiwei.shiyin.macheck'))
        self.assert_production_untouched_by_check(calls())

    def test_cleanup_only_test_domain(self):
        store, sh, domain, put, calls = self.stateful()
        lib = store / 'home/Library'
        prod = [lib / 'Preferences/com.weiwei.shiyin.plist', lib / 'HTTPStorages/com.weiwei.shiyin']
        test = [lib / 'Preferences/com.weiwei.shiyin.macheck.plist', lib / 'HTTPStorages/com.weiwei.shiyin.macheck',
                lib / 'Caches/com.weiwei.shiyin.macheck', lib / 'Saved Application State/com.weiwei.shiyin.macheck.savedState']
        for f in prod + test:
            f.parent.mkdir(parents=True, exist_ok=True); f.write_text('x')
        put('com.weiwei.shiyin', {'a': 'b'})
        put('com.weiwei.shiyin.macheck', {'a': 'b'})
        for refused in ('com.weiwei.shiyin', '', 'com.weiwei.shiyinX', 'other.domain'):
            code, msg = sh(f'cleanup_test_domain "{refused}" "/x/Meeting Assistant.app"')
            self.assertEqual(code, 1, f'{refused!r}：{msg}')
        self.assertEqual(calls(), [], '拒絕時一個指令都不能下')
        self.assertTrue(all(f.exists() for f in prod + test))
        app = store / 'debug-test/Meeting Assistant.app'
        app.mkdir(parents=True)
        code, msg = sh(f'cleanup_test_domain com.weiwei.shiyin.macheck "{app}"')
        self.assertEqual(code, 0, msg)
        self.assertTrue(all(f.exists() for f in prod), '正式的檔不能動')
        self.assertFalse(any(f.exists() for f in test), '測試網域的檔要刪掉')
        self.assertIsNone(domain('com.weiwei.shiyin.macheck'))
        self.assertEqual(domain('com.weiwei.shiyin'), {'a': 'b'})
        self.assertIn(f'lsregister -u {app}', calls())
        self.assert_production_untouched_by_check(calls())

    # ---------- P2-6：清理失敗要回報，後置條件要成立 ----------
    def cleanup_case(self, **extra):
        store, sh, domain, put, calls = self.stateful()
        pref = store / 'home/Library/Preferences/com.weiwei.shiyin.macheck.plist'
        pref.parent.mkdir(parents=True, exist_ok=True); pref.write_text('x')
        put('com.weiwei.shiyin.macheck', {'settingsPage': 'recording'})
        put('com.weiwei.shiyin', {'llmProvider': 'claude'})
        app = store / 'debug-test/Meeting Assistant.app'
        app.mkdir(parents=True)
        code, msg = sh(f'cleanup_test_domain com.weiwei.shiyin.macheck "{app}"', **extra)
        return code, msg, store, domain, pref, calls

    def test_cleanup_ok_postconditions(self):
        code, msg, store, domain, pref, calls = self.cleanup_case()
        self.assertEqual(code, 0, msg)
        self.assertIsNone(domain('com.weiwei.shiyin.macheck'))
        self.assertFalse(pref.exists())
        self.assertEqual(domain('com.weiwei.shiyin'), {'llmProvider': 'claude'})

    def test_cleanup_rm_failure_fails(self):
        code, msg, store, domain, pref, calls = self.cleanup_case(STUB_RM_FAIL='com.weiwei.shiyin.macheck.plist')
        self.assertEqual(code, 1, msg)
        self.assertTrue(pref.exists())
        self.assertIn('還在', msg)

    def test_cleanup_defaults_delete_failure_fails(self):
        code, msg, store, domain, pref, calls = self.cleanup_case(STUB_DELETE_EXIT='23')
        self.assertEqual(code, 1, msg)
        self.assertIsNotNone(domain('com.weiwei.shiyin.macheck'), '假的刪除失敗：網域還在')
        self.assertIn('defaults delete', msg)

    def test_cleanup_lsregister_failure_fails(self):
        code, msg, *_ = self.cleanup_case(STUB_LSREG_EXIT='5')
        self.assertEqual(code, 1, msg)
        self.assertIn('lsregister', msg)

    def test_cleanup_unreadable_domain_is_not_absent(self):
        """defaults read 回的不是「不存在」：不能當成清乾淨"""
        code, msg, *_ = self.cleanup_case(STUB_READ_ERROR='1')
        self.assertEqual(code, 1, msg)
        self.assertIn('讀不了網域', msg)

    # REVIEW-3a4 P2-7：只有「完全等於」支援的格式才算不存在
    NEAR_MISSES = (
        "cfprefsd: Domain '{d}' not found in cache; Operation not permitted",   # 審查的例子
        "Error: Domain '{d}' not found.\ncfprefsd: connection interrupted",       # 正常訊息後面再接一行錯誤
        "cfprefsd: warming up\nError: Domain '{d}' not found.",                   # 前面多一行
        "Error: Domain '{d}' not found. ",                                         # 多一個空白
        " Error: Domain '{d}' not found.",
        "Error: Domain '{d}' not found",                                           # 少句點
        "Error: Domain 'com.weiwei.shiyin' not found.",                            # 別的網域（正式的）
        "Error: Domain '{d}.other' not found.",
        "Domain {d} does not exist (cached)",
        "",
    )

    def test_domain_absent_message(self):
        d = 'com.weiwei.shiyin.macheck'
        for msg, want in ((f"Error: Domain '{d}' not found.", 0), (f'Domain {d} does not exist', 0)):
            self.assertEqual(self.call('domain_absent_message', d, msg)[0], want, msg)
        for msg in self.NEAR_MISSES + ('cfprefsd: connection interrupted',):
            code, out = self.call('domain_absent_message', d, msg.format(d=d))
            self.assertEqual(code, 1, f'{msg!r} 不能當成不存在：{out}')
        self.assertEqual(self.call('domain_absent_message', '', "Error: Domain '' not found.")[0], 1, '空的網域名稱')

    def test_domain_state_strict(self):
        """domain_state：exit 非 0、stdout 空、stderr 完全等於才是 absent；其他都 return 1"""
        store, sh, domain, put, calls = self.stateful()
        d = 'com.weiwei.shiyin.macheck'
        exact = f"Error: Domain '{d}' not found.\n"
        code, out = sh(f'domain_state {d}', STUB_READ_STDERR=exact)
        self.assertEqual((code, out.strip()), (0, 'absent'))
        code, out = sh(f'domain_state {d}', STUB_READ_STDERR=exact, STUB_READ_STDOUT='{ a = b; }\n')
        self.assertEqual(code, 1, f'stdout 不是空的：{out}')
        for msg in self.NEAR_MISSES:
            code, out = sh(f'domain_state {d}', STUB_READ_STDERR=msg.format(d=d) + '\n')
            self.assertEqual(code, 1, f'{msg!r}：{out}')
            self.assertNotIn('absent', out.split('\n')[0])

    def test_cleanup_and_snapshot_reject_near_miss(self):
        """cleanup_test_domain、defaults_snapshot 共用同一個判斷：近似訊息都失敗"""
        d = 'com.weiwei.shiyin.macheck'
        for msg in self.NEAR_MISSES:
            code, out, *_ = self.cleanup_case(STUB_READ_STDERR=msg.format(d=d) + '\n')
            self.assertEqual(code, 1, f'cleanup {msg!r}：{out}')
        store, sh, domain, put, calls = self.stateful()
        for msg in self.NEAR_MISSES:
            if msg.format(d='com.weiwei.shiyin') == "Error: Domain 'com.weiwei.shiyin' not found.":
                continue   # 「別的網域」那一條用的正好是正式網域的名字：對正式網域的快照來說是完全相符
            code, out = sh(f'defaults_snapshot "{store}/s.plist"', STUB_EXPORT_EXIT='1', STUB_READ_DOMAIN='com.weiwei.shiyin',
                           STUB_READ_STDERR=msg.format(d='com.weiwei.shiyin') + '\n')
            self.assertEqual(code, 1, f'snapshot {msg!r}：{out}')
        code, out = sh(f'defaults_snapshot "{store}/s.plist"', STUB_EXPORT_EXIT='1', STUB_READ_DOMAIN='com.weiwei.shiyin',
                       STUB_READ_STDERR="Error: Domain 'com.weiwei.shiyin' not found.\n")
        self.assertEqual(code, 0, out)
        self.assertEqual((store / 's.plist').read_text(), 'MA-CHECK: domain absent\n')

    # ---------- REVIEW-3a4 P2-8：git archive | tar 兩邊的 exit ----------
    def test_extract_tag(self):
        work = Path(tempfile.mkdtemp(dir=self.tmp))
        sbin = work / 'bin'; sbin.mkdir()
        (sbin / 'git').write_text('#!/bin/bash\necho payload; exit "${STUB_GIT_EXIT:-0}"\n')
        (sbin / 'tar').write_text('#!/bin/bash\ncat >/dev/null; exit "${STUB_TAR_EXIT:-0}"\n')
        for f in ('git', 'tar'): (sbin / f).chmod(0o755)
        for git, tar, want in (('0', '0', 0), ('128', '0', 1), ('0', '2', 1), ('128', '2', 1)):
            p = subprocess.run(['/bin/bash', '-c', f'set -u; . "{LIB}"; extract_tag /repo v5.0.1 "{work}"'], capture_output=True, text=True,
                               env={'PATH': f'{sbin}:/usr/bin:/bin', 'HOME': str(self.tmp), 'STUB_GIT_EXIT': git, 'STUB_TAR_EXIT': tar})
            self.assertEqual(p.returncode, want, f'git {git}、tar {tar}：{p.stdout}{p.stderr}')
            self.assertNotIn('unbound variable', p.stderr)

    # ---------- P2-5：處理程式的 helper、開始時的快照是必要條件 ----------
    def handlers_case(self, mode):
        work = Path(tempfile.mkdtemp(dir=self.tmp))
        e = {'PATH': f'{self.bin}:/usr/bin:/bin', 'HOME': str(self.tmp), 'STUB_HELPER': mode}
        p = subprocess.run(['/bin/bash', '-c', f'. "{LIB}"; prepare_handlers "$1" "$2" "$3"', 'x',
                            work / 'handlers', work / 'before.txt', work / 'build.log'], capture_output=True, text=True, env=e)
        return p.returncode, p.stdout + p.stderr

    def test_prepare_handlers(self):
        for mode, want in (('fail-compile', 1), ('fail-run', 1), ('incomplete', 1), ('ok', 0)):
            code, msg = self.handlers_case(mode)
            self.assertEqual(code, want, f'{mode}：{msg}')

    def test_debug_apps_ps_failure(self):
        bad = Path(tempfile.mkdtemp(dir=self.tmp))
        (bad / 'ps').write_text('#!/bin/bash\nexit 1\n'); (bad / 'ps').chmod(0o755)
        p = subprocess.run(['/bin/bash', '-c', f'. "{LIB}"; debug_apps'], capture_output=True, text=True,
                           env={'PATH': f'{bad}:/usr/bin:/bin', 'HOME': str(self.tmp)})
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)

    def test_isolate_debug_app(self):
        src = self.tmp / 'iso-src/Meeting Assistant.app'
        (src / 'Contents/MacOS').mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / 'Resources/Info.plist', src / 'Contents/Info.plist')
        shutil.copy('/usr/bin/true', src / 'Contents/MacOS/Shiyin')
        e = {'PATH': '/usr/bin:/bin', 'HOME': str(self.tmp)}
        p = subprocess.run(['/bin/bash', '-c', f'. "{LIB}"; isolate_debug_app "$1" "$2"', 'x', src, self.tmp / 'iso out'],
                           capture_output=True, text=True, env=e)
        self.assertEqual(p.returncode, 0, p.stderr)
        app = Path(p.stdout.strip())
        info = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
        self.assertEqual(info['CFBundleIdentifier'], 'com.weiwei.shiyin.macheck')
        for key in ('CFBundleURLTypes', 'CFBundleDocumentTypes', 'UTExportedTypeDeclarations'):
            self.assertNotIn(key, info)
        self.assertEqual(plistlib.loads((src / 'Contents/Info.plist').read_bytes())['CFBundleIdentifier'], 'com.weiwei.shiyin',
                         '原本那一份（#3、#4 檢查的）不能動')
        self.assertEqual(subprocess.run(['codesign', '--verify', '--strict', app]).returncode, 0)
        p = subprocess.run(['/bin/bash', '-c', f'. "{LIB}"; isolate_debug_app "$1" "$2" com.weiwei.shiyin', 'x', src, self.tmp / 'iso2'],
                           capture_output=True, text=True, env=e)
        self.assertEqual(p.returncode, 1, '測試 id 給成正式的要拒絕')

    # ---------- stop_debug 的 pid 核對 ----------
    def test_owned_pid(self):
        app = '/x/check/run 1/debug/Meeting Assistant.app'
        exe = f'{app}/Contents/MacOS/Shiyin'
        self.assertEqual(self.call('owned_pid', 123, app, STUB_PS_COMM=exe)[0], 0)
        self.assertEqual(self.call('owned_pid', 123, app, STUB_PS_COMM='/usr/bin/vim')[0], 1)
        self.assertEqual(self.call('owned_pid', 123, app, STUB_PS_COMM='/Users/x/Desktop/Shiyin.app/Contents/MacOS/Shiyin')[0], 1)
        self.assertEqual(self.call('owned_pid', 123, app, STUB_PS_COMM='')[0], 1)


class CheckScript(unittest.TestCase):
    """check.sh 本身：--only 不對就 exit 2，在開始前（不建置、不讀設定）"""

    def run_check(self, *args):
        with tempfile.TemporaryDirectory() as out:
            p = subprocess.run(['/bin/bash', str(ROOT / 'scripts/fork/check.sh'), *args, '--out', out],
                               capture_output=True, text=True, timeout=60)
        return p.returncode, p.stdout + p.stderr

    def test_crashed_debug_app_fails_the_item(self):
        """DEBUG 版自己不見了（fork design §F30.4）：腳本回報通過也要 FAIL、說明寫意外結束或無法確認身分；還在的照舊；叫它結束時才發現也一樣"""
        import re
        text = (ROOT / 'scripts/fork/check.sh').read_text()
        parts = [re.search(rf'^{name}\(\) \{{.*?^\}}$', text, re.M | re.S).group(0) for name in ('item', 'stop_debug')]
        for body, alive, status, note in (('return 0', 1, 'PASS', ''), ('return 0', 0, 'FAIL', 'DEBUG 版意外結束或無法確認身分（pid 123）'),
                                          ('stop_debug || { NOTE="結束不了"; return 1; }', 0, 'FAIL', 'DEBUG 版意外結束或無法確認身分（pid 123）；結束不了')):
            with tempfile.TemporaryDirectory() as out:
                script = '\n'.join(['set -u', f'OUT="{out}"; mkdir -p "$OUT/logs"; ROWS=(); DBG_PID=123; TEST_APP=/x.app; CRASHED=""',
                                    'want() { :; }', f'owned_pid() {{ [ {alive} = 1 ]; }}', 'kill() { echo "不該送訊號"; exit 9; }', *parts,
                                    f'fake() {{ {body}; }}', 'item 5 名稱 fake >/dev/null; echo "${ROWS[0]}"; echo "pid=$DBG_PID"'])
                p = subprocess.run(['/bin/bash', '-c', script], capture_output=True, text=True, timeout=20)
            row, pid = p.stdout.strip().splitlines()
            self.assertEqual((row.split('|')[2], row.split('|')[5]), (status, note), p.stdout + p.stderr)
            self.assertEqual(pid, 'pid=123' if alive else 'pid=', '不在了的 pid 要清掉，下一項不再算一次')

    def test_unknown_only_exits_2(self):
        for value in ('999', '', '3,999', 'W'):   # W（上游監看）2026-12-22 拿掉（DF35）
            code, msg = self.run_check('--quick', '--only', value)
            self.assertEqual(code, 2, f'--only {value!r}：{msg}')
            self.assertNotIn('回歸檢查（', msg, '參數錯時不能開始跑')

    def test_unknown_option_exits_2(self):
        code, _ = self.run_check('--bogus')
        self.assertEqual(code, 2)

    def test_missing_option_value_exits_2(self):
        for args in (['--only'], ['--quick', '--base-app'], ['--quick', '--out']):
            p = subprocess.run(['/bin/bash', str(ROOT / 'scripts/fork/check.sh'), *args], capture_output=True, text=True, timeout=60)
            self.assertEqual(p.returncode, 2, f'{args}：{p.stdout}{p.stderr}')
            self.assertNotIn('unbound variable', p.stderr)

    def test_single_debug_item_with_failed_build(self):
        """P3-2、P2-5：--only 5、5,12、--quick --only 5 要能跑完；建置失敗 → 5 FAIL、12 FAIL（缺處理程式快照）、C PASS、exit 1。
        假的 swift（建置失敗）、有狀態的假 defaults、HOME 在暫存資料夾：不建 app、不開 DEBUG 版、不碰真的設定"""
        tmp = Path(tempfile.mkdtemp(prefix='check-cli '))
        try:
            sbin, store = tmp / 'bin', tmp / 'store'
            sbin.mkdir(); store.mkdir()
            (sbin / 'swift').write_text('#!/bin/bash\necho "error: forced build failure" >&2; exit 1\n'); (sbin / 'swift').chmod(0o755)
            (sbin / 'defaults').write_text(STUBS['sdefaults']); (sbin / 'defaults').chmod(0o755)
            (store / 'com.weiwei.shiyin.json').write_text(json.dumps({'llmProvider': 'claude'}))
            env = {'PATH': f'{sbin}:/usr/bin:/bin', 'HOME': str(tmp / 'home'), 'STUB_STORE': str(store), 'STUB_LOG': str(tmp / 'calls.log'),
                   'TMPDIR': str(tmp)}
            for args in (['--only', '5'], ['--only', '5,12'], ['--quick', '--only', '5']):
                out = tmp / ('out-' + '-'.join(a.strip('-') for a in args))
                p = subprocess.run(['/bin/bash', str(ROOT / 'scripts/fork/check.sh'), *args, '--out', str(out)],
                                   capture_output=True, text=True, timeout=120, env=env)
                msg = p.stdout + p.stderr
                self.assertNotIn('unbound variable', msg, f'{args}')
                self.assertEqual(p.returncode, 1, f'{args}：{msg}')
                summary = (out / 'summary.md').read_text()
                self.assertRegex(summary, r'\| 5 \| .* \| FAIL \|.*建置失敗', f'{args}')
                self.assertRegex(summary, r'\| C \| .* \| PASS \|', f'{args}')
                if '12' in ','.join(args):
                    self.assertRegex(summary, r'\| 12 \| .* \| FAIL \|.*處理程式快照', f'{args}')
            calls = (tmp / 'calls.log').read_text() if (tmp / 'calls.log').exists() else ''
            self.assertNotIn('"write", "com.weiwei.shiyin"', calls)
            self.assertNotIn('"delete", "com.weiwei.shiyin"]', calls)
            # REVIEW-3a4 P2-7：測試網域的 defaults read 回近似的訊息 → 開始前清不掉、收尾 C FAIL、exit 1
            d = 'com.weiwei.shiyin.macheck'
            for msg in ("cfprefsd: Domain '{d}' not found in cache; Operation not permitted",
                        "Error: Domain '{d}' not found.\ncfprefsd: connection interrupted"):
                out = tmp / f'out-near-{len(msg)}'
                p = subprocess.run(['/bin/bash', str(ROOT / 'scripts/fork/check.sh'), '--only', '5', '--out', str(out)],
                                   capture_output=True, text=True, timeout=120, env={**env, 'STUB_READ_STDERR': msg.format(d=d) + '\n'})
                summary = (out / 'summary.md').read_text()
                self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
                self.assertRegex(summary, r'\| 5 \| .* \| FAIL \|.*測試網域清不掉', msg)
                self.assertRegex(summary, r'\| C \| .* \| FAIL \|', msg)
        finally:
            shutil.rmtree(tmp)



class CacheLocation(unittest.TestCase):
    """REVIEW-3a5 P2-9：MA_CHECK_CACHE（和預設快取被換成符號連結）指到受保護或別人的資料夾 → exit 2、什麼都不建不刪。
    合成的 HOME（假的正式 app、正式資料夾）、假的 defaults；不碰真的 app 和設定"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='check-cache '))
        self.home = self.tmp / 'home'
        self.app = self.home / 'Library/Caches/ShiyinBuild/app/Meeting Assistant.app'
        for d in (self.app / 'Contents', self.app / 'base', self.home / 'Library/Application Support/Shiyin/base'):
            d.mkdir(parents=True)
            (d / 'sentinel.txt').write_text('keep me')
        (self.app / 'sentinel.txt').write_text('keep me')
        sbin, store = self.tmp / 'bin', self.tmp / 'store'
        sbin.mkdir(); store.mkdir()
        (sbin / 'defaults').write_text(STUBS['sdefaults']); (sbin / 'defaults').chmod(0o755)
        (store / 'com.weiwei.shiyin.json').write_text(json.dumps({'llmProvider': 'claude'}))
        self.env = {'PATH': f'{sbin}:/usr/bin:/bin', 'HOME': str(self.home), 'STUB_STORE': str(store),
                    'STUB_LOG': str(self.tmp / 'calls.log'), 'TMPDIR': str(self.tmp), 'PYTHONDONTWRITEBYTECODE': '1'}

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def snapshot(self):
        # 不算：這次的輸出資料夾、假 defaults 的呼叫紀錄、Xcode 的 python 放在 HOME 的位元組碼快取
        skip = ('out-', 'calls.log', 'com.apple.python')
        return sorted(str(p.relative_to(self.tmp)) for p in self.tmp.rglob('*') if not any(k in str(p) for k in skip))

    def run_check(self, cache, *extra):
        env = dict(self.env)
        if cache is not None:
            env['MA_CHECK_CACHE'] = str(cache)
        out = Path(tempfile.mkdtemp(prefix='out-', dir=self.tmp))
        p = subprocess.run(['/bin/bash', str(ROOT / 'scripts/fork/check.sh'), '--quick', '--only', '12', *extra, '--out', str(out)],
                           capture_output=True, text=True, timeout=120, env=env)
        return p.returncode, p.stdout + p.stderr

    def assert_refused(self, cache, *extra, label=''):
        before = self.snapshot()
        code, msg = self.run_check(cache, *extra)
        self.assertEqual(code, 2, f'{label}：{msg}')
        self.assertIn('快取位置不能用', msg, label)
        self.assertNotIn('回歸檢查（', msg, f'{label}：不能開始跑')
        self.assertEqual(self.snapshot(), before, f'{label}：不能建立或刪除任何東西')
        for f in (self.app / 'sentinel.txt', self.app / 'base/sentinel.txt', self.app / 'Contents/sentinel.txt'):
            self.assertTrue(f.exists(), f'{label}：{f} 要留著')

    def test_refuse_fake_formal_app(self):
        self.assert_refused(self.app, '--clean-cache', label='直接指向正式 app')

    def test_refuse_symlink_alias(self):
        alias = self.tmp / 'alias'
        alias.symlink_to(self.app)
        self.assert_refused(alias, '--clean-cache', label='符號連結別名')

    def test_refuse_existing_foreign_dir(self):
        other = self.tmp / 'not-a-cache'
        (other / 'base').mkdir(parents=True)
        (other / 'sentinel.txt').write_text('keep me'); (other / 'base/sentinel.txt').write_text('keep me')
        self.assert_refused(other, '--clean-cache', label='非快取的既有資料夾')
        self.assertTrue((other / 'base/sentinel.txt').exists())

    def test_refuse_home_repo_parents_and_protected(self):
        self.assert_refused(self.home, label='$HOME')
        self.assert_refused(ROOT, label='repo')
        self.assert_refused(ROOT / 'scripts/fork-cache', label='repo 底下')
        self.assert_refused(self.home / 'Library/Caches/ShiyinBuild', label='正式 app 的上層')
        self.assert_refused(self.home / 'Library/Application Support/Shiyin', '--clean-cache', label='正式資料夾')
        self.assert_refused(self.home / 'Library/Application Support/Shiyin/cache', label='正式資料夾底下')
        self.assert_refused(Path('/'), label='/')
        self.assert_refused(self.home.parent, label='$HOME 的上層')
        self.assert_refused('relative-cache', label='相對路徑')
        f = self.tmp / 'a-file'
        f.write_text('x')
        self.assert_refused(f, label='不是資料夾')

    def test_refuse_shiyin_home(self):
        sh = self.tmp / 'demo-home'
        (sh / 'base').mkdir(parents=True)
        self.env['SHIYIN_HOME'] = str(sh)
        self.assert_refused(sh / 'cache', label='SHIYIN_HOME 底下')

    def test_refuse_default_symlinked_to_app(self):
        default = self.home / 'Library/Caches/ShiyinBuild/check'
        default.symlink_to(self.app)
        self.assert_refused(None, '--clean-cache', label='預設快取被換成指到正式 app 的符號連結')

    def test_accept_new_empty_and_marked(self):
        new = self.tmp / 'new-cache'
        code, msg = self.run_check(new)
        self.assertEqual(code, 0, msg)
        self.assertTrue((new / '.ma-check-cache').is_file(), '新建的快取要有標記')
        empty = self.tmp / 'empty-cache'
        empty.mkdir()
        code, msg = self.run_check(empty)
        self.assertEqual(code, 0, msg)
        self.assertTrue((empty / '.ma-check-cache').is_file())
        # 有標記的：--clean-cache 只刪 scratch、scratch-base、scratch-f28-old、base、diarizer-models，別的留著
        marked = self.tmp / 'marked-cache'
        for d in ('base/v1', 'scratch', 'scratch-base', 'scratch-f28-old', 'diarizer-models', 'other'):
            (marked / d).mkdir(parents=True)
        (marked / '.ma-check-cache').write_text('')
        (marked / 'other/keep.txt').write_text('keep')
        code, msg = self.run_check(marked, '--clean-cache')
        self.assertEqual(code, 0, msg)
        for d in ('base', 'scratch', 'scratch-base', 'scratch-f28-old', 'diarizer-models'):
            self.assertFalse((marked / d).exists(), d)
        self.assertTrue((marked / 'other/keep.txt').exists())
        self.assertTrue((marked / '.ma-check-cache').exists())

    def test_default_still_works(self):
        code, msg = self.run_check(None)
        self.assertEqual(code, 0, msg)
        self.assertTrue((self.home / 'Library/Caches/ShiyinBuild/check').is_dir())

class ForkCheckWorkflow(unittest.TestCase):
    """.github/workflows/fork-check.yml 的靜態檢查（fork design §F0.6；推送前，這台電腦跑不了 Actions）"""

    def setUp(self):
        import re
        self.re = re
        self.text = (ROOT / '.github/workflows/fork-check.yml').read_text(encoding='utf-8')
        self.body = '\n'.join(l.split(' #')[0] if not l.lstrip().startswith('#') else '' for l in self.text.splitlines())
        parts = re.split(r'(?m)^      - name: ', self.text)
        self.steps = {st.split('\n', 1)[0]: st for st in parts[1:]}

    def test_triggers(self):
        self.assertRegex(self.text, r'(?m)^on:\n  push:\n    branches: \[main\]\n  pull_request:\n  workflow_dispatch:\n')
        self.assertNotIn('pull_request_target', self.text, 'pull_request_target 會拿到寫入權限')
        self.assertNotIn('schedule:', self.text)

    def test_permissions_read_only(self):
        self.assertRegex(self.text, r'(?m)^permissions:\n  contents: read\n\n')
        self.assertEqual(self.text.count('permissions:'), 1, '工作層級不能另外加權限')

    def test_no_secret_no_write(self):
        for bad in (r'secrets\.', r'GITHUB_TOKEN', r'github\.token', r'\bwrite\b', r'\bgh\s+(issue|pr|api|release)',
                    r'git\s+push', r'github-script', r'continue-on-error', r'\|\|\s*true', r'GH_TOKEN'):
            self.assertIsNone(self.re.search(bad, self.body), bad)
        self.assertIn('persist-credentials: false', self.body)

    def test_actions_pinned_to_sha(self):
        uses = self.re.findall(r'uses:\s*([^\s#]+)', self.text)
        self.assertGreaterEqual(len(uses), 2)
        for u in uses:
            self.assertRegex(u, r'^[\w.-]+/[\w./-]+@[0-9a-f]{40}$', u)

    def test_runner_concurrency_timeout(self):
        self.assertRegex(self.text, r'(?m)^    runs-on: macos-26$')
        m = self.re.search(r'(?m)^    timeout-minutes: (\d+)$', self.text)
        self.assertTrue(m and 10 <= int(m.group(1)) <= 60, 'timeout 要合理')
        self.assertRegex(self.text, r'(?m)^concurrency:\n  group: fork-check-\$\{\{ github\.ref \}\}\n  cancel-in-progress: true\n')

    def test_runs_quick_without_swallowing_failure(self):
        run = self.steps['check.sh --quick']
        self.assertRegex(run, r'(?m)^        run: scripts/fork/check\.sh --quick --out "\$RUNNER_TEMP/fork-check"$')
        self.assertNotIn('--only', run, '全部的 quick 項目在 runner 上都跑得了（fork design §F0.6）')
        self.assertNotIn('if:', run)

    TAG_STEP = '上游的基準（I1 用；從 checkout 的歷史建 refs/upstream-tags/，不連上游、不碰 refs/tags）'
    GOOD_SHA = 'c7b8874dca85b059469521b73a4b00461a676ae5'

    def test_upstream_tag_namespace(self):
        step = self.steps[self.TAG_STEP]
        self.assertIn("['upstream']['base']['tag']", step, 'tag 從 manifest 讀')
        self.assertIn("['upstream']['base']['sha']", step, 'SHA 從 manifest 讀')
        self.assertIn('git update-ref "refs/upstream-tags/${tag}" "$sha"', step)
        self.assertIn('git merge-base --is-ancestor "$sha" HEAD', step)

    def test_no_upstream_network(self):
        """FIX-ARCH2（REV-ARCH2 P2-1）：上游的同名 tag 改指到別的 commit，workflow 不能再連上游"""
        for bad in (r'juinwei7', r'git\s+fetch', r'git\s+ls-remote', r'git\s+clone', r'git\s+remote', r'https?://(?!github\.com/EdenQ)'):
            self.assertIsNone(self.re.search(bad, self.body), bad)

    def tag_script(self):
        """workflow 裡基準那一步實際的 shell（`run: |` 底下的每一行，去掉縮排）"""
        lines = self.steps[self.TAG_STEP].split('\n')
        start = next(i for i, l in enumerate(lines) if l.strip() == 'run: |') + 1
        body = []
        for l in lines[start:]:
            if l.strip() and not l.startswith(' ' * 10):
                break
            body.append(l[10:])
        return '\n'.join(body).strip() + '\n'

    def run_tag_step(self, tag, sha=GOOD_SHA, has_tag=True, work=None, fake_git=True):
        """manifest 只有 upstream.base 的 tag、sha，跑那一步；fake_git 時用假的 git（只記下參數、一律成功），
        否則在 work（真的 git repo）裡用真的 git。回傳 (exit, 假 git 的呼叫, 輸出, 多出的檔)"""
        with tempfile.TemporaryDirectory() as tmp:
            if work is None:
                work = Path(tmp) / 'repo'; work.mkdir()
            (work / 'docs/fork').mkdir(parents=True, exist_ok=True)
            base = {'tag': tag, 'sha': sha} if has_tag else {}
            (work / 'docs/fork/manifest.json').write_text(json.dumps({'upstream': {'base': base}}))
            script = Path(tmp) / 'step.sh'; script.write_text(self.tag_script())
            bindir = Path(tmp) / 'bin'; bindir.mkdir()
            log = Path(tmp) / 'git-calls.jsonl'
            path = '/usr/bin:/bin'
            if fake_git:
                git = bindir / 'git'
                git.write_text('#!/usr/bin/python3\nimport json, os, sys\n'
                               'open(os.environ["FAKE_GIT_LOG"], "a").write(json.dumps(sys.argv[1:]) + "\\n")\n')
                git.chmod(0o755)
                path = f'{bindir}:{path}'
            before = set(os.listdir(work))
            # GitHub 的 run 用 bash --noprofile --norc -eo pipefail {0}
            p = subprocess.run(['/bin/bash', '--noprofile', '--norc', '-eo', 'pipefail', str(script)], cwd=work,
                               env={'PATH': path, 'HOME': tmp, 'FAKE_GIT_LOG': str(log),
                                    'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null'},
                               capture_output=True, text=True, timeout=30)
            calls = [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
            extra = set(os.listdir(work)) - before
            return p.returncode, calls, p.stdout + p.stderr, extra

    def test_tag_step_accepts_version_tag(self):
        code, calls, out, _ = self.run_tag_step('v5.0.0')
        self.assertEqual(code, 0, out)
        self.assertEqual(calls, [['cat-file', '-e', f'{self.GOOD_SHA}^{{commit}}'],
                                 ['merge-base', '--is-ancestor', self.GOOD_SHA, 'HEAD'],
                                 ['update-ref', 'refs/upstream-tags/v5.0.0', self.GOOD_SHA],
                                 ['rev-parse', '--verify', 'refs/upstream-tags/v5.0.0^{commit}']])

    def test_tag_step_rejects_bad_manifest(self):
        """REVIEW-CA P3-4：惡意或型別不對的 tag、不是完整 SHA 的 sha 要在呼叫 git 之前被拒絕"""
        bad = ['v5.0.0:refs/heads/main', '../tags/main', 'v5.0.0/../../heads/main',
               'v5.0.0\n+refs/tags/*:refs/tags/*', 'v5.0.0; touch sentinel', '$(touch sentinel)', '`touch sentinel`',
               'v5.0.0 --upload-pack=touch', '', None, 5, ['v5.0.0'], {'v': 1}]
        bad_sha = ['c7b8874d', self.GOOD_SHA.upper(), self.GOOD_SHA + '^{}', self.GOOD_SHA + '\nHEAD', '', None,
                   '$(touch sentinel)', 'HEAD', 'refs/heads/main', 5]
        cases = [(t, self.GOOD_SHA) for t in bad] + [('v5.0.0', s) for s in bad_sha]
        for tag, sha in cases:
            with self.subTest(tag=tag, sha=sha):
                code, calls, out, extra = self.run_tag_step(tag, sha)
                self.assertNotEqual(code, 0, out)
                self.assertEqual(calls, [], f'git 不能被呼叫：{calls}')
                self.assertEqual(extra, set(), f'不能多出檔案：{extra}')
        code, calls, out, _ = self.run_tag_step(None, has_tag=False)   # 沒有這個鍵
        self.assertNotEqual(code, 0, out)
        self.assertEqual(calls, [])

    def real_repo(self, tmp):
        """真的 git repo：base（基準）→ head；另一條分支 side 不是 head 的祖先；有一個 fork 自己的 tag"""
        work = Path(tmp) / 'work'; work.mkdir()
        env = {**os.environ, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
               'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@example.invalid',
               'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@example.invalid'}
        def g(*a):
            return subprocess.run(['git', *a], cwd=work, env=env, check=True, capture_output=True, text=True).stdout.strip()
        g('init', '-q', '-b', 'main')
        g('commit', '-q', '--allow-empty', '-m', 'base'); base = g('rev-parse', 'HEAD')
        g('checkout', '-q', '-b', 'side'); g('commit', '-q', '--allow-empty', '-m', 'side'); side = g('rev-parse', 'HEAD')
        g('checkout', '-q', 'main'); g('commit', '-q', '--allow-empty', '-m', 'head')
        g('tag', 'v5.5.4')
        return work, g, base, side

    def test_tag_step_real_git(self):
        """FIX-ARCH2：真的 git 跑那一步。基準是 HEAD 的祖先才建 ref；缺少、不是祖先都要失敗、不建 ref；refs/tags 不變"""
        for kind in ('ok', 'missing', 'not-ancestor'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                work, g, base, side = self.real_repo(tmp)
                sha = {'ok': base, 'missing': '0' * 40, 'not-ancestor': side}[kind]
                tags_before = g('for-each-ref', 'refs/tags')
                code, _, out, _ = self.run_tag_step('v5.5.0', sha, work=work, fake_git=False)
                refs = g('for-each-ref', '--format=%(objectname) %(refname)', 'refs/upstream-tags')
                self.assertEqual(g('for-each-ref', 'refs/tags'), tags_before, 'refs/tags 不能動')
                if kind == 'ok':
                    self.assertEqual(code, 0, out)
                    self.assertEqual(refs, f'{base} refs/upstream-tags/v5.5.0')
                else:
                    self.assertNotEqual(code, 0, out)
                    self.assertIn('::error::', out)
                    self.assertEqual(refs, '', '失敗時不能建 ref')

    def test_failure_diagnostics(self):
        """L 失敗時重編一次、印出錯誤（fork design §F0.6；2026-11-23 第一次推送 L 失敗但 log 沒有診斷）"""
        name = '編譯診斷（失敗時）'
        self.assertIn(name, self.steps)
        step = self.steps[name]
        self.assertRegex(step, r'(?m)^        if: failure\(\)$', '只在失敗時跑')
        order = list(self.steps)
        self.assertLess(order.index('check.sh --quick'), order.index(name))
        self.assertLess(order.index(name), order.index('Upload summary and logs'))
        for flag in ('swift build -c debug --arch arm64 --disable-keychain', '--scratch-path "$HOME/Library/Caches/ShiyinBuild-l10n"',
                     '--target Shiyin', '-emit-localized-strings', '-emit-localized-strings-path'):
            self.assertIn(flag, step, f'要跟 l10n.py 同一條指令：{flag}')
        self.assertIn("grep -n 'error:'", step)
        self.assertIn('tail -n 300', step)
        self.assertNotIn('GITHUB_STEP_SUMMARY', step, '診斷不寫進 job summary')
        self.assertIn('swift-build.log', self.steps['Upload summary and logs'])
        l10n = (ROOT / 'scripts/dev/l10n.py').read_text(encoding='utf-8')
        self.assertIn('"--target", "Shiyin", "-Xswiftc", "-emit-localized-strings"', l10n, 'l10n.py 的指令變了：workflow 的診斷要跟著改')

    def test_artifact_and_summary(self):
        up = self.steps['Upload summary and logs']
        self.assertIn('if: always()', up)
        self.assertIn('retention-days: 14', up)
        self.assertIn('fork-check/summary.md', up)
        self.assertIn('fork-check/logs/', up)
        js = self.steps['Job summary']
        self.assertIn('if: always()', js)
        self.assertIn("grep '^|'", js, 'job summary 只放摘要的表格行')
        self.assertEqual(self.text.count('$GITHUB_STEP_SUMMARY'), 2)



class ReleaseWorkflow(unittest.TestCase):
    """.github/workflows/mac-release.yml：只有推 v* tag 才建立 Release，而且只建立草稿（fork design §F31.3 第 2 點）"""

    ENTRIES = {'手動、選 main': ('workflow_dispatch', 'refs/heads/main'), '手動、選 tag': ('workflow_dispatch', 'refs/tags/v5.5.5'), '推 tag': ('push', 'refs/tags/v5.5.5')}
    ALWAYS = {'檢查要發布的檔案', 'actions/upload-artifact'}
    TAG_ONLY = {'確認 tag 跟版本號一致', '更新內容（tag 的說明文字）', '建立草稿 Release', '發布到公開的 releases repo'}

    def setUp(self):
        self.text = (ROOT / '.github/workflows/mac-release.yml').read_text(encoding='utf-8')

    @staticmethod
    def steps_run(text, event, ref):
        """照每一步的 if: 算出會跑哪些。只認得這個檔用到的寫法，別的寫法直接出錯（要跟著改測試）"""
        import re
        ran = set()
        for step in re.split(r'(?m)^      - (?=name: |uses: )', text)[1:]:
            name = re.sub(r'^(name|uses): ', '', step.split('\n', 1)[0]).split('@')[0].split('   #')[0]
            uses = re.search(r'(?m)^(?:        )?uses: ([\w./-]+)@', step)
            cond = re.search(r'(?m)^        if: (.+?)(?:   #.*)?$', step)
            ok = True
            for part in cond.group(1).split(' && ') if cond else []:
                if m := re.fullmatch(r"github\.event_name == '(\w+)'", part):
                    ok &= event == m.group(1)
                elif m := re.fullmatch(r"startsWith\(github\.ref, '([^']+)'\)", part):
                    ok &= ref.startswith(m.group(1))
                elif part != "vars.SHIYIN_RELEASES_REPO != ''":   # 當成有設：兩條發布的路都要擋
                    raise AssertionError(f'{name} 的 if 有不認得的條件：{part}')
            if ok:
                ran |= {name} | ({uses.group(1)} if uses else set())
        return ran

    def test_triggers(self):
        self.assertRegex(self.text, r'(?m)^on:\n  push:\n    tags: \["v\*"\]\n  workflow_dispatch:\n\n')

    def test_only_tag_push_publishes(self):
        for title, (event, ref) in self.ENTRIES.items():
            with self.subTest(title):
                ran = self.steps_run(self.text, event, ref)
                self.assertLessEqual(self.ALWAYS, ran, '每一種都要檢查、產出 artifact')
                self.assertEqual(self.TAG_ONLY & ran, self.TAG_ONLY if event == 'push' else set())

    def test_every_publishing_step_is_known(self):
        """會建立 Release 的步驟都在 TAG_ONLY 裡，多加一個也會被看到"""
        import re
        found = {s.split('\n', 1)[0] for s in re.split(r'(?m)^      - name: ', self.text)[1:] if re.search(r'(?m)^(?!\s*#).*(gh release|create-release\.sh|gh api)', s)}
        self.assertEqual(found, {'建立草稿 Release', '發布到公開的 releases repo'})

    def test_old_condition_is_caught(self):
        """負對照：只看 ref 的舊條件，手動選 tag 會走到發布"""
        old = self.text.replace("github.event_name == 'push' && ", '')
        self.assertNotEqual(old, self.text)
        self.assertEqual(self.TAG_ONLY & self.steps_run(old, *self.ENTRIES['手動、選 tag']), self.TAG_ONLY)

    def test_only_drafts(self):
        script = (ROOT / 'scripts/fork/create-release.sh').read_text(encoding='utf-8')
        for name, text in (('mac-release.yml', self.text), ('create-release.sh', script)):
            commands = [c for c in text.replace('\\\n', ' ').splitlines() if 'gh release ' in c and not c.lstrip().startswith('#')]
            self.assertEqual(len(commands), 1, name)
            self.assertIn('gh release create ', commands[0])
            self.assertIn(' --draft ', commands[0], name)

    def test_one_run_per_tag(self):
        self.assertRegex(self.text, r'(?m)^concurrency:\n  group: mac-release-\$\{\{ github\.event_name \}\}-\$\{\{ github\.ref \}\}\n  cancel-in-progress: false\n')

    def test_old_tags_do_not_have_this_file(self):
        """5.5.4 以前的 tag 沒有 mac-release.yml，選了也跑不起來；都有會直接公開的 release.yml（所以不能沿用那個檔名）"""
        git = lambda *a: subprocess.run(['git', '-C', str(ROOT), *a], capture_output=True, text=True, check=True).stdout.split()
        old = [t for t in git('tag', '-l', 'v[45].*') if tuple(map(int, t[1:].split('.'))) <= (5, 5, 4)]
        if not old:
            self.skipTest('這份 clone 沒有舊 tag（CI 的 checkout）')
        for t in old:
            files = git('ls-tree', '--name-only', t, '.github/workflows/')
            self.assertNotIn('.github/workflows/mac-release.yml', files, t)
            self.assertIn('.github/workflows/release.yml', files, t)


class ReleaseDraft(unittest.TestCase):
    """scripts/fork/release-draft.py：假的 gh 照網址回 responses 資料夾裡的檔，沒有檔就失敗（AC-16）"""

    GH = '''#!/bin/bash
[ "$1" = api ] || exit 9
shift; [ "$1" != --paginate ] || shift
f="$FAKE/$(printf '%s' "$1" | sed 's/?.*//; s,/,_,g')"
[ -f "$f" ] || { echo 'HTTP 404' >&2; exit 1; }
cat "$f"
'''
    REPO, COMMIT, OBJECT = 'Example/NewRepo', 'c' * 40, 'a' * 40

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='release-draft-'))
        self.addCleanup(shutil.rmtree, self.tmp)
        (self.tmp / 'bin').mkdir()
        (self.tmp / 'bin/gh').write_text(self.GH)
        (self.tmp / 'bin/gh').chmod(0o755)
        (self.tmp / 'out').mkdir()
        assets = []
        for name in ('Shiyin-9.9.9.dmg', 'shiyin-update.json'):
            (self.tmp / 'out' / name).write_text(name)
            assets.append({'name': name, 'state': 'uploaded', 'digest': 'sha256:' + hashlib.sha256(name.encode()).hexdigest()})
        self.release = {'id': 7, 'tag_name': 'v9.9.9', 'draft': True, 'name': '會議助手 9.9.9', 'body': '說明\n第二行', 'assets': assets}
        self.answer('releases', self.release, {**self.release, 'id': 1, 'tag_name': 'v9.9.8', 'draft': False})
        self.answer('git/ref/tags/v9.9.9', {'type': 'tag', 'sha': self.OBJECT})
        self.answer(f'git/tags/{self.OBJECT}', {'type': 'commit', 'sha': self.COMMIT})

    def answer(self, path, *objects):
        (self.tmp / f'repos/{self.REPO}/{path}'.replace('/', '_')).write_text(''.join(json.dumps(o, ensure_ascii=False) + '\n' for o in objects))

    def tool(self, *a):
        p = subprocess.run([sys.executable, str(ROOT / 'scripts/fork/release-draft.py'), *map(str, a)], capture_output=True, text=True,
                           env={**os.environ, 'PATH': f'{self.tmp / "bin"}:/usr/bin:/bin', 'FAKE': str(self.tmp)})
        return p.returncode, p.stdout + p.stderr

    def record(self, commit=COMMIT):
        return self.tool('record', self.REPO, 'v9.9.9', commit, self.tmp / 'out', self.tmp / 'record.json')

    def verify(self, *a):
        return self.tool('verify', self.REPO, self.tmp / 'record.json', *a)

    def refused(self, result, why):
        self.assertEqual(result[0], 1, result[1])
        self.assertIn(why, result[1])
        self.assertNotIn('gh api -X PATCH', result[1])

    def test_record_then_verify(self):
        self.assertEqual(self.record()[0], 0)
        code, text = self.verify()
        self.assertEqual(code, 0, text)
        self.assertIn('gh api -X PATCH repos/Example/NewRepo/releases/7 -F draft=false -f make_latest=true\n', text)

    def test_lightweight_tag(self):
        self.answer('git/ref/tags/v9.9.9', {'type': 'commit', 'sha': self.COMMIT})
        self.assertEqual(self.record()[0], 0)

    def test_record_refuses(self):
        first, second = self.release['assets']
        cases = [('有 0 個 Release', {'tag_name': 'v9.9.7'}), ('已經公開了', {'draft': False}), ('跟驗過的不一樣', {'assets': [first]}),
                 ('跟驗過的不一樣', {'assets': [first, second, {**second, 'name': 'extra.txt'}]}), ('跟驗過的不一樣', {'assets': [first, {**second, 'digest': 'sha256:' + '0' * 64}]}),
                 ('沒有給 SHA-256', {'assets': [first, {**second, 'digest': None}]}), ('還沒傳完', {'assets': [first, {**second, 'state': 'starter'}]})]
        for why, change in cases:
            with self.subTest(why, change=change):
                (self.tmp / 'record.json').write_text('上一次的')
                self.answer('releases', {**self.release, **change})
                self.refused(self.record(), why)
                self.assertFalse((self.tmp / 'record.json').exists(), '失敗時不能留著上一次的記錄')

    def test_two_drafts(self):
        self.answer('releases', self.release, {**self.release, 'id': 8})
        self.refused(self.record(), '有 2 個 Release')

    def test_wrong_commit_or_folder(self):
        self.refused(self.record('d' * 40), '要是 dddd')
        (self.tmp / 'out/notes.txt').write_text('x')
        self.refused(self.record(), '要剛好是')
        self.assertEqual(self.record('abc')[0], 2)

    def test_verify_refuses_any_change(self):
        first, second = self.release['assets']
        self.assertEqual(self.record()[0], 0)
        for key, change in (('id', {'id': 8}), ('notes', {'body': '改過'}), ('title', {'name': 'x'}), ('files', {'assets': [first, {**second, 'digest': 'sha256:' + '0' * 64}]})):
            with self.subTest(key):
                self.answer('releases', {**self.release, **change})
                self.refused(self.verify(), f'{key} 記的是')
        self.answer('releases', self.release, {**self.release, 'id': 8})
        self.refused(self.verify(), '有 2 個 Release')
        self.answer('releases', self.release)
        self.answer(f'git/tags/{self.OBJECT}', {'type': 'commit', 'sha': 'd' * 40})
        self.refused(self.verify(), 'commit 記的是')
        (self.tmp / f'repos/{self.REPO}/git/ref/tags/v9.9.9'.replace('/', '_')).unlink()
        self.refused(self.verify(), '查不到')

    def test_cannot_list(self):
        self.assertEqual(self.record()[0], 0)
        (self.tmp / f'repos/{self.REPO}/releases'.replace('/', '_')).unlink()
        self.refused(self.verify(), '查不到')
        self.refused(self.record(), '查不到')
        self.refused(self.verify(), '讀不到記錄檔')

    def test_published(self):
        self.assertEqual(self.record()[0], 0)
        self.refused(self.verify('--published'), '還是草稿')
        self.answer('releases', {**self.release, 'draft': False})
        self.refused(self.verify(), '已經公開了')
        self.answer('releases/latest', {'id': 1, 'tag_name': 'v9.9.8'})
        self.refused(self.verify('--published'), 'latest 是 v9.9.8')
        self.answer('releases/latest', {'id': 7, 'tag_name': 'v9.9.9'})
        self.assertEqual(self.verify('--published')[0], 0)


class CreateRelease(unittest.TestCase):
    """scripts/fork/create-release.sh：真的 git（暫存的遠端）、假的 gh（只記參數）"""

    GH = '''#!/bin/bash
printf '%s\\n' "$*" >> "$FAKE/gh.log"
[ "$1" != api ] || { [ -z "${BAD_API:-}" ] || exit 1; printf '%s' "${EXISTING:-}"; }
'''

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='create-release-'))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.repo = self.tmp / 'repo'
        (self.tmp / 'bin').mkdir()
        (self.tmp / 'bin/gh').write_text(self.GH)
        (self.tmp / 'bin/gh').chmod(0o755)
        self.git('init', '-q', '--bare', self.tmp / 'remote.git', cwd=self.tmp)
        self.git('init', '-q', '-b', 'main', self.repo, cwd=self.tmp)
        self.git('remote', 'add', 'origin', self.tmp / 'remote.git')
        for n in '12':
            self.git('commit', '-q', '--allow-empty', '-m', n)
        self.git('tag', '-a', 'v9.9.9', '-m', '說明')
        self.git('push', '-q', 'origin', 'main', 'v9.9.9')
        (self.repo / 'out').mkdir()
        for f in ('Shiyin-9.9.9.dmg', 'shiyin-update.json'):
            (self.repo / 'out' / f).write_text('x')

    def git(self, *a, cwd=None):
        env = {'PATH': '/usr/bin:/bin', 'HOME': str(self.tmp), 'GIT_CONFIG_NOSYSTEM': '1', **{f'GIT_{w}_{k}': 'test' if k == 'NAME' else 't@example.invalid' for w in ('AUTHOR', 'COMMITTER') for k in ('NAME', 'EMAIL')}}
        return subprocess.run(['git', *map(str, a)], cwd=cwd or self.repo, env=env, check=True, capture_output=True, text=True).stdout.strip()

    def create(self, **env):
        p = subprocess.run([str(ROOT / 'scripts/fork/create-release.sh'), 'out'], cwd=self.repo, capture_output=True, text=True, env={
            'PATH': f'{self.tmp / "bin"}:/usr/bin:/bin', 'HOME': str(self.tmp), 'FAKE': str(self.tmp), 'GITHUB_REPOSITORY': 'Example/NewRepo', 'GITHUB_EVENT_NAME': 'push',
            'GITHUB_REF': 'refs/tags/v9.9.9', 'GITHUB_SHA': self.git('rev-parse', 'HEAD'), 'SHIYIN_RELEASE_NOTES': '說明', **env})
        log = self.tmp / 'gh.log'
        return p.returncode, [l for l in (log.read_text().splitlines() if log.exists() else []) if l.startswith('release ')], p.stdout + p.stderr

    def refused(self, why, **env):
        code, made, text = self.create(**env)
        self.assertEqual((code, made), (1, []), text)
        self.assertIn(why, text)

    def test_annotated_tag(self):
        code, made, text = self.create()
        self.assertEqual(code, 0, text)
        self.assertEqual(made, ['release create v9.9.9 out/Shiyin-9.9.9.dmg out/shiyin-update.json -R Example/NewRepo --draft --verify-tag --title 會議助手 9.9.9 --notes 說明'])

    def test_event_sha_may_be_the_tag_object(self):
        self.assertEqual(self.create(GITHUB_SHA=self.git('rev-parse', 'v9.9.9'))[0], 0)

    def test_lightweight_tag(self):
        self.git('tag', '-f', 'v9.9.9', 'v9.9.9^{commit}')
        self.git('push', '-qf', 'origin', 'v9.9.9')
        self.assertEqual(self.create()[0], 0)

    def test_manual_run_on_tag(self):
        self.refused('只有推 tag 才發布', GITHUB_EVENT_NAME='workflow_dispatch')

    def test_not_a_version_tag(self):
        for ref in ('refs/heads/main', 'refs/tags/win-v1.0.0', 'refs/tags/v', ''):
            self.refused('不是 v* tag', GITHUB_REF=ref)

    def test_tag_deleted_during_build(self):
        self.git('push', '-q', 'origin', ':refs/tags/v9.9.9')
        self.refused('遠端已經沒有 v9.9.9')

    def test_tag_moved_during_build(self):
        self.git('tag', '-f', '-a', 'v9.9.9', '-m', '換了', 'HEAD~1')
        self.git('push', '-qf', 'origin', 'v9.9.9')
        self.refused('遠端的 v9.9.9 指到')

    def test_built_another_commit(self):
        self.git('checkout', '-q', 'HEAD~1')
        self.refused('打包的是', GITHUB_SHA=self.git('rev-parse', 'main'))

    def test_remote_unreachable(self):
        self.git('remote', 'set-url', 'origin', self.tmp / 'nowhere.git')
        self.refused('查不到遠端的 tag')

    def test_bad_event_sha(self):
        for sha in ('', '0' * 40):
            self.refused('讀不到事件的提交', GITHUB_SHA=sha)

    def test_release_or_draft_exists(self):
        self.refused('已經有 Release', EXISTING='https://github.com/Example/NewRepo/releases/tag/untagged-1')

    def test_cannot_list_releases(self):
        self.refused('查不到現有的 Release', BAD_API='1')


if __name__ == '__main__':
    unittest.main(verbosity=2 if '-v' in sys.argv else 1, argv=[sys.argv[0]])
