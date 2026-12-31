"""Planner、核心流程與 Executor 之間交換的資料。"""

import re
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel

PLACEHOLDER = re.compile(r"\[[A-Z]+_\d+\]")
UNSAFE_VALUE = re.compile(r"[\"'`\\<>&\r\n]")  # 換回時可能破壞 HTML、JSON 或程式字串


class Task(BaseModel):
    """一個任務只動一個檔案。"""

    id: int
    title: str
    file: str
    action: Literal["create", "modify"]
    summary: str
    depends_on: list[int]
    reads: list[str]
    background: str
    instructions: str
    connections: str
    acceptance: list[str]

    def visible(self) -> str:
        """會傳給 agent 的文字。"""
        return "\n".join(
            [self.title, self.background, self.instructions, self.connections, *self.acceptance]
        )


class Placeholder(BaseModel):
    """傳給 agent 時用代號取代的字，例如 [NAME_1] 代表專案名稱。"""

    code: str
    value: str


class Plan(BaseModel):
    goal: str
    placeholders: list[Placeholder]
    constitution: list[str]
    integration: str
    tasks: list[Task]
    open_questions: list[str]

    def inputs(self, task: Task) -> list[str]:
        """這個任務要用到的檔案：要修改的檔案、指定的現有檔案，以及所有前置任務的成果。"""
        by_id = {t.id: t for t in self.tasks}
        needed, queue = {task.id}, list(task.depends_on)
        while queue:
            if (id := queue.pop()) not in needed:
                needed.add(id)
                queue += by_id[id].depends_on
        done = [by_id[id].file for id in sorted(needed - {task.id})]
        own = [task.file] if task.action == "modify" else []
        return list(dict.fromkeys(own + done + [f for f in task.reads if f != task.file]))

    def problems(self, cwd: Path) -> list[str]:
        return self.task_problems(cwd) + self._placeholder_problems()

    def task_problems(self, cwd: Path) -> list[str]:
        """JSON schema 表達不了的規則。編號順序就是執行順序，所以也排除了循環相依。"""
        found = []
        if [t.id for t in self.tasks] != list(range(1, len(self.tasks) + 1)):
            found.append("Task ids must be 1, 2, 3, ... in order.")
        owners: dict[PurePosixPath, int] = {}
        for task in self.tasks:
            path = PurePosixPath(task.file)
            if path.is_absolute() or ".." in path.parts or not path.name:
                found.append(
                    f"Task {task.id}: file must be one path relative to the working "
                    f"directory and inside it, got {task.file!r}."
                )
            if path in owners:
                found.append(
                    f"Tasks {owners[path]} and {task.id} both change {task.file}; "
                    "merge them into one task."
                )
            owners.setdefault(path, task.id)
            for dep in task.depends_on:
                if not 1 <= dep < task.id:
                    found.append(
                        f"Task {task.id}: depends_on may only name earlier tasks, got {dep}."
                    )
        if not found:
            found = self._file_problems(cwd.resolve())
        return found

    def _file_problems(self, cwd: Path) -> list[str]:
        found = []
        owners = {t.file: t.id for t in self.tasks}
        for task in self.tasks:
            existing = [task.file] if task.action == "modify" else []
            ready = self.inputs(task.model_copy(update={"reads": []}))
            for file in task.reads:
                if file in owners and file not in ready and file != task.file:
                    found.append(
                        f"Task {task.id}: reads {file}, which task {owners[file]} changes; "
                        "use depends_on for it."
                    )
                elif file not in owners:
                    existing.append(file)
            for file in existing:
                path = (cwd / file).resolve()
                if not path.is_relative_to(cwd) or not path.is_file():
                    found.append(f"Task {task.id}: {file} is not an existing file of the project.")
        return found

    def _placeholder_problems(self) -> list[str]:
        found = []
        codes = [p.code for p in self.placeholders]
        if len(set(codes)) != len(codes):
            found.append("Placeholder codes must be unique.")
        for p in self.placeholders:
            if not PLACEHOLDER.fullmatch(p.code):
                found.append(f"Placeholder {p.code!r} must look like [NAME_1].")
            if not p.value.strip() or UNSAFE_VALUE.search(p.value) or PLACEHOLDER.search(p.value):
                found.append(
                    f"The value of {p.code} must be plain one-line text without quotes, "
                    "backticks, backslashes, <, > or &, and without other placeholders."
                )

        texts = [("The constitution", "\n".join(self.constitution))]
        texts += [(f"Task {t.id}", t.visible()) for t in self.tasks]
        used: set[str] = set()
        for where, text in texts:
            used.update(PLACEHOLDER.findall(text))
            for task in self.tasks:  # 檔名必須照實寫，不算洩漏
                text = text.replace(task.file, "")
            for p in self.placeholders:
                if p.value.strip() and p.value in text:
                    found.append(f"{where} still says {p.value!r}; write {p.code} instead.")
        if unknown := used - set(codes):
            found.append(f"Not in the placeholders list: {', '.join(sorted(unknown))}.")
        if unused := set(codes) - used:
            found.append(f"Placeholders no task uses: {', '.join(sorted(unused))}; remove them.")
        return found

    def restore(self, text: str) -> str:
        """把代號換回正確的字。"""
        values = {p.code: p.value for p in self.placeholders}
        return PLACEHOLDER.sub(lambda m: values.get(m[0], m[0]), text)

    def waves(self) -> list[list[Task]]:
        """依相依性分批；同一批的任務彼此獨立。"""
        level: dict[int, int] = {}
        batches: list[list[Task]] = []
        for task in self.tasks:
            level[task.id] = max((level[d] + 1 for d in task.depends_on), default=0)
            if level[task.id] == len(batches):
                batches.append([])
            batches[level[task.id]].append(task)
        return batches


class Usage(BaseModel):
    """呼叫 claude 用掉的 token。"""

    calls: int = 0
    input: int = 0  # 沒有用到快取的輸入
    cache_read: int = 0
    cache_write: int = 0
    output: int = 0

    @classmethod
    def from_reply(cls, reply: dict[str, Any]) -> "Usage | None":
        """讀 modelUsage 而不是 usage：後者不含 agent 自己派出的 subagent。"""
        models = reply.get("modelUsage")
        if models is None:
            return None

        def count(key: str) -> int:
            return sum(model.get(key, 0) for model in models.values())

        return cls(
            calls=1, input=count("inputTokens"), cache_read=count("cacheReadInputTokens"),
            cache_write=count("cacheCreationInputTokens"), output=count("outputTokens"),
        )

    @classmethod
    def total(cls, parts: "Iterable[Usage | None]") -> "Usage | None":
        """有任何一次不知道，總和就是不知道。"""
        parts = list(parts)
        if None in parts:
            return None
        return cls(**{name: sum(getattr(p, name) for p in parts) for name in cls.model_fields})


class Report(BaseModel):
    """要求 agent 回報的格式。"""

    ok: bool
    output: str


class TaskResult(Report):
    content: bytes | None = None  # agent 做出來的檔案；沒有收到就是 None
    usage: Usage | None = None  # 不知道就是 None，例如 agent 中途被中止
