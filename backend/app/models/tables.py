"""数据库结构定义。使用 SQLAlchemy Core 的 Table 和 Column 描述十张表。

meta 收集各表和索引，由 infrastructure/database.py 在初始化时建表。
station 用来区分工位，pid 是现场零件号，id 是数据库内部键。记录之间的关联以显式约束为准。
C、S、I、F 分别是 Column、String、Integer、Float 的简写。
"""

import sqlalchemy as sa
from sqlalchemy import Table, Column as C, String as S, Integer as I, Text, Float as F, JSON, LargeBinary

meta = sa.MetaData()


def station():
    """为当前表创建工位列和普通索引。调用方查询时仍须显式按工位过滤。"""
    return C("station", S(48), nullable=False, index=True)


def serial():
    """为每张需要数字主键的表创建独立的 id 列。切勿把它当成工件编号 pid。"""
    return C("id", I, primary_key=True)


def col(n, l=48):
    """声明具有指定长度的非空字符串列，默认长度与设备编号的上限一致。"""
    return C(n, S(l), nullable=False)


def unique(*names):
    """声明单列或复合唯一约束，供数据库处理并发写入和冲突更新。"""
    return sa.UniqueConstraint(*names)


# 账号表。username 与 station 分别唯一，当前规则下每个工位只能绑定一个账号。
# role 决定管理权限，password_hash 保存带盐的口令派生结果。
accounts = Table(
    "iv_accounts",
    meta,
    serial(),
    col("username", 40),
    col("password_hash", 256),
    station(),
    col("role", 10),
    col("created_at", 20),
    C("last_login", S(20)),
    unique("username"),
    unique("station"),
)
# 会话表。一账号可有多次登录。digest 存会话令牌的摘要，通过 user_id 关联账号。
# expires 是过期时间戳。删除账号时外键级联清掉会话。
sessions = Table(
    "iv_sessions",
    meta,
    C("digest", S(64), primary_key=True),
    C("user_id", I, sa.ForeignKey("iv_accounts.id", ondelete="CASCADE"), nullable=False, index=True),
    C("expires", F, nullable=False, index=True),
)
# 零件主表。同一工位内 pid 唯一，跨工位允许同号。state 为空时尚未判定。
# create_time 用于按本地业务日期统计，result_at 参与判定时序比较，updated 表示最近更新。
# defects 存结构化框列表，defect_info 存缺陷文字描述。
parts = Table(
    "iv_parts",
    meta,
    serial(),
    station(),
    col("pid"),
    col("name", 80),
    C("state", I),
    C("test_data", Text, nullable=False),
    C("defect_info", Text, nullable=False),
    C("defects", JSON, nullable=False),
    col("create_time", 20),
    C("result_at", F),
    C("updated", F, nullable=False),
    unique("station", "pid"),
    sa.CheckConstraint("state IS NULL OR state IN (0,1)"),
)
# 归档索引。side 可表示六个视角，也可表示 model 或 report。每个位置只指向一个当前对象。
# 复合外键保证素材归到同工位的零件。级联删除只作用于索引，文件生命周期另行管理。
assets = Table(
    "iv_assets",
    meta,
    serial(),
    station(),
    col("pid"),
    col("side", 16),
    col("object_key", 320),
    col("mime", 64),
    C("size", I, nullable=False),
    C("captured", F, nullable=False),
    col("camera_id"),
    unique("station", "pid", "side"),
    sa.ForeignKeyConstraint(["station", "pid"], ["iv_parts.station", "iv_parts.pid"], ondelete="CASCADE"),
)
# 相机表。每台相机仅保留一份缩略 JPEG。captured 比较采集先后，received 计算接收后经过的秒数。
cameras = Table(
    "iv_cameras",
    meta,
    serial(),
    station(),
    col("camera_id"),
    C("pid", S(48)),
    C("side", S(16)),
    C("preview", LargeBinary, nullable=False),
    C("captured", F, nullable=False),
    C("received", F, nullable=False),
    unique("station", "camera_id"),
)
# 采集历史按接收端 UTC 分钟聚合。每台相机每个有上传的分钟只增加一行，
# 保留传输强度和实际更新情况，无须把每一张预览都复制进历史库。
camera_minutes = Table(
    "iv_camera_minutes",
    meta,
    serial(),
    station(),
    col("camera_id"),
    C("minute", sa.BigInteger, nullable=False),
    C("frames", I, nullable=False),
    C("updates", I, nullable=False),
    C("archives", I, nullable=False),
    C("image_bytes", sa.BigInteger, nullable=False),
    unique("station", "camera_id", "minute"),
)
sa.Index("ix_iv_camera_minutes_station_order", camera_minutes.c.station,
         camera_minutes.c.minute, camera_minutes.c.camera_id)
# 历史读数。每次上报的多个指标放在同一 JSON 字段，设备重复发送会多出一条历史。
readings = Table(
    "iv_readings",
    meta,
    serial(),
    station(),
    col("device_id"),
    C("measures", JSON, nullable=False),
    C("captured", F, nullable=False),
    C("received", F, nullable=False),
)
# 最新值按工位和指标覆盖。两台设备同时上报同名指标时，大屏采用较新的值，设备明细查历史表。
last_values = Table(
    "iv_current",
    meta,
    serial(),
    station(),
    col("metric"),
    col("device_id"),
    C("value", F, nullable=False),
    C("captured", F, nullable=False),
    C("received", F, nullable=False),
    unique("station", "metric"),
)
# 人工排班按工位和日期记录。这里的 role 表示岗位，账号权限由 iv_accounts.role 决定。
staff = Table(
    "iv_staff",
    meta,
    serial(),
    station(),
    col("name", 40),
    col("role", 40),
    col("shift", 40),
    col("day", 10),
)
# 数据库事件供浏览器按 id 增量订阅。SQLite 开启自增序列，避免清理旧事件后复用旧游标。
events = Table(
    "iv_events",
    meta,
    serial(),
    station(),
    col("kind", 24),
    C("payload", JSON, nullable=False),
    C("created", F, nullable=False),
    sqlite_autoincrement=True,
)
# 这些查询常先按 station 过滤，再以 id 翻页或追读，联合索引与这一访问顺序匹配。
for tab in (events, parts, readings):
    sa.Index("ix_" + tab.name + "_station_order", tab.c.station, tab.c.id)
