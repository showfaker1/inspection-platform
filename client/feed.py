"""仅供演示环境联调。每轮刷新两路模拟传感器和一路预览，不新增零件。

首次运行由 demo.seed 上传三件带判定的样本。此后 tick 只更新读数和画面，
便于观察设备状态、事件推送与看板刷新，同时让零件总数保持稳定。
run.py --simulate 会为本进程指定独立模拟服务和设备令牌。单独启动本模块时，
请求会实际写入指定的服务和工位，请使用演示环境的地址及令牌。
"""

import argparse
import math
import random
import time
from datetime import datetime
import requests

if __package__:
    from .demo import jpeg, seed
    from .inspect_client import InspectClient, SIDES, utc_now
else:
    from demo import jpeg, seed
    from inspect_client import InspectClient, SIDES, utc_now


def tick(api, index):
    """轮流更新 6 路预览，每转一圈切换一件模拟零件。"""
    # 取余选视角，整除所得的圈数决定零件。默认每 2 秒走一步，正常时每台相机约 12 秒更新一次。
    camera = index % len(SIDES)
    model = (index // len(SIDES)) % 3
    # 分别模拟环境传感器和产线仪表。这里产生的随机值和现场程序使用相同的上传接口。
    api.telemetry(
        "SIM-ENV",
        temperature_c=round(random.uniform(22.0, 23.1), 1),
        humidity_pct=random.randint(45, 50),
        illuminance_lux=random.randint(845, 885),
    )
    api.telemetry(
        "SIM-LINE",
        line_speed_mps=round(random.uniform(0.30, 0.34), 2),
        pressure_mpa=round(random.uniform(0.54, 0.59), 2),
        takt_s=round(random.uniform(5.7, 6.3), 1),
    )
    # 复用样本相机编号但省略 pid 和 side，保证轮播图片不会覆盖已归档的零件六面图。
    api.frame(f"SIM-CAM-{camera+1:02}", jpeg(model, SIDES[camera]), captured_at=utc_now())


def run(base_url=None, token=None, station="ST-03", interval=2.0, cycles=0):
    """先准备样本，再按目标时间间隔发送数据。

    cycles 是 tick 的成功次数，一次只更新一路相机。0 表示持续运行，
    此时可在请求出错后等待重试。指定有限次数时遇到错误直接交由调用方处理。
    """
    if not math.isfinite(interval) or interval <= 0 or cycles < 0:
        raise ValueError("间隔须为正数，轮数须为非负整数")
    with InspectClient(base_url, token, station) as api:
        print(f"模拟联调  {api.url}  {station}  每 {interval:g} 秒一次，按 Ctrl+C 停止。", flush=True)
        initialized = False
        completed = 0
        retry = 2
        while not cycles or completed < cycles:
            try:
                if not initialized:
                    # 首次准备成功后只重试周期上传。若准备阶段中断，下次仍用固定的三个编号补齐。
                    seed(base_url, token, station)
                    print("3 件模拟记录已就绪，开始轮流发送预览与传感器读数。", flush=True)
                    initialized = True
                started = time.monotonic()
                tick(api, completed)
            except (requests.RequestException, RuntimeError) as exc:
                # 每次失败把等待时间翻倍，最多 60 秒。失败时不推进相机序号。
                # 分开的上传请求没有整轮回滚，重试可能为某台设备增加一条历史读数。
                if cycles:
                    raise
                print(f"{datetime.now():%H:%M:%S} 本轮未完成，{retry} 秒后重试。{exc}", flush=True)
                time.sleep(retry)
                retry = min(retry * 2, 60)
                continue
            completed += 1
            retry = 2
            if completed % len(SIDES) == 0:
                print(
                    f"{datetime.now():%H:%M:%S} 已完成 {completed // len(SIDES)} 轮六路预览。", flush=True
                )
            if not cycles or completed < cycles:
                # 用单调时钟扣除本轮上传用时。若已超过间隔，直接开始下一次发送。
                time.sleep(max(0.0, started + interval - time.monotonic()))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="模拟联调，仅对演示环境运行")
    parser.add_argument("--url", help="默认取 INSPECT_URL")
    parser.add_argument("--station", default="ST-03")
    parser.add_argument("--interval", type=float, default=2, help="发送间隔秒数，默认 2")
    parser.add_argument("--cycles", type=int, default=0, help="限制发送次数，0 表示持续运行")
    args = parser.parse_args()
    try:
        run(args.url, station=args.station, interval=args.interval, cycles=args.cycles)
    except KeyboardInterrupt:
        print("\n模拟联调已停止")
    except (OSError, RuntimeError, ValueError, requests.RequestException) as error:
        parser.exit(1, f"模拟联调未完成，{error}\n")
