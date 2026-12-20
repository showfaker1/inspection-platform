"""两路离线模拟源。用两种照明表现同一六孔法兰，不生成检测框、测量数字或判定结果。"""

from functools import lru_cache
from math import cos, pi, sin

from PIL import Image, ImageDraw, ImageFont, ImageOps


@lru_cache(maxsize=2)
def _scene(stage):
    """A 路模拟斜光下的金属表面，B 路模拟背光下的工件轮廓。"""
    size = (1280, 800)
    surface = stage == "A"
    shade = Image.radial_gradient("L").resize(size)
    bg = ImageOps.colorize(shade, "#37516a" if surface else "#c9f5fe",
                           "#091523" if surface else "#51a9c6")
    draw = ImageDraw.Draw(bg, "RGBA")
    for x in range(0, size[0], 80):
        draw.line((x, 0, x, 800), fill=(35, 71, 100, 32))
    for y in range(0, size[1], 80):
        draw.line((0, y, 1280, y), fill=(35, 71, 100, 32))
    mask = Image.new("L", size, 0)
    stencil = ImageDraw.Draw(mask)
    radius = 294 if surface else 256
    stencil.ellipse((640-radius, 400-radius, 640+radius, 400+radius), fill=255)
    positions = [(640, 400, round(radius*.35))]
    for i in range(6):
        angle = i*pi/3 + (pi/6 if surface else 0)
        positions.append((640+round(.72*radius*cos(angle)), 400+round(.72*radius*sin(angle)), round(radius*.085)))
    for x, y, r in positions:
        stencil.ellipse((x-r, y-r, x+r, y+r), fill=0)
    if surface:
        # 使用固定渐变模拟加工反光，避免用随机纹理暗示缺陷。
        strip = Image.new("L", (1280, 1))
        strip.putdata([int(122+64*cos(x*.015)+42*sin(x*.011)) for x in range(1280)])
        metal = ImageOps.colorize(strip.resize(size), "#536375", "#f8fbff")
        bg.paste(metal, mask=mask)
        for r in (radius-4, radius-12, 118, 132):
            draw.ellipse((640-r, 400-r, 640+r, 400+r), outline=(41, 57, 68, 104), width=3)
        for x, y, r in positions:
            draw.ellipse((x-r-2, y-r-2, x+r+2, y+r+2), outline=(255, 255, 255, 160), width=3)
    else:
        bg.paste("#0e2436", (0, 0, *size), mask)
    draw.rounded_rectangle((28, 24, 480, 85), 9, fill=(6, 20, 32, 225))
    label = "A   /   SURFACE" if surface else "B   /   PROFILE"
    draw.text((46, 41), "SIMULATION     " + label, font=ImageFont.load_default(size=25), fill="#bcecfb")
    return bg


def render(stage, stamp):
    """仅时间戳随采集更新，清晰标出模拟来源。"""
    image = _scene(stage).copy()
    draw = ImageDraw.Draw(image)
    draw.text((34, 740), stamp.astimezone().strftime("%H:%M:%S.%f")[:-3],
              font=ImageFont.load_default(size=24), fill="#c1e4fa" if stage == "A" else "#112e46")
    return image
