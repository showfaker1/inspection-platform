"""六面模拟采集。不会访问相机、传感器或任何外部图片。

每件样本由固定的判定记录、六幅二维示意图及一个 GLB 模型组成。照片由本模块绘制，
模型由 sim_model 按同一索引生成。两者都是用于验证看板功能的示例，不能用于尺寸测量。
seed 通过设备 API 写入所选工位，供一次性演示和 feed 的持续模拟共用。
"""

import argparse
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from io import BytesIO
from math import cos, pi, sin
import random

from PIL import Image, ImageDraw, ImageFont, ImageOps
import requests

if __package__:
    from .inspect_client import InspectClient, SIDES
else:
    from inspect_client import InspectClient, SIDES


# 这里只演示如何上报不同来源的读数和判定结果。零件编号固定，复跑更新同一批记录。
PARTS = (
    ("SIM-FLANGE-001", "六孔连接法兰（模拟）", 1, "孔数 6/6，内径 32.004 mm", ""),
    (
        "SIM-FLANGE-002",
        "八孔定位法兰（模拟）",
        0,
        "孔数 7/8，内径 32.002 mm",
        "缺少一处安装孔，见正面及背面红圈",
    ),
    ("SIM-FLANGE-003", "方形安装座（模拟）", 1, "孔数 4/4，内径 24.001 mm", ""),
)


def gradient(stops):
    """用多段亮度模拟金属的反光带。"""
    # 在相邻亮度控制点之间线性插值，再将灰度带映射为金属表面的冷色调。
    strip = Image.new("L", (1, 256))
    levels = []
    for x in range(256):
        q = x * (len(stops) - 1) / 255
        i = min(int(q), len(stops) - 2)
        levels.append(round(stops[i] + (q - i) * (stops[i + 1] - stops[i])))
    strip.putdata(levels)
    return ImageOps.colorize(strip, "#0d1821", "#f0f6f8")


@lru_cache(maxsize=1)
def backdrop():
    """缓存通用网格背景。绘制每张图前复制一份，避免前一张图的零件和文字留在下一张里。"""
    bg = ImageOps.colorize(Image.radial_gradient("L").resize((1280, 720)), "#314356", "#080f18")
    d = ImageDraw.Draw(bg, "RGBA")
    for x in range(0, bg.width, 48):
        d.line((x, 0, x, bg.height), fill=(126, 201, 230, 24))
    for y in range(0, bg.height, 48):
        d.line((0, y, bg.width, y), fill=(126, 201, 230, 24))
    for x, dx in ((220, 35), (1060, -35)):
        for y, dy in ((92, 35), (628, -35)):
            d.line((x + dx, y, x, y, x, y + dy), fill="#6092a3", width=3)
    for x in range(250, 1040, 28):
        d.line((x, 360, x + 12, 360), fill="#42606f", width=2)
    return bg


def metal(im, rect, stops, radius=None, vertical=True):
    """把渐变拉伸至指定矩形，再用椭圆或圆角矩形蒙版裁出金属表面。"""
    x, y, w, h = rect
    strip = gradient(stops)
    if not vertical:
        strip = strip.transpose(Image.Transpose.ROTATE_90)
    patch = strip.resize((w, h), Image.Resampling.BILINEAR)
    mask = Image.new("L", (w, h))
    d = ImageDraw.Draw(mask)
    if radius is None:
        d.ellipse((0, 0, w - 1, h - 1), fill=255)
    else:
        d.rounded_rectangle((0, 0, w - 1, h - 1), radius, fill=255)
    im.paste(patch, (x, y), mask)


LIGHT = (226, 156, 190, 101, 152)
DARK = (17, 49, 39, 7)
CHAMFER = (249, 130, 48, 104, 211)


def flange_face(im, model, back):
    """画正面或背面。背面沿水平方向镜像孔位，让缺孔标记指向同一处实体位置。"""
    d = ImageDraw.Draw(im, "RGBA")

    def disc(x, y, r, shade):
        """按中心和半径计算边界框，绘制圆形的金属渐变。"""
        metal(im, (x - r, y - r, r * 2, r * 2), shade)

    def bore(x, y, r):
        """用同心圆的亮边和偏移暗部表达孔口与内壁。"""
        disc(x, y, r + 6, (43, 107, 225))
        disc(x, y, r, DARK)
        disc(x, y + 5, r - 6, (3, 9, 18))

    square = model == 2
    for r, stops in ((255, DARK), (249, CHAMFER), (240, LIGHT[::-1] if back else LIGHT)):
        metal(im, (640 - r, 360 - r, 2 * r, 2 * r), stops, 54 if square else None)
    for r in range(118, 236, 5):
        d.ellipse((640 - r, 360 - r, 640 + r, 360 + r), outline=(28, 44, 59, 48), width=1)
    if back:
        disc(640, 360, 136, DARK)
        disc(640, 360, 125, LIGHT[::-1])
    else:
        disc(640, 360, 146, DARK)
        disc(640, 360, 140, CHAMFER)
        disc(640, 360, 130, LIGHT)
        disc(640, 360, 104, CHAMFER)
    bore(640, 360, 58 if square else 76)
    # 在分度圆上等角布置安装孔。第二件样本故意跳过第一个孔，并把红圈直接画入示意图。
    # 这处图示与操作员后来在看板上保存的缺陷框相互独立。
    n = (6, 8, 4)[model]
    for i in range(n):
        a = i * 2 * pi / n - pi / 4
        x = 640 + round((236 if square else 194) * cos(a)) * (-1 if back else 1)
        y = 360 + round((236 if square else 194) * sin(a))
        if i == 0 and model == 1:
            sign = -1 if back else 1
            d.ellipse((x - 40, y - 40, x + 40, y + 40), outline="#ff5d45", width=6)
            d.line(
                (x + sign * 30, y - 30, x + sign * 92, y - 92, x + sign * 198, y - 92),
                fill="#ff5d45",
                width=4,
            )
            d.text(
                (x + sign * 158, y - 116),
                "MISSING",
                anchor="mm",
                fill="#ffb1a2",
                font=ImageFont.load_default(size=24),
            )
        else:
            if not back:
                disc(x, y, 39, (51, 85, 190, 231))
            bore(x, y, 22 if model == 1 else 25)


def flange_edge(im, model, side):
    """先绘制轴向轮廓，再添加各面特有的孔、槽或编号，最后旋转到对应视角。"""
    body = Image.new("RGB", (560, 560))
    curved = (56, 126, 229, 190, 113, 75, 140, 40)
    d = ImageDraw.Draw(body)
    width = (132, 110, 154)[model]
    hub = (133, 116, 106)[model]
    # 沿轴向依次绘制基座、止口、轴套及前缘。
    for rect, pad in (
        ((104, 28, width, 504), 12),
        ((104 + width, 134, 24, 292), 6),
        ((128 + width, 280 - hub, 315 - width, 2 * hub), 8),
        ((443, 196, 18, 168), 5),
    ):
        x, y, w, h = rect
        metal(body, rect, CHAMFER, pad)
        metal(body, (x + 6, y + 5, w - 12, h - 10), curved, max(1, pad - 5))
    for x in (120, 104 + width - 16, 404, 410, 416):
        edge = 34 if x < 300 else 280 - hub
        d.line((x, edge, x, 560 - edge), fill="#32495a", width=3)
    if side in ("top", "right"):
        for x in (318, 366):
            metal(body, (x - 13, 269, 26, 26), LIGHT)
            metal(body, (x - 10, 272, 20, 20), DARK)
    if side == "bottom":
        d.rounded_rectangle((299, 249, 390, 288), radius=8, fill="#233440")
        d.line((306, 282, 383, 282), fill="#b8c4cc", width=3)
    if side == "left":
        d.rounded_rectangle((298, 242, 375, 298), 6, outline="#394658", width=3)
        d.text(
            (336, 270), f"0{model+1}", anchor="mm", font=ImageFont.load_default(size=30), fill="#263744"
        )
    body = body.rotate({"left": 0, "right": 180, "top": -90, "bottom": 90}[side])
    im.paste(body, (360, 80), body.convert("L").point(lambda s: 255 if s else 0))


def render(model, side):
    """返回 640×360 的 Pillow 图片。model 取 0、1、2。"""
    im = backdrop().copy()
    if side in ("front", "back"):
        flange_face(im, model, side == "back")
    else:
        flange_edge(im, model, side)
    # 先在两倍分辨率下绘制再缩小，减轻曲线锯齿。按零件和视角固定噪声种子，便于重复核对图像。
    im = im.resize((640, 360), Image.Resampling.LANCZOS)
    grain = Image.frombytes(
        "L", im.size, random.Random(model * 10 + SIDES.index(side)).randbytes(640 * 360)
    )
    im = Image.blend(im, grain.convert("RGB"), 0.026)
    d = ImageDraw.Draw(im)
    font, small = ImageFont.load_default(size=14), ImageFont.load_default(size=12)
    d.rounded_rectangle((14, 14, 114, 38), radius=3, fill="#ffbf5a")
    d.text((64, 26), "SIMULATED", anchor="mm", font=font, fill="#111b26")
    d.text((622, 26), f"CAM 0{SIDES.index(side)+1}", anchor="rm", font=small, fill="#bcdde9")
    d.text((18, 335), PARTS[model][0], anchor="lm", font=small, fill="#bcdde9")
    d.text((622, 335), side.upper(), anchor="rm", font=font, fill="#78dddc")
    return im


@lru_cache(maxsize=18)
def jpeg(model, side):
    """将三件样本的六个视角编码为 JPEG 并缓存，持续模拟时只需重新生成采集时间。"""
    out = BytesIO()
    render(model, side).save(out, "JPEG", quality=92)
    return out.getvalue()


def seed(base_url=None, token=None, station="ST-03"):
    """用三个固定 PID 更新同一工位，返回每件零件的结果响应。

    每件样本先上传六面图片和模型，再发送两组传感器数据，最后提交判定结果。
    这些都是独立的 HTTP 请求。零件编号相同会更新已有记录，传感器历史则会追加。
    """
    if __package__:
        from .sim_model import model
    else:
        from sim_model import model
    results = []
    # 为样本构造相对过去的采集时刻，每件相隔 6 秒，各面相隔 40 毫秒。
    # 这些时间用于模拟上报的先后顺序，循环本身无需按这个间隔等待。
    start = datetime.now(timezone.utc) - timedelta(seconds=15)
    with InspectClient(base_url, token, station) as api:
        for i, (pid, name, state, details, defect) in enumerate(PARTS):
            for j, side in enumerate(SIDES):
                # 同一视角持续使用同一台虚拟相机，借助 pid 把本件的六个角度关联起来。
                ts = start + timedelta(seconds=6 * i, milliseconds=40 * j)
                api.frame(
                    "SIM-CAM-0" + str(j + 1),
                    jpeg(i, side),
                    pid=pid,
                    side=side,
                    name=name,
                    captured_at=ts.isoformat(),
                )
            api.model(pid, model(i))
            api.telemetry(
                "SIM-ENV",
                temperature_c=(22.4, 22.6, 22.5)[i],
                humidity_pct=(46, 48, 47)[i],
                illuminance_lux=(860, 872, 868)[i],
            )
            api.telemetry(
                "SIM-LINE",
                line_speed_mps=(0.32, 0.31, 0.32)[i],
                pressure_mpa=(0.56, 0.55, 0.57)[i],
                takt_s=(5.8, 6.3, 6.0)[i],
            )
            # 判定来自上方预设的 PARTS，图片绘制和传感读数不会自动生成结论。
            results.append(api.result(pid, state, name, details, defect))
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="向指定工位上报 3 件模拟零件、18 幅示意图和模拟传感读数")
    parser.add_argument("--url", help="默认使用 INSPECT_URL")
    parser.add_argument("--station", default="ST-03")
    args = parser.parse_args()
    try:
        seed(args.url, station=args.station)
    except (ValueError, OSError, RuntimeError, requests.RequestException) as exc:
        parser.exit(1, f"模拟上传未完成，{exc}\n")
    print(f"{args.station} 已更新 3 件模拟零件，2 件合格，1 件不合格。")
