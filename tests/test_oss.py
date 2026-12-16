"""对象存储适配器的离线测试。真实 SDK 对本机临时 HTTP 服务发送请求，不依赖外部账号。

服务端记录请求方法、路径和签名头前缀。这里没有校验云端权限、跨地域网络或完整的签名算法。
"""

from contextlib import ExitStack
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import secrets
import socket
from socketserver import TCPServer
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"
BUCKET = "adapter-test"


class LoopbackServer(HTTPServer):
    """使用内存字典模拟临时对象存储，记录客户端实际发来的请求。"""
    def server_bind(self):
        # HTTPServer.server_bind would perform an unnecessary reverse DNS lookup.
        """直接绑定本机端口，省去反向域名查询，初始化每个服务独有的记录。"""
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address
        self.objects = {}
        self.calls = []


class Handler(BaseHTTPRequestHandler):
    """实现测试需要的 PUT、GET 及缺失对象错误响应。"""
    def log_message(self, *args):
        """关闭默认 HTTP 日志，测试结果以断言为准。"""
        pass

    def route(self):
        """记录对象路径和签名头是否有预期前缀。"""
        path = urlsplit(self.path).path
        signed = self.headers.get("Authorization", "").startswith("OSS4-HMAC-SHA256 ")
        self.server.calls.append((self.command, path, signed))
        return path

    def reply(self, status, data=b"", mime="application/octet-stream"):
        """按字节数设置响应头，返回 SDK 能读取的响应。"""
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("x-oss-request-id", "local-oss-test")
        self.end_headers()
        self.wfile.write(data)

    def do_PUT(self):
        """保存请求体与媒体类型以供后续逐字节核对。"""
        path = self.route()
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.objects[path] = (body, self.headers["Content-Type"])
        self.reply(200)

    def do_GET(self):
        """存在时读回原始二进制，不存在时返回模拟的 NoSuchKey 错误。"""
        path = self.route()
        if path not in self.server.objects:
            self.reply(
                404,
                b"<Error><Code>NoSuchKey</Code><Message>Object not found</Message>"
                b"<RequestId>local-oss-test</RequestId></Error>",
                "application/xml",
            )
        else:
            self.reply(200, *self.server.objects[path])


class OSSAdapterTest(unittest.TestCase):
    """通过真实 OSS 客户端验证对象键、读写响应以及缺失对象异常的转换。"""
    @classmethod
    def setUpClass(cls):
        """隔离配置、导入缓存和网络，退出时由 ExitStack 统一还原补丁与临时资源。"""
        stack = ExitStack()
        cls.addClassCleanup(stack.close)
        tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix="inspection-oss-test-"))
        server = cls.server = stack.enter_context(LoopbackServer((HOST, 0), Handler))
        port = server.server_port
        env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "PATH") if key in os.environ}
        env.update(
            HOME=tmp,
            USERPROFILE=tmp,
            TEMP=tmp,
            TMP=tmp,
            NO_PROXY="*",
            PYTHON_DOTENV_DISABLED="1",
            INSPECT_MODE="local",
            INSPECT_DATA=tmp,
            INSPECT_STORAGE="oss",
            OSS_BUCKET=BUCKET,
            OSS_REGION="cn-hangzhou",
            OSS_ENDPOINT=f"http://{HOST}:{port}",
            OSS_PREFIX="/test-assets/",
            OSS_ACCESS_KEY_ID="local-" + secrets.token_hex(8),
            OSS_ACCESS_KEY_SECRET=secrets.token_hex(24),
        )
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        stack.enter_context(
            patch.object(
                sys,
                "path",
                [
                    str(ROOT / "backend"),
                    *sys.path,
                ],
            )
        )
        # Forbid outbound DNS and socket connections, even on SDK retries.
        resolve = socket.getaddrinfo
        connect = socket.socket.connect

        def only_local(host, service, *args, **kwargs):
            """只允许解析此次测试服务的主机与端口。"""
            if host != HOST or int(service) != port:
                raise AssertionError("Non-test destination blocked")
            return resolve(HOST, port, *args, **kwargs)

        def connect_local(sock, address):
            """在套接字层限制目的地址，即使遇到 SDK 重试也不访问外部服务。"""
            if address != (HOST, port):
                raise AssertionError("Non-test connection blocked")
            return connect(sock, address)

        stack.enter_context(patch.object(socket, "getaddrinfo", only_local))
        stack.enter_context(patch.object(socket.socket, "connect", connect_local))
        stack.enter_context(patch("dotenv.load_dotenv", return_value=False))
        import requests

        init_session = requests.Session.__init__

        def no_proxy(session, *args, **kwargs):
            """禁用系统代理，并将会话登记为测试完成时要释放的资源。"""
            init_session(session, *args, **kwargs)
            session.trust_env = False
            stack.callback(session.close)

        stack.enter_context(patch.object(requests.Session, "__init__", no_proxy))
        worker = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        worker.start()
        stack.callback(worker.join, 2)
        stack.callback(server.shutdown)
        # Avoid reusing an app singleton that might have real cloud configuration.
        stack.enter_context(patch.dict(sys.modules))
        for name in list(sys.modules):
            if name == "app" or name.startswith("app."):
                del sys.modules[name]
        from app.infrastructure import objects

        if objects.cfg.DATA != Path(tmp).resolve() or not isinstance(objects.store, objects.OSS):
            raise AssertionError("Isolated OSS adapter setup failed")
        cls.objects = objects

    def setUp(self):
        """每条用例开始时清空调用记录。"""
        self.server.calls.clear()
        self.server.objects.clear()

    def test_save_and_read(self):
        """校验存储路径包含工位及内容散列，回读二进制与输入完全相同。"""
        body = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4096
        digest = hashlib.sha256(body).hexdigest()
        key = self.objects.save("ST-03", body, "image/png")
        self.assertEqual(key, f"test-assets/ST-03/{digest[:2]}/{digest}.png")
        path = f"/{BUCKET}/{key}"
        self.assertEqual(self.server.objects[path], (body, "image/png"))
        self.assertEqual(self.objects.store.read(key), body)
        self.assertEqual(self.server.calls, [("PUT", path, True), ("GET", path, True)])

    def test_missing_key(self):
        """验证 OSS 对象不存在时，适配器抛出与本地文件一致的 FileNotFoundError。"""
        key = "test-assets/ST-03/missing.png"
        with self.assertRaises(FileNotFoundError):
            self.objects.store.read(key)
        self.assertEqual(self.server.calls, [("GET", f"/{BUCKET}/{key}", True)])

    def test_optional_cname(self):
        """只检查 SDK 配置，不连接域名。启用自定义域名时必须给出完整 HTTPS 地址。"""
        from unittest.mock import patch
        with patch.dict(os.environ, OSS_USE_CNAME="1", OSS_ENDPOINT=""):
            with self.assertRaises(RuntimeError):
                self.objects.OSS()
        sdk = self.objects.store.sdk
        with patch.dict(os.environ, OSS_USE_CNAME="1", OSS_ENDPOINT="https://media.example.com"):
            with patch.object(sdk, "Client") as make_client:
                self.objects.OSS()
                config = make_client.call_args.args[0]
                self.assertTrue(config.use_cname)
                self.assertEqual(config.endpoint, "https://media.example.com")


if __name__ == "__main__":
    unittest.main(verbosity=2)
