"""把 agent 交回的檔案寫進專案。"""

from pathlib import Path, PurePosixPath

from .models import Plan, Task, TaskResult

# 寫進這些資料夾的東西會在這台電腦上被自動執行，不能由 agent 決定
PROTECTED = {".git", ".claude"}


def problem(path: str) -> str | None:
    """agent 自己取的檔名不能接受的原因。"""
    parts = PurePosixPath(path)
    if parts.is_absolute() or ".." in parts.parts or not parts.name:
        return "不是專案裡的相對路徑"
    if "`" in path or not path.isprintable():  # 檔名要能寫進結果檔再讀回來
        return "檔名有特殊字元"
    if PROTECTED & {part.lower() for part in parts.parts}:
        return "不允許寫入這個資料夾"
    return None


def write_back(
    plan: Plan, task: Task, before: dict[str, bytes | None], result: TaskResult, cwd: Path
) -> None:
    """全部檢查完才寫。before 是派工當時，專案裡那些交給 agent 的檔案的內容。

    在本機執行時檔案早就在專案裡，內容相同，所以什麼都不會發生。
    """
    if not result.ok:
        return
    owners = {t.file: t.id for t in plan.tasks if t.id != task.id}
    accepted = {}
    try:
        for path, content in result.files.items():
            target = cwd / path
            now = target.read_bytes() if target.is_file() else None
            if now == content:
                continue
            if before.get(path) is not None:
                if now != before[path]:
                    result.ok = False
                    result.output += f"\n\n沒有寫回：執行期間 {path} 被改過了，請重新執行這個任務。"
                    return
            elif path != task.file:
                if path in owners:
                    result.skipped[path] = f"這是任務 {owners[path]:02d} 的檔案"
                    continue
                if target.exists() or target.is_symlink():
                    result.skipped[path] = "專案裡已有內容不同的同名檔案"
                    continue
                if not target.resolve().is_relative_to(cwd.resolve()):
                    result.skipped[path] = "實際位置在專案資料夾外"
                    continue
            accepted[target] = content
        for target, content in accepted.items():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
    except OSError as e:
        result.ok = False
        result.output += f"\n\n無法寫入檔案：{e}"
