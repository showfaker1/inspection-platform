"""账号及服务端会话。数据库中只保存会话摘要，工位由账号决定。

本模块承担 Java 项目中账号 Service 常见的职责，也直接使用 SQLAlchemy Core
访问账号表和会话表。把改密、撤销旧会话和签发新会话放进同一事务，可以让这些
操作一起提交或一起回滚。engine.begin() 所包围的代码可与声明式事务对照阅读。

建议从 authenticate 开始跟踪一次登录。它校验账号后调用 _issue，把随机标识
交给控制器写入 Cookie。下一次请求由 user_for 读取这个 Cookie，关联会话表与
账号表，取回当前的角色和工位。logout 只撤销本次登录，update_profile 在改密
或变更权限时撤销该账号的所有旧会话。

这里传递 Request 并抛出 HTTPException，因此服务仍依赖 FastAPI 的请求和异常类型。
相机、传感器使用的设备令牌有独立的鉴权入口，不参与这里的浏览器登录。
"""

import hashlib
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from threading import BoundedSemaphore

import sqlalchemy as sa
from fastapi import HTTPException, Request

from .. import settings as cfg
from ..infrastructure.database import engine, insert
from ..models.tables import accounts, parts, sessions


_BEIJING = timezone(timedelta(hours=8))
# 相当于查询用户 DTO 所需的列清单。明列可返回字段，避免把 password_hash 带入视图和 JSON。
_PUBLIC = (
    accounts.c.id,
    accounts.c.username,
    accounts.c.station,
    accounts.c.role,
    accounts.c.last_login,
    accounts.c.created_at,
)
_USER_NAME = re.compile(r"[A-Za-z0-9_\-\u3400-\u9fff]{2,20}")
# 每个 Python 进程同时最多执行两次密码计算。多进程部署时，各进程分别计算这个上限。
_HASH_SLOTS = BoundedSemaphore(2)  # 每次 scrypt 计算约需 32 MiB 内存
# 版本串记录下方的 n、r、p 参数。调整算法时需要同时设计旧记录的校验与迁移方式。
_HASH_VERSION = "scrypt:32768:8:3"


def _now():
    """生成北京时区的建号、登录时间文本。会话到期比较另用 Unix 时间戳。"""
    return datetime.now(_BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def _encode(password, salt):
    """使用给定盐值计算 scrypt 摘要，将算法参数、盐和摘要编码为一条可存入数据库的记录。

    n、r、p 控制计算开销，dklen 指定派生结果为 32 字节，maxmem 限制单次计算的内存预算。
    盐值需要和摘要一起保存，便于下次登录时用同一盐值重新计算。
    """
    # 进入 with 时取得一个计算名额，正常返回或抛出异常时都会归还名额。
    with _HASH_SLOTS:
        digest = hashlib.scrypt(
            password.encode("utf-8"), salt=salt, n=32768, r=8, p=3, dklen=32, maxmem=64 * 1024 * 1024
        )
    return f"{_HASH_VERSION}:{salt.hex()}:{digest.hex()}"


def _new_hash(password):
    """校验普通注册或改密时的新密码。每次生成 16 字节随机盐，让相同密码产生不同记录。"""
    if not isinstance(password, str) or not 6 <= len(password) <= 64:
        raise HTTPException(400, "密码长度应为 6 至 64 位")
    return _encode(password, secrets.token_bytes(16))


def _matches(password, encoded):
    """使用存储的参数版本与盐验证输入。账号不存在、版本不匹配或记录格式错误均返回 False。"""
    # 不存在的账号也执行一次相同成本的计算。
    if not encoded:
        _encode(password, bytes(16))
        return False
    try:
        # 版本串内部也有冒号。从右边只拆两次，依次分出版本串、十六进制盐和摘要。
        version, salt, _ = encoded.rsplit(":", 2)
        return (
            version == _HASH_VERSION
            and len(salt) == 32
            # 还原 16 字节盐后重新计算，使用专用比较函数减少逐字符提前返回造成的时间差。
            and secrets.compare_digest(_encode(password, bytes.fromhex(salt)), encoded)
        )
    except (ValueError, TypeError):
        return False


def bootstrap():
    """在建表后调用。多进程并发启动或重启均不覆盖已经修改的密码。

    main.py 在应用启动阶段先建表，再调用本函数。初始账号和密码来自 settings.py。
    只有查不到该账号时才尝试创建，已有账号只核对角色和工位。若配置指向普通用户
    或其他工位，直接报告配置冲突，避免把原有账号提升为管理员或改绑工位。
    """
    if cfg.SESSION_TTL <= 0:
        raise RuntimeError("INSPECT_SESSION_SECONDS 必须大于 0")
    if not cfg.INITIAL_USER.strip() or len(cfg.INITIAL_USER) > 40:
        raise RuntimeError("INSPECT_ADMIN 未设置或过长")
    with engine.begin() as conn:
        # select 构造查询，execute 才发送到数据库。mappings() 让结果可以按列名读取。
        find = sa.select(*_PUBLIC).where(accounts.c.username == cfg.INITIAL_USER)
        user = conn.execute(find).mappings().first()
        if user is None:
            # 两个进程可能都读到空结果。由用户名、工位的唯一约束裁决谁插入成功。
            # on_conflict_do_nothing 保留已存在的行，随后重新查询并校验数据库最终状态。
            conn.execute(
                insert(accounts)
                .values(
                    username=cfg.INITIAL_USER,
                    station=cfg.STATION,
                    role="admin",
                    password_hash=_encode(cfg.INITIAL_PASS, secrets.token_bytes(16)),
                    created_at=_now(),
                )
                .on_conflict_do_nothing()
            )
            user = conn.execute(find).mappings().first()
        if not user or user["role"] != "admin" or user["station"] != cfg.STATION:
            raise RuntimeError("初始管理员配置与数据库中的账号或工位冲突")
        conn.execute(sessions.delete().where(sessions.c.expires <= time.time()))


def _digest(token):
    """将随机会话标识的 SHA-256 摘要表示成 64 个十六进制字符，作为会话表的查询键。"""
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _current(request):
    """先检查 Cookie 格式，再返回查库用的摘要。格式合法还需要通过会话有效期检查。"""
    sid = request.cookies.get(cfg.COOKIE, "")
    # _issue 用 32 个随机字节生成 URL 安全文本，去掉 Base64 填充后恰好是 43 个字符。
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", sid):
        return None
    return _digest(sid)


def _require_session(conn, request, *, lock=False):
    """在调用方提供的连接中校验会话，并查询该账号此刻的角色、工位等公开信息。

    lock 用于修改账号的事务。PostgreSQL 会对选中行加更新锁，SQLite 不提供同样的
    行级锁语义。写入时仍需检查会话状态和更新行数。
    """
    digest = _current(request)
    if not digest:
        raise HTTPException(401, "请先登录")
    # accounts.join(sessions) 依据 sessions.user_id 外键自动生成关联条件。
    # 有效期直接写入查询条件，过期行即使暂未清理，也无法通过此处的校验。
    stmt = (
        sa.select(*_PUBLIC)
        .select_from(accounts.join(sessions))
        .where(sessions.c.digest == digest, sessions.c.expires > time.time())
    )
    if lock:
        stmt = stmt.with_for_update()
    row = conn.execute(stmt).mappings().first()
    if row is None:
        raise HTTPException(401, "会话已过期，请重新登录")
    return dict(row)


def user_for(request: Request) -> dict:
    """只返回页面和 API 可见的字段，不信任客户端传入的身份或工位。

    这是其他控制器获取登录身份的常用入口。失败时抛出 401，页面跳转和 API 的
    JSON 错误由 main.py 统一处理。读取一次会话不会延长有效期。
    """
    with engine.connect() as conn:
        return _require_session(conn, request)


def _issue(conn, user_id, request, *, revoke_all=False):
    """在当前事务内轮换会话，返回仅供控制器写入 Cookie 的新标识。

    一般登录时替换当前浏览器提交的旧标识，保留其他设备的会话。改密和变更角色时
    使用 revoke_all，令该账号之前签发的会话全部失效。两种情况都会清理已过期记录。
    """
    now = time.time()
    previous = sessions.c.user_id == user_id if revoke_all else sessions.c.digest == _current(request)
    conn.execute(sessions.delete().where(sa.or_(previous, sessions.c.expires <= now)))
    # 始终由服务端重新生成随机值，避免沿用来访者事先指定的标识而出现会话固定问题。
    sid = secrets.token_urlsafe(32)
    conn.execute(
        sessions.insert().values(digest=_digest(sid), user_id=user_id, expires=now + cfg.SESSION_TTL)
    )
    return sid


def authenticate(request: Request, username, password, *, register=False):
    """统一处理登录和注册，成功返回公开用户字典及新会话标识组成的二元组。

    register 是仅限按名称传入的参数。普通登录先取出密码记录，再释放查询连接做
    scrypt 校验。注册在写入前计算新摘要。两条路径最终都在写事务内记录登录时间
    和会话，任一步失败都会回滚本次事务。
    """
    if not isinstance(username, str) or not isinstance(password, str):
        raise HTTPException(400, "请填写账号和密码")
    # 只清理账号两端的空白，保留用户输入的密码原文参与校验。
    username = username.strip()
    if not username or len(username) > 40 or "\0" in username or not 1 <= len(password) <= 1024:
        raise HTTPException(400, "账号或密码格式错误")
    if register:
        # 即使有人绕过页面直接提交 JSON 注册请求，也要遵守服务端开关和新账号格式。
        if not cfg.ALLOW_REGISTER:
            raise HTTPException(403, "当前服务未开放注册")
        if not _USER_NAME.fullmatch(username):
            raise HTTPException(400, "账号需为 2 至 20 位字母、数字、中文、下划线或短横线")
        encoded = _new_hash(password)
    else:
        # 将只读连接的生命周期限制到查询结束，避免并发登录时在排队计算摘要期间占用连接池。
        with engine.connect() as conn:
            encoded = conn.scalar(
                sa.select(accounts.c.password_hash).where(accounts.c.username == username)
            )
        if not _matches(password, encoded):
            raise HTTPException(401, "账号或密码错误")

    with engine.begin() as conn:
        now = _now()
        if register:
            # 服务端指定普通角色和独立工位。唯一约束让并发注册相同用户名时只创建一条记录。
            result = conn.execute(
                insert(accounts)
                .values(
                    username=username,
                    password_hash=encoded,
                    role="user",
                    station="ST-" + secrets.token_hex(6).upper(),
                    created_at=now,
                    last_login=now,
                )
                .on_conflict_do_nothing()
            )
            if not result.rowcount:
                raise HTTPException(409, "账号已存在，请更换账号名")
        else:
            # 验证密码后若正好发生改密，不再给旧密码签发会话。
            # 把刚才读出的摘要也写入 WHERE。并发改密成功后旧摘要不再匹配，rowcount 就为零。
            result = conn.execute(
                accounts.update()
                .where(accounts.c.username == username, accounts.c.password_hash == encoded)
                .values(last_login=now)
            )
            if not result.rowcount:
                raise HTTPException(401, "账号或密码错误")
        # 同一事务可以读到刚写入的登录时间。只投影公开列，避免密码记录进入控制器。
        user = dict(
            conn.execute(sa.select(*_PUBLIC).where(accounts.c.username == username)).mappings().one()
        )
        return user, _issue(conn, user["id"], request)


def logout(request: Request):
    """按摘要撤销当前会话。重复退出或 Cookie 已缺失时，无需再查账号或删除其他设备的会话。"""
    digest = _current(request)
    if digest:
        with engine.begin() as conn:
            conn.execute(sessions.delete().where(sessions.c.digest == digest))


def profile_accounts(user):
    """仅向管理员提供账号目录和各工位零件总数，普通用户得到空列表。"""
    if user["role"] != "admin":
        return []
    # 先按工位聚合，再用一次左连接取回所有账号，避免逐个账号发起计数查询。
    # 新工位尚无零件时，左连接仍保留账号行，coalesce 将空计数显示为 0。
    counts = sa.select(parts.c.station, sa.func.count().label("n")).group_by(parts.c.station).subquery()
    query = (
        sa.select(*_PUBLIC, sa.func.coalesce(counts.c.n, 0).label("parts"))
        .select_from(accounts.outerjoin(counts, counts.c.station == accounts.c.station))
        .order_by(accounts.c.id)
    )
    with engine.connect() as conn:
        return [dict(row) for row in conn.execute(query).mappings()]


def update_profile(request: Request, action, old="", new="", key=""):
    """修改密码或管理权限后撤销该账号的全部旧会话，只给本次请求签发新凭证。

    从会话取得要修改的用户编号。各分支负责验证操作条件、准备允许更新的字段和提示。
    末尾共用同一段条件更新与会话轮换逻辑，返回用户资料、新会话标识和成功提示。
    """
    with engine.begin() as conn:
        user = _require_session(conn, request, lock=True)
        uid = user["id"]
        condition = accounts.c.id == uid
        if action == "password":
            encoded = conn.scalar(sa.select(accounts.c.password_hash).where(condition))
            if len(old) > 1024 or not _matches(old, encoded):
                raise HTTPException(400, "原密码错误")
            # 若另一请求已经修改密码，本请求不能用旧凭据覆盖它刚保存的密码。
            condition = sa.and_(condition, accounts.c.password_hash == encoded)
            changes = {"password_hash": _new_hash(new)}
            message = "密码已修改，其他设备需重新登录"
        elif action == "activate_key":
            # 未配置密钥代表关闭此功能，必须在比较前拒绝，防止空输入与空配置相等。
            if not cfg.ADMIN_KEY:
                raise HTTPException(403, "当前服务未开启管理密钥激活")
            if not secrets.compare_digest(key.encode(), cfg.ADMIN_KEY.encode()):
                raise HTTPException(403, "管理密钥错误")
            changes = {"role": "admin"}
            message = "已激活管理员权限"
        elif action == "revoke_key":
            if user["role"] != "admin":
                raise HTTPException(403, "当前账号没有管理员权限")
            # 保护初始管理员，避免所有管理员都自行降级导致无人能再管理系统。
            if user["username"] == cfg.INITIAL_USER:
                raise HTTPException(403, "初始管理员不能撤销自己的管理权限")
            changes = {"role": "user"}
            message = "已退出管理模式"
        elif action in ("admin_delete", "delete"):
            # 即使旧版本页面仍发出删除表单，后端也不会删除账号或工位数据。
            raise HTTPException(403, "为保留工位数据，已禁用账号删除功能")
        else:
            raise HTTPException(400, "不支持的账号操作")
        # EXISTS 作为 UPDATE 的一部分执行，再次确认这条会话仍属于当前用户且未失效。
        # 例如校验旧密码期间恰好发生退出，已撤销的会话不能继续完成此次改密。
        active = sa.exists().where(
            sessions.c.digest == _current(request),
            sessions.c.user_id == uid,
            sessions.c.expires > time.time(),
        )
        result = conn.execute(accounts.update().where(condition, active).values(**changes))
        if not result.rowcount:
            raise HTTPException(401, "会话已失效，请重新登录")
        # 已经读取的 Python 字典不会随数据库自动刷新。同步角色供个人中心立即更新可见操作。
        user["role"] = changes.get("role", user["role"])
        return user, _issue(conn, uid, request, revoke_all=True), message
