"""单进程 API 的按需原图握手。任务只存在内存里，重启后旧任务和相机能力均失效。"""

import asyncio
from concurrent.futures import Future
from dataclasses import dataclass, field
import secrets
from threading import Lock
from time import monotonic

from fastapi import HTTPException


TIMEOUT = 10
_lock = Lock()
_capable = {}
_pending = {}


@dataclass
class Job:
    """浏览器绑定工位、相机、零件、视角和已确认版本。采集端只获得一次性随机编号。"""
    station: str
    camera_id: str
    pid: str
    side: str
    expected: object
    previous_received: float | None
    deadline: float = field(default_factory=lambda: monotonic() + TIMEOUT)
    ticket: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    future: Future = field(default_factory=Future)
    issued: bool = False
    claimed: bool = False
    preview_time: float | None = None

    def check(self):
        """在开始处理和提交前检查期限及浏览器是否仍在等待。"""
        if monotonic() >= self.deadline or self.future.done():
            raise HTTPException(409, "原图抓拍请求已过期，请重新拍摄")


def describe(data):
    """只标记近期主动声明原图能力并且仍在线的实体相机。"""
    now = monotonic()
    with _lock:
        for row in data["cameras"]:
            if row["online"] and _capable.get((data["station"], row["camera_id"]), 0) > now:
                row["full_capture"] = True


def acknowledge(item, enabled):
    """成功更新预览后登记能力。每个任务仅在第一次匹配的预览响应里下发。"""
    key = (item.station, item.camera_id)
    now = monotonic()
    with _lock:
        if not enabled:
            _capable.pop(key, None)
            return
        _capable[key] = now + 30
        job = _pending.get(key)
        if job and not job.issued and now < job.deadline:
            job.issued = True
            job.preview_time = item.captured_at.timestamp() if item.captured_at else None
            return job.ticket


async def request(station, camera_id, pid, side, expected, previous_received):
    """同一台相机最多有一次待抓拍。异步等待时不占数据库连接和 FastAPI 收图工作线程。"""
    key = (station, camera_id)
    job = Job(station, camera_id, pid, side, expected, previous_received)
    with _lock:
        if _capable.get(key, 0) <= monotonic():
            raise HTTPException(409, "该相机离线或采集端不支持按需原图，请检查采集程序")
        if key in _pending:
            raise HTTPException(409, "该相机正在抓拍，请等待本次拍摄完成")
        _pending[key] = job
    try:
        result = await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(job.future)), TIMEOUT)
        if isinstance(result, HTTPException):
            raise result
        return result
    except TimeoutError:
        raise HTTPException(409, "等待原图超时，请检查相机连接后重新拍摄") from None
    finally:
        with _lock:
            _pending.pop(key, None)
            job.future.cancel()


def claim(station, camera_id, ticket):
    """按经过设备令牌验证的工位及相机找任务，再核对编号，禁止跨机领取或重放。"""
    with _lock:
        job = _pending.get((station, camera_id))
        if (not job or not job.issued or job.claimed
                or not secrets.compare_digest(job.ticket.encode(), ticket.encode())):
            raise HTTPException(409, "原图请求无效、与当前相机不符或已使用")
        job.check()
        job.claimed = True
        return job


def finish(job, result):
    """在写入事务结束后唤醒浏览器。超时或取消的等待者不再接收通知。"""
    with _lock:
        if not job.future.done():
            job.future.set_result(result)
