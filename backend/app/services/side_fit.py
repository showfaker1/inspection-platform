"""按顶底面使用的 684×456 坐标分析银色 U 盘侧面与端面。输出均为照片比例，不能作为量具。

拍摄约定为前后两张都把挂孔放左侧、插口朝右，长轴近似水平。两端可转动，
但右端应能看清黑色插口和一整圈银色边框。无可靠轮廓时拒绝输出伪尺寸。
"""

from itertools import combinations
import math

import cv2 as cv
import numpy as np


def _image(data, name):
    if not data:
        raise ValueError(f"缺少 {name} 照片。")
    image = cv.imdecode(np.frombuffer(data, np.uint8), cv.IMREAD_GRAYSCALE)
    if image is None:
        raise ValueError(f"{name} 图像无法解码。")
    h, w = image.shape
    if abs(w / h - 1.5) > .03:
        raise ValueError(f"{name} 照片的宽高比与 3:2 参考画幅不一致，请使用同一相机的完整画面。")
    return image


def _axis(angle):
    return np.array([math.cos(angle), math.sin(angle)])


def _rectify(image, center, axis, u, v):
    """u/v 是沿物体、垂直物体的采样位置。保留原图方向，不把背面误作水平镜像。"""
    x = center[0] + axis[0] * u[None, :] - axis[1] * v[:, None]
    y = center[1] + axis[1] * u[None, :] + axis[0] * v[:, None]
    h, w = image.shape
    return cv.remap(image, ((x + .5) * (w/684) - .5).astype("float32"),
                    ((y + .5) * (h/456) - .5).astype("float32"), cv.INTER_LINEAR)


def _parallel(image, length, width):
    """从全图长线中找平行边。按同一法向投影，不直接相减两条斜线的截距。"""
    small = cv.resize(image, (1368, 912), interpolation=cv.INTER_AREA)
    smooth = cv.GaussianBlur(small, (0, 0), 2.2)
    lines = cv.createLineSegmentDetector(cv.LSD_REFINE_STD).detect(smooth)[0]
    if lines is None:
        return None
    candidates = []
    for line in lines.reshape(-1, 4):
        ends = (line.reshape(2, 2).astype(float) + .5) / 2 - .5
        dx, dy = ends[1] - ends[0]
        size = math.hypot(dx, dy)
        if not length*.18 < size < length*1.05 or abs(dx) < abs(dy):
            continue
        candidates.append((size, math.atan(dy/dx), ends))
    best, result = 0, None
    candidates.sort(key=lambda entry: entry[0], reverse=True)
    for (l, a, p), (m, b, q) in combinations(candidates[:60], 2):
        if abs(a-b) > math.radians(3):
            continue
        angle = (l*a + m*b)/(l+m)
        axis = _axis(angle)
        normal = _axis(angle+math.pi/2)
        low, high = sorted([np.mean(p @ normal), np.mean(q @ normal)])
        if not .12*width < high-low < .82*width:
            continue
        start, end = np.min([p @ axis, q @ axis]), np.max([p @ axis, q @ axis])
        overlap = l + m - (end-start)
        if overlap < .08*length or end-start > 1.05*length:
            continue
        score = (l + m + overlap) / (1 + 5*abs(a-b))
        if score > best:
            best = score
            result = (angle, axis, normal, start, end, low, high)
    return result


def _long_side(image, length, width, name):
    pair = _parallel(image, length, width)
    if not pair:
        raise ValueError(f"{name} 未找到两条平行长边，请让 U 盘横放、左端为挂孔并避免遮挡。")
    angle, axis, normal, start, end, lo, hi = pair
    gap = hi-lo
    center = (lo+hi)/2 * normal
    # 以亮边到暗背景的相反梯度定位两条边界，避开狭长的反光带。
    u = np.arange(start, end, .25)
    v = np.arange(-.8*gap, .8*gap, .125)
    sample = _rectify(image, center, axis, u, v).astype("float32")
    dy = np.gradient(cv.GaussianBlur(sample, (0, 0), 7, sigmaY=4.2), axis=0)*8
    top = np.where(abs(v+gap/2) < gap*.18)[0]
    bottom = np.where(abs(v-gap/2) < gap*.18)[0]
    a = top[np.argmax(dy[top], axis=0)]
    b = bottom[np.argmin(dy[bottom], axis=0)]
    idx = np.arange(len(u))
    ok = (dy[a, idx] > 4) & (dy[b, idx] < -4)
    if ok.mean() < .42:
        raise ValueError(f"{name} 两条长边对比度不足，请换成暗色哑光背景并均匀打光。")
    span = v[b[ok]] - v[a[ok]]
    thick = float(np.median(span))
    if np.percentile(span, 85) - np.percentile(span, 15) > .24*thick:
        raise ValueError(f"{name} 两侧厚度变化过大，请保持侧面平行镜头。")
    center += float(np.median((v[b[ok]]+v[a[ok]])/2)) * normal
    # 用侧边线段的覆盖范围约束左端搜索区间。圆尾在光照下两边较暗，端点与背景有落差。
    x = np.arange(end-1.12*length, start+.08*length, .25)
    band = _rectify(image, center, axis, x, np.linspace(-.32*thick,.32*thick,81))
    profile = cv.GaussianBlur(np.median(band, axis=0).astype("float32")[None, :], (0, 0), 4)[0]
    grad = -np.gradient(profile)
    # 金属面内部也有白色反光带。入口边的低亮度和暗侧优先级可排除带内梯度峰。
    after = np.minimum.reduce([np.roll(profile, -k) for k in range(1, 14)])
    scores = grad / (1. + (after/25.)**2)
    scores[-14:] = 0
    if scores.max() < 1.5:
        raise ValueError(f"{name} 圆尾不清楚，请确保左端完整可见。")
    left = float(x[np.argmax(scores)])
    if left + 1.06*length < end:
        raise ValueError(f"{name} 长边与顶底面长度不匹配，请保持相同拍摄距离。")
    # 竖放时侧面离镜头更近，投影长度不一定等于平放时的长度。沿中心带提取高频残差，
    # 用金属平面到粗糙桌面的稳定跃迁校正右端。纯色背景无可用跃迁时沿用顶底面长度。
    x = np.arange(.9*length, 1.1*length, .125)
    band = _rectify(image, center+left*axis, axis, x, np.linspace(-.3*thick, .3*thick, 120))
    band = band.astype("float32")
    rough = np.median(abs(band-cv.GaussianBlur(band, (0, 0), 2)), axis=0)
    threshold = max(3., 4*np.median(rough[:len(x)//4]))
    stable = np.convolve((rough > threshold).astype(float), np.ones(20), mode="valid")
    hits = np.flatnonzero(stable >= 18)
    extent = float(x[hits[0]]) if hits.size else float(length)
    mid = center + (left+extent/2)*axis
    # 纹理略收边，避免把有阴影的桌面映射到金属侧面。缩放不参与上方尺寸计算。
    photo = _rectify(image, mid, axis, np.linspace(-.482*extent, .485*extent, 1280),
                     np.linspace(-.418*thick, .418*thick, max(1, round(1280*thick/extent))))
    success, jpg = cv.imencode(".jpg", photo, [cv.IMWRITE_JPEG_QUALITY, 92])
    if not success:
        raise ValueError(f"{name} 侧面照片编码失败。")
    return thick, jpg.tobytes(), {
        "angle_deg": round(math.degrees(angle), 2), "center_px": mid.round(2).tolist(),
        "thickness_px": round(thick, 3), "support": round(float(ok.mean()), 3),
        "spread_px": np.percentile(span, [15, 85]).round(3).tolist(),
        "crop_length_px": round(extent, 2), "ends_refined": bool(hits.size),
        "note": "684×456 坐标。厚度取平行长边的有效法向间距中位数。纹理长度参考顶底面，并在可辨识时按背景粗糙度变化修正。",
    }


def _tail(image, width, thickness):
    """圆尾有镜面反光，暗色曲面与投影混合，局部亮斑只能检查可见度。"""
    im = cv.resize(image, (1368, 912), interpolation=cv.INTER_AREA)
    im = cv.GaussianBlur(im.astype("float32"), (0, 0), 4)
    dx, dy = round(width*.68), round(thickness*1.55)
    score = 2*im - np.maximum(np.roll(im, dx, 1), np.roll(im, -dx, 1))
    score -= np.maximum(np.roll(im, dy, 0), np.roll(im, -dy, 0))
    score[:dy] = score[-dy:] = 0
    score[:, :dx] = score[:, -dx:] = 0
    y, x = np.unravel_index(score.argmax(), score.shape)
    if score[y,x] < 40:
        return {"usable": False, "note": "未找到可靠的圆尾反光区，左端不参与尺寸拟合。"}
    return {"usable": False, "highlight_px": [float(x)/2, float(y)/2],
            "contrast": round(float(score[y,x])/2, 1),
            "note": "仅定位局部反光。曲面暗部、离焦及背景阴影使两端边界不可靠，未将亮斑宽度当作尾部尺寸。"}


def _socket(image, width, thickness):
    """在多组阈值下寻找细长、封闭的暗口。以局部边框为参照，避免把手持距离变化当成尺寸变化。"""
    small = cv.resize(image, (1368, 912), interpolation=cv.INTER_AREA)
    blurred = cv.GaussianBlur(small, (0, 0), 2)
    candidates = []
    for threshold in range(16, 81, 4):
        contours, _ = cv.findContours((blurred < threshold).astype("uint8"), cv.RETR_LIST, cv.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            area = cv.contourArea(contour)
            if not .45*width*thickness < area < 5*width*thickness:
                continue
            center, (w, h), angle = cv.minAreaRect(contour)
            if w < h:
                w, h, angle = h, w, angle + 90
            fill = area/(w*h)
            if fill < .72 or not .5*width < w/2 < 1.45*width or not 2 < w/h < 8:
                continue
            candidates.append((fill, np.array(center)/2, w/2, h/2, math.radians(angle)))
    failure = "右端插口轮廓不清楚，请将接口对准镜头，避免手指挡住银色外框。"
    if not candidates:
        raise ValueError(failure)
    _, center, w, h, angle = max(candidates, key=lambda x: x[0])
    if sum(np.linalg.norm(c-center)<h*.4 for _, c, *_ in candidates) < 2:
        raise ValueError(failure)
    axis = _axis(angle)
    u, v = np.arange(-.85*w, .85*w, .25), np.arange(-2*h, 2*h, .25)
    patch = _rectify(image, center, axis, u, v).astype("float32")
    patch = cv.GaussianBlur(patch, (0, 0), 4)

    def fit(coords, profile, inner, outer):
        grad = np.gradient(profile)*4
        def peak(low, high, sign):
            ids = np.where((coords > low) & (coords < high))[0]
            if not ids.size or np.max(sign*grad[ids]) < 1.5:
                raise ValueError(failure)
            return float(coords[ids[np.argmax(sign*grad[ids])]])
        a = peak(-inner*.65, -inner*.30, -1)
        b = peak(inner*.30, inner*.65, 1)
        left = peak(-outer, a-.18*h, 1)
        right = peak(b+.18*h, outer, -1)
        return b-a, right-left

    inner_h, outer_h = fit(v, np.median(patch[:, abs(u)<.35*w], axis=1), h, 2*h)
    inner_w, outer_w = fit(u, np.mean(patch[abs(v)<.24*h], axis=0), w, .85*w)
    if not (.5 < inner_w/outer_w < .99 and .18 < inner_h/outer_h < .92):
        raise ValueError(failure)
    return width * inner_w/outer_w, thickness * inner_h/outer_h, {
        "center_px": center.round(2).tolist(), "angle_deg": round(math.degrees(angle)%180, 2),
        "inner_px": [inner_w, inner_h], "outer_px": [outer_w, outer_h],
        "note": "手持斜拍，分别按黑色插口与局部外框的宽、高比估计开口。遮挡、失焦和透视会影响比例，无法确定槽深。",
    }


def estimate_sides(images: dict[str, bytes], length_px: float, width_px: float) -> dict:
    """输入六面原 JPEG 和顶底轮廓尺寸，返回以整件长为 1 的厚度、插口宽高和真实前后纹理。"""
    if not (20 < length_px < 684 and 8 < width_px < min(length_px, 456)):
        raise ValueError("顶底面尺寸与 684×456 参考画幅不匹配。")
    textures, evidence, values = {}, {}, []
    for name in ("front", "back"):
        image = _image(images.get(name), name)
        height, textures[name], evidence[name] = _long_side(image, length_px, width_px, name)
        values.append(height)
    if max(values)/min(values) > 1.20:
        raise ValueError("前后两面厚度差异超过 20%，请固定拍摄高度并重新拍摄。")
    thickness = sum(values)/2
    evidence["left"] = _tail(_image(images.get("left"), "left"), width_px, thickness)
    opening_w, opening_h, evidence["right"] = _socket(
        _image(images.get("right"), "right"), width_px, thickness)
    return {"thickness": float(thickness/length_px), "opening_width": float(opening_w/length_px),
            "opening_height": float(opening_h/length_px), "textures": textures, "evidence": evidence}
