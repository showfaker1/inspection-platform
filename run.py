"""本机进程管理入口，供 start.cmd 与 start_simulation.cmd 共同调用。

默认先启动 API，再启动 Web。模拟模式额外启动采集进程，使用独立数据库与设备令牌。
服务是否可用取决于 HTTP 就绪检查。单个子进程意外退出时，由父进程收尾。
"""

import argparse, json, os, secrets, socket, subprocess, sys, time, webbrowser
from pathlib import Path
from ipaddress import IPv4Address, IPv4Network
from urllib.request import build_opener, ProxyHandler
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent
# 启动自检只访问本机。清空代理设置，避免系统代理代转回环请求。
opener = build_opener(ProxyHandler({}))


def wait(port, path, proc, host="127.0.0.1"):
    """在限定时间内探测指定地址。若子进程提前退出或始终未就绪，阻止依赖它的服务继续启动。"""
    until = time.monotonic() + 70
    while time.monotonic() < until:
        if proc.poll() is not None:
            break
        try:
            with opener.open(f"http://{host}:{port}" + path, timeout=2) as r:
                # 读完健康检查响应再关闭连接，避免 Windows 报告连接被重置。
                r.read()
                if r.status == 200:
                    return
        except OSError:
            time.sleep(0.3)
    raise RuntimeError("服务未启动，请查看上方日志")


def receiver_ip(value):
    """只允许绑定接收电脑上的一个具体私网 IPv4。多网卡电脑可指定与采集端互通的网卡。"""
    networks = tuple(IPv4Network(x) for x in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
    if not value:
        try:
            addresses = sorted(
                {
                    item[4][0]
                    for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
                    if any(IPv4Address(item[4][0]) in n for n in networks)
                }
            )
        except OSError:
            addresses = []
        print("仅在可信隔离局域网使用。当前仅开启设备上传，看板仍在接收机本地。")
        print("可选地址", " / ".join(addresses) or "请运行 ipconfig 核对网卡地址")
        default = addresses[0] if len(addresses) == 1 else ""
        value = (
            input("输入接收机私网 IPv4" + (f"（回车使用 {default}）" if default else "") + " ").strip()
            or default
        )
    ip = IPv4Address(value)
    if not any(ip in network for network in networks):
        raise ValueError("接收地址须为本机的 10.x、172.16 至 172.31 或 192.168.x 私网 IPv4")
    return str(ip)


def run():
    """解析启动模式和端口，隔离各进程环境，依次启动并看护服务。
    命令行的 --open 负责唤起浏览器，--simulate 负责切换数据目录和采集端。
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--simulate", action="store_true", help="独立模拟数据库和设备进程")
    parser.add_argument("--multi-demo", action="store_true", help="本机模拟三台采集电脑，使用单独数据库")
    parser.add_argument("--receiver", action="store_true", help="启用仅接收设备写入的局域网入口")
    parser.add_argument("--hik", action="store_true", help="同时启动本机海康相机，可搭配 --receiver 接收其他电脑")
    dual = parser.add_mutually_exclusive_group()
    dual.add_argument("--dual", action="store_true", help="B 机正式双工序平台，外接 A 机")
    dual.add_argument("--dual-demo", action="store_true", help="隔离联调库，本机启动 A、B 两个模拟采集进程")
    dual.add_argument("--dual-pair-demo", action="store_true", help="隔离联调库，B 机模拟，等待另一台电脑的模拟 A 端")
    parser.add_argument("--lan-ip", help="接收电脑的私网 IPv4，缺省时交互选择")
    parser.add_argument("--lan-port", type=int, default=8090, help="局域网上传端口")
    parser.add_argument("--open", action="store_true")
    parser.add_argument("--api-port", type=int, default=8765)
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    dual_mode = args.dual or args.dual_demo or args.dual_pair_demo
    if dual_mode:
        if args.hik or args.multi_demo or args.simulate or args.receiver:
            parser.error("双站入口不能和旧模式组合启动")
        args.receiver = not args.dual_demo
        args.simulate = not args.dual
    if args.multi_demo:
        args.simulate = True
    if args.hik and args.simulate:
        parser.error("实机采集不能与模拟模式共用")
    if args.receiver and args.simulate and not args.dual_pair_demo:
        parser.error("模拟模式仅限本机，接收端请用 start_receiver.cmd")
    if args.lan_ip and not args.receiver:
        parser.error("--lan-ip 仅和 --receiver 一起使用")
    base = os.environ.copy()
    base["PYTHONUTF8"] = "1"
    env = base.copy()
    if args.simulate:
        # 先移除正式配置，再注入模拟工位和 SQLite 文件，避免演示图片落进真实 OSS 或数据库。
        for key in list(env):
            if key.startswith(("INSPECT_", "OSS_")) or key == "DATABASE_URL":
                env.pop(key)
        folder = ROOT / "simulation" / "multi" if args.multi_demo else ROOT / "simulation"
        if dual_mode:
            folder /= "dual-pair" if args.dual_pair_demo else "dual"
            env["INSPECT_DUAL_DEMO"] = "1"
        env.update(
            INSPECT_MODE="simulation",
            INSPECT_ADMIN="demo",
            INSPECT_ADMIN_PASSWORD="DemoPreview2026!",
            INSPECT_STATION="ST-03",
            INSPECT_DEVICE_STATION="ST-03",
            INSPECT_STORAGE="local",
            INSPECT_DATA=str(folder),
            INSPECT_TOKEN=secrets.token_urlsafe(32),
            INSPECT_ALLOW_REGISTER="1",
            INSPECT_STATION_TOKENS="{}",
            INSPECT_ADMIN_KEY="",
            DATABASE_URL="sqlite:///" + (folder / "data.sqlite").as_posix(),
        )
    else:
        # 系统进程变量优先，backend/.env 仅补充缺失项。不要将设备令牌放进网页静态目录。
        for key, value in dotenv_values(ROOT / "backend" / ".env").items():
            if value is not None:
                env.setdefault(key, value)
        if env.get("INSPECT_MODE", "local") != "local":
            raise RuntimeError("本机入口仅接受 local。云端请用 deploy 目录的启动方案")
    lan = receiver_ip(args.lan_ip or env.get("INSPECT_LAN_IP")) if args.receiver else None
    if args.multi_demo or args.dual_demo or (args.hik and not args.receiver):
        # 复用现场接收入口，但只绑定回环地址，不接收任何其他电脑的数据。
        lan = "127.0.0.1"
    if lan:
        # 仅接收端默认提供合成总览，原本机启动和模拟模式保持原来的相机列表。
        env.setdefault("INSPECT_MULTI_VIEW", "1")
        if not 1 <= args.lan_port <= 65535 or args.lan_port in (args.api_port, args.port):
            parser.error("请为接收服务指定独立的有效端口")
        if env.get("INSPECT_DEVICE_STATION") == "*":
            parser.error("接收端禁止使用测试环境的通配令牌")
        with socket.socket() as test:
            try:
                test.bind((lan, args.lan_port))
            except OSError as exc:
                raise RuntimeError(
                    f"无法绑定 {lan} 的 {args.lan_port} 端口，请核对网卡地址和端口占用"
                ) from exc
    # 两个主服务始终只绑定本机，避免开放带管理员登录功能的后台。
    for port in (args.api_port, args.port):
        with socket.socket() as test:
            try:
                test.bind(("127.0.0.1", port))
            except OSError:
                raise RuntimeError(f"端口 {port} 已占用，请先关闭原进程或指定新端口")
    url = "http://127.0.0.1:" + str(args.api_port)
    front = "http://127.0.0.1:" + str(args.port)
    # 明确分隔网关和后端环境，不把数据库和 OSS 访问凭据交给模板服务。
    web_env = {
        k: v for k, v in base.items() if not k.startswith(("INSPECT_", "OSS_")) and k != "DATABASE_URL"
    }
    web_env["INSPECT_API_ORIGIN"] = url
    children = []
    hik = None
    stop_file = ROOT / ".stop-hik"
    agents = {}
    if dual_mode:
        from dual_runtime import prepare_dual
        dual_data, stop_file = prepare_dual(env, args)

    def start(argv, config):
        """复用当前 Python 解释器与虚拟环境，以模块方式启动一个子进程，登记到 children 供统一关闭。"""
        p = subprocess.Popen([sys.executable, "-m", *argv], env=config, cwd=ROOT)
        children.append(p)
        return p

    try:
        api = start(
            [
                "uvicorn",
                "backend.app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(args.api_port),
                "--no-access-log",
            ],
            env,
        )
        # /health 会执行数据库查询。API 能访问数据库后，网关才开始接收页面请求。
        wait(args.api_port, "/health", api)
        web = start(
            [
                "uvicorn",
                "web.gateway:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(args.port),
                "--no-access-log",
            ],
            web_env,
        )
        wait(args.port, "/login", web)
        if lan:
            # 采集端只用这个第三端口。禁用代理头，按 TCP 连接的实际来源检查局域网地址。
            receiver_url = f"http://{lan}:{args.lan_port}"
            receiver = start(
                [
                    "uvicorn",
                    "web.receiver:app",
                    "--host",
                    lan,
                    "--port",
                    str(args.lan_port),
                    "--no-proxy-headers",
                    "--no-access-log",
                ],
                dict(web_env, INSPECT_PUBLIC_ORIGIN=receiver_url),
            )
            wait(args.lan_port, "/health", receiver, lan)
            print(
                "采集电脑填写",
                receiver_url,
                "  工位",
                env.get("INSPECT_DEVICE_STATION") or env.get("INSPECT_STATION", "ST-03"),
                flush=True,
            )
        if dual_mode:
            # B 机同时承担平台和相机角色。SDK 在独立进程里运行，掉线不应带停看板。
            from dual_runtime import agent_command
            for stage in (("A", "B") if args.dual_demo else ("B",)):
                argv, options = agent_command(stage, env, web_env, receiver_url, dual_data, stop_file)
                agents[stage] = start(argv, options)
                children.remove(agents[stage])
            if args.simulate:
                print("双工位模拟联调 · 独立数据库 · demo / DemoPreview2026!", flush=True)
            else:
                print("正式双工位 · 管理员", env.get("INSPECT_ADMIN", "admin"), "请使用现有密码，首次登录后请改密。", flush=True)
        elif args.simulate:
            # 模拟器像现场采集端一样通过 HTTP 上传。它拿到设备令牌，访问不到浏览器 Session。
            client_env = dict(web_env, INSPECT_URL=url, INSPECT_TOKEN=env["INSPECT_TOKEN"])
            if args.multi_demo:
                # 每个进程读取独立配置，令牌仅通过子进程环境传递，避免落入示范配置文件。
                for n, side in enumerate(("front", "left", "back"), 1):
                    ini = folder / f"PC-{n:02d}.ini"
                    ini.write_text(
                        f"[camera]\nserver={receiver_url}\nstation=ST-03\ncamera_id=PC-{n:02d}\n"
                        f"source=0\nside={side}\ninterval=1\narchive_seconds=60\n", encoding="utf-8"
                    )
                    start(["client.camera_agent", "--config", str(ini), "--simulate"], client_env)
            else:
                start(["client.feed", "--station", "ST-03"], client_env)
            print("模拟联调环境，账号 demo，密码 DemoPreview2026!，不连接正式库。", flush=True)
        else:
            data = Path(env.get("INSPECT_DATA", ROOT / "backend" / "instance"))
            print("初始管理账号", env.get("INSPECT_ADMIN", "admin"), flush=True)
            print(
                "初始密码由环境配置指定，已有账号请使用当前密码。"
                if env.get("INSPECT_ADMIN_PASSWORD")
                else "本机首次建号默认密码 12345678，已有账号请使用当前密码。"
            )
            print(
                "设备令牌由环境变量指定"
                if env.get("INSPECT_TOKEN")
                else "设备令牌文件 " + str(data / "device-token.txt")
            )
        if args.hik:
            # 设备端只拿本工位的设备凭据。令牌不写到相机配置、命令行或静态页面。
            station = env.get("INSPECT_DEVICE_STATION") or env.get("INSPECT_STATION", "ST-03")
            token = json.loads(env.get("INSPECT_STATION_TOKENS", "{}")).get(station) or env.get("INSPECT_TOKEN")
            if not token:
                token = (data / "device-token.txt").read_text(encoding="utf-8").strip()
            ini = ROOT / "client/hik.local.ini"
            if not ini.exists():
                ini = ROOT / "client/hik.ini.example"
            stop_file.unlink(missing_ok=True)
            config = dict(web_env, INSPECT_TOKEN=token, INSPECT_BOUND_RECEIVER=receiver_url,
                          INSPECT_BOUND_STATION=station, INSPECT_STOP_FILE=str(stop_file))
            if env.get("INSPECT_HIK_SDK"):
                config["INSPECT_HIK_SDK"] = env["INSPECT_HIK_SDK"]
            hik = start(["client.camera_agent", "--config", str(ini)], config)
        print("看板", front + "/login", "  API", url + "/docs", "  按 Ctrl+C 停止", flush=True)
        if args.open:
            webbrowser.open(front + "/login")
        # poll() 返回 None 表示进程仍在运行，任一服务退出都会结束本次联动启动。
        while all(p.poll() is None for p in children):
            if (hik or dual_mode) and stop_file.exists():
                return
            for stage, proc in list(agents.items()):
                if proc.poll() is not None:
                    print(f"{stage} 采集进程退出，平台继续运行。请检查相机和配置。", flush=True)
                    agents.pop(stage)
            time.sleep(1)
        if hik and stop_file.exists():
            return
        raise RuntimeError("有服务意外退出，已停止本组进程")
    except KeyboardInterrupt:
        pass
    finally:
        if agents:
            stop_file.touch()
            for agent in agents.values():
                try:
                    agent.wait(timeout=18)
                except subprocess.TimeoutExpired:
                    agent.terminate()
                    agent.wait(timeout=8)
        if hik and hik.poll() is None:
            # 让采集进程先停止取流、恢复临时曝光，再关闭接收端。
            stop_file.touch()
            try:
                hik.wait(timeout=18)
            except subprocess.TimeoutExpired:
                pass
        # 按启动的相反顺序先停采集端和网关，最后停 API。超时后结束仍未退出的子进程。
        for p in reversed(children):
            if p.poll() is None:
                p.terminate()
        for p in children:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()


if __name__ == "__main__":
    run()
