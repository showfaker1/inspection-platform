"""独立临时库测试照片模型调度。用可暂停的假生成器验证版本竞争，不加载相机或算法。"""

from io import BytesIO
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
from threading import Event
from types import SimpleNamespace

from PIL import Image


def glb(generator):
    """制作带生成器名称的最小 GLB。"""
    data = json.dumps({"asset": {"version": "2.0", "generator": generator}}).encode()
    data += b" " * (-len(data) % 4)
    return struct.pack("<4sIII4s", b"glTF", 2, 20 + len(data), len(data), b"JSON") + data


def run(folder):
    """在临时数据目录中执行，禁止继承正式数据库、设备及云端配置。"""
    for k in list(os.environ):
        if k.startswith(("INSPECT_", "OSS_")) or k == "DATABASE_URL":
            os.environ.pop(k)
    os.environ.update(INSPECT_MODE="simulation", INSPECT_DATA=folder, INSPECT_STORAGE="local")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from backend.app.infrastructure.database import engine, initialize
    from backend.app.services import photo_models as models, ingestion
    from backend.app.repositories import inspections as repo
    from backend.app.models.contracts import SIDES

    initialize()
    calls, pause, release = [], Event(), Event()
    station = "TEST-A"

    def reconstruct(images):
        """控制生成时机，模拟慢运算期间用户重拍或上传已有模型。"""
        assert set(images) == set(SIDES)
        calls.append(images)
        if not release.is_set():
            pause.set()
            assert release.wait(5)
        if images["top"] == broken:
            raise ValueError("缺少对比度，请重拍")
        return glb("fit-" + str(len(calls)))

    sys.modules["backend.app.services.photo_fit"] = SimpleNamespace(reconstruct=reconstruct)

    def image(level):
        """用单色 JPEG 区分抓拍版本。"""
        data = BytesIO()
        Image.new("L", (48, 32), level).save(data, "JPEG")
        return data.getvalue()

    def upload(pid, side, data):
        """通过实际上传服务写入独立目录。"""
        suffix = ".glb" if side == "model" else ".jpg"
        ingestion.upload(station, pid + "_" + side + suffix, data, pid)

    def board(pid, schedule=True):
        """按当前工位和选中零件构造与控制器一致的返回值。"""
        sources = {}
        data = repo.data(station, pid, model_sources=sources)
        models.describe(data, sources, pid, schedule=schedule)
        assert "object_key" not in json.dumps(data)
        return next(p for p in data["part_list"] if p["pid"] == pid)

    def idle():
        """排在所有已知重建任务之后，避免测试依赖固定休眠时间。"""
        models._pool.submit(lambda: None).result(timeout=8)

    broken = image(8)
    try:
        for side in SIDES[:-1]:
            upload("P1", side, image(20))
        assert board("P1")["photo_model"]["state"] == "waiting"
        upload("P1", SIDES[-1], image(22))
        assert board("P1", False)["photo_model"]["state"] == "waiting"
        assert not calls
        assert board("P1")["photo_model"]["state"] == "building"
        assert pause.wait(5)
        for _ in range(4):
            assert board("P1")["photo_model"]["state"] == "building"
        upload("P1", "front", image(50))
        release.set()
        idle()
        assert len(calls) == 1 and not board("P1", False)["model_3d"]
        board("P1")
        idle()
        first = board("P1")
        assert first["photo_model"]["state"] == "ready" and calls[-1]["front"] == image(50)
        upload("P1", "front", image(55))
        assert not board("P1")["model_3d"]
        idle()
        assert board("P1")["model_3d"] != first["model_3d"]
        upload("P1", "top", broken)
        board("P1")
        idle()
        failed = board("P1")
        assert failed["photo_model"]["state"] == "unavailable" and not failed["model"]
        assert "重拍" in failed["photo_model"]["message"]
        upload("P1", "top", image(74))
        upload("P1", "model", glb("Inspection2DOutline"))
        board("P1")
        idle()
        assert board("P1")["photo_model"]["state"] == "ready"
        pause.clear()
        release.clear()
        upload("P1", "top", image(92))
        board("P1")
        assert pause.wait(5)
        upload("P1", "model", glb("User-CAD"))
        release.set()
        idle()
        manual = board("P1")
        idle()
        assert board("P1")["photo_model"]["state"] == "manual" and manual["model_3d"]
        with engine.connect() as db:
            row = repo.asset_at(db, station, "P1", "model")
        assert ingestion.store.read(row["object_key"]) == glb("User-CAD")
        print("PASS  六面完整性、异步去重、重拍竞争、失败状态、旧示意替换和手传 CAD 保护")
    finally:
        release.set()
        models._pool.shutdown(wait=True)
        engine.dispose()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        run(temporary)
