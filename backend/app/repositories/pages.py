"""为网页控制器提供查询与排班写入，职责类似 Java MVC 中的 Repository。

controllers.pages 负责识别登录用户、校验操作权限并组装视图参数。本模块根据
会话给出的工位和角色查询数据库，返回行数据和统计值。零件列表的过滤与素材关联
统一交给 inspections.list_parts，便于数据库页面、工作台和产线页共用同一套规则。
"""

from sqlalchemy import delete, func, select

from ..infrastructure.database import engine
from ..models.tables import accounts, parts, staff
from . import inspections


def database_page(user, query, state, page, page_size):
    """返回当前页零件、满足筛选条件的总数，以及该用户可见的账号数量。"""
    with engine.connect() as db:
        # 页面编号从 1 开始。以每页 20 条为例，第 3 页需要跳过前 40 条。
        rows, total = inspections.list_parts(
            db,
            user["station"],
            limit=page_size,
            offset=page_size * (page - 1),
            query=query,
            state=state,
            descending=True,
        )
        # 管理员可以看到账号总数，零件查询仍然只覆盖会话所属工位。
        users = db.scalar(select(func.count()).select_from(accounts)) if user["role"] == "admin" else 1
    return rows, total, users


def workbench_parts(station):
    """取本站最近创建的至多 500 件零件，交给工作台按图片数量和判定状态分组。"""
    with engine.connect() as db:
        rows, _ = inspections.list_parts(db, station, limit=500, descending=True)
    return rows


def line_summary(station):
    """汇总当前工位的合格率、最近零件、相机在线标志和今日逐小时计数。"""
    # create_time 采用北京时间字符串。SQL 的 substr 从 1 开始，第 12、13 位就是小时。
    hour = func.substr(parts.c.create_time, 12, 2)
    # 只统计已有判定的零件，按建档小时归组。没有记录的小时由控制器补零。
    hourly = (
        select(hour, func.count())
        .where(
            parts.c.station == station,
            parts.c.create_time.startswith(inspections.day()),
            parts.c.state.is_not(None),
        )
        .group_by(hour)
    )
    with engine.connect() as db:
        stat = inspections.stats(db, station)
        # 最近 20 条可包含以前创建的零件。只要一路相机近期有画面，页面就显示在线。
        recent, _ = inspections.list_parts(db, station, limit=20, descending=True)
        camera = any(c["online"] for c in inspections.camera_meta(db, station))
        counts = dict(db.execute(hourly).all())
    return stat, recent, camera, counts


def next_pid(station):
    """为新建表单建议一个可用的零件编号，返回字符串以兼容字母数字混合的编号。"""
    with engine.connect() as db:
        # id 是表的内部主键，pid 是工位内的业务编号。内部主键可能跳号，因此只用来给出起点。
        latest = db.scalar(select(func.max(parts.c.id)).where(parts.c.station == station)) or 0
        candidate = 1001 + latest
        # 检查只能反映查询当时的情况。两个用户可能拿到同一建议值，提交时由唯一约束裁决。
        while db.scalar(
            select(parts.c.id).where(parts.c.station == station, parts.c.pid == str(candidate))
        ):
            candidate += 1
    return str(candidate)


def find_part(station, pid):
    """为编辑页查询一件零件及关联素材。找不到时返回 None，由控制器决定如何响应。"""
    with engine.connect() as db:
        rows, _ = inspections.list_parts(db, station, pid=pid, limit=1)
    return rows[0] if rows else None


def part_exists(station, pid):
    """只查本站是否已有该编号，供编辑前检查。此查询不会为后续修改锁定记录。"""
    with engine.connect() as db:
        return bool(db.scalar(select(parts.c.id).where(parts.c.station == station, parts.c.pid == pid)))


def staff_today(user):
    """返回北京时间的今天、今日有登录记录的账号和本工位的手工排班。"""
    today = inspections.day()
    # last_login 表示最后登录时间。即使账号已经退出，今天登录过也仍会出现在这个列表中。
    logins = select(accounts.c.username, accounts.c.station, accounts.c.last_login).where(
        accounts.c.last_login.startswith(today)
    )
    if user["role"] != "admin":
        logins = logins.where(accounts.c.id == user["id"])
    # 管理员可查看所有账号的今日登录情况。手工排班对所有角色都按当前工位和日期过滤。
    shifts = (
        select(staff).where(staff.c.station == user["station"], staff.c.day == today).order_by(staff.c.id)
    )
    with engine.connect() as db:
        online = [dict(row) for row in db.execute(logins).mappings()]
        manual = [dict(row) for row in db.execute(shifts).mappings()]
    return today, online, manual


def add_shift(station, name, role, shift):
    """追加今天的一条排班。控制器先验证管理员身份，参数 role 表示员工岗位。"""
    # 排班表没有姓名唯一约束，重复提交会新增记录。正常离开 begin 代码块后提交事务。
    with engine.begin() as db:
        db.execute(
            staff.insert().values(
                station=station, name=name, role=role, shift=shift, day=inspections.day()
            )
        )


def delete_shift(station, shift_id):
    """按工位、主键和当天日期共同限定删除范围，保留其他工位及历史排班。"""
    with engine.begin() as db:
        # 三个条件在同一条 DELETE 中检查。没有匹配记录时影响行数为零，函数不另抛异常。
        db.execute(
            delete(staff).where(
                staff.c.station == station, staff.c.id == shift_id, staff.c.day == inspections.day()
            )
        )
