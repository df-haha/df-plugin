---
name: session-resume-inventory
description: 盤點目前開著的 Claude Code、Codex、tmux 與 Orca 工作階段（session），對應到 repo／worktree 與分支，說明即時狀態並產出精確的續接（resume）指令。觸發時機：使用者說「盤點 session」「開著哪些 session」「重開機前清單」「session inventory」「resume 指令」「有哪些 claude/codex 在跑」；關機前「存 session」「記錄 session」、開機後「復原 session」「把 session 開回來」「restore session」也觸發。不用於掃歷史待辦。
---

# Session Resume Inventory（Claude Code 版）

產出一份唯讀、重開機安全的盤點；關機前可另存快照，開機後依快照把沒在跑的 session 開回 Orca。
盤點過程中不得關閉、續接、改名或以任何方式變動任何 session；只有「復原」流程在使用者確認後會開新分頁。

## 一鍵執行

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/inventory.py"
```

`CLAUDE_PLUGIN_ROOT` 沒有值時，從本檔位置往上三層就是 plugin 根目錄（`plugins/session-resume-inventory/`，內含 `scripts/`）。

需求：Linux／WSL（讀 `/proc`）或原生 Windows（PowerShell 列程序；指令改用 `python`）、Python 3.9+；tmux 與 Orca 沒裝時該區自動略過。Windows 只看得到 Windows 側的 session，Codex 只認 `codex resume <id>` 啟動的，也查不到 session 在不在 Orca——報告的 Evidence 行會寫明。

腳本只讀 `/proc`（Windows 改用 `Get-CimInstance Win32_Process`）、`~/.claude/sessions/<pid>.json`、Claude transcript、Codex rollout、git metadata、`tmux list-panes`、`orca-ide terminal list --json`、`orca-ide agent list --json` 與唯讀開啟的 `~/.orca/agent-session-domain.db`（找 Agent 對話分頁背後的 session），輸出下方格式的報告。跑完後由 main loop 做兩件事：

1. **補 work 摘要**：腳本的 work 欄只是「起頭／最新」使用者訊息原文，不夠判斷時再讀該 transcript 尾段，改寫成一兩句「目標＋目前階段」。
2. **把完整報告放在最終回覆正文**（不要只留在 shell 輸出）。

## 關機前：存快照（先讓使用者勾要存哪些）

使用者說「存 session」「關機前記錄」時，照順序做，**不可跳過勾選頁**：

1. `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/inventory.py" --save`：照常印出盤點報告，並把所有 session 存到 `~/.claude/session-snapshots/<時間>.json`。記下報告尾端「已存快照」那行的路徑。
   - 快照除了此刻在跑的 session，也會從對話紀錄補收「上次快照之後開過又關掉」的 Claude session：上次快照之後有使用者親手打的訊息、沒下 `/session-close`、也不是只做 session 盤點的。報告尾端「已關但沒收尾的 session」那行列出補收幾個；回覆時照實轉述，不要只報在跑的數字。
   - 補收的 session 在快照裡標 `"status": "closed"`、`"recovered_from": "transcript"`。啟動參數與是否在 Orca 只有它出現在上一份快照時才知道；不知道時 `in_orca` 是 `null`。
   - 「上次快照」＝預設資料夾最上層 `saved_at` 最晚的那份（不看檔名；`--save PATH` 存到別處的不算）。`saved_at` 記這次盤點開始的時間。
   - 不補收：Orca bot（`~/.orca/bots/` 底下）、`claude -p` 無頭執行、只有壓縮摘要／背景通知／其他 session 或 plugin 傳來的訊息／排程（`/loop`）／「Orca restarted. Resume…」、子代理對話。第一次存快照（還沒有上次快照）不補收。目前只補收 Claude Code 的 session，Codex 不補收。
   - **開著的 Orca Agent 對話分頁**也算開著的 session（標 `"orca_chat"`）：這種分頁沒在回話時沒有程式，只看程式會漏。報告尾端「Orca Agent 對話分頁 N 個」那行要轉述。出現「⚠️ Agent 對話分頁這次沒查到，原因是…」時，照實告訴使用者這次沒算到這類分頁，請他對照 Orca 畫面上的對話分頁。
   - **上一份快照裡還沒開回的 session 會帶進來**（標 `"carried_since"`），直到它被開回（存檔時在跑或分頁開著）為止；下過 `/session-close` 的不帶。報告尾端「帶進這份 N 個」那行要轉述。這類 session 會一直累積，使用者不要了就在勾選頁取消勾選。對話紀錄檔已不在的不帶，尾端會列名字，照實轉述。
   - **分叉過的 session 看最新一代**：同一段對話被 Claude Code 換成新編號（新紀錄帶 `forkedFrom`），而且舊的之後沒再打字時，舊編號不補收、不帶下去；最新一代開著就照開著存，收尾了就整條不收，關著沒收尾就只收最新一代（標 `forked_from`）。尾端「已分叉成新 session 的舊 session」那行要轉述。
2. **寫摘要檔**：在 scratchpad 寫一份 JSON，鍵是 session ID 前 8 碼，值是 `{"proj": 專案顯示名, "st": 狀態, "desc": 一兩句白話}`。
   - `desc` 寫「在做什麼＋目前停在哪、等使用者什麼」，不放 session ID。同名的 session（例如兩個都叫 `ai-copilot-ef`）一定要寫出彼此的差異，頁面上不顯示 ID，使用者只能靠內容分辨。腳本的起頭／最新訊息不夠判斷時，讀該 transcript 最後一則助理回覆再改寫。
   - `st` 只能是 `wait`（等使用者決定）、`going`（進行中）、`done`（已收尾）。`done` 預設不勾。
   - 沒寫到的 session 會退回顯示最新一句使用者訊息；狀態是 busy／shell 的標「進行中」，其餘標「未分類」，兩者都預設勾選。
   - 不可復原的 session（沒有 ID 或對話紀錄）不會出現在勾選頁，篩過的快照也不會留它們；完整版在 `full/`。
3. `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/picker.py" build --mode save --snapshot <第 1 步的路徑> --notes <摘要檔>`，產生勾選頁 HTML（預設放在 `session-snapshots/picker/`）。
4. 打開勾選頁給使用者看：在 Orca 裡（`$ORCA_TERMINAL_HANDLE` 有值）且有 `~/.claude/scripts/orca-open-html.sh` 就用它開；否則把 HTML 路徑放在回覆正文，請使用者自己開。回覆裡說明：勾好按「複製選擇結果」，把文字貼回來。
5. 使用者貼回後，把貼上的文字原樣寫進 scratchpad 的文字檔，跑 `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/picker.py" apply --mode save --snapshot <第 1 步的路徑> --from-text <文字檔>`。快照就只留勾選的，完整版備份在 `session-snapshots/full/`；使用者改主意就重跑第 3～5 步，`build` 與 `apply` 都會從完整版重新列、重新篩，之前沒勾的也能再勾回來。使用者按「全不選」匯出（「要存 0 個」）時，快照會存成空的，開機後不會開回任何 session。
6. 回覆時轉述「已篩選快照」那行、保留幾個，以及重開機警告（busy／shell 的 session 會中斷當前那一輪）。

勾選頁的匯出文字每列帶 session ID 前 8 碼，同名 session（例如兩個都叫 `ai-copilot-ef`）靠它區分。對不到或對到多筆時 `apply` 會停下來，請使用者重新匯出。

## 開機後：復原到 Orca

使用者說「復原 session」時，照順序做，**不可跳過第 3 步的確認**：

1. `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/restore.py"`（預設只預覽，取最新快照；指定用 `--snapshot <path>`）。只開某個 repo 的就加 `--repo <資料夾名>`（可重複，不分大小寫，比對整段資料夾名）；只開指定 session 就加 `--sid <id>`。
2. 若輸出「Orca 沒在跑或連不上」：跑 `restore.py --open-orca` 啟動 Orca（失敗就請使用者手動打開 Orca），再回第 1 步。
3. 把預覽計畫完整貼在回覆正文，問使用者是否開啟「要在 Orca 開回的 session」那一區。
4. 使用者確認後才跑 `restore.py --apply`，並沿用第 1 步的 `--snapshot`／`--repo`／`--sid`（少帶會開到使用者沒確認的 session），回報每個分頁的 ✅／❌ 與 terminal handle。

使用者說要「挑」「選」哪些開回時，改用勾選頁：照存快照的第 2～4 步，`build` 改 `--mode restore`；貼回後跑 `picker.py apply --mode restore --from-text <文字檔>`，它會把結果寫到 `session-snapshots/picked/` 並印出路徑（原快照不動），再用 `restore.py --snapshot <該路徑>` 走上面第 1、3、4 步。

復原規則（腳本已實作）：
- **已在跑的 session 一律略過**：同時比對 session 狀態檔、程序啟動參數裡的 `--resume <id>`、開著的 Orca Agent 對話分頁；停在信任確認畫面的分頁也算已在跑，不會開第二份。對話分頁已關的會開成終端機分頁，預覽標「原本是 Orca Agent 對話分頁」。復原當下查不到對話分頁時，原本是對話分頁的 session 不自動開、只列指令，預覽會印出原因。
- **已收尾的 session 不開回**，列在「已收尾、不開回」區並附 resume 指令，使用者要開再手動開：
  - 下過 `/session-close`：Claude 對話紀錄裡有使用者打的 `/session-close` 指令（只認真正的指令紀錄，貼上的內容裡出現同樣字樣不算）或 `Skill(session-close)` 呼叫；Codex 是使用者訊息以 `$session-close`／`/session-close` 開頭。不看 `.jsonl.close` 記號檔（背景採集完就會消失）。
  - 只做 session 盤點／存快照／復原：用過本 skill（`/session-resume-inventory`、`Skill`、Codex 的 `$session-resume-inventory`，或跑 `inventory.py`／`restore.py`），且使用者打的每句話都只由 session 管理字眼組成（「存session」「復原 session」「關機前記錄」「重開機前清單」「開著哪些 session」「有哪些 claude/codex 在跑」「resume 指令」這類，20 字以內）。Claude 與 Codex 都適用。打過其他斜線指令（`/model`、`/clear`、`/compact` 除外）、貼過內容、跑過 `!` 指令，或做過任何別的事，就照常開回；讀紀錄出錯時也照常開回。
- **照原啟動參數復原**：`--dangerously-skip-permissions`、`--model` 等白名單旗標會帶回 resume 指令；白名單外的參數列為「未保留參數」讓使用者自己判斷。
- **只開回原本就在 Orca、且路徑已登記在 Orca 的 session**（以 worktree `id:` 指定位置）。路徑沒登記的只列出指令，**不自動 `orca repo add`**；原本不在 Orca 的（terminal／tmux）目前只列出指令，由使用者手動開。
- **由對話紀錄補收、原本在哪開的不確定（`in_orca: null`）**：資料夾是 Orca 已登記的 worktree 就推定開在 Orca，預覽逐筆標「推定開在 Orca（由對話紀錄補收，原本在哪開的不確定）」；向使用者確認時要把這幾筆點出來。舊快照沒有 `in_orca` 欄位的項目照舊列為手動開。
- 沒帶 `--dangerously-skip-permissions` 的 session 開在未信任的資料夾時，Claude 會先停在信任確認畫面，提醒使用者到該分頁按確認。

## 邊界

- 優先用官方 CLI 與本機狀態，不用 computer-use／GUI 控制，除非使用者本輪授權。
- 「OS process 活著」「有持久化 transcript」「Orca terminal 存在」是三件不同的事，要交叉核對，不能混成一個狀態。
- 計算頂層 session 時排除 helper process：MCP server、browser host、`osc52-tap` 這類 wrapper、`claude --output-format stream-json`／`-p` 的無頭呼叫、`codex-code-mode-host`、`codex app-server/exec`、guardian 與 subagent thread。
- 盤點報告裡的 resume 指令不得帶 `--dangerously-skip-permissions`、`--yolo` 等旗標，除非使用者明確要求；復原流程依快照記錄的原啟動參數帶回（見上方「復原規則」）。
- 有精確 session ID 時不用 `--last`。
- 本 session 自己會以 `busy` 出現在清單中，屬正常。

## 盤點流程（腳本已實作；腳本失效時依此手動做）

1. 用 `claude --help`、`codex resume --help` 確認本機 CLI 語法。
2. 掃主機 process：PID、PPID、啟動時間、TTY、command line、`/proc/<pid>/cwd`、環境變數 `ORCA_TERMINAL_HANDLE`／`ORCA_WORKTREE_ID`。
3. 每個 Claude Code 主 process：讀 `~/.claude/sessions/<pid>.json` 取 `sessionId`／`cwd`／`name`／`status`；`~/.claude/projects/*/<sessionId>.jsonl` 存在才給 resume 指令。
4. 每個 Codex 主 process（vendor 下的 `codex` 原生執行檔，非 node wrapper）：
   - 優先用 `codex resume <id>` 參數裡的 ID；否則讀 `/proc/<pid>/fd` 找開啟中的 `~/.codex/sessions/**/rollout-*.jsonl`，第一行 `session_meta` 的 `thread_source` 為 `user` 且無 parent 才算頂層。
   - 名稱查 `~/.codex/session_index.jsonl` 的 `thread_name`。
   - 沒有 rollout 的 TUI 列為 `empty / not resumable`，不捏造 resume 指令。
   - 需要查 `~/.codex/state_5.sqlite` 而沒有 `sqlite3` 時，用 Python `sqlite3` 模組以 `file:...?mode=ro` 唯讀開啟，不為盤點安裝套件。
5. 每個 cwd：確認路徑存在；Git repo 用 `git branch --show-current` 取分支，比對 `--absolute-git-dir` 與 `--git-common-dir` 區分 linked worktree 與主 checkout。
6. Orca：Linux／WSL 只用 `orca-ide`（不信任裸 `orca`，Linux 上常是 GNOME 螢幕閱讀器）；原生 Windows 用 Orca 桌面版附的 `orca.exe`。先 `orca-ide status` 與 `orca-ide terminal list --help` 確認語法再用；指令失敗就記下錯誤、停止呼叫 Orca，改用 process 環境變數＋Git 佐證，並標「Orca CLI 驗證不可用」。
7. 報告前對所有 PID、transcript、rollout、路徑、分支再做一次存在檢查，數字一律以這次快照為準。

## 狀態說明（放在表之前）

Claude：
- `idle`：活著、等輸入。**不代表任務完成**。
- `busy`：正在處理 turn／用工具／輸出中，重開機會中斷。
- `shell`：在等 shell 指令，對話可續接但 process／watcher 不會自動恢復。

Codex：
- `active`：正在處理本次請求的 session。
- `open`：頂層 process 活著且可持久續接。
- `empty / not resumable`：介面在但找不到持久化的使用者 session。

## 輸出格式

純文字友善的階層清單，**不用 Markdown 表格**。排序：

1. 以完整絕對路徑分組並排序。
2. 同一路徑內依 runtime 固定順序：`Claude Code`、`Orca Agent 對話分頁（Claude）`、`Codex`、`tmux`、`Orca`（沒有的就省略標題）。
3. 同一 runtime 內有名稱的依名稱排序，未命名的排後面、依 session ID 或 handle 排序。

```text
Snapshot: 時間
Counts: 各 runtime 數量
Evidence: 資料來源

# /absolute/repo/path

Branch: branch-name

## Claude Code

- session-name — idle
  - session ID: full-session-id
  - resume: claude --resume full-session-id
  - work: 目標與目前階段
  - note: PID、多 process 共用、Orca handle、重開機敏感指令

## Orca Agent 對話分頁（Claude）

- session-name — done／working／waiting（Orca 回報的狀態）
  - session ID: full-session-id
  - resume: claude --resume full-session-id
  - work: 目標與目前階段
  - note: 分頁開著、沒有常駐程式；Orca 編號

## Codex

- session-name — open
  - session ID: full-session-id
  - resume: codex resume full-session-id
  - work: 目標與目前階段

## tmux

- tmux-session pane-id (前景指令)

## Orca

- terminal-title — connected
  - handle: full-terminal-handle
  - work: 用途或 empty / not resumable

重開機警告：列出所有 busy／shell session 與重開後要檢查什麼
⚠️ Agent 對話分頁這次沒查到，原因是…（只有查不到時才有這行）
```

格式要求：
- 完整絕對路徑、完整 session ID、完整 Orca handle。
- resume 行只能是 `claude --resume <id>` 或 `codex resume <id>`，不含 `cd`、旗標或路徑。
- 非 Git 目錄標 `Branch: 非 Git repo`。
- 同一 session ID 有多個 live process 時只列一次，note 列出所有 PID。
- 已承載 Claude／Codex 的 Orca terminal 只記在該 session 的 note，Orca 區只列其他 terminal，避免重複。
- Agent 對話分頁正在回話時也有程式，這時只列在 `Claude Code` 區；Orca bot（`~/.orca/bots/` 底下）與 Codex 對話分頁不列，數量寫在 Evidence 行。

## 證據標準

註明使用的資料來源；任何來源不可用時，受影響欄位標 `尚未驗證`，不得用推論補。
