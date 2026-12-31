"""Run a single Muse browser action with a bounded subprocess lifetime."""

import json
import os
from pathlib import Path
import subprocess
import tempfile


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
            result = subprocess.run(command, capture_output=True, encoding="utf-8",
                                    errors="replace", timeout=150 if action == "submit" else 75)
            if result.returncode:
                raise RuntimeError(f"Muse bridge exited with code {result.returncode}")
            for line in result.stdout.splitlines():
                if line.startswith("IC_MUSE_RESULT "):
                    response = json.loads(line.removeprefix("IC_MUSE_RESULT "))
                    if isinstance(response, dict):
                        return response
            raise RuntimeError("Muse bridge returned no result")
        finally:
            path.unlink(missing_ok=True)
