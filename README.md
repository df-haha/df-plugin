# Claude/Codex Plugins Marketplace

自訂 Claude Code / Codex plugins 集合。

## Claude Code 安裝方式

```bash
claude plugin marketplace add df-haha/df-plugin
```

## 安裝 plugin

```bash
claude plugin install first-principles
```

安裝決策知識庫工具組：

```bash
claude plugin install decision-wiki
```

安裝後可使用 `setup-decision-wiki` 安裝或升級決策 Wiki，並以 `save-decision` 將已定案的決策建立為可審查草稿。

## Codex 安裝方式

從本 repo root 加入本地 marketplace：

```bash
codex plugin marketplace add ./
```

然後在 Codex CLI 內開 `/plugins`，從 `df-haha Plugins` 安裝任一 plugin；Codex marketplace 目前列出 21 個 plugins。安裝後可在 `/skills` 或以 `$<skill-name>`／自然語言觸發各 skill。`markitdown` 也已補上 Codex skill；它首次使用若未安裝 CLI，會先要求安裝授權。

## Insane Review 與 Deep Research

Claude Code 安裝後可使用 `/insane-review` 與 `/insane-research`：

```bash
claude plugin install insane-review@df-haha-plugins
```

Codex 安裝後可使用 `$insane-review` 與 `$insane-research`，也可用自然語言觸發：

```bash
codex plugin add insane-review@df-haha-plugins
```

Deep Research 會使用已登入的 ChatGPT 訂閱網頁，不使用 OpenAI API 額度。每次即時瀏覽器操作仍需當次明確授權。

## 可用 Plugins

| Plugin | 說明 |
|--------|------|
| **first-principles** | 第一性原理思考框架 — 基於 Elon Musk 的第一性原理方法論，自動拆解問題到最基本的事實與假設 |
| **markitdown** | 使用 Microsoft MarkItDown 將 PDF、PPT、Word、Excel 等檔案轉換為 Markdown |
| **deep-research-ryan** | 多階段深度研究引擎 v2.0.0 — 廣度掃描→深度搜索→多輪辯論+Judge→報告合成（Merge）→引用驗證→三閘門品質檢查（QG），8 種研究類型；Workflow 編排自動調度 subagents；跨平台（Windows/macOS/Linux）（by [Ryan](https://github.com/anthropics/claude-code/tree/main/.claude/skills/deep-research)） |
| **insane-review** | 使用已登入的 ChatGPT 訂閱網頁執行 GPT Pro 程式審查與 Deep Research。Claude Code 提供 `/insane-review`、`/insane-research`；Codex 提供 `$insane-review`、`$insane-research`，並可將完成報告與來源擷取回本機。 |
| **fact-check** | 文檔事實查核系統 — 5 層查證架構，支援實體、技術、數據、人物、論述的交叉驗證（by [Ryan](https://github.com/anthropics/claude-code/tree/main/.claude/skills/deep-research)） |
| **daily-work-log** | 跨專案工作日誌產生器 — 掃描 Claude Code / Codex / Gemini session，首次使用引導設定，產出 markdown 日誌並透過 **df-graph**（雲端 Graph，OS 無關）建草稿寄出 |
| **ai-review** | AI 二次審查與技術討論 — 使用 Codex / Antigravity（agy）/ Claude Code CLI 讀取目前 repository 後，對程式碼/計畫/技術決策進行獨立審查或合作式討論，支援單審或 Codex+Agy 雙重對審；reviewer 依宿主選擇（Claude Code 宿主預設 Codex，可 `--model`/`--effort`，未指定吃 `~/.codex/config.toml`；Codex 宿主預設 Claude `claude-opus-4-6[1m]` + max effort）、Agy 預設 `3.5-flash`；Claude Code 可用 `/ai-review`，Codex 用 `$ai-review` / `/skills` 觸發 |
| **evaluate-business-idea** | 五維深度系統評估框架 — 為軟體/SaaS/服務點子打分，判定深度系統 vs 免洗系統，含市場/GitHub/法規調查 SOP 與 idea 資料夾模板 |
| **handoff** | 跨 session 複雜任務交接 — 自動從本次對話收集 commit / 決策共識 / 待辦 / 相關 memory，產出結構化 handoff prompt 並落盤至 `~/.claude/handoffs/`，過程中呼叫 Codex CLI 對草稿做最後一道把關（只挑實質影響的問題），含自我清理段落避免堆積 |
| **om-daily-work-log** | OM 營運部雙向 async coaching loop（員工只裝這一個，自給自足）— 屬下端日誌偵測主管催辦信、用 CC 查 git/spec/tasks 後在 HTML anchor 區塊回覆；主管端產澄清問題卡 compose/reply 寄出，下次 /hi 解析閉環。日誌/寄信 vendored，無須額外裝 plugin。**前置**：Python 3.8+ + **df-graph** plugin（純雲端 Graph，OS 無關，取代舊的 Windows + Outlook Desktop + outlook-local；對 Claude 說「df-graph setup」裝），再說「work-log setup」跑 onboarding。註：教練卡片 reply 寄送仍在從 COM 遷移中 |
| **coolify-deploy** | Coolify（自架 PaaS）+ Docker Compose 部署規則 skill — compose 撰寫、Dockerfile、env/機密、SERVICE_URL magic env、Adminer/Seq 選配服務、部署流程、回滾、網域/TLS，整條 CD 生命週期的調和規則 |
| **df-graph** | Microsoft 365 / Graph MCP server（信箱 + 行事曆 + 人員）— 純雲端 Graph API、**OS 無關**、每人一次 device-code 登入，取代需 Windows + Outlook Desktop 的 COM 方案。無狀態、id-based、讀取零淨化。是 `daily-work-log` / `om-daily-work-log` 信箱讀寫的後端。啟用後對 Claude 說「df-graph setup」跑 onboarding（`claude mcp add df-graph --scope user`→device-code 登入→selftest）。上游 [dfroy00/df-graph](https://github.com/dfroy00/df-graph)（vendored，by 宗霖） |
| **decision-wiki** | Git-first 決策知識庫工具組 — **setup-decision-wiki** 安裝或升級可審查的決策 Wiki；**save-decision** 將已明確定案的 repository 決策建立為草稿。支援 Claude Code 與 Codex。 |
| **ruling-ledger** | 裁決帳本 — 每個 repo 一本帳本記錄立場裁決（採用／打掉／待裁）。索引 `docs/裁決帳本.md` 永遠載入、詳情 `docs/裁決/R-NNNN.md` 碰關鍵字才讀；`/ledger check` 掃白名單檔與草稿（含 pptx/docx）抓「被打掉的概念復活」，累計復活自動提議升層進硬禁區。Claude 只提議、使用者確認才寫；立場句不進 CLAUDE.md。與 **decision-wiki** 互補：decision-wiki 記「採用」的架構決策，ruling-ledger 記「打掉」的立場並防復活。改編自 Sophia 的 sophia-plugins。 |
| **pilotfish-parallel** | Codex-only 並行工作程序 — 將 2–3 個互不依賴、路徑不重疊的 repository 工作放進隔離 Git worktree 並行執行，以 fail-closed（失敗即整批停止）方式整合，最後由 fresh verifier（全新上下文驗證器）裁決。 |
| **codex-image** | 用 Codex CLI 內建 `image_gen` 生圖 — 走 codex 帳號額度，不需額外 OpenAI / Stability API key。含 **codex-image-setup**（跨平台環境偵測：Windows / WSL / linux / darwin，寫 `${CODEX_HOME:-$HOME/.codex}/codex-image.local.md`）、injection-safe 的 Node `spawn` 呼叫（argv + stdin，`shell:false`）、反 code-drawing（禁止 LLM 改用 PIL/matplotlib 重繪）驗收與 chroma-key 去背透明流程。支援 Claude Code 與 Codex。 |
| **hermes-exchange** | Hermes／Telegram 輕量通知 relay。Hermes 使用者可安裝 bundled runtime；其他 agent/runtime 不必用同一 plugin，只要實作 `HERMES_NOTIFY/1`、sender ID＋username 白名單與「收件只進 owner inbox」安全邊界即可互通。另有預設關閉、綁定固定 repository alias 的 Claude Code／Codex 執行層。 |
| **session-resume-inventory** | 重開機／交接前的 session 盤點 — 列出開著的 Claude Code、Codex、tmux 與 Orca 工作階段，依 repo／worktree 與分支分組、說明即時狀態（idle／busy／shell／open），並產出精確的 `claude --resume <id>`／`codex resume <id>` 指令（盤點唯讀）。另可關機前存快照、開機後把沒在跑的 session 開回 Orca（預覽確認後才開、已在跑的不重開）。Linux／WSL 與原生 Windows 都能跑。 |
| **gpu-cloud-finetune** | 租雲端 GPU 的實戰手冊 — Colab CLI／gputw.ai／RunPod 三平台的開機、傳檔、停機與踩坑表；Hugging Face 釘版下載、vLLM 公平測模型、Unsloth QLoRA 微調、FP8／4-bit／GGUF 量化；三條互相獨立的停機保險（dead-man），避免機器空轉扣錢、結果丟失。附 API 腳本範本（金鑰只讀環境變數）。支援 Claude Code 與 Codex。 |
| **workhub-inbox** | 外部待辦同步進 Work Hub（PM 系統）個人待辦收件匣 — v1 接 **daily-agenda** 從 LINE／Outlook 信件／行事曆整理的待辦；寫入全程由腳本直接呼叫 Work Hub MCP 端點、不經 AI（待辦標題屬不可信內容）；預設試跑、`--apply` 才寫入並有單次上限；以來源＋去重鍵判斷，重跑不重複；agenda 標完成時 PM 跟著勾完成，使用者在 PM 改的內容不會被覆蓋。需 Node 22+。 |
| **devin-cli** | 把工作派給 Devin CLI（`devin -p` 非互動模式）— 寫 code、修 bug、code review、偵察問答四種模式（`ask`／`review`／`edit`／`code`），各自綁定權限與預設模型。包裝腳本 `devin-run.sh` 固定帶安全旗標、存回覆與完整紀錄（含 token 用量），並把靜默失敗轉成明確結束碼：有步驟被拒（3）、沒有回覆（4）、唯讀模式卻改了檔（5）、`.git` 設定或 hooks 被改（6，之後先別跑 git）、git 狀態判讀不了而未執行（7）、逾時（124）。工作區信任檢查預設保留，自己的 repo 才加 `--trust` 略過。附固定禁令段（禁 MCP、禁 commit／push、禁碰機密檔）、模型代號速查與 CLI help 原文。不含 Devin 雲端 session。需先安裝並登入 Devin CLI。 |
| **gemini-web** | 透過 Orca 內嵌瀏覽器驅動已登入的 Gemini 網頁版 — 問答＋模型/思考等級切換、歷史對話讀取、生圖並下載原圖、Deep Research 四段式狀態機（計畫確認→研究→取報告）、本機檔案上傳（原生 orca-ide 優先）、影片生成與 video-fetch 續傳下載、音檔轉錄 transcribe（>100MB 自動切割＋斷點續傳）、--account-index 多帳號切換。純 Python stdlib 腳本，WSL 路徑硬防護、送出一次原則、對話框 fail-closed。無 Orca 環境附 chrome-use 降級參考。 |

## 授權

本 repo 中 df-haha 撰寫的內容採 [MIT License](LICENSE)。自帶授權檔、或註明作者為他人／改編自上游的 plugin，依原作者的授權，詳見 [`NOTICE`](NOTICE)。
