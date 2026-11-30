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

- 存快照後會產生一張勾選頁（HTML），依專案分組、每列一句在做什麼；使用者勾完按「複製選擇結果」貼回，快照就只留勾選的，完整版備份在 `session-snapshots/full/`。重勾會從完整版重新篩。
- 復原時也可以用 `--mode restore` 產生勾選頁，篩選結果寫到 `session-snapshots/picked/`，原快照不動。
- 已在跑的 session 不會重複開。
- 已收尾的 session 不開回，只列出指令：下過 `/session-close` 的，以及只用來盤點／存快照／復原 session 的。
- 快照只有本人可讀（檔案 600、資料夾 700），因為會記錄啟動參數。
- 依原啟動參數復原（白名單旗標，如 `--dangerously-skip-permissions`、`--model`）；其他參數列出不帶。
- 只開回原本在 Orca、且路徑已登記在 Orca 的 session；其餘只列出指令。Windows Terminal 復原尚未支援。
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
- 盤點報告裡 `work` 欄一樣來自 transcript；`note` 不會有 Orca handle。

## 資料來源

`/proc`（Windows 改用 `Get-CimInstance Win32_Process`）、`~/.claude/sessions/<pid>.json`、`~/.claude/projects/**/<sessionId>.jsonl`、`~/.codex/sessions/**/rollout-*.jsonl`、`~/.codex/session_index.jsonl`、git metadata、`tmux list-panes`、`orca-ide terminal list --json`（Windows 為 `orca.exe`）。
