# FreeLLMAPI 本機一鍵更新（macOS）

此更新器在 Mac 上執行；GitHub 只保存程式與版本，不會執行更新，也不會收到本機資料庫、金鑰或備份。

在專案根目錄雙擊 **FreeLLMAPI-一鍵更新.command**。也可在專案根目錄執行：

```bash
python3 -B scripts/local-update/updater.py
```

入口依所在位置定位專案，不依賴固定使用者目錄。更新器會從 PATH、NVM 與 Homebrew 尋找 Node 22～24；若要指定版本：

```bash
FREELLMAPI_NODE=/path/to/node python3 -B scripts/local-update/updater.py
```

此副本目前要求 `main` 分支、`origin` 為 `Rachelwan66/freellmapi`、`upstream` 為 `tashfeenahmed/freellmapi`，並保留固定排序提交 `cccf065`。正式服務須已啟動，`catalog_preserve_nonchat_order` 須已啟用；全新 clone 不會包含原本的本機資料庫與設定。

## 更新流程

1. 確認 Git 工作目錄乾淨、遠端正確，以及固定排序修正仍在。
2. 備份資料庫（含 WAL 已提交資料）、本機設定、加密金鑰檔、Git 設定與目前程式來源。
3. 在獨立副本先合併 GitHub 副本，再合併原專案更新。保留自己的提交，也確認更新器檔案仍在。
4. 安裝依賴、建置前後端與 CLI，執行更新器安全測試、排序／目錄同步／供應商故障備援測試。
5. 用正式資料庫的副本測試升級與目錄重套，確認排序及原有停用狀態保留；新模型追加到同類型尾端。
6. 通過後才短暫停止正式服務，再做切換前備份，以快轉合併套用已驗證的版本、切換依賴並重新啟動。
7. 在正式服務檢查健康狀態、金鑰可解密、重套目錄不改排序，並發出一次最小 `auto` 請求。

有已載入的 LaunchAgent 管理本專案時，更新器會暫停並重新載入同一個背景服務，不會另外啟動重複的 Node 程序。沒有管理中的 LaunchAgent 時，使用原本的直接啟動方式。

每次執行會保存驗收程式的副本，避免更新途中 Git 更換驗收程式而影響當次流程。

## 失敗時

- 有未提交修改、合併衝突、建置或測試失敗：切換前停止，正式服務維持原樣。
- 切換後驗收失敗：嘗試回復舊程式、舊依賴及切換前資料庫；失敗版本的資料庫另存，方便追查期間的請求。
- 更新期間有人修改程式：Git 回復會拒絕覆蓋這些修改，顯示需要人工處理。
- 模型全部限流或服務商暫時不可用：正式 `auto` 驗收會失敗且不重試，按失敗流程回復。這不一定是程式更新造成。

## 備份與版本保留

備份放在專案旁的 `.FreeLLMAPI-updates/日期時間-程序編號/`，權限限制於目前帳號。`result.json` 是結果，`update.log` 是執行紀錄。LaunchAgent 啟動紀錄路徑列在成功結果的 `service_log_paths`；直接啟動則使用 `service.log`。

每次保留舊依賴供回復，約需額外數百 MB；不會自動清除歷次備份。備份與金鑰只留在本機。

更新器會合併上游，保留固定排序與更新器自己的 Git 提交；同一段程式產生衝突時會停止。它不會強制重設分支，也不會自動推送到 GitHub。確認更新結果後，可另行 `git push origin main`。

## 安全測試

```bash
python3 -B scripts/local-update/updater_test.py
```

測試使用臨時 Git 儲存庫、臨時 SQLite 及模擬服務管理，不會停止正式服務或呼叫供應商。
