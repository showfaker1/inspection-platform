"""双工序仓储。零件、任务和永久事件同事务提交，设备之间不共享任务或图片路径。"""

from contextlib import contextmanager
from time import time

import sqlalchemy as sa

from ..infrastructure.database import engine, sqlite, upsert
from ..models.dual import parts, tasks, events, cameras
from .inspections import emit

ACTIVE = ("queued", "claimed")
# 看板、调度均不读取照片字节；只有按工位和任务授权的图片接口会读取大字段。
TASK_FIELDS = [c for c in tasks.c if c.name != "thumb"]
CAMERA_FIELDS = [c for c in cameras.c if c.name != "preview"]


@contextmanager
def write(station):
    """先取得写权限再读当前状态，避免检查和提交之间被另一台电脑抢占。

    SQLite 用短写事务。PostgreSQL 用随事务释放的工位锁，允许不同生产线并行。
    图像解码及存储必须在外面完成，不能占锁等待相机或 OSS。
    """
    with engine.begin() as db:
        if sqlite:
            db.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            db.execute(sa.text("SELECT pg_advisory_xact_lock(71823, hashtext(:station))"), {"station": station})
        yield db


def part(db, station, pid):
    return db.execute(sa.select(parts).where(
        parts.c.station == station, parts.c.pid == pid
    )).mappings().first()


def task(db, station, **keys):
    return db.execute(sa.select(*TASK_FIELDS).filter_by(station=station, **keys)).mappings().first()


def log(db, station, pid, task_id, kind, actor, text):
    """历史记录与临时事件分开。SSE 游标滚动清理不会删掉质检追溯记录。"""
    db.execute(events.insert().values(
        station=station, pid=pid, task_id=task_id, time=time(), kind=kind, actor=actor, text=text,
    ))
    emit(db, station, "dual", pid=pid, task_id=task_id, action=kind)


def change(db, station, pid, **fields):
    db.execute(parts.update().where(
        parts.c.station == station, parts.c.pid == pid
    ).values(updated=time(), **fields))


def expire(db, station):
    """惰性过期避免后台线程。每次领任务、发任务和查询看板都会检查有效期限。"""
    now = time()
    query = sa.select(*TASK_FIELDS).where(
        tasks.c.station == station, tasks.c.status.in_(ACTIVE), tasks.c.deadline <= now
    )
    for t in db.execute(query).mappings().all():
        db.execute(tasks.update().where(tasks.c.id == t["id"]).values(status="expired", error="等待采集超时"))
        change(db, station, t["pid"], phase=t["stage"] + "_EXPIRED")
        log(db, station, t["pid"], t["task_id"], "expired", "system", f"{t['stage']} 站采集超时，请复拍")


def poll(station, stage):
    """设备轮询空队列时不占写锁，竞争领取时重新检查，已领任务不会发给第二个采集进程。"""
    query = sa.select(*TASK_FIELDS).where(
        tasks.c.station == station, tasks.c.stage == stage, tasks.c.status.in_(ACTIVE)
    ).order_by(tasks.c.id).limit(1)
    with engine.connect() as db:
        t = db.execute(query).mappings().first()
        if not t or (t["status"] == "claimed" and t["deadline"] > time()):
            return None
    with write(station) as db:
        expire(db, station)
        t = db.execute(query).mappings().first()
        if not t or t["status"] != "queued":
            return None
        db.execute(tasks.update().where(tasks.c.id == t["id"]).values(status="claimed", claimed=time()))
        change(db, station, t["pid"], phase=stage + "_CLAIMED")
        log(db, station, t["pid"], t["task_id"], "claimed", "CAM-" + stage, f"{stage} 站已领取")
        return t


def preview(db, station, stage, pid, simulated, captured_at, image):
    """普通预览可以不带编号；保留最后一次已识别的零件号，迟到的预览不能倒退。"""
    values = dict(station=station, stage=stage, simulated=simulated, received=time(),
                  captured_at=captured_at, preview=image)
    if pid:
        values["pid"] = pid
    return bool(upsert(db, cameras, values, ["station", "stage"], clock="captured_at"))


def stats(db, station):
    """当前判定按零件去重。处置失败和采集异常单独统计，不把硬件故障当作质量不合格。"""
    c = parts.c
    counts = dict(total=0, ok=0, ng=0, pending=0, waiting=0, abnormal=0)
    query = sa.select(c.phase, c.verdict, c.disposition, sa.func.count()).where(
        c.station == station
    ).group_by(c.phase, c.verdict, c.disposition)
    for phase, verdict, disposal, n in db.execute(query):
        counts["total"] += n
        counts[verdict.lower() if verdict else "pending"] += n
        if phase == "WAIT_HANDOFF":
            counts["waiting"] += n
        if disposal == "failed" or phase.endswith(("_EXPIRED", "_FAILED")):
            counts["abnormal"] += n
    return counts


def board(station, pid):
    """最近 100 件及所有等待移交/已移交待拍件，指定更早的 PID 时单独补齐。"""
    with engine.connect() as db:
        expired = db.scalar(sa.select(tasks.c.id).where(
            tasks.c.station == station, tasks.c.status.in_(ACTIVE), tasks.c.deadline <= time()
        ).limit(1))
    if expired:
        with write(station) as db:
            expire(db, station)
    with engine.connect() as db:
        # 事务中一致读取任务及其证据版本，不跨阶段混合不同快照的统计和明细。
        if sqlite:
            db.exec_driver_sql("BEGIN")
        else:
            db = db.execution_options(isolation_level="REPEATABLE READ")
        ordered = sa.select(parts).where(parts.c.station == station).order_by(parts.c.updated.desc(), parts.c.id.desc())
        latest = db.execute(ordered.limit(100)).mappings().all()
        chosen = pid or (latest[0]["pid"] if latest else None)
        records = {row["pid"]: row for row in latest}
        wait = parts.c.phase.in_(("WAIT_HANDOFF", "WAIT_B"))
        if pid and pid not in records:
            wait = wait | (parts.c.pid == pid)
        for row in db.execute(ordered.where(wait)).mappings():
            records[row["pid"]] = row
        attempts, history = [], []
        if chosen in records:
            attempts = db.execute(sa.select(*TASK_FIELDS).where(
                tasks.c.station == station, tasks.c.pid == chosen
            ).order_by(tasks.c.id.desc())).mappings().all()
            history = db.execute(sa.select(events).where(
                events.c.station == station, events.c.pid == chosen
            ).order_by(events.c.id.desc())).mappings().all()
        feeds = db.execute(sa.select(*CAMERA_FIELDS).where(cameras.c.station == station)).mappings().all()
        return records, chosen, attempts, history, {r["stage"]: r for r in feeds}, stats(db, station)
