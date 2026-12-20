"""可选的车间局域网接收入口。仅由 run.py --receiver 在用户指定的地址启动。

此进程复用网关的连接池、体积限制和上游响应处理，只允许显式列出的设备接口。
看板、登录、归档下载和设备读取接口只在接收电脑的本机服务上提供。
此入口采用 HTTP，仅用于可信且隔离的网络。端口绑定和源地址检查不能提供加密。
"""

from ipaddress import IPv4Address, IPv4Network
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from .gateway import app as gateway

# 显式列出允许访问的路径。后台以后增加的新功能不会随之开放给局域网。
UPLOADS = frozenset(
    {
        "/api/v1/frames",
        "/api/v1/telemetry",
        "/api/v1/results",
        "/api/v1/models",
        "/api/v2/device/preview",
        "/api/v2/device/claim",
        "/api/v2/device/complete",
    }
)
PRIVATE = tuple(
    IPv4Network(network)
    for network in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "127.0.0.0/8",
    )
)


async def app(scope, receive, send):
    """先筛来源与原始路径，再转交固定的本机 API。工位令牌最终由 controllers.api.authorize 核对。"""
    if scope["type"] != "http":
        # Uvicorn 的 lifespan 启停事件必须到达下游，以便正确创建和关闭 HTTP 连接池。
        return await gateway(scope, receive, send)
    try:
        source = IPv4Address((scope.get("client") or ("",))[0])
    except ValueError:
        source = None
    path = scope["path"]
    method = scope["method"]
    headers = Headers(scope=scope)
    if not source or not any(source in network for network in PRIVATE):
        response = JSONResponse({"ok": False, "error": "仅允许本机及私有局域网来源"}, 403)
    elif scope.get("query_string") or scope.get("raw_path") != path.encode("utf-8"):
        response = JSONResponse({"ok": False, "error": "接收端仅支持指定的直连路径"}, 400)
    elif method == "GET" and path == "/health":
        # 仅用于排查两台电脑之间的连通性，避免在局域网返回数据库和账号配置。
        response = JSONResponse({"ok": True, "service": "inspection-receiver"})
    elif method != "POST" or path not in UPLOADS:
        response = JSONResponse({"ok": False, "error": "此端口仅用于设备上传"}, 404)
    elif len(headers.getlist("authorization")) != 1 or not headers["authorization"].startswith("Bearer "):
        response = JSONResponse({"ok": False, "error": "需要工位设备令牌"}, 401)
    else:
        # 不携带浏览器 Cookie。网关会继续核对 Host 和浏览器来源，API 还需验证令牌与工位。
        clean = [(k, v) for k, v in scope["headers"] if k.lower() != b"cookie"]
        return await gateway(dict(scope, headers=clean), receive, send)
    return await response(scope, receive, send)
