"""登录页、个人中心及同源账号 API。

从 Spring MVC 转过来时，可把本文件看作处理账号请求的 Controller。
main.py 调用 include_router 挂载路由。FastAPI 按装饰器匹配 HTTP 方法和路径，
把表单字段、JSON 请求体、Request 和 Response 传给相应函数。

这里有两种常用返回方式。页面请求使用 template 与 context 表达视图名和数据，
作用类似 ModelAndView，由独立的 web/gateway.py 选择构建好的页面或渲染模板。
账号 API 返回普通字典，FastAPI 将其序列化为 JSON，前端脚本按字段处理。
登录后的页面跳转直接返回 RedirectResponse。

账号校验、密码计算、数据库事务和服务端会话由 services/auth.py 处理。
本层决定输入来自哪个字段、失败时怎样提示，以及怎样把新会话写进 Cookie。
"""

from urllib.parse import urlsplit

from fastapi import APIRouter, Form, HTTPException, Request, Response
from fastapi.responses import RedirectResponse

from .. import settings as cfg
from ..services import auth


# 路由对象只收集此模块的处理函数。应用入口统一挂载，导入模块不会单独启动服务器。
router = APIRouter()


def _check_origin(request):
    """检查浏览器提供的来源线索，供登录、改密、退出和创建备份等操作复用。

    浏览器可能会自动携带已有 Cookie，需要防范其他站点诱导浏览器提交请求。
    通过 Web 网关时，网关先校验浏览器访问的公开域名。直接访问后端时，
    此函数也会检查实际收到的来源头。客户端可能不发送这些头，身份仍须单独核验。
    """
    # 保留老模板使用的表单和退出链接，拒绝跨站浏览器请求。
    if request.headers.get("sec-fetch-site", "none") not in ("none", "same-origin"):
        raise HTTPException(403, "请在当前站点操作")
    # Origin 一般只含协议、主机和端口。缺少它时，从可能包含路径的 Referer 提取来源。
    source = request.headers.get("origin") or request.headers.get("referer")
    if source:
        try:
            origin = urlsplit(source)
        except ValueError:
            raise HTTPException(403, "请求来源无效") from None
        # 云端 HTTPS 可能在反向代理终止，后端进程看到的内部连接可以是 HTTP。
        # netloc 包含显式端口，避免仅凭相同的主机名放行其他端口。
        scheme = "https" if cfg.CLOUD else request.url.scheme
        if origin.scheme != scheme or origin.netloc.lower() != request.url.netloc.lower():
            raise HTTPException(403, "请求来源与当前站点不一致")


def _cookie(response, sid):
    """把服务层签发的会话标识写入响应，或在 sid 为 None 时通知浏览器删除它。

    HttpOnly 限制页面脚本读取标识，SameSite=Lax 限制跨站请求携带 Cookie。
    云端再要求 Secure。服务端是否接受旧标识，仍由会话表中的记录决定。
    """
    options = dict(path="/", httponly=True, samesite="lax", secure=cfg.CLOUD)
    if sid is None:
        # 删除时使用与签发时相同的名称和路径，才能对应上浏览器中原来的 Cookie。
        response.delete_cookie(cfg.COOKIE, **options)
    else:
        response.set_cookie(cfg.COOKIE, sid, max_age=cfg.SESSION_TTL, **options)
    response.headers["Cache-Control"] = "no-store"


def _login_page(mode="login", msg=""):
    """组装登录或注册视图，仅传递模式、提示和注册开关，避免回显密码。"""
    return dict(
        template="login.html",
        context={
            "mode": mode,
            "msg": msg,
            "allow_register": cfg.ALLOW_REGISTER,
        },
    )


@router.get("/login")
def login_page(mode: str = "login"):
    """读取查询参数 mode，选择登录标签或注册标签。是否允许注册由服务层决定。"""
    return _login_page("register" if mode == "register" else "login")


@router.post("/login")
def login_form(
    request: Request,
    action: str = Form("login"),
    username: str = Form(""),
    password: str = Form(""),
    password2: str = Form(""),
):
    """处理页面提交的登录和注册表单。

    Form 对应 HTML 控件的 name。action 区分两个提交动作，只有注册需要确认密码。
    校验失败时保留用户所在的标签页。成功时让浏览器携带新 Cookie 访问首页。
    """
    _check_origin(request)
    if action not in ("login", "register"):
        return _login_page(msg="请选择登录或注册")
    if action == "register" and password2 != password:
        return _login_page(action, "两次输入的密码不一致")
    try:
        # 服务返回用户资料和新会话标识。首页会重新读取会话，这里用下划线忽略第一项。
        _, sid = auth.authenticate(request, username, password, register=action == "register")
    except HTTPException as exc:
        return _login_page(action, exc.detail)
    # 303 指示浏览器改用 GET 请求首页，刷新首页时不会再次提交刚才的表单。
    response = RedirectResponse("/", status_code=303)
    _cookie(response, sid)
    return response


@router.get("/logout")
@router.post("/logout")
def logout_page(request: Request):
    """兼容导航栏的 GET 退出链接和 POST 请求。撤销服务端记录后清理浏览器 Cookie。"""
    _check_origin(request)
    auth.logout(request)
    response = RedirectResponse("/login", status_code=303)
    _cookie(response, None)
    return response


def _profile(user, ok="", msg=""):
    """组装个人中心视图，分别提供成功提示、失败提示和页面显示条件。

    模板依据布尔值决定显示哪些入口。服务层会再次按当前角色筛选账号列表，
    并对实际提交的操作做权限校验。模板只收到管理密钥是否启用这一信息。
    """
    return dict(
        template="profile.html",
        context={
            "user": user,
            "demo": cfg.DEMO,
            "active": "profile",
            "is_admin": user["role"] == "admin",
            "accounts": auth.profile_accounts(user),
            "ok": ok,
            "msg": msg,
            "admin_key_enabled": bool(cfg.ADMIN_KEY),
            "initial_admin": user["username"] == cfg.INITIAL_USER,
        },
    )


@router.get("/profile")
def profile_page(request: Request):
    """从当前会话确定要查看的账号，请求中无需传入用户编号。"""
    return _profile(auth.user_for(request))


@router.post("/profile")
def profile_form(
    request: Request,
    response: Response,
    action: str = Form(""),
    old: str = Form(""),
    new: str = Form(""),
    key: str = Form(""),
):
    """处理改密、激活或撤销管理权限，成功后把轮换得到的新会话交给浏览器。

    response 由 FastAPI 注入。函数最终返回页面字典时，框架会保留写入该对象的
    Set-Cookie 响应头，Web 网关再把它转发给浏览器。
    """
    _check_origin(request)
    try:
        user, sid, message = auth.update_profile(request, action, old, new, key)
    except HTTPException as exc:
        # 失效会话交给 main.py 的异常处理器统一跳转登录。其他业务错误在个人中心显示。
        if exc.status_code == 401:
            raise
        return _profile(auth.user_for(request), msg=exc.detail)
    _cookie(response, sid)
    return _profile(user, ok=message)


def _json_login(request, response, payload, *, register=False):
    """复用账号服务处理 JSON 登录或注册，以 Cookie 传会话，以 JSON 返回公开资料。"""
    _check_origin(request)
    # JSON 客户端可省略确认密码。若发送了 password2，就必须与 password 一致。
    if register and "password2" in payload and payload["password2"] != payload.get("password"):
        raise HTTPException(400, "两次输入的密码不一致")
    user, sid = auth.authenticate(
        request, payload.get("username"), payload.get("password"), register=register
    )
    _cookie(response, sid)
    return {"ok": True, "user": user}


@router.post("/api/auth/login")
def login_api(request: Request, response: Response, payload: dict):
    """接收 JSON 对象中的 username 和 password，失败状态由全局 API 异常处理器返回。"""
    return _json_login(request, response, payload)


@router.post("/api/auth/register")
def register_api(request: Request, response: Response, payload: dict):
    """在服务允许注册时创建账号，成功后直接建立登录会话。工位由服务端分配。"""
    return _json_login(request, response, payload, register=True)


@router.get("/api/auth/me")
def me_api(request: Request, response: Response):
    """查询当前账号和工位。禁止缓存，避免切换账号后复用上一位用户的资料。"""
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True, "user": auth.user_for(request)}


@router.get("/api/auth/options")
def login_options(response: Response):
    """向尚未登录的静态登录页提供当前注册开关，页面无须为开关变化重新构建。"""
    response.headers["Cache-Control"] = "no-store"
    return {"allow_register": cfg.ALLOW_REGISTER, "dual": cfg.DUAL, "simulation": cfg.DEMO}


@router.post("/api/auth/logout")
def logout_api(request: Request, response: Response):
    """退出当前会话，返回 JSON 成功标记，由前端决定后续跳转。"""
    _check_origin(request)
    auth.logout(request)
    _cookie(response, None)
    return {"ok": True}
