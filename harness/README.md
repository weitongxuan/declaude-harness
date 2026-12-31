# harness

收指令 → 拆成任務資料夾 → 你核准 → 每個任務派給一個全新的 `claude -p`。

需要已登入的 [Claude Code](https://code.claude.com/docs)，不需要另外的 API key。規劃一律在本機執行；任務可以派給沙盒 agent，也可以在本機執行。

```bash
uv run harness --cwd ~/my-project -a localhost:8787 "加上匯出 CSV 的功能"
uv run harness --cwd ~/my-project -a localhost:8787   # 互動模式
uv run harness --run plans/20261231-110630-253325 -a localhost:8787   # 執行已經規劃好的資料夾
uv run harness --offline "試試看"                     # 不呼叫模型，試流程
uv run pytest
```

看到 plan 後輸入 `y` 核准、`n` 取消，或直接打修改意見重新規劃。

規劃和執行時會即時印出正在做什麼（讀哪個檔案、寫到第幾個任務、執行什麼指令），沒有新動作時秒數會持續增加。

## 啟動 agent

agent 是一個 Docker 容器，Dockerfile 在 [`../sandbox-agent`](../sandbox-agent/README.md)。以下指令都在 `sandbox-agent` 資料夾執行。

1. 產生 token（需要 Claude 訂閱）：

   ```bash
   claude setup-token
   ```

2. 建立 `.env`，填入 `CLAUDE_CODE_OAUTH_TOKEN`：

   ```bash
   cp .env.example .env
   ```

3. 啟動一個，或一次啟動三個：

   ```bash
   docker compose up -d --build --wait
   ```

   ```bash
   PORT=8787-8789 docker compose up -d --build --wait --scale agent=3
   ```

4. 回到 `harness` 資料夾，用 `-a`（`--agent-url`）指定 agent 的位置。可以重複，也可以用逗號分隔：

   ```bash
   uv run harness --cwd ~/my-project -a localhost:8787,localhost:8788,localhost:8789 "你的指令"
   ```

停止 agent 用 `docker compose down`。

harness 和 agent 只透過 API 交互，不共用資料夾：

- 派工時，harness 把共同規則、任務檔和這個任務需要的檔案送過去：要修改的檔案、前置任務的成果，以及規劃時指定的現有檔案。
- agent 在全新的資料夾裡工作，看不到專案的其他檔案。現有檔案的清單會在核准前列出來。
- 完成後，harness 只把該任務的那一個檔案寫回 `--cwd`。agent 產生的其他檔案會丟棄；任務失敗則什麼都不寫回。

## 任務資料夾

每次規劃都寫到新的 `plans/<時間>/`（位置可用 `--plans-dir` 改）：

```
index.md            每個任務做什麼、相依關係、如何結合、派工順序、規劃花費的 token
00-constitution.md  所有任務都要遵守的共同規則
01-<檔案>.md        任務 01 的完整說明
02-<檔案>.md
result/01.md        任務 01 的執行結果，檔名就是任務編號
```

- 一個任務只建立或修改一個檔案，一個檔案也只屬於一個任務。編號、相依性、路徑由程式檢查，不合規則會要求重新規劃。
- `00-constitution.md` 每次派工都會和任務檔一起交給 agent：固定的工作方式（只動指定檔案、缺資訊就回報），加上規劃時從專案整理出的規則。
- 要自己派給別的 agent 時，兩份一起給，並附上任務檔裡「你會拿到的檔案」。路徑都相對於專案根目錄。
- 每個 agent 只拿到完成自己那個檔案所需的最少資訊。整體目標、你的原始指令、其他任務在做什麼，只寫在 `index.md`，不會傳給 agent。
- 會透露用途的字（專案名稱、人名、頁面標題等）在傳給 agent 的檔案裡用 `[NAME_1]` 這種代號取代。對照表只寫在 `index.md`；程式會檢查正確的字沒有出現在共同規則和任務檔裡。所有任務完成後，harness 自動把檔案裡的代號換回來；中途失敗則保留代號。
- 代號只用在文字內容。檔名、程式識別字、網址和專案裡既有的程式碼都是真的，agent 仍可能從中看出用途。
- 「要做什麼」用文字詳細描述這個檔案的需求，不寫程式碼；檔案之間共用的函式簽名和格式寫在「與其他檔案的關係」。
- 核准前可以直接編輯共同規則和任務檔，執行時以檔案內容為準。但任務對應哪個檔案不能這樣改，要用修改意見重新規劃。
- 刪檔、改名、裝套件、執行指令不會變成任務，會列在「待確認」由你處理。

相依的任務完成後才會派出下一個；有多個 agent 時，彼此獨立的任務會同時執行。任何一個失敗就不再派新任務，已經在跑的會跑完。

每個任務一結束，不論成功或失敗，就把結果寫到 `result/<編號>.md`：狀態、由哪個 agent 執行、花費時間與 token、agent 的說明，以及它做出來的檔案全文。檔案全文保持 agent 交回的樣子，代號不換回；換好字的版本在專案資料夾。沒有派出去的任務不會有結果檔。

## 執行已經規劃好的資料夾

```bash
uv run harness --run plans/<時間> -a localhost:8787,localhost:8788
```

`--run`（`-r`）不重新規劃，也不再詢問，直接執行。`-a`、`--permission-mode`、`--model` 等選項照常可用。

- 內容以資料夾裡的檔案為準，手動改過的共同規則、任務檔、`index.md` 的任務表和代號對照都會生效。
- 專案資料夾是 `index.md` 裡的「專案根目錄」，所以不能再指定 `--cwd`。
- `result/` 裡已經完成的任務會略過，中途失敗或按 Ctrl-C 停掉的 plan 可以接著跑。要重做某個任務，先刪掉它的 `result/<編號>.md`。

## 權限

用 `-a` 派給沙盒時，隔離由容器負責，agent 碰不到你的專案資料夾。

**不用 `-a` 時，任務直接在這台電腦上執行，沒有隔離。** 執行任務時預設用 `bypassPermissions`：agent 可以改任何檔案、執行任何指令，harness 不做限制。「一個任務一個檔案」只寫在任務說明裡，不會強制。

在本機執行時，建議加上 `--permission-mode auto`，由 Claude Code 判斷每個操作要不要允許。

規劃階段只有讀檔工具和唯讀的 MCP 工具。

## CLAUDE.md

在本機執行時不讀全域的 `~/.claude/CLAUDE.md`，只讀 `--cwd` 專案的 `CLAUDE.md`。你 Claude Code 設定裡的權限、模型等照常套用。

沙盒 agent 兩份都不讀；專案 `CLAUDE.md` 裡和任務有關的規則，會在規劃時整理進共同規則。

## MCP

規劃時可以使用你在 Claude Code 原本設定的 MCP（包含 claude.ai 的連接器），不用另外設定。例如「照 Notion 上的規格頁加上匯出功能」。

- 只能查詢：會改資料的 MCP 工具會被擋下。判斷依據是 MCP 伺服器自己標示的唯讀與否；沒有標示唯讀的查詢工具也會被擋。
- 還沒登入的連接器不能用，先在 Claude Code 登入。
- 執行任務的 agent（沙盒或本機）都不載入 MCP。它們需要的內容會在規劃時寫進任務檔。
- 不想載入就加 `--no-mcp`。

## 用量

- `index.md` 記錄做出這份 plan 花了多少 token，包含不合規則的重試和先前依你的意見修改的版本。
- `result/<編號>.md` 記錄該 agent 花了多少 token，包含它自己派出的 subagent；任務失敗也會記。
- 總數包含快取讀取。每次呼叫工具都會重讀前面的內容，所以總數看起來很大，但快取讀取的單價比一般輸入低很多。
- agent 中途被中止（逾時、斷線）時，claude 不會回報用量，會寫「未知」。

`--max-budget-usd` 會原樣傳給每次 `claude -p`，不是整個流程的總上限。

## 程式

| 檔案 | 內容 |
|---|---|
| `src/harness/planner.py` | 規劃用的 prompt |
| `src/harness/models.py` | 任務的欄位與規則檢查 |
| `src/harness/taskfiles.py` | 任務檔與 index 的格式 |
| `src/harness/executor.py` | 把任務交給 agent |
| `src/harness/claude.py` | 在本機呼叫 `claude -p`、解析事件與結果 |
| `src/harness/remote.py` | 呼叫沙盒 agent 的 API |
| `src/harness/core.py` | 主流程與派工（未核准不執行） |
