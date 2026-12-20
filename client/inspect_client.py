"""现场采集客户端。运行 python -m client.inspect_client --help 查看命令。

命令行的 frame 上传单张图片，live 从已配置的多路相机收帧。现场业务程序也可直接
使用 InspectClient，将图片、三维模型、传感器读数和检测结果分别交给对应的方法。
图片和模型采用 multipart 文件上传，读数和判定采用 JSON。后端根据设备令牌确认
工位权限，再按相机编号、零件编号或传感器编号保存相应数据并通知看板。
"""

import argparse
from datetime import datetime, timezone
import ipaddress
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

import requests

DEFAULT_URL = "http://127.0.0.1:8765"
# 视角值与后端六面归档字段一致。模拟程序也按此顺序为六台虚拟相机编号。
SIDES = ("front", "back", "left", "right", "top", "bottom")
# 允许明文连接的回环及私网地址段。连接其他地址时需启用 HTTPS 保护随请求发送的设备令牌。
LOCAL_NETS = tuple(
    map(
        ipaddress.ip_network,
        (
            "127.0.0.0/8",
            "10.0.0.0/8",
            "172.16.0.0/12",
            "192.168.0.0/16",
            "::1/128",
            "fc00::/7",
        ),
    )
)


def server_url(value):
    """公网服务必须显式指定 HTTPS，明文仅允许本机或私网 IP。"""
    url = urlsplit(value)
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or url.path not in ("", "/")
        or url.query
        or url.fragment
        or "%" in url.netloc
    ):
        raise ValueError("请输入完整的服务地址，不含账号、路径和查询参数")
    try:
        addr = ipaddress.ip_address(url.hostname)
    except ValueError:
        # 域名先转为标准 ASCII 形式再检查各段。只对 localhost 特判并固定到回环地址。
        host = url.hostname.encode("idna").decode("ascii")
        if len(host) > 253 or any(
            not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", p) for p in host.split(".")
        ):
            raise ValueError("无效服务域名") from None
        if url.scheme == "http":
            if host != "localhost":
                raise ValueError("通过域名访问请使用 HTTPS") from None
            host = "127.0.0.1"
    else:
        if url.scheme == "http" and not any(addr in network for network in LOCAL_NETS):
            raise ValueError("公网地址仅支持 HTTPS")
        host = f"[{addr}]" if addr.version == 6 else str(addr)
    port = f":{url.port}" if url.port is not None else ""
    return f"{url.scheme}://{host}{port}"


def checked_id(value):
    """按服务端的编号规则校验工位、相机、零件或传感器 ID，尽早提示输入错误。"""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,47}", value):
        raise ValueError("ID 必须以英文字母或数字开头，总长最多 48 位，可包含 . _ -")
    return value


def utc_now():
    """生成带 UTC 时区的毫秒时间戳，便于后端按采集先后区分新帧与迟到的旧帧。"""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class InspectClient:
    """同一个客户端实例对应一个工位，HTTP 请求串行发送。

    模拟器和现场程序均使用设备令牌。通过 with 创建实例可以复用 HTTP 连接，
    并在退出时关闭会话。每个方法独立提交一次请求，调用方可检查返回字典中的更新状态。
    """

    def __init__(self, base_url=None, token=None, station="ST-03"):
        """优先使用显式传入的地址和令牌，未提供时分别读取 INSPECT_URL 和 INSPECT_TOKEN。"""
        self.url = server_url(base_url or os.getenv("INSPECT_URL") or DEFAULT_URL)
        self.station = checked_id(station)
        key = (token or os.getenv("INSPECT_TOKEN") or "").strip()
        if not key or not key.isascii() or not key.isprintable() or " " in key:
            raise ValueError("请先在环境变量 INSPECT_TOKEN 中配置有效令牌")
        self.session = requests.Session()
        self.session.trust_env = False  # 跳过系统代理与 .netrc，令牌只发送给指定主机。
        self.session.headers["Authorization"] = "Bearer " + key

    def __enter__(self):
        """允许采集循环用 with 共享当前客户端及其 HTTP 连接。"""
        return self

    def __exit__(self, *_):
        """退出 with 时关闭会话，让异常继续传给上层处理。"""
        # 正常结束或上报中途抛出异常，均释放会话持有的连接。
        self.session.close()

    def _post(self, path, **kwargs):
        """统一发送设备写入请求并核对 HTTP 状态与业务响应。

        超时元组的两个值分别是连接等待和读取等待的秒数。禁止跟随重定向，以免
        设备凭据和生产数据被发往其他位置。出错时只报告接口名及状态，不回显令牌。
        """
        response = self.session.post(
            self.url + "/api/v1/" + path,
            timeout=(4, 20),
            allow_redirects=False,
            verify=True,
            **kwargs,
        )
        if response.status_code != 200:
            raise RuntimeError(f"{path} 请求失败，HTTP {response.status_code}")
        body = response.json()
        # ok 表示服务接受了请求。旧数据迟到时，preview_updated 或 archived 仍可能为 False。
        if not isinstance(body, dict) or body.get("ok") is not True:
            raise RuntimeError(f"{path} 返回结果未确认成功")
        return body

    def frame(self, camera_id, image, *, pid=None, side=None, name=None, captured_at=None,
              can_capture=False, capture_id=None):
        """image 是 JPEG 或 PNG 字节。省略 pid 和 side 时仅刷新预览。

        camera_id 区分同工位的不同相机。给出 pid 和 side 时，后端还会将原图归入
        该零件对应的视角。同一零件的多张照片共享 pid，每个角度单独调用一次。
        返回值中的 preview_updated 表示预览是否更新，archived 表示是否更新了归档。
        """
        fields = {"station": self.station, "camera_id": checked_id(camera_id)}
        # 采集端通过预览回执接收一次性抓拍请求，无需开放反向连接端口。
        # 补交原图只传票据，由接收端校验相机、工位和待拍视角。
        if capture_id is not None:
            if not capture_id or pid is not None or side is not None:
                raise ValueError("按需抓拍由接收端确定零件和视角")
            fields["capture_id"] = capture_id
        elif can_capture:
            fields["can_capture"] = "true"
        if len(image) > 8 * 1024 * 1024:
            raise ValueError("单张图片上限为 8 MiB，请降低分辨率或调整 JPEG 压缩质量")
        if (pid is None) != (side is None):
            raise ValueError("pid 与 side 必须同时传入或同时省略")
        if pid is not None:
            if side not in SIDES:
                raise ValueError("无效视角，请使用 " + ", ".join(SIDES))
            fields.update(pid=checked_id(pid), side=side)
        if name:
            fields["name"] = name
        if captured_at:
            # 从现场时区换算为 UTC，保留原始采集时刻。网络上传顺序可能与收帧顺序不同。
            when = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
            if when.tzinfo is None:
                raise ValueError("captured_at 需要带时区，例如 2026-01-01T00:00:00Z")
            fields["captured_at"] = when.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        # 根据文件头选择 multipart 中的文件名和媒体类型。后端会进一步解码图片并检查尺寸。
        if image.startswith(b"\xff\xd8"):
            photo = ("frame.jpg", image, "image/jpeg")
        elif image.startswith(b"\x89PNG\r\n\x1a\n"):
            photo = ("frame.png", image, "image/png")
        else:
            raise ValueError("请提供 JPEG 或 PNG 图片")
        return self._post("frames", data=fields, files={"image": photo})

    def model(self, pid, glb):
        """上传可独立加载的二进制 glTF 2.0 模型。"""
        # 与六面照片使用同一 pid。设备模型接口的文件字段名是 file，图片接口则使用 image。
        if not glb.startswith(b"glTF") or len(glb) > 32 * 1024 * 1024:
            raise ValueError("模型须是 32 MiB 以内的 GLB 文件")
        return self._post(
            "models",
            data={"station": self.station, "pid": checked_id(pid)},
            files={"file": ("model.glb", glb, "model/gltf-binary")},
        )

    def telemetry(self, device_id, **values):
        """一次上报同一传感设备的一个或多个读数，例如 temperature_c 和 humidity_pct。

        调用方按指标名传入数值，单位由字段约定。后端按设备保存历史记录，
        同时为该工位的每个指标维护最新值，供看板底部显示。
        """
        return self._post(
            "telemetry",
            json={
                "station": self.station,
                "device_id": checked_id(device_id),
                "values": values,
            },
        )

    def result(self, pid, state, name, test_data="", defect_info=""):
        """按零件编号提交外部检测程序或人工给出的结论、检测明细和缺陷说明。

        尚无判定时可以先上传照片，等结果确定后再调用此方法。预览和图片归档本身
        不会推断合格与否，后端只把已有结论的零件计入合格率分母。
        """
        if state not in (0, 1):
            raise ValueError("state 只能是 1（合格）或 0（不合格）")
        return self._post(
            "results",
            json={
                "station": self.station,
                "pid": checked_id(pid),
                "state": int(state),
                "name": name,
                "test_data": test_data,
                "defect_info": defect_info,
            },
        )


def main():
    """解析单图上传或多相机采集参数，复用同一套工位认证和错误处理。"""
    ap = argparse.ArgumentParser(description="检测看板现场上传客户端")
    ap.add_argument("--url", help="服务地址，默认使用 INSPECT_URL，公网须使用 HTTPS")
    ap.add_argument("--station", default="ST-03")
    commands = ap.add_subparsers(dest="command", required=True)
    image = commands.add_parser("frame", help="单张图片预览或归档")
    image.add_argument("image", type=Path)
    image.add_argument("--camera-id", required=True)
    image.add_argument("--pid")
    image.add_argument("--side", choices=SIDES)
    image.add_argument("--name")
    image.add_argument("--captured-at", help="ISO 8601 时间，带 Z 或时区偏移")
    live = commands.add_parser("live", help="多路预览，回车触发同一件零件的多面采集")
    live.add_argument("--camera", action="append", required=True, help="例如 front=0、top=@TOP_RTSP")
    live.add_argument("--interval", type=float, default=2, help="预览上传间隔（秒）")
    live.add_argument("--name", default="现场零件")
    live.add_argument("--once", metavar="PID", help="指定零件编号，采一组即退出")
    args = ap.parse_args()
    try:
        with InspectClient(args.url, station=args.station) as api:
            if args.command == "frame":
                response = api.frame(
                    args.camera_id,
                    args.image.read_bytes(),
                    pid=args.pid,
                    side=args.side,
                    name=args.name,
                    captured_at=args.captured_at,
                )
                if args.pid is None:
                    print(
                        "已更新预览" if response.get("preview_updated", True) else "保留了原有较新的预览"
                    )
                elif response.get("archived", True):
                    print(f"已保存 {args.pid} / {args.side}")
                else:
                    print(f"{args.pid} / {args.side} 保留了原有较新的归档图片")
            else:
                # 只有 live 子命令才加载相机模块，单张文件上传和模拟上报无需安装 OpenCV。
                if __package__:
                    from .cameras import run
                else:
                    from cameras import run
                run(api, args)
    except (OSError, RuntimeError, ValueError, ImportError, requests.RequestException) as exc:
        ap.exit(1, f"上传未完成，{exc}\n")
    except KeyboardInterrupt:
        print("\n采集已停止")


if __name__ == "__main__":
    main()
