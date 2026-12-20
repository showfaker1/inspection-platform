"""双站质检边界。采集机只能写自身工序，浏览器只能在自己的 Session 工位内操作。"""

from datetime import datetime, timezone
from secrets import compare_digest
from typing import Literal

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import AwareDatetime

from .. import settings as cfg
from ..models.contracts import Code, DTO
from ..models.dual import Disposition, Handoff, NewTask, Review
from ..repositories import dual as repo
from ..services import dual
from ..services.auth import user_for


router = APIRouter(prefix="/api/v2", tags=["双站质检"])


def device(request):
    """服务器从独立的 Bearer 凭据推断设备身份。旧版令牌不能领取任一站的任务。"""
    values = request.headers.getlist("authorization")
    if len(values) != 1 or not values[0].startswith("Bearer "):
        raise HTTPException(401, "缺少双站设备凭据")
    candidate = values[0][7:].encode()
    if cfg.DUAL:
        for stage, token in cfg.DUAL_TOKENS.items():
            if compare_digest(candidate, token.encode()):
                return cfg.DUAL_STATION, stage
    raise HTTPException(403, "未授权的双站设备")


def actor(request, *, write=False):
    if request.headers.get("authorization"):
        raise HTTPException(403, "此接口只允许已登录的看板用户访问")
    u = user_for(request)
    if request.query_params.get("station", u["station"]) != u["station"]:
        raise HTTPException(403, "禁止跨工位访问")
    if write:
        if u["role"] != "admin":
            raise HTTPException(403, "请使用管理员账号操作质检任务")
        if not cfg.DUAL or u["station"] != cfg.DUAL_STATION:
            raise HTTPException(403, "当前工位未配置双站采集设备")
    return u


def timestamp(t):
    if t.year < 2000 or (t - datetime.now(timezone.utc)).total_seconds() > 300:
        raise HTTPException(422, "采集时间不合理，请校准设备时钟")
    return t.timestamp()


@router.post("/device/preview")
def preview(request: Request, image: UploadFile = File(...), simulated: bool = Form(...),
            captured_at: AwareDatetime = Form(...), pid: Code | None = Form(None)):
    """实时小图只刷新预览，不创建待检件，也不触发判定。"""
    station, stage = device(request)
    return dual.preview(station, stage, pid, simulated, timestamp(captured_at), image.file.read(1024**2+1))


@router.post("/device/claim")
def claim(request: Request, body: DTO):
    station, stage = device(request)
    task = repo.poll(station, stage)
    return dict(ok=True, task=dual.task_info(task) if task else None)


@router.post("/device/complete")
def complete(request: Request, task_id: Code = Form(...), captured_at: AwareDatetime = Form(...),
             simulated: bool = Form(...), error: str = Form("", max_length=1000),
             image: UploadFile | None = File(None)):
    station, stage = device(request)
    raw = image.file.read(8 * 1024**2+1) if image else b""
    return dual.complete(station, stage, task_id, simulated, timestamp(captured_at), error, raw)


@router.get("/board")
def board(request: Request, pid: Code | None = None):
    return dual.board(actor(request)["station"], pid)


@router.post("/tasks")
def create(request: Request, item: NewTask):
    u = actor(request, write=True)
    task = dual.create(u["station"], u["username"], item)
    return dict(ok=True, task=task, task_id=task["task_id"])


@router.post("/handoffs")
def handoff(request: Request, item: Handoff):
    u = actor(request, write=True)
    return dual.handoff(u["station"], u["username"], item)


@router.post("/reviews")
def review(request: Request, item: Review):
    u = actor(request, write=True)
    return dual.review(u["station"], u["username"], item)


@router.post("/dispositions")
def disposition(request: Request, item: Disposition):
    u = actor(request, write=True)
    return dual.disposition(u["station"], u["username"], item)


def photo(raw):
    return Response(raw, media_type="image/jpeg",
                    headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@router.get("/cameras/{stage}/preview")
def camera(request: Request, stage: Literal["A", "B"]):
    return photo(dual.camera_preview(actor(request)["station"], stage))


@router.get("/tasks/{task_id}/image")
def image(request: Request, task_id: Code):
    return photo(dual.evidence(actor(request)["station"], task_id, False))


@router.get("/tasks/{task_id}/thumbnail")
def thumbnail(request: Request, task_id: Code):
    return photo(dual.evidence(actor(request)["station"], task_id, True))


@router.post("/integrations/{kind}")
def reserved(request: Request, kind: Literal["report", "agent", "robot", "algorithm"]):
    """预留功能没有设备控制、算法、智能体或出具报告的实现，不接收或执行命令。"""
    actor(request)
    raise HTTPException(501, "该功能尚未接入，未执行任何操作")
