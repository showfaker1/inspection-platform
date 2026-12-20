"""API 应用装配入口。Uvicorn 通过 backend.app.main:app 找到 FastAPI 实例。

这里集中管理启动和退出、路由注册、通用错误格式与健康检查。Web 网关独立提供 HTML。
从某条接口追代码时，先看 include_router 引入的四个模块，再按路径查找装饰器。
"""

from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from starlette.exceptions import HTTPException
from sqlalchemy import text
from .infrastructure.database import initialize, engine
from .infrastructure.objects import StorageError
from .services.auth import bootstrap
from .controllers import auth, api, pages, reports, dual
from . import settings as cfg


@asynccontextmanager
async def lifespan(app):
    """进程启动时先建缺少的表再初始化管理员，正常退出时释放连接池。
    yield 前的操作必须成功，应用才进入服务状态。建表不会自动把旧列迁移为新列。
    """
    initialize()
    bootstrap()
    yield
    engine.dispose()


# 本地可查看 /docs 和 OpenAPI 描述，云端配置关闭这两个路由。
app = FastAPI(
    title="流水线零件检测服务",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None if cfg.CLOUD else "/docs",
    redoc_url=None,
    openapi_url=None if cfg.CLOUD else "/openapi.json",
)
# auth 管账号，api 管设备与大屏数据，pages 管页面上下文，reports 管文件下载与备份。
for controller in (auth, api, pages, reports, dual):
    app.include_router(controller.router)


@app.exception_handler(StorageError)
async def storage_problem(request: Request, exc):
    """对象存储异常统一映射成 502，客户端只收到简短提示，避免返回底层 SDK 请求详情。"""
    return JSONResponse(
        dict(ok=False, error="对象存储请求失败，请检查网络、凭据和存储权限"), status_code=502
    )


@app.exception_handler(HTTPException)
async def error(request: Request, exc):
    """按调用方式处理 HTTP 异常。未登录访问页面会跳转，API 和相机请求保留 401 便于客户端处理。"""
    if exc.status_code == 401 and not request.url.path.startswith(("/api/", "/camera/", "/video_feed")):
        return RedirectResponse("/login", 303)
    return JSONResponse(dict(ok=False, error=str(exc.detail)), status_code=exc.status_code)


@app.exception_handler(RequestValidationError)
@app.exception_handler(ValidationError)
async def invalid(request: Request, exc):
    """把框架解析失败和函数内手动创建请求模型的校验错误整理成字段路径和原因，返回 422。"""
    # loc 可能包含 body、字段名、数组下标，例如 body.boxes.0.x，便于前端定位错误。
    issues = [
        {"field": ".".join(map(str, issue["loc"])), "reason": issue["msg"]} for issue in exc.errors()
    ]
    return JSONResponse(dict(ok=False, error="输入格式错误", issues=issues), status_code=422)


@app.get("/health")
def health():
    """验证当前数据库可以执行查询，同时告知数据库类型、文件存储配置和模式。这里没有实际读写 OSS。"""
    with engine.connect() as db:
        db.execute(text("SELECT 1"))
    return {"ok": True, "database": engine.dialect.name, "storage": cfg.STORAGE, "mode": cfg.MODE}
