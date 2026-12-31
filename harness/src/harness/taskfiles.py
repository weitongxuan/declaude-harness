"""把 Plan 寫成資料夾：index.md、共同規則，加上每個任務一個檔案。"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .models import (
    PLACEHOLDER, Check, Evaluation, Placeholder, Plan, Review, Task, TaskResult, Usage,
)

CONSTITUTION = "00-constitution.md"
RESULT_DIR = "result"
SUMMARY = "summary.md"
REVIEW = "review.md"
EVALUATION = "evaluation.md"
SPENT, SPENT_BEFORE = "花費 token", "先前執行花費 token"  # 結果檔裡的名稱
PASSED = "全部通過"
NO_IMPROVEMENT = "不需要改進。"
ACTION = {"create": "建立", "modify": "修改"}


@dataclass
class FollowUp:
    """整體評估後產生的 plan，從哪一份接續、要改進什麼。"""

    previous: Path
    improvements: list[str]


def task_filename(task: Task) -> str:
    slug = re.sub(r"[^\w]+", "-", task.file).strip("-")[-60:]
    return f"{task.id:02d}-{slug}.md"


def write_plan(
    plan: Plan, instruction: str, cwd: Path, folder: Path, usage: Usage | None,
    follow: FollowUp | None = None,
) -> None:
    folder.mkdir(parents=True)
    for task in plan.tasks:
        (folder / task_filename(task)).write_text(render_task(plan, task), encoding="utf-8")
    (folder / CONSTITUTION).write_text(render_constitution(plan), encoding="utf-8")
    index = render_index(plan, instruction, cwd, usage, follow)
    (folder / "index.md").write_text(index, encoding="utf-8")


def read_brief(folder: Path, task: Task, extra: list[str]) -> str:
    """派工時交給 agent 的全部內容：共同規則加上它自己的任務檔。

    extra 是前置任務多交的檔案，規劃時還不知道有它們。
    """
    paths = [folder / CONSTITUTION, folder / task_filename(task)]
    parts = [p.read_text(encoding="utf-8") for p in paths]
    if extra:
        parts.append(f"你還會拿到這些檔案：{code_list(extra)}\n")
    return "\n---\n\n".join(parts)


def render_redo(plan: Plan, previous: TaskResult, unmet: list[Check]) -> str:
    """接在原本的任務後面，請 agent 把沒完成的補上。"""
    files = previous.delivered
    where = (
        f"先前交出的檔案已經放在工作目錄：{code_list(files)}。以它們為基礎繼續，已經符合的部分保持不變。"
        if files
        else "先前沒有交出任何檔案。"
    )
    # 上次的回報和未完成項目都可能寫到真正的字
    items = "\n".join(f"- [ ] {one_line(f'{c.condition}：{c.reason}')}" for c in unmet)
    items, output = plan.conceal(items), plan.conceal(previous.output)
    return f"""
---

# 這項任務還沒完成，請補做

{where}

## 先前的回報

{output}

## 還沒完成的項目

{items}

補做之後，上面任務的全部完成條件都要符合。
"""


def one_line(text: str) -> str:
    return " ".join(text.split())


def result_path(folder: Path, task: Task) -> Path:
    return folder / RESULT_DIR / f"{task.id:02d}.md"


def code_list(files: Iterable[str]) -> str:
    return "、".join(f"`{file}`" for file in files)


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
        path = result_path(folder, task)
        if path.is_file() and (cwd / task.file).is_file():
            text = path.read_text(encoding="utf-8")
            if re.match(r"# 任務 \d+ 結果：完成\n", text):
                listed = re.search(r"^- 檔案：(.*)$", text, re.M)
                names = dict.fromkeys([task.file, *re.findall(r"`([^`]+)`", listed[1] if listed else "")])
                files = {f: (cwd / f).read_bytes() for f in names if (cwd / f).is_file()}
                finished[task.id] = TaskResult(
                    ok=True, output=read_report(path).split("\n\n", 2)[-1], files=files
                )
    return finished


def render_usage(usage: Usage | None) -> str:
    if usage is None:
        return "未知（claude 沒有回報）"
    read = usage.input + usage.cache_read + usage.cache_write
    return (
        f"{read + usage.output:,}（輸入 {read:,}，其中快取讀取 {usage.cache_read:,}、"
        f"快取寫入 {usage.cache_write:,}；輸出 {usage.output:,}）"
    )


def read_usage(line: str) -> Usage | None:
    """讀回 render_usage 寫的內容。"""
    numbers = re.search(
        r"（輸入 ([\d,]+)，其中快取讀取 ([\d,]+)、快取寫入 ([\d,]+)；輸出 ([\d,]+)）", line
    )
    if numbers is None:
        return None
    read, cache_read, cache_write, output = (int(n.replace(",", "")) for n in numbers.groups())
    return Usage(
        calls=1, input=read - cache_read - cache_write,
        cache_read=cache_read, cache_write=cache_write, output=output,
    )


def read_report(path: Path) -> str:
    """結果檔裡，檔案全文之前的部分。"""
    return path.read_text(encoding="utf-8").split("\n## 檔案內容")[0].strip()


def read_header(path: Path) -> dict[str, str]:
    """結果檔開頭的「- 名稱：內容」；檔案不存在就是空的。"""
    if not path.is_file():
        return {}
    header = (path.read_text(encoding="utf-8").split("\n\n") + [""])[1]
    return dict(re.findall(r"^- (.+?)：(.*)$", header, re.M))


def render_content(file: str, content: bytes) -> str:
    """agent 做出來的檔案全文，保持它交回的樣子，代號不換回。"""
    heading = f"\n## 檔案內容：`{file}`\n\n"
    try:
        text = content.decode()
    except UnicodeDecodeError:
        return f"{heading}不是文字檔，沒有附上。\n"
    # 圍欄要比內容裡最長的一串反引號還長，內容才不會提早結束
    fence = "`" * max([3, *(len(run) + 1 for run in re.findall(r"`+", text))])
    language = Path(file).suffix.removeprefix(".")
    end = "" if text.endswith("\n") else "\n"
    return f"{heading}{fence}{language}\n{text}{end}{fence}\n"


def write_result(folder: Path, task: Task, agent: str, seconds: float, result: TaskResult) -> None:
    """結果檔名就是任務編號，例如 result/01.md。"""
    path = result_path(folder, task)
    path.parent.mkdir(exist_ok=True)
    before = ""
    if old := read_header(path):  # 重新執行會蓋掉舊的結果檔，花掉的 token 要留下來
        spent = [read_usage(old.get(SPENT, ""))]
        if SPENT_BEFORE in old:
            spent.append(read_usage(old[SPENT_BEFORE]))
        before = f"- {SPENT_BEFORE}：{render_usage(Usage.total(spent))}\n"
    skipped = "".join(f"  - {file}：{reason}\n" for file, reason in result.skipped.items())
    skipped = f"- 沒有寫入專案的檔案：\n{skipped}" if skipped else ""
    contents = "".join(render_content(file, content) for file, content in result.files.items())
    path.write_text(
        f"""\
# 任務 {task.id:02d} 結果：{"完成" if result.ok else "失敗"}

- 任務：[{task.title}](../{task_filename(task)})
- 檔案：{code_list(result.delivered or [task.file])}
{skipped}- agent：{agent}
- 花費時間：{seconds:.0f} 秒
- {SPENT}：{render_usage(result.usage)}
{before}
{result.output}
{contents}""",
        encoding="utf-8",
    )


def read_review(folder: Path) -> str:
    path = folder / RESULT_DIR / REVIEW
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def review_passed(folder: Path) -> bool:
    """最後一次檢查是不是全部通過。"""
    return re.findall(r"^## 第 \d+ 次檢查：(.*)$", read_review(folder), re.M)[-1:] == [PASSED]


def write_review(plan: Plan, folder: Path, review: Review, usage: Usage | None) -> None:
    """每次檢查都接在後面，保留先前的紀錄。"""

    def shown(text: str) -> str:
        return one_line(text).replace("<", "\\<")  # 不然 <head> 這種文字會被當成 HTML

    before = read_review(folder) or "# 驗收紀錄\n"
    number = len(re.findall(r"^## 第 \d+ 次檢查：", before, re.M)) + 1
    count = sum(map(len, review.unmet.values()))
    text = f"\n## 第 {number} 次檢查：{f'{count} 個項目未完成' if count else PASSED}\n\n"
    text += f"- {SPENT}：{render_usage(usage)}\n"
    files = {t.id: t.file for t in plan.tasks}
    for task in sorted(review.tasks, key=lambda t: t.id):
        text += f"\n### 任務 {task.id:02d} `{files[task.id]}`\n\n"
        for check in task.checks:
            reason = f"：{check.reason}" if check.reason and not check.met else ""
            text += f"- [{'x' if check.met else ' '}] {shown(check.condition + reason)}\n"
    if review.notes:
        text += "\n### 需要你處理\n\n" + "".join(f"- {shown(n)}\n" for n in review.notes)
    (folder / RESULT_DIR / REVIEW).write_text(before + plan.restore(text), encoding="utf-8")


def read_instruction(folder: Path) -> str:
    """使用者的原始指令。"""
    index = (folder / "index.md").read_text(encoding="utf-8")
    quoted = re.search(r"^原始指令：\n\n((?:>.*\n)+)", index, re.M)
    if quoted is None:
        raise PlanFolderError(f"{folder / 'index.md'} 裡沒有「原始指令」")
    return "\n".join(line[1:].removeprefix(" ") for line in quoted[1].splitlines())


def previous_folders(folder: Path) -> list[Path]:
    """這份 plan 接續自哪些 plan，由近到遠。"""
    found: list[Path] = []
    while (index := folder / "index.md").is_file():
        origin = re.search(r"^接續自：\[(.+?)\]", index.read_text(encoding="utf-8"), re.M)
        if origin is None or (folder := folder.parent / origin[1]) in found:
            break
        found.append(folder)
    return found


def evaluated(folder: Path) -> bool:
    """已經做過整體評估，而且不需要改進或已經有接續的 plan。"""
    path = folder / RESULT_DIR / EVALUATION
    if not path.is_file():
        return False
    if path.read_text(encoding="utf-8").rstrip().endswith(NO_IMPROVEMENT):
        return True
    return any(previous_folders(other.parent)[:1] == [folder] for other in folder.parent.glob("*/index.md"))


def write_evaluation(folder: Path, evaluation: Evaluation, usage: Usage | None) -> None:
    """每次評估都接在後面；產生新 plan 時失敗的話，會再評估一次。"""

    def shown(text: str) -> str:
        return one_line(text).replace("<", "\\<")

    path = folder / RESULT_DIR / EVALUATION
    before = path.read_text(encoding="utf-8") if path.is_file() else ""
    items = "\n".join(f"{i}. {shown(item)}" for i, item in enumerate(evaluation.improvements, 1))
    path.write_text(
        f"""\
{before}# 整體評估

- {SPENT}：{render_usage(usage)}

{shown(evaluation.assessment)}

## 要改進的項目

{items or NO_IMPROVEMENT}

""",
        encoding="utf-8",
    )


Row = tuple[str, str, Usage | None]  # 項目、agent、用量


def sum_known(rows: list[Row]) -> Usage:
    return Usage.total(usage for *_, usage in rows if usage is not None)


def usage_rows(plan: Plan, folder: Path) -> tuple[list[Row], int]:
    """這份 plan 的每一筆用量，以及完成的任務數；資料都來自 index.md 和結果檔。"""
    rows: list[Row] = []
    for number, previous in reversed(list(enumerate(previous_folders(folder), 1))):
        name = f"[前 {number} 輪](../../{previous.name}/{RESULT_DIR}/{SUMMARY})"
        try:
            older, _ = usage_rows_of_round(read_plan(previous)[0], previous)
        except (PlanFolderError, OSError):
            rows.append((name, "—", None))
            continue
        rows.append((name, "—", sum_known(older)))
        if any(usage is None for *_, usage in older):
            rows.append((f"前 {number} 輪沒有紀錄的部分", "—", None))
    current, done = usage_rows_of_round(plan, folder)
    return rows + current, done


def usage_rows_of_round(plan: Plan, folder: Path) -> tuple[list[Row], int]:
    index = (folder / "index.md").read_text(encoding="utf-8")
    planning = re.search(r"^規劃花費 token：.*$", index, re.M)
    rows: list[Row] = [("主 claude（規劃）", "—", read_usage(planning[0]) if planning else None)]
    if reviews := re.findall(rf"^- {SPENT}：(.*)$", read_review(folder), re.M):
        spent = Usage.total(map(read_usage, reviews))
        rows.append((f"主 claude（驗收 {len(reviews)} 次）", "—", spent))
    done = 0
    for task in plan.tasks:
        path = result_path(folder, task)
        if not (header := read_header(path)):
            continue
        ok = path.read_text(encoding="utf-8").startswith(f"# 任務 {task.id:02d} 結果：完成\n")
        done += ok
        name = f"[{task.id:02d}]({path.name}) `{task.file}`{'' if ok else '（失敗）'}"
        rows.append((name, header.get("agent", "—"), read_usage(header.get(SPENT, ""))))
        if SPENT_BEFORE in header:
            name = f"{task.id:02d} 先前的執行"
            rows.append((name, "—", read_usage(header[SPENT_BEFORE])))
    evaluation = folder / RESULT_DIR / EVALUATION
    if evaluation.is_file():
        text = evaluation.read_text(encoding="utf-8")
        spent = Usage.total(map(read_usage, re.findall(rf"^- {SPENT}：(.*)$", text, re.M)))
        rows.append(("主 claude（整體評估）", "—", spent))
    return rows, done


def write_summary(plan: Plan, folder: Path) -> None:
    """統計用量，包含先前幾次執行，以及接續的前幾份 plan。"""
    rows, done = usage_rows(plan, folder)

    def cells(usage: Usage | None) -> str:
        if usage is None:
            return "未知 | | | |"
        read = usage.input + usage.cache_read + usage.cache_write
        numbers = [read + usage.output, read, usage.cache_read, usage.cache_write, usage.output]
        return " | ".join(f"{n:,}" for n in numbers) + " |"

    columns = "token 總數 | 輸入（含快取） | 其中快取讀取 | 其中快取寫入 | 輸出 |"
    table = "\n".join(f"| {name} | {agent} | {cells(usage)}" for name, agent, usage in rows)
    agents = list(dict.fromkeys(agent for _, agent, _ in rows if agent != "—"))
    by_agent = ""
    if len(agents) > 1:
        lines = "\n".join(
            f"| {agent} | {cells(sum_known([row for row in rows if row[1] == agent]))}" for agent in agents
        )
        by_agent = f"\n## 依 agent 位置\n\n| agent | {columns}\n|---|---:|---:|---:|---:|---:|\n{lines}\n"
    unknown = "\n有項目的用量未知，沒有算進合計，實際花費會更多。\n" if None in [r[2] for r in rows] else ""
    (folder / RESULT_DIR / SUMMARY).write_text(
        f"""\
# 執行總結

完成 {done} / {len(plan.tasks)} 個任務。

## 花費 token

每個任務都由一個全新的 agent 執行。

| 項目 | agent | {columns}
|---|---|---:|---:|---:|---:|---:|
{table}
| **全部合計** | | {cells(sum_known(rows))}
{unknown}{by_agent}""",
        encoding="utf-8",
    )


def restore_files(plan: Plan, results: dict[int, TaskResult], cwd: Path) -> list[str]:
    """把每個任務交出的檔案裡的代號換回正確的字；回傳需要使用者檢查的事項。"""
    warnings = []
    for task in plan.tasks:
        written = ""
        files = results[task.id].delivered
        for file in files:
            path = cwd / file
            try:
                text = path.read_bytes().decode()
                restored = plan.restore(text)
                if restored != text:
                    path.write_bytes(restored.encode())
                written += restored
            except UnicodeDecodeError:
                pass  # 圖片之類的檔案，沒有代號可換
            except OSError as e:
                warnings.append(f"{file} 的代號無法換回：{e}")
        expected = set(PLACEHOLDER.findall(task.instructions))
        if missing := sorted(code for code in expected if plan.restore(code) not in written):
            words = "、".join(f"{code}（{plan.restore(code)}）" for code in missing)
            warnings.append(f"{'、'.join(files)} 裡沒有出現 {words}")
    return warnings


def render_constitution(plan: Plan) -> str:
    # 不寫絕對路徑：任務可能在沙盒裡執行，專案位置會不同
    rules = "\n".join(f"- {rule}" for rule in plan.constitution)
    codes = (
        "- 像 `[NAME_1]` 這種方括號代號就是要寫進檔案的正式文字。原樣照寫，包含方括號，"
        "不要翻譯、改寫、猜測它的意思，也不要換成別的內容。自己取檔名時不要用到它。\n"
        if plan.placeholders
        else ""
    )
    return f"""\
# 共同規則

所有任務都必須遵守。和任務說明衝突時，以這裡為準，並回報衝突。

## 工作方式

- 你目前的工作目錄就是專案根目錄，所有路徑都相對於它。這裡可能只有你需要的檔案，沒看到其他檔案是正常的，不用回報。
- 任務指定的檔案一定要交出來。完成它確實需要別的檔案時，可以一併建立或修改，並列在回報的檔案清單裡；沒列出的不會保留。和這項任務無關的問題，回報即可，不要動手改。
- 任務提到、但你沒拿到的檔案由別人負責，不要自己補一份交出來。不要刪除檔案或改檔名。
- 任務缺少你需要的資訊時，不要猜，回報缺了什麼。
{codes}
## 專案規則

{rules}
"""


def render_task(plan: Plan, task: Task) -> str:
    """agent 只看得到這份和共同規則，所以不能依賴 index 或其他任務檔。"""
    inputs = code_list(plan.inputs(task))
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


def render_index(
    plan: Plan, instruction: str, cwd: Path, usage: Usage | None, follow: FollowUp | None
) -> str:
    def cell(text: str) -> str:
        return one_line(text).replace("|", "\\|")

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
    origin = improve = ""
    if follow:
        name = follow.previous.name
        origin = f"\n接續自：[{name}](../{name}/index.md)\n"
        items = "\n".join(f"- {one_line(item)}" for item in follow.improvements)
        improve = f"\n整體評估後，這一輪要改進的項目：\n\n{items}\n"
    return f"""\
# {cell(plan.goal)}

專案根目錄：`{cwd}`
{origin}
規劃花費 token：{render_usage(usage)}{calls}

原始指令：

{quoted}
{improve}
## 任務

每次派工都要把 [{CONSTITUTION}]({CONSTITUTION})（所有 agent 都要遵守的共同規則）和該任務的檔案一起交給 agent。

| 編號 | 檔案 | 做什麼 | 相依於 | 被誰需要 |
|---|---|---|---|---|
{rows}

執行後，每個任務的結果會寫到 `{RESULT_DIR}/<編號>.md`，驗收紀錄在 `{RESULT_DIR}/{REVIEW}`，token 用量的統計在 `{RESULT_DIR}/{SUMMARY}`。

## 如何結合

{plan.integration}

## 派工順序

派工時要附上任務檔裡「你會拿到的檔案」，以及前置任務多交的檔案（列在它們的結果檔）。前一批全部完成後才能開始下一批；同一批內彼此獨立，可以同時進行。

{waves}

## 代號對照（不要傳給 agent）

{codes}

## 待確認

{questions}
"""
