"""多电脑接收模式的回环集成测试。模拟两个工位和多路相机，无需对局域网开放端口。"""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import os
import secrets
import tempfile
import time
import requests
from PIL import Image
from acceptance import start, stop, unused_port
from client.inspect_client import InspectClient
from run import receiver_ip


HISTORY = "/api/v1/cameras/history"
LIVE = "/api/v1/cameras/live"
COLORS = [(50, 140, 120), (100, 140, 120), (226, 80, 60), (61, 98, 180),
          (42, 194, 92), (152, 81, 160), (195, 162, 45), (61, 183, 199)]


def picture(color):
    """编码固定颜色的小图，方便逐格检查总览是否使用本工位的正确相机。"""
    raw = BytesIO()
    Image.new("RGB", (64, 64), color).save(raw, format="PNG")
    return raw.getvalue()


def check_views(browser, web, data, names):
    """验证浏览器分组、图片内容、在线状态，以及禁止把虚拟相机拼图当成零件照片存档。"""
    live = browser.get(web + LIVE, timeout=5).json()
    assert set(live) == {"station", "cameras", "camera_count", "online_count"}
    # 两次读取之间秒数可能变化，其他元数据和预览版本必须与看板一致。
    for key in ("station", "camera_count", "online_count"):
        assert live[key] == data[key]
    assert [dict(c, age_s=0) for c in live["cameras"]] == [dict(c, age_s=0) for c in data["cameras"]]
    physical = [c for c in data["cameras"] if not c.get("virtual")]
    groups = [c for c in data["cameras"] if c.get("virtual")]
    assert data["camera_count"] == data["online_count"] == len(names)
    assert [c["camera_id"] for c in physical] == names
    assert [g["members"] for g in groups] == [names[i:i + 6] for i in range(0, len(names), 6)]
    for i, group in enumerate(groups):
        label = "多路总览" if i == 0 else f"多路总览-{i + 1}"
        assert group["camera_id"] == label and group["online"] and group["url"].startswith("/api/cameras/")
        response = browser.get(web + group["url"], timeout=10)
        assert response.status_code == 200 and response.headers["Content-Type"] == "image/jpeg"
        with Image.open(BytesIO(response.content)) as image:
            image.load()
            cols = 3 if len(group["members"]) > 4 else 2
            rows = (len(group["members"]) + cols - 1) // cols
            assert image.format == "JPEG" and image.size == (cols * 480, rows * 322)
            for index, camera in enumerate(group["members"]):
                pixel = image.getpixel((index % cols * 480 + 240, index // cols * 322 + 140))
                expected = COLORS[names.index(camera)]
                assert max(abs(a - b) for a, b in zip(pixel, expected)) <= 8, (camera, pixel)
        status = browser.post(web + "/camera/on", params={"camera_id": label}, timeout=8)
        assert status.status_code == 200 and status.json()["ok"] and status.json()["status"]["running"]
        form = {"camera_id": label, "pid": "NO-MOSAIC", "side": "front"}
        assert browser.post(web + "/camera/snapshot", data=form, timeout=5).status_code == 409
    assert browser.get(web + "/api/v1/parts/NO-MOSAIC", timeout=5).status_code == 404
    assert browser.get(web + "/api/cameras/多路总览-9/latest", timeout=5).status_code == 404
    assert browser.post(web + "/camera/on", params={"camera_id": "PC-01"}, timeout=5).json()["ok"]
    # 预览入口仍允许读取真实设备，虚拟分组不会取代原来每台相机的地址。
    with Image.open(BytesIO(browser.get(web + physical[0]["url"], timeout=5).content)) as image:
        assert image.size == (64, 64)


def check_history(browser, web, api, receiver, token, other, names, stale):
    """检查实际接收量、更新与归档计数、分钟边界、分页、参数限制和工位隔离。"""
    url = web + HISTORY
    history = browser.get(url, timeout=5).json()
    rows = history["items"]
    assert history["station"] == "ST-03" and history["has_more"] is False
    assert rows == sorted(rows, key=lambda row: (-row["minute"], row["camera_id"]))
    assert len({(r["minute"], r["camera_id"]) for r in rows}) == len(rows)
    assert all(r["minute"] % 60 == 0 and r["station"] == "ST-03" for r in rows)
    assert {r["camera_id"] for r in rows} == set(names)
    assert all("preview" not in r for r in rows)
    # 即使恰好跨过分钟边界，累计值也应与发送的实际帧数一致。
    for index, name in enumerate(names):
        own = [r for r in rows if r["camera_id"] == name]
        size = len(picture(COLORS[index]))
        expected = (3, 2, 1, 2 * size + len(stale)) if index == 0 else (1, 1, int(index == 1), size)
        actual = tuple(sum(r[field] for r in own) for field in ("frames", "updates", "archives", "image_bytes"))
        assert actual == expected, (name, actual, expected)
    first = [r for r in rows if r["camera_id"] == names[0]]
    assert browser.get(url, params={"camera_id": names[0]}, timeout=5).json()["items"] == first
    latest = rows[0]["minute"]
    for start, end in ((latest, latest + 60), (latest - 60, latest), (latest + 60, latest + 120)):
        page = browser.get(url, params={"since": start, "until": end}, timeout=5).json()
        assert page["items"] == [r for r in rows if start <= r["minute"] < end]
    for offset in range(0, len(rows) + 3, 3):
        page = browser.get(url, params={"limit": 3, "offset": offset}, timeout=5).json()
        assert page["items"] == rows[offset:offset + 3]
        assert page["has_more"] is (offset + 3 < len(rows))
    for bad in (
        {"limit": 0}, {"limit": 1441}, {"offset": -1}, {"offset": 2**31},
        {"camera_id": "多路总览"}, {"camera_id": "bad!"}, {"since": -1},
        {"until": 253402300800}, {"since": 10, "until": 10}, {"since": 11, "until": 10},
    ):
        assert browser.get(url, params=bad, timeout=5).status_code == 422, bad
    assert browser.get(url, params={"station": "ST-04"}, timeout=5).status_code == 403
    assert browser.get(web + LIVE, params={"station": "ST-04"}, timeout=5).status_code == 403
    with requests.Session() as device:
        device.trust_env = False
        assert device.get(api + LIVE, timeout=5).status_code == 401
        assert device.get(api + HISTORY, timeout=5).status_code == 401
        device.headers["Authorization"] = "Bearer " + token
        result = device.get(api + "/api/data", params={"station": "ST-03"}, timeout=5).json()
        assert [c["camera_id"] for c in result["cameras"]] == names
        assert not any(c.get("virtual") for c in result["cameras"])
        live = device.get(api + LIVE, timeout=5).json()
        assert [c["camera_id"] for c in live["cameras"]] == names
        assert live["camera_count"] == live["online_count"] == len(names)
        assert device.get(api + LIVE, params={"station": "ST-04"}, timeout=5).status_code == 403
        assert device.get(receiver + LIVE, timeout=5).status_code == 404
        assert device.get(api + HISTORY, timeout=5).json() == history
        assert device.get(api + HISTORY, params={"station": "ST-04"}, timeout=5).status_code == 403
        # 上传网关不开放查询接口，设备即使提供正确令牌也无权从该端口读到历史。
        assert device.get(receiver + HISTORY, timeout=5).status_code == 404
        assert device.get(receiver + HISTORY + "?station=ST-03", timeout=5).status_code == 400
        device.headers["Authorization"] = "Bearer " + other
        second = device.get(api + HISTORY, params={"station": "ST-04"}, timeout=5).json()
        assert second["station"] == "ST-04" and len(second["items"]) == 1
        row = second["items"][0]
        assert (row["station"], row["camera_id"], row["frames"], row["archives"]) == ("ST-04", "PC-01", 1, 0)


def check_grayscale(browser, web, receiver, token):
    """验证灰度 JPEG 完整解码、方向纠正、混合彩色总览、原图归档和截断拒收。"""
    buf = BytesIO()
    orientation = Image.Exif()
    orientation[274] = 6
    Image.new("L", (1200, 800), 128).save(buf, "JPEG", exif=orientation)
    raw = buf.getvalue()
    camera = "MV-CS200-10UM"
    with InspectClient(receiver, token, "ST-03") as client:
        assert client.frame(camera, raw, pid="GRAY", side="front")["archived"]
    live = browser.get(web + LIVE, timeout=5).json()
    physical = next(c for c in live["cameras"] if c["camera_id"] == camera)
    with Image.open(BytesIO(browser.get(web + physical["url"], timeout=5).content)) as preview:
        preview.load()
        assert preview.mode == "L" and preview.size == (400, 600)
    group = live["cameras"][0]
    assert group["members"][0] == camera
    with Image.open(BytesIO(browser.get(web + group["url"], timeout=5).content)) as view:
        assert all(abs(v - 128) < 5 for v in view.getpixel((240, 140)))
    part = browser.get(web + "/api/v1/parts/GRAY", timeout=5).json()
    assert browser.get(web + part["pic_front"], timeout=5).content == raw
    status = browser.post(receiver + "/api/v1/frames", headers={"Authorization": "Bearer " + token},
                          data={"station": "ST-03", "camera_id": camera},
                          files={"image": ("broken.jpg", raw[:len(raw) // 2], "image/jpeg")}, timeout=5)
    assert status.status_code == 422
    after = browser.get(web + LIVE, timeout=5).json()
    assert next(c["url"] for c in after["cameras"] if c["camera_id"] == camera) == physical["url"]


def check_snapshot(browser, web, receiver, token):
    """从看板按视角抓拍。模拟浏览器 FormData、旧版表单和两个并发提交。"""
    url = web + "/camera/snapshot"
    part = web + "/api/v1/parts/SNAP"
    camera = "USB-SNAP"
    form = dict(station="ST-03", pid="SNAP", side="front", camera_id=camera, expected_asset="")

    def snap(**changes):
        """浏览器上传空字段时仍保留 multipart 名称。"""
        fields = dict(form, **changes)
        return browser.post(url, files={k: (None, str(v)) for k, v in fields.items()}, timeout=8)

    with InspectClient(receiver, token, "ST-03") as client:
        client.frame(camera, picture((140, 55, 50)))
        with requests.Session() as anonymous:
            anonymous.trust_env = False
            assert anonymous.post(url, data=form, timeout=5).status_code == 401
        assert snap(station="ST-04").status_code == 403
        assert snap(camera_id="多路总览").status_code == 409
        assert snap(previous_received="NaN").status_code == 422
        assert snap(expected_asset="/api/assets/1?v=nonexistent").status_code == 409
        assert browser.get(part, timeout=5).status_code == 404
        first = snap().json()
        assert first["ok"] and first["camera_id"] == camera
        old = browser.get(part, timeout=5).json()["pic_front"]
        assert first["asset_url"] == old and "?v=" in old
        assert snap().status_code == 409
        assert browser.post(url, data=form, timeout=5).status_code == 409
        assert snap(side="back", previous_received=first["received"]).status_code == 409
        assert browser.get(part, timeout=5).json()["pics"] == 1
        client.frame(camera, picture((12, 105, 180)))
        updated = snap(expected_asset=old, previous_received=first["received"]).json()
        assert updated["ok"] and updated["received"] > first["received"]
        current = updated["asset_url"]
        assert current != old and current.split("?")[0] == old.split("?")[0]
        assert snap(expected_asset=old).status_code == 409
        assert snap(expected_asset=current.split("?")[0]).status_code == 409
        assert browser.get(part, timeout=5).json()["pic_front"] == current

        def race(fields):
            """分别用两个登录会话副本发起竞争，只有一个提交可以命中该版本。"""
            with requests.Session() as session:
                session.trust_env = False
                session.cookies.update(browser.cookies)
                return session.post(url, data=fields, timeout=8).status_code

        client.frame(camera, picture((203, 201, 90)))
        with ThreadPoolExecutor(2) as pool:
            for fields in (dict(form, side="right"), dict(form, expected_asset=current)):
                statuses = sorted(pool.map(race, [fields, fields]))
                assert statuses == [200, 409], (fields["side"], "HTTP", statuses)
        # 旧客户端没有 expected_asset，仍按原规则保存本工位的实体相机预览。
        legacy = dict(pid="SNAP", side="front", camera_id=camera)
        assert browser.post(url, data=legacy, timeout=5).json()["ok"]
        assert browser.get(part, timeout=5).json()["pics"] == 2


def check_full_capture(browser, web, receiver, token, other):
    """以浏览器和两台采集机的身份请求原图，六次翻面只建立一个待判定零件。"""
    camera, station, pid = "MV-CS200-10UM", "ST-03", "FULL-SIX"
    faces = ("front", "back", "left", "right", "top", "bottom")
    snapshot = web + "/camera/snapshot"
    form = dict(station=station, camera_id=camera, pid=pid, expected_asset="", full_resolution="true")
    part_url = web + "/api/v1/parts/" + pid

    def jpeg(size, gray):
        # 预览和原图采用不同灰度和尺寸，避免把放大后的预览误认为真正的采集原图。
        buf = BytesIO()
        with Image.new("L", size, gray) as image:
            image.save(buf, "JPEG", quality=90)
        return buf.getvalue()

    def request_capture(fields):
        # 浏览器在独立线程中等待回执，不与模拟相机共用 Session 或设备令牌。
        with requests.Session() as waiter:
            waiter.trust_env = False
            waiter.cookies.update(browser.cookies)
            files = {key: (None, str(value)) for key, value in fields.items()}
            return waiter.post(snapshot, files=files, timeout=16)

    def rejected(ticket, body, *, name=camera, site=station, key=token, status=409):
        response = browser.post(
            receiver + "/api/v1/frames", data=dict(station=site, camera_id=name, capture_id=ticket),
            headers={"Authorization": "Bearer " + key}, files={"image": ("shot.jpg", body, "image/jpeg")},
            timeout=6,
        )
        assert response.status_code == status, (name, site, response.status_code)

    def live_camera():
        rows = browser.get(web + LIVE, timeout=6).json()["cameras"]
        return next(row for row in rows if row["camera_id"] == camera)

    def archive_count():
        rows = browser.get(web + HISTORY, params={"camera_id": camera}, timeout=6).json()["items"]
        return sum(row["archives"] for row in rows)

    baseline = archive_count()
    preview = jpeg((900, 600), 25)
    with InspectClient(receiver, token, station) as client, InspectClient(receiver, other, "ST-04") as foreign:
        # 旧版进程不声明原图能力。看板要求原图时应明确报错，不能悄悄保存小图。
        client.frame(camera, preview)
        assert not live_camera().get("full_capture")
        assert request_capture(dict(form, side="front")).status_code == 409
        assert browser.get(part_url, timeout=5).status_code == 404
        assert "capture_id" not in client.frame(camera, preview, can_capture=True)
        assert live_camera()["full_capture"] is True
        assert request_capture(dict(form, side="front", station="ST-04")).status_code == 403
        original_by_face, previous = {}, None
        with ThreadPoolExecutor(max_workers=1) as pool:
            for i, face in enumerate(faces):
                original = jpeg((5472, 3648), 60 + i * 28)
                fields = dict(form, side=face)
                if previous is not None:
                    fields["previous_received"] = previous
                    assert "capture_id" not in client.frame(camera, preview, can_capture=True)
                waiting = pool.submit(request_capture, fields)
                deadline = time.monotonic() + 7
                # 无专用拉取端口。只有该工位、该相机的新预览回执能够携带本次任务。
                while time.monotonic() < deadline:
                    if waiting.done():
                        raise AssertionError((face, "原图未上传就结束抓拍", waiting.result().status_code))
                    response = client.frame(camera, preview, can_capture=True)
                    ticket = response.get("capture_id")
                    if ticket:
                        break
                    time.sleep(0.06)
                else:
                    raise AssertionError((face, "未收到原图请求"))
                assert "capture_id" not in client.frame(camera, preview, can_capture=True)
                if not i:
                    assert "capture_id" not in foreign.frame(camera, preview, can_capture=True)
                    rejected(ticket, original, name="PC-02")
                    rejected(ticket, original, site="ST-04", key=other)
                    rejected(ticket, original, key=other, status=403)
                    assert not waiting.done()
                # 设备不传零件号或视角，由总机先前创建的任务决定照片归属。
                ack = client.frame(camera, original, capture_id=ticket)
                response = waiting.result(timeout=12)
                assert response.status_code == 200, (face, response.status_code)
                result = response.json()
                for receipt in (result, ack):
                    assert receipt["ok"] and receipt["archived"] and receipt["full_resolution"]
                    assert (receipt["pid"], receipt["side"], receipt["camera_id"]) == (pid, face, camera)
                    assert (receipt["width"], receipt["height"]) == (5472, 3648)
                    assert receipt["asset_url"] == result["asset_url"]
                assert previous is None or result["received"] > previous
                previous = result["received"]
                original_by_face[face] = original
                rejected(ticket, preview)  # 旧任务的重放不得覆盖已存原图。
                current = browser.get(part_url, timeout=6).json()
                assert current["state"] is None and current["pics"] == i + 1
                assert current["pic_" + face] == result["asset_url"]

        # 校验每一面归档的原始字节和视角，防止串图、重压缩或重放替换原图。
        for face, original in original_by_face.items():
            saved = browser.get(web + current["pic_" + face], timeout=6)
            assert saved.status_code == 200 and saved.content == original, face
        assert "capture_id" not in client.frame(camera, preview, can_capture=True)
        assert request_capture(dict(form, side="front")).status_code == 409
        assert archive_count() - baseline == len(faces)


def main():
    """验证设备写入、看板汇总、访问边界、错令牌与跨工位拒绝行为。"""
    assert receiver_ip("192.168.1.20") == "192.168.1.20"
    for bad in ("0.0.0.0", "127.0.0.1", "203.0.113.5", "172.32.0.1"):
        try:
            receiver_ip(bad)
        except ValueError:
            continue
        raise AssertionError(bad)
    clean = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("INSPECT_", "OSS_")) and k != "DATABASE_URL"
    }
    ports = set()
    while len(ports) < 3:
        ports.add(unused_port())
    p_api, p_web, p_in = tuple(ports)
    api_url, web_url, receiver_url = [f"http://127.0.0.1:{i}" for i in (p_api, p_web, p_in)]
    token, password = secrets.token_urlsafe(32), secrets.token_urlsafe(18)
    other = secrets.token_urlsafe(32)
    procs = []
    with tempfile.TemporaryDirectory() as tmp, requests.Session() as browser:
        browser.trust_env = False
        try:
            env = dict(
                clean,
                INSPECT_MODE="simulation",
                INSPECT_DATA=tmp,
                INSPECT_TOKEN=token,
                INSPECT_ADMIN_PASSWORD=password,
                INSPECT_STATION="ST-03",
                INSPECT_STORAGE="local",
                INSPECT_MULTI_VIEW="1",
                INSPECT_STATION_TOKENS=json.dumps({"ST-04": other}),
            )
            procs.append(start("backend.app.main:app", p_api, env))
            web_env = dict(clean, INSPECT_API_ORIGIN=api_url)
            procs.append(start("web.gateway:app", p_web, web_env))
            procs.append(
                start("web.receiver:app", p_in, dict(web_env, INSPECT_PUBLIC_ORIGIN=receiver_url))
            )
            assert (
                browser.get(receiver_url + "/health", timeout=6).json()["service"]
                == "inspection-receiver"
            )
            assert browser.post(
                web_url + "/api/auth/login", json={"username": "admin", "password": password}, timeout=10
            ).ok
            assert browser.get(web_url + LIVE, timeout=5).json() == {
                "station": "ST-03", "cameras": [], "camera_count": 0, "online_count": 0
            }
            # 使用同一个浏览器会话验证上传端口确实没有管理员、查询或导出入口。
            for path in ("/", "/api/data", "/docs", "/backups", "/api/v1/parts", "/static/login.js"):
                assert browser.get(receiver_url + path, timeout=5).status_code == 404
            assert browser.post(receiver_url + "/api/auth/login", json={}, timeout=5).status_code == 404
            url = receiver_url + "/api/v1/telemetry"
            body = {"station": "ST-03", "device_id": "probe", "values": {"temperature_c": 25}}
            assert browser.post(url, json=body, timeout=5).status_code == 401
            for key, station in (("wrong", "ST-03"), (token, "ST-04")):
                res = browser.post(
                    url,
                    json=dict(body, station=station),
                    headers={"Authorization": "Bearer " + key},
                    timeout=5,
                )
                assert res.status_code == 403

            def submit(index):
                """两台电脑分别上报读数、同一工件两个视角及各自独立的判定记录。"""
                device = f"PC-{index:02d}"
                raw = picture(COLORS[index - 1])
                with InspectClient(receiver_url, token, "ST-03") as client:
                    client.telemetry(device, temperature_c=22 + index)
                    client.frame(
                        device, raw, pid="LOT-7", side="front" if index == 1 else "back"
                    )
                    client.result(device + "-007", index - 1, "fixture")

            with ThreadPoolExecutor(2) as pool:
                list(pool.map(submit, (1, 2)))
            data = browser.get(web_url + "/api/data", timeout=10).json()
            parts = {x["pid"]: x for x in data["part_list"]}
            assert set(parts) == {"LOT-7", "PC-01-007", "PC-02-007"}
            assert parts["LOT-7"]["pics"] == 2 and parts["LOT-7"]["state"] is None
            assert parts["PC-01-007"]["state"] == 0 and parts["PC-02-007"]["state"] == 1
            assert len([c for c in data["cameras"] if not c.get("virtual")]) == 2
            history = browser.get(web_url + "/api/v1/telemetry", timeout=5).json()["items"]
            assert {x["device_id"] for x in history} == {"PC-01", "PC-02"}
            print("PASS  两客户端并发上传，双面合并，独立判定，遥测历史，拒绝越权及管理端访问")
            names = [f"PC-{i:02d}" for i in range(1, 9)]
            check_views(browser, web_url, data, names[:2])
            # 同名相机在另一工位上传不同颜色。当前工位不应在总览或统计中看到另一工位的数据。
            with InspectClient(receiver_url, other, "ST-04") as client:
                client.frame("PC-01", picture((241, 28, 219)))
            with InspectClient(receiver_url, token, "ST-03") as client:
                for name, color in zip(names[2:], COLORS[2:]):
                    client.frame(name, picture(color))
                assert client.frame("PC-01", picture(COLORS[0]))["preview_updated"]
                stale = picture((255, 255, 255))
                result = client.frame("PC-01", stale, captured_at="2020-01-01T00:00:00Z")
                assert not result["preview_updated"] and not result["archived"]
            data = browser.get(web_url + "/api/data", timeout=10).json()
            check_views(browser, web_url, data, names)
            print("PASS  浏览器两路与八路分组总览、逐格图片、相机在线状态、禁止拼图归档")
            check_history(browser, web_url, api_url, receiver_url, token, other, names, stale)
            print("PASS  实体相机列表、分钟计数、迟到帧、时间区间、分页、参数校验与工位隔离")
            check_grayscale(browser, web_url, receiver_url, token)
            print("PASS  轻量实时查询、灰度预览、混合总览、原图归档和截断拒收")
            check_snapshot(browser, web_url, receiver_url, token)
            print("PASS  抓拍工位授权、帧更新、空位保护、确认替换及并发冲突")
            check_full_capture(browser, web_url, receiver_url, token, other)
            print("PASS  单机逐面抓拍，六张 5472×3648 灰度原图、逐字节核验、串机及跨工位隔离、重放拒绝")
        finally:
            for proc in reversed(procs):
                stop(proc)


if __name__ == "__main__":
    main()
