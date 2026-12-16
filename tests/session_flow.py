"""从 Web 网关复验原表单与 JSON 会话接口。测试会注册临时账号、写入业务记录并产生工位备份。"""

from __future__ import annotations
import io, json, secrets, sys, os, zipfile, re, time
from urllib.parse import urlsplit
import requests
from PIL import Image


def session():
    """每个测试用户单独持有 Cookie，避免因共享客户端而掩盖越权或会话串用问题。"""
    s = requests.Session()
    s.trust_env = False
    return s


def test_flow(url, admin, password, key):
    """使用管理员和普通账号分别验证可见数据、操作权限、改密及注销。测试只对隔离的本机服务执行。"""
    assert urlsplit(url).hostname in ("127.0.0.1", "localhost", "::1")
    a = session()
    b = session()

    def get(s, route, code=200):
        """检查原始 HTTP 状态码，拒绝自动跟随 303，以区分鉴权跳转和正常页面。"""
        r = s.get(url + route, timeout=20, allow_redirects=False)
        assert r.status_code == code, (route, r.status_code)
        return r

    def post(s, route, code=200, **kw):
        """按测试场景提交表单、JSON 或 multipart 文件，并验证预期状态码。"""
        r = s.post(url + route, timeout=30, allow_redirects=False, **kw)
        assert r.status_code == code, (route, r.status_code)
        return r

    assert get(a, "/", 303).headers["location"] == "/login"
    get(a, "/api/data", 401)
    login = post(a, "/login", 303, data=dict(action="login", username=admin, password=password))
    assert "HttpOnly" in login.headers["Set-Cookie"]
    admin_station = get(a, "/api/auth/me").json()["user"]["station"]
    uid = "tester" + secrets.token_hex(4)
    pwd = secrets.token_hex(12)
    post(b, "/login", 303, data=dict(action="register", username=uid, password=pwd, password2=pwd))
    station = get(b, "/api/auth/me").json()["user"]["station"]
    assert station != admin_station
    get(b, "/api/data?station=" + admin_station, 403)
    assert not get(b, "/api/data").json()["part_list"]
    pid = "QA-" + secrets.token_hex(4)
    post(b, "/part/new", 303, data=dict(pid=pid, name="检验件", state="1", test_data="12.0 mm"))
    data = get(b, "/api/data").json()
    assert data["stat"]["total_all"] == 1 and data["part_list"][0]["pid"] == pid
    img = io.BytesIO()
    Image.new("RGB", (200, 100), (176, 148, 123)).save(img, "PNG")
    resp = post(
        b,
        "/api/upload",
        files=[
            ("file", (pid + "_" + t + ".png", img.getvalue(), "image/png")) for t in ("front", "back")
        ],
    )
    assert all(row["ok"] for row in resp.json()["results"]), resp.json()
    part = get(b, "/api/v1/parts/" + pid).json()
    assert part["pics"] == 2
    get(a, part["pic_front"], 404)
    get(a, "/api/v1/parts/" + pid, 404)
    post(
        b,
        "/api/defects",
        json={"pid": pid, "boxes": [dict(side="front", x=0.2, y=0.2, w=0.4, h=0.4, label="缺口")]},
    )
    post(b, "/part/" + pid + "/edit", 303, data=dict(name="已复核", state=0, defect_info="缺口"))
    assert get(b, "/api/data").json()["stat"]["bad_all"] == 1
    assert get(b, "/report/" + pid + ".pdf").content.startswith(b"%PDF-")
    assert pid in get(b, "/export.csv").content.decode("utf-8-sig")
    for route in [
        "/",
        "/line",
        "/workbench",
        "/database",
        "/profile",
        "/staff",
        "/upload",
        "/about",
        "/agent",
        "/part/new",
        "/part/" + pid + "/edit",
        "/backups",
    ]:
        assert "<html" in get(b, route).text.lower(), route
    post(b, "/backups/create", 403)
    post(a, "/backups/create", 303)
    href = re.search(r'href="(/backups/[^"]+\.zip)"', get(a, "/backups").text)
    assert href
    with zipfile.ZipFile(io.BytesIO(get(a, href[1]).content)) as z:
        assert "data.json" in z.namelist() and z.testzip() is None
    get(b, href[1], 403)
    post(b, "/staff", 403, data={"action": "add", "name": "sample"})
    old = session()
    old.cookies.update(b.cookies)
    post(b, "/profile", data=dict(action="password", old=pwd, new=pwd + "v2"))
    get(old, "/api/auth/me", 401)
    get(b, "/api/auth/me")
    get(b, "/logout", 303)
    get(b, "/api/data", 401)
    post(b, "/api/auth/login", 401, json=dict(username=uid, password=pwd))
    post(b, "/api/auth/login", json=dict(username=uid, password=pwd + "v2"))
    assert get(b, "/api/data").json()["part_list"][0]["boxes"] == 1
    post(b, "/api/auth/logout")
    get(b, "/api/data", 401)
    post(a, "/api/auth/logout")
    print("PASS  原表单注册登录、Session 撤销、改密轮换、工位隔离、页面、上传、标注、CSV、PDF、备份")


if __name__ == "__main__":
    test_flow(
        os.getenv("TEST_WEB", "http://127.0.0.1:8080"),
        os.environ["TEST_ADMIN"],
        os.environ["TEST_PASSWORD"],
        None,
    )
