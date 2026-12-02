"""用例层：在 SQLite 连接上完成登记与补登，包含业务校验。

路由只负责 HTTP 编解码；所有规则在这里和 ``adjudication`` 中落地。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

from . import db as dbmod
from .timeutil import iso_from_us, now_iso, now_us, to_us


class ApiError(Exception):
    """携带 HTTP 状态码与可读信息的业务错误。"""

    def __init__(self, status_code: int, message: str, details: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.details = details


# ---------------------------------------------------------------- 基础数据

def create_hall(conn: sqlite3.Connection, code: str, name: str) -> dict[str, Any]:
    try:
        cur = conn.execute(
            "INSERT INTO halls(code, name, created_at) VALUES (?, ?, ?)",
            (code, name, now_iso()),
        )
    except sqlite3.IntegrityError as exc:
        raise ApiError(409, f"展厅编码已存在：{code}") from exc
    conn.commit()
    return get_hall(conn, int(cur.lastrowid))


def get_hall(conn: sqlite3.Connection, hall_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM halls WHERE id = ?", (hall_id,)).fetchone()
    if row is None:
        raise ApiError(404, f"展厅不存在：id={hall_id}")
    return dict(row)


def get_hall_by_code(conn: sqlite3.Connection, code: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM halls WHERE code = ?", (code,)).fetchone()
    if row is None:
        raise ApiError(404, f"展厅编码不存在：{code}（请先 POST /api/halls）")
    return dict(row)


def list_halls(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM halls ORDER BY id")]


def create_door(
    conn: sqlite3.Connection, code: str, name: Optional[str],
    hall_a_code: str, hall_b_code: str,
) -> dict[str, Any]:
    if hall_a_code == hall_b_code:
        raise ApiError(422, "一扇门连接的两个展厅必须不同")
    hall_a = get_hall_by_code(conn, hall_a_code)
    hall_b = get_hall_by_code(conn, hall_b_code)
    try:
        cur = conn.execute(
            "INSERT INTO doors(code, name, hall_a_id, hall_b_id, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (code, name, hall_a["id"], hall_b["id"], now_iso()),
        )
    except sqlite3.IntegrityError as exc:
        raise ApiError(409, f"门编码已存在：{code}") from exc
    conn.commit()
    return get_door(conn, int(cur.lastrowid))


def get_door(conn: sqlite3.Connection, door_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM doors WHERE id = ?", (door_id,)).fetchone()
    if row is None:
        raise ApiError(404, f"门不存在：id={door_id}")
    return dict(row)


def get_door_by_code(conn: sqlite3.Connection, code: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM doors WHERE code = ?", (code,)).fetchone()
    if row is None:
        raise ApiError(404, f"门编码不存在：{code}（请先 POST /api/doors）")
    return dict(row)


def list_doors(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = [dict(r) for r in conn.execute("SELECT * FROM doors ORDER BY id")]
    code_by_id = {h["id"]: h["code"] for h in list_halls(conn)}
    for d in rows:
        d["hall_a_code"] = code_by_id.get(d["hall_a_id"])
        d["hall_b_code"] = code_by_id.get(d["hall_b_id"])
    return rows


# ---------------------------------------------------------------- 记录登记

def _resolve_time(occurred_at: Optional[datetime]) -> tuple[int, str]:
    if occurred_at is None:
        us = now_us()
    else:
        us = to_us(occurred_at)
    return us, iso_from_us(us)


def register_door_event(
    conn: sqlite3.Connection, door_code: str, action: str,
    occurred_at: Optional[datetime], actor: Optional[str], note: Optional[str],
    *, source: str = "live", backfill_id: Optional[int] = None,
) -> dict[str, Any]:
    door = get_door_by_code(conn, door_code)
    occurred_us, occurred_iso = _resolve_time(occurred_at)
    reg_seq = dbmod.next_reg_seq(conn)
    cur = conn.execute(
        "INSERT INTO door_events(reg_seq, door_id, action, occurred_at, occurred_us, "
        "source, backfill_id, actor, note, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (reg_seq, door["id"], action, occurred_iso, occurred_us,
         source, backfill_id, actor, note, now_iso()),
    )
    conn.commit()
    row = conn.execute(
        "SELECT e.*, d.code AS door_code FROM door_events e "
        "JOIN doors d ON d.id = e.door_id WHERE e.id = ?",
        (cur.lastrowid,),
    ).fetchone()
    return dict(row)


def register_check(
    conn: sqlite3.Connection, hall_code: str,
    occurred_at: Optional[datetime], inspector: Optional[str], note: Optional[str],
) -> dict[str, Any]:
    hall = get_hall_by_code(conn, hall_code)
    occurred_us, occurred_iso = _resolve_time(occurred_at)
    reg_seq = dbmod.next_reg_seq(conn)
    cur = conn.execute(
        "INSERT INTO check_records(reg_seq, hall_id, occurred_at, occurred_us, "
        "inspector, note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (reg_seq, hall["id"], occurred_iso, occurred_us, inspector, note, now_iso()),
    )
    conn.commit()
    row = conn.execute(
        "SELECT c.*, h.code AS hall_code FROM check_records c "
        "JOIN halls h ON h.id = c.hall_id WHERE c.id = ?",
        (cur.lastrowid,),
    ).fetchone()
    return dict(row)


def list_door_events(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT e.*, d.code AS door_code FROM door_events e "
            "JOIN doors d ON d.id = e.door_id "
            "ORDER BY e.occurred_us, e.reg_seq, e.id"
        )
    ]


def list_checks(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT c.*, h.code AS hall_code FROM check_records c "
            "JOIN halls h ON h.id = c.hall_id "
            "ORDER BY c.occurred_us, c.reg_seq, c.id"
        )
    ]


# ---------------------------------------------------------------- 补登

def _assert_no_duplicate_event(
    conn: sqlite3.Connection, door_id: int, action: str, occurred_us: int,
    *, exclude_backfill: Optional[int] = None,
) -> None:
    row = conn.execute(
        "SELECT id FROM door_events WHERE door_id = ? AND action = ? AND occurred_us = ?",
        (door_id, action, occurred_us),
    ).fetchone()
    if row is not None:
        raise ApiError(
            409,
            f"补登失败：该门在同一实际时刻已有一条 {action} 记录"
            f"（door_event #{row['id']}），不得重复补登。",
        )
    q = (
        "SELECT id FROM backfills WHERE door_id = ? AND action = ? AND occurred_us = ? "
        "AND status = 'pending'"
    )
    params: list[Any] = [door_id, action, occurred_us]
    if exclude_backfill is not None:
        q += " AND id <> ?"
        params.append(exclude_backfill)
    row = conn.execute(q, params).fetchone()
    if row is not None:
        raise ApiError(
            409,
            f"补登失败：已存在同一时刻同一动作的待处理补登单 #{row['id']}。",
        )


def create_backfill(
    conn: sqlite3.Connection, door_code: str, action: str,
    occurred_at: datetime, actor: Optional[str], note: Optional[str],
) -> dict[str, Any]:
    door = get_door_by_code(conn, door_code)
    occurred_us, occurred_iso = _resolve_time(occurred_at)
    if occurred_us > now_us() + 5_000_000:  # 5 秒时钟偏移容忍
        raise ApiError(422, "补登的是漏报的历史事件，实际时刻不能晚于当前时刻。")
    _assert_no_duplicate_event(conn, door["id"], action, occurred_us)
    cur = conn.execute(
        "INSERT INTO backfills(door_id, action, occurred_at, occurred_us, actor, note, "
        "status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
        (door["id"], action, occurred_iso, occurred_us, actor, note, now_iso()),
    )
    conn.commit()
    return get_backfill(conn, int(cur.lastrowid))


def get_backfill(conn: sqlite3.Connection, backfill_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT b.*, d.code AS door_code FROM backfills b "
        "JOIN doors d ON d.id = b.door_id WHERE b.id = ?",
        (backfill_id,),
    ).fetchone()
    if row is None:
        raise ApiError(404, f"补登单不存在：id={backfill_id}")
    return dict(row)


def list_backfills(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT b.*, d.code AS door_code FROM backfills b "
            "JOIN doors d ON d.id = b.door_id ORDER BY b.id"
        )
    ]


def _validate_backfill_timeline(
    conn: sqlite3.Connection, bf: dict[str, Any], door: dict[str, Any],
) -> Optional[str]:
    """把候选事件放回它的实际时间位置，校验开关动作与门状态是否矛盾。

    初始各门关闭。候选补登记录在 apply 时才分配 reg_seq（必为当前最大），
    因此同一实际时刻的既有记录都排在它之前；用既有记录按“动作绝对置位”
    折叠出候选时刻之前的门状态，再要求候选动作是合法状态迁移：

    * open  要求此前为 closed（否则相当于连续两次开门、中间缺关门）；
    * close 要求此前为 open（否则相当于门本来就关着却补登关门）。

    这就是“补登失败”的确定性判定；失败不写 door_events，原判定不变。
    """
    prior = conn.execute(
        "SELECT action FROM door_events WHERE door_id = ? AND occurred_us <= ? "
        "ORDER BY occurred_us, reg_seq, id",
        (door["id"], bf["occurred_us"]),
    ).fetchall()
    state = "closed"
    for row in prior:
        state = "open" if row["action"] == "open" else "closed"
    if bf["action"] == "open" and state == "open":
        return (
            f"时间线矛盾：在 {bf['occurred_at']} 之前该门按已有记录已处于开启状态，"
            "补登 open 会造成连续开门且缺少对应关门记录。"
        )
    if bf["action"] == "close" and state == "closed":
        return (
            f"时间线矛盾：在 {bf['occurred_at']} 之前该门按已有记录处于关闭状态，"
            "补登 close 缺少此前的开门记录。"
        )
    return None


def apply_backfill(conn: sqlite3.Connection, backfill_id: int) -> dict[str, Any]:
    bf = get_backfill(conn, backfill_id)
    if bf["status"] != "pending":
        raise ApiError(
            409,
            f"补登单 #{backfill_id} 当前状态为 {bf['status']}，不能重复生效。",
        )
    door = get_door(conn, bf["door_id"])

    _assert_no_duplicate_event(
        conn, door["id"], bf["action"], bf["occurred_us"],
        exclude_backfill=backfill_id,
    )
    conflict = _validate_backfill_timeline(conn, bf, door)
    if conflict is not None:
        conn.execute(
            "UPDATE backfills SET status = 'rejected', reason = ?, processed_at = ? "
            "WHERE id = ?",
            (conflict, now_iso(), backfill_id),
        )
        conn.commit()
        raise ApiError(
            409,
            f"补登失败，仍按原门记录判定：{conflict}",
            details={"backfill": get_backfill(conn, backfill_id)},
        )

    # 校验通过：补登成功 -> 写入门记录（source=backfill），随后查询即全量重判。
    event = register_door_event(
        conn, door["code"], bf["action"],
        datetime.fromtimestamp(bf["occurred_us"] / 1_000_000, tz=timezone.utc),
        bf.get("actor"), bf.get("note"),
        source="backfill", backfill_id=backfill_id,
    )
    conn.execute(
        "UPDATE backfills SET status = 'applied', reason = '补登成功，门记录已补齐并参与重判', "
        "applied_event_id = ?, processed_at = ? WHERE id = ?",
        (event["id"], now_iso(), backfill_id),
    )
    conn.commit()
    return {"backfill": get_backfill(conn, backfill_id), "door_event": event}


def cancel_backfill(conn: sqlite3.Connection, backfill_id: int) -> dict[str, Any]:
    bf = get_backfill(conn, backfill_id)
    if bf["status"] != "pending":
        raise ApiError(409, f"补登单 #{backfill_id} 状态为 {bf['status']}，不可取消。")
    conn.execute(
        "UPDATE backfills SET status = 'cancelled', reason = '申请人取消', processed_at = ? "
        "WHERE id = ?",
        (now_iso(), backfill_id),
    )
    conn.commit()
    return get_backfill(conn, backfill_id)


def reset_demo(conn: sqlite3.Connection, confirm: bool) -> dict[str, Any]:
    if not confirm:
        raise ApiError(
            400,
            "重置会清空全部展厅/门/记录；如确需重置，请在请求体中传 \"confirm\": true。",
        )
    dbmod.reset_all(conn, seed=True)
    return {"reset": True, "seeded_halls": dbmod.SEED_HALLS, "seeded_doors": dbmod.SEED_DOORS}
