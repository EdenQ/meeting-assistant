#!/bin/bash
# 「打包」（mac-release.yml）的最後一步：建立**草稿** Release（fork design §F31.3 第 2 點）。驗過、使用者同意後才公開（CLAUDE.md「發布的步驟」）。
# 用法：scripts/fork/create-release.sh <資料夾>   （只在 GitHub Actions 用，要 GH_TOKEN；資料夾是 check-release.sh 檢查過的那一個）
# 不建立（exit 1）：不是推 v* tag 的事件；遠端的 tag 不見了，或指到的不是這次打包的提交；同一個 tag 已經有 Release（含草稿）；查不到上面任何一項
set -euo pipefail
stop() { echo "::error::${1}，不建立 Release"; exit 1; }
DIR="${1:?用法：scripts/fork/create-release.sh <資料夾>}"
[ "${GITHUB_EVENT_NAME:-}" = push ] || stop "這次是 ${GITHUB_EVENT_NAME:-（沒有事件）}，只有推 tag 才發布"
case "${GITHUB_REF:-}" in refs/tags/v?*) TAG="${GITHUB_REF#refs/tags/}";; *) stop "${GITHUB_REF:-（沒有 ref）} 不是 v* tag";; esac

BUILT="$(git rev-parse --verify --quiet 'HEAD^{commit}')" || stop "讀不到打包用的提交"
EVENT="$(git rev-parse --verify --quiet "${GITHUB_SHA:-}^{commit}")" || stop "讀不到事件的提交 ${GITHUB_SHA:-}"
REFS="$(git ls-remote origin "refs/tags/$TAG" "refs/tags/$TAG^{}")" || stop "查不到遠端的 tag"
# 附註 tag 有兩行，解開的（^{}）才是提交
REMOTE="$(awk '/\^\{\}$/ { peeled = $1 } !/\^\{\}$/ { plain = $1 } END { print (peeled != "" ? peeled : plain) }' <<< "$REFS")"
[ -n "$REMOTE" ] || stop "遠端已經沒有 $TAG 這個 tag"
[ "$REMOTE" = "$EVENT" ] && [ "$REMOTE" = "$BUILT" ] || stop "遠端的 $TAG 指到 ${REMOTE}，事件是 ${EVENT}，打包的是 ${BUILT}"

EXISTING="$(gh api --paginate "repos/$GITHUB_REPOSITORY/releases?per_page=100" --jq ".[] | select(.tag_name == \"$TAG\") | .html_url")" || stop "查不到現有的 Release"
[ -z "$EXISTING" ] || stop "$TAG 已經有 Release（或草稿）：$EXISTING"
gh release create "$TAG" "$DIR"/Shiyin-*.dmg "$DIR/shiyin-update.json" -R "$GITHUB_REPOSITORY" --draft --verify-tag \
  --title "會議助手 ${TAG#v}" --notes "${SHIYIN_RELEASE_NOTES:-會議助手 ${TAG#v}}"
echo "建立了草稿 Release：${TAG}。還沒公開，照 CLAUDE.md「發布的步驟」驗過、使用者同意後才公開"
