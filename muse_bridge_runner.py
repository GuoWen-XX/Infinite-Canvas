"""Run a single Muse browser action with a bounded subprocess lifetime."""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time


RETRYABLE_ACTIONS = {"status", "open_login", "poll", "download"}
BROWSER_UNAVAILABLE = {
    "ok": False,
    "error_code": "browser_unavailable",
    "message": "无法启动或连接 ego-lite 浏览器，请确认浏览器已安装并可启动",
}
BROWSER_TIMEOUT = {
    "ok": False,
    "error_code": "browser_timeout",
    "message": "Muse 浏览器响应超时，请检查浏览器状态",
}
BRIDGE_ERROR = {"ok": False, "error_code": "bridge_error", "message": "Muse 浏览器步骤失败，请核对原会话"}
LAUNCH_FAILURE = re.compile(
    r"failed to (?:connect|start|launch)|could not (?:connect|start|launch)|"
    r"connection (?:failed|refused|error)|econnrefused|(?:start|launch)(?:up)? (?:failed|error)",
    re.IGNORECASE,
)


class MuseBridge:
    def __init__(self, work_dir, mock=None):
        self.work_dir = Path(work_dir).resolve()
        self.mock = os.getenv("MUSE_BRIDGE_MOCK") == "1" if mock is None else mock
        self.script = Path(__file__).resolve().parent / "tools" / "muse_bridge.mjs"

    def __call__(self, action, **payload):
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", suffix=".json", dir=self.work_dir, delete=False
        ) as request:
            path = Path(request.name)
        try:
            path.write_text(json.dumps({"action": action, **payload}), encoding="utf-8")
            if self.mock:
                command = ["node", str(self.script), "--mock", str(path)]
            else:
                # URI encoding keeps paths out of the JavaScript string syntax.
                script_uri = self.script.as_uri().replace("'", "%27")
                request_uri = path.as_uri().replace("'", "%27")
                program = f"await (await import('{script_uri}')).run('{request_uri}')"
                command = ["ego-browser", "nodejs", "-e", program]
            response = self._run(command, action)
            if action in RETRYABLE_ACTIONS and response.get("error_code") == "browser_unavailable":
                time.sleep(2)
                return self._run(command, action)
            return response
        finally:
            path.unlink(missing_ok=True)

    def _run(self, command, action):
        try:
            result = subprocess.run(command, capture_output=True, encoding="utf-8",
                                    errors="replace", timeout=150 if action == "submit" else 75)
        except subprocess.TimeoutExpired:
            return BROWSER_TIMEOUT.copy()
        except OSError:
            return (BRIDGE_ERROR if self.mock else BROWSER_UNAVAILABLE).copy()
        if result.returncode:
            launch_failed = LAUNCH_FAILURE.search(f"{result.stdout}\n{result.stderr}")
            return (BROWSER_UNAVAILABLE if not self.mock and launch_failed else BRIDGE_ERROR).copy()
        for line in result.stdout.splitlines():
            if line.startswith("IC_MUSE_RESULT "):
                try:
                    response = json.loads(line.removeprefix("IC_MUSE_RESULT "))
                except ValueError:
                    continue
                if isinstance(response, dict):
                    return response
        return BRIDGE_ERROR.copy()
