"""海康采集端离线回归。执行 python -B tests/test_hik_pipeline.py，无需硬件和 MVS。"""

from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timezone
from io import BytesIO, StringIO
import os
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, Mock, call, patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT), *sys.path]):
    from client import camera_agent as agent, hik_camera


class HikPipelineTests(unittest.TestCase):
    def setUp(self):
        """环境与临时 INI 独立，禁止网络、硬件、真实线程和休眠。"""
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.ini = Path(stack.enter_context(TemporaryDirectory())) / "hik.local.ini"
        stack.enter_context(patch.dict(os.environ, {"INSPECT_TOKEN": "test-device-token"}, clear=True))
        stack.enter_context(patch.dict(sys.modules, {"cv2": None}))
        for obj, attr in ((socket, "getaddrinfo"), (socket.socket, "connect"), (socket.socket, "connect_ex"),
                          (hik_camera, "_sdk"), (agent.Thread, "start"), (agent, "sleep")):
            stack.enter_context(patch.object(obj, attr, side_effect=AssertionError(f"测试禁止调用 {attr}")))
        self.log = stack.enter_context(redirect_stdout(StringIO()))
        self.clock = stack.enter_context(patch.object(agent, "monotonic", return_value=10.0))
        self.config()

    def config(self, source="hikrobot", sdk_dir="", exposure="14", archive=0):
        self.ini.write_text(
            "[camera]\nserver=http://127.0.0.1:8090\nstation=ST-03\ncamera_id=MV-CS200-10UM\n"
            f"source={source}\nside=top\ninterval=0.5\narchive_seconds={archive}\n"
            "[hikrobot]\nmodel=MV-CS200-10UM\nserial=SERIAL-A\n"
            f"exposure_ms={exposure}\nsdk_dir={sdk_dir}\n", encoding="utf-8-sig")

    def test_hik_config_precedence_and_exposure(self):
        os.environ["INSPECT_HIK_SDK"] = str(self.ini.parent / "env-sdk")
        cam = agent.hik_source(self.ini)
        self.assertEqual((cam.model, cam.serial, cam.exposure_ms), ("MV-CS200-10UM", "SERIAL-A", 14))
        self.assertEqual(Path(cam.sdk_dir), self.ini.parent / "env-sdk")
        self.config(sdk_dir="ini-sdk", exposure="")
        cam = agent.hik_source(self.ini)
        self.assertEqual(Path(cam.sdk_dir), self.ini.resolve().parent / "ini-sdk")
        self.assertIsNone(cam.exposure_ms)
        for bad in ("0", "-1", "NaN", "Infinity", "bad"):
            self.config(exposure=bad)
            with self.subTest(exposure=bad), self.assertRaises(ValueError):
                agent.hik_source(self.ini)

    def test_launcher_binds_destination_and_rejects_other_sources(self):
        self.assertEqual(agent.load_config(self.ini)[:2], ("http://127.0.0.1:8090", "ST-03"))
        for key, value in (("INSPECT_BOUND_RECEIVER", "http://127.0.0.1:9999"), ("INSPECT_BOUND_STATION", "ST-99")):
            with self.subTest(key=key), patch.dict(os.environ, {key: value}), self.assertRaises(ValueError):
                agent.load_config(self.ini)
        os.environ.update(INSPECT_BOUND_RECEIVER="http://127.0.0.1:9999", INSPECT_BOUND_STATION="ST-99")
        cfg = agent.load_config(self.ini)
        self.assertEqual(cfg[:2], ("http://127.0.0.1:9999", "ST-99"))
        self.assertEqual(cfg[-1], os.environ["INSPECT_TOKEN"])
        for source in ("0", "rtsp://127.0.0.1:8554/video"):
            self.config(source=source)
            with self.subTest(source=source), self.assertRaises(ValueError):
                agent.load_config(self.ini)

    def assert_jpeg(self, raw, size):
        self.assertLessEqual(len(raw), 8 * 1024**2)
        with Image.open(BytesIO(raw)) as image:
            self.assertEqual((image.format, image.mode, image.size), ("JPEG", "L", size))
            image.load()

    def test_preview_and_full_archive(self):
        """以现场相机原始尺寸做真实 JPEG 编解码，检查等比缩图及小画面不放大。"""
        camera = agent.LatestCamera("hikrobot", self.ini)
        frame = Image.new("L", (5472, 3648), 111)
        for archive, size in ((False, (900, 600)), (True, (5472, 3648))):
            camera.publish(frame)
            stamp, raw = camera.capture(archive=archive)
            self.assertIs(stamp.tzinfo, timezone.utc)
            self.assert_jpeg(raw, size)
            self.assertEqual(frame.size, (5472, 3648))
        self.assert_jpeg(agent.hik_jpeg(Image.new("L", (64, 48)), False), (64, 48))

    def test_archive_size_limit_and_retry(self):
        """只模拟 JPEG 编码器的输出长度，超限时逐级降低质量，仍超限则报错。"""
        image = Mock()

        def save(out, fmt, quality):
            self.assertEqual(fmt, "JPEG")
            if quality > 85:
                out.seek(8 * 1024**2 + 1)
            else:
                out.write(b"small")

        image.save.side_effect = save
        self.assertEqual(agent.hik_jpeg(image, True), b"small")
        self.assertGreater(image.save.call_count, 1)
        image.save.side_effect = lambda out, *args, **kwargs: out.seek(8 * 1024**2 + 1)
        with self.assertRaisesRegex(RuntimeError, "8 MiB"):
            agent.hik_jpeg(image, True)

    def test_reconnect_releases_device_and_rejects_stale_frame(self):
        """断线重连先退出 SDK 会话。成功取帧后重置退避，断线前的旧帧不能重传。"""
        camera = agent.LatestCamera("hikrobot", self.ini)
        camera.hik = device = MagicMock()
        device.__enter__.return_value = device
        frame = Image.new("L", (64, 48), 98)
        device.read.side_effect = [RuntimeError("读取超时"), OSError("断开"), frame, RuntimeError("再次断开")]

        def wait(seconds):
            self.assertEqual(device.__exit__.call_count, device.__enter__.call_count)
            if device.__exit__.call_count >= 3:
                camera.stop.set()

        with patch.object(camera.stop, "wait", side_effect=wait) as pause:
            camera.read_loop()
            self.assertEqual(pause.call_args_list, [call(1), call(2), call(1)])
        self.assertIs(camera.latest[2], frame)
        self.clock.return_value = 11
        with patch.object(camera.changed, "wait_for", side_effect=lambda predicate, timeout: predicate()):
            with self.assertRaisesRegex(RuntimeError, "新画面"):
                camera.capture()

    def test_requested_photo_uses_a_new_frame_and_echoes_only_the_ticket(self):
        """收到一次拍摄请求时另取一次原图，由后台根据票据确定所属零件和面。"""
        stamp = datetime.now(timezone.utc)
        with patch.object(agent, "InspectClient") as client, patch.object(agent, "LatestCamera") as device:
            grab = device.return_value.__enter__.return_value.capture
            grab.side_effect = [(stamp, b"preview"), (stamp, b"full")]
            upload = client.return_value.__enter__.return_value.frame
            upload.side_effect = [{"capture_id": "one-shot"}, {"archived": True}]
            agent.run(self.ini, cycles=1)
        self.assertEqual(grab.call_args_list, [call(archive=False), call(archive=True)])
        first, reply = upload.call_args_list
        self.assertTrue(first.kwargs["can_capture"])
        self.assertEqual(reply.args, ("MV-CS200-10UM", b"full"))
        self.assertEqual(reply.kwargs, {"capture_id": "one-shot", "captured_at": stamp.isoformat()})

    def test_archive_then_preview_without_hardware(self):
        """真实 run 分派、时间调度和 JPEG 编码，取流线程和接收端用内存桩替代。"""
        self.config(archive=60)
        os.environ.update(INSPECT_BOUND_RECEIVER="http://127.0.0.1:9000", INSPECT_BOUND_STATION="ST-99")

        def fresh(camera, archive=False):
            camera.publish(Image.new("L", (1800, 1200), 45))
            return original_capture(camera, archive=archive)

        original_capture = agent.LatestCamera.capture
        with patch.object(agent, "InspectClient") as client, \
             patch.object(agent.LatestCamera, "capture", fresh), \
             patch.object(agent.LatestCamera, "__enter__", lambda camera: camera), \
             patch.object(agent.LatestCamera, "__exit__", lambda *args: None), \
             patch.object(agent, "sleep") as sleep:
            post = client.return_value.__enter__.return_value.frame
            post.side_effect = [{"archived": True}, {"archived": False}]
            agent.run(self.ini, cycles=2)
            client.assert_called_once_with("http://127.0.0.1:9000", os.environ["INSPECT_TOKEN"], "ST-99")
            sleep.assert_called_once_with(0.5)
        first, second = post.call_args_list
        self.assertEqual(first.args[0], "MV-CS200-10UM")
        self.assertEqual(first.kwargs["side"], "top")
        self.assertIn("pid", first.kwargs)
        self.assert_jpeg(first.args[1], (1800, 1200))
        self.assertEqual(set(second.kwargs), {"captured_at", "can_capture"})
        self.assertTrue(second.kwargs["can_capture"])
        self.assert_jpeg(second.args[1], (900, 600))
        self.assertNotIn(os.environ["INSPECT_TOKEN"], self.log.getvalue())

    def test_timeout_does_not_consume_first_archive(self):
        """首次取图超时后仍应归档第一张有效图，归档失败后则恢复轻量预览。"""
        self.config(archive=60)
        stamp = datetime.now(timezone.utc)
        with patch.object(agent, "InspectClient") as client, \
             patch.object(agent, "LatestCamera") as device, \
             patch.object(agent, "sleep", side_effect=[None, None, KeyboardInterrupt()]):
            capture = device.return_value.__enter__.return_value.capture
            capture.side_effect = [RuntimeError("取图超时"), (stamp, b"full"), (stamp, b"preview")]
            post = client.return_value.__enter__.return_value.frame
            post.side_effect = [{"archived": False}, {"preview_updated": True}]
            with self.assertRaises(KeyboardInterrupt):
                agent.run(self.ini)
        self.assertEqual(capture.call_args_list, [call(archive=True), call(archive=True), call(archive=False)])
        first, second = post.call_args_list
        self.assertIn("pid", first.kwargs)
        self.assertNotIn("pid", second.kwargs)


if __name__ == "__main__":
    unittest.main(verbosity=2)
