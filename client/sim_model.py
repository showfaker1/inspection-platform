"""为三件模拟法兰生成独立的 GLB。长度单位为米，正面朝向 +Z。

几何参数与 demo 中的三种示意图按索引对应。这里直接构造三角网格，
再将几何、材质和场景描述打包成单个文件，供三维查看器加载。
模型是按预设参数生成的示意件，没有经过现场扫描或尺寸标定。
"""

import json
from math import atan2, cos, hypot, pi, sin, sqrt
from struct import pack


def model(index: int) -> bytes:
    """索引依次对应六孔法兰、漏钻一个孔的八孔法兰和方形安装座。"""
    if index not in (0, 1, 2):
        raise ValueError("index must be 0, 1 or 2")
    n = (6, 8, 4)[index]
    square = index == 2
    pitch = 2.36 if square else 1.94
    hole = 0.22 if index == 1 else 0.25
    bore = 0.58 if square else 0.76
    hub = (1.33, 1.16, 1.06)[index]
    bottom, top = -1.57, (-0.25, -0.47, -0.03)[index]
    # 几何计算使用相对尺寸，写入顶点时统一换算成米。中心孔的名义半径取 12 或 16 毫米。
    scale = 0.012 / bore if square else 0.016 / bore
    palette = (
        ("Satin steel", [0.58, 0.67, 0.75, 1], 0.48, 0.37),
        ("Turned bevel", [0.86, 0.91, 0.95, 1], 0.54, 0.22),
        ("Cut surface", [0.19, 0.27, 0.34, 1], 0.35, 0.46),
        ("Recess", [0.065, 0.105, 0.14, 1], 0.28, 0.5),
        ("Missing hole marker", [0.98, 0.14, 0.04, 1], 0.05, 0.32),
    )
    groups = [[] for _ in palette]

    def surface(material, a, b, c, d=None):
        """按顶点绕序求面法线，按材质收集三角形，第四个顶点存在时拆分四边形。"""
        # 按逆时针顶点生成顶面、侧壁和倒角法线，尖锐边保持独立。
        x, y, z = (b[i] - a[i] for i in range(3))
        u, v, w = (c[i] - a[i] for i in range(3))
        nx, ny, nz = y * w - z * v, z * u - x * w, x * v - y * u
        length = hypot(nx, ny, nz)
        normal = (nx / length, ny / length, nz / length)
        for p in (a, b, c) if d is None else (a, b, c, a, c, d):
            groups[material].append((p[0] * scale, p[1] * scale, p[2] * scale, *normal))

    def bridge(first, second, material):
        """连接两圈顺序对应的顶点，每段四边形拆成两个三角形，首尾处也保持闭合。"""
        for i in range(len(first)):
            surface(material, first[i - 1], first[i], second[i], second[i - 1])

    def circular(angles, radius, z, center=(0, 0)):
        """在给定高度沿圆周采样一组顶点，以便连接两圈孔壁。"""
        return [(center[0] + radius * cos(a), center[1] + radius * sin(a), z) for a in angles]

    def outline(angle, size):
        """射线与圆形或圆角方形外轮廓的交点。"""
        if not square:
            return size
        x, y = abs(cos(angle)), abs(sin(angle))
        # 利用对称性只计算第一象限。先判断射线是否碰到直边，否则求与圆角弧的交点距离。
        corner = 0.48
        edge = size - corner
        if min(x, y) * size <= max(x, y) * edge:
            return size / max(x, y)
        return edge * (x + y) + sqrt(max(0, corner**2 - edge**2 * (x - y) ** 2))

    def point(angle, radius):
        """把平面极坐标转换为 x 和 y。"""
        return radius * cos(angle), radius * sin(angle)

    # 每个螺栓孔占一个扇区。外轮廓与孔口逐点相连，孔壁贯穿基板。
    arc = 144 // n
    half = pi / n
    angles = []
    for k in range(n):
        theta = pi / 4 + k * 2 * half
        center = point(theta, pitch)
        turn = [theta - half + 2 * half * j / arc for j in range(arc + 1)]
        angles.extend(turn[:-1])
        outer = [point(a, outline(a, 2.46)) for a in turn]
        inner = [point(a, 1.48) for a in reversed(turn)]

        def edge(a, b):
            """给两点之间均匀补入 11 个采样点，避免重复扇区边界的端点。"""
            return [tuple(x + (y - x) * j / 12 for x, y in zip(a, b)) for j in range(1, 12)]

        ring = outer + edge(outer[-1], inner[0]) + inner + edge(inner[-1], outer[0])
        front = [(x, y, top) for x, y in ring]
        back = [(x, y, bottom) for x, y in ring]
        if index == 1 and k == 0:
            # 用扇形三角片封住本应开孔的位置，再在正反面略高于金属处各画一个红环。
            for j in range(len(front)):
                surface(0, front[j - 1], front[j], (*center, top))
                surface(0, back[j], back[j - 1], (*center, bottom))
            # 与模拟照片相同的漏钻位置，保留实体金属面。
            mark = [j * pi / 32 for j in range(64)]
            for z, r1, r2 in ((top + 0.003, 0.36, 0.32), (bottom - 0.003, 0.32, 0.36)):
                bridge(circular(mark, r1, z, center), circular(mark, r2, z, center), 4)
            continue
        # 从孔中心向扇区边界投影，为每个边界点生成一个对应的孔口点。
        aa = [atan2(y - center[1], x - center[0]) for x, y in ring]
        rows = (
            [front]
            + [
                circular(aa, r, z, center)
                for r, z in (
                    (hole + 0.105, top),
                    (hole + 0.08, top - 0.03),
                    (hole + 0.08, top - 0.13),
                    (hole + 0.025, top - 0.13),
                    (hole, top - 0.16),
                    (hole, bottom + 0.04),
                    (hole + 0.04, bottom),
                )
            ]
            + [back]
        )
        for a, b, mat in zip(rows, rows[1:], (0, 1, 2, 0, 1, 2, 1, 0)):
            bridge(a, b, mat)

    def outer_loop(r, z):
        """取指定高度的一圈外轮廓顶点，连接相邻轮廓会形成倒角。"""
        return [(*point(a, outline(a, r)), z) for a in angles]

    # 基板外沿和阶梯式止口，两侧各有一圈细倒角。
    rim = [
        outer_loop(r, z)
        for r, z in ((2.46, bottom), (2.52, bottom + 0.06), (2.52, top - 0.06), (2.46, top))
    ]
    for a, b, mat in zip(rim, rim[1:], (1, 0, 1)):
        bridge(a, b, mat)

    # 沿径向剖面依次给出半径与轴向高度。旋转每个剖面点生成一圈顶点，
    # 再按 finishes 指定的材质连接相邻圆环，形成轴套、孔壁和背面的台阶。
    profile = [
        (1.48, top),
        (1.44, top + 0.04),
        (1.44, top + 0.19),
        (1.40, top + 0.23),
        (hub + 0.035, top + 0.23),
        (hub, top + 0.265),
        (hub, 1.03),
        (hub - 0.04, 1.06),
        (hub - 0.04, 1.095),
        (hub, 1.125),
        (hub, 1.32),
        (hub - 0.045, 1.365),
        (0.9, 1.365),
        (0.86, 1.405),
        (0.86, 1.53),
        (0.82, 1.57),
        (bore + 0.04, 1.57),
        (bore, 1.53),
        (bore, bottom + 0.15),
        (bore + 0.04, bottom + 0.11),
        (1.25, bottom + 0.11),
        (1.30, bottom + 0.06),
        (1.30, bottom),
        (1.48, bottom),
    ]
    finishes = (1, 2, 1, 0, 1, 0, 1, 3, 1, 0, 1, 0, 1, 2, 1, 0, 1, 2, 1, 0, 1, 2, 0)
    loops = [circular(angles, r, z) for r, z in profile]
    for a, b, mat in zip(loops, loops[1:], finishes):
        bridge(a, b, mat)

    # 一个交错顶点缓冲区按材质切分，模型不需要外部贴图或二进制附件。
    binary = bytearray()
    materials, views, accessors, primitives = [], [], [], []
    for rows, (label, tint, metal, rough) in zip(groups, palette):
        if not rows:
            continue
        view, acc = len(views), len(accessors)
        materials.append(
            dict(
                name=label,
                pbrMetallicRoughness=dict(
                    baseColorFactor=tint, metallicFactor=metal, roughnessFactor=rough
                ),
            )
        )
        # 每顶点有三个位置分量和三个法线分量，共 6 个 32 位浮点数。
        # 两个 accessor 在同一段缓冲区内分别从第 0 字节和第 12 字节开始，步长均为 24 字节。
        views.append(
            dict(buffer=0, byteOffset=len(binary), byteLength=24 * len(rows), byteStride=24, target=34962)
        )
        for vertex in rows:
            binary.extend(pack("<6f", *vertex))
        xyz = list(zip(*rows))[:3]
        accessors.append(
            dict(
                bufferView=view,
                byteOffset=0,
                componentType=5126,
                type="VEC3",
                count=len(rows),
                min=list(map(min, xyz)),
                max=list(map(max, xyz)),
            )
        )
        accessors.append(
            dict(bufferView=view, byteOffset=12, componentType=5126, type="VEC3", count=len(rows))
        )
        primitives.append(dict(attributes=dict(POSITION=acc, NORMAL=acc + 1), material=view))
    data = dict(
        asset={"version": "2.0", "generator": "Inspection simulator"},
        scene=0,
        scenes=[dict(nodes=[0])],
        nodes=[dict(mesh=0)],
        meshes=[dict(name=f"SIM-FLANGE-{index+1:03}", primitives=primitives)],
        materials=materials,
        buffers=[dict(byteLength=len(binary))],
        bufferViews=views,
        accessors=accessors,
    )
    # GLB 由 12 字节文件头和 JSON、BIN 两块数据组成，每块另有 8 字节的长度与类型头。
    # JSON 用空格补齐到 4 字节边界，顶点数据因每个顶点占 24 字节已天然对齐。
    header = json.dumps(data, separators=(",", ":")).encode()
    header += b" " * (-len(header) % 4)
    return (
        pack("<4s4I", b"glTF", 2, 28 + len(header) + len(binary), len(header), 0x4E4F534A)
        + header
        + pack("<I4s", len(binary), b"BIN\0")
        + binary
    )
