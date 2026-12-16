"""用临时 SQLite 数据库和本机 OSS 替身，离线验收单工位导出命令。

在项目根目录执行 python -B tests/test_export_oss.py。每次调用都在独立进程里
运行命令行入口，测试只观察退出码、本地 JSON 和服务器收到的请求。
"""

import base64
from contextlib import closing, ExitStack
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT / "tests"), *sys.path]):
    from test_oss import BUCKET, HOST, Handler, LoopbackServer

STATION = "ST-03"
OTHER = "ST-99"
TABLES = ("parts", "readings", "last_values", "cameras", "camera_minutes", "assets")
PREVIEW = b"PRIVATE_PREVIEW_BYTES\x00\xff"
PRIVATE = ("PRIVATE_USER", "PRIVATE_HASH", "PRIVATE_SESSION", "PRIVATE_STAFF", "PRIVATE_EVENT")


def object_key(station):
    """生成与归档服务格式相同的对象键，只将索引写进临时库。"""
    digest = hashlib.sha256(station.encode()).hexdigest()
    return f"qa/{station}/{digest[:2]}/{digest}.jpg"


def isolated_cli(port):
    """在测试子进程中安装网络白名单，再按 python -m 的方式执行被测模块。"""
    target = (HOST, port)
    # 即便误把内部参数当成普通命令运行，也不使用当前终端中可能存在的真实配置。
    data = Path(os.environ.get("INSPECT_DATA", ""))
    if (
        not data.name.startswith("inspect-export-")
        or os.environ.get("INSPECT_MODE") != "local"
        or os.environ.get("DATABASE_URL") != "sqlite:///" + (data / "inspection.sqlite").as_posix()
        or os.environ.get("OSS_ENDPOINT") != f"http://{HOST}:{port}"
        or not os.environ.get("OSS_ACCESS_KEY_ID", "").startswith("test-")
        or not os.environ.get("OSS_ACCESS_KEY_SECRET", "").startswith("test-")
    ):
        raise RuntimeError("仅允许测试进程生成的临时配置")

    def guard(event, args):
        """只放行本次测试的回环服务，禁止外部 DNS 查询和非测试连接。"""
        if event == "socket.getaddrinfo" and (args[0], int(args[1])) != target:
            raise AssertionError("拒绝解析非测试地址")
        if event in ("socket.connect", "socket.sendto") and args[1] != target:
            raise AssertionError("拒绝访问非测试地址")
        if event in ("socket.gethostbyname", "socket.gethostbyaddr"):
            raise AssertionError("拒绝额外的域名查询")

    sys.addaudithook(guard)
    sys.path.insert(0, str(ROOT))
    import requests

    init = requests.Session.__init__

    def no_proxy(session, *args, **kwargs):
        """关闭系统代理和本机凭据继承，保留真实 SDK 的签名及网络发送过程。"""
        init(session, *args, **kwargs)
        session.trust_env = False

    with (
        patch("dotenv.load_dotenv", return_value=False),
        patch.object(requests.Session, "__init__", no_proxy),
    ):
        runpy.run_module("backend.export_oss", run_name="__main__", alter_sys=True)


def prepare_database(path):
    """按真实表结构写入两个工位，刻意使用相同零件编号和视角检验隔离。"""
    from sqlalchemy import create_engine

    with patch.object(sys, "path", [str(ROOT), *sys.path]):
        from backend.app.models import tables as t
    engine = create_engine("sqlite:///" + path.as_posix())
    try:
        t.meta.create_all(engine)
        with engine.begin() as db:
            for i, station in enumerate((STATION, OTHER)):
                ts = 1_735_689_600.0 + i
                camera, device = "CAM-" + station, "ENV-" + station
                db.execute(t.parts.insert().values(
                    station=station, pid="P-001", name="法兰-" + station, state=1-i,
                    create_time="2025-01-01 08:00:00", test_data="内径 32 mm", defect_info="",
                    defects=[], updated=ts, result_at=ts,
                ))
                sensor = dict(station=station, device_id=device, captured=ts, received=ts)
                db.execute(t.readings.insert().values(**sensor, measures={"temperature_c": 22.5+i}))
                db.execute(t.last_values.insert().values(**sensor, metric="temperature_c", value=22.5+i))
                frame = dict(station=station, camera_id=camera, pid="P-001", side="front", captured=ts)
                db.execute(t.cameras.insert().values(**frame, received=ts, preview=PREVIEW))
                db.execute(t.camera_minutes.insert().values(
                    station=station, camera_id=camera, minute=int(ts)//60*60, frames=5,
                    updates=4, archives=1, image_bytes=1170,
                ))
                db.execute(t.assets.insert().values(
                    **frame, mime="image/jpeg", size=234, object_key=object_key(station),
                ))
            # 同工位也有敏感信息，单靠 station 条件无法通过这些检查。
            uid = db.execute(t.accounts.insert().values(
                station=STATION, username=PRIVATE[0], password_hash=PRIVATE[1],
                role="admin", created_at="2025-01-01 08:00:00",
            )).inserted_primary_key[0]
            db.execute(t.sessions.insert().values(digest=PRIVATE[2], user_id=uid, expires=ts+3600))
            db.execute(t.staff.insert().values(
                station=STATION, name=PRIVATE[3], role="质检", shift="早班", day="2025-01-01",
            ))
            db.execute(t.events.insert().values(
                station=STATION, kind="test", payload={"tag": PRIVATE[4]}, created=ts,
            ))
    finally:
        engine.dispose()


class SignedHandler(Handler):
    """复用原有 HTTP 服务，只记录凭据标识及签名格式的核对结果，不打印请求头。"""

    def route(self):
        """验证真实 SDK 使用了本次测试的假 AK，并生成 64 位十六进制签名。"""
        header = self.headers.get("Authorization", "")
        self.server.signed_by_fixture = (
            header.startswith("OSS4-HMAC-SHA256 Credential=" + self.server.fake_id + "/")
            and re.search(r",Signature=[0-9a-f]{64}$", header) is not None
        )
        return super().route()


class ExportTest(unittest.TestCase):
    """验证生成文件、显式上传、配置错误与数据库缺失时的可观察行为。"""

    def setUp(self):
        """每项测试独占一份临时目录、环回端口和随机生成的假凭据。"""
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.data = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="inspect-export-")))
        self.db = self.data / "inspection.sqlite"
        self.server = stack.enter_context(LoopbackServer((HOST, 0), SignedHandler))
        worker = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": .05}, daemon=True
        )
        worker.start()
        stack.callback(worker.join, 2)
        stack.callback(self.server.shutdown)
        # 只复制解释器启动所需的少量变量，生产库地址、云凭据、代理和项目配置一律不继承。
        self.env = {k: os.environ[k] for k in ("SystemRoot", "WINDIR", "PATH") if k in os.environ}
        self.fake_secrets = {
            name: "test-" + secrets.token_hex(16) for name in (
                "OSS_ACCESS_KEY_ID", "OSS_ACCESS_KEY_SECRET", "INSPECT_TOKEN",
                "INSPECT_ADMIN_PASSWORD", "INSPECT_ADMIN_KEY",
            )
        }
        self.server.fake_id = self.fake_secrets["OSS_ACCESS_KEY_ID"]
        self.env.update(
            HOME=str(self.data), USERPROFILE=str(self.data), TEMP=str(self.data), TMP=str(self.data),
            PYTHON_DOTENV_DISABLED="1", NO_PROXY="*", INSPECT_MODE="local", INSPECT_DATA=str(self.data),
            DATABASE_URL="sqlite:///" + self.db.as_posix(), INSPECT_STORAGE="oss",
            INSPECT_STATION=OTHER, OSS_BUCKET=BUCKET, OSS_PREFIX="qa", OSS_REGION="cn-hangzhou",
            OSS_ENDPOINT=f"http://{HOST}:{self.server.server_port}", **self.fake_secrets,
        )

    def invoke(self, *args, storage="oss"):
        """调用隔离子进程。应用默认工位故意设为另一工位，命令行必须选中 ST-03。"""
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(Path(__file__).resolve()),
             "--isolated-cli", str(self.server.server_port), "--station", STATION, *args],
            cwd=ROOT, env={**self.env, "INSPECT_STORAGE": storage},
            capture_output=True, timeout=60, text=True, encoding="utf-8",
        )
        for value in self.fake_secrets.values():
            self.assertFalse(value in result.stdout + result.stderr, "命令行输出泄露凭据")
        return result

    def check_file(self):
        """解析唯一的本地快照，核对工位、六类数据、对象键和敏感信息边界。"""
        files = list((self.data / "exports").glob("*.json"))
        self.assertEqual(len(files), 1)
        raw = files[0].read_bytes()
        data = json.loads(raw)
        self.assertEqual(set(data), {"station", "version", "exported_at", *TABLES})
        self.assertEqual(data["version"], 1)
        self.assertIsNotNone(datetime.fromisoformat(data["exported_at"]).utcoffset())
        self.assertEqual(data["station"], STATION)
        for table in TABLES:
            self.assertIsInstance(data[table], list)
            self.assertEqual(len(data[table]), 1, table)
            self.assertEqual(data[table][0]["station"], STATION)
        self.assertEqual(data["parts"][0]["pid"], "P-001")
        self.assertEqual(data["parts"][0]["name"], "法兰-ST-03")
        self.assertEqual(data["parts"][0]["state"], 1)
        self.assertEqual(data["readings"][0]["measures"], {"temperature_c": 22.5})
        self.assertEqual(data["last_values"][0]["metric"], "temperature_c")
        self.assertEqual(data["last_values"][0]["value"], 22.5)
        self.assertEqual(data["cameras"][0]["camera_id"], "CAM-ST-03")
        self.assertNotIn("preview", data["cameras"][0])
        self.assertEqual(data["assets"][0]["object_key"], object_key(STATION))
        text = json.dumps(data, ensure_ascii=False)
        for marker in (OTHER, *PRIVATE, *self.fake_secrets.values(),
                       "PRIVATE_PREVIEW_BYTES", base64.b64encode(PREVIEW).decode(), PREVIEW.hex()):
            self.assertFalse(marker in text, "导出中含非目标工位或敏感信息")
        return raw

    def test_default_is_local_only(self):
        """即使已配置 OSS，未指定上传开关也不允许发送任何请求。"""
        prepare_database(self.db)
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.check_file()
        self.assertEqual(self.server.calls, [])

    def test_signed_upload(self):
        """要求一次带 OSS V4 签名头的 PUT，逐字节比对本地与环回服务收到的 JSON。"""
        prepare_database(self.db)
        result = self.invoke("--upload")
        self.assertEqual(result.returncode, 0, result.stderr)
        raw = self.check_file()
        self.assertEqual(len(self.server.calls), 1)
        method, path, signed = self.server.calls[0]
        self.assertEqual((method, signed), ("PUT", True))
        self.assertTrue(self.server.signed_by_fixture)
        self.assertRegex(path, rf"^/{BUCKET}/qa/ST-03/exports/[^/]+\.json$")
        body, mime = self.server.objects[path]
        self.assertEqual(mime.split(";")[0], "application/json")
        self.assertEqual(body, raw)

    def test_upload_requires_oss(self):
        """本地存储配置下拒绝上传，保留已生成的本地数据文件。"""
        prepare_database(self.db)
        result = self.invoke("--upload", storage="local")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertIn("INSPECT_STORAGE=oss", result.stderr)
        self.check_file()
        self.assertEqual(self.server.calls, [])

    def test_database_must_exist(self):
        """未初始化数据库时导出命令应失败，避免空快照被误认为备份。"""
        result = self.invoke("--upload")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("Traceback (most recent call last)", result.stderr)
        self.assertFalse(self.db.exists(), "读取不存在的库时不应悄悄新建空库")
        self.assertEqual(list((self.data / "exports").glob("*")), [])
        self.assertEqual(self.server.calls, [])

    def test_cross_station_object_key(self):
        """目标工位的一行索引误指向另一工位时，禁止发布带错误引用的快照。"""
        prepare_database(self.db)
        with closing(sqlite3.connect(self.db)) as db:
            db.execute(
                "UPDATE iv_assets SET object_key = ? WHERE station = ?",
                (object_key(OTHER), STATION),
            )
            db.commit()
        result = self.invoke("--upload")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("Traceback (most recent call last)", result.stderr)
        self.assertEqual(list((self.data / "exports").glob("*")), [])
        self.assertEqual(self.server.calls, [])


if __name__ == "__main__":
    if sys.argv[1:2] == ["--isolated-cli"]:
        isolated_port = int(sys.argv[2])
        del sys.argv[1:3]
        isolated_cli(isolated_port)
    else:
        unittest.main(verbosity=2)
