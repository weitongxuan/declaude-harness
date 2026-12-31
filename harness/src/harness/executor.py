"""執行已核准的任務。"""

from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from .claude import ClaudeCLI, ClaudeError, Reply
from .models import Report, Task, TaskResult, Usage
from .remote import RemoteClaude

CLOSING = """
---

Carry out the task above, following the shared rules, then check every acceptance item \
yourself. Set ok to true only if they are all met; otherwise set ok to false and say what \
stopped you. If the task doesn't tell you something you need, don't guess: set ok to false \
and say what is missing. In output, summarize what you did in a sentence or two, in the \
language of the task."""


class Executor(Protocol):
    name: str

    def execute(
        self, task: Task, brief: str, inputs: list[str], on_progress: Callable[[str], None]
    ) -> TaskResult:
        """brief 是要交給 agent 的文字，inputs 是它需要的檔案（相對於專案根目錄）。"""
        ...


class ClaudeExecutor:
    """在本機的專案資料夾裡執行；每個任務都是全新的 agent。"""

    name = "本機"

    def __init__(self, claude: ClaudeCLI, cwd: Path, args: tuple[str, ...] = ()):
        self.claude = claude
        self.cwd = cwd
        self.args = args

    def execute(
        self, task: Task, brief: str, inputs: list[str], on_progress: Callable[[str], None]
    ) -> TaskResult:
        try:
            reply = self.claude.ask(brief + CLOSING, Report, *self.args, on_progress=on_progress)
        except ClaudeError as e:
            reply = Reply(Report(ok=False, output=str(e)), e.denied, e.usage)
        result = TaskResult(ok=reply.value.ok, output=reply.value.output, usage=reply.usage)
        if result.ok:
            try:
                result.content = (self.cwd / task.file).read_bytes()
            except OSError:
                result.ok, result.output = False, f"回報完成，但找不到 {task.file}"
        if not result.ok and reply.denied:
            result.output += f"（權限不足被擋下：{', '.join(sorted(set(reply.denied)))}）"
        return result


class SandboxExecutor:
    """透過 API 派給沙盒 agent：送出它需要的檔案，完成後把成果寫回專案。"""

    def __init__(self, claude: RemoteClaude, cwd: Path):
        self.claude = claude
        self.cwd = cwd
        self.name = claude.url

    def execute(
        self, task: Task, brief: str, inputs: list[str], on_progress: Callable[[str], None]
    ) -> TaskResult:
        try:
            files = {file: (self.cwd / file).read_bytes() for file in inputs}
        except OSError as e:
            return TaskResult(ok=False, output=f"讀不到要傳給 agent 的檔案：{e}", usage=Usage())
        try:
            reply, returned = self.claude.run_task(
                brief + CLOSING, Report, files, [task.file], on_progress
            )
        except ClaudeError as e:
            return TaskResult(ok=False, output=str(e), usage=e.usage)
        content = returned.get(task.file)
        result = TaskResult(
            ok=reply.value.ok, output=reply.value.output, content=content, usage=reply.usage
        )
        if not result.ok:  # 沒做完的成果不寫回專案，只留在結果檔
            return result
        if content is None:
            result.ok, result.output = False, f"回報完成，但沒有傳回 {task.file}"
            return result
        try:
            target = self.cwd / task.file
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        except OSError as e:
            result.ok, result.output = False, f"無法寫入 {task.file}：{e}"
        return result


class BlankExecutor:
    """什麼都不做，搭配 --offline 試流程。"""

    name = "offline"

    def execute(
        self, task: Task, brief: str, inputs: list[str], on_progress: Callable[[str], None]
    ) -> TaskResult:
        return TaskResult(ok=False, output="離線模式不執行", usage=Usage())
