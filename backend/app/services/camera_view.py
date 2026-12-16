"""给原看板生成多路 JPEG。预览是可重新计算的展示结果，绝不作为零件照片写入库。

实体相机标识限定为 ASCII，中文总览名只用于查看，不能被设备上传占用。
同一工位分组显示，每组最多六台，控制一次解码的内存和时间。
"""

from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from time import time
from typing import Annotated
from urllib.parse import quote

from PIL import Image, ImageDraw, ImageFont, ImageOps
from pydantic import Field

from .. import settings
from ..infrastructure.database import engine
from ..repositories import inspections as repo

GROUP = 6
TITLE = "多路总览"
View = Annotated[str, Field(pattern=r"^([A-Za-z0-9][A-Za-z0-9_.-]{0,47}|多路总览(-[1-9][0-9]{0,4})?)$")]


def virtual(name):
    """实体编号一定不含汉字。该判断只在请求编号已通过 View 校验后使用。"""
    return bool(name and name.startswith(TITLE))


def groups(rows):
    """按相机编号稳定地分组。每组的 URL 版本依赖所有成员及其在线状态。"""
    if not settings.MULTI_VIEW or len(rows) < 2:
        return
    for i in range(0, len(rows), GROUP):
        group = rows[i:i + GROUP]
        label = TITLE if not i else f"{TITLE}-{i // GROUP + 1}"
        # 某路离线时，即使其他设备没有更新，也要刷新合成图中的离线标记。
        signature = tuple((r["camera_id"], r["received"], r["online"]) for r in group)
        version = sha256(repr(signature).encode()).hexdigest()[:20]
        newest = max(group, key=lambda r: r["received"])
        yield dict(
            camera_id=label, online=any(r["online"] for r in group), age_s=newest["age_s"],
            captured=newest["captured"], received=newest["received"], pid=None, side=None,
            virtual=True, members=[row[0] for row in signature],
            url=f"/api/cameras/{quote(label)}/latest?v={version}",
        ), signature


def for_board(data):
    """保留原下拉框的数据结构，另给出真实设备总数，防止把总览计成实体相机。"""
    physical = data["cameras"]
    data["camera_count"] = len(physical)
    data["online_count"] = sum(row["online"] for row in physical)
    data["cameras"] = [info for info, _ in groups(physical)] + physical


@lru_cache(maxsize=16)
def compose(station, signature):
    """同工位同批画面只合成一次。缓存键包含工位、相机编号、接收时间、在线标记。"""
    pictures = repo.camera_snapshots(station, [item[0] for item in signature])
    cols = 3 if len(signature) > 4 else min(2, len(signature))
    width, height = 480, 322
    sheet = Image.new("RGB", (width * cols, height * ((len(signature) + cols - 1) // cols)), "#07121e")
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default(size=22)
    for index, (name, _, _) in enumerate(signature):
        x, y = index % cols * width, index // cols * height
        row = pictures.get(name)
        if not row:
            continue
        online = time() - row["received"] <= 30
        with Image.open(BytesIO(row["preview"])) as image:
            thumb = ImageOps.contain(image, (width - 6, height - 45))
            if not online:
                thumb = ImageOps.grayscale(thumb).convert("RGB")
            sheet.paste(thumb, (x + (width - thumb.width) // 2, y + 42 + (height - 42 - thumb.height) // 2))
        # 原看板左下角已有相机操作按钮，编号及离线信息放在画面上沿。
        draw.rectangle((x + 2, y + 2, x + width - 3, y + 40), fill="#10253a")
        color = "#65ebbc" if online else "#ffc36a"
        draw.ellipse((x + 15, y + 15, x + 27, y + 27), fill=color)
        # 编号最长可达 48 个字符。图片中间收缩显示，原编号在看板下拉框中完整保留。
        label = name if len(name) <= 20 else name[:10] + "..." + name[-7:]
        draw.text((x + 38, y + 21), label, anchor="lm", font=font, fill="#ebf5ff")
        status = "LIVE" if online else "OFFLINE"
        draw.text((x + width - 16, y + 21), status, anchor="rm", font=font, fill=color)
    out = BytesIO()
    sheet.save(out, "JPEG", quality=87)
    return out.getvalue()


def preview(station, camera_id):
    """单路沿用仓储查询。总览只从当前授权工位取图，未启用或分组不存在时返回空。"""
    if not virtual(camera_id):
        return repo.snapshot(station, camera_id)
    with engine.connect() as db:
        rows = repo.camera_meta(db, station)
    for info, signature in groups(rows):
        if info["camera_id"] == camera_id:
            return dict(info, preview=compose(station, signature), revision=signature)
    return None
