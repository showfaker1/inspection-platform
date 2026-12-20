"""按看板选中的零件异步生成六面照片近似模型。只缓存状态，照片及模型走现有对象存储。"""

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import re
import struct
from threading import Lock
from time import monotonic

from ..infrastructure.objects import save
from ..models.contracts import SIDES
from ..repositories import inspections as repo
from . import ingestion


_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="photo-model")
_lock = Lock()
_running = set()
_finished = OrderedDict()
_legacy = OrderedDict()
_prefix = "photo-fit:"


def _marker(source):
    """把各面的文件、素材编号和抓拍时间一起编码，同一内容重新拍摄也能识别。"""
    versions = [
        (side, source[side]["id"], source[side]["object_key"], source[side]["captured"])
        for side in SIDES if side in source
    ]
    return _prefix + sha256(b"photo-fit-v1\n" + json.dumps(versions).encode()).hexdigest()[:32]


def _remember(cache, key, value):
    """在锁内更新有限的结果缓存，不持有图片字节。"""
    cache[key] = value
    cache.move_to_end(key)
    if len(cache) > 256:
        cache.popitem(last=False)


def _is_outline(asset):
    """仅旧版自动示意的确定标记允许替换，读不到或不认识的模型都保留。"""
    raw = ingestion.load_asset(asset)
    try:
        if raw.startswith(b"glTF"):
            length, kind = struct.unpack_from("<I4s", raw, 12)
            if kind != b"JSON":
                return False
            raw = raw[20:20 + length]
        return json.loads(raw)["asset"]["generator"] == "Inspection2DOutline"
    except (TypeError, ValueError, KeyError, struct.error):
        return False


def _build(task, source):
    """在后台读图、重建和保存。发布模型前在事务中重新核对全部来源。"""
    station, pid, marker, model_version = task
    result, retry_at = None, None
    try:
        model = source.get("model")
        if model and not model["camera_id"].startswith(_prefix):
            legacy = _is_outline(model)
            with _lock:
                _remember(_legacy, model_version, legacy)
            if not legacy:
                return
        if any(side not in source for side in SIDES):
            return
        from .photo_fit import reconstruct

        images = {side: ingestion.load_asset(source[side]) for side in SIDES}
        try:
            raw = reconstruct(images)
        except ValueError as exc:
            # 保留算法给出的中文重拍建议，避免把底层数组或解码器的报错直接交给操作员。
            message = str(exc)[:200]
            label, _, reason = message.rpartition("：")
            if not re.search(r"[一-龥]", reason) or re.search(r"[a-z]{4,}", reason):
                face = label if label in ("顶面", "底面", "左面", "右面", "正面", "背面") else "零件"
                message = f"{face}轮廓不清，请让零件与背景有明显反差，完整拍摄后重试。"
            result = message
            return
        if not raw.startswith(b"glTF") or len(raw) > 32 * 1024**2:
            result = "生成的模型格式或大小不符合要求，请检查六面照片。"
            return
        key = save(station, raw, "model/gltf-binary")
        repo.publish_photo_model(station, pid, source, key, len(raw), marker)
    except Exception:
        # 连接和存储故障可能自行恢复。几何条件不满足则等待换图，避免每次轮询重复计算。
        retry_at = monotonic() + 30
        result = "暂时无法生成模型，请检查归档文件和存储服务。"
    finally:
        with _lock:
            if result:
                _remember(_finished, task, (result, retry_at))
            _running.discard(task)


def _status(station, part, source, schedule):
    """状态仅对应这一版六面照片。过期的自动模型不再提供可显示地址。"""
    marker = _marker(source)
    model = source.get("model")
    missing = sum(side not in source for side in SIDES)
    origin = model["camera_id"] if model else ""
    model_version = (station, model["id"], model["object_key"], model["captured"]) if model else None
    task = (station, part["pid"], marker, model_version)
    if model and not missing and origin == marker:
        return "ready", "已按当前六面照片生成近似模型，不能用于尺寸测量。"
    with _lock:
        known = _legacy.get(model_version)
        inspect = bool(model and not origin.startswith(_prefix) and known is None)
        if model and not origin.startswith(_prefix) and known is False:
            return "manual", "已上传模型。"
        if not inspect:
            part.update(model=False, model_3d="")
        if task in _finished:
            message, retry_at = _finished[task]
            if retry_at is None or monotonic() < retry_at:
                return "unavailable", message
            del _finished[task]
        if schedule and (inspect or not missing) and task not in _running and len(_running) < 12:
            _running.add(task)
            _pool.submit(_build, task, source)
        if inspect:
            # 保持手工模型的接口信息在服务重启、来源检查前后相同。
            return "manual", "已上传模型。"
        if missing:
            return "waiting", f"还需拍摄 {missing} 个视角。"
        if task in _running:
            return "building", "正在按六面照片生成近似模型。"
        return "waiting", "六面已齐，选中该零件后生成近似模型。"


def describe(data, sources, selected, *, schedule):
    """每次只为浏览器选中件或默认最新件调度任务，轮询同一版本不会重复排队。"""
    parts = data["part_list"]
    target = selected or (parts[-1]["pid"] if parts else None)
    for part in parts:
        pid = part["pid"]
        state, message = _status(data["station"], part, sources.get(pid, {}), schedule and pid == target)
        part["photo_model"] = {"state": state, "message": message}
