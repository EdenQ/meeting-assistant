#!/bin/bash
# 發布前（和下載回來後）檢查要給人裝的檔（requirements F31.6、fork design §F31.3 第 2 點）。release.yml 在建立 Release 之前跑：不符就不發布。
# 用法：scripts/fork/check-release.sh <資料夾> <owner/repo>
#   資料夾裡剛好兩個檔：Shiyin-<版本>.dmg、shiyin-update.json。看的是 DMG 裡的 app，不是建置資料夾的那一份
#   版本、build 號跟這個 checkout 的 Resources/Info.plist 比；簽章的憑證跟 docs/fork/manifest.json 的 signingCertificateSHA1 比
# 每一行 PASS／FAIL。exit 0：全部符合；1：有不符的，或 DMG 卸載不了；2：參數不對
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
mounted() { mount | grep -qF " on $MNT ("; }
finish() {   # 成功、失敗、被中斷都卸載；卸不掉算失敗
  local code=$?
  trap - EXIT
  if [ -n "$MNT" ]; then
    for force in "" "" -force; do
      mounted || break
      hdiutil detach -quiet $force "$MNT" || sleep 2
    done
    if mounted; then echo "FAIL 卸載不了 ${MNT}"; code=1; else rmdir "$MNT"; fi
  fi
  exit $code
}
trap finish EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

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

MNT="$(mktemp -d "${TMPDIR:-/tmp}/check-release.XXXXXX")" || exit 1
MNT="$(cd "$MNT" && pwd -P)"   # mount 列出來的是解開連結後的路徑
hdiutil attach -quiet -readonly -nobrowse -noautoopen -mountpoint "$MNT" "$DIR/$DMG" || { echo "FAIL 打不開 $DMG"; exit 1; }
shopt -s nullglob
APPS=("$MNT"/*.app)
same "DMG 裡的 app 個數" "${#APPS[@]}" 1
[ ${#APPS[@]} = 1 ] || exit 1
APP="${APPS[0]}"; INFO="$APP/Contents/Info.plist"
same "app 的版本" "$(plist "$INFO" CFBundleShortVersionString)" "$VERSION"
same "app 的 build 號" "$(plist "$INFO" CFBundleVersion)" "$(plist "$ROOT/Resources/Info.plist" CFBundleVersion)"
same "app 的更新網址" "$(plist "$INFO" ShiyinUpdateURL)" "https://github.com/${REPO}/releases/latest/download/shiyin-update.json"
same "app 的回報問題網址" "$(plist "$INFO" ShiyinIssuesURL)" "https://github.com/${REPO}/issues"
pass_if "簽章完整" codesign --verify --deep --strict "$APP"
pass_if "跟以前的版本同一張憑證（更新裝得上、權限不用重新允許）" \
  codesign --verify -R="identifier \"com.weiwei.shiyin\" and certificate leaf = H\"${CERT}\"" "$APP"
[ $FAILS = 0 ] && echo "可以發布：${DMG}" || echo "不能發布：${FAILS} 項不符"
[ $FAILS = 0 ]
