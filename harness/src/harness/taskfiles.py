"""把 Plan 寫成資料夾：index.md、共同規則，加上每個任務一個檔案。"""

import re
from pathlib import Path

from .models import PLACEHOLDER, Placeholder, Plan, Task, TaskResult, Usage

CONSTITUTION = "00-constitution.md"
RESULT_DIR = "result"
ACTION = {"create": "建立", "modify": "修改"}


def task_filename(task: Task) -> str:
    slug = re.sub(r"[^\w]+", "-", task.file).strip("-")[-60:]
    return f"{task.id:02d}-{slug}.md"


def write_plan(
    plan: Plan, instruction: str, cwd: Path, folder: Path, usage: Usage | None
) -> None:
    folder.mkdir(parents=True)
    for task in plan.tasks:
        (folder / task_filename(task)).write_text(render_task(plan, task), encoding="utf-8")
    (folder / CONSTITUTION).write_text(render_constitution(plan), encoding="utf-8")
    index = render_index(plan, instruction, cwd, usage)
    (folder / "index.md").write_text(index, encoding="utf-8")


def read_brief(folder: Path, task: Task) -> str:
    """派工時交給 agent 的全部內容：共同規則加上它自己的任務檔。"""
    parts = [folder / CONSTITUTION, folder / task_filename(task)]
    return "\n---\n\n".join(p.read_text(encoding="utf-8") for p in parts)


class PlanFolderError(Exception):
    """資料夾不是 harness 寫出的 plan，或內容改到讀不回來。"""


def read_plan(folder: Path) -> tuple[Plan, Path]:
    """從資料夾讀回 plan 和專案根目錄；手動改過的內容以檔案為準。"""

    def read(name: str) -> str:
        try:
            return (folder / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            raise PlanFolderError(f"讀不到 {folder / name}：{e}") from e

    def cells(line: str) -> list[str]:
        parts = re.split(r"(?<!\\)\|", line.strip())[1:-1]
        return [part.strip().replace("\\|", "|") for part in parts]

    index = read("index.md")
    read(CONSTITUTION)
    root = re.search(r"^專案根目錄：`(.+)`$", index, re.M)
    if root is None:
        raise PlanFolderError(f"{folder / 'index.md'} 裡沒有「專案根目錄」")

    tasks, placeholders = [], []
    actions = {label: action for action, label in ACTION.items()}
    for line in index.splitlines():
        if re.match(r"\| \[\d+\]\(", line):
            row = cells(line)
            target = re.fullmatch(r"(\S+) `(.+)`", row[1]) if len(row) == 5 else None
            if target is None or target[1] not in actions:
                raise PlanFolderError(f"看不懂 index.md 的這一列：{line}")
            task = Task(
                id=int(re.search(r"\d+", row[0])[0]), title="", file=target[2],
                action=actions[target[1]], summary=row[2],
                depends_on=[int(n) for n in re.findall(r"\d+", row[3])],
                reads=[], background="", instructions="", connections="", acceptance=[],
            )
            text = read(task_filename(task))
            title = re.match(r"# 任務 \d+：(.*)", text)
            task.title = title[1] if title else task.file
            given = re.search(r"^- 你會拿到的檔案：(.*)$", text, re.M)
            task.reads = re.findall(r"`([^`]+)`", given[1]) if given else []
            body = re.search(r"^## 要做什麼\n(.*?)(?=^## 與其他檔案的關係$|\Z)", text, re.M | re.S)
            task.instructions = body[1].strip() if body else ""
            tasks.append(task)
        elif PLACEHOLDER.fullmatch((row := cells(line) + [""])[0].strip("`")) and len(row) == 3:
            placeholders.append(Placeholder(code=row[0].strip("`"), value=row[1]))
    if not tasks:
        raise PlanFolderError(f"{folder / 'index.md'} 裡沒有任務")
    goal = index.splitlines()[0].removeprefix("# ")
    plan = Plan(
        goal=goal, placeholders=placeholders, constitution=[], integration="",
        tasks=tasks, open_questions=[],
    )
    return plan, Path(root[1])


def read_finished(plan: Plan, folder: Path, cwd: Path) -> dict[int, TaskResult]:
    """先前已經完成、不用再做的任務。"""
    finished = {}
    for task in plan.tasks:
        path = folder / RESULT_DIR / f"{task.id:02d}.md"
        if path.is_file() and (cwd / task.file).is_file():
            text = path.read_text(encoding="utf-8")
            if re.match(r"# 任務 \d+ 結果：完成\n", text):
                finished[task.id] = TaskResult(ok=True, output=text)
    return finished


def render_usage(usage: Usage | None) -> str:
    if usage is None:
        return "未知（claude 沒有回報）"
    read = usage.input + usage.cache_read + usage.cache_write
    return (
        f"{read + usage.output:,}（輸入 {read:,}，其中快取讀取 {usage.cache_read:,}、"
        f"快取寫入 {usage.cache_write:,}；輸出 {usage.output:,}）"
    )


def render_content(task: Task, content: bytes | None) -> str:
    """agent 做出來的檔案全文，保持它交回的樣子，代號不換回。"""
    if content is None:
        return ""
    try:
        text = content.decode()
    except UnicodeDecodeError:
        return "\n## 檔案內容\n\n不是文字檔，沒有附上。\n"
    # 圍欄要比內容裡最長的一串反引號還長，內容才不會提早結束
    fence = "`" * max([3, *(len(run) + 1 for run in re.findall(r"`+", text))])
    language = Path(task.file).suffix.removeprefix(".")
    end = "" if text.endswith("\n") else "\n"
    return f"\n## 檔案內容\n\n{fence}{language}\n{text}{end}{fence}\n"


def write_result(folder: Path, task: Task, agent: str, seconds: float, result: TaskResult) -> None:
    """結果檔名就是任務編號，例如 result/01.md。"""
    path = folder / RESULT_DIR / f"{task.id:02d}.md"
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        f"""\
# 任務 {task.id:02d} 結果：{"完成" if result.ok else "失敗"}

- 任務：[{task.title}](../{task_filename(task)})
- 檔案：`{task.file}`
- agent：{agent}
- 花費時間：{seconds:.0f} 秒
- 花費 token：{render_usage(result.usage)}

{result.output}
{render_content(task, result.content)}""",
        encoding="utf-8",
    )


def restore_files(plan: Plan, cwd: Path) -> list[str]:
    """把任務檔案裡的代號換回正確的字；回傳需要使用者檢查的事項。"""
    warnings = []
    for task in plan.tasks:
        path = cwd / task.file
        try:
            text = path.read_bytes().decode()
            restored = plan.restore(text)
            if restored != text:
                path.write_bytes(restored.encode())
        except (OSError, UnicodeDecodeError) as e:
            warnings.append(f"{task.file} 的代號無法換回：{e}")
            continue
        expected = set(PLACEHOLDER.findall(task.instructions))
        if missing := sorted(code for code in expected if plan.restore(code) not in restored):
            words = "、".join(f"{code}（{plan.restore(code)}）" for code in missing)
            warnings.append(f"{task.file} 裡沒有出現 {words}")
    return warnings


def render_constitution(plan: Plan) -> str:
    # 不寫絕對路徑：任務可能在沙盒裡執行，專案位置會不同
    rules = "\n".join(f"- {rule}" for rule in plan.constitution)
    codes = (
        "- 像 `[NAME_1]` 這種方括號代號就是要寫進檔案的正式文字。原樣照寫，包含方括號，"
        "不要翻譯、改寫、猜測它的意思，也不要換成別的內容。\n"
        if plan.placeholders
        else ""
    )
    return f"""\
# 共同規則

所有任務都必須遵守。和任務說明衝突時，以這裡為準，並回報衝突。

## 工作方式

- 你目前的工作目錄就是專案根目錄，所有路徑都相對於它。這裡可能只有你需要的檔案，沒看到其他檔案是正常的，不用回報。
- 只建立或修改任務指定的那一個檔案。發現其他檔案有問題時，回報即可，不要動手改。
- 任務缺少你需要的資訊時，不要猜，回報缺了什麼。
{codes}
## 專案規則

{rules}
"""


def render_task(plan: Plan, task: Task) -> str:
    """agent 只看得到這份和共同規則，所以不能依賴 index 或其他任務檔。"""
    inputs = "、".join(f"`{file}`" for file in plan.inputs(task))
    before = f"- 你會拿到的檔案：{inputs}\n" if inputs else ""
    acceptance = "\n".join(f"- [ ] {item}" for item in task.acceptance)
    return f"""\
# 任務 {task.id:02d}：{task.title}

- 要{ACTION[task.action]}的檔案：`{task.file}`
{before}
## 背景

{task.background}

## 要做什麼

{task.instructions}

## 與其他檔案的關係

{task.connections}

## 完成條件

{acceptance}
"""


def render_index(plan: Plan, instruction: str, cwd: Path, usage: Usage | None) -> str:
    def cell(text: str) -> str:
        return " ".join(text.split()).replace("|", "\\|")

    def ids(numbers: list[int]) -> str:
        return "、".join(f"{n:02d}" for n in numbers) or "—"

    rows = "\n".join(
        f"| [{t.id:02d}]({task_filename(t)}) | {ACTION[t.action]} `{cell(t.file)}` "
        f"| {cell(t.summary)} | {ids(t.depends_on)} "
        f"| {ids([o.id for o in plan.tasks if t.id in o.depends_on])} |"
        for t in plan.tasks
    )
    waves = "\n".join(
        f"{i}. {ids([t.id for t in wave])}" for i, wave in enumerate(plan.waves(), 1)
    )
    codes = "\n".join(f"| `{p.code}` | {cell(p.value)} |" for p in plan.placeholders)
    codes = f"""\
傳給 agent 的檔案用代號取代會透露用途的字，agent 交回的檔案裡也會是代號。**收到結果後，要把代號換回正確的字。**
所有任務都完成時，harness 會自動換好；中途失敗則保留代號。自己派工時，請照這張表替換。

| 代號 | 正確的字 |
|---|---|
{codes}""" if codes else "無"
    questions = "\n".join(f"- {q}" for q in plan.open_questions) or "無"
    calls = f"，共呼叫 claude {usage.calls} 次，含重新規劃" if usage and usage.calls > 1 else ""
    quoted = "\n".join(f"> {line}" for line in instruction.splitlines())
    return f"""\
# {cell(plan.goal)}

專案根目錄：`{cwd}`

規劃花費 token：{render_usage(usage)}{calls}

原始指令：

{quoted}

## 任務

每次派工都要把 [{CONSTITUTION}]({CONSTITUTION})（所有 agent 都要遵守的共同規則）和該任務的檔案一起交給 agent。

| 編號 | 檔案 | 做什麼 | 相依於 | 被誰需要 |
|---|---|---|---|---|
{rows}

執行後，每個任務的結果會寫到 `{RESULT_DIR}/<編號>.md`。

## 如何結合

{plan.integration}

## 派工順序

派工時要附上任務檔裡「你會拿到的檔案」。前一批全部完成後才能開始下一批；同一批內彼此獨立，可以同時進行。

{waves}

## 代號對照（不要傳給 agent）

{codes}

## 待確認

{questions}
"""
