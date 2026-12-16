"""一台采集电脑运行一个进程，持续上报单路画面，按配置间隔单独归档照片。

相机线程不断替换内存中的最新画面，上传线程每次只取一帧。掉线期间不建立
待发队列，也不在本机写入照片。接收电脑统一保存记录和素材并向看板推送变化。
"""

import argparse
from configparser import ConfigParser, Error as ConfigError
from contextlib import nullcontext
from datetime import datetime, timezone
from math import isfinite
import os
from pathlib import Path
from secrets import token_hex
from threading import Condition, Event, Thread
from time import monotonic, sleep
from urllib.parse import urlsplit

import requests

if __package__:
    from .inspect_client import InspectClient, SIDES, checked_id, server_url
else:
    from inspect_client import InspectClient, SIDES, checked_id, server_url


DEFAULT_CONFIG = Path(__file__).resolve().with_name("camera.ini")


def load_config(path):
    """读取当前电脑的独立配置。令牌从环境变量或配置旁的文件读取，不回显配置内容。"""
    if not path.is_file():
        raise ValueError("请将 camera.ini.example 复制为 camera.ini，填写接收地址和本机相机编号。")
    config = ConfigParser(interpolation=None)
    try:
        with path.open(encoding="utf-8-sig") as stream:
            config.read_file(stream)
        options = config["camera"]
        server = server_url(options["server"].strip())
        station = checked_id(options["station"].strip())
        camera = checked_id(options["camera_id"].strip())
        side = options["side"].strip().lower()
        source = options["source"].strip()
        interval = options.getfloat("interval", 1.0)
        archive = options.getfloat("archive_seconds", 60.0)
    except (OSError, ConfigError, KeyError, ValueError):
        raise ValueError("无法读取相机配置，请按示例检查 [camera] 各项、地址、编号及 UTF-8 编码。") from None
    if not source or side not in SIDES:
        raise ValueError("请填写 source，并将 side 设为 front、back、left、right、top 或 bottom。")
    if not isfinite(interval) or not 0 < interval <= 86400 or not isfinite(archive) or archive < 0:
        raise ValueError("interval 须大于零且不超过一天，archive_seconds 须为非负秒数。")
    token = os.environ.get("INSPECT_TOKEN", "").strip()
    if not token:
        try:
            token = path.with_name("device-token.txt").read_text(encoding="utf-8-sig").strip()
        except (OSError, UnicodeError):
            raise ValueError("请在配置文件旁放置 device-token.txt，或设置 INSPECT_TOKEN。") from None
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        raise ValueError("设备令牌为空或格式不正确。")
    return server, station, camera, side, source, interval, archive, token


def parse_source(value):
    """把 USB 序号转换成整数，或从配置和环境变量解析 RTSP 流地址。"""
    if value.isdecimal() and len(value) <= 4:
        return int(value)
    source = os.environ.get(value[1:], "") if value.startswith("@") else value
    try:
        url = urlsplit(source)
        if url.scheme in ("rtsp", "rtsps") and url.hostname:
            if url.username is None or value.startswith("@"):
                return source
    except ValueError:
        pass
    raise ValueError("source 应为 USB 序号或 RTSP 地址。带账号时请用 @环境变量名。")


class LatestCamera:
    """后台连续收帧，读取失败时释放设备并重新打开。每台电脑只保留一路最新画面。"""

    def __init__(self, source):
        """只在真实相机模式加载 OpenCV，避免模拟模式访问任何硬件。"""
        self.source = parse_source(source)
        os.environ.setdefault("OPENCV_LOG_LEVEL", "SILENT")
        os.environ.setdefault("OPENCV_FFMPEG_LOGLEVEL", "-8")
        import cv2

        self.cv = cv2
        self.stop = Event()
        self.changed = Condition()
        self.latest = None
        self.reader = Thread(target=self.read_loop, daemon=True)

    def __enter__(self):
        """启动唯一的相机读取线程。"""
        self.reader.start()
        return self

    def __exit__(self, *_):
        """通知读帧循环停止，并给驱动留出释放相机的时间。"""
        self.stop.set()
        self.reader.join(timeout=3)

    def read_loop(self):
        """驱动断开后最多每 30 秒尝试重连一次，连接成功收到首帧后重置等待时间。"""
        cv = self.cv
        delay = 1
        while not self.stop.is_set():
            cap = None
            try:
                if isinstance(self.source, int):
                    cap = cv.VideoCapture(self.source)
                else:
                    # 限制网络相机打开和读取的等待时间，避免断流后永久卡在 read。
                    cap = cv.VideoCapture(self.source, cv.CAP_FFMPEG, [
                        cv.CAP_PROP_OPEN_TIMEOUT_MSEC, 6000, cv.CAP_PROP_READ_TIMEOUT_MSEC, 6000,
                    ])
                while not self.stop.is_set() and cap.isOpened():
                    ok, pixels = cap.read()
                    if not ok or pixels is None:
                        break
                    delay = 1
                    with self.changed:
                        self.latest = (monotonic(), datetime.now(timezone.utc), pixels)
                        self.changed.notify_all()
            except cv.error:
                pass  # 设备底层异常可能带有 RTSP 凭据，不打印原始异常。
            finally:
                if cap is not None:
                    cap.release()
            if not self.stop.is_set():
                print(f"相机断开，{delay} 秒后重新连接。", flush=True)
                self.stop.wait(delay)
                delay = min(30, delay * 2)

    def capture(self):
        """只取本次采样开始后收到的新帧，再在锁外压缩，避免重复上传断线前的旧图。"""
        start = monotonic()
        with self.changed:
            if not self.changed.wait_for(lambda: self.latest is not None and self.latest[0] >= start, 12):
                raise RuntimeError("尚未收到新画面，请检查相机连接")
            _, stamp, pixels = self.latest
        try:
            ok, raw = self.cv.imencode(".jpg", pixels, [self.cv.IMWRITE_JPEG_QUALITY, 88])
            if not ok:
                raise RuntimeError("编码失败")
            return stamp, raw.tobytes()
        except self.cv.error:
            raise RuntimeError("无法编码相机画面") from None


def simulated_frame(index, side):
    """用带模拟标识的三件样本轮换指定视角，走与现场相同的 HTTP 上传流程。"""
    if __package__:
        from .demo import jpeg
    else:
        from demo import jpeg
    return datetime.now(timezone.utc), jpeg(index % 3, side)


def archive_pid(camera, stamp):
    """用设备号前缀、UTC 收帧时间和随机后缀组成最长 48 位的独立照片编号。"""
    return f"{camera[:22]}-{stamp:%Y%m%dT%H%M%SZ}-{token_hex(4)}"


def run(path, simulate=False, cycles=0):
    """持续上传最新帧，首张及到期帧同时归档。cycles 为零时自动重试并始终跳过积压画面。"""
    server, station, camera, side, source, interval, archive, token = load_config(path)
    mode = "模拟" if simulate else "相机"
    policy = f"首帧及每 {archive:g} 秒归档" if archive else "仅预览"
    print(f"{mode}采集 · {station} / {camera} / {side} · 每 {interval:g} 秒上传 · {policy}", flush=True)
    print("按 Ctrl+C 停止。断线时仅保留最新画面。", flush=True)
    capture = nullcontext() if simulate else LatestCamera(source)
    with InspectClient(server, token, station) as api, capture as device:
        sent, retry = 0, 1
        next_archive = 0.0
        while not cycles or sent < cycles:
            start = monotonic()
            try:
                stamp, image = simulated_frame(sent, side) if simulate else device.capture()
                pid = None
                fields = {}
                if archive and monotonic() >= next_archive:
                    pid = archive_pid(camera, stamp)
                    fields = dict(pid=pid, side=side, name=f"{camera} {mode}定时照片")
                # 普通预览完全省略 pid 和 side，不建零件记录。归档帧同时更新预览，
                # 只保存该视角照片，不向结果接口提交合格或不合格结论。
                result = api.frame(camera, image, captured_at=stamp.isoformat(), **fields)
                if pid and not result.get("archived"):
                    raise RuntimeError("照片未确认归档")
                if pid:
                    next_archive = start + archive
                    print(f"照片已归档  {pid}  待判定", flush=True)
                if result.get("preview_updated") is False:
                    raise RuntimeError("预览保留了较新的画面，请核对设备时钟及相机编号")
            except (requests.RequestException, RuntimeError, ValueError) as exc:
                # 网络库的异常可能含请求细节。只输出固定提示或客户端生成的接口状态。
                reason = str(exc) if isinstance(exc, RuntimeError) else "请检查接收地址、网络或图片格式"
                if cycles:
                    raise RuntimeError(reason) from None
                print(f"上传未确认，{retry} 秒后重试。{reason}", flush=True)
                sleep(retry)
                retry = min(retry * 2, 30)
                continue
            sent += 1
            if sent == 1 or retry > 1 or sent % 30 == 0 or sent == cycles:
                print(f"{stamp.astimezone():%H:%M:%S}  {camera} 已上传 {sent} 帧", flush=True)
            retry = 1
            if not cycles or sent < cycles:
                sleep(max(0, start + interval - monotonic()))


def main():
    """解析配置路径与验收参数。只有显式指定 --simulate 才使用模拟图像。"""
    parser = argparse.ArgumentParser(description="单机单相机自动采集")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="相机配置文件路径")
    parser.add_argument("--simulate", action="store_true", help="使用模拟图，不连接相机")
    parser.add_argument("--cycles", type=int, default=0, help="验收上传次数，0 表示持续运行")
    args = parser.parse_args()
    if args.cycles < 0:
        parser.error("--cycles 不能为负数")
    try:
        run(args.config, args.simulate, args.cycles)
    except KeyboardInterrupt:
        print("\n已停止采集。")
    except ImportError:
        parser.exit(1, "依赖不完整，请使用 start_camera.cmd 启动并检查 Python 环境。\n")
    except (ValueError, RuntimeError) as exc:
        parser.exit(1, f"采集未完成，{exc}\n")


if __name__ == "__main__":
    main()
