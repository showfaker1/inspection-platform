"""单相机自动上传的离线回归测试，执行 python -B tests/test_camera_agent.py。

临时配置、模拟图片和请求均留在本机。截取 requests 最终组装好的 HTTP 请求，
禁用网络和真实 OpenCV，使用虚拟时钟检查采样、定时归档和断线重试。
"""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import timezone
from email.parser import BytesParser
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import secrets
import socket
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, call, patch

from PIL import Image
import requests

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT), *sys.path]):
    from client import camera_agent as agent
    from client.demo import jpeg


class CameraAgentTests(unittest.TestCase):
    """用真实配置读取和请求编码逻辑，检查单机采集端的行为及失败边界。"""

    def setUp(self):
        """每项用例使用独立的配置和令牌，禁止真实设备、网络和实际等待。"""
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.folder = Path(stack.enter_context(TemporaryDirectory(prefix="camera-agent-")))
        self.token = secrets.token_hex(24)
        self.token_file = self.folder / "device-token.txt"
        self.token_file.write_text(self.token + "\n", encoding="utf-8-sig")
        self.ini = self.folder / "camera.ini"
        self.config()
        stack.enter_context(patch.dict(os.environ, {}, clear=True))
        stack.enter_context(patch.dict(sys.modules, {"cv2": None}))
        for obj, name in ((socket, "getaddrinfo"), (socket.socket, "connect"), (socket.socket, "connect_ex")):
            stack.enter_context(patch.object(obj, name, side_effect=AssertionError("禁止联网")))
        self.log = StringIO()
        stack.enter_context(redirect_stdout(self.log))
        stack.enter_context(redirect_stderr(self.log))
        self.clock, self.waits = 0.0, []
        stack.enter_context(patch.object(agent, "sleep", self.advance))
        stack.enter_context(patch.object(agent, "monotonic", self.now))
        self.posts, self.replies = [], []
        stack.enter_context(patch.object(requests.Session, "send", autospec=True, side_effect=self.send))

    def now(self):
        """给调度逻辑返回可控的单调时钟值，不改变系统时间。"""
        return self.clock

    def advance(self, seconds):
        """记录等待时间并推进虚拟时钟，避免异常重试引起无限循环。"""
        self.waits.append(seconds)
        self.assertLess(len(self.waits), 30, "采集循环未按预期退出")
        self.clock += seconds

    def config(self, **changes):
        """写入与实际配置相同的 UTF-8 INI，按用例替换指定字段。"""
        values = dict(
            server="http://127.0.0.1:8090", station="ST-03", camera_id="PC-01",
            source="0", side="front", interval=1, archive_seconds=0,
        )
        values.update(changes)
        text = "[camera]\n" + "".join(f"{k} = {v}\n" for k, v in values.items())
        self.ini.write_text(text, encoding="utf-8-sig")

    def send(self, session, request, **options):
        """检查真实请求的路径、鉴权、图片及表单，把预设故障或成功响应交给调用方。"""
        self.assertFalse(session.trust_env)
        self.assertFalse(options["allow_redirects"])
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.url, "http://127.0.0.1:8090/api/v1/frames")
        self.assertEqual(request.headers.get("Authorization"), "Bearer " + self.token)
        raw = b"Content-Type: " + request.headers["Content-Type"].encode("ascii")
        payload = BytesParser().parsebytes(raw + b"\r\n\r\n" + request.body)
        fields = {}
        for part in payload.get_payload():
            key = part.get_param("name", header="content-disposition")
            self.assertNotIn(key, fields)
            value = part.get_payload(decode=True)
            fields[key] = value if key == "image" else value.decode("utf-8")
        self.assertEqual(fields["station"], "ST-03")
        self.assertTrue(fields["captured_at"].endswith("Z"))
        self.posts.append(fields)
        answer = self.replies.pop(0) if self.replies else {"archived": "pid" in fields}
        if isinstance(answer, BaseException):
            raise answer
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({"ok": True, "preview_updated": True, **answer}).encode()
        return response

    def cli(self, *args):
        """使用临时配置走实际命令行参数解析，所有用例均指定模拟模式。"""
        with patch.object(sys, "argv", ["camera_agent.py", "--config", str(self.ini), "--simulate", *args]):
            agent.main()

    def test_preview_only_switching_cameras(self):
        """两台同工位客户端独立更新预览，三种样图循环，预览请求不含归档字段。"""
        for camera, side in (("PC-01", "front"), ("PC-02", "top")):
            self.config(camera_id=camera, side=side, interval=.5)
            self.cli("--cycles", "4")
            for i, fields in enumerate(self.posts[-4:]):
                self.assertEqual(set(fields), {"station", "camera_id", "captured_at", "image"})
                self.assertEqual(fields["camera_id"], camera)
                self.assertEqual(fields["image"], jpeg(i % 3, side))
                with Image.open(BytesIO(fields["image"])) as img:
                    self.assertEqual((img.format, img.size), ("JPEG", (640, 360)))
                    img.verify()
        self.assertEqual(len(self.posts), 8)
        self.assertEqual(self.waits, [.5] * 6)
        self.assertEqual(set(self.folder.iterdir()), {self.ini, self.token_file})
        self.assertNotIn(self.token, self.log.getvalue())

    def test_first_and_due_archive(self):
        """每秒取一帧、每 2.5 秒到期时，第 0、3、6 秒的三张照片独立归档。"""
        self.config(camera_id="C" * 48, side="RIGHT", archive_seconds=2.5)
        self.cli("--cycles", "7")
        self.assertEqual([i for i, f in enumerate(self.posts) if "pid" in f], [0, 3, 6])
        ids = set()
        for row in self.posts:
            if "pid" in row:
                self.assertEqual(row["side"], "right")
                self.assertIn("模拟", row["name"])
                self.assertRegex(row["pid"], r"^C{22}-\d{8}T\d{6}Z-[a-f0-9]{8}$")
                self.assertEqual(len(row["pid"]), 48)
                ids.add(row["pid"])
            else:
                self.assertNotIn("side", row)
                self.assertNotIn("name", row)
        self.assertEqual(len(ids), 3)
        self.assertEqual(self.log.getvalue().count("待判定"), 3)

    def test_credentials_and_source(self):
        """环境变量覆盖同目录令牌，带账号的 RTSP 地址只允许从环境引用读取。"""
        self.assertEqual(agent.load_config(self.ini)[-1], self.token)
        self.token = os.environ["INSPECT_TOKEN"] = secrets.token_urlsafe(30)
        self.cli("--cycles", "1")
        self.assertNotIn(self.token, self.log.getvalue())
        self.assertEqual(agent.parse_source("0"), 0)
        plain = "rtsp://127.0.0.1:8554/camera"
        secret = "rtsp://test:PRIVATE@127.0.0.1:8554/camera"
        self.assertEqual(agent.parse_source(plain), plain)
        os.environ["CAMERA_RTSP"] = secret
        self.assertEqual(agent.parse_source("@CAMERA_RTSP"), secret)
        for bad in (secret, "@MISSING", "http://127.0.0.1/camera", "-1"):
            with self.assertRaises(ValueError) as error:
                agent.parse_source(bad)
            self.assertNotIn("PRIVATE", str(error.exception))

    def test_reject_invalid_input_before_upload(self):
        """无效编号、间隔、视角、令牌与次数都应在发起请求前失败。"""
        for values in (
            {"server": "http://example.invalid"}, {"server": "http://127.0.0.1/api"},
            {"camera_id": "X" * 49}, {"station": "../X"}, {"side": "outside"}, {"source": ""},
            {"interval": 0}, {"interval": 86401}, {"interval": "nan"},
            {"archive_seconds": -1}, {"archive_seconds": "inf"},
        ):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.config(**values)
                agent.load_config(self.ini)
        self.config()
        with self.assertRaises(SystemExit) as result:
            self.cli("--cycles", "-1")
        self.assertEqual(result.exception.code, 2)
        self.token_file.unlink()
        with self.assertRaises(ValueError):
            agent.load_config(self.ini)
        os.environ["INSPECT_TOKEN"] = "bad credentials"
        with self.assertRaises(ValueError):
            agent.load_config(self.ini)
        self.assertEqual(self.posts, [])

    def test_bounded_run_requires_confirmation(self):
        """验收模式检测归档未确认、时钟冲突和网络失败，避免将未确认帧计入成功数。"""
        self.config(archive_seconds=60)
        for failure in (
            {"archived": False}, {"archived": True, "preview_updated": False},
            requests.Timeout("PRIVATE_NETWORK_MESSAGE"),
        ):
            self.replies.append(failure)
            with self.assertRaises(SystemExit) as result:
                self.cli("--cycles", "2")
            self.assertEqual(result.exception.code, 1)
        self.assertEqual(len(self.posts), 3)
        self.assertEqual(self.waits, [])
        self.assertNotIn("PRIVATE_NETWORK_MESSAGE", self.log.getvalue())
        self.assertNotIn(self.token, self.log.getvalue())

    def test_retry_backoff_and_recovery(self):
        """持续模式等待最多 30 秒，成功后下次失败恢复为 1 秒等待。"""
        self.replies = [requests.Timeout("PRIVATE")] * 7 + [{}, requests.Timeout(), KeyboardInterrupt()]
        self.cli()
        self.assertEqual(self.waits, [1, 2, 4, 8, 16, 30, 30, 1, 1])
        self.assertEqual(len(self.posts), 10)
        self.assertNotIn("PRIVATE", self.log.getvalue())
        self.assertIn("已停止采集", self.log.getvalue())

    def test_camera_reconnect_and_freshness(self):
        """用内存驱动模拟首次打不开、重连成功和旧帧过期，核对设备释放及 JPEG 编码。"""
        cv = Mock(error=ValueError, IMWRITE_JPEG_QUALITY=1)
        failed, opened = Mock(), Mock()
        failed.isOpened.return_value = False
        opened.isOpened.return_value = True
        frame = object()
        opened.read.side_effect = [(True, frame), (False, None)]
        cv.VideoCapture.side_effect = [failed, opened]
        cv.imencode.return_value = (True, memoryview(jpeg(0, "top")))
        with patch.dict(sys.modules, {"cv2": cv}):
            camera = agent.LatestCamera("0")

        def stop_after_reconnect(delay):
            """在第二次断开后结束循环，无需真的等待摄像头驱动重连。"""
            if cv.VideoCapture.call_count >= 2:
                camera.stop.set()

        with patch.object(camera.stop, "wait", side_effect=stop_after_reconnect) as wait:
            camera.read_loop()
            self.assertEqual(wait.call_args_list, [call(1), call(1)])
        failed.release.assert_called_once()
        opened.release.assert_called_once()
        stamp, saved = camera.capture()
        self.assertEqual(stamp.tzinfo, timezone.utc)
        self.assertEqual(saved, jpeg(0, "top"))
        cv.imencode.assert_called_once_with(".jpg", frame, [1, 88])
        self.advance(1)

        def check_immediately(predicate, timeout):
            """直接计算新鲜度条件，避免测试真实阻塞 12 秒。"""
            self.assertEqual(timeout, 12)
            return predicate()

        with patch.object(camera.changed, "wait_for", side_effect=check_immediately):
            with self.assertRaisesRegex(RuntimeError, "新画面"):
                camera.capture()
        cv.imencode.assert_called_once()


if __name__ == "__main__":
    unittest.main(verbosity=2)
