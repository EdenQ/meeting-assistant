# 版本號與上游的授權沿革

上游：`https://github.com/juinwei7/Shiyin`（拾音）；會議助手：`https://github.com/EdenQ/meeting-assistant`（5.5.5 起，在 GitHub 上不是上游的 fork；requirements F31）。5.5.4 以前在 `https://github.com/EdenQ/Shiyin`，停在 5.5.4、不發 5.5.5（design §F31.6）；5.5.5 確認更新正常後封存，不刪除：5.5.4 以前的 DMG 留在那裡。

**2026-12-22 起 fork 不再合併上游的程式**（requirements F26、design DF35）：只參考上游新增功能的描述（Release 說明、issue），使用者挑中的照一般的新功能流程自己寫。以前合併上游的流程（接回歷史、`merge-tree`、rerere、上游監看）、新舊 SHA 對照表都在 git 歷史（這份文件 2026-12-22 以前的版本）。

## 1. 版本號（DF6）

- **build 號**：單調遞增，從 31 開始（5.5.4 是 40，5.5.5 是 41）。
- **版本號**：fork 的發布只加 patch（5.5.4 → 5.5.5 …）。要不要改成加 minor 由使用者決定；版本號只能往上，`Updater.isNewer` 只比數字，已經裝的版本才收得到更新。
- **Release 說明**：照 CLAUDE.md「發布新版的說明文字」，標題寫「會議助手 X.Y.Z」，**不寫是上游的哪一版**。5.5.1～5.5.4 的 GitHub Release 留著當時寫的那一行，不回頭改。

## 2. 上游的授權與 fork 停在哪裡

- 上游 5.5.0（含）以前是 MIT；從 5.5.1（`8a677542`，2026-11-30）起是 GNU AGPL-3.0。
- fork 的程式只合到上游 `v5.5.0`（commit `c7b8874d`；5.5.1 合併的，見 design §F15）。上游 MIT 的著作權與許可聲明附在 app 和 DMG 的授權檔裡（design §F13.2）。
- **不 merge、不 cherry-pick、不照抄**上游 5.5.1 以後的程式，也不讀它。之前修過上游 5.5.1 以後的問題（F17～F21、F24），都是照問題描述自己寫的。
- 要不要接受 AGPL 由使用者另外決定（接受時要附 AGPL 全文、「關於」顯示授權和原始碼位置、README 寫明修改；2026-12-01 的 AN-license 評估，不構成法律意見）。

## 3. 本機的上游 refs

- 只留 `refs/upstream-tags/v5.5.0`（tag 物件 `050255e8`，指到 commit `c7b8874d`）：`scripts/fork/isolation-check.py`（check.sh 的 I1）拿它當比對的基準，看上游檔裡 fork 的改動是不是都標了接點（design §F0.3）。
- **本機沒有 `upstream` remote**（2026-12-22 移除）：上游的 `v5.5.0` tag 現在指到別的 commit（`git ls-remote` 看到的是 `0c73becb`，不是 fork 合併的 `c7b8874d`；只看了 ref，沒有抓內容），`git fetch` 會把本機的基準蓋掉。這個 ref 不要重抓；不見了的話，從還有它的 clone 拿，或在 `c7b8874d` 上重建（`git update-ref refs/upstream-tags/v5.5.0 c7b8874d`）。
- CI 的 fork-check 不連上游（design §F0.6，FIX-ARCH2）：checkout 的歷史裡本來就有 `c7b8874d`（5.5.1 合併進來的），workflow 核對它是受測 HEAD 的祖先後，只在 runner 本機建 `refs/upstream-tags/v5.5.0`。`isolation-check.py` 再核對這個 ref 解出來等於 manifest 的 `upstream.base.sha`，不同或缺少就 FAIL。
- 其他上游的 tag、分支、重寫前的舊 SHA（`refs/upstream-tags/*`、`refs/upstream-tags-legacy/*`、`refs/remotes/upstream/*`）2026-12-22 刪掉了（ARCH2）。
- `refs/tags/v*` 只有 fork 自己的發布。
