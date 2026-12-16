"""集中管理数据库连接、建表和并发写入。

熟悉 Java MVC 时，可以把 engine 类比为带连接池的 DataSource。业务代码从
engine 获取连接，Repository 用连接执行 SQL。传给多个方法的同一个连接
决定了这些操作能否一起提交或回滚。
"""

from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from ..settings import DB
from ..models.tables import meta

# settings.DB 决定底层方言。本地默认使用 SQLite，云端配置使用 PostgreSQL。
sqlite = DB.startswith("sqlite:")
engine = create_engine(
    DB,
    # 从连接池借出连接前先探测可用性。参数隐藏只作用于 SQLAlchemy 的日志与异常详情。
    pool_pre_ping=True,
    hide_parameters=True,
    **(
        # SQLite 允许连接在不同线程间交接，调用者仍需避免多线程同时操作同一连接。
        {"connect_args": {"check_same_thread": False, "timeout": 20}}
        if sqlite
        # 每个进程的 PostgreSQL 连接池常规容量为 8，繁忙时还能临时多开 8 个。
        else {"pool_size": 8, "max_overflow": 8}
    ),
)
# 两种方言都提供 ON CONFLICT。上层仓储可直接调用此处选出的 insert 构建语句。
insert = sqlite_insert if sqlite else pg_insert
if sqlite:

    @event.listens_for(engine, "connect")
    def sqlite_init(conn, _):
        """创建 SQLite 物理连接时启用外键检查，并设定等待写锁的最长时间。"""
        # 这些配置按连接生效。20 000 毫秒后仍拿不到锁，当前操作可能失败。
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 20000")


def initialize():
    """应用启动时配置 SQLite 日志模式，并按 models.tables 中的元数据创建缺失的表。"""
    if sqlite:
        with engine.connect() as conn:
            # 预写日志 WAL 允许读者在写入期间读取已提交的数据，写入者仍需轮流写。
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
    # create_all 不会自动修改旧表的列定义，已有数据库的结构变更要另行迁移。
    meta.create_all(engine)


def upsert(conn, table, values, keys, update=None, clock=None):
    """用一条 SQL 完成插入或按唯一键更新，返回数据库报告的受影响行数。

    keys 应对应表上的唯一约束，例如工位与相机编号。调用方提供 conn 并管理
    事务，可把多次 upsert 和事件记录放进同一个 engine.begin() 代码块。
    """
    q = insert(table).values(**values)
    if update is None:
        # 省略 update 时替换所有非键字段。显式传空字典则在冲突时保留原记录。
        update = {k: v for k, v in values.items() if k not in keys}
    if update:
        # clock 是比较时序的列名。相机传 captured，较旧的帧会被忽略，同一时间允许重写。
        # 该比较使用 SQL 的 <= 语义。允许空时间的结果列在 set_result 中另行处理。
        q = q.on_conflict_do_update(
            index_elements=keys, set_=update, where=(table.c[clock] <= values[clock]) if clock else None
        )
    else:
        q = q.on_conflict_do_nothing(index_elements=keys)
    # rowcount 反映执行结果，写入值与原值相同也可能计为一次更新。
    return conn.execute(q).rowcount
