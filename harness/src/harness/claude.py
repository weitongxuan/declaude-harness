"""呼叫 `claude -p` 並取回結構化結果。"""

import json
import os
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Generic, TypeVar

from pydantic import BaseModel, ValidationError

from .models import Usage

T = TypeVar("T", bound=BaseModel)


def without_global_claude_md() -> str:
    """只排除全域 CLAUDE.md；專案的 CLAUDE.md 與使用者的權限、模型設定照常載入。"""
    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    return json.dumps({"claudeMdExcludes": [str(config_dir / "CLAUDE.md")]})


class ClaudeError(Exception):
    """claude 沒有跑起來，或沒有回傳可用的結果。"""

    def __init__(
        self, message: str, denied: list[str] | None = None, usage: Usage | None = None
    ):
        super().__init__(message)
        self.denied = denied or []
        self.usage = usage


@dataclass
class Reply(Generic[T]):
    value: T
    denied: list[str]  # 被權限擋下的工具
    usage: Usage | None


def ignore(message: str) -> None:
    pass


class EventReader:
    """逐行讀 stream-json 事件，回報進度，並留下最後的結果。"""

    def __init__(self, on_progress: Callable[[str], None], on_partial: Callable[[str], None]):
        self.on_progress = on_progress
        self.on_partial = on_partial
        self.reply: dict[str, Any] | None = None
        self.exit: dict[str, Any] | None = None  # 只有沙盒 API 會送
        self.stray = ""  # 不是 JSON 的輸出，通常是錯誤訊息
        self._cwd = ""
        self._partial: str | None = None

    @property
    def usage(self) -> Usage | None:
        return Usage.from_reply(self.reply) if self.reply else None

    def feed(self, line: str) -> None:
        if not line.strip():
            return
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            self.stray += line
            return
        match event.get("type"):
            case "result":
                self.reply = event
            case "exit":
                self.exit = event
            case "system" if event.get("subtype") == "init":
                self._cwd = event.get("cwd", "")
            case "assistant":
                for block in event["message"]["content"]:
                    if block["type"] == "tool_use" and block["name"] != OUTPUT_TOOL:
                        self.on_progress(describe(block["name"], block["input"], self._cwd))
            case "stream_event":
                self._feed_partial(event["event"])

    def _feed_partial(self, event: dict[str, Any]) -> None:
        if event["type"] == "content_block_start":
            block = event["content_block"]
            self._partial = "" if block.get("name") == OUTPUT_TOOL else None
            if block["type"] == "thinking":
                self.on_progress("思考中")
            elif self._partial is not None:
                self.on_progress("整理結果")
        elif event["type"] == "content_block_delta" and self._partial is not None:
            self._partial += event["delta"].get("partial_json", "")
            self.on_partial(self._partial)

    def finish(self, output: type[T], code: int | None, error: str) -> Reply[T]:
        if self.reply is None:
            raise ClaudeError(f"claude 結束碼 {code}：{(error or self.stray).strip()[-1000:]}")
        denied = [d.get("tool_name", "?") for d in self.reply.get("permission_denials", [])]
        if code != 0 or self.reply.get("is_error"):
            reason = self.reply.get("result") or self.reply.get("errors") or self.reply.get("subtype")
            raise ClaudeError(f"claude 回報錯誤：{reason}", denied, self.usage)
        try:
            value = output.model_validate(self.reply.get("structured_output"))
        except ValidationError as e:
            raise ClaudeError(f"claude 回傳的格式不符：{e}", denied, self.usage) from e
        return Reply(value, denied, self.usage)


@dataclass
class ClaudeCLI:
    """在本機執行 claude。"""

    cwd: Path
    model: str | None = None
    max_budget_usd: float | None = None  # 原樣傳給每次呼叫，不是整個 run 的上限
    command: str = "claude"

    def ask(
        self,
        prompt: str,
        output: type[T],
        *args: str,
        mcp: bool = False,
        on_progress: Callable[[str], None] = ignore,
        on_partial: Callable[[str], None] = ignore,
    ) -> Reply[T]:
        """on_progress 收到「正在做什麼」的簡短說明；on_partial 收到目前為止已產生的
        結構化輸出（還不完整的 JSON 文字）。mcp 決定要不要載入使用者設定的 MCP 工具。
        """
        cmd = [
            self.command, "-p",
            "--output-format", "stream-json", "--verbose", "--include-partial-messages",
            "--json-schema", json.dumps(output.model_json_schema()),
            "--settings", without_global_claude_md(),
            "--permission-prompts", "none",  # 沒人能回答權限詢問，一律拒絕
            *args,
        ]
        if not mcp:
            cmd.append("--strict-mcp-config")
        if self.model:
            cmd += ["--model", self.model]
        if self.max_budget_usd is not None:
            cmd += ["--max-budget-usd", str(self.max_budget_usd)]

        on_progress("啟動 claude")
        reader = EventReader(on_progress, on_partial)
        # stderr 寫到檔案，避免沒人讀而塞滿 pipe 卡住
        with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as stderr:
            try:
                proc = subprocess.Popen(
                    cmd, cwd=self.cwd, encoding="utf-8", errors="replace",
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                )
            except OSError as e:
                raise ClaudeError(f"無法執行 {self.command}：{e}") from e
            try:
                try:
                    proc.stdin.write(prompt)
                    proc.stdin.close()
                except BrokenPipeError:
                    pass  # claude 提早結束，原因在 stderr
                for line in proc.stdout:
                    reader.feed(line)
                proc.wait()
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
            stderr.seek(0)
            return reader.finish(output, proc.returncode, stderr.read())


OUTPUT_TOOL = "StructuredOutput"  # claude 用這個內建工具交出 --json-schema 的結果

LABELS = {
    "Read": ("讀取", "file_path"),
    "Glob": ("搜尋檔案", "pattern"),
    "Grep": ("搜尋內容", "pattern"),
    "Write": ("寫入", "file_path"),
    "Edit": ("修改", "file_path"),
    "Bash": ("執行", "command"),
    "ToolSearch": ("尋找工具", "query"),
}


def describe(tool: str, args: dict[str, Any], cwd: str) -> str:
    if tool.startswith("mcp__"):
        server, _, name = tool.removeprefix("mcp__").partition("__")
        return f"使用 {server.removeprefix('claude_ai_')} 的 {name}"
    label, key = LABELS.get(tool, (f"使用 {tool}", ""))
    value = str(args.get(key, ""))
    if key == "file_path" and cwd:
        value = value.removeprefix(f"{cwd}/")
    return f"{label} {value}".strip()
