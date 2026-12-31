"""Persistent single-account job queue for the Muse web bridge."""

from copy import deepcopy
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
from datetime import datetime, timezone
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from muse_bridge_runner import MuseBridge


ACTIVE = {"preparing", "uploading", "submitting", "sent", "waiting_reply", "generating", "downloading"}
PENDING = ACTIVE | {"queued", "needs_action", "needs_verification"}
POLLING = {"sent", "waiting_reply", "generating"}
THREAD_URL = re.compile(r"https://muse[.]ai/thread/(?!new$)[A-Za-z0-9_-]+")


class MuseJobError(ValueError):
    def __init__(self, message, status=400, job_id=None):
        super().__init__(message)
        self.status = status
        self.job_id = job_id


def now():
    return datetime.now(timezone.utc).isoformat()


def video_metadata(path):
    if not path.is_file() or not path.stat().st_size:
        raise MuseJobError("MP4 文件为空或不存在")
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
             "-show_entries", "stream=codec_name,width,height,nb_read_frames:format=format_name,duration",
             "-of", "json", str(path)],
            capture_output=True, timeout=120, check=True,
        )
        info = json.loads(result.stdout)
        stream = info["streams"][0]
        duration = float(info["format"]["duration"])
        if ("mp4" not in info["format"]["format_name"].split(",") or result.stderr
                or int(stream["nb_read_frames"]) < 1 or duration <= 0):
            raise ValueError("invalid video")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError) as exc:
        raise MuseJobError("无法校验 MP4 视频，需可解码的视频与 ffprobe") from exc
    return {"duration_sec": duration, "width": stream["width"], "height": stream["height"],
            "codec": stream["codec_name"], "size_bytes": path.stat().st_size}


class MuseVideoQueue:
    def __init__(self, root, bridge=None, *, image_resolver=None, media_roots=None,
                 autostart=True, poll_interval=5):
        self.root = Path(root).resolve()
        self.data = self.root / "data"
        self.data.mkdir(parents=True, exist_ok=True)
        self.store = self.data / "muse_video_jobs.json"
        self.output = self.root / "output" / "muse_video"
        self.output.mkdir(parents=True, exist_ok=True)
        self.bridge = bridge or MuseBridge(self.data)
        self.image_resolver = image_resolver
        self.media_roots = media_roots or (lambda: ())
        self.lock = threading.RLock()
        self.operation = threading.Lock()
        self.wake = threading.Event()
        self.closing = threading.Event()
        self.poll_interval = poll_interval
        self.thread = None
        self.lease = (self.data / "muse_video_jobs.lock").open("a+b")
        try:
            self._acquire_lease()
            self.state = (json.loads(self.store.read_text(encoding="utf-8")) if self.store.exists()
                          else {"account": None, "pause_reason": None, "jobs": {}})
            for job in self.state["jobs"].values():
                if job["status"] == "submitting":
                    self._uncertain(job, "提交时服务中断，请核对原会话")
                elif job["status"] in {"preparing", "uploading"}:
                    self._update(job, "needs_action", "准备期间服务中断，请取消后重新创建")
            if autostart:
                self.thread = threading.Thread(target=self._loop, name="muse-video", daemon=True)
                self.thread.start()
        except BaseException:
            self.lease.close()
            raise

    def _acquire_lease(self):
        try:
            if os.name == "nt":
                import msvcrt
                self.lease.seek(0)
                msvcrt.locking(self.lease.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise MuseJobError("另一服务进程已持有 Muse 队列", 503) from exc

    def close(self):
        self.closing.set()
        self.wake.set()
        if self.thread:
            self.thread.join()
        with self.operation:
            self.lease.close()

    def _save(self):
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.data,
                                         suffix=".tmp", delete=False) as handle:
            temp = Path(handle.name)
            try:
                json.dump(self.state, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            except BaseException:
                handle.close()
                temp.unlink(missing_ok=True)
                raise
        try:
            temp.replace(self.store)
        finally:
            temp.unlink(missing_ok=True)

    def _update(self, job, status, message="", **fields):
        job.update(fields, status=status, message=message, updated_at=now())
        self._save()

    def _uncertain(self, job, message, **fields):
        self.state["pause_reason"] = "submission_unverified"
        self._update(job, "needs_verification", message, remote_pending=True, **fields)

    def _call(self, action, **fields):
        try:
            return self.bridge(action, **fields)
        except Exception:
            return {"ok": False, "error_code": "bridge_error", "message": "Muse 浏览器连接中断或超时"}

    def _account_view(self, live):
        bound = self.state["account"]
        account_id = live.get("account_id")
        return {
            "ok": live.get("ok", False), "logged_in": live.get("logged_in", False),
            "error_code": live.get("error_code"), "message": live.get("message"),
            "needs_login": bool(live.get("ok") and not live.get("logged_in")),
            "account_id": account_id, "account_label": live.get("account_label"),
            "account_bound": bool(bound and account_id == bound["account_id"]),
            "quota_display": live.get("quota_display"),
            "quota_unknown": live.get("quota_unknown", not live.get("quota_display")),
            "account_paused": bool(self.state["pause_reason"]),
            "pause_reason": self.state["pause_reason"],
            "account_unverified": live.get("account_unverified", False),
        }

    def status(self):
        with self.operation:
            live = self._call("status")
            with self.lock:
                return self._account_view(live)

    def open_login(self):
        with self.operation:
            live = self._call("open_login")
            with self.lock:
                return self._account_view(live)

    def bind(self, account_id, account_label):
        with self.operation:
            live = self._call("status")
            with self.lock:
                if not (live.get("ok") and live.get("logged_in") and account_id
                        and account_id == live.get("account_id") and account_label
                        and account_label == live.get("account_label")):
                    raise MuseJobError("请先登录并确认当前可识别的 Muse 账号", 409)
                bound = self.state["account"]
                if bound and bound["account_id"] != account_id:
                    raise MuseJobError("此队列已绑定其他 Muse 账号", 409)
                self.state["account"] = {**(bound or {}), "account_id": account_id, "account_label": account_label}
                self._save()
                self.wake.set()
                return self._account_view(live)

    def _job(self, job_id):
        try:
            return self.state["jobs"][job_id]
        except KeyError as exc:
            raise MuseJobError("任务不存在", 404) from exc

    def _view(self, job):
        queued = [j["job_id"] for j in self.state["jobs"].values() if j["status"] == "queued"]
        result = deepcopy(job)
        result.update(id=job["job_id"], conversation_url=job.get("conversation"))
        result["queue_position"] = queued.index(job["job_id"]) + 1 if job["job_id"] in queued else None
        return result

    def get(self, job_id):
        with self.lock:
            return self._view(self._job(job_id))

    def list(self, canvas_id=None, node_id=None):
        with self.lock:
            return [self._view(j) for j in self.state["jobs"].values()
                    if (canvas_id is None or j["canvas_id"] == canvas_id)
                    and (node_id is None or j["node_id"] == node_id)]

    def create(self, payload):
        with self.lock:
            for job in self.state["jobs"].values():
                if ((job["status"] in PENDING or job["remote_pending"])
                        and (job["canvas_id"], job["node_id"]) == (payload["canvas_id"], payload["node_id"])):
                    raise MuseJobError("此节点已有未决任务", 409, job["job_id"])
            if not self.state["account"]:
                raise MuseJobError("请先绑定 Muse 账号", 409)
            images = payload["images"]
            if any(sum(i["role"] == role for i in images) > 1 for role in ("first_frame", "last_frame")):
                raise MuseJobError("首帧和尾帧各最多一张")
            job_id = uuid4().hex
            seq = len(self.state["jobs"]) + 1
            folder = self.data / "muse_video_uploads" / job_id
            copied = []
            try:
                for index, image in enumerate(images, 1):
                    source = self._image_path(image["path_or_url"])
                    suffix = source.suffix.lower()
                    if suffix not in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif", ".heic"}:
                        raise MuseJobError("参考图必须是支持的图片文件")
                    supplied = re.split(r"[/\\]", image["name"] or source.name)[-1]
                    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", Path(supplied).stem)[:100].strip(" .")
                    dest = folder / f"IC-{seq:06d}_{index:02d}_{safe or 'image'}{suffix}"
                    folder.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, dest)
                    copied.append({"role": image["role"], "name": dest.name, "path": str(dest)})
            except (OSError, ValueError) as exc:
                shutil.rmtree(folder, ignore_errors=True)
                if isinstance(exc, MuseJobError):
                    raise
                raise MuseJobError("无法读取参考图") from exc
            job = {**payload, "images": copied, "job_id": job_id, "status": "queued",
                   "account_id": self.state["account"]["account_id"], "remote_pending": False,
                   "created_at": now(), "updated_at": now(), "message": ""}
            job["structured_prompt"] = self._prompt(job)
            self.state["jobs"][job_id] = job
            try:
                self._save()
            except OSError:
                del self.state["jobs"][job_id]
                shutil.rmtree(folder, ignore_errors=True)
                raise
            self.wake.set()
            return self._view(job)

    def _image_path(self, value):
        url = urlsplit(value)
        local_url = value.startswith(("/assets/", "/output/", "/api/storage-files/")) or (
            url.scheme in {"http", "https"} and url.hostname in {"localhost", "127.0.0.1", "::1"}
            and url.path.startswith(("/assets/", "/output/", "/api/storage-files/")))
        if local_url:
            decoded = unquote(url.path).replace("\\", "/")
            if ".." in decoded.split("/"):
                raise MuseJobError("素材 URL 不允许使用上级目录")
            path = self.image_resolver(url.path) if self.image_resolver else self.root / decoded.lstrip("/")
            if not path:
                raise MuseJobError("找不到画布参考图")
            return self._media_path(Path(path))
        if url.scheme in {"http", "https", "data", "file", "blob"}:
            raise MuseJobError("请先将参考图保存到本地画布")
        path = Path(value)
        if not path.is_absolute():
            raise MuseJobError("参考图需要画布素材 URL 或绝对路径")
        return self._media_path(path)

    def _media_path(self, path):
        if not path.is_absolute() or ".." in path.parts or any(":" in part for part in path.parts[1:]):
            raise MuseJobError("媒体路径必须位于已授权的素材目录")
        try:
            resolved = path.resolve(strict=True)
            workspace_roots = (self.root / "assets", self.root / "output", self.data / "muse_video_uploads")
            roots = [root.resolve() for root in workspace_roots]
            roots = [root for root in roots if root.is_relative_to(self.root)]
            for configured in map(Path, self.media_roots()):
                if configured.is_absolute():
                    target = configured.resolve()
                    if not configured.is_relative_to(self.root) or target.is_relative_to(self.root):
                        roots.append(target)
            if resolved.is_file() and any(resolved.is_relative_to(root) for root in roots):
                return resolved
        except (OSError, RuntimeError, ValueError) as exc:
            raise MuseJobError("无法读取授权目录中的媒体文件") from exc
        raise MuseJobError("媒体路径必须位于已授权的素材目录")

    @staticmethod
    def _prompt(job):
        images = "\n".join(f'{i["name"]} — {i["role"]}' for i in job["images"]) or "无"
        aspect = "与原参考图保持一致的画幅比例" if job["aspect_ratio"] == "original" else job["aspect_ratio"]
        res_raw = job.get("resolution") or "720p"
        res_label = "默认（720p）" if res_raw == "default" else res_raw
        return (
            f'Infinite-Canvas 任务 ID：{job["job_id"]}\n'
            '只生成一条视频并返回一个可下载 MP4。'
            '如需确认、额度不足或不支持参数，请说明并停止。请勿购买额度、换账号或使用付费 API。\n'
            f'画面比例：{aspect}\n分辨率：{res_label}\n时长：{job["duration_sec"]} 秒\n'
            f'参考图（按上传顺序）：\n{images}\n用户提示词原文：\n{job["prompt"]}'
        )

    def cancel(self, job_id):
        with self.lock:
            job = self._job(job_id)
            status = job["status"]
            if status in {"queued", "preparing", "uploading"} or (
                    status == "needs_action" and not job["remote_pending"]):
                self._update(job, "cancelled")
            elif status == "submitting":
                self._uncertain(job, "发送结果未知，请核对原会话")
            elif status in ACTIVE or status in {"needs_action", "failed"} and job["remote_pending"]:
                self._update(job, "stopped", "已停止本地等待，Muse 仍可能继续生成并消耗额度")
            elif status not in {"cancelled", "stopped", "needs_verification"}:
                raise MuseJobError("当前状态不可取消", 409)
            self.wake.set()
            return self._view(job)

    def _loop(self):
        while not self.closing.is_set():
            self.wake.clear()
            try:
                progressing = self.step()
            except OSError:
                # A broken store must never turn into a second submission.
                self.closing.set()
                return
            self.wake.wait(self.poll_interval if progressing else None)

    def step(self):
        with self.operation:
            with self.lock:
                if self.closing.is_set() or self.state["pause_reason"]:
                    return False
                jobs = list(self.state["jobs"].values())
                current = next((j for j in jobs if j["remote_pending"]), None)
                if current:
                    status = current["status"]
                    if status not in POLLING | {"downloading"}:
                        return False
                else:
                    if any(j["status"] == "needs_action" for j in jobs):
                        return False
                    current = next((j for j in jobs if j["status"] == "queued"), None)
                    if current is None:
                        return False
                    status = "queued"
                    self._update(current, "preparing")
            if status == "queued":
                self._submit(current)
            elif status == "downloading":
                self._download(current)
            else:
                self._poll(current, automatic=True)
            return True

    def _submit(self, job):
        live = self._call("status")
        needs_login = live.get("ok") and not live.get("logged_in")
        if needs_login:
            with self.lock:
                if job["status"] != "preparing" or self.closing.is_set():
                    return
            opened = self._call("open_login")
        with self.lock:
            if job["status"] != "preparing" or self.closing.is_set():
                return
            if not live.get("ok"):
                self._update(job, "needs_action", live.get("message") or "Muse 浏览器连接中断或超时")
                return
            if needs_login:
                if not opened.get("ok"):
                    message = opened.get("message") or "无法打开 Muse 登录页面，请检查 ego-lite 浏览器后撤销并重新提交"
                elif opened.get("logged_in") and opened.get("account_id") != job["account_id"]:
                    message = "当前 Muse 账号与队列绑定账号不一致，请切换账号后撤销并重新提交"
                else:
                    message = "未检测到 Muse 登录态，已在浏览器打开 Muse 页面；请完成登录后撤销此任务并重新提交"
                self._update(job, "needs_action", message)
                return
            if live.get("account_id") != job["account_id"]:
                self._update(job, "needs_action", "当前 Muse 账号与队列绑定账号不一致，请切换账号后核对")
                return
            if live.get("quota_exhausted"):
                self._update(job, "needs_action", "Muse 显示额度不足")
                return
            self._update(job, "uploading")
            request = dict(deepcopy(job), conversation=self.state["account"].get("conversation"))
        prepared = self._call("prepare", job=request)
        with self.lock:
            if job["status"] != "uploading" or self.closing.is_set():
                return
            conversation = prepared.get("conversation")
            original = request["conversation"]
            recreated = prepared.get("conversation_recreated") is True
            allowed_change = recreated and not job.get("remote_pending") and not job.get("submitted_at")
            if not (prepared.get("ok") and isinstance(conversation, str)
                    and THREAD_URL.fullmatch(conversation)
                    and (original is None or original == conversation or allowed_change)):
                self._update(job, "needs_action", prepared.get("message", "Muse 需要已保存的专用旁聊"))
                return
            if original is None or recreated:
                self.state["account"]["conversation"] = conversation
            self._update(job, "submitting", remote_pending=True, submitted_at=now(), conversation=conversation)
            request = deepcopy(job)
        reply = self._call("submit", job=request)
        with self.lock:
            confirmed = reply.get("ok") and reply.get("conversation") == conversation and reply.get("message_id")
            fields = {"message_id": reply["message_id"]} if confirmed else {}
            if job["status"] != "submitting":
                if fields:
                    job.update(fields)
                    self._save()
                return
            if confirmed:
                self._update(job, "sent", **fields)
            elif reply.get("definitely_not_sent"):
                self._update(job, "needs_action", reply.get("message", "Muse 需要人工处理"),
                             remote_pending=False, **fields)
            else:
                self._uncertain(job, reply.get("message", "发送结果未知，请核对原会话"), **fields)

    def _poll(self, job, *, automatic=False):
        with self.lock:
            start = job["status"]
            if automatic and (start not in POLLING or not job["remote_pending"] or self.state["pause_reason"]):
                return
            revision = job["updated_at"]
            request = deepcopy(job)
        result = self._call("poll", job=request)
        with self.lock:
            if job["status"] != start or job["updated_at"] != revision:
                return
            if not result.get("ok"):
                if start == "needs_verification":
                    self._update(job, start, result.get("message", "尚未核对到任务消息"))
                else:
                    self._update(job, "needs_action", result.get("message", "Muse 需要人工处理"))
                return
            conversation = result.get("conversation")
            message_id = result.get("message_id")
            if not (isinstance(conversation, str) and THREAD_URL.fullmatch(conversation) and message_id
                    and job.get("conversation") == conversation):
                return
            fields = {"conversation": conversation, "message_id": message_id}
            status = result.get("status", "waiting_reply")
            if status not in {"waiting_reply", "generating", "downloading", "failed", "needs_action"}:
                return
            if status == "downloading":
                if not result.get("attachment"):
                    return
                fields["attachment"] = result["attachment"]
            if start == "needs_verification":
                self.state["pause_reason"] = None
            if job.get("output_url") and status in {"downloading", "failed"}:
                self._update(job, "completed", remote_pending=False, **fields)
            else:
                self._update(job, status, result.get("message", ""), remote_pending=status != "failed", **fields)

    def check(self, job_id):
        with self.operation:
            with self.lock:
                job = self._job(job_id)
                if job["status"] in {"completed", "cancelled", "queued", "preparing", "uploading", "submitting"}:
                    raise MuseJobError("没有可核对的已发送任务", 409)
                if not (job["remote_pending"] or job.get("message_id")):
                    raise MuseJobError("没有可核对的原会话", 409)
            self._poll(job)
            self.wake.set()
            return self.get(job_id)

    def _download(self, job):
        with self.lock:
            if job["status"] != "downloading":
                return
            request = deepcopy(job)
        candidate = self.output / f'.{job["job_id"]}.part.mp4'
        try:
            result = self._call("download", job=request, destination=str(candidate))
            if not result.get("ok"):
                raise MuseJobError(result.get("message", "附件下载失败"))
            metadata = video_metadata(candidate)
            with self.lock:
                if job["status"] == "downloading":
                    self._complete(job, candidate, metadata)
        except (OSError, MuseJobError) as exc:
            with self.lock:
                if job["status"] == "downloading":
                    self._update(job, "failed", str(exc), remote_pending=False)
        finally:
            candidate.unlink(missing_ok=True)

    def redownload(self, job_id):
        with self.operation:
            with self.lock:
                job = self._job(job_id)
                if not job.get("attachment") or job["status"] in {"completed", "needs_verification"}:
                    raise MuseJobError("没有可重试下载的附件", 409)
                self._update(job, "downloading", remote_pending=True)
            self._download(job)
            self.wake.set()
            return self.get(job_id)

    def import_video(self, job_id, value):
        source = Path(value)
        if not source.is_absolute() or source.suffix.lower() != ".mp4":
            raise MuseJobError("请提供本地 MP4 文件的绝对路径")
        source = self._media_path(source)
        with self.operation:
            with self.lock:
                job = self._job(job_id)
                if job["status"] == "completed":
                    raise MuseJobError("任务已完成", 409)
                if job["status"] == "cancelled":
                    raise MuseJobError("任务已取消", 409)
            candidate = self.output / f'.{job_id}.part.mp4'
            try:
                shutil.copyfile(source, candidate)
                metadata = video_metadata(candidate)
                with self.lock:
                    if job["status"] == "cancelled":
                        raise MuseJobError("任务已取消", 409)
                    self._complete(job, candidate, metadata, manual=True)
                    self.wake.set()
                    return self._view(job)
            except OSError as exc:
                raise MuseJobError("无法读取本地 MP4 文件") from exc
            finally:
                candidate.unlink(missing_ok=True)

    def _complete(self, job, candidate, metadata, *, manual=False):
        filename = f'{job["job_id"]}.mp4'
        candidate.replace(self.output / filename)
        fields = {"output_url": f"/output/muse_video/{filename}", "video_metadata": metadata}
        if manual and job["remote_pending"]:
            self._update(job, job["status"], "已导入 MP4，仍需核对原 Muse 请求", **fields)
        else:
            self._update(job, "completed", remote_pending=False, **fields)
