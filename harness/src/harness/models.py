"""Planner、核心流程與 Executor 之間交換的資料。"""

import re
from collections.abc import Iterable
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel

PLACEHOLDER = re.compile(r"\[[A-Z]+_\d+\]")
UNSAFE_VALUE = re.compile(r"[\"'`\\<>&\r\n]")  # 換回時可能破壞 HTML、JSON 或程式字串


# 同一個檔案只有一種寫法，./a.py 和 a.py 才不會被當成兩個
FilePath = Annotated[str, AfterValidator(lambda path: str(PurePosixPath(path)))]


class Task(BaseModel):
    """一個任務指定一個檔案；agent 需要時可以多交幾個。"""

    id: int
    title: str
    file: FilePath
    action: Literal["create", "modify"]
    summary: str
    depends_on: list[int]
    reads: list[FilePath]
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

    def ancestors(self, task: Task) -> list[Task]:
        """直接和間接的前置任務。"""
        by_id = {t.id: t for t in self.tasks}
        needed, queue = set(), list(task.depends_on)
        while queue:
            if (id := queue.pop()) not in needed:
                needed.add(id)
                queue += by_id[id].depends_on
        return [by_id[id] for id in sorted(needed)]

    def inputs(self, task: Task) -> list[str]:
        """這個任務要用到的檔案：要修改的檔案、指定的現有檔案，以及所有前置任務的成果。"""
        done = [t.file for t in self.ancestors(task)]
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

    def conceal(self, text: str) -> str:
        """restore 的反向：把會透露用途的字換成代號。檔名是真的，保持不變。"""
        codes = {p.value: p.code for p in self.placeholders}
        files = [f for t in self.tasks for f in (t.file, *t.reads)]
        words = sorted({*codes, *files}, key=len, reverse=True)
        if not codes:
            return text
        return re.sub("|".join(map(re.escape, words)), lambda m: codes.get(m[0], m[0]), text)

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
    files: list[str]


class TaskResult(BaseModel):
    ok: bool
    output: str
    files: dict[str, bytes] = {}  # agent 交回的檔案：路徑 → 內容
    skipped: dict[str, str] = {}  # 沒有寫進專案的檔案：路徑 → 原因
    crashed: bool = False  # agent 沒有正常結束，例如連不上；重派也沒有用
    usage: Usage | None = None  # 不知道就是 None，例如 agent 中途被中止

    @property
    def delivered(self) -> list[str]:
        return [path for path in self.files if path not in self.skipped]


class Check(BaseModel):
    condition: str
    met: bool
    reason: str


class TaskReview(BaseModel):
    id: int
    checks: list[Check]

    @property
    def unmet(self) -> list[Check]:
        return [check for check in self.checks if not check.met]


class Review(BaseModel):
    """主 claude 的驗收結果。"""

    tasks: list[TaskReview]
    notes: list[str]

    @property
    def unmet(self) -> dict[int, list[Check]]:
        return {task.id: task.unmet for task in self.tasks if task.unmet}

    def problems(self, results: dict[int, TaskResult]) -> list[str]:
        found = []
        if sorted(t.id for t in self.tasks) != sorted(results):
            found.append(f"Review exactly these tasks, once each: {sorted(results)}.")
        for task in self.tasks:
            if not task.checks:
                found.append(f"Task {task.id} has no checks.")
            elif task.id in results and not results[task.id].ok and not task.unmet:
                found.append(f"Task {task.id} failed, so it needs at least one unmet check.")
        return found


class Evaluation(BaseModel):
    """主 claude 對整體成果的評估。"""

    assessment: str
    improvements: list[str]
