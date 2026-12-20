"""A 表面、B 尺寸工位共用的采集程序。设备只主动访问预览、领单和交图三个接口。

预览可以丢帧，任务照片不允许用预览替代。先将任务号、拍摄时间和原图写入本机队列，
再提交给接收端。网络超时使用同一份原图重试，不对移动中的下一件工件重复拍摄。
"""

import argparse
from configparser import ConfigParser, Error as ConfigError
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from io import BytesIO
import math
import os
from pathlib import Path
import sqlite3
from time import monotonic, sleep

from PIL import Image
import requests

if __package__:
    from .camera_agent import LatestCamera, hik_jpeg
    from .dual_queue import open_queue, now
    from .dual_sim import render
    from .inspect_client import server_url
else:
    from camera_agent import LatestCamera, hik_jpeg
    from dual_queue import open_queue, now
    from dual_sim import render
    from inspect_client import server_url


@dataclass(frozen=True)
class Config:
    stage: str
    server: str
    source: str
    interval: float
    path: Path
    queue: Path
    simulate: bool
    token: str = field(repr=False)


def load_config(stage, path, simulate=False):
    """不复用旧版设备令牌。独立采集机的模拟凭据和正式凭据分别放置。"""
    if stage not in ("A", "B"):
        raise ValueError("双工位的 stage 必须为 A 或 B。")
    path = Path(path).resolve()
    parser = ConfigParser(interpolation=None)
    try:
        with path.open(encoding="utf-8-sig") as file:
            parser.read_file(file)
        options = parser["camera"]
        configured = options["stage"].strip().upper()
        source = options["source"].strip()
        interval = options.getfloat("interval", 1.0)
    except (OSError, ValueError, KeyError, ConfigError):
        raise ValueError("无法读取双工位配置，请核对 [camera]、文件路径和 UTF-8 编码。") from None
    if configured != stage:
        raise ValueError("配置中的工位和启动参数不一致。")
    if not math.isfinite(interval) or not .2 <= interval <= 30:
        raise ValueError("预览间隔 interval 应在 0.2 到 30 秒之间。")
    if source != "hikrobot" and not (source.isdecimal() and len(source) <= 4):
        raise ValueError("source 只能是 hikrobot 或普通 USB 相机序号。模拟请使用 --simulate。")
    origin = os.getenv("INSPECT_DUAL_SERVER") or options.get("server", "").strip()
    if not origin:
        raise ValueError("请在 server 中填写 B 电脑的局域网接收地址。")
    server = server_url(origin)
    token = os.getenv("INSPECT_DUAL_TOKEN", "").strip()
    if not token:
        if stage == "B":
            raise ValueError("B 站由接收端启动器传入 INSPECT_DUAL_TOKEN，请使用双工位启动脚本。")
        if os.getenv("INSPECT_DUAL_SERVER") and server != server_url(options.get("server", "").strip()):
            raise ValueError("使用环境变量改接收地址时，必须同时传入该地址的 INSPECT_DUAL_TOKEN。")
        name = f"dual-{stage.lower()}{'-demo' if simulate else ''}-token.txt"
        try:
            token = path.with_name(name).read_text(encoding="utf-8-sig").strip()
        except (OSError, UnicodeError):
            raise ValueError(f"请在配置旁放置本工位的 {name} 或设置 INSPECT_DUAL_TOKEN。") from None
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        raise ValueError("采集令牌格式错误，请只填写令牌本身。")
    queue = Path(os.getenv("INSPECT_DUAL_QUEUE") or path.parent / "dual-data" / f"{stage.lower()}.sqlite")
    if not queue.is_absolute():
        raise ValueError("INSPECT_DUAL_QUEUE 必须是本机 SQLite 文件的绝对路径。")
    return Config(stage, server, source, interval, path, queue, simulate, token)


class Receiver:
    """仅对绑定接收端发送 Authorization。关闭代理、自动重定向和 .netrc 凭据回退。"""

    def __init__(self, config):
        self.config = config
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers["Authorization"] = "Bearer " + config.token
        self.simulated = str(config.simulate).lower()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.session.close()

    def _post(self, endpoint, **kwargs):
        result = self.session.post(f"{self.config.server}/api/v2/device/{endpoint}",
                                   allow_redirects=False, timeout=(3, 12 if endpoint == "complete" else 4),
                                   verify=True, **kwargs)
        if endpoint == "complete" and result.status_code in (409, 410):
            return None
        if result.status_code != 200:
            raise RuntimeError(f"接收端 {endpoint} 未确认，HTTP {result.status_code}")
        payload = result.json()
        if not isinstance(payload, dict) or payload.get("ok", endpoint == "claim") is not True:
            raise RuntimeError(f"接收端 {endpoint} 未确认成功")
        return payload

    def claim(self):
        reply = self._post("claim", json={})
        if "task" not in reply:
            raise RuntimeError("领单响应缺少 task")
        task = reply["task"]
        if task is None:
            return None
        if (not isinstance(task, dict) or task.get("stage") != self.config.stage
                or type(task.get("attempt")) is not int or not 0 <= task["attempt"] < 2**31
                or any(not isinstance(task.get(k), str) or not 0 < len(task[k]) <= 256
                       or not task[k].isprintable() for k in ("task_id", "pid"))):
            raise RuntimeError("任务标识或工位不匹配，未执行拍照")
        return task

    def preview(self, stamp, image):
        self._post("preview", data={"simulated": self.simulated, "captured_at": stamp},
                   files={"image": ("preview.jpg", image, "image/jpeg")})

    def submit(self, record):
        """每次重传使用原任务号、时间和字节，不替换为当前画面。"""
        fields = {"task_id": record["task_id"], "simulated": self.simulated,
                  "captured_at": record["captured_at"]}
        if record["error"]:
            fields["error"] = record["error"]
            # 无图时仍发 multipart，错误及时间保存在一般表单字段中。
            files = {key: (None, value) for key, value in fields.items()}
            return self._post("complete", files=files) is not None
        return self._post("complete", data=fields,
                          files={"image": ("capture.jpg", record["image"], "image/jpeg")}) is not None


def _sample(config, camera, full):
    """任务必须等待领单后新到的一帧。预览只取最近画面，不能因相机掉线阻塞领单和补传。"""
    if config.simulate:
        stamp = datetime.now(timezone.utc)
        image = render(config.stage, stamp)
    else:
        if full:
            stamp, pixels = camera.fresh_frame()
        else:
            with camera.changed:
                latest = camera.latest
            if latest is None or monotonic() - latest[0] > 2:
                return None
            _, stamp, pixels = latest
        if camera.hik:
            image = pixels
        else:
            # OpenCV 普通摄像头返回 BGR。转换后统一使用 Pillow 保留分辨率或派生预览。
            if pixels.ndim == 2:
                image = Image.fromarray(pixels)
            else:
                image = Image.fromarray(camera.cv.cvtColor(pixels, camera.cv.COLOR_BGR2RGB))
    if full:
        if image.width*image.height > 24_000_000 or min(image.size) < 2:
            raise RuntimeError("原图尺寸超出接收端限制")
        raw = hik_jpeg(image, archive=True)
    else:
        ratio = min(1, 640/image.width, 400/image.height)
        if ratio < 1:
            image = image.resize((max(1, round(image.width*ratio)), max(1, round(image.height*ratio))),
                                 reducing_gap=2.0)
        out = BytesIO()
        image.save(out, "JPEG", quality=66)
        raw = out.getvalue()
        if len(raw) > 1024**2:
            raise RuntimeError("预览图超过 1 MiB")
    return stamp.isoformat(), raw


def acquire(task, config, camera, queue, on_capture=None):
    """可选算法扩展接收本工位任务、采集时间和原始 JPEG，默认不加载算法、不产生结论。"""
    if not queue.reserve(task):
        return
    try:
        stamp, image = _sample(config, camera, full=True)
    except (RuntimeError, ValueError, OSError):
        queue.save(task["task_id"], now(), error="取图或编码失败，请检查本工位相机")
        return
    queue.save(task["task_id"], stamp, image=image)
    if on_capture:
        # 只供已安装的本地算法投递异步任务。回调不能替换原图或阻止原图补传。
        try:
            on_capture(dict(task), stamp, image)
        except Exception:
            print("算法扩展未能接收任务，继续提交原图。", flush=True)


def deliver(queue, api):
    """成功后释放图像；过期或被取消的任务保留本地记录，网络异常保留 pending。"""
    record = queue.pending()
    if not record:
        return False
    accepted = api.submit(record)
    queue.finish(record["task_id"], accepted)
    outcome = ("采集失败已上报" if record["error"] else "原图已确认") if accepted else "任务已失效，本地保留"
    print(f"{record['task_id']}  {outcome}", flush=True)
    return True


def _stop(stop_file):
    return stop_file is not None and stop_file.is_file()


def run(config, on_capture=None):
    """网络故障时只重传持久队列，待确认后再领取下一件任务。预览不进入队列。"""
    stop = os.getenv("INSPECT_STOP_FILE")
    stop_file = Path(stop) if stop else None
    if _stop(stop_file):
        return
    mode = "模拟源" if config.simulate else "真实相机"
    print(f"{config.stage} 工位 · {mode} · 预览间隔 {config.interval:g} 秒 · Ctrl+C 停止", flush=True)
    device = nullcontext() if config.simulate else LatestCamera(config.source, config.path)
    retry, preview_due = 1, 0
    online = False
    with open_queue(config.queue, config.server, config.stage, config.simulate) as queue, \
            Receiver(config) as api, device as camera:
        while not _stop(stop_file):
            try:
                if deliver(queue, api):
                    retry = 1
                    continue
                if monotonic() >= preview_due:
                    sample = _sample(config, camera, full=False)
                    online = sample is not None
                    if online:
                        api.preview(*sample)
                    preview_due = monotonic() + (config.interval if online else .4)
                # 预览接口校验模拟标志。未取得真实新帧或连接未核实前不要抢占工位任务。
                if online and not _stop(stop_file):
                    task = api.claim()
                    if task:
                        acquire(task, config, camera, queue, on_capture)
                        deliver(queue, api)
                retry, wait = 1, min(.4, config.interval)
            except (requests.RequestException, RuntimeError, ValueError) as exc:
                online, preview_due = False, 0
                reason = str(exc) if isinstance(exc, RuntimeError) else "网络异常或接收响应无效"
                print(f"{reason}，{retry} 秒后重连。", flush=True)
                wait, retry = retry, min(retry*2, 8)
            until = monotonic() + wait
            while not _stop(stop_file) and (remaining := until-monotonic()) > 0:
                sleep(min(.2, remaining))


def main():
    parser = argparse.ArgumentParser(description="双工位相机自动采集")
    parser.add_argument("--stage", choices=["A", "B"], required=True)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--simulate", action="store_true", help="使用标明模拟来源的离线法兰图，不碰相机")
    args = parser.parse_args()
    try:
        run(load_config(args.stage, args.config, args.simulate))
    except KeyboardInterrupt:
        print("已停止，未完成提交的任务保留在本机。")
    except (ValueError, ConfigError) as exc:
        parser.exit(1, f"请检查采集配置。{exc}\n")
    except ImportError:
        parser.exit(1, "请检查 Python 采集端依赖。\n")
    except (OSError, sqlite3.Error):
        parser.exit(1, "无法访问本地队列，请检查剩余空间、目录权限和重复启动的进程。\n")


if __name__ == "__main__":
    main()
