# sandbox-agent

在 Docker 沙盒裡跑 `claude -p`，用 HTTP API 接受 prompt。

## 啟動

先在自己的終端機產生 token（需要 Claude 訂閱）：

```bash
claude setup-token
```

把 `.env.example` 複製成 `.env`，填入 token（`CLAUDE_CODE_OAUTH_TOKEN`）：

```bash
cp .env.example .env
```

啟動一個 agent，位置是 `http://localhost:8787`：

```bash
docker compose up -d --build --wait
```

啟動三個 agent，位置是 8787、8788、8789：

```bash
PORT=8787-8789 docker compose up -d --build --wait --scale agent=3
```

停止（啟動時有指定 `PORT` 也一樣）：

```bash
docker compose down
```

改用 API key 的話，設定 `ANTHROPIC_API_KEY`，兩者設一個就好。

### 不用 compose

```bash
docker build -t sandbox-agent .
```

```bash
docker run -d --init --name sandbox-agent --env-file .env \
  -p 127.0.0.1:8787:8000 \
  --cap-drop ALL --security-opt no-new-privileges --memory 4g --pids-limit 512 \
  sandbox-agent
```

停止用 `docker rm -f sandbox-agent`。

## 看 agent 收到什麼

每次收到的 prompt 全文和附上的檔名都會印到容器的 log：

```bash
docker compose logs -f
```

## API

### `POST /prompt`

送一個 prompt，等 agent 做完才回應。

```bash
curl localhost:8787/prompt -H 'content-type: application/json' -d '{"prompt": "用一句話介紹你自己"}'
```

| 欄位 | 說明 |
|---|---|
| `prompt` | 必填 |
| `session_id` | 接續先前的對話；省略則每次都是全新的 agent |
| `json_schema` | 要求結構化輸出，結果在 `structured_output` |
| `system_prompt`、`model` | 選填 |

成功回傳 `result`、`structured_output`、`session_id`、`cost_usd`。錯誤：`422` 請求格式不對、`502` claude 失敗（含 token 無效）、`504` 逾時（預設 30 分鐘，用 `TIMEOUT_SECONDS` 改）。

所有 `/prompt` 共用容器裡的 `/workspace`。對話紀錄和檔案都存在容器裡，`docker compose down` 後就沒有了。

### `POST /task`

連同檔案一起送出，做完把 agent 新增或改過的檔案全部傳回。每次都在全新的資料夾執行，結束就刪除，所以可以同時送多個。harness 用的是這個。

除了 `prompt`、`json_schema`、`system_prompt`、`model`，還有：

| 欄位 | 說明 |
|---|---|
| `files` | agent 看得到的檔案：`{"相對路徑": "base64 內容"}` |

回應是即時的 claude 事件，每行一個 JSON。最後一行是 `{"type": "exit", "code": 0, "error": "", "files": {...}}`，`files` 的格式和請求相同。其中不含 `node_modules`、`__pycache__`、`.git` 等執行過程的副產品，也不含 symlink；刪掉的檔案不會回報。呼叫端斷線時會中止 agent。

### `GET /health`

檢查服務是否啟動，不會驗證 token。互動式文件在 <http://localhost:8787/docs>。

## 隔離範圍

- 檔案：沒有掛載這台電腦的任何資料夾。agent 只看得到 API 送進來的檔案。
- 權限：非 root、沒有任何 capability，記憶體上限 4 GB。容器內不做權限檢查（`bypassPermissions`）。
- **網路沒有隔離**：agent 連得到網際網路、這台電腦開放的 port 和區域網路。
- **agent 讀得到自己的 token**，因為 `claude` 需要它。不要拿來處理不信任的內容。
- API 沒有驗證，所以只開放本機連線。要開放給其他機器，請先加上驗證。

## 其他

- agent 需要的工具（node、make…）加在 `Dockerfile`。
- 測試：`uv run --no-project --with fastapi --with httpx --with httpx2 --with pytest pytest`
