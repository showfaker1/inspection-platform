"""纯内存照片与几何回归。项目根目录执行 python -B tests/test_photo_fit.py。

使用合成哑光薄件，独立指定长宽、圆孔和旋转角。无需工位照片、服务、相机或数据库。
"""

import json
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import patch

import cv2 as cv
import numpy as np

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1]), *sys.path]):
    from backend.app.services import photo_fit, part_mesh


def plate(length=260, width=88, radius=26, angle=0, offset=(0, 0)):
    """在 684×456 参考坐标的四倍分辨率上画半圆尾、直端和独立贯通孔。"""
    scale = 4
    image = np.full((456*scale, 684*scale), 19, dtype=np.uint8)
    h = width//2
    x, y = 342 - length//2 + h, 228
    cv.circle(image, (scale*x, scale*y), h*scale, 199, -1)
    cv.rectangle(image, (scale*x, scale*(y-h)), (scale*(x+length-h), scale*(y+h)), 199, -1)
    if radius:
        cv.circle(image, (scale*x, scale*y), radius*scale, 19, -1)
    transform = cv.getRotationMatrix2D((342*scale, 228*scale), angle, 1)
    transform[:, 2] += scale * np.asarray(offset)
    center = transform @ np.array([x*scale, y*scale, 1]) / scale
    image = cv.warpAffine(image, transform, image.shape[::-1], borderValue=19)
    return cv.imencode(".jpg", image)[1].tobytes(), center


class PhotoFitTests(unittest.TestCase):
    def test_plane_dimensions_and_rotation(self):
        """经过旋转、平移或首尾反向后，孔心和直端应仍然对应正确位置。"""
        for angle, shift in [(0, (0, 0)), (23, (15, -17)), (-42, (-31, 12)), (161, (0, 28))]:
            with self.subTest(angle=angle):
                raw, center = plate(angle=angle, offset=shift)
                result, jpeg = photo_fit.plane(raw)
                for key, expected in (("length", 260), ("width", 88), ("hole_x", 44), ("hole_radius", 26)):
                    self.assertAlmostEqual(result[key], expected, delta=2)
                np.testing.assert_allclose(result["center_xy"], center, atol=1.5)
                # 校正贴图的左端应是通孔，右端是实心平面，不能因为旋转把两端翻反。
                image = cv.imdecode(np.frombuffer(jpeg, np.uint8), cv.IMREAD_GRAYSCALE)
                rows, cols = image.shape
                self.assertAlmostEqual(cols / rows, 260/88, delta=.09)
                self.assertLess(int(image[rows//2, cols//6]), 40)
                self.assertGreater(int(image[rows//2, cols*5//6]), 170)

    def test_reject_empty_or_missing_hole(self):
        black = cv.imencode(".jpg", np.zeros((456, 684), np.uint8))[1].tobytes()
        for label, raw in [("黑图", black), ("无孔", plate(radius=0)[0]), ("无效 JPEG", b"bad image")]:
            with self.subTest(case=label), self.assertRaises(ValueError):
                photo_fit.plane(raw)

    def test_reject_mismatched_views(self):
        with self.assertRaisesRegex(ValueError, "不一致"):
            photo_fit.reconstruct({"top": plate(radius=21)[0], "bottom": plate(radius=33)[0]})

    def read_glb(self, raw):
        """按 GLB 声明的 bufferView 和访问器取回三角网格，不依赖元数据中的拟合值。"""
        magic, version, size, n, kind = struct.unpack_from("<4sIII4s", raw)
        self.assertEqual((magic, version, size, kind), (b"glTF", 2, len(raw), b"JSON"))
        doc = json.loads(raw[20:20+n])
        binary = memoryview(raw)[28+n:]
        self.assertEqual(struct.unpack_from("<I4s", raw, 20+n), (len(binary), b"BIN\0"))
        self.assertEqual(doc["buffers"], [{"byteLength": len(binary)}])

        def data(index):
            view = doc["bufferViews"][index]
            start = view.get("byteOffset", 0)
            end = start + view["byteLength"]
            self.assertEqual(start % 4, 0)
            self.assertLessEqual(end, len(binary))
            return binary[start:end]

        def array(index):
            acc = doc["accessors"][index]
            dtype = {5123: "<u2", 5126: "<f4"}[acc["componentType"]]
            columns = {"VEC3": 3, "SCALAR": 1}[acc["type"]]
            return np.frombuffer(data(acc["bufferView"]), dtype).reshape(acc["count"], columns)

        vertices = {}
        for group in doc["meshes"][0]["primitives"]:
            name = doc["materials"][group["material"]]["name"]
            xyz = vertices[name] = array(group["attributes"]["POSITION"])
            indices = array(group["indices"]).reshape(-1, 3)
            self.assertLess(int(indices.max()), len(xyz))
            self.assertTrue(np.isfinite(xyz).all())
            normals = array(group["attributes"]["NORMAL"])
            np.testing.assert_allclose(np.linalg.norm(normals, axis=1), 1, atol=1e-5)
        textures = {img["name"]: bytes(data(img["bufferView"])) for img in doc.get("images", [])}
        return vertices, textures

    def test_changed_geometry_moves_actual_vertices(self):
        """合成两种不同轮廓，直接从 GLB 顶点验证通孔半径、宽度、厚度及自包含纹理。"""
        for width, hole, thickness in [(88, 21, 20), (104, 33, 32)]:
            with self.subTest(hole=hole):
                parsed, texture = photo_fit.plane(plate(width=width, radius=hole)[0])
                raw = part_mesh.build_glb(parsed["length"], parsed["width"], thickness,
                                          parsed["hole_radius"], parsed["hole_x"], 45, 12,
                                          {"top": texture}, {"source": "synthetic"})
                vertices, images = self.read_glb(raw)
                self.assertEqual(images, {"top": texture})
                bounds = np.ptp(np.concatenate(list(vertices.values())), axis=0)
                np.testing.assert_allclose(bounds, [260, width, thickness], atol=2)
                # 右端的插口内壁与左端孔壁共用材质，按 X 坐标排除插口内壁。
                bore = vertices["bore"]
                points = bore[bore[:, 0] < 0, :2]
                self.assertGreater(len(points), 16)
                radii = np.linalg.norm(points - [width/2-130, 0], axis=1)
                np.testing.assert_allclose(radii, hole, atol=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
