# gemini-web

透過 Orca 內嵌瀏覽器驅動**已登入 Google Pro 帳號**的 Gemini 網頁版（`gemini.google.com`），把七大流程包成一條 stdlib-only 的 Python CLI：

| 流程 | 命令 |
|---|---|
| 問答＋模型/思考切換（auto/hydrogen/neon/carbon × low/medium/high） | `ask` |
| 歷史對話 | `history` / `read`（可存 md、可抓圖） |
| 生圖＋下載**原圖**（非截圖） | `image --out-dir` |
| Deep Research（計畫確認 → 研究 → 取報告四段式狀態機） | `deep-research start/confirm/status/fetch` |
| 上傳本機檔案（原生 orca-ide upload 優先，WSL/Windows 路徑皆可） | 各命令 `--attach` |
| 影片生成（onboarding fail-closed、GENERATING 可續傳） | `video` / `video-fetch` |
| 音檔轉錄（>100MB 自動切割、斷點續傳、zh-TW 逐字稿） | `transcribe` |
| Google 多帳號切換（`/u/<N>/`） | 各命令 `--account-index` |

## 硬規矩

- 輸出只寫 WSL 路徑，`/mnt/c/` 一律 `forbidden_output_path`。
- Prompt 只送一次；送出後 timeout 不重送，改用 `read` / `video-fetch`。
- 升級/登入/同意對話框不自動點 → `blocked_by_dialog`。
- Deep Research 預設停在 `WAITING_PLAN_CONFIRM` 給人看計畫。

## 安裝

### Claude Code

```bash
claude plugin install gemini-web@df-haha-plugins
```

### Codex

```bash
codex plugin add gemini-web@df-haha-plugins
```

## 快速開始

```bash
GW=plugins/gemini-web/skills/gemini-web/scripts/gemini_web.py
python3 $GW check --json                                    # 環境/登入檢查
python3 $GW ask --fresh --model hydrogen --prompt "你好" --json
python3 $GW image --fresh --prompt "..." --out-dir /tmp/img --json
python3 $GW deep-research start --prompt "..." --run-dir /tmp/dr --json
python3 $GW transcribe /tmp/mt.m4a --out /tmp/tr.txt --account-index 1 --json
```

詳細旗標、JSON 契約與錯誤碼：`skills/gemini-web/references/workflows.md`。
無 Orca 機器的降級方案：`skills/gemini-web/references/chrome-use-fallback.md`。

## 測試

```bash
python3 -m unittest discover -s tests -v    # 139 tests，mock OrcaClient，不需要瀏覽器
```

License: MIT
