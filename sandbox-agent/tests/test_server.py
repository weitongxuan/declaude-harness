"""跑法：uv run --no-project --with fastapi --with httpx --with httpx2 --with pytest pytest"""

import base64
import importlib
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent))
SESSION = "11111111-1111-4111-8111-111111111111"
OK = {"result": "好", "session_id": SESSION, "total_cost_usd": 0.1, "is_error": False}


@pytest.fixture
def start(tmp_path, monkeypatch):
    """用假的 claude 執行檔啟動 server；body 是它收到 stdin 之後要做的事。"""

    def make(body, timeout="10"):
        fake = tmp_path / "bin" / "claude"
        fake.parent.mkdir()
        fake.write_text(
            f"#!{sys.executable}\nimport json, os, subprocess, sys, time\n"
            "json.dump({'args': sys.argv[1:], 'stdin': sys.stdin.read()}, open('call.json', 'w'))\n"
            + body
        )
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", str(fake.parent), prepend=":")
        monkeypatch.setenv("AGENT_WORKDIR", str(tmp_path))
        monkeypatch.setenv("TIMEOUT_SECONDS", timeout)
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fake")
        sys.modules.pop("server", None)
        return TestClient(importlib.import_module("server").app)

    return make


def reply(data, code=0):
    return f"print({json.dumps(data)!r}); sys.exit({code})"


def test_prompt(start, tmp_path):
    r = start(reply(OK)).post("/prompt", json={"prompt": "--做事"})
    assert r.status_code == 200
    assert r.json() == {
        "result": "好", "structured_output": None, "session_id": SESSION, "cost_usd": 0.1,
    }
    call = json.loads((tmp_path / "call.json").read_text())
    assert call["stdin"] == "--做事" and "--resume" not in call["args"]
    assert "bypassPermissions" in call["args"]


def test_options_are_forwarded(start, tmp_path):
    r = start(reply({**OK, "structured_output": {"a": 1}})).post("/prompt", json={
        "prompt": "x", "session_id": SESSION, "json_schema": {"type": "object"},
        "system_prompt": "s", "model": "haiku",
    })
    assert r.json()["structured_output"] == {"a": 1}
    args = json.loads((tmp_path / "call.json").read_text())["args"]
    for flag, value in [("--resume", SESSION), ("--json-schema", '{"type": "object"}'),
                        ("--system-prompt", "s"), ("--model", "haiku")]:
        assert args[args.index(flag) + 1] == value


@pytest.mark.parametrize("body,expected", [
    (reply({**OK, "is_error": True, "result": "Not logged in"}, 1), "Not logged in"),
    ("sys.exit('boom')", "boom"),
])
def test_claude_failure_is_502(start, body, expected):
    r = start(body).post("/prompt", json={"prompt": "x"})
    assert r.status_code == 502 and expected in r.json()["detail"]


def test_timeout_kills_child_processes(start, tmp_path):
    body = "p = subprocess.Popen(['sleep', '60']); open('pid', 'w').write(str(p.pid)); time.sleep(60)"
    assert start(body, timeout="1").post("/prompt", json={"prompt": "x"}).status_code == 504
    time.sleep(0.2)
    pid = (tmp_path / "pid").read_text()
    assert subprocess.run(["ps", "-p", pid], capture_output=True).returncode != 0


def events(response):
    return [json.loads(line) for line in response.text.splitlines() if line]


def b64(text):
    return base64.b64encode(text.encode()).decode()


# 假的 claude 固定會在自己的工作資料夾寫 call.json
LIST = "print(json.dumps({'type': 'result', 'cwd': os.getcwd(), 'seen': sorted(os.listdir('.'))}))"


def test_task_sends_and_returns_files(start, tmp_path):
    body = (
        "print(json.dumps({'type': 'a', 'x': 'y' * 200_000}))\n"
        "open('src/out.txt', 'w').write(open('src/in.txt').read() + '！')\n"
        "open('edit.txt', 'w').write('新')\nos.remove('gone.txt')\n"
        "os.makedirs('src/node_modules/a')\nopen('src/node_modules/a/x.js', 'w').close()\n"
        "os.symlink('/etc/hosts', 'link')\n" + LIST
    )
    r = start(body).post("/task", json={
        "prompt": "做事",
        "files": {"./src/in.txt": b64("你好"), "edit.txt": b64("舊"), "gone.txt": b64("x")},
    })
    a, result, end = events(r)
    assert a["type"] == "a" and result["seen"] == ["call.json", "edit.txt", "link", "src"]
    assert end["code"] == 0 and end["error"] == ""
    assert set(end["files"]) == {"src/out.txt", "edit.txt", "call.json"}  # 沒改過的不傳回
    assert base64.b64decode(end["files"]["src/out.txt"]).decode() == "你好！"
    call = json.loads(base64.b64decode(end["files"]["call.json"]))
    assert call["stdin"] == "做事" and "stream-json" in call["args"]
    assert not Path(result["cwd"]).exists()  # 用完就清掉


def test_received_prompts_are_printed(start, capfd):
    client = start("print(json.dumps({'type': 'result', 'result': '', 'session_id': 's'}))")
    client.post("/task", json={"prompt": "第一行\n第二行", "files": {"src/a.txt": b64("內容")}})
    out = capfd.readouterr().out
    assert "第一行\n第二行" in out and "src/a.txt" in out and "內容" not in out
    client.post("/prompt", json={"prompt": "單純提問"})
    assert "單純提問" in capfd.readouterr().out


def test_tasks_do_not_see_each_other(start):
    client = start("open('mine', 'w').close()\n" + LIST)
    seen = [events(client.post("/task", json={"prompt": "x"}))[0]["seen"] for _ in range(2)]
    assert seen == [["call.json", "mine"]] * 2


def test_task_reports_failure(start):
    r = start("print('partial', end=''); sys.exit('boom')").post("/task", json={"prompt": "x"})
    end = json.loads(r.text.splitlines()[-1])
    assert set(end.pop("files")) == {"call.json"}
    assert end == {"type": "exit", "code": 1, "error": "boom"}


def test_task_timeout(start):
    r = start("time.sleep(60)", timeout="1").post("/task", json={"prompt": "x"})
    assert "已中止" in events(r)[-1]["error"]


@pytest.mark.parametrize("payload", [
    {"files": {"../x": ""}}, {"files": {"/etc/x": ""}}, {"files": {"a": "不是 base64"}},
])
def test_task_rejects_bad_files(start, payload):
    assert start(LIST).post("/task", json={"prompt": "x", **payload}).status_code == 422


@pytest.mark.parametrize("payload", [{}, {"prompt": ""}, {"prompt": "x", "session_id": "../x"}])
def test_bad_request(start, payload):
    assert start(reply(OK)).post("/prompt", json=payload).status_code == 422


def test_non_json_content_type_is_rejected(start):
    """網頁不經 CORS 預檢就能送出 text/plain，不能讓它觸發 agent。"""
    r = start(reply(OK)).post(
        "/prompt", content='{"prompt":"x"}', headers={"content-type": "text/plain"}
    )
    assert r.status_code == 422


def test_refuses_to_start_without_token(monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    sys.modules.pop("server", None)
    with pytest.raises(SystemExit):
        importlib.import_module("server")
