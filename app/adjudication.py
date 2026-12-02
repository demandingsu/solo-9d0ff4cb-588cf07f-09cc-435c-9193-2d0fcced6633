"""领班查询的核心：把全部已生效记录按
``(实际时刻 occurred_us, 登记顺序 reg_seq)`` 排序后回放，得到当前
“哪些展厅还得再巡”的结论。

为什么每次查询都全量回放而不是维护增量状态？
------------------------------------------------
补登会插入一条**实际时刻在过去**、但登记序号很大的门记录。增量状态无法
正确处理“历史中插入一个事件”，而全量回放天然实现需求中的两条重判规则：

* 补登成功后，用补齐的门记录 + 此前收到的**全部**查空记录重新判定；
* 补登失败 / 补登单仍 pending 时，``door_events`` 没有新增行，
  回放结果与原门记录完全一致。

判定规则（与任务描述逐条对应）
--------------------------------
1. 初始：每个厅 ``needs_patrol=True``（待查），每扇门状态为 closed。
2. 查空记录在其逻辑位置上生效，当且仅当该厅所有关联门此刻均为关闭
   （同刻按登记顺序：reg_seq 小的先回放）。生效则该厅本轮查空通过，
   ``needs_patrol=False``。
3. 每条 open 门记录回放后，取该门在“门-厅拓扑图”中所属的连通区域
   （门表记录了每扇门连着哪两个厅，边就是门）。若区域内存在任一仍需
   巡查的厅，则整个连通区域全部标记为需要重巡（粘性标记）。
4. close 门记录只更新门状态，绝不撤销已经产生的复查标记。
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from .timeutil import iso_from_us, now_iso


def load_topology(conn) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    dict[int, dict[str, Any]],
    dict[int, dict[str, Any]],
    dict[int, list[dict[str, Any]]],
    dict[int, set[int]],
]:
    """加载展厅 / 门小集合，并构建门—厅拓扑与静态连通分量。

    展厅数、门数在题目场景中是固定的小量，因此这部分数据常驻内存
    （O(展厅+门)），与开关门 / 查空流水条数无关。
    """
    halls = [dict(r) for r in conn.execute("SELECT * FROM halls ORDER BY id")]
    doors = [dict(r) for r in conn.execute("SELECT * FROM doors ORDER BY id")]

    hall_by_id: dict[int, dict] = {h["id"]: h for h in halls}
    door_by_id: dict[int, dict] = {d["id"]: d for d in doors}
    doors_by_hall: dict[int, list[dict]] = defaultdict(list)
    for d in doors:
        doors_by_hall[d["hall_a_id"]].append(d)
        doors_by_hall[d["hall_b_id"]].append(d)

    # ---- 门-厅拓扑的静态连通分量（“门连着哪两个厅”构成的图）----
    adjacency: dict[int, set[int]] = defaultdict(set)
    for d in doors:
        adjacency[d["hall_a_id"]].add(d["hall_b_id"])
        adjacency[d["hall_b_id"]].add(d["hall_a_id"])

    component_of: dict[int, set[int]] = {}
    for h in halls:
        start = h["id"]
        if start in component_of:
            continue
        component: set[int] = set()
        stack = [start]
        while stack:
            cur = stack.pop()
            if cur in component:
                continue
            component.add(cur)
            stack.extend(adjacency[cur] - component)
        for hid in component:
            component_of[hid] = component

    return halls, doors, hall_by_id, door_by_id, doors_by_hall, component_of


def recompute(conn) -> dict[str, Any]:
    """基于当前 SQLite 连接中的全部已提交记录计算领班快照。

    该函数只读，不写库；HTTP 查询与补登后的重判都调用它。

    注意：本函数面向 ``/api/foreman/halls`` 完整快照与各写接口的
    判定回显，响应本身包含全部流水明细，因此会把全部记录物化为
    dict 列表（内存随流水条数增长）。领班极简接口
    ``/api/foreman/needs`` 改用 :func:`needs_snapshot` 的流式归并
    回放，峰值 Python 内存不随流水条数增长。
    """
    (
        halls,
        doors,
        hall_by_id,
        door_by_id,
        doors_by_hall,
        component_of,
    ) = load_topology(conn)
    door_events = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM door_events ORDER BY occurred_us, reg_seq, id"
        )
    ]
    check_records = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM check_records ORDER BY occurred_us, reg_seq, id"
        )
    ]
    pending_backfills = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM backfills WHERE status = 'pending' ORDER BY id"
        )
    ]

    # ---- 回放状态 ----
    needs: dict[int, bool] = {h["id"]: True for h in halls}
    ever_cleared: dict[int, bool] = {h["id"]: False for h in halls}
    hall_reasons: dict[int, list[str]] = defaultdict(list)
    for h in halls:
        hall_reasons[h["id"]].append("初始状态：各厅待查，所有门均关闭。")

    door_is_open: dict[int, bool] = {d["id"]: False for d in doors}

    # check_id -> (effective, reason)
    check_verdict: dict[int, tuple[bool, str | None]] = {}
    triggers: list[dict[str, Any]] = []

    # 统一时间线：(实际时刻 us, 全局登记序, 类型, 记录)
    timeline: list[tuple[int, int, str, dict]] = []
    for e in door_events:
        timeline.append((e["occurred_us"], e["reg_seq"], "door", e))
    for c in check_records:
        timeline.append((c["occurred_us"], c["reg_seq"], "check", c))
    timeline.sort(key=lambda item: (item[0], item[1]))

    for occurred_us, _reg_seq, kind, rec in timeline:
        if kind == "door":
            door = door_by_id[rec["door_id"]]
            door_ts = iso_from_us(occurred_us)
            if rec["action"] == "open":
                door_is_open[door["id"]] = True
                component = component_of.get(door["hall_a_id"], {door["hall_a_id"]})
                pending_in_comp = sorted(
                    (hid for hid in component if needs[hid]),
                    key=lambda hid: hall_by_id[hid]["id"],
                )
                comp_codes = [hall_by_id[hid]["code"] for hid in sorted(component)]
                pending_codes = [hall_by_id[hid]["code"] for hid in pending_in_comp]
                trigger = {
                    "door_event_id": rec["id"],
                    "door_code": door["code"],
                    "door_name": door.get("name"),
                    "occurred_at": door_ts,
                    "component_codes": comp_codes,
                    "pending_codes_at_trigger": pending_codes,
                    "flagged_codes": comp_codes if pending_in_comp else [],
                    "fired": bool(pending_in_comp),
                }
                triggers.append(trigger)
                if pending_in_comp:
                    # 规则：区域内还有待查厅 -> 整个连通区域重巡（粘性）。
                    for hid in component:
                        needs[hid] = True
                        hall_reasons[hid].append(
                            f"开门记录 #{rec['id']}（门 {door['code']}，实际时刻 "
                            f"{door_ts}）触发复查：该门所属连通区域 {comp_codes} "
                            f"中仍有待查厅 {pending_codes}，整区标记重巡；"
                            f"之后关门也不撤销。"
                        )
            else:  # close：只改门状态，不清除任何复查标记
                door_is_open[door["id"]] = False
        else:
            hall = hall_by_id[rec["hall_id"]]
            check_ts = iso_from_us(occurred_us)
            open_incident = [
                d for d in doors_by_hall[hall["id"]] if door_is_open[d["id"]]
            ]
            if not open_incident:
                check_verdict[rec["id"]] = (True, None)
                needs[hall["id"]] = False
                ever_cleared[hall["id"]] = True
                hall_reasons[hall["id"]].append(
                    f"查空记录 #{rec['id']}（巡查员 {rec.get('inspector') or '未署名'}，"
                    f"实际时刻 {check_ts}）生效：该厅关联门当时全部关闭，查空通过。"
                )
            else:
                open_codes = [d["code"] for d in open_incident]
                reason = (
                    f"查空时刻该厅仍有门处于开启状态：{', '.join(open_codes)}；"
                    f"按“只有厅门全关时查空才生效”，本条查空不生效。"
                )
                check_verdict[rec["id"]] = (False, reason)

    # ---- 组装展厅视图 ----
    hall_views: list[dict[str, Any]] = []
    for h in halls:
        hid = h["id"]
        if not needs[hid]:
            state, state_label = "clear", "查空已生效，当前无需再巡"
        elif ever_cleared[hid]:
            state, state_label = "awaiting_recheck", "曾查空生效，后被开门事件触发复查"
        else:
            state, state_label = "pending", "初始待查（尚无生效查空）"

        effective_checks = [
            c
            for c in check_records
            if c["hall_id"] == hid and check_verdict.get(c["id"], (False,))[0]
        ]
        last_effective = (
            max(effective_checks, key=lambda c: (c["occurred_us"], c["reg_seq"]))
            if effective_checks
            else None
        )
        hall_views.append(
            {
                "id": hid,
                "code": h["code"],
                "name": h["name"],
                "needs_patrol": needs[hid],
                "state": state,
                "state_label": state_label,
                "reasons": hall_reasons[hid],
                "last_effective_check_id": (
                    last_effective["id"] if last_effective else None
                ),
                "last_effective_check_at": (
                    iso_from_us(last_effective["occurred_us"])
                    if last_effective
                    else None
                ),
                "open_doors_now": [
                    {
                        "id": d["id"],
                        "code": d["code"],
                        "name": d.get("name"),
                    }
                    for d in doors_by_hall[hid]
                    if door_is_open[d["id"]]
                ],
            }
        )

    check_views = [
        {
            "id": c["id"],
            "reg_seq": c["reg_seq"],
            "hall_id": c["hall_id"],
            "hall_code": hall_by_id[c["hall_id"]]["code"],
            "inspector": c.get("inspector"),
            "note": c.get("note"),
            "occurred_at": c["occurred_at"],
            "effective": check_verdict.get(c["id"], (False, "未判定"))[0],
            "reason": check_verdict.get(c["id"], (False, None))[1],
        }
        for c in check_records
    ]

    door_event_views = [
        {
            "id": e["id"],
            "reg_seq": e["reg_seq"],
            "door_id": e["door_id"],
            "door_code": door_by_id[e["door_id"]]["code"],
            "action": e["action"],
            "occurred_at": e["occurred_at"],
            "source": e["source"],
            "backfill_id": e.get("backfill_id"),
            "actor": e.get("actor"),
            "note": e.get("note"),
        }
        for e in door_events
    ]

    door_state_views = [
        {
            "door_id": d["id"],
            "door_code": d["code"],
            "door_name": d.get("name"),
            "hall_a_code": hall_by_id[d["hall_a_id"]]["code"],
            "hall_b_code": hall_by_id[d["hall_b_id"]]["code"],
            "state": "open" if door_is_open[d["id"]] else "closed",
        }
        for d in doors
    ]

    pending_views = [
        {
            "id": b["id"],
            "door_id": b["door_id"],
            "door_code": door_by_id[b["door_id"]]["code"],
            "action": b["action"],
            "occurred_at": b["occurred_at"],
            "status": b["status"],
            "actor": b.get("actor"),
            "note": b.get("note"),
        }
        for b in pending_backfills
    ]

    needs_codes = [h["code"] for h in hall_views if h["needs_patrol"]]

    return {
        "generated_at": now_iso(),
        "ordering_rule": (
            "按记录的实际时刻 occurred_at 升序回放；同一实际时刻按全局登记顺序 "
            "reg_seq 升序（先登记的先判定）。"
        ),
        "adjudication_basis": (
            "领班查询先依据已生效的门记录（door_events）判定；pending 补登单"
            "尚未写入门记录，不影响当前结论。补登 apply 成功后会把历史门记录"
            "插入 door_events，本次快照即按补齐后的门记录与全部查空记录重判。"
        ),
        "halls": hall_views,
        "needs_patrol_codes": needs_codes,
        "needs_patrol_count": len(needs_codes),
        "door_states_now": door_state_views,
        "door_events": door_event_views,
        "checks": check_views,
        "triggers": triggers,
        "pending_backfills": pending_views,
        "counts": {
            "halls": len(halls),
            "doors": len(doors),
            "door_events": len(door_events),
            "check_records": len(check_records),
            "pending_backfills": len(pending_views),
        },
    }


def needs_snapshot(
    conn, *, target_check_id: int | None = None
) -> dict[str, Any]:
    """``GET /api/foreman/needs`` 的有界内存实现（规则同 :func:`recompute`）。

    与 :func:`recompute` 使用**完全相同的判定规则**（实际时刻
    ``(occurred_us, reg_seq)`` 排序、同刻按登记顺序、门全关查空才
    生效、开门按静态连通分量整区标记且关门不撤销、补登/迟报按实际
    时刻进入同一时间线），但只为极简响应计算必需的状态：

    * 展厅、门、pending 补登单是题目约定的固定小集合，全部常驻；
    * 开关门 / 查空两条流水各走一个按回放键有序的**覆盖索引游标**，
      Python 侧只保留两条“当前行”做二路归并，不构造统一 timeline、
      不把记录转成 dict 列表、不保存每条查空的判定明细与依据链；
    * 因此在展厅 / 门 / pending 补登数量不变时，本次查询的 Python
      峰值内存（tracemalloc 口径）不随两条流水的条数增长。

    一致性：整个函数的读取位于同一个 ``BEGIN`` 快照事务中，待巡
    清单与 pending 补登列表来自**开始取数时同一份已提交数据**。
    回放期间其他连接（门岗 / 巡查员上报）在 WAL 下可并行提交而不
    被阻塞；它们写入的记录对本快照不可见，自然留到下一次查询。

    返回字段与旧版 ``foreman_needs``（基于 ``recompute`` 取子集）
    逐字段一致，见 ``tests/test_needs_streaming.py`` 的对拍测试。

    ``target_check_id`` 仅供 ``POST /api/checks`` 即时回显：回放走到
    该查空的逻辑位置时，记录与 ``recompute`` 逐字一致的
    ``(effective, reason)``，并以私有键 ``_target_check_verdict``
    随载荷返回（路由弹出后组装响应）；``/api/foreman/needs`` 不传
    该参数，响应仍是固定 4 个字段。
    """
    # 若调用方已开启事务则复用（直接调用场景）；HTTP 每请求一个新
    # 连接，这里自行开启并在结束时提交 / 回滚。
    owns_transaction = not conn.in_transaction
    if owns_transaction:
        conn.execute("BEGIN")
    target_verdict: tuple[bool, str | None] | None = None
    try:
        (
            halls,
            doors,
            _hall_by_id,
            door_by_id,
            doors_by_hall,
            component_of,
        ) = load_topology(conn)

        # pending 补登数量按题意保持不变（小集合），一次性取出并只
        # 组装响应需要的 8 个字段（与 recompute 的 pending_views 同形）。
        pending_rows = conn.execute(
            "SELECT * FROM backfills WHERE status = 'pending' ORDER BY id"
        ).fetchall()

        # ---- 回放状态（只保留判定 needs 所需的最小状态）----
        needs: dict[int, bool] = {h["id"]: True for h in halls}
        door_is_open: dict[int, bool] = {d["id"]: False for d in doors}

        # 两条流水分别按回放键有序；对应覆盖索引见 db.SCHEMA_SQL。
        # 只取判定需要的列，行对象在归并推进后即刻可回收。
        door_cursor = conn.execute(
            "SELECT occurred_us, reg_seq, door_id, action "
            "FROM door_events ORDER BY occurred_us, reg_seq"
        )
        check_cursor = conn.execute(
            "SELECT occurred_us, reg_seq, id, hall_id "
            "FROM check_records ORDER BY occurred_us, reg_seq"
        )
        door_row = door_cursor.fetchone()
        check_row = check_cursor.fetchone()
        try:
            while door_row is not None or check_row is not None:
                # 二路归并：比较键与 recompute 的 timeline.sort 键一致。
                # reg_seq 是两张表共用的全局唯一登记序号，故
                # (occurred_us, reg_seq) 在整条时间线上无并列。
                take_door = check_row is None or (
                    door_row is not None
                    and (door_row[0], door_row[1]) <= (check_row[0], check_row[1])
                )
                if take_door:
                    _us, _reg_seq, door_id, action = door_row
                    door = door_by_id[door_id]
                    if action == "open":
                        door_is_open[door_id] = True
                        component = component_of.get(
                            door["hall_a_id"], {door["hall_a_id"]}
                        )
                        # 分量内任一厅仍待巡 -> 整个静态连通分量置待巡
                        # （粘性标记；与 recompute 中 pending_in_comp 非空
                        # 后逐厅 needs=True 的效果完全相同）。
                        if any(needs[hid] for hid in component):
                            for hid in component:
                                needs[hid] = True
                    else:  # close：只改门状态，不撤销复查标记
                        door_is_open[door_id] = False
                    door_row = door_cursor.fetchone()
                else:
                    _us, _reg_seq, check_id, hall_id = check_row
                    # 回放至该查空位置时，该厅全部关联门均关闭才生效销项。
                    open_incident = [
                        d for d in doors_by_hall[hall_id] if door_is_open[d["id"]]
                    ]
                    if not open_incident:
                        effective, reason = True, None
                        needs[hall_id] = False
                    else:
                        # 与 recompute 中不生效分支的原因文案逐字一致
                        # （关联门顺序同为 doors 表登记顺序）。
                        open_codes = [d["code"] for d in open_incident]
                        effective = False
                        reason = (
                            f"查空时刻该厅仍有门处于开启状态：{', '.join(open_codes)}；"
                            f"按“只有厅门全关时查空才生效”，本条查空不生效。"
                        )
                    if target_check_id is not None and check_id == target_check_id:
                        target_verdict = (effective, reason)
                    check_row = check_cursor.fetchone()
        finally:
            door_cursor.close()
            check_cursor.close()

        # 与 recompute 的 needs_codes 同序：halls 按 id 升序遍历。
        needs_codes = [h["code"] for h in halls if needs[h["id"]]]

        pending_views = [
            {
                "id": b["id"],
                "door_id": b["door_id"],
                "door_code": door_by_id[b["door_id"]]["code"],
                "action": b["action"],
                "occurred_at": b["occurred_at"],
                "status": b["status"],
                "actor": b["actor"],
                "note": b["note"],
            }
            for b in pending_rows
        ]

        if owns_transaction:
            conn.execute("COMMIT")
    except BaseException:
        if owns_transaction:
            conn.execute("ROLLBACK")
        raise

    payload = {
        "generated_at": now_iso(),
        "needs_patrol_codes": needs_codes,
        "needs_patrol_count": len(needs_codes),
        "pending_backfills": pending_views,
    }
    if target_check_id is not None:
        # 正常情况下目标查空一定在流水里被回放；找不到则给出保守结论。
        payload["_target_check_verdict"] = target_verdict or (False, "未判定")
    return payload
