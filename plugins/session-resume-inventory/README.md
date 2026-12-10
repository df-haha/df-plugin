# session-resume-inventory

重開機或交接前，盤點目前開著的 Claude Code、Codex、tmux 與 Orca 工作階段（session）：對應到 repo／worktree 與分支、說明即時狀態（idle／busy／shell／open），並產出精確的 `claude --resume <id>`／`codex resume <id>` 指令。

盤點全程唯讀：不關閉、不續接、不改名任何 session。

另有關機前存快照、開機後把沒在跑的 session 開回 Orca 的復原流程（預設只預覽，確認後才開分頁）。

## 安裝

```bash
claude plugin install session-resume-inventory@df-haha-plugins
```

## 使用

自然語言觸發即可：「盤點 session」「重開機前清單」「有哪些 claude/codex 在跑」。

也可直接跑腳本：

```bash
python3 plugins/session-resume-inventory/scripts/inventory.py
```

## 關機前存快照、開機後復原

```bash
python3 plugins/session-resume-inventory/scripts/inventory.py --save   # 存到 ~/.claude/session-snapshots/
python3 plugins/session-resume-inventory/scripts/picker.py build --mode save --notes notes.json  # 產生勾選頁
python3 plugins/session-resume-inventory/scripts/picker.py apply --mode save --from-text pick.txt # 只留勾選的
python3 plugins/session-resume-inventory/scripts/restore.py            # 預覽要開回哪些
python3 plugins/session-resume-inventory/scripts/restore.py --apply    # 確認後在 Orca 開分頁
python3 plugins/session-resume-inventory/scripts/restore.py --open-orca  # Orca 沒開時先啟動
python3 plugins/session-resume-inventory/scripts/restore.py --repo omPOS --apply  # 只開某個 repo 的（資料夾名，可重複；也可 --sid <id>）
```

Linux 上預設用 Orca 的 WSL 執行環境 CLI（`~/.orca/cli/bin/orca-ide`，它連得上才用），否則用 PATH 上的 `orca-ide`；要指定就設 `ORCA_IDE_CLI=<路徑>`。

- 盤點與存快照都會算進「開著的 Orca Agent 對話分頁」（在 Orca 的 Agent 聊天畫面開的 Claude session）。這種分頁沒在回話時沒有常駐程式，只看程式清單會漏掉。規則：
  - 哪些分頁開著：`orca-ide agent list --json` 裡 `kind` 是 `chat` 的項目。分頁背後的 Claude session ID：以唯讀方式讀 Orca 的資料庫 `~/.orca/agent-session-domain.db`（`agent_session_records` 裡最後一個 provider handle），不寫入。
  - 不列：Orca bot（`~/.orca/bots/` 底下）、Codex 的對話分頁、還沒有對話紀錄的分頁。
  - 快照裡標 `"orca_chat": <Orca 編號>`、`"in_orca": true`。啟動參數只有它出現在上一份快照時才知道，否則留空（Orca 自己帶的權限設定不轉成旗標）。
  - 讀不到時（不在 Orca 環境、Orca CLI 失敗、資料庫不在／被鎖／結構對不上、Windows）照舊盤點與存檔，報告尾端多一行「⚠️ Agent 對話分頁這次沒查到，原因是…」。
  - 復原時開著的對話分頁算「已在跑」，不會再開一份；分頁已關的會開成終端機分頁（`claude --resume`），預覽逐筆標「原本是 Orca Agent 對話分頁」。復原當下查不到對話分頁時，這類 session 不自動開、只列指令（分頁可能還開著，避免開出第二份），並印出查不到的原因。
- 存快照時，上一份快照裡「還沒開回」的 session 會帶進新快照（標 `"carried_since": <第一次被帶下去時的上一份快照時間>`），一直帶到它被開回為止。規則：
  - 「開回了」＝存檔那一刻它在跑（有程式，或是開著的 Agent 對話分頁）；這時它照開著的 session 存，`carried_since` 拿掉。之後再關掉、沒收尾，下一次存檔又會被帶下去。
  - 不帶：下過 `/session-close` 或只做 session 盤點的、勾選頁上沒勾的（只讀勾選後的快照本身，不讀 `full/` 備份）、沒有 session ID 的。
  - 對話紀錄檔已經不在的不帶（`--resume` 接不回），存檔尾端「對話紀錄檔已不在、不再帶下去的 session」那行列出名字。
  - 會累積：沒開回也沒收尾的 session 會一直留著，沒有自動到期。要清掉就在勾選頁取消勾選，或在該 session 下 `/session-close`。
- 分叉過的 session：Claude Code 有時會把同一段對話換成新的 session 編號接著寫（壓縮或 `--resume` 時都看過），新對話紀錄開頭幾行帶 `forkedFrom.sessionId` 指回舊編號，也可能再分叉好幾代。新 session 開始之後，使用者沒有再回舊 session 打字，才算新的接手；舊的分叉後還有人用，就當成各自獨立的兩個 session。存檔時，補收與帶下去的舊 session 只要有接手的新 session，就不收舊的，改看最新一代：
  - 最新一代開著：照開著存，舊的不收。
  - 最新一代下過 `/session-close` 或只做盤點：整條都不收。
  - 最新一代也關著沒收尾：只收最新一代（標 `"forked_from": <舊編號>`，啟動參數與是否在 Orca 沿用舊列）。
  - 一個舊 session 分出好幾支（真實紀錄 55 次分叉裡有 2 次）：使用者在裡面打過字的支，各自照上面三條判斷；沒人打過字的支只是同一段對話被重新開過，只算最新那一支，而且有打過字的支時就不算。
  - 存檔尾端「已分叉成新 session 的舊 session」那行列出 `舊編號→新編號`。
  - 只讀對話紀錄前 10 行找分叉關係，而且只看這些 session 開始之後還有寫入的檔案。
  - 勾選頁在名稱後面標「<日期> 的快照起還沒開回」，復原預覽也標同一句。
- 存快照時，也從對話紀錄補收上次快照之後開過又關掉、沒下 `/session-close` 的 Claude session（標 `recovered_from: transcript`）。規則：
  - 起算點是「上一份快照」的 `saved_at`：只看預設資料夾 `~/.claude/session-snapshots/` 最上層的快照，取 `saved_at` 最晚且有效的那份，不看檔名。用 `--save PATH` 存到別處的快照不算上一份；`saved_at` 記的是這次盤點開始的時間。
  - 第一次存快照（預設資料夾裡還沒有快照）不補收。
  - 「有使用者對話」：紀錄有來源欄位時照欄位判斷。來源欄位有兩種寫法：`turnOrigin`（如 `task_notification`）和 `origin.kind`（如 `task-notification`），兩個都看、底線和連字號視為相同。背景通知、其他 session 傳來的訊息、plugin 送的訊息（ctx-handoff 與它觸發的 `/clear`）、排程（`/loop`）、自動接續、`claude -p` 無頭執行都不算；Orca 重啟後自動送的「Orca restarted. Resume…」也不算。貼上的內容、斜線指令、`!` 指令都算。舊格式沒有來源欄位的才用「以 `<` 開頭就不算」。壓縮摘要不算。
  - 不補收：Orca bot（`~/.orca/bots/` 底下）、子代理對話、只做 session 盤點的 session。
  - 啟動參數與原本在不在 Orca 只有 session 出現在上一份快照時才知道（勾選過的快照會用同一次存檔的 `full/` 備份）；不知道時參數留空、`in_orca` 記 `null`。
  - 已知限制：目前只補收 Claude Code 的 session，Codex 不補收。Orca 派工時給的開場提示和使用者在 Orca 對話介面打的第一句話，紀錄欄位完全相同（都是 `turnOrigin: sdk`、`entrypoint: orca`、第一輪），分不開，兩者都算使用者對話。
- 存快照後會產生一張勾選頁（HTML），依專案分組、每列一句在做什麼；使用者勾完按「複製選擇結果」貼回，快照就只留勾選的，完整版備份在 `session-snapshots/full/`。重勾會從完整版重新篩。
- 復原時也可以用 `--mode restore` 產生勾選頁，篩選結果寫到 `session-snapshots/picked/`，原快照不動。
- 已在跑的 session 不會重複開。
- 已收尾的 session 不開回，只列出指令：下過 `/session-close` 的，以及只用來盤點／存快照／復原 session 的。
- 快照只有本人可讀（檔案 600、資料夾 700），因為會記錄啟動參數。
- 依原啟動參數復原（白名單旗標，如 `--dangerously-skip-permissions`、`--model`）；其他參數列出不帶。
- 只開回原本在 Orca、且路徑已登記在 Orca 的 session；其餘只列出指令。Windows Terminal 復原尚未支援。
- 已知限制：這一版之前存的舊快照，如果裡面有已經換過編號的舊 session，復原時仍會開回換編號前的那份；重新存一次快照就不會。
- 已知限制：沿用的啟動參數可能帶 Orca 的 `--plugin-dir ~/.orca/claude-agent-view/<雜湊>/…`，Orca 改版後這個路徑可能不存在，`--resume` 會不會失敗沒有驗證。
- 由對話紀錄補收、原本在哪開的不確定（`in_orca: null`）的 session：資料夾是 Orca 已登記的 worktree 就推定開在 Orca，預覽裡逐筆標「推定開在 Orca（由對話紀錄補收，原本在哪開的不確定）」，確認後 `--apply` 會開；資料夾沒登記的只列出指令。舊快照裡沒有 `in_orca` 欄位的項目照 1.5.0 列為手動開。
- Windows 的快照查不到 session 原本在不在 Orca，所以只要 session 的資料夾是 Orca 已登記的 Windows worktree 就開回；不在 Orca 的只列指令。Windows session 不會開進 WSL 的 worktree。

## 測試

```bash
cd plugins/session-resume-inventory && python3 -m unittest discover -s tests
```

## 需求

- Linux／WSL（讀 `/proc`）或原生 Windows（PowerShell 列程序）；macOS 不支援
- Python 3.9+
- tmux、Orca（Linux 用 `orca-ide`；Windows 用 Orca 桌面版附的 `orca.exe`）為選配，沒裝時該區自動略過

### Windows 的差異

- 只看得到 Windows 這一側開的 session；WSL 裡的要在 WSL 跑本工具。
- Codex 只認 `codex resume <id>` 啟動的 session；直接 `codex` 開的 TUI 查不到它在寫哪個 rollout，列為 `empty / not resumable`。
- 讀不到程序的環境變數，所以不知道 session 原本在不在 Orca（復原規則見上）。
- 不查 Orca Agent 對話分頁；報告尾端會印「⚠️ Agent 對話分頁這次沒查到」。
- 盤點報告裡 `work` 欄一樣來自 transcript；`note` 不會有 Orca handle。

## 資料來源

`/proc`（Windows 改用 `Get-CimInstance Win32_Process`）、`~/.claude/sessions/<pid>.json`、`~/.claude/projects/**/<sessionId>.jsonl`、`~/.codex/sessions/**/rollout-*.jsonl`、`~/.codex/session_index.jsonl`、git metadata、`tmux list-panes`、`orca-ide terminal list --json`（Windows 為 `orca.exe`）、`orca-ide agent list --json`、`~/.orca/agent-session-domain.db`（唯讀開啟）。
