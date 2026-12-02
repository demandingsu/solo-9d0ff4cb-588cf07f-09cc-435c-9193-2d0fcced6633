"""API 请求 / 响应的 Pydantic 模型（同时用于 /docs 的参数说明）。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field


class HallCreate(BaseModel):
    code: str = Field(
        ...,
        min_length=1,
        max_length=32,
        pattern=r"^[A-Za-z0-9_-]+$",
        description="展厅业务编码，唯一，例如 A、H1、E2E-A1",
        examples=["A"],
    )
    name: str = Field(..., min_length=1, max_length=64, description="展厅名称", examples=["一号展厅 · 青铜馆"])


class DoorCreate(BaseModel):
    code: str = Field(..., min_length=1, max_length=32, pattern=r"^[A-Za-z0-9_-]+$",
                      description="门业务编码，唯一，例如 D1", examples=["D1"])
    name: Optional[str] = Field(None, max_length=64, description="门的可读名称")
    hall_a_code: str = Field(..., description="门连接的第一个展厅编码", examples=["A"])
    hall_b_code: str = Field(..., description="门连接的第二个展厅编码（须与第一个不同）", examples=["B"])


class DoorEventCreate(BaseModel):
    """巡查员 / 门岗上报一条开关门记录（实时登记，立即生效）。"""

    door_code: str = Field(..., description="门编码", examples=["D1"])
    action: Literal["open", "close"] = Field(..., description="open=开门，close=关门")
    occurred_at: Optional[datetime] = Field(
        None,
        description="实际发生时刻（ISO-8601，可带时区）。留空则取服务器当前时刻。",
    )
    actor: Optional[str] = Field(None, max_length=64, description="上报人", examples=["门岗-小王"])
    note: Optional[str] = Field(None, max_length=500, description="备注")


class CheckCreate(BaseModel):
    """巡查员上报一次“查空”。无论当前门状态如何都会收单留痕；
    是否生效由判定引擎按实际时刻与门记录回放决定。"""

    hall_code: str = Field(..., description="被查空的展厅编码", examples=["A"])
    occurred_at: Optional[datetime] = Field(
        None,
        description="查空实际时刻（ISO-8601）。留空取服务器当前时刻。补登期间也可正常上报。",
    )
    inspector: Optional[str] = Field(None, max_length=64, description="巡查员", examples=["巡查员-甲"])
    note: Optional[str] = Field(None, max_length=500, description="备注")


class BackfillCreate(BaseModel):
    """漏报开关门的补登申请。

    创建后状态为 ``pending``：此时领班查询仍只按已生效门记录判定；
    调用 ``/api/backfills/{id}/apply`` 校验通过后才写入门记录并重判；
    校验失败则单子置为 ``rejected``，原判定不变。
    """

    door_code: str = Field(..., description="漏报事件所属门编码", examples=["D1"])
    action: Literal["open", "close"] = Field(..., description="漏报的动作")
    occurred_at: datetime = Field(..., description="漏报事件的**实际发生时刻**（必须填写过去时刻）")
    actor: Optional[str] = Field(None, max_length=64)
    note: Optional[str] = Field(None, max_length=500, description="补登原因，例如：当时对讲机故障漏报")


class ResetRequest(BaseModel):
    confirm: bool = Field(
        False,
        description="演示用：必须显式传 true 才会清空全部数据并重建初始拓扑。",
    )
