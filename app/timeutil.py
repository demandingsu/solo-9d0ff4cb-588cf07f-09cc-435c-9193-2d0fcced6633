"""时间工具：所有记录都按“实际时刻”排序，而不是服务器收到请求的时刻。

内部统一用 UTC 微秒整数 ``occurred_us`` 作为可排序键，
对外展示 ISO-8601（UTC，毫秒/微秒精度，带 ``Z``）。
"""

from __future__ import annotations

from datetime import datetime, timezone


def to_utc(dt: datetime) -> datetime:
    """把带时区的 datetime 转到 UTC； naive 时间按 UTC 处理。"""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_us(dt: datetime) -> int:
    """datetime -> UTC 微秒整数（排序用，精度足够区分同秒内的不同时刻）。"""
    return int(to_utc(dt).timestamp() * 1_000_000)


def iso_from_us(us: int) -> str:
    """UTC 微秒整数 -> ISO-8601 字符串，例如 ``2026-12-01T12:34:56.789012Z``。"""
    dt = datetime.fromtimestamp(us / 1_000_000, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond:06d}Z"


def now_us() -> int:
    return int(datetime.now(tz=timezone.utc).timestamp() * 1_000_000)


def now_iso() -> str:
    return iso_from_us(now_us())
