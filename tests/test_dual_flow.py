"""双工位 HTTP 集成验收。只启动回环 API、看板和设备网关，图片和令牌全部临时生成。

运行 python tests/test_dual_flow.py。模拟模式跳过 backend/.env，SQLite 和归档随测试清理。
这里的机械臂处置只验证操作员记录，不会发送动作指令或访问相机。
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import os
from pathlib import Path
import secrets
import sqlite3
import tempfile
from hashlib import sha256
import re
from zipfile import ZipFile

from PIL import Image
import requests

from acceptance import start, stop, unused_port
from client.inspect_client import InspectClient


def jpeg(level, size=(1280, 800)):
    """不同灰度代表不同曝光，便于发现串图和错误覆盖。"""
    buf = BytesIO()
    Image.new("L", size, level).save(buf, "JPEG")
    return buf.getvalue()


def now(offset=0):
    return (datetime.now(timezone.utc) + timedelta(seconds=offset)).isoformat()


def session():
    client = requests.Session()
    client.trust_env = False
    return client


def request(client, method, url, expected=200, **kwargs):
    """保留失败时的路径、实际状态和接口提示，禁止重定向，避免把登录页当成成功。"""
    r = client.request(method, url, timeout=12, allow_redirects=False, **kwargs)
    assert r.status_code == expected, (method, url, expected, r.status_code, r.text[:300])
    return r


class Rig:
    """操作员通过 Web Session 工作，模拟相机每次只带自己的设备令牌连接接收端。"""

    def __init__(self, stack, tmp):
        ports = set()
        while len(ports) < 3:
            ports.add(unused_port())
        self.api_port, web_port, device_port = ports
        self.web = f"http://127.0.0.1:{web_port}"
        self.receiver = f"http://127.0.0.1:{device_port}"
        self.keys = {stage: secrets.token_urlsafe(32) for stage in ("A", "B", "v1")}
        clean = {k: v for k, v in os.environ.items()
                 if not k.startswith(("INSPECT_", "OSS_", "ALIBABA_CLOUD_")) and k != "DATABASE_URL"}
        clean.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
        self.env = dict(
            clean, INSPECT_MODE="simulation", INSPECT_STORAGE="local", INSPECT_DATA=tmp,
            INSPECT_STATION="QA-DUAL", INSPECT_ADMIN="qatest", INSPECT_ALLOW_REGISTER="1",
            INSPECT_ADMIN_PASSWORD=secrets.token_urlsafe(24), INSPECT_TOKEN=self.keys["v1"],
            INSPECT_DUAL_TOKEN_A=self.keys["A"], INSPECT_DUAL_TOKEN_B=self.keys["B"],
        )
        self.stack = stack
        self.start_api()
        self.database = Path(tmp) / "inspection.sqlite"
        assert self.database.is_file()
        gateway = dict(clean, INSPECT_API_ORIGIN=f"http://127.0.0.1:{self.api_port}")
        stack.callback(stop, start("web.gateway:app", web_port, gateway))
        receiver = dict(gateway, INSPECT_PUBLIC_ORIGIN=self.receiver)
        stack.callback(stop, start("web.receiver:app", device_port, receiver))
        self.browser = stack.enter_context(session())

    def start_api(self):
        self.api = start("backend.app.main:app", self.api_port, self.env)
        self.stack.callback(stop, self.api)

    def board(self, pid=None):
        return request(self.browser, "GET", self.web + "/api/v2/board", params={"pid": pid}).json()

    def phase(self, pid, expected):
        detail = self.board(pid)["detail"]
        assert detail["pid"] == pid and detail["phase"] == expected, detail
        return detail

    def operator(self, path, expected=200, **fields):
        return request(self.browser, "POST", self.web + "/api/v2/" + path, expected, json=fields).json()

    def device(self, stage, path, expected=200, *, image=None, **fields):
        """每个请求用独立连接，允许并发领取。失败回执可以没有照片。"""
        headers = {"Authorization": "Bearer " + self.keys[stage]}
        url = self.receiver + "/api/v2/device/" + path
        with session() as client:
            if path == "claim":
                return request(client, "POST", url, expected, headers=headers, json=fields).json()
            fields.setdefault("captured_at", now())
            fields.setdefault("simulated", True)
            files = {"image": ("capture.jpg", image, "image/jpeg")} if image is not None else None
            return request(client, "POST", url, expected, headers=headers, data=fields, files=files).json()

    def create(self, pid, stage, expected=200, *, retake=False, key=None):
        result = self.operator("tasks", expected, pid=pid, stage=stage,
                               request_id=key or secrets.token_hex(16), retake=retake)
        if expected == 200:
            assert result["task"]["task_id"] == result["task_id"]
            return result["task_id"]

    def capture(self, pid, stage, attempt=1, *, error=None):
        task = self.create(pid, stage, retake=attempt > 1)
        self.phase(pid, stage + "_QUEUED")
        claim = self.device(stage, "claim")["task"]
        assert (claim["task_id"], claim["stage"], claim["pid"], claim["attempt"]) == (
            task, stage, pid, attempt
        ), claim
        self.phase(pid, stage + "_CLAIMED")
        if error:
            self.device(stage, "complete", task_id=task, error=error)
            self.phase(pid, stage + "_FAILED")
        else:
            photo = jpeg((55 if stage == "A" else 140) + attempt)
            self.device(stage, "complete", task_id=task, image=photo)
            latest = self.phase(pid, stage + "_REVIEW")["tasks"][0]
            assert latest["task_id"] == task and latest["simulated"] and latest["captured_at"]
            assert request(self.browser, "GET", self.web + latest["image_url"]).content == photo
        return task


def check_permissions(rig):
    """控制台与设备端不能互换，旧令牌不能参与新工序。"""
    board = rig.web + "/api/v2/board"
    request(rig.browser, "GET", board, 401)
    request(rig.browser, "POST", rig.web + "/api/auth/login",
            json={"username": rig.env["INSPECT_ADMIN"], "password": rig.env["INSPECT_ADMIN_PASSWORD"]})
    assert rig.browser.cookies.get("inspect_sid")
    state = rig.board()
    assert state["demo"] and state["station"] == "QA-DUAL" and state["stats"]["total"] == 0
    request(rig.browser, "GET", board, 403, params={"station": "OTHER"})
    for name in ("report", "agent", "robot", "algorithm"):
        rig.operator("integrations/" + name, 501)
    request(rig.browser, "GET", rig.receiver + "/api/v2/board", 404)
    for path in ("tasks", "reviews", "handoffs", "dispositions"):
        request(rig.browser, "POST", rig.receiver + "/api/v2/" + path, 404, json={})
    request(rig.browser, "POST", rig.receiver + "/api/v2/device/claim", 401, json={})
    rig.device("v1", "claim", 403)
    request(rig.browser, "POST", rig.receiver + "/api/v1/telemetry", 403,
            headers={"Authorization": "Bearer " + rig.keys["A"]},
            json={"station": "QA-DUAL", "device_id": "probe", "values": {"temperature_c": 24}})
    for stage, shade in (("A", 31), ("B", 220)):
        preview = jpeg(shade, (320, 240))
        rig.device(stage, "preview", 403, image=preview, simulated=False)
        rig.device(stage, "preview", image=preview)
        late = rig.device(stage, "preview", image=jpeg(80), captured_at=now(-5))
        assert not late["preview_updated"]
    cameras = {c["stage"]: c for c in rig.board()["cameras"]}
    assert set(cameras) == {"A", "B"} and cameras["A"]["camera_id"] != cameras["B"]["camera_id"]
    for stage, cam in cameras.items():
        assert cam["online"] and cam["simulated"] and cam["received"]
        data = request(rig.browser, "GET", rig.web + cam["preview_url"]).content
        with Image.open(BytesIO(data)) as img:
            assert abs(img.convert("L").getpixel((5, 5)) - (31 if stage == "A" else 220)) <= 4
    print("PASS  双工位登录、网关白名单、设备令牌、模拟标识和两路预览")


def check_claim_and_replay(rig, pid):
    """重发同一个建单请求、竞争领单、串站上报与后端重启后补传。"""
    rig.create(pid, "B", 409)
    key = secrets.token_hex(16)
    # 复用原有 SSE 推送，确保终端能按工件号和任务号刷新当前详情。
    with request(rig.browser, "GET", rig.web + "/api/v1/events", stream=True) as stream:
        lines = stream.iter_lines(chunk_size=1)
        assert next(lines) == b": connected"
        task = rig.create(pid, "A", key=key)
        event = json.loads(next(line[6:] for line in lines if line.startswith(b"data: ")))
        assert event["kind"] == "dual" and event["station"] == "QA-DUAL"
        assert (event["pid"], event["task_id"], event["action"]) == (pid, task, "queued")
    assert rig.create(pid, "A", key=key) == task
    rig.create("OTHER", "A", 409, key=key)
    rig.create(pid, "A", 409)
    rig.operator("handoffs", 409, pid=pid)
    photo = jpeg(64)
    rig.device("A", "complete", 409, task_id=task, image=photo)
    assert rig.device("B", "claim")["task"] is None
    with ThreadPoolExecutor(2) as pool:
        claims = list(pool.map(lambda _: rig.device("A", "claim")["task"], range(2)))
    assert claims.count(None) == 1 and next(c for c in claims if c)["task_id"] == task, claims
    rig.device("B", "complete", 409, task_id=task, image=photo)
    rig.device("A", "complete", 403, task_id=task, image=photo, simulated=False)
    rig.device("A", "complete", 409, task_id=task, image=photo, captured_at=now(-120))
    rig.device("A", "complete", 422, task_id=task, image=photo[:200])
    rig.phase(pid, "A_CLAIMED")
    stamp = now()
    rig.device("A", "complete", task_id=task, image=photo, captured_at=stamp)
    before = rig.phase(pid, "A_REVIEW")
    stop(rig.api)
    rig.start_api()
    rig.device("A", "complete", task_id=task, image=photo, captured_at=stamp)
    rig.device("A", "complete", 409, task_id=task, image=jpeg(105), captured_at=stamp)
    rig.device("A", "complete", 409, task_id=task, image=photo, captured_at=now())
    after = rig.phase(pid, "A_REVIEW")
    assert before["events"] == after["events"] and len(after["tasks"]) == 1
    url = after["tasks"][0]["image_url"]
    thumb = after["tasks"][0]["thumbnail_url"]
    assert request(rig.browser, "GET", rig.web + url).content == photo
    with Image.open(BytesIO(request(rig.browser, "GET", rig.web + thumb).content)) as preview:
        assert preview.width <= 960 and preview.height <= 600 and preview.getpixel((0, 0)) == 64
    with session() as guest:
        request(guest, "GET", rig.web + url, 401)
        request(guest, "POST", rig.web + "/api/auth/register",
                json={"username": "visitor", "password": secrets.token_urlsafe(18)})
        assert request(guest, "GET", rig.web + "/api/v2/board").json()["stats"]["total"] == 0
        request(guest, "GET", rig.web + url, 404)
        request(guest, "GET", rig.web + thumb, 404)
        request(guest, "POST", rig.web + "/api/v2/reviews", 403,
                json={"pid": pid, "task_id": task, "verdict": "OK", "note": ""})
    retry = rig.capture(pid, "A", 2)
    assert retry != task
    rig.operator("reviews", 409, pid=pid, task_id=task, verdict="OK", note="")
    history = rig.phase(pid, "A_REVIEW")["tasks"]
    assert [t["task_id"] for t in history] == [retry, task]
    assert request(rig.browser, "GET", rig.web + history[1]["image_url"]).content == photo
    print("PASS  SSE、并发唯一领取、旧帧拒绝、重启幂等、原图与缩图隔离、重拍版本和旧任务拒审")
    return retry


def check_handoff(rig, pid, a_task, value, verdict):
    """必须先人工放行再移交。第二站用实际数值核对操作员提交的判定。"""
    a = dict(pid=pid, task_id=a_task, note="外观正常")
    rig.create(pid, "B", 409)
    rig.operator("reviews", **a, verdict="OK")
    rig.operator("reviews", **a, verdict="OK")
    rig.operator("reviews", 409, **a, verdict="NG")
    assert not rig.phase(pid, "WAIT_HANDOFF")["handed"]
    assert rig.board()["stats"]["waiting"] == 1
    rig.create(pid, "B", 409)
    assert rig.device("B", "claim")["task"] is None
    rig.operator("handoffs", 409, pid=pid, task_id="STALE")
    rig.operator("handoffs", pid=pid, task_id=a_task)
    assert rig.operator("handoffs", pid=pid)["duplicate"]
    assert rig.phase(pid, "WAIT_B")["handed"]
    rig.operator("tasks", 409, pid=pid, stage="B", previous_task="STALE", request_id="stale-shot")
    rig.create(pid, "A", 409, retake=True)
    b = dict(pid=pid, task_id=rig.capture(pid, "B"), note="实测")
    limits = dict(name="长度", value=value, lower=9.9, upper=10.1, unit="mm")
    readings = [dict(limits, name="宽度", value=9.9), limits]
    rig.operator("reviews", 422, **b, verdict="OK", measurements=[])
    rig.operator("reviews", 422, **b, verdict="NG" if verdict == "OK" else "OK", measurements=readings)
    rig.phase(pid, "B_REVIEW")
    rig.operator("reviews", **b, verdict=verdict, measurements=readings)
    detail = rig.phase(pid, "OK" if verdict == "OK" else "B_NG")
    assert detail["verdict"] == verdict and detail["tasks"][0]["measurements"] == readings, detail
    assert detail["events"] and all(e["text"] and e["time"] for e in detail["events"])
    print("PASS  人工过站、尺寸上下限核对、复核结果与留痕", verdict)


def check_reject(rig, pid):
    """采集失败可重试，外观 NG 只记录处置结果，禁止转到第二站。"""
    expired = rig.create(pid, "A")
    assert rig.device("A", "claim")["task"]["task_id"] == expired
    # 只在临时 SQLite 将本任务截止时间提前，避免测试真实等待整段超时。
    with closing(sqlite3.connect(rig.database)) as db, db:
        updated = db.execute("UPDATE iv_dual_tasks SET deadline=0 WHERE task_id=?", (expired,))
        assert updated.rowcount == 1
    rig.phase(pid, "A_EXPIRED")
    rig.device("A", "complete", 409, task_id=expired, image=jpeg(190))
    rig.capture(pid, "A", 2, error="模拟相机掉线")
    assert rig.board()["stats"]["abnormal"] == 1
    task = rig.capture(pid, "A", 3)
    rig.operator("reviews", pid=pid, task_id=task, verdict="NG", note="缺口")
    assert rig.phase(pid, "A_NG")["verdict"] == "NG"
    rig.operator("handoffs", 409, pid=pid)
    rig.create(pid, "B", 409)
    rig.operator("dispositions", 409, pid=pid, task_id=expired, status="confirmed", note="旧处置")
    rig.operator("dispositions", pid=pid, task_id=task, status="failed", note="现场未完成")
    assert rig.board()["stats"]["abnormal"] == 1
    rig.operator("dispositions", pid=pid, status="confirmed", note="现场人工复核")
    rig.operator("dispositions", 409, pid=pid, status="failed", note="乱序旧记录")
    rig.create(pid, "A", 409, retake=True)
    rig.operator("handoffs", 409, pid=pid)
    assert not rig.phase(pid, "A_NG")["handed"]
    print("PASS  采集失败重试、外观 NG 禁止移交、人工处置失败和确认")


def check_backup(rig):
    """通过管理员网页下载完整备份，逐任务核对原图摘要，不能混入实时帧。"""
    url = rig.web + "/backups"
    request(rig.browser, "POST", url+"/create", 303, headers={"Origin":rig.web})
    page = request(rig.browser, "GET", url).text
    link = re.search(r'href="(/backups/inspection_[a-z0-9_]+\.zip)"', page)
    assert link
    with ZipFile(BytesIO(request(rig.browser, "GET", rig.web+link[1]).content)) as archive:
        data = json.loads(archive.read("data.json"))
        assert data["version"] == 2 and data["demo"] and len(data["dual_parts"]) == 3
        assert data["dual_events"] and len(data["dual_cameras"]) == 2
        assert all("preview" not in camera for camera in data["dual_cameras"])
        assert any(t.get("path") for t in data["dual_tasks"])
        for task in data["dual_tasks"]:
            assert "thumb" not in task
            if task["status"] == "captured":
                assert sha256(archive.read(task["path"])).hexdigest() == task["digest"]
    print("PASS  双工位备份版本、工件与事件、复拍原图及摘要、实时预览隔离")


def test_dual_flow():
    # 测试的清理入口也需支持长路径。被测应用则只接收普通绝对路径，模拟真实解压目录。
    parent = tempfile.gettempdir()
    long_path = os.name == "nt" and parent[1:3] == ":\\"
    with tempfile.TemporaryDirectory(prefix="inspection-dual-", dir="\\\\?\\"+parent if long_path else parent) as tmp, ExitStack() as stack:
        normal = tmp[4:] if long_path and tmp.startswith("\\\\?\\") else tmp
        data = Path(normal) / ("模拟双工位-" + "x" * max(1, 165 - len(normal)))
        data.mkdir(parents=True)
        rig = Rig(stack, str(data))
        check_permissions(rig)
        pid = "LOT-01"
        check_handoff(rig, pid, check_claim_and_replay(rig, pid), 10.1, "OK")
        check_handoff(rig, "LOT-02", rig.capture("LOT-02", "A"), 10.2, "NG")
        check_reject(rig, "LOT-03")
        check_backup(rig)
        stats = rig.board()["stats"]
        expected = dict(total=3, ok=1, ng=2, pending=0, waiting=0, abnormal=0)
        assert all(stats[k] == v for k, v in expected.items()), stats
        # V1 使用完全相同的工件号并提交相反判定，两个数据域仍须保持独立。
        old = rig.web + "/api/data"
        assert not request(rig.browser, "GET", old).json()["part_list"]
        with InspectClient(rig.receiver, rig.keys["v1"], "QA-DUAL") as client:
            client.result(pid, 0, "legacy")
        parts = request(rig.browser, "GET", old).json()["part_list"]
        assert [(p["pid"], p["state"]) for p in parts] == [(pid, 0)]
        assert rig.phase(pid, "OK")["verdict"] == "OK" and rig.board()["stats"] == stats
        # 从起点重放，前面几十条双站通知必须跳过，旧设备只收到本次 V1 判定。
        headers = {"Authorization": "Bearer " + rig.keys["v1"], "Last-Event-ID": "0"}
        with session() as device, request(device, "GET", rig.web + "/api/v1/events",
                                         stream=True, headers=headers) as stream:
            lines = stream.iter_lines(chunk_size=1)
            event = json.loads(next(line[6:] for line in lines if line.startswith(b"data: ")))
            assert event["kind"] == "result" and event["pid"] == pid and event["state"] == 0, event
        request(rig.browser, "POST", rig.web + "/api/auth/logout")
        request(rig.browser, "GET", rig.web + "/api/v2/board", 401)
        print("PASS  汇总统计、V1 同号独立写入、设备事件隔离、退出后拒绝访问")


if __name__ == "__main__":
    test_dual_flow()
