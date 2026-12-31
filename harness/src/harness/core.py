"""核心流程：指令 → 任務資料夾 → 確認／修改 → 派工 → 驗收，沒通過就補做 → 整體評估，再規劃下一輪。未經核准絕不執行。"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from itertools import count
from pathlib import Path
from queue import Queue
from threading import Thread
from time import monotonic
from typing import Literal

from .claude import ClaudeError
from .delivery import write_back
from .evaluator import Evaluator
from .executor import Executor
from .models import Check, Evaluation, Plan, Review, Task, TaskResult, Usage
from .planner import Planner
from .reviewer import Reviewer
from .taskfiles import (
    RESULT_DIR, FollowUp, evaluated, previous_folders, read_brief, read_finished, read_instruction,
    render_redo, restore_files, review_passed, write_evaluation, write_plan, write_result,
    write_review, write_summary,
)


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


@dataclass
class Redo:
    """要補做的任務：上次的結果，以及還沒完成的項目。"""

    previous: TaskResult
    unmet: list[Check]


@dataclass
class Events:
    """執行時的 callback。progress 會從不同執行緒呼叫，其他都在呼叫端的執行緒。"""

    start: Callable[[Task, str], None] = lambda task, agent: None
    progress: Callable[[Task, str], None] = lambda task, message: None
    done: Callable[[Task, TaskResult], None] = lambda task, result: None
    reviewing: Callable[[], None] = lambda: None
    reviewed: Callable[[Plan, Review], None] = lambda plan, review: None
    finished: Callable[[Outcome], None] = lambda outcome: None  # 一份 plan 執行結束
    evaluating: Callable[[], None] = lambda: None
    evaluated: Callable[[Evaluation], None] = lambda evaluation: None


Approve = Callable[[Plan, Path], Decision]


class Harness:
    def __init__(
        self, planner: Planner, executors: list[Executor], cwd: Path, plans_dir: Path,
        reviewer: Reviewer | None = None, max_rounds: int = 0,
        evaluator: Evaluator | None = None, loops: int = 0,
    ):
        """max_rounds 是一次執行最多驗收幾次，0 是不限。loops 是整體評估並重新規劃的次數。"""
        self.planner = planner
        self.executors = executors
        self.cwd = cwd
        self.plans_dir = plans_dir
        self.reviewer = reviewer
        self.max_rounds = max_rounds
        self.evaluator = evaluator
        self.loops = loops

    def run(self, instruction: str, approve: Approve, events: Events = Events()) -> Outcome:
        """規劃、核准、執行，再依整體評估繼續下一輪；回傳最後一輪的結果。"""
        return self._improve(self._plan_and_execute(instruction, approve, events), approve, events)

    def resume(
        self, plan: Plan, folder: Path, approve: Approve, events: Events = Events()
    ) -> Outcome:
        """執行已核准的 plan，再依整體評估繼續下一輪。"""
        return self._improve(self.execute(plan, folder, events), approve, events)

    def needs_evaluation(self, folder: Path) -> bool:
        return (
            self.evaluator is not None
            and len(previous_folders(folder)) < self.loops
            and not evaluated(folder)
        )

    def _improve(self, outcome: Outcome, approve: Approve, events: Events) -> Outcome:
        while outcome.status == "completed" and self.needs_evaluation(outcome.folder):
            events.evaluating()
            instruction = read_instruction(outcome.folder)
            evaluation, usage = self.evaluator.evaluate(
                outcome.plan, outcome.folder, outcome.results
            )
            write_evaluation(outcome.folder, evaluation, usage)
            write_summary(outcome.plan, outcome.folder)
            events.evaluated(evaluation)
            if not evaluation.improvements:
                break
            follow = FollowUp(outcome.folder, evaluation.improvements)
            outcome = self._plan_and_execute(instruction, approve, events, follow)
        return outcome

    def _plan_and_execute(
        self, instruction: str, approve: Approve, events: Events, follow: FollowUp | None = None
    ) -> Outcome:
        wanted = instruction
        if follow:
            items = "\n".join(f"- {item}" for item in follow.improvements)
            wanted += (
                "\n\n上面的指令已經做完第一版，檔案都在工作目錄裡。"
                f"這次只規劃下面這些改進，其他部分保持不變：\n{items}"
            )
        plan, usage = self.planner.plan(wanted)
        folder = self._write(plan, instruction, usage, follow)
        while (decision := approve(plan, folder)).action == "revise":
            plan, more = self.planner.plan(wanted, previous=plan, feedback=decision.feedback)
            usage = Usage.total([usage, more])
            folder = self._write(plan, instruction, usage, follow)
        if decision.action != "approve":
            return Outcome("cancelled", plan, folder)
        return self.execute(plan, folder, events)

    def execute(self, plan: Plan, folder: Path, events: Events = Events()) -> Outcome:
        """執行已核准的 plan；資料夾裡已有完成結果的任務不會重做，除非驗收沒通過。"""
        results = read_finished(plan, folder, self.cwd)
        try:
            passed, warnings = self._until_accepted(plan, folder, results, events)
        finally:
            if (folder / RESULT_DIR).is_dir():  # 按 Ctrl-C 中斷時也要有
                write_summary(plan, folder)
        if passed:
            warnings += restore_files(plan, results, self.cwd)
        status = "completed" if passed else "failed"
        outcome = Outcome(status, plan, folder, results, warnings)
        events.finished(outcome)
        return outcome

    def _until_accepted(
        self, plan: Plan, folder: Path, results: dict[int, TaskResult], events: Events
    ) -> tuple[bool, list[str]]:
        """派工、驗收、補做，直到全部通過；回傳是否通過，以及要告訴使用者的事。"""
        if len(results) == len(plan.tasks) and review_passed(folder):
            return True, []
        redo: dict[int, Redo] = {}
        for number in count(1):
            self._dispatch(plan, folder, results, redo, events)
            if self.reviewer is None or any(r.crashed for r in results.values()):
                done = len(results) == len(plan.tasks) and all(r.ok for r in results.values())
                return done, []
            events.reviewing()
            try:
                review, usage = self.reviewer.review(plan, folder, results)
            except ClaudeError as e:
                return False, [f"驗收沒有完成：{e}"]
            write_review(plan, folder, review, usage)
            events.reviewed(plan, review)
            notes = [plan.restore(note) for note in review.notes]
            if not review.unmet:
                return True, notes
            if number == self.max_rounds:
                return False, [f"已檢查 {number} 次，仍有項目未完成", *notes]
            redo = {id: Redo(results.pop(id), unmet) for id, unmet in review.unmet.items()}

    def _dispatch(
        self, plan: Plan, folder: Path, results: dict[int, TaskResult], redo: dict[int, Redo],
        events: Events,
    ) -> None:
        """把 results 裡沒有的任務做完。

        前置任務都完成、又有空閒的 agent 時就派工。有任務失敗就不再派新的。
        """
        free = list(self.executors)
        waiting = [t for t in plan.tasks if t.id not in results]
        finished: Queue[
            tuple[Task, Executor, dict[str, bytes | None], float, TaskResult | BaseException]
        ] = Queue()

        def work(task: Task, executor: Executor, brief: str, given, before, previous) -> None:
            started = monotonic()
            try:
                result = executor.execute(
                    task, brief, given, lambda message: events.progress(task, message), previous
                )
            except BaseException as e:  # 交給主執行緒拋出，否則會永遠等不到結果
                result = e
            finished.put((task, executor, before, monotonic() - started, result))

        def ready(task: Task) -> bool:
            return all(t.id in results for t in plan.ancestors(task))

        while True:
            if all(r.ok for r in results.values()):
                for task in [t for t in waiting if ready(t)]:
                    if not free:
                        break
                    waiting.remove(task)
                    executor = free.pop(0)
                    events.start(task, executor.name)
                    planned = plan.inputs(task)
                    extra = [f for t in plan.ancestors(task) for f in results[t.id].delivered]
                    extra = [f for f in dict.fromkeys(extra) if f not in [*planned, task.file]]
                    brief = read_brief(folder, task, extra)
                    previous: list[str] = []
                    try:
                        given = {f: (self.cwd / f).read_bytes() for f in planned + extra}
                        before = dict(given)
                        if again := redo.get(task.id):
                            brief += render_redo(plan, again.previous, again.unmet)
                            previous = again.previous.delivered
                            self._add_previous(task, again.previous, given, before)
                    except OSError as e:
                        failed = f"讀不到要傳給 agent 的檔案：{e}"
                        failed = TaskResult(ok=False, output=failed, usage=Usage(), crashed=True)
                        finished.put((task, executor, {}, 0, failed))
                        continue
                    # daemon：按 Ctrl-C 時直接結束，連線一斷沙盒就會中止 agent
                    Thread(
                        target=work, args=(task, executor, brief, given, before, previous),
                        daemon=True,
                    ).start()
            if len(free) == len(self.executors):
                return
            task, executor, before, seconds, result = finished.get()
            if isinstance(result, BaseException):
                raise result
            free.append(executor)
            write_back(plan, task, before, result, self.cwd)
            result.output = plan.restore(result.output)  # 結果是給使用者看的
            results[task.id] = result
            saved = result
            if result.crashed and task.id in redo and redo[task.id].previous.ok:
                # 補做時 agent 掛掉：上次的成果還在專案裡，留著它的紀錄，下次才能接著補
                saved = redo[task.id].previous.model_copy(update={"usage": result.usage})
            write_result(folder, task, executor.name, seconds, saved)
            events.done(task, result)

    def _add_previous(
        self, task: Task, previous: TaskResult, given: dict[str, bytes],
        before: dict[str, bytes | None],
    ) -> None:
        """把上次交出的檔案一起給 agent。上次失敗的話，檔案沒有寫進專案，要從結果裡拿。"""
        for file in previous.delivered:
            path = self.cwd / file
            now = path.read_bytes() if path.is_file() else None
            before[file] = now
            keep_now = now is not None and (previous.ok or file != task.file)
            given[file] = now if keep_now else previous.files[file]

    def _write(
        self, plan: Plan, instruction: str, usage: Usage | None, follow: FollowUp | None
    ) -> Path:
        """每個版本各寫一個新資料夾，不覆蓋舊版。"""
        parent = follow.previous.parent if follow else self.plans_dir  # 接續的 plan 放在一起
        folder = parent / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        write_plan(plan, instruction, self.cwd, folder, usage, follow)
        return folder
