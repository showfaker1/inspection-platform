"""接收相机图片、模型和报告，协调校验、存储及数据库更新。

本模块对应 Java MVC 的 Service。控制器先校验设备令牌或登录会话，并确定可访问
的工位。服务层决定保存哪些内容，Repository 负责将预览、素材索引和事件写入数据库。
相机预览只保留每路最新帧，零件原图按工位、零件编号和视角建立独立的归档索引。
"""

import io, time, json, re, struct, hashlib
from pathlib import Path
from fastapi import HTTPException
from PIL import Image, ImageOps
from ..repositories import inspections as repo
from ..infrastructure.database import engine, upsert
from ..infrastructure.objects import save, store
from ..models.tables import cameras
from ..models.contracts import ID, SIDES
from . import capture


def image_info(body, *, full=False):
    """解码 JPEG 或 PNG，返回原始图片类型和已纠正方向的 JPEG 预览字节。"""
    # 压缩文件大小和解码后的像素数分别限制。小文件解压后也可能占用大量内存。
    if not body or len(body) > 8 * 1024**2:
        raise HTTPException(413, "图片需要在 8 MiB 以内")
    try:
        with Image.open(io.BytesIO(body), formats=("JPEG", "PNG")) as img:
            if img.width * img.height > 24000000 or img.width < 2 or img.height < 2:
                raise ValueError()
            mime = Image.MIME[img.format]
            if full and (img.format != "JPEG" or (img.width <= 960 and img.height <= 600)):
                raise HTTPException(422, "抓拍需要超出预览尺寸的原始 JPEG，请检查相机分辨率")
            size = img.size
            # Image.open 先读文件头，load 才真正解码像素。此处可提前发现部分截断数据。
            img.load()
            # 常见工业相机不带旋转信息。原地纠正方向，避免复制一整张 2000 万像素的图。
            ImageOps.exif_transpose(img, in_place=True)
            # 保持宽高比，把预览限制在 960×600 范围内。原始 body 仍可按原样归档。
            img.thumbnail((960, 600))
            # Mono8 的单通道可直接写灰度 JPEG，彩色图只在格式不支持时转换缩略图。
            thumb = img if img.mode in ("L", "RGB") else img.convert("RGB")
            result = io.BytesIO()
            thumb.save(result, format="JPEG", quality=85)
            return (mime, result.getvalue(), size) if full else (mime, result.getvalue())
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, "需要可以解码的 JPEG 或 PNG 图片，且不超过 2400 万像素") from exc


def ingest(item, raw, *, job=None):
    """处理一帧设备上报，分别返回预览是否更新和该零件视角是否成功关联原图。"""
    # received 使用服务端接收时刻，captured 优先使用设备拍摄时刻。后到的帧可能拍得更早。
    now = time.time()
    ts = item.captured_at.timestamp() if item.captured_at else now
    detail = {}
    if job:
        job.check()
        if job.previous_received is not None and now <= job.previous_received:
            raise HTTPException(409, "相机画面尚未更新，请等待下一帧再拍摄")
        if item.captured_at and job.preview_time is not None and ts <= job.preview_time:
            raise HTTPException(409, "原图必须来自接到抓拍请求后的新帧")
        mime, preview, size = image_info(raw, full=True)
        detail.update(width=size[0], height=size[1], received=now, full_resolution=True)
    else:
        mime, preview = image_info(raw)
    # Frame 数据模型要求 pid 与 side 成对出现。只做预览时不会为每帧保存原图。
    # 外部文件写入先完成，可缩短数据库事务。后续事务回滚时，已保存的对象仍可能存在。
    key = save(item.station, raw, mime) if item.pid else None
    with engine.begin() as db:
        if job:
            job.check()
        # 同一工位的同一相机只有一行预览。按 captured 比较，旧帧不能覆盖更新的画面。
        changed = upsert(
            db,
            cameras,
            dict(
                station=item.station,
                camera_id=item.camera_id,
                pid=item.pid,
                side=item.side,
                preview=preview,
                captured=ts,
                received=now,
            ),
            ["station", "camera_id"],
            clock="captured",
        )
        if changed:
            repo.emit(db, item.station, "frame", camera_id=item.camera_id, pid=item.pid, side=item.side)
        elif job:
            raise HTTPException(409, "相机已有更新帧，请重新拍摄")
        archived = False
        if key:
            # 两次比较的唯一键不同。例如 A 件的迟到照片仍可补齐 A 的缺面，
            # 同一台相机的预览则可以继续显示拍摄时间更新的 B 件。
            archived = repo.put_asset(
                db, item.station, item.pid, item.side, key, mime, len(raw), ts, item.camera_id, item.name,
                expected=job.expected if job else None,
            )
            if job:
                if not archived:
                    raise HTTPException(409, "该视角的照片已变化，请刷新后重新确认")
                detail["asset_url"] = repo.asset_url(repo.asset_at(db, item.station, item.pid, item.side))
        # 迟到帧可能未更新画面，但仍计入接收量。计数与预览、素材和通知共同提交或回滚。
        repo.record_camera_minute(db, item.station, item.camera_id, now, len(raw), changed, archived)
        if job:
            job.check()
    # 到达这里时数据库事务已提交。ok 代表请求处理完成，两个布尔值描述实际写入结果。
    return dict(
        ok=True,
        station=item.station,
        pid=item.pid,
        camera_id=item.camera_id,
        side=item.side,
        preview_updated=bool(changed),
        archived=archived,
        **detail,
    )


def expected_version(station, pid, side, expected_asset):
    """核对相对地址（包含 ?v=），将用户看到的版本一直保留到实际写入，空字典表示预期无记录。"""
    if expected_asset is None:
        return None
    with engine.connect() as db:
        expected = repo.asset_at(db, station, pid, side) or {}
    if repo.asset_url(expected) != expected_asset:
        raise HTTPException(409, "该视角的照片已变化，请刷新后重新确认")
    return expected


def accept_original(item, raw, ticket):
    """原图只能提交到任务锁定的目标。提交或回滚完成后通知正在等待的浏览器。"""
    job = capture.claim(item.station, item.camera_id, ticket)
    try:
        item = item.model_copy(update={"pid": job.pid, "side": job.side, "name": ""})
        result = ingest(item, raw, job=job)
    except HTTPException as exc:
        capture.finish(job, HTTPException(exc.status_code, exc.detail))
        raise
    except Exception:
        capture.finish(job, HTTPException(502, "原图保存失败，请检查存储和数据库"))
        raise
    capture.finish(job, result)
    return result


def snapshot(station, pid, side, camera_id, *, expected_asset=None, previous_received=None):
    """复制压缩预览 JPEG 到指定视角，可要求画面更新且目标保持用户确认时的状态。"""
    # repo.snapshot 读取数据库，无需向相机发拍照指令。未指定相机时取本站最近收到的一路。
    r = repo.snapshot(station, camera_id)
    # 新鲜度根据服务器接收时间计算。超时或缺帧时返回 409，调用方可以等待预览刷新。
    if not r or time.time() - r["received"] > 30:
        raise HTTPException(409, "相机缺少近 30 秒内的画面")
    if previous_received is not None and r["received"] <= previous_received:
        raise HTTPException(409, "相机画面尚未更新，请等待下一帧再拍摄")
    expected = expected_version(station, pid, side, expected_asset)
    b = r["preview"]
    key = save(station, b, "image/jpeg")
    with engine.begin() as db:
        # 使用本次存档的服务端时刻参与视角更新。读取后相机即使换帧，保存的仍是刚取出的 b。
        changed = repo.put_asset(
            db, station, pid, side, key, "image/jpeg", len(b), time.time(), r["camera_id"],
            expected=expected,
        )
        if not changed and expected is not None:
            raise HTTPException(409, "该视角的照片已变化，请刷新后重新确认")
        url = repo.asset_url(repo.asset_at(db, station, pid, side))
    return dict(ok=changed, side=side, pid=pid, camera_id=r["camera_id"], received=r["received"], asset_url=url)


def classify(filename, body, pid):
    """从上传参数、文件名与实际内容识别零件编号、素材用途和 MIME 类型。"""
    stem = Path(filename).stem
    ext = Path(filename).suffix.lower()
    if not pid:
        # 显式编号优先。缺省时把 P-01_front.jpg 解析为 P-01，也兼容数字开头的旧命名。
        pid = re.split(
            r"[_ \-](?:front|back|left|right|top|bottom|model|report|正面|背面|左面|右面|顶面|底面)",
            stem,
            flags=re.I,
        )[0]
        if pid == stem and re.match(r"^\d+", stem):
            pid = re.match(r"^\d+", stem)[0]
    if not pid or not re.fullmatch(ID, pid):
        raise HTTPException(422, "名称应以零件编号开头，如 1003_front.jpg")
    # 所有上传文件先受 32 MiB 限制。图片随后还会经过 image_info 的 8 MiB 限制。
    if not 0 < len(body) <= 32 * 1024**2:
        raise HTTPException(413, "单个文件上限为 32 MiB")
    if ext == ".pdf":
        # 此处仅检查 PDF 文件头，文档页内容和内部结构没有在这里解析。
        if not body.startswith(b"%PDF-"):
            raise HTTPException(422, "PDF 内容错误")
        return pid, "report", "application/pdf"
    if ext in (".glb", ".gltf"):
        try:
            if ext == ".glb":
                # GLB 前 12 字节是标识、版本和总长度。紧随其后的块头记录 JSON 长度与类型。
                if struct.unpack_from("<4sII", body) != (b"glTF", 2, len(body)) or body[16:20] != b"JSON":
                    raise ValueError()
                data = json.loads(body[20 : 20 + int.from_bytes(body[12:16], "little")])
            else:
                data = json.loads(body)
            if data["asset"]["version"] != "2.0":
                raise ValueError()
            # 检查缓冲区与图片的 URI。允许内嵌数据或 GLB 内置二进制块，避免依赖额外资源。
            # 这里覆盖版本和主要资源引用，几何数据是否能正确渲染仍由模型加载器判断。
            for x in data.get("buffers", []) + data.get("images", []):
                if x.get("uri") and not x["uri"].startswith("data:"):
                    raise ValueError()
        except Exception as e:
            raise HTTPException(422, "请使用自包含的 glTF 2.0 或 GLB") from e
        return pid, "model", "model/gltf-binary" if ext == ".glb" else "model/gltf+json"
    mime, _ = image_info(body)
    # 尽量只在编号之后识别视角，避免编号本身含有 left、top 等字样时误判。
    suffix = stem[len(pid) :] if stem.startswith(pid) else stem
    for key, cn in zip(SIDES, ("正", "背", "左", "右", "顶", "底")):
        if key in suffix.lower() or cn in suffix:
            return pid, key, mime
    raise HTTPException(422, "图片名称没有标识视角")


def upload(station, filename, raw, pid):
    """归档单个手工上传的文件或设备模型，复用相机图片的素材索引规则。"""
    pid, side, mime = classify(filename, raw, pid)
    # 文件名用于分类和返回上传反馈，实际存储键由内容摘要生成。
    key = save(station, raw, mime)
    # 每次调用有自己的数据库事务。批量上传时，前面已提交的文件不会随下一项失败而回滚。
    with engine.begin() as db:
        repo.put_asset(db, station, pid, side, key, mime, len(raw), time.time())
    return dict(ok=True, pid=pid, side=side, file=filename)


def load_asset(a):
    """读取已通过工位检查的素材记录，核对文件长度和 SHA-256 后返回字节。"""
    # 调用方先按 station 与素材 id 查询索引，此处只接受索引中的对象键。
    try:
        data = store.read(a["object_key"])
    except FileNotFoundError:
        raise HTTPException(404, "归档文件不存在") from None
    # 对象键最后一段采用 摘要.扩展名 的形式。长度正常也要核对内容，防止交付同长度的损坏文件。
    if (
        len(data) != a["size"]
        or hashlib.sha256(data).hexdigest() != a["object_key"].split("/")[-1].split(".")[0]
    ):
        raise HTTPException(502, "归档文件完整性校验失败")
    return data
