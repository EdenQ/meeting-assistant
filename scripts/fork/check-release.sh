#!/bin/bash
# 發布前（和下載回來後）檢查要給人裝的檔（requirements F31.6、fork design §F31.3 第 2 點）。mac-release.yml 在建立 Release 之前跑：不符就不發布。
# 用法：scripts/fork/check-release.sh <資料夾> <owner/repo>
#   資料夾裡剛好兩個檔：Shiyin-<版本>.dmg、shiyin-update.json。看的是 DMG 裡的 app，不是建置資料夾的那一份
#   版本、build 號跟這個 checkout 的 Resources/Info.plist 比；簽章的憑證跟 docs/fork/manifest.json 的 signingCertificateSHA1 比
# 每一行 PASS／FAIL。exit 0：全部符合，而且確認 DMG 卸載了、暫存刪掉了；1：有不符的、確認不了，或結果印不出來；2：參數不對
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
[ $# = 2 ] && [ -d "$1" ] && [[ "$2" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || { sed -n '3,4p' "$0"; exit 2; }
DIR="$(cd "$1" && pwd)"; REPO="$2"; FAILS=0; MNT=""
same() {   # same <名稱> <實際> <要的>
  if [ -n "$3" ] && [ "$2" = "$3" ]; then echo "PASS ${1}：${2}"; else echo "FAIL ${1}：是「${2}」，要是「${3}」"; FAILS=$((FAILS + 1)); fi
}
pass_if() {   # pass_if <名稱> <指令…>：失敗時印出指令的訊息
  local name="$1" out; shift
  if out="$("$@" 2>&1)"; then echo "PASS ${name}"; else echo "FAIL ${name}：${out}"; FAILS=$((FAILS + 1)); fi
}
plist() { /usr/libexec/PlistBuddy -c "Print :$2" "$1" 2>/dev/null; }
mounted() {   # 0 掛著、1 沒有、2 查不到（不能當成沒有）。用回傳值：echo 寫失敗的字會留在緩衝區，混進下一個 $( )（bash 3.2）
  local list
  list="$(mount)" || return 2
  case "$list" in *" on / ("*) ;; *) return 2;; esac   # 正常一定列得出根目錄
  case "$list" in *" on $MNT ("*) return 0;; *) return 1;; esac
}
clean() {   # 確認卸載了、暫存資料夾也刪掉了才 return 0
  local force state=0
  [ -n "$MNT" ] || return 0
  mounted || state=$?
  for force in "" "" -force; do   # 查不到時也試著卸載
    [ $state != 1 ] || break
    hdiutil detach -quiet $force "$MNT" || sleep 1
    state=0; mounted || state=$?
  done
  case $state in
    1) rmdir "$MNT" || { echo "FAIL 刪不掉暫存資料夾 ${MNT}"; return 1; };;
    0) echo "FAIL 卸載不了 ${MNT}"; return 1;;
    *) echo "FAIL 查不到掛載的磁碟，不知道 ${MNT} 卸載了沒"; return 1;;
  esac
}
finish() {   # 成功、失敗、被中斷、輸出沒有人收，都走這裡
  local code=$?
  trap - EXIT
  trap '' PIPE INT TERM HUP
  clean || code=1
  if [ $code = 0 ]; then echo "可以發布：${DMG}" || code=1; fi
  exit $code
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP
trap 'exit 141' PIPE

VERSION="$(plist "$ROOT/Resources/Info.plist" CFBundleShortVersionString)"
CERT="$(/usr/bin/python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["signingCertificateSHA1"])' "$ROOT/docs/fork/manifest.json")"
[[ -n "$VERSION" && "$CERT" =~ ^[0-9a-f]{40}$ ]] || { echo "FAIL 讀不到 checkout 的版本，或 manifest 的 signingCertificateSHA1"; exit 1; }
DMG="Shiyin-${VERSION}.dmg"
same "剛好兩個檔" "$(cd "$DIR" && ls -A | LC_ALL=C sort | tr '\n' ' ')" "$DMG shiyin-update.json "
[ -f "$DIR/$DMG" ] && [ -f "$DIR/shiyin-update.json" ] || { echo "FAIL 少了檔，後面的不看了"; exit 1; }

json() { /usr/bin/python3 -c 'import json, sys; print(json.load(open(sys.argv[1])).get(sys.argv[2], ""))' "$DIR/shiyin-update.json" "$1" 2>/dev/null; }
same "json 的 version" "$(json version)" "$VERSION"
same "json 的 url（只有檔名）" "$(json url)" "$DMG"
same "json 的 sha256" "$(json sha256)" "$(shasum -a 256 "$DIR/$DMG" | cut -d' ' -f1)"

TEMP="$(cd "${TMPDIR:-/tmp}" && pwd -P)" || exit 1   # mount 列出來的是解開連結後的路徑
MNT="$(mktemp -d "$TEMP/check-release.XXXXXX")" || exit 1
hdiutil attach -quiet -readonly -nobrowse -noautoopen -mountpoint "$MNT" "$DIR/$DMG" || { echo "FAIL 打不開 $DMG"; exit 1; }
shopt -s nullglob
APPS=("$MNT"/*.app)
same "DMG 裡的 app 個數" "${#APPS[@]}" 1
[ ${#APPS[@]} = 1 ] || exit 1
[ ! -L "${APPS[0]}" ] && [ -d "${APPS[0]}" ] || { echo "FAIL DMG 裡的 app 不是實體資料夾"; exit 1; }
APP="${APPS[0]}"; INFO="$APP/Contents/Info.plist"
same "app 的 bundle id" "$(plist "$INFO" CFBundleIdentifier)" com.weiwei.shiyin
same "app 的版本" "$(plist "$INFO" CFBundleShortVersionString)" "$VERSION"
same "app 的 build 號" "$(plist "$INFO" CFBundleVersion)" "$(plist "$ROOT/Resources/Info.plist" CFBundleVersion)"
same "app 的更新網址" "$(plist "$INFO" ShiyinUpdateURL)" "https://github.com/${REPO}/releases/latest/download/shiyin-update.json"
same "app 的回報問題網址" "$(plist "$INFO" ShiyinIssuesURL)" "https://github.com/${REPO}/issues"
pass_if "簽章完整" codesign --verify --deep --strict "$APP"
pass_if "跟以前的版本同一張憑證（更新裝得上、權限不用重新允許）" \
  codesign --verify -R="identifier \"com.weiwei.shiyin\" and certificate leaf = H\"${CERT}\"" "$APP"
[ $FAILS = 0 ] || { echo "不能發布：${FAILS} 項不符"; exit 1; }   # 都符合的話，卸載完由 finish 印「可以發布」
