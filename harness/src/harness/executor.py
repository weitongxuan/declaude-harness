"""把已核准的任務交給 agent，收回它做出來的檔案。"""

from collections.abc import Callable, Collection
from pathlib import Path, PurePosixPath
from typing import Protocol

from .claude import ClaudeCLI, ClaudeError, Reply
from .delivery import problem
from .models import Report, Task, TaskResult, Usage
from .remote import RemoteClaude

CLOSING = """
---

Carry out the task above, following the shared rules, then check every acceptance item \
yourself. Set ok to true only if they are all met; otherwise set ok to false and say what \
stopped you. If the task doesn't tell you something you need, don't guess: set ok to false \
and say what is missing. In output, summarize what you did in a sentence or two, in the \
language of the task. In files, list every file you created or changed that belongs to the \
result, with paths relative to the working directory: only listed files are kept. Leave out \
caches, build output and anything you made just to check your work."""


class Executor(Protocol):
    name: str

    def execute(
        self, task: Task, brief: str, given: dict[str, bytes],
        on_progress: Callable[[str], None], previous: Collection[str] = (),
    ) -> TaskResult:
        """brief 是要交給 agent 的文字，given 是它需要的檔案（相對於專案根目錄）。

        previous 是這個任務上次交出的檔案，不用 agent 再列一次。
        """
        ...


def collect(
    task: Task, reply: Reply[Report], given: dict[str, bytes], previous: Collection[str],
    read: Callable[[str], bytes | None],
) -> TaskResult:
    """整理 agent 交回的檔案：任務指定的那個、上次交過的，加上它自己列出的。"""
    result = TaskResult(ok=reply.value.ok, output=reply.value.output, usage=reply.usage)
    listed = [str(PurePosixPath(path)) for path in reply.value.files]
    known = [task.file, *previous]
    for path in dict.fromkeys([*known, *listed]):
        if path not in known and (reason := problem(path)):
            result.skipped[path] = reason
            continue
        content = read(path)
        if path == task.file:
            if content is not None:
                result.files[path] = content
            elif result.ok:
                result.ok, result.output = False, f"回報完成，但沒有交出 {path}"
        elif content is None:
            result.skipped[path] = "agent 列了它，但沒有交出來"
        elif path in previous or content != given.get(path):
            result.files[path] = content
    return result


def blocked(tools: list[str]) -> str:
    return f"（權限不足被擋下：{', '.join(sorted(set(tools)))}）" if tools else ""


class ClaudeExecutor:
    """在本機的專案資料夾裡執行；每個任務都是全新的 agent。"""

    name = "本機"

    def __init__(self, claude: ClaudeCLI, cwd: Path, args: tuple[str, ...] = ()):
        self.claude = claude
        self.cwd = cwd
        self.args = args

    def execute(
        self, task: Task, brief: str, given: dict[str, bytes],
        on_progress: Callable[[str], None], previous: Collection[str] = (),
    ) -> TaskResult:
        try:
            reply = self.claude.ask(brief + CLOSING, Report, *self.args, on_progress=on_progress)
        except ClaudeError as e:
            return TaskResult(ok=False, output=str(e) + blocked(e.denied), usage=e.usage, crashed=True)
        result = collect(task, reply, given, previous, self._read)
        if not result.ok:
            result.output += blocked(reply.denied)
        return result

    def _read(self, path: str) -> bytes | None:
        try:
            return (self.cwd / path).read_bytes()
        except OSError:
            return None


class SandboxExecutor:
    """透過 API 派給沙盒 agent：送出它需要的檔案，收回它改過的檔案。"""

    def __init__(self, claude: RemoteClaude):
        self.claude = claude
        self.name = claude.url

    def execute(
        self, task: Task, brief: str, given: dict[str, bytes],
        on_progress: Callable[[str], None], previous: Collection[str] = (),
    ) -> TaskResult:
        try:
            reply, returned = self.claude.run_task(brief + CLOSING, Report, given, on_progress)
        except ClaudeError as e:
            return TaskResult(ok=False, output=str(e), usage=e.usage, crashed=True)
        # 沒改過的檔案不會傳回來
        result = collect(
            task, reply, given, previous, lambda path: returned.get(path, given.get(path))
        )
        for path in returned:
            if path not in result.files:
                result.skipped.setdefault(path, "agent 沒有把它列為成果")
        return result


class BlankExecutor:
    """什麼都不做，搭配 --offline 試流程。"""

    name = "offline"

    def execute(
        self, task: Task, brief: str, given: dict[str, bytes],
        on_progress: Callable[[str], None], previous: Collection[str] = (),
    ) -> TaskResult:
        return TaskResult(ok=False, output="離線模式不執行", usage=Usage())
