import argparse
import sys
import threading
import time
from collections.abc import Callable, Container
from pathlib import Path

from .claude import ClaudeCLI, ClaudeError
from .core import Decision, Events, Harness, Outcome
from .evaluator import ClaudeEvaluator
from .executor import BlankExecutor, ClaudeExecutor, SandboxExecutor
from .models import Evaluation, Plan, Review, Task, TaskResult
from .planner import ClaudePlanner, OfflinePlanner
from .remote import RemoteClaude, normalize_url
from .reviewer import ClaudeReviewer
from .taskfiles import (
    RESULT_DIR, SUMMARY, PlanFolderError, previous_folders, read_finished, read_plan,
    review_passed,
)


class Console:
    """終端機輸出：plan 審核、任務結果，以及進行中的即時進度。"""

    def __init__(self, auto_approve: bool = False) -> None:
        self.auto_approve = auto_approve  # 整體評估後的新 plan 不用詢問
        self._lock = threading.Lock()
        self._started: float | None = None
        self._tasks: dict[int, float] = {}  # 進行中的任務 → 開始時間

    def progress(self, message: str) -> None:
        with self._lock:
            self._start_clock()
            self._line(f"  [{self._elapsed(self._started)}] {self._clean(message)}")

    def start_task(self, task: Task, agent: str) -> None:
        with self._lock:
            self._start_clock()
            self._tasks[task.id] = time.monotonic()
            self._line(f"\n▶ {task.id:02d} {task.file}（{agent}）")

    def task_progress(self, task: Task, message: str) -> None:
        with self._lock:
            if task.id in self._tasks:
                elapsed = self._elapsed(self._tasks[task.id])
                self._line(f"  [{elapsed}] {task.id:02d} {self._clean(message)}")

    def finish_task(self, task: Task, result: TaskResult) -> None:
        with self._lock:
            self._tasks.pop(task.id, None)
            self._line(f"{'✓' if result.ok else '✗'} {task.id:02d} {result.output}")
            if extra := [file for file in result.delivered if result.ok and file != task.file]:
                self._line(f"  另外寫入：{'、'.join(extra)}")
            if result.skipped:
                self._line(f"  有 {len(result.skipped)} 個檔案沒有寫入，原因見結果檔")

    def start_review(self) -> None:
        with self._lock:
            self._line("\n驗收中…")

    def finish_review(self, plan: Plan, review: Review) -> None:
        with self._lock:
            if not review.unmet:
                self._line("✓ 驗收通過")
                return
            self._line("✗ 還有項目未完成：")
            for id, checks in sorted(review.unmet.items()):
                for check in checks:
                    self._line(plan.restore(f"  {id:02d} {check.condition}：{check.reason}"))

    def events(self) -> Events:
        return Events(
            self.start_task, self.task_progress, self.finish_task,
            self.start_review, self.finish_review,
            self.finish_plan, self.start_evaluation, self.finish_evaluation,
        )

    def finish_plan(self, outcome: Outcome) -> None:
        self.stop()
        report(outcome)

    def start_evaluation(self) -> None:
        print("\n整體評估中…", flush=True)

    def finish_evaluation(self, evaluation: Evaluation) -> None:
        self.stop()
        print(f"\n整體評估：{evaluation.assessment}")
        if not evaluation.improvements:
            print("不需要改進，結束。")
            return
        print("\n要改進：")
        for item in evaluation.improvements:
            print(f"- {item}")
        print("\n規劃下一輪…", flush=True)

    def stop(self) -> None:
        with self._lock:
            if self._started is not None:
                self._clear()
                self._started = None

    def _start_clock(self) -> None:
        if self._started is None:
            self._started = time.monotonic()
            if sys.stdout.isatty():
                threading.Thread(target=self._tick, args=(self._started,), daemon=True).start()

    def _tick(self, started: float) -> None:
        """兩個事件之間可能隔很久，用持續增加的秒數表示還在跑。"""
        while True:
            time.sleep(1)
            with self._lock:
                if self._started != started:
                    return
                self._clear()
                running = " ".join(f"{id:02d}" for id in self._tasks)
                print(f"  [{self._elapsed(started)}] {running}…", end="", flush=True)

    def _line(self, text: str) -> None:
        self._clear()
        print(text, flush=True)

    @staticmethod
    def _clean(message: str) -> str:
        text = "".join(c for c in " ".join(message.split()) if c.isprintable())
        return text if len(text) <= 100 else text[:99] + "…"

    @staticmethod
    def _elapsed(since: float) -> str:
        return f"{time.monotonic() - since:3.0f}s"

    def _clear(self) -> None:
        if sys.stdout.isatty():
            print("\r\033[K", end="")

    @staticmethod
    def show_tasks(plan: Plan, finished: Container[int] = ()) -> None:
        print(f"\n目標：{plan.goal}\n")
        made = {t.file for t in plan.tasks}
        for task in plan.tasks:
            ids = "、".join(f"{d:02d}" for d in task.depends_on)
            note = f"（需先完成 {ids}）" if ids else ""
            if task.id in finished:
                note = "（已完成，略過）"
            print(f"{task.id:02d}. {task.file}{note}\n    {task.summary}")
            if reads := [file for file in task.reads if file not in made]:
                print(f"    提供給 agent 的現有檔案：{'、'.join(reads)}")

    def review(self, plan: Plan, folder: Path) -> Decision:
        self.stop()
        self.show_tasks(plan)
        print("\n共同規則：")
        for rule in plan.constitution:
            print(f"- {rule}")
        if plan.placeholders:
            print("\n代號（agent 只會看到代號，完成後自動換回）：")
            for p in plan.placeholders:
                print(f"- {p.code} = {p.value}")
        if plan.open_questions:
            print("\n待確認：")
            for question in plan.open_questions:
                print(f"- {question}")
        print(f"\n完整內容：{folder / 'index.md'}")
        if self.auto_approve and previous_folders(folder):
            print("\n自動核准，開始執行")
            return Decision("approve")
        while True:
            try:
                answer = input("\n[y] 核准  [n] 取消  或直接輸入修改意見 > ").strip()
            except EOFError:
                return Decision("cancel")
            if answer.lower() == "y":
                return Decision("approve")
            if answer.lower() == "n":
                return Decision("cancel")
            if answer:
                print("\n重新規劃中…", flush=True)
                return Decision("revise", answer)


def run_once(harness: Harness, console: Console, instruction: str) -> bool:
    print("規劃中…", flush=True)
    return finish(console, lambda: harness.run(instruction, console.review, console.events()))


def run_folder(harness: Harness, console: Console, plan: Plan, folder: Path) -> bool:
    """執行已經規劃好的資料夾；使用者指定它就是核准，不再詢問。"""
    finished = read_finished(plan, folder, harness.cwd)
    console.show_tasks(plan, finished)
    print(f"\n專案資料夾：{harness.cwd}", flush=True)
    accepted = harness.reviewer is None or review_passed(folder)
    if len(finished) == len(plan.tasks) and accepted and not harness.needs_evaluation(folder):
        print(f"\n所有任務都已完成。要重做某個任務，先刪掉它在 {folder / RESULT_DIR} 的結果檔")
        return True
    return finish(
        console, lambda: harness.resume(plan, folder, console.review, console.events())
    )


def finish(console: Console, run: Callable[[], Outcome]) -> bool:
    try:
        outcome = run()
    except (ClaudeError, PlanFolderError) as e:
        console.stop()
        print(f"規劃或整體評估失敗：{e}", file=sys.stderr)
        return False
    finally:
        console.stop()
    if outcome.status == "cancelled":
        print(f"已取消，沒有執行這份 plan。它留在 {outcome.folder}")
        print("之後要執行它，用 --run 加上這個路徑")
    return outcome.status != "failed"


def report(outcome: Outcome) -> None:
    if skipped := [t for t in outcome.plan.tasks if t.id not in outcome.results]:
        print(f"\n已停止，還沒執行：{'、'.join(f'{t.id:02d}' for t in skipped)}")
    if outcome.plan.placeholders:
        if outcome.status == "completed":
            print("\n代號已換回正確的字。")
        else:
            print("\n有任務沒完成，檔案裡仍是代號，對照表在 index.md。")
    for warning in outcome.warnings:
        print(f"請檢查：{warning}")
    print(f"\n結果：{outcome.folder / RESULT_DIR}")
    print(f"token 用量：{outcome.folder / RESULT_DIR / SUMMARY}")


def main() -> int:
    parser = argparse.ArgumentParser(prog="harness", description="先規劃、核准後才執行")
    parser.add_argument("instruction", nargs="*", help="指令；省略則進入互動模式")
    parser.add_argument(
        "-r", "--run", type=Path, metavar="FOLDER",
        help="不重新規劃也不再詢問，直接執行這個 plan 資料夾；已完成的任務會略過",
    )
    parser.add_argument("--offline", action="store_true", help="不呼叫模型，用固定範本試流程")
    parser.add_argument("--cwd", type=Path, help="專案資料夾；預設是目前的資料夾")
    parser.add_argument(
        "-a", "--agent-url", action="append", default=[], metavar="URL",
        help="把任務派給這個沙盒 agent；可重複或用逗號分隔，多個 agent 會平行執行。省略則在本機執行",
    )
    parser.add_argument(
        "--permission-mode", choices=["bypassPermissions", "auto"],
        help="在本機執行任務時的權限；預設 bypassPermissions 不做任何檢查。不能和 -a 一起用",
    )
    parser.add_argument("--no-mcp", action="store_true", help="規劃時不要載入你的 MCP 工具")
    parser.add_argument("--no-review", action="store_true", help="全部收回後不要由主 claude 驗收")
    parser.add_argument(
        "--max-rounds", type=int, default=5, metavar="N",
        help="最多驗收幾次；沒通過的任務會補做後再驗收。預設 5，0 是不限次數",
    )
    parser.add_argument(
        "--loop", type=int, default=1, metavar="N",
        help="全部驗收通過後，做整體評估並規劃、執行下一輪，最多 N 次。預設 1，0 是關閉",
    )
    parser.add_argument(
        "--auto-approve", action="store_true",
        help="整體評估後的新 plan 直接執行，不再詢問；第一份 plan 仍然要核准",
    )
    parser.add_argument("--model", help="預設沿用 Claude Code 的設定")
    parser.add_argument("--max-budget-usd", type=float, help="傳給每次 claude -p 的花費上限，不是整個流程的上限")
    parser.add_argument("--plans-dir", type=Path, default=Path("plans"))
    args = parser.parse_args()

    if args.max_rounds < 0:
        parser.error("--max-rounds 不能是負數")
    if args.loop < 0:
        parser.error("--loop 不能是負數")
    folder = args.run and args.run.resolve()
    if folder:
        if args.instruction or args.cwd or args.offline:
            parser.error("--run 不能和指令、--cwd 或 --offline 一起用（專案資料夾寫在 index.md）")
        try:
            plan, cwd = read_plan(folder)
        except PlanFolderError as e:
            parser.error(str(e))
    else:
        cwd = (args.cwd or Path.cwd()).resolve()
    if not cwd.is_dir():
        parser.error(f"找不到資料夾：{cwd}")
    if folder and (problems := plan.task_problems(cwd)):
        parser.error("這個 plan 不能執行：" + " ".join(problems))

    try:
        urls = [normalize_url(u) for arg in args.agent_url for u in arg.split(",") if u.strip()]
    except ValueError as e:
        parser.error(str(e))
    if args.agent_url and not urls:
        parser.error("--agent-url 沒有網址")
    if urls and (args.permission_mode or args.offline):
        parser.error("--agent-url 不能和 --permission-mode 或 --offline 一起用")

    console = Console(args.auto_approve)
    claude = ClaudeCLI(cwd, args.model, args.max_budget_usd)
    planner = OfflinePlanner() if args.offline else ClaudePlanner(
        claude, console.progress, not args.no_mcp
    )
    if args.offline:
        executors = [BlankExecutor()]
    elif urls:
        agents = [RemoteClaude(url, args.model) for url in urls]
        try:
            for agent in agents:  # 先檢查，免得規劃完才發現不能用
                agent.check()
        except ClaudeError as e:
            print(e, file=sys.stderr)
            return 1
        executors = [SandboxExecutor(agent) for agent in agents]
    else:
        mode = args.permission_mode or "bypassPermissions"
        executors = [ClaudeExecutor(claude, cwd, ("--permission-mode", mode))]
    reviewer = None
    if not (args.offline or args.no_review):
        reviewer = ClaudeReviewer(claude, console.progress)
    harness = Harness(
        planner, executors, cwd, args.plans_dir.resolve(), reviewer, args.max_rounds,
        None if args.offline else ClaudeEvaluator(claude, console.progress), args.loop,
    )
    try:
        if folder:
            return 0 if run_folder(harness, console, plan, folder) else 1
        if args.instruction:
            return 0 if run_once(harness, console, " ".join(args.instruction)) else 1
        while True:
            instruction = input("\n指令（exit 離開）> ").strip()
            if instruction == "exit":
                return 0
            if instruction:
                run_once(harness, console, instruction)
    except EOFError:
        return 0
    except KeyboardInterrupt:
        print()
        return 130
