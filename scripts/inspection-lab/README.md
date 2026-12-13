# 巡檢邏輯實驗室：資料庫資源修正

此目錄是獨立的 Python/SQLite 模擬測試，不修改應用資料庫、不呼叫模型、不寄送通知。

## 問題與修正

`with sqlite3.connect(...)` 管理交易，但不關閉 Connection。count() 改用 contextlib.closing，保證離開時關閉。測試 CLI 明確使用 spawn，避免多執行緒 fork。

## 執行與紀錄

需 Python 3.10 以上，macOS/Linux（runner 使用 fcntl）。在儲存庫根目錄執行：

```sh
python3 scripts/inspection-lab/acceptance_runner.py
```

runner 使用固定腳本位置，不依賴終端機的工作目錄。檔案保存在同目錄 evidence/scheduled/，包含獨立 stdout/stderr、UTC及本地時間、Python版本、來源SHA-256、實際命令、結束碼、測試數及警告狀態。latest.json 原子替換。重疊執行以檔案鎖拒絕（結束碼3），子程序逾時60秒。8項全部通過且無 ResourceWarning 才回傳0，其他情況回傳1。

## 本次驗證

2026-12-13，Rachel 的 Apple Silicon Mac，Python 3.15.2：修正前8項通過但有 ResourceWarning；修正後8項通過且無 ResourceWarning。開啟 -X dev、tracemalloc及 always::ResourceWarning 檢查。原始紀錄保留在本機恢復工作區，未提交機器識別、私人路徑或舊資料。

## 範圍與排程

這是模擬快取、重複防護、中斷復原及併發測試，不代表真實模型省token或通知保證送達，也不是應用主測試套件。沒有變更應用執行路徑或部署設定。

macOS launchd 載入測試在本次環境失敗（bootstrap error 5）；尚無排程自動觸發通過紀錄。可用同目錄 configure_launchd.py 產生符合本機路徑的設定，於正常登入的終端機載入；需要下一次自動觸發的 evidence 才能判定通過。不得以手動執行代替排程證據。

```sh
python3 scripts/inspection-lab/configure_launchd.py
```

此命令只在模組目錄產生 plist 並顯示載入命令，不寫入 LaunchAgents、不自動載入或寄送訊息。設定沿用每週一、五本機時間09:00；主機時區應為 Asia/Taipei。只有登入時載入的工作不保證重啟後自動恢復。
