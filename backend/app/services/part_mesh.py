"""从照片比例构造银色 U 盘的封闭几何，嵌入四张已校正的 JPEG，不依赖外部模型或渲染库。

长轴 X，顶面朝 +Z。孔心从最左端量起，输出原点在外接盒中心。
倒角、插口内壁深度和材质属于显示假设，不可用来推断实际装配尺寸。
"""

import json
import math
import struct


def build_glb(length, width, thickness, hole_radius, hole_x, opening_width,
              opening_height, textures, metadata):
    """尺寸使用同一比例单位。textures 的键为 top、bottom、front、back，缺失时用银色材质。"""
    dims = (length, width, thickness, hole_radius, hole_x, opening_width, opening_height)
    if not all(math.isfinite(n) and n > 0 for n in dims):
        raise ValueError("模型比例必须为有限正数")
    radius, half = width / 2, thickness / 2
    ow, oh = opening_width / 2, opening_height / 2
    clearance = min(radius, hole_x, length - hole_x) - hole_radius
    if length <= radius or clearance <= 0 or ow >= radius or oh >= half:
        raise ValueError("照片比例不一致，孔或插口超出外轮廓")
    # 圆角半径受最薄边缘约束。盲槽不贯穿挂孔，内壁深度仅作展示。
    bevel = min(width * .016, thickness * .08, clearance * .22, (half - oh) * .5, (length - radius) * .1)
    depth = min(length * .13, (length - hole_x - hole_radius) * .45)
    groups = {}

    def vertex(point, normal):
        return point, normal

    def quad(name, a, b, c, d):
        """每个材质独立索引，保留倒角光滑法线和端面硬边。法线确定三角形的朝向。"""
        vertices, indices = groups.setdefault(name, ({}, []))

        def index(v):
            (x, y, z), n = v
            # 照片左至右对应 +X，glTF 的图像原点在左上角。
            t = {"top": -y / width, "bottom": y / width,
                 "front": -z / thickness, "back": z / thickness}.get(name, 0.)
            key = ((round(x - length / 2, 12), round(y, 12), round(z, 12)), n, (x / length, .5 + t))
            return vertices.setdefault(key, len(vertices))

        ia, ib, ic, id_ = map(index, (a, b, c, d))
        x, y, z = (j - i for i, j in zip(a[0], b[0]))
        u, v, w = (j - i for i, j in zip(a[0], c[0]))
        cross = (y*w-z*v, z*u-x*w, x*v-y*u)
        if sum(p*q for p, q in zip(cross, a[1])) < 0:
            ib, id_ = id_, ib
        indices.extend((ia, ib, ic, ia, ic, id_))

    # 外圈每段记录两个端点及各自的单位法线。右端的水平分段与插口面共用边界。
    end_steps, straight_steps, arc_steps = 12, 64, 64

    def profile(inset):
        r, end = radius - inset, length - inset
        for i in range(end_steps):
            def right(t):
                return (end, r * (2*t/end_steps - 1), 1., 0.)
            yield "end", right(i), right(i+1)
        for sign, name in ((-1, "front"), (1, "back")):
            for i in range(straight_steps):
                def flat(t):
                    return (radius + (end-radius)*t/straight_steps, sign*r, 0., sign)
                yield name, flat(i), flat(i+1)
        for i in range(arc_steps):
            def curved(t):
                angle = math.pi * (.5 + t / arc_steps)
                u, v = math.cos(angle), math.sin(angle)
                return (radius + r*u, r*v, u, v)
            yield "back" if i < arc_steps // 2 else "front", curved(i), curved(i+1)

    profiles = [list(profile(bevel * (1 - math.cos(math.pi*k/10)))) for k in range(6)]
    for strip in zip(*profiles):
        # 以孔心从各外圈顶点投射至挂孔边界，构成无填充、真正贯通的环状平面。
        rays = []
        for x, y, _, _ in strip[-1][1:]:
            norm = math.hypot(x-hole_x, y)
            rays.append(((x-hole_x)/norm, y/norm))
        walls = []
        for sign in (-1, 1):
            for k, (_, a, b) in enumerate(strip):
                angle = math.pi*k/10
                cs, sn = math.cos(angle), math.sin(angle)
                z = sign*(half-bevel+bevel*sn)
                r = hole_radius + bevel*(1-cs)
                outer = [vertex((x,y,z), (u*cs,v*cs,sign*sn)) for x,y,u,v in (a,b)]
                inner = [vertex((hole_x+r*u,r*v,z), (-u*cs,-v*cs,sign*sn)) for u,v in rays]
                if k == 0:
                    walls.append((outer, inner))
                else:
                    quad("edge", *prev_outer, *reversed(outer))
                    quad("edge", *prev_inner, *reversed(inner))
                prev_outer, prev_inner = outer, inner
            name = "top" if sign == 1 else "bottom"
            quad(name, *outer, *reversed(inner))
        name = strip[0][0]
        if name != "end":
            quad(name, *walls[0][0], *reversed(walls[1][0]))
        quad("bore", *walls[0][1], *reversed(walls[1][1]))

    def panel(name, normal, *points):
        quad(name, *(vertex(p, normal) for p in points))

    # 右端是开口的金属边框、向内延伸的四壁和深色底面，正面没有遮住插口的几何片。
    end, base, h = length, length - depth, half - bevel
    for sign in (-1, 1):
        for i in range(end_steps):
            u, v = 2*i/end_steps-1, 2*(i+1)/end_steps-1
            panel("edge", (1,0,0), (end,u*radius,sign*h), (end,v*radius,sign*h),
                  (end,v*ow,sign*oh), (end,u*ow,sign*oh))
            panel("bore", (0,0,-sign), (end,u*ow,sign*oh), (end,v*ow,sign*oh),
                  (base,v*ow,sign*oh), (base,u*ow,sign*oh))
        panel("edge", (1,0,0), (end,sign*radius,-h), (end,sign*radius,h),
              (end,sign*ow,oh), (end,sign*ow,-oh))
        panel("bore", (0,-sign,0), (end,sign*ow,-oh), (end,sign*ow,oh),
              (base,sign*ow,oh), (base,sign*ow,-oh))
    for i in range(end_steps):
        a, b = ow*(2*i/end_steps-1), ow*(2*(i+1)/end_steps-1)
        panel("recess", (1,0,0), (base,a,-oh), (base,b,-oh), (base,b,oh), (base,a,oh))
    return _encode(groups, textures or {}, metadata, depth, bevel)


def _encode(groups, textures, metadata, depth, bevel):
    """各几何数据和图像均使用四字节对齐的内嵌 bufferView，模型可脱离服务单独打开。"""
    binary = bytearray()
    views, accessors, materials, primitives, images, maps = [], [], [], [], [], []

    def view(raw, target=None):
        entry = dict(buffer=0, byteOffset=len(binary), byteLength=len(raw))
        if target:
            entry["target"] = target
        views.append(entry)
        binary.extend(raw)
        binary.extend(b"\0" * (-len(binary) % 4))
        return len(views)-1

    def data(rows, size, bounds=False):
        pack = struct.Struct(f"<{size}f").pack
        raw = b"".join(pack(*row) for row in rows)
        item = dict(bufferView=view(raw, 34962), componentType=5126, count=len(rows), type=f"VEC{size}")
        if bounds:
            coords = list(zip(*struct.iter_unpack("<3f", raw)))
            item.update(min=list(map(min, coords)), max=list(map(max, coords)))
        accessors.append(item)
        return len(accessors)-1

    finishes = {
        "edge": ([.70,.77,.84], .56, .29),
        "bore": ([.13,.17,.22], .36, .49),
        "recess": ([.022,.032,.048], .13, .70),
    }
    for name, (vertices, indices) in groups.items():
        points, normals, uv = zip(*vertices)
        attributes = dict(POSITION=data(points, 3, True), NORMAL=data(normals, 3))
        rgb, metal, rough = finishes.get(name, ([.61,.69,.78], .43, .38))
        pbr = dict(baseColorFactor=[*rgb, 1.], metallicFactor=metal, roughnessFactor=rough)
        photo = textures.get(name) if name not in finishes else None
        if photo:
            if not photo.startswith(b"\xff\xd8") or not photo.endswith(b"\xff\xd9"):
                raise ValueError("贴图必须是完整的 JPEG 图片")
            images.append(dict(name=name, bufferView=view(photo), mimeType="image/jpeg"))
            maps.append(dict(source=len(images)-1, sampler=0))
            attributes["TEXCOORD_0"] = data(uv, 2)
            pbr.update(baseColorTexture=dict(index=len(maps)-1), baseColorFactor=[.78,.83,.88,1.],
                       metallicFactor=.22, roughnessFactor=.52)
        materials.append(dict(name=name, pbrMetallicRoughness=pbr))
        raw = struct.pack(f"<{len(indices)}H", *indices)
        accessors.append(dict(bufferView=view(raw, 34963), componentType=5123, type="SCALAR", count=len(indices)))
        primitives.append(dict(attributes=attributes, indices=len(accessors)-1, material=len(materials)-1))
    doc = dict(asset=dict(version="2.0", generator="InspectionPhotoFit"), extras=metadata, scene=0,
               scenes=[dict(nodes=[0])], nodes=[dict(mesh=0, name="USB")],
               meshes=[dict(primitives=primitives, extras=dict(illustrativeRecessDepth=depth, illustrativeBevel=bevel))],
               materials=materials, buffers=[dict(byteLength=len(binary))], bufferViews=views, accessors=accessors)
    if images:
        doc.update(images=images, textures=maps, samplers=[dict(wrapS=33071, wrapT=33071)])
    raw = json.dumps(doc, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode("utf8")
    raw += b" " * (-len(raw) % 4)
    return (struct.pack("<4sIII4s", b"glTF", 2, 28+len(raw)+len(binary), len(raw), b"JSON")
            + raw + struct.pack("<I4s", len(binary), b"BIN\0") + binary)
