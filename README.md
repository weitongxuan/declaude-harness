# declaude-harness

給它一句指令，它會先規劃成一個個小任務，等你核准後，再把任務分派給多個隔離在 Docker 裡的 Claude Code agent 執行，最後把成果收回你的專案。

```bash
uv run harness --cwd ~/my-project -a localhost:8787,localhost:8788 "加上匯出 CSV 的功能"
```

## 這個專案要解決什麼

直接讓一個 agent 從頭做到尾很方便，但你不容易事先知道它會改哪些檔案，它能看到整個專案，而且是在你的電腦上執行指令。這個專案把流程拆開來處理：

- **先看計畫，再動手。** 沒有你的核准，不會執行任何任務。計畫不滿意可以直接打字要求修改。
- **每個 agent 只知道自己該知道的事。** 它拿到一份任務說明和少數必要的檔案，看不到整體目標、你的原始指令，也看不到專案的其他部分。
- **在隔離的環境執行。** agent 在 Docker 容器裡工作，碰不到你電腦上的檔案；只有任務指定的那一個檔案會寫回專案。
- **過程都留下紀錄。** 計畫、每個任務的說明和執行結果都是 Markdown 檔，可以閱讀、修改、中斷後接著跑。

## 運作方式

```mermaid
flowchart TD
    A[你的指令] --> B[規劃：讀專案，拆成任務]
    B --> C{你審核計畫}
    C -->|輸入修改意見| B
    C -->|取消| X[結束，計畫留在資料夾]
    C -->|核准| D[依相依性派工]
    D -->|任務說明與必要檔案| E[沙盒 agent 1]
    D -->|任務說明與必要檔案| F[沙盒 agent 2]
    E -->|成果檔| G[寫回專案，記錄結果]
    F -->|成果檔| G
    G --> H[換回代號，完成]
```

1. **規劃**：在你的電腦上用 `claude -p` 讀取專案（只能讀，不能改），把指令拆成任務。一個任務只建立或修改一個檔案。
2. **審核**：列出每個任務、共同規則、會提供給 agent 的現有檔案，以及需要你決定的問題。
3. **派工**：前置任務完成後才會派出下一個，彼此獨立的任務會同時交給不同的 agent。
4. **收回**：任務成功才把檔案寫回專案。有任務失敗就不再派新的，修正後可以從中斷的地方繼續。

## 功能

| 功能 | 說明 |
|---|---|
| 計畫資料夾 | 每次規劃產生一個資料夾：總覽 `index.md`（含規劃花費的 token）、共同規則 `00-constitution.md`，每個任務各一個檔案 |
| 共同規則 | 語言版本、命名、可用套件等規則，每次派工都會一起交給 agent，讓各自完成的檔案能接得起來 |
| 名詞代號 | 專案名稱、人名、頁面標題等會透露用途的字，傳給 agent 時換成 `[NAME_1]` 這類代號，全部完成後自動換回 |
| 多 agent 平行執行 | 用 `-a` 指定任意多個 agent 的位置，依相依性自動分配 |
| 執行既有計畫 | 用 `--run` 直接執行規劃好的資料夾，已完成的任務會略過 |
| 使用你的 MCP | 規劃時可以查詢你在 Claude Code 設定好的 MCP，例如 Notion 上的規格；只能查詢，不能修改 |
| 即時進度 | 規劃和執行時持續顯示正在讀哪個檔案、寫哪個檔案、執行什麼指令 |
| 結果紀錄 | 每個任務的狀態、花費時間與 token、agent 的說明和產出的檔案全文，寫在 `result/<編號>.md` |

### 代號的例子

假設指令是「做一個叫『小明的家』的個人網站」，agent 收到的任務會是：

> 建立一個 HTML 頁面，標題文字為「[TEXT_1] | [NAME_1]」……

它照著代號寫出檔案，所有任務完成後，harness 再換成「自我介紹 | 小明的家」。對照表只存在你電腦上的 `index.md`。

代號只用在文字內容。檔名、網址和既有的程式碼都是真的，agent 仍可能從中猜到用途。

## 組成

| 資料夾 | 用途 |
|---|---|
| [`harness`](harness/README.md) | 在你的電腦上執行的命令列工具，負責規劃、審核、派工、收回成果 |
| [`sandbox-agent`](sandbox-agent/README.md) | Docker 容器，提供 HTTP API，收到任務後用 `claude -p` 執行 |

兩邊只透過 HTTP API 交換檔案，不共用資料夾。

## 快速開始

需要：

- 已登入的 [Claude Code](https://code.claude.com/docs)，以及可產生 token 的 Claude 訂閱（agent 也可以改用 Anthropic API key）
- [Docker](https://docs.docker.com/get-started/get-docker/)
- [uv](https://docs.astral.sh/uv/)

**1. 下載**

```bash
git clone https://github.com/weitongxuan/declaude-harness.git
cd declaude-harness/sandbox-agent
```

**2. 設定 agent 的 token**

```bash
claude setup-token
cp .env.example .env
```

把產生的 token 填進 `.env` 的 `CLAUDE_CODE_OAUTH_TOKEN`。

**3. 啟動 agent**

啟動兩個，位置是 `localhost:8787` 和 `localhost:8788`：

```bash
PORT=8787-8788 docker compose up -d --build --wait --scale agent=2
```

**4. 下指令**

```bash
cd ../harness
uv run harness --cwd ~/my-project -a localhost:8787,localhost:8788 "你想做的事"
```

看到計畫後，輸入 `y` 核准、`n` 取消，或直接打修改意見重新規劃。

## 常用指令

以下都在 `harness` 資料夾執行：

```bash
# 互動模式，可以連續下多個指令
uv run harness --cwd ~/my-project -a localhost:8787

# 執行已經規劃好的資料夾，或接續中斷的計畫
uv run harness --run plans/<時間> -a localhost:8787

# 不呼叫模型，只看流程長什麼樣子
uv run harness --offline "試試看"
```

看 agent 收到了什麼 prompt（在 `sandbox-agent` 資料夾執行）：

```bash
docker compose logs -f
```

全部選項和檔案格式見 [harness 的說明](harness/README.md)，API 見 [sandbox-agent 的說明](sandbox-agent/README.md)。

## 使用前要知道的事

- **不加 `-a` 就沒有隔離。** 任務會直接在你的電腦上執行，而且預設不檢查權限。建議一律使用沙盒 agent，或加上 `--permission-mode auto`。
- **沙盒沒有隔離網路。** agent 連得到網際網路和你的區域網路，也讀得到它自己的 token，不要拿來處理不信任的內容。
- **agent 的 API 沒有驗證**，所以預設只開放本機連線。要開放給其他機器，請先加上驗證。
- **任務只能建立或修改檔案。** 刪檔、改名、安裝套件這類工作會列在計畫的「待確認」，由你自己處理。
- **會消耗 Claude 用量。** 規劃和每個任務都是各自獨立的 `claude -p` 呼叫。

## 測試

```bash
cd harness
uv run pytest
```

```bash
cd sandbox-agent
uv run --no-project --with fastapi --with httpx --with httpx2 --with pytest pytest
```

測試使用假的 `claude`，不會消耗用量。
