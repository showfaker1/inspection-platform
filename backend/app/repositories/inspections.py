"""零件、素材、相机、传感器及变更事件的数据访问层。

可把本模块理解为一组 Java Repository 方法。接收 db 的方法复用调用方的连接，
方便多次写入共用一个事务。自行打开 engine.begin() 的方法在正常退出时提交，
异常离开时回滚。只读查询通常使用 engine.connect()，离开作用域后归还连接。

控制器负责核验身份和工位。这里用 station 限制查询或作为唯一键的一部分，
使不同工位可以使用相同的零件编号。事件清理按全表事件编号执行。
"""

import time
from datetime import datetime, timedelta, timezone
from sqlalchemy import select, func, update, delete
from fastapi import HTTPException
from ..models.tables import parts, cameras, assets, events, readings, last_values, camera_minutes
from ..models.contracts import SIDES
from ..infrastructure.database import engine, upsert, insert

# 业务日期统一使用北京时间，数据库中的数值时间戳则以 Unix 秒表示。
CST = timezone(timedelta(hours=8))


def stamp(ts=None):
    """将时间戳转成精确到秒的北京时间字符串。省略时间或传入 0 时取当前时间。"""
    return datetime.fromtimestamp(ts or time.time(), CST).strftime("%Y-%m-%d %H:%M:%S")


def day():
    """取当前日期的 YYYY-MM-DD 前缀，与零件建档时间和排班日期的格式保持一致。"""
    return stamp()[:10]


def emit(db, station, kind, **payload):
    """在当前事务中追加一条变更事件，供服务器发送事件流（SSE）按编号查询。"""
    # 事件与当前业务写入共用 db。事务回滚时两者一起撤销，提交后其他连接才能读到此次变更。
    ev = db.execute(
        events.insert().values(station=station, kind=kind, payload=payload, created=time.time())
    ).inserted_primary_key[0]
    # 每逢事件编号为 500 的倍数，删除与当前编号相差超过 20 000 的旧记录。
    # 保留范围按全站编号计算，可能有跳号。长期离线的客户端需重新获取完整看板数据。
    if ev and ev % 500 == 0:
        db.execute(delete(events).where(events.c.id < ev - 20000))


def ensure(db, station, pid, name=""):
    """先为收到素材的零件建立档案，允许检测结论晚于照片到达。"""
    # state 为空表示待判定。没有名称时先展示 pid，便于界面立即识别这件零件。
    data = dict(
        station=station,
        pid=pid,
        name=name or pid,
        state=None,
        test_data="",
        defect_info="",
        defects=[],
        create_time=stamp(),
        updated=time.time(),
    )
    # 多台相机可能同时上传同一件的不同视角。数据库依靠联合唯一约束只保留一行零件。
    statement = insert(parts).values(**data).on_conflict_do_nothing(index_elements=["station", "pid"])
    db.execute(statement)
    if name:
        # 只有原名称等于编号时才补填名字，保留已经录入的其他名称。
        db.execute(
            update(parts)
            .where(parts.c.station == station, parts.c.pid == pid, parts.c.name == pid)
            .values(name=name)
        )


def set_result(item, create_only=False):
    """新建或更新本工位的一份检测结论，返回本次 SQL 是否写入了零件行。

    新建表单要求编号唯一。设备上报或编辑按工位和编号更新已有记录，使用检测时间
    判定是否允许覆盖。零件总数由档案行计算，重复上报同一编号不会多算一件。
    """
    # result_at 记录判定时刻，updated 记录服务端处理时间。未传判定时刻时两者使用同一时间。
    now = time.time()
    captured = item.captured_at.timestamp() if item.captured_at else now
    data = dict(
        station=item.station,
        pid=item.pid,
        name=item.name or item.pid,
        state=item.state,
        test_data=item.test_data,
        defect_info=item.defect_info,
        defects=[],
        create_time=stamp(),
        result_at=captured,
        updated=now,
    )
    q = insert(parts).values(**data)
    if create_only:
        # 由数据库在插入时检查冲突，避免“先查询、再插入”之间被另一请求抢先写入。
        q = q.on_conflict_do_nothing(index_elements=["station", "pid"])
    else:
        # 冲突时只替换列出的字段，保留最初建档时间和人工标注框 defects。
        fields = {k: data[k] for k in ("test_data", "defect_info", "state", "result_at", "updated")}
        if item.name:
            fields["name"] = item.name
        # 首次判定允许覆盖空时间。旧结果会被忽略，相同时间可以重写并产生新的事件。
        q = q.on_conflict_do_update(
            index_elements=["station", "pid"],
            set_=fields,
            where=(parts.c.result_at.is_(None) | (parts.c.result_at <= captured)),
        )
    with engine.begin() as db:
        changed = db.execute(q).rowcount
        if changed:
            emit(db, item.station, "result", pid=item.pid, state=item.state)
        elif create_only:
            # 新建表单遇到重复编号时报告冲突。普通上报因时间过早未写入时，函数返回 False。
            raise HTTPException(409, "此工位已存在该零件编号")
    return bool(changed)


def asset_at(db, station, pid, side):
    """取单个视角的素材版本。条件更新用完整对象键和时间，前端只接收相对地址。"""
    cols = assets.c
    return db.execute(
        select(cols.id, cols.object_key, cols.captured)
        .where(cols.station == station, cols.pid == pid, cols.side == side)
    ).mappings().first()


def asset_url(row):
    """生成与看板 pic_* 一致的带版本地址。空视角对应空串。"""
    return f"/api/assets/{row['id']}?v={row['object_key'].split('/')[-1][:16]}" if row else ""


def put_asset(db, station, pid, side, key, mime, size, captured, camera_id="manual", name="", *, expected=None):
    """把已存好的文件关联到零件。每个视角、模型和报告分别保留一条当前索引。"""
    # 素材表通过 station 和 pid 引用零件表，所以先确保父记录存在。
    ensure(db, station, pid, name)
    # 唯一键不含 camera_id。同一视角来自不同相机时仍按拍摄时间比较，其他视角不受影响。
    # 对象存储中的原文件由服务层先行保存，此处更新的是数据库中指向它的 object_key。
    fields = dict(object_key=key, mime=mime, size=size, captured=captured, camera_id=camera_id)
    values = dict(station=station, pid=pid, side=side, **fields)
    keys = ["station", "pid", "side"]
    if expected is None:
        # 普通设备上报、人工上传和未传版本的旧抓拍接口沿用时间顺序。
        changed = upsert(db, assets, values, keys, clock="captured")
    elif not expected:
        # 用户确认空位后，只有抢先插入的一方能成功。冲突时不更新对方刚写入的照片。
        changed = upsert(db, assets, values, keys, update={})
    else:
        # 确认替换时只做条件 UPDATE。预检与对象保存期间即使另一个请求修改或删除了此行，
        # 数据库也会原子地拒绝替换，既不重新建行，也不会发出成功事件。
        c = assets.c
        changed = db.execute(
            update(assets).where(
                c.station == station, c.pid == pid, c.side == side,
                c.id == expected["id"], c.object_key == expected["object_key"],
                c.captured == expected["captured"], c.captured <= captured,
            ).values(**fields)
        ).rowcount
    if changed:
        # 索引写入、零件更新时间和 asset 事件共用调用方事务，三者一起提交。
        db.execute(
            parts.update()
            .where(parts.c.station == station, parts.c.pid == pid)
            .values(updated=time.time())
        )
        emit(db, station, "asset", pid=pid, side=side, camera_id=camera_id)
    return bool(changed)


def put_reading(item):
    """同时记录一次完整上报和各指标当前值，使历史曲线与看板可分别查询。"""
    now = time.time()
    ts = item.captured_at.timestamp() if item.captured_at else now
    common = dict(station=item.station, device_id=item.device_id, captured=ts, received=now)
    with engine.begin() as db:
        # 历史表逐次追加，重发和迟到的数据都会留下记录。当前值表只更新本次包含的指标。
        db.execute(readings.insert().values(**common, measures=item.values))
        # 固定更新顺序可减少并发请求以不同次序锁定多行的机会。
        for metric, val in sorted(item.values.items()):
            # 唯一键是工位和指标。两台传感器上报同一指标时，以采集时间较新的一次为准。
            upsert(
                db,
                last_values,
                dict(**common, metric=metric, value=val),
                ["station", "metric"],
                clock="captured",
            )
        # 即使每个指标都因时间较早而未更新，历史上报仍已写入，订阅者也会收到这条通知。
        emit(db, item.station, "telemetry", device_id=item.device_id, values=item.values, captured_at=ts)


def annotate(station, pid, boxes):
    """用本次提交的完整列表替换零件缺陷框，传空列表可清除标注。"""
    with engine.begin() as db:
        # 标注框存放在 defects，独立于检测文字和合格状态。统一转为字符串匹配业务编号。
        n = db.execute(
            update(parts)
            .where(parts.c.station == station, parts.c.pid == str(pid))
            .values(defects=boxes, updated=time.time())
        ).rowcount
        if not n:
            # 当前工位没有匹配记录时直接返回 404，无需再跨工位查找同名编号。
            raise HTTPException(404, "零件不存在")
        emit(db, station, "defects", pid=str(pid), count=len(boxes))


def list_parts(db, station, *, limit=100, offset=0, pid=None, query="", state="", descending=False, model_sources=None):
    """按工位筛选并分页，返回带素材地址的零件列表和分页前的匹配总数。

    星号之后的参数只能用名称传入。调用方可以选用精确编号、模糊搜索或判定状态，
    生效的过滤条件会同时约束总数和当前页。
    """
    stmt = select(parts).where(parts.c.station == station)
    if pid:
        stmt = stmt.where(parts.c.pid == pid)
    if query:
        # 编号或名称任一包含检索词即可。autoescape 让输入中的 % 和 _ 按普通字符处理。
        stmt = stmt.where(
            parts.c.pid.contains(query, autoescape=True) | parts.c.name.contains(query, autoescape=True)
        )
    if state in ("0", "1"):
        stmt = stmt.where(parts.c.state == int(state))
    if state == "pending":
        stmt = stmt.where(parts.c.state.is_(None))
    # 统计时尚未加入 offset、limit。分页固定按内部 id 从大到小选取，编辑旧记录不会改变 id。
    count = db.scalar(select(func.count()).select_from(stmt.subquery()))
    records = [
        dict(r)
        for r in db.execute(stmt.order_by(parts.c.id.desc()).offset(offset).limit(limit)).mappings()
    ]
    # 这里已经限定为一个工位，故可用 pid 作为字典键。字典与 records 引用同一批行对象。
    mapped = {r["pid"]: r for r in records}
    for r in records:
        # 先补齐前端固定使用的字段。还未上传素材的视角使用空地址，图片计数只统计六面图。
        r.update(
            time=r["create_time"],
            pics=0,
            photo_sources={},
            boxes=len(r["defects"]),
            model=False,
            model_3d="",
            view_file="",
            report="",
        )
        for side in SIDES:
            r["pic_" + side] = ""
    if mapped:
        # 用一次 IN 查询取回本页全部素材元数据，避免为每件零件再逐一发起 SQL 查询。
        for a in db.execute(
            select(assets).where(assets.c.station == station, assets.c.pid.in_(list(mapped)))
        ).mappings():
            row = mapped[a["pid"]]
            # 仅在看板内部保留同一查询快照的素材版本，不把对象存储路径发给浏览器。
            if model_sources is not None and a["side"] in (*SIDES, "model"):
                model_sources.setdefault(a["pid"], {})[a["side"]] = dict(a)
            # 给浏览器的是受权限控制的 API 地址。v 取摘要前缀，内容改变后可切换缓存版本。
            url = asset_url(a)
            if a["side"] in SIDES:
                row["pic_" + a["side"]] = url
                row["photo_sources"][a["side"]] = a["camera_id"]
                row["pics"] += 1
            elif a["side"] == "model":
                row.update(model_3d=url, model=True)
            elif a["side"] == "report":
                row["report"] = url
    if not descending:
        # 只反转已取出的这一页。默认看板因此从较早到较晚排列最近一批零件。
        records.reverse()
    return records, count


def stats(db, station):
    """对本站全部零件和今日建档零件分别统计当前判定结果。"""
    result = {}
    for label in ("all", "today"):
        stmt = select(parts.c.state, func.count()).where(parts.c.station == station)
        if label == "today":
            # 按建档日期划分。昨天建档、今天补判的零件影响累计值，不计入今日建档统计。
            stmt = stmt.where(parts.c.create_time.startswith(day()))
        counts = dict(db.execute(stmt.group_by(parts.c.state)).all())
        # state 为 1 表示合格，0 表示不合格，NULL 单列待判。合格率分母只包含已判定件。
        yes, no = counts.get(1, 0), counts.get(0, 0)
        for field, val in [
            ("good", yes),
            ("bad", no),
            ("total", yes + no),
            ("pending", counts.get(None, 0)),
            ("rate", round(100 * yes / (yes + no), 2) if yes + no else 0),
        ]:
            result[field + "_" + label] = val
    return result


def record_camera_minute(db, station, camera_id, received, size, updated, archived):
    """在上传事务内原子累加，避免两次并发写入都用同一个旧计数。minute 是分钟起点的 Unix 秒。"""
    counts = dict(frames=1, updates=int(bool(updated)), archives=int(bool(archived)), image_bytes=size)
    stmt = insert(camera_minutes).values(
        station=station, camera_id=camera_id, minute=int(received) // 60 * 60, **counts
    )
    db.execute(stmt.on_conflict_do_update(
        index_elements=["station", "camera_id", "minute"],
        set_={k: camera_minutes.c[k] + stmt.excluded[k] for k in counts},
    ))


def camera_history(station, camera_id, since, until, limit, offset):
    """按接收分钟倒序返回区间 [since, until) 的统计。无上传的分钟没有记录。"""
    col = camera_minutes.c
    query = select(camera_minutes).where(col.station == station)
    if camera_id:
        query = query.where(col.camera_id == camera_id)
    if since is not None:
        query = query.where(col.minute >= since)
    if until is not None:
        query = query.where(col.minute < until)
    query = query.order_by(col.minute.desc(), col.camera_id).offset(offset).limit(limit + 1)
    with engine.connect() as db:
        rows = db.execute(query).mappings().all()
    return dict(station=station, items=[dict(r) for r in rows[:limit]], has_more=len(rows) > limit)


def camera_snapshots(station, names):
    """同一条查询只读总览所选的相机。独立加上工位条件，避免同名相机跨工位串图。"""
    stmt = select(cameras.c.camera_id, cameras.c.preview, cameras.c.received).where(
        cameras.c.station == station, cameras.c.camera_id.in_(names)
    )
    with engine.connect() as db:
        return {r["camera_id"]: r for r in db.execute(stmt).mappings()}


def camera_meta(db, station):
    """列出本工位各路相机的时间、最近关联零件和按需取图的地址。"""
    now = time.time()
    result = []
    # 这里只查元数据，避免每次刷新看板都从数据库加载所有相机的 JPEG 字节。
    for row in db.execute(
        select(cameras.c.camera_id, cameras.c.captured, cameras.c.received, cameras.c.side, cameras.c.pid)
        .where(cameras.c.station == station)
        .order_by(cameras.c.camera_id)
    ).mappings():
        # 以服务端最近写入该路预览的接收时刻判断在线。30 秒内有更新即可，未直接探测硬件。
        age = max(0, now - row["received"])
        result.append(
            dict(
                **row,
                online=age <= 30,
                age_s=int(age),
                url=f"/api/cameras/{row['camera_id']}/latest?v={int(row['received']*1000000)}",
            )
        )
    return result


def live_cameras(station):
    """高频刷新只查一遍相机元数据，不加载预览图、工件或统计表。"""
    with engine.connect() as db:
        return camera_meta(db, station)


def publish_photo_model(station, pid, source, key, size, marker):
    """原子核对六张照片和原模型。运算期间有人重拍或上传手工模型时放弃过期结果。"""
    with engine.begin() as db:
        if db.dialect.name == "sqlite":
            # 先取得写锁再读，避免版本比较和模型写入之间插入另一笔照片事务。
            db.exec_driver_sql("BEGIN IMMEDIATE")
        stmt = select(assets).where(
            assets.c.station == station, assets.c.pid == pid, assets.c.side.in_((*SIDES, "model"))
        ).order_by(assets.c.id).with_for_update()
        current = {a["side"]: dict(a) for a in db.execute(stmt).mappings()}
        if current != source:
            return False
        # 模型尚不存在时也必须使用仅插入的条件写入，不能覆盖同时上传的 CAD。
        return put_asset(db, station, pid, "model", key, "model/gltf-binary", size, time.time(),
                         camera_id=marker, expected=current.get("model", {}))


def data(station, pid=None, limit=100, *, model_sources=None):
    """组合一次看板请求所需的零件、统计、相机和传感器数据。

    多条查询复用一条连接。并发更新期间，各查询可见的数据取决于数据库隔离级别，
    因此浏览器获得的是供展示使用的汇总，不能据此证明各传感器在同一时刻采样。
    """
    now = time.time()
    with engine.connect() as db:
        rows, count = list_parts(db, station, limit=limit, model_sources=model_sources)
        if pid and not any(p["pid"] == pid for p in rows):
            # 从详情链接打开旧零件时追加一次精确查询，最多多返回一件，总记录数保持不变。
            rows = list_parts(db, station, pid=pid, limit=1, model_sources=model_sources)[0] + rows
        sensors = {}
        for row in db.execute(select(last_values).where(last_values.c.station == station)).mappings():
            # 各指标的来源和时间可以不同。保留最后一个值，用 online、age_s 表示是否过期。
            age = max(0, now - row["received"])
            sensors[row["metric"]] = dict(
                value=row["value"],
                age_s=int(age),
                device_id=row["device_id"],
                online=age <= 30,
                captured_at=row["captured"],
            )
        return dict(
            station=station,
            stat=stats(db, station),
            part_list=rows,
            total_records=count,
            cameras=camera_meta(db, station),
            sensors=sensors,
            server_time=stamp(),
        )


def snapshot(station, camera_id=None):
    """查找本站指定相机的预览记录。省略相机编号时选择接收时间最近的一路。"""
    stmt = select(cameras).where(cameras.c.station == station)
    if camera_id:
        stmt = stmt.where(cameras.c.camera_id == camera_id)
    with engine.connect() as db:
        # 返回值包含数据库中的 JPEG 预览。没有记录时 first() 返回 None，由调用方判断时效。
        return db.execute(stmt.order_by(cameras.c.received.desc()).limit(1)).mappings().first()


def telemetry_history(station, limit, before_id, device_id):
    """按记录编号倒序分页读取传感上报历史，可进一步筛选设备。"""
    stmt = select(readings).where(readings.c.station == station)
    if before_id:
        # 下一页传上一页末行 id，严格小于可避免重复返回边界行。记录顺序可能与采集时间不同。
        stmt = stmt.where(readings.c.id < before_id)
    if device_id:
        stmt = stmt.where(readings.c.device_id == device_id)
    with engine.connect() as db:
        return dict(
            station=station,
            items=[
                dict(r) for r in db.execute(stmt.order_by(readings.c.id.desc()).limit(limit)).mappings()
            ],
        )


def search(station, **criteria):
    """为无需复用连接的调用方打开一次查询连接，把筛选条件交给 list_parts。"""
    with engine.connect() as db:
        return list_parts(db, station, **criteria)


def asset_by_id(station, asset_id):
    """用工位和素材主键共同查找归档索引，避免仅凭一个素材编号跨工位读取文件。"""
    with engine.connect() as db:
        return (
            db.execute(select(assets).where(assets.c.id == asset_id, assets.c.station == station))
            .mappings()
            .first()
        )


def revision(station):
    """取本站当前可见的最大事件编号，作为新订阅的起始位置。没有事件时返回 0。"""
    with engine.connect() as db:
        return db.scalar(select(func.max(events.c.id)).where(events.c.station == station)) or 0


def after(station, last):
    """按编号递增读取游标后的至多 100 条本站事件，供 SSE 控制器分批推送。"""
    # 事件编号在各工位之间共享，存在间隔很正常。编号也未承诺并发事务的提交顺序。
    # 客户端可通过 data 重新获取当前状态，避免依赖事件流重建全部历史。
    with engine.connect() as db:
        return (
            db.execute(
                select(events)
                .where(events.c.station == station, events.c.id > last)
                .order_by(events.c.id)
                .limit(100)
            )
            .mappings()
            .all()
        )


def export_parts(station):
    """按内部编号逐行产出本站零件记录，供控制器生成 CSV。"""
    # yield 期间连接仍被占用。迭代结束或生成器关闭时才退出 with，归还数据库连接。
    with engine.connect() as db:
        for p in db.execute(
            select(parts).where(parts.c.station == station).order_by(parts.c.id)
        ).mappings():
            yield p
