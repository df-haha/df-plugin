# Fallback：沒有 Orca 的機器 → chrome-use

> ⚠️ **降級方案 / 本機未實測**。`gemini_web.py` 的主路徑是 Orca 內嵌瀏覽器；
> 只有當目標機器沒有 Orca（例如純 Windows 環境）才走這條路。以下依
> `leeguooooo/chrome-use` 的 CLI 文件整理，實際跑一次之前都當未驗證。

## 前置

1. Windows 上安裝 `chrome-use` CLI（leeguooooo/chrome-use，npm/binary）。
2. Chrome Web Store 裝對應 extension，讓 CLI 能接管 Chrome tab。
3. Chrome 登入 Google 帳號並開著 `gemini.google.com/app`。

## 內建 Gemini 子命令

chrome-use 內建 Gemini 常用操作（cover ask / read / history）：

```powershell
chrome-use site gemini/ask "你的問題" --fresh true
chrome-use site gemini/read        # 讀目前對話最新回覆
chrome-use site gemini/history     # 側欄歷史對話
chrome-use site gemini/detail      # 對話明細
```

`gemini-web` 的 `check` ≈ 手動確認 Chrome 已登入 + `gemini history` 能列出東西。

## 沒有內建指令的部分（image / deep-research / video / attach）

用通用指令自己走 DOM，模式跟 Orca 相同：

```powershell
chrome-use snapshot -i      # interactive snapshot，拿元素 ref（@eN）
chrome-use click @e12       # 點擊
chrome-use hover @e7        # hover（子選單用！）
chrome-use eval "JS"        # 頁面 JS
```

對應表：

| gemini-web 概念 | chrome-use 做法 |
|---|---|
| 找按鈕 | `snapshot -i` → 依 name/role 挑 ref → `click`/`hover` |
| 模型/思考子選單 | 一樣：picker `click`，`思考程度`/`更多工具` **hover** |
| Composer 輸入 | `inserttext`/type 類指令逐行 + Shift+Enter，或直接 `eval` 寫入 |
| 附檔 | `eval` 注入 chunked base64 → `DataTransfer` → `input[type=file]`（同 Orca 路徑的 JS，可整段重用 `gemini_web.py` 裡的 JS 字串） |
| 完成偵測 | `eval` 跑 `JS_PAGE_STATE` 同款查詢：停止鈕消失 + `複製/答得好` 出現 |
| 圖片抽取 | `eval` 跑 captured-Blob / fetch / canvas 三段式，base64 分塊讀回 |
| 狀態機 | `state.json` 檔案格式照舊，用本地檔案保存 |

## 注意

- chrome-use 走的是**你自己的 Chrome profile**（跟 Orca 獨立 profile 不同），登入態以該 Chrome 為準。
- 同樣守則：`/mnt/c/` 禁令在 Windows 上對應「輸出路徑用本地目錄」；送出不重送；對話框 fail-closed。
- 真的要在無 Orca 機器跑 `gemini_web.py`，可以寫一個 `ChromeUseClient` 實作 `OrcaClient` 的同名方法（`snapshot/click/hover/eval/...`）注入 `GeminiSession`——架構已留好這個縫。
