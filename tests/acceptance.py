"""全链路验收入口。使用临时端口启动独立 API 和 Web，再通过网关进行真实 HTTP 往返。

默认使用临时 SQLite 文件。若显式传入指定格式的本机 PostgreSQL 测试库，
表和测试数据会保留在该库中。请勿指向生产库。
"""

import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from client.demo import seed
from client.inspect_client import InspectClient
from session_flow import test_flow


def unused_port():
    """请求操作系统分配回环空闲端口，关闭探测套接字后交给测试子进程使用。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def start(target, port, env):
    """以当前解释器启动指定 Uvicorn 应用，等待 /health 就绪。超时或启动异常时关闭该进程。"""
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            target,
            "--port",
            str(port),
            "--host",
            "127.0.0.1",
            "--no-access-log",
            "--log-level",
            "warning",
        ],
        env=env,
        cwd=ROOT,
    )
    try:
        with requests.Session() as session:
            session.trust_env = False
            for _ in range(180):
                if proc.poll() is not None:
                    break
                try:
                    if session.get(f"http://127.0.0.1:{port}/health", timeout=2).ok:
                        return proc
                except requests.RequestException:
                    pass
                time.sleep(0.4)
        raise RuntimeError(f"服务启动失败 {target}")
    except BaseException:
        stop(proc)
        raise


def stop(proc):
    """停止一个验收子进程并等待退出，超时才强制终止。"""
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def main():
    """隔离配置，运行设备与会话用例，校验 SSE、前端静态文件和重启前后的归档一致性，最后执行 OSS 本地测试。"""
    pg = os.getenv("INSPECT_TEST_PG_URL")
    if pg:
        target = urlsplit(pg)
        if (
            target.scheme not in ("postgresql+psycopg", "postgresql")
            or target.hostname != "127.0.0.1"
            or target.query
            or not target.path.endswith("_test")
        ):
            raise RuntimeError("仅允许 127.0.0.1 且数据库名以 _test 结尾的独立 PostgreSQL 库")
    with tempfile.TemporaryDirectory(prefix="inspection-test-") as tmp, requests.Session() as browser:
        browser.trust_env = False
        ports = api_port, web_port = unused_port(), unused_port()
        assert len(set(ports)) == 2
        api_url, web_url = [f"http://127.0.0.1:{port}" for port in ports]
        clean = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("INSPECT_", "OSS_")) and k != "DATABASE_URL"
        }
        name = "qa" + secrets.token_hex(5)
        password = secrets.token_urlsafe(24)
        token = secrets.token_urlsafe(32)
        station = "QA-" + secrets.token_hex(5)
        env = dict(
            clean,
            PYTHONUTF8="1",
            INSPECT_MODE="simulation",
            INSPECT_ADMIN=name,
            INSPECT_ADMIN_PASSWORD=password,
            INSPECT_STATION=station,
            INSPECT_DATA=tmp,
            INSPECT_STORAGE="local",
            INSPECT_TOKEN=token,
            INSPECT_DEVICE_STATION="*",
            INSPECT_ALLOW_REGISTER="1",
            INSPECT_URL=web_url,
        )
        if pg:
            env["DATABASE_URL"] = pg
        api = web = None
        try:
            api = start("backend.app.main:app", api_port, env)
            web = start("web.gateway:app", web_port, dict(clean, INSPECT_API_ORIGIN=api_url))
            subprocess.run([sys.executable, "tests/test_http.py"], cwd=ROOT, env=env, check=True)
            seed(web_url, token, station)
            test_flow(web_url, name, password, None)

            def get(path):
                """通过已登录的浏览器会话请求资源，禁用自动跳转，避免把登录页误判为成功响应。"""
                r = browser.get(web_url + path, timeout=15, allow_redirects=False)
                assert r.status_code == 200, (path, r.status_code)
                return r

            assert browser.post(
                web_url + "/api/auth/login", json=dict(username=name, password=password), timeout=10
            ).ok
            assert get("/api/auth/me").json()["user"]["station"] == station
            data = get("/api/data").json()
            assert data["stat"]["total_all"] == 3 and data["stat"]["good_all"] == 2
            assert len(data["cameras"]) == 6 and len(data["sensors"]) == 6
            assert data["username"] == name
            assert all(p["pics"] == 6 and p["model"] for p in data["part_list"])
            assert get("/api/auth/options").json()["allow_register"]
            with browser.get(web_url + "/api/v1/events", stream=True, timeout=12) as stream:
                assert stream.status_code == 200
                lines = stream.iter_lines(chunk_size=1)
                assert next(lines) == b": connected"
                with InspectClient(web_url, token, station) as client:
                    client.telemetry("QA-TEMP", temperature_c=24.15)
                line = next(line for line in lines if line.startswith(b"data: "))
                event = json.loads(line[6:])
                assert event["kind"] == "telemetry" and event["station"] == station
                assert event["values"]["temperature_c"] == 24.15
                assert get("/api/data").json()["sensors"]["temperature_c"]["value"] == 24.15
                print("PASS  同源 SSE 收到新遥测，数据库与看板数值一致")
            if (ROOT / "web/dist/index.html").exists():
                assert get("/").content == (ROOT / "web/dist/index.html").read_bytes()
                assert get("/login").content == (ROOT / "web/dist/login.html").read_bytes()

            def snapshot():
                """读取每件零件的六张图和模型并计算 SHA-256，与重启后读回的数据逐项比较。"""
                hashes = []
                state = get("/api/data").json()
                for part in state["part_list"]:
                    for field in (
                        "pic_front",
                        "pic_back",
                        "pic_top",
                        "pic_bottom",
                        "pic_right",
                        "pic_left",
                        "model_3d",
                    ):
                        raw = get(part[field]).content
                        assert raw.startswith(b"glTF" if field == "model_3d" else b"\xff\xd8")
                        hashes.append(hashlib.sha256(raw).hexdigest())
                return state["part_list"], hashes, get("/api/v1/telemetry").json()

            before = snapshot()
            stop(api)
            api = start("backend.app.main:app", api_port, env)
            assert snapshot() == before
            assert browser.post(web_url + "/api/auth/logout", timeout=10).ok
            assert browser.get(web_url + "/api/data", timeout=10).status_code == 401
            print("PASS  后端重启、Session、18 张图片、3 个 GLB、遥测和零件记录")
        finally:
            stop(web)
            stop(api)
    subprocess.run([sys.executable, "tests/test_oss.py"], cwd=ROOT, env=clean, check=True)


if __name__ == "__main__":
    main()
