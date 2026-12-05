# gemini-web workflows 詳細參考

所有命令入口：`python3 scripts/gemini_web.py <command> ...`。通用旗標：

| 旗標 | 說明 |
|---|---|
| `--json` | 機器可讀 JSON 輸出（所有子命令支援） |
| `--page <id>` | 綁定 Orca `browserPageId`（`orca tab list --json` 可查） |
| `--new-tab` | 開新 Gemini 分頁（不帶 `--focus`，不搶焦點） |
| `--close-tab` | 完成後關閉本命令使用的分頁 |
| `--account-index <N>`（`-u`） | Google 多帳號 `/u/<N>/app`；預設吃 `GEMINI_ACCOUNT_INDEX` 環境變數，不設就用 `/app`。分頁 URL 的 `/u/<m>/` 與指定不符時會自動導航切帳 |

全域輸出契約：成功 `{ "ok": true, "command": "...", "result": {...} }`；失敗 `{ "ok": false, "command": "...", "error": {"code","message","detail"} }`，exit code 2。

## Orca CLI 解析順序

1. `ORCA_CLI_COMMAND` 環境變數（可執行才用）
2. `~/.orca/cli/bin/orca`（WSL 下即使不在 Orca terminal 也可用）
3. `PATH` 上的 `orca-ide`
4. `PATH` 上的 `orca`，但 realpath 是 `/usr/bin/orca`（GNOME 螢幕閱讀器）就拒用

都找不到 → `orca_cli_not_found`。

## check

```bash
python3 gemini_web.py check --json
```

回傳 `orca_cli` 路徑、`page_id`、目前 url/title、`logged_in`、`account` 標籤、`current_model_picker`、可用模型/工具清單、`generating`。

## history

```bash
python3 gemini_web.py history --limit 20 --json
```

從側欄 `a[href*="/app/"]` 讀取；回傳 `[{title, id, url}]`，query string（如 `?pli=1`）已剝除。

## read

```bash
python3 gemini_web.py read [--conversation <url|id|標題片段>] [--last N] \
  [--save-images <wsl_dir>] [--out <wsl_md_path>] --json
```

- `--conversation`：URL 直接用；純 id（hex ≥10 碼）導向 `/app/<id>`；其他字串當標題片段比對側欄。
- 回傳 `user_queries`、`responses[]`（text + images metadata）、`generating`。
- `--save-images`：blob → in-page fetch → canvas 三段式抽取原圖，驗 PNG/JPEG/WebP magic header 才落盤。
- `--out`：寫 markdown（WSL 路徑）。

## ask

```bash
python3 gemini_web.py ask (--prompt "..." | --prompt-file <f>) \
  [--fresh] [--conversation <sel>] [--model auto|hydrogen|neon|carbon] \
  [--thinking low|medium|high] [--attach <f> ...] [--clear-composer] \
  [--timeout 300] [--out <wsl_md>] --json
```

流程：`fresh/conversation` 導航 → 設模型（**選完驗證 picker label**，不符 → `model_verify_failed`，不送出）→ 設 thinking（hover 子選單）→ 逐個 `--attach`（chip 15 秒內出現才算成功）→ `--clear-composer` → `inserttext` 逐行 + `Shift+Enter` → 回讀 ≥90% → 點 `傳送訊息` → poll 完成訊號（停止鈕消失 + `複製/答得好` 出現、連續 2 次穩定）→ 從 `model-response .markdown` 取答案。

**送出安全**：`sent:false` 失敗可重試；`sent:true` 後 timeout → 錯誤訊息明寫 do NOT resend，改用 `read` 取結果。

## image

```bash
python3 gemini_web.py image --prompt "..." --out-dir <wsl_dir> \
  [--fresh] [--model X] [--aspect-ratio 16:9] [--attach <f>] [--timeout 240] --json
```

送出前安裝 `URL.createObjectURL` tap（`window.__gwCapturedBlobs`）。完成後三段抽取：captured Blob → `fetch(img.src)` → canvas `toDataURL`（原始 naturalWidth×naturalHeight）。檔名 `gemini_img_<i>.<png|jpg|webp>`，驗 magic header。

## deep-research 狀態機

```
start ──→ WAITING_PLAN_CONFIRM ──confirm──→ RESEARCHING ──status(done)──→ COMPLETED ──→ fetch
  └(--auto-confirm)────────────────→ RESEARCHING
```

- `start`：未帶 `--conversation` 時**自動開新對話**（DR run 一律進自己的對話）→ hover `上傳與工具` → hover `更多工具` → 點 `Deep Research` → 驗 chip → 送一次 → 抓計畫文字寫 `<run_dir>/plan.md` + `state.json`。`state.json` 與 JSON 輸出含 `plan_has_confirm_button`：`true`＝真的等到「開始研究」計畫卡；`false`＝多半是 Gemini 限流／拒答訊息，看了 plan.md 再決定。預設停 `WAITING_PLAN_CONFIRM`（fail-closed，要人看過計畫）；`--auto-confirm` 直接點 `開始研究` 進 `RESEARCHING`。
- `confirm`：回 bound conversation 點 `開始研究`/`Start research` → `RESEARCHING`。從 `PLAN_PENDING`（`start` 等計畫逾時）直接確認時，點擊前先把頁面上的計畫寫進 `plan.md` 並記下計畫指紋；頁面還沒有計畫 → `plan_not_ready`，不點擊。
- `status [--wait --timeout 900 --poll-interval 15]`：不回傳文字本體，只更新 `state.json`（`progress.generating/text_len`）；完成 → `COMPLETED`。`RESEARCHING` 沒有計畫指紋時一律不判完成（分不出計畫與報告）。
- `fetch`：`status != COMPLETED` → `not_completed` fail-closed；`state.json` 沒有指向特定對話的 `conversation_url`（空值或只有 `/app`）→ `conversation_url_missing`，先跑 `status` 綁定對話。成功寫 `report.md`（`model-response .markdown` 全文）+ `sources.json`（response 內外部連結）。`--export-docs` 目前回 `not_attempted_no_api`（Google Docs 匯出未接）。

`state.json` 永遠含 `status / page_id / conversation_url / updated`，供跨命令綁回同一對話。`conversation_url` 為空或只有 `/app` 時，只能用原本那個分頁並驗證帳號；分頁已關 → `run_not_recoverable`。

## video / video-fetch

```bash
python3 gemini_web.py video --prompt "..." --out-dir <wsl_dir> [--run-dir <d>] \
  [--fresh] [--attach <f>] [--accept-video-onboarding] [--wait --timeout 420] --json
python3 gemini_web.py video-fetch --run-dir <d> --out-dir <wsl_dir> --json
```

- 首次點 `建立影片` 可能跳 Gemini Omni overlay（`立即體驗`）→ 沒有 `--accept-video-onboarding` 就 `onboarding_required` fail-closed。
- 送出前裝 Blob tap。`--wait`：等到 `<video>` readyState≥1 且生成結束，抽 captured Blob 或 `fetch(src)`，驗 `ftyp` MP4 header 存 `.mp4`。逾時 → `status: GENERATING` 寫入 `state.json`（含 `conversation_url`、`page_id`），**不重送**。
- 不帶 `--wait`：送完立刻存 `GENERATING` 就返回。
- `video-fetch`：回 bound conversation 重試下載；還沒生出來 → `video_not_ready`。每個 `GENERATING` 狀態都存 `min_responses`；狀態缺這欄 → `video_state_incomplete`，狀態不是 `GENERATING`/`COMPLETED` → `invalid_state_transition`。

## transcribe

```bash
python3 gemini_web.py transcribe <audio> --out <wsl_path> \
  [--work-dir <wsl_dir>] [--max-mb 100] [--max-minutes 0] \
  [--model auto|hydrogen|neon|carbon] [--thinking low|medium|high] \
  [--language zh-TW] [--prompt "..." | --prompt-file <f>] \
  [--resume] [--keep-chunks] [--timeout 600] --json
```

- 輸入接受 WSL 路徑或 `C:\...` Windows 路徑（`wslpath -u` 自動轉）；支援 `.m4a/.mp3/.wav/.ogg/.flac/.aac/.webm/.mp4`。
- **切割**：檔案 ≤ `--max-mb`（預設 100）且 ≤ `--max-minutes` 時不切。超過則按 `95% × max-mb` 安全目標做 balanced 切割（均分時長、stream-copy remux 不失真）；切割器優先 `ffmpeg`+`ffprobe`，否則 `av`（PyAV，import 不到就 `uv run --with av`），都沒有 → `no_audio_splitter`。切完每個 chunk 若仍 >100MB（VBR 爆量）自動再二分（最多 3 層）。
- **上傳**：每個 chunk 優先走原生 `orca-ide upload`（Windows 端，大檔直接傳）；無 orca-ide 時非 WSL 走 `orca upload`；都不行才對 ≤10MB 走 60KB chunked base64 `DataTransfer` 注入（>10MB → `upload_too_large_for_eval`）。上傳完成要等 chip 出現且 progressbar 消失；上傳錯誤 toast → `attach_upload_error`。
- **斷點續傳**：狀態寫 `<work_dir>/transcribe_state.json`（預設 `<out_parent>/.transcribe_<stem>`），每段寫 `chunk_NN.txt`。`--resume` 跳過 status=COMPLETED 且檔案非空的 chunk。`state` 會存切段計畫（`plan`）；續傳時先比對計畫再寫任何切檔，不符或缺計畫 → `resume_mismatch`。送出後一律先存 `GENERATING`/`sent:true`，再嘗試補對話網址。`--out` 不得與音檔或 `--prompt-file` 同一檔（`~` 會先展開）。
- **輸出**：合併所有 chunk 到 `--out`；N>1 時每段加 `=== Part i/N [MM:SS - MM:SS] (filename) ===` 標頭。Gemini 渲染的附檔檔名 badge 行會被自動清掉。預設提示詞（zh 開頭 `--language` 用 zh-TW）要求逐字轉錄、`[mm:ss]` 時間戳、說話者區分、聽不清標 `[聽不清]`。
- **實測建議**：音檔轉錄優先用 `hydrogen`——`/u/1/` 帳號實測 `neon`＋音檔附件 5/5 次對話遭伺服器重設（`conversation_discarded`），純文字 neon 正常。44 分鐘單段在台語／搶話處易出碎片，建議 `--max-minutes 10`～`15` 或 `thinking high`。Gemini 網頁轉錄通常不輸出 `[mm:ss]` 時間戳，需要精確時間軸請搭本地 Whisper。
- JSON：`{"ok": true, "command": "transcribe", "result": {"audio": ..., "chunks": N, "total_chars": N, "elapsed_s": F, "model": ..., "thinking": ..., "account_index": N, "out": ..., "work_dir": ...}}`。

## 錯誤碼表

| code | 意義 | 可重試？ |
|---|---|---|
| `orca_cli_not_found` | 找不到 Orca CLI | 修好環境 |
| `forbidden_output_path` | 輸出路徑在 `/mnt/c/` | 換 WSL 路徑 |
| `blocked_by_dialog` | 升級/登入/同意對話框擋住 | 使用者手動處理後 |
| `login_required` | 無 composer，可能未登入 | 登入後 |
| `element_not_found` / `model_not_found` / `tool_not_found` | DOM 變了 | 檢查 UI 是否改版 |
| `model_verify_failed` / `tool_verify_failed` | 選了但 UI 沒生效 | 未送出，可重試 |
| `composer_not_empty` | composer 已有殘留文字 | 加 `--clear-composer` 或手動清掉 |
| `composer_readback_failed` | 貼上的字數差太多 | 未送出，可重試 |
| `page_busy` | 頁面正在生成中，`send_and_confirm` 拒絕送出（sent:false） | 等生成完再送 |
| `send_failed` | click 前找不到 `傳送訊息` 送出鈕（sent:false） | 未送出，可重試 |
| `send_unconfirmed` | 送出鈕已 click 一次但逾時無法確認送達（**sent:true**） | **絕不重送**，用 `read` 輪詢對話確認 |
| `attach_no_input` / `attach_verify_failed` | 檔案注入失敗 / chip 沒出現 | 未送出，可重試 |
| `attach_upload_error` | Gemini 端回上傳錯誤 toast | 看 toast 訊息（格式不支援/太大） |
| `upload_too_large_for_eval` | 無原生上傳且檔案 >10MB | 裝 orca-ide 或先切小檔 |
| `input_file_missing` | 輸入檔不存在（含 Windows 路徑轉換失敗） | 確認路徑 |
| `no_audio_splitter` / `audio_probe_failed` / `audio_split_failed` / `audio_chunk_oversize` | 找不到 ffmpeg/av、probe 失敗、切割失敗、切完仍超限 | 裝 ffmpeg 或 `uv`；確認音檔可解碼 |
| `timeout` (sent:true) | 已送出但沒等到結果 | **不重送**，`read` 輪詢 |
| `conversation_discarded` (sent:true) | 送出後對話被伺服器重設回 `/app`（連續 3 次 poll 無 response 且無 generating） | 換模型（音檔建議 `hydrogen`）或稍後再試 |
| `onboarding_required` | 影片 onboarding overlay | 加 `--accept-video-onboarding` |
| `not_completed` | DR 還沒跑完就 fetch | 先 `status --wait` |
| `video_not_ready` / `download_failed` | 影片還沒好 / 抽不到 bytes | 稍後 `video-fetch` |
| `video_state_incomplete` | 影片狀態缺 `min_responses` | 分不出新舊影片，用 `read` 確認 |
| `plan_not_ready` | `confirm` 時頁面還沒有研究計畫 | 先 `status`，計畫出現後再 `confirm` |
| `conversation_url_missing` | run 沒有指向特定對話的網址 | 先 `status` 綁定對話 |
| `run_not_recoverable` (sent:true) | run 沒有對話網址且原分頁已關 | **不重送**，到歷史對話手動找 |
| `resume_mismatch` | 續傳時音檔、設定或切段計畫和上次不同 | 換新 `--work-dir` 或拿掉 `--resume` |

## 疑難排解

| 症狀 | 處理 |
|---|---|
| `orca_*` 全部 timeout | `orca status` 看 runtime；WSL 下確認用的是 `~/.orca/cli/bin/orca` 不是 `/usr/bin/orca` |
| 選單點了沒開 | Gemini 子選單要 `hover` 不要 `click`（腳本已處理） |
| 附檔 chip 不出現 | 看是不是選到錯的 `input[type=file]`；圖片會優先挑 `accept*=image` 的 input |
| 圖片抽不到 | blob URL 可能已被 revoke；腳本先試 captured Blob（送出前 tap），再試 fetch，最後 canvas |
| zh-TW → English 或反過來 | 兩種 label 都有支援；新語系要加 alias 表 |
