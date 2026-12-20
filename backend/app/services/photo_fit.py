"""从多面实拍估算带圆孔、平直长边的薄件。仅拟合比例，不提供深度或尺寸检测值。

主面用较长的平行线定位，直端确定方向，在另一端的局部区域拟合通孔。
图像坐标统一到等比例缩放的 684 像素长边上。原始视角可以平移及平面内旋转。
两面不一致或不是这种外形时返回重拍提示，不能套用上一次零件的几何。
"""
import hashlib
import math

import cv2 as cv
import numpy as np


def _axes(gray):
    """用线段长度与两倍角做无向投票，抑制黑色纹理背景上的碎边。"""
    blur = cv.GaussianBlur(gray, (5, 5), 1.3)
    detected = cv.createLineSegmentDetector(cv.LSD_REFINE_STD).detect(blur)[0]
    if detected is None or not detected.size:
        raise ValueError("没有找到长边，请让零件和背景有明显反差")
    lines = detected.reshape(-1, 2, 2).astype(float)
    delta = lines[:, 1] - lines[:, 0]
    distance = np.linalg.norm(delta, axis=1)
    angle = np.arctan2(delta[:, 1], delta[:, 0])
    theta = angle[distance.argmax()]
    for _ in range(3):
        keep = (abs(np.sin(angle - theta)) < 0.095) & (distance > 21)
        theta = np.angle(np.sum(np.exp(2j*angle[keep]) * distance[keep]**2)) / 2
    axes = np.array([[math.cos(theta), -math.sin(theta)], [math.sin(theta), math.cos(theta)]])
    edges = lines @ axes
    level = edges[:, :, 1].mean(axis=1)
    support = distance * keep
    # 两条边分别合并共线线段。先选支撑最长的边，再排除其近邻。
    groups = []
    for _ in range(2):
        scores = [support[abs(level - v) < 4].sum() for v in level[keep]]
        if not scores or max(scores) < 47:
            raise ValueError("未找到两条平行长边，请完整拍摄零件")
        peak = level[keep][np.argmax(scores)]
        mask = (abs(level-peak) < 4) & (support > 0)
        groups.append((np.average(level[mask], weights=distance[mask]), edges[mask,:,0]))
        support[abs(level-peak) < 12] = 0
    width = abs(groups[0][0] - groups[1][0])
    center = (groups[0][0] + groups[1][0]) / 2
    along = np.concatenate([g[1].ravel() for g in groups])
    low, high = np.percentile(along, [0, 100])
    if not 25 < width < 240 or high-low < 1.35*width:
        raise ValueError("主视角过小或外形不适合圆孔薄件拟合")
    # 插口所在的直端必须有垂直于长边的轮廓，圆弧端没有整段直线。
    mid = edges.mean(axis=1)
    vertical = (abs(np.cos(angle-theta)) < 0.14) & (distance > 0.26*width)
    vertical &= abs(mid[:,1]-center) < width*0.46
    vertical &= np.minimum(abs(mid[:,0]-low), abs(mid[:,0]-high)) < width*0.38
    if not vertical.any():
        raise ValueError("端面边缘不完整，请拍全直端和圆孔")
    v = np.flatnonzero(vertical)[np.argmax(distance[vertical])]
    end = mid[v,0]
    if end < (low+high)/2:
        axes = -axes
        end, center, low = -end, -center, -high
    return axes, float(end), float(center), float(width), float(low)


def _bore(gray, axes, end, center, width, low):
    """在弧端附近提取由暗到亮的环形边缘。要求多个方向同时支持，拒绝单一阴影直线。"""
    image = cv.GaussianBlur(gray,(5,5),1.1)
    angles = np.linspace(0, 2*np.pi, 144, endpoint=False)
    unit = np.stack((np.cos(angles),np.sin(angles)),axis=-1)
    radii = np.arange(width*.19, width*.48, .5)
    def votes(offset):
        xy = (offset + unit[:,None,:]*radii[None,:,None]) @ axes.T
        p = cv.remap(image, xy[:,:,0].astype('f'), xy[:,:,1].astype('f'), cv.INTER_LINEAR).astype(float)
        diff = np.zeros_like(p)
        diff[:,3:-3] = p[:,6:] - p[:,:-6]
        return np.clip(diff,0,95)
    # 除去弧端极短的切线后，长边交点一般在孔心附近。先粗定位再拟合。
    best = None
    for x in np.arange(low-width*.13, low+width*.41, 2):
        for y in np.arange(center-width*.09, center+width*.10, 2):
            profile = votes([x,y]).mean(axis=0)
            j = int(np.argmax(profile))
            if best is None or profile[j] > best[0]:
                best = (profile[j], x, y, radii[j])
    score,x,y,r = best
    for _ in range(3):
        window = abs(radii-r) < 3.6
        energy = votes([x,y])[:,window]
        good = energy.max(axis=1) > 26
        if good.sum() < 54 or score < 17:
            raise ValueError("通孔边缘不清，请避开遮挡、反光和强阴影后重拍")
        points = unit[good] * radii[window][energy[good].argmax(axis=1),None]
        a = np.column_stack([2*points,np.ones(len(points))])
        dx,dy,rr = np.linalg.lstsq(a,np.sum(points**2,axis=1),rcond=None)[0]
        x,y,r = x+dx,y+dy,math.sqrt(max(0,rr+dx**2+dy**2))
    if abs(y-center) > .09*width or not .18 < r/width < .45:
        raise ValueError("通孔与零件长边不匹配，建议上传 CAD 模型")
    # 沿孔心向外搜索圆弧轮廓，以实际外边缘确定端部留量。
    arc = np.linspace(-.65,.65,55)
    rays = np.stack((-np.cos(arc),np.sin(arc)),axis=-1)
    d = np.arange(r+2, .68*width, .5)
    pts = (np.array([x,center])+rays[:,None,:]*d[None,:,None]) @ axes.T
    p = cv.remap(image,pts[:,:,0].astype('f'),pts[:,:,1].astype('f'),cv.INTER_LINEAR).astype(float)
    response = np.clip(p[:,:-6]-p[:,6:],0,100).mean(axis=0)
    if not response.size:
        raise ValueError("孔外缘过窄，请靠近零件并拍全圆孔")
    hole_x = float(d[3+np.argmax(response)])
    if response.max()<12 or hole_x < r+2 or abs(hole_x-width/2) > .12*width:
        raise ValueError("无法确认孔外缘与端部留量，请补充正对镜头的顶面、底面")
    return float(x), float(y), float(r), hole_x, int(good.sum())


def plane(raw):
    """从真实图像拟合一面，按几何位置裁切原照片作 GLB 贴图，保留两面各自的纹理。"""
    img = cv.imdecode(np.frombuffer(raw, np.uint8), cv.IMREAD_REDUCED_GRAYSCALE_4)
    if img is None:
        raise ValueError("图像无法解码")
    scale = max(img.shape) / 684
    gray = cv.resize(img, None, fx=1/scale, fy=1/scale, interpolation=cv.INTER_AREA)
    axes,end,center,width,low = _axes(gray)
    x,y,r,hole_x,support = _bore(gray,axes,end,center,width,low)
    start = x-hole_x
    length = end-start
    if not 1.7 < length/width < 8:
        raise ValueError("长宽比超出带孔长条件的拟合范围")
    corners = np.array([[start,center-width/2],[end,center-width/2],[start,center+width/2]])
    # 轮廓在降采样图上提取，再回到原图采样，放大时仍能辨认表面细节。
    source = cv.imdecode(np.frombuffer(raw, np.uint8), cv.IMREAD_GRAYSCALE)
    if source is None:
        raise ValueError("无法读取原始照片，请重新拍摄")
    scale = max(source.shape) / 684
    w,h = round(length*scale),round(width*scale)
    matrix = cv.getAffineTransform((corners@axes.T*scale).astype('f'),
                                   np.array([[0,0],[w-1,0],[0,h-1]],'f'))
    face = cv.warpAffine(source,matrix,(w,h),flags=cv.INTER_CUBIC)
    texture = cv.imencode('.jpg',face,[cv.IMWRITE_JPEG_QUALITY,94])[1].tobytes()
    return dict(length=length,width=width,hole_radius=r,hole_x=hole_x,
                center_xy=(np.array([x,y])@axes.T).round(2).tolist(),rays=support),texture


def reconstruct(images):
    from .side_fit import estimate_sides
    from .part_mesh import build_glb
    planes, textures = {}, {}
    for key,label in [('top','顶面'),('bottom','底面')]:
        try:
            planes[key],textures[key] = plane(images[key])
        except ValueError as exc:
            raise ValueError(f"{label}：{exc}") from None
    def combine(key):
        top,bottom = planes['top'][key],planes['bottom'][key]
        if max(top,bottom)>1.18*min(top,bottom):
            raise ValueError("顶、底面拟合不一致，请固定相机高度并将同一件零件平放")
        return (top+bottom)/2
    length,width = combine('length'),combine('width')
    hole_radius,hole_x = combine('hole_radius'),combine('hole_x')
    sides = estimate_sides(images,length,width)
    textures.update(sides['textures'])
    metadata = dict(method='photo-fit-v1', units='relative length, uncalibrated',
                    planes=planes, sides=sides['evidence'], thickness=sides['thickness'],
                    sources={k:hashlib.sha256(v).hexdigest() for k,v in images.items()})
    return build_glb(1.,width/length,sides['thickness'],hole_radius/length,hole_x/length,
                     sides['opening_width'],sides['opening_height'],textures,metadata)
