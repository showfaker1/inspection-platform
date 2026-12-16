"""设备接口黑盒测试。建议通过 tests/acceptance.py 在隔离实例运行。

独立运行需要允许测试工位的令牌与已启动的回环服务。用例会向随机的 TEST 工位写入数据。
"""

import io
import ipaddress
import os
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin, urlsplit

import requests
from PIL import Image


SIDES = ("front", "back", "left", "right", "top", "bottom")
COLORS = (
    (215, 35, 35),
    (40, 205, 40),
    (25, 40, 210),
    (215, 190, 25),
    (200, 35, 200),
    (25, 210, 200),
)
FRAMES = "/api/v1/frames"
TELEMETRY = "/api/v1/telemetry"
RESULTS = "/api/v1/results"


def loopback_origin(url):
    """仅允许本机回环测试地址，避免将请求或设备凭据发往其他主机。"""
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname or u.username is not None:
        raise ValueError("Expected an HTTP(S) loopback URL without credentials")
    host = "127.0.0.1" if u.hostname == "localhost" else u.hostname
    addr = ipaddress.ip_address(host)
    if not addr.is_loopback or "%" in host:
        raise ValueError("Only loopback addresses are allowed")
    host = f"[{addr}]" if addr.version == 6 else str(addr)
    port = u.port if u.port is not None else (443 if u.scheme == "https" else 80)
    return f"{u.scheme}://{host}:{port}"


def photo(rgb, fmt="JPEG"):
    """在内存中生成有确定颜色的小图，用于验证各视角上传后能按原位置取回。"""
    buf = io.BytesIO()
    Image.new("RGB", (320, 240), rgb).save(buf, fmt)
    ext = "jpg" if fmt == "JPEG" else "png"
    return (f"frame.{ext}", buf.getvalue(), f"image/{fmt.lower()}")


def station_id():
    """为每次测试分配独立工位，避免受已有数据影响。"""
    return "TEST-" + uuid.uuid4().hex[:12]


class InspectionHTTP(unittest.TestCase):
    """模拟独立设备进程，经 HTTP 查询真实 API，验证权限、数据合并、并发和异常输入。"""
    @classmethod
    def setUpClass(cls):
        """从当前测试进程的环境读取地址和设备凭据，校验目标。"""
        raw = os.environ.get("INSPECT_URL", "http://127.0.0.1:8765").strip()
        u = urlsplit(raw)
        if u.path not in ("", "/") or u.query or u.fragment:
            raise ValueError("INSPECT_URL must be a server origin without a path")
        cls.origin = loopback_origin(raw)
        cls.token = os.environ.get("INSPECT_TOKEN", "").strip()
        if not cls.token:
            raise RuntimeError("Set INSPECT_TOKEN to the local server's device token")

    def setUp(self):
        """每个用例分配新的测试工位和编号。"""
        self.station = station_id()
        self.pid = "P-" + uuid.uuid4().hex[:16]

    def request(self, method, path, *, auth=True, **kwargs):
        # Apply the same checks to URLs supplied by the image endpoints.
        """每次使用独立连接会话，按需携带工位和令牌。对返回的资源地址也做同源检查。"""
        u = urlsplit(urljoin(self.origin + "/", path))
        if loopback_origin(u.geturl()) != self.origin:
            raise ValueError("Cross-origin request blocked")
        url = self.origin + (u.path or "/") + ("?" + u.query if u.query else "")
        headers = {}
        if auth:
            headers["X-Station"] = getattr(self, "reading_station", self.station)
            value = self.token if auth is True else auth
            headers["Authorization"] = f"Bearer {value}"
        # A separate session per call keeps concurrent camera uploads independent.
        with requests.Session() as session:
            session.trust_env = False
            return session.request(
                method, url, headers=headers, timeout=(4, 20), allow_redirects=False, **kwargs
            )

    def post(self, route, **kwargs):
        """断言请求得到 200 且响应体标为成功。"""
        response = self.request("POST", route, **kwargs)
        self.assertEqual(response.status_code, 200, (route, self.station))
        self.assertIs(response.json()["ok"], True)

    def data(self, station=None):
        """读取一个工位的看板快照，并将该工位用于后续媒体请求。"""
        self.reading_station = station or self.station
        response = self.request("GET", "/api/data", params={"station": self.reading_station})
        self.assertEqual(response.status_code, 200)
        return response.json()

    def frame(self, camera, color, *, fmt="JPEG", **fields):
        """构造与相机一致的图片上传请求，允许调用方选择视角和工件等字段。"""
        form = {"station": self.station, "camera_id": camera, **fields}
        self.post(FRAMES, data=form, files={"image": photo(color, fmt)})

    def result(self, state, **fields):
        """生成合格或不合格的测试判定，调用者可覆盖字段。"""
        return {
            "station": self.station,
            "pid": self.pid,
            "state": state,
            "name": "验收件",
            "test_data": "length=10.1 mm",
            "defect_info": "划痕" if state == 0 else "",
            **fields,
        }

    def assert_photo(self, path, color):
        """用中心像素核对图像归属，预留 JPEG 压缩色差。"""
        self.assertIsInstance(path, str)
        self.assertTrue(path.strip())
        response = self.request("GET", path)
        self.assertEqual(response.status_code, 200)
        with Image.open(io.BytesIO(response.content)) as image:
            image.load()
            pixel = image.convert("RGB").getpixel((image.width // 2, image.height // 2))
        # Allow small JPEG color changes, but catch swapped or stale frames.
        self.assertLessEqual(max(abs(x - y) for x, y in zip(color, pixel)), 15)

    def assert_parts(self, data, expected):
        """核对各零件状态以及看板汇总数字，避免待判定件误入良率。"""
        rows = data["part_list"]
        self.assertIsInstance(rows, list)
        self.assertCountEqual([p["pid"] for p in rows], list(expected))
        self.assertEqual({p["pid"]: p["state"] for p in rows}, expected)
        good = list(expected.values()).count(1)
        bad = list(expected.values()).count(0)
        stat = data["stat"]
        self.assertEqual(stat["good_all"], good)
        self.assertEqual(stat["bad_all"], bad)
        self.assertEqual(stat["total_all"], good + bad)
        self.assertEqual(stat["pending_all"], len(rows) - good - bad)
        if good + bad:
            self.assertAlmostEqual(float(stat["rate_all"]), 100 * good / (good + bad), delta=0.01)
        return {p["pid"]: p for p in rows}

    def test_preview_does_not_create_part(self):
        """预览应只改变相机状态，不能凭空增加检测数量。"""
        for fmt, color in zip(("JPEG", "PNG"), COLORS):
            self.frame("cam1", color, fmt=fmt)
            data = self.data()
            self.assert_parts(data, {})
            self.assertEqual([c["camera_id"] for c in data["cameras"]], ["cam1"])
            self.assert_photo(data["cameras"][0]["url"], color)

    def test_six_cameras_concurrent_retry_and_result_after_frames(self):
        """同一工件的六路上传并发抵达，验证重试后仍为一件且各视角可读。"""
        barrier = threading.Barrier(len(SIDES), timeout=10)

        def upload(i):
            """每个线程负责一个确定视角，等待同步点后开始上传。"""
            barrier.wait()
            self.frame(
                f"cam{i + 1}",
                COLORS[i],
                fmt="PNG" if i % 2 else "JPEG",
                pid=self.pid,
                side=SIDES[i],
                name="六面验收件",
            )

        with ThreadPoolExecutor(max_workers=len(SIDES)) as pool:
            list(pool.map(upload, range(len(SIDES))))
        self.frame("cam1", COLORS[0], pid=self.pid, side="front", name="六面验收件")
        data = self.data()
        part = self.assert_parts(data, {self.pid: None})[self.pid]
        self.assertEqual(part["name"], "六面验收件")
        cameras = data["cameras"]
        self.assertCountEqual(
            [c["camera_id"] for c in cameras], [f"cam{i + 1}" for i in range(len(SIDES))]
        )
        for side, color in zip(SIDES, COLORS):
            self.assert_photo(part["pic_" + side], color)
        for _ in range(2):
            self.post(RESULTS, json=self.result(1))
        part = self.assert_parts(self.data(), {self.pid: 1})[self.pid]
        for side, color in zip(SIDES, COLORS):
            self.assert_photo(part["pic_" + side], color)

    def test_result_before_frame_and_pending_excluded_from_yield(self):
        """先发结论再补图，同时验证无结论的零件不改变合格率分母。"""
        self.post(RESULTS, json=self.result(1))
        self.assert_parts(self.data(), {self.pid: 1})
        self.frame("cam1", COLORS[0], pid=self.pid, side="front")
        other_pid = "P-" + uuid.uuid4().hex[:16]
        self.frame("cam1", COLORS[2], pid=other_pid, side="front")
        parts = self.assert_parts(self.data(), {self.pid: 1, other_pid: None})
        self.assert_photo(parts[self.pid]["pic_front"], COLORS[0])
        self.assert_photo(parts[other_pid]["pic_front"], COLORS[2])
        self.post(RESULTS, json=self.result(0, pid=other_pid))
        self.assert_parts(self.data(), {self.pid: 1, other_pid: 0})

    def test_stations_isolate_same_pid_camera_and_sensor(self):
        """使用相同的编号和设备名，确认不同工位不串数据。"""
        other = station_id()
        cases = [(self.station, 1, COLORS[0], 21.5), (other, 0, COLORS[2], 35)]
        for station, state, color, temp in cases:
            self.frame("cam1", color, station=station, pid=self.pid, side="left")
            self.post(RESULTS, json=self.result(state, station=station))
            self.post(
                TELEMETRY,
                json={"station": station, "device_id": "sensor1", "values": {"temperature_c": temp}},
            )
        for station, state, color, temp in cases:
            data = self.data(station)
            part = self.assert_parts(data, {self.pid: state})[self.pid]
            self.assert_photo(part["pic_left"], color)
            self.assertEqual(len(data["cameras"]), 1)
            self.assert_photo(data["cameras"][0]["url"], color)
            self.assertEqual(data["sensors"]["temperature_c"]["value"], temp)

    def test_partial_telemetry(self):
        """只更新部分指标，检查未上报的值是否保留。"""
        values = {
            "temperature_c": 23.5,
            "humidity_pct": 48,
            "illuminance_lux": 600,
            "line_speed_mps": 0.55,
            "pressure_mpa": 0.3,
            "takt_s": 5.5,
        }
        for patch in (values, {"temperature_c": 24.5}):
            self.post(TELEMETRY, json={"station": self.station, "device_id": "sensor1", "values": patch})
        data = self.data()
        self.assert_parts(data, {})
        for key, value in {**values, "temperature_c": 24.5}.items():
            with self.subTest(sensor=key):
                sensor = data["sensors"][key]
                self.assertAlmostEqual(sensor["value"], value)
                self.assertEqual(sensor["device_id"], "sensor1")
                self.assertTrue(sensor["online"])

    def test_device_routes_require_token(self):
        """检查设备入口缺令牌和错误令牌时的拒绝行为。"""
        cases = [
            (
                FRAMES,
                {
                    "data": {"station": self.station, "camera_id": "cam1"},
                    "files": {"image": photo(COLORS[0])},
                },
            ),
            (RESULTS, {"json": self.result(1)}),
            (
                TELEMETRY,
                {
                    "json": {
                        "station": self.station,
                        "device_id": "sensor1",
                        "values": {"temperature_c": 25},
                    }
                },
            ),
        ]
        for route, args in cases:
            for token in (False, "invalid-" + uuid.uuid4().hex):
                with self.subTest(route=route, missing=not token):
                    r = self.request("POST", route, auth=token, **args)
                    self.assertIn(r.status_code, (401, 403))
        data = self.data()
        self.assert_parts(data, {})
        self.assertFalse(data["cameras"])
        self.assertFalse(data["sensors"].get("temperature_c", {}).get("online"))

    def test_invalid_inputs_rejected_without_creating_parts(self):
        """非法输入应在写库前失败，不生成半成品零件记录。"""
        base = {"station": self.station, "camera_id": "cam1"}
        image = {"image": photo(COLORS[0])}
        invalid = [
            (FRAMES, {"data": {**base, "pid": self.pid}, "files": image}),
            (FRAMES, {"data": {**base, "side": "front"}, "files": image}),
            (FRAMES, {"data": {**base, "pid": self.pid, "side": "unknown"}, "files": image}),
            (FRAMES, {"data": base, "files": {"image": ("bad.jpg", b"broken", "image/jpeg")}}),
            (FRAMES, {"data": base}),
            (RESULTS, {"json": self.result(2)}),
            (RESULTS, {"json": self.result(0, pid="")}),
            (
                TELEMETRY,
                {
                    "json": {
                        "station": self.station,
                        "device_id": "sensor1",
                        "values": {"temperature_c": "not-a-number"},
                    }
                },
            ),
        ]
        for i, (route, args) in enumerate(invalid):
            with self.subTest(route=route, case=i):
                r = self.request("POST", route, **args)
                self.assertIn(r.status_code, (400, 415, 422))
        self.assert_parts(self.data(), {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
