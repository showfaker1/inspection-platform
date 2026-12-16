"""当前登录工位的报告与备份。设备凭据不提供下载权限。

本模块相当于 Spring MVC 中负责报告和导出的 Controller。它读取登录会话，
检查请求者可操作的工位与角色，再把工位号传给 services/reports.py。

四个入口使用三类响应。报告接口把内存里的 PDF 字节直接写回。备份页面返回
视图名及数据，由 Web 网关渲染。创建成功后跳回列表，下载时通过 FileResponse
读取已经保存的 ZIP，避免控制器把整个压缩包读进内存。
"""

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response

from .auth import _check_origin
from .. import settings as cfg
from ..models.contracts import Code
from ..services.auth import user_for
from ..services import reports
from ..services.reports import storage_stats

router = APIRouter()
# 报告与备份可能含业务数据。提示浏览器不要缓存文件，并按声明的媒体类型处理内容。
_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


def _user(request, admin=False):
    """统一校验身份、可选的管理员权限，以及查询字符串中的工位提示。

    未登录由 user_for 抛出 401。登录后权限不足或出现其他工位号返回 403。
    即使管理员也只能在这里下载自己账号所绑定工位的数据。
    """
    user = user_for(request)
    if admin and user["role"] != "admin":
        raise HTTPException(403, "仅管理员可创建和下载备份")
    # 省略 station 就使用账号工位。显式提供不同工位时拒绝，避免静默切换数据来源。
    if request.query_params.get("station", user["station"]) != user["station"]:
        raise HTTPException(403, "禁止跨工位访问")
    return user


@router.get("/report/{pid}.pdf")
def report_pdf(request: Request, pid: Code):
    """下载本工位一个零件的报告，优先使用已上传的 PDF，缺少附件时由服务生成。

    pid 是路径参数，Code 在请求进入函数前约束编号格式。不同工位可以使用相同
    编号，所以查询时必须同时传入工位。普通登录用户也可下载本工位的单件报告。
    """
    user = _user(request)
    raw = reports.report(user["station"], pid)
    # Response 接收原始字节，不经过 JSON 编码。attachment 指定下载行为与建议文件名。
    return Response(
        raw,
        media_type="application/pdf",
        headers={
            **_HEADERS,
            "Content-Disposition": f'attachment; filename="inspection_{pid}.pdf"',
        },
    )


@router.get("/backups")
def backups(request: Request):
    """向登录用户展示本工位的备份清单和空间统计。创建与下载路由另行检查管理员权限。"""
    user = _user(request)
    # 将同一次目录扫描的结果传给统计函数，让列表、份数和最近备份时间相互对应。
    items = reports.list_backups(user["station"])
    return dict(
        template="backups.html",
        context={
            "user": user,
            "active": "backups",
            "is_admin": user["role"] == "admin",
            "demo": cfg.DEMO,
            "backups": items,
            "stats": storage_stats(user["station"], items),
        },
    )


@router.post("/backups/create")
def create(request: Request):
    """接受手动备份表单，执行来源检查和管理员校验，等待 ZIP 写完再跳回列表。"""
    _check_origin(request)
    reports.create_backup(_user(request, admin=True)["station"])
    # 采用 POST 后重定向到 GET 的流程，避免用户刷新列表时再次创建备份。
    return RedirectResponse("/backups", status_code=303)


@router.get("/backups/{name}.zip")
def download(request: Request, name: str):
    """下载已完成的本工位备份。路径参数 name 不含 .zip 后缀，文件路径由服务层核验。"""
    file = reports.download(_user(request, admin=True)["station"], name)
    return FileResponse(file, filename=file.name, media_type="application/zip", headers=dict(_HEADERS))
