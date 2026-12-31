"""全部驗收通過後，由主 claude 對照原始指令做整體評估。"""

from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from .claude import ClaudeCLI, ignore
from .models import Evaluation, Plan, TaskResult, Usage
from .reviewer import describe_plan
from .taskfiles import read_review

SYSTEM = """\
You are the evaluation stage of an agent harness. The user's instruction was split into \
tasks, each done by a separate agent, and every task has passed its own review. Now judge \
the finished work as a whole. The files are in the working directory. You can read them, \
but not change or run anything.

Read the files, not just the reports, and compare them with the user's instruction in the \
index: what it asked for, and what someone who asked for it would plainly expect. Look for \
what a review of single tasks misses: parts of the instruction that nothing covers, files \
that don't work together, behaviour that breaks across files, inconsistent wording, style or \
structure, and weak spots that make the whole fall short of its purpose.

assessment: a few sentences on how well the whole meets the instruction, for the user. \
Mention here anything only the user can decide or do.

improvements: what to change next, most important first. They become the next plan, which \
the user pays for, so list only changes that clearly bring the result closer to the \
instruction. No new features the user didn't ask for, no change for its own sake, nothing \
that is merely a different taste. Say for each one what is wrong or missing, where, and how \
it should be afterwards, so that it can be planned without this conversation. Changes can \
only create or modify files. If the work already does what was asked, leave the list empty.

Write in the language of the user's instruction."""


class Evaluator(Protocol):
    def evaluate(
        self, plan: Plan, folder: Path, results: dict[int, TaskResult]
    ) -> tuple[Evaluation, Usage | None]: ...


class ClaudeEvaluator:
    def __init__(self, claude: ClaudeCLI, on_progress: Callable[[str], None] = ignore):
        self.claude = claude
        self.on_progress = on_progress

    def evaluate(
        self, plan: Plan, folder: Path, results: dict[int, TaskResult]
    ) -> tuple[Evaluation, Usage | None]:
        prompt = describe_plan(plan, folder, results, self.claude.cwd)
        if review := read_review(folder):
            last = review.split("\n## ")[-1]
            prompt += f"\n\n<last_review>\n{last}</last_review>"
        reply = self.claude.ask(
            prompt, Evaluation,
            "--system-prompt", SYSTEM,
            "--tools", "Read,Glob,Grep",
            "--add-dir", str(folder),
            "--no-session-persistence",
            on_progress=self.on_progress,
        )
        return reply.value, reply.usage
