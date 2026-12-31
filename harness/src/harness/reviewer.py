"""收回檔案後，由主 claude 對照原本的 plan 驗收。"""

from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from .claude import ClaudeCLI, ClaudeError, ignore
from .models import Plan, Review, TaskResult, Usage
from .taskfiles import CONSTITUTION, read_report, result_path, task_filename

MAX_ATTEMPTS = 3

SYSTEM = """\
You are the review stage of an agent harness. The user approved a plan, and each of its \
tasks was done by a separate agent that saw only the constitution and its own task. Check \
what they delivered against the plan. The files are in the working directory. You can read \
them, but not change or run anything.

For every task that has been started:
- Go through all of its completion conditions one by one and report each as a check, with \
the condition as it is written. Open the files; an agent's report is a claim, not proof. \
Where a condition calls for a command, trace through the code instead, and rely on the \
report only for what reading can't settle.
- Then check the rest of the task, the constitution, and whether the files fit together: \
imports, signatures, links, class names, formats. Report a defect as an extra check of the \
task whose file has to change, with the requirement it breaks as the condition.

Every unmet check is sent back to an agent, and this repeats until nothing is unmet. So set \
met to false only for a concrete defect that you can point to and that the plan asked to be \
otherwise. No new requirements, no matters of taste, no improvements. If you can't tell, it \
is met.

If a task is marked as failed, its files were not saved to the project; what the agent \
handed in is in its result file. Report at least one unmet check that tells it what is \
still to be done. If it lacked information, put that information in the reason.

reason: for an unmet check, what is wrong, where, and what is right instead. It goes to an \
agent that sees nothing but the constitution, its own task and this text. Don't tell it the \
overall goal, the user's instruction, or what other tasks do, and don't refer to them or to \
the index; state what it needs as plain facts. For a met check, leave it empty.

Codes such as [NAME_1] stand for words the agents must not see. The harness replaces them \
after your review, so codes in the files are correct, and the real words are fine too. \
Always write the code, never the real word.

notes: only what the user has to know and no listed task can fix, such as a part of the \
instruction that no task covers. Empty if there is nothing.

Write in the language of the user's instruction."""


class Reviewer(Protocol):
    def review(
        self, plan: Plan, folder: Path, results: dict[int, TaskResult]
    ) -> tuple[Review, Usage | None]:
        """檢查 results 裡的每個任務。"""
        ...


class ClaudeReviewer:
    def __init__(self, claude: ClaudeCLI, on_progress: Callable[[str], None] = ignore):
        self.claude = claude
        self.on_progress = on_progress

    def review(
        self, plan: Plan, folder: Path, results: dict[int, TaskResult]
    ) -> tuple[Review, Usage | None]:
        prompt = describe_plan(plan, folder, results, self.claude.cwd)
        spent, problems = [], []
        for _ in range(MAX_ATTEMPTS):
            fixes = "\n\nYour last review was rejected:\n- " + "\n- ".join(problems)
            reply = self.claude.ask(
                prompt + (fixes if problems else ""), Review,
                "--system-prompt", SYSTEM,
                "--tools", "Read,Glob,Grep",
                "--add-dir", str(folder),
                "--no-session-persistence",
                on_progress=self.on_progress,
            )
            spent.append(reply.usage)
            if not (problems := reply.value.problems(results)):
                return reply.value, Usage.total(spent)
            self.on_progress("檢查結果不完整，重新檢查")
        raise ClaudeError("檢查結果不符合規則：" + " ".join(problems))


def describe_plan(plan: Plan, folder: Path, results: dict[int, TaskResult], cwd: Path) -> str:
    """整份 plan 和每個任務的結果，不含檔案全文。"""

    def text(name: str) -> str:
        return (folder / name).read_text(encoding="utf-8")

    parts = [
        f"Working directory: {cwd}",
        f"<index>\n{text('index.md')}</index>",
        f"<constitution>\n{text(CONSTITUTION)}</constitution>",
    ]
    for task in plan.tasks:
        if task.id not in results:
            parts.append(f"Task {task.id} has not been started.")
            continue
        path = result_path(folder, task)
        status = "done" if results[task.id].ok else "failed"
        parts.append(
            f'<task id="{task.id}" status="{status}">\n{text(task_filename(task))}\n'
            f'<result file="{path}">\n{read_report(path)}\n</result>\n</task>'
        )
    return "\n\n".join(parts)
