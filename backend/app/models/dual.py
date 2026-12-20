"""双站协作独立建表，不修改单站零件、测量或照片。station 是授权范围，stage 是检测工序。"""

from typing import Annotated, Literal

import sqlalchemy as sa
from pydantic import Field, StringConstraints, model_validator

from .contracts import Code, DTO
from .tables import meta, serial, station, col, unique, C, S, F, I


# 每件产品一条当前摘要。重新拍摄只换当前任务指针，原图和人工记录保留在旧任务上。
parts = sa.Table(
    "iv_dual_parts", meta, serial(), station(), col("pid"), col("phase", 24), col("current_task", 48),
    C("a", S(2)), C("b", S(2)), C("verdict", S(2)), C("disposition", S(12)),
    C("disposition_note", sa.Text), C("handed", sa.Boolean, nullable=False),
    C("created", F, nullable=False), C("updated", F, nullable=False), unique("station", "pid"),
)
sa.Index("ix_dual_part_time", parts.c.station, parts.c.updated, parts.c.id)

# 一个请求号只能产生一次采集。任务状态从排队、领取，到收到证据或失败/超时，人工审核可稍后补充。
tasks = sa.Table(
    "iv_dual_tasks", meta, serial(), station(), col("pid"), col("stage", 1), col("task_id"), col("request_id", 96),
    C("attempt", I, nullable=False), C("retake", sa.Boolean, nullable=False),
    col("status", 12), C("created", F, nullable=False), C("deadline", F, nullable=False), C("claimed", F),
    C("captured_at", F), C("received", F), C("simulated", sa.Boolean, nullable=False),
    C("digest", S(64)), C("object_key", S(320)), C("size", I), C("thumb", sa.LargeBinary),
    C("error", sa.Text), C("verdict", S(2)), C("note", sa.Text), C("measurements", sa.JSON),
    C("reviewer", S(40)), C("reviewed_at", F),
    unique("station", "request_id"), unique("task_id"), unique("station", "pid", "stage", "attempt"),
    sa.ForeignKeyConstraint(["station", "pid"], ["iv_dual_parts.station", "iv_dual_parts.pid"]),
    sa.CheckConstraint("stage in ('A', 'B') AND attempt >= 1"),
    sa.CheckConstraint("status in ('queued','claimed','captured','failed','expired')"),
)
sa.Index("ix_dual_claim", tasks.c.station, tasks.c.stage, tasks.c.status, tasks.c.id)
sa.Index("ix_dual_expiry", tasks.c.station, tasks.c.status, tasks.c.deadline)

# 即使短期 SSE 事件被清理，质检员仍可查到移交、复测、分流及处置记录。
events = sa.Table(
    "iv_dual_events", meta, serial(), station(), col("pid"), C("time", F, nullable=False),
    col("kind", 24), col("actor"), C("task_id", S(48)), C("text", sa.Text, nullable=False),
    sa.ForeignKeyConstraint(["station", "pid"], ["iv_dual_parts.station", "iv_dual_parts.pid"]),
)
sa.Index("ix_dual_history", events.c.station, events.c.pid, events.c.id)

# 低清预览只保留最近一帧，不作为正式质检证据。原始图片经鉴权从任务所指的对象读取。
cameras = sa.Table(
    "iv_dual_cameras", meta, serial(), station(), col("stage", 1), C("pid", S(48)),
    C("simulated", sa.Boolean, nullable=False), C("preview", sa.LargeBinary, nullable=False),
    C("received", F, nullable=False), C("captured_at", F, nullable=False), unique("station", "stage"),
)


class Part(DTO):
    pid: Code


class NewTask(Part):
    stage: Literal["A", "B"]
    request_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$")
    retake: bool = Field(default=False, strict=True)
    previous_task: Code | None = None


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Number = Annotated[float, Field(strict=True, allow_inf_nan=False)]


class Measurement(DTO):
    """上下限均含边界。保留实际数值、工程单位和本次使用的公差，复测不会改写旧标准。"""
    name: Text
    value: Number
    unit: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=24)]
    lower: Number
    upper: Number

    @model_validator(mode="after")
    def bounds(self):
        if self.lower > self.upper:
            raise ValueError("下限不得大于上限")
        return self


class Review(Part):
    task_id: Code
    verdict: Literal["OK", "NG"]
    note: str = Field(default="", max_length=2000)
    measurements: list[Measurement] = Field(default_factory=list, max_length=100)


class Handoff(Part):
    # 新看板携带版本，旧操作端只传 pid 时依然要在写锁内检查当前阶段和外观判定。
    task_id: Code | None = None


class Disposition(Handoff):
    status: Literal["confirmed", "failed"]
    note: str = Field(default="", max_length=2000)
