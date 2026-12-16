"""OpenCV 可选模块。仅执行 live 子命令时才打开配置的设备。

每路相机各用一个后台线程读取画面，主线程按定时器或操作员指令选择新帧并上传。
预览只刷新相机最新画面。保存零件时，同一次触发采集的各个视角使用同一个零件编号。
网页上的预览按钮控制浏览器是否查看已有画面，现场采集由本模块独立运行。
"""

from contextlib import ExitStack
import math
import os
import sys
from queue import Queue, Empty
from threading import Condition, Event, Thread
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

if __package__:
    from .inspect_client import SIDES, checked_id, utc_now
else:
    from inspect_client import SIDES, checked_id, utc_now


def parse_cameras(specs):
    """把重复传入的“视角=来源”配置转换为视角到 USB 序号或 RTSP 地址的映射。"""
    cameras = {}
    for spec in specs:
        side, _, value = spec.partition("=")
        if side not in SIDES or not value or side in cameras:
            raise ValueError("每个视角只能指定一次，例如 --camera front=0 --camera top=1")
        if value.isdecimal():
            # OpenCV 使用整数选择本机相机。传入字符串 "0" 会被当作文件名处理。
            source = int(value)
        else:
            # 含账号的流地址从环境变量读取，避免将凭据直接写进命令行。
            source = os.getenv(value[1:], "") if value.startswith("@") else value
            try:
                url = urlsplit(source)
                valid = url.scheme in ("rtsp", "rtsps") and url.hostname
                if url.username is not None and not value.startswith("@"):
                    raise ValueError
                if not valid:
                    raise ValueError
            except (TypeError, ValueError):
                raise ValueError(f"{side} 需要 USB 编号或 RTSP 地址，带账号时请用 @环境变量名") from None
        if source in cameras.values():
            raise ValueError("多面采集需要为每个视角配置不同的设备")
        cameras[side] = source
    return cameras


class Camera:
    """每路持续取流，只保留最新一帧，避免等待网络时旧帧堆积。"""

    def __init__(self, cv2, source, side):
        """启动本路读取线程。条件变量通知新帧到达，独立的停止事件用于请求退出。"""
        self.cv2, self.side = cv2, side
        self.stop = Event()
        self.condition = Condition()
        self.frame = None
        self.failed = False
        self.thread = Thread(target=self._read, args=(source,), daemon=True)
        self.thread.start()

    def _read(self, source):
        """持续替换最新帧，退出或失去连接时通知正在等待本路画面的调用者。"""
        cap = None
        try:
            cap = self.cv2.VideoCapture(source)
            while not self.stop.is_set() and cap.isOpened():
                ok, pixels = cap.read()
                if not ok:
                    break
                with self.condition:
                    # 单调时钟用于本机比较触发先后，不会因系统校时跳变。UTC 时间随照片上报。
                    # 两者都是主机收到画面的时间，不能用来证明不同相机的快门同步。
                    self.frame = (monotonic(), utc_now(), pixels)
                    self.condition.notify_all()
        except self.cv2.error:
            pass  # 不打印可能包含 RTSP 账号的底层错误文本。
        finally:
            with self.condition:
                self.failed = True
                self.condition.notify_all()
            if cap is not None:
                cap.release()

    def fresh_frame(self, after):
        """等待主机在触发时刻之后收到的画面。每次等待最多 10 秒，断流时提前退出。"""
        with self.condition:
            ready = self.condition.wait_for(
                lambda: self.failed or (self.frame is not None and self.frame[0] >= after),
                timeout=10,
            )
            if self.failed or not ready:
                raise RuntimeError(f"{self.side} 未收到新画面，请检查相机配置和连接")
            return self.frame

    def close(self):
        """通知读取线程停止，最多等待 2 秒。摄像头句柄由读取线程在 finally 中释放。"""
        self.stop.set()
        self.thread.join(timeout=2)


def upload_group(api, sources, cv2, pid, name):
    """采集各个已配置视角并逐张上传。传入 pid 时归档，省略时只刷新预览。

    先收齐并编码，再开始发送，避免第一台相机的上传耗时影响后续相机的选帧时刻。
    每张照片使用独立的 HTTP 请求，若中途失败，前面成功的照片可能已经保存。
    """
    # 先取齐各路在同一次触发之后的新帧，再开始网络传输。
    trigger = monotonic()
    frames = [(s, cam.fresh_frame(trigger)) for s, cam in sources.items()]
    photos = []
    for side, (_, timestamp, pixels) in frames:
        ok, jpeg = cv2.imencode(".jpg", pixels, [cv2.IMWRITE_JPEG_QUALITY, 90])
        if not ok:
            raise RuntimeError(f"{side} 无法编码为 JPEG")
        photos.append((side, timestamp, jpeg.tobytes()))
    if pid:
        print(f"开始保存 {pid}，中途失败请复用这个 PID 补传。", flush=True)
    for side, timestamp, data in photos:
        # 本命令用视角生成稳定的相机编号。预览时仍带相机编号，但同时省略 pid 和 side。
        response = api.frame(
            "CAM-" + side,
            data,
            pid=pid,
            side=side if pid else None,
            name=name if pid else None,
            captured_at=timestamp,
        )
        if pid and response.get("archived") is False:
            raise RuntimeError(f"{pid} / {side} 已有时间更新的归档图片，请核对设备时钟")
    if pid:
        times = [frame[0] for _, frame in frames]
        print(f"{pid} 已保存 {len(frames)} 面，主机收帧时间差 {(max(times)-min(times))*1000:.0f} ms")


def read_commands(commands):
    """在独立线程等候键盘输入，避免阻塞定时预览。收到 q 或输入结束时通知主线程退出。"""
    for line in sys.stdin:
        if line.strip() == "q":
            break
        commands.put(line.strip())
    commands.put("q")


def run(api, args):
    """启动现场采集。指定 --once 时保存一组后退出，否则循环处理预览和人工触发。"""
    configs = parse_cameras(args.camera)
    if not math.isfinite(args.interval) or args.interval <= 0:
        raise ValueError("预览间隔必须是正数")
    if args.once is not None:
        checked_id(args.once)
    try:
        import cv2
    except ImportError:
        raise ImportError("live 模式需先安装 opencv-python") from None

    # 每建立一路就登记其关闭方法，后续任一相机或网络请求失败时也会清理已有相机。
    with ExitStack() as stack:
        sources = {}
        for side, source in configs.items():
            cam = Camera(cv2, source, side)
            stack.callback(cam.close)
            sources[side] = cam
        if args.once:
            upload_group(api, sources, cv2, args.once, args.name)
            return

        print("预览运行中。输入零件编号并回车保存，直接回车自动编号。输入 q 后回车退出。")
        commands = Queue()
        Thread(target=read_commands, args=(commands,), daemon=True).start()
        due = monotonic()
        while True:
            # 等待直到下一次预览到期。有输入则优先保存零件，空行会自动生成编号。
            # 每次上传结束后再计算下次预览时刻，网络较慢时不会堆积待发送的旧帧。
            try:
                line = commands.get(timeout=max(0, due - monotonic()))
            except Empty:
                upload_group(api, sources, cv2, None, None)
            else:
                if line == "q":
                    return
                pid = checked_id(line) if line else "PART-" + uuid4().hex[:16]
                upload_group(api, sources, cv2, pid, args.name)
            due = monotonic() + args.interval
