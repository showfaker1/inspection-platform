"""管理页面的 HTTP 控制器。返回模板名与上下文，由独立 Web 进程生成页面。

页面表单和 JSON 接口共享底层零件数据。数据库查询位于 repositories/pages.py 和
repositories/inspections.py。此处还保留了工作面板分组、权限校验和表单错误回显。
"""

import math

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import ValidationError

from .. import settings as cfg
from ..models.contracts import Code, Result
from ..repositories import inspections, pages
from ..services.auth import user_for
from ..services.reports import storage_stats

router = APIRouter()


def view(template, u, **context):
    """组装 Web 网关使用的页面描述。每个模板都能获取当前用户、管理员标记、模拟状态和导航位置。
    这些标志控制界面显示，提交表单时仍要在服务端验证权限。
    """
    return dict(
        template=template + ".html",
        context=dict(
            user=u,
            is_admin=u["role"] == "admin",
            demo=cfg.DEMO,
            active="home" if template == "board" else template,
            **context,
        ),
    )


@router.get("/")
def home(request: Request):
    """先检查 Session 再允许进入大屏。实时统计等数据由浏览器另行请求 /api/data。"""
    return view("dual" if cfg.DUAL else "board", user_for(request))


@router.get("/dual")
def dual_board(request: Request):
    """两道人工质检流程与原版数据使用不同的 API 和表。"""
    return view("dual", user_for(request))


@router.get("/classic")
def classic_board(request: Request):
    """保留原版六面采集和单站判定入口。"""
    return view("board", user_for(request))


@router.get("/about")
def about(request: Request):
    """返回软件说明页，复用当前账号导航栏。"""
    return view("about", user_for(request))


@router.get("/upload")
def upload(request: Request):
    """打开上传页。真正的文件处理在 controllers/api.py 的 POST /api/upload。"""
    return view("upload", user_for(request))


@router.get("/database")
def database(
    request: Request, q: str = Query("", max_length=100), state: str = "", page: int = Query(1, ge=1)
):
    """处理搜索、状态过滤和分页。当前页记录与全量匹配数用于列表，存储概况按整个工位计算。"""
    u = user_for(request)
    page_size = 20
    rows, n, count = pages.database_page(u, q, state, page, page_size)
    return view(
        "database",
        u,
        rows=rows,
        total=n,
        # 即使筛选结果为零条，也保留第 1 页给模板显示空列表。
        pages=max(1, math.ceil(n / page_size)),
        page=page,
        q=q,
        state=state,
        users=count,
        stats=storage_stats(u["station"]),
    )


@router.get("/workbench")
def workbench(request: Request):
    """把最近的零件按照片数和判定状态分到三列。必须显式区分待判定 None 与不合格 0。"""
    u = user_for(request)
    rows = pages.workbench_parts(u["station"])
    return view(
        "workbench",
        u,
        todo=[p for p in rows if not p["pics"] and p["state"] is None],
        doing=[p for p in rows if p["pics"] and p["state"] is None],
        done=[p for p in rows if p["state"] is not None],
    )


@router.get("/line")
def line(request: Request):
    """组装已判定件数、近期零件、相机状态和 24 小时图表。无记录的小时补零，保证横轴完整。"""
    u = user_for(request)
    stat, recent, camera, counts = pages.line_summary(u["station"])
    return view(
        "line",
        u,
        stat=stat,
        recent=recent,
        cam={"running": camera},
        hours=[{"h": f"{i:02}", "n": counts.get(f"{i:02}", 0)} for i in range(24)],
    )


def form_context(u, pid=None, msg=""):
    """为新建或编辑页提供表单初值。编辑先核对工位与零件，新建只计算建议编号。"""
    station = u["station"]
    part = pages.find_part(station, pid) if pid else None
    if pid and not part:
        raise HTTPException(404, "找不到该零件")
    return view(
        "part_form",
        u,
        mode="edit" if pid else "new",
        part=part,
        next_pid=pid or pages.next_pid(station),
        msg=msg,
    )


@router.get("/part/new")
def new(request: Request):
    """打开新建页。只有后续表单提交才会创建记录。"""
    return form_context(user_for(request))


@router.get("/part/{pid}/edit")
def edit(request: Request, pid: Code):
    """打开本工位已有零件的编辑页，路径参数经 Code 格式校验。"""
    return form_context(user_for(request), pid)


def save_part(u, pid, name, state, test_data, defect_info, create):
    """复用设备判定的 Result 模型。新建时拒绝撞号，编辑时仅允许已有编号。
    成功用 303 引导浏览器发 GET，刷新页面不会重复提交表单。
    """
    # 多个用户可能同时看到相同候选编号。最终由数据库唯一约束和 create_only 决定谁创建成功。
    pid = pid or pages.next_pid(u["station"])
    if not create and not pages.part_exists(u["station"], pid):
        raise HTTPException(404, "找不到该零件")
    try:
        item = Result(
            station=u["station"],
            pid=pid,
            name=name,
            state=state,
            test_data=test_data,
            defect_info=defect_info,
        )
        inspections.set_result(item, create_only=create)
    except (ValidationError, HTTPException) as exc:
        return form_context(
            u, None if create else pid, getattr(exc, "detail", "请检查编号、检测结果和内容长度")
        )
    return RedirectResponse("/?pid=" + pid, 303)


@router.post("/part/new")
def make(
    request: Request,
    pid: str = Form(""),
    name: str = Form(""),
    state: int = Form(...),
    test_data: str = Form(""),
    defect_info: str = Form(""),
):
    """接收普通 HTML 表单。允许编号留空，由服务端分配候选编号。"""
    return save_part(user_for(request), pid, name, state, test_data, defect_info, True)


@router.post("/part/{pid}/edit")
def modify(
    request: Request,
    pid: Code,
    name: str = Form(""),
    state: int = Form(...),
    test_data: str = Form(""),
    defect_info: str = Form(""),
):
    """从 URL 取待编辑编号，以当前登录工位为范围更新检测信息。"""
    return save_part(user_for(request), pid, name, state, test_data, defect_info, False)


@router.get("/staff")
def people(request: Request):
    """展示当天登录过的账号和本工位手动排班。当天曾登录不等于此时仍在线。"""
    u = user_for(request)
    today, online, manual = pages.staff_today(u)
    return view("staff", u, today=today, online=online, manual=manual, msg="")


@router.post("/staff")
def roster(
    request: Request,
    action: str = Form(...),
    name: str = Form("", max_length=20),
    role: str = Form("", max_length=20),
    shift: str = Form("", max_length=20),
    id: int | None = Form(None),
):
    """管理员在当前工位维护当天班次。删除时同时按工位、日期、排班 id 筛选。"""
    u = user_for(request)
    # 权限从会话反查账号获得，不能由表单传入的 role 代替。role 表单字段只用于排班岗位。
    if u["role"] != "admin":
        raise HTTPException(403, "只有管理员可修改排班")
    if action == "add" and name.strip():
        pages.add_shift(u["station"], name.strip(), role, shift)
    elif action == "del" and id:
        pages.delete_shift(u["station"], id)
    else:
        raise HTTPException(422, "请填写姓名或选择排班")
    return RedirectResponse("/staff", 303)


@router.get("/agent")
def agent(request: Request):
    """展示工位和对接入口的手工摘要。完整路由以各模块的装饰器为准，页面不下发设备令牌。"""
    u = user_for(request)
    return view(
        "agent",
        u,
        enabled=True,
        admin=u["role"] == "admin",
        station=u["station"],
        endpoints=[
            ("GET", "/api/v1/parts", "查看本工位检测记录"),
            ("POST", "/api/v1/frames", "上传图片"),
            ("POST", "/api/v1/telemetry", "上传传感数据"),
            ("POST", "/api/v1/results", "提交检测结果"),
            ("POST", "/api/v1/models", "归档零件 GLB 模型"),
            ("GET", "/api/v1/events", "订阅工位事件"),
            ("GET", "/api/v1/telemetry", "查询历史读数"),
            ("GET", "/api/v1/cameras/live", "查询相机在线状态和最新预览地址"),
            ("GET", "/api/v1/cameras/history", "查询每台相机的分钟上传与归档统计"),
        ],
    )
