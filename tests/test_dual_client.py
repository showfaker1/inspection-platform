"""双工位客户端离线回归。运行 python -B tests/test_dual_client.py，仅使用临时目录、内存图和请求桩。"""

from contextlib import ExitStack, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
from email.parser import BytesParser
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from PIL import Image
import requests

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT), *sys.path]):
    from client import dual_agent as agent


class DualClientTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.temp = Path(stack.enter_context(TemporaryDirectory()))
        self.file = self.temp / "station.sqlite"
        self.stop = self.temp / "stop"
        self.server = "http://127.0.0.1:8090"
        self.secret = "LOCAL-TEST-ONLY-NOT-A-REAL-TOKEN"
        stack.enter_context(patch.dict(os.environ, {
            "INSPECT_DUAL_SERVER": self.server, "INSPECT_DUAL_TOKEN": self.secret,
            "INSPECT_DUAL_QUEUE": str(self.file), "INSPECT_STOP_FILE": str(self.stop),
        }, clear=True))
        self.log = stack.enter_context(redirect_stdout(StringIO()))
        for obj, name in ((socket, "getaddrinfo"), (socket.socket, "connect"),
                          (socket.socket, "connect_ex"), (agent, "LatestCamera"), (agent, "sleep")):
            stack.enter_context(patch.object(obj, name, side_effect=AssertionError(f"禁止调用 {name}")))
        self.posts, self.replies = [], []
        stack.enter_context(patch.object(requests.Session, "send", autospec=True, side_effect=self.send))
        self.a = agent.load_config("A", ROOT/"client/defect.ini.example", True)
        self.b = agent.load_config("B", ROOT/"client/dimension.ini.example", True)
        self.task = dict(stage="A", task_id="T-test-1", pid="P-test-1", attempt=1)

    def send(self, session, request, **kwargs):
        """检查实际编码的 HTTP 请求，不打开套接字。"""
        self.assertFalse(session.trust_env)
        self.assertFalse(kwargs["allow_redirects"])
        self.assertTrue(kwargs["verify"])
        self.assertEqual(request.method, "POST")
        self.assertTrue(request.url.startswith(self.server + "/api/v2/device/"))
        self.assertEqual(request.headers["Authorization"], "Bearer " + self.secret)
        name = request.url.split("/")[-1]
        if name == "claim":
            fields = json.loads(request.body)
            self.assertEqual(fields, {})
        else:
            body = b"Content-Type: " + request.headers["Content-Type"].encode() + b"\r\n\r\n" + request.body
            fields = {}
            for part in BytesParser().parsebytes(body).get_payload():
                key = part.get_param("name", header="content-disposition")
                value = part.get_payload(decode=True)
                fields[key] = value if key == "image" else value.decode()
            self.assertEqual(fields["simulated"], "true")
            self.assertIsNotNone(datetime.fromisoformat(fields["captured_at"]).tzinfo)
        self.posts.append((name, fields))
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        if callable(reply):
            reply = reply()
        response = requests.Response()
        response.status_code = reply if isinstance(reply, int) else 200
        response._content = json.dumps(reply).encode()
        return response

    def queue(self, config=None):
        cfg = config or self.a
        return agent.open_queue(cfg.queue, cfg.server, cfg.stage, cfg.simulate)

    def test_configuration_and_credential_separation(self):
        self.assertNotIn(self.secret, repr(self.a))
        with self.assertRaises(ValueError):
            agent.load_config("B", self.a.path)
        ini = self.temp / "a.ini"
        ini.write_text("[camera]\nstage=A\nserver=http://127.0.0.1:8090\nsource=0\n", encoding="utf-8")
        with patch.dict(os.environ, {"INSPECT_TOKEN": "legacy-token"}, clear=True):
            ini.with_name("dual-a-token.txt").write_text(self.secret, encoding="ascii")
            self.assertEqual(agent.load_config("A", ini).token, self.secret)
            with self.assertRaisesRegex(ValueError, "dual-a-demo-token"):
                agent.load_config("A", ini, True)
            ini.with_name("dual-a-demo-token.txt").write_text("sim-only", encoding="ascii")
            self.assertEqual(agent.load_config("A", ini, True).token, "sim-only")
            self.assertEqual(agent.load_config("A", ini).queue, ini.resolve().parent/"dual-data/a.sqlite")
            with patch.dict(os.environ, INSPECT_DUAL_SERVER="http://127.0.0.1:8999"), self.assertRaises(ValueError):
                agent.load_config("A", ini)
        for address in ("http://8.8.8.8", "https://name:password@example.invalid", "http://127.0.0.1/api"):
            with patch.dict(os.environ, INSPECT_DUAL_SERVER=address), self.assertRaises(ValueError):
                agent.load_config("A", ini)

    def test_preview_claim_and_full_capture(self):
        """A、B 独立完成一轮，预览与新拍原图分辨率不同，不生成测量或判定字段。"""
        previews = []
        for config in (self.a, self.b):
            self.stop.unlink(missing_ok=True)
            self.replies = [{"ok": True}, {"task": dict(self.task, stage=config.stage)},
                            lambda: self.stop.touch() or {"ok": True}]
            agent.run(config)
            self.assertEqual([p[0] for p in self.posts[-3:]], ["preview", "claim", "complete"])
            preview, full = self.posts[-3][1], self.posts[-1][1]
            self.assertEqual(set(preview), {"simulated", "captured_at", "image"})
            self.assertEqual(set(full), {"simulated", "captured_at", "image", "task_id"})
            self.assertEqual(full["task_id"], self.task["task_id"])
            self.assertLessEqual(len(preview["image"]), 1024**2)
            self.assertLessEqual(len(full["image"]), 8*1024**2)
            for data, shape in ((preview, (640, 400)), (full, (1280, 800))):
                with Image.open(BytesIO(data["image"])) as image:
                    self.assertEqual((image.format, image.size), ("JPEG", shape))
                    image.load()
                    if data is preview:
                        previews.append(image.convert("L").getpixel((320, 200)))
        self.assertGreater(abs(previews[0]-previews[1]), 80)
        self.assertNotIn(self.secret, self.log.getvalue())

    def test_response_lost_restarts_without_retake(self):
        """上传已发出但确认丢失，重启后先重发相同时间与文件，再清理原图。"""
        self.replies = [requests.Timeout("sensitive"), {"ok": True, "duplicate": True}]
        with self.queue() as queue, agent.Receiver(self.a) as api:
            agent.acquire(self.task, self.a, None, queue)
            saved = queue.pending()
            self.assertFalse(queue.db.in_transaction)
            with self.assertRaises(requests.Timeout):
                agent.deliver(queue, api)
        for cfg in (self.b, replace(self.a, simulate=False), replace(self.a, server="http://127.0.0.1:8091")):
            with self.queue(cfg) as queue:
                self.assertIsNone(queue.pending())
        with self.queue() as queue, agent.Receiver(self.a) as api:
            self.assertEqual(queue.pending(), saved)
            self.assertTrue(agent.deliver(queue, api))
            self.assertIsNone(queue.pending())
            with patch.object(agent, "_sample", side_effect=AssertionError("同一任务不能重拍")):
                agent.acquire(self.task, self.a, None, queue)
            self.assertEqual(queue.db.execute("SELECT state, image FROM captures").fetchone(), ("sent", None))
        self.assertEqual(self.posts[0], self.posts[1])

    def test_rejected_keeps_original_without_replay(self):
        with self.queue() as queue, agent.Receiver(self.a) as api:
            for status in (409, 410):
                task = dict(self.task, task_id=f"T-{status}")
                agent.acquire(task, self.a, None, queue)
                before = queue.pending()
                self.replies = [status]
                agent.deliver(queue, api)
                self.assertFalse(agent.deliver(queue, api))
                self.assertFalse(queue.reserve(task))
                self.assertEqual(queue.db.execute("SELECT image FROM captures WHERE task_id=? AND state='rejected'",
                                                  (task["task_id"],)).fetchone()[0], before["image"])

    def test_interrupted_capture_is_failure_without_photo(self):
        with self.queue() as queue:
            self.assertTrue(queue.reserve(self.task))
        with self.queue() as queue, agent.Receiver(self.a) as api:
            self.replies = [{"ok": True}]
            agent.deliver(queue, api)
            self.assertIn("error", self.posts[0][1])
            self.assertNotIn("image", self.posts[0][1])

    def test_device_timeout_and_real_frame(self):
        """用假相机验证断线时不上传旧帧，恢复后通过 fresh_frame 取原图。"""
        camera = Mock(hik=True)
        camera.fresh_frame.side_effect = [RuntimeError("disconnect"), (
            datetime.now(timezone.utc), Image.new("L", (1536, 1024), 55))]
        config = replace(self.a, simulate=False)
        with self.queue(config) as queue:
            agent.acquire(self.task, config, camera, queue)
            failure = queue.pending()
            self.assertIsNone(failure["image"])
            self.assertTrue(failure["error"])
            queue.finish(failure["task_id"], True)
            callback = Mock(side_effect=RuntimeError("plugin error"))
            agent.acquire(dict(self.task, task_id="T-retry", attempt=2), config, camera, queue, callback)
            self.assertEqual(camera.fresh_frame.call_count, 2)
            with Image.open(BytesIO(queue.pending()["image"])) as image:
                self.assertEqual((image.mode, image.size), ("L", (1536, 1024)))
            callback.assert_called_once()

    def test_wrong_stage_or_redirect_does_not_capture(self):
        self.replies = [{"ok": True, "task": dict(self.task, stage="B")}, 302, {"ok": True, "task": None}]
        with agent.Receiver(self.a) as api:
            with self.assertRaisesRegex(RuntimeError, "工位"):
                api.claim()
            with self.assertRaisesRegex(RuntimeError, "302"):
                api.claim()
            self.assertIsNone(api.claim())
        self.assertEqual(len(self.posts), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
