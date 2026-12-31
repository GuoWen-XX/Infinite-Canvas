import json
from pathlib import Path
import subprocess
import sys
import threading

import pytest
from fastapi.testclient import TestClient

# The bundled Windows Python starts with an isolated module search path.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main
from muse_bridge_runner import MuseBridge
from muse_video_queue import MuseJobError, MuseVideoQueue


PREFIX = "/api/muse-video"


class TrackedBridge:
    def __init__(self, root):
        self.mock = MuseBridge(root, mock=True)
        self.calls = []
        self.override = {}

    def __call__(self, action, **payload):
        self.calls.append((action, payload.get("job", {}).get("job_id")))
        if action in self.override:
            return self.override[action](**payload)
        return self.mock(action, **payload)


@pytest.fixture
def environment(tmp_path, monkeypatch):
    bridge = TrackedBridge(tmp_path)
    queue = MuseVideoQueue(tmp_path, bridge, autostart=False)
    monkeypatch.setattr(main, "_muse_queue", queue)
    client = TestClient(main.app)
    try:
        yield queue, bridge, client
    finally:
        queue.close()


def payload(node="node-a", images=None):
    return {"canvas_id": "canvas-a", "node_id": node, "output_node_id": "output-a",
            "prompt": "  仰拍庭院\n保留空格  ", "aspect_ratio": "16:9", "duration_sec": 5,
            "images": images or []}


def bind(client):
    status = client.get(PREFIX + "/status").json()
    response = client.post(PREFIX + "/bind-account",
                           json={key: status[key] for key in ("account_id", "account_label")})
    assert response.status_code == 200, response.text
    assert response.json()["account_bound"] is True


def new_job(client, node="node-a", images=None):
    response = client.post(PREFIX + "/jobs", json=payload(node, images))
    assert response.status_code == 200, response.text
    return response.json()["job"]


def act(client, job, action, body=None):
    response = client.post(f'{PREFIX}/jobs/{job["job_id"]}/{action}', json=body or {})
    assert response.status_code == 200, response.text
    return response.json()["job"]


@pytest.mark.parametrize("method,route", [
    ("get", "/status"), ("post", "/bind-account"), ("post", "/jobs"),
    ("get", "/jobs"), ("get", "/jobs/id"), ("post", "/jobs/id/check"),
    ("post", "/jobs/id/import"), ("post", "/jobs/id/cancel"), ("post", "/jobs/id/redownload"),
])
def test_remote_clients_are_rejected_before_any_bridge_call(environment, method, route):
    _, bridge, _ = environment
    remote = TestClient(main.app, client=("192.168.1.80", 52900), base_url="http://localhost")
    response = remote.request(method, PREFIX + route)
    assert response.status_code == 403
    assert bridge.calls == []


def test_current_verified_account_required(environment):
    _, _, client = environment
    assert client.get(PREFIX + "/status").json()["account_bound"] is False
    assert client.post(PREFIX + "/jobs", json=payload()).status_code == 409
    response = client.post(PREFIX + "/bind-account", json={"account_id": "wrong", "account_label": "Muse Mock"})
    assert response.status_code == 409
    bind(client)


def test_ordered_uploads_duplicate_and_filtered_list(environment, tmp_path):
    _, _, client = environment
    bind(client)
    img = tmp_path / "庭院.png"
    img.write_bytes(b"test png fixture")
    refs = [{"path_or_url": str(img), "name": name, "role": role}
            for name, role in [("庭院.png", "last_frame"), ("石径.png", "first_frame")]]
    job = new_job(client, images=refs)
    assert job["queue_position"] == 1
    assert job["id"] == job["job_id"]
    assert [item["name"] for item in job["images"]] == ["IC-000001_01_庭院.png", "IC-000001_02_石径.png"]
    assert all(Path(image["path"]).read_bytes() == img.read_bytes() for image in job["images"])
    assert job["structured_prompt"].endswith(payload()["prompt"])
    assert job["structured_prompt"].index("last_frame") < job["structured_prompt"].index("first_frame")
    assert job["job_id"] in job["structured_prompt"]
    duplicate = client.post(PREFIX + "/jobs", json=payload())
    assert duplicate.status_code == 409
    assert duplicate.json()["job_id"] == job["job_id"]
    new_job(client, "node-b")
    result = client.get(PREFIX + "/jobs", params={"canvas_id": "canvas-a", "node_id": "node-b"})
    assert [item["queue_position"] for item in result.json()["jobs"]] == [2]
    assert client.get(PREFIX + "/jobs/" + job["job_id"]).json()["job"] == job


@pytest.mark.parametrize("role", ["first_frame", "last_frame"])
def test_unique_frame_roles(environment, role):
    _, _, client = environment
    bind(client)
    image = {"path_or_url": "missing.png", "role": role}
    response = client.post(PREFIX + "/jobs", json=payload(images=[image, image]))
    assert response.status_code == 400
    assert "最多一张" in response.json()["message"]


def test_serial_queue_and_valid_mp4(environment, tmp_path):
    queue, bridge, client = environment
    bind(client)
    first, second = [new_job(client, node)["job_id"] for node in ("node-a", "node-b")]
    for expected in ("sent", "downloading", "completed"):
        assert queue.step()
        assert queue.get(first)["status"] == expected
        assert queue.get(second)["status"] == "queued"
    assert queue.get(first)["video_metadata"]["width"] == 16
    assert (tmp_path / "output/muse_video" / f"{first}.mp4").is_file()
    assert queue.step()
    assert queue.get(second)["status"] == "sent"
    assert [job for action, job in bridge.calls if action == "submit"] == [first, second]


def test_cancel_queued_and_stop_sent_requires_check(environment):
    queue, bridge, client = environment
    bind(client)
    cancelled, sent, queued = [new_job(client, node) for node in ("a", "b", "c")]
    assert act(client, cancelled, "cancel")["status"] == "cancelled"
    queue.step()
    stopped = act(client, sent, "cancel")
    assert stopped["status"] == "stopped"
    assert "消耗额度" in stopped["message"]
    assert not queue.step()
    assert queue.get(queued["job_id"])["status"] == "queued"
    assert act(client, sent, "check")["status"] == "downloading"
    queue.step()
    queue.step()
    assert [job for action, job in bridge.calls if action == "submit"] == [sent["job_id"], queued["job_id"]]


def test_disconnect_pauses_and_check_does_not_resubmit(environment):
    queue, bridge, client = environment
    bind(client)
    sent, queued = [new_job(client, node) for node in ("a", "b")]

    def timeout(job):
        state = json.loads(queue.store.read_text(encoding="utf-8"))
        assert state["jobs"][job["job_id"]]["status"] == "submitting"
        raise subprocess.TimeoutExpired("mock", 1)

    bridge.override["submit"] = timeout
    assert queue.step()
    assert queue.get(sent["job_id"])["status"] == "needs_verification"
    assert client.get(PREFIX + "/status").json()["account_paused"]
    bind(client)
    bridge.override["poll"] = lambda **_: {"ok": False, "message": "Missing"}
    assert act(client, sent, "check")["status"] == "needs_verification"
    assert not queue.step()
    assert queue.get(queued["job_id"])["status"] == "queued"
    del bridge.override["poll"]
    assert act(client, sent, "check")["status"] == "downloading"
    assert not client.get(PREFIX + "/status").json()["account_paused"]
    assert bridge.calls.count(("submit", sent["job_id"])) == 1


def test_persistence_and_interrupted_submission_recovery(tmp_path):
    bridge = TrackedBridge(tmp_path)
    queue = MuseVideoQueue(tmp_path, bridge, autostart=False)
    try:
        queue.bind("mock-account", "Muse Mock")
        job_id = queue.create(payload())["job_id"]
        second = queue.create(payload("second"))["job_id"]
        # Simulate abrupt process death immediately after the write-ahead guard.
        with queue.lock:
            queue._update(queue._job(job_id), "submitting", remote_pending=True)
        with pytest.raises(MuseJobError, match="已持有"):
            MuseVideoQueue(tmp_path, bridge, autostart=False)
    finally:
        queue.close()
    reopened = MuseVideoQueue(tmp_path, bridge, autostart=False)
    try:
        assert reopened.get(job_id)["status"] == "needs_verification"
        assert reopened.get(second)["queue_position"] == 1
        assert reopened.status()["account_paused"]
        assert not reopened.step()
        assert {action for action, _ in bridge.calls} == {"status"}
    finally:
        reopened.close()


def test_redownload_and_import_validate_local_video(environment, tmp_path):
    queue, bridge, client = environment
    bind(client)
    result = new_job(client)
    queue.step()
    queue.step()
    bridge.override["download"] = lambda **_: {"ok": False, "message": "Network unavailable"}
    queue.step()
    assert queue.get(result["job_id"])["status"] == "failed"
    del bridge.override["download"]
    result = act(client, result, "redownload")
    assert result["status"] == "completed"

    manual = new_job(client, "manual")
    invalid = tmp_path / "invalid.mp4"
    invalid.write_bytes(b"bad")
    response = client.post(f'{PREFIX}/jobs/{manual["id"]}/import', json={"path": str(invalid)})
    assert response.status_code == 400
    assert queue.get(manual["id"])["status"] == "queued"
    asset = tmp_path / result["output_url"].lstrip("/")
    imported = act(client, manual, "import", {"path": str(asset)})
    assert imported["status"] == "completed"
    assert imported["video_metadata"] == result["video_metadata"]
    assert bridge.calls.count(("submit", result["job_id"])) == 1
    assert ("submit", manual["id"]) not in bridge.calls


def test_cancel_while_submit_returns_preserves_uncertainty(environment):
    queue, bridge, client = environment
    bind(client)
    job = new_job(client)
    entered, release = threading.Event(), threading.Event()

    def submit(**kwargs):
        entered.set()
        assert release.wait(10)
        return bridge.mock("submit", **kwargs)

    bridge.override["submit"] = submit
    worker = threading.Thread(target=queue.step)
    worker.start()
    try:
        assert entered.wait(10)
        assert act(client, job, "cancel")["status"] == "needs_verification"
    finally:
        release.set()
        worker.join(15)
    assert not worker.is_alive()
    assert queue.get(job["id"])["status"] == "needs_verification"
    assert client.get(PREFIX + "/status").json()["account_paused"]

def test_localhost_routes_reject_cross_origin(environment):
    _, bridge, client = environment
    response = client.post(PREFIX + "/jobs", json=payload(), headers={"Origin": "http://example.com"})
    assert response.status_code == 403
    assert bridge.calls == []


def test_cancelling_upload_never_enters_submit(environment):
    queue, bridge, client = environment
    bind(client)
    job = new_job(client)

    def prepare(**kwargs):
        assert queue.get(job["id"])["status"] == "uploading"
        assert act(client, job, "cancel")["status"] == "cancelled"
        return bridge.mock("prepare", **kwargs)

    bridge.override["prepare"] = prepare
    assert queue.step()
    assert queue.get(job["id"])["status"] == "cancelled"
    assert ("submit", job["id"]) not in bridge.calls


def test_background_worker_wakes_and_completes(tmp_path):
    bridge = TrackedBridge(tmp_path)
    done = threading.Event()

    def download(**kwargs):
        result = bridge.mock("download", **kwargs)
        done.set()
        return result

    bridge.override["download"] = download
    queue = MuseVideoQueue(tmp_path, bridge, poll_interval=0.01)
    try:
        queue.bind("mock-account", "Muse Mock")
        job = queue.create(payload())
        assert done.wait(10)
        # Closing joins the thread after it validates and commits the download.
        queue.close()
        assert queue.get(job["id"])["status"] == "completed"
    finally:
        queue.close()
