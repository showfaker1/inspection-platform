"""从既有 Jinja 前端编译登录和实时看板静态入口，不嵌入账号、令牌或工位数据。"""

import shutil
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

ROOT = Path(__file__).resolve().parent


def build():
    """预先渲染登录页与看板，并更新 dist 中的脚本、样式和前端库。

    构建过程只读取模板和静态文件。页面加载后才通过同源请求识别用户及工位，
    所以同一套构建产物可以供不同账号使用。其余业务页面由网关按请求渲染。
    """
    out = ROOT / "dist"
    out.mkdir(exist_ok=True)
    views = Environment(
        loader=FileSystemLoader(ROOT / "templates"), autoescape=select_autoescape(("html",))
    )
    # 初始只显示登录。login.js 会向运行中的后端查询注册开关，再决定是否显示注册页签。
    login = views.get_template("login.html").render(mode="login", msg="", allow_register=False)
    login = login.replace("</body>", '<script src="/static/login.js"></script></body>')
    # 保留用户区和模拟标识的 DOM 节点，让 bridge.js 在首次取到 /api/data 时填入真实值。
    home = views.get_template("board.html").render(
        active="home", compiled=True, demo=False, user=dict(station="—", username="—")
    )
    dual = views.get_template("dual.html").render()
    for name, html in [("login.html", login), ("index.html", home), ("dual.html", dual)]:
        # 静态服务器不会再执行 Jinja。若仍残留模板标记，立即报告出错的入口文件。
        if "{%" in html or "{{" in html:
            raise RuntimeError("模板中有未展开的表达式 " + name)
        (out / name).write_text(html, encoding="utf-8")
    # 保留 /static 下的相对目录关系，页面引用的本地脚本和模型加载器才能按原路径找到。
    shutil.copytree(ROOT / "static", out / "static", dirs_exist_ok=True)
    print("Built", out)


if __name__ == "__main__":
    build()
