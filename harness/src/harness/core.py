"""核心流程：指令 → 任務資料夾 → 確認／修改 → 派工。未經核准絕不執行。"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from queue import Queue
from threading import Thread
from time import monotonic
from typing import Literal

from .executor import Executor
from .models import Plan, Task, TaskResult, Usage
from .planner import Planner
from .taskfiles import read_brief, read_finished, restore_files, write_plan, write_result


@dataclass
class Decision:
    action: Literal["approve", "revise", "cancel"]
    feedback: str = ""


@dataclass
class Outcome:
    status: Literal["completed", "failed", "cancelled"]
    plan: Plan
    folder: Path
    results: dict[int, TaskResult] = field(default_factory=dict)  # 任務編號 → 結果
    warnings: list[str] = field(default_factory=list)


class Harness:
    def __init__(self, planner: Planner, executors: list[Executor], cwd: Path, plans_dir: Path):
        self.planner = planner
        self.executors = executors
        self.cwd = cwd
        self.plans_dir = plans_dir

    def run(
        self,
        instruction: str,
        review: Callable[[Plan, Path], Decision],
        on_start: Callable[[Task, str], None] = lambda task, agent: None,
        on_progress: Callable[[Task, str], None] = lambda task, message: None,
        on_done: Callable[[Task, TaskResult], None] = lambda task, result: None,
    ) -> Outcome:
        """on_progress 會從不同執行緒呼叫，其他 callback 都在呼叫端的執行緒。"""
        plan, usage = self.planner.plan(instruction)
        folder = self._write(plan, instruction, usage)
        while (decision := review(plan, folder)).action == "revise":
            plan, more = self.planner.plan(instruction, previous=plan, feedback=decision.feedback)
            usage = Usage.total([usage, more])
            folder = self._write(plan, instruction, usage)
        if decision.action != "approve":
            return Outcome("cancelled", plan, folder)
        return self.execute(plan, folder, on_start, on_progress, on_done)

    def execute(
        self,
        plan: Plan,
        folder: Path,
        on_start: Callable[[Task, str], None] = lambda task, agent: None,
        on_progress: Callable[[Task, str], None] = lambda task, message: None,
        on_done: Callable[[Task, TaskResult], None] = lambda task, result: None,
    ) -> Outcome:
        """執行已核准的 plan；資料夾裡已有完成結果的任務不會重做。"""
        results = self._dispatch(plan, folder, on_start, on_progress, on_done)
        ok = len(results) == len(plan.tasks) and all(r.ok for r in results.values())
        if not ok:
            return Outcome("failed", plan, folder, results)
        return Outcome("completed", plan, folder, results, restore_files(plan, self.cwd))

    def _dispatch(self, plan, folder, on_start, on_progress, on_done) -> dict[int, TaskResult]:
        """相依的任務都完成、又有空閒的 agent 時就派工。有任務失敗就不再派新的。"""
        free = list(self.executors)
        results = read_finished(plan, folder, self.cwd)
        waiting = [t for t in plan.tasks if t.id not in results]
        finished: Queue[tuple[Task, Executor, float, TaskResult | BaseException]] = Queue()

        def work(task: Task, executor: Executor, brief: str) -> None:
            started = monotonic()
            try:
                result = executor.execute(
                    task, brief, plan.inputs(task), lambda message: on_progress(task, message)
                )
            except BaseException as e:  # 交給主執行緒拋出，否則會永遠等不到結果
                result = e
            finished.put((task, executor, monotonic() - started, result))

        while True:
            if all(r.ok for r in results.values()):
                for task in [t for t in waiting if all(d in results for d in t.depends_on)]:
                    if not free:
                        break
                    waiting.remove(task)
                    executor = free.pop(0)
                    on_start(task, executor.name)
                    # daemon：按 Ctrl-C 時直接結束，連線一斷沙盒就會中止 agent
                    Thread(
                        target=work, args=(task, executor, read_brief(folder, task)), daemon=True
                    ).start()
            if len(free) == len(self.executors):
                return results
            task, executor, seconds, result = finished.get()
            if isinstance(result, BaseException):
                raise result
            free.append(executor)
            result.output = plan.restore(result.output)  # 結果是給使用者看的
            results[task.id] = result
            write_result(folder, task, executor.name, seconds, result)
            on_done(task, result)

    def _write(self, plan: Plan, instruction: str, usage: Usage | None) -> Path:
        """每個版本各寫一個新資料夾，不覆蓋舊版。"""
        folder = self.plans_dir / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        write_plan(plan, instruction, self.cwd, folder, usage)
        return folder
