"""沙盒裡的 HTTP API：收 prompt（和檔案），交給 `claude -p` 執行。"""

import asyncio
import base64
import json
import os
import shutil
import signal
import tempfile
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from pathlib import Path, PurePosixPath
from typing import Annotated, Any
from uuid import UUID

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import AfterValidator, Base64Bytes, BaseModel, Field

WORKSPACE = os.environ.get("AGENT_WORKDIR", "/workspace")
API_VERSION = 3  # 不相容的改動要加一，呼叫端用它判斷映像是否太舊
TIMEOUT = float(os.environ.get("TIMEOUT_SECONDS") or 1800)
# 執行過程的副產品，不是成果
IGNORED = {
    ".git", ".venv", "venv", "node_modules", "__pycache__",
    ".cache", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".DS_Store",
}

if not (os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or os.environ.get("ANTHROPIC_API_KEY")):
    raise SystemExit("缺少 token：請設定 CLAUDE_CODE_OAUTH_TOKEN 或 ANTHROPIC_API_KEY")

app = FastAPI(title="sandbox-agent")


def inside(path: str) -> str:
    parts = PurePosixPath(path)
    if parts.is_absolute() or ".." in parts.parts or not parts.name:
        raise ValueError("必須是工作資料夾裡的相對路徑")
    return path


RelativePath = Annotated[str, AfterValidator(inside)]


class BaseRequest(BaseModel):
    prompt: str = Field(min_length=1)
    json_schema: dict[str, Any] | None = Field(None, description="要求結構化輸出")
    system_prompt: str | None = None
    model: str | None = None


class PromptRequest(BaseRequest):
    session_id: UUID | None = Field(None, description="接續先前的對話；省略則是全新的 agent")


class TaskRequest(BaseRequest):
    files: dict[RelativePath, Base64Bytes] = Field({}, description="agent 看得到的檔案：路徑 → base64")


class PromptResponse(BaseModel):
    result: str
    structured_output: Any = None
    session_id: str
    cost_usd: float | None = None


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "api_version": API_VERSION}


def show(req: BaseRequest, files: list[str] | None = None) -> None:
    """把收到的 prompt 印到容器的 log。"""
    given = f"\n附上的檔案：{'、'.join(files)}" if files else ""
    # 一次印完，同時收到多個 prompt 時才不會交錯；flush 讓 docker logs 立刻看得到
    print(f"\n===== 收到 prompt ====={given}\n{req.prompt}\n===== prompt 結束 =====", flush=True)


def command(req: BaseRequest, *output_format: str) -> list[str]:
    # 隔離由容器負責，所以容器內不再做權限檢查
    cmd = ["claude", "-p", "--permission-mode", "bypassPermissions"]
    cmd += ["--output-format", *output_format]
    if req.json_schema is not None:
        cmd += ["--json-schema", json.dumps(req.json_schema)]
    if req.system_prompt:
        cmd += ["--system-prompt", req.system_prompt]
    if req.model:
        cmd += ["--model", req.model]
    return cmd


@app.post("/prompt")
async def prompt(req: PromptRequest) -> PromptResponse:
    """在容器共用的 /workspace 執行，做完才回應。"""
    show(req)
    cmd = command(req, "json")
    if req.session_id:
        cmd += ["--resume", str(req.session_id)]
    code, out, err = await run(cmd, req.prompt)
    try:
        reply = json.loads(out)
    except json.JSONDecodeError:
        detail = (err or out).strip()[-2000:]
        raise HTTPException(502, f"claude 結束碼 {code}：{detail}") from None
    if code != 0 or reply.get("is_error"):
        reason = reply.get("result") or reply.get("errors") or reply.get("subtype")
        raise HTTPException(502, f"claude 回報錯誤：{reason}")
    return PromptResponse(
        result=reply.get("result") or "",
        structured_output=reply.get("structured_output"),
        session_id=reply["session_id"],
        cost_usd=reply.get("total_cost_usd"),
    )


@app.post("/task")
async def task(req: TaskRequest) -> StreamingResponse:
    """在全新的資料夾裡執行，裡面只有 files。

    即時回傳 claude 的事件，每行一個 JSON；最後一行是 {"type": "exit", ...}，
    其中 files 是 agent 新增或改過的所有檔案（base64）。
    呼叫端斷線時會中止 agent。
    """
    show(req, list(req.files))
    return StreamingResponse(run_task(req), media_type="application/x-ndjson")


async def run_task(req: TaskRequest) -> AsyncIterator[bytes]:
    folder = Path(tempfile.mkdtemp(prefix="task-"))
    try:
        for path, content in req.files.items():
            target = folder / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        cmd = command(req, "stream-json", "--verbose", "--include-partial-messages")
        end: dict[str, Any] = {"type": "exit"}
        async with aclosing(stream(cmd, req.prompt, str(folder), end)) as chunks:
            async for chunk in chunks:
                yield chunk
        end["files"] = {
            path: base64.b64encode(content).decode()
            for path, content in changed_files(folder, req.files).items()
        }
        yield b"\n" + json.dumps(end).encode() + b"\n"
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def changed_files(folder: Path, given: dict[str, bytes]) -> dict[str, bytes]:
    """agent 新增或改過的檔案；刪掉的不會列出。"""
    before = {str(PurePosixPath(path)): content for path, content in given.items()}
    changed = {}
    for root, dirs, names in os.walk(folder):
        dirs[:] = [name for name in dirs if name not in IGNORED]
        for name in names:
            file = Path(root, name)
            if name in IGNORED or file.is_symlink() or not file.is_file():
                continue
            try:
                content = file.read_bytes()
            except OSError:
                continue
            path = file.relative_to(folder).as_posix()
            if before.get(path) != content:
                changed[path] = content
    return dict(sorted(changed.items()))


async def stream(
    cmd: list[str], stdin: str, cwd: str, end: dict[str, Any]
) -> AsyncGenerator[bytes]:
    """逐段送出 claude 的輸出；結束碼和錯誤訊息寫進 end。"""
    proc = await spawn(cmd, cwd)
    stderr = asyncio.create_task(proc.stderr.read())
    deadline = asyncio.get_running_loop().time() + TIMEOUT
    error = ""
    try:
        try:
            proc.stdin.write(stdin.encode())
            await proc.stdin.drain()
            proc.stdin.close()
        except ConnectionError:
            pass  # claude 提早結束，原因在 stderr
        try:
            async with asyncio.timeout_at(deadline):
                chunk = await proc.stdout.read(65536)
            while chunk:
                yield chunk
                async with asyncio.timeout_at(deadline):
                    chunk = await proc.stdout.read(65536)
            await proc.wait()
            error = (await stderr).decode(errors="replace").strip()[-2000:]
        except TimeoutError:
            error = f"超過 {TIMEOUT:g} 秒，已中止"
    finally:
        # 斷線時這裡已被取消，不能再 await，所以只送出訊號
        kill(proc)
        stderr.cancel()
    end.update(code=proc.returncode, error=error)


async def spawn(cmd: list[str], cwd: str) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        *cmd,
        cwd=cwd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,  # 中止時要連同 agent 啟動的程式一起停掉
    )


def kill(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        os.killpg(proc.pid, signal.SIGKILL)


async def run(cmd: list[str], stdin: str) -> tuple[int, str, str]:
    proc = await spawn(cmd, WORKSPACE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin.encode()), TIMEOUT)
    except TimeoutError:
        raise HTTPException(504, f"超過 {TIMEOUT:g} 秒，已中止") from None
    finally:
        kill(proc)
        await proc.wait()
    return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")
