"""原有 Jinja 页面和同源 API 网关。启动命令为 python -m web.gateway。

浏览器只访问 Web 站点。网关直接提供静态资源，将业务请求转交给独立的 API 服务。
后端核对会话、工位和权限，返回页面所需的模板名和数据，或直接返回 JSON、文件和流。
收到页面数据时，网关按请求选择预构建 HTML 或现场渲染 Jinja 模板。

例如，相机客户端将 JPEG 上传给后端，后端通知订阅该工位的看板。浏览器通过网关
重新读取 /api/data，再根据返回的图片地址获取预览。网关无需打开相机或读取数据库。
"""

from contextlib import asynccontextmanager
from http.cookiejar import CookieJar
import os
from pathlib import Path
import re
from tempfile import SpooledTemporaryFile
from urllib.parse import quote, unquote, urlsplit

import anyio
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse, Response, FileResponse
from fastapi.staticfiles import StaticFiles
import httpx
from jinja2 import Environment, FileSystemLoader, TemplateError, select_autoescape
from starlette.datastructures import Headers, UploadFile
from starlette.requests import ClientDisconnect

ROOT = Path(__file__).resolve().parent
# 以下静态入口不嵌入账号或工件数据。仍须由后端核对会话后才能提供页面。
BUILT = {"login.html": ROOT / "dist/login.html", "board.html": ROOT / "dist/index.html",
         "dual.html": ROOT / "dist/dual.html"}
# 限制整个 HTTP 请求体，包含 multipart 各字段及边界。单个文件的限制另由后端检查。
MAX_BODY = 64 * 1024 * 1024
# TEMPLATES 限制可加载的模板名。PAGES 限定哪些请求可能返回需要渲染的页面数据。
# 两者分开检查，避免把普通 API 返回的 JSON 误当成模板指令。
TEMPLATES = frozenset(
    f"{name}.html"
    for name in (
        "about",
        "agent",
        "backups",
        "board",
        "database",
        "dual",
        "line",
        "login",
        "nav",
        "part_form",
        "profile",
        "staff",
        "upload",
        "workbench",
    )
)
PAGES = {
    "/",
    "/classic",
    "/dual",
    "/login",
    "/workbench",
    "/database",
    "/line",
    "/staff",
    "/profile",
    "/part/new",
    "/upload",
    "/agent",
    "/backups",
    "/about",
    "/logout",
}
VIEWS = Environment(loader=FileSystemLoader(ROOT / "templates"), autoescape=select_autoescape(("html",)))


def origin(value, *, allow_path=False):
    """提取可比较的 HTTP 来源，统一省略默认端口并保留 IPv6 地址所需的方括号。

    配置服务地址时只接受协议、主机和可选端口。核对来源页或重定向地址时，
    允许输入带路径的 URL，但只返回用于比较的来源部分。
    """
    parsed = urlsplit(value)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or any(c in value for c in ("\\", "\r", "\n", "\t", " "))
        or not allow_path
        and (parsed.path not in ("", "/") or parsed.query or parsed.fragment)
    ):
        raise ValueError("无效的 HTTP 服务地址")
    host = parsed.hostname
    if ":" in host:
        host = f"[{host}]"
    port = parsed.port
    suffix = f":{port}" if port is not None and port != (443 if parsed.scheme == "https" else 80) else ""
    return f"{parsed.scheme}://{host}{suffix}"


# API 是网关连接后端的固定地址。PUBLIC 是用户在浏览器中访问的地址。
# 例如由外层代理终止 HTTPS 时，PUBLIC 可为 HTTPS，而网关仍通过内网 HTTP 联系后端。
API = origin(os.getenv("INSPECT_API_ORIGIN") or "http://127.0.0.1:8765")
PUBLIC = origin(os.environ["INSPECT_PUBLIC_ORIGIN"]) if os.getenv("INSPECT_PUBLIC_ORIGIN") else None
API_URL = httpx.URL(API)


class NoStoredCookies(CookieJar):
    """连接池供所有访客复用，不在连接池中保存登录状态。"""

    def set_cookie(self, cookie, *args, **kwargs):
        """忽略连接池试图保存的 Cookie。浏览器的 Set-Cookie 响应头由网关单独转发。"""
        # 各用户的 Cookie 只随其本次请求和响应转发，避免共享客户端记住某个访客的会话。
        pass


@asynccontextmanager
async def lifespan(app):
    """网关启动时建立异步连接池，关闭时统一释放池内连接。"""
    # 登录后跳转需交给当前浏览器处理。SSE 事件和相机帧可能长时间没有更新，
    # 因此此处不设逐次读取超时，普通页面获取响应头和读取数据时另设时限。
    async with httpx.AsyncClient(
        trust_env=False,
        follow_redirects=False,
        cookies=NoStoredCookies(),
        timeout=httpx.Timeout(30, connect=5, read=None),
    ) as client:
        app.state.api = client
        yield


def problem(status, message):
    """以统一的 JSON 格式报告网关自身遇到的错误，供前端读取 error 字段。"""
    return JSONResponse({"ok": False, "error": message}, status_code=status)


class SameOrigin:
    """默认只接受本机 Host。云端使用显式配置的外部域名及协议。"""

    def __init__(self, app):
        """保存下游 ASGI 应用，校验通过后才把当前请求交给它。"""
        self.app = app

    async def __call__(self, scope, receive, send):
        """在请求进入路由前检查浏览器来源，并把确认过的站点地址传给重定向处理。"""
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        try:
            # 解包要求恰好一个 Host。未配置公开站点时，只允许本机回环地址或 localhost。
            (host,) = headers.getlist("host")
            scheme = urlsplit(PUBLIC).scheme if PUBLIC else scope["scheme"]
            base = origin(f"{scheme}://{host}")
            if PUBLIC:
                if base != PUBLIC:
                    raise ValueError
            elif urlsplit(base).hostname not in {"127.0.0.1", "localhost", "::1"}:
                raise ValueError
            # 浏览器可能省略部分来源头。逐一检查已提供的字段，业务权限仍由后端验证。
            if headers.get("sec-fetch-site", "none") not in ("same-origin", "none"):
                raise ValueError
            for name in ("origin", "referer"):
                for value in headers.getlist(name):
                    if origin(value, allow_path=(name == "referer")) != base:
                        raise ValueError
        except ValueError:
            # 从聊天或扩展打开时浏览器可能带跨站来源。仍拒绝原请求，只提供一次
            # 本站导航的入口；不转发请求、不读会话、不在此页提供任何表单或业务数据。
            if (scope["method"] == "GET" and scope["path"] in ("/", "/login")
                    and headers.get("sec-fetch-dest") == "document"
                    and headers.get("sec-fetch-site") in ("cross-site", "same-site")
                    and not PUBLIC and headers.get("host", "").split(":")[0] in ("127.0.0.1", "localhost")):
                return await HTMLResponse(
                    '<!doctype html><html lang="zh"><meta charset="utf-8"><title>打开本机看板</title>'
                    '<body style="background:#0a1628;color:#cceaff;font:16px sans-serif;padding:12vh 8vw">'
                    '<h2>零件检测平台</h2><p>此链接来自站外。请从本机入口进入看板。</p>'
                    '<a style="color:#67ebda" href="/login">进入本机登录页</a></body></html>',
                    status_code=403, headers={"Cache-Control":"no-store", "X-Frame-Options":"DENY"}
                )(scope, receive, send)
            return await problem(403, "请求来源不允许")(scope, receive, send)
        scope["public_origin"] = base
        return await self.app(scope, receive, send)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(SameOrigin)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


@app.get("/favicon.ico")
async def icon():
    """告诉浏览器本站没有独立图标，避免将图标请求转给业务 API。"""
    return Response(status_code=204)


# 只转发业务需要的头。Cookie 和 Authorization 分别承载网页会话与设备令牌。
# Last-Event-ID 允许后端在 SSE 重连时从之前的事件位置继续查询。
REQUEST_HEADERS = {
    b"accept",
    b"accept-language",
    b"authorization",
    b"content-type",
    b"cookie",
    b"if-modified-since",
    b"if-none-match",
    b"if-range",
    b"range",
    b"last-event-id",
    b"x-csrf-token",
    b"x-requested-with",
    b"x-station",
    b"cache-control",
}
RESPONSE_HEADERS = {
    b"set-cookie",
    b"cache-control",
    b"expires",
    b"pragma",
    b"vary",
    b"content-type",
    b"content-length",
    b"content-encoding",
    b"content-disposition",
    b"content-range",
    b"accept-ranges",
    b"etag",
    b"last-modified",
    b"retry-after",
    b"www-authenticate",
    b"allow",
    b"x-accel-buffering",
    b"x-request-id",
}


def local_redirect(value, public):
    """上游的本站绝对地址改为站内路径，拒绝第三方地址和伪装成路径的网络地址。"""
    if value.startswith("//") or value != value.strip():
        raise ValueError
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc:
        if origin(value, allow_path=True) not in {API, public}:
            raise ValueError
    path = parsed.path or "/"
    if (
        not path.startswith("/")
        or unquote(path).startswith("//")
        or "\\" in unquote(path)
        or any(ord(c) < 32 for c in value)
    ):
        raise ValueError
    return parsed._replace(scheme="", netloc="", path=path).geturl()


def copy_headers(upstream, response, redirect=None, rendered=False):
    """转发允许的响应头，保留多条 Set-Cookie 和已通过检查的站内跳转地址。

    rendered 表示响应正文由网关生成。上游 JSON 的长度和类型不再适用，
    由本地 HTML 或文件响应自行计算，仍要保留会话更新及缓存策略。
    """
    for key, value in upstream.headers.raw:
        key = key.lower()
        if key in RESPONSE_HEADERS and (
            not rendered or key in {b"set-cookie", b"cache-control", b"vary"}
        ):
            response.raw_headers.append((key, value))
    if redirect is not None:
        response.headers["location"] = redirect
    if rendered:
        response.headers.setdefault("cache-control", "private, no-store")
    response.headers["x-content-type-options"] = "nosniff"
    response.headers["referrer-policy"] = "same-origin"
    response.headers["x-frame-options"] = "SAMEORIGIN"
    return response


class ProxyStream(StreamingResponse):
    """保留原始媒体字节及下载头。浏览器断开后即使 SSE 暂时无事件也关闭上游。"""

    def __init__(self, upstream):
        """根据上游响应是否已被消费，选择缓存读取或流式透传。"""
        # 已读完的响应从缓存中取字节，仍在传输的响应则随到随发。
        # MJPEG 和 SSE 可能一直没有结束标志，不能等整个响应下载完才交给浏览器。
        self.upstream = upstream
        body = upstream.aiter_bytes() if upstream.is_stream_consumed else upstream.aiter_raw()
        super().__init__(body, status_code=upstream.status_code)

    async def __call__(self, scope, receive, send):
        """同时转发上游数据并监听下游断开，任一侧结束时取消另一侧的等待。"""
        try:
            async with anyio.create_task_group() as group:

                async def watch():
                    """监听浏览器断开，取消同组转发任务，避免遗留长连接。"""
                    await self.listen_for_disconnect(receive)
                    group.cancel_scope.cancel()

                group.start_soon(watch)
                try:
                    await self.stream_response(send)
                except (httpx.HTTPError, OSError):
                    # 已发出响应头，中途断流时不能追加 JSON 或 HTML。
                    pass
                finally:
                    group.cancel_scope.cancel()
        finally:
            # 即使外层任务已被取消，也要完成关闭操作，将连接归还给客户端连接池。
            with anyio.CancelScope(shield=True):
                await self.upstream.aclose()


async def chunks(upload):
    """每次从已校验的临时请求体读取 256 KiB，避免在转发时再复制完整上传文件。"""
    while data := await upload.read(256 * 1024):
        yield data


@app.api_route("/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
async def gateway(request: Request, path: str):
    """转发页面、表单及 API 请求，并按响应类型决定渲染页面还是直接传输。

    请求链路分三步。先确定固定后端上的目标路径，再检查并转交请求体，
    最后处理后端返回值。页面内容在这里读取，文件和长连接交给 ProxyStream。
    """
    # 使用原始编码的路径和查询串，保留中文搜索词、零件编号等参数的 URL 编码。
    raw_path = request.scope.get("raw_path") or quote(request.url.path).encode("ascii")
    if not raw_path.startswith(b"/") or raw_path.startswith(b"//") or b"\\" in raw_path:
        return problem(400, "无效请求路径")
    try:
        declared = int(request.headers.get("content-length", "0"))
        if declared < 0:
            raise ValueError
        if declared > MAX_BODY:
            return problem(413, "请求体上限为 64 MiB")
        query = request.scope.get("query_string", b"")
        target = API_URL.copy_with(raw_path=raw_path + (b"?" + query if query else b""))
    except (ValueError, httpx.InvalidURL):
        return problem(400, "无效请求")

    # 完整保留 multipart 边界与表单编码。分块请求也按实际字节限流，大文件暂存于磁盘。
    upload = UploadFile(file=SpooledTemporaryFile(max_size=1024 * 1024), size=0)
    try:
        size = 0
        async for data in request.stream():
            # 分块上传可以没有 Content-Length，累计收到的字节数才是实际大小。
            size += len(data)
            if size > MAX_BODY:
                return problem(413, "请求体上限为 64 MiB")
            await upload.write(data)
        await upload.seek(0)
        # 从头转发已验证的原始内容。由网关重算长度，请求上游直接返回未压缩数据。
        headers = [(k, v) for k, v in request.headers.raw if k.lower() in REQUEST_HEADERS]
        headers.append((b"accept-encoding", b"identity"))
        if size or request.method in {"POST", "PUT", "PATCH"}:
            headers.append((b"content-length", str(size).encode("ascii")))
        # 独立构建请求，Host 由固定的 API 地址决定，忽略客户端伪造的转发头。
        outbound = httpx.Request(
            request.method, target, headers=headers, content=chunks(upload) if size else b""
        )
        # stream=True 使等待在收到响应头时结束。后续视频和事件传输不受这 60 秒限制。
        with anyio.fail_after(60):
            upstream = await request.app.state.api.send(outbound, stream=True)
    except ClientDisconnect:
        return problem(400, "请求已中断")
    except (TimeoutError, httpx.TimeoutException):
        return problem(504, "后端响应超时")
    except httpx.HTTPError:
        return problem(502, "后端连接失败")
    finally:
        await upload.close()

    # 编辑页含动态零件编号，单独匹配。普通 JSON、文件、事件和重定向保持原响应类型。
    page = "/" + path in PAGES or re.fullmatch(r"part/[^/]+/edit", path)
    stream = False
    try:
        location = upstream.headers.get("location")
        redirect = local_redirect(location, request.scope["public_origin"]) if location else None
        if page and request.method in {"GET", "POST"} and not upstream.is_redirect:
            if upstream.headers.get("content-type", "").lower().startswith("application/json"):
                with anyio.fail_after(30):
                    await upstream.aread()
                data = upstream.json()
                if isinstance(data, dict) and "template" in data:
                    name, context = data["template"], data.get("context", {})
                    if (
                        not isinstance(name, str)
                        or name not in TEMPLATES
                        or not isinstance(context, dict)
                    ):
                        return problem(502, "后端页面数据无效")
                    # 后端已完成请求检查，只有成功的 GET 才可复用预构建页面。
                    # POST 返回的校验提示等动态信息仍需用本次 context 渲染。
                    if (
                        request.method == "GET"
                        and upstream.status_code == 200
                        and name in BUILT
                        and BUILT[name].is_file()
                    ):
                        return copy_headers(upstream, FileResponse(BUILT[name]), rendered=True)
                    html = VIEWS.get_template(name).render(context)
                    return copy_headers(
                        upstream, HTMLResponse(html, status_code=upstream.status_code), rendered=True
                    )
                if upstream.is_error:
                    return copy_headers(
                        upstream, JSONResponse(data, status_code=upstream.status_code), rendered=True
                    )
                return problem(502, "后端缺少页面模板")
        response = copy_headers(upstream, ProxyStream(upstream), redirect)
        stream = True
        return response
    except (ValueError, TemplateError, TypeError, httpx.HTTPError, TimeoutError):
        return problem(502, "后端响应无效")
    finally:
        # 流式响应返回后才开始向浏览器写入，由 ProxyStream 在传输结束时关闭上游。
        # 其余分支（含校验失败和模板错误）在这里释放上游连接。
        if not stream:
            await upstream.aclose()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8080)
