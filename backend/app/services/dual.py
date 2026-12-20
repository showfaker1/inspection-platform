"""外观分流与尺寸复测。采集仅提供证据；审核、移交和剔除处置均由操作员确认。"""

from hashlib import sha256
from secrets import token_hex
from time import time

from fastapi import HTTPException
import sqlalchemy as sa

from .. import settings as cfg
from ..infrastructure.database import engine
from ..infrastructure.objects import save
from ..models.dual import cameras, tasks, parts
from ..repositories import dual as repo
from .ingestion import image_info, load_asset

DEADLINE = 60


def require(condition, message, code=409):
    if not condition:
        raise HTTPException(code, message)


def task_info(t):
    """只向设备下发执行本次拍照所需的字段。"""
    return {k: t[k] for k in ("task_id", "pid", "stage", "attempt")}


def create(station, operator, item):
    """请求号在本工位唯一；同号同参数可查询原任务，换了目标必须使用新请求号。"""
    stage, pid = item.stage, item.pid
    with repo.write(station) as db:
        repo.expire(db, station)
        prior = repo.task(db, station, request_id=item.request_id)
        if prior:
            require((prior["pid"], prior["stage"], prior["retake"]) == (pid, stage, item.retake),
                    "该请求编号已绑定其他操作")
            return task_info(prior)
        p = repo.part(db, station, pid)
        if item.previous_task:
            require(p and p["current_task"] == item.previous_task, "当前工件已更新，请刷新并核对后再拍照")
        require(not p or not p["phase"].endswith(("_QUEUED", "_CLAIMED")), "此件已有采集任务，请等待回执")
        if stage == "A":
            require(not p or (not p["handed"] and p["disposition"] != "confirmed"),
                    "零件已经移交或确认剔除，不能覆盖外观结论")
        else:
            require(p and p["handed"] and p["a"] == "OK", "尺寸站只接收外观通过且已移交的零件")
        last = db.scalar(sa.select(sa.func.max(tasks.c.attempt)).where(
            tasks.c.station == station, tasks.c.pid == pid, tasks.c.stage == stage
        )) or 0
        require(bool(last) == item.retake, "请明确选择复拍" if last else "该工序尚无首拍记录")
        now, task_id = time(), "T-" + token_hex(16)
        values = dict(current_task=task_id, phase=stage + "_QUEUED", verdict=None, b=None)
        if not p:
            db.execute(parts.insert().values(station=station, pid=pid, handed=False, created=now, updated=now, **values))
        else:
            if stage == "A":
                values.update(a=None, disposition=None, disposition_note=None)
            repo.change(db, station, pid, **values)
        t = dict(station=station, pid=pid, task_id=task_id, stage=stage, attempt=last+1,
                 retake=item.retake, request_id=item.request_id, created=now, deadline=now+DEADLINE,
                 status="queued", simulated=cfg.DEMO)
        db.execute(tasks.insert().values(**t))
        repo.log(db, station, pid, task_id, "queued", operator, f"{stage} 站第 {last+1} 次采集已排队")
        return task_info(t)


def mode(simulated):
    require(simulated == cfg.DEMO, "模拟与正式设备不可混用", 403)


def decode(raw, limit):
    """复用原有图像完整性、像素数量和预览缩放检查，原始证据只接受 JPEG。"""
    require(raw, "请提供 JPEG 图片", 422)
    require(len(raw) <= limit, "上传图片过大", 413)
    require(raw.startswith(b"\xff\xd8"), "仅支持 JPEG 图片", 422)
    mime, thumb = image_info(raw)
    require(mime == "image/jpeg", "仅支持 JPEG 图片", 422)
    return thumb


def preview(station, stage, pid, simulated, stamp, raw):
    mode(simulated)
    thumb = decode(raw, 1024**2)
    with engine.begin() as db:
        changed = repo.preview(db, station, stage, pid, simulated, stamp, thumb)
    return dict(ok=True, preview_updated=changed)


def _check_delivery(db, station, stage, task_id, digest, stamp, error):
    t = repo.task(db, station, task_id=task_id, stage=stage)
    require(t, "任务不存在或不属于当前设备")
    if t["status"] in ("failed", "captured"):
        require(t["digest"] == digest and t["captured_at"] == stamp and t["error"] == error,
                "此任务已有不同回执，不允许覆盖")
        return t, True
    require(t["status"] == "claimed", "任务未领取或已结束")
    require(t["deadline"] > time(), "任务已过期，请隔离原图并在总机重新发起")
    # 时钟允许少量偏差。首次回执不得用领单前的历史图片充当本次证据。
    if not error:
        require(stamp >= t["claimed"] - 30, "照片早于本次领单，请核对采集机时钟")
    return t, False


def complete(station, stage, task_id, simulated, stamp, error, raw):
    """传输与入库分离。昂贵的原图解码和对象保存不持数据库写锁，提交前再次核对任务。"""
    mode(simulated)
    error = (error or "").strip()
    digest = sha256(raw).hexdigest() if raw else None
    args = (station, stage, task_id, digest, stamp, error)
    with engine.connect() as db:
        t, duplicate = _check_delivery(db, *args)
    if duplicate:
        return dict(ok=True, duplicate=True, task_id=task_id)
    require(raw or error, "成功回执必须含原图", 422)
    thumb = decode(raw, 8 * 1024**2) if raw else None
    key = save(station, raw, "image/jpeg") if raw else None
    with repo.write(station) as db:
        t, duplicate = _check_delivery(db, *args)
        if not duplicate:
            pid = t["pid"]
            p = repo.part(db, station, pid)
            require(p and p["current_task"] == task_id, "该件已开始新的检测")
            status = "failed" if error else "captured"
            db.execute(tasks.update().where(tasks.c.id == t["id"]).values(
                status=status, received=time(), captured_at=stamp, digest=digest,
                object_key=key, size=len(raw), thumb=thumb, error=error,
            ))
            if thumb:
                repo.preview(db, station, stage, pid, simulated, stamp, thumb)
            repo.change(db, station, pid, phase=stage + ("_FAILED" if error else "_REVIEW"))
            message = "采集失败：" + error if error else "原图已归档，等待人工判定"
            repo.log(db, station, pid, task_id, status, "CAM-" + stage, f"{stage} 站{message}")
    return dict(ok=True, duplicate=duplicate, task_id=task_id)


def review(station, operator, item):
    """审核绑定到一次采集。只有在当前任务上完全重复相同内容时允许幂等重试。"""
    with repo.write(station) as db:
        p = repo.part(db, station, item.pid)
        require(p and p["current_task"] == item.task_id, "该任务已不是当前检测，请重新核对零件")
        t = repo.task(db, station, task_id=item.task_id, pid=item.pid)
        require(t and t["status"] == "captured", "采集未成功，不能判定")
        verdict, rows = item.verdict, [m.model_dump() for m in item.measurements]
        stage = t["stage"]
        if t["verdict"]:
            require((t["verdict"], t["note"], t["measurements"]) == (verdict, item.note, rows),
                    "本次检测已经判定，请复拍后重新审核")
            return dict(ok=True, duplicate=True)
        if stage == "B":
            require(rows, "尺寸站至少填写一个测量项", 422)
            passed = all(m.lower <= m.value <= m.upper for m in item.measurements)
            require((verdict == "OK") == passed, "尺寸判定和实测值不一致，请检查上下限", 422)
            state = dict(phase="OK" if passed else "B_NG", b=verdict, verdict=verdict)
        else:
            require(not rows, "外观站不接收尺寸数据", 422)
            state = (dict(phase="WAIT_HANDOFF", a=verdict) if verdict == "OK" else
                     dict(phase="A_NG", a=verdict, verdict="NG", disposition="pending"))
        db.execute(tasks.update().where(tasks.c.id == t["id"]).values(
            verdict=verdict, note=item.note, measurements=rows, reviewer=operator, reviewed_at=time(),
        ))
        repo.change(db, station, item.pid, **state)
        repo.log(db, station, item.pid, item.task_id, "review", operator, f"{stage} 站人工判定 {verdict}")
    return dict(ok=True, duplicate=False)


def handoff(station, operator, item):
    with repo.write(station) as db:
        p = repo.part(db, station, item.pid)
        require(p and p["a"] == "OK", "只有外观通过的零件才能移交")
        if item.task_id:
            latest_a = db.scalar(sa.select(tasks.c.task_id).where(
                tasks.c.station == station, tasks.c.pid == item.pid, tasks.c.stage == "A"
            ).order_by(tasks.c.attempt.desc()).limit(1))
            require(latest_a == item.task_id, "外观检测已更新，请核对后再移交")
        if p["handed"]:
            return dict(ok=True, duplicate=True)
        require(p["phase"] == "WAIT_HANDOFF", "当前工序不允许移交")
        repo.change(db, station, item.pid, handed=True, phase="WAIT_B")
        repo.log(db, station, item.pid, p["current_task"], "handoff", operator, "已人工移交至尺寸站")
    return dict(ok=True, duplicate=False)


def disposition(station, operator, item):
    """只记录人工处置反馈；任何结果都不会触发现场物理动作。"""
    with repo.write(station) as db:
        p = repo.part(db, station, item.pid)
        require(p and p["phase"] == "A_NG", "仅外观不合格件可登记剔除处置")
        require(not item.task_id or item.task_id == p["current_task"], "外观检测已更新，请重新核对处置")
        if (p["disposition"], p["disposition_note"]) == (item.status, item.note):
            return dict(ok=True, duplicate=True)
        require(p["disposition"] != "confirmed", "已确认处置的零件不能重复修改")
        repo.change(db, station, item.pid, disposition=item.status, disposition_note=item.note)
        description = "人工确认已剔除" if item.status == "confirmed" else "人工反馈处置失败"
        repo.log(db, station, item.pid, p["current_task"], "disposition", operator,
                 description + ("：" + item.note if item.note else ""))
    return dict(ok=True, duplicate=False)


def evidence(station, task_id, thumb):
    with engine.connect() as db:
        row = db.execute(sa.select(tasks).where(
            tasks.c.station == station, tasks.c.task_id == task_id
        )).mappings().first()
    require(row and row["object_key"], "找不到该记录的照片", 404)
    return row["thumb"] if thumb else load_asset(row)


def camera_preview(station, stage):
    with engine.connect() as db:
        raw = db.scalar(sa.select(cameras.c.preview).where(cameras.c.station == station, cameras.c.stage == stage))
    require(raw, "暂无画面", 404)
    return raw


def task_view(t):
    result = task_info(t)
    result.update({k: t[k] for k in ("status", "simulated", "captured_at", "received", "verdict",
                                      "reviewer", "reviewed_at", "created", "deadline")})
    url = "/api/v2/tasks/" + t["task_id"]
    result.update(
        image_url=url+"/image" if t["object_key"] else None,
        thumbnail_url=url+"/thumbnail" if t["object_key"] else None,
        source="manual" if t["verdict"] else None,
        note=t["note"] or "", measurements=t["measurements"] or [], error=t["error"] or "",
        sha256=t["digest"], camera_id="CAM-" + t["stage"],
    )
    return result


def board(station, pid):
    records, chosen, attempts, history, camera_rows, counts = repo.board(station, pid)
    now = time()
    feeds = []
    for stage in ("A", "B"):
        row = camera_rows.get(stage)
        received = row["received"] if row else None
        feeds.append(dict(
            stage=stage, camera_id="CAM-" + stage, online=bool(row and now-received <= 10),
            pid=row["pid"] if row else None, received=received, simulated=row["simulated"] if row else cfg.DEMO,
            preview_url=f"/api/v2/cameras/{stage}/preview?v={int(received*1e6)}" if row else "",
        ))
    def summary(row):
        return {k: row[k] for k in ("pid", "updated", "phase", "verdict", "a", "b", "disposition",
                                    "disposition_note", "handed", "current_task")}
    detail = None
    if chosen in records:
        detail = dict(**summary(records[chosen]), tasks=[task_view(t) for t in attempts],
                      events=[{k: e[k] for k in ("time", "text", "actor", "kind", "task_id")} for e in history])
    recent = sorted(records.values(), key=lambda r: (r["updated"], r["id"]), reverse=True)
    return dict(station=station, demo=cfg.DEMO, cameras=feeds, stats=counts,
                parts=[summary(row) for row in recent], detail=detail)
