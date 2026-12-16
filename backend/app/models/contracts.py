"""设备上传与人工标注的输入模型，作用接近 Java 中带校验注解的请求 DTO。

FastAPI 可以直接把 JSON 转成模型。图片表单单独接收文件，再由控制器用剩下的字段构造 Frame。
字段是否合法由本文件判断，调用者能否访问这个工位由控制器和会话服务判断。
"""

from typing import Annotated, Literal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator
from datetime import datetime, timezone
import math

# 工位、设备、零件等标识符复用同一规则。保留字符串编号中的前导零。
ID = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$"
Code = Annotated[str, Field(pattern=ID)]
Side = Literal["front", "back", "left", "right", "top", "bottom"]
# 界面、归档与报告共用的视角顺序。增加视角时同时检查 Side、文件名识别、报告及客户端。
SIDES = ("front", "back", "left", "right", "top", "bottom")


class DTO(BaseModel):
    """输入模型的共同配置。禁止额外字段及非有限浮点数，帮助发现设备端拼写错误。"""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Captured(DTO):
    """所有带采集时间的设备请求共享工位号。若时间缺省，业务代码按收到数据的时间处理。"""
    station: Code
    captured_at: AwareDatetime | None = None

    @field_validator("captured_at")
    @classmethod
    def timestamp_check(cls, t):
        """要求带时区，拒绝早于 2000 年或比服务器时间超前五分钟以上的值，避免未来时间长期占据最新记录。"""
        if t and (t.year < 2000 or (t - datetime.now(timezone.utc)).total_seconds() > 300):
            raise ValueError("采集时间不合理，请校准设备时钟")
        return t


class Frame(Captured):
    """单张相机帧的元数据。图像字节单独传给 ingestion.ingest，模型中不存文件内容。"""
    camera_id: Code
    pid: Code | None = None
    name: str = Field(default="", max_length=80)
    side: Side | None = None

    @model_validator(mode="after")
    def paired(self):
        """pid 和 side 组成归档定位信息。两者都省略只更新相机预览，缺一项时返回校验错误。"""
        if (self.pid is None) != (self.side is None):
            raise ValueError("pid 和 side 必须同时传入")
        return self


class Telemetry(Captured):
    """传感器一次可发一到六个数值。省略的指标保留上次读数，缺测不应传入零来占位。"""
    device_id: Code
    values: dict[str, Annotated[float, Field(strict=True)]] = Field(min_length=1, max_length=6)

    @field_validator("values")
    @classmethod
    def check(cls, values):
        """逐项检查指标名、有限性和量程。新增指标要同步修改字段数量上限及前端展示映射。"""
        # 这些范围用于过滤格式或量程错误。产品良率由外部检测结果决定，不能据此推断零件合格。
        limits = {
            "temperature_c": (-273.15, 2000),
            "humidity_pct": (0, 100),
            "pressure_mpa": (0, 1000),
            "line_speed_mps": (0, 1000),
            "illuminance_lux": (0, 1e8),
            "takt_s": (0, 1e7),
        }
        for k, v in values.items():
            if k not in limits or not math.isfinite(v) or not limits[k][0] <= v <= limits[k][1]:
                raise ValueError("不支持该指标或量程不合理")
        return values


class Result(Captured):
    """检测程序提交最终结论。state 必须是整数 1 或 0。只有图片而无结论的记录在表中保留 NULL。"""
    pid: Code
    state: int = Field(strict=True, ge=0, le=1)
    name: str = Field(default="", max_length=80)
    test_data: str = Field(default="", max_length=4000)
    defect_info: str = Field(default="", max_length=2000)


class Box(DTO):
    """缺陷框以图片左上角为原点，坐标和宽高均按整幅图的对应尺寸归一化，缩放后仍能重绘。"""
    side: Side
    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)
    w: float = Field(gt=0, le=1)
    h: float = Field(gt=0, le=1)
    label: str = Field(default="缺陷", max_length=100)

    @model_validator(mode="after")
    def bounded(self):
        """单项合法仍可能导致右边或下边越界，额外校验坐标加尺寸，给浮点误差预留百万分之一。"""
        if self.x + self.w > 1.000001 or self.y + self.h > 1.000001:
            raise ValueError("标注超出图片")
        return self


class Annotation(DTO):
    """一次提交同一零件的全部缺陷框，最多 200 个。空列表会清除标注。兼容原版前端的整数编号。"""
    pid: Code | int
    boxes: list[Box] = Field(max_length=200)
