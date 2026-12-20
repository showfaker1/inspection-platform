"""设备数据和实时看板的 HTTP 控制器。装饰器把方法和 URL 绑定到下方函数。

设备写入由 authorize 检查 Bearer 令牌，网页登录权限从 Session 读取。
共享查询通过 scope 选择鉴权方式。复杂的图像处理交给 ingestion，
部分读写直接交给 inspections 仓储，流式响应的生命周期由本模块负责。
"""

import asyncio, time, secrets, json, re, io, os, csv
from fastapi import APIRouter, HTTPException, Request, UploadFile, File, Form, Query
from fastapi.responses import Response, StreamingResponse
from fastapi.concurrency import run_in_threadpool
from .. import settings as cfg
from ..services.auth import user_for
from ..services import ingestion, camera_view, capture, photo_models
from ..models.contracts import Frame, Telemetry, Result, Annotation, Code, Side, ID
from ..repositories import inspections as repo

router = APIRouter()
# 配置的键是工位，值是该工位的设备令牌。导入时统一校验格式，防止有误的配置悄悄生效。
keys = json.loads(os.getenv("INSPECT_STATION_TOKENS", "{}"))
if not isinstance(keys, dict) or any(
    not re.fullmatch(ID, k)
    or not isinstance(v, str)
    or len(v) < 24
    or not v.isascii()
    or not v.isprintable()
    or " " in v
    for k, v in keys.items()
):
    raise RuntimeError("Invalid INSPECT_STATION_TOKENS")
# 如果附加工位映射已包含默认工位，则保留映射中的配置。不同工位不能共用同一令牌。
keys.setdefault(cfg.DEVICE_STATION, cfg.TOKEN)
if len(set(keys.values())) != len(keys):
    raise RuntimeError("Use distinct station tokens")
if cfg.DUAL and set(keys.values()).intersection(cfg.DUAL_TOKENS.values()):
    raise RuntimeError("旧版工位令牌不能与双站设备共用")


def authorize(request, station):
    """校验令牌是否对应请求中的工位。没有 Bearer 头返回 401，工位无匹配令牌或令牌错误返回 403。
    默认令牌只对应一个工位，通配符仅用于受控的本机验收环境。
    """
    value = request.headers.get("authorization", "")
    if not value.startswith("Bearer "):
        raise HTTPException(401, "缺少设备凭据")
    actual = value[7:].encode()
    expected = keys.get(station) or keys.get("*")
    # 令牌由配置决定，采用 compare_digest 比较两组字节。
    if not expected or not secrets.compare_digest(actual, expected.encode()):
        raise HTTPException(403, "设备未获该工位授权")


def scope(request):
    """解析当前请求获准访问的工位。携带 Authorization 时走设备分支，否则读取登录会话。
    浏览器即使修改查询参数，也只能访问绑定工位。request.state 仅在当前请求内缓存账号信息。
    """
    hint = request.query_params.get("station")
    if request.headers.get("authorization"):
        # 设备可在查询参数或 X-Station 中明确工位。两者都省略时按系统默认工位鉴权。
        station = hint or request.headers.get("x-station") or cfg.STATION
        if not re.fullmatch(ID, station):
            raise HTTPException(422, "无效工位")
        authorize(request, station)
        return station
    request.state.user = user_for(request)
    station = request.state.user["station"]
    if hint is not None and hint != station:
        raise HTTPException(403, "禁止跨工位读取")
    return station


@router.post("/api/v1/frames")
def frame(
    request: Request,
    station: str = Form(...),
    camera_id: str = Form(...),
    image: UploadFile = File(...),
    pid: str | None = Form(None),
    side: str | None = Form(None),
    name: str = Form(""),
    captured_at: str | None = Form(None),
    can_capture: bool = Form(False),
    capture_id: str | None = Form(None, max_length=128),
):
    """接收一张 JPEG 或 PNG。省略 pid 与 side 时仅更新预览，同时传入二者才归档。
    文件通过 multipart 传输，其他字段从表单获取。Frame 校验元数据，ingestion.ingest 校验图像并保存。
    """
    authorize(request, station)
    if capture_id is not None:
        # 工件和视角只能由已登录的操作员指定。即使设备额外传入，也不参与任务的目标选择。
        item = Frame(station=station, camera_id=camera_id, captured_at=captured_at)
        return ingestion.accept_original(item, image.file.read(8 * 1024**2 + 1), capture_id)
    item = Frame(
        station=station, camera_id=camera_id, pid=pid, side=side, name=name, captured_at=captured_at
    )
    # 多读一个字节用来识别超限文件，超过 8 MiB 会由业务层拒绝，避免把截断的数据当成完整照片。
    result = ingestion.ingest(item, image.file.read(8 * 1024**2 + 1))
    if result["preview_updated"] and item.pid is None:
        ticket = capture.acknowledge(item, can_capture)
        if ticket:
            result["capture_id"] = ticket
    return result


@router.post("/api/v1/telemetry")
def telemetry(request: Request, item: Telemetry):
    """写入一批传感器读数。FastAPI 先把 JSON 校验成 Telemetry，仓储在事务里写历史、最新值和通知。"""
    authorize(request, item.station)
    repo.put_reading(item)
    return dict(ok=True, station=item.station, device_id=item.device_id)


@router.post("/api/v1/models")
def model(
    request: Request, station: Code = Form(...), pid: Code = Form(...), file: UploadFile = File(...)
):
    """接收自包含的 GLB，按 pid 指定归属。统一构造带 model 后缀的文件名，复用人工上传的模型校验逻辑。"""
    authorize(request, station)
    return ingestion.upload(station, pid + "_model.glb", file.file.read(32 * 1024**2 + 1), pid)


@router.post("/api/v1/results")
def result(request: Request, item: Result):
    """接收已有算法的最终判定，按工位和编号合并。changed 表示数据库是否接受本次写入。
    若送达的判定比已有记录更早，响应可为 ok=true、changed=false。
    """
    authorize(request, item.station)
    return dict(ok=True, station=item.station, pid=item.pid, changed=repo.set_result(item))


@router.get("/api/v1/telemetry")
def history(
    request: Request,
    limit: int = Query(100, ge=1, le=1000),
    before_id: int | None = None,
    device_id: Code | None = None,
):
    """按工位从新到旧取传感历史，可限定设备。下一页传本页最小的 id 作为 before_id。"""
    station = scope(request)
    return repo.telemetry_history(station, limit, before_id, device_id)


@router.get("/api/v1/cameras/live")
def camera_live(request: Request):
    """只取当前工位的预览版本、状态与地址。设备凭据沿用 /api/data 的实体相机视图。"""
    station = scope(request)
    data = dict(station=station, cameras=repo.live_cameras(station))
    capture.describe(data)
    camera_view.for_board(data, include_groups=hasattr(request.state, "user"))
    return data


@router.get("/api/v1/cameras/history")
def camera_history(
    request: Request, camera_id: Code | None = None,
    since: int | None = Query(None, ge=0, le=253402300799),
    until: int | None = Query(None, ge=0, le=253402300799),
    limit: int = Query(120, ge=1, le=1440), offset: int = Query(0, ge=0, le=2147483647),
):
    """查询实体相机的分钟统计。起止为 Unix 秒，按分钟起点过滤，含起点不含终点。"""
    station = scope(request)
    if since is not None and until is not None and since >= until:
        raise HTTPException(422, "结束时间须晚于开始时间")
    return repo.camera_history(station, camera_id, since, until, limit, offset)


@router.get("/api/data")
def board(request: Request, pid: Code | None = None):
    """返回一次大屏快照，包含统计、零件、图片地址、相机和传感器。
    选中较早的 pid 时仓储会补查。账号名只在浏览器 Session 分支中提供。
    """
    station = scope(request)
    sources = {}
    data = repo.data(station, pid=pid, model_sources=sources)
    photo_models.describe(data, sources, pid, schedule=hasattr(request.state, "user"))
    capture.describe(data)
    data["demo"] = cfg.DEMO
    if hasattr(request.state, "user"):
        data["username"] = request.state.user["username"]
        # 只为浏览器补充总览。使用令牌读取的算法和采集软件继续只看到实体相机。
        camera_view.for_board(data)
    return data


@router.get("/api/v1/parts")
def part_list(request: Request, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    """按内部 id 倒序分页，total 是当前工位的匹配总数，items 仅包含当前页。"""
    station = scope(request)
    rows, n = repo.search(station, limit=limit, offset=offset, descending=True)
    return dict(ok=True, station=station, items=rows, total=n)


@router.get("/api/v1/parts/{pid}")
def part(request: Request, pid: Code):
    """读取一个工件及其素材地址。编号必须与已授权工位同时匹配。"""
    station = scope(request)
    rows, _ = repo.search(station, pid=pid)
    if not rows:
        raise HTTPException(404, "零件不存在")
    return rows[0]


@router.post("/api/defects")
def defects(request: Request, item: Annotation):
    """人工复核会整体保存此零件的缺陷框列表。兼容旧页面的数字 pid，写入前统一转为字符串。"""
    station = user_for(request)["station"]
    repo.annotate(station, str(item.pid), [b.model_dump() for b in item.boxes])
    return dict(ok=True, count=len(item.boxes))


@router.post("/api/upload")
def upload(request: Request, file: list[UploadFile] = File(...), pid: Code | None = Form(None)):
    """处理网页批量上传。每个文件独立校验和保存，返回的 results 中逐项报告可处理的业务错误。
    一次提交中已有文件成功时，另一个文件校验失败不会撤销先前的成功项。
    """
    station = user_for(request)["station"]
    # 24 是每次提交的文件个数上限。网关另有限制整个请求体大小的检查。
    if len(file) > 24:
        raise HTTPException(413, "每批至多 24 个文件")
    results = []
    for f in file:
        # 只保留末尾的文件名参与识别。实际落盘使用由服务端计算的内容摘要。
        filename = (f.filename or "").replace("\\", "/").split("/")[-1][:160]
        if any(c in filename for c in '<>"&'):
            results.append(dict(file="无效文件名", ok=False, error="请重命名后上传"))
            continue
        try:
            results.append(ingestion.upload(station, filename, f.file.read(32 * 1024**2 + 1), pid))
        except HTTPException as err:
            results.append(dict(file=filename, ok=False, error=err.detail))
    return dict(ok=True, results=results)


@router.get("/api/assets/{asset_id}")
def asset(request: Request, asset_id: int):
    """按工位和素材 id 查询索引，经过权限检查后才判断缓存。客户端只需提供 id，无需持有 OSS 密钥。"""
    station = scope(request)
    a = repo.asset_by_id(station, asset_id)
    if not a:
        raise HTTPException(404, "未找到素材")
    tag = '"' + a["object_key"].split("/")[-1] + '"'
    headers = {"Cache-Control": "private, no-cache", "ETag": tag, "X-Content-Type-Options": "nosniff"}
    # ETag 来自内容摘要。版本一致返回 304，浏览器复用已缓存的媒体字节。
    if request.headers.get("if-none-match") == tag:
        return Response(status_code=304, headers=headers)
    data = ingestion.load_asset(a)
    return Response(data, media_type=a["mime"], headers=headers)


@router.get("/api/cameras/{camera_id}/latest")
def latest(request: Request, camera_id: camera_view.View):
    """从相机表读取最新的预览 JPEG。即使设备已离线，最后一帧仍可查看，在线状态要看快照中的 online。"""
    snap = camera_view.preview(scope(request), camera_id)
    if not snap:
        raise HTTPException(404, "无图像")
    return Response(snap["preview"], media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.post("/camera/on")
def camera_on(request: Request, camera_id: camera_view.View | None = None):
    """检查最近 30 秒是否收到画面。此操作只决定浏览器能否打开预览，不向硬件发送开机命令。"""
    r = camera_view.preview(user_for(request)["station"], camera_id)
    online = bool(r and time.time() - r["received"] <= 30)
    return dict(ok=online, status=dict(running=online, error="" if online else "尚未收到实时画面"))


@router.post("/camera/off")
def camera_off(request: Request):
    """验证登录身份后确认关闭请求。断开图像流由浏览器完成，采集进程仍可继续上传。"""
    user_for(request)
    return dict(ok=True)


@router.post("/camera/snapshot")
async def snapshot(
    request: Request, pid: Code = Form(...), side: Side = Form(...),
    camera_id: camera_view.View | None = Form(None),
    station: Code | None = Form(None),
    expected_asset: str | None = Form(None, max_length=256),
    previous_received: float | None = Form(None, ge=0, allow_inf_nan=False),
    full_resolution: bool = Form(False),
):
    """保存指定相机的最新预览。expected_asset 传空串只允许新增，传现有 pic_* 地址才允许替换。"""
    current = (await run_in_threadpool(user_for, request))["station"]
    # FastAPI 可能把空文本表单值转换成默认值 None。检查原表单，区分“确认空位”和旧版未传字段。
    form = await request.form()
    keys = ("station", "pid", "side", "camera_id", "expected_asset", "previous_received", "full_resolution")
    if any(len(form.getlist(k)) > 1 for k in keys):
        raise HTTPException(422, "抓拍参数不允许重复")
    if "station" in form and station != current:
        raise HTTPException(403, "登录工位已变化，请刷新看板")
    if "expected_asset" in form and expected_asset is None:
        expected_asset = ""
    if camera_view.virtual(camera_id):
        raise HTTPException(409, "请先选择一台实体相机，再保存该视角的照片")
    if not camera_id and (expected_asset is not None or previous_received is not None or full_resolution):
        raise HTTPException(422, "请先选择一台实体相机")
    if full_resolution:
        expected = await run_in_threadpool(ingestion.expected_version, current, pid, side, expected_asset)
        return await capture.request(current, camera_id, pid, side, expected, previous_received)
    return await run_in_threadpool(
        ingestion.snapshot, current, pid, side, camera_id,
        expected_asset=expected_asset, previous_received=previous_received,
    )


async def valid(request, station):
    """长连接每轮重新校验授权。用户退出或会话过期后，让流式生成器自然结束。"""
    try:
        return await run_in_threadpool(scope, request) == station
    except HTTPException:
        return False


@router.get("/video_feed")
async def stream(request: Request, camera_id: camera_view.View | None = None):
    """以 MJPEG 格式返回相机预览。同步的数据库调用放到线程池，避免在等待 SQL 时阻塞事件循环。"""
    station = await run_in_threadpool(scope, request)

    async def frames():
        """每轮只发送变化的帧，按 multipart 的 boundary 分隔。浏览器断开、授权失效或设备离线时停止。"""
        sent = None
        while not await request.is_disconnected():
            if not await valid(request, station):
                break
            shot = await run_in_threadpool(camera_view.preview, station, camera_id)
            if not shot or time.time() - shot["received"] > 30:
                break
            # 这里基于服务器接收时间抑制重复画面，采集端的预览帧率仍决定可见更新频率。
            version = shot.get("revision", shot["received"])
            if version != sent:
                sent = version
                raw = shot["preview"]
                yield b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(
                    len(raw)
                ).encode() + b"\r\n\r\n" + raw + b"\r\n"
            await asyncio.sleep(0.35)

    return StreamingResponse(
        frames(),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.get("/api/v1/events")
async def changes(request: Request):
    """服务端发送事件（SSE）订阅入口。初次从本工位当前最新事件之后开始，重连时尝试沿用浏览器游标。
    浏览器收到事件后重新取 /api/data，长期历史从业务表查询。
    """
    station = await run_in_threadpool(scope, request)
    # 首连不回放全部历史。游标需为小于 10 位的数字，否则从最新 id 开始。
    last = request.headers.get("last-event-id", "")
    start = (
        int(last)
        if last.isdigit() and len(last) < 10
        else await run_in_threadpool(repo.revision, station)
    )

    async def subscribe():
        """读取游标之后的事件，按 SSE 格式输出 id 和 JSON。冒号开头的是注释心跳，不触发页面业务回调。"""
        key = start
        pulse = time.monotonic()
        yield ": connected\n\n"
        while not await request.is_disconnected():
            if not await valid(request, station):
                break
            # 每次按 id 顺序取一批已提交事件，读完即归还数据库连接。等待期间不占用事务。
            rows = await run_in_threadpool(repo.after, station, key)
            for row in rows:
                key = row["id"]
                # 双站追溯仅发给已登录操作员，不向旧采集令牌披露零件号和任务号。
                # 内部游标仍推进，避免连续读取同一批被过滤的记录。
                if row["kind"] == "dual" and request.headers.get("authorization"):
                    continue
                data = json.dumps(
                    dict(kind=row["kind"], station=station, **row["payload"]), ensure_ascii=False
                )
                yield f"id: {key}\ndata: {data}\n\n"
            # 每约 12 秒发送一次心跳，减少空闲连接被中间代理断开的情况。
            if time.monotonic() - pulse > 12:
                yield ": keep-alive\n\n"
                pulse = time.monotonic()
            await asyncio.sleep(0.35)

    return StreamingResponse(
        subscribe(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.get("/export.csv")
def export(request: Request):
    """导出登录工位的全部零件记录，顺序由仓储决定。文件名从已授权的工位编号生成。"""
    station = user_for(request)["station"]

    def chunks():
        """先发 UTF-8 BOM 与表头，再复用内存缓冲区逐行发送。csv.writer 处理引号、逗号和换行。"""
        yield b"\xef\xbb\xbf"
        s = io.StringIO()
        writer = csv.writer(s)
        writer.writerow(["编号", "名称", "判定", "检测数据", "缺陷", "时间"])
        yield s.getvalue().encode()
        for p in repo.export_parts(station):
            s.seek(0)
            s.truncate()
            fields = [
                p["pid"],
                p["name"],
                {0: "不合格", 1: "合格", None: "待判定"}[p["state"]],
                p["test_data"],
                p["defect_info"],
                p["create_time"],
            ]
            # 可能被表格软件解释为公式的字段加前导单引号，保留文字含义。
            writer.writerow(
                ["'" + v if v.lstrip().startswith(("=", "+", "-", "@")) else v for v in fields]
            )
            yield s.getvalue().encode()

    return StreamingResponse(
        chunks(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{station}.csv"'},
    )
