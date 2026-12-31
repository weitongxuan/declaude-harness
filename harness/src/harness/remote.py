"""把 prompt 交給沙盒 agent 的 HTTP API（見 sandbox-agent）。"""

import base64
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPException, HTTPResponse

from .claude import ClaudeError, EventReader, Reply, T, ignore

API_VERSION = 2  # 要和 sandbox-agent/server.py 相同

# 不走系統代理：agent 通常在本機或內網
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def normalize_url(url: str) -> str:
    """接受 localhost:8787 這種省略 http:// 的寫法。"""
    url = url.strip().rstrip("/")
    if "://" not in url:
        url = f"http://{url}"
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"不是有效的 agent 網址：{url}")
    return url


@dataclass
class RemoteClaude:
    url: str
    model: str | None = None

    def run_task(
        self,
        prompt: str,
        output: type[T],
        files: dict[str, bytes],
        outputs: list[str],
        on_progress: Callable[[str], None] = ignore,
    ) -> tuple[Reply[T], dict[str, bytes]]:
        """agent 只看得到 files；回傳它的回覆和 outputs 的內容。"""
        body = {
            "prompt": prompt,
            "json_schema": output.model_json_schema(),
            "model": self.model,
            "files": {path: base64.b64encode(data).decode() for path, data in files.items()},
            "outputs": outputs,
        }
        on_progress("送出任務")
        reader = EventReader(on_progress, ignore)
        request = urllib.request.Request(
            f"{self.url}/task",
            data=json.dumps(body).encode(),
            headers={"content-type": "application/json"},
        )
        with self._open(request, timeout=None) as response:  # 任務多久都等，逾時由 agent 控制
            try:
                for line in response:
                    reader.feed(line.decode(errors="replace"))
            except (OSError, HTTPException) as e:
                raise ClaudeError(f"與 agent {self.url} 的連線中斷：{e}", usage=reader.usage) from e
        if reader.exit is None:
            raise ClaudeError(f"與 agent {self.url} 的連線中斷", usage=reader.usage)
        reply = reader.finish(output, reader.exit["code"], reader.exit["error"])
        returned = reader.exit["files"]
        return reply, {p: base64.b64decode(returned[p]) for p in outputs if p in returned}

    def check(self) -> None:
        """確認 agent 連得上，而且版本相容。"""
        with self._open(f"{self.url}/health", timeout=10) as response:
            try:
                version = json.load(response).get("api_version")
            except (ValueError, AttributeError):
                raise ClaudeError(f"{self.url} 不是沙盒 agent") from None
        if version != API_VERSION:
            raise ClaudeError(f"agent {self.url} 的版本不合，請重新建置並啟動 sandbox-agent")

    def _open(self, request: urllib.request.Request | str, timeout: float | None) -> HTTPResponse:
        try:
            return _opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:500]
            raise ClaudeError(f"agent {self.url} 回應 {e.code}：{detail}") from e
        except (OSError, HTTPException) as e:
            raise ClaudeError(f"連不上 agent {self.url}：{getattr(e, 'reason', e)}") from e
