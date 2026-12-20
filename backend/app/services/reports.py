"""按工位生成报告和手动备份。ZIP 数据集仅包含显式列入的业务表。

这是报告和导出业务的 Service。调用方 controllers/reports.py 先核验浏览器会话、
工位和管理员权限。本模块继续用工位限制数据库查询、对象标识与备份目录。
零件查询复用 repositories/inspections.py。跨表快照、空间统计等查询在这里直接
通过 SQLAlchemy Core 完成，素材字节由 infrastructure/objects.py 的存储适配器读取。

阅读单件报告可从 report 开始。若该零件已经上传 PDF，就读取归档附件。否则由
_pdf 组装报告，_View 绘制一张视图上的标注。阅读工位备份可从 create_backup
开始。_write_archive 先导出 JSON，再按内容摘要去重并写入素材，最后发布完整 ZIP。

手动导出只包含工位业务数据和已归档素材，不包含账号、会话或相机实时预览。
本模块不负责定时调度、旧备份清理或从 ZIP 恢复数据库。
"""

import hashlib
import io
import json
import os
import re
import secrets
import tempfile
import zipfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

import sqlalchemy as sa
from fastapi import HTTPException
from PIL import Image, ImageOps
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.platypus import Flowable, Paragraph, SimpleDocTemplate, Table, TableStyle

from .. import settings as cfg
from ..infrastructure.database import engine, sqlite
from ..infrastructure.objects import store, storage_path
from ..models.contracts import ID, SIDES
from ..models import dual
from ..models.tables import parts, assets, staff, readings, last_values, cameras, camera_minutes
from ..repositories import inspections as repo

# 注册中文 CID 字体供 ReportLab 使用。后续段落和画布都按同一个字体名绘制中文。
_FONT = "STSong-Light"
pdfmetrics.registerFont(UnicodeCIDFont(_FONT))
# 与上传接口共用 SIDES 的顺序，保证图片、标注和视图标题使用相同的面别。
_VIEWS = dict(zip(SIDES, ("正面", "背面", "左面", "右面", "顶面", "底面")))
_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "application/pdf": "pdf",
    "model/gltf-binary": "glb",
    "model/gltf+json": "gltf",
}
# 列出和下载文件时复用同一命名规则。尚未完成的 .tmp 文件不会匹配。
_ARCHIVE = re.compile(r"inspection_[0-9]{8}_[0-9]{6}_[a-f0-9]{16}\.zip")


@contextmanager
def _snapshot():
    """为一次报告或备份提供一致的数据库读取视图。

    调用者使用 with _snapshot() as db。yield 将连接交给调用方，离开 with 后
    释放连接并结束只读事务。比如另一个请求正在更换照片时，导出过程需要读到
    同一时间点的零件记录和素材引用。远端对象的实际内容另用摘要验证。
    """
    # 同一份导出的业务记录与素材引用须对应同一数据库快照。
    with engine.connect() as db:
        if sqlite:
            # 对 SQLite 显式开启事务，让后续多次 SELECT 共享读取视图。
            db.exec_driver_sql("BEGIN")
        else:
            # PostgreSQL 在执行第一条查询前指定可重复读，避免后续查询读到不同的提交版本。
            db = db.execution_options(isolation_level="REPEATABLE READ")
        yield db


def _asset_name(station, row):
    """核验素材记录与对象路径的对应关系，返回可安全写入 ZIP 的文件名。

    对象存储的路径采用“前缀/工位/摘要前两位/完整摘要.扩展名”。前缀允许多层，
    因此从右侧查找工位。摘要是 SHA-256 的 64 个十六进制字符，扩展名须与 MIME 对应。
    """
    key = row["object_key"]
    segments = key.split("/")
    name = segments[-1]
    ext = _EXT.get(row["mime"])
    # 既检查数据库的 station 列，也检查对象路径里的工位。拒绝空路径段和上级目录等写法。
    if (
        row["station"] != station
        or len(segments) < 4
        or segments[-3] != station
        or any(s in ("", ".", "..") or "\\" in s or ":" in s for s in segments)
        or not re.fullmatch(r"[0-9a-f]{64}\.[a-z]+", name)
        or segments[-2] != name[:2]
        or name[65:] != ext  # 跳过 64 个摘要字符和一个点号。
    ):
        raise HTTPException(502, "归档素材的工位或文件标识无效")
    return name


def _read(station, row):
    """读取一份已归档素材。对象无法取得或与建档信息不符时中止导出并返回 502。"""
    name = _asset_name(station, row)
    try:
        # store 由配置选择本地文件或 OSS，调用者无需分别处理两套读取接口。
        raw = store.read(row["object_key"])
    except Exception as exc:
        raise HTTPException(502, "读取归档素材失败，请检查存储服务") from exc
    # 长度相同也可能内容不同，继续比较摘要，避免把损坏的照片、模型或报告打进备份包。
    if len(raw) != row["size"] or hashlib.sha256(raw).hexdigest() != name[:64]:
        raise HTTPException(502, "素材大小或内容校验失败")
    return raw


class _View(Flowable):
    """保持图像比例，使用与看板一致的左上角归一化标注坐标。

    一个实例代表六面图表格中的一格。Flowable 是 ReportLab 的可排版组件，
    表格决定组件在页面中的位置，然后调用 draw 绘制标题、照片、矩形框和编号。
    marks 中的每个元素都是一对值，分别是报告里的标注序号和该标注的数据。
    """

    def __init__(self, title, raw, marks):
        """准备一个面别的缩略图。未上传该面的照片时保留格子，待绘制时显示占位文字。"""
        super().__init__()
        # PDF 的宽高单位为点，图像解码后的尺寸单位为像素。绘制时再按比例换算。
        self.width, self.height = 159, 133
        self.title, self.marks, self.image = title, marks, None
        if raw:
            try:
                with Image.open(io.BytesIO(raw), formats=("PNG", "JPEG")) as source:
                    # 先限制总像素，再按 EXIF 方向旋转照片并缩小，控制六张图片同时占用的内存。
                    if source.width * source.height > 24_000_000:
                        raise ValueError()
                    img = ImageOps.exif_transpose(source)
                    img.thumbnail((680, 490))
                    self.image = ImageReader(img.convert("RGB"))
            except (ValueError, OSError, Image.DecompressionBombError) as exc:
                raise HTTPException(502, "归档照片无法解码") from exc

    def draw(self):
        """在组件的局部坐标系里绘图。PDF 以左下角为原点，向上为正方向。"""
        c = self.canv
        c.setFont(_FONT, 10)
        c.setFillColor(HexColor("#21465C"))
        c.drawString(1, 119, self.title)
        if self.marks:
            c.drawRightString(self.width - 1, 119, f"{len(self.marks)} 处标注")
        if self.image is None:
            c.setFillColor(HexColor("#758D9B"))
            c.drawCentredString(self.width / 2, 51, "未归档照片")
            return
        iw, ih = self.image.getSize()
        # 上方给面别标题留出空间。选择较小的缩放比例后，图片宽、高都能放入可用区域。
        scale = min(self.width / iw, 109 / ih)
        w, h = iw * scale, ih * scale
        # x、y 是等比缩放后图片左下角的位置。居中产生的边距也要加入标注坐标。
        x, y = (self.width - w) / 2, (109 - h) / 2
        c.drawImage(self.image, x, y, width=w, height=h)
        c.setLineWidth(1.3)
        c.setStrokeColor(HexColor("#D92C33"))
        for number, box in self.marks:
            # 看板的 x、y、w、h 是相对图片宽高的比例。例如 y 为 0.2 时，框顶在
            # 图片上缘下方 20% 处，换到 PDF 坐标后，要从下缘向上走图片高度的 80%。
            left = x + box["x"] * w
            top = y + (1 - box["y"]) * h
            # rect 需要矩形左下角，所以框顶还要减去框高。下面的限位只移动编号标签。
            c.rect(left, top - box["h"] * h, box["w"] * w, box["h"] * h)
            left, top = min(left, self.width - 15), max(top, 10)
            c.setFillColor(HexColor("#D92C33"))
            c.rect(left, top - 10, 15, 10, fill=1, stroke=0)
            c.setFillColor(HexColor("#FFFFFF"))
            c.setFont("Helvetica-Bold", 7)
            c.drawCentredString(left + 7.5, top - 7.5, str(number))


def _pdf(part, media):
    """把一条零件记录及其按面别索引的素材生成为 A4 报告，返回内存中的 PDF 字节。

    ReportLab 负责段落和表格的顺序排版与分页。固定页眉页脚由回调绘制，
    正文只需维护 items 列表。本次按需生成的报告不会写回数据库或对象存储。
    """
    # BytesIO 类似 Java 的 ByteArrayOutputStream，避免每次下载都在服务器上留下文件。
    out = io.BytesIO()
    doc = SimpleDocTemplate(
        out,
        pagesize=A4,
        title="零件检测报告 " + part["pid"],
        leftMargin=31,
        rightMargin=31,
        topMargin=94,
        bottomMargin=52,
    )
    # 整份报告共用一次生成时间，跨页时不重新取时钟。建档和检测判定时间单独展示。
    generated = repo.stamp()
    ink, accent = HexColor("#16334C"), HexColor("#006C79")
    title = ParagraphStyle(
        "section",
        fontName=_FONT,
        fontSize=13,
        leading=18,
        textColor=accent,
        spaceBefore=10,
        spaceAfter=5,
        keepWithNext=True,
    )
    body = ParagraphStyle(
        "body", fontName=_FONT, fontSize=10.5, leading=16, textColor=ink, wordWrap="CJK", spaceAfter=4
    )

    def header(c, document):
        """在每一页绘制零件编号、判定、生成时间、工位和页码。"""
        # 进入和离开回调时成对保存、恢复画布状态，防止正文继承页眉的字体或颜色。
        c.saveState()
        width, height = A4
        c.setFont(_FONT, 19)
        c.setFillColor(ink)
        c.drawString(37, height - 46, "零件检测报告" + ("（模拟数据）" if cfg.DEMO else ""))
        # None 表示仍在等待判定。显式映射三种状态，避免把 None 和数值 0 混为一类。
        c.setFillColor({None: ink, 0: HexColor("#AD2B28"), 1: accent}[part["state"]])
        c.setFont(_FONT, 15)
        c.drawRightString(
            width - 37, height - 46, {None: "待判定", 0: "不合格", 1: "合格"}[part["state"]]
        )
        c.setFillColor(ink)
        pid = "零件编号    " + part["pid"]
        # 先按 10 点字号测量，再将长编号缩放到 320 点宽以内，给右侧生成时间留空间。
        c.setFont(_FONT, min(10, 3200 / pdfmetrics.stringWidth(pid, _FONT, 10)))
        c.drawString(37, height - 69, pid)
        c.setFont(_FONT, 10)
        c.drawRightString(width - 37, height - 69, "生成时间    " + generated)
        c.setStrokeColor(accent)
        c.line(37, height - 81, width - 37, height - 81)
        c.setStrokeColor(HexColor("#CCD9DF"))
        c.line(37, 42, width - 37, 42)
        caption = "检测工位    " + part["station"]
        c.setFont(_FONT, min(9, 3500 / pdfmetrics.stringWidth(caption, _FONT, 10)))
        c.drawString(37, 26, caption)
        c.setFont(_FONT, 9)
        c.drawRightString(width - 37, 26, f"北京时间    /    第 {document.page} 页")
        c.restoreState()

    def line(value):
        """将检测值或人工填写的文本转成段落，只保留这里主动插入的换行标记。"""
        # Paragraph 会解析部分标记语言。先转义输入中的尖括号等字符，再把换行变成 br。
        text = re.sub(r"[\x00-\x08\x0b-\x1f]", " ", value or "未填写")
        return Paragraph(escape(text).replace("\n", "<br/>"), body)

    result_at = repo.stamp(part["result_at"]) if part["result_at"] else "暂无"
    items = [
        line("零件名称    " + part["name"]),
        line(f"建档时间    {part['create_time']}　　　　判定时间    {result_at}"),
        Paragraph("检测数据", title),
        line(part["test_data"]),
        Paragraph("缺陷说明", title),
        line(part["defect_info"]),
        Paragraph("六面照片", title),
    ]
    # 对整件零件的标注统一编号，再按面别筛选。图片中的编号和下面的文字记录一一对应。
    marks = list(enumerate(part["defects"], 1))
    views = [
        _View(
            _VIEWS[side],
            _read(part["station"], media[side]) if side in media else None,
            [(n, b) for n, b in marks if b["side"] == side],
        )
        for side in SIDES
    ]
    # 每行三面。即使缺少某面照片也保留原位置，方便对照不同零件的报告。
    photos = Table([views[:3], views[3:]], colWidths=[173] * 3, hAlign="LEFT")
    photos.setStyle(
        TableStyle(
            [
                ("GRID", (0, 0), (-1, -1), 0.6, HexColor("#CCD9DF")),
                ("BACKGROUND", (0, 0), (-1, -1), HexColor("#F6F9FB")),
            ]
        )
    )
    items += [photos, Paragraph(f"标注记录（{len(marks)} 处）", title)]
    if not marks:
        items.append(line("暂无标注"))
    for n, box in marks:
        items.append(
            line(
                f"{n}.　{_VIEWS[box['side']]}　{box['label']}　"
                f"左 {box['x']:.1%}　上 {box['y']:.1%}　"
                f"宽 {box['w']:.1%}　高 {box['h']:.1%}"
            )
        )
    doc.build(items, onFirstPage=header, onLaterPages=header)
    return out.getvalue()


def report(station, pid):
    """读取本工位零件及素材索引，优先交付已有报告，缺少报告附件时按记录生成。

    如果已有 PDF 但读取或校验失败，向调用方报告异常，避免用临时生成的报告
    掩盖归档文件损坏。没有该零件记录时返回 404。
    """
    with _snapshot() as db:
        rows, _ = repo.list_parts(db, station, pid=pid, limit=1)
        if not rows:
            raise HTTPException(404, "未找到该零件")
        # 同工位、同编号、同面别具有唯一约束，因此可以直接按 side 建立字典。
        # 这里除了六个面别，还可能有 report 或 model 等独立附件。
        media = {
            row["side"]: row
            for row in db.execute(
                sa.select(assets).where(assets.c.station == station, assets.c.pid == pid)
            ).mappings()
        }
    # 读取素材和排版发生在退出数据库快照之后，避免慢速存储长期占用数据库连接。
    if "report" in media:
        raw = _read(station, media["report"])
        if media["report"]["mime"] != "application/pdf" or not raw.startswith(b"%PDF-"):
            raise HTTPException(502, "归档报告格式无效")
        return raw
    return _pdf(rows[0], media)


def _directory(station):
    """根据服务端确认的工位号推导备份目录。这里只返回路径，首次写入时才创建目录。"""
    if not re.fullmatch(ID, station):
        raise HTTPException(400, "工位无效")
    # 工位名区分大小写，Windows 路径通常不区分。使用固定长度摘要隔离目录。
    path = storage_path(cfg.DATA.resolve()) / "backups" / hashlib.sha256(station.encode()).hexdigest()
    # 不接受解析后被符号链接等重定向到其他位置的备份目录。
    if path.resolve() != path:
        raise HTTPException(403, "备份目录无效")
    return path


def _regular(path):
    """供列表和下载共用。只接受符合命名规则、路径未重定向的普通备份文件。"""
    return (
        _ARCHIVE.fullmatch(path.name)
        and not path.is_symlink()
        and path.is_file()
        and path.resolve() == path
    )


def list_backups(station):
    """列出本工位已完成的 ZIP，按最后修改时间从新到旧排列，文件大小以字节计。"""
    rows = []
    for file in _directory(station).glob("*.zip"):
        if _regular(file):
            stat = file.stat()
            rows.append(dict(name=file.name, size=stat.st_size, modified=stat.st_mtime))
    return sorted(rows, key=lambda row: row["modified"], reverse=True)


def download(station, name):
    """从备份名定位文件，返回供 FileResponse 使用的路径。这里不接受用户指定的目录。"""
    filename = name + ".zip"
    # 在拼接路径前对整个文件名做匹配，拒绝目录分隔符、额外后缀等不属于约定的输入。
    if not _ARCHIVE.fullmatch(filename):
        raise HTTPException(404, "备份名称无效")
    path = _directory(station) / filename
    if not _regular(path):
        raise HTTPException(404, "本工位没有此备份")
    return path


def storage_stats(station, backups=None):
    """为数据库页面和备份页面计算本工位的逻辑存储量，容量字段均使用字节。

    db 汇总指定零件字段的文本字节数，不含索引、系统表和其他工位。照片与模型按
    业务引用计数，共用同一份素材时可能重复计入。ZIP 大小来自实际文件。
    调用方可以传入 list_backups 已按时间排好的清单，省去重复扫描目录。
    """
    if backups is None:
        backups = list_backups(station)
    with engine.connect() as db:
        sizes = dict(
            db.execute(
                sa.select(assets.c.side, sa.func.sum(assets.c.size))
                .where(assets.c.station == station)
                .group_by(assets.c.side)
            ).all()
        )
        # 只估算该工位的文本字段，不暴露其他工位或整库的空间信息。
        fields = [
            parts.c.pid,
            parts.c.name,
            parts.c.test_data,
            parts.c.defect_info,
            sa.cast(parts.c.defects, sa.Text),
        ]
        # 中文的字符数与编码字节数不同。SQLite 转二进制后取长度，PostgreSQL 用 octet_length。
        lengths = [
            sa.func.length(sa.cast(c, sa.LargeBinary)) if sqlite else sa.func.octet_length(c)
            for c in fields
        ]
        # 内层 sum 拼出一行内的字段相加表达式，外层 SQL SUM 再合计该工位的所有行。
        size = db.scalar(sa.select(sa.func.sum(sum(lengths))).where(parts.c.station == station))
        # 业务备份包含两站的每次复拍。只累计归档证据，不计预览和缩略图。
        dual_images = db.scalar(sa.select(sa.func.sum(dual.tasks.c.size)).where(
            dual.tasks.c.station == station, dual.tasks.c.object_key.is_not(None)
        ))
        for table, columns in (
            (dual.parts, ("pid", "phase", "disposition_note")),
            (dual.tasks, ("note", "measurements", "error")),
            (dual.events, ("text",)),
        ):
            texts = [sa.func.coalesce(sa.cast(table.c[name], sa.Text), "") for name in columns]
            byte_counts = [sa.func.length(sa.cast(c, sa.LargeBinary)) if sqlite else sa.func.octet_length(c)
                           for c in texts]
            subtotal = db.scalar(sa.select(sa.func.sum(sum(byte_counts))).where(table.c.station == station))
            size = (size or 0) + (subtotal or 0)
    return dict(
        db=int(size or 0),
        imgs=sum(sizes.get(side, 0) for side in SIDES) + (dual_images or 0),
        models=sizes.get("model", 0),
        backups=sum(b["size"] for b in backups),
        backup_count=len(backups),
        last_str=repo.stamp(backups[0]["modified"]) if backups else "暂无",
    )


def _write_archive(archive, station):
    """将本工位业务数据写入 data.json，把不可变素材写入 ZIP 中的 assets 目录。

    先在同一数据库快照内按表分批导出记录，只在内存中保留不同素材的引用。
    退出快照后再逐个读取素材，校验内容并写入压缩包。数据库和对象存储各有
    独立的事务边界，因此依赖素材按摘要命名、写入后内容保持不变这一约定。
    """
    files = {}
    # 显式列出要导出的业务表，避免把账号、密码摘要、登录会话或内部事件表一起导出。
    datasets = (
        ("parts", parts),
        ("staff", staff),
        ("readings", readings),
        ("last_values", last_values),
        ("cameras", cameras),
        ("camera_minutes", camera_minutes),
        ("assets", assets),
    )
    # 创建条目时还不知道 JSON 最终长度，预先使用 ZIP64 格式支持大型导出。
    with _snapshot() as db, archive.open("data.json", "w", force_zip64=True) as dest:

        def emit(obj):
            """序列化一个 JSON 值并直接写入压缩流，保留中文，拒绝非标准的 NaN 和无穷大。"""
            dest.write(
                json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf8")
            )

        # version 表示备份数据结构的版本。导出时间携带时区，demo 标明数据是否来自模拟环境。
        # 有双站记录时增加任务、追溯、设备和零件表。纯旧版工位的备份格式不变。
        has_dual = db.scalar(sa.select(dual.parts.c.id).where(dual.parts.c.station == station).limit(1))
        if has_dual:
            datasets += (("dual_parts", dual.parts), ("dual_tasks", dual.tasks),
                         ("dual_events", dual.events), ("dual_cameras", dual.cameras))
        dest.write(b'{"version":2,"station":' if has_dual else b'{"version":1,"station":')
        emit(station)
        dest.write(b',"demo":')
        emit(cfg.DEMO)
        dest.write(b',"exported_at":')
        emit(datetime.now(repo.CST).isoformat(timespec="seconds"))
        for name, table in datasets:
            dest.write(b',"' + name.encode("ascii") + b'":[')
            # 缩略图和实时预览可以重建。每次采集的原图另按不可变对象键写入 ZIP。
            stmt = sa.select(*(c for c in table.c if c.name not in {"preview", "thumb"}))
            # 每个业务表都单独限定 station，按主键排序。yield_per 控制批量读取的行数。
            stmt = stmt.where(table.c.station == station).order_by(table.c.id)
            for i, row in enumerate(db.execute(stmt.execution_options(yield_per=500)).mappings()):
                record = dict(row)
                if table is assets or (table is dual.tasks and record.get("object_key")):
                    # ZIP 去重只保存读取时需要的字段，避免大量复测数据留在内存。
                    ref = dict(station=station, object_key=row["object_key"], size=row["size"],
                               mime="image/jpeg" if table is dual.tasks else row["mime"])
                    filename = _asset_name(station, ref)
                    if table is dual.tasks and filename[:64] != row["digest"]:
                        raise HTTPException(502, "双站原图摘要与任务记录不符")
                    path = "assets/" + filename
                    # 同一文件可能被多个零件引用。每条素材记录仍然保留，ZIP 只写一份相同文件。
                    files.setdefault(path, ref)
                    # 移除部署环境专用的对象键，改用包内相对路径并附上校验摘要。
                    record.pop("object_key")
                    record.update(path=path, sha256=filename[:64])
                # 逐条向数组写入，每条记录前按需添加逗号，空表自然得到空数组。
                if i:
                    dest.write(b",")
                emit(record)
            dest.write(b"]")
        dest.write(b"}")
    # 先完成数据库读取，再从不可变对象存储取素材，避免远端传输长时间占用事务。
    for path, row in files.items():
        archive.writestr(path, _read(station, row), compress_type=zipfile.ZIP_STORED)


def create_backup(station):
    """在工位目录中先创建临时 ZIP，写入、关闭并同步后再改名为正式备份。

    最终文件名包含北京时间和随机后缀，减少同一秒内并发创建时的重名风险。
    写入失败会尝试移除本次临时文件。此过程不修改已有的业务数据。
    """
    directory = _directory(station)
    stamp = datetime.now(repo.CST).strftime("%Y%m%d_%H%M%S")
    target = directory / f"inspection_{stamp}_{secrets.token_hex(8)}.zip"
    temp = None
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        # 临时文件和目标文件位于同一目录。用 .tmp 后缀，让备份列表忽略尚未完成的文件。
        with tempfile.NamedTemporaryFile(dir=directory, suffix=".tmp", delete=False) as f:
            temp = Path(f.name)
            with zipfile.ZipFile(f, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                _write_archive(archive, station)
            # 离开 ZipFile 上下文时才写完 ZIP 目录信息。先刷新 Python 缓冲，再请求系统同步。
            f.flush()
            os.fsync(f.fileno())
        # 先关闭文件句柄再改名，兼容 Windows 对仍处于打开状态的文件的限制。
        temp.rename(target)
        return target
    except OSError as exc:
        raise HTTPException(500, "备份写入失败，请检查服务端存储空间和目录权限") from exc
    finally:
        # 成功改名后旧路径已不存在。异常退出时同样会经过此处，清理本次未完成的临时包。
        if temp is not None:
            temp.unlink(missing_ok=True)
