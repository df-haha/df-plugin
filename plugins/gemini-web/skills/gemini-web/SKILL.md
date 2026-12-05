---
name: gemini-web
description: 透過 Orca 內嵌瀏覽器操作已登入的 Gemini 網頁版（gemini.google.com，Google Pro 帳號）。使用時機：使用者說「問 gemini」「叫 gemini 生圖」「用 gemini deep research」「gemini 影片」「上傳檔案給 gemini」「切到 Pro/Thinking 模型」「用 gemini 轉錄音檔/會議錄音」「切帳號 --account-index」、要讀 gemini 歷史對話、或要把圖片/影片從 Gemini 抓回本機。七大流程：問答＋模型/思考切換（ask）、歷史對話讀取（history/read）、生圖並下載原圖（image）、Deep Research 非同步狀態機（deep-research start/confirm/status/fetch）、本機檔案上傳（--attach）、影片生成與續傳下載（video/video-fetch）、音檔轉錄（transcribe，≤100MB 自動切割＋斷點續傳）。不用於：Gemini API（本 skill 走網頁 UI）、沒裝 Orca 的機器（看 references/chrome-use-fallback.md）。
---

# gemini-web

驅動 Orca 內嵌瀏覽器裡已登入 Google Pro 的 `gemini.google.com`。所有輸出檔一律寫 WSL 路徑，**嚴禁 `/mnt/c/`**（腳本會 fail-closed 回 `forbidden_output_path`）。

## 腳本位置

腳本在本檔案旁邊（Claude Code 與 Codex 都適用，不依賴 `CLAUDE_PLUGIN_ROOT`）：

```bash
GW="$(dirname "$(readlink -f "$0" 2>/dev/null || echo SKILL.md路徑)")/scripts/gemini_web.py"
```

實務上直接寫死相對路徑最穩：從 `SKILL.md` 所在目錄算 `scripts/gemini_web.py`。例：

```bash
python3 <skill_dir>/scripts/gemini_web.py check --json
```

`<skill_dir>` = 本 SKILL.md 的目錄（`plugins/gemini-web/skills/gemini-web`）。純 Python 3 stdlib，不用 pip install 任何東西。

## 硬規矩（每次都要守）

1. **輸出只到 WSL 路徑**：`--out` / `--out-dir` / `--run-dir` 給 `/tmp/...` 或 `~/...`。給 `/mnt/c/...` 會直接報 `forbidden_output_path`。
2. **送出只送一次**：`sent: false` 的錯誤可重試；`sent: true` 之後 timeout **絕對不重送**，改用 `read` 輪詢結果。
3. **對話框 fail-closed**：偵測到升級/登入/同意對話框 → `blocked_by_dialog`，不自動點任何按鈕，回報給使用者。
4. **Deep Research 預設要人確認計畫**：`start` 之後停 `WAITING_PLAN_CONFIRM`，除非使用者明確說自動放行才加 `--auto-confirm`。
5. **圖片/影片只抓原始檔**：不用 screenshot、不假造；抓不到就如實報錯。
6. **不回傳 cookies / token**：腳本不讀也不印。
7. **影片 onboarding**：首次 `建立影片` 會跳 `立即體驗` overlay；沒有 `--accept-video-onboarding` 就 fail-closed（`onboarding_required`）。**使用者沒說要燒 Veo 額度就不要跑 video**。

## 快速用法

```bash
GW="<skill_dir>/scripts/gemini_web.py"

# 0. 環境檢查（Orca CLI、分頁、登入、帳號、可用模型）
python3 $GW check --json

# 1. 問答（可切模型 hydrogen/neon/carbon + thinking low/medium/high）
python3 $GW ask --fresh --model hydrogen --thinking low \
  --prompt "你的問題" --out /tmp/gw_ans.md --json

# 續接同一對話：去掉 --fresh；或 --conversation <url|id|標題片段>
python3 $GW ask --conversation <conversation_id> --prompt "追問" --json

# 上傳本機檔案（WSL 或 C:\ Windows 路徑皆可；優先走原生 orca-ide upload，支援多個 --attach）
python3 $GW ask --fresh --attach /tmp/data.csv --prompt "分析這個檔案" --json

# 指定 Google 多帳號（/u/<N>/，或用環境變數 GEMINI_ACCOUNT_INDEX）
python3 $GW ask --account-index 1 --prompt "..." --json

# 2. 歷史對話
python3 $GW history --limit 20 --json
python3 $GW read --conversation <id> --out /tmp/conv.md --save-images /tmp/imgs --json

# 3. 生圖 → 原圖存 WSL
python3 $GW image --fresh --prompt "提示詞" --out-dir /tmp/gw_img --json

# 4. Deep Research（四段式狀態機）
python3 $GW deep-research start --prompt "研究題" --run-dir /tmp/dr --json
# → status: WAITING_PLAN_CONFIRM，計畫存在 /tmp/dr/plan.md；給使用者看過再 confirm
python3 $GW deep-research confirm --run-dir /tmp/dr --json
python3 $GW deep-research status --run-dir /tmp/dr --wait --timeout 900 --json
python3 $GW deep-research fetch --run-dir /tmp/dr --json   # → report.md + sources.json

# 5. 影片（注意額度！可 --wait 或之後 video-fetch）
python3 $GW video --fresh --prompt "影片提示" --out-dir /tmp/gw_vid --run-dir /tmp/dr_vid --json
python3 $GW video-fetch --run-dir /tmp/dr_vid --out-dir /tmp/gw_vid --json

# 6. 音檔轉錄（自動切割 >100MB；--resume 斷點續傳；zh-TW 逐字稿含時間戳/說話者）
python3 $GW transcribe /tmp/meeting.m4a --out /tmp/transcript.txt \
  --model hydrogen --thinking low --account-index 1 --json
```

所有子命令都支援 `--page <browserPageId>`（指定分頁）、`--new-tab`（開新分頁）、`--close-tab`（做完關掉）。預設重用已開的 gemini.google.com 分頁，**不搶使用者當前分頁焦點**。

## 完成判斷

- `ask`：`ok:true` + `result.text` 非空 → 拿 answer 結束。
- `image`：`ok:true` + `result.images[*].path` 檔案存在且 PNG/JPEG/WebP magic header 正確 → 把路徑給使用者。
- `deep-research start`：`status == "WAITING_PLAN_CONFIRM"` 且 `plan.md` 非空 → **停下來給使用者看 plan**，不要自動 confirm。
- `deep-research status`：`status == "COMPLETED"` 才能 `fetch`；fetch 檢查 `report.md`、`sources.json`。
- `video`：`status == "COMPLETED"` + `.mp4` 檔存在（ftyp header 已驗）；`GENERATING` → 之後 `video-fetch`，**不重送**。

## 實測狀態

| 流程 | 狀態 | 備註 |
|---|---|---|
| `check` / `history` | ✅ 實測 2026-12-01 | Orca 內嵌瀏覽器、zh-TW UI、Google Pro 帳號 |
| `ask`（模型 hydrogen + thinking low） | ✅ 實測 | 見下方實測紀錄 |
| `--attach` 本機檔上傳 | ✅ 實測 | 優先原生 `orca-ide upload`（Windows 端，100MB 直接傳）；無 orca-ide 時非 WSL 走 `orca upload`；最後才對 ≤10MB 走 60KB chunked eval 注入 |
| `transcribe`（15s .m4a，account-index 1） | ✅ 實測 | 原生 orca-ide 上傳＋zh-TW 逐字稿（說話者 A/B、台語註記）正確合併輸出 |
| `transcribe`（129.5MB／88m38s 會議錄音） | ✅ 實測 | `hydrogen+low` 自動切 2 段 ×62MB，全文 34,116 字、408s 完成；見實測紀錄 |
| `transcribe` 用 `neon`＋音檔 | ❌ 實測受阻 | `/u/1/` 帳號 5/5 次對話遭伺服器重設（`conversation_discarded`）；純文字 neon 問答正常→**轉錄請用 hydrogen** |
| `read` + `--save-images` | ✅ 實測 | 見實測紀錄 |
| `image` 原圖下載 | ✅ 實測 | createObjectURL tap → captured Blob → base64 分塊取出 |
| `deep-research start` | ✅ 實測（到 WAITING_PLAN_CONFIRM） | confirm/status/fetch 為同路徑 mock 測 + DOM 事實實測 |
| `video` / `video-fetch` | ⚠️ 未實測（省 Veo 額度） | onboarding fail-closed 與 GENERATING 持久化有 mock 測 |
| 單元測試 | ✅ 139 tests（mock OrcaClient） | `python3 -m unittest discover -s tests -v` |

### 實測紀錄（2026-12-01，zh-TW UI，Orca 內嵌瀏覽器）

| 項目 | 結果 |
|---|---|
| `check --json` | ok，正確回報 Orca CLI 路徑、登入帳號 `<已登入帳號>`（Google 會員方案）、picker=`Neon`、page_id |
| `history --limit 5` | ok，列出側欄對話（id/url/title，query 已剝除） |
| `read --conversation <conversation_id> --save-images` | ok，4 個 user-query、4 張 blob 圖全數以 canvas 抽取存 PNG（1408×768／1408×736，magic header 驗過、彼此內容不同） |
| `ask --fresh --model hydrogen --thinking low` | ok，Gemini 原樣回覆 `SMOKE_ASK_OK`，已驗證 picker label |
| `ask --attach <txt>` | ok，chunked base64 注入成功，chip 驗證通過；Gemini 正確讀出檔案內 `DF-7492-OK` |
| `image --fresh` | ok，`建立圖像` chip 驗證通過，原圖 1024×1024 PNG 存入 `--out-dir` |
| `deep-research start` | 流程 ok（DR chip 驗證、送出一次、`WAITING_PLAN_CONFIRM`、`state.json`/`plan.md` 落盤）；但當日 Gemini 伺服器回「已達負載上限」、hydrogen 回拒答——**計畫內容是 Gemini 端的拒答，非腳本問題**，plan.md 會如實記錄，使用者看過再決定是否 confirm |
| `ask` 續問（無 `--fresh`，接 <既有對話> 對話） | ok，`min_responses` 擋住舊 turn，正確回覆 `SMOKE_ASK_OK2` |
| `image --fresh`（第二輪驗證） | ok，createObjectURL tap 在 `--fresh` 導航後才裝，blob URL 配對成功，取回**原始 webp**（41KB，RIFF/WEBP header）非 canvas 重編碼 PNG |
| `transcribe /tmp/gw_test_15s.m4a --account-index 1 --model hydrogen --thinking low` | ok，85.8s 完成；原生 `orca-ide upload` 上傳 368KB 音檔、/u/1/ 帳號切換正確、zh-TW 逐字稿含「說話者 A/B」與台語註記輸出；`transcribe_state.json` 落盤 COMPLETED |
| `transcribe <實測長會議音檔.m4a>`（129.5MB／88m38s，`--max-mb 100 --account-index 1 --model hydrogen --thinking low`） | ok，PyAV stream-copy 自動均切 2 段（各 62.1MB／44m19s）→ 原生 orca-ide 上傳 → 全文 34,116 字（25,165 中文字）、408s 完成，44:18 切點無縫銜接 |
| `transcribe` 用 `neon`（low & high）＋音檔 | ❌ 5/5 次送出後對話遭伺服器重設回 `/app`（`conversation_discarded`），44-min 大檔與 3-min 小檔都一樣；同帳號 neon 純文字問答正常 → **音檔轉錄優先用 `hydrogen`** |

實測中修正並驗證的坑：③ 大檔 base64 經 `__gwExtractBuf` 分塊取出（200KB/次），webp 原檔不經 canvas 重編碼；① `input[type=file]` 要開「上傳與工具」選單後才會掛進 DOM；② 送出改為 `send_and_confirm` 單次點擊語意：按送出**最多一次**，之後輪詢 stop 鈕出現／composer 清空／responseCount +1 確認送達。頁面已在生成中會先擋下 `page_busy`（sent:false）；找不到送出鈕是 `send_failed`（sent:false，可重試）；若 click 已發出但逾時無法確認則是 `send_unconfirmed`（**sent:true，絕不重送**，改以 `read` 輪詢結果）。

**轉錄品質與穩定性（T3 實測結論）**：
- 44 分鐘單段在台語／多人搶話處容易出現單字逗號碎片；切短一點（`--max-minutes 10`～`15`）或用 `thinking high`，品質與斷句明顯更好。
- Gemini 網頁轉錄通常**不輸出 `[mm:ss]` 時間戳**（提示詞要求也不一定照做）；需要精確時間軸請改搭本地 Whisper。
- `OrcaClient` 已內建 Orca IME 輸入法暫時攔截的自動退避重試（`typing with an input method`，最多 5 次）；`wait_completion` 偵測到對話被重設回 `/app` 會快退 `conversation_discarded`（sent:true）不再乾等 900s。

## 已知的 DOM 事實（實測，zh-TW；English label 也支援）

- Composer：`role="textbox"`（`rich-textarea .ql-editor`）。`orca inserttext` 逐行插入＋`keypress Shift+Enter` 換行，**不會誤觸送出**；送出前回讀字數 ≥90% 才准按 `傳送訊息`。
- 模型選擇器：按鈕 `開啟模式挑選器`；`auto/hydrogen/neon/carbon` 對應 `自動/Fast/Thinking/Pro`。`思考程度` 子選單**只能 `orca hover`**（click 會關掉），再點 `低/中等/高`。選完驗證按鈕 label，不對就 fail-closed。
- 工具選單：`上傳與工具` → `建立圖像`（chip：`取消選取「圖片」`）、`建立影片`、**`更多工具` 只能 hover** → `Deep Research`（chip：`取消選取「Deep Research」`）。
- 完成訊號：`停止` 按鈕消失 **且** 最新 `model-response` 出現 `複製/答得好` 動作鈕，連續 2 次 poll 穩定。答案只從 `model-response .markdown` 讀，絕不讀 `document.body`。

## 踩雷與邊界情況

細節（JSON 輸出契約、Deep Research/Video 狀態機、錯誤碼表、疑難排解）→ `references/workflows.md`。
機器沒有 Orca 時的降級方案（chrome-use CLI）→ `references/chrome-use-fallback.md`。
