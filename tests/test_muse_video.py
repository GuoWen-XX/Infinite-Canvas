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
import muse_bridge_runner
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
    ("get", "/status"), ("post", "/open-login"), ("post", "/bind-account"), ("post", "/jobs"),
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


@pytest.mark.parametrize("logged_in", [False, True])
def test_open_login_local_reflects_mock_login_state(environment, monkeypatch, logged_in):
    _, bridge, client = environment
    monkeypatch.setenv("MUSE_BRIDGE_MOCK_LOGGED_IN", str(int(logged_in)))
    response = client.post(PREFIX + "/open-login")
    assert response.status_code == 200
    live = response.json()
    assert live["ok"] is True
    assert live["logged_in"] is logged_in
    assert live["needs_login"] is not logged_in
    assert live["error_code"] is None
    if logged_in:
        assert live["message"] is None
        assert live["account_id"] == "mock-account"
    else:
        assert live["message"] == "已在 ego-lite 中打开 Muse 页面，请完成登录"
        assert live["quota_display"] is None and live["quota_unknown"] is True
    assert bridge.calls == [("open_login", None)]


def test_browser_unavailable_is_not_a_login_request(environment):
    queue, bridge, client = environment
    bind(client)
    job = new_job(client)
    unavailable = muse_bridge_runner.BROWSER_UNAVAILABLE
    bridge.override["status"] = lambda: unavailable.copy()
    live = client.get(PREFIX + "/status").json()
    assert live["error_code"] == "browser_unavailable"
    assert not live["needs_login"]
    assert queue.step()
    result = queue.get(job["id"])
    assert result["status"] == "needs_action"
    assert result["message"] == unavailable["message"]
    assert ("open_login", None) not in bridge.calls


@pytest.mark.parametrize("account", ["logged_out", "matching", "other"])
def test_submit_opens_login_only_for_logged_out_account(environment, monkeypatch, account):
    queue, bridge, client = environment
    bind(client)
    job = new_job(client)
    if account == "logged_out":
        monkeypatch.setenv("MUSE_BRIDGE_MOCK_LOGGED_IN", "0")
    elif account == "other":
        bridge.override["status"] = lambda: {"ok": True, "logged_in": True, "account_id": "other"}
    bridge.calls.clear()
    assert queue.step()
    result = queue.get(job["id"])
    if account == "logged_out":
        assert bridge.calls == [("status", None), ("open_login", None)]
        assert result["status"] == "needs_action"
        assert result["message"] == "未检测到 Muse 登录态，已在浏览器打开 Muse 页面；请完成登录后撤销此任务并重新提交"
        assert "继续检查" not in result["message"]
        assert act(client, job, "cancel")["status"] == "cancelled"
    elif account == "matching":
        assert [action for action, _ in bridge.calls] == ["status", "prepare", "submit"]
        assert result["status"] == "sent"
        assert not result["message"]
    else:
        assert bridge.calls == [("status", None)]
        assert result["status"] == "needs_action"
        assert result["message"] == "当前 Muse 账号与队列绑定账号不一致，请切换账号后核对"


@pytest.mark.parametrize("opened,message", [
    ({"ok": False, "message": "ego-lite connection failed"}, "ego-lite connection failed"),
    ({"ok": False}, "无法打开 Muse 登录页面，请检查 ego-lite 浏览器后撤销并重新提交"),
    ({"ok": True, "logged_in": True, "account_id": "other"},
     "当前 Muse 账号与队列绑定账号不一致，请切换账号后撤销并重新提交"),
])
def test_submit_uses_open_login_result(environment, opened, message):
    queue, bridge, client = environment
    bind(client)
    job = new_job(client)
    bridge.override["status"] = lambda: {"ok": True, "logged_in": False}
    bridge.override["open_login"] = lambda: opened
    bridge.calls.clear()
    assert queue.step()
    result = queue.get(job["id"])
    assert result["status"] == "needs_action"
    assert result["message"] == message
    assert not result["remote_pending"]
    assert bridge.calls == [("status", None), ("open_login", None)]


def test_cancel_during_open_login_preserves_cancelled_job(environment):
    queue, bridge, client = environment
    bind(client)
    job = new_job(client)
    bridge.override["status"] = lambda: {"ok": True, "logged_in": False}

    def open_login():
        assert act(client, job, "cancel")["status"] == "cancelled"
        return {"ok": False, "message": "ego-lite connection failed"}

    bridge.override["open_login"] = open_login
    assert queue.step()
    assert queue.get(job["id"])["status"] == "cancelled"


@pytest.mark.parametrize("action", ["status", "open_login", "poll", "download", "submit", "prepare"])
def test_bridge_retries_only_idempotent_actions_on_launch_failure(tmp_path, monkeypatch, action):
    calls, delays = [], []

    def run(command, **kwargs):
        calls.append(command)
        if len(calls) == 1:
            return subprocess.CompletedProcess(command, 1, "", "Failed to connect to ego lite")
        return subprocess.CompletedProcess(command, 0, 'IC_MUSE_RESULT {"ok": true}\n', "")

    monkeypatch.setattr(muse_bridge_runner.subprocess, "run", run)
    monkeypatch.setattr(muse_bridge_runner.time, "sleep", delays.append)
    live = MuseBridge(tmp_path, mock=False)(action)
    if action in {"submit", "prepare"}:
        assert live["error_code"] == "browser_unavailable"
        assert len(calls) == 1 and not delays
    else:
        assert live == {"ok": True}
        assert len(calls) == 2 and delays == [2]


@pytest.mark.parametrize("failure,expected,attempts", [
    (FileNotFoundError, "browser_unavailable", 2),
    (subprocess.TimeoutExpired, "browser_timeout", 1),
    (ValueError, "bridge_error", 1),
])
def test_bridge_classifies_failures(tmp_path, monkeypatch, failure, expected, attempts):
    calls, delays = [], []

    def run(command, **kwargs):
        calls.append(command)
        if failure is subprocess.TimeoutExpired:
            raise failure(command, kwargs["timeout"])
        if failure is FileNotFoundError:
            raise failure("ego-browser")
        return subprocess.CompletedProcess(command, 1, "", "unexpected script error")

    monkeypatch.setattr(muse_bridge_runner.subprocess, "run", run)
    monkeypatch.setattr(muse_bridge_runner.time, "sleep", delays.append)
    assert MuseBridge(tmp_path, mock=False)("status")["error_code"] == expected
    assert len(calls) == attempts
    assert delays == [2] * (attempts - 1)


def test_ordered_uploads_duplicate_and_filtered_list(environment, tmp_path):
    _, _, client = environment
    bind(client)
    img = tmp_path / "assets" / "庭院.png"
    img.parent.mkdir(exist_ok=True)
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
        assert state["jobs"][job["job_id"]]["conversation"] == "https://muse.ai/thread/mock-recreated"
        assert job["conversation"] == state["jobs"][job["job_id"]]["conversation"]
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
            queue._update(queue._job(job_id), "submitting", remote_pending=True,
                          conversation="https://muse.ai/thread/mock-video")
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
        def confirm_saved_thread(job):
            assert job["conversation"] == "https://muse.ai/thread/mock-video"
            return bridge.mock("poll", job=job)

        bridge.override["poll"] = confirm_saved_thread
        assert reopened.check(job_id)["status"] == "downloading"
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
    invalid = tmp_path / "output" / "invalid.mp4"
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
    assert queue.state["account"].get("conversation") is None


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


def test_unsaved_thread_does_not_enter_submitting(environment):
    queue, bridge, client = environment
    bind(client)
    job = new_job(client)
    bridge.override["prepare"] = lambda **_: {"ok": True, "conversation": "https://muse.ai/thread/new"}
    queue.step()
    assert queue.get(job["id"])["status"] == "needs_action"
    assert ("submit", job["id"]) not in bridge.calls


def test_first_prepare_persists_new_thread_before_submit(environment):
    queue, bridge, client = environment
    bind(client)
    assert queue.state["account"].get("conversation") is None
    job = new_job(client)
    expected = "https://muse.ai/thread/mock-recreated"

    def submit(job):
        persisted = json.loads(queue.store.read_text(encoding="utf-8"))
        assert persisted["account"]["conversation"] == expected
        assert persisted["jobs"][job["job_id"]]["conversation"] == expected
        assert persisted["jobs"][job["job_id"]]["status"] == "submitting"
        return bridge.mock("submit", job=job)

    bridge.override["submit"] = submit
    queue.step()
    assert queue.get(job["id"])["status"] == "sent"


@pytest.mark.parametrize("old_status,thread", [
    ("completed", "archived"),
    ("failed", "deleted"),
])
def test_thread_recreation_preserves_historical_jobs_and_checks(environment, old_status, thread):
    queue, bridge, client = environment
    bind(client)
    old_url = f"https://muse.ai/thread/mock-{thread}"
    new_url = "https://muse.ai/thread/mock-recreated"
    old = new_job(client)
    bridge.override["prepare"] = lambda **_: {"ok": True, "conversation": old_url, "conversation_recreated": True}
    queue.step()
    queue.step()
    if old_status == "failed":
        bridge.override["download"] = lambda **_: {"ok": False}
    queue.step()
    assert queue.get(old["id"])["status"] == old_status
    del bridge.override["prepare"]
    new = new_job(client, "replacement")
    queue.step()
    assert queue.get(new["id"])["status"] == "sent"
    assert queue.get(new["id"])["conversation"] == new_url
    assert queue.get(old["id"])["conversation"] == old_url
    assert queue.state["account"]["conversation"] == new_url
    if old_status == "failed":
        def poll(job):
            assert job["conversation"] == old_url
            return bridge.mock("poll", job=job)

        bridge.override["poll"] = poll
        bridge.calls.clear()
        assert act(client, old, "check")["conversation"] == old_url
        assert bridge.calls == [("poll", old["id"])]
        assert queue.state["account"]["conversation"] == new_url


@pytest.mark.parametrize("flag", [{}, {"conversation_recreated": False}])
@pytest.mark.parametrize("saved", [None, "https://muse.ai/thread/saved"])
def test_unexpected_prepare_thread_change_never_submits(environment, flag, saved):
    queue, bridge, client = environment
    bind(client)
    queue.state["account"]["conversation"] = saved
    bridge.override["prepare"] = lambda **_: {"ok": True, "conversation": "https://muse.ai/thread/other", **flag}
    job = new_job(client)
    queue.step()
    assert queue.get(job["id"])["status"] == "needs_action"
    assert queue.state["account"]["conversation"] == saved
    assert ("submit", job["id"]) not in bridge.calls


@pytest.mark.parametrize("during_poll", [False, True])
def test_automatic_poll_cannot_overwrite_stop(environment, monkeypatch, during_poll):
    queue, bridge, client = environment
    bind(client)
    job = new_job(client)
    queue.step()
    if during_poll:
        def stop_during_poll(job):
            act(client, job, "cancel")
            return bridge.mock("poll", job=job)

        bridge.override["poll"] = stop_during_poll
    else:
        original = queue._poll

        def stop_before_poll(current, **kwargs):
            act(client, current, "cancel")
            original(current, **kwargs)

        monkeypatch.setattr(queue, "_poll", stop_before_poll)
    queue.step()
    assert queue.get(job["id"])["status"] == "stopped"
    assert queue.get(job["id"])["remote_pending"]
    assert (("poll", job["id"]) in bridge.calls) is during_poll


def test_manual_import_does_not_release_unverified_remote_hold(environment, tmp_path):
    queue, bridge, client = environment
    bind(client)
    job = new_job(client)
    following = new_job(client, "following")
    bridge.override["submit"] = lambda **_: {"ok": False}
    queue.step()
    local = tmp_path / "output" / "recording.mp4"
    bridge.mock("download", job=job, destination=str(local))
    imported = act(client, job, "import", {"path": str(local)})
    assert imported["status"] == "needs_verification"
    assert imported["remote_pending"] and imported["output_url"]
    assert client.get(PREFIX + "/status").json()["account_paused"]
    assert not queue.step()
    assert queue.get(following["id"])["status"] == "queued"
    bridge.override["poll"] = lambda **_: {"ok": True, "conversation": "https://muse.ai/thread/other",
                                          "message_id": "wrong-thread"}
    assert act(client, job, "check")["status"] == "needs_verification"
    assert client.get(PREFIX + "/status").json()["account_paused"]
    del bridge.override["poll"]
    assert act(client, job, "check")["status"] == "completed"
    assert not client.get(PREFIX + "/status").json()["account_paused"]


def test_media_paths_require_authorized_resolved_roots(environment, tmp_path):
    queue, bridge, client = environment
    bind(client)
    outside = tmp_path / "private"
    outside.mkdir()
    secret_image = outside / "private.png"
    secret_image.write_bytes(b"private image")
    for path in (str(secret_image), "/assets/%2e%2e/private/private.png"):
        refs = [{"path_or_url": path, "role": "reference", "name": "test.png"}]
        assert client.post(PREFIX + "/jobs", json=payload(images=refs)).status_code == 400
    job = new_job(client)
    secret_video = outside / "private.mp4"
    bridge.mock("download", job=job, destination=str(secret_video))
    endpoint = f'{PREFIX}/jobs/{job["id"]}/import'
    assert client.post(endpoint, json={"path": str(secret_video)}).status_code == 400
    link = tmp_path / "output" / "alias.mp4"
    try:
        link.symlink_to(secret_video)
    except OSError:
        # Windows hosts without symlink privileges still cover traversal and scoping.
        pass
    else:
        assert client.post(endpoint, json={"path": str(link)}).status_code == 400
    queue.media_roots = lambda: (outside,)
    assert act(client, job, "import", {"path": str(secret_video)})["status"] == "completed"
    assert new_job(client, "configured", images=[
        {"path_or_url": str(secret_image), "role": "reference", "name": "test.png"}])["images"]


def test_bridge_prepare_creates_side_chat_without_sending_video_draft():
    bridge_url = (Path(__file__).resolve().parents[1] / "tools/muse_bridge.mjs").as_uri()
    script = r"""
import assert from 'node:assert/strict';
const {prepare, findSent} = await import(process.argv[1]);
const created = 'https://muse.ai/thread/created';
const old = 'https://muse.ai/thread/archived';
for (const original of [null, old]) {
  let url = 'https://muse.ai/';
  let value = '';
  let sends = 0;
  const page = {
    url: async () => url,
    goto: async destination => { url = destination; },
    waitForSelector: async () => {},
    waitForFunction: async (predicate, args, options) => {
      if (!args?.stop) return;
      assert.equal(options.timeout, 25000);
      globalThis.location = new URL(created);
      const composer = {getClientRects: () => [1], matches: () => false};
      let streaming = false;
      const rows = [];
      globalThis.document = {
        querySelector: selector => selector === args.selector ? composer : (streaming ? {} : null),
        querySelectorAll: () => rows,
      };
      const assistant = {dataset: {messageRole: 'assistant'}, innerText: 'ready'};
      const user = {dataset: {messageRole: 'user'}, innerText: value};
      const unrelated = {dataset: {messageRole: 'user'}, innerText: value.split('。')[0]};
      rows.push(unrelated, assistant);
      assert.equal(predicate(args), false);
      rows.push(user);
      assert.equal(predicate(args), false);
      rows.push({dataset: {messageRole: 'assistant'}, innerText: ' \n '});
      assert.equal(predicate(args), false);
      rows.push(unrelated, assistant);
      assert.equal(predicate(args), false);
      rows.splice(-2, 0, assistant);
      streaming = true;
      assert.equal(predicate(args), false);
      streaming = false;
      assert.equal(predicate(args), true);
    },
    evaluate: async (predicate, args) => {
      if (predicate.name === 'threadPageState' && args.path === '/thread/archived') return 'missing';
      if (args.rows) return -1;
      return null;
    },
    fill: async (_, draft) => { value = draft; },
    press: async (_, key) => {
      assert.equal(key, 'Enter');
      assert.equal(url, 'https://muse.ai/thread/new');
      assert.equal(value,
        'IC \u89c6\u9891\u751f\u6210\uff1a\u521d\u59cb\u5316\u4e13\u7528\u89c6\u9891\u751f\u6210\u65c1\u804a\u3002\u73b0\u5728\u4e0d\u9700\u8981\u751f\u6210\u89c6\u9891\uff0c\u8bf7\u4ec5\u56de\u590d\u201c\u6536\u5230\u201d\u5373\u53ef\u3002');
      sends++;
      url = created;
    },
  };
  const job = {conversation: original, job_id: 'test', images: [], structured_prompt: 'video draft'};
  assert.deepEqual(await prepare(page, job), {ok: true, conversation: created, conversation_recreated: true});
  assert.equal(value, 'video draft');
  assert.equal(sends, 1);
  assert.equal(await findSent(page, job), null);
  assert.equal(sends, 1);
  assert.equal(url, original || created);
}
"""
    subprocess.run(["node", "--input-type=module", "-e", script, bridge_url], check=True, timeout=15)


def test_bridge_named_lookup_uncertainty_does_not_create_thread():
    bridge_url = (Path(__file__).resolve().parents[1] / "tools/muse_bridge.mjs").as_uri()
    script = r"""
import assert from 'node:assert/strict';
const {prepare} = await import(process.argv[1]);
for (const scenario of ['click', 'wait', 'duplicate', 'sidebar-unavailable']) {
  let clicks = 0;
  let waits = 0;
  const row = {querySelector: () => ({getAttribute: () => 'IC \u89c6\u9891\u751f\u6210'})};
  globalThis.document = {
    querySelector: () => scenario === 'sidebar-unavailable' ? null : {
      closest: () => null, querySelector: () => null,
    },
    querySelectorAll: () => scenario === 'duplicate' ? [row, row] : [row],
  };
  const page = {
    url: async () => 'https://muse.ai/',
    evaluate: async (fn, args) => fn(args),
    click: async () => { clicks++; if (scenario === 'click') throw Error('click failed'); },
    waitForFunction: async () => { waits++; throw Error('navigation timeout'); },
    goto: async () => assert.fail('Unexpected new thread navigation'),
    press: async () => assert.fail('Unexpected initialization message'),
  };
  const result = await prepare(page, {job_id: 'test', images: [], structured_prompt: 'video draft'});
  assert.equal(result.ok, false);
  assert.match(result.message, /\u65e0\u6cd5\u6253\u5f00\u6216\u786e\u8ba4/);
  assert.equal(clicks, Number(['click', 'wait'].includes(scenario)));
  assert.equal(waits, Number(scenario === 'wait'));
}
"""
    subprocess.run(["node", "--input-type=module", "-e", script, bridge_url], check=True, timeout=15)


def test_bridge_requires_positive_evidence_before_replacing_saved_thread():
    bridge_url = (Path(__file__).resolve().parents[1] / "tools/muse_bridge.mjs").as_uri()
    script = r"""
import assert from 'node:assert/strict';
const {prepare} = await import(process.argv[1]);
const origin = 'https://muse.ai';
const saved = origin + '/thread/saved';
const named = origin + '/thread/named';
for (const scenario of ['timeout', 'disabled', 'redirect', 'login', 'missing', 'first']) {
  let url = scenario === 'first' ? origin : saved;
  let openedNamed = false;
  const page = {
    url: async () => url,
    goto: async () => assert.fail('The first-time or explicitly missing path must reuse the named thread'),
    click: async () => { openedNamed = true; url = named; },
    waitForSelector: async () => {},
    waitForFunction: async (fn, args, options) => {
      if (fn.name !== 'threadPageState') return;
      assert.equal(options.timeout, 6000);
      if (!await page.evaluate(fn, args)) throw Error('timeout');
    },
    evaluate: async (fn, args) => {
      if (fn.name !== 'threadPageState') return args.rows ? 0 : null;
      const initial = !openedNamed;
      if (initial && scenario === 'redirect') url = origin;
      globalThis.location = new URL(url);
      const warning = initial && ['missing', 'login'].includes(scenario) ? 'Conversation not found' : '';
      globalThis.document = {
        body: {cloneNode: () => ({textContent: warning, querySelectorAll: () => []})},
        querySelectorAll: () => initial && scenario === 'login'
          ? [{getClientRects: () => [1], textContent: 'Sign in'}] : [],
        querySelector: () => initial && scenario === 'timeout' ? null : {
          getClientRects: () => [1], matches: () => initial && scenario === 'disabled',
        },
      };
      return fn(args);
    },
    fill: async () => {},
    press: async () => assert.fail('The bridge must not initialize another thread'),
  };
  const job = {conversation: scenario === 'first' ? null : saved, job_id: 'test', images: [],
    structured_prompt: 'video draft'};
  const result = await prepare(page, job);
  if (['missing', 'first'].includes(scenario)) {
    assert.deepEqual(result, {ok: true, conversation: named, conversation_recreated: true});
  } else {
    assert.equal(result.ok, false);
    assert.match(result.message, /无法确认/);
    assert.equal(openedNamed, false);
  }
}
"""
    subprocess.run(["node", "--input-type=module", "-e", script, bridge_url], check=True, timeout=15)


def test_bridge_quota_unicode_and_thread_recovery_without_browser():
    bridge_url = (Path(__file__).resolve().parents[1] / "tools/muse_bridge.mjs").as_uri()
    script = r"""
import assert from 'node:assert/strict';
const {parseQuota, submit, findSent} = await import(process.argv[1]);
assert.deepEqual(parseQuota('empty'), {quota_display: null, quota_unknown: true, quota_exhausted: false});
assert.deepEqual(parseQuota('  progressindicator "Free" [value=78, min=0, max=100]'),
  {quota_display: 'Free \u5df2\u7528 78%', quota_unknown: false, quota_exhausted: false});
assert.equal(parseQuota('progressindicator "Free" [value=100, min=0, max=100]').quota_exhausted, true);
const job = {job_id: 'test', conversation: 'https://muse.ai/thread/saved', structured_prompt: 'prompt'};
let url = 'https://muse.ai/thread/elsewhere';
let pressed = false;
const page = {
  url: async () => url,
  goto: async destination => { url = destination; },
  waitForSelector: async () => {},
  evaluate: async (_, payload) => {
    if (payload.prompt) {
      assert.equal(payload.stop, 'button[aria-label="\u505c\u6b62"]');
      return true;
    }
    assert.equal(payload.marker, 'Infinite-Canvas \u4efb\u52a1 ID\uff1atest');
    return pressed ? {message_id: 'sent'} : null;
  },
  press: async (_, key) => { assert.equal(key, 'Enter'); pressed = true; },
  waitForFunction: async (_, payload) => {
    assert.equal(payload.marker, 'Infinite-Canvas \u4efb\u52a1 ID\uff1atest');
    assert.equal(payload.expectedPath, '/thread/saved');
  },
};
assert.equal((await submit(page, job)).ok, false);
assert.equal(pressed, false);
url = job.conversation;
assert.deepEqual(await submit(page, job), {ok: true, conversation: url, message_id: 'sent'});
url = 'https://muse.ai/thread/elsewhere';
assert.equal((await findSent(page, job)).conversation, job.conversation);
"""
    subprocess.run(["node", "--input-type=module", "-e", script, bridge_url], check=True, timeout=15)
