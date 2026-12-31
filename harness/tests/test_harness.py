import base64
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from harness.cli import Console, main
from harness.claude import ClaudeCLI, ClaudeError
from harness.core import Decision, Events, Harness
from harness.delivery import write_back
from harness.executor import ClaudeExecutor, SandboxExecutor
from harness.evaluator import ClaudeEvaluator
from harness.models import Check, Evaluation, Placeholder, Plan, Review, Task, TaskResult, TaskReview, Usage
from harness.reviewer import ClaudeReviewer
from harness.remote import API_VERSION, RemoteClaude, normalize_url
from harness.planner import MAX_ATTEMPTS, ClaudePlanner, OfflinePlanner
from harness.taskfiles import CONSTITUTION, PlanFolderError, read_plan, render_content, read_instruction, render_usage, review_passed, task_filename


def make_task(id, file, depends_on=()):
    return Task(
        id=id, title=f"標題{id}", file=file, action="create", summary=f"摘要{id}",
        depends_on=list(depends_on), reads=[], background=f"背景{id}", instructions=f"做法{id}",
        connections=f"關係{id}", acceptance=[f"條件{id}"],
    )


def make_plan(*tasks):
    return Plan(goal="g", placeholders=[], constitution=["規則甲"], integration="合起來", tasks=list(tasks), open_questions=[])


PLAN = make_plan(
    make_task(1, "a.py"), make_task(2, "app/[id]/b.py"), make_task(3, "c.py", [1, 2])
)


class RecordingExecutor:
    name = "測試"

    def __init__(self, ok=True):
        self.ok, self.seen = ok, []

    def execute(self, task, brief, inputs, on_progress, previous=()):
        self.seen.append((task.id, brief))
        return TaskResult(ok=self.ok, output="", files={task.file: b""})


class FixedPlanner:
    def __init__(self, plan=None):
        self.fixed = plan or PLAN

    def plan(self, instruction, previous=None, feedback=None):
        return self.fixed, Usage(calls=1, input=1, cache_read=1000, cache_write=20, output=300)


def reviewer(*decisions):
    it = iter(decisions)
    return lambda plan, folder: next(it)


def harness(tmp_path, planner, *executors):
    return Harness(planner, list(executors), tmp_path, tmp_path / "plans")


# --- 主流程 ---


def test_cancel_runs_nothing_but_keeps_plan(tmp_path):
    ex = RecordingExecutor()
    out = harness(tmp_path, FixedPlanner(), ex).run("x", reviewer(Decision("cancel")))
    assert out.status == "cancelled" and ex.seen == []
    assert (out.folder / "index.md").is_file()


def test_revise_writes_new_folder(tmp_path):
    ex = RecordingExecutor()
    out = harness(tmp_path, OfflinePlanner(), ex).run(
        "x", reviewer(Decision("revise", "改短"), Decision("approve"))
    )
    assert out.status == "completed"
    assert "改短" in ex.seen[0][1]
    assert len(list((tmp_path / "plans").iterdir())) == 2


def test_stops_at_first_failed_task(tmp_path):
    ex = RecordingExecutor(ok=False)
    out = harness(tmp_path, FixedPlanner(), ex).run("x", reviewer(Decision("approve")))
    assert out.status == "failed" and len(ex.seen) == 1
    assert [p.name for p in (out.folder / "result").glob("0*.md")] == ["01.md"]
    assert "失敗" in (out.folder / "result/01.md").read_text(encoding="utf-8")


def test_edits_to_files_before_approval_are_used(tmp_path):
    ex = RecordingExecutor()

    def review(plan, folder):
        (folder / task_filename(plan.tasks[0])).write_text("我改過了", encoding="utf-8")
        (folder / CONSTITUTION).write_text("新規則", encoding="utf-8")
        return Decision("approve")

    harness(tmp_path, FixedPlanner(), ex).run("x", review)
    assert ex.seen[0][1] == "新規則\n---\n\n我改過了"
    assert all("新規則" in brief for _, brief in ex.seen) and len(ex.seen) == 3


class MeetingExecutor:
    """兩個 agent 要同時在執行才會通過。"""

    def __init__(self, name, barrier, log):
        self.name, self.barrier, self.log = name, barrier, log

    def execute(self, task, brief, inputs, on_progress, previous=()):
        self.log.append(("start", task.id))
        if task.id in (1, 2):
            self.barrier.wait(timeout=5)
        self.log.append(("end", task.id))
        return TaskResult(ok=True, output="", files={task.file: b""})


def test_independent_tasks_run_in_parallel_and_dependents_wait(tmp_path):
    barrier, log = threading.Barrier(2), []
    executors = [MeetingExecutor(n, barrier, log) for n in "AB"]
    out = harness(tmp_path, FixedPlanner(), *executors).run("x", reviewer(Decision("approve")))
    assert out.status == "completed" and set(out.results) == {1, 2, 3}
    assert log[-2:] == [("start", 3), ("end", 3)]
    results = {p.name: p.read_text(encoding="utf-8") for p in (out.folder / "result").glob("0*.md")}
    assert set(results) == {"01.md", "02.md", "03.md"}
    assert "完成" in results["03.md"] and "`c.py`" in results["03.md"]
    assert {t.split("agent：")[1][0] for t in (results["01.md"], results["02.md"])} == {"A", "B"}


def test_executor_crash_is_raised_instead_of_hanging(tmp_path):
    class Broken(RecordingExecutor):
        def execute(self, task, brief, inputs, on_progress, previous=()):
            raise RuntimeError("壞了")

    with pytest.raises(RuntimeError, match="壞了"):
        harness(tmp_path, FixedPlanner(), Broken()).run("x", reviewer(Decision("approve")))


# --- 任務資料夾 ---


def test_folder_contents(tmp_path):
    out = harness(tmp_path, FixedPlanner(), RecordingExecutor()).run(
        "原始指令", reviewer(Decision("cancel"))
    )
    assert sorted(p.name for p in out.folder.iterdir()) == [
        CONSTITUTION, "01-a-py.md", "02-app-id-b-py.md", "03-c-py.md", "index.md",
    ]
    index = (out.folder / "index.md").read_text(encoding="utf-8")
    assert "| [03](03-c-py.md) | 建立 `c.py` | 摘要3 | 01、02 | — |" in index
    assert "| [01](01-a-py.md) | 建立 `a.py` | 摘要1 | — | 03 |" in index
    assert "1. 01、02\n2. 03" in index
    assert "原始指令" in index and "合起來" in index

    assert CONSTITUTION in index
    assert "- 規則甲" in (out.folder / CONSTITUTION).read_text(encoding="utf-8")

    task = (out.folder / "03-c-py.md").read_text(encoding="utf-8")
    for text in ("`a.py`、`app/[id]/b.py`", "背景3", "做法3", "關係3", "條件3"):
        assert text in task
    assert str(tmp_path) not in task  # 要能搬進沙盒


@pytest.mark.parametrize("plan,expected", [
    (make_plan(make_task(1, "a"), make_task(3, "b")), "in order"),
    (make_plan(make_task(1, "a"), make_task(2, "./a")), "merge"),
    (make_plan(make_task(1, "a", [2]), make_task(2, "b")), "earlier"),
    (make_plan(make_task(1, "../a")), "inside"),
    (make_plan(make_task(1, "/etc/a")), "inside"),
])
def test_invalid_plans(tmp_path, plan, expected):
    assert any(expected in p for p in plan.problems(tmp_path))


def test_valid_plan_has_no_problems(tmp_path):
    assert PLAN.problems(tmp_path) == []


@pytest.mark.parametrize("update,ok", [
    ({"reads": ["lib.py"]}, True),
    ({"reads": ["missing.py"]}, False),
    ({"reads": ["../secret"]}, False),
    ({"reads": ["link"]}, False),
    ({"action": "modify", "file": "lib.py"}, True),
    ({"action": "modify", "file": "missing.py"}, False),
])
def test_files_to_send_must_exist_inside_the_project(tmp_path, update, ok):
    project = tmp_path / "project"
    project.mkdir()
    (project / "lib.py").touch()
    (tmp_path / "secret").touch()
    (project / "link").symlink_to(tmp_path / "secret")
    plan = make_plan(make_task(1, "a.py").model_copy(update=update))
    assert (plan.problems(project) == []) == ok


def test_inputs_are_only_what_the_task_needs(tmp_path):
    for name in ("lib.py", "c.py"):
        (tmp_path / name).touch()
    tasks = [
        make_task(1, "a.py"), make_task(2, "b.py", [1]),
        make_task(3, "c.py", [2]).model_copy(update={"action": "modify", "reads": ["lib.py"]}),
        make_task(4, "d.py"),
    ]
    plan = make_plan(*tasks)
    assert plan.inputs(tasks[2]) == ["c.py", "a.py", "b.py", "lib.py"]
    assert plan.inputs(tasks[3]) == []
    tasks[3].reads = ["a.py"]  # 別的任務要做的檔案，卻沒寫相依
    assert any("depends_on" in p for p in plan.problems(tmp_path))


# --- 執行已經規劃好的資料夾 ---


@pytest.fixture
def planned(tmp_path):
    """已規劃、還沒執行的資料夾。"""
    (tmp_path / "lib.py").touch()
    plan = make_plan(
        make_task(1, "a.py").model_copy(update={"summary": "甲 | 乙", "reads": ["lib.py"]}),
        make_task(2, "app/[id]/b.py"),
        make_task(3, "c.py", [1, 2]).model_copy(update={"instructions": "寫 [NAME_1]"}),
    )
    plan.placeholders = [Placeholder(code="[NAME_1]", value="小明 | 家")]
    out = harness(tmp_path, FixedPlanner(plan)).run("x", reviewer(Decision("cancel")))
    return plan, out.folder


def test_read_plan_round_trip(planned, tmp_path):
    original, folder = planned
    plan, cwd = read_plan(folder)
    assert cwd == tmp_path and plan.placeholders == original.placeholders
    assert plan.task_problems(cwd) == []
    for old, new in zip(original.tasks, plan.tasks, strict=True):
        for name in ("id", "title", "file", "action", "summary", "depends_on", "instructions"):
            assert getattr(new, name) == getattr(old, name)
        assert set(plan.inputs(new)) == set(original.inputs(old))


def test_interrupted_plan_continues(planned, tmp_path):
    _, folder = planned
    plan, cwd = read_plan(folder)
    (tmp_path / "app/[id]").mkdir(parents=True)

    class FailsOnTwo(WritingExecutor):
        def execute(self, task, *args):
            self.ok = task.id != 2
            return super().execute(task, *args)

    first = FailsOnTwo(cwd, "[NAME_1]")
    assert harness(cwd, None, first).execute(plan, folder).status == "failed"
    assert (cwd / "a.py").read_text() == "[NAME_1]"

    second = WritingExecutor(cwd, "[NAME_1]")
    out = harness(cwd, None, second).execute(plan, folder)
    assert out.status == "completed" and out.warnings == []
    assert [id for id, _ in second.seen] == [2, 3]
    assert (cwd / "a.py").read_text() == "小明 | 家"  # 上次完成的檔案也要換回


@pytest.mark.parametrize("damage", [
    lambda f: (f / "index.md").unlink(),
    lambda f: (f / CONSTITUTION).unlink(),
    lambda f: (f / "01-a-py.md").unlink(),
    lambda f: (f / "index.md").write_text("# 別的文件\n"),
    lambda f: (f / "index.md").write_text((f / "index.md").read_text().replace("建立 `a.py`", "a.py")),
])
def test_read_plan_rejects_damaged_folder(planned, damage):
    _, folder = planned
    damage(folder)
    with pytest.raises(PlanFolderError):
        read_plan(folder)


def test_run_option(planned, tmp_path, monkeypatch, capsys):
    _, folder = planned

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["harness", "--no-review", "--loop", "0", "--run", str(folder), *args])
        return main()

    with pytest.raises(SystemExit):
        run("另一個指令")
    (tmp_path / "app/[id]").mkdir(parents=True)
    executor = WritingExecutor(tmp_path, "[NAME_1]")
    monkeypatch.setattr("harness.cli.ClaudeExecutor", lambda *args: executor)
    monkeypatch.setattr("builtins.input", lambda *args: pytest.fail("不該再詢問"))
    assert run() == 0 and len(executor.seen) == 3
    assert (tmp_path / "c.py").read_text() == "小明 | 家"
    assert run() == 0 and len(executor.seen) == 3  # 都完成了就不重做
    assert "所有任務都已完成" in capsys.readouterr().out
    (tmp_path / "lib.py").unlink()
    with pytest.raises(SystemExit):
        run()


# --- 代號 ---


def coded_plan(*pairs, **task_fields):
    plan = make_plan(make_task(1, "a.html").model_copy(update=task_fields))
    plan.placeholders = [Placeholder(code=c, value=v) for c, v in pairs]
    return plan


@pytest.mark.parametrize("plan,expected", [
    (coded_plan(("[NAME_1]", "小明"), instructions="[NAME_1] 小明"), "still says"),
    (coded_plan(("[NAME_1]", "小明"), instructions="[NAME_1]", title="小明的頁面"), "still says"),
    (coded_plan(("[NAME_1]", "小明"), instructions="x"), "no task uses"),
    (coded_plan(instructions="[NAME_9]"), "Not in the placeholders"),
    (coded_plan(("NAME", "小明"), instructions="NAME"), "must look like"),
    (coded_plan(("[NAME_1]", 'a"b'), instructions="[NAME_1]"), "plain one-line"),
    (coded_plan(("[NAME_1]", "a"), ("[NAME_1]", "b"), instructions="[NAME_1]"), "unique"),
])
def test_placeholder_problems(tmp_path, plan, expected):
    assert any(expected in p for p in plan.problems(tmp_path))


def test_file_names_and_summary_are_not_leaks(tmp_path):
    plan = coded_plan(("[NAME_1]", "resume"), instructions="[NAME_1] resume.html", summary="resume")
    plan.tasks[0].file = "resume.html"
    assert plan.problems(tmp_path) == []


@pytest.mark.parametrize("content,expected", [
    (b"\xff", "\n## 檔案內容：`a.py`\n\n不是文字檔，沒有附上。\n"),
    (b"x = 1\n", "\n## 檔案內容：`a.py`\n\n```py\nx = 1\n```\n"),
    (b"a\n```\nb", "\n## 檔案內容：`a.py`\n\n````py\na\n```\nb\n````\n"),
])
def test_result_file_holds_the_produced_file(content, expected):
    assert render_content("a.py", content) == expected


class WritingExecutor(RecordingExecutor):
    def __init__(self, cwd, text, ok=True):
        super().__init__(ok)
        self.cwd, self.text = cwd, text

    def execute(self, task, brief, inputs, on_progress, previous=()):
        super().execute(task, brief, inputs, on_progress)
        (self.cwd / task.file).write_bytes(self.text.encode())
        return TaskResult(ok=self.ok, output="寫了 [NAME_1]", files={task.file: self.text.encode()})


@pytest.mark.parametrize("ok,expected", [(True, "小明\r\n[OTHER_1]"), (False, "[NAME_1]\r\n[OTHER_1]")])
def test_real_words_come_back_only_when_everything_is_done(tmp_path, ok, expected):
    plan = coded_plan(("[NAME_1]", "小明"), ("[TEXT_2]", "履歷"), instructions="[NAME_1] [TEXT_2]")

    ex = WritingExecutor(tmp_path, "[NAME_1]\r\n[OTHER_1]", ok)
    out = harness(tmp_path, FixedPlanner(plan), ex).run("x", reviewer(Decision("approve")))
    assert (tmp_path / "a.html").read_bytes().decode() == expected
    assert "小明" not in ex.seen[0][1] and "[NAME_1]" in ex.seen[0][1]
    assert "| `[NAME_1]` | 小明 |" in (out.folder / "index.md").read_text(encoding="utf-8")
    saved = (out.folder / "result/01.md").read_text(encoding="utf-8")
    assert "寫了 小明" in saved
    assert "```html\n[NAME_1]" in saved  # 檔案內容保持 agent 交回的樣子
    assert len(out.warnings) == (1 if ok else 0)
    if ok:
        assert "[TEXT_2]（履歷）" in out.warnings[0]


# --- claude -p ---


@pytest.fixture
def fake(tmp_path):
    """假的 claude 執行檔：記下參數與 stdin，依序回覆（用完重複最後一個）。"""

    def make(*replies, exit_code=0):
        log = tmp_path / "calls.jsonl"
        outs = [
            r if isinstance(r, str)
            else "\n".join(json.dumps(e) for e in r) if isinstance(r, list)
            else json.dumps({"type": "result", **r})
            for r in replies
        ]
        script = tmp_path / "claude"
        script.write_text(
            f"#!{sys.executable}\nimport json, os, sys\n"
            f"log, outs = {str(log)!r}, {outs!r}\n"
            "n = len(open(log).readlines()) if os.path.exists(log) else 0\n"
            "open(log, 'a').write("
            "json.dumps({'args': sys.argv[1:], 'stdin': sys.stdin.read()}) + '\\n')\n"
            f"print(outs[min(n, len(outs) - 1)])\nsys.exit({exit_code})\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        cli = ClaudeCLI(tmp_path, command=str(script))
        return cli, lambda: [json.loads(line) for line in log.read_text().splitlines()]

    return make


def value(args, flag):
    return args[args.index(flag) + 1]


BAD = make_plan(make_task(1, "a"), make_task(2, "a"))


def test_planner_is_read_only_and_sends_feedback(fake):
    cli, calls = fake({"structured_output": PLAN.model_dump()})
    planner = ClaudePlanner(cli)
    assert planner.plan("做事")[0] == PLAN
    planner.plan("做事", previous=PLAN, feedback="再細一點")
    first, second = calls()
    assert value(first["args"], "--tools") == "Read,Glob,Grep"
    assert "--strict-mcp-config" in first["args"]
    excluded = json.loads(value(first["args"], "--settings"))["claudeMdExcludes"]
    assert [p.endswith("/CLAUDE.md") for p in excluded] == [True]
    assert "做事" in first["stdin"] and "再細一點" in second["stdin"]


def test_planner_uses_mcp_for_lookups_only(fake):
    cli, calls = fake({"structured_output": PLAN.model_dump()})
    ClaudePlanner(cli, mcp=True).plan("做事")
    args = calls()[0]["args"]
    assert "--strict-mcp-config" not in args
    assert value(args, "--tools") == "Read,Glob,Grep,ToolSearch"
    assert value(args, "--permission-mode") == "plan"


def test_planner_retries_invalid_plan_and_keeps_user_feedback(fake):
    cli, calls = fake({"structured_output": BAD.model_dump()}, {"structured_output": PLAN.model_dump()})
    assert ClaudePlanner(cli).plan("x", previous=PLAN, feedback="使用者意見")[0] == PLAN
    retry = calls()[1]["stdin"]
    assert "merge" in retry and "使用者意見" in retry


def test_planner_gives_up_on_invalid_plan(fake):
    cli, calls = fake({"structured_output": BAD.model_dump()})
    with pytest.raises(ClaudeError):
        ClaudePlanner(cli).plan("x")
    assert len(calls()) == MAX_ATTEMPTS


OK = {"structured_output": {"ok": True, "output": "好", "files": []}}


def test_executor_starts_fresh(fake, tmp_path):
    cli, calls = fake(OK)
    target = tmp_path / "app/[id]/b.py"
    target.parent.mkdir(parents=True)
    target.touch()
    assert ClaudeExecutor(cli, tmp_path, ("--permission-mode", "auto")).execute(
        PLAN.tasks[1], "任務全文", {}, print
    ).ok
    (call,) = calls()
    args = call["args"]
    assert "任務全文" in call["stdin"]
    assert "--resume" not in args and "--session-id" not in args
    assert value(args, "--permission-mode") == "auto"
    assert "--strict-mcp-config" in args  # 執行任務的 agent 不載入 MCP


def test_executor_rejects_success_without_the_file(fake):
    cli, _ = fake(OK)
    assert not ClaudeExecutor(cli, cli.cwd).execute(PLAN.tasks[0], "任務全文", {}, print).ok


def test_executor_reports_denied_tools(fake):
    cli, _ = fake({
        "structured_output": {"ok": False, "output": "卡住", "files": []},
        "permission_denials": [{"tool_name": "Bash"}],
    })
    result = ClaudeExecutor(cli, cli.cwd).execute(PLAN.tasks[0], "任務全文", {}, print)
    assert not result.ok and "Bash" in result.output


@pytest.mark.parametrize("reply,code", [
    ("not json", 1),
    ({"is_error": True, "result": "Not logged in"}, 1),
    ({"is_error": False, "structured_output": None}, 0),
])
def test_claude_failures(fake, reply, code):
    cli, _ = fake(reply, exit_code=code)
    with pytest.raises(ClaudeError):
        ClaudePlanner(cli).plan("x")
    assert not ClaudeExecutor(cli, cli.cwd).execute(PLAN.tasks[0], "任務全文", {}, print).ok


def test_missing_claude(tmp_path):
    with pytest.raises(ClaudeError):
        ClaudePlanner(ClaudeCLI(tmp_path, command="no-such-claude")).plan("x")


def test_large_stderr_does_not_block(tmp_path):
    script = tmp_path / "claude"
    script.write_text(f"#!{sys.executable}\nimport sys\nsys.stderr.write('e' * 1_000_000 + 'END')\nsys.exit(1)\n")
    script.chmod(0o755)
    with pytest.raises(ClaudeError, match="END"):
        ClaudePlanner(ClaudeCLI(tmp_path, command=str(script))).plan("x" * 1_000_000)


# --- 用量 ---


def model_usage(n):
    return {"inputTokens": n, "cacheReadInputTokens": 10 * n, "cacheCreationInputTokens": 100 * n, "outputTokens": 1000 * n}


# usage 是主 agent 自己的用量，不含 subagent，所以不能拿來用
USED = {"usage": {"input_tokens": 7}, "modelUsage": {"a": model_usage(1), "b": model_usage(2)}}
USAGE = Usage(calls=1, input=3, cache_read=30, cache_write=300, output=3000)


def test_index_shows_planning_usage_including_revisions(tmp_path):
    out = harness(tmp_path, FixedPlanner()).run(
        "x", reviewer(Decision("revise", "改"), Decision("cancel"))
    )
    first, second = [
        (f / "index.md").read_text(encoding="utf-8") for f in sorted((tmp_path / "plans").iterdir())
    ]
    assert "規劃花費 token：1,321（輸入 1,021，其中快取讀取 1,000、快取寫入 20；輸出 300）\n" in first
    assert "規劃花費 token：2,642（" in second and "共呼叫 claude 2 次" in second
    assert read_plan(out.folder)[0].tasks


def test_planner_counts_retries(fake):
    good, bad = ({"structured_output": p.model_dump(), **USED} for p in (PLAN, BAD))
    cli, _ = fake(bad, good)
    assert ClaudePlanner(cli).plan("x")[1] == Usage(
        calls=2, input=6, cache_read=60, cache_write=600, output=6000
    )
    cli, _ = fake({"structured_output": PLAN.model_dump()})
    assert ClaudePlanner(cli).plan("x")[1] is None


@pytest.mark.parametrize("reply,usage", [
    ({**OK, **USED}, USAGE),
    ({"is_error": True, "result": "超過上限", **USED}, USAGE),  # 失敗也花了 token
    (OK, None),
])
def test_task_usage(fake, agent, tmp_path, reply, usage):
    cli, _ = fake(reply)
    (tmp_path / "a.py").touch()
    assert ClaudeExecutor(cli, tmp_path).execute(PLAN.tasks[0], "", {}, print).usage == usage
    remote, _ = agent(replies(reply, **{"a.py": b"x"}))
    assert SandboxExecutor(remote).execute(PLAN.tasks[0], "", {}, print).usage == usage


def test_result_file_shows_usage(tmp_path):
    class Counting(RecordingExecutor):
        def execute(self, task, *args):
            return TaskResult(ok=True, output="", usage=USAGE if task.id == 1 else None)

    out = harness(tmp_path, FixedPlanner(), Counting()).run("x", reviewer(Decision("approve")))
    first, second = [(out.folder / f"result/0{n}.md").read_text(encoding="utf-8") for n in (1, 2)]
    assert f"- 花費 token：{render_usage(USAGE)}\n" in first and "3,333（輸入 333" in first
    assert "- 花費 token：未知" in second


def test_summary_adds_everything_up_across_runs(tmp_path):
    class Spending(ReturningExecutor):
        def __init__(self, name, usages, fail=()):
            super().__init__({t.id: {t.file: b""} for t in PLAN.tasks}, fail)
            self.name, self.usages = name, usages

        def execute(self, task, *args):
            result = super().execute(task, *args)
            result.usage = self.usages[task.id]
            return result

    def summary():
        return (out.folder / "result/summary.md").read_text(encoding="utf-8")

    def used(n):
        return Usage(calls=1, input=n, cache_read=n, cache_write=n, output=n)

    # 規劃是 1,321
    first = Spending("A", {1: used(1000), 2: used(10)}, fail=[2])
    out = harness(tmp_path, FixedPlanner(), first).run("x", reviewer(Decision("approve")))
    assert "完成 1 / 3" in summary() and "`app/[id]/b.py`（失敗） | A | 40 |" in summary()
    assert "| **全部合計** | | 5,361 | 4,051 | 2,010 | 1,030 | 1,310 |" in summary()
    assert "依 agent 位置" not in summary()

    # 任務 02 再失敗一次、再成功：前兩次花的都要算
    for usages, fail in [({2: used(20)}, [2]), ({2: used(1), 3: used(2)}, [])]:
        harness(tmp_path, None, Spending("B", usages, fail)).execute(read_plan(out.folder)[0], out.folder)
    text = summary()
    assert "完成 3 / 3" in text and "未知" not in text
    assert "| 主 claude（規劃） | — | 1,321 | 1,021 | 1,000 | 20 | 300 |" in text
    assert "| [01](01.md) `a.py` | A | 4,000 | 3,000 | 1,000 | 1,000 | 1,000 |" in text
    assert "| 02 先前的執行 | — | 120 |" in text
    assert "| **全部合計** | | 5,453 |" in text
    assert "| A | 4,000 |" in text and "| B | 12 |" in text


def test_summary_marks_unknown_usage(tmp_path):
    out = harness(tmp_path, FixedPlanner(), RecordingExecutor()).run("x", reviewer(Decision("approve")))
    text = (out.folder / "result/summary.md").read_text(encoding="utf-8")
    assert "| [01](01.md) `a.py` | 測試 | 未知 | | | |" in text
    assert "| **全部合計** | | 1,321 |" in text and "實際花費會更多" in text

    # 還沒有記錄用量的舊結果檔，重做時不能當成 0
    old = out.folder / "result/03.md"
    old.write_text("# 任務 03 結果：失敗\n\n- 檔案：`c.py`\n- agent：A\n\n說明\n", encoding="utf-8")
    harness(tmp_path, None, RecordingExecutor()).execute(read_plan(out.folder)[0], out.folder)
    assert "- 先前執行花費 token：未知" in old.read_text(encoding="utf-8")


# --- 即時進度 ---


def block_start(**block):
    return {"type": "stream_event", "event": {"type": "content_block_start", "content_block": block}}


def tool_use(name, **args):
    content = [{"type": "tool_use", "name": name, "input": args}]
    return {"type": "assistant", "message": {"content": content}}


def test_planning_progress(fake, tmp_path):
    text = PLAN.model_dump_json()
    deltas = [
        {"type": "stream_event", "event": {
            "type": "content_block_delta",
            "delta": {"type": "input_json_delta", "partial_json": text[i : i + 7]},
        }}
        for i in range(0, len(text), 7)
    ]
    cli, _ = fake([
        {"type": "system", "subtype": "init", "cwd": str(tmp_path)},
        block_start(type="thinking"),
        tool_use("Read", file_path=f"{tmp_path}/src/a.py"),
        tool_use("ToolSearch", query="notion"),
        tool_use("mcp__claude_ai_Notion__notion-fetch", id="1"),
        block_start(type="tool_use", name="StructuredOutput"),
        *deltas,
        tool_use("StructuredOutput", **PLAN.model_dump()),
        {"type": "result", "structured_output": PLAN.model_dump()},
    ])
    seen = []
    assert ClaudePlanner(cli, seen.append).plan("x")[0] == PLAN
    assert seen == [
        "啟動 claude", "思考中", "讀取 src/a.py",
        "尋找工具 notion", "使用 Notion 的 notion-fetch", "整理結果",
        "撰寫任務 01：a.py", "撰寫任務 02：app/[id]/b.py", "撰寫任務 03：c.py",
    ]


def test_console_prints_one_clean_line(capsys):
    console = Console()
    console.progress("執行 a\nb \x1b[31m" + "長" * 200)
    console.stop()
    out = capsys.readouterr().out
    assert out.count("\n") == 1 and "\x1b" not in out and out.startswith("  [  0s] 執行 a b")


# --- 沙盒 agent ---


@pytest.fixture
def agent():
    """假的沙盒 API；lines 是 /task 的回應。"""
    servers = []

    def make(lines=(), health={"status": "ok", "api_version": API_VERSION}):
        requests = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self._send(json.dumps(health).encode())

            def do_POST(self):
                requests.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
                self._send(b"".join(json.dumps(e).encode() + b"\n" for e in lines))

            def _send(self, body):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return RemoteClaude(f"http://127.0.0.1:{server.server_port}"), requests

    yield make
    for server in servers:
        server.shutdown()


def listing(*files):
    return {"structured_output": {"ok": True, "output": "好", "files": list(files)}}


def replies(reply=OK, **files):
    encoded = {name: base64.b64encode(data).decode() for name, data in files.items()}
    return [{"type": "result", **reply}, {"type": "exit", "code": 0, "error": "", "files": encoded}]


def test_sandbox_exchanges_files_over_the_api(agent, tmp_path):
    remote, requests = agent([
        {"type": "system", "subtype": "init", "cwd": "/tmp/task-1"},
        tool_use("Write", file_path="/tmp/task-1/app/[id]/b.py"),
        *replies(
            listing("./app/[id]/b.py", "app/x.css", "../evil", ".git/hooks/pre-commit", "none", "lib.bin"),
            **{"app/[id]/b.py": b"new\xff", "app/x.css": b"css", "../evil": b"x",
               ".git/hooks/pre-commit": b"x", "scratch.py": b"x"},
        ),
    ])
    seen = []
    result = SandboxExecutor(remote).execute(
        PLAN.tasks[1], "任務全文", {"lib.bin": b"\x00\xff"}, seen.append
    )
    assert result.ok and seen == ["送出任務", "寫入 app/[id]/b.py"]
    assert result.files == {"app/[id]/b.py": b"new\xff", "app/x.css": b"css"}
    assert set(result.skipped) == {"../evil", ".git/hooks/pre-commit", "none", "scratch.py"}
    (request,) = requests
    assert "任務全文" in request["prompt"] and "properties" in request["json_schema"]
    assert request["files"] == {"lib.bin": base64.b64encode(b"\x00\xff").decode()}


@pytest.mark.parametrize("lines,expected", [
    ([{"type": "exit", "code": 1, "error": "boom", "files": {}}], "boom"),
    ([{"type": "result", **OK}], "連線中斷"),
    (replies(), "沒有交出"),
    (replies({"structured_output": {"ok": False, "output": "卡住", "files": []}}, **{"a.py": b"half"}), "卡住"),
])
def test_sandbox_failures(agent, lines, expected):
    remote, _ = agent(lines)
    result = SandboxExecutor(remote).execute(PLAN.tasks[0], "", {}, print)
    assert not result.ok and expected in result.output
    assert result.files == ({"a.py": b"half"} if expected == "卡住" else {})


def test_unchanged_file_still_counts_as_delivered(agent):
    remote, _ = agent(replies())
    result = SandboxExecutor(remote).execute(PLAN.tasks[0], "", {"a.py": b"old"}, print)
    assert result.ok and result.files == {"a.py": b"old"}


def test_missing_input_file_fails_the_task(tmp_path):
    plan = make_plan(make_task(1, "a.py").model_copy(update={"reads": ["gone.py"]}))
    ex = RecordingExecutor()
    out = harness(tmp_path, FixedPlanner(plan), ex).run("x", reviewer(Decision("approve")))
    assert out.status == "failed" and "gone.py" in out.results[1].output and ex.seen == []


# --- 一個任務交回多個檔案 ---


class ReturningExecutor:
    """像沙盒一樣只交回內容，不碰專案；files 是 任務編號 → 檔案。"""

    name = "測試"

    def __init__(self, files, fail=()):
        self.files, self.fail, self.seen = files, fail, {}

    def execute(self, task, brief, given, on_progress, previous=()):
        self.seen[task.id] = (brief, given)
        return TaskResult(ok=task.id not in self.fail, output="", files=dict(self.files[task.id]))


def test_extra_files_reach_dependents_and_get_real_words(tmp_path):
    plan = make_plan(
        make_task(1, "a.py").model_copy(update={"instructions": "[NAME_1]"}),
        make_task(2, "b.py"), make_task(3, "c.py", [1]), make_task(4, "d.py", [3]),
    )
    plan.placeholders = [Placeholder(code="[NAME_1]", value="小明")]
    files = {
        1: {"a.py": b"1", "css/a.css": b"/* [NAME_1] */", "a.png": b"\xff"},
        2: {"b.py": b"2"}, 3: {"c.py": b"3", "a.py": b"1+"}, 4: {"d.py": b"4"},
    }
    first = ReturningExecutor(files, fail=[3])
    out = harness(tmp_path, FixedPlanner(plan), first).run("x", reviewer(Decision("approve")))
    assert out.status == "failed" and not (tmp_path / "c.py").exists()
    assert (tmp_path / "css/a.css").read_bytes() == b"/* [NAME_1] */"
    assert first.seen[2][1] == {} and "a.css" not in first.seen[2][0]
    assert set(first.seen[3][1]) == {"a.py", "css/a.css", "a.png"}
    assert "你還會拿到這些檔案：`css/a.css`、`a.png`" in first.seen[3][0]
    saved = (out.folder / "result/01.md").read_text(encoding="utf-8")
    assert "- 檔案：`a.py`、`css/a.css`、`a.png`\n" in saved and "## 檔案內容：`css/a.css`" in saved

    # 接著跑：多出來的檔案從結果檔讀回來
    second = ReturningExecutor(files)
    out = harness(tmp_path, None, second).execute(read_plan(out.folder)[0], out.folder)
    assert out.status == "completed" and out.warnings == [] and set(second.seen) == {3, 4}
    assert set(second.seen[4][1]) == {"a.py", "c.py", "css/a.css", "a.png"}
    assert (tmp_path / "css/a.css").read_text() == "/* 小明 */"
    assert (tmp_path / "a.py").read_bytes() == b"1+" and (tmp_path / "a.png").read_bytes() == b"\xff"


def test_conflicting_extra_files_are_kept_out(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "mine.py").write_text("我的")
    (project / "same.py").write_text("一樣")
    (project / "out").symlink_to(tmp_path)
    result = TaskResult(ok=True, output="", files={
        "a.py": b"new", "c.py": b"stub", "mine.py": b"x", "same.py": "一樣".encode(), "out/x": b"x",
    })
    write_back(PLAN, PLAN.tasks[0], {}, result, project)
    assert result.ok and set(result.skipped) == {"c.py", "mine.py", "out/x"}
    assert "任務 03" in result.skipped["c.py"] and result.delivered == ["a.py", "same.py"]
    assert (project / "a.py").read_text() == "new" and (project / "mine.py").read_text() == "我的"
    assert not (project / "c.py").exists() and not (tmp_path / "x").exists()


def test_file_changed_meanwhile_is_not_overwritten(tmp_path):
    (tmp_path / "lib.py").write_text("別人改的")
    result = TaskResult(ok=True, output="", files={"a.py": b"new", "lib.py": b"mine"})
    write_back(PLAN, PLAN.tasks[0], {"lib.py": b"old"}, result, tmp_path)
    assert not result.ok and "lib.py" in result.output
    assert not (tmp_path / "a.py").exists() and (tmp_path / "lib.py").read_text() == "別人改的"


def test_local_agent_lists_extra_files(fake, tmp_path):
    cli, _ = fake(listing("x.css", "gone.css"))
    (tmp_path / "a.py").write_text("a")
    (tmp_path / "x.css").write_text("x")
    result = ClaudeExecutor(cli, tmp_path).execute(PLAN.tasks[0], "", {}, print)
    assert result.ok and set(result.files) == {"a.py", "x.css"} and set(result.skipped) == {"gone.css"}


def test_sandbox_check(agent):
    agent()[0].check()
    with pytest.raises(ClaudeError, match="重新建置"):
        agent(health={"status": "ok"})[0].check()
    with pytest.raises(ClaudeError, match="不是沙盒"):
        agent(health=[])[0].check()
    with pytest.raises(ClaudeError, match="連不上"):
        RemoteClaude("http://127.0.0.1:9").check()


def test_normalize_url():
    assert normalize_url(" localhost:8787/ ") == "http://localhost:8787"
    assert normalize_url("https://a.example") == "https://a.example"
    with pytest.raises(ValueError):
        normalize_url("ftp://x")


# --- 驗收 ---


def verdict(plan, results, **unmet):
    """t1="原因" 代表任務 1 沒通過。"""
    return Review(notes=[], tasks=[
        TaskReview(id=id, checks=[Check(
            condition=f"條件{id}", met=f"t{id}" not in unmet, reason=unmet.get(f"t{id}", ""),
        )])
        for id in results
    ])


class ScriptedReviewer:
    def __init__(self, *rounds):
        self.rounds, self.seen = list(rounds), []

    def review(self, plan, folder, results):
        self.seen.append(sorted(results))
        unmet = self.rounds.pop(0)
        if isinstance(unmet, Exception):
            raise unmet
        return verdict(plan, results, **unmet), Usage(calls=1, output=100)


class Scripted(ReturningExecutor):
    """attempts 是 任務編號 → 每次派工的結果（TaskResult 的欄位）。"""

    def __init__(self, attempts):
        super().__init__({})
        self.attempts, self.calls = {k: list(v) for k, v in attempts.items()}, []

    def execute(self, task, brief, given, on_progress, previous=()):
        self.calls.append((task.id, brief, given, list(previous)))
        fields = {"ok": True, "output": "做好了", "usage": Usage(calls=1, output=1)}
        return TaskResult(**{**fields, **self.attempts[task.id].pop(0)})


def reviewed(tmp_path, plan, executor, reviewer_, max_rounds=0):
    h = Harness(FixedPlanner(plan), [executor], tmp_path, tmp_path / "plans", reviewer_, max_rounds)
    return h.run("x", reviewer(Decision("approve")))


def test_unmet_tasks_go_back_until_everything_passes(tmp_path):
    plan = make_plan(
        make_task(1, "a.py").model_copy(update={"instructions": "寫 [NAME_1]"}), make_task(2, "b.py", [1]),
    )
    plan.placeholders = [Placeholder(code="[NAME_1]", value="小明")]
    ex = Scripted({
        1: [{"files": {"a.py": b"[NAME_1] v1", "x.css": b"x"}, "output": "寫了 [NAME_1]"},
            {"files": {"a.py": b"[NAME_1] v2", "x.css": b"x"}},
            {"files": {"a.py": b"[NAME_1] v3", "x.css": b"x"}}],
        2: [{"files": {"b.py": b"b1"}}, {"files": {"b.py": b"b2"}}],
    })
    rev = ScriptedReviewer({"t1": "小明的標題不對", "t2": "少了 <head>"}, {"t1": "還差一點"}, {})
    out = reviewed(tmp_path, plan, ex, rev)

    assert out.status == "completed" and out.warnings == []
    assert [c[0] for c in ex.calls] == [1, 2, 1, 2, 1] and rev.seen == [[1, 2]] * 3
    _, brief, given, previous = ex.calls[2]
    for text in ("寫 [NAME_1]", "寫了 [NAME_1]", "- [ ] 條件1：[NAME_1]的標題不對"):
        assert text in brief
    assert "小明" not in brief and "條件2" not in brief  # 只給自己的項目，也不能洩漏真名
    assert given == {"a.py": b"[NAME_1] v1", "x.css": b"x"} and previous == ["a.py", "x.css"]
    assert ex.calls[3][2]["a.py"] == b"[NAME_1] v2"  # 前置任務補做完才輪到它
    assert "補做" not in ex.calls[0][1]
    assert (tmp_path / "a.py").read_text() == "小明 v3"

    review = (out.folder / "result/review.md").read_text(encoding="utf-8")
    assert "## 第 1 次檢查：2 個項目未完成" in review and "- [ ] 條件1：小明的標題不對" in review
    assert "少了 \\<head>" in review and "少了 <head>" in ex.calls[3][1]
    assert "## 第 3 次檢查：全部通過" in review and review_passed(out.folder)
    summary = (out.folder / "result/summary.md").read_text(encoding="utf-8")
    assert "| 主 claude（驗收 3 次） | — | 300 |" in summary
    assert "| **全部合計** | | 1,626 |" in summary  # 規劃 1,321 + 驗收 300 + agent 5 次


def test_failed_task_continues_from_what_it_handed_in(tmp_path):
    (tmp_path / "a.py").write_text("原本")
    plan = make_plan(make_task(1, "a.py").model_copy(update={"action": "modify"}), make_task(2, "b.py", [1]))
    ex = Scripted({
        1: [{"ok": False, "output": "缺資訊", "files": {"a.py": b"half", "b.py": b"stub", "n.py": b"n"}},
            {"files": {"a.py": b"done", "b.py": b"stub", "n.py": b"n"}}],
        2: [{"files": {"b.py": b"b"}}],
    })
    rev = ScriptedReviewer({"t1": "資訊在這"}, {})
    out = reviewed(tmp_path, plan, ex, rev)
    assert out.status == "completed" and rev.seen == [[1], [1, 2]]
    assert ex.calls[1][2] == {"a.py": b"half", "b.py": b"stub", "n.py": b"n"}
    assert (tmp_path / "a.py").read_text() == "done" and (tmp_path / "n.py").read_text() == "n"
    assert "b.py" in out.results[1].skipped and (tmp_path / "b.py").read_text() == "b"


def test_review_stops_at_the_limit_and_can_be_continued(tmp_path):
    plan = make_plan(make_task(1, "a.py"))
    ex = Scripted({1: [{"files": {"a.py": b"1"}}, {"files": {"a.py": b"2"}}]})
    out = reviewed(tmp_path, plan, ex, ScriptedReviewer({"t1": "錯"}, {"t1": "錯"}), max_rounds=2)
    assert out.status == "failed" and "已檢查 2 次" in out.warnings[0] and len(ex.calls) == 2
    assert not review_passed(out.folder)

    ex, rev = Scripted({1: [{"files": {"a.py": b"3"}}]}), ScriptedReviewer({"t1": "錯"}, {})
    h = Harness(None, [ex], tmp_path, tmp_path / "plans", rev)
    out = h.execute(read_plan(out.folder)[0], out.folder)
    assert out.status == "completed" and rev.seen == [[1], [1]]
    assert "## 先前的回報\n\n做好了\n\n" in ex.calls[0][1]
    assert "第 4 次檢查：全部通過" in (out.folder / "result/review.md").read_text(encoding="utf-8")


def test_crash_stops_the_loop_but_keeps_earlier_work(tmp_path):
    plan = make_plan(make_task(1, "a.py"))
    ex = Scripted({1: [{"files": {"a.py": b"1"}}, {"ok": False, "crashed": True, "output": "連不上"}]})
    out = reviewed(tmp_path, plan, ex, ScriptedReviewer({"t1": "錯"}))
    assert out.status == "failed" and out.results[1].output == "連不上"
    saved = (out.folder / "result/01.md").read_text(encoding="utf-8")
    assert "結果：完成" in saved and "先前執行花費 token：1（" in saved


def test_reviewer_failure_is_reported(tmp_path):
    ex = Scripted({1: [{"files": {"a.py": b"1"}}]})
    out = reviewed(tmp_path, make_plan(make_task(1, "a.py")), ex, ScriptedReviewer(ClaudeError("額度用完")))
    assert out.status == "failed" and "額度用完" in out.warnings[0]
    assert (out.folder / "result/summary.md").is_file()


def test_claude_reviewer(fake, planned):
    plan, folder = planned
    (folder / "result").mkdir()
    for n, status in ((1, "完成"), (2, "失敗")):
        (folder / f"result/0{n}.md").write_text(
            f"# 任務 0{n} 結果：{status}\n\n- agent：A\n\n回報{n}\n\n## 檔案內容：`a`\n\n```\n全文\n```\n"
        )
    results = {1: TaskResult(ok=True, output=""), 2: TaskResult(ok=False, output="")}
    bad, good = verdict(plan, results), verdict(plan, results, t2="補上")
    cli, calls = fake(
        {"structured_output": bad.model_dump(), **USED}, {"structured_output": good.model_dump(), **USED}
    )
    review, usage = ClaudeReviewer(cli).review(plan, folder, results)
    assert review == good and usage.calls == 2
    first, second = calls()
    assert value(first["args"], "--tools") == "Read,Glob,Grep"
    assert value(first["args"], "--add-dir") == str(folder)
    for text in ("條件1", "規則甲", "合起來", "回報1", 'status="failed"', "Task 3 has not been started"):
        assert text in first["stdin"]
    assert "全文" not in first["stdin"] and "at least one unmet" in second["stdin"]


def test_conceal_keeps_file_names():
    plan = coded_plan(("[NAME_1]", "resume"), ("[NAME_2]", "resume site"))
    plan.tasks[0].file = "resume.html"
    assert plan.conceal("resume site: resume 在 resume.html") == "[NAME_2]: [NAME_1] 在 resume.html"


# --- 整體評估與下一輪 ---


class ScriptedEvaluator:
    """rounds 是每次評估要改進的項目。"""

    def __init__(self, *rounds):
        self.rounds, self.seen = list(rounds), []

    def evaluate(self, plan, folder, results):
        self.seen.append(folder)
        items = self.rounds.pop(0)
        if isinstance(items, Exception):
            raise items
        return Evaluation(assessment="看起來不錯", improvements=items), Usage(calls=1, output=10_000)


class RecordingPlanner(FixedPlanner):
    def __init__(self, plan):
        super().__init__(plan)
        self.asked = []

    def plan(self, instruction, previous=None, feedback=None):
        self.asked.append(instruction)
        return super().plan(instruction)


def looping(tmp_path, evaluator, loops, planner=None):
    planner = planner or RecordingPlanner(make_plan(make_task(1, "a.py")))
    ex = ReturningExecutor({1: {"a.py": b"x"}})
    plans = tmp_path / "plans"
    return Harness(planner, [ex], tmp_path, plans, evaluator=evaluator, loops=loops)


APPROVE = Decision("approve")


def test_loops_evaluate_plan_and_execute_again(tmp_path):
    ev = ScriptedEvaluator(["補上 <nav>"], ["改顏色"])
    h = looping(tmp_path, ev, 2)
    finished = []
    out = h.run("第一行\n\n第二行", lambda plan, folder: APPROVE, Events(finished=finished.append))
    assert out.status == "completed" and len(finished) == 3 and len(ev.seen) == 2
    first, second, third = [o.folder for o in finished]
    assert ev.seen == [first, second]
    assert h.planner.asked[0] == "第一行\n\n第二行"
    assert "第一行" in h.planner.asked[1] and "- 補上 <nav>" in h.planner.asked[1]
    assert "補上" not in h.planner.asked[2] and "- 改顏色" in h.planner.asked[2]

    index = (third / "index.md").read_text(encoding="utf-8")
    assert f"接續自：[{second.name}]" in index and "- 改顏色" in index
    assert read_instruction(third) == "第一行\n\n第二行" and read_plan(third)[0].tasks

    def total(folder):
        text = (folder / "result/summary.md").read_text(encoding="utf-8")
        return text, text.split("**全部合計** | | ")[1].split(" ")[0]

    # 每輪規劃 1,321；前兩輪各有一次評估 10,000。agent 的用量是未知
    assert "| 主 claude（整體評估） | — | 10,000 |" in total(first)[0]
    assert [total(f)[1] for f in (first, second, third)] == ["11,321", "22,642", "23,963"]
    assert f"[前 1 輪](../../{second.name}/result/summary.md) | — | 11,321 |" in total(third)[0]
    assert "[前 2 輪]" in total(third)[0] and "實際花費會更多" in total(third)[0]


@pytest.mark.parametrize("rounds,loops,plans", [([], 0, 1), ([[]], 3, 1), ([["改"]], 1, 2)])
def test_loops_can_be_off_and_stop_early(tmp_path, rounds, loops, plans):
    ev = ScriptedEvaluator(*rounds)
    out = looping(tmp_path, ev, loops).run("x", lambda plan, folder: APPROVE)
    assert out.status == "completed" and ev.rounds == []
    assert len(list((tmp_path / "plans").iterdir())) == plans


def test_next_plan_needs_approval(tmp_path):
    h = looping(tmp_path, ScriptedEvaluator(["改"]), 3)
    out = h.run("x", reviewer(APPROVE, Decision("revise", "不要這個"), Decision("cancel")))
    assert out.status == "cancelled" and not (out.folder / "result").exists()
    assert len(h.planner.asked) == 3 and "接續自" in (out.folder / "index.md").read_text(encoding="utf-8")


def test_failed_plan_is_not_evaluated(tmp_path):
    h = looping(tmp_path, ScriptedEvaluator(), 1)
    h.executors[0].fail = [1]
    assert h.run("x", lambda plan, folder: APPROVE).status == "failed"


def test_evaluation_can_be_resumed(tmp_path):
    approve = lambda plan, folder: APPROVE
    first = looping(tmp_path, ScriptedEvaluator(ClaudeError("額度用完")), 1)
    with pytest.raises(ClaudeError):
        first.run("x", approve)
    (folder,) = (tmp_path / "plans").iterdir()

    h = looping(tmp_path, ScriptedEvaluator(["改"]), 1)
    h.plans_dir = tmp_path / "elsewhere"
    plan, _ = read_plan(folder)
    out = h.resume(plan, folder, approve)
    assert out.folder != folder and out.folder.parent == folder.parent and out.status == "completed"
    assert list(h.executors[0].seen) == [1]  # 第一份沒有重做
    assert not h.needs_evaluation(folder) and not h.needs_evaluation(out.folder)


def test_claude_evaluator(fake, planned):
    plan, folder = planned
    (folder / "result").mkdir()
    (folder / "result/01.md").write_text("# 任務 01 結果：完成\n\n- agent：A\n\n回報1\n")
    (folder / "result/review.md").write_text("# 驗收紀錄\n\n## 第 1 次檢查：舊的\n\n## 第 2 次檢查：全部通過\n")
    good = Evaluation(assessment="好", improvements=["改"])
    cli, calls = fake({"structured_output": good.model_dump(), **USED})
    results = {1: TaskResult(ok=True, output="")}
    assert ClaudeEvaluator(cli).evaluate(plan, folder, results) == (good, USAGE)
    (call,) = calls()
    assert value(call["args"], "--tools") == "Read,Glob,Grep"
    assert "回報1" in call["stdin"] and "第 2 次檢查" in call["stdin"] and "舊的" not in call["stdin"]


def test_auto_approve_only_skips_later_plans(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda *args: "n")
    h = looping(tmp_path, ScriptedEvaluator(["改"]), 1)
    out = h.run("x", lambda plan, folder: APPROVE)
    (first,) = [f for f in (tmp_path / "plans").iterdir() if f != out.folder]
    console = Console(auto_approve=True)
    assert console.review(out.plan, first).action == "cancel"
    assert console.review(out.plan, out.folder).action == "approve"
    assert Console().review(out.plan, out.folder).action == "cancel"
